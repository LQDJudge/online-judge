"""Regression test for the contest ranking submission popup link gating.

templates/submission/user-ajax.html (rendered by UserContestSubmissionsAjax) must gate
the per-submission link by the VIEWER (request.profile), not the submission owner. A
participant viewing another participant's popup must NOT get a link they can't open;
a superuser must.
"""

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import (
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Friend,
    Language,
    Problem,
    ProblemGroup,
    Profile,
    Submission,
)


class ContestSubmissionPopupTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        cache.clear()  # The available languages depend on this test fixture.
        self.lang = Language.objects.first()
        self.group = ProblemGroup.objects.create(name="g", full_name="Group")

        self.owner = self._profile("ctowner")  # target: has the submission
        self.other = self._profile("ctother")  # another participant (viewer)
        self.admin = self._profile("ctadmin", superuser=True)

        now = timezone.now()
        self.contest = Contest.objects.create(
            key="ctpop",
            name="CT Pop",
            start_time=now - timezone.timedelta(hours=2),
            end_time=now - timezone.timedelta(hours=1),  # ended
            is_visible=True,
        )
        self.problem = Problem.objects.create(
            code="ctp1",
            name="CTP1",
            description="d",
            group=self.group,
            time_limit=1.0,
            memory_limit=65536,
            points=100.0,
            is_public=True,
        )
        self.cp = ContestProblem.objects.create(
            contest=self.contest, problem=self.problem, points=100, order=1
        )
        self.p_owner = ContestParticipation.objects.create(
            contest=self.contest, user=self.owner
        )
        self.p_other = ContestParticipation.objects.create(
            contest=self.contest, user=self.other
        )
        self.sub = Submission.objects.create(
            user=self.owner,
            problem=self.problem,
            language=self.lang,
            status="D",
            result="AC",
            points=100,
            case_points=100,
            case_total=100,
            time=0.1,
            memory=1024,
            contest_object=self.contest,
        )
        ContestSubmission.objects.create(
            submission=self.sub,
            problem=self.cp,
            participation=self.p_owner,
            points=100,
        )

    def _profile(self, name, superuser=False):
        user = User.objects.create_user(name, f"{name}@x.com", "pw")
        if superuser:
            user.is_superuser = True
            user.is_staff = True
            user.save()
        profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": self.lang}
        )
        return profile

    def _url(self):
        return reverse(
            "contest_user_submissions_ajax",
            args=[self.contest.key, self.p_owner.id, self.problem.code],
        )

    def test_link_hidden_from_other_participant(self):
        # another participant can see the attempts list but NOT a link to the source
        self.client.force_login(self.other.user)
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, reverse("submission_status", args=[self.sub.id]))

    def test_link_shown_to_superuser(self):
        self.client.force_login(self.admin.user)
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, reverse("submission_status", args=[self.sub.id]))

    def test_hidden_result_masks_score_but_keeps_owner_link(self):
        self.cp.is_result_hidden = True
        self.cp.save(update_fields=["is_result_hidden"])

        self.client.force_login(self.owner.user)
        resp = self.client.get(self._url())

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "?")
        self.assertContains(resp, reverse("submission_status", args=[self.sub.id]))
        self.assertNotContains(resp, "AC")
        self.assertNotContains(resp, "100 / 100")
        self.assertNotContains(resp, "Results are hidden")

    def test_hidden_result_masks_score_and_hides_link_from_other_participant(self):
        self.cp.is_result_hidden = True
        self.cp.save(update_fields=["is_result_hidden"])

        self.client.force_login(self.other.user)
        resp = self.client.get(self._url())

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "?")
        self.assertNotContains(resp, reverse("submission_status", args=[self.sub.id]))
        self.assertNotContains(resp, "AC")
        self.assertNotContains(resp, "100 / 100")
        self.assertNotContains(resp, "Results are hidden")

    def test_popup_shows_submissions_from_the_selected_attempt(self):
        virtual = ContestParticipation.objects.create(
            contest=self.contest, user=self.owner, virtual=1
        )
        submission = Submission.objects.create(
            user=self.owner,
            problem=self.problem,
            language=self.lang,
            contest_object=self.contest,
            status="D",
            result="WA",
        )
        ContestSubmission.objects.create(
            submission=submission, problem=self.cp, participation=virtual, points=0
        )
        self.client.force_login(self.owner.user)
        virtual_url = reverse(
            "contest_user_submissions_ajax",
            args=[self.contest.key, virtual.id, self.problem.code],
        )
        for url, expected in ((self._url(), self.sub), (virtual_url, submission)):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(list(response.context_data["submissions"]), [expected])

    def test_popup_rejects_a_participation_from_another_contest(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        other_contest = Contest.objects.create(
            key="otherpopupcontest",
            name="Other popup contest",
            start_time=self.contest.start_time,
            end_time=self.contest.end_time,
            is_visible=True,
        )
        other_participation = ContestParticipation.objects.create(
            contest=other_contest, user=self.owner
        )
        self.client.force_login(self.owner.user)
        url = reverse(
            "contest_user_submissions_ajax",
            args=[self.contest.key, other_participation.id, self.problem.code],
        )
        self.assertContains(
            self.client.get(url), "You don't have permission to access."
        )

    def test_contest_filter_form_submits_all_selected_filters(self):
        self.client.force_login(self.other.user)
        url = reverse("contest_submissions", args=[self.contest.key])
        filters = {
            "user_filter": "all",
            "problem": self.problem.code,
            "status": "AC",
            "language": self.lang.key,
        }
        response = self.client.get(url, filters)
        page = BeautifulSoup(response.content, "html.parser")
        form = page.select_one("#filter-form")
        self.assertEqual(form["action"], url)
        selected = {
            option.parent["name"]: option["value"]
            for option in form.select("select option[selected]")
        }
        self.assertEqual(selected, filters)
        self.assertEqual(
            list(self.client.get(url, selected).context_data["submissions"]), [self.sub]
        )
        stats = self.client.get(url, {**selected, "results": 1}).json()["results_json"]
        self.assertEqual(stats["total"], 1)

    def test_contest_problem_filter_explains_empty_results(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.client.force_login(self.other.user)
        url = reverse("contest_submissions", args=[self.contest.key])
        self.assertContains(
            self.client.get(url, {"problem": self.problem.code}),
            "No submissions match these filters.",
        )
        self.assertContains(self.client.get(url), "No submissions yet.")

    def test_contest_friend_filter_limits_rows_and_statistics(self):
        Friend.make_follow(self.other, self.owner)
        unfollowed = Submission.objects.create(
            user=self.admin,
            problem=self.problem,
            contest_object=self.contest,
            language=self.lang,
            status="D",
            result="AC",
        )
        self.client.force_login(self.other.user)
        url = reverse("contest_submissions", args=[self.contest.key])
        query = {"user_filter": "friends", "problem": self.problem.code, "status": "AC"}
        response = self.client.get(url, query)
        page = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(
            page.select_one("#user-filter option[selected]")["value"], "friends"
        )
        self.assertEqual(list(response.context_data["submissions"]), [self.sub])
        self.assertEqual(
            set(
                self.client.get(url, {"user_filter": "all"}).context_data["submissions"]
            ),
            {self.sub, unfollowed},
        )
        stats = self.client.get(url, {**query, "results": 1}).json()["results_json"]
        self.assertEqual(stats["total"], 1)

        self.contest.freeze_after = timezone.timedelta(minutes=30)
        self.contest.save(update_fields=["freeze_after"])
        self.assertFalse(self.client.get(url, query).context_data["submissions"])
        stats = self.client.get(url, {**query, "results": 1}).json()["results_json"]
        self.assertEqual(stats["total"], 0)

    def test_contest_friend_filter_respects_hidden_scoreboard(self):
        Friend.make_follow(self.other, self.owner)
        self.contest.end_time = timezone.now() + timezone.timedelta(hours=1)
        self.contest.scoreboard_visibility = Contest.SCOREBOARD_AFTER_CONTEST
        self.contest.save(update_fields=["end_time", "scoreboard_visibility"])
        self.client.force_login(self.other.user)
        url = reverse("contest_submissions", args=[self.contest.key])
        response = self.client.get(url, {"user_filter": "friends"})
        page = BeautifulSoup(response.content, "html.parser")
        self.assertIsNone(page.select_one('#user-filter option[value="friends"]'))
        self.assertEqual(
            page.select_one("#user-filter option[selected]")["value"], "me"
        )
        self.assertFalse(response.context_data["submissions"])
        stats = self.client.get(url, {"user_filter": "friends", "results": 1})
        self.assertEqual(stats.json()["results_json"]["total"], 0)

    def test_contest_participant_drilldown_displays_the_selected_user(self):
        url = reverse(
            "contest_user_submissions",
            args=[self.contest.key, self.owner.username, self.problem.code],
        )
        self.client.force_login(self.other.user)
        response = self.client.get(url, {"status": "AC", "language": self.lang.key})
        form = BeautifulSoup(response.content, "html.parser").select_one("#filter-form")
        self.assertEqual(form["action"], url)
        self.assertEqual(
            form.select_one("#user-filter option[selected]").get_text(strip=True),
            self.owner.username,
        )
        self.assertEqual(list(response.context_data["submissions"]), [self.sub])

        self.client.force_login(self.owner.user)
        own = BeautifulSoup(self.client.get(url).content, "html.parser")
        self.assertEqual(own.select_one("#user-filter option[selected]")["value"], "me")
