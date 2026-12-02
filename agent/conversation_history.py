"""Serialize transcript writes with conversation deletion."""

from django.db import transaction

from agent.models import AgentEvent, AgentGoal


def record_event(run, **values):
    with transaction.atomic():
        goal = AgentGoal.objects.select_for_update().only("state").get(id=run.goal_id)
        if goal.state == "deleted":
            return None
        return AgentEvent.objects.create(run=run, **values)
