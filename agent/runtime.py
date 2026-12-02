import collections
import hashlib
import json
import logging
import os
import queue
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction
from django.core.files.storage import FileSystemStorage, default_storage
from django.utils import timezone
from django.utils.translation import gettext as _

from billiard.exceptions import SoftTimeLimitExceeded

from agent.gateway import GatewayServer
from agent.context import run_prompt, session_directory
from agent.models import AgentGoal, AgentRun
from agent.conversation_history import record_event
from agent.model_settings import pi_models
from agent.prompts import run_instructions
from agent.scheduling import claim_run, complete_finite_goal
from agent.realtime import AssistantStream, assistant_text, publish_statuses
from agent.skill_bundle import write_skill_bundle
from agent.sandbox import (
    container_name as shared_container_name,
    ensure_sandbox,
    control,
    stop_run,
    dirty_path,
)
from agent.sandbox_paths import session, thread_root
from agent.workspace_storage import backup_workspace
from agent.attachments import prompt_images, stage_attachments
from agent.importing import export_import_result

logger = logging.getLogger(__name__)


def record_tool_activity(run, event):
    payload = {
        "tool": event.get("toolName"),
        "tool_call_id": event.get("toolCallId"),
        "arguments": (
            event.get("args") if event.get("type") == "tool_execution_start" else None
        ),
        "result": event.get("result"),
        "is_error": event.get("isError"),
    }
    # Keep valid JSON and the correlation ID even when file/command output is large.
    for key in ("arguments", "result"):
        value = json.dumps(payload[key], ensure_ascii=False)
        if len(value) > 10000:
            payload[key] = value[:10000] + "…"
    return record_event(
        run,
        kind=(
            "tool_start" if event.get("type") == "tool_execution_start" else "execution"
        ),
        content=json.dumps(payload, ensure_ascii=False),
    )


def docker_command(run, state_path, gateway_path):
    return [
        "docker",
        "exec",
        "--interactive",
        "--user",
        "0",
        "--env",
        "AGENT_RUN_CONFIG",
        shared_container_name(),
        "node",
        "/opt/agent/entrypoint.mjs",
    ]


def stop_container(run_id):
    # Compatibility name for callers: stop this run, never another thread.
    stop_run(run_id)


def omit_image_data(value):
    """Binary content belongs in Pi/model inputs, never the UI event backlog."""
    if isinstance(value, dict):
        if value.get("type") == "image":
            return {"type": "image", "mimeType": value.get("mimeType"), "omitted": True}
        return {key: omit_image_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [omit_image_data(item) for item in value]
    return value


def read_rpc(stream, output):
    try:
        while True:
            # Pi emits the complete image in read-tool and user-message events.
            raw = stream.readline(16 * 1024 * 1024)
            if not raw:
                break
            if not raw.endswith("\n"):
                output.put({"type": "runner_error", "error": "RPC line exceeded limit"})
                break
            try:
                event = omit_image_data(json.loads(raw))
                if len(json.dumps(event)) > 256 * 1024:
                    output.put(
                        {"type": "runner_error", "error": "RPC event exceeded limit"}
                    )
                    break
                output.put(event)
            except (ValueError, TypeError):
                output.put({"type": "runner_error", "error": "Invalid Pi RPC output"})
    finally:
        output.put({"type": "runner_eof"})


def read_stderr(stream, chunks):
    while True:
        chunk = stream.read(4096)
        if not chunk:
            return
        chunks.append(chunk)


def save_session(run_id, state_path, goal_id=None):
    goal_id = goal_id or AgentRun.objects.values_list("goal_id", flat=True).get(
        id=run_id
    )
    limit = settings.AGENT_MAX_SESSION_BYTES
    script = """const fs=require('fs');const path=fs.realpathSync(process.argv[2]);if(!path.startsWith(process.argv[3]+'/'))process.exit(2);const fd=fs.openSync(path,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW);const stat=fs.fstatSync(fd);const limit=Number(process.argv[1]);if(!stat.isFile()||stat.size>limit)process.exit(2);const buffer=Buffer.alloc(limit+1);let n=0,k;while(n<=limit&&(k=fs.readSync(fd,buffer,n,buffer.length-n,null))>0)n+=k;if(n>limit)process.exit(2);process.stdout.write(buffer.subarray(0,n));"""
    result = subprocess.run(
        [
            "docker",
            "exec",
            "--user",
            "%d:%d" % (100000 + goal_id, 100000 + goal_id),
            shared_container_name(),
            "node",
            "-e",
            script,
            str(limit),
            session(goal_id),
            thread_root(goal_id),
        ],
        capture_output=True,
        timeout=20,
    )
    if result.returncode:
        raise RuntimeError(_("Could not persist Pi session within its storage budget"))
    # Export only a bounded regular file, never a container-generated tar or
    # symlink. The agent has no writable host mounts.
    content = result.stdout.decode("utf-8")
    for line in content.splitlines():
        if not isinstance(json.loads(line), dict):
            raise ValueError(_("Invalid saved Pi session"))
    (state_path / "session.jsonl").write_text(content)


def validate_final_reply(message):
    """A settled Pi loop must finish with an actual answer to the human."""
    if message and message.get("stopReason") in ("error", "aborted"):
        raise RuntimeError(message.get("errorMessage") or _("Pi model request failed"))
    if (
        not message
        or message.get("stopReason") == "toolUse"
        or not assistant_text(message).strip()
    ):
        raise RuntimeError(
            _(
                "The model stopped without a reply. Please retry or choose another model."
            )
        )


def run_agent_runtime(run_id):
    if not settings.AGENT_ENABLED:
        return False
    run = claim_run(run_id)
    if not run:
        return False
    process, server, server_thread = None, None, None
    sandbox_started = False
    released = False
    stream = AssistantStream(run)
    stderr_chunks = collections.deque(maxlen=128)
    run_status, error = "failed", ""
    root = Path(settings.AGENT_STATE_ROOT).resolve()
    # Short run paths keep the Unix socket name below Linux's 108-byte limit.
    gateway_path = root / ("r" + run.id.hex[:12])
    state_path = session_directory(run, root, gateway_path)
    try:
        if run.goal.owner.username.startswith("agent_e2e_") and not isinstance(
            default_storage, FileSystemStorage
        ):
            raise RuntimeError(
                _("Live E2E worker requires agent.e2e_settings with isolated storage")
            )
        if os.getuid() == 0:
            raise RuntimeError(
                _("Run the agent worker as a non-root dedicated OS user")
            )
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        gateway_path.mkdir(mode=0o700)
        version = write_skill_bundle(gateway_path / "skills", run.goal_id)
        run.result = {**run.result, "skill_version": version}
        run.save(update_fields=["result"])
        stage_attachments(run.goal_id, gateway_path / "attachments")
        state_path.mkdir(exist_ok=True, mode=0o700)
        if (
            sum(p.stat().st_size for p in state_path.rglob("*") if p.is_file())
            > settings.AGENT_MAX_SESSION_BYTES
        ):
            raise RuntimeError(
                _(
                    "Session storage limit exceeded; archive this goal's session before resuming"
                )
            )
        token = secrets.token_urlsafe(32)
        AgentRun.objects.filter(id=run.id).update(
            token_digest=hashlib.sha256(token.encode()).hexdigest()
        )
        server = GatewayServer(gateway_path / "gateway.sock", run.id, token)
        os.chmod(gateway_path / "gateway.sock", 0o600)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            in ("PATH", "HOME", "DOCKER_HOST", "XDG_RUNTIME_DIR", "DOCKER_CONFIG")
        }
        ensure_sandbox(run)
        sandbox_started = True
        history_path = "/gateway/" + str(state_path.relative_to(root))
        config = {
            "command": "start",
            "runId": run.id.hex,
            "goalId": run.goal_id,
            "gateway": "/gateway/" + gateway_path.name,
            "history": history_path,
            "token": token,
            "model": run.model,
            "reviewModel": run.review_model,
            "models": pi_models(run.model, run.review_model),
            "isChat": run.goal.is_chat,
            "purpose": run.purpose,
            "skillVersion": version,
            "prompt": run_instructions(run, gateway_path / "skills"),
        }
        env["AGENT_RUN_CONFIG"] = json.dumps(config)
        process = subprocess.Popen(
            docker_command(run, state_path, gateway_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            bufsize=1,
        )
        threading.Thread(
            target=read_stderr, args=(process.stderr, stderr_chunks), daemon=True
        ).start()
        output = queue.Queue(maxsize=256)
        reader = threading.Thread(
            target=read_rpc, args=(process.stdout, output), daemon=True
        )
        reader.start()
        process.stdin.write(
            json.dumps(
                {
                    "id": "prompt",
                    "type": "prompt",
                    "message": run_prompt(run),
                    "images": prompt_images(run.id),
                }
            )
            + "\n"
        )
        process.stdin.flush()
        remaining = max(0, (run.expires_at - timezone.now()).total_seconds())
        deadline = time.monotonic() + min(settings.AGENT_RUN_TIMEOUT, remaining)
        event_count, last_assistant, last_check = 0, None, 0.0
        while time.monotonic() < deadline:
            if time.monotonic() - last_check > 1:
                last_check = time.monotonic()
                current = AgentRun.objects.only("status", "cancel_requested").get(
                    id=run.id
                )
                if current.cancel_requested or current.status != "running":
                    run_status = "cancelled"
                    break
            try:
                event = output.get(timeout=1)
            except queue.Empty:
                stream.flush()
                continue
            kind = event.get("type")
            if (
                kind == "message_start"
                and event.get("message", {}).get("role") == "assistant"
            ):
                stream.start()
            if kind == "message_update":
                stream.update(event)
            if kind in ("runner_error", "runner_eof"):
                raise RuntimeError(event.get("error", "Pi exited before completion"))
            if kind == "response" and event.get("success") is False:
                raise RuntimeError(
                    str(event.get("error", "Pi RPC request failed"))[:1000]
                )
            if (
                kind in ("tool_execution_start", "tool_execution_end")
                and event_count < 1000
            ):
                record_tool_activity(run, event)
                event_count += 1
            if kind == "message_end":
                message = event.get("message", {})
                if message.get("role") == "assistant":
                    last_assistant = message
                    content = assistant_text(message)
                    if (
                        content
                        and event_count < 500
                        and message.get("stopReason") not in ("error", "aborted")
                    ):
                        record_event(
                            run,
                            kind="assistant",
                            content=content,
                            message_key=stream.message_key or uuid.uuid4().hex,
                        )
                        event_count += 1
                        stream.finish()
            if kind == "agent_settled":
                validate_final_reply(last_assistant)
                control("quiesce", run.id)
                AgentRun.objects.filter(id=run.id).update(token_digest="")
                if run.goal.is_chat:
                    with transaction.atomic():
                        goal = (
                            AgentGoal.objects.select_for_update()
                            .only("state")
                            .get(id=run.goal_id)
                        )
                        if goal.state != "deleted":
                            save_session(run.id, state_path, run.goal_id)
                if backup_workspace(run.goal, run.id, shared_container_name()):
                    dirty_path(run.goal_id).unlink(missing_ok=True)
                if run.purpose == "package_import":
                    export_import_result(run)
                control("finish", run.id, keep=run.goal.is_chat)
                released = True
                run_status = "succeeded"
                break
        else:
            run_status, error = "timed_out", "Run time budget exhausted"
    except SoftTimeLimitExceeded:
        run_status = "timed_out"
        error = _(
            "Agent run reached its time limit and was stopped. You can send another message to continue."
        )
        logger.warning("Agent run %s reached its Celery soft time limit", run.id)
    except Exception as exc:
        logger.exception("Agent run %s failed", run.id)
        error = str(exc)[:2000]
        if AgentRun.objects.filter(id=run.id, cancel_requested=True).exists():
            run_status, error = "cancelled", ""
        if process and run_status != "cancelled":
            error += "\n" + "".join(stderr_chunks)[-2000:]
    finally:
        try:
            stream.flush(force=True)
        except Exception:
            logger.exception("Could not retain partial agent reply %s", run.id)
        # Revoke the site capability while checkpointing, but hold the running
        # lease until processes/files are settled so a follow-up cannot race it.
        AgentRun.objects.filter(id=run.id).update(token_digest="")
        try:
            if not released:
                stop_container(run.id)
            if (
                sandbox_started
                and AgentGoal.objects.filter(id=run.goal_id, state="deleted").exists()
            ):
                control("delete", run.goal_id)
                dirty_path(run.goal_id).unlink(missing_ok=True)
            elif sandbox_started and not released:
                if backup_workspace(run.goal, run.id, shared_container_name()):
                    dirty_path(run.goal_id).unlink(missing_ok=True)
        except Exception:
            logger.exception("Agent container cleanup failed")
        AgentRun.objects.filter(id=run.id, status="running").update(
            status=run_status, error=error, token_digest="", finished_at=timezone.now()
        )
        publish_statuses([run.id])
        if process:
            try:
                process.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):
                process.kill()
                process.wait(timeout=5)
        if server:
            server.shutdown()
            server.server_close()
        socket_path = gateway_path / "gateway.sock"
        socket_path.unlink(missing_ok=True)
        shutil.rmtree(gateway_path / "skills", ignore_errors=True)
        shutil.rmtree(gateway_path / "attachments", ignore_errors=True)
        if not run.goal.is_chat:
            shutil.rmtree(gateway_path / "history", ignore_errors=True)
        if gateway_path.exists():
            gateway_path.rmdir()
        close_old_connections()
    if run_status == "succeeded":
        complete_finite_goal(run.goal_id)
    return run_status == "succeeded"
