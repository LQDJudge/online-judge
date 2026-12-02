"""Judging budgets and audited human approvals, never model-provided approvals."""

import json
from urllib.parse import urlencode

from django.conf import settings
from django.urls import reverse

from agent.models import AgentEvent

APPROVAL_KIND = "judging_budget_approval"


def judging_budget(run, code, time_limit, case_count):
    default_limit = settings.DMOJ_PROBLEM_MAX_TOTAL_TIME_LIMIT
    approval = (
        AgentEvent.objects.filter(
            run__goal_id=run.goal_id, kind=APPROVAL_KIND, message_key=code
        )
        .order_by("-id")
        .first()
    )
    approved_limit = default_limit
    reason = ""
    if approval:
        record = json.loads(approval.content)
        if record.get("approved_by") == run.goal.owner_id:
            approved_limit = max(default_limit, record["total_seconds"])
            reason = record["reason"]
    total = float(time_limit) * case_count
    return {
        "code": code,
        "time_limit": time_limit,
        "case_count": case_count,
        "total_seconds": total,
        "default_limit_seconds": default_limit,
        "approved_limit_seconds": approved_limit,
        "approval_reason": reason,
        "requires_approval": total > approved_limit,
        "approval_url": reverse("agent:judging_budget", args=[run.goal_id])
        + "?"
        + urlencode({"code": code, "time_limit": time_limit, "case_count": case_count}),
    }
