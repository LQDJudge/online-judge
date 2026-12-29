from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_list import JudgeList
from judge.models import (
    ContestParticipation,
    ProblemData,
    Submission,
)
from judge.tests import test_contest_spectator_submit as spectator
from judge.tests.bridge_server import bridge_listener
from judge.tests.test_bridge_reliability import FakeJudge


@override_settings(USE_ML=False)
class EditorRunTests(TestCase):
    fixtures = ["language_small"]
    _profile = spectator.ContestSpectatorSubmitTest._profile
    _set_current_participation = (
        spectator.ContestSpectatorSubmitTest._set_current_participation
    )

    def setUp(self):
        spectator.ContestSpectatorSubmitTest.setUp(self)
        cache.clear()
        self.user = self._profile("solver")
        self.client.force_login(self.user.user)
        self.url = reverse("problem_run", args=[self.problem.code])
        self.data = {
            "action": "start",
            "language": "PY3",
            "source": "print(input())",
            "stdin": "4",
        }

    def join(self, role=ContestParticipation.LIVE):
        return self._set_current_participation(
            self.user, role, real_start=timezone.now()
        )

    def test_web_bridge_ownership_limits_and_file_io(self):
        self.join()
        ProblemData.objects.create(
            problem=self.problem, fileio_input="SUM.INP", fileio_output="SUM.OUT"
        )
        pool = JudgeList()
        judge = FakeJudge(problems=[self.problem.code])
        judge.invocation_protocol = 1
        pool.register(judge)
        address = self.enterContext(bridge_listener(DjangoHandler, pool))
        self.enterContext(override_settings(BRIDGED_DJANGO_CONNECT=address))
        start = self.client.post(
            self.url, {**self.data, "limits": "ignored", "file_io": "ignored"}
        )
        self.assertEqual(start.status_code, 202)
        token = start.json()["id"]
        packet = judge.sent[0]
        self.assertEqual(packet["name"], "custom-invocation-request")
        self.assertEqual(
            packet["request"],
            {
                "language": "PY3",
                "source": "print(input())",
                "stdin": "4",
                "limits": {
                    "cpu_seconds": 1,
                    "wall_seconds": 3,
                    "memory_kib": 65536,
                    "output_bytes": 65536,
                },
            },
        )
        poll = {"action": "status", "id": token}
        self.assertEqual(self.client.post(self.url, poll).json()["status"], "RUNNING")
        self.assertEqual(self.client.post(self.url, self.data).status_code, 429)
        with patch("time.time", return_value=timezone.now().timestamp() + 4):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 409)
        other = Client()
        other.force_login(self._profile("other").user)
        self.assertEqual(
            other.post(self.url, {**poll, "action": "cancel"}).status_code, 404
        )
        self.assertEqual(len(judge.sent), 1)
        pool.invocations.complete(
            judge,
            {
                "request-id": token,
                "result": {
                    "status": "EXIT_ZERO",
                    "stdout": "4",
                    "time": 0.01,
                    "memory": 128,
                    "stdout_b64": "not exposed",
                },
            },
        )
        self.assertEqual(other.post(self.url, poll).status_code, 404)
        self.assertEqual(
            self.client.post(self.url, poll).json(),
            {"status": "EXIT_ZERO", "stdout": "4", "time": 0.01, "memory": 128},
        )
        self.assertFalse(Submission.objects.exists())

    def test_access_and_input_validation_precede_quota_and_dispatch(self):
        self.assertEqual(Client().post(self.url, self.data).status_code, 302)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        self.join()
        self.assertEqual(
            Client(enforce_csrf_checks=True).post(self.url, self.data).status_code, 403
        )
        for bad in (
            {"language": "JAVA"},
            {"source": " "},
            {"stdin": "é" * 131073},
            {"source": "x" * 65537},
        ):
            self.assertEqual(
                self.client.post(self.url, {**self.data, **bad}).status_code, 400
            )
        with patch("judge.invocation.bridge", return_value={"status": "QUEUED"}):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 202)
        self.problem.banned_users.add(self.user)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)

    def test_spectator_cannot_use_editor_as_bypass(self):
        self.join(ContestParticipation.SPECTATE)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)

    def test_cooldown_and_no_judge(self):
        self.contest.rate_limit = 1
        self.contest.save()
        self.join()
        with patch(
            "judge.views.problem.last_nth_submitted_date_in_contest",
            return_value=timezone.now(),
        ):
            response = self.client.post(self.url, self.data)
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response)
        self.judge.runtimes.clear()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 400)

    def test_start_quota_does_not_block_status_or_cancel(self):
        self.join()
        with patch(
            "judge.invocation.bridge", return_value={"status": "QUEUED"}
        ) as bridge:
            self.assertEqual(self.client.post(self.url, self.data).status_code, 202)
            response = self.client.post(self.url, self.data)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response["Retry-After"], "3")
            self.assertEqual(response.json()["status"], "RATE_LIMITED")
            bridge.assert_called_once()
            for action in ("status", "cancel"):
                response = self.client.post(
                    self.url, {"action": action, "id": "a" * 32}
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(bridge.call_args.args[0]["action"], action)

    def test_cache_outage_does_not_dispatch(self):
        self.join()
        with patch("judge.invocation.bridge") as bridge, patch(
            "judge.utils.ratelimit._rate_cache", side_effect=OSError
        ), self.assertLogs(level="WARNING"):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 503)
            bridge.assert_not_called()


class EditorSchedulingTests(SimpleTestCase):
    def setUp(self):
        self.pool = JudgeList()
        self.queue = self.pool.invocations
        self.worker = self.add_worker(0)

    def add_worker(self, index):
        worker = FakeJudge(name=str(index), load=index)
        worker.invocation_protocol = 1
        self.pool.register(worker)
        return worker

    def enqueue(self, n):
        return self.queue.enqueue(
            str(n), n, "aplusb", {"language": "PY3", "source": "private"}
        )

    def poll(self, n, cancel=False):
        return self.queue.lookup(str(n), n, "aplusb", cancel)["status"]

    def complete(self, n):
        self.queue.complete(
            self.worker, {"request-id": str(n), "result": {"status": "EXIT_ZERO"}}
        )

    def test_graded_work_first_then_run_with_matching_owner_only(self):
        self.pool.judge(100, "aplusb", "PY3", "x", None, 0)
        self.enqueue(1)
        self.pool.judge(101, "aplusb", "PY3", "x", None, 4)
        self.pool.on_judge_free(self.worker, 100)
        self.assertEqual(self.worker.submitted, [100, 101])
        self.assertEqual(self.poll(1), "QUEUED")
        self.pool.on_judge_free(self.worker, 101)
        self.assertEqual(self.poll(1), "RUNNING")
        self.complete(999)
        self.assertTrue(self.worker.working)
        self.assertEqual(self.poll(1, True), "STOPPING")
        self.assertEqual(self.worker.sent[-1]["name"], "terminate-custom-invocation")
        self.assertTrue(self.worker.working)
        self.complete(1)
        self.assertEqual(self.poll(1), "CANCELLED")
        self.assertFalse(self.worker.working)

    @override_settings(INVOCATION_QUEUE_SIZE=1)
    def test_one_fifth_cap_and_bounded_queue(self):
        for i in range(1, 10):
            self.add_worker(i)
        for i in range(3):
            self.enqueue(i)
        self.assertEqual(len(self.queue.active), 2)
        self.assertEqual(self.enqueue(3)["status"], "BUSY")
        self.assertEqual(self.poll(2, True), "CANCELLED")
        self.enqueue(3)
        self.assertNotIn("private", str(self.pool.status(detail=True)))
        self.complete(0)
        self.assertEqual(self.poll(3), "RUNNING")

    @patch("judge.bridge.invocations.monotonic")
    def test_expiry_unsupported_worker_timeout_and_retention(self, clock):
        clock.return_value = 10
        self.worker.invocation_protocol = 0
        self.assertEqual(self.enqueue(1)["status"], "UNAVAILABLE")
        self.worker.invocation_protocol = 1
        self.enqueue(1)
        self.enqueue(2)
        clock.return_value = 25
        self.queue.sweep()
        self.assertEqual(self.poll(2), "EXPIRED")
        clock.return_value = 51
        self.queue.sweep()
        self.assertTrue(self.worker.disconnected)
        self.assertEqual(self.poll(1), "DISCONNECTED")
        clock.return_value = 150
        self.assertEqual(self.poll(1), "NOT_FOUND")
        self.assertFalse(self.queue.users)

    def test_disconnect_does_not_requeue_and_stale_result_is_ignored(self):
        self.enqueue(1)
        self.enqueue(2)
        replacement = self.add_worker(0)
        self.assertEqual(self.poll(1), "DISCONNECTED")
        self.assertEqual(self.poll(2), "RUNNING")
        self.complete(2)
        self.assertTrue(replacement.working)
