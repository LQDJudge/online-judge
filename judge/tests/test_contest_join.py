from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, skipUnlessDBFeature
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

    def test_bulk_disqualification_and_ranking_toggle(self):
        self.live.format_name = "ioi"
        self.live.is_locked = True
        self.live.save(update_fields=["format_name", "is_locked"])
        organizer = User.objects.create_user("organizer")
        profile, _ = Profile.objects.get_or_create(
            user=organizer, defaults={"language": self.profile.language}
        )
        self.live.authors.add(profile)
        ranking = self._route("ranking", self.live)
        participant_view = self.client.get(ranking)
        self.assertNotContains(participant_view, 'id="show-admin-checkbox"')
        self.assertNotContains(participant_view, 'class="disqualify-participation"')

        self.client.force_login(organizer)
        response = self.client.post(
            self._route("bulk_disqualify", self.live),
            {"usernames": self.profile.user.username},
        )
        self.assertRedirects(response, ranking, fetch_redirect_response=False)
        self.participation.refresh_from_db()
        self.assertTrue(self.participation.is_disqualified)
        self.assertIsNone(self._current_contest())
        self.assertTrue(self.live.banned_users.filter(pk=self.profile.pk).exists())
        page = self.client.get(ranking)
        self.assertContains(page, 'id="show-admin-checkbox"')
        for row in (page, self.client.get(ranking, {"ajax": "1"})):
            self.assertContains(row, 'class="disqualified ')
            self.assertContains(row, 'class="un-disqualify-participation"')

        response = self.client.post(
            self._route("participation_disqualify", self.live),
            {"participation": self.participation.pk},
        )
        self.assertRedirects(response, ranking, fetch_redirect_response=False)
        self.participation.refresh_from_db()
        self.assertFalse(self.participation.is_disqualified)
        self.assertFalse(self.live.banned_users.filter(pk=self.profile.pk).exists())
        row = self.client.get(ranking, {"ajax": "1"})
        self.assertNotContains(row, 'class="disqualified ')
        self.assertContains(row, 'class="disqualify-participation"')

    def test_failed_disqualification_rolls_back_flag_and_scores(self):
        with patch.object(
            Profile, "remove_contest", side_effect=RuntimeError("failed")
        ):
            with self.assertRaises(RuntimeError):
                self.participation.set_disqualified(True)

        self.participation.refresh_from_db()
        self.assertFalse(self.participation.is_disqualified)
        self.assertEqual(self.participation.score, 0)
        self.assertEqual(self.participation.score_final, 0)
        self.assertEqual(self._current_contest(), self.participation)
        self.assertFalse(self.live.banned_users.filter(pk=self.profile.pk).exists())

    def test_stale_rescore_respects_disqualification_and_reinstatement(self):
        stale = self.participation
        current = ContestParticipation.objects.get(pk=stale.pk)
        current.ended_early_at = self.now
        current.save(update_fields=["ended_early_at"])
        current.set_disqualified(True)
        stale.recompute_results()
        stale.refresh_from_db()
        self.assertTrue(stale.is_disqualified)
        self.assertEqual((stale.score, stale.score_final), (-9999, -9999))

        current.set_disqualified(False)
        stale.recompute_results()
        stale.refresh_from_db()
        self.assertFalse(stale.is_disqualified)
        self.assertEqual((stale.score, stale.score_final), (0, 0))
        self.assertEqual(stale.ended_early_at, self.now)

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

    def _require_finish(self):
        self.live.end_attempt_on_leave = True
        self.live.save(update_fields=["end_attempt_on_leave"])

    def _finish(self):
        return self.client.post(
            self._route("leave", self.live), {"finish_attempt": self.participation.pk}
        )

    def test_finish_requires_confirmation_and_blocks_switch_until_confirmed(self):
        self._require_finish()
        destination = self._contest("nextcontest")
        response = self.client.get(self._route("view", self.live))
        self.assertContains(response, 'value="End attempt"')
        self.assertContains(
            response,
            f'<input type="hidden" name="finish_attempt" value="{self.participation.pk}" disabled>',
            html=True,
        )
        response = self.client.post(self._route("leave", self.live))
        self.assertContains(response, 'name="finish_attempt"')
        self.assertContains(
            response,
            "Leaving ends your attempt. You won’t be able to resume it.",
        )
        self.assertContains(response, "Cancel")
        self.assertEqual(self._current_contest(), self.participation)
        self.assertContains(
            self.client.get(self._route("view", destination)),
            "End your attempt in joinlive before joining another contest.",
        )
        for other in (
            destination,
            self._contest("archive", end_time=self.now - timedelta(minutes=1)),
        ):
            self.assertContains(
                self.client.post(self._route("join", other)),
                "Finish your current contest",
                status_code=409,
            )
            self.assertFalse(other.users.exists())
        self.assertEqual(self._current_contest(), self.participation)
        self.assertEqual(self._finish().status_code, 302)
        self.assertIsNone(self._current_contest())
        self.client.post(self._route("join", destination))
        self.assertEqual(self._current_contest().contest_id, destination.id)

    def test_finished_attempt_survives_rescore_and_setting_changes(self):
        self._require_finish()
        self.live.time_limit = None
        self.live.save(update_fields=["time_limit"])
        self._finish()
        stale = self.participation
        stale.score = 42
        stale.save_results()
        self.live.end_attempt_on_leave = False
        self.live.save(update_fields=["end_attempt_on_leave"])
        live = ContestParticipation.objects.get(pk=stale.pk)
        self.assertTrue(live.ended)
        self.assertEqual(live.end_time, live.ended_early_at)
        self.assertIsNone(live.time_remaining)
        self.assertEqual(live.score, 42)
        self.assertEqual(live.real_start, stale.real_start)
        self.assertTrue(self.live.has_completed_contest(self.profile.user))
        self.assertContains(
            self.client.get(self._route("view", self.live)), 'value="Spectate contest"'
        )
        response = self.client.get(reverse("contest_list"), {"tab": "current"})
        self.assertContains(response, 'value="Spectate"')
        self.client.post(self._route("join", self.live))
        spectator = self._current_contest()
        self.assertTrue(spectator.spectate)
        self._finish()
        self.assertEqual(self._current_contest(), spectator)
        self.client.post(self._route("leave", self.live))
        self.assertIsNone(self._current_contest())
        self.assertEqual(self.live.users.filter(virtual=0).count(), 1)
        self.live.end_time = self.now - timedelta(minutes=1)
        self.live.save(update_fields=["end_time"])
        self.client.post(self._route("join", self.live))
        self.assertEqual(self._current_contest().virtual, 1)

    def test_refresh_and_relogin_preserve_protected_attempt(self):
        self._require_finish()
        self.client.logout()
        self.client.force_login(self.profile.user)
        self.client.get(self._route("view", self.live))
        self.client.post(self._route("join", self.live))
        self.assertEqual(self._current_contest(), self.participation)
        self.assertIsNone(self.profile.current_contest.ended_early_at)

    def test_normal_switch_warns_on_list_and_detail(self):
        other = self._contest("other", end_attempt_on_leave=True)
        for url in (
            self._route("view", other),
            reverse("contest_list") + "?tab=current",
        ):
            response = self.client.get(url)
            self.assertContains(response, "Joining will automatically leave joinlive.")
            self.assertContains(response, "data-end-on-leave")
        self.client.post(self._route("join", other))
        self.assertEqual(self._current_contest().contest_id, other.pk)
        self.assertIsNone(
            ContestParticipation.objects.get(pk=self.participation.pk).ended_early_at
        )

    def test_failed_finish_rolls_back(self):
        self._require_finish()
        with patch.object(
            Profile, "save", side_effect=RuntimeError("failed")
        ), self.assertRaises(RuntimeError):
            self._finish()
        self.assertEqual(self._current_contest(), self.participation)
        self.assertIsNone(self.profile.current_contest.ended_early_at)


class ConcurrentContestJoinTest(TransactionTestCase):
    fixtures = ["language_small"]

    @skipUnlessDBFeature("has_select_for_update")
    def test_simultaneous_joins_cannot_replace_a_protected_attempt(self):
        user = User.objects.create_user("concurrentjoin")
        profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": Language.objects.first()}
        )
        now = timezone.now()
        contests = [
            Contest.objects.create(
                name=key,
                key=key,
                is_visible=True,
                end_attempt_on_leave=True,
                start_time=now - timedelta(hours=1),
                end_time=now + timedelta(hours=1),
            )
            for key in ("firstlive", "secondlive")
        ]
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(user)

        # Both requests have seen an empty current contest in middleware.
        waiting = Barrier(2, timeout=15)
        lock_current = Profile.lock_current_contest_id

        def lock_together(instance):
            waiting.wait()
            return lock_current(instance)

        def join(client, contest):
            try:
                return client.post(
                    reverse("contest_join", args=[contest.key])
                ).status_code
            finally:
                connections.close_all()

        with patch.object(
            Profile, "lock_current_contest_id", lock_together
        ), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(join, clients, contests), [302, 409])
        profile.refresh_from_db()
        self.assertEqual(profile.contest_history.get().pk, profile.current_contest_id)
