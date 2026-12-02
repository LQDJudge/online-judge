"""Authorized realtime delivery with durable events and recoverable text snapshots."""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from queue import Full, Queue
from threading import Lock, Thread

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils.html import format_html

from agent.models import AgentRun
from agent.activity import tool_activity
from judge import event_poster
from judge.markdown import markdown

logger = logging.getLogger(__name__)

GRANT_LIFETIME = 60
STREAM_INTERVAL = 0.4
MAX_TEXT = 24000


def channel_name(goal_id):
    suffix = "agent_goal_%s" % goal_id
    prefix = hmac.new(
        str(settings.SECRET_KEY).encode(), suffix.encode(), hashlib.sha256
    ).hexdigest()[:16]
    return prefix + suffix


def create_grant(user_id, goal_id):
    expires = int(time.time()) + GRANT_LIFETIME
    claims = {
        "channels": [channel_name(goal_id)],
        "exp": expires,
        "nonce": secrets.token_urlsafe(12),
        "room_ids": [],
        "user_id": user_id,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(claims, separators=(",", ":")).encode()
    ).rstrip(b"=")
    signature = (
        hmac.new(
            str(settings.EVENT_DAEMON_KEY or settings.SECRET_KEY).encode(),
            encoded,
            hashlib.sha256,
        )
        .hexdigest()
        .encode()
    )
    return {
        "grant": (encoded + b"." + signature).decode(),
        "channel": claims["channels"][0],
        "expires_at": expires,
        "url": settings.EVENT_DAEMON_PUBLIC_URL,
    }


def render_markdown(content):
    html = str(markdown(content))
    if len(html.encode()) > 192000:
        html = str(format_html("<pre>{}</pre>", content))
    return html


def serialize_stream(stream):
    if not stream:
        return None
    return {**stream, "content_html": render_markdown(stream["content"])}


def serialize_event(event):
    if isinstance(event, dict):
        value = dict(event)
    else:
        value = {
            "id": event.id,
            "kind": event.kind,
            "content": event.content,
            "message_key": event.message_key,
        }
    if value["kind"] == "assistant":
        value["content_html"] = render_markdown(value["content"])
    else:
        value["activity"] = tool_activity(value)
    return value


def run_snapshot(run):
    return {
        "id": str(run.id),
        "run_id": str(run.id),
        "prompt": run.prompt,
        "goal_title": run.goal.title,
        "model": run.model,
        "status": run.status,
        "status_label": run.get_status_display(),
        "error": run.error,
        "cancel_requested": run.cancel_requested,
        "usage_complete": run.usage_complete,
        "input_tokens": run.input_tokens,
        "output_tokens": run.output_tokens,
        "stream": serialize_stream(run.stream),
        "events_url": reverse("agent:events", args=[run.id]),
        "cancel_url": reverse("agent:cancel", args=[run.id]),
    }


def enabled():
    return (
        getattr(settings, "AGENT_WEBSOCKET_ENABLED", True) and settings.EVENT_DAEMON_USE
    )


_delivery = None
_delivery_pid = None
_delivery_lock = Lock()


def deliver(goal_id, payload):
    try:
        event_poster.post(channel_name(goal_id), payload)
    except Exception:
        logger.warning(
            "Agent realtime delivery failed for goal %s; HTTP recovery remains available",
            goal_id,
            exc_info=True,
        )


def delivery_loop(queue):
    while True:
        goal_id, payload = queue.get()
        try:
            deliver(goal_id, payload)
        finally:
            queue.task_done()


def publish(goal_id, payload):
    global _delivery, _delivery_pid
    if not enabled():
        return
    if getattr(settings, "AGENT_REALTIME_SYNC", False):
        deliver(goal_id, payload)
        return
    with _delivery_lock:
        # Celery forks workers: each process owns its queue and sender thread.
        if _delivery is None or _delivery_pid != os.getpid():
            _delivery, _delivery_pid = Queue(maxsize=256), os.getpid()
            Thread(
                target=delivery_loop,
                args=(_delivery,),
                daemon=True,
                name="agent-realtime",
            ).start()
        queue = _delivery
    try:
        queue.put_nowait((goal_id, payload))
    except Full:
        # All events/snapshots are durable. The browser catches up over HTTP.
        logger.debug("Agent realtime queue full; HTTP recovery will deliver the update")


def publish_event(event):
    if not enabled():
        return
    # The event belongs to a committed transaction; send only afterwards.
    run = AgentRun.objects.only("goal_id").get(id=event.run_id)
    publish(
        run.goal_id,
        {
            "type": "agent_event",
            "run_id": str(event.run_id),
            "event": serialize_event(event),
        },
    )


def publish_statuses(run_ids):
    if not enabled():
        return
    for run in AgentRun.objects.filter(id__in=run_ids).select_related("goal"):
        publish(run.goal_id, {"type": "agent_status", **run_snapshot(run)})


def after_commit_status(run_id):
    if enabled():
        transaction.on_commit(lambda: publish_statuses([run_id]))


def assistant_text(message):
    return "\n".join(
        part.get("text", "")
        for part in message.get("content", [])
        if part.get("type") == "text"
    )[:MAX_TEXT]


class AssistantStream:
    """Persist at most one snapshot per interval, never a DB row per token."""

    def __init__(self, run):
        self.run = run
        self.message_key = ""
        self.content = ""
        self.revision = 0
        self.last_flush = 0.0
        self.saved_content = ""

    def start(self):
        self.message_key = uuid.uuid4().hex
        self.content, self.saved_content = "", ""
        self.revision, self.last_flush = 0, 0.0

    def update(self, event):
        update = event.get("assistantMessageEvent", {})
        if update.get("type") not in ("text_delta", "text_end"):
            return
        if not self.message_key:
            self.start()
        if "message" in event:
            self.content = assistant_text(event["message"])
        elif update.get("type") == "text_delta":
            self.content = (self.content + update.get("delta", ""))[:MAX_TEXT]
        self.flush()

    def flush(self, force=False):
        now = time.monotonic()
        if (
            not self.content
            or self.content == self.saved_content
            or (not force and now - self.last_flush < STREAM_INTERVAL)
        ):
            return
        self.revision += 1
        snapshot = {
            "message_key": self.message_key,
            "revision": self.revision,
            "content": self.content,
        }
        changed = AgentRun.objects.filter(
            id=self.run.id, status="running", cancel_requested=False
        ).update(stream=snapshot)
        if changed:
            self.saved_content, self.last_flush = self.content, now
            publish(
                self.run.goal_id,
                {
                    "type": "agent_stream",
                    "run_id": str(self.run.id),
                    "stream": serialize_stream(snapshot),
                },
            )

    def finish(self):
        AgentRun.objects.filter(id=self.run.id).update(stream={})
        self.message_key, self.content, self.saved_content = "", "", ""
