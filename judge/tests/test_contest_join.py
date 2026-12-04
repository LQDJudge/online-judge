from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models import Contest, ContestParticipation, Language, Profile


class ContestJoinTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        user = User.objects.create_user("contest_joiner")
        self.profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": Language.objects.first()}
        )
        self.client.force_login(user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.now = timezone.now()
        self.live = self._contest("joinlive", time_limit=timedelta(hours=1))
        self.participation = ContestParticipation.objects.create(
            contest=self.live, user=self.profile, real_start=self.now
        )
        self.profile.current_contest = self.participation
        self.profile.save(update_fields=["current_contest"])

    def _contest(self, key, **kwargs):
        return Contest.objects.create(
            key=key,
            name=key,
            start_time=kwargs.pop("start_time", self.now - timedelta(hours=1)),
            end_time=kwargs.pop("end_time", self.now + timedelta(hours=2)),
            is_visible=True,
            **kwargs,
        )

    def _route(self, action, contest):
        return reverse("contest_" + action, args=[contest.key])

    def _current_contest(self):
        self.profile.refresh_from_db()
        return self.profile.current_contest

    def test_join_checks_keep_the_current_participation_until_success(self):
        protected = self._contest("joinprotected", access_code="test-code")
        banned = self._contest("joinbanned")
        banned.banned_users.add(self.profile)
        join = self._route("join", protected)

        self.assertRedirects(
            self.client.post(join), join, fetch_redirect_response=False
        )
        self.assertEqual(self._current_contest(), self.participation)
        self.assertContains(
            self.client.post(join, {"access_code": "incorrect"}), "Invalid access code."
        )
        self.assertEqual(self._current_contest(), self.participation)
        self.assertContains(
            self.client.post(self._route("join", banned)), "Banned from joining"
        )
        self.assertEqual(self._current_contest(), self.participation)
        self.assertFalse(
            ContestParticipation.objects.filter(
                contest__in=[protected, banned]
            ).exists()
        )

        self.assertRedirects(
            self.client.post(join, {"access_code": "test-code"}),
            self._route("problems", protected),
            fetch_redirect_response=False,
        )
        self.assertEqual(self._current_contest().contest_id, protected.id)

    def test_switch_rolls_back_if_join_fails_after_creating_the_participation(self):
        destination = self._contest("joinrollback")

        with patch.object(
            Contest, "update_user_count", side_effect=RuntimeError("failed")
        ), self.assertRaises(RuntimeError):
            self.client.post(self._route("join", destination))

        self.assertEqual(self._current_contest(), self.participation)
        self.assertFalse(
            ContestParticipation.objects.filter(contest=destination).exists()
        )

    def test_continue_resumes_the_same_live_timer(self):
        self.client.post(self._route("leave", self.live))
        response = self.client.get(self._route("view", self.live))
        self.assertContains(response, 'value="Continue"')
        self.client.post(self._route("join", self.live))
        resumed = self._current_contest()
        self.assertEqual(resumed.pk, self.participation.pk)
        self.assertEqual(resumed.end_time, self.participation.end_time)

    def test_virtual_start_displays_the_duration_and_creates_a_new_attempt(self):
        archive = self._contest(
            "joinarchive",
            start_time=self.now - timedelta(days=2),
            end_time=self.now - timedelta(days=1),
            time_limit=timedelta(minutes=90, seconds=30),
        )
        response = self.client.get(self._route("view", archive))
        self.assertContains(response, 'value="Start virtual attempt"')
        self.assertContains(response, "Time limit: 01:30:30")
        self.client.post(self._route("join", archive))
        replay = self._current_contest()
        self.assertEqual(replay.virtual, 1)
        self.assertEqual(replay.end_time - replay.real_start, archive.time_limit)
        self.client.post(self._route("leave", archive))
        self.client.post(self._route("join", archive))
        self.assertEqual(self._current_contest().virtual, 2)
