"""Language-independent ordering, chapter artwork and localized character lines."""

from django.utils.translation import gettext_lazy as _

CHAPTERS = (
    ("mix-1", _("The first spark"), "welcome first"),
    (
        "mix-2",
        _("Your coding rhythm"),
        "submissions days months streak languages period",
    ),
    (
        "skymaze",
        _("Problem solving"),
        "problems tags hardest persistence return first-try",
    ),
    ("colosseum", _("Contests"), "contests finish rating"),
    ("mix-5", _("A little time to learn"), "courses quizzes"),
    ("mix-6", _("The mark you made"), "authored hosted writing groups"),
    (
        "danang",
        _("Our year together"),
        "community rated grandmaster featured announcements goodbye milestone",
    ),
    ("mix-8", _("The final reveal"), "character farewell"),
)
SCENES = {
    topic: (scene, title)
    for scene, title, topics in CHAPTERS
    for topic in topics.split()
}

PASSIVES = {
    "algorithm_wizard": (_("Endless Spellbook"), _("A spell for every problem.")),
    "ac_sniper": (_("Bullseye"), _("One shot. One AC.")),
    "dragon_slayer": (
        _("Giant Slayer"),
        _("The bigger the challenge, the harder you hit."),
    ),
    "the_unbreakable": (_("Iron Will"), _("Another WA? Time for another try.")),
    "ac_machine": (_("Perpetual Motion"), _("Another AC! What’s next?")),
    "full_score_hunter": (
        _("Clean Sweep"),
        _("Even the last point is worth coming back for."),
    ),
    "contest_warrior": (_("Call to Battle"), _("A new contest? Count me in!")),
    "rising_star": (_("Momentum"), _("Today’s record is tomorrow’s starting line.")),
    "phoenix_reborn": (
        _("Rise from the Ashes"),
        _("A dip in rating set the stage for a comeback."),
    ),
    "final_boss": (_("Boss Mode"), _("Your name keeps turning up near the top.")),
    "deadline_hunter": (_("Clutch Time"), _("A few seconds can change everything.")),
    "the_marathoner": (_("Steady Stride"), _("One day at a time, the miles add up.")),
    "the_speedrunner": (
        _("Overdrive"),
        _("Once you hit your stride, the ACs roll in."),
    ),
    "night_owl": (_("Night Vision"), _("The city lights up, and so does your editor.")),
    "early_bird": (_("First Light"), _("You start the day with a submission.")),
    "the_explorer": (
        _("Uncharted Territory"),
        _("There’s always more of LQDOJ to explore."),
    ),
    "language_master": (_("Quick Switch"), _("Different language, same AC.")),
    "knowledge_seeker": (
        _("Endless Curiosity"),
        _("The more you learn, the more you want to know."),
    ),
    "problem_architect": (
        _("Blueprint"),
        _("Your ideas become someone’s next challenge."),
    ),
    "contest_director": (
        _("Opening Cue"),
        _("You give the cue and the coding begins."),
    ),
    "code_mentor": (
        _("Guiding Light"),
        _("Your explanations light the way for others."),
    ),
    "new_adventurer": (_("First Steps"), _("Your LQDOJ adventure has just begun.")),
    "hidden_gem": (_("Inner Spark"), _("Some gems shine quietly.")),
}

PORTRAITS = {
    "algorithm_wizard": "fox",
    "ac_sniper": "eagle",
    "dragon_slayer": "lion",
    "the_unbreakable": "polar-bear",
    "ac_machine": "robot",
    "full_score_hunter": "raccoon",
    "contest_warrior": "wolf",
    "rising_star": "rabbit",
    "phoenix_reborn": "phoenix",
    "final_boss": "dragon",
    "deadline_hunter": "lynx",
    "the_marathoner": "husky",
    "the_speedrunner": "cheetah",
    "night_owl": "owl",
    "early_bird": "songbird",
    "the_explorer": "cat",
    "language_master": "red-panda",
    "knowledge_seeker": "otter",
    "problem_architect": "beaver",
    "contest_director": "penguin",
    "code_mentor": "bear",
    "new_adventurer": "corgi",
    "hidden_gem": "amethyst",
}
