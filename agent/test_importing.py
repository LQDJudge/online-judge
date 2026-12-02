import io
import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from agent.importing import create_import_run, validate_import_outputs
from agent.models import AgentRun
from agent.tools import invoke_tool
from agent.scheduling import claim_run, make_run
from judge.models import Language, Problem, ProblemGroup, Profile
from judge.package_import.storage import create_result_directory
from judge.package_import.test_structure import _case_rows_batched, _resolve_points


@override_settings(AGENT_ENABLED=True, AGENT_WEBSOCKET_ENABLED=False)
class ImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        language, _ = Language.objects.get_or_create(
            key="CPP17",
            defaults={
                "name": "C++17",
                "short_name": "C++17",
                "common_name": "C++",
                "ace": "c_cpp",
                "pygments": "cpp",
                "template": "",
            },
        )
        cls.user = User.objects.create_superuser(
            "import-test", "import@example.com", "pw"
        )
        Profile.objects.get_or_create(user=cls.user, defaults={"language": language})
        cls.other = User.objects.create_superuser(
            "import-other", "other@example.com", "pw"
        )
        Profile.objects.get_or_create(user=cls.other, defaults={"language": language})
        group = ProblemGroup.objects.create(
            name="Import tests", full_name="Import tests"
        )
        cls.problem = Problem.objects.create(
            code="importtest",
            name="Import test",
            group=group,
            is_public=False,
            points=1,
            time_limit=1,
            memory_limit=262144,
        )
        cls.problem.authors.add(cls.user.profile)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = override_settings(AGENT_STATE_ROOT=self.temp.name)
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.client.force_login(self.user)

    def upload(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("statement.txt", "Public test package")
        return SimpleUploadedFile(
            "test.zip", stream.getvalue(), content_type="application/zip"
        )

    def test_upload_queues_agent_and_leaves_problem_unchanged(self):
        before = self.problem.description
        with patch(
            "judge.views.package_import.package_import_task.apply_async"
        ) as dispatch:
            response = self.client.post(
                reverse("problem_package_import_upload", args=[self.problem.code]),
                {"package_file": self.upload(), "hint": "preserve samples"},
            )
        self.assertEqual(response.status_code, 200, response.content)
        run = AgentRun.objects.get(id=response.json()["task_id"])
        self.assertEqual(run.purpose, "package_import")
        self.assertEqual(run.goal.owner_id, self.user.id)
        self.assertEqual(run.attachments.count(), 1)
        self.assertEqual(run.result["package_import_target"], self.problem.code)
        dispatch.assert_called_once()
        self.problem.refresh_from_db()
        self.assertEqual(self.problem.description, before)

    def test_import_agent_cannot_save_problem(self):
        run = create_import_run(self.user, self.problem, self.upload())
        run = claim_run(run.id)
        with self.assertRaises(ValueError):
            invoke_tool(run.id, "save_problem", {}, "forbidden")

    def test_status_is_owner_and_problem_scoped(self):
        run = create_import_run(self.user, self.problem, self.upload())
        url = (
            reverse("problem_package_import_status", args=[self.problem.code])
            + "?id="
            + str(run.id)
        )
        self.assertEqual(self.client.get(url).json()["code"], "PENDING")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_preview_apply_rejects_other_owner_and_global_tmp(self):
        own = create_result_directory(self.user.id, self.problem.code)
        other = create_result_directory(self.other.id, self.problem.code)
        for directory in (own, other):
            (directory / "description.md").write_text("Prepared statement")
        preview = reverse("problem_package_import_file", args=[self.problem.code])
        self.assertEqual(
            self.client.get(preview, {"path": str(own / "description.md")}).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                preview, {"path": str(other / "description.md")}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(preview, {"path": "/tmp/arbitrary.txt"}).status_code, 400
        )
        apply = reverse("problem_package_import_apply", args=[self.problem.code])
        self.assertEqual(
            self.client.post(
                apply, {"field": "description", "save_dir": str(other)}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                apply, {"field": "description", "save_dir": str(own)}
            ).status_code,
            200,
        )
        self.problem.refresh_from_db()
        self.assertEqual(self.problem.description, "Prepared statement")

    def test_import_test_file_references_must_exist(self):
        directory = Path(self.temp.name)
        with zipfile.ZipFile(directory / "testdata.zip", "w") as archive:
            archive.writestr("sample.in", "1\n")
            archive.writestr("sample.ans", "2\n")
        summary = {
            "test_structure": {
                "kind": "flat",
                "cases": [{"input": "sample.in", "output": "sample.ans"}],
            }
        }
        validate_import_outputs(directory, summary)
        summary["test_structure"]["cases"][0]["output"] = "missing.ans"
        with self.assertRaises(ValueError):
            validate_import_outputs(directory, summary)

    def test_ioi_subtasks_use_min_and_preserve_shared_tests(self):
        cases = [
            {"input": "a.in", "output": "a.ans"},
            {"input": "b.in", "output": "b.ans"},
        ]
        members = {"a.in", "a.ans", "b.in", "b.ans"}
        rows, dropped = _case_rows_batched(
            [
                {"points": 0, "scoring": "all_or_nothing", "cases": cases[:1]},
                {"points": 100, "scoring": "all_or_nothing", "cases": cases},
            ],
            members,
            {name: name for name in members},
        )
        self.assertEqual(dropped, 0)
        starts = [row for row in rows if row["type"] == "S"]
        self.assertEqual([row["points"] for row in starts], [0, 100])
        self.assertEqual([row["batch_scoring"] for row in starts], ["min", "min"])
        self.assertTrue(all(row["input_file"] == "" for row in starts))
        self.assertEqual(
            [row["input_file"] for row in rows if row["type"] == "C"],
            ["a.in", "a.in", "b.in"],
        )

    def test_import_requires_superuser_even_with_ai_permission(self):
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        self.user.user_permissions.add(
            Permission.objects.get(codename="use_ai_features")
        )
        self.assertEqual(
            self.client.post(
                reverse("problem_package_import_upload", args=[self.problem.code]),
                {"package_file": self.upload()},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("problem_package_import_apply", args=[self.problem.code]),
                {"field": "time_limit", "value": "5"},
            ).status_code,
            403,
        )

    def test_superuser_import_accepts_excessive_judging_budget(self):
        directory = create_result_directory(self.user.id, self.problem.code)
        cases = [{"input": "a.in", "output": "a.ans"}] * 181
        (directory / "summary.json").write_text(
            json.dumps({"test_structure": {"kind": "flat", "cases": cases}})
        )
        with zipfile.ZipFile(directory / "testdata.zip", "w") as archive:
            archive.writestr("a.in", "1")
            archive.writestr("a.ans", "2")
        response = self.client.post(
            reverse("problem_package_import_apply", args=[self.problem.code]),
            {"field": "testdata", "save_dir": str(directory)},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.problem.cases.filter(type="C").count(), 181)
        response = self.client.post(
            reverse("problem_package_import_apply", args=[self.problem.code]),
            {"field": "time_limit", "value": "5", "save_dir": str(directory)},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.problem.refresh_from_db()
        self.assertEqual(self.problem.time_limit, 5)

    def test_solution_language_uses_live_java_alias(self):
        Language.objects.get_or_create(
            key="JAVA",
            defaults={
                "name": "Java",
                "extension": "java",
                "common_name": "Java",
                "ace": "java",
                "pygments": "java",
                "template": "",
            },
        )
        directory = create_result_directory(self.user.id, self.problem.code)
        (directory / "sol_ac_main.java").write_text(
            "class Main { public static void main(String[] args) {} }"
        )
        response = self.client.post(
            reverse("problem_package_import_apply", args=[self.problem.code]),
            {
                "field": "solution_0",
                "filename": "sol_ac_main.java",
                "save_dir": str(directory),
            },
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_chat_repairs_keep_import_scope_and_target(self):
        run = create_import_run(self.user, self.problem, self.upload())
        AgentRun.objects.filter(id=run.id).update(status="succeeded")
        follow_up = make_run(run.goal_id, "Repair the converted statement")
        self.assertEqual(follow_up.purpose, "package_import")
        self.assertEqual(follow_up.result["package_import_target"], self.problem.code)

    def test_zero_point_sample_subtask_preserves_official_weights(self):
        self.assertEqual(_resolve_points([0, 20, 30, 50]), [0, 20, 30, 50])
        self.assertEqual(_resolve_points([0, 0]), [1, 1])

    def test_deleted_import_preview_cannot_be_read_or_applied(self):
        run = create_import_run(self.user, self.problem, self.upload())
        directory = create_result_directory(self.user.id, self.problem.code, run.id)
        (directory / "description.md").write_text("Converted statement")
        run.goal.state = "deleted"
        run.goal.save(update_fields=["state"])
        response = self.client.get(
            reverse("problem_package_import_file", args=[self.problem.code]),
            {"path": str(directory / "description.md")},
        )
        self.assertEqual(response.status_code, 400)
