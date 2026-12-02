"""Run package conversion in the shared agent sandbox for human field Apply."""

import logging

from django.conf import settings
from django.utils.translation import gettext as _

from celery import shared_task

from agent.models import AgentRun
from agent.runtime import run_agent_runtime

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=settings.AGENT_RUN_TIMEOUT + settings.AGENT_CLEANUP_TIMEOUT + 30,
    time_limit=settings.AGENT_RUN_TIMEOUT + settings.AGENT_CLEANUP_TIMEOUT + 60,
)
def package_import_task(self, run_id):
    run = AgentRun.objects.select_related("goal__owner").get(
        id=run_id, purpose="package_import"
    )
    if run.status == "queued":
        run_agent_runtime(run.id)
        run.refresh_from_db()
        if run.status == "queued":
            raise self.retry(countdown=15, max_retries=None)
    if run.status == "running":
        raise self.retry(countdown=15, max_retries=None)
    if run.status != "succeeded":
        return {
            "success": False,
            "error": run.error or _("Package import did not finish"),
        }
    return run.result.get("package_import") or {
        "success": False,
        "error": _("The agent did not create import preview files"),
    }
