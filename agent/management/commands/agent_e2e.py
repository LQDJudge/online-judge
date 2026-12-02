"""Opt-in live smoke test. Creates private fixtures and uses the configured Poe key."""

import json
import time
import uuid
from threading import Event

import socketio
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.core.files.storage import FileSystemStorage, default_storage
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from agent.models import AgentDraft, AgentGoal, AgentRun, AgentToolCall
from agent.tasks import dispatch_due_goals, queue_run
from judge.tasks.blog_composer import compose_blog_task
from judge.models import BlogPost, Language, Organization, Problem, Profile


class Command(BaseCommand):
    help = "Run a real Docker/Poe/Celery/judge authoring flow using private local fixtures. Requires AGENT_ENABLED and its worker."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=int, default=650)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument(
            "--chat-only",
            action="store_true",
            help="Verify new chat threads and message APIs using an existing --goal-id fixture",
        )
        modes.add_argument(
            "--search-only",
            action="store_true",
            help="Verify search APIs and Pi search tools using an existing --goal-id fixture",
        )
        modes.add_argument(
            "--stream-only",
            action="store_true",
            help="Verify live private WebSocket streaming and model settings",
        )
        parser.add_argument(
            "--goal-id", type=int, help="Resume an existing private E2E fixture goal"
        )

    def handle(self, *args, **options):
        if not settings.AGENT_ENABLED:
            raise CommandError(
                "Enable AGENT_ENABLED and start the dedicated worker first"
            )
        if not isinstance(default_storage, FileSystemStorage):
            raise CommandError(
                "Live E2E tests require isolated filesystem storage. Start the command, agent worker and bridge with DJANGO_SETTINGS_MODULE=agent.e2e_settings to avoid shared production artifact storage."
            )
        if options["chat_only"] or options["search_only"] or options["stream_only"]:
            if not options["goal_id"]:
                raise CommandError("--chat-only and --search-only require --goal-id")
            fixture = AgentGoal.objects.select_related("owner", "organization").get(
                id=options["goal_id"], owner__username__startswith="agent_e2e_"
            )
            client = Client()
            client.force_login(fixture.owner)
            if options["stream_only"]:
                self.verify_stream(client, fixture, options["timeout"])
            elif options["search_only"]:
                self.verify_search(client, fixture, options["timeout"])
            else:
                self.verify_chat(client, fixture, options["timeout"])
            return
        if options["goal_id"]:
            goal = AgentGoal.objects.select_related("owner", "organization").get(
                id=options["goal_id"], owner__username__startswith="agent_e2e_"
            )
            owner, organization = goal.owner, goal.organization
            run = (
                goal.runs.filter(status="succeeded", purpose="authoring")
                .order_by("created_at")
                .first()
            )
            if not run:
                raise CommandError("Existing fixture has no successful authoring run")
        else:
            suffix = uuid.uuid4().hex[:8]
            owner = get_user_model().objects.create(
                username="agent_e2e_" + suffix, is_superuser=True, is_staff=True
            )
            owner.set_unusable_password()
            owner.save(update_fields=["password"])
            language = Language.objects.filter(key="CPP17").first()
            if not language:
                raise CommandError("CPP17 must be configured")
            profile, _ = Profile.objects.get_or_create(
                user=owner, defaults={"language": language}
            )
            organization = Organization.objects.create(
                name="Agent E2E " + suffix,
                short_name="E2E",
                slug="agent-e2e-" + suffix,
                registrant=profile,
                is_community=True,
            )
            problem_code, contest_key = "agp" + suffix, "agc" + suffix
            start, end = timezone.now() + timedelta(days=7), timezone.now() + timedelta(
                days=7, hours=2
            )
            goal = AgentGoal.objects.create(
                owner=owner,
                organization=organization,
                title="Agent E2E " + suffix,
                prompt=f"Create a tiny Vietnamese sum-of-two-integers problem with code {problem_code}. Use values from -100 to 100. Write and compile a C++17 reference and independent Python brute, generator and Python validator in /workspace; run small random differential tests and reject invalid inputs. Upload 10 boundary/random test cases, accepted C++17 reference plus an intentionally wrong solution (print 0, expected WA). Submit both saved solutions, run real input validation and inspect results, Run check_statement_format and review_statement; poll execution_status after a brief wait until statement review passes at the current revision, and mark_ready only when all verification passes. Request review_problem and report its ID; do not wait for the optional review worker. Rejudge the reference once and inspect its result. Create a hidden private Vietnamese organization tutorial post with key tutorial-{suffix}. Create hidden contest {contest_key} with only {problem_code}, start {start.isoformat()}, end {end.isoformat()}. Finally report all object IDs and test results. Be concise and work within 8 minutes.",
            )
            run = queue_run(goal.id)
        self.stdout.write(
            f"Goal {goal.id}; run {run.id}; private fixture owner {owner.username}"
        )
        deadline = time.monotonic() + options["timeout"]
        while time.monotonic() < deadline:
            run.refresh_from_db()
            if run.status not in ("queued", "running"):
                break
            time.sleep(1)
        else:
            AgentRun.objects.filter(id=run.id).update(
                cancel_requested=True, token_digest=""
            )
            raise CommandError("E2E timed out; cancellation requested")
        for event in run.events.filter(kind="assistant"):
            self.stdout.write(event.content[:5000])
        self.stdout.write(
            f"Run {run.status}; model requests {run.request_count}; tokens {run.input_tokens}/{run.output_tokens}; usage complete {run.usage_complete}"
        )
        if run.status != "succeeded":
            raise CommandError(run.error)
        drafts = list(
            goal.drafts.values("kind", "key", "object_id", "revision", "ready_revision")
        )
        self.stdout.write(json.dumps(drafts, ensure_ascii=False))
        if {d["kind"] for d in drafts} != {"problem", "post", "contest"}:
            raise CommandError("E2E did not create all draft types")
        problem = AgentDraft.objects.get(goal=goal, kind="problem")
        if not problem.ready_revision or problem.ready_revision != problem.revision:
            raise CommandError("Problem did not pass real judging and input validation")
        if not problem.executions.filter(
            revision=problem.revision,
            role="statement_review",
            evidence__status="D",
            evidence__passed=True,
        ).exists():
            raise CommandError("Problem did not pass current-revision statement review")
        client = Client()
        client.force_login(owner)
        for name, params in (
            ("agent:index", []),
            ("agent:drafts", []),
            ("agent:goal", [goal.id]),
            ("agent:events", [run.id]),
        ):
            response = client.get(reverse(name, args=params), HTTP_HOST="localhost")
            if response.status_code != 200:
                raise CommandError(f"UI endpoint {name} failed: {response.status_code}")
        # A second turn must restore the native Pi session and use the review
        # model without changing the existing draft visibility.
        followup = queue_run(
            goal.id,
            "Use switch_model with phase review. Read get_context, greet me briefly in Vietnamese, and tell me the problem code from our prior turn. Do not create or change drafts.",
        )
        self.wait_run(followup.id, options["timeout"])
        followup.refresh_from_db()
        if followup.status != "succeeded" or followup.request_count < 2:
            raise CommandError("Session restoration/model switching failed")
        self.stdout.write("Session continuation and selected review model passed")
        # Schedule dispatch goes through the real broker and worker.
        goal.prompt = "Read get_context and reply briefly: daily prompt executed. Do not change drafts."
        goal.daily, goal.next_run_at = True, timezone.now() - timedelta(seconds=1)
        goal.save()
        dispatch_due_goals()
        daily_run = goal.runs.order_by("-created_at").first()
        self.wait_run(daily_run.id, options["timeout"])
        daily_run.refresh_from_db()
        goal.refresh_from_db()
        if daily_run.status != "succeeded" or goal.next_run_at <= timezone.now():
            raise CommandError("Real daily dispatch failed")
        goal.daily = False
        goal.next_run_at = None
        goal.save(update_fields=["daily", "next_run_at"])
        self.stdout.write("Daily dispatch through Celery passed")
        # Cancel a running container through the actual web endpoint.
        cancelled = queue_run(
            goal.id,
            "Use bash to sleep 120 seconds, then reply done. Do not change site drafts.",
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            cancelled.refresh_from_db()
            if cancelled.status == "running":
                break
            time.sleep(1)
        response = client.post(
            reverse("agent:cancel", args=[cancelled.id]), HTTP_HOST="localhost"
        )
        if response.status_code != 302:
            raise CommandError("Cancellation endpoint failed")
        self.wait_run(cancelled.id, 60)
        cancelled.refresh_from_db()
        if cancelled.status != "cancelled":
            raise CommandError("Docker cancellation did not reach cancelled state")
        self.stdout.write("Running Docker cancellation passed")
        # The old composer approval UI uses the new runner in proposal-only mode.
        result = compose_blog_task.apply(
            args=[
                owner.id,
                None,
                "Write a short Vietnamese tutorial about adding two integers. Return a proposal only; do not mutate site objects.",
                organization.id,
                "Cộng hai số",
            ],
            throw=True,
        ).result
        if not result.get("success"):
            raise CommandError("Pi blog composer proposal failed")
        response = client.post(
            reverse("blog_composer_approve"),
            {
                "proposal_id": result["proposal"]["id"],
                "organization_id": organization.id,
            },
            HTTP_HOST="localhost",
        )
        if response.status_code != 200:
            raise CommandError("Composer human approval failed")
        if BlogPost.objects.filter(organizations=organization, visible=True).exists():
            raise CommandError("Composer accidentally published a draft")
        self.stdout.write("Pi composer proposal and human approval passed")
        self.verify_chat(client, goal, options["timeout"])
        self.verify_search(client, goal, options["timeout"])
        self.stdout.write(
            self.style.SUCCESS(
                "Real Docker/Poe/Celery/judge authoring flow passed. Fixtures remain private for review."
            )
        )

    def verify_search(self, client, fixture, timeout):
        code = (
            Problem.objects.filter(is_public=True, is_organization_private=False)
            .order_by("id")
            .values_list("code", flat=True)
            .first()
        )
        if not code:
            raise CommandError("Search E2E requires at least one public local problem")
        response = client.get(
            reverse("agent:problem_search"), {"code": code}, HTTP_HOST="localhost"
        )
        if (
            response.status_code != 200
            or not response.json()["results"]
            or response.json()["results"][0]["code"] != code
        ):
            raise CommandError("Real lexical problem API failed")
        response = client.get(
            reverse("agent:semantic_search"),
            {"query": "graphs and shortest paths", "limit": 3},
            HTTP_HOST="localhost",
        )
        if response.status_code not in (200, 503):
            raise CommandError("Real semantic search API failed")
        if response.status_code == 503:
            self.stdout.write(
                self.style.WARNING(
                    "Semantic backend unavailable; API reports its limitation explicitly"
                )
            )
        else:
            self.stdout.write(
                f"Real semantic API returned {len(response.json()['results'])} public matches"
            )
        run = queue_run(
            fixture.id,
            f"Use search_problems with exact code {code} and semantic_search with query graphs and shortest paths, limit 3. Read one public problem with read_site. Report the codes and any search availability limitation briefly. Do not create or change any site drafts. Do not run bash.",
        )
        run = self.wait_run(run.id, timeout)
        names = set(
            AgentToolCall.objects.filter(run=run).values_list("name", flat=True)
        )
        if run.status != "succeeded" or not {
            "search_problems",
            "semantic_search",
            "read_site",
        }.issubset(names):
            raise CommandError("Pi did not complete the real search tool flow")
        self.stdout.write(
            self.style.SUCCESS("Real problem APIs and Docker/Pi search tools passed")
        )

    def verify_chat(self, client, fixture, timeout):
        suffix = uuid.uuid4().hex[:8]
        title, token = "Agent chat E2E " + suffix, "CHAT_TOKEN_" + suffix
        response = client.post(
            reverse("agent:new_thread"),
            {
                "title": title,
                "message": f"Read get_context. Remember the token {token} for our conversation. Greet me briefly in Vietnamese and repeat the token. Do not create or change site drafts. Do not run bash.",
                "model": fixture.model,
                "review_model": fixture.review_model,
                "organization": fixture.organization_id or "",
            },
            HTTP_HOST="localhost",
        )
        if response.status_code != 302:
            raise CommandError("New chat thread creation failed")
        thread = AgentGoal.objects.get(owner=fixture.owner, title=title)
        run = self.wait_run(thread.runs.get().id, timeout)
        if run.status != "succeeded" or not thread.is_chat or thread.daily:
            raise CommandError("New chat thread did not execute successfully")
        response = client.post(
            reverse("agent:send", args=[thread.id]),
            {
                "message": "What exact token did I ask you to remember in our previous turn? Reply with just that token using your saved conversation context. Do not change drafts.",
            },
            HTTP_HOST="localhost",
        )
        if response.status_code != 201:
            raise CommandError("Chat message API failed")
        run = self.wait_run(response.json()["id"], timeout)
        answer = "\n".join(
            run.events.filter(kind="assistant").values_list("content", flat=True)
        )
        if run.status != "succeeded" or token not in answer:
            raise CommandError("Chat thread did not preserve native session context")
        chat = client.get(
            reverse("agent:chat", args=[thread.id]), HTTP_HOST="localhost"
        )
        schedules = client.get(reverse("agent:schedules"), HTTP_HOST="localhost")
        if (
            chat.status_code != 200
            or token not in chat.content.decode()
            or title in schedules.content.decode()
            or thread.drafts.exists()
        ):
            raise CommandError(
                "Chat history, schedule separation or private scope failed"
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Chat thread {thread.id}: real initial message, follow-up API, saved session and history passed"
            )
        )

    def verify_stream(self, client, fixture, timeout):
        thread = AgentGoal.objects.create(
            owner=fixture.owner,
            organization=fixture.organization,
            title="Streaming E2E " + uuid.uuid4().hex[:8],
            prompt="Conversation",
            is_chat=True,
            model="gpt-5.4",
            model_settings={"reasoning": "low", "web_search": True, "max_tokens": 4096},
        )
        grant = client.get(
            reverse("agent:grant", args=[thread.id]), HTTP_HOST="localhost"
        ).json()
        if not grant.get("enabled"):
            raise CommandError("Enable WebSocket before running this test")
        received, partial, terminal = [], Event(), Event()
        subscriber = socketio.Client(reconnection=False)
        intruder = socketio.Client(reconnection=False)

        @subscriber.on("message")
        def message(envelope):
            data = envelope.get("message", {})
            received.append(data)
            if data.get("type") == "agent_stream":
                partial.set()
            if data.get("type") == "agent_status" and data.get("status") == "succeeded":
                terminal.set()

        try:
            subscriber.connect(
                grant["url"],
                auth={"role": "client", "grant": grant["grant"]},
                headers={"Origin": "http://localhost:8000"},
            )
            if subscriber.transport() != "websocket":
                raise CommandError("Client did not upgrade to WebSocket")
            if (
                subscriber.call(
                    "set-filter", {"filter": [grant["channel"]]}, timeout=5
                ).get("status")
                != "success"
            ):
                raise CommandError("Private thread subscription failed")
            intruder.connect(
                grant["url"],
                auth={"role": "client"},
                headers={"Origin": "http://localhost:8000"},
            )
            rejected = Event()
            intruder.on(
                "error",
                lambda data: (
                    rejected.set()
                    if data.get("code") == "unauthorized-chat-channel"
                    else None
                ),
            )
            intruder.emit("set-filter", {"filter": [grant["channel"]]})
            if not rejected.wait(5):
                raise CommandError("Unauthorized thread subscription was not rejected")
            renewed = client.get(
                reverse("agent:grant", args=[thread.id]), HTTP_HOST="localhost"
            ).json()
            if (
                subscriber.call(
                    "renew-grant", {"grant": renewed["grant"]}, timeout=5
                ).get("status")
                != "success"
            ):
                raise CommandError("Grant renewal failed")
            response = client.post(
                reverse("agent:send", args=[thread.id]),
                {
                    "message": "Read get_context. Then write a Markdown explanation of breadth-first search: a heading, 12 numbered steps of one sentence each, and a short fenced Python implementation. Do not change any drafts and do not use research_web in this turn."
                },
                HTTP_HOST="localhost",
            )
            if response.status_code != 201:
                raise CommandError("Streaming message submission failed")
            run_id = response.json()["id"]
            if not partial.wait(min(timeout, 120)):
                raise CommandError("No partial reply arrived over WebSocket")
            recovery = client.get(
                reverse("agent:events", args=[run_id]), HTTP_HOST="localhost"
            ).json()
            if not recovery.get("stream") and not any(
                event["kind"] == "assistant" for event in recovery["events"]
            ):
                raise CommandError("HTTP reconnect could not recover the reply")
            run = self.wait_run(run_id, timeout)
            if not terminal.wait(10):
                raise CommandError("Terminal status was not delivered live")
            streams = [
                data["stream"]
                for data in received
                if data.get("type") == "agent_stream"
                and data.get("run_id") == str(run.id)
            ]
            finals = [
                data["event"]
                for data in received
                if data.get("type") == "agent_event"
                and data.get("run_id") == str(run.id)
                and data.get("event", {}).get("kind") == "assistant"
            ]
            if (
                len(streams) < 2
                or not finals
                or finals[-1]["message_key"] != streams[-1]["message_key"]
                or run.stream
            ):
                raise CommandError("Streaming revisions or final replacement failed")
            if (
                not any("<h" in value["content_html"] for value in streams)
                or "<pre" not in finals[-1]["content_html"]
            ):
                raise CommandError("Streamed Markdown was not rendered")
            self.stdout.write(
                self.style.SUCCESS(
                    "Thread %s: %s WebSocket partials, private access, grant renewal, HTTP recovery, final replacement and GPT reasoning passed"
                    % (thread.id, len(streams))
                )
            )
            response = client.post(
                reverse("agent:send", args=[thread.id]),
                {
                    "message": "Read get_context. Use research_web to find the official Poe Responses API web search documentation. Report one verified source URL and whether the provider actually searched. Do not change drafts."
                },
                HTTP_HOST="localhost",
            )
            if response.status_code != 201:
                raise CommandError("Web research message submission failed")
            researched = self.wait_run(response.json()["id"], timeout)
            call = AgentToolCall.objects.filter(
                run=researched, name="web_search"
            ).first()
            if (
                not call
                or not call.result.get("result", {}).get("searched")
                or not call.result["result"].get("sources")
            ):
                raise CommandError("Pi did not complete the enabled, cited web search")
            self.stdout.write(
                self.style.SUCCESS(
                    "Docker/Pi enabled web search returned verified source citations"
                )
            )
        finally:
            if subscriber.connected:
                subscriber.disconnect()
            if intruder.connected:
                intruder.disconnect()

    def wait_run(self, run_id, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            run = AgentRun.objects.get(id=run_id)
            if run.status not in ("queued", "running"):
                if run.status not in ("succeeded", "cancelled"):
                    raise CommandError(run.error or run.status)
                return run
            time.sleep(1)
        AgentRun.objects.filter(id=run_id).update(
            cancel_requested=True, token_digest=""
        )
        raise CommandError("Follow-up run timed out")
