"""Opt-in real Pi/Docker rehearsal with synthetic completions and private fixtures."""

import json
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.test import override_settings
from django.utils.translation import gettext as _

from agent.gateway import GatewayHandler
from agent.models import AgentGoal, AgentRun
from agent.runtime import run_agent_runtime
from agent.sandbox import container_name, control, inspect_container, remove_container
from agent.scheduling import make_run
from agent.workspace_storage import delete_workspace_backups


class Command(BaseCommand):
    help = "Rehearse five real Pi runs, sixth-run admission, isolation and cold restore without calling Poe"

    def add_arguments(self, parser):
        parser.add_argument(
            "--s3",
            action="store_true",
            help="Use configured S3 for synthetic checkpoints and delete them afterward",
        )

    def handle(self, *args, **options):
        if (
            not isinstance(default_storage, FileSystemStorage)
            or not settings.AGENT_ENABLED
        ):
            raise CommandError(
                _("Use isolated agent.e2e_settings with filesystem media storage")
            )
        token = uuid.uuid4().hex[:10]
        root = Path(settings.AGENT_STATE_ROOT).resolve() / ("smoke-" + token)
        root.mkdir(parents=True, mode=0o700)
        owner = get_user_model().objects.create(
            username="agent_e2e_smoke_" + token,
            is_superuser=True,
            is_staff=True,
            is_active=True,
        )
        goals = []
        with override_settings(
            AGENT_STATE_ROOT=str(root),
            AGENT_MAX_CONCURRENT_RUNS=5,
            AGENT_WORKSPACE_STORAGE_ALIAS=(
                "" if options["s3"] else settings.AGENT_WORKSPACE_STORAGE_ALIAS
            ),
        ):
            try:
                for index in range(6):
                    goals.append(
                        AgentGoal.objects.create(
                            owner=owner,
                            title="Synthetic capacity rehearsal",
                            prompt="Synthetic test",
                            is_chat=True,
                            model="Gemini-3-Flash",
                            review_model="Claude-Opus-4.8",
                        )
                    )
                with patch.object(GatewayHandler, "completion", self.completion):
                    self.rehearse(goals)
            finally:
                # Remove synthetic backups even when an assertion fails. The
                # isolated container has no user workspaces and can be discarded.
                try:
                    if inspect_container():
                        remove_container()
                    for goal in goals:
                        delete_workspace_backups(goal)
                finally:
                    AgentRun.objects.filter(goal__owner=owner).delete()
                    AgentGoal.objects.filter(owner=owner).delete()
                    owner.delete()
        self.stdout.write(
            self.style.SUCCESS(_("Five-slot real Pi/Docker rehearsal passed"))
        )
        self.stdout.write(
            _("Synthetic controller logs remain at %(path)s") % {"path": str(root)}
        )

    @staticmethod
    def completion(handler, run, payload):
        messages = payload["messages"]
        user = next(
            message for message in reversed(messages) if message["role"] == "user"
        )
        restore = "SMOKE_RESTORE" in json.dumps(user["content"])
        command = (
            'cat durable.txt "$TMPDIR/scratch.txt"; test -x ref'
            if restore
            else 'printf durable > durable.txt; printf temporary > "$TMPDIR/scratch.txt"; '
            "printf 'int main(){return 0;}\\n' > ref.cpp; g++ ref.cpp -o ref; ./ref; sleep 20"
        )
        if messages[-1]["role"] == "tool":
            # Fail the fixture when bash reports compiler/restore errors; a fake
            # completion must not turn a broken command into a successful run.
            output = json.dumps(messages[-1]["content"])
            if "non-zero" in output or "No such file" in output:
                raise RuntimeError("Synthetic bash command failed: " + output[:1000])
            delta = {"role": "assistant", "content": "Synthetic check finished."}
            finish = "stop"
        else:
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "smoke_" + uuid.uuid4().hex,
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps(
                                {"command": command, "timeout": 60}
                            ),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        common = {
            "id": "synthetic-" + uuid.uuid4().hex,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": payload["model"],
        }
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        for choice in [
            {"index": 0, "delta": delta, "finish_reason": None},
            {"index": 0, "delta": {}, "finish_reason": finish},
        ]:
            handler.wfile.write(
                (
                    "data: " + json.dumps({**common, "choices": [choice]}) + "\n\n"
                ).encode()
            )
        handler.wfile.write(b"data: [DONE]\n\n")
        handler.wfile.flush()

    @staticmethod
    def execute_run(run_id):
        close_old_connections()
        try:
            return run_agent_runtime(run_id)
        finally:
            close_old_connections()

    def rehearse(self, goals):
        runs = [make_run(goal.id, "SMOKE_CAPACITY") for goal in goals]
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(self.execute_run, run.id) for run in runs[:5]]
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    sessions = (control("status") or {}).get("sessions", [])
                    if sum(bool(session.get("runId")) for session in sessions) == 5:
                        break
                except RuntimeError:
                    pass
                time.sleep(0.2)
            else:
                raise CommandError(_("Five simultaneous Pi sessions were not observed"))
            self.stdout.write(_("PASS five simultaneous real Pi processes"))
            if self.execute_run(runs[5].id):
                raise CommandError(_("Sixth run bypassed admission control"))
            runs[5].refresh_from_db()
            if runs[5].status != "queued":
                raise CommandError(_("Sixth run must remain queued"))
            self.stdout.write(_("PASS sixth run remains queued"))
            for future in futures:
                if not future.result(timeout=90):
                    raise CommandError(_("A concurrent Pi run failed"))
        if not self.execute_run(runs[5].id):
            raise CommandError(_("Sixth run failed after capacity became available"))
        self.stdout.write(_("PASS all six runs compiled and completed"))

        # Read actual exported file content rather than trusting the model reply.
        for run in runs:
            directory = Path(settings.AGENT_STATE_ROOT) / ("g" + str(run.goal_id))
            if not directory.exists():
                raise CommandError(_("Runtime session export is missing"))
            self.verify_files(run.goal_id)
        remove_container()
        restored = make_run(goals[0].id, "SMOKE_RESTORE")
        if not self.execute_run(restored.id):
            raise CommandError(_("Cold restore run failed"))
        self.verify_files(goals[0].id)
        self.stdout.write(_("PASS restored workspace, temporary files and executable"))

    @staticmethod
    def verify_files(goal_id):
        base = "/workspaces/t%d" % goal_id
        result = subprocess.run(
            [
                "docker",
                "exec",
                "--user",
                "%d:%d" % (100000 + goal_id, 100000 + goal_id),
                container_name(),
                "bash",
                "-c",
                'test -x "$1/work/ref" && cat "$1/work/durable.txt" "$1/tmp/scratch.txt"',
                "verify",
                base,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.stdout != "durabletemporary":
            raise CommandError(_("Workspace files do not match the synthetic fixture"))
