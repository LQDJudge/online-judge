from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Max

from judge.models import Language, Problem, Submission

from .characters import FAMILY_BY_TAG, family_count
from .context import ICT, MILESTONE_SUBMISSION_ID, index, staff


@dataclass(slots=True)
class Task:
    tries: int = 0
    previous: bool = False
    old_full: bool = False
    partial: bool = False
    uncertain: bool = False
    missed: object = None
    solved: object = None
    language: str = ""
    hidden_tags: bool = False
    codes: tuple = ()

    def attempt(self, dt, lang, code, full, partial, judged, rejudged, hidden):
        if self.solved:
            return
        self.tries += 1
        self.uncertain |= rejudged
        self.codes = (*self.codes, code)
        if len(self.codes) > 5:
            self.codes = self.codes[:2] + self.codes[-3:]
        if full:
            self.solved = dt
            self.hidden_tags = hidden
            self.language = lang
        else:
            self.partial |= partial
            if not self.missed and judged:
                self.missed = dt.date()


class Practice:
    def __init__(self):
        self.daily = Counter()
        self.languages = Counter()
        self.periods = [set() for _ in range(4)]
        self.volume = Counter()
        self.early = set()
        self.morning_subs = 0
        self.tasks = defaultdict(Task)
        self.months = set()
        self.contests = set()

    def record(self, dt, language):
        self.months.add(dt.month)
        self.daily[dt.timetuple().tm_yday] += 1
        if language:
            self.languages[language] += 1
        slot = ((dt.hour - 5) % 24) // 6
        self.periods[slot].add((dt - timedelta(hours=5)).date())
        self.volume[slot] += 1
        if 5 <= dt.hour < 8:
            self.early.add(dt.date())
            self.morning_subs += 1

    def summarize(self, s):
        counts = list(map(len, self.periods))
        s.facts["coding"] = {
            "daily": sorted(self.daily.items()),
            "languages": dict(self.languages),
            "periods": [[n, self.volume[i]] for i, n in enumerate(counts)],
        }
        s.metrics.update(morning_subs=self.morning_subs, night_subs=self.volume[3])
        if counts.count(max(counts)) == 1:
            for slot, dates, key in [
                (0, self.early, "mornings"),
                (3, self.periods[3], "nights"),
            ]:
                if (
                    counts[slot] == max(counts)
                    and len({(d.year, d.month) for d in dates}) >= 2
                ):
                    s.metrics[key] = len(dates)
        if len(self.months) >= 3:
            s.metrics["regular_days"] = len(self.daily)


def eligible_submissions():
    return (
        Submission.objects.filter(status__in=["D", "CE"], is_pretested=False)
        .exclude(result__in=["IE", "AB"])
        .exclude(review_evidence__has_key="output_portfolio")
        .exclude(contest__is_pretest=True)
        .exclude(contest__is_result_hidden=True)
    )


def history(practice, start):
    # MySQL buffers iterator results. Bound both the projection and each ID range.
    source = eligible_submissions().filter(date__lt=start).order_by()
    # A filtered MAX would join the entire submission history before batching.
    # The unfiltered primary-key ceiling also covers backfilled submissions.
    hi = Submission.objects.aggregate(last=Max("id"))["last"] or 0
    for lower in range(1, hi + 1, 50000):
        rows = source.filter(pk__range=(lower, lower + 49999))
        for u, p, status, x, y in rows.values_list(
            "user_id", "problem_id", "status", "case_points", "case_total"
        ).iterator():
            if u in practice and p in practice[u].tasks:
                task = practice[u].tasks[p]
                task.previous = True
                if status == "D" and x >= y > 0:
                    task.old_full = True


def summarize_tasks(practice, s, site, tags):
    tasks = practice.tasks
    if not tasks:
        return
    solved = {p: t for p, t in tasks.items() if t.solved}
    new = {p: t for p, t in solved.items() if not t.old_full}
    fresh = {p for p, t in tasks.items() if not t.previous}
    comparable = {p: site[p] for p in solved if 100 <= site.get(p, 0) <= 3000}
    stats = {
        "attempted": len(tasks),
        "window_full": len(solved),
        "new_full": len(new),
        "first_try_full": sum(
            t.tries == 1 and p in fresh and not t.uncertain for p, t in new.items()
        ),
    }
    s.facts["problems"] = stats
    stats["requires"] = {"problem": sorted(tasks)}
    if practice.contests:
        stats.setdefault("requires", {})["contest"] = sorted(practice.contests)
    if len(comparable) >= 3:
        points = max(comparable.values())
        top = [p for p, v in comparable.items() if v == points]
        stats["hardest"] = {
            "points": points,
            "tied": len(top),
            "comparable": len(comparable),
            "problem_id": min(top, key=lambda p: (solved[p].solved, p)),
        }
    tagged = [tags[p] for p, t in solved.items() if not t.hidden_tags and tags.get(p)]
    freq = Counter(tag for items in tagged for tag, _ in items)
    if len(tagged) >= 3 and max(freq.values()) >= 2:
        stats.update(
            tagged_full=len(tagged),
            top_tags=sorted(freq.items(), key=lambda pair: (-pair[1], pair[0]))[:3],
        )
    memories = {p: t for p, t in new.items() if p in site and not t.uncertain}
    tough = min(
        (p for p, t in memories.items() if t.tries >= 3),
        key=lambda p: (-new[p].tries, new[p].solved, p),
        default=None,
    )
    if tough:
        t = new[tough]
        indexes = (
            list(range(1, t.tries + 1))
            if t.tries <= 5
            else [1, 2, t.tries - 2, t.tries - 1, t.tries]
        )
        stats["persistence"] = {
            "problem_id": tough,
            "tries": t.tries,
            "solved_on": t.solved.date().isoformat(),
            "verdicts": list(zip(indexes, t.codes)),
        }
    gaps = {
        p: (t.solved.date() - t.missed).days for p, t in memories.items() if t.missed
    }
    back = min(
        (p for p in gaps if gaps[p] >= 3),
        key=lambda p: (p == tough, -gaps[p], new[p].solved, p),
        default=None,
    )
    if back:
        stats["return"] = {
            "problem_id": back,
            "missed_on": new[back].missed.isoformat(),
            "solved_on": new[back].solved.date().isoformat(),
        }
    metrics = s.metrics
    metrics["new_full"] = len(new)
    metrics["best_day"] = max(
        Counter(t.solved.date() for t in new.values()).values(), default=0
    )
    metrics["persistent_solves"] = sum(t.tries >= 5 for t in new.values())
    metrics["solve_languages"] = sum(
        n >= 2 for n in Counter(t.language for t in new.values() if t.language).values()
    )
    partial = [t for t in tasks.values() if t.partial and not t.old_full]
    converted = sum(bool(t.solved) for t in partial)
    if converted >= 10:
        metrics["converted"] = converted
        metrics["conversion"] = 100 * converted // len(partial)
    graded = [tasks[p] for p in fresh if 1300 <= site.get(p, 0) <= 3000]
    if len(fresh) >= 20 and len(graded) >= 15:
        metrics["precision"] = (
            100
            * sum(
                bool(t.solved)
                and t.tries == 1
                and not t.uncertain
                and t.codes == ("AC",)
                for t in graded
            )
            // len(graded)
        )
    hard = [p for p in new if comparable.get(p, 0) >= 1800]
    elite = sorted(p for p in hard if comparable[p] >= 2800)
    metrics["elite_solves"] = len(elite)
    if elite:
        stats["elite_problem_ids"] = elite
    if len(new.keys() & comparable.keys()) >= 30 and len(hard) >= 5:
        metrics["hard_families"] = family_count(
            {FAMILY_BY_TAG[name] for _, name in tags[p] if name in FAMILY_BY_TAG}
            for p in hard
            if not new[p].hidden_tags
        )


def collect_code(ctx, competition):
    languages = dict(Language.objects.values_list("pk", "common_name"))
    aliases = {
        "JS": "JavaScript",
        "Node JS": "JavaScript",
        "Pypy": "Python",
        "Pypy 3": "Python",
        "Output": "",
        "Clang": "",
    }
    blocked = staff(Problem)
    partial = set(Problem.objects.filter(partial=True).values_list("id", flat=True))
    authors = index(
        Problem.objects.filter(is_public=True).order_by().values_list("id", "authors")
    )
    practice = defaultdict(Practice)
    ctx.impact_problems = defaultdict(set)
    ctx.problem_users = defaultdict(set)
    ctx.public_practice_users = defaultdict(set)
    ctx.problem_solvers = defaultdict(set)
    ctx.problem_volume = Counter()
    base = Submission.objects.filter(date__gte=ctx.start, date__lt=ctx.end)
    ctx.community["activity"] = {"submissions": base.count()}
    milestone = (
        base.filter(pk=MILESTONE_SUBMISSION_ID).values_list("date", flat=True).first()
    )
    if milestone:
        ctx.community["milestone"] = {
            "number": MILESTONE_SUBMISSION_ID,
            "at": milestone.astimezone(ICT).isoformat(),
        }
    # Include the earlier segment of live contests ending in the edition.
    lower = min(
        [ctx.start] + [e.start for e in competition.entries.values() if not e.virtual]
    )
    while lower < ctx.end:
        upper = min(ctx.end, lower + timedelta(days=7))
        rows = (
            eligible_submissions()
            .filter(date__gte=lower, date__lt=upper)
            .order_by("date", "id")
        )
        lower = upper
        for (
            u,
            p,
            at,
            lang,
            st,
            res,
            x,
            y,
            award,
            changed,
            c,
            pid,
            task,
            pts,
        ) in rows.values_list(
            "user_id",
            "problem_id",
            "date",
            "language_id",
            "status",
            "result",
            "case_points",
            "case_total",
            "points",
            "was_rejudged",
            "contest_object_id",
            "contest__participation_id",
            "contest__problem_id",
            "contest__points",
        ).iterator(
            chunk_size=4000
        ):
            if not ctx.joined_by(u, at) or (p, u) in blocked:
                continue
            full = st == "D" and x >= y > 0
            if pid:
                entry = competition.entries.get(pid)
                if (
                    not entry
                    or not entry.accepts(u, at)
                    or competition.tasks.get(task) != (entry.event, p)
                    or c not in (None, entry.event)
                ):
                    continue
                c = entry.event
                competition.play(entry, at, code=True)
                if full and res == "AC" and pts > 0:
                    competition.accepted(entry, task, at)
            elif c or at < ctx.start:
                continue
            if at < ctx.start:
                continue
            visible = ctx.sees_problem(u, p)
            if not visible and p not in ctx.group_problems and not pid:
                continue
            s = ctx.students[u]
            s.record("submission", at, p if not pid and p in ctx.site else None)
            dt = at.astimezone(ICT)
            family = languages.get(lang, "")
            family = aliases.get(family, family)
            user = practice[u]
            user.record(dt, family)
            if not visible or (pid and not entry.visible):
                continue
            if pid:
                user.contests.add(c)
            else:
                s.areas.add("practice")
            for author in authors.get(p, ()):
                if ctx.sees_problem(author, p):
                    ctx.impact_problems[author].add(p)
                    ctx.problem_users[author].add(u)
                    # Contest participation can later become private. Only count
                    # standalone submissions to site-wide problems for the PNG.
                    if not pid and p in ctx.site:
                        ctx.public_practice_users[author].add(u)
                    ctx.problem_volume[author] += 1
                    if full:
                        ctx.problem_solvers[author].add(u)
            code = Submission.result_class_from_code(res, x, y) or st
            user.tasks[p].attempt(
                dt,
                family,
                code,
                full,
                st == "D" and p in partial and 0 < x < y and (award or 0) > 0,
                st == "D" and y > 0,
                changed,
                c in competition.hidden_tags,
            )
    if practice:
        history(practice, ctx.start)
    tags = defaultdict(set)
    for p, i, name in Problem.types.through.objects.filter(
        problem__is_public=True, problem__is_organization_private=False
    ).values_list("problem_id", "problemtype_id", "problemtype__name"):
        tags[p].add((i, name))
    for u, user in practice.items():
        user.summarize(ctx.students[u])
        summarize_tasks(user, ctx.students[u], ctx.site, tags)
