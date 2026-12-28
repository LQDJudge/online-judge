"""Reconcile ordinary test-case validations with the bridge's in-memory queue."""

from datetime import timedelta

from django.db import transaction

QUEUE_TIMEOUT = timedelta(minutes=15)


def fail_interrupted_validations():
    from judge.models import ProblemValidation

    # On startup the old process's queue and judge connections are gone.
    return ProblemValidation.objects.filter(status__in=("P", "V")).update(
        status="E", error="Validation interrupted by a bridge restart. Please retry."
    )


@transaction.atomic
def reset_validation(identity):
    """Discard partial output before the replacement judge starts at case one."""
    from judge.models import ProblemValidation

    row = (
        ProblemValidation.objects.select_for_update()
        .filter(validate_id=identity, status__in=("P", "V"))
        .first()
    )
    if row is not None:
        row.results.all().delete()
        ProblemValidation.objects.filter(pk=row.pk).update(
            status="P", total_cases=0, passed=None, failed_count=0, error=""
        )
    return row is not None


def pending_validations(requests, now):
    """Return the IDs still eligible for dispatch, never modifying running jobs."""
    from judge.models import ProblemValidation

    pending = ProblemValidation.objects.filter(status="P", validate_id__in=requests)
    eligible = set()
    expired = []
    changed = []
    for identity, code, created in pending.values_list(
        "validate_id", "problem__code", "date"
    ):
        item = requests[identity]
        if code != item.problem_id:
            changed.append(identity)
        elif (item.retry_at or created) <= now - QUEUE_TIMEOUT:
            expired.append(identity)
        else:
            eligible.add(identity)

    if changed:
        pending.filter(validate_id__in=changed).update(
            status="E", error="Problem code changed while waiting. Please retry."
        )
    if expired:
        pending.filter(validate_id__in=expired).update(
            status="E",
            error="No eligible judge became available within 15 minutes. Please retry.",
        )
    return eligible
