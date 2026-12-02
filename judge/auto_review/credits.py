"""Shared author credits, replenished lazily from settled review history."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models.functions import Coalesce
from django.utils import timezone

from judge.models import ContestReviewRun, Problem, ProblemReviewRun

CREDIT_LIMIT = 3
REFILL_INTERVAL = timedelta(hours=24)


@dataclass(frozen=True)
class ReviewCredits:
    remaining: int
    next_refill_at: datetime | None


def balance_from_charges(charges, *, now=None):
    """Replay charges; the refill clock stops at the cap and restarts on spending.

    Use settlement times, so an unfinished/free review cannot start a refill.
    Replaying existing history also restores credits for old exhausted objects;
    no backfill, stored balance, or periodic task is needed.
    """
    now = now if now is not None else timezone.now()
    remaining, next_refill = CREDIT_LIMIT, None
    for charged_at in sorted(charges):
        if next_refill is not None and charged_at >= next_refill:
            restored = (charged_at - next_refill) // REFILL_INTERVAL + 1
            remaining = min(CREDIT_LIMIT, remaining + restored)
            next_refill = (
                None
                if remaining == CREDIT_LIMIT
                else next_refill + restored * REFILL_INTERVAL
            )
        remaining = max(0, remaining - 1)
        if next_refill is None:
            next_refill = charged_at + REFILL_INTERVAL
    if next_refill is not None and now >= next_refill:
        restored = (now - next_refill) // REFILL_INTERVAL + 1
        remaining = min(CREDIT_LIMIT, remaining + restored)
        next_refill = (
            None
            if remaining == CREDIT_LIMIT
            else next_refill + restored * REFILL_INTERVAL
        )
    return ReviewCredits(remaining, next_refill)


def credit_balance(obj):
    model, field = (
        (ProblemReviewRun, "problem")
        if isinstance(obj, Problem)
        else (ContestReviewRun, "contest")
    )
    charges = (
        model.objects.filter(
            **{field: obj}, trigger_is_superuser=False, credit_consumed=True
        )
        .order_by()
        .values_list(Coalesce("finished_at", "started_at"), flat=True)
    )
    return balance_from_charges(charges)


def remaining_credits(obj):
    return credit_balance(obj).remaining
