import hashlib
import json
import mimetypes
import os
import time
import uuid
from copy import copy
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipfile, ZipFile

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import FileField
from django.forms import (
    BaseModelFormSet,
    HiddenInput,
    ModelForm,
    NumberInput,
    Select,
    formset_factory,
    TextInput,
    CheckboxInput,
    modelformset_factory,
)
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.html import escape, format_html, json_script
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _, gettext_lazy
from django.views.generic import DetailView, View

import reversion
import yaml
from celery.result import AsyncResult

from judge.highlight_code import highlight_code
from judge.content_mutation import (
    publication_change_confirmation,
    publication_confirmation_token,
)
from judge.models import (
    CSV_CHECKER_KEYS,
    Problem,
    ProblemData,
    ProblemTestCase,
    ProblemValidation,
    ProblemValidationResult,
    ProblemSolutionCode,
    Submission,
    SubmissionSource,
    problem_data_storage,
    ProblemSignatureGrader,
    Language,
)
from judge.utils.generator_static_package import build_generator_static_package
from judge.utils.permissions import can_use_ai_features
from judge.utils.problem_data import ProblemDataCompiler, ProblemDataError
from judge.utils.unicode import utf8text
from judge.utils.views import TitleMixin
from judge.widgets.fine_uploader import (
    handle_upload,
    FineUploadFileInput,
    FineUploadForm,
)
from judge.widgets.file_edit import FileEditWidget
from judge.views.problem import ProblemMixin
from judge.judgeapi import validate_testcases
from judge.auto_review.execution_freshness import (
    solution_execution_hash,
    solution_package_identity,
    solution_result_current,
    validation_execution_hash,
)
from judge.models.public_request import PublicRequest
from judge.tasks.llm import generate_solution_codes_task
from llm_service.config import CHATBOT_SUPPORTED_MODELS

mimetypes.init()
mimetypes.add_type("application/x-yaml", ".yml")

# 50 MB limit for non-superusers uploading test data
MAX_TESTDATA_FILE_SIZE = 50 * 1024 * 1024
PYTHON_CHECKER_KEY = "custom"


def without_python_checker(choices):
    return [(value, label) for value, label in choices if value != PYTHON_CHECKER_KEY]


def checker_args_cleaner(self):
    data = self.cleaned_data["checker_args"]
    checker = self.cleaned_data.get("checker", "")

    if not data or data.isspace():
        if checker in CSV_CHECKER_KEYS:
            # CSV checkers can run with all defaults: align by row index, label
            # in the first/only column.
            return json.dumps({"has_header": True})
        return ""

    try:
        parsed = json.loads(data)
    except ValueError:
        raise ValidationError(_("Checker arguments is invalid JSON"))

    if not isinstance(parsed, dict):
        raise ValidationError(_("Checker arguments must be a JSON object"))

    if checker in CSV_CHECKER_KEYS:
        parsed.setdefault("has_header", True)
        # id_column and label_column are both optional; the checker falls back
        # to row-index alignment + first column when omitted.
        return json.dumps(parsed)

    return data


class ProblemDataForm(ModelForm):
    def clean_zipfile(self):
        upload = self.files.get(self.add_prefix("zipfile"))
        user = getattr(getattr(self, "request", None), "user", None)
        if upload and not upload.name.lower().endswith(".zip"):
            raise ValidationError(_("Your zip file is invalid!"))
        if (
            upload
            and upload.size > MAX_TESTDATA_FILE_SIZE
            and not (user and user.is_superuser)
        ):
            raise ValidationError(ZIP_SIZE_ERROR)
        if hasattr(self, "zip_valid") and not self.zip_valid:
            raise ValidationError(_("Your zip file is invalid!"))
        return self.cleaned_data["zipfile"]

    def clean_generator(self):
        generator = self.cleaned_data.get("generator")
        if generator and hasattr(generator, "name"):
            if not generator.name.endswith(".cpp"):
                raise ValidationError(_("Generator file must be a .cpp file."))
        return generator

    clean_checker_args = checker_args_cleaner

    OUTPUT_ZIP_LIMIT_ADMIN_MB = 20
    OUTPUT_ZIP_LIMIT_USER_MB = 10

    def clean_output_zip_size_mb(self):
        value = self.cleaned_data.get("output_zip_size_mb")
        if value is None:
            return value
        user = getattr(getattr(self, "request", None), "user", None)
        cap = (
            self.OUTPUT_ZIP_LIMIT_ADMIN_MB
            if user is not None and user.is_superuser
            else self.OUTPUT_ZIP_LIMIT_USER_MB
        )
        if value > cap:
            raise ValidationError(
                _("Output submission size limit cannot exceed %(cap)d MB.")
                % {"cap": cap}
            )
        if value < 1:
            raise ValidationError(
                _("Output submission size limit must be at least 1 MB.")
            )
        return value

    class Meta:
        model = ProblemData
        help_texts = {
            "generator": gettext_lazy(
                "Upload a program that generates test input from the arguments in each test case."
            ),
            "checker": gettext_lazy(
                "Choose how to compare a submission's output with the expected answer."
            ),
            "output_only": gettext_lazy(
                "Contestants submit output files instead of source code."
            ),
            "use_ioi_signature": gettext_lazy(
                "Use a grader to call functions implemented by the contestant."
            ),
        }
        fields = [
            "zipfile",
            "generator",
            "generator_script",
            "checker",
            "checker_args",
            "custom_checker",
            "custom_checker_cpp",
            "interactive_judge",
            "fileio_input",
            "fileio_output",
            "output_only",
            "binary_data",
            "output_zip_size_mb",
            "use_ioi_signature",
            "is_communication",
            "communication_manager",
            "communication_num_processes",
            "testcase_validator",
        ]
        widgets = {
            "zipfile": FineUploadFileInput,
            "generator": FileEditWidget,
            "generator_script": HiddenInput,
            "checker_args": HiddenInput,
            "output_limit": HiddenInput,
            "output_prefix": HiddenInput,
            "fileio_input": TextInput,
            "fileio_output": TextInput,
            "output_only": CheckboxInput,
            "binary_data": CheckboxInput,
            "use_ioi_signature": CheckboxInput,
            "is_communication": CheckboxInput,
            "custom_checker_cpp": FileEditWidget,
            "custom_checker": FileEditWidget,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        has_legacy_python_checker = self.instance.checker == PYTHON_CHECKER_KEY
        if has_legacy_python_checker:
            self.fields["checker"].widget = HiddenInput()
        else:
            self.fields["checker"].choices = without_python_checker(
                self.fields["checker"].choices
            )
        self.fields.pop("custom_checker", None)
        self.fields["generator"].widget = FileEditWidget(
            default_file_name="gen.cpp", accept=".cpp"
        )
        self.fields["custom_checker_cpp"].widget = FileEditWidget(
            default_file_name="checker.cpp"
        )
        self.fields["interactive_judge"].widget = FileEditWidget(
            default_file_name="interactive.cpp"
        )
        self.fields["communication_manager"].widget = FileEditWidget(
            default_file_name="manager.cpp"
        )
        self.fields["testcase_validator"].widget = FileEditWidget(
            default_file_name="validator.cpp"
        )


class CaseFileSelectWidget(Select):
    """Widget that renders the input_file / output_file fields as a <select>
    pre-populated with only the current row's value (or empty).

    Rendering as <input> and rewriting to <select> per row in JS is expensive
    for big tables (hundreds of rows). The actual list of valid files is
    supplied to Select2 client-side from window.valid_files, so a one-option
    <select> is enough on the server.
    """

    def optgroups(self, name, value, attrs=None):
        v = value[0] if value else ""
        if v:
            opt = self.create_option(name, v, v, True, 0)
            return [(None, [opt], 0)]
        return [(None, [self.create_option(name, "", "", False, 0)], 0)]


class ProblemCaseForm(ModelForm):
    clean_checker_args = checker_args_cleaner

    class Meta:
        model = ProblemTestCase
        fields = (
            "order",
            "type",
            "input_file",
            "output_file",
            "points",
            "is_pretest",
            "batch_scoring",
            "checker",
            "checker_args",
            "generator_args",
        )  # , 'output_limit', 'output_prefix', 'generator_args')
        widgets = {
            "generator_args": TextInput(attrs={"style": "width: 100%"}),
            "type": Select(attrs={"style": "width: 100%"}),
            "batch_scoring": Select(attrs={"style": "width: 100%"}),
            "points": NumberInput(attrs={"style": "width: 4em"}),
            # Render as <select> with the current value pre-populated. Saves
            # the per-row <input> → <select> JS rewrite at page load (big
            # tables with hundreds of rows were 200ms+ just on this).
            "input_file": CaseFileSelectWidget(attrs={"style": "width: 100%"}),
            "output_file": CaseFileSelectWidget(attrs={"style": "width: 100%"}),
            # 'output_prefix': NumberInput(attrs={'style': 'width: 4.5em'}),
            # 'output_limit': NumberInput(attrs={'style': 'width: 6em'}),
            # 'checker_args': HiddenInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["checker"].choices = without_python_checker(
            self.fields["checker"].choices
        )


class ProblemSignatureGraderForm(ModelForm):
    class Meta:
        model = ProblemSignatureGrader
        fields = ["language", "handler", "header"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Match the rest of the data form: render handler + header as inline
        # editors (FileEditWidget) so users can paste/edit directly without a
        # separate upload step.
        self.fields["handler"].widget = FileEditWidget(default_file_name="grader.cpp")
        self.fields["header"].widget = FileEditWidget(default_file_name="task.h")

    def clean(self):
        data = super().clean()
        language, handler = data.get("language"), data.get("handler")
        # Preserve older inline handlers stored under the old grader.cpp default.
        if (
            language
            and handler
            and ("language" in self.changed_data or "handler" in self.changed_data)
        ):
            label, extensions = ProblemSignatureGrader.HANDLERS[language]
            if Path(handler.name).suffix.lower()[1:] not in extensions:
                self.add_error(
                    "handler",
                    _(
                        "The %(language)s handler must use one of these extensions %(extensions)s."
                    )
                    % {
                        "language": label,
                        "extensions": ", ".join("." + ext for ext in extensions),
                    },
                )
        return data


class ProblemSignatureGraderFormSet(BaseModelFormSet):
    def clean(self):
        super().clean()
        languages = []
        for form in self.forms:
            if form.cleaned_data and not form.cleaned_data.get("DELETE", False):
                language = form.cleaned_data.get("language")
                if not language:
                    continue
                if language in languages:
                    form.add_error("language", _("Each language must be unique."))
                languages.append(language)


class ProblemCaseFormSet(
    formset_factory(
        ProblemCaseForm, formset=BaseModelFormSet, extra=1, max_num=1, can_delete=True
    )
):
    model = ProblemTestCase

    def __init__(self, *args, **kwargs):
        self.valid_files = kwargs.pop("valid_files", None)
        self.problem_time_limit = kwargs.pop("problem_time_limit", None)
        self.enforce_total_time_limit = kwargs.pop("enforce_total_time_limit", False)
        super(ProblemCaseFormSet, self).__init__(*args, **kwargs)

    def _construct_form(self, i, **kwargs):
        form = super(ProblemCaseFormSet, self)._construct_form(i, **kwargs)
        form.valid_files = self.valid_files
        return form

    def clean(self):
        super().clean()
        # Skip the cross-form check when individual rows already have errors;
        # their cleaned_data may be missing/inconsistent.
        if any(self.errors):
            return

        num_tests = 0
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            if form.cleaned_data.get("DELETE"):
                continue
            # Only real cases (type "C") are judged; batch start/end rows don't
            # run the solution and so don't consume judging time.
            if form.cleaned_data.get("type") == "C":
                if form.cleaned_data.get("generator_args") and (
                    form.cleaned_data.get("input_file")
                    or form.cleaned_data.get("output_file")
                ):
                    form.add_error(
                        "generator_args",
                        _(
                            "Use either input/output files or generator arguments, not both."
                        ),
                    )
                num_tests += 1

        if any(self.errors):
            return

        if num_tests == 0:
            raise ValidationError(
                _(
                    "At least one test case must be configured. Uploading a ZIP file "
                    'does not automatically create test cases. Click "Fill testcases" '
                    "or add test case rows manually before saving."
                )
            )

        if not self.enforce_total_time_limit or self.problem_time_limit is None:
            return

        max_total = settings.DMOJ_PROBLEM_MAX_TOTAL_TIME_LIMIT
        total = self.problem_time_limit * num_tests
        if total > max_total:
            raise ValidationError(
                _(
                    "Total judging time (time limit %(tl)ss × %(count)d test "
                    "cases = %(total)ss) exceeds the maximum of %(max)ss. "
                    "Reduce the time limit or the number of test cases."
                )
                % {
                    "tl": self.problem_time_limit,
                    "count": num_tests,
                    "total": total,
                    "max": max_total,
                }
            )


class ProblemManagerMixin(LoginRequiredMixin, ProblemMixin, DetailView):
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        pending = PublicRequest.objects.filter(
            problem=self.object, status=PublicRequest.PENDING
        ).first()
        context["pending_publication"] = pending
        context["publication_confirmation_token"] = publication_confirmation_token(
            context["pending_publication"]
        )
        return context

    def get_object(self, queryset=None):
        problem = super(ProblemManagerMixin, self).get_object(queryset)
        if problem.is_manually_managed:
            raise Http404()
        read_or_execute = self.request.method in {"GET", "HEAD"} or (
            self.request.resolver_match
            and self.request.resolver_match.url_name
            in {
                "problem_validate_testcases",
                "problem_solution_codes_run",
                "problem_solution_codes_run_one",
            }
        )
        allowed = (
            problem.can_manage_activity_by(self.request.user)
            if read_or_execute
            else problem.is_editable_by(self.request.user)
        )
        if allowed:
            return problem
        raise Http404()


class ProblemSubmissionDiff(TitleMixin, ProblemMixin, DetailView):
    template_name = "problem/submission-diff.html"

    def get_title(self):
        return _("Comparing submissions for {0}").format(self.object.name)

    def get_content_title(self):
        return format_html(
            _('Comparing submissions for <a href="{1}">{0}</a>'),
            self.object.name,
            reverse("problem_detail", args=[self.object.code]),
        )

    def get_object(self, queryset=None):
        problem = super(ProblemSubmissionDiff, self).get_object(queryset)
        if problem.can_manage_activity_by(self.request.user):
            return problem
        raise Http404()

    def get_context_data(self, **kwargs):
        context = super(ProblemSubmissionDiff, self).get_context_data(**kwargs)
        try:
            ids = self.request.GET.getlist("id")
            subs = Submission.objects.filter(id__in=ids)
        except ValueError:
            raise Http404
        if not subs:
            raise Http404

        context["submissions"] = subs

        # If we have associated data we can do better than just guess
        data = ProblemTestCase.objects.filter(dataset=self.object, type="C")
        if data:
            num_cases = data.count()
        else:
            num_cases = subs.first().test_cases.count()
        context["num_cases"] = num_cases
        return context


ZIP_TTL = 24 * 60 * 60
ZIP_SALT = "problem-data-zip"
ZIP_SIZE_ERROR = gettext_lazy(
    "File size exceeds 50 MB limit. Contact admin for larger uploads."
)


def _zip_folder():
    return Path(settings.CHUNK_UPLOAD_DIR) / "problem-zips"


def _archive_files(source):
    with ZipFile(source) as archive:
        return [entry.filename for entry in archive.infolist() if not entry.is_dir()]


def _pending_zip(request, problem):
    token = request.POST.get("pending_zip")
    if not token:
        return None
    owner, problem_id, key, name = signing.loads(token, salt=ZIP_SALT, max_age=ZIP_TTL)
    if (
        owner != request.user.pk
        or problem_id != problem.pk
        or "problem-data-zipfile" in request.FILES
    ):
        raise signing.BadSignature
    path = _zip_folder() / key
    request.FILES["problem-data-zipfile"] = UploadedFile(
        path.open("rb"), name=name, size=path.stat().st_size
    )
    return path


def _proposed_files(instance, problem, names, active):
    """Resolve new upload names the same way FileField will, without saving."""
    proposed = copy(instance)
    proposed.problem = problem
    for field in instance._meta.fields:
        if not isinstance(field, FileField):
            continue
        value = getattr(instance, field.name)
        if not value or (value._committed and field.name not in active):
            continue
        name = value.name
        if not value._committed:
            name = field.generate_filename(proposed, name)
            setattr(proposed, field.name, name)
        elif not value.storage.exists(name):
            raise ProblemDataError(
                _("File %(name)s is missing. Upload it again.") % {"name": name}
            )
        if name in names or len(name) > field.max_length:
            raise ProblemDataError(
                _("Use a different filename for %(name)s.") % {"name": name}
            )
        names.add(name)
    return proposed


def _active_rows(formset):
    expected = {row.pk for row in formset.get_queryset()}
    submitted = [f.instance.pk for f in formset.initial_forms]
    if len(submitted) != len(expected) or set(submitted) != expected:
        raise ProblemDataError(
            _("Test data rows have changed. Reload the page before saving.")
        )
    return [
        f.instance
        for f in formset.forms
        if f.cleaned_data and not f.cleaned_data.get("DELETE")
    ]


def _prepare_test_data(problem, data, cases, graders, files):
    names = {problem.code + "/init.yml"}
    active = {"zipfile", "generator", "testcase_validator"}
    if data.checker in ("customcpp", "testlib", "testlibcms"):
        active.add("custom_checker_cpp")
    if data.checker in ("interact", "interacttl"):
        active.add("interactive_judge")
    if data.communication_num_processes:
        active.add("communication_manager")
    data = _proposed_files(data, problem, names, active)
    grader_fields = {"handler", "header"} if data.use_ioi_signature else set()
    graders = [_proposed_files(g, problem, names, grader_fields) for g in graders]
    communication = data.communication_manager and data.communication_num_processes
    if data.is_communication and not communication:
        raise ProblemDataError(
            _("Communication problems require a manager and a process count.")
        )
    if data.use_ioi_signature and not graders:
        raise ProblemDataError(_("Add at least one signature grader."))
    if data.use_ioi_signature and any(
        g.language == "c" and not g.header for g in graders
    ):
        raise ProblemDataError(_("Invalid signature header for C/C++"))
    if (
        data.checker in ("customcpp", "testlib", "testlibcms")
        and not data.custom_checker_cpp
        and not (data.checker != "customcpp" and communication)
    ):
        raise ProblemDataError(
            _("Upload the C++ checker file for the selected checker.")
        )
    if data.checker in ("interact", "interacttl") and not data.interactive_judge:
        raise ProblemDataError(
            _("Upload the interactor file for the selected checker.")
        )
    if not data.generator and any(c.generator_args for c in cases if c.type != "E"):
        raise ProblemDataError(
            _("Upload a generator or remove the generator arguments.")
        )
    cases.sort(key=lambda c: c.order)
    compiler = ProblemDataCompiler(problem, data, cases, files, graders=graders)
    return compiler, yaml.safe_dump(compiler.make_init())


def _validation_errors(data, cases, graders):
    def errors(form, prefix=""):
        for key, messages in form.errors.items():
            label = form.fields[key].label if key in form.fields else ""
            for message in messages:
                yield prefix + (f"{label}: " if label else "") + message

    yield from errors(data)
    for formset, label in ((cases, _("Test case")), (graders, _("Signature grader"))):
        yield from formset.non_form_errors()
        for index, form in enumerate(formset.forms, 1):
            if not form.cleaned_data.get("DELETE"):
                yield from errors(form, f"{label} #{index} · ")


class ProblemDataView(TitleMixin, ProblemManagerMixin):
    template_name = "problem/data.html"

    def get_title(self):
        return _("Editing data for {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Editing data for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def get_data_form(self, post=False):
        form = ProblemDataForm(
            data=self.request.POST if post else None,
            prefix="problem-data",
            files=self.request.FILES if post else None,
            instance=ProblemData.objects.filter(problem=self.object).first()
            or ProblemData(problem=self.object),
        )
        form.request = self.request
        return form

    def get_case_formset(self, files, post=False):
        return ProblemCaseFormSet(
            data=self.request.POST if post else None,
            prefix="cases",
            valid_files=files,
            problem_time_limit=self.object.time_limit,
            enforce_total_time_limit=not self.request.user.is_superuser,
            queryset=ProblemTestCase.objects.filter(dataset_id=self.object.pk).order_by(
                "order"
            ),
        )

    def get_signature_grader_formset(self, post=False):
        queryset = ProblemSignatureGrader.objects.filter(problem=self.object)
        family_count = len(ProblemSignatureGrader.HANDLERS)

        return modelformset_factory(
            ProblemSignatureGrader,
            form=ProblemSignatureGraderForm,
            formset=ProblemSignatureGraderFormSet,
            extra=family_count,
            max_num=family_count,
            validate_max=True,
            can_delete=True,
        )(
            queryset=queryset,
            data=self.request.POST if post else None,
            files=self.request.FILES if post else None,
            prefix="signature-graders",
        )

    def get_valid_files(self, data, post=False):
        if post and "problem-data-zipfile-clear" in self.request.POST:
            return []
        upload = self.request.FILES.get("problem-data-zipfile") if post else None
        try:
            if upload:
                return _archive_files(upload)
            if data.zipfile:
                return _archive_files(data.zipfile.path)
        except (BadZipfile, FileNotFoundError, UnicodeDecodeError):
            return None
        return []

    def get_context_data(self, **kwargs):
        context = super(ProblemDataView, self).get_context_data(**kwargs)
        if "data_form" not in context:
            context["data_form"] = self.get_data_form()
            valid_files = context["valid_files"] = (
                self.get_valid_files(context["data_form"].instance) or []
            )
            context["cases_formset"] = self.get_case_formset(valid_files)
            context["signature_grader_formset"] = self.get_signature_grader_formset()

        data = context["data_form"].instance
        context["signature_extensions"] = {
            key: extensions[0]
            for key, (_, extensions) in ProblemSignatureGrader.HANDLERS.items()
        }
        context["generator_static_case_count"] = (
            ProblemTestCase.objects.filter(
                dataset=self.object, type="C", generator_args__gt=""
            ).count()
            if data.generator
            else 0
        )
        context["valid_files_script"] = json_script(
            context["valid_files"], "problem-valid-files-data"
        )
        context["valid_files"] = set(context["valid_files"])
        context["all_case_forms"] = chain(
            context["cases_formset"], [context["cases_formset"].empty_form]
        )
        # Pass file size limit to template (0 = unlimited for superusers)
        if self.request.user.is_superuser:
            context["max_file_size"] = 0
        else:
            context["max_file_size"] = MAX_TESTDATA_FILE_SIZE
        context["max_file_size_mb"] = MAX_TESTDATA_FILE_SIZE // (1024 * 1024)
        return context

    def post(self, request, *args, **kwargs):
        self.object = problem = self.get_object()
        try:
            pending = _pending_zip(request, problem)
        except (signing.BadSignature, FileNotFoundError):
            return JsonResponse(
                {"error": _("The ZIP upload expired or is invalid. Upload it again.")},
                status=400,
            )
        data_form = self.get_data_form(post=True)
        valid_files = self.get_valid_files(data_form.instance, post=True)
        data_form.zip_valid = valid_files is not None
        valid_files = valid_files or []
        cases_formset = self.get_case_formset(valid_files, post=True)
        signature_grader_formset = self.get_signature_grader_formset(post=True)

        valid = all(
            [
                data_form.is_valid(),
                cases_formset.is_valid(),
                signature_grader_formset.is_valid(),
            ]
        )
        if valid:
            try:
                compiler, init = _prepare_test_data(
                    problem,
                    data_form.instance,
                    _active_rows(cases_formset),
                    _active_rows(signature_grader_formset),
                    valid_files,
                )
            except ProblemDataError as error:
                valid = False
                data_form.add_error(None, error.message)

        ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        if valid:
            changed = (
                data_form.has_changed()
                or cases_formset.has_changed()
                or signature_grader_formset.has_changed()
            )
            request._review_pretest_only = (
                not data_form.has_changed()
                and not signature_grader_formset.has_changed()
                and cases_formset.has_changed()
                and all(
                    not form.has_changed() or set(form.changed_data) <= {"is_pretest"}
                    for form in cases_formset.forms
                )
            )
            confirmation = publication_change_confirmation(request, problem, changed)
            if confirmation is not None:
                return confirmation
            response = (
                JsonResponse({"success": True})
                if ajax
                else HttpResponseRedirect(request.get_full_path())
            )
            if not changed:
                return response
            with reversion.create_revision():
                data_form.instance.feedback = ""
                data_form.save()
                for case in cases_formset.save(commit=False):
                    case.dataset_id = problem.id
                    case.save()
                for case in cases_formset.deleted_objects:
                    case.delete()

                for grader in signature_grader_formset.save(commit=False):
                    grader.problem_id = problem.id
                    grader.save()
                for grader in signature_grader_formset.deleted_objects:
                    grader.delete()

                reversion.set_user(request.user)
                reversion.set_comment(_("Updated test data"))

                compiler.publish(init)
            if pending:
                transaction.on_commit(
                    lambda: pending.unlink(missing_ok=True), robust=True
                )
            return response
        if ajax:
            return JsonResponse(
                {
                    "errors": list(
                        _validation_errors(
                            data_form, cases_formset, signature_grader_formset
                        )
                    )
                },
                status=400,
            )
        return self.render_to_response(
            self.get_context_data(
                data_form=data_form,
                cases_formset=cases_formset,
                signature_grader_formset=signature_grader_formset,
                valid_files=valid_files,
            )
        )

    put = post


@login_required
def problem_data_file(request, problem, path):
    object = get_object_or_404(Problem, code=problem)
    if not object.can_manage_activity_by(request.user):
        raise Http404()

    response = HttpResponse()
    if hasattr(settings, "DMOJ_PROBLEM_DATA_INTERNAL") and request.META.get(
        "SERVER_SOFTWARE", ""
    ).startswith("nginx/"):
        response["X-Accel-Redirect"] = "%s/%s/%s" % (
            settings.DMOJ_PROBLEM_DATA_INTERNAL,
            problem,
            path,
        )
    else:
        try:
            with problem_data_storage.open(os.path.join(problem, path), "rb") as f:
                response.content = f.read()
        except IOError:
            raise Http404()

    response["Content-Type"] = "application/octet-stream"
    return response


@login_required
def problem_init_view(request, problem):
    problem = get_object_or_404(Problem, code=problem)
    if not problem.can_manage_activity_by(request.user):
        raise Http404()

    try:
        with problem_data_storage.open(
            os.path.join(problem.code, "init.yml"), "rb"
        ) as f:
            data = utf8text(f.read()).rstrip("\n")
    except IOError:
        raise Http404()

    return render(
        request,
        "problem/yaml.html",
        {
            "raw_source": data,
            "highlighted_source": highlight_code(data, "yaml", linenos=False),
            "title": _("Generated init.yml for %s") % problem.name,
            "content_title": mark_safe(
                escape(_("Generated init.yml for %s"))
                % (
                    format_html(
                        '<a href="{1}">{0}</a>',
                        problem.name,
                        reverse("problem_detail", args=[problem.code]),
                    )
                )
            ),
        },
    )


class ProblemGeneratorStaticPackageView(ProblemManagerMixin, View):
    def get(self, request, *args, **kwargs):
        problem = self.get_object()
        data = get_object_or_404(ProblemData, problem=problem)
        if not data.generator:
            raise Http404()

        cases = list(
            ProblemTestCase.objects.filter(
                dataset=problem, type="C", generator_args__gt=""
            )
            .order_by("order")
            .values("order", "generator_args")
        )
        if not cases:
            raise Http404()

        package = build_generator_static_package(problem, data, cases)
        response = HttpResponse(package, content_type="application/zip")
        response["Content-Disposition"] = (
            'attachment; filename="%s-generator-static-package.zip"' % problem.code
        )
        return response


class ProblemZipUploadView(ProblemManagerMixin, View):
    """Keep an upload private until the author applies a valid form."""

    def post(self, request, *args, **kwargs):
        problem = self.get_object()
        form = FineUploadForm(request.POST, request.FILES)
        invalid = JsonResponse(
            {"success": False, "error": _("Your zip file is invalid!")}
        )
        if not form.is_valid():
            return invalid
        attrs = form.cleaned_data
        name = attrs["qqfilename"]
        if (
            len(name.encode()) > 255
            or not name.lower().endswith(".zip")
            or "/" in name
            or "\\" in name
            or "\x00" in name
        ):
            return invalid
        size = attrs["qqtotalfilesize"] or attrs["qqfile"].size
        parts = attrs["qqtotalparts"] or 1
        index = attrs["qqpartindex"] or 0
        if not 0 <= index < parts or (parts > 1 and attrs["qqpartindex"] is None):
            return invalid
        if (
            not request.user.is_superuser
            and max(size, attrs["qqfile"].size) > MAX_TESTDATA_FILE_SIZE
        ):
            return JsonResponse({"success": False, "error": ZIP_SIZE_ERROR})

        # Never use client-controlled ids as filesystem paths. Scope resumable
        # chunks to this editor and problem, even before issuing a signed token.
        key = (request.user.pk, problem.pk, attrs["qquuid"])
        attrs["qquuid"] = hashlib.sha256(repr(key).encode()).hexdigest()
        folder = _zip_folder()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for old in folder.glob("*.zip"):
            try:
                if old.stat().st_mtime < time.time() - ZIP_TTL:
                    old.unlink()
            except FileNotFoundError:
                pass
        with TemporaryDirectory(dir=folder) as dest:
            try:
                handle_upload(attrs["qqfile"], attrs, dest)
            except FileNotFoundError:
                return JsonResponse(
                    {
                        "success": False,
                        "error": _(
                            "The ZIP upload expired or is invalid. Upload it again."
                        ),
                    }
                )
            path = Path(dest) / name
            if not path.is_file():  # More chunks are coming.
                return JsonResponse({"success": True})
            if (
                not request.user.is_superuser
                and path.stat().st_size > MAX_TESTDATA_FILE_SIZE
            ):
                return JsonResponse({"success": False, "error": ZIP_SIZE_ERROR})
            try:
                if path.stat().st_size != size:
                    raise BadZipfile
                files = _archive_files(path)
            except (BadZipfile, UnicodeDecodeError):
                return invalid
            key = uuid.uuid4().hex + ".zip"
            path.rename(folder / key)
        token = signing.dumps((request.user.pk, problem.pk, key, name), salt=ZIP_SALT)
        return JsonResponse({"success": True, "token": token, "files": files})


class ProblemValidatorView(TitleMixin, ProblemManagerMixin):
    template_name = "problem/validator.html"

    def get_title(self):
        return _("Testcase Validator for {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Testcase Validator for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        problem = self.object
        data = ProblemData.objects.filter(problem=problem).first()
        context["has_validator"] = data and data.testcase_validator

        # Validator code content for editing
        validator_code = ""
        validator_language = "cpp"
        if data:
            validator_language = data.testcase_validator_language or "cpp"
            if data.testcase_validator:
                try:
                    with data.testcase_validator.open("r") as f:
                        validator_code = f.read()
                except Exception:
                    validator_code = ""
        context["validator_code"] = validator_code
        context["validator_language"] = validator_language
        context["ACE_URL"] = settings.ACE_URL

        # Get latest validation
        latest = (
            ProblemValidation.objects.filter(problem=problem).order_by("-date").first()
        )
        context["latest_validation"] = latest
        context["validation_stale"] = bool(
            latest and latest.execution_hash != validation_execution_hash(problem)
        )
        if latest:
            context["validation_results"] = list(
                ProblemValidationResult.objects.filter(validation=latest).order_by(
                    "case"
                )
            )
        else:
            context["validation_results"] = []

        return context


class ProblemValidatorSaveView(ProblemManagerMixin, View):
    def post(self, request, *args, **kwargs):
        problem = self.get_object()
        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse(
                {"status": "error", "message": _("Invalid JSON.")}, status=400
            )

        code = body.get("code", "")
        language = body.get("language", "cpp")
        if language not in ("cpp", "python"):
            return JsonResponse(
                {"status": "error", "message": _("Invalid language.")}, status=400
            )

        if not isinstance(code, str) or len(code.encode("utf-8")) > 10 * 1024 * 1024:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("Invalid or oversized validator source."),
                },
                status=400,
            )
        existing = ProblemData.objects.filter(problem=problem).first()
        if (
            existing
            and existing.testcase_validator
            and existing.testcase_validator_language == language
        ):
            with existing.testcase_validator.open("rb") as source:
                if source.read(10 * 1024 * 1024 + 1) == code.encode("utf-8"):
                    return JsonResponse({"status": "ok"})
        confirmation = publication_change_confirmation(request, problem, True)
        if confirmation is not None:
            return confirmation

        data, _created = ProblemData.objects.get_or_create(problem=problem)

        ext = "cpp" if language == "cpp" else "py"
        filename = "validator." + ext

        # Save the validator file
        if data.testcase_validator:
            data.testcase_validator.delete(save=False)
        data.testcase_validator.save(filename, ContentFile(code.encode("utf-8")))
        data.testcase_validator_language = language
        data.save()

        # Regenerate init.yml
        valid_files = []
        try:
            if data.zipfile:
                valid_files = ZipFile(data.zipfile.path).namelist()
        except (BadZipfile, FileNotFoundError):
            pass
        ProblemDataCompiler.generate(
            problem, data, problem.cases.order_by("order"), valid_files
        )

        return JsonResponse({"status": "ok"})


MAX_PENDING_VALIDATIONS_PER_USER = 3


class ValidateTestCasesView(ProblemManagerMixin, View):
    def post(self, request, *args, **kwargs):
        problem = self.get_object()
        profile = request.profile

        # Check if validation already running for this problem
        if ProblemValidation.objects.filter(
            problem=problem, status__in=("P", "V")
        ).exists():
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("Validation already in progress for this problem."),
                },
                status=409,
            )

        # Check per-user rate limit
        pending_count = ProblemValidation.objects.filter(
            user=profile, status__in=("P", "V")
        ).count()
        if pending_count >= MAX_PENDING_VALIDATIONS_PER_USER:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _(
                        "You have %(count)d validations running. "
                        "Max %(max)d allowed."
                    )
                    % {
                        "count": pending_count,
                        "max": MAX_PENDING_VALIDATIONS_PER_USER,
                    },
                },
                status=429,
            )

        validate_id = str(uuid.uuid4())
        validation = ProblemValidation.objects.create(
            problem=problem,
            validate_id=validate_id,
            user=profile,
            status="P",
            execution_hash=validation_execution_hash(problem),
        )

        success = validate_testcases(problem.code, validate_id)
        if not success:
            validation.status = "E"
            validation.error = "No judges available"
            validation.save()
            return JsonResponse(
                {"status": "error", "message": _("No judges available.")},
                status=503,
            )

        return JsonResponse({"status": "ok", "validate_id": validate_id})


class ValidateTestCasesStatusView(ProblemManagerMixin, View):
    def get(self, request, *args, **kwargs):
        problem = self.get_object()
        validation = (
            ProblemValidation.objects.filter(problem=problem).order_by("-date").first()
        )

        if not validation:
            return JsonResponse({"is_running": False, "status": None, "results": []})

        is_running = validation.status in ("P", "V")
        results = list(
            ProblemValidationResult.objects.filter(validation=validation)
            .order_by("case")
            .values("case", "batch", "status", "feedback")
        )

        status_data = {
            "is_stale": validation.execution_hash != validation_execution_hash(problem),
            "status": validation.get_status_display(),
            "total_cases": validation.total_cases,
            "passed": validation.passed,
            "failed_count": validation.failed_count,
            "error": validation.error,
        }

        return JsonResponse(
            {
                "is_running": is_running,
                "status": status_data,
                "results": results,
            }
        )


MAX_SOLUTION_CODES = 20
MAX_PENDING_SOLUTION_RUNS = 3


class ProblemSolutionCodesView(TitleMixin, ProblemManagerMixin):
    template_name = "problem/solution_codes.html"

    def get_title(self):
        return _("Solution Codes for {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Solution Codes for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        problem = self.object
        context["solution_codes"] = (
            ProblemSolutionCode.objects.filter(problem=problem)
            .select_related("language", "last_submission")
            .order_by("order")
        )
        context["max_solution_codes"] = MAX_SOLUTION_CODES
        output_only = ProblemData.objects.filter(
            problem=problem, output_only=True
        ).exists()
        context["languages"] = (
            list(
                problem.usable_languages.exclude(key__in=("OUTPUT", "SCAT")).values(
                    "id", "name", "key", "ace"
                )
            )
            if not output_only
            else []
        )
        context["expected_result_choices"] = ProblemSolutionCode.EXPECTED_RESULT_CHOICES
        context["output_only_review"] = output_only
        if context["output_only_review"]:
            context["output_review_examples"] = list(
                Submission.objects.filter(
                    problem=problem,
                    language__key="OUTPUT",
                    review_evidence__output_portfolio=True,
                    status="D",
                )
                .exclude(result__in=("IE", "AB"))
                .only("id", "status", "result", "case_points", "case_total")
                .order_by("-id")[:12]
            )
            for example in context["output_review_examples"]:
                example.review_status_label = (
                    (example.result or example.get_status_display())
                    if example.status == "D"
                    else example.get_status_display()
                )
                example.review_result_tone = (
                    (
                        "green"
                        if example.result == "AC"
                        else (
                            "orange"
                            if example.result == "WA" and example.case_points > 0
                            else "red"
                        )
                    )
                    if example.status == "D"
                    else "blue"
                )
        context["ACE_URL"] = settings.ACE_URL
        if can_use_ai_features(self.request.user):
            context["supported_models"] = CHATBOT_SUPPORTED_MODELS
        else:
            context["supported_models"] = []
        return context


class ProblemSolutionCodesSaveView(ProblemManagerMixin, View):
    def post(self, request, *args, **kwargs):
        problem = self.get_object()
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse(
                {"status": "error", "message": _("Invalid JSON.")}, status=400
            )

        if not isinstance(data, list):
            return JsonResponse(
                {"status": "error", "message": _("Expected a list.")}, status=400
            )

        if len(data) > MAX_SOLUTION_CODES:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("Maximum %d solution codes allowed.")
                    % MAX_SOLUTION_CODES,
                },
                status=400,
            )

        valid_expected = {c[0] for c in ProblemSolutionCode.EXPECTED_RESULT_CHOICES}
        valid_language_ids = dict(Language.objects.values_list("id", "key"))

        entries = []
        for i, entry in enumerate(data):
            if not isinstance(entry, dict) or any(
                not isinstance(entry.get(key, ""), str)
                for key in ("name", "source_code", "expected_result")
            ):
                return JsonResponse(
                    {"status": "error", "message": _("Invalid JSON.")}, status=400
                )
            name = entry.get("name", "").strip()[:128]
            source_code = entry.get("source_code", "").strip()
            language_id = entry.get("language_id")
            expected_result = entry.get("expected_result", "")

            if not source_code:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": _("Code #%d has empty source.") % (i + 1),
                    },
                    status=400,
                )
            if type(language_id) is not int or language_id not in valid_language_ids:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": _("Code #%d has invalid language.") % (i + 1),
                    },
                    status=400,
                )
            if valid_language_ids[language_id] in ("OUTPUT", "SCAT"):
                return JsonResponse(
                    {
                        "status": "error",
                        "message": _(
                            "Upload the project or output archive through the Submit page."
                        ),
                    },
                    status=400,
                )
            if expected_result not in valid_expected:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": _("Code #%d has invalid expected result.") % (i + 1),
                    },
                    status=400,
                )
            entries.append(
                {
                    "order": i,
                    "name": name,
                    "source_code": source_code,
                    "language_id": language_id,
                    "expected_result": expected_result,
                }
            )

        # Update existing, create new, delete extras
        existing = list(
            ProblemSolutionCode.objects.filter(problem=problem).order_by("order")
        )
        with reversion.create_revision():
            for i, entry in enumerate(entries):
                if i < len(existing):
                    sc = existing[i]
                    # Keep historical execution; its fingerprint determines freshness.
                    sc.order = entry["order"]
                    sc.name = entry["name"]
                    sc.source_code = entry["source_code"]
                    sc.language_id = entry["language_id"]
                    sc.expected_result = entry["expected_result"]
                    sc.save()
                else:
                    ProblemSolutionCode.objects.create(problem=problem, **entry)
            # Delete extras
            for sc in existing[len(entries) :]:
                sc.delete()

            reversion.set_user(request.user)
            reversion.set_comment(_("Updated solution codes"))

        return JsonResponse({"status": "ok"})


class ProblemSolutionCodesRunView(ProblemManagerMixin, View):
    def post(self, request, *args, **kwargs):
        problem = self.get_object()
        codes = (
            ProblemSolutionCode.objects.filter(problem=problem)
            .select_related("language", "last_submission")
            .order_by("order")
        )

        if not codes.exists():
            return JsonResponse(
                {"status": "error", "message": _("No solution codes to run.")},
                status=400,
            )

        # Skip codes that are already being judged
        codes_to_run = [
            sc
            for sc in codes
            if not sc.last_submission
            or sc.last_submission.status not in ("QU", "P", "G")
        ]

        if not codes_to_run:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("All codes are already being judged."),
                },
                status=409,
            )

        usable_language_ids = set(problem.usable_languages.values_list("id", flat=True))
        if any(sc.language.key in ("OUTPUT", "SCAT") for sc in codes_to_run):
            return JsonResponse(
                {
                    "status": "error",
                    "message": _(
                        "Upload the project or output archive through the Submit page."
                    ),
                },
                status=400,
            )
        if any(sc.language_id not in usable_language_ids for sc in codes_to_run):
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("No judge is available for this problem."),
                },
                status=400,
            )

        # Per-user limit across all problems
        pending_count = Submission.objects.filter(
            user=request.profile,
            status__in=("QU", "P", "G"),
            id__in=ProblemSolutionCode.objects.exclude(
                last_submission=None
            ).values_list("last_submission_id", flat=True),
        ).count()
        if pending_count >= MAX_PENDING_SOLUTION_RUNS:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("Too many pending solution code runs."),
                },
                status=429,
            )

        submission_ids = []
        package = solution_package_identity(problem)
        for sc in codes_to_run:
            sub = Submission.objects.create(
                user=request.profile,
                problem=problem,
                language=sc.language,
                execution_hash=solution_execution_hash(
                    problem, sc.source_code, sc.language_id, package=package
                ),
            )
            SubmissionSource.objects.create(submission=sub, source=sc.source_code)
            sc.last_submission = sub
            sc.save(update_fields=["last_submission"])
            sub.judge(rejudge=False, batch_rejudge=True)
            submission_ids.append(sub.id)

        return JsonResponse({"status": "ok", "submission_ids": submission_ids})


class ProblemSolutionCodesRunOneView(ProblemManagerMixin, View):
    def post(self, request, *args, **kwargs):
        problem = self.get_object()
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse(
                {"status": "error", "message": _("Invalid JSON.")}, status=400
            )

        order = data.get("order")
        if order is None or not isinstance(order, int) or order < 0:
            return JsonResponse(
                {"status": "error", "message": _("Invalid order.")}, status=400
            )

        try:
            sc = ProblemSolutionCode.objects.select_related(
                "language", "last_submission"
            ).get(problem=problem, order=order)
        except ProblemSolutionCode.DoesNotExist:
            return JsonResponse(
                {"status": "error", "message": _("Solution code not found.")},
                status=404,
            )
        except ProblemSolutionCode.MultipleObjectsReturned:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("Duplicate order found. Please save and retry."),
                },
                status=409,
            )

        if sc.language.key in ("OUTPUT", "SCAT"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": _(
                        "Upload the project or output archive through the Submit page."
                    ),
                },
                status=400,
            )
        if not problem.usable_languages.filter(id=sc.language_id).exists():
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("No judge is available for this problem."),
                },
                status=400,
            )

        # Block if this code is already being judged
        if sc.last_submission and sc.last_submission.status in ("QU", "P", "G"):
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("This code is already being judged."),
                },
                status=409,
            )

        # Per-user limit
        pending_count = Submission.objects.filter(
            user=request.profile,
            status__in=("QU", "P", "G"),
            id__in=ProblemSolutionCode.objects.exclude(
                last_submission=None
            ).values_list("last_submission_id", flat=True),
        ).count()
        if pending_count >= MAX_PENDING_SOLUTION_RUNS:
            return JsonResponse(
                {
                    "status": "error",
                    "message": _("Too many pending solution code runs."),
                },
                status=429,
            )

        sub = Submission.objects.create(
            user=request.profile,
            problem=problem,
            language=sc.language,
            execution_hash=solution_execution_hash(
                problem, sc.source_code, sc.language_id
            ),
        )
        SubmissionSource.objects.create(submission=sub, source=sc.source_code)
        sc.last_submission = sub
        sc.save(update_fields=["last_submission"])
        sub.judge(rejudge=False, batch_rejudge=True)

        return JsonResponse({"status": "ok", "submission_ids": [sub.id]})


class ProblemSolutionCodesStatusView(ProblemManagerMixin, View):
    def get(self, request, *args, **kwargs):
        problem = self.get_object()
        codes = (
            ProblemSolutionCode.objects.filter(problem=problem)
            .select_related("last_submission", "language")
            .order_by("order")
        )

        all_graded = True
        results = []
        package = solution_package_identity(problem)
        for sc in codes:
            sub = sc.last_submission
            if sub is None:
                results.append(
                    {
                        "order": sc.order,
                        "name": sc.name,
                        "expected": sc.expected_result,
                        "language": sc.language.name,
                        "status": None,
                        "result": None,
                        "is_graded": False,
                        "match": None,
                        "submission_id": None,
                        "case_points": 0,
                        "case_total": 0,
                        "time": None,
                        "memory": None,
                    }
                )
                # Don't set all_graded = False for codes that were never run
                continue

            # Terminal failures must stop polling too; they are not successful
            # execution evidence, but they are no longer pending judge work.
            is_graded = sub.status in ("D", "CE", "IE", "AB")
            if not is_graded:
                all_graded = False

            # Determine match
            match = None
            is_stale = not solution_result_current(problem, sc, sub, package=package)
            if is_graded and sub.result and not is_stale:
                match = sub.result == sc.expected_result

            results.append(
                {
                    "order": sc.order,
                    "name": sc.name,
                    "expected": sc.expected_result,
                    "language": sc.language.name,
                    "status": sub.status,
                    "result": sub.result,
                    "is_graded": is_graded,
                    "is_stale": is_stale,
                    "match": match,
                    "submission_id": sub.id,
                    "case_points": sub.case_points,
                    "case_total": sub.case_total,
                    "time": sub.time,
                    "memory": sub.memory,
                }
            )

        return JsonResponse({"all_graded": all_graded, "results": results})


class ProblemSolutionCodesGenerateView(ProblemManagerMixin, View):
    def post(self, request, *args, **kwargs):
        if not can_use_ai_features(request.user):
            return JsonResponse(
                {"status": "error", "message": _("AI feature permission required.")},
                status=403,
            )

        problem = self.get_object()

        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            body = {}

        model_id = body.get("model_id", "")
        instructions = body.get("instructions", "")
        include_reference = body.get("include_reference", False)

        task = generate_solution_codes_task.delay(
            problem.id,
            model_id=model_id,
            instructions=instructions,
            include_reference=include_reference,
            user_id=request.user.id,
        )
        return JsonResponse({"status": "ok", "task_id": task.id})


class ProblemSolutionCodesGenerateStatusView(ProblemManagerMixin, View):
    def get(self, request, *args, **kwargs):
        if not can_use_ai_features(request.user):
            return JsonResponse(
                {"status": "error", "message": _("AI feature permission required.")},
                status=403,
            )

        self.get_object()  # permission check
        task_id = request.GET.get("id")
        if not task_id:
            return JsonResponse(
                {"status": "error", "message": _("Missing task ID.")},
                status=400,
            )

        result = AsyncResult(task_id)

        if result.state == "PENDING":
            return JsonResponse({"code": "PENDING"})
        elif result.state == "SUCCESS":
            data = result.result or {}
            return JsonResponse(
                {
                    "code": "SUCCESS",
                    "success": data.get("success", False),
                    "count": data.get("count", 0),
                    "error": data.get("error"),
                }
            )
        elif result.state == "FAILURE":
            return JsonResponse(
                {
                    "code": "FAILURE",
                    "error": str(result.result) if result.result else "Unknown error",
                }
            )
        else:
            return JsonResponse({"code": result.state})
