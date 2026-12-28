from collections import defaultdict

from judge.models import BlogPost, Problem, Quiz, Solution

from .context import COURSE_ANNOUNCEMENTS, index

MIN_AUDIENCE = 5


def collect_publications(ctx, rated):
    dated = Problem.objects.filter(
        is_public=True, date__gte=ctx.start, date__lt=ctx.end
    ).order_by()
    public = dated.filter(is_organization_private=False)
    ctx.community["activity"].update(
        dated_problems=public.count(),
        problem_authors=public.filter(authors__isnull=False)
        .values("authors")
        .distinct()
        .count(),
    )
    for p, u, at in dated.values_list("pk", "authors", "date"):
        if not ctx.joined_by(u, at) or not ctx.sees_problem(u, p):
            continue
        s = ctx.students[u]
        groups = ctx.group_problems.get(p, set()) & ctx.orgs[u]
        data = s.credit("problem", at, groups).setdefault("problems", {})
        counts = data.setdefault("authored", {"total": 0, "site": 0})
        counts["total"] += 1
        counts["site"] += int(p in ctx.site)
        s.metrics["authored_problems"] += 1
        data.setdefault("requires", {"problem": []})["problem"].append(p)
    event_groups = index(
        ctx.events.filter(is_organization_private=True)
        .order_by()
        .values_list("id", "organizations")
    )
    events = ctx.events.exclude(id__in=ctx.hidden).order_by()
    published = {}
    for c, at, course, private, group in events.values_list(
        "pk", "end_time", "is_in_course", "is_private", "is_organization_private"
    ):
        if course or c in ctx.course_of:
            if c not in ctx.course_of or not ctx.audience[c]:
                continue
        elif private or (group and not event_groups[c]):
            continue
        published[c] = at

    def accessible(u, c):
        if c in ctx.course_of:
            return (u, ctx.course_of[c]) in ctx.roles
        return not event_groups[c] or bool(event_groups[c] & ctx.orgs[u])

    for c, u in events.values_list("pk", "authors"):
        if (
            c not in published
            or not ctx.joined_by(u, published[c])
            or not accessible(u, c)
        ):
            continue
        s = ctx.students[u]
        data = s.credit(
            "contest", published[c], event_groups[c] & ctx.orgs[u]
        ).setdefault(
            "contests", {"hosted": 0, "rated_main": 0, "requires": {"contest": []}}
        )
        data["requires"]["contest"].append(c)
        data["hosted"] += 1
        data["rated_main"] += int(c in rated)
        s.metrics["public_hosts"] += int(c in ctx.public)
        s.metrics["played_hosts"] += int(bool(ctx.audience[c]))
    quiz_events = defaultdict(set)
    for c, q in ctx.event_quizzes:
        if c in published:
            quiz_events[q].add(c)
    for q, u, at, is_public in (
        Quiz.objects.filter(created_at__gte=ctx.start, created_at__lt=ctx.end)
        .order_by()
        .values_list("pk", "authors", "created_at", "is_public")
    ):
        if not ctx.joined_by(u, at):
            continue
        links = [c for c in quiz_events[q] if accessible(u, c)]
        courses = [k for k in ctx.lesson_quizzes[q] if (u, k) in ctx.roles]
        if not (is_public or links or courses):
            continue
        groups = set().union(*(event_groups[c] & ctx.orgs[u] for c in links))
        s = ctx.students[u]
        data = s.credit("quiz", at, groups).setdefault(
            "quizzes", {"authored": 0, "requires": {"quiz": []}}
        )
        data["authored"] += 1
        s.metrics["public_quizzes_authored"] += int(is_public)
        data["requires"]["quiz"].append(q)
        if not is_public:
            for scope, ids in (("contest", links), ("course", courses)):
                if ids:
                    refs = data["requires"]
                    refs[scope] = sorted(set(ids).union(refs.get(scope, ())))
        s.metrics["mentoring"] += 1

    blogs = BlogPost.objects.filter(
        visible=True,
        is_rejected=False,
        publish_on__gte=ctx.start,
        publish_on__lt=ctx.end,
    ).order_by()
    ctx.community["announcements"] = list(
        blogs.filter(
            pk__in=COURSE_ANNOUNCEMENTS.keys(),
            is_organization_private=False,
            organizations=None,
        )
        .order_by("publish_on", "pk")
        .values_list("pk", flat=True)
    )
    blog_org = index(
        blogs.filter(is_organization_private=True).values_list("id", "organizations")
    )
    posts = blogs.values_list("pk", "authors", "publish_on", "is_organization_private")
    solutions = (
        Solution.objects.filter(
            is_public=True, publish_on__gte=ctx.start, publish_on__lt=ctx.end
        )
        .order_by()
        .values_list("pk", "authors", "publish_on", "problem_id")
    )
    for kind, items in [("posts", posts), ("editorials", solutions)]:
        for i, u, at, scope in items:
            if not ctx.joined_by(u, at):
                continue
            if kind == "posts":
                groups = blog_org[i] & ctx.orgs[u]
                if scope and not groups:
                    continue
            else:
                if not ctx.sees_problem(u, scope):
                    continue
                groups = ctx.group_problems.get(scope, set()) & ctx.orgs[u]
                ctx.students[u].metrics["mentoring"] += 1
            data = (
                ctx.students[u]
                .credit(kind, at, groups)
                .setdefault(
                    "writing", {"posts": 0, "editorials": 0, "site": 0, "requires": {}}
                )
            )
            data[kind] += 1
            data["site"] += int(not groups)
            data["requires"].setdefault(kind, []).append(i)


def add_impact(ctx, u, s):
    # Historical work can enrich an existing story but cannot create eligibility.
    peers = len(ctx.problem_users.get(u, ()))
    public_peers = len(ctx.public_practice_users.get(u, ()))
    if public_peers >= MIN_AUDIENCE:
        s.metrics["practice_peers"] = public_peers
    if peers >= MIN_AUDIENCE:
        facts = s.facts.setdefault("contributions", {}).setdefault("problems", {})
        impact = {"participants": peers, "submissions": ctx.problem_volume[u]}
        solved = len(ctx.problem_solvers.get(u, ()))
        if solved >= MIN_AUDIENCE and peers - solved >= MIN_AUDIENCE:
            impact["solved_by"] = solved
        facts["impact"] = impact
        sources = facts.setdefault("requires", {})
        sources["problem"] = sorted(
            ctx.impact_problems[u].union(sources.get("problem", ()))
        )
    contests = s.facts.get("contributions", {}).get("contests")
    if contests:
        events = contests["requires"]["contest"]
        participants = set().union(*(ctx.audience[c] for c in events))
        if len(participants) >= MIN_AUDIENCE:
            contests["impact"] = {
                "participants": len(participants),
                "submissions": sum(ctx.event_volume[c] for c in events),
            }
