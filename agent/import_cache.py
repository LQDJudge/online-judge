"""Resolve the newest owned import preview, including chat follow-up repairs."""

from agent.models import AgentRun
from judge.caching import cache_wrapper


@cache_wrapper(prefix="agent:latest-import", timeout=60)
def latest_import_run_id(owner_id, problem_code):
    value = (
        AgentRun.objects.filter(
            goal__owner_id=owner_id,
            purpose="package_import",
            result__package_import_target=problem_code,
        )
        .exclude(goal__state="deleted")
        .order_by("-created_at", "-id")
        .values_list("id", flat=True)
        .first()
    )
    return str(value) if value else None
