import json
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import (
    BestSubmission,
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Language,
    Problem,
    ProblemGroup,
    Profile,
    Quiz,
    QuizAttempt,
    Submission,
)
from judge.utils.problems import contest_attempted_ids, contest_completed_ids


class ContestProblemsTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        self.language = Language.objects.first()
        user = User.objects.create_user("contest_problems_viewer")
        self.profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": self.language}
        )
        self.client.force_login(user)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        now = timezone.now()
        self.contest = Contest.objects.create(
            key="contestproblems",
            name="Contest Problems",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            is_visible=True,
        )
        self.problem = Problem.objects.create(
            code="contestproblem",
            name="Contest problem",
            group=ProblemGroup.objects.create(name="cpg", full_name="Test problems"),
            time_limit=1,
            memory_limit=65536,
            points=100,
            is_public=True,
        )
        self.entry = ContestProblem.objects.create(
            contest=self.contest,
            problem=self.problem,
            order=5,
            points=40,
            partial=False,
        )

    def _page(self, name):
        response = self.client.get(reverse(name, args=[self.contest.key]))
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.content, "html.parser")

    def _join(self):
        participation = ContestParticipation.objects.create(
            contest=self.contest, user=self.profile, real_start=self.contest.start_time
        )
        self.profile.current_contest = participation
        self.profile.save(update_fields=["current_contest"])
        return participation

    def _shortcuts(self):
        response = self.client.get(reverse("problem_detail", args=[self.problem.code]))
        self.assertEqual(response.status_code, 200)
        return BeautifulSoup(response.content, "html.parser").select_one(
            "#contest-context"
        )

    def _editor_progress(self):
        response = self.client.get(
            reverse(
                "contest_user_submissions",
                args=[self.contest.key, self.profile.username, self.problem.code],
            ),
            {"editor": "1", "policy": "1"},
        )
        return json.loads(response["X-Editor-Policy"]).get("progress")

    def test_progress_and_link_use_the_current_contest(self):
        practice = Submission.objects.create(
            user=self.profile,
            problem=self.problem,
            language=self.language,
            status="D",
            result="AC",
        )
        BestSubmission.objects.update_or_create(
            user=self.profile,
            problem=self.problem,
            defaults={"submission": practice, "points": 100, "case_total": 100},
        )
        participation = self._join()
        self.assertIsNotNone(
            self._shortcuts().select_one(".problem-button[aria-current]")
        )
        self.assertIsNone(self._shortcuts().select_one(".solved"))
        self.assertIsNotNone(
            self._page("contest_problems").select_one('td[solved="-1"]')
        )

        submission = Submission.objects.create(
            user=self.profile,
            problem=self.problem,
            language=self.language,
            contest_object=self.contest,
            status="D",
            result="AC",
        )
        ContestSubmission.objects.create(
            submission=submission,
            problem=self.entry,
            participation=participation,
            points=self.entry.points,
        )
        contest_completed_ids.dirty(participation)
        contest_attempted_ids.dirty(participation)
        self.assertIsNotNone(self._shortcuts().select_one(".solved[aria-current]"))
        self.assertEqual(self._editor_progress(), "solved")
        solved = self._page("contest_problems").select_one('td[solved="1"] a')
        self.assertEqual(
            solved["href"],
            reverse(
                "contest_user_submissions",
                args=[self.contest.key, self.profile.username, self.problem.code],
            ),
        )

        self.entry.is_result_hidden = True
        self.entry.save(update_fields=["is_result_hidden"])
        shortcuts = self._shortcuts()
        self.assertIsNone(shortcuts.select_one(".solved"))
        self.assertIsNotNone(shortcuts.select_one(".hidden-result[aria-current]"))
        self.assertIsNone(self._editor_progress())
        hidden = self._page("contest_problems")
        self.assertIsNone(hidden.select_one('td[solved="1"]'))
        self.assertIsNotNone(hidden.select_one("#contest-problems .fa-eye-slash"))

    def test_contest_navbar_persists_on_ticket_and_ranking_pages(self):
        participation = self._join()
        problem_url = reverse("problem_detail", args=[self.problem.code])
        ranking_url = reverse("contest_ranking", args=[self.contest.key])
        ticket_url = reverse("new_problem_ticket", args=[self.problem.code])
        for url in (
            ticket_url,
            ranking_url,
            reverse("contest_problems", args=[self.contest.key]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                page = BeautifulSoup(response.content, "html.parser")
                bar = page.select_one("#contest-context")
                self.assertEqual(bar.select_one(".problem-button")["href"], problem_url)
                self.assertEqual(
                    bar.select_one(".context-ranking")["href"], ranking_url
                )
                self.assertIsNone(bar.select_one(".problem-button[aria-current]"))

                partial = self.client.get(url, headers={"X-Contest-Navigation": "1"})
                self.assertContains(partial, f'data-participation="{participation.pk}"')
                self.assertNotContains(partial, 'id="contest-context"')
                self.assertIn("X-Contest-Navigation", partial["Vary"])

    def test_editor_theme_follows_dark_mode_only_for_default_profile(self):
        self._join()
        url = reverse("problem_detail", args=[self.problem.code])
        self.assertContains(self.client.get(url), 'data-theme="github"')
        session = self.client.session
        session["darkmode"] = True
        session.save()
        self.assertContains(self.client.get(url), 'data-theme="monokai"')
        self.profile.ace_theme = "twilight"
        self.profile.save(update_fields=["ace_theme"])
        self.assertContains(self.client.get(url), 'data-theme="twilight"')

    def test_points_and_problemset_follow_contest_state(self):
        before_join = self._page("contest_problems")
        self.assertEqual(
            before_join.select("#contest-problems tbody td")[2].get_text(strip=True),
            "40",
        )
        self.assertIsNone(before_join.select_one("#pdf_button"))
        self.assertIn(
            "You must join the contest to view the problemset.",
            before_join.get_text(),
        )

        self._join()
        active = self._page("contest_problems")
        self.assertEqual(active.select_one("td.p").get_text(strip=True), "40")
        self.assertIsNotNone(active.select_one("#pdf_button"))
        self.assertIsNotNone(
            self._page("contest_problemset").select_one(".problem-section")
        )

        self.contest.end_time = timezone.now() - timedelta(minutes=1)
        self.contest.save(update_fields=["end_time"])
        ended = self._page("contest_problems")
        self.assertEqual(
            ended.select("#contest-problems tbody td")[2].get_text(strip=True), "40"
        )
        self.assertIsNotNone(ended.select_one("#pdf_button"))

    def test_feed_problemset_link_follows_contest_access(self):
        problems_url = reverse("contest_problems", args=[self.contest.key])
        problemset_url = reverse("contest_problemset", args=[self.contest.key])

        def feed_card():
            request = self.client.get(problems_url).wsgi_request
            contest = Contest.objects.get(pk=self.contest.pk)
            card = render_to_string(
                "contest/feed/item.html", {"contest": contest}, request=request
            )
            return BeautifulSoup(card, "html.parser")

        link = f'.feed-problem-table + p a[href="{problemset_url}"]'
        card = feed_card()
        self.assertIsNotNone(card.select_one(".feed-problem-table"))
        self.assertIsNone(card.select_one(link))
        self.assertIsNone(
            self._page("contest_problemset").select_one(".problem-section")
        )

        self._join()
        self.assertIsNotNone(feed_card().select_one(link))

        self.contest.end_time = timezone.now() - timedelta(minutes=1)
        self.contest.save(update_fields=["end_time"])
        self.client.logout()
        self.assertIsNotNone(feed_card().select_one(link))

        self.contest.is_private = True
        self.contest.save(update_fields=["is_private"])
        self.assertIsNone(feed_card().select_one(link))
        self.assertEqual(self.client.get(problemset_url).status_code, 403)

    def test_mixed_contest_labels_and_quiz_attempts(self):
        quiz = Quiz.objects.create(code="labelquiz", title="Label quiz")
        ContestProblem.objects.create(
            contest=self.contest, quiz=quiz, order=2, points=25, max_submissions=4
        )
        participation = self._join()
        for score in (2, 8):
            QuizAttempt.objects.create(
                user=self.profile,
                quiz=quiz,
                contest_participation=participation,
                is_submitted=True,
                score=score,
                max_score=10,
            )

        problems = self._page("contest_problems")
        self.assertEqual(
            problems.select_one("#contest-quizzes td.problem-order").get_text(
                strip=True
            ),
            "1",
        )
        self.assertEqual(
            problems.select_one("#contest-quizzes td.quiz-attempts").get_text(
                strip=True
            ),
            "2 / 4",
        )
        self.assertEqual(
            problems.select_one("#contest-quizzes td.quiz-points a").get_text(
                strip=True
            ),
            "20",
        )
        label = problems.select_one("#contest-problems td.problem-order").get_text(
            strip=True
        )
        problemset_label = self._page("contest_problemset").select_one(
            "td.problem-label"
        )
        self.assertEqual(label, problemset_label.get_text(strip=True))
        ranking = self._page("contest_ranking")
        ranking_label = ranking.select_one("th.problem-score-col:last-child a")
        self.assertEqual(label, ranking_label.find(string=True).strip())
        self.assertEqual(label, "2")
