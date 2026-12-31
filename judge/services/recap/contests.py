from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from django.db.models import Count, Q

from judge.models import Contest, ContestParticipation, ContestProblem, Rating
from judge.models.course import RoleInCourse
from judge.ratings import GRANDMASTER_MIN_RATING

from .context import ICT, index, visible_profiles


@dataclass(slots=True)
class Entry:
    owner: int
    event: int
    virtual: bool
    start: datetime
    joined: datetime
    deadline: datetime
    scheduled: datetime
    visible: bool
    dq: bool

    def accepts(self, user, when):
        return (
            self.owner == user and max(self.joined, self.start) <= when <= self.deadline
        )


class Competition:
    def __init__(self, ctx):
        self.ctx = ctx
        self.entries = {}
        self.fastest = {}
        self.boards = defaultdict(list)
        self.tasks = {
            i: (c, p)
            for i, c, p in ContestProblem.objects.filter(is_result_hidden=False)
            .order_by()
            .values_list("pk", "contest_id", "problem_id")
        }
        self.hidden_tags = set(
            Contest.objects.filter(hide_problem_tags=True).values_list("pk", flat=True)
        )
        groups = index(
            Contest.objects.filter(is_organization_private=True)
            .order_by()
            .values_list("pk", "organizations")
        )
        invites = set(
            Contest.private_contestants.through.objects.values_list(
                "profile_id", "contest_id"
            )
        )
        bans = set(
            Contest.banned_users.through.objects.values_list("profile_id", "contest_id")
        )
        rows = (
            ContestParticipation.objects.filter(
                Q(virtual=0, contest__end_time__gte=ctx.start) | Q(virtual__gt=0),
                contest__is_visible=True,
                contest__end_time__lt=ctx.end,
                real_start__lt=ctx.end,
            )
            .order_by()
            .values_list(
                "id",
                "user_id",
                "contest_id",
                "virtual",
                "real_start",
                "ended_early_at",
                "score",
                "cumtime",
                "tiebreaker",
                "is_disqualified",
                "contest__start_time",
                "contest__end_time",
                "contest__time_limit",
                "contest__is_in_course",
                "contest__is_private",
                "contest__is_organization_private",
            )
        )
        for (
            i,
            u,
            c,
            v,
            real,
            early,
            score,
            cum,
            tie,
            dq,
            start,
            end,
            limit,
            course,
            private,
            group,
        ) in rows.iterator():
            if c in ctx.public and not v:
                self.boards[c].append((dq, -score, cum, tie, i, u))
            if u not in ctx.joined or (c, u) in ctx.contest_staff:
                continue
            scheduled = (
                real + (limit or end - start)
                if v
                else min(end, real + limit) if limit else end
            )
            if v and (scheduled >= ctx.end or scheduled < ctx.start):
                continue
            allowed = (not group or bool(groups[c] & ctx.orgs[u])) and (
                not private or (u, c) in invites
            )
            if course or c in ctx.course_of:
                allowed = (
                    ctx.roles.get((u, ctx.course_of.get(c))) == RoleInCourse.STUDENT
                )
            # A disqualification itself adds a ban. It does not erase participation.
            visible = allowed and c not in ctx.hidden and (dq or (u, c) not in bans)
            self.entries[i] = Entry(
                u,
                c,
                bool(v),
                real if v or limit else start,
                real,
                min(scheduled, early) if early else scheduled,
                scheduled,
                visible,
                dq,
            )

    def play(self, entry, when, code=False):
        ctx = self.ctx
        u, c = entry.owner, entry.event
        if not entry.visible:
            return
        if entry.virtual:
            ctx.virtual[u].add(c)
        else:
            ctx.live[u].add(c)
            ctx.audience[c].add(u)
            if code:
                ctx.event_volume[c] += 1
        if c in ctx.course_of:
            ctx.students[u].areas.add("learning")
            if when >= ctx.start:
                ctx.course(u, ctx.course_of[c], when)
                (ctx.course_code if code else ctx.course_quiz)[u].add(c)
        else:
            ctx.students[u].areas.add("contests")

    def accepted(self, entry, task, at):
        if entry.visible and not entry.virtual and not entry.dq:
            self.fastest.setdefault((entry.owner, entry.event, task), (entry, at))

    def finish(self):
        ctx = self.ctx
        late = defaultdict(set)
        for (u, c, _), (entry, at) in self.fastest.items():
            seconds = (entry.scheduled - at).total_seconds()
            if seconds <= min(
                180, (entry.scheduled - entry.start).total_seconds() / 10
            ):
                late[u].add(c)
        best = {}
        for c, board in self.boards.items():
            # The card compares active competitors. The displayed finish uses
            # the entire published field, including zero scores and DQs.
            active = [row for row in board if row[-1] in ctx.audience[c]]
            if len(active) >= 50:
                previous = None
                for pos, (dq, neg, cum, tie, _, u) in enumerate(sorted(active), 1):
                    key = (neg, cum, tie)
                    if key != previous:
                        rank = pos
                        previous = key
                    if not dq and neg < 0 and rank * 10 <= len(active):
                        ctx.students[u].metrics["top_tenth"] += 1
            previous = None
            for pos, (dq, neg, cum, tie, i, u) in enumerate(sorted(board), 1):
                key = (neg, cum, tie)
                if key != previous:
                    rank = pos
                    previous = key
                if dq or neg >= 0 or u not in ctx.audience[c]:
                    continue
                n = len(board)
                result = (Fraction(rank, n), -n, self.entries[i].scheduled, c, rank)
                if u not in best or result < best[u]:
                    best[u] = result
        rated = (
            set(ctx.events.filter(is_rated=True).values_list("id", flat=True))
            & ctx.public
        )
        for u in ctx.live.keys() | ctx.virtual.keys():
            s = ctx.students[u]
            live = ctx.live[u]
            main = len(live & ctx.public)
            s.metrics.update(late_contests=len(late[u]), live=len(live), main_live=main)
            data = {
                "live": len(live),
                "rated_live": len(live & rated),
                "virtual": len(ctx.virtual[u]),
                "requires": {"contest": sorted(live | ctx.virtual[u])},
            }
            if u in best:
                _, size, _, event, rank = best[u]
                data["finish"] = {
                    "contest_id": event,
                    "rank": rank,
                    "field_size": -size,
                }
            s.facts["contests"] = data
        self.goodbye(rated)
        return self.ratings(rated)

    def goodbye(self, rated):
        ctx = self.ctx
        event = (
            ctx.events.filter(pk__in=rated, key="goodbye2026")
            .values_list("pk", flat=True)
            .first()
        )
        if not event:
            return
        # Include live entrants who never submitted, but not virtual replays.
        judged = Q(
            submission__submission__date__gte=ctx.start,
            submission__submission__date__lt=ctx.end,
            submission__submission__status__in=["D", "CE"],
            submission__submission__is_pretested=False,
        )
        totals = ContestParticipation.objects.filter(
            contest_id=event, virtual=ContestParticipation.LIVE, real_start__lt=ctx.end
        ).aggregate(
            participants=Count("user_id", distinct=True),
            submissions=Count("submission", filter=judged),
            accepted=Count(
                "submission", filter=judged & Q(submission__submission__result="AC")
            ),
        )
        if totals["submissions"]:
            ctx.community["goodbye"] = {"contest_id": event, **totals}

    def ratings(self, rated):
        ctx = self.ctx
        prior = {}
        peak = {}
        first_gm = set()
        crossings = Counter()
        tributes = []
        history = defaultdict(list)
        recipients = defaultdict(set)
        ambiguous = set()
        earlier = (
            set(
                Contest.objects.filter(
                    is_visible=True,
                    is_rated=True,
                    is_private=False,
                    is_organization_private=False,
                    organizations=None,
                    course=None,
                    is_in_course=False,
                    access_code="",
                    end_time__lt=ctx.start,
                ).values_list("id", flat=True)
            )
            - ctx.hidden
        )
        rows = (
            Rating.objects.filter(contest__end_time__lt=ctx.end)
            .order_by("contest__end_time", "contest_id")
            .values_list(
                "user_id",
                "contest_id",
                "contest__end_time",
                "rating",
                "participation__user_id",
                "participation__contest_id",
                "participation__virtual",
            )
        )
        for u, c, when, r, owner, event, virtual in rows.iterator():
            if (owner, event, virtual) != (u, c, 0):
                ambiguous.add(u)
                continue
            dt = when.astimezone(ICT)
            if r >= GRANDMASTER_MIN_RATING and u not in first_gm:
                first_gm.add(u)
                if c in rated:
                    crossings[dt.month] += 1
                    if u in ctx.joined:
                        tributes.append(u)
            point = {"contest_id": c, "ended_at": dt.isoformat(), "value": r}
            if when < ctx.start:
                prior[u] = point
                peak[u] = max(peak.get(u, r), r)
            elif c in rated:
                recipients[c].add(u)
                if history[u] and history[u][-1]["ended_at"] == point["ended_at"]:
                    ambiguous.add(u)
                history[u].append(point)
            else:
                ambiguous.add(u)
        for u, results in history.items():
            if u not in ctx.students or u in ambiguous:
                continue
            data = {"debut": u not in prior, "results": results}
            if u in prior:
                if prior[u]["contest_id"] not in earlier:
                    continue
                data.update(baseline=prior[u], prior_peak=peak[u])
            ctx.students[u].facts["rating"] = data
        if recipients:
            authors = (
                ctx.events.filter(pk__in=recipients, authors__isnull=False)
                .order_by()
                .values_list("authors", flat=True)
                .distinct()
                .count()
            )
            ctx.community["rated"] = {
                "events": len(recipients),
                "authors": authors,
                "recipients": len(set().union(*recipients.values())),
            }
            featured = (
                ctx.events.filter(pk__in=recipients, key="contest2011")
                .values_list("pk", flat=True)
                .first()
            )
            if featured:
                ctx.community["featured"] = {
                    "contest_id": featured,
                    "recipients": len(recipients[featured]),
                }
        if tributes:
            eligible = (
                set(visible_profiles(tributes).values_list("pk", flat=True)) - ambiguous
            )
            if eligible:
                ctx.community["gm_tributes"] = [
                    [u, max(r["value"] for r in history[u])] for u in sorted(eligible)
                ]
        if crossings:
            ctx.community["first_gm_by_month"] = sorted(crossings.items())
        return set(recipients)
