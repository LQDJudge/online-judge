import re
import secrets
from operator import attrgetter
import pyotp
import time
import datetime

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.validators import RegexValidator
from django.forms import (
    CharField,
    ChoiceField,
    Form,
    ModelForm,
    modelformset_factory,
    BaseModelFormSet,
    FileField,
)
from django.core.files.uploadedfile import UploadedFile
from django.utils.html import format_html
from django.forms.utils import flatatt
from django.urls import reverse_lazy, reverse
from django.utils.translation import gettext_lazy as _
from django.utils import timezone

from django_ace import AceWidget
from judge.comment_settings import CommentSettingsForm
from judge.models import (
    Contest,
    Language,
    LanguageLimit,
    LanguageTemplate,
    Organization,
    PrivateMessage,
    Problem,
    ProblemAttachment,
    ProblemPointsVote,
    ProblemTestCase,
    ProblemTranslation,
    Profile,
    Solution,
    Submission,
    BlogPost,
    ContestProblem,
    ProfileInfo,
    Course,
)
from judge import contest_format
from judge.auto_review.artifact_readers import output_source_filename

from judge.widgets import (
    HeavyPreviewPageDownWidget,
    PagedownWidget,
    Select2MultipleWidget,
    Select2Widget,
    HeavySelect2MultipleWidget,
    HeavySelect2Widget,
    Select2MultipleWidget,
    DateTimePickerWidget,
    DatePickerWidget,
)
from judge.widgets.direct_upload import (
    DirectUploadImageWidget,
    DirectUploadPDFWidget,
    DirectUploadFormMixin,
)
from judge.utils.formsets import active_formset_forms
from judge.utils.turnstile import TurnstileField, is_turnstile_configured

MAX_CONTEST_PROBLEMS = 100
MAX_CONTEST_QUIZZES = 100


class HTMLDisplayWidget(forms.Widget):
    """Widget that displays HTML content without escaping"""

    def __init__(self, attrs=None):
        default_attrs = {"readonly": "readonly", "style": "width: 100%"}
        if attrs:
            default_attrs.update(attrs)
        super().__init__(default_attrs)

    def render(self, name, value, attrs=None, renderer=None):
        if value is None:
            value = ""

        final_attrs = self.build_attrs(attrs, {"name": name})

        # Create a div that displays the HTML content
        return format_html(
            '<div{} style="padding: 8px; border: 1px solid #ccc; background-color: #f9f9f9; border-radius: 4px;">{}</div>',
            flatatt(final_attrs),
            value,
        )

    def value_from_datadict(self, data, files, name):
        # This widget is read-only, so return None
        return None


def fix_unicode(string, unsafe=tuple("\u202a\u202b\u202d\u202e")):
    return (
        string + (sum(k in unsafe for k in string) - string.count("\u202c")) * "\u202c"
    )


class UserForm(ModelForm):
    class Meta:
        model = User
        fields = [
            "first_name",
            "last_name",
        ]


class ProfileInfoForm(ModelForm):
    class Meta:
        model = ProfileInfo
        fields = ["tshirt_size", "date_of_birth", "address"]
        widgets = {
            "tshirt_size": Select2Widget(attrs={"style": "width:100%"}),
            "date_of_birth": DatePickerWidget,
            "address": forms.TextInput(attrs={"style": "width:100%"}),
        }


class ProfileForm(DirectUploadFormMixin, ModelForm):
    class Meta:
        model = Profile
        fields = [
            "about",
            "timezone",
            "language",
            "ace_theme",
            "profile_image",
        ]
        widgets = {
            "timezone": Select2Widget(attrs={"style": "width:200px"}),
            "language": Select2Widget(attrs={"style": "width:200px"}),
            "ace_theme": Select2Widget(attrs={"style": "width:200px"}),
            "profile_image": DirectUploadImageWidget(
                upload_to="profile_images",
                prefix="user",
            ),
        }

        if HeavyPreviewPageDownWidget is not None:
            widgets["about"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("profile_preview"),
                attrs={"style": "max-width:700px;min-width:700px;width:700px"},
            )

    def __init__(self, *args, **kwargs):
        super(ProfileForm, self).__init__(*args, **kwargs)
        self.fields["profile_image"].required = False

    def clean_profile_image(self):
        profile_image = self.cleaned_data.get("profile_image")
        if profile_image and isinstance(profile_image, UploadedFile):
            if profile_image.size > 5 * 1024 * 1024:
                raise ValidationError(
                    _("File size exceeds the maximum allowed limit of 5MB.")
                )
        return profile_image


def file_size_validator(file):
    limit = 50 * 1024 * 1024  # 50 MB (was 10 MB to support output-only CSV submissions)
    if file.size > limit:
        raise ValidationError("File too large. Size should not exceed 50MB.")


PROBLEM_ATTACHMENT_MAX_SIZE = 10 * 1024 * 1024  # 10 MB for regular users
PROBLEM_ATTACHMENT_MAX_SIZE_SUPERUSER = 100 * 1024 * 1024  # 100 MB for superusers
PROBLEM_ATTACHMENT_MAX_COUNT = 5  # max attachments for regular users
PROBLEM_ATTACHMENT_MAX_COUNT_SUPERUSER = 10  # max attachments for superusers


def attachment_size_validator(file):
    # Form-level fallback: enforce the upper bound. The view-level check
    # (attachment_upload) tightens this to 10 MB for non-superusers.
    if file.size > PROBLEM_ATTACHMENT_MAX_SIZE_SUPERUSER:
        raise ValidationError(
            _("File too large. Size should not exceed %(limit)d MB.")
            % {
                "limit": PROBLEM_ATTACHMENT_MAX_SIZE_SUPERUSER // (1024 * 1024),
            }
        )


class ProblemAttachmentForm(ModelForm):
    file = FileField(required=True, validators=[attachment_size_validator])

    class Meta:
        model = ProblemAttachment
        fields = ["file", "description", "order"]


ticket_widget = (
    forms.Textarea()
    if HeavyPreviewPageDownWidget is None
    else HeavyPreviewPageDownWidget(
        preview=reverse_lazy("ticket_preview"),
        preview_timeout=1000,
        hide_preview_button=True,
    )
)


class TicketForm(forms.Form):
    title = forms.CharField(max_length=100, label=_("Ticket title"))
    body = forms.CharField(widget=ticket_widget)

    def __init__(self, request, *args, compact=False, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)
        if compact:
            # Keep the dialog stable and avoid posting a private draft for live preview.
            self.fields["body"].widget.preview_timeout = None
        else:
            self.fields["title"].widget.attrs.update({"placeholder": _("Ticket title")})
            self.fields["body"].widget.attrs.update(
                {"placeholder": _("Issue description")}
            )

    def clean(self):
        if self.request is not None and self.request.user.is_authenticated:
            profile = self.request.profile
            if profile.mute:
                raise ValidationError(
                    _("You cannot send a ticket while your account is muted.")
                )
        return super().clean()


class TicketCommentForm(forms.Form):
    body = forms.CharField(widget=ticket_widget)


class ProblemSubmitForm(ModelForm):
    source = CharField(
        max_length=65536, widget=AceWidget(theme="twilight", no_ace_media=True)
    )
    judge = ChoiceField(choices=(), widget=forms.HiddenInput(), required=False)
    source_file = FileField(required=False, validators=[file_size_validator])

    def __init__(self, *args, judge_choices=(), request=None, problem=None, **kwargs):
        super(ProblemSubmitForm, self).__init__(*args, **kwargs)
        self.source_file_name = None
        self.request = request
        self.problem = problem
        self.fields["language"].empty_label = None
        self.fields["language"].label_from_instance = attrgetter("display_name")
        self.fields["language"].queryset = Language.objects.filter(
            judges__online=True
        ).distinct()

        if judge_choices:
            self.fields["judge"].widget = Select2Widget(
                attrs={"style": "width: 150px", "data-placeholder": _("Any judge")},
            )
            self.fields["judge"].choices = judge_choices

    def allow_url_as_source(self):
        language = self.cleaned_data.get("language")
        if language is None:
            return False
        key = language.key
        filename = self.files["source_file"].name.lower()
        if key == "OUTPUT" and self.problem.data_files.output_only:
            return filename.endswith(".zip")
        if key == "SCAT":
            return filename.endswith(".sb3")
        return False

    def clean(self):
        # Field validation may already have rejected the language or upload.
        # Do not index missing cleaned fields or write an invalid upload.
        if self._errors:
            return self.cleaned_data
        # Path A: client uploaded directly to S3 and passed us the key
        uploaded_key = self.data.get("uploaded_file_key")
        if uploaded_key:
            # Trust only keys under the expected prefix, generated by our
            # presigned flow. The token issuance endpoint is login_required +
            # rate-limited, and S3 keys are server-generated random tokens, so
            # cross-user replay requires guessing a 32-char random key.
            if not (
                uploaded_key.startswith("submissions/")
                and re.fullmatch(
                    r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,199}",
                    uploaded_key[len("submissions/") :],
                )
                and ".." not in uploaded_key[len("submissions/") :]
            ):
                raise ValidationError(_("Invalid uploaded file reference."))
            # Filename without the 'submissions/' prefix is what submission_source_file expects
            bare = uploaded_key[len("submissions/") :]
            self.cleaned_data["source"] = self.request.build_absolute_uri(
                reverse("submission_source_file", args=(bare,))
            )
            self.source_file_name = bare
            return self.cleaned_data

        # Path B: existing multipart path (unchanged)
        if "source_file" in self.files:
            if self.allow_url_as_source():
                filename = self.files["source_file"].name
                now = datetime.datetime.now()
                timestamp = str(int(time.mktime(now.timetuple())))
                self.source_file_name = (
                    timestamp + secrets.token_hex(5) + "." + filename.split(".")[-1]
                )
                # Save submission file using default_storage (works with S3 and local)
                storage_path = f"submissions/{self.source_file_name}"
                default_storage.save(storage_path, self.files["source_file"])
                self.cleaned_data["source"] = self.request.build_absolute_uri(
                    reverse("submission_source_file", args=(self.source_file_name,))
                )
            del self.files["source_file"]
        if self.cleaned_data["language"].key in ("OUTPUT", "SCAT"):
            try:
                filename = output_source_filename(self.cleaned_data.get("source", ""))
                if self.request is None:
                    raise ValueError("No canonical site origin")
                # File-based runtimes fetch this URL outside the contestant
                # sandbox. Never forward an arbitrary pasted host or redirector.
                self.cleaned_data["source"] = self.request.build_absolute_uri(
                    reverse("submission_source_file", args=(filename,))
                )
            except ValueError as error:
                raise ValidationError(
                    _("Upload the project or output archive through the Submit page.")
                ) from error
        return self.cleaned_data

    class Meta:
        model = Submission
        fields = ["language"]


class EditOrganizationForm(DirectUploadFormMixin, ModelForm):
    def _save_m2m(self):
        if self.instance.has_school():
            # Replacement of the final teacher must add successors before removal.
            self.instance.admins.add(*self.cleaned_data["admins"])
        super()._save_m2m()
        if self.instance.has_school():
            self.instance.moderators.clear()

    class Meta:
        model = Organization
        fields = [
            "name",
            "slug",
            "short_name",
            "about",
            "organization_image",
            "cover_image",
            "admins",
            "moderators",
            "is_open",
        ]
        widgets = {
            "admins": HeavySelect2MultipleWidget(data_view="profile_select2"),
            "moderators": HeavySelect2MultipleWidget(data_view="profile_select2"),
            "organization_image": DirectUploadImageWidget(
                upload_to="organization_images",
                prefix="organization",
            ),
            "cover_image": DirectUploadImageWidget(
                upload_to="organization_covers",
                prefix="cover_organization",
            ),
        }
        if HeavyPreviewPageDownWidget is not None:
            widgets["about"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("organization_preview")
            )

    def __init__(self, *args, **kwargs):
        self.org_id = kwargs.pop("org_id", 0)
        actor_profile = kwargs.get("profile")
        super(EditOrganizationForm, self).__init__(*args, **kwargs)
        self.fields["organization_image"].required = False
        self.fields["cover_image"].required = False
        for field in ["admins", "moderators"]:
            self.fields[field].widget.data_url = (
                self.fields[field].widget.get_url() + f"?org_id={self.org_id}"
            )
        if self.instance.pk and self.instance.has_school():
            self.fields.pop("is_open", None)
            self.fields.pop("moderators", None)
            if not actor_profile or not actor_profile.user.is_superuser:
                for field in ("name", "slug", "short_name"):
                    self.fields.pop(field, None)
            # Teachers need not be students; do not restrict admin selection to
            # the school roster.
            self.fields["admins"].widget.data_url = reverse("profile_select2")

    def clean_admins(self):
        admins = self.cleaned_data["admins"]
        if self.instance.pk and self.instance.has_school() and not admins:
            raise ValidationError(
                _("An official school needs at least one administrator.")
            )
        return admins

    def clean_organization_image(self):
        organization_image = self.cleaned_data.get("organization_image")
        if organization_image and isinstance(organization_image, UploadedFile):
            if organization_image.size > 5 * 1024 * 1024:
                raise ValidationError(
                    _("File size exceeds the maximum allowed limit of 5MB.")
                )
        return organization_image

    def clean_cover_image(self):
        cover_image = self.cleaned_data.get("cover_image")
        if cover_image and isinstance(cover_image, UploadedFile):
            if cover_image.size > 5 * 1024 * 1024:
                raise ValidationError(
                    _("File size exceeds the maximum allowed limit of 5MB.")
                )
        return cover_image


class AddOrganizationForm(ModelForm):
    class Meta:
        model = Organization
        fields = [
            "name",
            "slug",
            "short_name",
            "about",
            "is_open",
        ]
        widgets = {}
        if HeavyPreviewPageDownWidget is not None:
            widgets["about"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("organization_preview")
            )

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop("request", None)
        super(AddOrganizationForm, self).__init__(*args, **kwargs)

    def save(self, commit=True):
        res = super(AddOrganizationForm, self).save(commit=False)
        res.registrant = self.request.profile
        if commit:
            res.save()
        return res


class AddOrganizationContestForm(CommentSettingsForm):
    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop("request", None)
        super(AddOrganizationContestForm, self).__init__(*args, **kwargs)

    def save(self, commit=True):
        contest = super(AddOrganizationContestForm, self).save(commit=False)
        old_save_m2m = self.save_m2m

        def save_m2m():
            for i, problem in enumerate(self.cleaned_data["problems"]):
                contest_problem = ContestProblem(
                    contest=contest, problem=problem, points=100, order=i + 1
                )
                contest_problem.save()
                contest.contest_problems.add(contest_problem)
            old_save_m2m()

        self.save_m2m = save_m2m
        contest.save()
        self.save_m2m()
        return contest

    class Meta:
        model = Contest
        fields = (
            "key",
            "name",
            "start_time",
            "end_time",
            "problems",
        )
        widgets = {
            "start_time": DateTimePickerWidget(),
            "end_time": DateTimePickerWidget(),
            "problems": HeavySelect2MultipleWidget(data_view="problem_select2"),
        }


ROLE_MANAGEMENT_FIELDS = ("authors", "curators", "testers")


class AuthorManagedRoleFieldsMixin:
    role_fields = ROLE_MANAGEMENT_FIELDS
    role_error_message = _("Only authors can change authors, curators, or testers.")

    def _setup_role_fields(self):
        self.can_edit_roles = self._can_edit_roles()
        if not self.can_edit_roles:
            for field_name in self.role_fields:
                if field_name in self.fields:
                    self.fields[field_name].disabled = True

    def _can_edit_roles(self):
        user = getattr(self, "user", None)
        instance = getattr(self, "instance", None)
        if not (instance and instance.pk):
            return True
        if not (user and user.is_authenticated):
            return False
        if user.is_superuser:
            return True
        if not hasattr(user, "profile"):
            return False

        author_ids = getattr(instance, "author_ids", None)
        if author_ids is None and hasattr(instance, "get_author_ids"):
            author_ids = instance.get_author_ids()
        if author_ids is not None:
            return user.profile.id in author_ids

        return instance.authors.filter(id=user.profile.id).exists()

    def _validate_role_field_changes(self):
        if self.can_edit_roles:
            return
        changed_role_fields = [
            field_name
            for field_name in self.role_fields
            if field_name in self.changed_data
        ]
        if changed_role_fields:
            raise ValidationError(self.role_error_message)


class ContestEditForm(AuthorManagedRoleFieldsMixin, CommentSettingsForm):
    """
    Unified contest edit form. Serves all three contest types (public,
    org-private, course-private) via the general /contest/<key>/edit page.
    Admin-only fields (`is_visible`, `organizations`) are disabled for
    non-superusers so authors can edit their own contests safely without
    being able to flip visibility or move the contest between orgs.
    """

    role_error_message = _(
        "Only contest authors can change authors, curators, or testers."
    )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        self._setup_role_fields()

        if not (self.user and self.user.is_superuser):
            self.fields.pop("is_locked", None)
            self.fields["organizations"].disabled = True

            # `is_visible` rule mirrors Problem's `is_public` gating: a contest
            # scoped to an org or course is freely toggleable by editors, but
            # an unscoped (would-be site-public) draft can only be promoted
            # by a superuser. Demotion of an already-public contest stays
            # open so editors can pull it off the listing.
            is_scoped = bool(
                self.instance.pk
                and (self.instance.is_in_course or self.instance.organizations.exists())
            )
            if not is_scoped and not self.instance.is_visible:
                self.fields["is_visible"].disabled = True

        if self.user and hasattr(self.user, "profile"):
            self.fields["format_config"].widget.theme = self.user.profile.ace_theme

    def clean(self):
        cleaned_data = super().clean()
        format_name = cleaned_data.get("format_name")
        format_config = cleaned_data.get("format_config")

        if format_name and format_config:
            try:
                format_class = contest_format.formats[format_name]
                format_class.validate(format_config)
            except Exception as e:
                self.add_error("format_config", str(e))

        # Validate the complete resulting scope, including contestant removals.
        if (
            self.user
            and not self.user.is_superuser
            and self.instance
            and self.instance.pk
            and cleaned_data.get("is_visible")
        ):
            organizations = cleaned_data.get("organizations")
            contestants = cleaned_data.get("private_contestants")
            if organizations is not None and contestants is not None:
                scoped = (
                    bool(organizations)
                    or bool(contestants)
                    or self.instance.is_in_course
                )
                was_public = (
                    self.instance.is_visible
                    and not self.instance.is_private
                    and not self.instance.is_organization_private
                    and not self.instance.is_in_course
                )
                if not scoped and not was_public:
                    raise ValidationError(
                        _(
                            "Only administrators can publish a public contest. "
                            "Add it to an organization or course first."
                        )
                    )

        self._validate_role_field_changes()

        return cleaned_data

    class Meta:
        model = Contest
        fields = (
            "is_visible",
            "is_locked",
            "key",
            "name",
            "start_time",
            "end_time",
            "format_name",
            "format_config",
            "authors",
            "curators",
            "testers",
            "time_limit",
            "end_attempt_on_leave",
            "freeze_after",
            "use_clarifications",
            "hide_problem_tags",
            "public_scoreboard",
            "scoreboard_visibility",
            "run_pretests_only",
            "points_precision",
            "rate_limit",
            "description",
            "og_image",
            "logo_override_image",
            "summary",
            "organizations",
            "access_code",
            "private_contestants",
            "view_contest_scoreboard",
        )
        labels = {"is_locked": _("Lock")}
        help_texts = {
            "is_locked": _("When enabled, only superusers can edit."),
            "scoreboard_visibility": _(
                "Choose when participants can see the standings during the contest."
            ),
            "hide_problem_tags": "",
        }
        widgets = {
            "authors": HeavySelect2MultipleWidget(data_view="profile_select2"),
            "curators": HeavySelect2MultipleWidget(data_view="profile_select2"),
            "testers": HeavySelect2MultipleWidget(data_view="profile_select2"),
            "private_contestants": HeavySelect2MultipleWidget(
                data_view="profile_select2"
            ),
            "view_contest_scoreboard": HeavySelect2MultipleWidget(
                data_view="profile_select2"
            ),
            "organizations": HeavySelect2MultipleWidget(
                data_view="organization_select2"
            ),
            "description": HeavyPreviewPageDownWidget(
                preview=reverse_lazy("contest_preview")
            ),
            "start_time": DateTimePickerWidget(),
            "end_time": DateTimePickerWidget(),
            "format_name": Select2Widget(),
            "format_config": AceWidget(mode="json", width="100%", height="200px"),
            "scoreboard_visibility": Select2Widget(),
        }


# Section grouping for the unified contest edit page. Mirrors Django Admin's
# fieldsets (judge/admin/contest.py:183-244) with intentional changes:
#   - Visibility and Lock controls live together in Settings.
#   - Rating/problem_label_script/tags omitted (admin-only fields not exposed
#     to non-superuser editors).
CONTEST_EDIT_FIELD_SECTIONS = [
    (_("Basic"), ["key", "name", "authors", "curators", "testers"]),
    (
        _("Scheduling"),
        [
            "start_time",
            "end_time",
            "time_limit",
            "end_attempt_on_leave",
            "freeze_after",
        ],
    ),
    (_("Format"), ["format_name", "format_config"]),
    (
        _("Settings"),
        [
            "is_visible",
            "is_locked",
            "comment_mode",
            "use_clarifications",
            "hide_problem_tags",
            "public_scoreboard",
            "scoreboard_visibility",
            "run_pretests_only",
            "points_precision",
            "rate_limit",
        ],
    ),
    (_("Details"), ["description", "og_image", "logo_override_image", "summary"]),
    (
        _("Access"),
        [
            "organizations",
            "access_code",
            "private_contestants",
            "view_contest_scoreboard",
        ],
    ),
]


class AddOrganizationMemberForm(ModelForm):
    users = forms.ModelMultipleChoiceField(
        queryset=Profile.objects.select_related("user"),
        widget=HeavySelect2MultipleWidget(data_view="profile_select2"),
        required=False,
        label=_("Select users"),
    )
    new_users = CharField(
        max_length=32000,
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
        help_text=_(
            "Separate usernames with spaces, commas, or new lines. Maximum 200 users per batch."
        ),
        label=_("Paste usernames"),
    )
    confirmation = CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        self.organization = kwargs.pop("organization", None)
        if not self.organization:
            raise ValueError("An organization instance must be provided.")
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        names = [p.user.username for p in cleaned.get("users", [])]
        names.extend(re.split(r"[\s,]+", cleaned.get("new_users", "").strip()))
        unique = {}
        for name in names:
            if name:
                unique.setdefault(name.casefold(), name)
        if len(unique) > 200:
            raise ValidationError(_("Add at most 200 users at a time."))
        if not unique:
            raise ValidationError(_("Select users or paste usernames to add."))
        cleaned["member_usernames"] = list(unique.values())
        return cleaned

    class Meta:
        model = Organization
        fields = ()


class OrganizationBlogForm(CommentSettingsForm):
    field_order = ("title", "comment_mode")

    class Meta:
        model = BlogPost
        fields = ("title", "content", "publish_on")
        widgets = {
            "publish_on": forms.HiddenInput,
        }
        if HeavyPreviewPageDownWidget is not None:
            widgets["content"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("organization_preview")
            )

    def __init__(self, *args, **kwargs):
        super(OrganizationBlogForm, self).__init__(*args, **kwargs)
        self.fields["publish_on"].required = False
        self.fields["publish_on"].is_hidden = True

    def clean(self):
        self.cleaned_data["publish_on"] = timezone.now()
        return self.cleaned_data


BLOG_VISIBILITY_HELP = {
    "visible": _(
        "Show the post after its publication date. Organization restrictions still apply."
    ),
    "sticky": _("Pin this post above other posts in the list."),
}


class OrganizationAdminBlogForm(OrganizationBlogForm):
    field_order = ("visible", "sticky", "comment_mode")

    class Meta:
        help_texts = BLOG_VISIBILITY_HELP
        model = BlogPost
        fields = (
            "visible",
            "sticky",
            "title",
            "content",
            "publish_on",
            "organizations",
        )
        widgets = {
            "publish_on": forms.HiddenInput,
            "organizations": HeavySelect2MultipleWidget(
                data_view="organization_select2",
                attrs={"style": "width: 100%"},
            ),
        }
        if HeavyPreviewPageDownWidget is not None:
            widgets["content"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("organization_preview")
            )

    def __init__(self, *args, is_admin=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not is_admin:
            del self.fields["organizations"]


class BlogPostEditForm(CommentSettingsForm):
    field_order = ("title", "visible", "sticky", "comment_mode")

    class Meta:
        help_texts = BLOG_VISIBILITY_HELP
        model = BlogPost
        fields = (
            "title",
            "visible",
            "sticky",
            "publish_on",
            "authors",
            "organizations",
            "content",
        )
        widgets = {
            "organizations": HeavySelect2MultipleWidget(
                data_view="organization_select2",
                attrs={"style": "width: 100%"},
            ),
            "authors": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={"style": "width: 100%"},
            ),
            "publish_on": DateTimePickerWidget(),
        }
        if HeavyPreviewPageDownWidget is not None:
            widgets["content"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("blog_preview"),
            )

    def __init__(self, *args, is_admin=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._is_admin = is_admin
        # publish_on is required at the model level, but admins editing an
        # existing post may leave it blank to keep the current value, so it
        # is optional on the form and defaulted in clean().
        self.fields["publish_on"].required = False
        if not is_admin and not self.instance.visible:
            self.fields["visible"].disabled = True
            self.fields["visible"].help_text = _(
                "Only administrators can publish a hidden post."
            )
        if not is_admin:
            # Sticky, publish date, authors, and organizations are
            # admin-only controls; remove them entirely for non-admins so
            # they can neither see nor submit these fields.
            del self.fields["organizations"]
            del self.fields["sticky"]
            del self.fields["publish_on"]
            del self.fields["authors"]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("visible") and not self.instance.visible and not self._is_admin:
            raise ValidationError(_("Only administrators can publish a hidden post."))
        # Fall back to the post's existing publish date (or now for a new post)
        # when the admin leaves the field blank, since the model requires it.
        if not cleaned.get("publish_on"):
            cleaned["publish_on"] = self.instance.publish_on or timezone.now()
        return cleaned


class NewMessageForm(ModelForm):
    class Meta:
        model = PrivateMessage
        fields = ["title", "content"]
        widgets = {}
        if PagedownWidget is not None:
            widgets["content"] = PagedownWidget()


class CustomAuthenticationForm(AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super(CustomAuthenticationForm, self).__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update(
            {"placeholder": _("Username/Email")}
        )
        self.fields["password"].widget.attrs.update({"placeholder": _("Password")})

        self.has_google_auth = self._has_social_auth("GOOGLE_OAUTH2")
        self.has_facebook_auth = self._has_social_auth("FACEBOOK")
        self.has_github_auth = self._has_social_auth("GITHUB_SECURE")

        if is_turnstile_configured():
            self.fields["captcha"] = TurnstileField()

    def _has_social_auth(self, key):
        return getattr(settings, "SOCIAL_AUTH_%s_KEY" % key, None) and getattr(
            settings, "SOCIAL_AUTH_%s_SECRET" % key, None
        )


class NoAutoCompleteCharField(forms.CharField):
    def widget_attrs(self, widget):
        attrs = super(NoAutoCompleteCharField, self).widget_attrs(widget)
        attrs["autocomplete"] = "off"
        return attrs


class TOTPForm(Form):
    TOLERANCE = settings.DMOJ_TOTP_TOLERANCE_HALF_MINUTES

    totp_token = NoAutoCompleteCharField(
        validators=[
            RegexValidator(
                "^[0-9]{6}$",
                _("Two Factor Authentication tokens must be 6 decimal digits."),
            ),
        ]
    )

    def __init__(self, *args, **kwargs):
        self.totp_key = kwargs.pop("totp_key")
        super(TOTPForm, self).__init__(*args, **kwargs)

    def clean_totp_token(self):
        if not pyotp.TOTP(self.totp_key).verify(
            self.cleaned_data["totp_token"], valid_window=self.TOLERANCE
        ):
            raise ValidationError(_("Invalid Two Factor Authentication token."))


class ProblemCloneForm(Form):
    code = CharField(
        max_length=20,
        validators=[
            RegexValidator("^[a-z0-9]+$", _("Problem code must be ^[a-z0-9]+$"))
        ],
    )

    def clean_code(self):
        code = self.cleaned_data["code"]
        if Problem.objects.filter(code=code).exists():
            raise ValidationError(_("Problem with code already exists."))
        return code


class ContestCloneForm(Form):
    key = CharField(
        max_length=20,
        validators=[RegexValidator("^[a-z0-9]+$", _("Contest id must be ^[a-z0-9]+$"))],
    )

    target_type = forms.ChoiceField(
        choices=(),
        widget=forms.RadioSelect,
        required=True,
    )

    organization = forms.ChoiceField(
        choices=(),
        required=False,
        widget=Select2Widget(
            attrs={"class": "organization-field hidden-field", "style": "width: 100%"}
        ),
    )
    course = forms.ChoiceField(
        choices=(),
        required=False,
        widget=Select2Widget(
            attrs={"class": "course-field hidden-field", "style": "width: 100%"}
        ),
    )

    def __init__(
        self, *args, org_choices=(), course_choices=(), profile=None, **kwargs
    ):
        super(ContestCloneForm, self).__init__(*args, **kwargs)

        self.fields["organization"].choices = org_choices
        self.fields["organization"].widget.attrs.update(
            {
                "data-placeholder": _("Select a group"),
            }
        )

        self.fields["course"].choices = course_choices
        self.fields["course"].widget.attrs.update(
            {
                "data-placeholder": _("Select a course"),
            }
        )

        target_choices = []
        if org_choices:
            target_choices.append(("organization", _("Group")))
        if course_choices:
            target_choices.append(("course", _("Course")))

        self.fields["target_type"].choices = target_choices

        self.profile = profile

    def clean_key(self):
        key = self.cleaned_data["key"]
        if Contest.objects.filter(key=key).exists():
            raise ValidationError(_("Contest with key already exists."))
        return key

    def clean(self):
        cleaned_data = super().clean()
        target_type = cleaned_data.get("target_type")
        organization_id = cleaned_data.get("organization")
        course_id = cleaned_data.get("course")

        if target_type == "organization":
            if not organization_id:
                raise ValidationError(_("You must select a group."))
            try:
                organization = Organization.objects.get(id=organization_id)
            except Organization.DoesNotExist:
                raise ValidationError(_("Selected group doesn't exist."))
            if not organization.admins.filter(id=self.profile.id).exists():
                raise ValidationError(_("You don't have permission in this group."))
            cleaned_data["organization"] = organization

        elif target_type == "course":
            if not course_id:
                raise ValidationError(_("You must select a course."))
            try:
                course = Course.objects.get(id=course_id)
            except Course.DoesNotExist:
                raise ValidationError(_("Selected course doesn't exist."))
            if not Course.is_editable_by(course, self.profile):
                raise ValidationError(_("You don't have permission in this course."))
            cleaned_data["course"] = course

        else:
            raise ValidationError(_("Invalid target type selected."))

        return cleaned_data


class ProblemPointsVoteForm(ModelForm):
    class Meta:
        model = ProblemPointsVote
        fields = ["points"]


class ContestRowForm(ModelForm):
    """
    Single row in the unified contest problems-and-quizzes table.
    A row's `problem` and `quiz` are mutually exclusive — exactly one must
    be set. The model allows both nullable (problem nulled for quiz rows
    and vice versa), and our clean() enforces the XOR constraint.
    """

    class Meta:
        model = ContestProblem
        fields = (
            "order",
            "problem",
            "quiz",
            "points",
            "initial_ac_score",
            "partial",
            "is_pretested",
            "max_submissions",
            "hidden_subtasks",
            "is_result_hidden",
            "show_testcases",
        )
        widgets = {
            "problem": HeavySelect2Widget(
                data_view="problem_select2", attrs={"style": "width: 100%"}
            ),
            "quiz": HeavySelect2Widget(
                data_view="quiz_select2", attrs={"style": "width: 100%"}
            ),
            "points": forms.NumberInput(attrs={"style": "width: 4em"}),
            "initial_ac_score": forms.NumberInput(attrs={"style": "width: 6em"}),
            "max_submissions": forms.NumberInput(attrs={"style": "width: 4em"}),
            "hidden_subtasks": forms.TextInput(attrs={"style": "width: 5em"}),
        }

    def clean(self):
        cleaned = super().clean()
        # Skip XOR check for empty/deleted rows (no problem AND no quiz means
        # the user added a row but didn't fill it in — silently drop).
        if cleaned.get("DELETE"):
            return cleaned
        problem = cleaned.get("problem")
        quiz = cleaned.get("quiz")
        if not problem and not quiz:
            # Mark for skip on save (handled in view).
            cleaned["_empty_row"] = True
        elif problem and quiz:
            raise ValidationError(_("A row may have a problem or a quiz, not both."))
        return cleaned


class ContestRowModelFormSet(BaseModelFormSet):
    def is_valid(self):
        valid = super().is_valid()
        if not valid:
            return valid

        # Detect duplicate problems and duplicate quizzes within one save.
        seen_problems, seen_quizzes = set(), set()
        dup_problems, dup_quizzes = set(), set()
        problem_forms, quiz_forms = [], []
        for form in active_formset_forms(self):
            problem = form.cleaned_data.get("problem")
            quiz = form.cleaned_data.get("quiz")
            if problem:
                problem_forms.append(form)
                (dup_problems if problem in seen_problems else seen_problems).add(
                    problem
                )
            if quiz:
                quiz_forms.append(form)
                (dup_quizzes if quiz in seen_quizzes else seen_quizzes).add(quiz)

        if dup_problems or dup_quizzes:
            for form in self.forms:
                if not form.cleaned_data:
                    continue
                if form.cleaned_data.get("problem") in dup_problems:
                    form.add_error("problem", _("This problem is duplicated."))
                if form.cleaned_data.get("quiz") in dup_quizzes:
                    form.add_error("quiz", _("This quiz is duplicated."))
            return False
        if len(problem_forms) > MAX_CONTEST_PROBLEMS:
            problem_forms[MAX_CONTEST_PROBLEMS].add_error(
                None,
                _("A contest may contain at most %(count)d problems.")
                % {"count": MAX_CONTEST_PROBLEMS},
            )
            return False
        if len(quiz_forms) > MAX_CONTEST_QUIZZES:
            quiz_forms[MAX_CONTEST_QUIZZES].add_error(
                None,
                _("A contest may contain at most %(count)d quizzes.")
                % {"count": MAX_CONTEST_QUIZZES},
            )
            return False
        return True


ContestRowFormSet = modelformset_factory(
    ContestProblem,
    form=ContestRowForm,
    formset=ContestRowModelFormSet,
    extra=0,
    can_delete=True,
    max_num=MAX_CONTEST_PROBLEMS + MAX_CONTEST_QUIZZES,
)


class LessonCloneForm(Form):
    title = CharField(max_length=200, label=_("Lesson Title"))

    course = forms.CharField(
        max_length=100,
        widget=HeavySelect2Widget(
            data_view="course_select2", attrs={"style": "width: 100%"}
        ),
        label=_("Target Course"),
    )

    def __init__(self, *args, profile=None, **kwargs):
        super(LessonCloneForm, self).__init__(*args, **kwargs)

        self.fields["course"].widget.attrs.update(
            {
                "data-placeholder": _("Search for a course"),
            }
        )
        self.profile = profile

    def clean_course(self):
        course_slug = self.cleaned_data["course"]
        try:
            course = Course.objects.get(slug=course_slug)
            # Check if user can edit the target course
            if not Course.is_editable_by(course, self.profile):
                raise ValidationError(
                    _("You don't have permission to edit this course.")
                )
            return course
        except Course.DoesNotExist:
            raise ValidationError(_("Selected course does not exist."))


class AddCourseForm(ModelForm):
    organizations = forms.ModelMultipleChoiceField(
        queryset=Organization.objects.none(),
        required=False,
        widget=HeavySelect2MultipleWidget(
            data_view="organization_select2", attrs={"style": "width: 100%"}
        ),
        label=_("Organizations"),
        help_text=_("If not empty, only these organizations may see the course"),
    )

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop("request", None)
        self.organization = kwargs.pop("organization", None)
        super(AddCourseForm, self).__init__(*args, **kwargs)
        self.fields["about"].required = False

        # Set organizations queryset based on user permissions
        if self.request:
            admin_org_ids = self.request.profile.get_admin_organization_ids()
            if self.request.user.is_superuser:
                self.fields["organizations"].queryset = Organization.objects.all()
            elif admin_org_ids:
                self.fields["organizations"].queryset = Organization.objects.filter(
                    id__in=admin_org_ids
                )
            else:
                self.fields["organizations"].queryset = Organization.objects.none()

        # Pre-select organization if provided
        if self.organization:
            self.fields["organizations"].initial = [self.organization]

    def clean(self):
        cleaned_data = super().clean()

        # Validation for non-superusers creating courses
        if self.request and not self.request.user.is_superuser:
            # For new courses, non-superusers must select at least one organization
            organizations = cleaned_data.get("organizations", [])
            if not organizations:
                raise ValidationError(
                    _(
                        "You must select at least one organization when creating a course."
                    )
                )

        return cleaned_data

    def save(self, commit=True):
        course = super().save(commit=commit)
        if commit:
            # Handle organizations assignment
            organizations = self.cleaned_data.get("organizations", [])
            if organizations:
                course.organizations.set(organizations)
                course.is_organization_private = True
                # Don't automatically set is_public to False - let user control it
            else:
                course.organizations.clear()
                course.is_organization_private = False
            course.save()
        return course

    class Meta:
        model = Course
        fields = [
            "name",
            "slug",
            "about",
            "is_public",
            "is_open",
            "show_classmates_grades",
            "organizations",
        ]
        widgets = {}
        help_texts = {
            "slug": _(
                "Required. Course name shown in URL. Only alphanumeric characters and hyphens."
            ),
            "is_public": _(
                "Make the course visible within the selected organizations, or to everyone if none are selected."
            ),
            "is_open": _(
                "Allow eligible users to join a public course without an invitation."
            ),
        }
        if HeavyPreviewPageDownWidget is not None:
            widgets["about"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("blog_preview"),
                attrs={"style": "width: 100%; min-height: 300px;"},
            )


MEMORY_UNITS = (("KB", "KB"), ("MB", "MB"))

# Fields that non-superusers cannot edit after a problem is made public.
# These are critical fields that affect scoring, grading behavior, or judge safety.
RESTRICTED_FIELDS_AFTER_PUBLIC = [
    "points",
    "types",
    "time_limit",
    "memory_limit",
    "partial",
    "short_circuit",
]

# Upper bounds for non-superusers to prevent judge abuse (e.g., 51s Python causing 88-min lockups).
MAX_USER_TIME_LIMIT = 10  # seconds
MAX_USER_MEMORY_LIMIT = 1048576  # KB (1 GB)


PROBLEM_HELP = {
    "code": _(
        "Use a unique code with lowercase letters and digits for the problem URL."
    ),
    "is_public": _(
        "Make the problem visible to users who meet its organization restrictions."
    ),
    "partial": _("Award points for partially correct submissions."),
    "name": "",
    "types": "",
    "group": "",
    "time_limit": "",
    "allowed_languages": "",
}


class ProblemEditForm(
    AuthorManagedRoleFieldsMixin, DirectUploadFormMixin, CommentSettingsForm
):
    role_error_message = _(
        "Only problem authors can change authors, curators, or testers."
    )
    memory_unit = forms.ChoiceField(choices=MEMORY_UNITS)

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        self._setup_role_fields()
        self.fields["authors"].widget.can_add_related = False
        self.fields["curators"].widget.can_add_related = False
        self.fields["testers"].widget.can_add_related = False
        self.fields["types"].required = False
        self.fields["group"].required = False

        if not self.user or not self.user.is_superuser:
            self.fields.pop("is_locked", None)

        if (
            self.instance
            and self.instance.pk
            and self.user
            and not self.user.is_superuser
        ):
            # Points capped at 1 for private/org-private problems (by Problem.save()).
            # Disable the field so the silent cap doesn't confuse users.
            if not self.instance.is_public or self.instance.is_organization_private:
                self.fields["points"].disabled = True

            # Disable critical fields only when the problem is public to the whole site.
            # Org-private problems (is_public=True but is_organization_private=True) stay editable.
            if self.instance.is_public and not self.instance.is_organization_private:
                for field_name in RESTRICTED_FIELDS_AFTER_PUBLIC:
                    if field_name in self.fields:
                        self.fields[field_name].disabled = True
                if "memory_unit" in self.fields:
                    self.fields["memory_unit"].disabled = True

    def clean_code(self):
        code = self.cleaned_data.get("code")

        # Check for duplicate codes, excluding the current problem's code
        existing_problem = Problem.objects.filter(code=code)

        # If editing an existing problem, exclude its own code from the check
        if self.instance.pk:
            existing_problem = existing_problem.exclude(pk=self.instance.pk)

        if existing_problem.exists():
            raise ValidationError(_("A problem with this code already exists."))

        return code

    def clean(self):
        cleaned_data = super().clean()
        memory_unit = cleaned_data.get("memory_unit", "KB")
        if memory_unit == "MB" and "memory_limit" in cleaned_data:
            cleaned_data["memory_limit"] *= 1024
        date = cleaned_data.get("date")
        if not date or date > timezone.now():
            cleaned_data["date"] = timezone.now()

        # Enforce time/memory upper bounds for non-superusers (skip disabled fields
        # since those hold the original DB value which may exceed the cap legitimately).
        if self.user and not self.user.is_superuser:
            time_limit = cleaned_data.get("time_limit")
            if (
                time_limit is not None
                and not self.fields["time_limit"].disabled
                and time_limit > MAX_USER_TIME_LIMIT
            ):
                self.add_error(
                    "time_limit",
                    _("Time limit cannot exceed %(max)s seconds.")
                    % {"max": MAX_USER_TIME_LIMIT},
                )

            # Cap total judging time (time limit × number of test cases) so a
            # non-admin can't build a dataset that ties up judges too long.
            if (
                time_limit is not None
                and not self.fields["time_limit"].disabled
                and self.instance
                and self.instance.pk
            ):
                num_tests = ProblemTestCase.objects.filter(
                    dataset=self.instance, type="C"
                ).count()
                total_time = time_limit * num_tests
                max_total = settings.DMOJ_PROBLEM_MAX_TOTAL_TIME_LIMIT
                if total_time > max_total:
                    self.add_error(
                        "time_limit",
                        _(
                            "Total judging time (time limit %(tl)ss × %(count)d "
                            "test cases = %(total)ss) exceeds the maximum of "
                            "%(max)ss. Reduce the time limit or the number of "
                            "test cases."
                        )
                        % {
                            "tl": time_limit,
                            "count": num_tests,
                            "total": total_time,
                            "max": max_total,
                        },
                    )

            memory_limit = cleaned_data.get("memory_limit")
            if (
                memory_limit is not None
                and not self.fields["memory_limit"].disabled
                and memory_limit > MAX_USER_MEMORY_LIMIT
            ):
                self.add_error(
                    "memory_limit",
                    _("Memory limit cannot exceed %(max)s MB.")
                    % {"max": MAX_USER_MEMORY_LIMIT // 1024},
                )

        # Server-side safety net: verify restricted fields haven't changed on site-public problems.
        # Django's disabled fields already ignore submitted data, but this catches edge cases
        # like concurrent is_public changes or forms initialized without the disabled flag.
        if (
            self.instance
            and self.instance.pk
            and self.instance.is_public
            and not self.instance.is_organization_private
            and self.user
            and not self.user.is_superuser
        ):
            for field_name in RESTRICTED_FIELDS_AFTER_PUBLIC:
                if field_name in cleaned_data:
                    original_value = getattr(self.instance, field_name)
                    new_value = cleaned_data[field_name]
                    if field_name == "types":
                        # M2M field: compare as sets of IDs
                        original_ids = set(
                            self.instance.types.values_list("id", flat=True)
                        )
                        new_ids = set(v.id for v in new_value) if new_value else set()
                        if new_ids != original_ids:
                            cleaned_data[field_name] = list(self.instance.types.all())
                    else:
                        if new_value != original_value:
                            cleaned_data[field_name] = original_value

        # Validate when non-admin users try to make problem public without organizations
        organizations = cleaned_data.get("organizations")
        is_public = cleaned_data.get("is_public", False)

        if self.user and not self.user.is_superuser and self.instance:
            # Get the original values from the database
            original_is_public = self.instance.is_public
            original_organizations = self.instance.organizations.all()

            # Check if new state is public with no organizations
            new_has_no_orgs = not organizations or organizations.count() == 0
            original_has_no_orgs = original_organizations.count() == 0

            if is_public and new_has_no_orgs:
                # If trying to make public without orgs, old state must be the same
                if not (original_is_public and original_has_no_orgs):
                    raise ValidationError(
                        _(
                            "You cannot publish this problem without selecting at least one organization."
                        )
                    )

        self._validate_role_field_changes()

        return cleaned_data

    def non_field_errors(self):
        # Check if there are any non-field errors
        errors = super().non_field_errors()

        # Collect potential non-field errors from the form
        if hasattr(self, "_non_field_errors"):
            errors.extend(self._non_field_errors)

        return errors

    class Meta:
        model = Problem
        fields = [
            # Content fields
            "code",
            "name",
            "is_public",
            "is_locked",
            "organizations",
            "date",
            "authors",
            "curators",
            "testers",
            "description",
            "pdf_description",
            # Taxonomy fields
            "types",
            "group",
            # Points fields
            "points",
            "partial",
            "short_circuit",
            # Limits fields
            "time_limit",
            "memory_limit",
            # Language fields
            "allowed_languages",
        ]
        labels = {"is_locked": _("Lock")}
        help_texts = {
            **PROBLEM_HELP,
            "is_locked": _("When enabled, only superusers can edit."),
        }
        widgets = {
            "authors": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select authors"),
                },
            ),
            "curators": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select curators"),
                },
            ),
            "testers": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select testers"),
                },
            ),
            "organizations": HeavySelect2MultipleWidget(
                data_view="organization_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select organizations"),
                },
            ),
            "types": Select2MultipleWidget(
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select problem types"),
                }
            ),
            "group": Select2Widget(
                attrs={
                    "style": "width: 30%",
                    "class": "django-select2",
                    "placeholder": _("Search and select problem group"),
                }
            ),
            "memory_limit": forms.TextInput(attrs={"size": "20"}),
            "time_limit": forms.NumberInput(attrs={"step": "0.1"}),
            "points": forms.NumberInput(attrs={"step": "0.5"}),
            "allowed_languages": forms.CheckboxSelectMultiple(),
            "date": DateTimePickerWidget(),
            "pdf_description": DirectUploadPDFWidget(
                upload_to="problem_pdfs",
                prefix="problem",
            ),
        }

        if HeavyPreviewPageDownWidget is not None:
            widgets["description"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("problem_preview")
            )


class ProblemAddForm(CommentSettingsForm):
    memory_unit = forms.ChoiceField(choices=MEMORY_UNITS, initial="MB")

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super(ProblemAddForm, self).__init__(*args, **kwargs)
        self.fields["authors"].widget.can_add_related = False
        self.fields["curators"].widget.can_add_related = False
        self.fields["testers"].widget.can_add_related = False

        # Set current user as default author
        if self.user and self.user.is_authenticated:
            self.fields["authors"].initial = [self.user.profile]

        # Defaults so users only need code + name to create a problem
        self.fields["points"].initial = 1.0
        self.fields["time_limit"].initial = 1.0
        self.fields["memory_limit"].initial = 256  # 256 MB (converted to KB in clean())
        self.fields["types"].required = False
        self.fields["group"].required = False

        # New problems are private → points capped at 1 by Problem.save().
        # Disable the field so users aren't confused when their value is silently capped.
        if self.user and not self.user.is_superuser:
            self.fields["points"].disabled = True

        # Default: all languages selected
        self.fields["allowed_languages"].initial = Language.objects.values_list(
            "pk", flat=True
        )

    def clean_code(self):
        code = self.cleaned_data.get("code")
        if Problem.objects.filter(code=code).exists():
            raise ValidationError(_("A problem with this code already exists."))
        return code

    def clean(self):
        cleaned_data = super().clean()
        memory_unit = cleaned_data.get("memory_unit", "KB")
        if memory_unit == "MB" and "memory_limit" in cleaned_data:
            cleaned_data["memory_limit"] *= 1024
        date = cleaned_data.get("date")
        if not date or date > timezone.now():
            cleaned_data["date"] = timezone.now()

        # Enforce time/memory upper bounds for non-superusers
        if self.user and not self.user.is_superuser:
            time_limit = cleaned_data.get("time_limit")
            if time_limit is not None and time_limit > MAX_USER_TIME_LIMIT:
                self.add_error(
                    "time_limit",
                    _("Time limit cannot exceed %(max)s seconds.")
                    % {"max": MAX_USER_TIME_LIMIT},
                )

            memory_limit = cleaned_data.get("memory_limit")
            if memory_limit is not None and memory_limit > MAX_USER_MEMORY_LIMIT:
                self.add_error(
                    "memory_limit",
                    _("Memory limit cannot exceed %(max)s MB.")
                    % {"max": MAX_USER_MEMORY_LIMIT // 1024},
                )

        # Validate when non-admin users try to create public problem without organizations
        organizations = cleaned_data.get("organizations")
        is_public = cleaned_data.get("is_public", False)

        if self.user and not self.user.is_superuser:
            # For new problems, prevent creating public problems without organizations
            new_has_no_orgs = not organizations or organizations.count() == 0

            if is_public and new_has_no_orgs:
                raise ValidationError(
                    _(
                        "You cannot create a public problem without selecting at least one organization."
                    )
                )

        return cleaned_data

    class Meta:
        help_texts = PROBLEM_HELP
        model = Problem
        fields = [
            # Content fields
            "code",
            "name",
            "is_public",
            "organizations",
            "date",
            "authors",
            "curators",
            "testers",
            "description",
            "pdf_description",
            # Taxonomy fields
            "types",
            "group",
            # Points fields
            "points",
            "partial",
            "short_circuit",
            # Limits fields
            "time_limit",
            "memory_limit",
            # Language fields
            "allowed_languages",
        ]
        widgets = {
            "authors": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select authors"),
                },
            ),
            "curators": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select curators"),
                },
            ),
            "testers": HeavySelect2MultipleWidget(
                data_view="profile_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select testers"),
                },
            ),
            "organizations": HeavySelect2MultipleWidget(
                data_view="organization_select2",
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select organizations"),
                },
            ),
            "types": Select2MultipleWidget(
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": _("Search and select problem types"),
                }
            ),
            "group": Select2Widget(
                attrs={
                    "style": "width: 30%",
                    "class": "django-select2",
                    "placeholder": _("Search and select problem group"),
                }
            ),
            "memory_limit": forms.TextInput(attrs={"size": "20"}),
            "time_limit": forms.NumberInput(attrs={"step": "0.1"}),
            "points": forms.NumberInput(attrs={"step": "0.5"}),
            "allowed_languages": forms.CheckboxSelectMultiple(),
            "date": DateTimePickerWidget(),
        }

        if HeavyPreviewPageDownWidget is not None:
            widgets["description"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("problem_preview")
            )


class LanguageLimitEditForm(ModelForm):
    memory_unit = forms.ChoiceField(
        choices=MEMORY_UNITS, label=_("Memory unit"), initial="KB"
    )

    def __init__(self, *args, **kwargs):
        problem = kwargs.pop("problem", None)
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        self.problem = problem
        if problem:
            # Limit language choices to problem's allowed languages
            self.fields["language"].queryset = problem.allowed_languages.order_by(
                "name"
            )

        # Make all fields required
        self.fields["language"].required = True
        self.fields["time_limit"].required = True
        self.fields["memory_limit"].required = True

        # Add form styling
        self.fields["language"].widget.attrs.update({"class": "form-control"})
        self.fields["time_limit"].widget.attrs.update(
            {"class": "form-control", "step": "0.1"}
        )
        self.fields["memory_limit"].widget.attrs.update(
            {"class": "form-control", "min": "1"}
        )
        self.fields["memory_unit"].widget.attrs.update({"class": "form-select"})

    def clean(self):
        cleaned_data = super().clean()

        # Check for duplicate language limit
        language = cleaned_data.get("language")
        if language and self.problem:
            existing_limit = LanguageLimit.objects.filter(
                problem=self.problem, language=language
            )
            if existing_limit.exists():
                raise ValidationError(
                    {
                        "language": _(
                            "A language limit for this language already exists for this problem."
                        )
                    }
                )

        # Validate that time and memory limits are positive
        time_limit = cleaned_data.get("time_limit")
        memory_limit = cleaned_data.get("memory_limit")

        if time_limit is not None and time_limit <= 0:
            raise ValidationError({"time_limit": _("Time limit must be positive.")})

        if memory_limit is not None and memory_limit <= 0:
            raise ValidationError({"memory_limit": _("Memory limit must be positive.")})

        # Convert memory limit based on selected unit
        memory_unit = cleaned_data.get("memory_unit", "KB")

        # Convert memory limit if it's in MB to KB
        if memory_limit is not None and memory_unit == "MB":
            cleaned_data["memory_limit"] = int(memory_limit * 1024)

        # Remove memory_unit from cleaned_data since it's not a model field
        cleaned_data.pop("memory_unit", None)

        # Enforce time/memory upper bounds for non-superusers
        if self.user and not self.user.is_superuser:
            if time_limit is not None and time_limit > MAX_USER_TIME_LIMIT:
                self.add_error(
                    "time_limit",
                    _("Time limit cannot exceed %(max)s seconds.")
                    % {"max": MAX_USER_TIME_LIMIT},
                )

            final_memory = cleaned_data.get("memory_limit")
            if final_memory is not None and final_memory > MAX_USER_MEMORY_LIMIT:
                self.add_error(
                    "memory_limit",
                    _("Memory limit cannot exceed %(max)s MB.")
                    % {"max": MAX_USER_MEMORY_LIMIT // 1024},
                )

        return cleaned_data

    class Meta:
        model = LanguageLimit
        fields = ["language", "time_limit", "memory_limit"]
        widgets = {
            "language": Select2Widget(
                attrs={
                    "style": "width: 50%",
                    "class": "django-select2",
                    "placeholder": "Search and select language",
                }
            ),
            "memory_limit": forms.TextInput(attrs={"size": "20"}),
            "time_limit": forms.TextInput(attrs={"step": "0.3"}),
        }


class LanguageTemplateEditForm(ModelForm):
    def __init__(self, *args, **kwargs):
        problem = kwargs.pop("problem", None)
        super().__init__(*args, **kwargs)
        self.problem = problem
        if problem:
            # Limit language choices to problem's allowed languages
            self.fields["language"].queryset = problem.allowed_languages.order_by(
                "name"
            )

        # Make fields required
        self.fields["language"].required = True
        self.fields["source"].required = True

        # Add form styling
        self.fields["language"].widget.attrs.update({"class": "form-control"})

    def clean(self):
        cleaned_data = super().clean()

        # Check for duplicate language template
        language = cleaned_data.get("language")
        if language and self.problem:
            existing_template = LanguageTemplate.objects.filter(
                problem=self.problem, language=language
            )
            if existing_template.exists():
                raise ValidationError(
                    {
                        "language": _(
                            "A language template for this language already exists for this problem."
                        )
                    }
                )

        return cleaned_data

    class Meta:
        model = LanguageTemplate
        fields = ["language", "source"]
        widgets = {
            "source": AceWidget(width="100%", height="300px", toolbar=False),
        }


class ProblemSolutionEditForm(CommentSettingsForm):
    def __init__(self, *args, **kwargs):
        super(ProblemSolutionEditForm, self).__init__(*args, **kwargs)
        self.fields["authors"].widget.can_add_related = False

        # Set default values for new solutions
        if not self.instance.pk:
            # Set default publish date to now if not specified
            if not self.initial.get("publish_on"):
                self.initial["publish_on"] = timezone.now()
            # Set default to private if not specified
            if not self.initial.get("is_public"):
                self.initial["is_public"] = False

        # Add helpful help text
        self.fields["is_public"].help_text = _(
            "Must be checked for the editorial to be visible to users."
        )
        self.fields["publish_on"].help_text = _(
            "Editorial will only be visible after this date/time."
        )

    class Meta:
        model = Solution
        fields = ["is_public", "publish_on", "authors", "content"]
        widgets = {
            "authors": HeavySelect2MultipleWidget(
                data_view="profile_select2", attrs={"style": "width: 50%"}
            ),
            "publish_on": DateTimePickerWidget(),
        }

        if HeavyPreviewPageDownWidget is not None:
            widgets["content"] = HeavyPreviewPageDownWidget(
                preview=reverse_lazy("solution_preview")
            )


class ProblemTranslationEditForm(ModelForm):
    class Meta:
        model = ProblemTranslation
        fields = ["language", "name", "description"]
        if HeavyPreviewPageDownWidget is not None:
            widgets = {
                "description": HeavyPreviewPageDownWidget(
                    preview=reverse_lazy("problem_preview")
                )
            }
