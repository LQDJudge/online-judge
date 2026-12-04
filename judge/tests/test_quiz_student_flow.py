from datetime import timedelta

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
    Course,
    CourseLesson,
    CourseLessonQuiz,
    CourseRole,
    Language,
    Profile,
    Quiz,
    QuizAnswer,
    QuizAttempt,
    QuizQuestion,
    QuizQuestionAssignment,
)
from judge.models.course import RoleInCourse


class QuizStudentFlowTest(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user("quiz_flow_student")
        cls.profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": Language.objects.first()}
        )
        cls.quiz = Quiz.objects.create(
            code="quizflow", title="Quiz flow", is_public=True, is_shown_answer=True
        )
        cls.questions = [
            QuizQuestion.objects.create(
                title=title,
                content=title,
                question_type="MC",
                choices=[{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
                correct_answers={"answers": "a"},
            )
            for title in ("Later question", "Earlier question")
        ]
        for position, question in enumerate(reversed(cls.questions), start=1):
            QuizQuestionAssignment.objects.create(
                quiz=cls.quiz, question=question, points=5, order=position
            )
        course = Course.objects.create(
            name="Quiz course", slug="quizflowcourse", is_public=True, is_open=True
        )
        CourseRole.objects.create(
            course=course, user=cls.profile, role=RoleInCourse.STUDENT
        )
        cls.lesson = CourseLesson.objects.create(
            course=course, title="Lesson", order=1, points=100
        )
        cls.lesson_quiz = CourseLessonQuiz.objects.create(
            lesson=cls.lesson, quiz=cls.quiz, is_visible=True, max_attempts=1
        )

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.client.force_login(self.profile.user)

    def _url(self, action, attempt=None, lesson=False):
        kwargs = {"code": self.quiz.code}
        if attempt is not None:
            kwargs["attempt_id"] = attempt.id
        if lesson:
            kwargs.update(slug=self.lesson.course.slug, lesson_id=self.lesson.id)
        return reverse(("lesson_" if lesson else "") + "quiz_" + action, kwargs=kwargs)

    def _attempt(self, **kwargs):
        return QuizAttempt.objects.create(quiz=self.quiz, user=self.profile, **kwargs)

    def _enter_contest(self, include_quiz=True):
        now = timezone.now()
        contest = Contest.objects.create(
            key="quizflowcontest",
            name="Quiz flow contest",
            is_visible=True,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
        )
        if include_quiz:
            ContestProblem.objects.create(
                contest=contest, quiz=self.quiz, order=1, points=10, max_submissions=1
            )
        participation = ContestParticipation.objects.create(
            contest=contest, user=self.profile, real_start=now
        )
        self.profile.current_contest = participation
        self.profile.save(update_fields=["current_contest"])
        return participation

    def test_question_bank_shows_private_quiz_during_its_contest(self):
        question = self.questions[0]
        question.is_public = True
        question.save(update_fields=["is_public"])
        self.quiz.is_public = False
        self.quiz.save(update_fields=["is_public"])
        detail_url = reverse("question_bank_detail", args=[question.pk])
        quiz_url = self._url("detail")
        self.assertNotContains(self.client.get(detail_url), quiz_url)

        self._enter_contest()

        self.assertContains(self.client.get(detail_url), quiz_url, count=1)
        self.assertEqual(self.client.get(quiz_url).status_code, 200)

    def test_unsubmitted_results_return_the_owner_to_the_correct_take_page(self):
        standalone = self._attempt()
        lesson_attempt = self._attempt(lesson_quiz=self.lesson_quiz)
        for attempt, is_lesson in ((standalone, False), (lesson_attempt, True)):
            QuizAnswer.objects.create(
                attempt=attempt, question=self.questions[0], answer="b"
            )
            with self.subTest(lesson=is_lesson):
                response = self.client.get(
                    self._url("result", attempt, lesson=is_lesson)
                )
                self.assertRedirects(
                    response,
                    self._url("take", attempt, lesson=is_lesson),
                    fetch_redirect_response=False,
                )
                self.assertNotIn(b"correct-answer", response.content)

    def test_continue_uses_the_context_selected_by_start(self):
        lesson_attempt = self._attempt(lesson_quiz=self.lesson_quiz)
        self.assertIsNone(
            self.client.get(self._url("detail")).context_data["in_progress_attempt"]
        )
        self.assertEqual(
            self.client.get(self._url("detail", lesson=True)).context_data[
                "in_progress_attempt"
            ],
            lesson_attempt,
        )
        standalone = self._attempt()
        self.assertEqual(
            self.client.get(self._url("detail")).context_data["in_progress_attempt"],
            standalone,
        )
        participation = self._enter_contest()
        self.assertIsNone(
            self.client.get(self._url("detail")).context_data["in_progress_attempt"]
        )
        contest_attempt = self._attempt(contest_participation=participation)
        self.assertEqual(
            self.client.get(self._url("detail")).context_data["in_progress_attempt"],
            contest_attempt,
        )
        self.assertRedirects(
            self.client.post(self._url("start")),
            self._url("take", contest_attempt),
            fetch_redirect_response=False,
        )

    def test_results_follow_attempt_order_and_show_one_retake(self):
        attempt = self._attempt(is_submitted=True, score=10, max_score=10)
        for question in self.questions:
            QuizAnswer.objects.create(attempt=attempt, question=question, answer="a")
        self._attempt(lesson_quiz=self.lesson_quiz)
        response = self.client.get(self._url("result", attempt))
        page = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(
            [
                title.get_text(strip=True)
                for title in page.select(".answer-card .question-content")
            ],
            ["Earlier question", "Later question"],
        )
        self.assertEqual(len(page.select(f'form[action="{self._url("start")}"]')), 1)

    def test_results_omit_retake_when_contest_quota_is_used(self):
        participation = self._enter_contest()
        attempt = self._attempt(contest_participation=participation, is_submitted=True)
        self.assertFalse(
            self.client.get(self._url("result", attempt)).context_data["can_retake"]
        )

    def test_history_uses_requested_scope_and_keeps_hidden_results_private(self):
        standalone = self._attempt()
        lesson_attempt = self._attempt(lesson_quiz=self.lesson_quiz)
        participation = self._enter_contest(include_quiz=False)
        contest_attempt = self._attempt(
            contest_participation=participation,
            is_submitted=True,
            score=9,
            max_score=10,
        )
        url = self._url("attempt_list")

        self.assertEqual(
            list(self.client.get(url).context_data["attempts"]), [standalone]
        )
        lesson_attempts = self.client.get(self._url("attempt_list", lesson=True))
        self.assertEqual(
            list(lesson_attempts.context_data["attempts"]), [lesson_attempt]
        )

        ContestProblem.objects.create(
            contest=participation.contest,
            quiz=self.quiz,
            order=1,
            points=10,
            is_result_hidden=True,
        )
        contest_history = self.client.get(url)
        self.assertEqual(
            list(contest_history.context_data["attempts"]), [contest_attempt]
        )
        self.assertTrue(contest_history.context_data["is_result_hidden"])
        self.assertNotContains(contest_history, "9.0 / 10.0")
        self.assertContains(contest_history, "Contest — Quiz flow contest")

    def test_history_summary_and_attempt_numbers_are_stable_across_pages(self):
        for number in range(1, 22):
            self._attempt(
                is_submitted=True,
                attempt_number=number,
                score=15 if number == 21 else 1,
                max_score=20,
            )
        for page_number, first_attempt_number in ((1, "#21"), (2, "#1")):
            with self.subTest(page=page_number):
                response = self.client.get(
                    self._url("attempt_list"), {"page": page_number}
                )
                page = BeautifulSoup(response.content, "html.parser")
                self.assertEqual(
                    [
                        value.get_text(strip=True)
                        for value in page.select(".stat-value")
                    ],
                    ["21", "15.0 / 20.0"],
                )
                self.assertEqual(
                    page.select_one(".attempt-number").get_text(strip=True),
                    first_attempt_number,
                )

    def test_history_only_offers_continue_to_the_attempt_owner(self):
        draft = self._attempt()
        continue_url = self._url("take", draft)
        url = self._url("attempt_list")
        self.assertContains(self.client.get(url), continue_url)
        editor = User.objects.create_superuser("quiz_history_admin")
        Profile.objects.create(user=editor, language=self.profile.language)
        self.client.force_login(editor)
        response = self.client.get(url, {"user": self.profile.username})
        self.assertTrue(response.context_data["viewing_other_user"])
        self.assertEqual(list(response.context_data["attempts"]), [draft])
        self.assertNotContains(response, continue_url)
