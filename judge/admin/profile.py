from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as OldUserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.forms import ModelForm
from django.utils.html import format_html
from django.utils.timezone import now
from django.utils.translation import gettext, gettext_lazy as _, ngettext

from registration.admin import RegistrationAdmin as DefaultRegistrationAdmin
from registration.models import RegistrationProfile
from reversion.admin import VersionAdmin

from judge.models import Profile, ProfileInfo, ProfileModerationCase
from judge.models.profile import dirty_profile_public_identity_for_user
from judge.validators import (
    USERNAME_ALLOWED_MESSAGE,
    clean_username as clean_username_value,
)
from judge.widgets import AdminPagedownWidget, AdminSelect2Widget


class ProfileForm(ModelForm):
    def __init__(self, *args, **kwargs):
        super(ProfileForm, self).__init__(*args, **kwargs)
        if "current_contest" in self.base_fields:
            # form.fields['current_contest'] does not exist when the user has only view permission on the model.
            self.fields["current_contest"].queryset = (
                self.instance.contest_history.select_related("contest").only(
                    "contest__name", "user_id", "virtual"
                )
            )
            self.fields["current_contest"].label_from_instance = lambda obj: (
                "%s v%d" % (obj.contest.name, obj.virtual)
                if obj.virtual
                else obj.contest.name
            )

    class Meta:
        help_texts = {
            "is_unlisted": _(
                "Excludes this user from global rankings. Login and contest results are unaffected."
            ),
        }
        widgets = {
            "timezone": AdminSelect2Widget,
            "language": AdminSelect2Widget,
            "ace_theme": AdminSelect2Widget,
            "current_contest": AdminSelect2Widget,
        }
        if AdminPagedownWidget is not None:
            widgets["about"] = AdminPagedownWidget


class TimezoneFilter(admin.SimpleListFilter):
    title = _("timezone")
    parameter_name = "timezone"

    def lookups(self, request, model_admin):
        return (
            Profile.objects.values_list("timezone", "timezone")
            .distinct()
            .order_by("timezone")
        )

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        return queryset.filter(timezone=self.value())


class ProfileInfoInline(admin.StackedInline):
    model = ProfileInfo
    can_delete = False
    verbose_name_plural = "profile info"
    fk_name = "profile"


class ProfileAdmin(VersionAdmin):
    fields = (
        "user",
        "display_rank",
        "about",
        "timezone",
        "language",
        "ace_theme",
        "last_access",
        "ip",
        "mute",
        "is_unlisted",
        "notes",
        "is_totp_enabled",
        "current_contest",
    )
    readonly_fields = ("user",)
    list_display = (
        "admin_user_admin",
        "email",
        "is_totp_enabled",
        "timezone_full",
        "date_joined",
        "last_access",
        "ip",
        "show_public",
    )
    ordering = ("user__username",)
    search_fields = ("user__username", "ip", "user__email")
    list_filter = ("language", TimezoneFilter)
    actions = ("recalculate_points",)
    actions_on_top = True
    actions_on_bottom = True
    form = ProfileForm
    inlines = (ProfileInfoInline,)

    def get_queryset(self, request):
        return super(ProfileAdmin, self).get_queryset(request).select_related("user")

    def get_fields(self, request, obj=None):
        if request.user.has_perm("judge.totp"):
            fields = list(self.fields)
            fields.insert(fields.index("is_totp_enabled") + 1, "totp_key")
            return tuple(fields)
        else:
            return self.fields

    def get_readonly_fields(self, request, obj=None):
        fields = self.readonly_fields
        if not request.user.has_perm("judge.totp"):
            fields += ("is_totp_enabled",)
        return fields

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def show_public(self, obj):
        return format_html(
            '<a href="{0}" style="white-space:nowrap;">{1}</a>',
            obj.get_absolute_url(),
            gettext("View on site"),
        )

    show_public.short_description = ""

    def admin_user_admin(self, obj):
        return obj.username

    admin_user_admin.admin_order_field = "user__username"
    admin_user_admin.short_description = _("User")

    def email(self, obj):
        return obj.email

    email.admin_order_field = "user__email"
    email.short_description = _("Email")

    def timezone_full(self, obj):
        return obj.timezone

    timezone_full.admin_order_field = "timezone"
    timezone_full.short_description = _("Timezone")

    def date_joined(self, obj):
        return obj.user.date_joined

    date_joined.admin_order_field = "user__date_joined"
    date_joined.short_description = _("date joined")

    def recalculate_points(self, request, queryset):
        count = 0
        for profile in queryset:
            profile.calculate_points()
            count += 1
        self.message_user(
            request,
            ngettext(
                "%d user have scores recalculated.",
                "%d users have scores recalculated.",
                count,
            )
            % count,
        )

    recalculate_points.short_description = _("Recalculate scores")


class UserForm(UserChangeForm):
    hide_public_identity = forms.BooleanField(
        label=_("Public identity hidden"), required=False, show_hidden_initial=True
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].help_text = USERNAME_ALLOWED_MESSAGE
        if self.instance.pk and "hide_public_identity" in self.fields:
            self.fields["is_active"].show_hidden_initial = True
            self.initial["hide_public_identity"] = (
                self.instance.username_moderation_cases.filter(
                    public_identity_hidden=True
                ).exists()
            )

    def clean(self):
        cleaned = super().clean()
        if not self.instance.pk or "hide_public_identity" not in self.fields:
            return cleaned

        # Compare the rendered state with the locked account before applying edits.
        for name in ("is_active", "hide_public_identity"):
            field = self[name]
            previous = self.data.get(field.html_initial_name)
            if (
                previous is None
                or field.field.to_python(previous) != self.initial[name]
            ):
                raise forms.ValidationError(
                    _(
                        "Account visibility or activity changed. Reload the page and try again."
                    )
                )
        if cleaned.get("is_active") and cleaned.get("hide_public_identity"):
            self.add_error(
                "hide_public_identity",
                _("An active account cannot have a hidden public identity."),
            )
        return cleaned

    def clean_username(self):
        username = self.cleaned_data.get("username")
        if self.instance.pk and username == self.instance.username:
            return username
        return clean_username_value(username)


class UserAdmin(OldUserAdmin):
    # Customize the fieldsets for adding and editing users
    form = UserForm
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        ("Personal Info", {"fields": ("first_name", "last_name", "email")}),
        (
            "Permissions",
            {
                "fields": (
                    "is_active",
                    "hide_public_identity",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )

    readonly_fields = ("last_login", "date_joined")

    def get_readonly_fields(self, request, obj=None):
        fields = self.readonly_fields
        if not request.user.is_superuser:
            fields += (
                "is_staff",
                "is_active",
                "hide_public_identity",
                "is_superuser",
                "groups",
                "user_permissions",
            )
        return fields

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if (
            request.method == "POST"
            and getattr(request.resolver_match, "url_name", None) == "auth_user_change"
        ):
            # Django admin wraps the POST in a transaction. Lock before validating
            # the form so moderation cannot change the flags during the save.
            queryset = queryset.select_for_update()
        return queryset

    def hide_public_identity(self, obj):
        return obj.username_moderation_cases.filter(
            public_identity_hidden=True
        ).exists()

    hide_public_identity.boolean = True
    hide_public_identity.short_description = _("Public identity hidden")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not request.user.is_superuser:
            return
        changed_fields = set(form.changed_data)
        if changed_fields & {"is_active", "hide_public_identity"}:
            transaction.on_commit(
                lambda: dirty_profile_public_identity_for_user(obj.pk)
            )
        if "hide_public_identity" not in changed_fields:
            return

        if form.cleaned_data["hide_public_identity"]:
            ProfileModerationCase.objects.create(
                user=obj,
                target=ProfileModerationCase.TARGET_USERNAME,
                username=obj.username,
                source=ProfileModerationCase.SOURCE_MANUAL,
                decision=ProfileModerationCase.DECISION_REVIEW,
                status=ProfileModerationCase.STATUS_REVIEWED,
                public_identity_hidden=True,
                moderator=request.profile,
                decided_at=now(),
                reason=_("Public identity hidden in Django admin."),
            )
        else:
            obj.username_moderation_cases.filter(public_identity_hidden=True).update(
                public_identity_hidden=False, updated_at=now()
            )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class RegistrationAdmin(DefaultRegistrationAdmin):
    @admin.action(description=_("Activate users"))
    def activate_users(self, request, queryset):
        pending_ids = list(
            queryset.filter(activated=False).order_by("pk").values_list("pk", flat=True)
        )
        blocked = ProfileModerationCase.registration_blockers().filter(
            user_id=OuterRef("user_id")
        )
        for offset in range(0, len(pending_ids), 100):
            profiles = RegistrationProfile.objects.filter(
                pk__in=pending_ids[offset : offset + 100]
            )
            with transaction.atomic():
                list(
                    User.objects.select_for_update()
                    .filter(pk__in=profiles.values("user_id"))
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                super().activate_users(request, profiles.exclude(Exists(blocked)))
