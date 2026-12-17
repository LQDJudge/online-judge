import json

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from bs4 import BeautifulSoup

from judge.models import Language, Profile, Quiz, QuizQuestion, QuizQuestionAssignment


class QuizEditorSaveTest(TestCase):
    fixtures = ["language_small"]

    def setUp(self):
        user = User.objects.create_user("quiz_assignment_editor")
        self.profile, _ = Profile.objects.get_or_create(
            user=user, defaults={"language": Language.objects.first()}
        )
        self.client.force_login(user)
        self.quiz = Quiz.objects.create(
            code="quizassignments", title="Quiz assignments"
        )
        self.quiz.authors.add(self.profile)
        self.questions = [
            QuizQuestion.objects.create(
                title=title,
                content=title,
                question_type="MC",
                is_public=True,
                choices=[{"id": "a", "text": "A"}],
                correct_answers={"answers": "a"},
            )
            for title in ("First", "Second", "New")
        ]
        self.first, self.second = [
            QuizQuestionAssignment.objects.create(
                quiz=self.quiz, question=question, points=3, order=index
            )
            for index, question in enumerate(self.questions[:2])
        ]
        self.url = reverse("quiz_edit", args=[self.quiz.code])

    def test_quiz_help_is_selective_and_separate_from_checkbox_labels(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertIsNone(soup.find(id="id_title_helptext"))
        for field in ("time_limit", "is_shown_answer", "is_public"):
            label = soup.find("label", attrs={"for": "id_" + field})
            button = label.parent.select_one("[data-field-help-button]")
            self.assertIsNone(button.find_parent("label"))
            self.assertEqual(button["type"], "button")
            self.assertEqual(button["aria-controls"], "id_" + field + "_helptext")
            self.assertTrue(soup.find(id=button["aria-controls"]).has_attr("hidden"))

    def _save(self, changes, title=None):
        return self.client.post(
            self.url,
            {
                "code": self.quiz.code,
                "title": self.quiz.title if title is None else title,
                "time_limit": 0,
                "authors": [self.profile.id],
                "question_changes": json.dumps(changes),
            },
        )

    def test_new_question_keeps_its_position_and_zero_points(self):
        question = self.questions[2]
        changes = {
            "question_order": [
                self.second.question_id,
                question.id,
                self.first.question_id,
            ],
            "added": [{"questionId": question.id, "points": 0}],
            "updated": {str(self.first.id): {"points": 7}},
        }
        self.assertRedirects(
            self._save(changes), self.url, fetch_redirect_response=False
        )
        self.assertEqual(
            list(self.quiz.quiz_questions.values_list("question_id", "points")),
            [
                (self.second.question_id, 3),
                (question.id, 0),
                (self.first.question_id, 7),
            ],
        )

    def test_invalid_settings_keep_pending_question_edits(self):
        changes = {
            "question_order": [self.questions[2].id, self.second.question_id],
            "added": [{"questionId": self.questions[2].id, "points": 0}],
            "updated": {str(self.second.id): {"points": 6}},
            "removed": [self.first.id],
        }
        response = self._save(changes, title="")
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        draft = json.loads(page.select_one("#quiz-question-draft").string)
        self.assertEqual(draft["question_order"], changes["question_order"])
        self.assertEqual(draft["added"][0]["points"], 0)
        self.assertEqual(draft["added"][0]["title"], "New")
        self.assertEqual(draft["updated"], changes["updated"])
        self.assertEqual(draft["removed"], changes["removed"])
        self.assertEqual(self.quiz.quiz_questions.count(), 2)
        self.assertEqual(
            page.select(f'a[href="{reverse("question_bank_create")}"]'), []
        )

    def test_validation_preserves_pasted_question_order(self):
        ids = [self.questions[index].id for index in (2, 0, 1)]
        response = self.client.post(
            reverse("quiz_validate_questions"),
            {"ids": ids},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.json()["valid"]], ids)
