from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from judge.bridge.judge_handler import JudgeHandler
from judge.bridge.judge_list import JudgeList
from judge.bridge.validation import fail_interrupted_validations
from judge.models import Language, Problem, ProblemGroup, ProblemValidation, Profile
from judge.tests.test_bridge_reliability import FakeJudge


class ValidationQueueTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        language, _ = Language.objects.update_or_create(
            key="PY3",
            defaults={"name": "Python", "short_name": "PY3", "common_name": "Python"},
        )
        cls.profile, _ = Profile.objects.get_or_create(
            user=User.objects.create_user("editor"), defaults={"language": language}
        )
        cls.problem = Problem.objects.create(
            code="aplusb",
            name="Example",
            group=ProblemGroup.objects.create(name="test", full_name="Test"),
            time_limit=1,
            memory_limit=65536,
            points=100,
        )

    def setUp(self):
        # The bridge normally runs outside a transaction. Closing its connection
        # here would roll back TestCase's enclosing MariaDB transaction.
        self.enterContext(patch("judge.bridge.judge_list.db.close_old_connections"))
        self.pool = JudgeList()

    def validation(self, status="P", minutes=0):
        row = ProblemValidation.objects.create(
            validate_id=str(uuid4()),
            problem=self.problem,
            user=self.profile,
            status=status,
        )
        if minutes:
            ProblemValidation.objects.filter(pk=row.pk).update(
                date=timezone.now() - timedelta(minutes=minutes)
            )
        return row

    def test_sweep_removes_only_stale_regular_jobs(self):
        waiting = self.validation(minutes=14)
        expired = self.validation(minutes=15)
        changed = self.validation()
        done = self.validation("D")
        deleted = self.validation()
        for row in (waiting, expired, done, deleted):
            self.pool.validate(row.validate_id, self.problem.code)
        deleted.delete()
        self.pool.validate(changed.validate_id, "oldcode")
        self.pool.extract_statistics("stats_job", "aplusb", {})
        self.pool.judge(1, "aplusb", "PY3", "sample", None, 2)
        self.pool.prune_validations()
        self.assertEqual(set(self.pool.node_map), {waiting.validate_id, "stats_job", 1})
        self.assertEqual(self.pool.status()["queued-validations"], 2)
        for row in (waiting, expired, changed, done):
            row.refresh_from_db()
        self.assertEqual((waiting.status, done.status), ("P", "D"))
        self.assertEqual((expired.status, changed.status), ("E", "E"))
        self.assertIn("15 minutes", expired.error)
        self.assertIn("code changed", changed.error)

    def test_no_database_io_with_only_statistics(self):
        self.pool.extract_statistics("stats_job", "aplusb", {})
        with self.assertNumQueries(0):
            self.pool.prune_validations()

    def test_restart_releases_pending_and_running_slots_only(self):
        rows = [self.validation(status) for status in ("P", "V", "D", "E")]
        self.assertEqual(fail_interrupted_validations(), 2)
        self.assertEqual(fail_interrupted_validations(), 0)
        for row in rows:
            row.refresh_from_db()
        self.assertEqual([r.status for r in rows], ["E", "E", "D", "E"])
        self.assertTrue(all("restart" in row.error for row in rows[:2]))
        self.assertFalse(rows[-1].error)

    def test_failed_sweep_leaves_queue_intact_for_retry(self):
        row = self.validation(minutes=18)
        self.pool.validate(row.validate_id, "aplusb")
        with patch(
            "judge.bridge.judge_list.pending_validations", side_effect=OperationalError
        ), self.assertRaises(OperationalError):
            self.pool.prune_validations()
        self.assertIn(row.validate_id, self.pool.node_map)
        self.pool.prune_validations()
        self.assertNotIn(row.validate_id, self.pool.node_map)

    def test_dispatch_during_sweep_keeps_reservation(self):
        row = self.validation()
        self.pool.validate(row.validate_id, "aplusb")
        judge = FakeJudge()

        def dispatch(requests, now):
            self.assertFalse(self.pool.lock._is_owned())
            if judge in self.pool.judges:
                return set(requests)
            self.pool.register(judge)
            return set()

        with patch("judge.bridge.judge_list.pending_validations", side_effect=dispatch):
            self.pool.prune_validations()
        self.assertIs(self.pool.validate_map[row.validate_id], judge)

    def test_dispatch_rechecks_before_sending(self):
        judge = FakeJudge()
        expired = self.validation(minutes=16)
        ready = self.validation()
        for key in (str(uuid4()), expired.validate_id, ready.validate_id):
            self.pool.validate(key, "aplusb")
        self.pool.register(judge)
        self.assertEqual(judge._validating, ready.validate_id)
        self.assertEqual(self.pool.validate_map, {ready.validate_id: judge})
        expired.refresh_from_db()
        self.assertEqual(expired.status, "E")

    def test_database_failure_during_dispatch_keeps_work_and_judge(self):
        row = self.validation()
        self.pool.validate(row.validate_id, "aplusb")
        judge = FakeJudge()
        with patch(
            "judge.bridge.judge_list.pending_validations", side_effect=OperationalError
        ), self.assertLogs("judge.bridge", level="ERROR"):
            self.pool.register(judge)
        self.assertFalse(judge.working)
        self.assertIn(row.validate_id, self.pool.node_map)
        self.assertNotIn(row.validate_id, self.pool.validate_map)
        self.pool.update_problems(judge)
        self.assertIs(self.pool.validate_map[row.validate_id], judge)

    def worker(self, name):
        handler = object.__new__(JudgeHandler)
        JudgeHandler.__init__(handler, Mock(), ("127.0.0.1", 1), Mock(), self.pool)
        handler.name = name
        handler.problems = {"aplusb"}
        handler.send = Mock()
        handler._disconnected = Mock()
        self.pool.register(handler)
        return handler

    @patch("judge.bridge.judge_handler._ensure_connection")
    @patch("judge.bridge.judge_handler.event.post")
    @patch("judge.bridge.judge_handler.refresh_review_freshness.delay")
    def test_disconnect_mid_case_restarts_once_and_ignores_late_packets(
        self, refresh, post, ensure
    ):
        row = self.validation()
        old = self.worker("old")
        self.pool.validate(row.validate_id, "aplusb")
        new = self.worker("new")
        packet = {"validate-id": row.validate_id, "total-cases": 1}
        case = dict(packet, case=1, batch=None, status="WA", feedback="old")
        old.on_validate_begin(packet)
        old.on_validate_case(case)
        self.assertEqual(row.results.count(), 1)
        old.on_disconnect()
        row.refresh_from_db()
        self.assertEqual(
            (row.status, row.total_cases, row.results.count()), ("P", 0, 0)
        )
        self.assertIs(self.pool.validate_map[row.validate_id], new)
        new.send.assert_called_once_with(
            {
                "name": "validate-request",
                "validate-id": row.validate_id,
                "problem-id": "aplusb",
            }
        )
        new.on_validate_begin(packet)
        new.on_validate_case(dict(case, status="AC", feedback="new"))
        old.on_validate_case(case)
        old.on_validate_error(dict(packet, error="late"))
        old.on_disconnect()
        self.assertIs(self.pool.validate_map[row.validate_id], new)
        new.on_validate_end(dict(packet, passed=True, total=1, failed=0))
        row.refresh_from_db()
        self.assertEqual(
            (row.status, row.passed, row.results.get().feedback), ("D", True, "new")
        )
        refresh.assert_called_once_with(self.problem.pk)
        self.assertFalse(self.pool.validate_map)
        self.assertFalse(self.pool.node_map)

    def test_same_name_replacement_retries_a_long_running_validation(self):
        row = self.validation("V", minutes=22)
        old = FakeJudge("same", fail_disconnect=True)
        self.pool.register(old)
        self.pool.validate(row.validate_id, "aplusb")
        new = FakeJudge("same")
        with self.assertLogs("judge.bridge", level="ERROR"):
            self.pool.register(new)
        self.pool.remove(old)
        self.assertIs(self.pool.validate_map[row.validate_id], new)
        row.refresh_from_db()
        self.assertEqual(row.status, "P")
        self.pool.remove(new)
        self.pool.prune_validations()
        self.assertIn(row.validate_id, self.pool.node_map)
        with patch(
            "judge.bridge.judge_list.timezone.now",
            return_value=timezone.now() + timedelta(minutes=16),
        ):
            self.pool.prune_validations()
        self.assertFalse(self.pool.node_map)
        row.refresh_from_db()
        self.assertEqual(row.status, "E")

    def test_transient_reset_failure_blocks_dispatch_until_next_sweep(self):
        row = self.validation("V")
        old = FakeJudge("old")
        self.pool.register(old)
        self.pool.validate(row.validate_id, "aplusb")
        with patch(
            "judge.bridge.judge_list.reset_validation", side_effect=OperationalError
        ), self.assertLogs("judge.bridge", level="ERROR"):
            self.pool.remove(old)
        new = FakeJudge("new")
        self.pool.register(new)
        self.assertFalse(new.working)
        self.assertEqual(self.pool.status()["queued-validations"], 1)
        self.pool.prune_validations()
        self.assertIs(self.pool.validate_map[row.validate_id], new)

    def test_terminal_row_is_not_reopened_after_disconnect(self):
        row = self.validation()
        old = FakeJudge("old")
        self.pool.register(old)
        self.pool.validate(row.validate_id, "aplusb")
        ProblemValidation.objects.filter(pk=row.pk).update(status="D", passed=True)
        new = FakeJudge("new")
        self.pool.register(new)
        self.pool.remove(old)
        row.refresh_from_db()
        self.assertEqual((row.status, row.passed), ("D", True))
        self.assertFalse(new.working)
        self.assertFalse(self.pool.node_map)

    def test_dispatch_failure_and_disconnect_only_retry_once(self):
        row = self.validation()
        old = FakeJudge("old", fail_submit=True)
        new = self.worker("new")
        self.pool.register(old)
        with self.assertLogs("judge.bridge", level="ERROR"):
            self.pool.validate(row.validate_id, "aplusb")
        self.pool.remove(old)
        self.assertTrue(old.disconnected)
        new.send.assert_called_once()
        self.assertIs(self.pool.validate_map[row.validate_id], new)
        self.assertFalse(self.pool.node_map)
