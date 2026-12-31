"""Resolve current permissions once per source type, without staff overrides."""

from collections import defaultdict

from django.db.models import Q
from django.utils import timezone

from judge.models import (
    BlogPost,
    Contest,
    ContestProblem,
    Course,
    CourseLessonQuiz,
    CourseLessonProgress,
    CourseLessonPrerequisite,
    CourseRole,
    Problem,
    ProblemType,
    Quiz,
    Solution,
)
from judge.models.course import RoleInCourse

from .context import COURSE_ANNOUNCEMENTS, visible_profiles


class Sources:
    def __init__(self, profile, facts, community):
        refs = defaultdict(set)

        def collect(node):
            for kind, ids in node.get("requires", {}).items():
                refs[kind].update(ids)
            for value in node.values():
                if isinstance(value, dict):
                    collect(value)

        collect(facts)
        rating = facts.get("rating", {})
        for row in rating.get("results", []):
            refs["contest"].add(row["contest_id"])
        if "baseline" in rating:
            refs["contest"].add(rating["baseline"]["contest_id"])
        for topic in ("featured", "goodbye"):
            if topic in community:
                refs["contest"].add(community[topic]["contest_id"])

        peaks = dict(community.get("gm_tributes", []))
        # Resolve public identities together without a staff or owner override.
        ids = set(peaks)
        if profile and facts:
            ids.add(profile.pk)
        names = dict(
            visible_profiles(ids)
            .order_by("user__username")
            .values_list("pk", "user__username")
        )
        self.card_username = names.get(profile.pk) if profile and facts else None
        self.grandmasters = [
            (name, peaks[pk]) for pk, name in names.items() if pk in peaks
        ]
        now = timezone.now()
        posts = BlogPost.objects.filter(
            visible=True, is_rejected=False, publish_on__lte=now
        )
        launches = [
            (at, *COURSE_ANNOUNCEMENTS[pk])
            for at, pk in posts.filter(
                pk__in=community.get("announcements", []),
                is_organization_private=False,
                organizations=None,
            )
            .order_by("publish_on", "pk")
            .values_list("publish_on", "pk")
        ]
        slugs = dict(
            Course.objects.filter(
                pk__in=[cid for _, cid, _ in launches],
                is_public=True,
                organizations=None,
            ).values_list("pk", "slug")
        )
        self.announcements = [
            (at, label, slugs.get(cid)) for at, cid, label in launches
        ]
        events = Contest.objects.filter(
            pk__in=refs["contest"], is_visible=True, end_time__lte=now
        ).exclude(
            pk__in=ContestProblem.objects.filter(is_result_hidden=True).values(
                "contest_id"
            )
        )
        public = events.filter(
            is_private=False,
            is_in_course=False,
            course=None,
            is_organization_private=False,
            organizations=None,
            access_code="",
        )
        self.public_events = {
            pk: (name, key) for pk, name, key in public.values_list("pk", "name", "key")
        }
        self.authorized = defaultdict(set)
        if not profile or not facts:
            return

        orgs = profile.get_content_organizations().order_by().values("pk")
        scope = Q(is_organization_private=False) | Q(organizations__in=orgs)
        if refs["organization"]:
            self.authorized["organization"] = set(orgs.values_list("pk", flat=True))
        roles = CourseRole.objects.filter(user=profile)
        courses = roles.values("course_id")
        if refs["course"]:
            self.authorized["course"] = set(roles.values_list("course_id", flat=True))
        allowed = events.filter(
            Q(course__course_id__in=courses)
            | (
                Q(is_in_course=False, course=None)
                & scope
                & (Q(is_private=False) | Q(private_contestants=profile))
            )
        ).exclude(banned_users=profile)
        self.authorized["contest"] = set(allowed.values_list("pk", flat=True))
        # DQ bans block access to contest material. The public attendance
        # count and published ratings remain valid for these entrants.
        self.attendance = self.authorized["contest"].union(
            public.filter(
                users__user=profile, users__is_disqualified=True, users__virtual=0
            ).values_list("pk", flat=True)
        )
        self.tags_hidden = set(
            allowed.filter(hide_problem_tags=True).values_list("pk", flat=True)
        )

        problems = Problem.objects.filter(is_public=True).filter(scope)
        self.problems = {
            pk: (name, code)
            for pk, name, code in problems.filter(pk__in=refs["problem"]).values_list(
                "pk", "name", "code"
            )
        }
        self.authorized["problem"] = self.problems.keys()
        self.public_problems = set(
            Problem.get_public_problems()
            .filter(pk__in=refs["problem"])
            .values_list("pk", flat=True)
        )
        tags = facts.get("problems", {}).get("top_tags", [])
        self.tags = dict(
            ProblemType.objects.filter(pk__in=[i for i, n in tags]).values_list(
                "pk", "full_name"
            )
        )
        self.authorized["posts"] = set(
            posts.filter(scope, pk__in=refs["posts"], authors=profile).values_list(
                "pk", flat=True
            )
        )
        self.authorized["editorials"] = set(
            Solution.objects.filter(
                pk__in=refs["editorials"],
                authors=profile,
                is_public=True,
                publish_on__lte=now,
                problem__in=problems,
            ).values_list("pk", flat=True)
        )
        quiz_rows = (
            Quiz.objects.filter(pk__in=refs["quiz"])
            .filter(Q(is_public=True) | Q(authors=profile))
            .values_list("pk", "title", "code", "is_public")
        )
        self.quizzes = {pk: (title, code) for pk, title, code, _ in quiz_rows}
        self.public_quizzes = {pk for pk, _, _, public in quiz_rows if public}
        self.authorized["quiz"] = set(self.quizzes)
        self.creator_ids = {}
        contributions = facts.get("contributions", {})
        for group, kind, model in (
            ("problems", "problem", Problem),
            ("contests", "contest", Contest),
            ("quizzes", "quiz", Quiz),
        ):
            ids = contributions.get(group, {}).get("requires", {}).get(kind, [])
            self.creator_ids[kind] = set(
                model.objects.filter(authors=profile, pk__in=ids).values_list(
                    "pk", flat=True
                )
            )
        self.lesson_quizzes = {}
        if refs["lesson_quiz"]:
            lessons = CourseLessonQuiz.objects.filter(
                pk__in=refs["lesson_quiz"],
                is_visible=True,
                is_result_hidden=False,
                lesson__is_visible=True,
                lesson__course_id__in=roles.filter(role=RoleInCourse.STUDENT).values(
                    "course_id"
                ),
            )
            progress = dict(
                CourseLessonProgress.objects.filter(
                    user=profile, lesson_id__in=lessons.values("lesson_id")
                ).values_list("lesson_id", "is_unlocked")
            )
            gated = set(
                CourseLessonPrerequisite.objects.filter(
                    course_id__in=courses
                ).values_list("course_id", "target_order")
            )
            stale = set(
                roles.filter(needs_progress_recalculation=True).values_list(
                    "course_id", flat=True
                )
            )
            for pk, q, lid, k, order in lessons.values_list(
                "pk", "quiz_id", "lesson_id", "lesson__course_id", "lesson__order"
            ):
                if progress.get(lid, True) and (
                    (k, order) not in gated or (k not in stale and progress.get(lid))
                ):
                    self.lesson_quizzes[pk] = q
            self.authorized["lesson_quiz"] = self.lesson_quizzes.keys()
        self.event_quizzes = defaultdict(set)
        if refs["quiz"]:
            for event, q in ContestProblem.objects.filter(
                contest_id__in=self.authorized["contest"],
                quiz_id__in=refs["quiz"],
                is_result_hidden=False,
            ).values_list("contest_id", "quiz_id"):
                self.event_quizzes[event].add(q)

    def credits(self, data, kind):
        return (
            self.allows(data, kind)
            and set(data["requires"][kind]) <= self.creator_ids[kind]
        )

    def allows(self, data, required):
        refs = data.get("requires", {})
        if not refs.get(required):
            return False
        for kind, ids in refs.items():
            allowed = self.authorized[kind]
            if kind == "quiz":
                allowed = allowed.union(
                    self.lesson_quizzes.get(i) for i in refs.get("lesson_quiz", ())
                )
                for event in refs.get("contest", ()):
                    allowed.update(self.event_quizzes[event])
            if not set(ids) <= allowed:
                return False
        return True
