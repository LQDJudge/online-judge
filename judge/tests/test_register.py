from unittest.mock import MagicMock, patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import RequestFactory
from django.test import SimpleTestCase, TestCase, override_settings
from registration.models import RegistrationProfile

from judge.admin.profile import UserForm
from judge.models import UsernameModerationCase
from judge.social_auth import UsernameForm, slugify_username
from judge.tasks.email import send_registration_activation_email_task
from judge.validators import clean_username
from judge.views.register import ActivationView, OldRegistrationView, RegistrationView
from judge.views.register import CustomRegistrationForm


class UsernameValidatorTest(SimpleTestCase):
    def test_allows_latin_vietnamese_usernames(self):
        self.assertEqual(clean_username("Thỏ"), "Thỏ")
        self.assertEqual(clean_username("Phụng_Nguyễn"), "Phụng_Nguyễn")
        self.assertEqual(clean_username("Đặng_Thị_Thỏ"), "Đặng_Thị_Thỏ")
        self.assertEqual(clean_username("Nguyen_123"), "Nguyen_123")

    def test_normalizes_decomposed_vietnamese_usernames(self):
        self.assertEqual(clean_username("Tho\u0309"), "Thỏ")

    def test_rejects_non_latin_or_invisible_usernames(self):
        bad_usernames = [
            "аdmіn",
            "аԁmіո",
            "uоu",
            "Prototypeᅠ",
            "ᅠᅠᅠ",
            "admın",
            "Godɢ",
            "user-name",
            "user name",
        ]
        for username in bad_usernames:
            with self.subTest(username=username):
                with self.assertRaises(ValidationError):
                    clean_username(username)

    def test_allows_policy_sensitive_words_for_ai_moderation(self):
        usernames = [
            "toponlinecasino",
            "kubet88",
            "taixiu24h",
        ]
        for username in usernames:
            with self.subTest(username=username):
                self.assertEqual(clean_username(username), username)


@override_settings(LANGUAGE_CODE="en")
class UsernameFormValidationTest(TestCase):
    def test_registration_form_rejects_homograph_username(self):
        form = CustomRegistrationForm()
        form.cleaned_data = {"username": "аdmіn"}

        with self.assertRaises(ValidationError):
            form.clean_username()

    def test_registration_form_normalizes_before_duplicate_check(self):
        User.objects.create_user(username="Thỏ")
        form = CustomRegistrationForm()
        form.cleaned_data = {"username": "Tho\u0309"}

        with self.assertRaises(ValidationError) as context:
            form.clean_username()

        self.assertEqual(
            str(context.exception), "['A user with that username already exists.']"
        )

    def test_social_username_form_uses_same_validator(self):
        form = UsernameForm(data={"username": "Nguyễn_Văn_A"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["username"], "Nguyễn_Văn_A")

        form = UsernameForm(data={"username": "uоu"})
        self.assertFalse(form.is_valid())
        self.assertIn("username", form.errors)

    def test_social_username_suggestion_uses_same_character_policy(self):
        self.assertEqual(slugify_username("Tho\u0309-Nguyen"), "Thỏ_Nguyen")
        self.assertEqual(slugify_username("аdmіn"), "dmn")

    def test_admin_user_form_uses_same_validator(self):
        form = UserForm()
        form.cleaned_data = {"username": "Phụng_Nguyễn"}
        self.assertEqual(form.clean_username(), "Phụng_Nguyễn")

        form.cleaned_data = {"username": "Prototypeᅠ"}
        with self.assertRaises(ValidationError):
            form.clean_username()

    def test_admin_user_form_allows_unchanged_legacy_username(self):
        user = User.objects.create_user(username="аdmіn")
        form = UserForm(instance=user)
        form.cleaned_data = {"username": "аdmіn"}
        self.assertEqual(form.clean_username(), "аdmіn")

        form.cleaned_data = {"username": "uоu"}
        with self.assertRaises(ValidationError):
            form.clean_username()


@override_settings(LANGUAGE_CODE="en")
class RegistrationViewIntegrityErrorTest(SimpleTestCase):
    def test_duplicate_username_integrity_error_returns_form_error(self):
        view = RegistrationView()
        form = MagicMock()
        expected_response = object()
        error = IntegrityError(
            1062, "Duplicate entry 'duplicateuser' for key 'username'"
        )

        with patch.object(OldRegistrationView, "form_valid", side_effect=error):
            with patch.object(
                RegistrationView, "form_invalid", return_value=expected_response
            ) as form_invalid:
                response = view.form_valid(form)

        self.assertIs(response, expected_response)
        form_invalid.assert_called_once_with(form)
        form.add_error.assert_called_once()
        field, message = form.add_error.call_args.args
        self.assertEqual(field, "username")
        self.assertEqual(str(message), "A user with that username already exists.")

    def test_unrelated_integrity_error_is_not_suppressed(self):
        view = RegistrationView()
        form = MagicMock()
        error = IntegrityError(1062, "Duplicate entry 'x' for key 'other_key'")

        with patch.object(OldRegistrationView, "form_valid", side_effect=error):
            with self.assertRaises(IntegrityError):
                view.form_valid(form)

        form.add_error.assert_not_called()


@override_settings(LANGUAGE_CODE="en")
class RegistrationActivationEmailTest(TestCase):
    def test_send_activation_email_enqueues_high_priority_email_task(self):
        view = RegistrationView()
        view.request = RequestFactory().get("/", secure=True)

        with patch(
            "judge.views.register.send_registration_activation_email_task.apply_async"
        ) as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                view.send_activation_email(123)

        apply_async.assert_called_once()
        user_id, site_name, site_domain, protocol = apply_async.call_args.kwargs["args"]
        self.assertEqual(user_id, 123)
        self.assertTrue(site_name)
        self.assertTrue(site_domain)
        self.assertEqual(protocol, "https")
        self.assertEqual(apply_async.call_args.kwargs["priority"], 9)

    @override_settings(
        REGISTRATION_ACTIVATION_EMAIL_TASK_QUEUE="email_high",
        REGISTRATION_ACTIVATION_EMAIL_TASK_PRIORITY=8,
    )
    def test_send_activation_email_allows_dedicated_queue(self):
        view = RegistrationView()
        view.request = RequestFactory().get("/")

        with patch(
            "judge.views.register.send_registration_activation_email_task.apply_async"
        ) as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                view.send_activation_email(123)

        self.assertEqual(apply_async.call_args.kwargs["queue"], "email_high")
        self.assertEqual(apply_async.call_args.kwargs["priority"], 8)

    @override_settings(ACCOUNT_ACTIVATION_DAYS=7, SITE_NAME="LQDOJ")
    def test_activation_email_task_renders_existing_templates(self):
        user = User.objects.create_user(
            username="activation_email_user",
            email="activation@example.com",
            password="pw",
            is_active=False,
        )
        registration_profile = RegistrationProfile.objects.create_profile(user)

        with patch("judge.tasks.email.send_email") as send_email:
            send_registration_activation_email_task(
                user.id, "Example Site", "example.com", "https"
            )

        send_email.assert_called_once()
        recipients, context, subject_template, body_template, html_template = (
            send_email.call_args.args
        )
        self.assertEqual(recipients, [user.email])
        self.assertEqual(context["user"], user)
        self.assertEqual(context["activation_key"], registration_profile.activation_key)
        self.assertEqual(context["expiration_days"], 7)
        self.assertEqual(context["site"].name, "Example Site")
        self.assertEqual(context["site"].domain, "example.com")
        self.assertEqual(context["protocol"], "https")
        self.assertEqual(context["domain"], "example.com")
        self.assertEqual(context["SITE_NAME"], "LQDOJ")
        self.assertEqual(subject_template, "registration/activation_email_subject.txt")
        self.assertEqual(body_template, "registration/activation_email.txt")
        self.assertEqual(html_template, "registration/activation_email.html")


@override_settings(LANGUAGE_CODE="en")
class ActivationUsernameModerationTest(TestCase):
    def test_hidden_bio_case_prevents_activation(self):
        user = User.objects.create_user(username="held_activation", is_active=False)
        registration_profile = RegistrationProfile.objects.create_profile(user)
        case = UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            target=UsernameModerationCase.TARGET_ABOUT,
        )
        case.disable_user()

        response = self.client.get(
            "/accounts/activate/%s/" % registration_profile.activation_key
        )

        self.assertContains(
            response,
            "This registration cannot be activated while the account is suspended.",
        )
        user.refresh_from_db()
        registration_profile.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertFalse(registration_profile.activated)

    def test_admin_activation_skips_suspended_profiles(self):
        blocked = User.objects.create_user(
            username="blocked_registration", is_active=False
        )
        eligible = User.objects.create_user(
            username="eligible_registration", is_active=False
        )
        blocked_profile = RegistrationProfile.objects.create_profile(blocked)
        eligible_profile = RegistrationProfile.objects.create_profile(eligible)
        case = UsernameModerationCase.objects.create(
            user=blocked,
            username=blocked.username,
            target=UsernameModerationCase.TARGET_ABOUT,
        )
        case.disable_user()

        registration_admin = admin.site.get_model_admin(RegistrationProfile)
        registration_admin.activate_users(
            RequestFactory().post("/admin/registration/registrationprofile/"),
            RegistrationProfile.objects.filter(
                pk__in=[blocked_profile.pk, eligible_profile.pk]
            ),
        )

        blocked.refresh_from_db()
        eligible.refresh_from_db()
        self.assertFalse(blocked.is_active)
        self.assertTrue(eligible.is_active)

    def test_blocked_username_moderation_case_prevents_activation(self):
        user = User.objects.create_user(username="blocked_activation", is_active=False)
        registration_profile = RegistrationProfile.objects.create_profile(user)
        UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            decision=UsernameModerationCase.DECISION_BLOCK,
            status=UsernameModerationCase.STATUS_REVIEWED,
            public_identity_hidden=True,
        )
        view = ActivationView()
        view.request = RequestFactory().get("/")

        activated_user = view.activate(
            activation_key=registration_profile.activation_key
        )

        user.refresh_from_db()
        registration_profile.refresh_from_db()
        self.assertFalse(activated_user)
        self.assertFalse(user.is_active)
        self.assertFalse(registration_profile.activated)

        response = self.client.get(
            "/accounts/activate/%s/" % registration_profile.activation_key
        )

        self.assertContains(
            response,
            "This registration cannot be activated because the username violates "
            "our account policy.",
        )
        self.assertNotContains(response, "is an invalid activation key")
