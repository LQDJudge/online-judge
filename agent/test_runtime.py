import io
import json
import tempfile
import uuid
from contextlib import ExitStack, nullcontext
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from django.utils.translation import gettext as _

from billiard.exceptions import SoftTimeLimitExceeded

from agent.runtime import run_agent_runtime, validate_final_reply
from agent.tasks import publish_run


class RuntimeCompletionTests(SimpleTestCase):
    @override_settings(AGENT_RUN_TIMEOUT=1800, AGENT_QUEUE="agent-tests")
    def test_task_limits_allow_runtime_and_cleanup(self):
        run = MagicMock()
        run.id = uuid.uuid4()
        with patch("agent.tasks.run_agent.apply_async") as dispatch:
            publish_run(run)
        dispatch.assert_called_once_with(
            args=[str(run.id)],
            queue="agent-tests",
            soft_time_limit=2130,
            time_limit=2160,
        )

    def test_empty_or_unfinished_reply_cannot_complete_a_run(self):
        for message in (
            None,
            {"content": [], "stopReason": "stop"},
            {"content": [{"type": "text", "text": " \n"}], "stopReason": "stop"},
            {"content": [{"type": "thinking", "thinking": "Internal reasoning"}]},
            {
                "content": [{"type": "toolCall", "name": "read_site"}],
                "stopReason": "toolUse",
            },
        ):
            with self.subTest(message=message), self.assertRaisesMessage(
                RuntimeError,
                _(
                    "The model stopped without a reply. Please retry or choose another model."
                ),
            ):
                validate_final_reply(message)

    def test_provider_error_is_retained_even_with_partial_text(self):
        with self.assertRaisesRegex(RuntimeError, "Provider unavailable"):
            validate_final_reply(
                {
                    "content": [{"type": "text", "text": "Partial answer"}],
                    "stopReason": "error",
                    "errorMessage": "Provider unavailable",
                }
            )

    def test_actual_reply_can_complete_a_run(self):
        validate_final_reply(
            {
                "content": [
                    {"type": "text", "text": "The statement has not been updated."}
                ],
                "stopReason": "stop",
            }
        )

    def test_empty_provider_response_is_failed_instead_of_succeeded(self):
        self.assert_runtime_failure(
            "failed",
            _(
                "The model stopped without a reply. Please retry or choose another model."
            ),
        )

    def test_soft_timeout_marks_terminal_state_and_cleans_up(self):
        with patch("agent.runtime.queue.Queue") as queue:
            queue.return_value.get.side_effect = SoftTimeLimitExceeded()
            self.assert_runtime_failure(
                "timed_out",
                _(
                    "Agent run reached its time limit and was stopped. You can send another message to continue."
                ),
            )

    def test_success_holds_supervisor_lease_until_session_and_checkpoint_are_saved(
        self,
    ):
        self.assert_runtime_failure("succeeded", "", success=True)

    def assert_runtime_failure(self, expected_status, expected_error, success=False):
        run = MagicMock()
        run.id = uuid.uuid4()
        run.goal_id = 13
        run.purpose = "authoring"
        run.goal.owner.username = "runtime-test"
        run.result = {}
        run.goal.is_chat = True
        run.prompt = "Have you updated the statement?"
        run.model = "Gemini-3-Flash"
        run.review_model = "Claude-Opus-4.8"
        run.status = "running"
        run.cancel_requested = False
        run.expires_at = timezone.now() + timedelta(seconds=60)
        process = MagicMock()
        process.stdin = io.StringIO()
        process.stderr = io.StringIO()
        process.stdout = io.StringIO(
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": (
                            [{"type": "text", "text": "Done"}] if success else []
                        ),
                        "stopReason": "stop",
                    },
                }
            )
            + "\n"
            + json.dumps({"type": "agent_settled"})
            + "\n"
        )
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            stack.enter_context(
                override_settings(AGENT_ENABLED=True, AGENT_STATE_ROOT=root)
            )
            stack.enter_context(patch("agent.runtime.claim_run", return_value=run))
            stack.enter_context(patch("agent.runtime.os.getuid", return_value=1000))
            stack.enter_context(
                patch("agent.runtime.docker_command", return_value=["docker"])
            )
            stack.enter_context(
                patch("agent.runtime.subprocess.Popen", return_value=process)
            )
            stack.enter_context(
                patch("agent.runtime.write_skill_bundle", return_value="test-skills")
            )
            stack.enter_context(
                patch(
                    "agent.runtime.run_instructions",
                    return_value="Test workflow",
                )
            )
            stack.enter_context(patch("agent.runtime.stage_attachments"))
            stack.enter_context(patch("agent.runtime.ensure_sandbox"))
            lifecycle = []

            def checkpoint(*args):
                lifecycle.append("checkpoint")
                return True

            stack.enter_context(
                patch("agent.runtime.backup_workspace", side_effect=checkpoint)
            )
            stack.enter_context(
                patch(
                    "agent.runtime.control",
                    side_effect=lambda name, *args, **kwargs: lifecycle.append(name),
                )
            )
            stack.enter_context(
                patch(
                    "agent.runtime.transaction.atomic",
                    side_effect=lambda: nullcontext(),
                )
            )
            goals = stack.enter_context(patch("agent.runtime.AgentGoal.objects"))
            goals.filter.return_value.exists.return_value = False
            goals.select_for_update.return_value.only.return_value.get.return_value.state = (
                "active"
            )
            stack.enter_context(patch("agent.runtime.record_event"))
            stack.enter_context(patch("agent.runtime.prompt_images", return_value=[]))
            stack.enter_context(patch("agent.runtime.GatewayServer"))
            stack.enter_context(patch("agent.runtime.os.chmod"))
            stack.enter_context(patch("agent.runtime.AssistantStream"))
            stack.enter_context(patch("agent.runtime.publish_statuses"))
            stopped = stack.enter_context(patch("agent.runtime.stop_container"))
            stack.enter_context(patch("agent.runtime.logger"))
            saved = stack.enter_context(
                patch(
                    "agent.runtime.save_session",
                    side_effect=lambda *args: lifecycle.append("session"),
                )
            )
            completed = stack.enter_context(patch("agent.runtime.complete_finite_goal"))
            objects = stack.enter_context(patch("agent.runtime.AgentRun.objects"))
            objects.only.return_value.get.return_value = run
            objects.filter.return_value.exists.return_value = False
            self.assertEqual(run_agent_runtime(run.id), success)
            final = objects.filter.return_value.update.call_args.kwargs
            self.assertEqual(final["status"], expected_status)
            self.assertIn(expected_error, final["error"])
            if success:
                self.assertEqual(
                    lifecycle, ["quiesce", "session", "checkpoint", "finish"]
                )
                stopped.assert_not_called()
                saved.assert_called_once()
                completed.assert_called_once_with(run.goal_id)
            else:
                stopped.assert_called_once_with(run.id)
                saved.assert_not_called()
                completed.assert_not_called()
            process.communicate.assert_called_once_with(timeout=5)
            self.assertEqual(final["token_digest"], "")
            self.assertFalse((Path(root) / "g13" / "session.jsonl").exists())
