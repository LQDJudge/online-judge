"""Opt-in end-to-end test using a built local judge and a simulated AI provider.

Set REVIEW_LIVE_JUDGE_ROOT to the judge checkout containing its native sandbox.
REVIEW_LIVE_JUDGE_PYTHON can point to a separate judge virtualenv interpreter.
The test uses an isolated Django test database and local-only bridge ports.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from celery.contrib.testing.worker import start_worker
from django.db import close_old_connections
from django.test import TransactionTestCase, override_settings, tag
from django.urls import reverse

from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_handler import JudgeHandler
from judge.bridge.judge_list import JudgeList
from judge.judgeapi import bridge_status
from judge.models import Judge, ProblemData, ProblemTestCase
from judge.auto_review.problem_context import build_problem_context
from judge.auto_review.workflow import start_problem_review
from judge.tests import test_review_queue_flow
from judge.tests.bridge_server import bridge_listener


@tag("live_judge")
@unittest.skipUnless(
    os.environ.get("REVIEW_LIVE_JUDGE_ROOT"),
    "Set REVIEW_LIVE_JUDGE_ROOT to a built judge checkout",
)
@override_settings(USE_ML=False)
class LiveReviewBridgeTest(TransactionTestCase):
    setUp = test_review_queue_flow.ReviewQueueFlowTests.setUp
    provider = test_review_queue_flow.ReviewQueueFlowTests.provider
    wait_for = test_review_queue_flow.ReviewQueueFlowTests.wait_for

    def start_judge(self):
        dirname = tempfile.mkdtemp(prefix="review-bridge-")
        self.addCleanup(shutil.rmtree, dirname, ignore_errors=True)
        root = Path(dirname).resolve()
        package = root / "problems" / self.problem.code
        package.mkdir(parents=True)
        (package / "init.yml").write_text(
            "archive: tests.zip\ntest_cases:\n  - in: 1.in\n    out: 1.out\n  - in: 2.in\n    out: 2.out\n"
        )
        with ZipFile(package / "tests.zip", "w") as archive:
            archive.writestr("1.in", "3\n")
            archive.writestr("1.out", "3\n")
            archive.writestr("2.in", "5\n")
            archive.writestr("2.out", "5\n")
        storage_patch = patch.object(
            ProblemData._meta.get_field("zipfile").storage,
            "location",
            str(root / "problems"),
        )
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        ProblemData.objects.create(
            problem=self.problem, zipfile=self.problem.code + "/tests.zip"
        )
        for index in (1, 2):
            ProblemTestCase.objects.create(
                dataset=self.problem,
                order=index,
                type="C",
                input_file=f"{index}.in",
                output_file=f"{index}.out",
                points=1,
                is_pretest=False,
            )
        Judge.objects.create(name="review-e2e-judge", auth_key="local-test-key")
        judges = JudgeList()
        _, judge_port = self.enterContext(bridge_listener(JudgeHandler, judges))
        django_address = self.enterContext(bridge_listener(DjangoHandler, judges))
        configfile = root / "judge.yml"
        configfile.write_text(
            "id: review-e2e-judge\nkey: local-test-key\nproblem_storage_globs:\n  - "
            + json.dumps(str(root / "problems" / "*"))
            + "\nruntime:\n  python3: "
            + json.dumps(os.environ.get("REVIEW_LIVE_PYTHON", "/usr/bin/python3"))
            + "\n"
        )
        judge_dir = str(Path(os.environ["REVIEW_LIVE_JUDGE_ROOT"]).resolve())
        env = os.environ.copy()
        env["PYTHONPATH"] = judge_dir
        logfile = (root / "judge.log").open("w+")
        process = subprocess.Popen(
            [
                os.environ.get("REVIEW_LIVE_JUDGE_PYTHON", sys.executable),
                "-c",
                "from dmoj.judge import main; main()",
                "127.0.0.1",
                "-p",
                str(judge_port),
                "-c",
                str(configfile),
                "--no-watchdog",
                "--skip-self-test",
                "-e",
                "PY3",
            ],
            cwd=judge_dir,
            env=env,
            stdout=logfile,
            stderr=subprocess.STDOUT,
        )

        def cleanup_process():
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            logfile.close()

        self.addCleanup(cleanup_process)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            close_old_connections()
            if Judge.objects.filter(name="review-e2e-judge", online=True).exists():
                break
            if process.poll() is not None:
                break
            time.sleep(0.2)
        if not Judge.objects.filter(name="review-e2e-judge", online=True).exists():
            logfile.flush()
            logfile.seek(0)
            self.fail("Judge did not connect: " + logfile.read()[-5000:])
        return django_address

    def run_extraction(self, helper_source):
        django_address = self.start_judge()
        context = build_problem_context(self.problem)
        config = type(
            "Config",
            (),
            {
                "api_key": "offline-fixture",
                "get_bot_name_for_review": lambda self: "offline-fixture",
            },
        )()

        def provider(prompt, **kwargs):
            result = json.loads(self.provider(prompt, **kwargs))
            if json.loads(prompt)["untrusted_evidence"]["phase"] == "problem_contract":
                result["evidence"]["helper_source"] = helper_source
            return json.dumps(result)

        with override_settings(BRIDGED_DJANGO_CONNECT=django_address), patch(
            "judge.auto_review.workflow._prepared_problem_context", return_value=context
        ), patch("judge.auto_review.phases.get_config", return_value=config), patch(
            "judge.auto_review.phases.LLMService"
        ) as llm, patch(
            "judge.auto_review.phases._retrieve",
            return_value={"candidates": [], "scope": "Indexed public problems only"},
        ), patch(
            "judge.auto_review.scheduling.current_app", self.app
        ), patch(
            "judge.bridge.judge_handler.complete_extraction.delay",
            side_effect=lambda *args: self.app.send_task(
                "judge.tasks.coordinator.complete_extraction", args=args
            ),
        ):
            llm.return_value.call_llm.side_effect = provider
            with start_worker(
                self.app,
                perform_ping_check=False,
                pool="solo",
                concurrency=1,
                loglevel="ERROR",
                shutdown_timeout=10,
            ):
                run = start_problem_review(
                    self.problem, self.author, confirm_unchanged=True
                )
                self.wait_for(run)
                status = bridge_status(detail=True, include_problems=True)
                self.assertEqual(status["name"], "bridge-status")
                self.assertEqual(status["active-validations"], 0)
                self.assertEqual(status["queued-validations"], 0)
                [worker] = status["judges-detail"]
                self.assertEqual(worker["name"], "review-e2e-judge")
                self.assertIn("PY3", worker["executors"])
                self.assertIn(self.problem.code, worker["problems"])
                self.assertFalse(worker["working"])
                return run.coordinator_stages.get(stage_id="extract_stats").output_json

    def test_editor_run_through_real_bridge_and_python_sandbox(self):
        self.problem.allowed_languages.add(self.author.language)
        self.client.force_login(self.author.user)
        address = self.start_judge()
        url = reverse("problem_run", args=[self.problem.code])
        with override_settings(BRIDGED_DJANGO_CONNECT=address):
            response = self.client.post(
                url,
                {
                    "action": "start",
                    "language": "PY3",
                    "source": "print(sum(map(int, input().split())))",
                    "stdin": "12 30\n",
                },
            )
            self.assertEqual(response.status_code, 202, response.content)
            identity = response.json()["id"]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                result = self.client.post(
                    url, {"action": "status", "id": identity}
                ).json()
                if result["status"] not in ("RUNNING", "QUEUED"):
                    break
                time.sleep(0.1)
            self.assertEqual(result["status"], "EXIT_ZERO", result)
            self.assertEqual(result["stdout"].strip(), "42")
            self.assertGreater(result["memory"], 0)
            self.assertGreaterEqual(result["time"], 0)

    def test_live_bridge_judge_extraction(self):
        result = self.run_extraction(
            'import json; print(json.dumps({"n": int(input())}))'
        )
        self.assertEqual(result["availability"], "available", result)
        self.assertEqual(
            [(row["name"], row["metrics"]["n"]) for row in result["cases"]],
            [("1.in", 3), ("2.in", 5)],
        )

    def test_bad_first_case_preserves_later_metrics(self):
        result = self.run_extraction(
            'import json\nn = int(input())\nprint("invalid" if n == 3 else json.dumps({"n": n}))'
        )
        self.assertEqual(result["availability"], "available", result)
        first, second = result["cases"]
        self.assertEqual(first["status"], "helper_error")
        self.assertNotIn("metrics", first)
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["metrics"], {"n": 5})

    def test_invalid_output_is_redacted_and_review_finishes(self):
        result = self.run_extraction('print("raw-helper-output", input())')
        self.assertEqual(result["availability"], "unavailable", result)
        self.assertTrue(result["limitations"])
        self.assertEqual(
            [row["status"] for row in result["cases"]], ["helper_error", "helper_error"]
        )
        self.assertNotIn("raw-helper-output", json.dumps(result))
