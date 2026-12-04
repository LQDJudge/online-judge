from unittest.mock import patch
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from bs4 import BeautifulSoup

from judge.models import (
    Language,
    Organization,
    Problem,
    ProblemGroup,
    ProblemType,
    Profile,
)
from judge.services.official_school import create_school
from judge.views.organization import OrganizationProblems


@override_settings(ENABLE_FTS=False)
class OrganizationProblemsTests(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        language = Language.objects.first()
        cls.admin, cls.member, cls.visitor, cls.root = [
            Profile.objects.get_or_create(
                user=User.objects.create_user(
                    username=username, is_superuser=username == "problem_group_root"
                ),
                defaults={"language": language},
            )[0]
            for username in (
                "problem_group_admin",
                "problem_group_member",
                "problem_group_visitor",
                "problem_group_root",
            )
        ]
        cls.group = Organization.objects.create(
            name="Group problems",
            slug="group-problems",
            short_name="Group",
            registrant=cls.admin,
            is_open=False,
        )
        cls.group.members.add(cls.member)
        cls.group.admins.add(cls.admin)
        cls.list_url = cls.group.get_problems_url()
        cls.random_url = reverse(
            "organization_problem_random", args=[cls.group.pk, cls.group.slug]
        )
        cls.category = ProblemGroup.objects.create(
            name="gpcategory", full_name="Category"
        )
        cls.topic = ProblemType.objects.create(name="gptopic", full_name="Topic")
        cls.alpha = cls.make_problem("groupproblema", points=5, organization=cls.group)
        cls.beta = cls.make_problem("groupproblemb", points=10, organization=cls.group)
        cls.alpha.authors.add(cls.admin, cls.root)
        cls.draft = cls.make_problem(
            "groupproblemdraft", organization=cls.group, public=False
        )
        cls.outside = cls.make_problem("outsideproblem")

    @classmethod
    def make_problem(
        cls, code, *, points=5, organization=None, public=True, private=False
    ):
        problem = Problem.objects.create(
            code=code,
            name=code,
            group=cls.category,
            time_limit=1,
            memory_limit=65536,
            points=points,
            is_public=public,
            is_organization_private=private,
        )
        problem.types.add(cls.topic)
        if organization:
            problem.organizations.add(organization)
        return problem

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"

    def problem_ids(self, response):
        self.assertEqual(response.status_code, 200)
        return {problem.pk for problem in response.context_data["problems"]}

    def test_group_scope_respects_tab_access_and_individual_problem_visibility(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 302)
        self.client.force_login(self.visitor.user)
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        self.assertEqual(self.client.get(self.random_url).status_code, 403)

        for actor in (self.member, self.admin, self.root):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor.user)
                self.assertEqual(
                    self.problem_ids(self.client.get(self.list_url)),
                    (
                        {self.alpha.pk, self.beta.pk}
                        if actor == self.member
                        else {self.alpha.pk}
                    ),
                )

        school = create_school(
            self.root.user,
            name="Problem school",
            slug="problem-school",
            short_name="School",
            teachers=[self.admin],
        ).organization
        school_problem = self.make_problem(
            "schoolproblem", organization=school, private=True
        )
        self.client.force_login(self.admin.user)
        self.assertEqual(
            self.problem_ids(self.client.get(school.get_problems_url())),
            {school_problem.pk},
        )
        self.client.force_login(self.visitor.user)
        self.assertEqual(self.client.get(school.get_problems_url()).status_code, 404)

    def test_random_uses_the_group_and_the_same_filters(self):
        self.client.force_login(self.member.user)
        response = self.client.get(
            self.random_url, {"search": self.beta.code, "type": self.topic.pk}
        )
        self.assertRedirects(
            response, self.beta.get_absolute_url(), fetch_redirect_response=False
        )

        filters = {"search": self.outside.code, "show_types": "0"}
        response = self.client.get(self.random_url, {**filters, "page": 2})
        self.assertRedirects(
            response,
            f"{self.list_url}?{urlencode(filters)}",
            fetch_redirect_response=False,
        )

    def test_top_filters_and_sort_reset_legacy_page_to_canonical_list(self):
        self.client.force_login(self.member.user)
        session = self.client.session
        session["show_types"] = True
        session.save()
        legacy_page = reverse(
            "organization_problems", args=[self.group.pk, self.group.slug, 2]
        )
        with patch.object(OrganizationProblems, "paginate_by", 1):
            response = self.client.get(
                legacy_page, {"type": self.topic.pk, "show_types": "0"}
            )
            self.assertEqual(response.status_code, 200)
            html = BeautifulSoup(response.content, "html.parser")
            self.assertEqual(
                html.select_one("form#filter-form")["action"], self.list_url
            )
            self.assertEqual(
                html.select_one("button#random")["data-random-url"], self.random_url
            )
            self.assertIsNone(html.select_one("#search-org"))
            self.assertFalse(html.select_one("#show_types").has_attr("checked"))
            self.assertFalse(html.select("#problem-table td.types"))
            self.assertIn("show_types=0", response.context_data["first_page_href"])
            sort_link = response.context_data["sort_links"]["points"]
            self.assertTrue(sort_link.startswith(self.list_url + "?"))
            self.assertEqual(
                self.client.get(sort_link).context_data["page_obj"].number, 1
            )

    def test_hidden_results_are_ignored_by_solved_filter(self):
        self.client.force_login(self.member.user)
        with (
            patch(
                "judge.views.problem.user_completed_ids", return_value={self.alpha.pk}
            ),
            patch(
                "judge.views.problem.hidden_result_best_submission_problem_ids",
                return_value={self.alpha.pk},
            ),
        ):
            response = self.client.get(
                self.list_url, {"search": self.alpha.code, "hide_solved": "1"}
            )
        self.assertEqual(self.problem_ids(response), {self.alpha.pk})
        self.assertNotIn(self.alpha.pk, response.context_data["completed_problem_ids"])
