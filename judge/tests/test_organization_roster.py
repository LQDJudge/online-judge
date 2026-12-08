from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import (
    BlogPost,
    Language,
    Organization,
    Profile,
    UsernameModerationCase,
)
from judge.services.official_school import create_school, enroll_school
from judge.views.organization import OrganizationUsers, get_top_contributors


class OrganizationRosterTests(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        language = Language.objects.first()
        (
            cls.admin,
            cls.alpha,
            cls.beta,
            cls.top,
            cls.unlisted,
            cls.outsider,
            cls.root,
        ) = [
            Profile.objects.get_or_create(
                user=User.objects.create_user(
                    username=username, is_superuser=username == "roster_root"
                ),
                defaults={"language": language},
            )[0]
            for username in (
                "roster_admin",
                "member_alpha",
                "member_beta",
                "roster_top",
                "member_unlisted",
                "member_outsider",
                "roster_root",
            )
        ]
        for profile, contribution in ((cls.top, 30), (cls.alpha, 20), (cls.beta, 10)):
            profile.contribution_points = contribution
            profile.save(update_fields=["contribution_points"])
        cls.unlisted.is_unlisted = True
        cls.unlisted.save(update_fields=["is_unlisted"])
        cls.group = Organization.objects.create(
            name="Roster group",
            slug="roster-group",
            short_name="Roster",
            registrant=cls.admin,
        )
        cls.group.admins.add(cls.admin)
        cls.group.members.add(cls.alpha, cls.beta, cls.top, cls.unlisted)
        cls.roster_url = cls.group.get_users_url()

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"

    def test_roster_search_and_pagination_stay_in_group_and_keep_rank(self):
        with patch.object(OrganizationUsers, "paginate_by", 1):
            page_one = self.client.get(
                self.roster_url, {"order": "-contribution_points", "search": " member "}
            )
            self.assertContains(page_one, f'action="{self.roster_url}"')
            self.assertContains(page_one, '<ul class="pagination">', count=1)
            self.assertNotContains(page_one, reverse("user_ranking_redirect"))
            self.assertEqual(page_one.context_data["search"], "member")
            self.assertEqual(page_one.context_data["users"], [(2, self.alpha)])

            next_url = page_one.context_data["page_prefix"] + "2"
            self.assertContains(page_one, next_url.replace("&", "&amp;"))
            page_two = self.client.get(next_url)
            self.assertEqual(page_two.context_data["users"], [(3, self.beta)])
            self.assertEqual(
                page_two.context_data["first_page_href"].split("?")[0], self.roster_url
            )
            sort_url = page_two.context_data["sort_links"]["performance_points"]
            self.assertNotIn("page=", sort_url)
            self.assertIn("search=", sort_url)
            self.assertEqual(
                self.client.get(sort_url).context_data["page_obj"].number, 1
            )

            old_page_url = reverse(
                "organization_users", args=[self.group.pk, self.group.slug, 2]
            )
            old_page = self.client.get(
                old_page_url, {"order": "-contribution_points", "search": "member"}
            )
            self.assertEqual(old_page.context_data["users"], [(3, self.beta)])
            self.assertTrue(
                old_page.context_data["first_page_href"].startswith(
                    self.roster_url + "?"
                )
            )

    def test_unauthorized_and_hidden_profiles_stay_out_of_search(self):
        UsernameModerationCase.objects.create(
            user=self.alpha.user,
            username=self.alpha.username,
            public_identity_hidden=True,
        )
        roster = self.client.get(self.roster_url)
        self.assertContains(roster, 'id="member-search"')
        self.assertNotContains(roster, self.alpha.username)
        for username in (
            self.unlisted.username,
            self.alpha.username,
            self.outsider.username,
        ):
            response = self.client.get(self.roster_url, {"search": username})
            self.assertContains(response, "No members found")
            self.assertEqual(response.context_data["users"], [])

        self.client.force_login(self.root.user)
        response = self.client.get(self.roster_url, {"search": self.alpha.username})
        self.assertEqual(response.context_data["users"][0][1], self.alpha)

    def test_inactive_member_stays_on_roster_without_affecting_standings(self):
        user = self.top.user
        user.is_active = False
        user.save(update_fields=["is_active"])
        response = self.client.get(self.roster_url, {"order": "-contribution_points"})
        self.assertEqual(
            response.context_data["users"],
            [(None, self.top), (1, self.alpha), (2, self.beta)],
        )

    def test_top_contributors_use_standings_eligibility(self):
        user = self.top.user
        user.is_active = False
        user.save(update_fields=["is_active"])
        for author in (self.top, self.unlisted, self.alpha):
            post = BlogPost.objects.create(
                title=author.username,
                slug=author.username,
                visible=True,
                publish_on=timezone.now(),
            )
            post.authors.add(author)
            post.organizations.add(self.group)
        self.assertEqual(
            [profile.pk for profile in get_top_contributors(self.group.pk)],
            [self.alpha.pk],
        )

    def test_bulk_add_shortcut_follows_group_and_school_permissions(self):
        school = create_school(
            self.root.user,
            name="Roster school",
            slug="roster-school",
            short_name="School",
            teachers=[self.admin],
        ).organization
        enroll_school(self.admin.user, school.pk, self.alpha.pk)
        group_add_url = reverse(
            "add_organization_member", args=[self.group.pk, self.group.slug]
        )
        school_add_url = reverse(
            "add_organization_member", args=[school.pk, school.slug]
        )

        self.client.force_login(self.admin.user)
        self.assertNotContains(self.client.get(self.roster_url), group_add_url)
        self.assertContains(self.client.get(school.get_users_url()), school_add_url)
        add_page = BeautifulSoup(self.client.get(school_add_url).content, "html.parser")
        self.assertEqual(
            add_page.select_one(".left-sidebar .active")["href"], school.get_users_url()
        )
        self.client.force_login(self.alpha.user)
        self.assertNotContains(self.client.get(school.get_users_url()), school_add_url)
        self.client.force_login(self.outsider.user)
        self.assertEqual(self.client.get(school.get_users_url()).status_code, 404)
        self.client.force_login(self.root.user)
        self.assertContains(self.client.get(self.roster_url), group_add_url)
