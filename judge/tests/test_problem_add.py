from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse

from bs4 import BeautifulSoup

from judge.models import Language, Problem, ProblemGroup, Profile
from judge.views.problem import ProblemAdd


@override_settings(LANGUAGE_CODE="en")
class ProblemAddTest(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser("problem_creator", password="pw")
        cls.profile = Profile.objects.create(
            user=cls.user, language=Language.objects.first()
        )
        cls.group = ProblemGroup.objects.create(name="addtest", full_name="Add test")

    def setUp(self):
        self.client.force_login(self.user)
        self.payload = {
            "code": "32132",
            "name": "New problem",
            "group": self.group.pk,
            "authors": [self.profile.pk],
            "time_limit": 1,
            "memory_limit": 64,
            "memory_unit": "MB",
            "points": 1,
            "allowed_languages": [self.profile.language_id],
        }

    def test_successful_creation_and_repeated_submission(self):
        response = self.client.post(reverse("problem_add"), self.payload)
        self.assertEqual(response.status_code, 302)
        problem = Problem.objects.get(code="32132")
        self.assertEqual(list(problem.authors.all()), [self.profile])

        response = self.client.post(reverse("problem_add"), self.payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("code", response.context["form"].errors)
        self.assertEqual(Problem.objects.filter(code="32132").count(), 1)

    def test_duplicate_created_after_validation_returns_field_error(self):
        original_form_valid = ProblemAdd.form_valid

        def create_competing_problem(view, form):
            # A different request wins after this form's uniqueness checks.
            Problem.objects.create(
                code=form.cleaned_data["code"],
                name="Existing winner",
                group=self.group,
                time_limit=1,
                memory_limit=65536,
                points=1,
            )
            return original_form_valid(view, form)

        with patch.object(ProblemAdd, "form_valid", create_competing_problem):
            response = self.client.post(reverse("problem_add"), self.payload)

        self.assertEqual(response.status_code, 200)
        self.assertIn("code", response.context["form"].errors)
        self.assertEqual(response.context["form"].data["name"], "New problem")
        problem = Problem.objects.get(code="32132")
        self.assertEqual(problem.name, "Existing winner")
        self.assertFalse(problem.authors.exists())
        self.assertEqual(Problem.objects.filter(code="32132").count(), 1)

    def test_unrelated_integrity_error_is_not_hidden(self):
        with patch.object(
            Problem, "save", side_effect=IntegrityError("other constraint")
        ):
            with self.assertRaisesMessage(IntegrityError, "other constraint"):
                self.client.post(reverse("problem_add"), self.payload)
        self.assertFalse(Problem.objects.filter(code="32132").exists())

    def test_problem_and_editorial_have_separate_comment_settings(self):
        response = self.client.post(
            reverse("problem_add"), {**self.payload, "comment_mode": "disabled"}
        )
        self.assertEqual(response.status_code, 302)
        problem = Problem.objects.get(code=self.payload["code"])
        url = reverse("problem_edit_solutions", args=[problem.code])
        self.assert_editorial_fields(url)
        response = self.client.post(
            url,
            {
                "publish_on": "2025-01-01 10:00:00",
                "content": "Editorial",
                "authors": [self.profile.pk],
                "comment_mode": "read_only",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assert_editorial_fields(url)
        self.assertEqual(problem.solution.comment_locks.get().mode, "read_only")
        self.assertEqual(problem.comment_locks.get().mode, "disabled")

    def assert_editorial_fields(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        labels = soup.select(".solutions-page .field-with-help label")
        self.assertEqual(
            [label["for"] for label in labels],
            [
                "id_is_public",
                "id_publish_on",
                "id_authors",
                "id_comment_mode",
                "id_content",
            ],
        )
        self.assertEqual(
            [
                b["aria-controls"]
                for b in soup.select(".solutions-page [data-field-help-button]")
            ],
            [
                "id_is_public_helptext",
                "id_publish_on_helptext",
                "id_comment_mode_helptext",
            ],
        )

    def test_test_data_help_preserves_hidden_controls_for_editor_scripts(self):
        self.client.post(reverse("problem_add"), self.payload)
        response = self.client.get(reverse("problem_data", args=[self.payload["code"]]))
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        table = soup.find(id="id_problem-data-checker").find_parent("table")
        for name in ("generator_script", "checker_args"):
            controls = table.select(f'input[type="hidden"][name="problem-data-{name}"]')
            self.assertEqual(len(controls), 1)
        for name in ("checker", "generator"):
            panel_id = f"id_problem-data-{name}_helptext"
            self.assertIsNotNone(
                table.find("button", attrs={"aria-controls": panel_id})
            )
            self.assertTrue(table.find(id=panel_id).has_attr("hidden"))
        self.assertEqual(
            len(soup.select("#case-table thead [data-field-help-button]")), 3
        )

    def test_problem_lock_uses_inline_help(self):
        self.client.post(reverse("problem_add"), self.payload)
        response = self.client.get(reverse("problem_edit", args=[self.payload["code"]]))
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        label = soup.select_one('label[for="id_is_locked"]')
        button = label.parent.select_one("button[data-field-help-button]")
        self.assertEqual(button["type"], "button")
        panel = soup.find(id=button["aria-controls"])
        self.assertTrue(panel.has_attr("hidden"))
        self.assertIn("only superusers", panel.get_text())
