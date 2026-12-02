"""Per-run Unix-socket gateway. This is the container's only host capability."""

import base64
import copy
import hashlib
import hmac
import json
import logging
import socketserver
import time
import tempfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler
from threading import BoundedSemaphore, Lock
from types import SimpleNamespace

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext as _


from agent.model_settings import completion_options
from agent.images import image_size_limit
from agent.models import AgentRun
from agent.tools import invoke_tool
from agent.problem_attachments import THREAD_LIMIT
from llm_service.config import get_config
from llm_service.llm_api import LLMService

logger = logging.getLogger(__name__)
MAX_BODY = 24 * 1024 * 1024


def compatible_tool_names(payload):
    """Avoid Poe's reserved web_search name, including restored tool history."""
    result = copy.deepcopy(payload)
    for tool in result.get("tools", []):
        function = tool.get("function", {})
        if function.get("name") == "web_search":
            function["name"] = "research_web"
    choice = result.get("tool_choice")
    if (
        isinstance(choice, dict)
        and choice.get("function", {}).get("name") == "web_search"
    ):
        choice["function"]["name"] = "research_web"
    for message in result.get("messages", []):
        for call in message.get("tool_calls", []):
            function = call.get("function", {})
            if function.get("name") == "web_search":
                function["name"] = "research_web"
        if message.get("role") == "tool" and message.get("name") == "web_search":
            message["name"] = "research_web"
    return result


class GatewayServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, path, run_id, token):
        self.run_id, self.token = run_id, token
        self.model_lock = Lock()
        self.request_slots = BoundedSemaphore(8)
        super().__init__(str(path), GatewayHandler)

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        self.request.settimeout(30)
        super().setup()

    def log_message(self, format, *args):
        pass

    def send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        if len(data) > 200000:
            status, data = (
                413,
                b'{"error":"Tool response exceeds 200 KB; narrow the query"}',
            )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        close_old_connections()
        try:
            auth = self.headers.get("Authorization", "")
            if not hmac.compare_digest(auth, "Bearer " + self.server.token):
                return self.send_json(401, {"error": "Invalid run capability"})
            run = AgentRun.objects.select_related("goal__owner").get(
                id=self.server.run_id
            )
            if (
                not run.goal.owner.is_active
                or not run.goal.owner.is_superuser
                or run.status != "running"
                or run.cancel_requested
                or run.expires_at <= timezone.now()
                or not hmac.compare_digest(
                    run.token_digest,
                    hashlib.sha256(self.server.token.encode()).hexdigest(),
                )
            ):
                return self.send_json(403, {"error": "Run capability revoked"})
            if self.path == "/files/problem-attachment":
                return self.upload_problem_file(run)
            if self.path == "/files/image":
                return self.upload_problem_file(run, tool_name="upload_image")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                return self.send_json(413, {"error": "Request too large"})
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("JSON object required")
            if self.path.startswith("/tools/"):
                result = invoke_tool(
                    run.id,
                    self.path[7:],
                    payload.get("arguments"),
                    payload.get("request_id"),
                )
                return self.send_json(200, result)
            if self.path == "/v1/chat/completions":
                with self.server.model_lock:
                    return self.completion(run, payload)
            self.send_json(404, {"error": "Unknown gateway route"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, KeyError, TypeError) as exc:
            self.send_json(400, {"error": str(exc)[:2000]})
        except Exception:
            logger.exception("Agent gateway failed")
            # Do not send Django tracebacks/settings to the untrusted container.
            self.send_json(500, {"error": "Site tool failed; inspect the worker log"})
        finally:
            close_old_connections()

    def upload_problem_file(self, run, tool_name="upload_problem_attachment"):
        length = int(self.headers.get("Content-Length", "-1"))
        maximum = image_size_limit() if tool_name == "upload_image" else THREAD_LIMIT
        if not 0 <= length <= maximum:
            if tool_name == "upload_image":
                return self.send_json(
                    413, {"error": _("File size exceeds maximum allowed")}
                )
            return self.send_json(413, {"error": _("File exceeds 100 MiB")})
        encoded = self.headers.get("X-Agent-Metadata", "")
        if len(encoded) > 8192:
            raise ValueError(_("Upload metadata exceeds limit"))
        metadata = json.loads(base64.b64decode(encoded, validate=True))
        allowed = {
            "request_id",
            "code",
            "filename",
            "description",
            "order",
        }
        if tool_name == "upload_image":
            allowed = {"request_id", "filename"}
        if not isinstance(metadata, dict) or set(metadata) - allowed:
            raise ValueError(_("Invalid upload metadata"))
        request_id = metadata.pop("request_id", None)
        checksum = hashlib.sha256()
        # Spool to disk in fixed chunks. Neither JSON nor the model contains bytes.
        directory = Path(settings.AGENT_STATE_ROOT).resolve() / "transfers"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryFile(dir=directory) as stream:
            remaining = length
            while remaining:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    raise ValueError(_("Incomplete file upload"))
                checksum.update(chunk)
                stream.write(chunk)
                remaining -= len(chunk)
            stream.seek(0)
            metadata.update(size=length, sha256=checksum.hexdigest())
            upload = SimpleNamespace(
                stream=stream, size=length, sha256=checksum.hexdigest()
            )
            result = invoke_tool(run.id, tool_name, metadata, request_id, upload=upload)
        return self.send_json(200, result)

    def completion(self, run, payload):
        if payload.get("model") not in (run.model, run.review_model):
            return self.send_json(403, {"error": "Model outside run scope"})
        messages = payload.get("messages")
        if (
            not isinstance(messages, list)
            or not messages
            or len(json.dumps(messages)) > 16 * 1024 * 1024
        ):
            raise ValueError("Invalid model messages")
        with transaction.atomic():
            current = AgentRun.objects.select_for_update().get(id=run.id)
            if (
                current.request_count >= settings.AGENT_MAX_MODEL_REQUESTS
                or current.cancel_requested
                or current.status != "running"
            ):
                return self.send_json(
                    429, {"error": "Model budget exhausted or run stopped"}
                )
            current.request_count += 1
            current.save(update_fields=["request_count"])
        config = get_config()
        service = LLMService(
            api_key=config.api_key,
            bot_name=payload["model"],
            timeout=min(config.timeout, 300),
            feature="agent",
            user_id=run.goal.owner_id,
            metadata={"run_id": str(run.id), "goal_id": run.goal_id},
        )
        clean = {
            key: payload[key]
            for key in (
                "messages",
                "tools",
                "tool_choice",
                "top_p",
                "stop",
            )
            if key in payload
        }
        clean.update(
            model=payload["model"],
            stream=True,
            stream_options={"include_usage": True},
        )
        options = (
            run.model_settings if payload["model"] == run.model else run.review_settings
        )
        clean.update(completion_options(payload["model"], options))
        clean = compatible_tool_names(clean)
        started, usage, response_text = time.monotonic(), None, []
        status, error = "success", ""
        try:
            with service.open_chat_completion(clean) as response:
                if response.status_code != 200:
                    status, error = (
                        "error",
                        "Poe returned HTTP %s" % response.status_code,
                    )
                    # Pi recognizes overflow from the provider's error message.
                    # A generic HTTP 400 hides that signal and prevents recovery.
                    try:
                        body = response.json()
                        detail = body.get("error") if isinstance(body, dict) else None
                        if isinstance(detail, dict):
                            detail = detail.get("message")
                        if isinstance(detail, str):
                            detail = (
                                detail.replace(config.api_key, "[redacted]")
                                if config.api_key
                                else detail
                            )
                            error += ": " + detail[:2000]
                    except ValueError:
                        pass
                    return self.send_json(response.status_code, {"error": error})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                last_check = 0.0
                for line in response.iter_lines():
                    if time.monotonic() - last_check > 1:
                        last_check = time.monotonic()
                        if not AgentRun.objects.filter(
                            id=run.id,
                            status="running",
                            cancel_requested=False,
                            expires_at__gt=timezone.now(),
                            goal__owner__is_superuser=True,
                            goal__owner__is_active=True,
                        ).exists():
                            status, error = "error", "Run stopped during stream"
                            break
                    if line.startswith(b"data: ") and line != b"data: [DONE]":
                        chunk = json.loads(line[6:])
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices", []):
                            delta = choice.get("delta", {})
                            content = delta.get("content")
                            if isinstance(content, str):
                                response_text.append(content)
                    self.wfile.write(line + b"\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            status, error = "error", "Container disconnected"
        except Exception:
            logger.exception("Agent model stream failed")
            status, error = "error", "Model stream failed"
        finally:
            if usage:
                AgentRun.objects.filter(id=run.id).update(
                    input_tokens=F("input_tokens") + int(usage.get("prompt_tokens", 0)),
                    output_tokens=F("output_tokens")
                    + int(usage.get("completion_tokens", 0)),
                )
                service.metadata["usage"] = usage
            else:
                AgentRun.objects.filter(id=run.id).update(usage_complete=False)
            protocol_messages = [
                SimpleNamespace(
                    content=(
                        m.get("content", "")
                        if isinstance(m.get("content"), str)
                        else json.dumps(m.get("content"))
                    ),
                    attachments=[],
                )
                for m in messages
            ]
            service._record_usage(
                protocol_messages,
                clean.get("tools"),
                started,
                response="".join(response_text),
                status=status,
                error=error,
            )
