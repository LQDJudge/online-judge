"""Operator-only lifecycle. Never serve these internal JSON documents directly."""

from collections import Counter
from datetime import date, datetime, timedelta
from time import monotonic

from django.db import IntegrityError, transaction
from django.db.models import Q

from judge.models import RecapEdition, RecapSnapshot
from judge.models.recap import recap_available
from judge.ratings import GRANDMASTER_MIN_RATING

from .build import capture, check_window
from .cards import (
    AUTHOR,
    CONTEST,
    FALLBACK,
    HOST,
    LABELS,
    LEARNING,
    PRACTICE,
    PREFERRED,
    RATING,
    WRITING,
)
from .characters import CHARACTERS, FAMILIES
from .context import COURSE_ANNOUNCEMENTS, ICT, MILESTONE_SUBMISSION_ID

GROUPS = frozenset(
    {
        "joined",
        "first_action",
        "coding",
        "problems",
        "contests",
        "rating",
        "learning",
        "contributions",
        "evidence",
        "share",
    }
)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def count(value):
    return type(value) is int and value >= 0


CODING = {
    "submissions",
    "active_days",
    "streak",
    "mornings",
    "nights",
    "morning_subs",
    "night_subs",
}


def poster_metrics(facts, key):
    # Only accept allowlisted numeric metrics with matching sources.
    share = facts["share"]
    check(
        isinstance(share, dict)
        and len(share) <= 3
        and share.keys() <= LABELS.keys()
        and share.keys() <= set(PREFERRED[key] + FALLBACK)
        and all(map(count, share.values())),
        "Invalid poster metrics",
    )
    for fields, group in [
        (LEARNING, "learning"),
        (CODING, "coding"),
        (PRACTICE - CODING, "problems"),
        (CONTEST, "contests"),
        (RATING, "rating"),
        (
            HOST | WRITING | AUTHOR | {"quizzes_authored"},
            "contributions",
        ),
    ]:
        check(not share.keys() & fields or group in facts, "Missing poster source")
    check(
        share.get("conversion", 0) <= 100
        and share.get("hard_families", 0) <= len(FAMILIES),
        "Invalid poster value",
    )
    for field, group in [("participants", "contests"), ("practice_peers", "problems")]:
        if field in share:
            item = facts["contributions"].get(group, {})
            check(
                5 <= share[field] <= item.get("impact", {}).get("participants", 0),
                "Invalid poster audience",
            )
    for field, source in (("quizzes", "distinct"), ("courses", "count")):
        if field in share:
            check(
                share[field] == facts["learning"].get(field, {}).get(source),
                "Invalid learning total",
            )
    for field in WRITING & share.keys():
        writing = facts["contributions"].get("writing", {})
        check(
            share[field]
            == writing.get(field)
            == len(writing.get("requires", {}).get(field, [])),
            "Invalid writing total",
        )
    return dict(share)


def validate_sources(group):
    for name, value in group.items():
        if name == "requires":
            check(
                value
                and value.keys()
                <= {
                    "contest",
                    "course",
                    "problem",
                    "quiz",
                    "lesson_quiz",
                    "organization",
                    "posts",
                    "editorials",
                },
                "Unknown access dependency",
            )
            for ids in value.values():
                check(
                    isinstance(ids, list)
                    and len(ids) == len(set(ids))
                    and all(count(i) and i for i in ids),
                    "Invalid access references",
                )
        elif isinstance(value, dict):
            validate_sources(value)


def validate_person(edition, key, facts):
    check(key in CHARACTERS, "Unknown personality")
    check(isinstance(facts, dict) and facts.keys() <= GROUPS, "Invalid fact groups")
    validate_sources(facts)
    share = poster_metrics(facts, key)
    check(
        facts["first_action"].keys() in ({"kind", "at"}, {"kind", "at", "problem_id"})
        and facts["first_action"]["kind"]
        in {
            "submission",
            "quiz_created",
            "quiz",
            "course",
            "problem",
            "contest",
            "posts",
            "editorials",
        },
        "Invalid first action",
    )
    action = facts["first_action"]
    if "problem_id" in action:
        check(
            action["kind"] == "submission"
            and action["problem_id"]
            in facts.get("problems", {}).get("requires", {}).get("problem", []),
            "Invalid first problem",
        )
    if "coding" in facts:
        check(
            facts["coding"].keys() == {"daily", "periods", "languages"},
            "Invalid coding fields",
        )
    if "evidence" in facts:
        proof = facts["evidence"]
        check(
            proof.keys() <= {"metric", "value", "requires"} and count(proof["value"]),
            "Invalid evidence",
        )
    start = datetime(edition.year, 1, 1, tzinfo=ICT)
    cutoff = edition.cutoff_at
    first = datetime.fromisoformat(facts["first_action"]["at"])
    check(first.tzinfo and start <= first < cutoff, "Activity outside capture window")
    check(
        date.fromisoformat(facts["joined"]) <= first.astimezone(ICT).date(),
        "Activity predates registration",
    )
    total = 0
    if "coding" in facts:
        coding = facts["coding"]
        prior = 0
        max_day = (
            (cutoff.astimezone(ICT) - timedelta(microseconds=1)).timetuple().tm_yday
        )
        for day, n in coding["daily"]:
            check(
                count(day) and prior < day <= max_day and count(n) and n > 0,
                "Invalid daily counts",
            )
            total += n
            prior = day
        periods = coding["periods"]
        check(
            len(periods) == 4
            and all(count(d) and count(n) and d <= n for d, n in periods)
            and sum(n for d, n in periods) == total > 0,
            "Inconsistent time periods",
        )
        languages = coding["languages"]
        check(
            all(map(count, languages.values())) and sum(languages.values()) <= total,
            "Inconsistent language counts",
        )
        check(
            share.get("submissions", 0) <= total,
            "Invalid submission count",
        )
    if "problems" in facts:
        p = facts["problems"]
        check(
            len(p["requires"]["problem"]) == p["attempted"], "Missing problem sources"
        )
        if "elite_solves" in share:
            elite = p.get("elite_problem_ids", [])
            check(
                len(set(elite)) == len(elite) == share["elite_solves"]
                and set(elite) <= set(p["requires"]["problem"]),
                "Invalid elite solve sources",
            )
        if "hardest" in share:
            check(
                share["hardest"] == p.get("hardest", {}).get("points"),
                "Invalid difficulty",
            )
        for memory in ("hardest", "persistence", "return"):
            if memory in p:
                check(
                    p[memory]["problem_id"] in p["requires"]["problem"],
                    "Missing problem memory source",
                )
        totals = [
            p[k] for k in ("first_try_full", "new_full", "window_full", "attempted")
        ]
        check(
            all(map(count, totals))
            and totals == sorted(totals)
            and totals[-1] <= total,
            "Inconsistent problem counts",
        )
        check(
            share.get("solves", 0) <= p["window_full"],
            "Invalid solve count",
        )
    if "contests" in facts:
        c = facts["contests"]
        check(
            all(count(c[k]) for k in ("live", "virtual", "rated_live"))
            and c["rated_live"] <= c["live"]
            and share.get("contests", 0) <= c["live"]
            and share.get("virtual", 0) <= c["virtual"]
            and 0 < len(c["requires"]["contest"]) <= c["live"] + c["virtual"],
            "Invalid contest totals",
        )
        if "finish" in c:
            finish = c["finish"]
            check(
                finish["contest_id"] in c["requires"]["contest"]
                and 1 <= finish["rank"] <= finish["field_size"],
                "Invalid standing",
            )
    if "learning" in facts:
        learning = facts["learning"]
        if "quizzes" in learning:
            q = learning["quizzes"]
            check(
                0 < len(q["requires"]["quiz"]) == q["distinct"] <= q["attempts"],
                "Invalid quiz totals",
            )
        if "retry" in learning:
            retry = learning["retry"]
            check(
                retry["quiz_id"] in retry["requires"]["quiz"]
                and retry["quiz_id"] in learning["quizzes"]["requires"]["quiz"]
                and 2
                <= retry["active_dates"]
                <= retry["attempts"]
                <= learning["quizzes"]["attempts"],
                "Invalid quiz retry",
            )
    if "rating" in facts:
        r = facts["rating"]
        times = [datetime.fromisoformat(row["ended_at"]) for row in r["results"]]
        check(
            times
            and times == sorted(set(times))
            and start <= times[0] <= times[-1] < cutoff,
            "Invalid rating timeline",
        )
        check(r["debut"] is ("baseline" not in r), "Invalid rating baseline")
        if not r["debut"]:
            check(
                datetime.fromisoformat(r["baseline"]["ended_at"]) < start
                and r["prior_peak"] >= r["baseline"]["value"],
                "Invalid prior rating",
            )
    if "authored_problems" in share:
        check(
            share["authored_problems"]
            == facts["contributions"]["problems"]["authored"]["total"],
            "Invalid author count",
        )
    for kind in ("problems", "contests"):
        impact = facts.get("contributions", {}).get(kind, {}).get("impact")
        if impact:
            check(
                count(impact["participants"])
                and impact["participants"] >= 5
                and count(impact["submissions"]),
                "Invalid audience",
            )
            if "solved_by" in impact:
                check(
                    5 <= impact["solved_by"] <= impact["participants"] - 5,
                    "Small audience",
                )


def validate(edition):
    check_window(edition.year, edition.cutoff_at)
    counts = Counter()
    try:
        community = edition.community
        check(
            community.keys()
            <= {
                "activity",
                "announcements",
                "featured",
                "goodbye",
                "milestone",
                "rated",
                "first_gm_by_month",
                "gm_tributes",
            },
            "Unknown community facts",
        )
        check(
            all(
                count(community["activity"][k])
                for k in ("submissions", "dated_problems", "problem_authors")
            ),
            "Invalid activity totals",
        )
        for name, fields in [
            ("activity", {"submissions", "dated_problems", "problem_authors"}),
            ("rated", {"events", "authors", "recipients"}),
            ("featured", {"contest_id", "recipients"}),
            ("goodbye", {"contest_id", "participants", "submissions", "accepted"}),
        ]:
            if name in community:
                check(
                    community[name].keys() == fields
                    and all(map(count, community[name].values())),
                    "Invalid community fields",
                )
        check(
            set(community.get("announcements", [])) <= COURSE_ANNOUNCEMENTS.keys(),
            "Unknown announcement",
        )
        if "goodbye" in community:
            item = community["goodbye"]
            check(
                item["participants"] > 0 and item["accepted"] <= item["submissions"],
                "Invalid Goodbye totals",
            )
        if "milestone" in community:
            item = community["milestone"]
            check(
                item.keys() == {"number", "at"}
                and item["number"] == MILESTONE_SUBMISSION_ID
                and datetime(edition.year, 1, 1, tzinfo=ICT)
                <= datetime.fromisoformat(item["at"])
                < edition.cutoff_at,
                "Invalid milestone",
            )
        for month, number in community.get("first_gm_by_month", []):
            check(
                count(month) and 1 <= month <= 12 and count(number) and number > 0,
                "Invalid milestone month",
            )
        tributes = community.get("gm_tributes", [])
        check(
            isinstance(tributes, list)
            and all(
                count(pk) and pk > 0 and count(peak) and peak >= GRANDMASTER_MIN_RATING
                for pk, peak in tributes
            )
            and len({pk for pk, _ in tributes})
            == len(tributes)
            <= sum(n for _, n in community.get("first_gm_by_month", [])),
            "Invalid Grandmaster tributes",
        )
        for key, facts in edition.recapsnapshot_set.values_list(
            "character_key", "facts"
        ).iterator(chunk_size=500):
            validate_person(edition, key, facts)
            counts[key] += 1
    except (AttributeError, KeyError, TypeError, IndexError) as exc:
        raise ValueError("Malformed recap data") from exc
    check(counts, "Empty personal cohort")
    return {
        "edition": edition.pk,
        "first_grandmasters": sum(n for _, n in community.get("first_gm_by_month", [])),
        "named_grandmasters": len(tributes),
        "profiles": sum(counts.values()),
        "characters": dict(sorted(counts.items())),
        "unassigned": sorted(CHARACTERS - counts.keys()),
    }


def generate(year, cutoff):
    check_window(year, cutoff)
    started = monotonic()
    edition = RecapEdition.objects.create(year=year, cutoff_at=cutoff)
    community, rows = capture(year, cutoff)
    roster = {s.profile_id for s in rows}
    check(len(roster) == len(rows), "Duplicate profiles")
    for row in rows:
        row.edition_id = edition.pk
    # Each batch commits independently. A failed build never becomes ready.
    for i in range(0, len(rows), 500):
        RecapSnapshot.objects.bulk_create(rows[i : i + 500])
    check(
        roster == set(edition.recapsnapshot_set.values_list("profile_id", flat=True)),
        "Incomplete snapshot roster",
    )
    edition.community = community
    report = validate(edition)
    edition.is_ready = True
    edition.save(update_fields=["community", "is_ready"])
    report["seconds"] = round(monotonic() - started, 2)
    return report


def publish(edition, expected_live=None):
    check(edition.is_ready, "Edition is incomplete")
    report = validate(edition)
    try:
        with transaction.atomic():
            locked = {
                e.pk: e
                for e in RecapEdition.objects.select_for_update()
                .filter(Q(pk=edition.pk) | Q(is_live=True))
                .order_by("pk")
            }
            current = next((e.pk for e in locked.values() if e.is_live), None)
            check(current == expected_live, "The live edition changed")
            check(
                edition.pk in locked and locked[edition.pk].is_ready,
                "Edition unavailable",
            )
            if current:
                RecapEdition.objects.filter(pk=current).update(is_live=None)
            RecapEdition.objects.filter(pk=edition.pk).update(is_live=True)
            transaction.on_commit(recap_available.dirty)
    except IntegrityError as exc:
        raise ValueError("Publication conflict") from exc
    return report


def hide(edition):
    check(
        RecapEdition.objects.filter(pk=edition.pk, is_live=True).update(is_live=None)
        == 1,
        "Edition is not live",
    )
    transaction.on_commit(recap_available.dirty)
