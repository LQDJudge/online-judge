"""Contest ranking: a hidden-result score cell shows "?" but stays clickable.

build_ranking_profiles renders a masked "?" cell for is_result_hidden problems.
It must still wrap the "?" in the submission popup link (data-featherlight) so a
viewer can open the popup like any other cell -- the popup itself masks score/verdict
details while preserving links the viewer is allowed to open, so nothing leaks.
"""

import csv
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from judge.models import (
    Contest,
    ContestParticipation,
    ContestProblem,
    Language,
    Problem,
    ProblemGroup,
    Profile,
    Quiz,
)
from judge.views.contests import build_ranking_profiles


class ContestRankingHiddenCellTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.lang = Language.objects.first()
        self.group = ProblemGroup.objects.create(name="g", full_name="Group")
        self.user = self._profile("rkuser")

        now = timezone.now()
        self.contest = Contest.objects.create(
            key="rkhid",
            name="RK",
            start_time=now - timezone.timedelta(hours=2),
            end_time=now - timezone.timedelta(hours=1),
            is_visible=True,
        )
        # SQLite reuses contest IDs across rolled-back TestCases.
        self.addCleanup(self.contest._author_ids.dirty, self.contest)
        self.problem = Problem.objects.create(
            code="rkp1",
            name="RKP1",
            description="d",
            group=self.group,
            time_limit=1.0,
            memory_limit=65536,
            points=100.0,
            is_public=True,
        )
        self.cp = ContestProblem.objects.create(
            contest=self.contest,
            problem=self.problem,
            points=100,
            order=1,
            is_result_hidden=True,
        )
        self.part = ContestParticipation.objects.create(
            contest=self.contest,
            user=self.user,
            format_data={str(self.cp.id): {"points": 100, "time": 0}},
        )

    def _profile(self, name):
        user = User.objects.create_user(name, f"{name}@x.com", "pw")
        p, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": self.lang}
        )
        return p

    def _hidden_cell(self):
        profiles = build_ranking_profiles(self.contest, [self.cp], [self.part])
        return str(profiles[0].problem_cells[0])

    def test_hidden_cell_shows_question_mark_and_is_clickable(self):
        cell = self._hidden_cell()
        self.assertIn("?", cell)  # masked value
        self.assertIn("data-featherlight", cell)  # popup link present -> clickable
        self.assertIn(self.problem.code, cell)  # link targets this problem's popup

    def test_hidden_cell_does_not_leak_score_or_state(self):
        cell = self._hidden_cell()
        # The popup URL can contain a participant ID equal to the score.
        self.assertEqual(BeautifulSoup(cell, "html.parser").get_text(strip=True), "?")
        self.assertNotIn("full-score", cell)  # solved-state class hidden

    def test_hidden_quiz_cell_shows_question_mark_and_is_clickable(self):
        quiz = Quiz.objects.create(code="rkq1", title="RKQ1")
        contest_quiz = ContestProblem.objects.create(
            contest=self.contest,
            quiz=quiz,
            points=100,
            order=2,
            is_result_hidden=True,
        )
        self.part.format_data = {f"quiz_{contest_quiz.id}": {"points": 100, "time": 0}}

        profiles = build_ranking_profiles(self.contest, [contest_quiz], [self.part])
        cell = str(profiles[0].problem_cells[0])

        self.assertIn("?", cell)
        self.assertIn("data-featherlight", cell)
        self.assertIn("quiz-attempts", cell)
        self.assertIn(str(quiz.id), cell)
        self.assertNotRegex(cell, r">\s*100\s*<")

    def test_final_csv_requires_contest_manager_and_hidden_results(self):
        organizer = self._profile("organizer")
        self.contest.authors.add(organizer)
        url = reverse("contest_final_ranking", args=[self.contest.key])
        params = {"format": "csv"}
        self.assertEqual(self.client.get(url, params).status_code, 302)

        self.client.force_login(self.user.user)
        denied = self.client.get(url, params)
        self.assertContains(denied, "No such contest")
        self.assertNotIn("Content-Disposition", denied)
        live_url = reverse("contest_ranking", args=[self.contest.key])
        live = self.client.get(live_url, params)
        self.assertEqual(live["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(self._csv_rows(live)[1][-1], "?")

        self.client.force_login(organizer.user)
        self.part.score_final = 100
        self.part.save(update_fields=["score_final"])
        final = self.client.get(url, params)
        self.assertEqual(final["Content-Type"], "text/csv; charset=utf-8")
        self.assertEqual(self._csv_rows(final)[1][-2:], ["100.0", "100"])
        self.assertContains(self.client.get(url), "RK Final rankings")

        self.cp.is_result_hidden = False
        self.cp.save(update_fields=["is_result_hidden"])
        self.assertContains(self.client.get(url, params), "No such contest")

    @patch("judge.views.contests.RANKING_PAGE_SIZE", 1)
    def test_ranking_csv_uses_filters_without_limiting_to_the_current_page(self):
        self.contest.authors.add(self.user)
        virtual = self._profile("rkuser2")
        ContestParticipation.objects.create(
            contest=self.contest, user=virtual, virtual=1
        )
        other = self._profile("other")
        ContestParticipation.objects.create(contest=self.contest, user=other)
        url = reverse("contest_ranking", args=[self.contest.key])
        self.client.force_login(self.user.user)

        params = {"virtual": "1", "search": "rkuser", "page": "2"}
        page = self.client.get(url, params)
        self.assertContains(page, 'id="ranking-csv"')
        self.assertContains(
            page, "?friend=0&amp;virtual=1&amp;search=rkuser&amp;format=csv"
        )
        final_url = reverse("contest_final_ranking", args=[self.contest.key])
        self.assertContains(
            page, final_url + "?friend=0&amp;virtual=1&amp;search=rkuser"
        )
        exported = self.client.get(url, {**params, "format": "csv"})
        self.assertCountEqual(
            [row[1] for row in self._csv_rows(exported)[1:]], ["rkuser", "rkuser2"]
        )

        empty = self.client.get(url, {**params, "ajax": "1", "favorites": ""})
        self.assertContains(empty, "No participants match your filters.")

    def _rank_cells(self, route="contest_ranking", **params):
        response = self.client.get(reverse(route, args=[self.contest.key]), params)
        self.assertEqual(response.status_code, 200)
        table = BeautifulSoup(response.content, "html.parser")
        return [
            cell.get_text(" ", strip=True)
            for cell in table.select("#users-table .rank-td")
        ]

    def test_search_keeps_overall_ranks_and_ties_across_filters(self):
        self.client.force_login(self.user.user)
        teammate = self._profile("teammate")
        teammate.user.first_name = "RKUser Two"
        teammate.user.save(update_fields=["first_name"])
        for profile, score in (
            (self._profile("leader"), 100),
            (teammate, 80),
            (self._profile("tied"), 80),
        ):
            ContestParticipation.objects.create(
                contest=self.contest, user=profile, score=score
            )

        self.assertEqual(self._rank_cells(), ["1", "2", "2", "4"])
        self.assertEqual(self._rank_cells(search="rkuser"), ["1 (2)", "2 (4)"])
        self.assertEqual(self._rank_cells(search="missing", ajax=1), [])
        self.assertEqual(
            self._rank_cells(search="rkuser", favorites=self.user.id, ajax=1), ["1 (4)"]
        )
        with patch.object(
            Profile, "get_following_ids", return_value=[teammate.id, self.user.id]
        ):
            self.assertEqual(self._rank_cells(friend=1), ["1 (2)", "2 (4)"])

    @patch("judge.views.contests.RANKING_PAGE_SIZE", 1)
    def test_virtual_and_pinned_live_attempts_keep_separate_overall_ranks(self):
        self.client.force_login(self.user.user)
        ContestParticipation.objects.create(
            contest=self.contest, user=self._profile("leader"), score=100
        )
        ContestParticipation.objects.create(
            contest=self.contest, user=self.user, virtual=1, score=70
        )
        self.assertEqual(self._rank_cells(search="rkuser", virtual=0), ["1 (2)"])
        params = {"favorites": self.user.id, "virtual": 1, "ajax": 1}
        # The live attempt is pinned above the virtual one on the first page.
        self.assertEqual(self._rank_cells(**params), ["2 (3)", "1 (2)"])
        self.assertEqual(self._rank_cells(page=2, **params), ["2 (3)"])

    def test_search_cannot_reveal_rank_on_a_hidden_scoreboard(self):
        self.contest.end_time = timezone.now() + timezone.timedelta(hours=1)
        self.contest.scoreboard_visibility = Contest.SCOREBOARD_AFTER_CONTEST
        self.contest.save(update_fields=["end_time", "scoreboard_visibility"])
        self.user.current_contest = self.part
        self.user.save(update_fields=["current_contest"])
        self.client.force_login(self.user.user)
        self.assertEqual(self._rank_cells(search="rkuser", ajax=1), ["???"])

    def test_filtered_final_rank_uses_final_scores_only_for_managers(self):
        self.contest.authors.add(self.user)
        self.client.force_login(self.user.user)
        self.part.score_final = 100
        self.part.save(update_fields=["score_final"])
        ContestParticipation.objects.create(
            contest=self.contest, user=self._profile("leader"), score=90, score_final=90
        )
        self.assertEqual(self._rank_cells(search="rkuser"), ["1 (2)"])
        self.assertEqual(
            self._rank_cells(route="contest_final_ranking", search="rkuser"), ["1 (1)"]
        )

    @staticmethod
    def _csv_rows(response):
        return list(csv.reader(response.content.decode("utf-8-sig").splitlines()))
