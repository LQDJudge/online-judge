"""
Views for AI-powered problem package import.
Handles zip upload, Celery task dispatch, status polling, and per-field Apply.
"""

import json
import logging
import os
import re
import uuid
import zipfile

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db.models import Max, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic.base import TemplateResponseMixin
from django.views.generic.detail import SingleObjectMixin

from agent.importing import create_import_run
from agent.import_cache import latest_import_run_id
from agent.models import AgentRun
from judge.package_import.storage import (
    create_result_directory,
    validate_result_directory,
)

from judge.models import (
    CHECKERS,
    CSV_CHECKER_KEYS,
    Language,
    Problem,
    ProblemAttachment,
    ProblemData,
    ProblemSolutionCode,
    ProblemTestCase,
)
from judge.package_import.kaggle_bootstrap import bootstrap as kaggle_bootstrap
from judge.package_import.test_structure import (
    materialize_test_structure,
)
from judge.tasks.package_import import package_import_task
from judge.utils.problem_data import ProblemDataCompiler, ProblemDataError
from judge.views.problem import ProblemMixin, TitleMixin

logger = logging.getLogger(__name__)

# Shared agent upload limit: 100 MiB
MAX_UPLOAD_SIZE = 100 * 1024 * 1024

# Allowed image extensions for upload
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}


def _validate_path_in_dir(base_dir, filename):
    """
    Validate that a filename resolves to a path inside base_dir.
    Prevents path traversal attacks via ../ or symlinks.
    Returns the validated real path, or raises ValueError.
    """
    real_base = os.path.realpath(base_dir)
    joined = os.path.join(base_dir, filename)
    real_path = os.path.realpath(joined)
    if not real_path.startswith(real_base + os.sep) and real_path != real_base:
        raise ValueError("Invalid file path")
    return real_path


def _validate_save_dir(save_dir, user_id, problem_code):
    if not save_dir:
        raise ValueError("Missing save_dir")
    return validate_result_directory(save_dir, user_id, problem_code)


def _get_importable_problem_or_404(user, code):
    if not user.is_superuser:
        raise Http404()
    return Problem.objects.get(code=code)


class PackageImportView(
    ProblemMixin,
    TitleMixin,
    TemplateResponseMixin,
    SingleObjectMixin,
    View,
):
    """Main Import tab page — shows upload area or import results."""

    template_name = "problem/import.html"

    @method_decorator(login_required)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get_title(self):
        return _("Import Package - {0}").format(self.object.name)

    def has_permission(self):
        try:
            self.object = _get_importable_problem_or_404(
                self.request.user, self.kwargs["problem"]
            )
        except (Problem.DoesNotExist, Http404):
            return False
        return True

    def get(self, request, *args, **kwargs):
        if not self.has_permission():
            raise Http404()

        # Check for a previous import task result in cache

        last_task_id = latest_import_run_id(request.user.id, self.object.code)

        return self.render_to_response(
            {
                "problem": self.object,
                "title": self.get_title(),
                "content_title": mark_safe(
                    _("Import Package for %s")
                    % (
                        '<a href="%s">%s</a>'
                        % (
                            self.object.get_absolute_url(),
                            escape(self.object.name),
                        )
                    )
                ),
                "max_upload_size": MAX_UPLOAD_SIZE,
                "last_task_id": last_task_id or "",
                "can_run_import_agent": request.user.is_superuser
                and settings.AGENT_ENABLED,
            }
        )


class PackageImportUploadView(View):
    """API endpoint: receives zip upload (→ AI Celery task) or labeled CSV with
    `mode=kaggle_bootstrap` (→ sync split + scaffold).

    Returns either {task_id} (zip path) or {result: <import_result>} (csv path).
    """

    def post(self, request, problem):
        if not request.user.is_superuser:
            return JsonResponse({"error": "Permission denied"}, status=403)
        try:
            problem_obj = _get_importable_problem_or_404(request.user, problem)
        except (Problem.DoesNotExist, Http404):
            raise Http404()

        mode = (request.POST.get("mode") or "ai").strip()
        upload = request.FILES.get("package_file")
        if not upload:
            return JsonResponse({"error": "No file uploaded"}, status=400)
        if upload.size > MAX_UPLOAD_SIZE:
            size_mb = upload.size // (1024 * 1024)
            max_mb = MAX_UPLOAD_SIZE // (1024 * 1024)
            return JsonResponse(
                {
                    "error": _(
                        "Package too large (%(size)s MB, maximum %(max)s MB). "
                        "Large packages usually exceed the limit because of the "
                        "test-data folder. Remove it, re-zip the rest (statement, "
                        "checker, solutions) and import that, then upload the test "
                        "data on the Problem Data page."
                    )
                    % {"size": size_mb, "max": max_mb}
                },
                status=400,
            )

        if mode == "kaggle_bootstrap":
            return self._kaggle_bootstrap(request, upload)

        if not upload.name.endswith(".zip"):
            return JsonResponse({"error": "File must be a .zip"}, status=400)

        upload.seek(0)
        # Validate it's a valid zip (fix #5: use context manager)
        try:
            with zipfile.ZipFile(upload):
                pass
            upload.seek(0)
        except zipfile.BadZipFile:
            return JsonResponse({"error": "Invalid zip file"}, status=400)

        if not request.user.is_superuser:
            return JsonResponse(
                {"error": _("Only active administrators can run the agent")}, status=403
            )
        if not settings.AGENT_ENABLED:
            return JsonResponse(
                {
                    "error": _(
                        "Agent is disabled; configure its dedicated Docker worker first"
                    )
                },
                status=503,
            )
        hint = (request.POST.get("hint") or "").strip()[:1000]
        try:
            run = create_import_run(request.user, problem_obj, upload, hint)
            try:
                package_import_task.apply_async(
                    args=[str(run.id)], task_id=str(run.id), queue=settings.AGENT_QUEUE
                )
            except Exception:
                logger.exception(
                    "Import dispatch failed; durable queue will retry %s", run.id
                )
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=400)
        return JsonResponse(
            {"success": True, "task_id": str(run.id), "goal_id": run.goal_id}
        )

    def _kaggle_bootstrap(self, request, upload):

        metric = (request.POST.get("metric") or "csv_rmse").strip()
        try:
            train_ratio = float(request.POST.get("train_ratio") or "0.8")
        except ValueError:
            return JsonResponse({"error": "train_ratio must be a number."}, status=400)
        id_column = (request.POST.get("id_column") or "").strip()
        label_column = (request.POST.get("label_column") or "").strip()
        has_header = (request.POST.get("has_header") or "true").lower() not in (
            "false",
            "0",
            "no",
        )
        notes = (request.POST.get("notes") or "").strip()[:500]

        try:
            save_dir, saved_files, summary = kaggle_bootstrap(
                csv_blob=upload.read(),
                metric=metric,
                train_ratio=train_ratio,
                id_column=id_column,
                label_column=label_column,
                has_header=has_header,
                notes=notes,
                save_dir=str(
                    create_result_directory(request.user.id, self.kwargs["problem"])
                ),
            )
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)
        except Exception as e:
            logger.error("Kaggle bootstrap failed: %s", e, exc_info=True)
            return JsonResponse({"error": "Bootstrap failed."}, status=500)

        files = {}
        for f in saved_files:
            name = f["name"]
            if name == "summary.json":
                continue
            if name == "testdata.zip":
                files["testdata"] = f
            elif name in ("train.csv", "test_input.csv", "sample_submission.csv"):
                files.setdefault("attachments", []).append(f)

        return JsonResponse(
            {
                "success": True,
                "result": {
                    "summary": summary,
                    "files": files,
                    "save_dir": save_dir,
                    "all_files": saved_files,
                },
            }
        )


class PackageImportFileView(View):
    """API endpoint: read a file from the import temp dir for preview."""

    def get(self, request, problem):
        if not request.user.is_superuser:
            return JsonResponse({"error": "Permission denied"}, status=403)
        try:
            _get_importable_problem_or_404(request.user, problem)
        except (Problem.DoesNotExist, Http404):
            raise Http404()

        file_path = request.GET.get("path", "")
        try:
            directory = _validate_save_dir(
                os.path.dirname(file_path), request.user.id, problem
            )
            real_path = _validate_path_in_dir(directory, os.path.basename(file_path))
        except (ValueError, TypeError):
            return JsonResponse({"error": _("Invalid import file path")}, status=400)

        if not os.path.exists(real_path):
            return JsonResponse({"error": "File not found"}, status=404)

        try:
            with open(real_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read(100000)  # Max 100KB preview
            return HttpResponse(content, content_type="text/plain; charset=utf-8")
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)


class PackageImportApplyView(View):
    """API endpoint: applies a single imported field to the problem."""

    def post(self, request, problem):
        if not request.user.is_superuser:
            return JsonResponse({"error": "Permission denied"}, status=403)
        try:
            problem_obj = _get_importable_problem_or_404(request.user, problem)
        except (Problem.DoesNotExist, Http404):
            raise Http404()

        field = request.POST.get("field")
        save_dir = request.POST.get("save_dir")

        # Fix #3: validate save_dir with realpath to prevent symlink bypass
        try:
            save_dir = _validate_save_dir(save_dir, request.user.id, problem)
        except ValueError as e:
            return JsonResponse({"error": str(e)}, status=400)

        try:
            result = self._apply_field(
                problem_obj, field, save_dir, request.POST, request.user
            )
            return JsonResponse({"success": True, "message": result})
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=400)
        except Exception as e:
            logger.error("Apply error for %s/%s: %s", problem, field, e, exc_info=True)
            return JsonResponse({"error": str(e)}, status=500)

    def _apply_field(self, problem, field, save_dir, post_data, user=None):
        """Apply a single field from the import result to the problem."""

        if field == "description":
            return self._apply_description(problem, save_dir, user)
        elif field == "time_limit":
            return self._apply_time_limit(problem, post_data)
        elif field == "memory_limit":
            return self._apply_memory_limit(problem, post_data)
        elif field == "testdata":
            return self._apply_testdata(problem, save_dir)
        elif field == "checker":
            return self._apply_checker(problem, save_dir)
        elif field == "generator":
            return self._apply_generator(problem, save_dir)
        elif field == "generator_script":
            return self._apply_generator_script(problem, save_dir)
        elif field == "interactive":
            return self._apply_interactive(problem, save_dir)
        elif field == "output_only":
            return self._apply_output_only(problem, post_data, save_dir)
        elif field == "csv_checker":
            return self._apply_csv_checker(problem, post_data)
        elif field.startswith("attachment_"):
            return self._apply_attachment(problem, save_dir, field, post_data, user)
        elif field.startswith("solution_"):
            return self._apply_solution(problem, save_dir, field, post_data)
        else:
            raise ValueError(f"Unknown field: {field}")

    def _read_summary(self, save_dir):
        """Read the parsed summary.json from the import temp dir (or {} if absent)."""
        summary_path = os.path.join(save_dir, "summary.json")
        if not os.path.exists(summary_path):
            return {}
        try:
            with open(summary_path, encoding="utf-8") as f:
                return json.load(f) or {}
        except (OSError, ValueError):
            return {}

    def _apply_description(self, problem, save_dir, user=None):
        path = _validate_path_in_dir(save_dir, "description.md")
        if not os.path.exists(path):
            raise FileNotFoundError("description.md not found")
        with open(path, "r", encoding="utf-8") as f:
            description = f.read()

        # Upload images and update references in description
        image_count = 0

        def replace_image_ref(match):
            nonlocal image_count
            alt_text = match.group(1)
            img_ref = match.group(2)

            # Skip if already a full URL
            if img_ref.startswith(("http://", "https://", "/")):
                return match.group(0)

            # Fix #2: sanitize image filename
            img_name = os.path.basename(img_ref)
            # Validate extension
            ext = os.path.splitext(img_name)[1].lower()
            if ext not in ALLOWED_IMAGE_EXTENSIONS:
                return match.group(0)

            # Validate path stays inside save_dir
            try:
                img_path = _validate_path_in_dir(save_dir, img_name)
            except ValueError:
                return match.group(0)

            if not os.path.exists(img_path):
                return match.group(0)

            # Upload to user's upload directory
            username = user.username if user else "import"
            # Sanitize filename: keep only alphanumeric, dash, underscore, dot
            safe_name = re.sub(r"[^\w.\-]", "_", img_name)
            upload_dir = f"user_uploads/{username}"
            dest_path = f"{upload_dir}/import/{uuid.uuid4().hex}/{safe_name}"

            with open(img_path, "rb") as img_f:
                saved_path = default_storage.save(dest_path, ContentFile(img_f.read()))

            img_url = default_storage.url(saved_path)
            image_count += 1
            return f"![{alt_text}]({img_url})"

        description = re.sub(
            r"!\[([^\]]*)\]\(([^)]+)\)", replace_image_ref, description
        )

        problem.description = description
        problem.save(update_fields=["description"])

        msg = "Description updated"
        if image_count:
            msg += f" ({image_count} image{'s' if image_count > 1 else ''} uploaded)"
        return msg

    def _apply_time_limit(self, problem, post_data):
        # Fix #7: validate time limit bounds
        try:
            value = float(post_data.get("value", 1.0))
        except (ValueError, TypeError):
            raise ValueError("Invalid time limit value")
        min_tl = getattr(settings, "DMOJ_PROBLEM_MIN_TIME_LIMIT", 0)
        max_tl = getattr(settings, "DMOJ_PROBLEM_MAX_TIME_LIMIT", 60)
        value = max(min_tl, min(value, max_tl))
        problem.time_limit = value
        problem.save(update_fields=["time_limit"])
        return f"Time limit set to {value}s"

    def _apply_memory_limit(self, problem, post_data):
        # Fix #7: validate memory limit bounds
        try:
            value_mb = int(post_data.get("value", 256))
        except (ValueError, TypeError):
            raise ValueError("Invalid memory limit value")
        max_kb = getattr(settings, "DMOJ_PROBLEM_MAX_MEMORY_LIMIT", 1048576)
        min_kb = getattr(settings, "DMOJ_PROBLEM_MIN_MEMORY_LIMIT", 0)
        value_kb = max(min_kb, min(value_mb * 1024, max_kb))
        problem.memory_limit = value_kb
        problem.save(update_fields=["memory_limit"])
        actual_mb = value_kb // 1024
        msg = f"Memory limit set to {actual_mb} MB"
        if value_mb * 1024 > max_kb:
            msg += f" (capped from {value_mb} MB)"
        return msg

    def _apply_testdata(self, problem, save_dir):
        path = _validate_path_in_dir(save_dir, "testdata.zip")
        if not os.path.exists(path):
            raise FileNotFoundError("testdata.zip not found")
        data, _created = ProblemData.objects.get_or_create(problem=problem)
        with open(path, "rb") as f:
            data.zipfile.save("testdata.zip", ContentFile(f.read()))
        data.save()

        summary = self._read_summary(save_dir)

        # If this came from the Kaggle bootstrap, create the single output-only
        # test case row and regenerate init.yml (dedicated path).
        if summary.get("format") == "kaggle_bootstrap":
            self._setup_kaggle_test_case(problem, summary)
            return "Test data uploaded; test case created and init.yml regenerated."

        # Otherwise materialize the AI-detected test structure (flat cases or
        # subtask batches) into ProblemTestCase rows and regenerate init.yml so
        # the problem is immediately gradable. `path` is the local zip copy.
        try:
            return materialize_test_structure(
                problem, summary.get("test_structure"), path
            )
        except ProblemDataError as e:
            logger.warning(
                "Test structure materialization failed for %s: %s",
                problem.code,
                e.message,
            )
            return (
                "Test data uploaded, but automatic test-case setup failed (%s). "
                "Please configure test cases on the problem data page." % e.message
            )

    def _setup_kaggle_test_case(self, problem, summary):
        problem.cases.all().delete()
        ProblemTestCase.objects.create(
            dataset=problem,
            order=0,
            type="C",
            input_file="1.in",
            output_file="test_answer.csv",
            points=100,
            is_pretest=True,
        )
        data = problem.data_files
        ProblemDataCompiler.generate(
            problem,
            data,
            list(problem.cases.order_by("order")),
            ["1.in", "test_answer.csv"],
        )

    # Checker keys that ship a C++ source stored on `custom_checker_cpp`.
    _CPP_CHECKER_KEYS = ("customcpp", "testlib", "testlibcms")

    def _apply_checker(self, problem, save_dir):
        """Apply the checker chosen by the AI import.

        Reads `summary.json`'s `checker` block to decide the checker type:
        a built-in (standard/floats/...) needs no file; testlib/testlibcms/customcpp
        ship a checker.cpp. Falls back to the legacy behavior (treat checker.cpp
        as customcpp) when no key is given.
        """
        summary = self._read_summary(save_dir)
        checker = summary.get("checker") or {}
        key = checker.get("key")
        valid_keys = dict(CHECKERS)

        # Legacy fallback: older imports emitted only a checker.cpp file.
        if not key:
            key = "customcpp"
        if key not in valid_keys:
            raise ValueError(f"Unknown checker key: {key}")
        if key == "custom":
            raise ValueError(
                _(
                    "Python checkers are no longer supported for imports. "
                    "Use a C++ checker, Testlib, or a built-in checker."
                )
            )

        data, _created = ProblemData.objects.get_or_create(problem=problem)

        if key in self._CPP_CHECKER_KEYS:
            path = _validate_path_in_dir(save_dir, "checker.cpp")
            if not os.path.exists(path):
                raise FileNotFoundError("checker.cpp not found")
            with open(path, "rb") as f:
                data.custom_checker_cpp.save("checker.cpp", ContentFile(f.read()))
            data.checker = key
            data.checker_args = ""
            data.save()
            return f"Checker uploaded (type: {key})"

        if key in ("interact", "interacttl"):
            # Interactive judges are also exposed via the dedicated `interactive`
            # field; honor it here too if the checker block names one.
            path = _validate_path_in_dir(save_dir, "interactive.cpp")
            if not os.path.exists(path):
                raise FileNotFoundError("interactive.cpp not found")
            with open(path, "rb") as f:
                data.interactive_judge.save("interactive.cpp", ContentFile(f.read()))
            data.checker = key
            data.checker_args = ""
            data.save()
            return f"Interactive judge uploaded (type: {key})"

        # Built-in checker — no file, optional args (e.g. float precision).
        args = checker.get("args") or {}
        data.checker = key
        data.checker_args = json.dumps(args) if args else ""
        data.save(update_fields=["checker", "checker_args"])
        msg = f"Checker set to {key}"
        if args:
            msg += f" with args {args}"
        return msg

    def _apply_generator(self, problem, save_dir):
        path = _validate_path_in_dir(save_dir, "generator.cpp")
        if not os.path.exists(path):
            raise FileNotFoundError("generator.cpp not found")
        data, _created = ProblemData.objects.get_or_create(problem=problem)
        with open(path, "rb") as f:
            data.generator.save("generator.cpp", ContentFile(f.read()))
        data.save()
        return "Generator uploaded"

    def _apply_generator_script(self, problem, save_dir):
        path = _validate_path_in_dir(save_dir, "generator_script.txt")
        if not os.path.exists(path):
            raise FileNotFoundError("generator_script.txt not found")
        data, _created = ProblemData.objects.get_or_create(problem=problem)
        with open(path, "r", encoding="utf-8") as f:
            data.generator_script = f.read()
        data.save(update_fields=["generator_script"])
        return "Generator script updated"

    def _apply_interactive(self, problem, save_dir):
        path = _validate_path_in_dir(save_dir, "interactive.cpp")
        if not os.path.exists(path):
            raise FileNotFoundError("interactive.cpp not found")
        data, _created = ProblemData.objects.get_or_create(problem=problem)
        with open(path, "rb") as f:
            data.interactive_judge.save("interactive.cpp", ContentFile(f.read()))
        key = (self._read_summary(save_dir).get("checker") or {}).get("key", "interact")
        data.checker = key if key in ("interact", "interacttl") else "interact"
        data.save()
        return _("Interactive judge uploaded (type: %(type)s)") % {"type": data.checker}

    def _apply_output_only(self, problem, post_data, save_dir=None):
        flag = (post_data.get("value", "true") or "true").lower() not in (
            "false",
            "0",
            "no",
        )
        data, _created = ProblemData.objects.get_or_create(problem=problem)
        data.output_only = bool(flag)
        update_fields = ["output_only"]
        extras = []

        # Pull binary_data / output_zip_size_mb from summary.json when present.
        # These are correctness-critical for output-only problems: binary_data
        # stops the judge normalizing newlines in .npz/.npy/image answers, and
        # output_zip_size_mb lifts the 1 MB submission-size cap (max 20 MB).
        summary = self._read_summary(save_dir) if save_dir else {}
        if summary.get("binary_data") is True:
            data.binary_data = True
            update_fields.append("binary_data")
            extras.append("binary_data=True")
        oz = summary.get("output_zip_size_mb")
        # Accept int or float (LLM may emit 15 or 15.0); reject bool (int subclass).
        if isinstance(oz, (int, float)) and not isinstance(oz, bool) and oz > 0:
            data.output_zip_size_mb = min(int(oz), 20)
            update_fields.append("output_zip_size_mb")
            extras.append(f"output_zip_size_mb={data.output_zip_size_mb}")

        data.save(update_fields=update_fields)
        msg = f"output_only set to {bool(flag)}"
        if extras:
            msg += " (" + ", ".join(extras) + ")"
        return msg

    def _apply_csv_checker(self, problem, post_data):
        metric = (post_data.get("metric") or "").strip()
        if metric not in CSV_CHECKER_KEYS:
            raise ValueError(f"Unknown CSV metric '{metric}'.")
        args = {
            "id_column": (post_data.get("id_column") or "").strip(),
            "label_column": (post_data.get("label_column") or "").strip(),
            "has_header": (post_data.get("has_header") or "true").lower()
            not in ("false", "0", "no"),
        }
        baseline = (post_data.get("baseline") or "").strip()
        if baseline:
            try:
                bv = float(baseline)
                if bv > 0:
                    args["baseline"] = bv
            except ValueError:
                pass
        data, _created = ProblemData.objects.get_or_create(problem=problem)
        data.checker = metric
        data.checker_args = json.dumps(args)
        data.save(update_fields=["checker", "checker_args"])
        return f"Checker set to {metric} with args {args}"

    def _apply_attachment(self, problem, save_dir, field, post_data, user=None):

        filename = (post_data.get("filename") or "").strip()
        if not filename:
            raise ValueError("filename is required")
        path = _validate_path_in_dir(save_dir, filename)
        if not os.path.exists(path):
            raise FileNotFoundError(f"{filename} not found in import")

        description = (post_data.get("description") or "").strip()[:255]
        next_order = (problem.attachments.aggregate(m=Max("order"))["m"] or 0) + 1

        with open(path, "rb") as f:
            content = f.read()
        att = ProblemAttachment(
            problem=problem, description=description, order=next_order
        )
        att.file.save(os.path.basename(filename), ContentFile(content), save=False)
        att.save()
        return f"Attachment '{filename}' uploaded ({len(content)} bytes)"

    def _apply_solution(self, problem, save_dir, field, post_data):

        filename = post_data.get("filename", "")
        if not filename:
            raise ValueError("Missing solution filename")

        # Fix #1: validate path stays inside save_dir
        path = _validate_path_in_dir(save_dir, filename)
        if not os.path.exists(path):
            raise FileNotFoundError(f"{filename} not found")

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            source_code = f.read()

        # Determine language from extension
        ext = os.path.splitext(filename)[1].lower()
        preferred = {
            ".cpp": ("CPP17", "CPP20", "CPP14", "CPP11"),
            ".cc": ("CPP17", "CPP20", "CPP14", "CPP11"),
            ".c": ("C", "C11", "C99"),
            ".java": ("JAVA17", "JAVA21", "JAVA11", "JAVA8", "JAVA"),
            ".py": ("PY3", "PYPY3"),
            ".py3": ("PY3", "PYPY3"),
            ".py2": ("PY2", "PYPY"),
            ".rb": ("RUBY",),
            ".rs": ("RUST",),
            ".go": ("GO",),
            ".kt": ("KOTLIN",),
        }.get(ext, ())
        extension = "cpp" if ext == ".cc" else ext.lstrip(".")
        candidates = list(
            Language.objects.filter(Q(key__in=preferred) | Q(extension=extension))
        )
        by_key = {language.key: language for language in candidates}
        language = next((by_key[key] for key in preferred if key in by_key), None)
        if language is None and candidates:
            language = candidates[0]
        if language is None:
            raise ValueError(
                _("No configured language supports %(filename)s")
                % {"filename": filename}
            )

        # Determine expected result from filename (sol_ac_name.cpp → AC).
        # Note: there is no PARTIAL verdict on the site — a partially-correct
        # solution earns partial points but its status is a failing verdict,
        # usually WA (or TLE if slow). So map "partial" to WA, never AC.
        expected_result = "AC"
        name_lower = filename.lower()
        if "_wa_" in name_lower or name_lower.startswith("sol_wa"):
            expected_result = "WA"
        elif "_partial_" in name_lower or name_lower.startswith("sol_partial"):
            expected_result = "WA"
        elif "_tle_" in name_lower or name_lower.startswith("sol_tle"):
            expected_result = "TLE"
        elif "_mle_" in name_lower or name_lower.startswith("sol_mle"):
            expected_result = "MLE"
        elif "_rte_" in name_lower or name_lower.startswith("sol_rte"):
            expected_result = "RTE"

        # Get next order
        last_order = (
            ProblemSolutionCode.objects.filter(problem=problem)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
        ) or 0

        ProblemSolutionCode.objects.create(
            problem=problem,
            order=last_order + 1,
            name=filename,
            source_code=source_code,
            language=language,
            expected_result=expected_result,
        )
        return f"Solution '{filename}' added ({expected_result})"


class PackageImportStatusView(View):
    def get(self, request, problem):
        if not request.user.is_authenticated or not request.user.is_superuser:
            return JsonResponse({"error": _("Permission denied")}, status=403)
        try:
            run_id = uuid.UUID(request.GET.get("id", ""))
        except (ValueError, TypeError):
            raise Http404()
        run = get_object_or_404(
            AgentRun.objects.select_related("goal").filter(
                goal__owner=request.user, purpose="package_import"
            ),
            id=run_id,
        )
        if (
            run.result.get("package_import_target") != problem
            or run.goal.state == "deleted"
        ):
            raise Http404()
        result = run.result.get("package_import")
        if result is not None:
            return JsonResponse({"code": "SUCCESS", **result})
        if run.status in ("failed", "cancelled", "timed_out"):
            return JsonResponse(
                {
                    "code": "SUCCESS",
                    "success": False,
                    "error": run.error or _("Package import did not finish"),
                }
            )
        return JsonResponse(
            {"code": "STARTED" if run.status in ("running", "succeeded") else "PENDING"}
        )
