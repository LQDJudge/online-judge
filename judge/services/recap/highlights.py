"""Personal reveal copy. Only the separate card payload goes into the PNG."""

from django.utils.translation import gettext as _, gettext_lazy

from .cards import visible_metrics

# Use verified card metrics when available. The private story can also refer
# to learning and creation slides that passed their own access checks.
HIGHLIGHTS = {
    "algorithm_wizard": (
        "hard_families",
        gettext_lazy(
            "You used %(n)d algorithm families to solve problems worth 1,800 points or more."
        ),
    ),
    "ac_sniper": (
        "first_try",
        gettext_lazy("You nailed %(n)d problems on your very first try."),
    ),
    "dragon_slayer": (
        "elite_solves",
        gettext_lazy("You took down %(n)d problems worth at least 2,800 points each."),
    ),
    "the_unbreakable": (
        "persistent_solves",
        gettext_lazy("You solved %(n)d problems that took five tries or more."),
    ),
    "ac_machine": (
        "new_full",
        gettext_lazy("You added %(n)d new solves to your collection."),
    ),
    "full_score_hunter": (
        "converted",
        gettext_lazy("You turned partial credit into full marks on %(n)d problems."),
    ),
    "contest_warrior": (
        "contests",
        gettext_lazy("You competed live in %(n)d contests this year."),
    ),
    "rising_star": (
        "increases",
        gettext_lazy(
            "Your rating went up %(n)d times on the way to your best finish this year."
        ),
    ),
    "phoenix_reborn": (
        "recovery",
        gettext_lazy("You bounced back from a %(n)d-point drop."),
    ),
    "final_boss": (
        "top_tenth",
        gettext_lazy("You finished in the top 10%% in %(n)d contests."),
    ),
    "deadline_hunter": (
        "late_contests",
        gettext_lazy("You squeezed in a last-minute AC in %(n)d contests."),
    ),
    "the_marathoner": (
        "active_days",
        gettext_lazy("You made time to code on %(n)d different days."),
    ),
    "the_speedrunner": (
        "best_day",
        gettext_lazy("On your best day, you solved %(n)d new problems."),
    ),
    "night_owl": ("nights", gettext_lazy("You stayed up coding on %(n)d nights.")),
    "early_bird": (
        "mornings",
        gettext_lazy("You were already coding before 8 AM on %(n)d mornings."),
    ),
    "language_master": (
        "solve_languages",
        gettext_lazy("You solved problems in %(n)d programming languages."),
    ),
    "problem_architect": (
        "authored_problems",
        gettext_lazy("You helped create %(n)d problems for others to tackle."),
    ),
    "contest_director": (
        "hosted",
        gettext_lazy("You brought competitors together for %(n)d contests."),
    ),
}


def character_highlight(key, facts, sources, slides):
    topics = {s["topic"]: s for s in slides}
    if key == "knowledge_seeker":
        learning = facts.get("learning", {})
        if "courses" in topics and "quizzes" in topics:
            return _(
                "Courses studied · %(courses)d   Quizzes completed · %(quizzes)d"
            ) % {
                "courses": learning["courses"]["count"],
                "quizzes": learning["quizzes"]["distinct"],
            }
        if "quizzes" in topics and learning["quizzes"]["distinct"] > 1:
            return _("You put your knowledge to the test with %(n)d quizzes.") % {
                "n": learning["quizzes"]["distinct"]
            }
        if "courses" in topics:
            return _("Courses studied · %(courses)d") % {
                "courses": learning["courses"]["count"]
            }
    if key == "the_explorer":
        # Only name areas actually visible in this recap.
        areas = [
            title
            for topic, title in (
                ("problems", _("Problem solving")),
                ("contests", _("Contests")),
                ("courses", _("Courses")),
                ("quizzes", _("Quizzes")),
                ("authored", _("Problem setting")),
                ("hosted", _("Contest hosting")),
                ("writing", _("Sharing what you know")),
            )
            if topic in topics
        ]
        if len(areas) >= 3:
            return " · ".join(areas[:3])
    if key == "code_mentor" and "writing" in topics:
        return " · ".join(
            f"{label} × {value}" for label, value in topics["writing"]["rows"]
        )
    if key in ("new_adventurer", "hidden_gem"):
        return _("Your year on LQDOJ began on %(date)s.") % {
            "date": topics["first"]["rows"][0][1]
        }
    if key not in HIGHLIGHTS:
        return None
    field, line = HIGHLIGHTS[key]
    values = dict(visible_metrics(key, facts["share"], facts, sources))
    if key == "problem_architect" and "authored" in topics:
        values[field] = (
            facts["contributions"]["problems"].get("authored", {}).get("total")
        )
    if key == "contest_director" and "hosted" in topics:
        values[field] = facts["contributions"]["contests"]["hosted"]
    if key == "contest_warrior" and "contests" in topics:
        values[field] = facts["contests"]["live"]
    if key == "the_marathoner" and "coding" in facts:
        values[field] = len(facts["coding"]["daily"])
    if (
        key in ("night_owl", "early_bird")
        and facts.get("evidence", {}).get("metric") == field
    ):
        values[field] = facts["evidence"]["value"]
    if values.get(field):
        return line % {"n": values[field]}
