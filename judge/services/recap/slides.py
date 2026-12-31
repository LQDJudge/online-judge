"""Select only presentation values. Snapshot documents never leave the server."""

from collections import Counter
from datetime import date, timedelta

from django.utils.formats import date_format
from django.utils.text import get_text_list
from django.utils.translation import get_language, gettext as _, gettext_lazy, override

from judge.ratings import rating_class, rating_level

from .access import Sources
from .characters import rating_signals
from .highlights import character_highlight
from .context import ICT
from .cards import card_rows, longest_streak
from .editions import poster_metrics
from .presentation import PORTRAITS, SCENES, PASSIVES

TITLES = {
    "algorithm_wizard": gettext_lazy("Algorithm Wizard"),
    "ac_sniper": gettext_lazy("AC Sniper"),
    "dragon_slayer": gettext_lazy("Dragon Slayer"),
    "the_unbreakable": gettext_lazy("The Unbreakable"),
    "ac_machine": gettext_lazy("AC Machine"),
    "full_score_hunter": gettext_lazy("Full Score Hunter"),
    "contest_warrior": gettext_lazy("Contest Warrior"),
    "rising_star": gettext_lazy("Rising Star"),
    "phoenix_reborn": gettext_lazy("Phoenix Reborn"),
    "final_boss": gettext_lazy("Final Boss"),
    "deadline_hunter": gettext_lazy("Deadline Hunter"),
    "the_marathoner": gettext_lazy("The Marathoner"),
    "the_speedrunner": gettext_lazy("The Speedrunner"),
    "night_owl": gettext_lazy("Night Owl"),
    "early_bird": gettext_lazy("Early Bird"),
    "the_explorer": gettext_lazy("The Explorer"),
    "language_master": gettext_lazy("Language Master"),
    "knowledge_seeker": gettext_lazy("Knowledge Seeker"),
    "problem_architect": gettext_lazy("Problem Architect"),
    "contest_director": gettext_lazy("Contest Director"),
    "code_mentor": gettext_lazy("Code Mentor"),
    "new_adventurer": gettext_lazy("New Adventurer"),
    "hidden_gem": gettext_lazy("Hidden Gem"),
}


FIRST_TITLES = {
    "submission": gettext_lazy("The first time you hit Submit this year"),
    "quiz": gettext_lazy("Your first quiz this year"),
    "quiz_created": gettext_lazy("You started the year by creating a quiz"),
    "course": gettext_lazy("You started the year by creating a course"),
    "problem": gettext_lazy("You opened the year as a problem setter"),
    "contest": gettext_lazy("You opened the year as a contest organizer"),
    "posts": gettext_lazy("Your first blog post this year"),
    "editorials": gettext_lazy("Your first editorial this year"),
}
GROUP_ACTIONS = {
    "problem": gettext_lazy("setting problems"),
    "contest": gettext_lazy("hosting contests"),
    "quiz": gettext_lazy("creating quizzes"),
    "posts": gettext_lazy("writing blog posts"),
    "editorials": gettext_lazy("writing editorials"),
}


def group_note(kinds):
    actions = [str(label) for kind, label in GROUP_ACTIONS.items() if kind in kinds]
    if actions:
        return _("You contributed by %(actions)s.") % {
            "actions": get_text_list(actions, _("and"))
        }


def first_title(kind, facts, sources):
    credits = facts.get("contributions", {})
    if kind in ("problem", "contest", "quiz_created"):
        item = "quiz" if kind == "quiz_created" else kind
        if not sources.credits(
            credits.get("quizzes" if item == "quiz" else item + "s", {}), item
        ):
            return _("Where your year began")
    elif kind in ("posts", "editorials"):
        if not sources.allows(credits.get("writing", {}), kind):
            return _("Where your year began")
    elif kind == "quiz":
        # Earlier editions used "quiz" for both creating and taking a quiz.
        if credits.get("quizzes") or not sources.allows(
            facts.get("learning", {}).get("quizzes", {}), "quiz"
        ):
            return _("Where your year began")
    return FIRST_TITLES.get(kind, _("Where your year began"))


def rating_highlight(rating, values):
    previous = values[0] if rating["debut"] else rating.get("prior_peak")
    peak = max(values)
    if previous is not None and peak > previous:
        if rating_level(peak) > rating_level(previous):
            return _("You reached %(rank)s for the first time!") % {
                # rating_name omits Specialist and shifts the higher ranks.
                "rank": rating_class(peak)
                .removeprefix("rate-")
                .replace("-", " ")
                .title()
            }
        return _("%(peak)d is your new personal best!") % {"peak": peak}
    metrics = Counter()
    rating_signals(rating, metrics)
    if metrics["recovery"] >= 75:
        return _("You dropped %(points)d points and earned them all back!") % {
            "points": metrics["recovery"]
        }
    if rating["debut"] and rating["results"][0].get("ended_at"):
        return _("Your first rating came on %(date)s.") % {
            "date": short_date(
                date.fromisoformat(rating["results"][0]["ended_at"][:10])
            )
        }


def short_date(day):
    return date_format(day, "j/n/Y" if get_language().startswith("vi") else "M j, Y")


def select_slides(edition, profile, snapshot):
    facts = snapshot.facts if snapshot else {}
    community = edition.community
    sources = Sources(profile, facts, community)
    slides = []

    def add(topic, title, *rows, choices=(), **extra):
        scene, chapter = SCENES[topic]
        if topic == "farewell" and not snapshot:
            chapter = _("Until Next Year")
        if topic in ("grandmaster", "featured", "announcements"):
            scene = "lqdgate"
        elif topic == "goodbye":
            scene = "colosseum"
        slides.append(
            {
                "topic": topic,
                "title": title,
                "rows": [row for row in rows if row],
                "choices": choices,
                "scene": scene,
                "chapter": chapter,
                **extra,
            }
        )

    year = edition.year
    last = (edition.cutoff_at.astimezone(ICT) - timedelta(microseconds=1)).date()
    if snapshot:
        joined = date.fromisoformat(facts["joined"])
        months = (
            (last.year - joined.year) * 12
            + last.month
            - joined.month
            - (last.day < joined.day)
        )
        tenure = None
        if months >= 12:
            years = months // 12
            tenure = (
                _("A whole year together on LQDOJ!")
                if years == 1
                else _("%(years)d years together on LQDOJ already!") % {"years": years}
            )
        elif months > 0:
            tenure = (
                _("It’s been a month since you joined us!")
                if months == 1
                else _("It’s been %(months)d months since you joined us!")
                % {"months": months}
            )
        add(
            "welcome",
            _("Look how far you’ve come"),
            ("LQDOJ", year),
            tenure=tenure,
        )
        first = facts["first_action"]
        problem_id = first.get("problem_id")
        problem = (
            sources.problems.get(problem_id)
            if problem_id in sources.public_problems
            else None
        )
        add(
            "first",
            first_title(first["kind"], facts, sources),
            (
                _("Date"),
                short_date(date.fromisoformat(first["at"][:10])),
            ),
            first_problem=problem,
        )
    else:
        add("welcome", _("Our year together on LQDOJ"), ("LQDOJ", year))
    slides[0]["cutoff"] = _("Through %(date)s") % {"date": short_date(last)}
    if "coding" in facts:
        coding_slides(add, year, facts["coding"], last)
    problems = facts.get("problems", {})
    if sources.allows(problems, "problem"):
        problem_slides(add, problems, sources)
    contests = facts.get("contests", {})
    if contests and set(contests["requires"]["contest"]) <= sources.attendance:
        add(
            "contests",
            _("When the clock started ticking"),
            (_("Live contests"), contests["live"]),
            (_("Rated contests"), contests["rated_live"]),
            (_("Virtual contests"), contests["virtual"]),
        )
        finish = contests.get("finish")
        if (
            finish
            and finish["contest_id"] in sources.public_events
            and finish["contest_id"] in sources.authorized["contest"]
        ):
            add(
                "finish",
                _("Your best finish"),
                (
                    sources.public_events[finish["contest_id"]][0],
                    "%d / %d" % (finish["rank"], finish["field_size"]),
                ),
                contest_key=sources.public_events[finish["contest_id"]][1],
            )
    rating = facts.get("rating")
    if rating:
        series = ([rating["baseline"]] if not rating["debut"] else []) + rating[
            "results"
        ]
        if all(item["contest_id"] in sources.public_events for item in series):
            values = [item["value"] for item in series]
            add(
                "rating",
                _("Your rating journey"),
                (
                    _("First rating") if rating["debut"] else _("Starting rating"),
                    values[0],
                ),
                (_("Latest rating"), values[-1]) if len(values) > 1 else None,
                (
                    (_("Rating change"), "%+d" % (values[-1] - values[0]))
                    if len(values) > 1
                    else None
                ),
                (
                    (_("Peak this year"), max(r["value"] for r in rating["results"]))
                    if len(rating["results"]) > 1
                    else None
                ),
                series=values,
                note=rating_highlight(rating, values),
            )

    learning = facts.get("learning", {})
    courses = learning.get("courses", {})
    if sources.allows(courses, "course"):
        add(
            "courses",
            _("What you explored this year"),
            (_("Courses you worked on"), courses["count"]),
        )
    quizzes = learning.get("quizzes", {})
    if sources.allows(quizzes, "quiz"):
        retry = learning.get("retry", {})
        quiz = None
        if sources.allows(retry, "quiz") and retry["active_dates"] >= 2:
            quiz = sources.quizzes.get(retry["quiz_id"])
        add(
            "quizzes",
            _("Time for a quiz!"),
            (_("Quizzes completed"), quizzes["distinct"]),
            (_("Attempts"), quizzes["attempts"]),
            quiz=quiz,
            days=retry["active_dates"] if quiz else None,
            caption=_("You gave %(quiz)s a go on %(days)d different days."),
        )
    if "contributions" in facts:
        creator_slides(add, facts["contributions"], sources)
    activity = community["activity"]
    add(
        "community",
        _("What we did together"),
        (_("Submissions"), activity["submissions"]),
        (_("Public problems"), activity["dated_problems"]),
        (_("Problem authors"), activity["problem_authors"]),
    )
    if "rated" in community:
        rated = community["rated"]
        add(
            "rated",
            _("Rated contests"),
            (_("Contests"), rated["events"]),
            (_("Rated participants"), rated["recipients"]),
            (_("Contest authors"), rated["authors"]),
        )
    if community.get("first_gm_by_month"):
        total = sum(n for _, n in community["first_gm_by_month"])
        add(
            "grandmaster",
            _("New Grandmasters of 2026"),
            (_("New Grandmasters"), total),
            honors=sources.grandmasters,
        )
    featured = community.get("featured", {})
    if featured.get("contest_id") in sources.public_events:
        event = featured["contest_id"]
        participated = any(
            r["contest_id"] == event for r in (rating or {}).get("results", [])
        )
        add(
            "featured",
            _("Teachers’ Day Contest"),
            (_("Rated participants"), featured["recipients"]),
            contest_key=(
                sources.public_events[event][1]
                if not snapshot or event in sources.authorized["contest"]
                else None
            ),
            thanks=(
                _(
                    "You were one of them! To our teachers, thank you for being by our side as we learned to code!"
                )
                if participated
                else _(
                    "To our teachers, thank you for being by our side as we learned to code!"
                )
            ),
        )
    if sources.announcements:
        add(
            "announcements",
            _("New courses we announced this year"),
            courses=[
                (short_date(at.astimezone(ICT).date()), label, slug)
                for at, label, slug in sources.announcements
            ],
        )
    goodbye = community.get("goodbye", {})
    if goodbye.get("contest_id") in sources.public_events:
        event = goodbye["contest_id"]
        add(
            "goodbye",
            _("One last contest together in 2026"),
            (_("Goodbye 2026 participants"), goodbye["participants"]),
            (_("Submissions"), goodbye["submissions"]),
            (_("Accepted submissions"), goodbye["accepted"]),
            contest_key=(
                sources.public_events[event][1]
                if not snapshot or event in sources.authorized["contest"]
                else None
            ),
        )
    if "milestone" in community:
        add(
            "milestone",
            _("Together, we hit 10 million submissions!"),
            (_("Submission number"), community["milestone"]["number"]),
        )
    card = None
    if snapshot:
        key = snapshot.character_key
        title = str(TITLES[key])
        with override("en" if get_language().startswith("vi") else "vi"):
            second = str(TITLES[key])
        ability, passive = PASSIVES[key]
        card = {
            "title": title,
            "second": second,
            "ability": _("Passive · %(ability)s") % {"ability": ability},
            "passive": str(passive),
            "stats": card_rows(key, poster_metrics(facts, key), facts, sources),
        }
        if sources.card_username:
            card["username"] = sources.card_username
        add(
            "character",
            _("Your coding personality"),
            portrait=PORTRAITS[key],
            note=character_highlight(key, facts, sources, slides),
            card=card,
        )
    add("farewell", _("See you in the new year!"), card=card)
    return slides


def coding_slides(add, year, coding, last):
    daily = coding["daily"]
    total = sum(n for day, n in daily)
    if total > 1:
        add("submissions", _("One submission at a time"), (_("Submissions"), total))
    if len(daily) >= 3:
        add(
            "days",
            _("The days you made time to code"),
            (_("Active days"), len(daily)),
            series=daily,
            year=year,
            through=last.timetuple().tm_yday,
        )
    months = Counter()
    for day, n in daily:
        months[(date(year, 1, 1) + timedelta(days=day - 1)).month] += n
    if len(months) >= 2:
        leaders = months.most_common(2)
        choices = []
        if leaders[0][1] > leaders[1][1]:
            choices = [
                date_format(date(year, m, 1), "F")
                for m in sorted(m for m, _count in months.most_common(3))
            ]
        add(
            "months",
            (
                _("Can you guess your busiest month?")
                if choices
                else _("Your busiest months")
            ),
            *[(date_format(date(year, m, 1), "F"), n) for m, n in months.most_common()],
            choices=choices,
            series=[months[m] for m in range(1, 13)],
        )
    longest = longest_streak(daily)
    if len(longest) >= 3:
        start = date(year, 1, 1) + timedelta(days=longest[0] - 1)
        end = start + timedelta(days=len(longest) - 1)
        add(
            "streak",
            _("Your longest streak"),
            (_("Consecutive days"), len(longest)),
            dates=(short_date(start), short_date(end)),
        )
    languages = coding["languages"]
    if sum(languages.values()) >= 3 or len(languages) >= 2:
        known = sum(languages.values())
        lead = max(languages.values())
        note = None
        if known == total and total >= 10 and 0.5 < lead / total < 0.995:
            note = _("You used %(language)s for %(percent)d%% of your submissions.") % {
                "language": max(languages, key=languages.get),
                "percent": round(100 * lead / total),
            }
        add(
            "languages",
            _("The languages you wrote in"),
            *sorted(languages.items(), key=lambda pair: (-pair[1], pair[0])),
            note=note,
        )
    periods = coding["periods"]
    best = max(d for d, n in periods)
    if best >= 3:
        labels = [_("Morning"), _("Afternoon"), _("Evening"), _("Night")]
        leaders = [i for i, (days, _) in enumerate(periods) if days == best]
        add(
            "period",
            _("Your favorite time to code"),
            *[(labels[i], best) for i in leaders],
            series=[5 + 6 * i for i in leaders],
        )


def problem_slides(add, p, sources):
    first = p["first_try_full"]
    add(
        "problems",
        _("Every solve starts with a try"),
        (_("Problems attempted"), p["attempted"]),
        (_("Problems solved"), p["window_full"]) if p["window_full"] else None,
        (_("First-time solves"), p["new_full"]) if p["new_full"] else None,
        (_("Solved on the first try"), first) if 0 < first < 3 else None,
    )
    tags = p.get("top_tags", [])
    if (
        tags
        and not sources.tags_hidden.intersection(p["requires"].get("contest", []))
        and all(i in sources.tags for i, n in tags)
    ):
        add(
            "tags",
            _("Topics you kept coming back to"),
            *[(sources.tags[i], n) for i, n in tags],
        )
    hard = p.get("hardest")
    if (
        hard
        and hard["comparable"] >= 3
        and hard.get("problem_id") in sources.public_problems
    ):
        name, code = sources.problems[hard["problem_id"]]
        add(
            "hardest",
            _("Your highest-rated solve"),
            (
                name,
                _("%(points)d points") % {"points": hard["points"]},
            ),
            problem_code=code,
        )
    tough = p.get("persistence", {})
    back = p.get("return", {})
    same = back and tough.get("problem_id") == back["problem_id"]
    if tough and tough["problem_id"] in sources.public_problems:
        name, code = sources.problems[tough["problem_id"]]
        add(
            "persistence",
            _("You kept going"),
            (name, tough["tries"]),
            (
                _("Verdicts"),
                " → ".join("#%d %s" % (i, v) for i, v in tough["verdicts"]),
            ),
            (
                (
                    _("First attempt without full credit"),
                    short_date(date.fromisoformat(back["missed_on"])),
                )
                if same
                else None
            ),
            (
                _("Solved on"),
                short_date(date.fromisoformat(tough["solved_on"])),
            ),
            verdicts=tough["verdicts"],
            problem_code=code,
            caption=_(
                "It took %(tries)s tries, but you got full marks on %(problem)s!"
            ),
        )
    if back and not same and back["problem_id"] in sources.public_problems:
        missed = date.fromisoformat(back["missed_on"])
        solved = date.fromisoformat(back["solved_on"])
        name, code = sources.problems[back["problem_id"]]
        add(
            "return",
            _("A comeback worth remembering"),
            (name, _("%(days)d days later") % {"days": (solved - missed).days}),
            problem_code=code,
            caption=_(
                "On %(start)s, you gave %(problem)s a try. On %(end)s, you came back and solved it!"
            ),
            start=short_date(missed),
            end=short_date(solved),
        )
    if first >= 3:
        add("first-try", _("One-Punch AC"), (_("Solved on the first try"), first))


def creator_slides(add, data, sources):
    problems = data.get("problems", {})
    if sources.credits(problems, "problem"):
        authored = problems.get("authored", {})
        add(
            "authored",
            _("When you became the problem setter"),
            (_("Problems authored"), authored["total"]) if authored else None,
            (
                (_("Site-wide problems"), authored["site"])
                if authored and authored["site"] != authored["total"]
                else None
            ),
            *impact_rows(problems),
        )
    events = data.get("contests", {})
    if sources.credits(events, "contest"):
        add(
            "hosted",
            _("The contests you brought to life"),
            (_("Contests"), events["hosted"]),
            (_("Rated contests"), events["rated_main"]),
            *impact_rows(events),
        )
    quizzes = data.get("quizzes", {})
    rows = []
    if sources.credits(quizzes, "quiz"):
        rows.append((_("Quizzes you created"), quizzes["authored"]))
    writing = data.get("writing", {})
    if writing and sources.allows(
        writing, "posts" if writing["posts"] else "editorials"
    ):
        if writing["posts"]:
            rows.append((_("Blog posts"), writing["posts"]))
        if writing["editorials"]:
            rows.append((_("Editorials"), writing["editorials"]))
    if rows:
        add("writing", _("Sharing what you know"), *rows)
    groups = data.get("groups", {})
    if (
        sources.allows(groups, "organization")
        and all(
            sources.credits(item, kind)
            for item, kind in (
                (problems, "problem"),
                (events, "contest"),
                (quizzes, "quiz"),
            )
            if item
        )
        and (
            not writing
            or sources.allows(writing, "posts" if writing["posts"] else "editorials")
        )
    ):
        add(
            "groups",
            _("Your communities"),
            (_("group") if groups["count"] == 1 else _("groups"), groups["count"]),
            note=group_note(groups.get("types", [])),
        )


def impact_rows(data):
    if "impact" in data:
        impact = data["impact"]
        yield (_("Participants"), impact["participants"])
        yield (_("Submissions"), impact["submissions"])
        if "solved_by" in impact:
            yield (_("People who solved them"), impact["solved_by"])
