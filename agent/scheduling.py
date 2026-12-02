from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext as _

from agent.model_settings import validate_options
from agent.import_cache import latest_import_run_id
from agent.models import AgentCoordinator, AgentGoal, AgentRun
from llm_service.config import CHATBOT_SUPPORTED_MODELS

ACTIVE_RUNS = ("queued", "running")


def next_daily(goal, now=None):
    now = now or timezone.now()
    zone = ZoneInfo(goal.timezone_name)
    local = now.astimezone(zone)
    candidate = datetime.combine(local.date(), goal.daily_time, tzinfo=zone)
    if candidate <= local:
        candidate += timedelta(days=1)
    # Round-trip resolves nonexistent wall times at DST transitions.
    return candidate.astimezone(timezone.get_default_timezone())


def make_run(goal_id, message="", purpose=None):
    if not settings.AGENT_ENABLED:
        raise ValueError(
            _("Agent is disabled; configure its dedicated Docker worker first")
        )
    with transaction.atomic():
        goal = (
            AgentGoal.objects.select_for_update()
            .select_related("owner")
            .get(id=goal_id)
        )
        if not goal.owner.is_active or not goal.owner.is_superuser:
            raise ValueError(_("Only active administrators can run the agent"))
        if goal.state != "active":
            raise ValueError(_("Resume the goal before running it"))
        if goal.runs.filter(status__in=ACTIVE_RUNS).exists():
            raise ValueError(_("This goal already has an active run"))
        supported = {
            m["id"] for m in CHATBOT_SUPPORTED_MODELS if m.get("supports_tools", True)
        }
        if goal.model not in supported or goal.review_model not in supported:
            raise ValueError(_("Choose a supported model"))
        if len(message) > 20000:
            raise ValueError(_("Message is too long"))
        first = (
            goal.runs.order_by("created_at", "id").values("purpose", "result").first()
        )
        if purpose is None:
            purpose = (
                first["purpose"]
                if first
                and first["purpose"]
                in ("package_import", "composer", "public_authoring")
                else "authoring"
            )
        metadata = {}
        if purpose == "package_import" and first:
            target = first["result"].get("package_import_target")
            if target:
                metadata["package_import_target"] = target
                metadata["package_import_requirements"] = first["result"].get(
                    "package_import_requirements", []
                )
                transaction.on_commit(
                    lambda: latest_import_run_id.dirty(goal.owner_id, target)
                )
        return AgentRun.objects.create(
            result=metadata,
            goal=goal,
            prompt=message or goal.prompt,
            model=goal.model,
            review_model=goal.review_model,
            model_settings=validate_options(goal.model, goal.model_settings),
            review_settings=validate_options(goal.review_model, goal.review_settings),
            organization_id_snapshot=goal.organization_id,
            purpose=purpose,
        )


def claim_run(run_id):
    with transaction.atomic():
        AgentCoordinator.objects.get_or_create(name="runtime")
        AgentCoordinator.objects.select_for_update().get(name="runtime")
        run = (
            AgentRun.objects.select_for_update()
            .select_related("goal__owner")
            .get(id=run_id)
        )
        if run.status != "queued":
            return None
        if (
            run.cancel_requested
            or run.goal.state != "active"
            or not run.goal.owner.is_active
            or not run.goal.owner.is_superuser
        ):
            run.status, run.finished_at = "cancelled", timezone.now()
            run.save(update_fields=["status", "finished_at"])
            return None
        if (
            AgentRun.objects.filter(status="running").count()
            >= settings.AGENT_MAX_CONCURRENT_RUNS
        ):
            return None
        run.status, run.started_at = "running", timezone.now()
        run.expires_at = run.started_at + timedelta(
            seconds=settings.AGENT_RUN_TIMEOUT + settings.AGENT_CLEANUP_TIMEOUT + 60
        )
        run.save(update_fields=["status", "started_at", "expires_at"])
        return run


def complete_finite_goal(goal_id):
    with transaction.atomic():
        goal = AgentGoal.objects.select_for_update().get(id=goal_id)
        if not goal.target_count or goal.state != "active":
            return
        drafts = goal.drafts.filter(kind=goal.target_kind)
        if goal.target_kind == "problem":
            drafts = drafts.filter(ready_revision=F("revision")).exclude(
                ready_revision=""
            )
        if drafts.count() >= goal.target_count:
            goal.state, goal.next_run_at = "complete", None
            goal.save(update_fields=["state", "next_run_at"])
