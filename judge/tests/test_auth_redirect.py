"""Login redirects and access checks for protected HTML pages."""

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from judge.models import (
    Course,
    CourseLesson,
    CourseLessonQuiz,
    Language,
    Profile,
    Quiz,
    QuizQuestion,
)


class AuthRedirectTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("plainuser")
        Profile.objects.get_or_create(
            user=cls.user, defaults={"language": Language.get_python3()}
        )
        course = Course.objects.create(
            name="Auth Course", slug="authcourse", is_public=True, is_open=True
        )
        lesson = CourseLesson.objects.create(
            course=course, title="L1", order=1, points=100
        )
        quiz = Quiz.objects.create(code="accquiz", title="Acc Quiz")
        question = QuizQuestion.objects.create(
            question_type="MC",
            title="Q",
            content="?",
            choices=[{"id": "a", "text": "1"}],
            correct_answers={"answers": "a"},
        )
        lesson_quiz = CourseLessonQuiz.objects.create(
            lesson=lesson, quiz=quiz, is_visible=True
        )
        lesson_args = (course.slug, lesson.pk)
        cls.routes = {
            "course_grades": (course.slug,),
            "edit_course_lessons": (course.slug,),
            "edit_course_lessons_new": lesson_args,
            "course_add": (),
            "notification": (),
            "internal_problem_queue": (),
            "grading_dashboard": (),
            "quiz_edit": (quiz.code,),
            "question_bank_edit": (question.pk,),
            "course_lesson_quiz_create": lesson_args,
            "course_lesson_quiz_edit": (*lesson_args, lesson_quiz.pk),
            "course_lesson_quiz_delete": (*lesson_args, lesson_quiz.pk),
            "quiz_attempt_list": (quiz.code,),
            "lesson_quiz_detail": (*lesson_args, quiz.code),
        }

    def test_anonymous_redirect_preserves_destination(self):
        for name, args in self.routes.items():
            with self.subTest(route=name):
                url = reverse(name, args=args)
                self.assertRedirects(
                    self.client.get(url),
                    f"/accounts/login/?next={url}",
                    fetch_redirect_response=False,
                )

    def test_authenticated_user_without_special_roles(self):
        self.client.force_login(self.user)
        for name, status in {
            "course_grades": 403,
            "internal_problem_queue": 403,
            "grading_dashboard": 200,
            "quiz_edit": 403,
            "question_bank_edit": 403,
            "course_lesson_quiz_create": 403,
        }.items():
            with self.subTest(route=name):
                url = reverse(name, args=self.routes[name])
                self.assertEqual(self.client.get(url).status_code, status)
