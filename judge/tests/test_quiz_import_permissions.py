from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from judge.models import Language, Profile, Quiz, QuizQuestion


class QuizImportPermissionsTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        self.owner = User.objects.create_user(username="importowner")
        self.other = User.objects.create_user(username="otherimporter")
        for user in (self.owner, self.other):
            Profile.objects.get_or_create(
                user=user, defaults={"language": Language.objects.first()}
            )
        permission = Permission.objects.get(
            content_type__app_label="judge", codename="use_ai_features"
        )
        self.owner.user_permissions.add(permission)
        self.other.user_permissions.add(permission)
        self.client.force_login(self.owner)

    def test_import_result_requires_owner_and_is_redacted_on_generic_status(self):
        task_id = str(uuid4())
        cache_key = f"quiz_import_owner_{task_id}"
        cache.set(cache_key, self.owner.pk)
        self.addCleanup(cache.delete, cache_key)
        task_result = Mock(
            state="SUCCESS", result={"success": True, "questions": [{"title": "Exam"}]}
        )
        status = reverse("quiz_import_task_status")
        generic = reverse("task_status_ajax")
        with patch("judge.views.tasks.AsyncResult", return_value=task_result) as lookup:
            self.assertEqual(
                self.client.get(status, {"id": task_id}).json()["questions"],
                [{"title": "Exam"}],
            )
            self.client.force_login(self.other)
            lookup.reset_mock()
            self.assertEqual(self.client.get(status, {"id": task_id}).status_code, 404)
            lookup.assert_not_called()
            self.client.logout()
            self.assertEqual(self.client.get(status, {"id": task_id}).status_code, 404)
            self.assertEqual(
                self.client.get(generic, {"id": task_id}).json(), {"code": "SUCCESS"}
            )
            response = self.client.get(reverse("task_status", args=[task_id]))
            self.assertNotContains(response, "Exam")
            task_result.result = {"message": "Ordinary task output"}
            self.assertEqual(
                self.client.get(generic, {"id": task_id}).json(),
                {"code": "SUCCESS", "message": "Ordinary task output"},
            )
            task_result.result = {
                "quiz_import": True,
                "success": False,
                "error": "Private error",
            }
            self.assertEqual(
                self.client.get(generic, {"id": task_id}).json(), {"code": "SUCCESS"}
            )

    def test_create_quiz_requires_access_to_every_question(self):
        private = QuizQuestion.objects.create(
            title="Private question", question_type="ES"
        )
        private.authors.add(self.other.profile)
        public = QuizQuestion.objects.create(
            title="Public question", question_type="ES", is_public=True
        )
        url = reverse("quiz_import_create_quiz")
        data = {
            "code": "importcheck",
            "title": "Import Check",
            "question_ids": [private.pk, public.pk],
        }

        response = self.client.post(url, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Quiz.objects.filter(code=data["code"]).exists())

        private.curators.add(self.owner.profile)
        response = self.client.post(url, data, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        quiz = Quiz.objects.get(code=data["code"])
        self.assertEqual(
            list(
                quiz.quiz_questions.order_by("order").values_list(
                    "question_id", flat=True
                )
            ),
            data["question_ids"],
        )
