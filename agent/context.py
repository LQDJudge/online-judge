"""Separate conversational memory from durable scheduled-goal progress."""

import json

from agent.tools import list_drafts


def session_directory(run, root, gateway_path):
    # Old scheduled sessions remain untouched but are never restored or updated.
    # Per-run history is empty and removed with the disposable gateway directory.
    if run.goal.is_chat:
        return root / ("g" + str(run.goal_id))
    return gateway_path / "history"


def run_prompt(run):
    if run.goal.is_chat:
        return run.prompt
    page = list_drafts(run, {"goal_id": run.goal_id, "limit": 20})
    target = list_drafts(
        run,
        {
            "goal_id": run.goal_id,
            "kind": run.goal.target_kind,
            "limit": 1,
            **({"ready": True} if run.goal.target_kind == "problem" else {}),
        },
    )
    previous = (
        run.goal.runs.exclude(id=run.id)
        .order_by("-created_at", "-id")
        .values("id", "status", "error")
        .first()
    )
    progress = {
        "goal_id": run.goal_id,
        "target_kind": run.goal.target_kind,
        "target_count": run.goal.target_count,
        "completed_count": target["total"],
        "remaining_count": (
            max(0, run.goal.target_count - target["total"])
            if run.goal.target_count
            else None
        ),
        "draft_count": page["total"],
        "recent_drafts": [
            {
                key: draft[key]
                for key in ("draft_id", "kind", "key", "ready", "accepted", "url")
            }
            for draft in page["drafts"]
        ],
        "next_draft_offset": page["next_offset"],
        "previous_run": (
            {
                "id": str(previous["id"]),
                "status": previous["status"],
                "error": previous["error"][:600],
            }
            if previous
            else None
        ),
    }
    return run.prompt + "\n\nScheduled progress snapshot:\n" + json.dumps(progress)
