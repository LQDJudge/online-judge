"""Shared batch projections for a single annual capture. No application caches."""

from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from django.utils.translation import gettext_lazy as _

from judge.models import (
    Contest,
    ContestProblem,
    CourseContest,
    CourseRole,
    Organization,
    Problem,
    Profile,
)
from judge.models.course import RoleInCourse

from .cards import capture_card
from .characters import choose, rating_signals

ICT = ZoneInfo("Asia/Ho_Chi_Minh")
MILESTONE_SUBMISSION_ID = 10_000_000
# Official launch post ID -> course ID and short slide label.
COURSE_ANNOUNCEMENTS = {
    5033: (122, _("Bronze")),
    5100: (125, _("Iron")),
    5441: (143, _("Silver")),
    6019: (252, "CSES"),
    6515: (288, _("Gold")),
}


def visible_profiles(profile_ids):
    return Profile.objects.filter(
        pk__in=profile_ids, user__is_active=True, is_unlisted=False
    ).exclude(user__username_moderation_cases__public_identity_hidden=True)


def index(rows):
    pairs = defaultdict(set)
    for key, value in rows:
        if value is not None:
            pairs[key].add(value)
    return pairs


def staff(model):
    return {
        (pk, user)
        for role in ("authors", "curators", "testers")
        for pk, user in model.objects.order_by().values_list("id", role)
        if user is not None
    }


class Student:
    def __init__(self):
        self.facts = {"share": {}}
        self.metrics = Counter()
        self.areas = set()
        self.first = None
        self.groups = set()
        self.group_types = set()

    def record(self, kind, at, problem_id=None):
        if self.first is None or (at, kind) < self.first:
            self.first = at, kind
            self.first_problem = problem_id

    def credit(self, kind, at, groups=()):
        self.record("quiz_created" if kind == "quiz" else kind, at)
        self.areas.add("publication")
        if groups:
            self.groups.update(groups)
            self.group_types.add(kind)
        return self.facts.setdefault("contributions", {})

    def finish(self, joined, year):
        self.facts["joined"] = joined.date().isoformat()
        at, kind = self.first
        self.facts["first_action"] = {
            "kind": kind,
            "at": at.astimezone(ICT).isoformat(),
        }
        if self.first_problem:
            self.facts["first_action"]["problem_id"] = self.first_problem
        if self.groups:
            self.facts["contributions"]["groups"] = {
                "count": len(self.groups),
                "types": sorted(self.group_types),
                "requires": {"organization": sorted(self.groups)},
            }
        self.metrics["areas"] = len(self.areas)
        rating_signals(self.facts.get("rating", {}), self.metrics)
        key, metric, value = choose(self.metrics, joined.year == year)
        capture_card(key, self.facts, self.metrics)
        # Derived achievements can involve several restricted sources. Use
        # generic passive copy unless the proof comes from safe owner totals.
        if metric in {"regular_days", "mornings", "nights"}:
            self.facts["evidence"] = {"metric": metric, "value": value}
        return key


class Capture:
    def __init__(self, year, cutoff):
        self.start = datetime(year, 1, 1, tzinfo=ICT)
        self.end = cutoff
        self.students = defaultdict(Student)
        self.community = {}
        self.joined = dict(
            Profile.objects.filter(user__is_active=True, user__date_joined__lt=cutoff)
            .order_by()
            .values_list("id", "user__date_joined")
        )
        self.orgs = index(
            Profile.organizations.through.objects.values_list(
                "profile_id", "organization_id"
            )
        )
        for admin, org in (
            Organization.objects.filter(official_school__isnull=False)
            .order_by()
            .values_list("admins", "id")
        ):
            if admin:
                self.orgs[admin].add(org)
        self.roles = {
            (u, k): r
            for u, k, r in CourseRole.objects.values_list(
                "user_id", "course_id", "role"
            )
        }
        self.course_people = defaultdict(dict)
        self.courses = defaultdict(set)
        self.course_code = defaultdict(set)
        self.course_quiz = defaultdict(set)
        self.site = dict(
            Problem.get_public_problems().order_by().values_list("id", "points")
        )
        self.group_problems = index(
            Problem.objects.filter(is_public=True, is_organization_private=True)
            .order_by()
            .values_list("id", "organizations")
        )
        self.events = Contest.objects.filter(
            is_visible=True, end_time__gte=self.start, end_time__lt=cutoff
        )
        self.course_of = dict(
            CourseContest.objects.values_list("contest_id", "course_id")
        )
        self.hidden = set(
            ContestProblem.objects.filter(is_result_hidden=True).values_list(
                "contest_id", flat=True
            )
        )
        self.public = (
            set(
                self.events.filter(
                    is_private=False,
                    is_organization_private=False,
                    organizations=None,
                    course=None,
                    is_in_course=False,
                    access_code="",
                ).values_list("pk", flat=True)
            )
            - self.hidden
        )
        self.live = defaultdict(set)
        self.virtual = defaultdict(set)
        self.audience = defaultdict(set)
        self.event_volume = Counter()
        self.contest_staff = staff(Contest)

    def joined_by(self, profile_id, at):
        # A credit can be added to an older publication after registration.
        joined = self.joined.get(profile_id)
        return joined is not None and joined <= at

    def course(self, u, k, when):
        if self.roles.get((u, k)) == RoleInCourse.STUDENT:
            self.courses[u].add(k)
            self.course_people[k][u] = max(when, self.course_people[k].get(u, when))

    def sees_problem(self, u, p):
        return p in self.site or bool(
            self.group_problems.get(p, set()) & self.orgs.get(u, set())
        )
