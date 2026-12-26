from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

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
        self.pool.validate("stats_job", "aplusb", review=True, request={})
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
        self.pool.validate("stats_job", "aplusb", review=True, request={})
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
