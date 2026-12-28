"""Work understood by the bridge. Each job carries its complete retry payload."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class SubmissionItem:
    id: int
    problem_id: str
    language: str
    source: str
    judge_id: str | None
    user_id: int | None
    is_user_tier: bool

    def supports(self, judge):
        return judge.can_judge(self.problem_id, self.language, self.judge_id)

    def dispatch(self, judge):
        judge.submit(self.id, self.problem_id, self.language, self.source)


@dataclass(frozen=True)
class ValidateItem:
    id: str
    problem_id: str
    retry_at: datetime | None = None

    def supports(self, judge):
        return self.problem_id in judge.problems

    def dispatch(self, judge):
        judge.submit_validate(self.id, self.problem_id)


@dataclass(frozen=True)
class StatisticsItem:
    id: str
    problem_id: str
    protocol: int
    request: dict

    def supports(self, judge):
        return (
            self.problem_id in judge.problems
            and getattr(judge, "statistics_protocol", 0) >= self.protocol
        )

    def dispatch(self, judge):
        judge.submit_statistics(self.id, self.problem_id, self.request)
