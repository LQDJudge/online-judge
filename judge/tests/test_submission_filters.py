from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from bs4 import BeautifulSoup

from judge.models import Language, Problem, ProblemGroup, Profile, Submission
from judge.models.profile import Friend
from judge.views.submission import AllFriendSubmissions


@override_settings(
    LANGUAGE_CODE="en",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "submission-filter-tests",
        }
    },
)
class SubmissionFiltersTest(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        cls.language, cls.other_language = list(Language.objects.order_by("id")[:2])
        cls.users = {}
        cls.profiles = {}
        for name in ("viewer", "followed", "stranger"):
            user = User.objects.create_user("submission_filter_" + name)
            cls.users[name] = user
            cls.profiles[name] = Profile.objects.create(
                user=user, language=cls.language
            )
        group = ProblemGroup.objects.create(name="subfilter", full_name="Filter tests")
        cls.problem = Problem.objects.create(
            code="subfilterpublic",
            name="Public problem",
            group=group,
            time_limit=1,
            memory_limit=65536,
            points=100,
            is_public=True,
        )
        cls.private_problem = Problem.objects.create(
            code="subfilterprivate",
            name="Private problem",
            group=group,
            time_limit=1,
            memory_limit=65536,
            points=100,
            is_public=False,
        )
        cls.submissions = []
        for name, problem, language, result in (
            ("viewer", cls.problem, cls.language, "AC"),
            ("followed", cls.problem, cls.language, "WA"),
            ("followed", cls.problem, cls.other_language, "AC"),
            ("stranger", cls.problem, cls.language, "AC"),
            ("followed", cls.private_problem, cls.language, "AC"),
        ):
            cls.submissions.append(
                Submission.objects.create(
                    user=cls.profiles[name],
                    problem=problem,
                    language=language,
                    status="D",
                    result=result,
                    points=100 if result == "AC" else 0,
                )
            )

    def setUp(self):
        cache.clear()
        Friend.make_follow(self.profiles["viewer"], self.profiles["followed"])
        self.client.force_login(self.users["viewer"])

    def test_problem_submission_tabs_preserve_status_and_language(self):
        response = self.client.get(
            reverse("chronological_submissions", args=[self.problem.code]),
            {"status": ["AC", "WA"], "language": self.language.key, "page": 1},
        )
        self.assertEqual(response.status_code, 200)
        page = BeautifulSoup(response.content, "html.parser")
        for tab in (
            "all_submissions_list",
            "my_submissions_tab",
            "best_submissions_list",
        ):
            link = page.select_one(f"#{tab}-tab")["href"]
            self.assertEqual(
                parse_qs(urlsplit(link).query),
                {"status": ["AC", "WA"], "language": [self.language.key]},
            )
            tab_page = BeautifulSoup(self.client.get(link).content, "html.parser")
            self.assertIsNone(tab_page.select_one(".left-sidebar #problem_detail-tab"))
            heading = tab_page.select_one(".page-heading")
            self.assertEqual(
                heading.get_text(" ", strip=True),
                f"Submissions for {self.problem.name}",
            )
            self.assertEqual(
                heading.select_one("a")["href"],
                reverse("problem_detail", args=[self.problem.code]),
            )

    def test_problem_submissions_distinguish_empty_and_filtered_results(self):
        path = reverse("chronological_submissions", args=[self.problem.code])
        self.assertContains(
            self.client.get(path, {"status": "IE"}),
            "No submissions match these filters.",
        )
        empty_problem = Problem.objects.create(
            code="subfilterempty",
            name="Empty public problem",
            group=self.problem.group,
            time_limit=1,
            memory_limit=65536,
            points=100,
            is_public=True,
        )
        self.assertContains(
            self.client.get(
                reverse("chronological_submissions", args=[empty_problem.code])
            ),
            "No submissions yet.",
        )

    def test_friends_page_keeps_scope_and_renders_before_statistics(self):
        with patch.object(
            AllFriendSubmissions,
            "get_result_data",
            side_effect=AssertionError("Statistics should not load with rows"),
        ):
            response = self.client.get(reverse("all_friend_submissions"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [s.pk for s in response.context["submissions"]],
            [self.submissions[i].pk for i in (2, 1, 0)],
        )
        html = BeautifulSoup(response.content, "html.parser")
        self.assertIsNotNone(html.select_one("#submission-stats-loading"))
        self.assertIsNone(html.select_one(".page-heading"))
        self.assertTrue(html.select_one("#submission-stats-content").has_attr("hidden"))
        self.assertIsNotNone(
            html.select_one('label#user-filter-label[for="user-filter"]')
        )
        self.assertEqual(
            html.select_one("#user-filter")["aria-labelledby"], "user-filter-label"
        )
        self.assertIsNotNone(html.select_one('button#go[type="submit"]'))

    def test_friends_statistics_respect_filters_and_current_membership(self):
        url = reverse("all_friend_submissions")
        query = {"results": "1", "status": "AC", "language": self.language.key}
        response = self.client.get(url, query)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results_json"]["total"], 1)
        response = self.client.get(url, {"results": "1"})
        self.assertEqual(response.json()["results_json"]["total"], 3)
        Friend.remove_follow(self.profiles["viewer"], self.profiles["followed"])
        response = self.client.get(url, {"results": "1"})
        self.assertEqual(response.json()["results_json"]["total"], 1)

    def test_user_route_keeps_single_user_scope_and_existing_filtering(self):
        response = self.client.get(
            reverse("all_user_submissions", args=[self.users["followed"].username]),
            {"status": "AC", "language": self.other_language.key},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [s.pk for s in response.context["submissions"]], [self.submissions[2].pk]
        )

    def test_guests_have_status_language_filters_and_login_for_friends(self):
        self.client.logout()
        response = self.client.get(reverse("all_submissions"), {"status": "WA"})
        self.assertEqual(response.status_code, 200)
        html = BeautifulSoup(response.content, "html.parser")
        self.assertIsNone(html.select_one("#user-filter"))
        self.assertIsNotNone(html.select_one("#status"))
        self.assertIsNotNone(html.select_one("#language"))
        response = self.client.get(reverse("all_friend_submissions"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/?next=", response.url)
