from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from celery.exceptions import Retry
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from registration.models import RegistrationProfile

import judge.models.profile as profile_models
from judge.models import (
    Language,
    Profile,
    ProfileModerationCase,
    RequestMetric,
    UsernameModerationCase,
)
from judge.models.profile import get_profile_public_identity
from judge.tasks.username_moderation import (
    PROFILE_ABOUT_MODERATION_SYSTEM_PROMPT,
    PROFILE_MODERATION_RETRY_DELAYS,
    USERNAME_MODERATION_SYSTEM_PROMPT,
    moderate_profile_case_task,
    moderate_username_task,
    parse_username_moderation_response,
    retry_or_mark_profile_moderation_failure,
)
from llm_service import config as llm_config


@override_settings(PROFILE_MODERATION_BATCH_ENABLED=False)
class UsernameModerationTaskTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )

    def setUp(self):
        llm_config._config = None
        self.addCleanup(setattr, llm_config, "_config", None)

    def test_username_prompt_blocks_clear_gambling_patterns_without_extra_context(self):
        self.assertIn(
            '"bet" plus digits/random characters', USERNAME_MODERATION_SYSTEM_PROMPT
        )
        self.assertIn("sufficient evidence to BLOCK", USERNAME_MODERATION_SYSTEM_PROMPT)
        self.assertIn("Do not choose REVIEW", USERNAME_MODERATION_SYSTEM_PROMPT)

    def test_username_prompt_protects_normal_words_with_short_fragments(self):
        self.assertIn('"Betty"', USERNAME_MODERATION_SYSTEM_PROMPT)
        self.assertIn('"bettercoder"', USERNAME_MODERATION_SYSTEM_PROMPT)
        self.assertIn('"alphabet"', USERNAME_MODERATION_SYSTEM_PROMPT)
        self.assertIn('"beta_test"', USERNAME_MODERATION_SYSTEM_PROMPT)

    def test_profile_prompt_blocks_obvious_advertising_without_link_access(self):
        self.assertIn(
            "BLOCK obvious gambling or commercial spam",
            PROFILE_ABOUT_MODERATION_SYSTEM_PROMPT,
        )
        self.assertIn(
            "Do not choose REVIEW merely",
            PROFILE_ABOUT_MODERATION_SYSTEM_PROMPT,
        )

    def test_parse_username_moderation_json_response(self):
        result = parse_username_moderation_response(
            '{"decision":"block","category":"gambling","confidence":0.97,'
            '"reason":"Gambling brand spam"}'
        )

        self.assertEqual(result["decision"], UsernameModerationCase.DECISION_BLOCK)
        self.assertEqual(result["category"], UsernameModerationCase.CATEGORY_GAMBLING)
        self.assertEqual(result["confidence"], 0.97)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_high_confidence_block_disables_and_hides_user(self, call_llm):
        call_llm.return_value = (
            '{"decision":"block","category":"offensive","confidence":0.95,'
            '"reason":"Offensive username"}'
        )
        user = User.objects.create_user(username="badname")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        result = moderate_username_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertEqual(result["decision"], UsernameModerationCase.DECISION_BLOCK)
        self.assertFalse(user.is_active)
        self.assertTrue(case.public_identity_hidden)
        self.assertEqual(case.status, UsernameModerationCase.STATUS_REVIEWED)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_block_disables_and_hides_user_regardless_of_confidence(self, call_llm):
        call_llm.return_value = (
            '{"decision":"block","category":"gambling","confidence":0.82,'
            '"reason":"Likely gambling username"}'
        )
        user = User.objects.create_user(username="maybe_badname")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        moderate_username_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertTrue(case.public_identity_hidden)
        self.assertEqual(case.status, UsernameModerationCase.STATUS_REVIEWED)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_BLOCK)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_review_decision_stays_pending_for_human_review(self, call_llm):
        call_llm.return_value = (
            '{"decision":"review","category":"other","confidence":0.55,'
            '"reason":"Ambiguous joke"}'
        )
        user = User.objects.create_user(username="maybe_ok")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        moderate_username_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(case.public_identity_hidden)
        self.assertEqual(case.status, UsernameModerationCase.STATUS_PENDING)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_REVIEW)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm", return_value=None)
    def test_empty_response_schedules_retry_without_creating_review(self, call_llm):
        user = User.objects.create_user(username="retry_later")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        with patch.object(
            moderate_username_task, "retry", side_effect=Retry()
        ) as retry:
            with self.assertRaises(Retry):
                moderate_username_task(case.id)

        case.refresh_from_db()
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_PENDING)
        self.assertEqual(case.category, UsernameModerationCase.CATEGORY_OTHER)
        self.assertIsNone(case.confidence)
        self.assertIn("retry 1 of 4 scheduled", case.reason)
        retry.assert_called_once_with(countdown=PROFILE_MODERATION_RETRY_DELAYS[0])

    def test_exhausted_retries_create_explicit_failed_review(self):
        user = User.objects.create_user(username="retry_exhausted")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)
        task = SimpleNamespace(
            request=SimpleNamespace(retries=len(PROFILE_MODERATION_RETRY_DELAYS)),
            retry=MagicMock(),
        )

        result = retry_or_mark_profile_moderation_failure(task, case, None)

        case.refresh_from_db()
        self.assertIn("error", result)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_REVIEW)
        self.assertEqual(case.category, UsernameModerationCase.CATEGORY_OTHER)
        self.assertIsNone(case.confidence)
        self.assertIn("failed after retry attempts", case.reason)
        task.retry.assert_not_called()

    @patch(
        "judge.tasks.username_moderation.get_config", side_effect=ValueError("no key")
    )
    def test_missing_llm_config_leaves_case_for_review(self, get_config):
        user = User.objects.create_user(username="config_missing")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        with self.assertLogs("judge.tasks.username_moderation", level="ERROR"):
            result = moderate_username_task(case.id)

        case.refresh_from_db()
        self.assertIn("error", result)
        self.assertEqual(case.status, UsernameModerationCase.STATUS_PENDING)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_REVIEW)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_safe_audit_case_can_be_deleted_after_ai_review(self, call_llm):
        call_llm.return_value = (
            '{"decision":"allow","category":"safe","confidence":0.92,'
            '"reason":"Safe username"}'
        )
        user = User.objects.create_user(username="safe_audit_user")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            source=UsernameModerationCase.SOURCE_AUDIT,
        )

        result = moderate_username_task(case.id, delete_safe_case=True)

        self.assertEqual(result["status"], "deleted")
        self.assertFalse(UsernameModerationCase.objects.filter(id=case.id).exists())

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_about_moderation_uses_profile_prompt(self, call_llm):
        call_llm.return_value = (
            '{"decision":"allow","category":"safe","confidence":0.94,'
            '"reason":"Normal profile"}'
        )
        user = User.objects.create_user(username="about_safe_user")
        Profile.objects.create(
            user=user,
            language=self.language,
            about="I like Python and share my GitHub projects.",
        )
        case = ProfileModerationCase.objects.create(
            user=user,
            target=ProfileModerationCase.TARGET_ABOUT,
            username=user.username,
            value_snapshot="I like Python and share my GitHub projects.",
            source=ProfileModerationCase.SOURCE_PROFILE_EDIT,
        )

        result = moderate_profile_case_task(case.id)

        self.assertEqual(result["decision"], ProfileModerationCase.DECISION_ALLOW)
        prompt = call_llm.call_args.kwargs["system_prompt"]
        self.assertIn("Default to allow", prompt)
        self.assertIn("public self-description", prompt)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_about_spam_block_disables_user_and_hides_identity(self, call_llm):
        call_llm.return_value = (
            '{"decision":"block","category":"spam","confidence":0.96,'
            '"reason":"Scam profile text"}'
        )
        user = User.objects.create_user(username="about_block_user", is_active=True)
        Profile.objects.create(
            user=user,
            language=self.language,
            about="Click this fake support login to win prizes",
        )
        case = ProfileModerationCase.objects.create(
            user=user,
            target=ProfileModerationCase.TARGET_ABOUT,
            username=user.username,
            value_snapshot="Click this fake support login to win prizes",
            source=ProfileModerationCase.SOURCE_PROFILE_EDIT,
        )

        moderate_profile_case_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertTrue(case.public_identity_hidden)
        self.assertEqual(case.status, ProfileModerationCase.STATUS_REVIEWED)
        self.assertEqual(case.decision, ProfileModerationCase.DECISION_BLOCK)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_about_offensive_block_also_disables_user(self, call_llm):
        call_llm.return_value = (
            '{"decision":"block","category":"offensive","confidence":0.96,'
            '"reason":"Offensive profile text"}'
        )
        user = User.objects.create_user(username="about_offensive_user", is_active=True)
        Profile.objects.create(
            user=user,
            language=self.language,
            about="Targeted offensive profile text",
        )
        case = ProfileModerationCase.objects.create(
            user=user,
            target=ProfileModerationCase.TARGET_ABOUT,
            username=user.username,
            value_snapshot="Targeted offensive profile text",
            source=ProfileModerationCase.SOURCE_PROFILE_EDIT,
        )

        moderate_profile_case_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertTrue(case.public_identity_hidden)
        self.assertEqual(case.status, ProfileModerationCase.STATUS_REVIEWED)
        self.assertEqual(case.decision, ProfileModerationCase.DECISION_BLOCK)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_stale_about_case_does_not_hide_identity(self, call_llm):
        user = User.objects.create_user(username="about_stale_user", is_active=True)
        profile = Profile.objects.create(
            user=user,
            language=self.language,
            about="Fixed safe profile text",
        )
        case = ProfileModerationCase.objects.create(
            user=user,
            target=ProfileModerationCase.TARGET_ABOUT,
            username=user.username,
            value_snapshot="Old unsafe profile text",
            source=ProfileModerationCase.SOURCE_PROFILE_EDIT,
        )

        result = moderate_profile_case_task(case.id)

        call_llm.assert_not_called()
        case.refresh_from_db()
        self.assertEqual(
            result, {"skipped": True, "reason": "stale profile self-description"}
        )
        self.assertEqual(case.status, ProfileModerationCase.STATUS_REVIEWED)
        self.assertEqual(case.decision, ProfileModerationCase.DECISION_ALLOW)
        self.assertFalse(case.public_identity_hidden)
        self.assertEqual(profile.get_public_username(), user.username)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_human_decision_during_ai_call_is_not_overwritten(self, call_llm):
        user = User.objects.create_user(username="human_decision_user")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        def disable_during_call(*args, **kwargs):
            case.disable_user()
            return (
                '{"decision":"allow","category":"safe","confidence":0.99,'
                '"reason":"Safe username"}'
            )

        call_llm.side_effect = disable_during_call

        result = moderate_username_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertEqual(result, {"skipped": True, "reason": "already reviewed"})
        self.assertFalse(user.is_active)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_BLOCK)
        self.assertTrue(case.public_identity_hidden)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_username_change_during_ai_call_makes_case_stale(self, call_llm):
        user = User.objects.create_user(username="old_name")
        Profile.objects.create(user=user, language=self.language)
        case = UsernameModerationCase.objects.create(user=user, username=user.username)

        def respond(*args, **kwargs):
            user.username = "corrected_name"
            user.save(update_fields=["username"])
            return (
                '{"decision":"block","category":"spam","confidence":0.99,'
                '"reason":"Flagged old username"}'
            )

        call_llm.side_effect = respond

        self.assertEqual(
            moderate_username_task(case.pk),
            {"skipped": True, "reason": "stale username"},
        )
        user.refresh_from_db()
        case.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_ALLOW)
        self.assertFalse(case.public_identity_hidden)

    @override_settings(POE_API_KEY="test-key")
    @patch("judge.tasks.username_moderation.LLMService.call_llm")
    def test_about_change_during_ai_call_makes_case_stale(self, call_llm):
        user = User.objects.create_user(username="about_changed_during_call")
        profile = Profile.objects.create(
            user=user,
            language=self.language,
            about="Old promotional profile text",
        )
        case = ProfileModerationCase.objects.create(
            user=user,
            target=ProfileModerationCase.TARGET_ABOUT,
            username=user.username,
            value_snapshot=profile.about,
            source=ProfileModerationCase.SOURCE_PROFILE_EDIT,
        )

        def change_about_during_call(*args, **kwargs):
            profile.about = "Updated safe profile text"
            profile.save(update_fields=["about"])
            return (
                '{"decision":"block","category":"spam","confidence":0.99,'
                '"reason":"Promotional profile"}'
            )

        call_llm.side_effect = change_about_during_call

        result = moderate_profile_case_task(case.id)

        user.refresh_from_db()
        case.refresh_from_db()
        self.assertEqual(
            result, {"skipped": True, "reason": "stale profile self-description"}
        )
        self.assertTrue(user.is_active)
        self.assertEqual(case.decision, ProfileModerationCase.DECISION_ALLOW)
        self.assertFalse(case.public_identity_hidden)


@override_settings(LANGUAGE_CODE="en")
class UsernameModerationDisplayTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )

    def setUp(self):
        cache.clear()

    def test_disabled_hidden_profile_shows_disabled_user_to_public(self):
        user = User.objects.create_user(username="offensive_name", is_active=False)
        profile = Profile.objects.create(
            user=user, language=self.language, about="public profile text"
        )
        UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            decision=UsernameModerationCase.DECISION_BLOCK,
            status=UsernameModerationCase.STATUS_REVIEWED,
            public_identity_hidden=True,
        )

        response = self.client.get(reverse("user_page", args=[user.username]))

        self.assertContains(response, "This user is disabled.")
        self.assertNotContains(response, "public profile text")
        self.assertEqual(profile.get_public_username(), "Disabled user")

    def test_active_hidden_profile_uses_disabled_user_public_name(self):
        user = User.objects.create_user(username="hidden_active_name", is_active=True)
        profile = Profile.objects.create(
            user=user, language=self.language, about="public profile text"
        )
        UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
            status=UsernameModerationCase.STATUS_PENDING,
            public_identity_hidden=True,
        )

        response = self.client.get(reverse("user_page", args=[user.username]))

        self.assertContains(response, "Disabled user")
        self.assertNotContains(response, "public profile text")
        self.assertEqual(profile.get_public_username(), "Disabled user")

    @patch("judge.views.user.queue_profile_moderation_case")
    def test_profile_edit_creates_about_moderation_case(self, delay):
        user = User.objects.create_user(username="profile_edit_user", password="pw")
        profile = Profile.objects.create(user=user, language=self.language)
        self.client.login(username="profile_edit_user", password="pw")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("user_edit_profile"),
                {
                    "first_name": "",
                    "last_name": "",
                    "about": "Visit my GitHub for programming projects.",
                    "timezone": profile.timezone,
                    "language": self.language.id,
                    "ace_theme": profile.ace_theme,
                    "profile_image": "",
                    "background_image": "",
                    "tshirt_size": "",
                    "date_of_birth": "",
                    "address": "",
                },
            )

        self.assertEqual(response.status_code, 302)
        case = ProfileModerationCase.objects.get(user=user)
        self.assertEqual(case.target, ProfileModerationCase.TARGET_ABOUT)
        self.assertEqual(
            case.value_snapshot, "Visit my GitHub for programming projects."
        )
        self.assertEqual(case.source, ProfileModerationCase.SOURCE_PROFILE_EDIT)
        delay.assert_called_once_with(case.id)

    def test_user_list_renders_references_to_hidden_users(self):
        user = User.objects.create_user(username="hidden_reference_name")
        Profile.objects.create(
            user=user,
            language=self.language,
            about="[user:hidden_reference_name]",
        )
        UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
            status=UsernameModerationCase.STATUS_PENDING,
            public_identity_hidden=True,
        )

        response = self.client.get(reverse("user_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Disabled user")

    def test_user_active_change_invalidates_public_identity_cache(self):
        user = User.objects.create_user(username="cache_active_user", is_active=True)
        profile = Profile.objects.create(user=user, language=self.language)

        self.assertFalse(profile.is_disabled())
        user.is_active = False
        user.save(update_fields=["is_active"])

        self.assertTrue(Profile.objects.get(id=profile.id).is_disabled())
        get_profile_public_identity.dirty(profile.id)

    def test_staff_can_see_hidden_disabled_username(self):
        user = User.objects.create_user(username="offensive_name", is_active=False)
        Profile.objects.create(
            user=user, language=self.language, about="public profile text"
        )
        UsernameModerationCase.objects.create(
            user=user,
            username=user.username,
            decision=UsernameModerationCase.DECISION_BLOCK,
            status=UsernameModerationCase.STATUS_REVIEWED,
            public_identity_hidden=True,
        )
        staff = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="pw"
        )
        Profile.objects.create(user=staff, language=self.language)
        self.client.login(username="admin", password="pw")

        response = self.client.get(reverse("user_page", args=[user.username]))

        self.assertContains(response, "offensive_name")
        self.assertContains(response, "public profile text")

    def test_public_identity_prefetch_keeps_username_rendering_constant_query(self):
        users = [
            User.objects.create_user(username="public_identity_%d" % i)
            for i in range(3)
        ]
        profiles = [
            Profile.objects.create(user=user, language=self.language) for user in users
        ]
        UsernameModerationCase.objects.create(
            user=users[1],
            username=users[1].username,
            decision=UsernameModerationCase.DECISION_BLOCK,
            status=UsernameModerationCase.STATUS_REVIEWED,
            public_identity_hidden=True,
        )
        profile_ids = [profile.id for profile in profiles]
        cache.clear()
        Language.get_default_language_pk()

        with self.assertNumQueries(1):
            cached_profiles = Profile.get_cached_instances(*profile_ids)
            Profile.prefetch_cache_public_identity(*profile_ids)
            usernames = [profile.get_public_username() for profile in cached_profiles]

        self.assertEqual(
            usernames,
            ["public_identity_0", "Disabled user", "public_identity_2"],
        )

    def test_legacy_profile_cache_without_identity_fields_falls_back_to_db(self):
        hidden_user = User.objects.create_user(
            username="legacy_cache_user", is_active=True
        )
        hidden_profile = Profile.objects.create(
            user=hidden_user, language=self.language
        )
        UsernameModerationCase.objects.create(
            user=hidden_user,
            username=hidden_user.username,
            public_identity_hidden=True,
        )
        inactive_user = User.objects.create_user(
            username="legacy_inactive_user", is_active=False
        )
        inactive_profile = Profile.objects.create(
            user=inactive_user, language=self.language
        )

        with patch.object(
            profile_models._get_profile,
            "batch",
            return_value=[
                {"username": hidden_user.username},
                {"username": inactive_user.username},
            ],
        ):
            with self.assertNumQueries(1):
                identities = profile_models._get_profile_public_identity_batch(
                    [(hidden_profile.id,), (inactive_profile.id,)]
                )

        self.assertEqual(
            identities,
            [
                {"is_active": True, "public_identity_hidden": True},
                {"is_active": False, "public_identity_hidden": False},
            ],
        )


@override_settings(LANGUAGE_CODE="en")
class UsernameModerationInternalViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="pw"
        )
        self.admin_profile = Profile.objects.create(
            user=self.admin, language=self.language
        )
        self.user = User.objects.create_user(username="case_user")
        Profile.objects.create(user=self.user, language=self.language)
        self.case = UsernameModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
            category=UsernameModerationCase.CATEGORY_OTHER,
        )

    def test_anonymous_cannot_read_or_change_moderation_cases(self):
        url = reverse("internal_profile_moderation")
        for method in (self.client.get, self.client.post):
            response = method(url, {"case": self.case.id, "action": "disable"})
            self.assertEqual(response.status_code, 302)
            self.assertIn("/accounts/login/?next=", response.url)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_regular_user_cannot_read_or_change_moderation_cases(self):
        self.client.force_login(self.user)
        url = reverse("internal_profile_moderation")
        self.assertEqual(self.client.get(url).status_code, 403)
        response = self.client.post(url, {"case": self.case.id, "action": "disable"})
        self.assertEqual(response.status_code, 403)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_moderation_actions_require_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        response = client.post(
            reverse("internal_profile_moderation"),
            {"case": self.case.id, "action": "disable"},
        )
        self.assertEqual(response.status_code, 403)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_internal_page_lists_cases(self):
        allowed_user = User.objects.create_user(username="allowed_user")
        Profile.objects.create(user=allowed_user, language=self.language)
        UsernameModerationCase.objects.create(
            user=allowed_user,
            username=allowed_user.username,
            status=UsernameModerationCase.STATUS_REVIEWED,
            decision=UsernameModerationCase.DECISION_ALLOW,
            category=UsernameModerationCase.CATEGORY_SAFE,
        )
        self.client.login(username="admin", password="pw")

        response = self.client.get(reverse("internal_username_moderation"))

        self.assertContains(response, "case_user")
        self.assertContains(response, "Needs review")
        self.assertNotContains(response, "allowed_user")
        self.assertContains(response, "username-action-column")
        self.assertNotContains(response, "Reviewed")

    def test_internal_page_offers_bulk_disable_for_active_users(self):
        UsernameModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            target=UsernameModerationCase.TARGET_ABOUT,
            value_snapshot="Second case for the same user",
            decision=UsernameModerationCase.DECISION_REVIEW,
        )
        self.client.login(username="admin", password="pw")

        response = self.client.get(reverse("internal_username_moderation"))

        self.assertContains(response, 'name="action" value="disable_page"')
        self.assertContains(response, "Disable all active users on this page (1)")
        self.assertEqual(len(response.context["bulk_disable_case_ids"]), 2)

    def test_internal_page_offers_ai_rerun_only_for_needs_review_cases(self):
        self.case.is_automated = True
        self.case.save(update_fields=["is_automated", "updated_at"])
        queued_user = User.objects.create_user(username="queued_case_user")
        Profile.objects.create(user=queued_user, language=self.language)
        UsernameModerationCase.objects.create(
            user=queued_user,
            username=queued_user.username,
            decision=UsernameModerationCase.DECISION_PENDING,
        )
        self.client.login(username="admin", password="pw")

        response = self.client.get(reverse("internal_username_moderation"))

        self.assertContains(response, 'name="action" value="rerun_page"')
        self.assertContains(response, "Rerun AI for Needs review on this page (1)")

    def test_internal_page_distinguishes_ai_failure_from_scored_review(self):
        self.case.is_automated = True
        self.case.reason = "AI moderation returned an unparsable response."
        self.case.save(update_fields=["is_automated", "reason", "updated_at"])
        scored_user = User.objects.create_user(username="scored_review")
        Profile.objects.create(user=scored_user, language=self.language)
        UsernameModerationCase.objects.create(
            user=scored_user,
            username=scored_user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
            category=UsernameModerationCase.CATEGORY_SPAM,
            confidence=0.62,
            is_automated=True,
        )
        self.client.login(username="admin", password="pw")

        response = self.client.get(reverse("internal_username_moderation"))

        self.assertContains(response, '<span class="red">Error</span>', html=True)
        self.assertContains(
            response, '<span class="blue">Needs review</span>', html=True
        )
        self.assertContains(response, "62%")

    def test_disable_action_disables_and_hides_identity(self):
        self.client.login(username="admin", password="pw")

        response = self.client.post(
            reverse("internal_username_moderation"),
            {"case": self.case.id, "action": "disable"},
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.case.public_identity_hidden)
        self.assertEqual(self.case.moderator, self.admin_profile)

    def test_bulk_disable_disables_unique_active_users_and_resolves_page_cases(self):
        duplicate_case = UsernameModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            target=UsernameModerationCase.TARGET_ABOUT,
            value_snapshot="Second case for the same user",
            decision=UsernameModerationCase.DECISION_REVIEW,
        )
        second_user = User.objects.create_user(username="second_case_user")
        second_profile = Profile.objects.create(
            user=second_user, language=self.language
        )
        second_case = UsernameModerationCase.objects.create(
            user=second_user,
            username=second_user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
        )
        unrelated_user = User.objects.create_user(username="unrelated_case_user")
        Profile.objects.create(user=unrelated_user, language=self.language)
        unrelated_case = UsernameModerationCase.objects.create(
            user=unrelated_user,
            username=unrelated_user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
        )
        profile_identity = get_profile_public_identity(self.user.profile.id)
        second_identity = get_profile_public_identity(second_profile.id)
        self.assertTrue(profile_identity["is_active"])
        self.assertTrue(second_identity["is_active"])
        self.client.login(username="admin", password="pw")
        url = reverse("internal_username_moderation") + "?decision=review"

        with (
            self.captureOnCommitCallbacks(execute=True),
            patch("judge.views.internal.invalidate_top_users_on_commit") as invalidate,
        ):
            response = self.client.post(
                url,
                {
                    "cases": [self.case.id, duplicate_case.id, second_case.id],
                    "action": "disable_page",
                },
            )

        self.assertRedirects(response, url, fetch_redirect_response=False)
        invalidate.assert_called_once()
        self.assertCountEqual(
            invalidate.call_args.args[0], [self.user.profile.id, second_profile.id]
        )
        self.user.refresh_from_db()
        second_user.refresh_from_db()
        unrelated_user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertFalse(second_user.is_active)
        self.assertTrue(unrelated_user.is_active)
        for case in (self.case, duplicate_case, second_case):
            case.refresh_from_db()
            self.assertEqual(case.status, UsernameModerationCase.STATUS_REVIEWED)
            self.assertEqual(case.decision, UsernameModerationCase.DECISION_BLOCK)
            self.assertTrue(case.public_identity_hidden)
            self.assertEqual(case.moderator, self.admin_profile)
        unrelated_case.refresh_from_db()
        self.assertEqual(
            unrelated_case.decision, UsernameModerationCase.DECISION_REVIEW
        )
        self.assertTrue(
            get_profile_public_identity(self.user.profile.id)["public_identity_hidden"]
        )
        self.assertFalse(get_profile_public_identity(second_profile.id)["is_active"])

    def test_bulk_disable_rejects_more_cases_than_one_page(self):
        self.client.login(username="admin", password="pw")

        response = self.client.post(
            reverse("internal_username_moderation"),
            {
                "cases": list(range(1, 52)),
                "action": "disable_page",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    @patch("judge.views.internal.queue_profile_moderation_case")
    def test_ai_rerun_queues_only_pending_needs_review_cases(self, delay):
        unrelated_user = User.objects.create_user(username="queued_unrelated_user")
        Profile.objects.create(user=unrelated_user, language=self.language)
        unrelated_case = UsernameModerationCase.objects.create(
            user=unrelated_user,
            username=unrelated_user.username,
            decision=UsernameModerationCase.DECISION_REVIEW,
            category=UsernameModerationCase.CATEGORY_SPAM,
            confidence=0.75,
        )
        already_queued_user = User.objects.create_user(username="already_queued_user")
        Profile.objects.create(user=already_queued_user, language=self.language)
        already_queued_case = UsernameModerationCase.objects.create(
            user=already_queued_user,
            username=already_queued_user.username,
            decision=UsernameModerationCase.DECISION_PENDING,
        )
        self.case.category = UsernameModerationCase.CATEGORY_GAMBLING
        self.case.confidence = 0.8
        self.case.raw_response = {"decision": "review"}
        self.case.is_automated = True
        self.case.save(
            update_fields=[
                "category",
                "confidence",
                "raw_response",
                "is_automated",
                "updated_at",
            ]
        )
        self.client.login(username="admin", password="pw")
        url = reverse("internal_username_moderation") + "?decision=review"

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                url,
                {
                    "cases": [
                        self.case.id,
                        self.case.id,
                        unrelated_case.id,
                        already_queued_case.id,
                    ],
                    "action": "rerun_page",
                },
            )

        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.case.refresh_from_db()
        self.assertEqual(self.case.decision, UsernameModerationCase.DECISION_PENDING)
        self.assertEqual(self.case.category, UsernameModerationCase.CATEGORY_OTHER)
        self.assertIsNone(self.case.confidence)
        self.assertIsNone(self.case.raw_response)
        self.assertIn("Queued for AI moderation rerun", self.case.reason)
        delay.assert_called_once_with(self.case.id)
        unrelated_case.refresh_from_db()
        self.assertEqual(
            unrelated_case.decision, UsernameModerationCase.DECISION_REVIEW
        )
        already_queued_case.refresh_from_db()
        self.assertEqual(
            already_queued_case.decision, UsernameModerationCase.DECISION_PENDING
        )

    def test_allow_does_not_restore_account_or_overwrite_block_history(self):
        self.case.disable_user()
        other_case = ProfileModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            target=ProfileModerationCase.TARGET_ABOUT,
        )
        self.client.force_login(self.admin)
        url = reverse("internal_username_moderation")

        self.client.post(url, {"case": other_case.pk, "action": "allow"})
        self.client.post(url, {"case": self.case.pk, "action": "allow"})

        self.user.refresh_from_db()
        self.case.refresh_from_db()
        other_case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.case.public_identity_hidden)
        self.assertEqual(self.case.decision, ProfileModerationCase.DECISION_BLOCK)
        self.assertEqual(other_case.decision, ProfileModerationCase.DECISION_ALLOW)
        self.assertEqual(other_case.moderator, self.admin_profile)

    def test_legacy_visibility_actions_no_longer_change_account(self):
        self.client.force_login(self.admin)
        url = reverse("internal_username_moderation")
        response = self.client.get(url)
        self.assertNotContains(response, 'name="action" value="hide"')
        self.assertNotContains(response, 'name="action" value="unhide"')
        self.client.post(url, {"case": self.case.pk, "action": "hide"})
        self.case.refresh_from_db()
        self.assertFalse(self.case.public_identity_hidden)

        self.case.disable_user()
        self.client.post(url, {"case": self.case.pk, "action": "unhide"})
        self.case.refresh_from_db()
        self.assertTrue(self.case.public_identity_hidden)

    def test_restore_clears_all_identity_flags_and_logs_reason(self):
        self.case.disable_user()
        other_case = ProfileModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            target=ProfileModerationCase.TARGET_ABOUT,
            value_snapshot="Blocked bio",
        )
        other_case.disable_user()
        profile_id = self.user.profile.id
        self.assertTrue(
            get_profile_public_identity(profile_id)["public_identity_hidden"]
        )
        self.client.force_login(self.admin)
        url = reverse("internal_username_moderation")
        page = self.client.get(url)
        self.assertContains(page, "Restore account")
        account_hidden_at = other_case.updated_at.isoformat()
        self.assertContains(
            page, f'name="account_hidden_at" value="{account_hidden_at}"'
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                url,
                {
                    "case": self.case.pk,
                    "action": "restore",
                    "reason": "Reviewed both cases",
                    "confirm_restore": "yes",
                    "account_hidden_at": account_hidden_at,
                },
            )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        for case in (self.case, other_case):
            case.refresh_from_db()
            self.assertFalse(case.public_identity_hidden)
            self.assertEqual(case.decision, ProfileModerationCase.DECISION_BLOCK)
        self.assertFalse(
            get_profile_public_identity(profile_id)["public_identity_hidden"]
        )
        self.assertIn(
            "Reviewed both cases",
            LogEntry.objects.get(
                user=self.admin, object_id=str(self.user.pk)
            ).change_message,
        )

    def test_restore_requires_confirmation_and_resolved_cases(self):
        self.case.disable_user()
        self.client.force_login(self.admin)
        url = reverse("internal_username_moderation")
        data = {
            "case": self.case.pk,
            "action": "restore",
            "reason": "Reviewed eligibility",
            "account_hidden_at": self.case.updated_at.isoformat(),
        }
        self.client.post(url, data)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

        ProfileModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            target=ProfileModerationCase.TARGET_ABOUT,
            value_snapshot="Pending profile text",
        )
        self.client.post(url, {**data, "confirm_restore": "yes"})
        self.user.refresh_from_db()
        self.case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.case.public_identity_hidden)
        self.assertFalse(LogEntry.objects.filter(user=self.admin).exists())

    def test_restore_rejects_a_form_older_than_a_new_block(self):
        self.case.disable_user()
        self.client.force_login(self.admin)
        url = reverse("internal_username_moderation")
        page = self.client.get(url)
        account_hidden_at = self.case.updated_at.isoformat()
        self.assertContains(
            page, f'name="account_hidden_at" value="{account_hidden_at}"'
        )

        another_case = ProfileModerationCase.objects.create(
            user=self.user,
            username=self.user.username,
            target=ProfileModerationCase.TARGET_ABOUT,
            value_snapshot="A newly blocked bio",
        )
        another_case.disable_user()
        response = self.client.post(
            url,
            {
                "case": self.case.pk,
                "action": "restore",
                "reason": "Reviewed the original block",
                "confirm_restore": "yes",
                "account_hidden_at": account_hidden_at,
            },
        )

        self.assertIn(
            "The suspension changed. Reload the page and review the cases before restoring the account.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        self.user.refresh_from_db()
        another_case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(another_case.public_identity_hidden)
        self.assertFalse(LogEntry.objects.filter(user=self.admin).exists())

    def test_restore_rolls_back_when_audit_record_fails(self):
        self.case.disable_user()
        self.client.force_login(self.admin)
        url = reverse("internal_username_moderation")
        with patch(
            "judge.views.internal.LogEntry.objects.create", side_effect=RuntimeError
        ):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    url,
                    {
                        "case": self.case.pk,
                        "action": "restore",
                        "reason": "Reviewed cases",
                        "confirm_restore": "yes",
                        "account_hidden_at": self.case.updated_at.isoformat(),
                    },
                )

        self.user.refresh_from_db()
        self.case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(self.case.public_identity_hidden)

    def test_restore_rejects_an_unverified_registration(self):
        self.case.disable_user()
        RegistrationProfile.objects.create_profile(self.user)
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("internal_username_moderation"),
            {
                "case": self.case.pk,
                "action": "restore",
                "reason": "Checked cases",
                "confirm_restore": "yes",
                "account_hidden_at": self.case.updated_at.isoformat(),
            },
        )
        self.assertIn(
            "Verify the user's registration before restoring this account.",
            [str(message) for message in get_messages(response.wsgi_request)],
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_restore_does_not_reactivate_an_inactive_visible_account(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.client.force_login(self.admin)
        self.client.post(
            reverse("internal_username_moderation"),
            {
                "case": self.case.pk,
                "action": "restore",
                "reason": "Checked",
                "confirm_restore": "yes",
            },
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)


@override_settings(LANGUAGE_CODE="en")
class UsernameModerationUserAdminTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )
        cls.admin_user = User.objects.create_superuser(
            username="admin", password="pw", email="admin@example.com"
        )
        cls.admin_profile = Profile.objects.create(
            user=cls.admin_user,
            language=cls.language,
        )

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="admin_form_user")
        self.profile = Profile.objects.create(user=self.user, language=self.language)
        self.url = reverse("admin:auth_user_change", args=(self.user.pk,))
        self.client.force_login(self.admin_user)

    def suspend(self):
        case = ProfileModerationCase.objects.create(
            user=self.user, username=self.user.username
        )
        case.disable_user()
        return case

    def form_data(self, was_active, was_hidden, **changes):
        return {
            "username": self.user.username,
            "initial-is_active": str(was_active),
            "initial-hide_public_identity": str(was_hidden),
            **changes,
        }

    def test_superuser_can_restore_sign_in_and_visibility_in_one_save(self):
        case = self.suspend()
        RegistrationProfile.objects.create_profile(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, 'name="is_active"')
        self.assertContains(response, 'name="hide_public_identity"')
        self.assertContains(
            response, 'name="initial-hide_public_identity" value="True"'
        )
        self.assertTrue(
            get_profile_public_identity(self.profile.pk)["public_identity_hidden"]
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url, self.form_data(False, True, is_active="on")
            )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        case.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertFalse(case.public_identity_hidden)
        self.assertEqual(case.decision, ProfileModerationCase.DECISION_BLOCK)
        self.assertFalse(RegistrationProfile.objects.get(user=self.user).activated)
        self.assertFalse(
            get_profile_public_identity(self.profile.pk)["public_identity_hidden"]
        )
        log = LogEntry.objects.get(user=self.admin_user, object_id=str(self.user.pk))
        self.assertIn("Active", log.get_change_message())
        self.assertIn("Public identity hidden", log.get_change_message())

    def test_superuser_can_hide_an_inactive_account(self):
        response = self.client.post(
            self.url, self.form_data(True, False, hide_public_identity="on")
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        case = ProfileModerationCase.objects.get(
            user=self.user, public_identity_hidden=True
        )
        self.assertEqual(case.source, ProfileModerationCase.SOURCE_MANUAL)
        self.assertEqual(case.status, ProfileModerationCase.STATUS_REVIEWED)
        self.assertEqual(case.moderator, self.admin_profile)

    def test_superuser_cannot_save_an_active_hidden_account(self):
        response = self.client.post(
            self.url,
            self.form_data(True, False, is_active="on", hide_public_identity="on"),
        )

        self.assertContains(
            response, "An active account cannot have a hidden public identity."
        )
        self.assertFalse(ProfileModerationCase.objects.filter(user=self.user).exists())
        self.assertFalse(LogEntry.objects.filter(user=self.admin_user).exists())

    def test_stale_admin_form_cannot_undo_a_new_suspension(self):
        case = self.suspend()
        response = self.client.post(
            self.url, self.form_data(True, False, is_active="on", first_name="Updated")
        )

        self.assertContains(response, "Account visibility or activity changed.")
        self.user.refresh_from_db()
        case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(case.public_identity_hidden)
        self.assertEqual(self.user.first_name, "")

    def test_staff_user_cannot_edit_either_flag(self):
        case = self.suspend()
        staff = User.objects.create_user(username="user_editor", is_staff=True)
        Profile.objects.create(user=staff, language=self.language)
        staff.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="auth", codename="change_user"
            )
        )
        self.client.force_login(staff)
        response = self.client.get(self.url)
        self.assertNotContains(response, 'name="is_active"')
        self.assertNotContains(response, 'name="hide_public_identity"')

        response = self.client.post(
            self.url, self.form_data(False, True, is_active="on", first_name="Updated")
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        case.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(case.public_identity_hidden)
        self.assertEqual(self.user.first_name, "Updated")


class UsernameModerationAuditCommandTest(TestCase):
    @patch(
        "judge.management.commands.audit_username_moderation.queue_profile_moderation_case"
    )
    def test_apply_creates_pending_case_and_queues_ai_task(self, delay):
        user = User.objects.create_user(username="regular_user")
        out = StringIO()

        call_command(
            "audit_username_moderation", "--apply", "--limit", "10", stdout=out
        )

        case = UsernameModerationCase.objects.get(user=user)
        self.assertEqual(case.source, UsernameModerationCase.SOURCE_AUDIT)
        self.assertEqual(case.decision, UsernameModerationCase.DECISION_PENDING)
        self.assertEqual(case.category, UsernameModerationCase.CATEGORY_OTHER)
        self.assertIsNone(case.confidence)
        delay.assert_called_once_with(case.id, delete_safe_case=True)
        self.assertIn("Created 1 case(s); queued 1 AI task(s)", out.getvalue())

    @patch(
        "judge.management.commands.audit_username_moderation.queue_profile_moderation_case"
    )
    def test_dry_run_does_not_create_cases_or_queue_tasks(self, delay):
        User.objects.create_user(username="regular_user")
        out = StringIO()

        call_command("audit_username_moderation", "--limit", "10", stdout=out)

        self.assertEqual(UsernameModerationCase.objects.count(), 0)
        delay.assert_not_called()
        self.assertIn("Found 1 AI username moderation candidate(s)", out.getvalue())

    def test_active_and_inactive_filters_are_mutually_exclusive(self):
        with self.assertRaises(CommandError):
            call_command(
                "audit_username_moderation",
                "--active-only",
                "--inactive-only",
                stdout=StringIO(),
            )


class ProfileModerationAuditCommandTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )

    @patch(
        "judge.management.commands.audit_profile_moderation."
        "queue_profile_moderation_case"
    )
    def test_about_target_creates_pending_case_and_queues_ai_task(self, delay):
        user = User.objects.create_user(username="about_audit_user")
        Profile.objects.create(
            user=user,
            language=self.language,
            about="I am learning competitive programming.",
        )
        out = StringIO()

        call_command(
            "audit_profile_moderation",
            "--target",
            "about",
            "--apply",
            "--limit",
            "10",
            stdout=out,
        )

        case = ProfileModerationCase.objects.get(user=user)
        self.assertEqual(case.target, ProfileModerationCase.TARGET_ABOUT)
        self.assertEqual(case.source, ProfileModerationCase.SOURCE_AUDIT)
        self.assertEqual(case.decision, ProfileModerationCase.DECISION_PENDING)
        self.assertEqual(case.value_snapshot, "I am learning competitive programming.")
        delay.assert_called_once_with(case.id, delete_safe_case=True)
        self.assertIn("Created 1 case(s); queued 1 AI task(s)", out.getvalue())


@override_settings(LANGUAGE_CODE="en")
class InternalRequestTimeTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="request_time_admin", email="admin@example.com", password="pw"
        )
        Profile.objects.create(user=self.admin, language=self.language)

    def create_metric(self, **kwargs):
        defaults = {
            "time": timezone.now(),
            "url_name": "problem_detail",
            "path": "/problem/a",
            "full_url": "http://testserver/problem/a",
            "method": "GET",
            "status_code": 200,
            "is_authenticated": False,
            "username": "",
            "response_time_ms": 100,
            "db_query_count": 2,
            "db_time_ms": 20,
            "cache_call_count": 3,
            "cache_time_ms": 4,
            "profiler": {},
        }
        defaults.update(kwargs)
        return RequestMetric.objects.create(**defaults)

    def test_request_time_handles_empty_metrics(self):
        self.client.login(username="request_time_admin", password="pw")

        response = self.client.get(reverse("internal_request_time"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "URL Name")
        self.assertContains(response, "Links")

    @override_settings(SLOW_REQUEST_THRESHOLD_SECONDS=1)
    def test_request_time_aggregates_recent_metric_data(self):
        now = timezone.now()
        self.create_metric(response_time_ms=100, time=now - timedelta(minutes=3))
        self.create_metric(response_time_ms=200, time=now - timedelta(minutes=2))
        self.create_metric(
            response_time_ms=1000,
            time=now - timedelta(minutes=1),
            profiler={
                "slowest_queries": [{"sql": "SELECT 1", "time_ms": 15, "many": False}]
            },
        )
        self.create_metric(
            url_name="contest_view",
            path="/contest/x",
            full_url="http://testserver/contest/x",
            response_time_ms=300,
            time=now,
        )
        self.client.login(username="request_time_admin", password="pw")

        response = self.client.get(reverse("internal_request_time"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Slowest")
        pages = {page["url_name"]: page for page in response.context["pages"]}
        self.assertAlmostEqual(pages["problem_detail"]["avg_time"], 433.333, places=2)
        self.assertEqual(pages["problem_detail"]["p95_time"], 1000)
        self.assertEqual(pages["problem_detail"]["max_time"], 1000)
        self.assertEqual(pages["problem_detail"]["slow_count"], 1)
        self.assertEqual(pages["problem_detail"]["profiled_count"], 1)
        self.assertAlmostEqual(pages["problem_detail"]["avg_cache_time"], 4, places=2)
        self.assertAlmostEqual(
            pages["problem_detail"]["avg_cache_call_count"], 3, places=2
        )
        detail_response = self.client.get(
            reverse("internal_request_time_detail") + "?url_name=problem_detail"
        )
        self.assertEqual(detail_response.status_code, 200)
        self.assertContains(detail_response, "P95 (ms)")
        self.assertEqual(detail_response.context["route_summary"]["max_time"], 1000)

    def test_request_time_detail_sorts_by_status_code(self):
        self.create_metric(response_time_ms=100, status_code=200)
        self.create_metric(response_time_ms=150, status_code=302, method="POST")
        self.client.login(username="request_time_admin", password="pw")

        response = self.client.get(
            reverse("internal_request_time_detail")
            + "?url_name=problem_detail&order=status_code"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["requests"][0].status_code, 302)
        self.assertContains(response, "Route stats")

    def test_request_metric_profile_shows_sampled_profiler_data(self):
        metric = self.create_metric(
            profiler={
                "slowest_queries": [{"sql": "SELECT 1", "time_ms": 15, "many": False}],
                "cache": {
                    "calls": 2,
                    "time_ms": 3,
                    "errors": 0,
                    "by_operation": {"get": {"count": 2, "time_ms": 3, "errors": 0}},
                    "slowest_operations": [
                        {"operation": "get", "time_ms": 2, "error": False}
                    ],
                },
            }
        )
        self.client.login(username="request_time_admin", password="pw")

        response = self.client.get(
            reverse("internal_request_metric_profile", kwargs={"metric_id": metric.id})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "SELECT 1")
        self.assertContains(response, "Cache operations")

    def test_request_time_filters_logged_out_requests(self):
        self.create_metric(
            response_time_ms=100, is_authenticated=True, username="alice"
        )
        self.create_metric(
            url_name="contest_view",
            path="/contest/x",
            full_url="http://testserver/contest/x",
            response_time_ms=300,
            username="",
        )
        self.client.login(username="request_time_admin", password="pw")

        response = self.client.get(
            reverse("internal_request_time") + "?auth=logged_out"
        )

        self.assertEqual(response.status_code, 200)
        pages = {page["url_name"]: page for page in response.context["pages"]}
        self.assertNotIn("problem_detail", pages)
        self.assertIn("contest_view", pages)

    def test_delete_old_request_metrics_removes_expired_rows(self):
        old_metric = self.create_metric(time=timezone.now() - timedelta(days=10))
        fresh_metric = self.create_metric(time=timezone.now() - timedelta(days=1))

        call_command("delete_old_request_metrics", "--days", "7", stdout=StringIO())

        self.assertFalse(RequestMetric.objects.filter(id=old_metric.id).exists())
        self.assertTrue(RequestMetric.objects.filter(id=fresh_metric.id).exists())

    def test_request_time_ignores_invalid_sort_key(self):
        self.client.login(username="request_time_admin", password="pw")

        response = self.client.get(reverse("internal_request_time") + "?order=bad")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "URL Name")
