from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import Language, Problem, ProblemGroup, ProblemType, Profile, Solution
from judge.views.problem import ProblemList


@override_settings(
    ENABLE_FTS=False,
    LANGUAGE_CODE="en",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "problem-list-filter-tests",
        }
    },
)
class ProblemListFiltersTest(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("list_filter_user")
        cls.profile = Profile.objects.create(
            user=cls.user, language=Language.objects.first()
        )
        cls.group = ProblemGroup.objects.create(
            name="filtertests", full_name="Filter tests"
        )
        cls.topic = ProblemType.objects.create(
            name="filtertopic", full_name="Filter topic"
        )
        for code, points in (("filteralpha", 25), ("filterbeta", 60)):
            problem = Problem.objects.create(
                code=code,
                name=code,
                group=cls.group,
                time_limit=1,
                memory_limit=65536,
                points=points,
                is_public=True,
            )
            problem.types.add(cls.topic)
            problem.authors.add(cls.profile)

    def page(self, url=None, query=None):
        response = self.client.get(url or reverse("problem_list"), query or {})
        self.assertEqual(response.status_code, 200)
        return response, BeautifulSoup(response.content, "html.parser")

    def setUp(self):
        cache.clear()

    def test_filters_apply_with_the_panel_collapsed_for_guests_and_users(self):
        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated):
                if authenticated:
                    self.client.force_login(self.user)
                response, html = self.page(
                    query={"type": self.topic.pk, "point_start": 10, "point_end": 50}
                )
                self.assertEqual(
                    [problem.code for problem in response.context["problems"]],
                    ["filteralpha"],
                )
                self.assertEqual(response.context["problem_filter_count"], 3)
                self.assertTrue(
                    html.select_one("#problem-list-filter-fields").has_attr("hidden")
                )
                self.assertIsNone(html.select_one("#content-right"))
                self.assertEqual(bool(html.select_one("#hide_solved")), authenticated)

    def test_active_topic_can_be_changed_without_revealing_algorithm_tags(self):
        _, html = self.page(query={"type": self.topic.pk, "show_types": "0"})
        self.assertFalse(html.select_one("#show_types").has_attr("checked"))
        self.assertEqual(
            html.select_one("#types option[selected]")["value"], str(self.topic.pk)
        )
        self.assertFalse(html.select("#problem-table td.types"))

    def test_clear_filters_keeps_sort_and_display_choices(self):
        self.client.force_login(self.user)
        response, _ = self.page(
            query={
                "type": self.topic.pk,
                "authors": self.profile.pk,
                "category": self.group.pk,
                "point_start": 10,
                "point_end": 50,
                "hide_solved": "1",
                "show_types": "1",
                "show_editorial": "1",
                "order": "points",
            }
        )
        clear_url = response.context["clear_problem_filters_url"]
        query = parse_qs(urlsplit(clear_url).query)
        self.assertEqual(
            query,
            {
                "show_types": ["1"],
                "show_editorial": ["1"],
                "order": ["points"],
                "hide_solved": ["0"],
                "show_solved_only": ["0"],
            },
        )
        response, _ = self.page(clear_url)
        self.assertEqual(response.context["problem_filter_count"], 0)
        self.assertEqual(
            [problem.code for problem in response.context["problems"]],
            ["filteralpha", "filterbeta"],
        )

    def test_unchecked_flags_override_saved_preferences(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["show_types"] = session["hide_solved"] = True
        session.save()
        _, html = self.page(query={"show_types": "0", "hide_solved": "0"})
        self.assertFalse(html.select_one("#show_types").has_attr("checked"))
        self.assertFalse(html.select_one("#hide_solved").has_attr("checked"))
        self.assertIsNotNone(
            html.select_one('input[type="hidden"][name="show_types"][value="0"]')
        )

    def test_switching_to_feed_keeps_filters_without_a_search_term(self):
        _, html = self.page(
            query={"type": self.topic.pk, "show_types": "0", "point_end": 50, "page": 1}
        )
        query = parse_qs(urlsplit(html.select_one("#feed-tab")["href"]).query)
        self.assertEqual(query["type"], [str(self.topic.pk)])
        self.assertEqual(query["show_types"], ["0"])
        self.assertEqual(query["point_end"], ["50"])
        self.assertNotIn("page", query)

    def test_feed_keeps_its_right_filter_and_existing_controls(self):
        _, html = self.page(
            reverse("problem_feed_new"), {"show_types": "0", "type": self.topic.pk}
        )
        self.assertIsNotNone(html.select_one("#content-right #filter-form"))
        self.assertIsNone(html.select_one("#problem-list-filter-toggle"))
        self.assertIsNotNone(html.select_one("#types"))
        self.assertFalse(html.select_one("#show_types").has_attr("checked"))
        self.assertIsNotNone(
            html.select_one('input[type="checkbox"][name="show_editorial"]')
        )
        self.assertEqual(len(html.select(".problem-feed-card")), 2)
        for link in html.select(".page-tabs a"):
            self.assertEqual(
                parse_qs(urlsplit(link["href"]).query)["type"], [str(self.topic.pk)]
            )

    def test_feed_unchecked_flags_override_saved_preferences(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["show_types"] = session["hide_solved"] = session["show_editorial"] = (
            True
        )
        session.save()
        _, html = self.page(
            reverse("problem_feed_new"),
            {
                "show_types": "0",
                "hide_solved": "0",
                "show_editorial": "0",
                "point_end": 50,
                "order": "points",
            },
        )
        for name in ("show_types", "hide_solved", "show_editorial"):
            self.assertFalse(html.select_one("#" + name).has_attr("checked"))
            self.assertIsNotNone(
                html.select_one('input[type="hidden"][name="' + name + '"][value="0"]')
            )
        self.assertEqual(len(html.select(".problem-feed-card")), 1)

    def test_editorial_links_require_published_public_solutions_on_all_feed_pages(self):
        public_problem = Problem.objects.get(code="filteralpha")
        other_problem = Problem.objects.get(code="filterbeta")
        Solution.objects.create(
            problem=public_problem,
            is_public=True,
            publish_on=timezone.now() - timedelta(days=1),
            content="Public solution body should never appear in the feed",
        )
        solution = Solution.objects.create(
            problem=other_problem,
            is_public=False,
            publish_on=timezone.now() - timedelta(days=1),
            content="Private solution body should never appear in the feed",
        )
        expected = reverse("problem_editorial", args=[public_problem.code])
        for state in ("private", "future", "missing"):
            if state == "future":
                solution.is_public = True
                solution.publish_on = timezone.now() + timedelta(days=1)
                solution.save()
            elif state == "missing":
                solution.delete()
            for route in ("problem_feed", "problem_feed_new"):
                for fragment, show_editorial in (
                    (False, False),
                    (False, True),
                    (True, False),
                    (True, True),
                ):
                    with self.subTest(
                        state=state,
                        route=route,
                        fragment=fragment,
                        show_editorial=show_editorial,
                    ):
                        query = {
                            "search": "filter",
                            "show_types": "1",
                            "show_editorial": str(int(show_editorial)),
                        }
                        if fragment:
                            query["only_content"] = "1"
                        response, html = self.page(reverse(route), query)
                        self.assertEqual(
                            [
                                link["href"]
                                for link in html.select(".problem-feed-editorial")
                            ],
                            [expected] if show_editorial else [],
                        )
                        self.assertNotIn(
                            b"solution body should never appear", response.content
                        )

    def test_displayed_sort_always_has_a_unique_tiebreaker(self):
        view = ProblemList()
        for order in ("-date", "points", "-ac_rate", "name", "group"):
            with self.subTest(order=order):
                view.order = order
                queryset = view.sort_queryset(Problem.objects.all())
                compiler = queryset.query.get_compiler(using=queryset.db)
                ordering = [sql for _, (sql, _, _) in compiler.get_order_by()]
                self.assertTrue(
                    ordering[-1].endswith(
                        compiler.quote_name_unless_alias(Problem._meta.pk.column)
                        + " ASC"
                    )
                )
