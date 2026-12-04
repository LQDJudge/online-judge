from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bs4 import BeautifulSoup

from judge.models import Contest, Language, Organization, Profile
from judge.services.official_school import create_school
from judge.views.organization import OrganizationContests


@override_settings(ENABLE_FTS=False)
class OrganizationContestsTests(TestCase):
    fixtures = ["language_small"]

    @classmethod
    def setUpTestData(cls):
        language = Language.objects.first()
        cls.admin, cls.member, cls.root = [
            Profile.objects.get_or_create(
                user=User.objects.create_user(
                    username=username, is_superuser=username == "org_contest_root"
                ),
                defaults={"language": language},
            )[0]
            for username in (
                "org_contest_admin",
                "org_contest_member",
                "org_contest_root",
            )
        ]
        cls.group = Organization.objects.create(
            name="Contest group",
            slug="contest-group",
            short_name="Group",
            registrant=cls.admin,
            is_open=False,
        )
        cls.group.admins.add(cls.admin)
        cls.group.members.add(cls.admin, cls.member)
        cls.group_url = cls.group.get_contests_url()
        cls.now = timezone.now()
        cls.make_contest("groupcurrent", hours=-1, group=cls.group)
        cls.upcoming = cls.make_contest("groupfuture", hours=24, group=cls.group)
        cls.past = cls.make_contest("grouppast", hours=-24, group=cls.group, rated=True)
        cls.older = cls.make_contest("groupolder", hours=-72, group=cls.group)
        cls.make_contest("unrelated", hours=-24, rated=True)

    @classmethod
    def make_contest(cls, key, *, hours, group=None, rated=False):
        start = cls.now + timedelta(hours=hours)
        contest = Contest.objects.create(
            key=key,
            name=key,
            start_time=start,
            end_time=start + timedelta(hours=2),
            is_visible=group is None,
            is_rated=rated,
        )
        if group:
            contest.organizations.add(group)
            contest.refresh_from_db()
            contest.is_visible = True
            contest.save(update_fields=["is_visible"])
        return contest

    def setUp(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        self.client.force_login(self.member.user)

    def test_group_filter_uses_the_sidebar_and_pins_the_current_tab(self):
        response = self.client.get(self.group_url)
        self.assertEqual(response.context_data["current_tab"], "current")
        page = BeautifulSoup(response.content, "html.parser")
        form = page.select_one(".right-sidebar form#filter-form")
        self.assertEqual(form["action"], self.group_url)
        self.assertEqual(form.select_one('[name="tab"]')["value"], "current")
        self.assertIsNone(form.select_one("#search-org"))
        self.assertEqual(form.select_one("#order option[selected]")["value"], "")

        filtered = self.client.get(
            form["action"], {"tab": "current", "filters": "1", "contest": self.past.key}
        )
        self.assertEqual(filtered.context_data["current_tab"], "current")
        self.assertContains(filtered, "No contests match your filters.")
        past_url = filtered.context_data["contest_status_tab_links"]["past"]
        self.assertEqual(urlsplit(past_url).path, self.group_url)
        self.assertEqual(parse_qs(urlsplit(past_url).query)["contest"], [self.past.key])
        self.assertEqual(
            list(self.client.get(past_url).context_data["contests"]), [self.past]
        )

    def test_group_filter_has_its_own_state_and_pagination(self):
        session = self.client.session
        session["hide_organization_contests"] = True
        session["show_only_rated_contests"] = True
        session.save()
        with patch.object(OrganizationContests, "paginate_by", 1):
            numbered = reverse(
                "organization_contests", args=[self.group.pk, self.group.slug, 2]
            )
            response = self.client.get(numbered, {"tab": "past", "order": "name"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(list(response.context_data["contests"]), [self.past])
            first_page = response.context_data["first_page_href"]
            self.assertEqual(urlsplit(first_page).path, self.group_url)
            self.assertEqual(
                parse_qs(urlsplit(first_page).query),
                {"tab": ["past"], "order": ["name"]},
            )
            self.assertEqual(
                list(self.client.get(first_page).context_data["contests"]), [self.older]
            )

        filtered = self.client.get(
            self.group_url,
            {"tab": "past", "filters": "1", "show_only_rated_contests": "1"},
        )
        self.assertEqual(list(filtered.context_data["contests"]), [self.past])
        filtered = self.client.get(self.group_url, {"tab": "past", "filters": "1"})
        self.assertEqual(
            set(filtered.context_data["contests"]), {self.past, self.older}
        )
        self.assertTrue(self.client.session["hide_organization_contests"])
        self.assertTrue(self.client.session["show_only_rated_contests"])

    def test_school_teacher_can_edit_an_unlocked_school_contest_from_its_card(self):
        school = create_school(
            self.root.user,
            name="Contest school",
            slug="contest-school",
            short_name="School",
            teachers=[self.admin],
        ).organization
        contest = self.make_contest("schoolcontest", hours=-24, group=school)
        self.assertFalse(contest.is_locked)
        edit_url = reverse("contest_edit", args=[contest.key])
        create_url = reverse("organization_contest_add", args=[school.pk, school.slug])

        self.assertEqual(self.client.get(school.get_contests_url()).status_code, 404)
        self.client.force_login(self.admin.user)
        response = self.client.get(school.get_contests_url(), {"tab": "past"})
        self.assertContains(response, f'href="{create_url}"')
        self.assertContains(response, f'href="{edit_url}"')
        page = BeautifulSoup(response.content, "html.parser")
        actions = page.select(".contest-list-filter .form-submit-group > .action-btn")
        self.assertEqual([action.name for action in actions], ["button", "a"])
        self.assertEqual(actions[0]["id"], "go")
        self.assertIn("outlined", actions[1]["class"])
        create_page = BeautifulSoup(self.client.get(create_url).content, "html.parser")
        self.assertEqual(
            create_page.select_one(".left-sidebar .active")["href"],
            school.get_contests_url(),
        )
        self.assertEqual(self.client.get(edit_url).status_code, 200)

        contest.is_locked = True
        contest.save(update_fields=["is_locked"])
        response = self.client.get(school.get_contests_url(), {"tab": "past"})
        self.assertNotContains(response, f'href="{edit_url}"')
