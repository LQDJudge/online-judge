from collections import defaultdict
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Trim
from reversion.models import Version

from judge.models import (
    ContestProblem,
    CourseLesson,
    CourseLessonPrerequisite,
    CourseLessonProgress,
    CourseLessonQuiz,
    CourseRole,
    Profile,
    Quiz,
    QuizAnswer,
    QuizAttempt,
)
from judge.models.course import RoleInCourse

from .context import ICT, staff


def collect_learning(ctx, competition):
    public = set(Quiz.objects.filter(is_public=True).values_list("id", flat=True))
    lessons = {
        i: (q, l, k, o)
        for i, q, l, k, o in CourseLessonQuiz.objects.filter(
            is_visible=True, is_result_hidden=False, lesson__is_visible=True
        ).values_list(
            "pk", "quiz_id", "lesson_id", "lesson__course_id", "lesson__order"
        )
    }
    prerequisite = set(
        CourseLessonPrerequisite.objects.values_list("course_id", "target_order")
    )
    progress = {
        (u, l): ok
        for u, l, ok in CourseLessonProgress.objects.values_list(
            "user_id", "lesson_id", "is_unlocked"
        )
    }
    stale = set(
        CourseRole.objects.filter(needs_progress_recalculation=True).values_list(
            "user_id", "course_id"
        )
    )
    event_quizzes = set(
        ContestProblem.objects.filter(
            quiz__isnull=False, is_result_hidden=False
        ).values_list("contest_id", "quiz_id")
    )
    ctx.event_quizzes = event_quizzes
    ctx.lesson_quizzes = defaultdict(set)
    for q, _, k, _ in lessons.values():
        ctx.lesson_quizzes[q].add(k)
    blocked = staff(Quiz)
    # Keep only proof of an answer. Do not retrieve free text or uploaded work.
    responses = (
        QuizAnswer.objects.filter(attempt_id=OuterRef("pk"))
        .annotate(content=Trim("answer"))
        .filter(~Q(content__in=["", "[]", "{}", "null"]) | Q(files__isnull=False))
    )
    earliest = min(
        [ctx.start] + [e.start for e in competition.entries.values() if not e.virtual]
    )
    attempts = (
        QuizAttempt.objects.filter(
            is_submitted=True, start_time__lt=ctx.end, end_time__gte=earliest
        )
        .filter(Exists(responses))
        .order_by()
    )
    retries = defaultdict(list)
    quiz_ids = defaultdict(set)
    lesson_ids = defaultdict(set)
    events = defaultdict(set)
    for (
        u,
        q,
        pid,
        lid,
        start,
        end,
        effective,
        deadline,
        initialized,
        limit,
    ) in attempts.values_list(
        "user_id",
        "quiz_id",
        "contest_participation_id",
        "lesson_quiz_id",
        "start_time",
        "end_time",
        "effective_end_time",
        "deadline_at",
        "deadline_initialized",
        "time_limit_minutes",
    ).iterator():
        if not ctx.joined_by(u, start) or (q, u) in blocked or (pid and lid):
            continue
        if not initialized and limit:
            deadline = start + timedelta(minutes=limit)
        when = effective or (min(end, deadline) if deadline else end)
        if (
            when >= ctx.end
            or not start <= when <= end
            or (deadline and when > deadline)
        ):
            continue
        if pid:
            entry = competition.entries.get(pid)
            if not entry or not entry.visible or (entry.event, q) not in event_quizzes:
                continue
            if not initialized and not effective:
                when = min(when, entry.deadline)
            if start > when or not entry.accepts(u, when):
                continue
            competition.play(entry, when)
            if when < ctx.start:
                continue
            events[u].add(entry.event)
        elif when < ctx.start:
            continue
        elif lid:
            if lid not in lessons:
                continue
            expected, l, k, o = lessons[lid]
            if expected != q or ctx.roles.get((u, k)) != RoleInCourse.STUDENT:
                continue
            if not progress.get((u, l), True) or (
                (k, o) in prerequisite and ((u, k) in stale or (u, l) not in progress)
            ):
                continue
            ctx.course(u, k, when)
            ctx.students[u].areas.add("learning")
            lesson_ids[u].add(lid)
        elif q in public:
            ctx.students[u].areas.add("quiz")
        else:
            continue
        ctx.students[u].record("quiz", when)
        quiz_ids[u].add(q)
        retries[u, q, pid, lid].append(when.astimezone(ICT).date())
    for u in ctx.courses.keys() | quiz_ids.keys():
        s = ctx.students[u]
        data = s.facts["learning"] = {}
        deps = {
            "course": sorted(ctx.courses[u]),
            "lesson_quiz": sorted(lesson_ids[u]),
            "contest": sorted(events[u]),
        }
        if ctx.courses[u]:
            data["courses"] = {"count": len(ctx.courses[u]), "requires": deps}
        if quiz_ids[u]:
            data["quizzes"] = {
                "distinct": len(quiz_ids[u]),
                "attempts": 0,
                "requires": dict(deps, quiz=sorted(quiz_ids[u])),
            }
        s.metrics["learning_units"] = len(quiz_ids[u]) + len(
            ctx.course_code[u] - ctx.course_quiz[u]
        )
    # No immutable version of an assessment is available. Highlight revisits only.
    for (u, q, _, _), dates in sorted(
        retries.items(), key=lambda item: (item[0][0], item[0][1])
    ):
        data = ctx.students[u].facts["learning"]
        data["quizzes"]["attempts"] += len(dates)
        n = len(set(dates))
        if n > max(1, data.get("retry", {}).get("active_dates", 0)):
            data["retry"] = {
                "quiz_id": q,
                "attempts": len(dates),
                "active_dates": n,
                "requires": data["quizzes"]["requires"],
            }


def course_creators(ctx):
    """Credit dated creation only. Membership and teacher status alone are insufficient."""
    actors = dict(
        Profile.objects.filter(user__is_active=True)
        .order_by()
        .values_list("user_id", "id")
    )
    visible = set(
        CourseLesson.objects.filter(is_visible=True).values_list("course_id", flat=True)
    )
    versions = Version.objects.filter(
        content_type__app_label="judge",
        content_type__model="course",
        revision__date_created__gte=ctx.start,
        revision__date_created__lt=ctx.end,
        revision__comment__in=["Created course", "Đã tạo khóa học"],
    ).order_by("revision__date_created", "id")
    seen = set()
    for oid, actor, at in versions.values_list(
        "object_id", "revision__user_id", "revision__date_created"
    ):
        if not oid.isdigit() or int(oid) in seen:
            continue
        k = int(oid)
        seen.add(k)
        u = actors.get(actor)
        if (
            ctx.joined_by(u, at)
            and k in visible
            and ctx.roles.get((u, k)) == RoleInCourse.TEACHER
            and any(
                peer != u and when >= at for peer, when in ctx.course_people[k].items()
            )
        ):
            s = ctx.students[u]
            s.record("course", at)
            s.areas.add("publication")
            s.metrics["courses_created"] += 1
