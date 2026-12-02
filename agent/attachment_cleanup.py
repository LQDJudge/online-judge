"""Expire temporary agent snapshots while preserving messages and authored files."""

import logging
import re
import shutil
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from agent.attachments import attachment_path
from agent.models import AgentAttachment, AgentGoal, AgentRun

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "running")
BATCH = 200
SNAPSHOT_NAME = re.compile(r"^[0-9a-f]{32}\.bin$")
RUN_DIRECTORY = re.compile(r"^r[0-9a-f]{12}$")


def old_entries(directory, cutoff, pattern, folders=False):
    if not directory.is_dir():
        return []
    result = []
    for path in directory.iterdir():
        if not pattern.fullmatch(path.name) or path.is_symlink():
            continue
        try:
            if (
                path.is_dir() if folders else path.is_file()
            ) and path.stat().st_mtime < cutoff.timestamp():
                result.append(path)
                if len(result) == BATCH:
                    break
        except FileNotFoundError:
            continue
    return result


def cleanup_temporary_attachments():
    if not settings.AGENT_ENABLED:
        return {"expired": 0, "orphans": 0, "run_directories": 0}
    now = timezone.now()
    cutoff = now - timedelta(days=settings.AGENT_ATTACHMENT_RETENTION_DAYS)
    candidate_goals = list(
        AgentAttachment.objects.filter(expired_at__isnull=True, created_at__lt=cutoff)
        .exclude(goal__runs__status__in=ACTIVE)
        .order_by("goal_id")
        .values_list("goal_id", flat=True)
        .distinct()[:BATCH]
    )
    expired_ids = []
    if candidate_goals:
        with transaction.atomic():
            # Lock in the same order as queue_run/invoke_tool; recheck active runs
            # after locking so startup cannot race with snapshot deletion.
            list(
                AgentGoal.objects.filter(id__in=candidate_goals)
                .order_by("id")
                .select_for_update()
                .values_list("id", flat=True)
            )
            busy = list(
                AgentRun.objects.filter(
                    goal_id__in=candidate_goals, status__in=ACTIVE
                ).values_list("goal_id", flat=True)
            )
            items = list(
                AgentAttachment.objects.filter(
                    goal_id__in=candidate_goals,
                    expired_at__isnull=True,
                    created_at__lt=cutoff,
                )
                .exclude(goal_id__in=busy)
                .order_by("created_at")[:BATCH]
            )
            for item in items:
                try:
                    attachment_path(item.id).unlink(missing_ok=True)
                    expired_ids.append(item.id)
                except OSError:
                    logger.exception("Could not expire agent attachment %s", item.id)
            AgentAttachment.objects.filter(id__in=expired_ids).update(expired_at=now)
    root = Path(settings.AGENT_STATE_ROOT).resolve()
    orphan_count = 0
    candidates = old_entries(root / "uploads", cutoff, SNAPSHOT_NAME)
    known = {
        item.hex
        for item in AgentAttachment.objects.filter(
            id__in=[path.stem for path in candidates]
        ).values_list("id", flat=True)
    }
    for path in candidates:
        if path.stem not in known:
            try:
                path.unlink(missing_ok=True)
                orphan_count += 1
            except OSError:
                logger.exception("Could not remove orphan agent snapshot %s", path.name)
    # Crashed controllers can leave staging hardlinks which otherwise retain bytes.
    directories = old_entries(root, cutoff, RUN_DIRECTORY, folders=True)
    run_states = {}
    if directories:
        query = Q()
        for path in directories:
            prefix = path.name[1:]
            query |= Q(id__startswith=prefix[:8] + "-" + prefix[8:])
        for run in AgentRun.objects.filter(query).values("id", "status", "created_at"):
            prefix = "r" + run["id"].hex[:12]
            protected = run["status"] in ACTIVE or run["created_at"] >= cutoff
            run_states[prefix] = run_states.get(prefix, False) or protected
    directory_count = 0
    for path in directories:
        if run_states.get(path.name, False):
            continue
        try:
            shutil.rmtree(path)
            directory_count += 1
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("Could not remove old agent staging folder %s", path.name)
    return {
        "expired": len(expired_ids),
        "orphans": orphan_count,
        "run_directories": directory_count,
    }
