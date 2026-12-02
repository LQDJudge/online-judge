"""Human actions sharing the same draft permissions as agent tools."""

import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from agent.models import AgentGoal, AgentRun
from agent.tools import invoke_tool, unchanged_problem


def select_contest(goal_id, arguments):
    with transaction.atomic():
        goal = (
            AgentGoal.objects.select_for_update()
            .select_related("owner")
            .get(id=goal_id)
        )
        if goal.runs.filter(status__in=("queued", "running")).exists():
            raise ValueError(
                _("Wait for the current run before selecting contest problems")
            )
        run = AgentRun.objects.create(
            goal=goal,
            status="running",
            prompt="Human contest selection",
            model=goal.model,
            review_model=goal.review_model,
            organization_id_snapshot=goal.organization_id,
            purpose="selection",
            started_at=timezone.now(),
            expires_at=timezone.now() + timedelta(seconds=60),
        )
        result = invoke_tool(run.id, "save_contest", arguments, uuid.uuid4().hex)
        run.status, run.finished_at = "succeeded", timezone.now()
        run.save(update_fields=["status", "finished_at"])
        return result


def accept_draft(draft):
    if draft.kind == "problem":
        if not draft.ready_revision or draft.ready_revision != draft.revision:
            raise ValueError(_("The problem must pass verification before acceptance"))
        unchanged_problem(draft)
    draft.accepted_at = timezone.now()
    draft.save(update_fields=["accepted_at"])
