import uuid
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_handler import JudgeHandler
from judge.bridge.judge_list import JudgeList
from judge.tests.test_bridge_reliability import FakeJudge
from judge.auto_review.test_statistics import (
    dispatch_extraction,
    extraction_request_id,
    parse_extraction_request_id,
    valid_extraction_result,
)


class TestStatisticsBridgeTests(TestCase):
    def setUp(self):
        self.token = uuid.uuid4()
        self.identity = extraction_request_id(12, self.token)
        self.stage = SimpleNamespace(
            pk=12,
            lease_token=self.token,
            problem_run=SimpleNamespace(problem=SimpleNamespace(code="example")),
        )
        self.request = {
            "problem_code": "example",
            "phase_id": 12,
            "attempt_token": str(self.token),
            "helper_source": "print('{}')",
        }

    def test_request_identity_is_safe_and_round_trips(self):
        self.assertEqual(parse_extraction_request_id(self.identity), (12, self.token))
        self.assertLessEqual(len(self.identity), 64)
        for identity in (
            None,
            [],
            "../../x",
            "stats_12_invalid",
            "stats_0_" + self.token.hex,
            "stats_9999999999999999999_" + self.token.hex,
        ):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                parse_extraction_request_id(identity)

    def test_dispatch_sends_code_and_identity_without_test_bytes(self):
        response = {"name": "test-statistics-received", "request-id": self.identity}
        with (
            patch(
                "judge.auto_review.test_statistics.active_extraction",
                return_value=self.stage,
            ),
            patch(
                "judge.auto_review.test_statistics.judge_request", return_value=response
            ) as send,
        ):
            dispatch_extraction(self.stage, "print('{}')")
        packet = send.call_args.args[0]
        self.assertEqual(packet["request"], self.request)
        self.assertNotIn("cases", packet)

    def test_result_rejects_malformed_or_unbounded_metrics(self):
        result = {
            "protocol": 1,
            "phase_id": 12,
            "attempt_token": str(self.token),
            "status": "completed",
            "cases": [{"name": "1.in", "status": "ok", "metrics": {"n": 3}}],
        }
        self.assertTrue(valid_extraction_result(result, 12, self.token))
        for fields in ({"protocol": True}, {"phase_id": 12.0}, {"phase_id": True}):
            self.assertFalse(
                valid_extraction_result({**result, **fields}, 12, self.token)
            )
        for cases in (
            "not a list",
            ["not an object"],
            [{"name": "1.in", "status": "ok", "metrics": []}],
            [{"name": "1.in", "status": "ok", "metrics": {"n": float("nan")}}],
            [{"name": "1.in", "status": "ok", "metrics": {"text": "x" * 524288}}],
        ):
            with self.subTest(cases=type(cases)):
                self.assertFalse(
                    valid_extraction_result({**result, "cases": cases}, 12, self.token)
                )

    def test_inactive_attempt_is_not_dispatched(self):
        with (
            patch(
                "judge.auto_review.test_statistics.active_extraction", return_value=None
            ),
            patch("judge.auto_review.test_statistics.judge_request") as send,
            self.assertRaises(OSError),
        ):
            dispatch_extraction(self.stage, "print('{}')")
        send.assert_not_called()

    def test_admission_rejects_wrong_problem_token_and_extra_payload(self):
        handler = object.__new__(DjangoHandler)
        handler.judges = Mock()
        for request in (
            {**self.request, "problem_code": "different"},
            {**self.request, "attempt_token": str(uuid.uuid4())},
            {**self.request, "cases": []},
        ):
            with patch(
                "judge.bridge.django_handler.active_extraction", return_value=self.stage
            ):
                result = handler.on_test_statistics_request(
                    {"request-id": self.identity, "request": request}
                )
            self.assertEqual(result["name"], "test-statistics-failed")
        handler.judges.extract_statistics.assert_not_called()

    def handler(self):
        handler = object.__new__(JudgeHandler)
        handler._validating = self.identity
        handler.judges = SimpleNamespace(validate_map={self.identity: handler})
        handler._free_self_validation = Mock()
        return handler

    def test_result_requires_actual_judge_reservation(self):
        handler = self.handler()
        handler.judges.validate_map.clear()
        with (
            patch("judge.bridge.judge_handler._ensure_connection"),
            patch("judge.bridge.judge_handler.complete_extraction") as complete,
        ):
            handler.on_test_statistics_result(
                {"request-id": self.identity, "result": {}}
            )
        complete.delay.assert_not_called()
        handler._free_self_validation.assert_not_called()

    def test_result_identity_mismatch_becomes_infrastructure_error(self):
        handler = self.handler()
        result = {
            "protocol": 1,
            "phase_id": 13,
            "attempt_token": str(self.token),
            "status": "completed",
        }
        with (
            patch("judge.bridge.judge_handler._ensure_connection"),
            patch(
                "judge.bridge.judge_handler.active_extraction", return_value=self.stage
            ),
            patch("judge.bridge.judge_handler.complete_extraction") as complete,
        ):
            handler.on_test_statistics_result(
                {"request-id": self.identity, "result": result}
            )
        stage_id, token, accepted = complete.delay.call_args.args
        self.assertEqual((stage_id, token), (12, str(self.token)))
        self.assertEqual(accepted["status"], "infrastructure_error")
        handler._free_self_validation.assert_called_once()

    def test_late_result_does_not_enqueue_completion(self):
        handler = self.handler()
        with (
            patch("judge.bridge.judge_handler._ensure_connection"),
            patch("judge.bridge.judge_handler.active_extraction", return_value=None),
            patch("judge.bridge.judge_handler.complete_extraction") as complete,
        ):
            handler.on_test_statistics_result(
                {"request-id": self.identity, "result": {}}
            )
        complete.delay.assert_not_called()
        handler._free_self_validation.assert_called_once()

    def worker(self, name, protocol=1):
        judge = FakeJudge(name, problems=("example",))
        judge.statistics_protocol = protocol
        judge.submit_statistics = JudgeHandler.submit_statistics.__get__(judge)
        return judge

    def test_disconnect_replays_original_request_only_on_compatible_judge(self):
        pool = JudgeList()
        old, legacy, new = (
            self.worker("old"),
            self.worker("legacy", 0),
            self.worker("new"),
        )
        with patch(
            "judge.bridge.judge_handler.active_extraction", return_value=self.stage
        ):
            pool.register(old)
            pool.extract_statistics(self.identity, "example", self.request)
            pool.register(legacy)
            pool.remove(old)
            self.assertIn(self.identity, pool.node_map)
            self.assertFalse(legacy.sent)
            pool.register(new)
            pool.remove(old)
        self.assertEqual(new.sent, old.sent)
        self.assertEqual(len(new.sent), 1)
        self.assertEqual(new.sent[0]["request"], self.request)
        self.assertIs(pool.validate_map[self.identity], new)

    def test_cancelled_statistics_do_not_restart_after_disconnect(self):
        pool = JudgeList()
        old = self.worker("old")
        pool.register(old)
        with patch(
            "judge.bridge.judge_handler.active_extraction", return_value=self.stage
        ):
            pool.extract_statistics(self.identity, "example", self.request)
        pool.cancel_statistics([self.identity])
        pool.remove(old)
        self.assertFalse(pool.node_map)
        self.assertFalse(pool.validate_map)

    def test_queue_deduplicates_and_cancellation_drops_pending_request(self):
        pool = JudgeList()
        for _ in range(2):
            self.assertTrue(
                pool.extract_statistics(self.identity, "example", self.request)
            )
        self.assertEqual(len(pool.node_map), 1)
        pool.cancel_statistics([self.identity])
        self.assertFalse(pool.node_map)

    def test_expired_attempt_is_released_without_sending_on_retry(self):
        pool = JudgeList()
        old, new = self.worker("old"), self.worker("new")
        new.judges = pool
        new._free_self_validation = JudgeHandler._free_self_validation.__get__(new)
        pool.register(old)
        with patch(
            "judge.bridge.judge_handler.active_extraction",
            side_effect=[self.stage, None],
        ):
            pool.extract_statistics(self.identity, "example", self.request)
            pool.register(new)
            pool.remove(old)
        self.assertFalse(new.sent)
        self.assertFalse(new.working)
        self.assertFalse(pool.validate_map)
        self.assertFalse(pool.node_map)
