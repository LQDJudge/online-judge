"""Shared Docker cache lifecycle, serialized with the run admission lock."""

import hashlib
import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.db import transaction

from agent.models import AgentCoordinator, AgentRun
from agent.workspace_storage import restore_workspace

logger = logging.getLogger(__name__)


def container_name():
    digest = hashlib.sha256(
        str(Path(settings.AGENT_STATE_ROOT).resolve()).encode()
    ).hexdigest()[:12]
    return "lqdoj-agent-cache-" + digest


def create_command():
    root = Path(settings.AGENT_STATE_ROOT).resolve()
    return [
        "docker",
        "run",
        "--detach",
        "--init",
        "--name",
        container_name(),
        "--label",
        "lqdoj.agent=true",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CHOWN",
        "--cap-add",
        "FOWNER",
        "--cap-add",
        "SETUID",
        "--cap-add",
        "SETGID",
        "--cap-add",
        "DAC_OVERRIDE",
        "--cap-add",
        "KILL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        str(settings.AGENT_PIDS_LIMIT),
        "--memory",
        settings.AGENT_MEMORY,
        "--memory-swap",
        settings.AGENT_MEMORY,
        "--cpus",
        settings.AGENT_CPUS,
        "--cpu-shares",
        "512",
        "--ulimit",
        "nofile=1024:1024",
        "--user",
        "0",
        "--tmpfs",
        "/control:rw,nosuid,nodev,noexec,size=8m,mode=0700",
        "--mount",
        "type=volume,dst=/workspaces",
        "--mount",
        f"type=bind,src={root},dst=/gateway,readonly",
        "--env",
        f"AGENT_IDLE_TIMEOUT={settings.AGENT_IDLE_TIMEOUT}",
        "--env",
        f"AGENT_MAX_CONCURRENT_RUNS={settings.AGENT_MAX_CONCURRENT_RUNS}",
        "--env",
        f"AGENT_MAX_IDLE_PROCESSES={settings.AGENT_MAX_IDLE_PROCESSES}",
        "--env",
        f"AGENT_MAX_WORKSPACE_BYTES={settings.AGENT_MAX_WORKSPACE_BYTES}",
        "--env",
        f"AGENT_MAX_WORKSPACE_FILES={settings.AGENT_MAX_WORKSPACE_FILES}",
        "--env",
        f"AGENT_THREAD_MAX_PROCESSES={settings.AGENT_THREAD_MAX_PROCESSES}",
        "--env",
        f"AGENT_THREAD_MAX_OPEN_FILES={settings.AGENT_THREAD_MAX_OPEN_FILES}",
        "--env",
        f"AGENT_THREAD_MAX_FILE_BYTES={settings.AGENT_THREAD_MAX_FILE_BYTES}",
        "--env",
        f"AGENT_THREAD_MAX_MEMORY_BYTES={settings.AGENT_THREAD_MAX_MEMORY_BYTES}",
        "--env",
        f"AGENT_THREAD_MAX_CPU_CORES={settings.AGENT_THREAD_MAX_CPU_CORES}",
        settings.AGENT_DOCKER_IMAGE,
    ]


def inspect_container():
    result = subprocess.run(
        ["docker", "inspect", container_name()], capture_output=True, timeout=20
    )
    if result.returncode:
        if b"no such" in result.stderr.lower():
            return None
        raise RuntimeError("Could not inspect shared agent sandbox")
    return json.loads(result.stdout)[0]


def coordinator():
    AgentCoordinator.objects.get_or_create(name="runtime")
    return AgentCoordinator.objects.select_for_update().get(name="runtime")


def dirty_path(goal_id):
    directory = Path(settings.AGENT_STATE_ROOT).resolve() / "dirty"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / str(int(goal_id))


def has_dirty_workspaces():
    directory = Path(settings.AGENT_STATE_ROOT).resolve() / "dirty"
    return directory.exists() and any(directory.iterdir())


def stale(info):
    created = datetime.fromisoformat(info["Created"].replace("Z", "+00:00"))
    return (
        datetime.now(timezone.utc) - created
    ).total_seconds() >= settings.AGENT_CONTAINER_MAX_AGE or info["Config"][
        "Image"
    ] != settings.AGENT_DOCKER_IMAGE


def remove_container():
    subprocess.run(
        ["docker", "rm", "--force", "--volumes", container_name()],
        check=True,
        capture_output=True,
        timeout=30,
    )


def ensure_sandbox(run):
    with transaction.atomic():
        coordinator()
        info = inspect_container()
        other = AgentRun.objects.filter(status="running").exclude(id=run.id).exists()
        if info and (stale(info) or not info["State"]["Running"]):
            if not other and not has_dirty_workspaces():
                remove_container()
                info = None
            elif not info["State"]["Running"]:
                # Preserve disk volume when checkpoints still need uploading.
                subprocess.run(
                    ["docker", "start", container_name()],
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
        if not info:
            subprocess.run(
                create_command(), check=True, capture_output=True, timeout=60
            )
        # Serialize cold restores, preventing rotation while downloading.
        result = subprocess.run(
            [
                "docker",
                "exec",
                "--user",
                "0",
                container_name(),
                "test",
                "-d",
                f"/workspaces/t{run.goal_id}",
            ],
            capture_output=True,
            timeout=20,
        )
        if result.returncode:
            restore_workspace(run.goal, container_name())
        dirty_path(run.goal_id).write_text(str(run.id))
    return container_name()


def control(command, run_id="", keep=False):
    result = subprocess.run(
        [
            "docker",
            "exec",
            "--user",
            "0",
            container_name(),
            "node",
            "/opt/agent/control-client.mjs",
            command,
            str(run_id).replace("-", ""),
            str(keep).lower(),
        ],
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        if b"no such" in result.stderr.lower():
            return None
        raise RuntimeError(
            "Agent supervisor command failed: " + result.stderr.decode()[:500]
        )
    data = json.loads(result.stdout or b"{}")
    if data.get("type") == "runner_error":
        raise RuntimeError(data["error"])
    return data


def stop_run(run_id):
    control("stop", run_id)


def rotate_idle_sandbox():
    if not settings.AGENT_ENABLED:
        return False
    with transaction.atomic():
        coordinator()
        if AgentRun.objects.filter(status="running").exists() or has_dirty_workspaces():
            return False
        info = inspect_container()
        if info and stale(info):
            remove_container()
            return True
    return False
