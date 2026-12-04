import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import (
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Language,
    Problem,
    ProblemGroup,
    Profile,
    Quiz,
    Submission,
)


class ContestPostContestTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        self.language, self.other_language = Language.objects.order_by("pk")[:2]
        user = User.objects.create_user("contest_stats_viewer")
        self.profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": self.language}
        )
        self.client.force_login(user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        now = timezone.now()
        self.contest = Contest.objects.create(
            key="conteststats",
            name="Contest stats",
            start_time=now - timedelta(hours=3),
            end_time=now - timedelta(hours=1),
            is_visible=True,
        )
        self.group = ProblemGroup.objects.create(name="cstats", full_name="Stats")
        ContestProblem.objects.create(
            contest=self.contest,
            quiz=Quiz.objects.create(code="statsquiz", title="Stats quiz"),
            order=1,
            points=20,
        )

    def _page(self, route):
        response = self.client.get(reverse(route, args=[self.contest.key]))
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.content, "html.parser")

    def _join(self, virtual):
        return ContestParticipation.objects.create(
            contest=self.contest, user=self.profile, virtual=virtual
        )

    def _add_problem(self, name, hidden=False):
        problem = Problem.objects.create(
            code=f"stats{name}",
            name=name,
            group=self.group,
            time_limit=1,
            memory_limit=65536,
            points=100,
            is_public=True,
        )
        return ContestProblem.objects.create(
            contest=self.contest,
            problem=problem,
            order=2,
            points=100,
            is_result_hidden=hidden,
        )

    def _submit(self, participation, entry, language, status, result):
        points = 100 if result == "AC" else 0
        submission = Submission.objects.create(
            contest_object=self.contest,
            user=self.profile,
            problem=entry.problem,
            language=language,
            status=status,
            result=result,
            points=points,
        )
        ContestSubmission.objects.create(
            submission=submission,
            participation=participation,
            problem=entry,
            points=points,
        )

    def test_participation_labels_and_live_ranking_link(self):
        empty = self._page("contest_participation_own")
        self.assertEqual(
            empty.select_one('[role="status"]').get_text(strip=True), "No attempts yet."
        )
        self._join(0)
        self._join(1)
        page = self._page("contest_participation_own")
        rows = page.select("#users-table td.rank-td")
        self.assertEqual(
            [cell.get_text(strip=True) for cell in rows], ["Virtual 1", "Live"]
        )
        url = urlsplit(rows[1].select_one("a")["href"])
        self.assertEqual(url.path, reverse("contest_ranking", args=[self.contest.key]))
        self.assertEqual(
            parse_qs(url.query), {"user": [self.profile.username], "virtual": ["0"]}
        )

    def test_statistics_count_live_and_virtual_and_keep_zero_ac_rates(self):
        visible = self._add_problem("visible")
        hidden = self._add_problem("hidden", hidden=True)
        live = self._join(0)
        virtual = self._join(1)
        self._submit(live, visible, self.language, "D", "AC")
        self._submit(virtual, visible, self.other_language, "D", "WA")
        self._submit(virtual, visible, self.language, "QU", "AC")
        self._submit(live, hidden, self.language, "D", "AC")

        page = self._page("contest_stats")
        data = json.loads(page.select_one("#contest-stats-data").string)
        self.assertEqual(data["problem_status_count"]["labels"], ["visible"])
        self.assertEqual(data["problem_ac_rate"]["datasets"][0]["data"], [50.0])
        language_data = data["language_ac_rate"]
        self.assertEqual(
            dict(zip(language_data["labels"], language_data["datasets"][0]["data"])),
            {self.language.name: 100.0, self.other_language.name: 0.0},
        )
        self.assertEqual(sum(data["language_count"]["datasets"][0]["data"]), 3)
        self.assertEqual(sum(data["problem_point"][0]["datasets"][0]["data"]), 2)

    def test_statistics_has_empty_and_unjudged_states(self):
        quiz_only = self._page("contest_stats")
        self.assertIsNone(quiz_only.select_one("#contest-stats-data"))
        self.assertIn("No programming submissions to show.", quiz_only.get_text())
        self._submit(
            self._join(0), self._add_problem("queued"), self.language, "QU", None
        )
        page = self._page("contest_stats")
        self.assertIsNotNone(page.select_one("#language-count"))
        self.assertIsNone(page.select_one("#problem-point"))
        self.assertIn("No judged submissions yet.", page.get_text())
