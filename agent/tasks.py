import logging
import shutil
from pathlib import Path
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from celery import shared_task

from agent.authoring import run_analysis
from agent.attachment_cleanup import cleanup_temporary_attachments
from agent.tools import site_revision
from agent.models import AgentGoal, AgentRun
from agent.sandbox import (
    rotate_idle_sandbox,
    container_name as sandbox_name,
    control,
    dirty_path,
)
from agent.workspace_storage import backup_workspace, delete_workspace_backups
from agent.runtime import run_agent_runtime, stop_container
from agent.realtime import publish_statuses
from agent.scheduling import make_run, next_daily
from agent.thread_titles import generate_title

logger = logging.getLogger(__name__)


def queue_thread_title(goal_id, expected_title):
    try:
        generate_thread_title.apply_async(
            args=[goal_id, expected_title], queue=settings.CELERY_TASK_DEFAULT_QUEUE
        )
    except Exception:
        logger.exception("Could not queue a title for agent thread %s", goal_id)


@shared_task(time_limit=90, soft_time_limit=75)
def generate_thread_title(goal_id, expected_title):
    try:
        return generate_title(goal_id, expected_title)
    except Exception:
        logger.exception("Could not generate a title for agent thread %s", goal_id)
        return None


def publish_run(run):
    try:
        run_agent.apply_async(
            args=[str(run.id)],
            queue=settings.AGENT_QUEUE,
            soft_time_limit=settings.AGENT_RUN_TIMEOUT
            + settings.AGENT_CLEANUP_TIMEOUT
            + 30,
            time_limit=settings.AGENT_RUN_TIMEOUT + settings.AGENT_CLEANUP_TIMEOUT + 60,
        )
    except Exception:
        logger.exception("Agent queue publish failed; dispatcher will retry %s", run.id)


def queue_run(goal_id, message="", purpose=None):
    run = make_run(goal_id, message, purpose)
    transaction.on_commit(lambda: publish_run(run))
    return run


@shared_task(
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=settings.AGENT_RUN_TIMEOUT + settings.AGENT_CLEANUP_TIMEOUT + 30,
    time_limit=settings.AGENT_RUN_TIMEOUT + settings.AGENT_CLEANUP_TIMEOUT + 60,
)
def run_agent(run_id):
    return run_agent_runtime(run_id)


@shared_task
def dispatch_due_goals():
    if not settings.AGENT_ENABLED:
        return
    now = timezone.now()
    goal_ids = list(
        AgentGoal.objects.filter(
            state="active", daily=True, next_run_at__lte=now
        ).values_list("id", flat=True)[:100]
    )
    for goal_id in goal_ids:
        with transaction.atomic():
            goal = AgentGoal.objects.select_for_update().get(id=goal_id)
            if (
                goal.state != "active"
                or not goal.daily
                or not goal.next_run_at
                or goal.next_run_at > now
            ):
                continue
            if not goal.runs.filter(status__in=("queued", "running")).exists():
                try:
                    queue_run(goal.id)
                except ValueError:
                    logger.exception("Could not schedule goal %s", goal.id)
            goal.next_run_at = next_daily(goal, now)
            goal.save(update_fields=["next_run_at"])
    # Re-publish durable queued runs after a broker outage or capacity delay.
    for run in AgentRun.objects.filter(
        status="queued",
        cancel_requested=False,
        created_at__gte=now - timedelta(hours=1),
    ).iterator():
        publish_run(run)


@shared_task
def reap_runs():
    now = timezone.now()
    expired = list(
        AgentRun.objects.filter(status="running", expires_at__lt=now).values_list(
            "id", flat=True
        )
    )
    for run_id in expired:
        AgentRun.objects.filter(id=run_id, status="running", expires_at__lt=now).update(
            cancel_requested=True,
            token_digest="",
        )
        try:
            stop_container(run_id)
        except Exception:
            logger.exception("Could not reap agent container %s", run_id)
        AgentRun.objects.filter(id=run_id, status="running", expires_at__lt=now).update(
            status="timed_out",
            error="Worker lease expired",
            finished_at=now,
        )
    publish_statuses(expired)
    queued = AgentRun.objects.filter(
        status="queued", created_at__lt=now - timedelta(hours=1)
    )
    queued_ids = list(queued.values_list("id", flat=True))
    queued.update(
        status="failed", error="Run was not claimed within one hour", finished_at=now
    )

    publish_statuses(queued_ids)
    retry_workspace_checkpoints()
    rotate_idle_sandbox()


@shared_task
def analyze_problem(execution_id):
    return run_analysis(execution_id, site_revision)


@shared_task
def cleanup_attachments():
    return cleanup_temporary_attachments()


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=5)
def purge_thread_workspace(goal_id):
    goal = AgentGoal.objects.get(id=goal_id, state="deleted")
    control("delete", goal_id)
    delete_workspace_backups(goal)
    identifiers = {
        str(value)
        for value in goal.runs.filter(purpose="package_import").values_list(
            "id", flat=True
        )
    }
    owner_root = (
        Path(settings.AGENT_STATE_ROOT).resolve() / "imports" / ("u%d" % goal.owner_id)
    )
    if owner_root.is_dir():
        for path in owner_root.glob("*/*"):
            if path.name in identifiers and path.is_dir():
                shutil.rmtree(path)
    dirty_path(goal_id).unlink(missing_ok=True)


def retry_workspace_checkpoints():
    directory = dirty_path(1).parent
    ids = [int(path.name) for path in directory.iterdir() if path.name.isdecimal()]
    goals = AgentGoal.objects.filter(id__in=ids).exclude(
        runs__status__in=("queued", "running")
    )
    for goal in goals:
        try:
            if goal.state == "deleted":
                purge_thread_workspace(goal.id)
            else:
                # make_run takes this same lock; a follow-up cannot race a retry.
                with transaction.atomic():
                    current = AgentGoal.objects.select_for_update().get(id=goal.id)
                    if (
                        current.state == "deleted"
                        or current.runs.filter(
                            status__in=("queued", "running")
                        ).exists()
                    ):
                        continue
                    marker = dirty_path(goal.id)
                    run_id = marker.read_text().strip()
                    control("stop", run_id)
                    if backup_workspace(goal, run_id, sandbox_name()):
                        marker.unlink(missing_ok=True)
        except Exception:
            logger.exception("Could not retry workspace checkpoint for %s", goal.id)


def queue_workspace_purge(goal_id):
    try:
        purge_thread_workspace.apply_async(
            args=[goal_id], queue=settings.AGENT_CONTROL_QUEUE
        )
    except Exception:
        # The deletion marker lets the periodic reaper retry broker outages.
        logger.exception("Could not queue workspace deletion for %s", goal_id)
