import re

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import get_default_password_validators
from django.db import IntegrityError, transaction
from django.forms import ChoiceField, ModelChoiceField
from django.shortcuts import render
from django.utils.translation import gettext, gettext_lazy as _
from django.contrib.sites.shortcuts import get_current_site
from registration.backends.default.views import (
    ActivationView as OldActivationView,
    RegistrationView as OldRegistrationView,
)
from registration.forms import RegistrationForm
from registration.models import RegistrationProfile

from judge.models import Language, Profile, ProfileModerationCase, TIMEZONE
from judge.tasks.email import send_registration_activation_email_task
from judge.tasks.profile_moderation import queue_profile_moderation_case
from judge.utils.recaptcha import ReCaptchaField, ReCaptchaWidget
from judge.utils.turnstile import TurnstileField, is_turnstile_configured
from judge.validators import (
    USERNAME_ALLOWED_MESSAGE,
    clean_username as clean_username_value,
)
from judge.widgets import Select2Widget

bad_mail_regex = list(map(re.compile, settings.BAD_MAIL_PROVIDER_REGEX))


class CustomRegistrationForm(RegistrationForm):
    username = forms.CharField(
        max_length=30,
        label=_("Username"),
        help_text=USERNAME_ALLOWED_MESSAGE,
    )
    timezone = ChoiceField(
        label=_("Timezone"),
        choices=TIMEZONE,
        widget=Select2Widget(attrs={"style": "width:100%"}),
    )
    language = ModelChoiceField(
        queryset=Language.objects.all(),
        label=_("Preferred language"),
        empty_label=None,
        widget=Select2Widget(attrs={"style": "width:100%"}),
    )

    if is_turnstile_configured():
        captcha = TurnstileField()
    elif ReCaptchaField is not None:
        captcha = ReCaptchaField(widget=ReCaptchaWidget())

    def clean_username(self):
        username = clean_username_value(self.cleaned_data["username"])
        if User.objects.filter(username=username).exists():
            raise forms.ValidationError(
                User._meta.get_field("username").error_messages["unique"]
            )
        return username

    def clean_email(self):
        if User.objects.filter(email=self.cleaned_data["email"]).exists():
            raise forms.ValidationError(
                gettext(
                    'The email address "%s" is already taken. Only one registration '
                    "is allowed per address."
                )
                % self.cleaned_data["email"]
            )
        if "@" in self.cleaned_data["email"]:
            domain = self.cleaned_data["email"].split("@")[-1].lower()
            if domain in settings.BAD_MAIL_PROVIDERS or any(
                regex.match(domain) for regex in bad_mail_regex
            ):
                raise forms.ValidationError(
                    gettext(
                        "Your email provider is not allowed due to history of abuse. "
                        "Please use a reputable email provider."
                    )
                )
        return self.cleaned_data["email"]


class RegistrationView(OldRegistrationView):
    title = _("Registration")
    form_class = CustomRegistrationForm
    template_name = "registration/registration_form.html"

    # Set to False to disable parent sending email, which sends before creating profile
    SEND_ACTIVATION_EMAIL = False

    @staticmethod
    def is_duplicate_username_error(error):
        message = " ".join(str(arg) for arg in getattr(error, "args", (error,)))
        return "Duplicate entry" in message and "username" in message

    def form_valid(self, form):
        try:
            return super(RegistrationView, self).form_valid(form)
        except IntegrityError as error:
            if not self.is_duplicate_username_error(error):
                raise
            username_field = User._meta.get_field("username")
            form.add_error("username", username_field.error_messages["unique"])
            return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        if "title" not in kwargs:
            kwargs["title"] = self.title
        tzmap = settings.TIMEZONE_MAP
        kwargs["TIMEZONE_MAP"] = tzmap or "http://momentjs.com/static/img/world.png"
        kwargs["TIMEZONE_BG"] = settings.TIMEZONE_BG if tzmap else "#4E7CAD"
        kwargs["password_validators"] = get_default_password_validators()
        kwargs["tos_url"] = settings.TERMS_OF_SERVICE_URL
        kwargs["use_recaptcha"] = (
            ReCaptchaField is not None and not is_turnstile_configured()
        )
        return super(RegistrationView, self).get_context_data(**kwargs)

    def register(self, form):
        user = super(RegistrationView, self).register(form)
        profile, _ = Profile.objects.get_or_create(
            user=user,
            defaults={
                "language_id": Language.get_default_language_pk(),
            },
        )

        cleaned_data = form.cleaned_data
        profile.timezone = cleaned_data["timezone"]
        profile.language = cleaned_data["language"]
        profile.save()

        moderation_case = ProfileModerationCase.objects.create(
            user=user,
            target=ProfileModerationCase.TARGET_USERNAME,
            username=user.username,
            normalized_username=user.username.casefold(),
            value_snapshot=user.username,
            source=ProfileModerationCase.SOURCE_REGISTRATION,
        )
        transaction.on_commit(
            lambda: self.enqueue_username_moderation(moderation_case.id)
        )

        self.send_activation_email(user.id)
        return user

    def enqueue_username_moderation(self, case_id):
        queue_profile_moderation_case(case_id)

    def send_activation_email(self, user_id):
        site = get_current_site(self.request)
        protocol = "https" if self.request.is_secure() else "http"
        task_kwargs = {
            "args": (user_id, site.name, site.domain, protocol),
            "priority": getattr(
                settings, "REGISTRATION_ACTIVATION_EMAIL_TASK_PRIORITY", 9
            ),
        }
        task_queue = getattr(settings, "REGISTRATION_ACTIVATION_EMAIL_TASK_QUEUE", None)
        if task_queue:
            task_kwargs["queue"] = task_queue
        transaction.on_commit(
            lambda: send_registration_activation_email_task.apply_async(**task_kwargs)
        )

    def get_initial(self, *args, **kwargs):
        initial = super(RegistrationView, self).get_initial(*args, **kwargs)
        initial["timezone"] = settings.DEFAULT_USER_TIME_ZONE
        initial["language"] = Language.objects.get(key=settings.DEFAULT_USER_LANGUAGE)
        return initial


class ActivationView(OldActivationView):
    title = _("Registration")
    template_name = "registration/activate.html"

    @transaction.atomic
    def activate(self, *args, **kwargs):
        activation_key = kwargs.get("activation_key", "")
        registration_profile = (
            RegistrationProfile.objects.filter(
                activation_key=activation_key, activated=False
            )
            .only("user_id")
            .first()
        )
        if registration_profile:
            user = User.objects.select_for_update().get(pk=registration_profile.user_id)
            blockers = ProfileModerationCase.registration_blockers().filter(user=user)
            if blockers.exists():
                self.blocked_by_profile_moderation = True
                self.blocked_by_username_moderation = blockers.filter(
                    target=ProfileModerationCase.TARGET_USERNAME,
                    decision=ProfileModerationCase.DECISION_BLOCK,
                ).exists()
                return False
        return super(ActivationView, self).activate(*args, **kwargs)

    def get_context_data(self, **kwargs):
        if "title" not in kwargs:
            kwargs["title"] = self.title
        kwargs["blocked_by_username_moderation"] = getattr(
            self, "blocked_by_username_moderation", False
        )
        kwargs["blocked_by_profile_moderation"] = getattr(
            self, "blocked_by_profile_moderation", False
        )
        return super(ActivationView, self).get_context_data(**kwargs)


def social_auth_error(request):
    return render(
        request,
        "generic-message.html",
        {
            "title": gettext("Authentication failure"),
            "message": request.GET.get("message"),
        },
    )
