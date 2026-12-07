import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from reversion.models import Version

from judge.models import (
    BestSubmission,
    Block,
    Contest,
    ContestParticipation,
    ContestProblem,
    ContestSubmission,
    Language,
    Notification,
    Organization,
    OrganizationApiKey,
    Problem,
    ProblemGroup,
    Profile,
    Submission,
)
from judge.services.official_school import create_school
from judge.views.api import org_api

RETURN_URL = "https://app.example.test/link/done"
STATE = "state-1234567890"


class OrgApiFixtures:
    def setUp(self):
        cache.clear()
        self.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python3",
                "template": "",
            },
        )
        self.group, _ = ProblemGroup.objects.get_or_create(
            name="org-api", defaults={"full_name": "Org API"}
        )
        self.root = self.user("apiroot", superuser=True)
        self.teacher = self.user("apiteacher")
        self.alice = self.user("apialice")
        self.bob = self.user("apibob")
        self.carol = self.user("apicarol")
        self.org = self.organization("apiorg", "Api Org")
        self.org.admins.add(self.teacher.profile)
        self.org.members.add(self.teacher.profile, self.alice.profile)
        self.other_org = self.organization("apiother", "Api Other")
        self.key_obj, self.full_key = self.make_key(
            name="Test key",
            can_manage_members=True,
            can_read_results=True,
            can_link_accounts=True,
            link_return_url=RETURN_URL,
        )

    def user(self, username, superuser=False):
        user = User.objects.create_user(
            username,
            password="not-a-real-password",
            is_superuser=superuser,
            is_staff=superuser,
        )
        Profile.objects.get_or_create(user=user, defaults={"language": self.language})
        return user

    def organization(self, slug, name, **extra):
        return Organization.objects.create(
            name=name,
            slug=slug,
            short_name=slug[:20],
            about="",
            registrant=self.root.profile,
            **extra,
        )

    def make_key(self, orgs=None, **fields):
        key = OrganizationApiKey(**{"name": "Key", **fields})
        full = key.issue()
        key.created_by = self.root.profile
        key.save()
        key.organizations.set(orgs if orgs is not None else [self.org])
        return key, full

    def auth(self, full_key=None):
        return {"HTTP_AUTHORIZATION": f"Bearer {full_key or self.full_key}"}

    def post(self, url, data, full_key=None):
        return self.client.post(
            url,
            json.dumps(data),
            content_type="application/json",
            **self.auth(full_key),
        )

    def members_url(self, org=None):
        return reverse("org_api_members", args=[(org or self.org).pk])

    def results_url(self, org=None):
        return reverse("org_api_results", args=[(org or self.org).pk])

    def problem(self, code, public=True, org=None, org_private=False):
        problem = Problem.objects.create(
            code=code,
            name=code,
            group=self.group,
            time_limit=1.0,
            memory_limit=65536,
            points=100,
            is_public=public,
            is_organization_private=org_private,
        )
        if org is not None:
            problem.organizations.add(org)
        return problem

    def best(self, user, problem, points=100, total=100, judged=None, contest=None):
        submission = Submission.objects.create(
            user=user.profile,
            problem=problem,
            language=self.language,
            contest_object=contest,
            status="D",
            result="AC" if points >= total else "WA",
            points=points,
            case_points=points,
            case_total=total,
            time=0.1,
            memory=1024,
            judged_date=judged or timezone.now(),
        )
        BestSubmission.objects.update_or_create(
            user=user.profile,
            problem=problem,
            defaults={
                "submission": submission,
                "points": points,
                "case_total": total,
            },
        )
        return submission


class KeyModelTests(OrgApiFixtures, TestCase):
    def test_only_a_hash_is_stored(self):
        self.assertTrue(self.full_key.startswith(f"lqdoj_{self.key_obj.prefix}_"))
        secret = self.full_key.split("_", 2)[2]
        self.assertNotIn(secret, self.key_obj.secret_hash)
        self.assertEqual(self.key_obj.secret_hash, OrganizationApiKey.digest(secret))
        self.assertEqual(len(self.key_obj.prefix), 8)


class AuthorizationTests(OrgApiFixtures, TestCase):
    def test_missing_wrong_and_disabled_keys_are_401(self):
        url = self.members_url()
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(
            self.client.get(url, HTTP_AUTHORIZATION="Bearer nonsense").status_code, 401
        )
        wrong = f"lqdoj_{self.key_obj.prefix}_wrong-secret"
        self.assertEqual(self.client.get(url, **self.auth(wrong)).status_code, 401)
        self.key_obj.is_active = False
        self.key_obj.save()
        self.assertEqual(self.client.get(url, **self.auth()).status_code, 401)

    def test_organization_outside_the_key_is_404(self):
        response = self.client.get(self.members_url(self.other_org), **self.auth())
        self.assertEqual(response.status_code, 404)
        missing = reverse("org_api_members", args=[999999])
        self.assertEqual(self.client.get(missing, **self.auth()).status_code, 404)

    def test_missing_permission_is_403(self):
        _, only_results = self.make_key(can_read_results=True)
        self.assertEqual(
            self.client.get(self.members_url(), **self.auth(only_results)).status_code,
            403,
        )
        _, only_members = self.make_key(can_manage_members=True)
        response = self.post(self.results_url(), {"users": ["apialice"]}, only_members)
        self.assertEqual(response.status_code, 403)

    def test_official_school_is_400(self):
        school = create_school(
            self.root,
            name="Api School",
            short_name="apischool",
            slug="apischool",
            teachers=[self.teacher.profile],
        ).organization
        key, full = self.make_key(orgs=[school], can_manage_members=True)
        response = self.client.get(self.members_url(school), **self.auth(full))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "school_not_supported")

    def test_rate_limit_returns_429_on_request_121(self):
        url = self.members_url()
        for _ in range(org_api.RATE_PER_MINUTE):
            self.assertEqual(self.client.get(url, **self.auth()).status_code, 200)
        self.assertEqual(self.client.get(url, **self.auth()).status_code, 429)

    def test_rate_limit_is_per_key(self):
        other_key, other_full = self.make_key(can_manage_members=True)
        with patch.object(org_api, "RATE_PER_MINUTE", 2):
            for _ in range(2):
                self.client.get(self.members_url(), **self.auth())
            self.assertEqual(
                self.client.get(self.members_url(), **self.auth()).status_code, 429
            )
            self.assertEqual(
                self.client.get(
                    self.members_url(), **self.auth(other_full)
                ).status_code,
                200,
            )

    def test_last_used_is_recorded(self):
        self.assertIsNone(self.key_obj.last_used_at)
        self.client.get(self.members_url(), **self.auth())
        self.key_obj.refresh_from_db()
        self.assertIsNotNone(self.key_obj.last_used_at)


class MemberTests(OrgApiFixtures, TestCase):
    def test_list_members(self):
        body = self.client.get(self.members_url(), **self.auth()).json()
        self.assertEqual(sorted(body["members"]), ["apialice", "apiteacher"])
        self.assertEqual(body["total"], 2)

    def test_add_sorts_names_into_buckets(self):
        Block.objects.create(
            blocker_type=ContentType.objects.get_for_model(Profile),
            blocker_id=self.carol.profile.pk,
            blocked_type=ContentType.objects.get_for_model(Organization),
            blocked_id=self.org.pk,
        )
        response = self.post(
            self.members_url(),
            {"add": ["apibob", "apialice", "apicarol", "nobody-here"]},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["added"], ["apibob"])
        self.assertEqual(body["existing"], ["apialice"])
        self.assertEqual(body["blocked"], ["apicarol"])
        self.assertEqual(body["unknown"], ["nobody-here"])
        self.assertEqual(body["full"], [])
        self.assertTrue(self.org.members.filter(pk=self.bob.profile.pk).exists())
        self.assertFalse(self.org.members.filter(pk=self.carol.profile.pk).exists())

    def test_add_respects_member_limit(self):
        self.org.slots = 3
        self.org.save()
        body = self.post(self.members_url(), {"add": ["apibob", "apicarol"]}).json()
        self.assertEqual(body["added"], ["apibob"])
        self.assertEqual(body["full"], ["apicarol"])
        self.assertEqual(self.org.members.count(), 3)

    def test_added_user_is_notified_and_a_revision_is_recorded(self):
        before = Notification.objects.count()
        versions = Version.objects.count()
        self.post(self.members_url(), {"add": ["apibob"]})
        self.assertEqual(Notification.objects.count(), before + 1)
        self.assertEqual(Version.objects.count(), versions + 1)
        version = Version.objects.order_by("-pk").first()
        self.assertIn("Test key", version.revision.comment)
        self.assertEqual(version.revision.user, self.root)

    def test_nothing_added_means_no_notification(self):
        before = Notification.objects.count()
        self.post(self.members_url(), {"add": ["apialice", "ghost"]})
        self.assertEqual(Notification.objects.count(), before)

    def test_remove_member_admin_and_stranger(self):
        response = self.post(
            self.members_url(),
            {"remove": ["apialice", "apiteacher", "apibob", "ghost"]},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["removed"], ["apialice"])
        self.assertEqual(body["admin"], ["apiteacher"])
        self.assertEqual(sorted(body["not_member"]), ["apibob", "ghost"])
        self.assertFalse(self.org.members.filter(pk=self.alice.profile.pk).exists())
        self.assertTrue(self.org.members.filter(pk=self.teacher.profile.pk).exists())

    def test_add_and_remove_in_one_call(self):
        body = self.post(
            self.members_url(), {"add": ["apibob"], "remove": ["apialice"]}
        ).json()
        self.assertEqual(body["added"], ["apibob"])
        self.assertEqual(body["removed"], ["apialice"])

    def test_same_name_in_both_lists_is_400(self):
        response = self.post(
            self.members_url(), {"add": ["apibob"], "remove": ["APIBOB"]}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.org.members.filter(pk=self.bob.profile.pk).exists())

    def test_bad_bodies_are_400(self):
        url = self.members_url()
        for body in (
            {"add": "apibob"},
            {"add": [1]},
            {"add": [""]},
            {"add": ["x"] * 101},
            {"remove": ["x"] * 101},
        ):
            self.assertEqual(self.post(url, body).status_code, 400, body)
        response = self.client.post(
            url, "not json", content_type="application/json", **self.auth()
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            url, "[1]", content_type="application/json", **self.auth()
        )
        self.assertEqual(response.status_code, 400)

    def test_other_organization_is_untouched(self):
        self.post(self.members_url(), {"add": ["apibob"]})
        self.assertFalse(self.other_org.members.exists())


class ResultTests(OrgApiFixtures, TestCase):
    def test_non_member_is_listed_and_has_no_data(self):
        public = self.problem("apipub")
        self.best(self.bob, public)
        body = self.post(self.results_url(), {"users": ["apibob", "apialice"]}).json()
        self.assertEqual(body["not_members"], ["apibob"])
        self.assertNotIn("apibob", body["results"])

    def test_scores_for_org_and_public_problems_only(self):
        public = self.problem("apipub")
        mine = self.problem("apimine", public=True, org=self.org, org_private=True)
        theirs = self.problem(
            "apitheirs", public=True, org=self.other_org, org_private=True
        )
        hidden = self.problem("apiprivate", public=False)
        self.best(self.alice, public, 100, 100)
        self.best(self.alice, mine, 40, 100)
        self.best(self.alice, theirs, 100, 100)
        self.best(self.alice, hidden, 100, 100)
        body = self.post(self.results_url(), {"users": ["apialice"]}).json()
        rows = {r["problem"]: r for r in body["results"]["apialice"]}
        self.assertEqual(set(rows), {"apipub", "apimine"})
        self.assertTrue(rows["apipub"]["solved"])
        self.assertFalse(rows["apimine"]["solved"])
        self.assertEqual(rows["apimine"]["points"], 40)
        self.assertEqual(rows["apimine"]["total"], 100)
        self.assertIsInstance(rows["apipub"]["at"], int)
        self.assertIn("now", body)
        self.assertFalse(body["truncated"])

    def test_problem_filter(self):
        one = self.problem("apione")
        two = self.problem("apitwo")
        self.best(self.alice, one)
        self.best(self.alice, two)
        body = self.post(
            self.results_url(), {"users": ["apialice"], "problems": ["apitwo"]}
        ).json()
        self.assertEqual(
            [r["problem"] for r in body["results"]["apialice"]], ["apitwo"]
        )

    def test_zero_total_is_never_solved(self):
        zero = self.problem("apizero")
        self.best(self.alice, zero, points=0, total=0)
        body = self.post(self.results_url(), {"users": ["apialice"]}).json()
        self.assertFalse(body["results"]["apialice"][0]["solved"])

    def test_since_keeps_only_later_judgements(self):
        old = self.problem("apiold")
        new = self.problem("apinew")
        now = timezone.now()
        self.best(self.alice, old, judged=now - timedelta(days=2))
        self.best(self.alice, new, judged=now)
        since = int((now - timedelta(days=1)).timestamp())
        body = self.post(
            self.results_url(), {"users": ["apialice"], "since": since}
        ).json()
        self.assertEqual(
            [r["problem"] for r in body["results"]["apialice"]], ["apinew"]
        )

    def test_result_hidden_in_a_contest_is_not_returned(self):
        now = timezone.now()
        contest = Contest.objects.create(
            key="apihidden",
            name="Hidden",
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=1),
            is_visible=True,
        )
        secret = self.problem("apisecret")
        shown = self.problem("apishown")
        participation = ContestParticipation.objects.create(
            contest=contest, user=self.alice.profile, virtual=ContestParticipation.LIVE
        )
        for problem, hide, order in ((secret, True, 0), (shown, False, 1)):
            cp = ContestProblem.objects.create(
                contest=contest,
                problem=problem,
                points=100,
                order=order,
                is_result_hidden=hide,
            )
            submission = self.best(self.alice, problem, contest=contest)
            ContestSubmission.objects.create(
                submission=submission,
                problem=cp,
                participation=participation,
                points=100,
            )
        body = self.post(self.results_url(), {"users": ["apialice"]}).json()
        self.assertEqual(
            [r["problem"] for r in body["results"]["apialice"]], ["apishown"]
        )

    def test_bad_bodies_are_400(self):
        url = self.results_url()
        for body in (
            {},
            {"users": []},
            {"users": ["x"] * 101},
            {"users": ["apialice"], "problems": ["p"] * 1001},
            {"users": ["apialice"], "since": "yesterday"},
            {"users": ["apialice"], "since": True},
            {"users": ["apialice"], "since": 10**15},
        ):
            self.assertEqual(self.post(url, body).status_code, 400, body)

    def test_get_is_not_allowed(self):
        self.assertEqual(
            self.client.get(self.results_url(), **self.auth()).status_code, 405
        )


class RankingTests(OrgApiFixtures, TestCase):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.contest = self.make_contest("apirank", now - timedelta(hours=1))
        self.first = self.problem("apirank1")
        self.second = self.problem("apirank2")
        self.cp1 = ContestProblem.objects.create(
            contest=self.contest, problem=self.first, points=100, order=0
        )
        self.cp2 = ContestProblem.objects.create(
            contest=self.contest, problem=self.second, points=50, order=1
        )
        self.join(self.alice, 150, {str(self.cp1.id): {"points": 100, "time": 60}})
        self.join(self.bob, 100, {str(self.cp1.id): {"points": 100, "time": 90}})
        self.join(self.carol, 150, {}, virtual=ContestParticipation.SPECTATE, cumtime=1)

    def make_contest(self, key, start, **extra):
        contest = Contest.objects.create(
            key=key,
            name=key,
            start_time=start,
            end_time=start + timedelta(hours=2),
            is_visible=True,
            is_organization_private=True,
            **extra,
        )
        contest.organizations.add(self.org)
        return contest

    def join(self, user, score, data, virtual=ContestParticipation.LIVE, cumtime=0):
        return ContestParticipation.objects.create(
            contest=self.contest,
            user=user.profile,
            virtual=virtual,
            score=score,
            cumtime=cumtime,
            format_data=data,
        )

    def url(self, contest="apirank", org=None):
        return reverse("org_api_contest_ranking", args=[(org or self.org).pk, contest])

    def test_ranking_lists_live_participants_in_order(self):
        body = self.client.get(self.url(), **self.auth()).json()
        self.assertEqual(body["contest"]["key"], "apirank")
        self.assertFalse(body["scoreboard_hidden"])
        self.assertFalse(body["truncated"])
        self.assertEqual(
            body["problems"],
            [
                {"problem": "apirank1", "points": 100, "partial": True},
                {"problem": "apirank2", "points": 50, "partial": True},
            ],
        )
        self.assertEqual([r["user"] for r in body["rankings"]], ["apialice", "apibob"])
        self.assertEqual(body["rankings"][0]["points"], 150)
        self.assertEqual(
            body["rankings"][0]["solutions"], [{"points": 100, "time": 60}, None]
        )

    def test_contest_outside_the_organization_is_404(self):
        now = timezone.now()
        other = Contest.objects.create(
            key="apielsewhere",
            name="Elsewhere",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=1),
            is_visible=True,
        )
        other.organizations.add(self.other_org)
        for url in (self.url("apielsewhere"), self.url("apimissing")):
            response = self.client.get(url, **self.auth())
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["error"], "no_such_contest")
        response = self.client.get(
            self.url("apielsewhere", self.other_org), **self.auth()
        )
        self.assertEqual(response.json()["error"], "no_such_organization")

    def test_needs_the_results_permission(self):
        _, only_members = self.make_key(can_manage_members=True)
        response = self.client.get(self.url(), **self.auth(only_members))
        self.assertEqual(response.status_code, 403)

    def test_scoreboard_hidden_during_the_contest_is_not_returned(self):
        Contest.objects.filter(pk=self.contest.pk).update(
            scoreboard_visibility=Contest.SCOREBOARD_AFTER_CONTEST
        )
        body = self.client.get(self.url(), **self.auth()).json()
        self.assertTrue(body["scoreboard_hidden"])
        self.assertEqual(body["rankings"], [])
        self.assertEqual(len(body["problems"]), 2)

        Contest.objects.filter(pk=self.contest.pk).update(
            end_time=timezone.now() - timedelta(minutes=1)
        )
        body = self.client.get(self.url(), **self.auth()).json()
        self.assertFalse(body["scoreboard_hidden"])
        self.assertEqual(len(body["rankings"]), 2)

    def test_hidden_result_cells_are_masked(self):
        ContestProblem.objects.filter(pk=self.cp1.pk).update(is_result_hidden=True)
        body = self.client.get(self.url(), **self.auth()).json()
        self.assertEqual(body["rankings"][0]["solutions"], [None, None])

    def test_hidden_public_identity_is_not_named(self):
        def identities(args_list):
            return [
                {
                    "is_active": True,
                    "public_identity_hidden": pid == self.bob.profile.id,
                }
                for (pid,) in args_list
            ]

        with patch.object(org_api.get_profile_public_identity, "batch", identities):
            body = self.client.get(self.url(), **self.auth()).json()
        self.assertEqual([r["user"] for r in body["rankings"]], ["apialice", None])

    def test_only_get_is_allowed(self):
        response = self.post(self.url(), {})
        self.assertEqual(response.status_code, 405)


class LinkTests(OrgApiFixtures, TestCase):
    def start_url(self, state=STATE, key=None):
        base = reverse("org_api_link")
        return f"{base}?key={key or self.key_obj.prefix}&state={state}"

    def approve(self, user=None):
        self.client.force_login(user or self.alice)
        response = self.client.post(self.start_url())
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response["Location"]).query)
        return response, query["code"][0]

    def exchange(self, code, full_key=None):
        return self.post(reverse("org_api_link_exchange"), {"code": code}, full_key)

    def test_anonymous_is_sent_to_login(self):
        response = self.client.get(self.start_url())
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_consent_page_names_the_key_and_user(self):
        self.client.force_login(self.alice)
        response = self.client.get(self.start_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test key")
        self.assertContains(response, "apialice")

    def test_invalid_requests_are_400(self):
        self.client.force_login(self.alice)
        self.assertEqual(
            self.client.get(self.start_url(state="short")).status_code, 400
        )
        self.assertEqual(
            self.client.get(self.start_url(state="x" * 129)).status_code, 400
        )
        self.assertEqual(self.client.get(self.start_url(key="nokey")).status_code, 400)
        no_return, _ = self.make_key(can_link_accounts=True)
        self.assertEqual(
            self.client.get(self.start_url(key=no_return.prefix)).status_code, 400
        )
        no_link, _ = self.make_key(link_return_url=RETURN_URL)
        self.assertEqual(
            self.client.get(self.start_url(key=no_link.prefix)).status_code, 400
        )

    def test_redirect_goes_only_to_the_stored_address(self):
        response = self.client.get(self.start_url() + "&return=https://evil.test/")
        self.client.force_login(self.alice)
        response = self.client.post(self.start_url() + "&return=https://evil.test/")
        self.assertTrue(response["Location"].startswith(RETURN_URL + "?"))
        query = parse_qs(urlparse(response["Location"]).query)
        self.assertEqual(query["state"], [STATE])

    def test_code_gives_the_username_once(self):
        _, code = self.approve()
        first = self.exchange(code)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["username"], "apialice")
        self.assertEqual(first.json()["id"], self.alice.profile.pk)
        self.assertEqual(self.exchange(code).status_code, 400)

    def test_another_key_cannot_use_the_code(self):
        _, code = self.approve()
        _, other_full = self.make_key(can_link_accounts=True)
        self.assertEqual(self.exchange(code, other_full).status_code, 400)
        self.assertEqual(self.exchange(code).status_code, 200)

    def test_key_without_link_permission_is_refused(self):
        _, code = self.approve()
        _, no_link = self.make_key(can_manage_members=True)
        self.assertEqual(self.exchange(code, no_link).status_code, 401)

    def test_code_expires_after_five_minutes(self):
        _, code = self.approve()
        cache.delete(f"orglink:{code}")
        self.assertEqual(self.exchange(code).status_code, 400)

    def test_link_ttl_is_five_minutes(self):
        self.assertEqual(org_api.LINK_TTL, 300)
        self.client.force_login(self.alice)
        with patch.object(org_api.cache, "set") as cache_set:
            self.client.post(self.start_url())
        calls = [
            c for c in cache_set.call_args_list if str(c.args[0]).startswith("orglink:")
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[2], 300)

    def test_bad_exchange_bodies(self):
        url = reverse("org_api_link_exchange")
        for body in ({}, {"code": 5}, {"code": "unknown"}):
            self.assertEqual(self.post(url, body).status_code, 400)
        self.assertEqual(self.client.post(url).status_code, 401)


class AdminTests(OrgApiFixtures, TestCase):
    def test_only_superusers_see_the_admin(self):
        staff = self.user("apistaff")
        staff.is_staff = True
        staff.save()
        self.client.force_login(staff)
        response = self.client.get("/admin/judge/organizationapikey/")
        self.assertIn(response.status_code, (302, 403))
        self.client.force_login(self.root)
        self.assertEqual(
            self.client.get("/admin/judge/organizationapikey/").status_code, 200
        )

    def test_creating_a_key_shows_the_secret_once(self):
        self.client.force_login(self.root)
        response = self.client.post(
            "/admin/judge/organizationapikey/add/",
            {
                "name": "Made in admin",
                "organizations": [self.org.pk],
                "can_manage_members": "on",
                "is_active": "on",
                "link_return_url": "",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        key = OrganizationApiKey.objects.get(name="Made in admin")
        self.assertEqual(key.created_by, self.root.profile)
        content = response.content.decode()
        self.assertIn(f"lqdoj_{key.prefix}_", content)
        listing = self.client.get(f"/admin/judge/organizationapikey/{key.pk}/change/")
        self.assertNotIn(f"lqdoj_{key.prefix}_", listing.content.decode())
