"""Select small numeric snapshots for the shareable Wrapped card."""

from itertools import groupby

from django.utils.translation import gettext_lazy as _

LABELS = {
    "quizzes": _("quizzes completed"),
    "courses": _("courses studied"),
    "submissions": _("submissions"),
    "solves": _("problems solved"),
    "contests": _("live contests"),
    "virtual": _("Virtual contests"),
    "authored_problems": _("problems authored"),
    "active_days": _("active days"),
    "streak": _("days in a row"),
    "attempted": _("problems attempted"),
    "new_full": _("new problems solved"),
    "hard_families": _("algorithm families"),
    "first_try": _("first-try solves"),
    "elite_solves": _("solves at 2800+"),
    "hardest": _("toughest solve"),
    "persistent_solves": _("solves in 5+ tries"),
    "tries": _("tries for one solve"),
    "best_day": _("solves in a day"),
    "converted": _("full-score comebacks"),
    "conversion": _("converted to full"),
    "solve_languages": _("coding languages"),
    "nights": _("nights coding"),
    "mornings": _("mornings coding"),
    "night_subs": _("night submissions"),
    "morning_subs": _("morning submissions"),
    "rated_live": _("rated contests"),
    "top_tenth": _("top 10% finishes"),
    "rank": _("best relative finish"),
    "late_contests": _("late-scoring contests"),
    "increases": _("rating gains"),
    "recovery": _("rating recovered"),
    "peak": _("peak rating"),
    "hosted": _("contests hosted"),
    "practice_peers": _("people who tried"),
    "participants": _("participants"),
    "posts": _("posts"),
    "editorials": _("editorials"),
    "quizzes_authored": _("quizzes authored"),
}

# The order is the card's reading order, independent of JSON key order.
PREFERRED = {
    "algorithm_wizard": ("solves", "hard_families"),
    "ac_sniper": ("first_try", "attempted"),
    "dragon_slayer": ("elite_solves", "hardest"),
    "the_unbreakable": ("persistent_solves", "tries"),
    "ac_machine": ("new_full", "best_day"),
    "full_score_hunter": ("converted", "conversion"),
    "contest_warrior": ("contests", "rated_live"),
    "rising_star": ("increases", "peak"),
    "phoenix_reborn": ("recovery", "peak"),
    "final_boss": ("top_tenth", "rank"),
    "deadline_hunter": ("late_contests", "contests"),
    "the_marathoner": ("active_days", "streak"),
    "the_speedrunner": ("best_day", "solves"),
    "night_owl": ("nights", "night_subs"),
    "early_bird": ("mornings", "morning_subs"),
    "the_explorer": ("solves", "contests"),
    "language_master": ("solve_languages", "solves"),
    "knowledge_seeker": ("quizzes", "courses"),
    "problem_architect": ("authored_problems", "practice_peers"),
    "contest_director": ("hosted", "participants"),
    "code_mentor": ("posts", "editorials", "quizzes_authored"),
    "new_adventurer": ("active_days", "attempted"),
    "hidden_gem": ("active_days", "solves"),
}
FALLBACK = (
    "solves",
    "submissions",
    "contests",
    "authored_problems",
    "quizzes",
    "courses",
    "active_days",
    "virtual",
    "hosted",
    "posts",
    "editorials",
    "quizzes_authored",
)
LEARNING = {"quizzes", "courses"}
CONTEST = {"contests", "virtual", "rated_live", "top_tenth", "rank", "late_contests"}
RATING = {"increases", "recovery", "peak"}
AUTHOR = {"authored_problems", "practice_peers"}
HOST = {"hosted", "participants"}
WRITING = {"posts", "editorials"}
PRACTICE = (
    LABELS.keys()
    - LEARNING
    - CONTEST
    - RATING
    - HOST
    - WRITING
    - AUTHOR
    - {"quizzes_authored"}
)


def longest_streak(daily):
    runs = groupby(enumerate(daily), lambda item: item[1][0] - item[0])
    return max(([day for _, (day, _) in run] for _, run in runs), key=len, default=[])


def capture_card(key, facts, metrics):
    """Keep positive personal totals. Never copy titles, identifiers or answers."""
    daily = facts.get("coding", {}).get("daily", [])
    problems = facts.get("problems", {})
    learning = facts.get("learning", {})
    contests = facts.get("contests", {})
    values = dict(
        submissions=sum(n for _, n in daily),
        active_days=len(daily),
        solves=problems.get("window_full"),
        attempted=problems.get("attempted"),
        first_try=problems.get("first_try_full"),
        hardest=problems.get("hardest", {}).get("points"),
        tries=problems.get("persistence", {}).get("tries"),
        quizzes=learning.get("quizzes", {}).get("distinct"),
        courses=learning.get("courses", {}).get("count"),
        contests=contests.get("live"),
        virtual=contests.get("virtual"),
        rated_live=contests.get("rated_live"),
    )
    if key == "the_marathoner":
        values["streak"] = len(longest_streak(daily))
    for field in PREFERRED[key]:
        if field in PRACTICE and field not in values:
            values[field] = metrics.get(field)
    if contests and metrics["main_live"] == contests["live"]:
        values.update(
            top_tenth=metrics["top_tenth"],
            late_contests=metrics["late_contests"],
            rank=contests.get("finish", {}).get("rank"),
        )
    if key in ("rising_star", "phoenix_reborn") and facts.get("rating"):
        values["peak"] = max(row["value"] for row in facts["rating"]["results"])
        values.update(increases=metrics["increases"], recovery=metrics["recovery"])
    contributions = facts.get("contributions", {})
    authored = contributions.get("problems", {}).get("authored", {})
    values["authored_problems"] = authored.get("total")
    values["practice_peers"] = metrics["practice_peers"]
    hosts = contributions.get("contests", {})
    values["hosted"] = hosts.get("hosted")
    if hosts and hosts["hosted"] == metrics["public_hosts"]:
        values.update(
            participants=hosts.get("impact", {}).get("participants"),
        )
    for field in WRITING:
        values[field] = contributions.get("writing", {}).get(field)
    values["quizzes_authored"] = metrics["public_quizzes_authored"]
    # Keep at most one spare if access changes after capture.
    chosen = {}
    for field in PREFERRED[key] + FALLBACK:
        value = values.get(field)
        if value and value > 0:
            chosen[field] = int(value)
        if len(chosen) == 3:
            break
    facts["share"] = chosen


def visible_metrics(key, share, facts, sources):
    """Recheck access in the existing bulk projections before sending any values."""
    solving = facts.get("problems", {})
    problems = solving.get("requires", {})
    contests = facts.get("contests", {}).get("requires", {}).get("contest", [])
    contributions = facts.get("contributions", {})

    def public(ids, allowed):
        return bool(ids) and set(ids) <= allowed

    def allowed(field):
        # Plain personal totals remain shareable even for mixed group/course
        # activity. Difficulty, tags, standings and audiences stay restricted.
        if field in LEARNING or field in {"contests", "virtual", "rated_live"}:
            return True
        if field in PRACTICE:
            if field == "hardest":
                return (
                    solving.get("hardest", {}).get("problem_id")
                    in sources.public_problems
                )
            if field == "elite_solves":
                return public(solving.get("elite_problem_ids"), sources.public_problems)
            if field != "hard_families":
                return True
            events = set(problems.get("contest", ()))
            return (
                public(problems.get("problem"), sources.public_problems)
                and events <= sources.public_events.keys()
                and events <= sources.authorized["contest"]
                and not events.intersection(sources.tags_hidden)
            )
        if field in CONTEST:
            return (
                public(contests, sources.public_events.keys())
                and set(contests) <= sources.attendance
            )
        if field in RATING:
            rating = facts.get("rating", {})
            timeline = rating.get("results", []) + (
                [rating["baseline"]] if "baseline" in rating else []
            )
            return public(
                [row["contest_id"] for row in timeline], sources.public_events.keys()
            )
        if field in AUTHOR:
            group = contributions.get("problems", {})
            return sources.credits(group, "problem") and (
                field == "authored_problems"
                or public(group["requires"]["problem"], sources.public_problems)
            )
        if field in HOST:
            group = contributions.get("contests", {})
            return sources.credits(group, "contest") and (
                field == "hosted"
                or public(group["requires"]["contest"], sources.public_events.keys())
            )
        if field in WRITING:
            ids = contributions.get("writing", {}).get("requires", {}).get(field, [])
            return bool(ids) and set(ids) <= sources.authorized[field]
        if field == "quizzes_authored":
            group = contributions.get("quizzes", {})
            return sources.credits(group, "quiz") and public(
                group["requires"]["quiz"], sources.public_quizzes
            )
        return False

    for field in dict.fromkeys(PREFERRED[key] + FALLBACK):
        if field in share and allowed(field):
            yield field, share[field]


def card_rows(key, share, facts, sources):
    rows = []
    for field, value in visible_metrics(key, share, facts, sources):
        rows.append(
            (str(LABELS[field]), str(value) + ("%" if field == "conversion" else ""))
        )
        if len(rows) == 2:
            break
    return rows
