from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import (
    Contest,
    Friend,
    Language,
    Organization,
    Problem,
    ProblemGroup,
    Profile,
    Submission,
    UsernameModerationCase,
)
from judge.views.organization import OrganizationSubmissions


class OrganizationSubmissionsTests(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        cls.language, cls.other_language = list(Language.objects.order_by("id")[:2])
        cls.member, cls.submitter, cls.outsider = [
            Profile.objects.get_or_create(
                user=User.objects.create_user(username=username),
                defaults={"language": cls.language},
            )[0]
            for username in (
                "group_sub_member",
                "group_sub_author",
                "group_sub_outsider",
            )
        ]
        cls.group = cls.make_group("submissions-group")
        other_group = cls.make_group("submissions-other-group")
        cls.group.members.add(cls.member, cls.submitter)
        other_group.members.add(cls.member)
        category = ProblemGroup.objects.create(
            name="groupsubmissions", full_name="Group submissions"
        )
        cls.problem = Problem.objects.create(
            code="groupsubmissionproblem",
            name="Group submission problem",
            group=category,
            time_limit=1,
            memory_limit=65536,
            points=5,
            is_public=True,
        )

        cls.contest = cls.make_contest("groupsubvisible", cls.group, visible=True)
        cls.hidden_contest = cls.make_contest(
            "groupsubhidden", cls.group, visible=False
        )
        cls.hidden_contest.authors.add(cls.submitter)
        other_contest = cls.make_contest("groupsubother", other_group, visible=True)

        cls.first = cls.make_submission(cls.submitter, cls.contest, "AC")
        cls.second = cls.make_submission(cls.submitter, cls.contest, "AC")
        cls.wrong = cls.make_submission(
            cls.submitter, cls.contest, "WA", cls.other_language
        )
        cls.own = cls.make_submission(cls.member, cls.contest, "WA")
        cls.hidden = cls.make_submission(cls.submitter, cls.hidden_contest, "AC")
        cls.make_submission(cls.submitter, other_contest, "AC")
        cls.make_submission(cls.submitter, None, "AC")
        cls.list_url = reverse(
            "organization_submissions", args=[cls.group.pk, cls.group.slug]
        )

    @classmethod
    def make_group(cls, slug):
        return Organization.objects.create(
            name=slug,
            slug=slug,
            short_name="Group",
            registrant=cls.member,
            is_open=False,
        )

    @staticmethod
    def make_contest(key, group, *, visible):
        now = timezone.now()
        contest = Contest.objects.create(
            key=key,
            name=key,
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            scoreboard_visibility=Contest.SCOREBOARD_VISIBLE,
        )
        contest.organizations.add(group)
        contest.is_visible = visible
        contest.save(update_fields=["is_visible"])
        return contest

    @classmethod
    def make_submission(cls, profile, contest, result, language=None):
        return Submission.objects.create(
            user=profile,
            problem=cls.problem,
            contest_object=contest,
            language=language or cls.language,
            status="D",
            result=result,
        )

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.client.force_login(self.member.user)

    def test_sidebar_highlights_submissions_for_every_submitter_scope(self):
        for query in (
            {},
            {"submitted_by": "me"},
            {"submitted_by": "friends"},
            {"user": self.submitter.username},
        ):
            with self.subTest(query=query):
                response = self.client.get(self.list_url, query)
                page = BeautifulSoup(response.content, "html.parser")
                active_tabs = page.select(".left-sidebar .left-sidebar-item.active")
                self.assertEqual(
                    [tab["id"] for tab in active_tabs], ["submissions-tab"]
                )

    def test_list_and_stats_include_only_submissions_from_accessible_group_contests(
        self,
    ):
        response = self.client.get(self.list_url)
        self.assertEqual(
            set(response.context_data["submissions"]),
            {self.first, self.second, self.wrong, self.own},
        )
        stats = self.client.get(self.list_url, {"results": "1"}).json()["results_json"]
        self.assertEqual(stats["total"], 4)

        self.client.force_login(self.submitter.user)
        self.assertIn(
            self.hidden, self.client.get(self.list_url).context_data["submissions"]
        )
        stats = self.client.get(self.list_url, {"results": "1"}).json()["results_json"]
        self.assertEqual(stats["total"], 5)

        self.client.force_login(self.outsider.user)
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        self.assertEqual(
            self.client.get(self.list_url, {"results": "1"}).status_code, 403
        )

    def test_username_status_and_language_stay_in_group_across_pages_and_stats(self):
        query = {
            "user": self.submitter.username,
            "status": "AC",
            "language": self.language.key,
        }
        with patch.object(OrganizationSubmissions, "paginate_by", 1):
            legacy_page = reverse(
                "organization_submissions", args=[self.group.pk, self.group.slug, 2]
            )
            response = self.client.get(legacy_page, query)
            self.assertEqual(list(response.context_data["submissions"]), [self.first])
            page = BeautifulSoup(response.content, "html.parser")
            form = page.select_one(".right-sidebar form#filter-form")
            self.assertEqual(form["action"], self.list_url)
            selected_option = form.select_one("#user-filter option[selected]")
            self.assertEqual(selected_option.text, self.submitter.username)
            self.assertEqual(
                form.select_one('input[type="hidden"][name="user"]')["value"],
                query["user"],
            )

            stats_path = page.select_one("#statistics-table")["data-stats-path"]
            self.assertEqual(urlsplit(stats_path).path, self.list_url)
            self.assertEqual(
                parse_qs(urlsplit(stats_path).query),
                {key: [value] for key, value in query.items()},
            )
            self.assertEqual(
                list(self.client.get(stats_path).context_data["submissions"]),
                [self.second],
            )
            stats_response = self.client.get(f"{stats_path}&results=1").json()
            self.assertEqual(stats_response["results_json"]["total"], 2)

    def test_my_and_friend_submissions_stay_in_the_group(self):
        Friend.make_follow(self.member, self.submitter)
        for scope, expected in (
            ("me", {self.own}),
            ("friends", {self.first, self.second, self.wrong, self.own}),
        ):
            with self.subTest(scope=scope):
                query = {"submitted_by": scope}
                response = self.client.get(self.list_url, query)
                self.assertEqual(set(response.context_data["submissions"]), expected)
                stats = self.client.get(self.list_url, {**query, "results": "1"})
                self.assertEqual(stats.json()["results_json"]["total"], len(expected))

    def test_submitter_search_suggests_only_visible_group_submitters(self):
        self.make_submission(self.outsider, self.hidden_contest, "AC")
        query = {"submitter_search": "1", "term": "group_sub"}
        response = self.client.get(self.list_url, query)
        self.assertEqual(
            [result["text"] for result in response.json()["results"]],
            [self.submitter.username, self.member.username],
        )
        self.client.force_login(self.outsider.user)
        self.assertEqual(self.client.get(self.list_url, query).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.list_url, query).status_code, 302)

    def test_hidden_username_cannot_be_used_as_a_public_filter(self):
        UsernameModerationCase.objects.create(
            user=self.submitter.user,
            username=self.submitter.username,
            public_identity_hidden=True,
        )
        query = {"user": self.submitter.username}
        response = self.client.get(self.list_url, query)
        self.assertContains(response, "No submissions match these filters.")
        stats = self.client.get(self.list_url, {**query, "results": "1"}).json()[
            "results_json"
        ]
        self.assertEqual(stats["total"], 0)
        results = self.client.get(
            self.list_url, {"submitter_search": "1", "term": self.submitter.username}
        ).json()["results"]
        self.assertEqual(results, [])
