from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import connection
from django.utils.html import format_html
from django.utils.translation import gettext_lazy

from judge.contest_format.base import MAX_FORMAT_BONUS_POINTS, MAX_PENALTY_MINUTES
from judge.contest_format.default import DefaultContestFormat
from judge.contest_format.registry import register_contest_format
from judge.timezone import from_database_time, to_database_time
from judge.utils.points import format_points
from judge.utils.timedelta import nice_repr


@register_contest_format("ecoo")
class ECOOContestFormat(DefaultContestFormat):
    name = gettext_lazy("ECOO")
    config_defaults = {"cumtime": False, "first_ac_bonus": 10, "time_bonus": 5}
    config_validators = {
        "cumtime": lambda x: True,
        "first_ac_bonus": lambda x: 0 <= x <= MAX_FORMAT_BONUS_POINTS,
        "time_bonus": lambda x: 0 <= x <= MAX_PENALTY_MINUTES,
    }
    """
        cumtime: Specify True if cumulative time is to be used in breaking ties. Defaults to False.
        first_ac_bonus: The number of points to award if a solution gets AC on its first non-IE/CE run. Defaults to 10.
        time_bonus: Number of minutes to award an extra point for submitting before the contest end.
                    Specify 0 to disable. Defaults to 5.
    """

    @classmethod
    def validate(cls, config):
        if config is None:
            return

        if not isinstance(config, dict):
            raise ValidationError(
                "ECOO-styled contest expects no config or dict as config"
            )

        for key, value in config.items():
            if key not in cls.config_defaults:
                raise ValidationError('unknown config key "%s"' % key)
            if not isinstance(value, type(cls.config_defaults[key])):
                raise ValidationError('invalid type for config key "%s"' % key)
            if not cls.config_validators[key](value):
                raise ValidationError(
                    'invalid value "%s" for config key "%s"' % (value, key)
                )

    def __init__(self, contest, config):
        self.config = self.config_defaults.copy()
        self.config.update(config or {})
        self.contest = contest

    def gather_results(self, participation):
        format_data = {}

        frozen_time = self.contest.end_time
        if self.contest.freeze_after:
            frozen_time = participation.start + self.contest.freeze_after

        with connection.cursor() as cursor:
            cursor.execute(
                """
            SELECT (
                SELECT MAX(ccs.points)
                    FROM judge_contestsubmission ccs LEFT OUTER JOIN
                         judge_submission csub ON (csub.id = ccs.submission_id)
                    WHERE ccs.problem_id = cp.id AND ccs.participation_id = %s AND csub.date = MAX(sub.date)
            ) AS `score`, MAX(sub.date) AS `time`, cp.id AS `prob`, (
                SELECT COUNT(ccs.id)
                    FROM judge_contestsubmission ccs LEFT OUTER JOIN
                         judge_submission csub ON (csub.id = ccs.submission_id)
                    WHERE ccs.problem_id = cp.id AND ccs.participation_id = %s AND csub.result NOT IN ('IE', 'CE')
            ) AS `subs`, cp.points AS `max_score`
                FROM judge_contestproblem cp INNER JOIN
                     judge_contestsubmission cs ON (cs.problem_id = cp.id AND cs.participation_id = %s) LEFT OUTER JOIN
                     judge_submission sub ON (sub.id = cs.submission_id)
                WHERE sub.date < %s
                GROUP BY cp.id
            """,
                (
                    participation.id,
                    participation.id,
                    participation.id,
                    to_database_time(frozen_time),
                ),
            )

            for score, time, prob, subs, max_score in cursor.fetchall():
                time = from_database_time(time)
                dt = (time - participation.start).total_seconds()

                bonus = 0
                if score > 0:
                    # First AC bonus
                    if subs == 1 and score == max_score:
                        bonus += self.config["first_ac_bonus"]
                    # Time bonus
                    if self.config["time_bonus"]:
                        bonus += (
                            (participation.end_time - time).total_seconds()
                            // 60
                            // self.config["time_bonus"]
                        )

                format_data[str(prob)] = {"time": dt, "points": score, "bonus": bonus}

        return format_data

    def compute_score(self, format_data, entries=None):
        score = 0
        for key, entry in format_data.items():
            if entries is not None and key not in entries:
                continue
            score += entry.get("points", 0)
            score += entry.get("bonus", 0)
        return max(score, 0)

    def compute_cumtime(self, format_data, entries=None):
        if not self.config.get("cumtime"):
            return 0
        cumtime = 0
        for key, entry in format_data.items():
            if entries is not None and key not in entries:
                continue
            cumtime += entry.get("time", 0)
        return cumtime

    def display_user_problem(self, participation, contest_problem, show_final=False):
        if contest_problem.quiz_id:
            format_key = f"quiz_{contest_problem.id}"
        else:
            format_key = str(contest_problem.id)
        format_data = (participation.format_data or {}).get(format_key)
        if format_data:
            bonus = (
                format_html(
                    "<small> +{bonus}</small>",
                    bonus=format_points(
                        format_data["bonus"], self.contest.points_precision
                    ),
                )
                if format_data.get("bonus")
                else ""
            )
            return self.display_problem_cell(
                participation,
                contest_problem,
                format_data,
                points=format_points(
                    format_data["points"], self.contest.points_precision
                ),
                extra=bonus,
                time=nice_repr(
                    timedelta(seconds=format_data["time"]), "noday-no-seconds"
                ),
                time_seconds=int(format_data["time"]),
            )
        else:
            return self.display_empty_cell(contest_problem)
