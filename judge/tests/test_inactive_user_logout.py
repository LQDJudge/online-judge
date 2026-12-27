from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from judge.models.runtime import Language, _get_default_language_pk


class InactiveUserLogoutIntegrationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        # A previous test may have rolled back the language row but cached its ID.
        _get_default_language_pk.dirty()
        cls.addClassCleanup(_get_default_language_pk.dirty)
        cls.language = Language.get_python3()
        cls.user = User.objects.create_user(username="bob")

    def test_active_session_survives_until_account_is_disabled(self):
        self.client.force_login(
            self.user, backend="judge.authentication.CustomModelBackend"
        )
        response = self.client.get("/")
        self.assertEqual(response.wsgi_request.profile.language_id, self.language.pk)
        self.assertEqual(self.client.session[SESSION_KEY], str(self.user.pk))

        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.client.get("/")
        self.assertNotIn(SESSION_KEY, self.client.session)

        self.user.is_active = True
        self.user.save(update_fields=["is_active"])
        self.assertTrue(self.client.get("/").wsgi_request.user.is_anonymous)

    @override_settings(
        AUTHENTICATION_BACKENDS=[
            "django.contrib.auth.backends.AllowAllUsersModelBackend"
        ]
    )
    def test_backend_returning_inactive_user_logs_out_before_view(self):
        self.client.force_login(self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        response = self.client.get("/")
        self.assertTrue(response.wsgi_request.user.is_anonymous)
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_anonymous_session_keeps_preferences(self):
        session = self.client.session
        session["theme"] = "dark"
        session.save()
        self.client.get("/")
        self.assertEqual(self.client.session["theme"], "dark")
