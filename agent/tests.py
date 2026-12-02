import base64
import copy
import hashlib
import io
import json
import socket
import subprocess
import threading
import time
import tempfile
import uuid
from datetime import datetime, timedelta, timezone as datetime_timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from PIL import Image

from agent.authoring import analysis_context, run_analysis, statement_format
from agent.attachments import attachment_path
from agent.context import run_prompt, session_directory
from agent.conversation_history import record_event
from agent.forms import GoalForm, NewThreadForm, ThreadSettingsForm
from agent.model_settings import completion_options, pi_models, validate_options
from agent.gateway import GatewayHandler, GatewayServer, compatible_tool_names
from agent.models import (
    AgentAttachment,
    AgentDraft,
    AgentEvent,
    AgentExecution,
    AgentGoal,
    AgentRun,
    AgentToolCall,
)
from agent.realtime import (
    AssistantStream,
    create_grant,
    render_markdown,
    serialize_event,
)
from agent.runtime import docker_command, run_agent_runtime
from agent.sandbox import create_command
from agent.search import search_problems
from agent.scheduling import claim_run, complete_finite_goal, make_run, next_daily
from agent.services import select_contest
from agent.tasks import dispatch_due_goals, reap_runs
from agent.tools import invoke_tool, list_drafts, site_revision
from agent.views import chat_context
from llm_service.llm_api import LLMService
from judge.tasks.blog_composer import compose_blog_task
from judge.models import (
    BlogPost,
    Comment,
    Contest,
    Language,
    Organization,
    Problem,
    ProblemGroup,
    ProblemAttachment,
    ProblemType,
    ProblemValidation,
    ProblemReviewRun,
    ProblemReviewCheckResult,
    Profile,
    Solution,
    Submission,
    problem_data_storage,
)


@override_settings(
    AGENT_ENABLED=True, AGENT_WEBSOCKET_ENABLED=False, AGENT_REALTIME_SYNC=True
)
class AgentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.language, _ = Language.objects.get_or_create(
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
            "agent_test", "agent@example.com", "pw"
        )
        cls.profile, _ = Profile.objects.get_or_create(
            user=cls.user, defaults={"language": cls.language}
        )
        cls.org = Organization.objects.create(
            name="Agent community",
            slug="agent-community",
            short_name="Agent",
            registrant=cls.profile,
            is_community=True,
        )
        cls.profile.organizations.add(cls.org)

    def setUp(self):
        cache.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # The existing storage has an explicit root from app initialization.
        storage_patch = patch.dict(
            problem_data_storage.__dict__,
            {
                "_location": self.temp.name,
                "base_location": self.temp.name,
                "location": self.temp.name,
            },
        )
        storage_patch.start()
        self.addCleanup(storage_patch.stop)
        self.storage = override_settings(
            DMOJ_PROBLEM_DATA_ROOT=self.temp.name,
            AGENT_STATE_ROOT=self.temp.name,
            MEDIA_ROOT=self.temp.name,
            MEDIA_URL="/media/",
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
                },
            },
        )
        self.storage.enable()
        self.addCleanup(self.storage.disable)
        self.goal = AgentGoal.objects.create(
            owner=self.user,
            organization=self.org,
            title="Test",
            prompt="Build private drafts",
        )
        self.run = make_run(self.goal.id)
        self.run = claim_run(self.run.id)
        self.package = {
            "organization_id": self.org.id,
            "code": "agenttest",
            "name": "Test problem",
            "statement": r"""Print the sum of two integers.

#### Input
Two integers $a,b$ with $0 \le a,b \le 100$.

#### Output
Print $a+b$.

#### Example
!!! question "Test 1"
    ???+ "Input"
        ```sample
        1 2
        ```
    ???+ success "Output"
        ```sample
        3
        ```
    ??? warning "Note"
        $1+2=3$.
""",
            "editorial": "Add the integers.",
            "solutions": [
                {
                    "name": "reference",
                    "source": "#include <iostream>\nint main(){int a,b;std::cin>>a>>b;std::cout<<a+b;}",
                    "language": "CPP17",
                    "expected": "AC",
                }
            ],
            "generator": "print('1 2')",
            "validator": "import sys\na,b=map(int,sys.stdin.read().split())\nassert 0<=a<=100 and 0<=b<=100",
            "cases": [
                {"input": "1 2\n", "output": "3\n"},
                {"input": "100 100\n", "output": "200\n"},
            ],
        }
        self.client.force_login(self.user)

    def tool(self, name, args, request_id=None):
        return invoke_tool(self.run.id, name, args, request_id or uuid.uuid4().hex)[
            "result"
        ]

    def test_prompt_organization_membership_and_revocation(self):
        outsider = Organization.objects.create(
            name="Outside organization",
            slug="outside-agent",
            short_name="Outside",
            registrant=self.profile,
        )
        second = Organization.objects.create(
            name="Second organization",
            slug="second-agent",
            short_name="Second",
            registrant=self.profile,
        )
        self.profile.organizations.add(second)
        self.assertEqual(
            {
                item["id"]
                for item in self.tool("list_organizations", {})["organizations"]
            },
            {self.org.id, second.id},
        )
        self.run.organization_id_snapshot = None
        self.run.save(update_fields=["organization_id_snapshot"])
        post_args = {
            "key": "member-post",
            "title": "A private post",
            "summary": "",
            "content": "Member content",
        }
        with self.assertRaises(ValueError):
            self.tool("save_post", post_args)
        with self.assertRaisesMessage(
            ValueError, _("Choose an organization you belong to")
        ):
            self.tool("save_post", {**post_args, "organization_id": outsider.id})
        with self.assertRaises(ValueError):
            self.tool(
                "search_site",
                {"kind": "post", "query": "content", "organization_id": outsider.id},
            )
        with self.assertRaises(ValueError):
            self.tool("save_problem", {**self.package, "organization_id": outsider.id})
        created = self.tool(
            "save_post", {**post_args, "organization_id": second.id}, "member-create"
        )
        self.assertEqual(
            list(
                BlogPost.objects.get(id=created["id"]).organizations.values_list(
                    "id", flat=True
                )
            ),
            [second.id],
        )
        self.tool("save_post", {**post_args, "content": "Updated member content"})
        self.assertEqual(
            self.goal.drafts.get(kind="post").package["organization_id"], second.id
        )
        # Membership is live, including when an existing draft is retargeted.
        self.profile.organizations.remove(second)
        with self.assertRaisesMessage(
            ValueError, _("Choose an organization you belong to")
        ):
            self.tool(
                "save_post",
                {**post_args, "organization_id": second.id},
                "member-create",
            )
        for name, arguments in (
            ("save_post", {**post_args, "organization_id": self.org.id}),
            ("read_site", {"kind": "post", "key": post_args["key"]}),
            (
                "search_site",
                {"kind": "post", "query": "content", "organization_id": second.id},
            ),
        ):
            with self.assertRaisesMessage(
                ValueError, _("Choose an organization you belong to")
            ):
                self.tool(name, arguments)
        self.assertEqual(
            BlogPost.objects.get(id=created["id"]).content, "Updated member content"
        )
        self.run.organization_id_snapshot = self.org.id
        self.run.save(update_fields=["organization_id_snapshot"])
        saved = self.tool("save_problem", {**self.package, "organization_id": None})
        problem = Problem.objects.get(id=saved["id"])
        self.assertFalse(problem.is_organization_private)
        self.assertFalse(problem.organizations.exists())
        self.tool(
            "save_problem",
            {
                key: value
                for key, value in self.package.items()
                if key != "organization_id"
            },
        )
        problem.refresh_from_db()
        self.assertFalse(problem.is_organization_private)
        self.assertFalse(problem.organizations.exists())

    def test_settings_omit_organization_and_temperature(self):
        for form in (GoalForm(), ThreadSettingsForm(), NewThreadForm()):
            self.assertNotIn("organization", form.fields)
            self.assertNotIn("temperature", form.fields)
        self.goal.is_chat = True
        self.goal.save(update_fields=["is_chat"])
        page = self.client.get(reverse("agent:chat", args=[self.goal.id]))
        self.assertNotContains(page, 'name="organization"')
        self.assertNotContains(page, 'name="temperature"')

    def test_judging_budget_requires_audited_human_approval(self):
        package = {
            **self.package,
            "time_limit": 2,
            "cases": [self.package["cases"][0]] * 90,
        }
        self.tool("save_problem", package)
        draft = self.goal.drafts.get(key=package["code"])
        revision = draft.revision
        excessive = {
            **package,
            "cases": package["cases"] + [self.package["cases"][1]],
            "approved": True,
            "approved_total_time_limit": 1000,
        }
        with self.assertRaises(ValueError):
            self.tool("save_problem", excessive)
        draft.refresh_from_db()
        self.assertEqual(draft.revision, revision)
        budget = self.tool(
            "check_judging_budget",
            {"code": package["code"], "time_limit": 2, "case_count": 91},
        )
        self.assertEqual(budget["total_seconds"], 182)
        self.assertTrue(budget["requires_approval"])
        endpoint = reverse("agent:judging_budget", args=[self.goal.id])
        page = self.client.get(budget["approval_url"])
        self.assertEqual(page.status_code, 200)
        approval = {
            "code": package["code"],
            "time_limit": 2,
            "case_count": 91,
            "reason": "One extra adversarial case checks overflow.",
        }
        self.assertEqual(
            self.client.post(endpoint, {**approval, "reason": ""}).status_code, 400
        )
        self.assertTrue(
            self.tool(
                "check_judging_budget",
                {"code": package["code"], "time_limit": 2, "case_count": 91},
            )["requires_approval"]
        )
        self.assertEqual(self.client.post(endpoint, approval).status_code, 302)
        checked = self.tool(
            "check_judging_budget",
            {"code": package["code"], "time_limit": 2, "case_count": 91},
        )
        self.assertFalse(checked["requires_approval"])
        self.assertEqual(checked["approval_reason"], approval["reason"])
        self.tool("save_problem", excessive)
        # Approval is a ceiling for this problem and workspace, not a blanket
        # superuser bypass or permission to expand the suite further.
        self.assertTrue(
            self.tool(
                "check_judging_budget",
                {"code": "different", "time_limit": 2, "case_count": 91},
            )["requires_approval"]
        )
        with self.assertRaises(ValueError):
            self.tool(
                "save_problem",
                {**excessive, "cases": excessive["cases"] + [self.package["cases"][0]]},
            )
        native = {
            **excessive,
            "code": "budgetnative",
            "test_data_mode": "generator",
            "generator_language": "cpp",
        }
        with self.assertRaises(ValueError):
            self.tool("save_problem", native)
        other = User.objects.create_superuser(
            "budget_other", "budget-other@example.com", "pw"
        )
        Profile.objects.get_or_create(user=other, defaults={"language": self.language})
        self.client.force_login(other)
        self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(self.client.post(endpoint, approval).status_code, 404)

    def test_package_private_compiled_idempotent_and_scoped(self):
        first = self.tool("save_problem", self.package, "first")
        second = self.tool("save_problem", self.package, "first")
        self.assertEqual(first, second)
        problem = Problem.objects.get(code="agenttest")
        self.assertFalse(problem.is_public)
        self.assertFalse(problem.solution.is_public)
        self.assertEqual(problem.cases.count(), 2)
        self.assertEqual(first["case_count"], 2)
        self.assertEqual(first["test_data_mode"], "static")
        self.assertEqual(first["generator_execution"], "offline_only")
        self.assertFalse(first["generator_configured_for_judge"])
        self.assertFalse(problem.data_files.generator)
        self.assertEqual(
            self.goal.drafts.get().package["generator"], self.package["generator"]
        )
        self.assertTrue((Path(self.temp.name) / "agenttest" / "init.yml").exists())
        self.assertEqual(AgentDraft.objects.count(), 1)
        with self.assertRaises(ValueError):
            self.tool("save_problem", {**self.package, "name": "Changed"}, "first")
        other_goal = AgentGoal.objects.create(
            owner=self.user, title="Other", prompt="Other"
        )
        other_run = claim_run(make_run(other_goal.id).id)
        with self.assertRaises(ValueError):
            invoke_tool(other_run.id, "save_problem", self.package, "collision")

    def test_native_generator_configuration_fingerprint_and_static_fallback(self):
        package = {
            **self.package,
            "test_data_mode": "generator",
            "generator_language": "cpp",
            "generator": '#include <iostream>\n#include <cstdlib>\nint main(int argc,char**argv){int a=atoi(argv[1]),b=atoi(argv[2]);std::cout<<a<<" "<<b<<"\\n";std::cerr<<a+b<<"\\n";}',
            "cases": [
                {**self.package["cases"][0], "generator_args": "1 2"},
                {**self.package["cases"][1], "generator_args": "100 100"},
            ],
        }
        saved = self.tool("save_problem", package)
        self.assertEqual(saved["test_data_mode"], "generator")
        self.assertEqual(saved["generator_execution"], "judge")
        self.assertTrue(saved["generator_configured_for_judge"])
        problem = Problem.objects.get(code=package["code"])
        data = problem.data_files
        self.assertEqual(data.generator_script, "1 2\n100 100\n")
        config = self.tool("get_test_data_config", {"code": package["code"]})
        self.assertEqual(config["test_data_mode"], "generator")
        self.assertEqual(config["cases"][1]["generator_args"], "100 100")
        self.assertTrue(
            all(not c["input_file"] and not c["output_file"] for c in config["cases"])
        )
        compiled = (Path(self.temp.name) / "agenttest" / "init.yml").read_text()
        self.assertIn("generator: generator.cpp", compiled)
        self.assertIn("generator_args:", compiled)
        self.assertNotIn("in: 1.in", compiled)
        fingerprint = site_revision(problem)
        data.generator.save("generator.cpp", ContentFile(b"changed source"))
        self.assertNotEqual(site_revision(problem), fingerprint)
        # A fresh upload repairs external changes and switches off judge-time
        # generation, preventing a stale generator from overriding static data.
        fallback = self.tool("save_problem", self.package)
        self.assertEqual(fallback["test_data_mode"], "static")
        self.assertFalse(fallback["generator_configured_for_judge"])
        self.assertEqual(
            self.tool("get_test_data_config", {"code": package["code"]})[
                "generator_script"
            ],
            "",
        )
        compiled = (Path(self.temp.name) / "agenttest" / "init.yml").read_text()
        self.assertNotIn("generator:", compiled)
        self.assertIn("in: 1.in", compiled)

    def test_native_generator_rejects_noncpp_missing_and_multiline_arguments(self):
        for changes in (
            {"test_data_mode": "other"},
            {"test_data_mode": "generator"},
            {"test_data_mode": "generator", "generator_language": "cpp"},
            {
                "test_data_mode": "generator",
                "generator_language": "cpp",
                "cases": [{**self.package["cases"][0], "generator_args": "1 2\n3 4"}],
            },
        ):
            with self.assertRaises(ValueError):
                self.tool("save_problem", {**self.package, **changes})
        self.assertFalse(Problem.objects.filter(code="agenttest").exists())

    def test_native_generator_identifies_sample_with_missing_arguments(self):
        for arguments in (None, "", " ", 123, "a" * 2001):
            with self.subTest(arguments=arguments):
                cases = [
                    {**self.package["cases"][0], "generator_args": "1 2"},
                    {**self.package["cases"][1], "generator_args": arguments},
                ]
                with self.assertRaises(ValueError) as error:
                    self.tool(
                        "save_problem",
                        {
                            **self.package,
                            "test_data_mode": "generator",
                            "generator_language": "cpp",
                            "cases": cases,
                        },
                    )
                self.assertIn("generator_args", str(error.exception))
                self.assertIn("2", str(error.exception))
        self.assertFalse(Problem.objects.filter(code="agenttest").exists())

    def test_statement_only_edit_preserves_judge_artifacts_and_invalidates_readiness(
        self,
    ):
        self.tool("save_problem", self.package)
        draft = self.goal.drafts.get(key="agenttest")
        draft.ready_revision = draft.revision
        draft.accepted_at = timezone.now()
        draft.save()
        problem = Problem.objects.get(id=draft.object_id)
        cases = list(problem.cases.values())
        sources = list(problem.solution_codes.values())
        data = problem.data_files
        data_names = (data.zipfile.name, data.testcase_validator.name)
        updated = self.package["statement"].replace("Print the sum", "Compute the sum")
        result = self.tool(
            "update_problem_statement",
            {"code": "agenttest", "statement": updated},
            "statement",
        )
        self.assertTrue(result["format"]["passed"])
        self.assertFalse(result["ready"])
        self.assertEqual(
            result,
            self.tool(
                "update_problem_statement",
                {"code": "agenttest", "statement": updated},
                "statement",
            ),
        )
        draft.refresh_from_db()
        self.assertEqual(draft.package, {**self.package, "statement": updated})
        self.assertEqual(draft.ready_revision, "")
        self.assertIsNone(draft.accepted_at)
        self.assertEqual(list(problem.cases.values()), cases)
        self.assertEqual(list(problem.solution_codes.values()), sources)
        data.refresh_from_db()
        self.assertEqual((data.zipfile.name, data.testcase_validator.name), data_names)
        self.assertEqual(
            Problem.get_cached_instances(problem.id)[0].description, updated
        )

    def test_statement_only_edit_rejects_wrong_format_samples_and_foreign_goals(self):
        self.tool("save_problem", self.package)
        draft = self.goal.drafts.get(key="agenttest")
        for statement in (
            "### Input\nA table sample is not the required format.",
            self.package["statement"].replace("        1 2\n", "        9 9\n"),
        ):
            with self.subTest(statement=statement), self.assertRaises(ValueError):
                self.tool(
                    "update_problem_statement",
                    {"code": "agenttest", "statement": statement},
                )
        other_goal = AgentGoal.objects.create(
            owner=self.user, title="Other", prompt="Other"
        )
        other_run = claim_run(make_run(other_goal.id).id)
        with self.assertRaises(AgentDraft.DoesNotExist):
            invoke_tool(
                other_run.id,
                "update_problem_statement",
                {"code": "agenttest", "statement": self.package["statement"]},
                "foreign",
            )
        draft.refresh_from_db()
        self.assertEqual(draft.package["statement"], self.package["statement"])

    def test_untrusted_code_keys_and_oversized_package_rejected(self):
        for key in ("../outside", "UPPERCASE", "a/b", "a", "a;sh"):
            with self.assertRaises(ValueError):
                self.tool("save_problem", {**self.package, "code": key})
        with self.assertRaises(ValueError):
            self.tool("save_problem", {**self.package, "time_limit": float("nan")})
        self.assertFalse(Problem.objects.filter(code="agenttest").exists())

    def test_full_submission_validation_rejudge_and_readiness(self):
        self.tool("save_problem", self.package)
        with self.assertRaises(ValueError):
            self.tool("mark_ready", {"code": "agenttest"})
        with (
            patch("agent.tools.dispatch_submission") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            submitted = self.tool(
                "submit_solution", {"code": "agenttest", "solution": "reference"}
            )
        dispatch.assert_called_once()
        self.assertEqual(
            Submission.objects.get(id=submitted["submission_id"]).status, "QU"
        )
        Submission.objects.filter(id=submitted["submission_id"]).update(
            status="D", result="AC", case_points=2, case_total=2, points=100
        )
        with (
            patch("agent.tools.dispatch_validation") as dispatch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            validation = self.tool("validate_problem", {"code": "agenttest"})
        dispatch.assert_called_once()
        ProblemValidation.objects.filter(id=validation["validation_id"]).update(
            status="D", passed=True, total_cases=2, failed_count=0
        )
        with self.assertRaises(ValueError):
            self.tool("mark_ready", {"code": "agenttest"})
        draft = AgentDraft.objects.get(kind="problem")
        AgentExecution.objects.create(
            draft=draft,
            run=self.run,
            revision=draft.revision,
            role="statement_review",
            evidence={"status": "D", "passed": True},
        )
        self.assertTrue(self.tool("mark_ready", {"code": "agenttest"})["ready"])
        self.assertEqual(
            self.tool("execution_status", {"execution_id": submitted["execution_id"]})[
                "result"
            ],
            "AC",
        )
        with patch("agent.tools.dispatch_submission"):
            rerun = self.tool("rejudge", {"execution_id": submitted["execution_id"]})
        self.assertNotEqual(rerun["submission_id"], submitted["submission_id"])
        self.assertEqual(
            Submission.objects.get(id=submitted["submission_id"]).status, "D"
        )
        Submission.objects.filter(id=rerun["submission_id"]).update(
            status="D", result="AC", case_points=2, case_total=2
        )
        self.tool("save_problem", {**self.package, "editorial": "Updated proof"})
        draft = AgentDraft.objects.get(kind="problem")
        self.assertEqual(draft.ready_revision, "")
        with self.assertRaises(ValueError):
            self.tool("mark_ready", {"code": "agenttest"})

    def test_hidden_org_post_and_composer_proposal_only(self):
        result = self.tool(
            "save_post",
            {
                "key": "tutorial",
                "title": "Tutorial",
                "summary": "Example",
                "content": "An organization draft",
            },
        )
        post = BlogPost.objects.get(id=result["id"])
        self.assertFalse(post.visible)
        self.assertTrue(post.is_organization_private)
        self.assertEqual(
            list(post.organizations.values_list("id", flat=True)), [self.org.id]
        )
        self.run.purpose = "composer"
        self.run.save(update_fields=["purpose"])
        with self.assertRaises(ValueError):
            self.tool(
                "save_post",
                {"key": "other", "title": "Other", "summary": "", "content": "No"},
            )
        self.tool(
            "propose_post", {"title": "Proposal", "summary": "", "content": "Draft"}
        )
        self.run.refresh_from_db()
        self.assertEqual(self.run.result["proposal"]["title"], "Proposal")
        self.assertEqual(BlogPost.objects.count(), 1)

    def save_problem_in_other_thread(self, code, owner=None, ready=True):
        goal = AgentGoal.objects.create(
            owner=owner or self.user,
            title="Other thread",
            prompt="Create a problem",
            is_chat=True,
        )
        run = claim_run(make_run(goal.id).id)
        invoke_tool(
            run.id,
            "save_problem",
            {
                **self.package,
                "code": code,
                "name": "Cross thread " + code,
                "organization_id": None,
            },
            uuid.uuid4().hex,
        )
        draft = goal.drafts.get(key=code)
        if ready:
            draft.ready_revision = draft.revision
            draft.save(update_fields=["ready_revision"])
        run.status = "succeeded"
        run.save(update_fields=["status"])
        return draft, run

    def test_owner_wide_discovery_reading_and_five_problem_contest(self):
        drafts = [self.save_problem_in_other_thread("cross%d" % i)[0] for i in range(5)]
        args = {"kind": "problem", "ready": True, "query": "Cross thread", "limit": 2}
        page = self.tool("list_drafts", args)
        self.assertEqual(page["total"], 5)
        self.assertEqual(page["next_offset"], 2)
        self.assertEqual(len(page["drafts"]), 2)
        self.assertFalse(page["drafts"][0]["current_thread"])
        self.assertTrue(page["drafts"][0]["contest_eligible"])
        self.assertIn("/agent/chat/", page["drafts"][0]["workspace_url"])
        self.assertNotIn("cases", page["drafts"][0])
        next_page = self.tool("list_drafts", {**args, "offset": 2})
        self.assertTrue(
            {item["draft_id"] for item in page["drafts"]}.isdisjoint(
                {item["draft_id"] for item in next_page["drafts"]}
            )
        )
        last = self.tool("list_drafts", {**args, "offset": 4})
        self.assertIsNone(last["next_offset"])
        for draft in drafts:
            read = self.tool(
                "read_site",
                {
                    "kind": "problem",
                    "key": draft.key,
                    "draft_id": draft.id,
                    "part": "statement",
                },
            )
            self.assertEqual(read["goal_id"], draft.goal_id)
            self.assertEqual(read["package"], self.package["statement"])
        codes = [draft.key for draft in reversed(drafts)]
        result = self.tool(
            "save_contest",
            {
                "key": "crosscontest",
                "name": "Five selected problems",
                "description": "Practice",
                "problems": codes,
                "start": "2030-01-01T08:00:00+07:00",
                "end": "2030-01-01T10:00:00+07:00",
                "organization_id": None,
            },
        )
        contest = Contest.objects.get(pk=result["id"])
        self.assertEqual(
            list(
                contest.contest_problems.order_by("order").values_list(
                    "problem__code", flat=True
                )
            ),
            codes,
        )
        self.assertFalse(contest.is_visible)
        self.assertFalse(contest.is_rated)
        self.assertTrue(
            self.goal.drafts.filter(kind="contest", object_id=contest.id).exists()
        )
        # Discovery uses a fixed query count, even for a full page of drafts.
        list_drafts(self.run, {})
        with self.assertNumQueries(2):
            listed = list_drafts(self.run, {"limit": 50})
        self.assertEqual(listed["total"], 6)

    def test_owner_wide_discovery_does_not_grant_other_user_access_or_cross_thread_writes(
        self,
    ):
        other = User.objects.create_superuser(
            "other_draft_owner", "other@example.com", "pw"
        )
        Profile.objects.get_or_create(user=other, defaults={"language": self.language})
        foreign, _ = self.save_problem_in_other_thread("foreignproblem", owner=other)
        own, _ = self.save_problem_in_other_thread("ownproblem")
        found = self.tool("list_drafts", {})
        self.assertEqual([row["key"] for row in found["drafts"]], [own.key])
        self.assertEqual(
            self.tool("list_drafts", {"goal_id": foreign.goal_id})["total"], 0
        )
        for args in (
            {"kind": "problem", "key": foreign.key, "draft_id": foreign.id},
            {"kind": "problem", "key": own.key, "draft_id": foreign.id},
        ):
            with self.assertRaises(AgentDraft.DoesNotExist):
                self.tool("read_site", args)
        with self.assertRaises(Problem.DoesNotExist):
            self.tool(
                "read_site",
                {"kind": "problem", "key": foreign.key, "part": "statement"},
            )
        with self.assertRaises(AgentDraft.DoesNotExist):
            self.tool(
                "update_problem_statement",
                {"code": own.key, "statement": self.package["statement"]},
            )
        with self.assertRaises(AgentDraft.DoesNotExist):
            self.tool("submit_solution", {"code": own.key, "solution": "reference"})
        with self.assertRaises(ValueError):
            self.tool(
                "save_contest", {"key": "foreigncontest", "problems": [foreign.key]}
            )

    def test_cross_thread_contest_rejects_unready_published_or_changed_problems(self):
        draft, _ = self.save_problem_in_other_thread("crossstatus", ready=False)
        args = {
            "key": "crossstatuscontest",
            "name": "Contest",
            "problems": [draft.key],
            "start": "2030-01-01T08:00:00+07:00",
            "end": "2030-01-01T10:00:00+07:00",
        }
        self.assertEqual(self.tool("list_drafts", {"ready": False})["total"], 1)
        self.assertEqual(self.tool("list_drafts", {"ready": True})["total"], 0)
        with self.assertRaises(ValueError):
            self.tool("save_contest", args)
        draft.ready_revision = draft.revision
        draft.save(update_fields=["ready_revision"])
        problem = Problem.objects.get(pk=draft.object_id)
        problem.is_public = True
        problem.save()
        self.assertFalse(self.tool("list_drafts", {})["drafts"][0]["contest_eligible"])
        with self.assertRaises(ValueError):
            self.tool("save_contest", args)
        problem.is_public = False
        problem.description += "\nExternal change"
        problem.save()
        with self.assertRaises(ValueError):
            self.tool("save_contest", args)
        self.assertFalse(Contest.objects.filter(key=args["key"]).exists())

    def test_cross_thread_discovery_and_read_retries_respect_revoked_membership(self):
        draft, _ = self.save_problem_in_other_thread("crossmembership")
        Problem.objects.get(pk=draft.object_id).organizations.add(self.org)
        list_id, read_id = uuid.uuid4().hex, uuid.uuid4().hex
        args = {"kind": "problem", "key": draft.key, "draft_id": draft.id}
        self.assertEqual(self.tool("list_drafts", {}, list_id)["total"], 1)
        self.tool("read_site", args, read_id)
        self.profile.organizations.remove(self.org)
        self.assertEqual(self.tool("list_drafts", {}, list_id)["total"], 0)
        with self.assertRaises(ValueError):
            self.tool("read_site", args, read_id)
        with self.assertRaises(ValueError):
            self.tool(
                "save_contest", {"key": "membershipcontest", "problems": [draft.key]}
            )

    def test_cross_thread_post_keys_require_disambiguation(self):
        posts = []
        for i in range(2):
            _, run = self.save_problem_in_other_thread("postsource%d" % i)
            run.status = "running"
            run.save(update_fields=["status"])
            invoke_tool(
                run.id,
                "save_post",
                {
                    "key": "sharedpost",
                    "title": "Post %d" % i,
                    "summary": "Summary",
                    "content": "Content %d" % i,
                    "organization_id": self.org.id,
                },
                uuid.uuid4().hex,
            )
            posts.append(run.goal.drafts.get(kind="post"))
            run.status = "succeeded"
            run.save(update_fields=["status"])
        with self.assertRaises(ValueError):
            self.tool("read_site", {"kind": "post", "key": "sharedpost"})
        found = self.tool("list_drafts", {"kind": "post", "query": "Post 1"})
        self.assertEqual(found["total"], 1)
        self.assertEqual(found["drafts"][0]["draft_id"], posts[1].id)
        read = self.tool(
            "read_site", {"kind": "post", "key": "sharedpost", "draft_id": posts[1].id}
        )
        self.assertEqual(read["package"]["content"], "Content 1")

    def test_public_authoring_excludes_other_private_workspaces(self):
        other, _ = self.save_problem_in_other_thread("oldprivate")
        self.tool("save_problem", {**self.package, "organization_id": None})
        public = Problem.objects.create(
            code="pubseed",
            name="Seed reference",
            description="Public seed",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=True,
        )
        public.authors.add(self.profile)
        Solution.objects.create(
            problem=public,
            content="Hidden editorial",
            is_public=False,
            publish_on=timezone.now(),
        )
        self.run.purpose = "public_authoring"
        self.run.save(update_fields=["purpose"])
        self.assertTrue(
            self.tool("get_context", {})["scope"]["public_reference_problems_only"]
        )
        self.assertEqual(
            [draft["key"] for draft in self.tool("list_drafts", {})["drafts"]],
            ["agenttest"],
        )
        self.assertEqual(
            self.tool("list_drafts", {"goal_id": other.goal_id})["total"], 0
        )
        for args, error in (
            ({"kind": "problem", "key": other.key}, Problem.DoesNotExist),
            (
                {"kind": "problem", "key": other.key, "draft_id": other.id},
                AgentDraft.DoesNotExist,
            ),
        ):
            with self.assertRaises(error):
                self.tool("read_site", args)
        self.assertEqual(
            self.tool("read_site", {"kind": "problem", "key": "agenttest"})["goal_id"],
            self.goal.id,
        )
        self.assertEqual(
            self.tool("read_site", {"kind": "problem", "key": public.code})[
                "description"
            ],
            "Public seed",
        )
        self.assertIsNone(
            self.tool(
                "read_site",
                {
                    "kind": "problem",
                    "key": public.code,
                    "part": "editorial",
                },
            )["package"]
        )
        self.assertEqual(
            self.tool("search_problems", {"code": other.key})["results"], []
        )
        self.assertEqual(self.tool("search_site", {"query": other.key}), [])
        with patch("agent.search.similar_problems") as search:
            with self.assertRaises(ValueError):
                self.tool("semantic_search", {"similar_to": other.key})
            search.assert_not_called()
        with self.assertRaises(ValueError):
            self.tool("search_site", {"kind": "post", "query": "secret"})
        response = self.client.get(reverse("agent:goal", args=[self.goal.id]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="action" value="contest"')

    def test_problem_references_allow_public_and_private_authored_only(self):
        private = Problem.objects.create(
            code="ownreference",
            name="Reference",
            description="Private authored statement",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=False,
        )
        private.authors.add(self.profile)
        public = Problem.objects.create(
            code="pubreference",
            name="Reference",
            description="Public statement",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=True,
        )
        hidden = Problem.objects.create(
            code="hiddenreference",
            name="Reference",
            description="Other private statement",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=False,
        )
        restricted = Problem.objects.create(
            code="restrictedreference",
            name="Reference",
            description="Organization statement",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=True,
            is_organization_private=True,
        )
        Solution.objects.create(
            problem=private,
            content="Private editorial",
            publish_on=timezone.now(),
            is_public=False,
        )
        public_editorial = Solution.objects.create(
            problem=public,
            content="Hidden public-problem editorial",
            publish_on=timezone.now(),
            is_public=False,
        )
        for problem in (private, public):
            value = self.tool(
                "read_site",
                {"kind": "problem", "key": problem.code, "part": "statement"},
            )
            self.assertEqual(value["package"], problem.description)
            self.assertTrue(value["read_only"])
            self.assertNotIn("draft_id", value)
        for problem in (hidden, restricted):
            with self.assertRaises(Problem.DoesNotExist):
                self.tool("read_site", {"kind": "problem", "key": problem.code})
        self.assertEqual(
            self.tool(
                "read_site",
                {"kind": "problem", "key": private.code, "part": "editorial"},
            )["package"],
            "Private editorial",
        )
        self.assertIsNone(
            self.tool(
                "read_site",
                {"kind": "problem", "key": public.code, "part": "editorial"},
            )["package"]
        )
        public_editorial.is_public = True
        public_editorial.save()
        self.assertEqual(
            self.tool(
                "read_site",
                {"kind": "problem", "key": public.code, "part": "editorial"},
            )["package"],
            public_editorial.content,
        )
        codes = {
            row["code"]
            for row in self.tool("search_problems", {"query": "reference"})["results"]
        }
        self.assertEqual(codes, {public.code, private.code})
        response = self.client.get(
            reverse("agent:problem_search"), {"query": "reference"}
        )
        self.assertEqual({row["code"] for row in response.json()["results"]}, codes)
        self.assertEqual(
            {row["code"] for row in self.tool("search_site", {"query": "reference"})},
            codes,
        )
        with (
            override_settings(USE_ML=True),
            patch("agent.search.similar_problems", return_value=[]) as similar,
        ):
            result = self.tool("semantic_search", {"similar_to": private.code})
            self.assertTrue(result["available"])
            self.assertEqual(similar.call_args.args[0].code, private.code)
            with self.assertRaises(ValueError):
                self.tool("semantic_search", {"similar_to": hidden.code})
        with self.assertRaises(AgentDraft.DoesNotExist):
            self.tool(
                "update_problem_statement",
                {"code": private.code, "statement": self.package["statement"]},
            )
        with self.assertRaises(ValueError):
            self.tool(
                "save_contest", {"key": "referencecontest", "problems": [private.code]}
            )

    def test_hidden_contest_requires_ready_user_owned_problems(self):
        self.tool("save_problem", self.package)
        args = {
            "key": "agentcontest",
            "name": "Contest",
            "description": "Practice",
            "problems": ["agenttest"],
            "start": "2030-01-01T08:00:00+07:00",
            "end": "2030-01-01T10:00:00+07:00",
        }
        with self.assertRaises(ValueError):
            self.tool("save_contest", args)
        AgentDraft.objects.filter(kind="problem").update(
            ready_revision=AgentDraft.objects.get(kind="problem").revision
        )
        result = self.tool("save_contest", args)
        contest = Contest.objects.get(id=result["id"])
        self.assertFalse(contest.is_visible)
        self.assertFalse(contest.is_rated)
        self.assertTrue(contest.is_private)
        self.assertEqual(contest.problems.get().code, "agenttest")
        self.tool("save_contest", {**args, "name": "Updated"})
        self.assertEqual(Contest.objects.count(), 1)

    def test_daily_dispatch_no_overlap_and_paused_goal(self):
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        self.goal.daily, self.goal.next_run_at = True, timezone.now() - timedelta(
            minutes=1
        )
        self.goal.save()
        with (
            patch("agent.tasks.publish_run"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            dispatch_due_goals()
            dispatch_due_goals()
        self.assertEqual(self.goal.runs.filter(status="queued").count(), 1)
        self.goal.refresh_from_db()
        self.assertGreater(self.goal.next_run_at, timezone.now())
        self.goal.state = "paused"
        self.goal.save()
        with self.assertRaises(ValueError):
            make_run(self.goal.id)

    def test_model_snapshots_and_single_claim(self):
        self.goal.model = "Claude-Sonnet-4.6"
        self.goal.save()
        self.run.refresh_from_db()
        self.assertEqual(self.run.model, "Gemini-3-Flash")
        self.assertIsNone(claim_run(self.run.id))
        with self.assertRaises(ValueError):
            make_run(self.goal.id)

    def test_ui_permissions_rendering_events_and_cancel(self):
        self.assertEqual(self.client.get(reverse("agent:index")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("agent:goal", args=[self.goal.id])).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("agent:events", args=[self.run.id])).json()[
                "status"
            ],
            "running",
        )
        self.assertEqual(
            self.client.post(reverse("agent:cancel", args=[self.run.id])).status_code,
            302,
        )
        self.run.refresh_from_db()
        self.assertTrue(self.run.cancel_requested)
        with self.assertRaises(ValueError):
            self.tool("get_context", {})
        self.client.logout()
        self.assertEqual(self.client.get(reverse("agent:index")).status_code, 302)
        self.assertEqual(
            self.client.get(reverse("agent:events", args=[self.run.id])).status_code,
            401,
        )

    def test_docker_boundary(self):
        command = create_command()
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("--read-only", command)
        self.assertIn("no-new-privileges", command)
        self.assertNotIn("/var/run/docker.sock", " ".join(command))
        self.assertNotIn("POE_API_KEY", " ".join(command))

    def test_pi_uses_verified_model_context_metadata(self):
        models = pi_models("Claude-Opus-4.8", "glm-5.3", "Claude-Opus-4.8")
        self.assertEqual(len(models), 2)
        self.assertEqual(models[0]["contextWindow"], 1048576)
        self.assertEqual(models[1]["contextWindow"], 1000000)
        self.assertEqual(models[1]["input"], ["text"])
        self.assertNotIn("maxTokens", models[0])

    def test_delete_thread_hides_history_revokes_runs_and_keeps_drafts(self):
        self.goal.is_chat = True
        self.goal.save(update_fields=["is_chat"])
        self.tool("save_problem", self.package)
        draft = self.goal.drafts.get()
        self.run.token_digest = "previous-token"
        self.run.stream = {"content": "secret streamed message"}
        self.run.error = "secret error"
        self.run.save(update_fields=["token_digest", "stream", "error"])
        AgentEvent.objects.create(
            run=self.run, kind="assistant", content="secret message"
        )
        history = Path(self.temp.name) / ("g" + str(self.goal.id))
        history.mkdir()
        (history / "session.jsonl").write_text("secret session")
        url = reverse("agent:delete_thread", args=[self.goal.id])
        self.assertEqual(self.client.get(url).status_code, 405)
        with (
            patch("agent.views.publish_statuses") as publish,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(url, HTTP_ACCEPT="application/json")
            self.assertEqual(response.json()["url"], reverse("agent:index"))
        publish.assert_called_once_with([self.run.id])
        self.goal.refresh_from_db()
        self.run.refresh_from_db()
        self.assertEqual(self.goal.state, "deleted")
        self.assertEqual(self.run.status, "cancelled")
        self.assertTrue(self.run.cancel_requested)
        self.assertEqual(self.run.token_digest, "")
        self.assertEqual(self.goal.prompt, "")
        self.assertEqual(self.run.prompt, "")
        self.assertEqual(self.run.stream, {})
        self.assertEqual(self.run.error, "")
        self.assertFalse(self.run.events.exists())
        self.assertFalse(AgentToolCall.objects.filter(run=self.run).exists())
        self.assertFalse(history.exists())
        self.assertIsNone(
            record_event(self.run, kind="assistant", content="late response")
        )
        self.assertFalse(self.run.events.exists())
        for route, key in (
            ("chat", self.goal.id),
            ("goal", self.goal.id),
            ("events", self.run.id),
            ("grant", self.goal.id),
        ):
            self.assertEqual(
                self.client.get(reverse("agent:" + route, args=[key])).status_code, 404
            )
        self.assertEqual(
            self.client.post(
                reverse("agent:send", args=[self.goal.id]), {"message": "hi"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent:thread_settings", args=[self.goal.id]),
                {"title": "restore"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("agent:action", args=[self.goal.id]), {"action": "active"}
            ).status_code,
            404,
        )
        with self.assertRaises(ValueError):
            make_run(self.goal.id)
        self.assertIsNone(claim_run(self.run.id))
        self.assertTrue(AgentDraft.objects.filter(id=draft.id).exists())
        self.assertTrue(Problem.objects.filter(code="agenttest").exists())
        self.assertNotContains(self.client.get(reverse("agent:index")), url)
        self.assertContains(
            self.client.get(reverse("agent:drafts")), _("Deleted conversation")
        )
        other = AgentGoal.objects.create(
            owner=self.user, prompt="Another", is_chat=True
        )
        other_run = AgentRun.objects.create(
            goal=other,
            prompt="hi",
            model=self.run.model,
            review_model=self.run.review_model,
        )
        item = list_drafts(other_run, {})["drafts"][0]
        self.assertIsNone(item["workspace_url"])
        self.assertEqual(item["goal_title"], "")

    def test_delete_thread_is_owner_only_and_preserves_scheduled_goals(self):
        self.assertEqual(
            self.client.post(
                reverse("agent:delete_thread", args=[self.goal.id])
            ).status_code,
            404,
        )
        self.goal.is_chat = True
        self.goal.save(update_fields=["is_chat"])
        stranger = User.objects.create_superuser(
            "delete_stranger", "stranger@example.com", "pw"
        )
        Profile.objects.get_or_create(
            user=stranger, defaults={"language": self.language}
        )
        self.client.force_login(stranger)
        self.assertEqual(
            self.client.post(
                reverse("agent:delete_thread", args=[self.goal.id])
            ).status_code,
            404,
        )
        self.client.logout()
        self.assertEqual(
            self.client.post(
                reverse("agent:delete_thread", args=[self.goal.id])
            ).status_code,
            302,
        )
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.state, "active")

    def test_scheduled_progress_is_bounded_and_scoped(self):
        self.tool("save_problem", self.package)
        draft = self.goal.drafts.get()
        AgentDraft.objects.create(
            goal=AgentGoal.objects.create(owner=self.user, title="Other", prompt="x"),
            run=self.run,
            kind="post",
            object_id=999999,
            key="other-secret",
        )
        previous = AgentRun.objects.create(
            goal=self.goal,
            prompt="OLD PRIVATE TRANSCRIPT",
            model=self.run.model,
            review_model=self.run.review_model,
            status="failed",
            error="x" * 900,
        )
        self.goal.target_count = 2
        self.goal.save(update_fields=["target_count"])
        # Use the same live goal instance that the runtime claims.
        self.run.goal = self.goal
        prompt = run_prompt(self.run)
        snapshot = json.loads(prompt.split("Scheduled progress snapshot:\n", 1)[1])
        self.assertEqual(snapshot["draft_count"], 1)
        self.assertEqual(snapshot["completed_count"], 0)
        self.assertEqual(snapshot["remaining_count"], 2)
        self.assertEqual(snapshot["previous_run"]["id"], str(previous.id))
        self.assertEqual(len(snapshot["previous_run"]["error"]), 600)
        self.assertNotIn("other-secret", prompt)
        self.assertNotIn("OLD PRIVATE TRANSCRIPT", prompt)
        self.assertNotIn(self.package["statement"], prompt)
        draft.ready_revision = draft.revision
        draft.save(update_fields=["ready_revision"])
        snapshot = json.loads(
            run_prompt(self.run).split("Scheduled progress snapshot:\n", 1)[1]
        )
        self.assertEqual(snapshot["completed_count"], 1)
        self.assertEqual(snapshot["remaining_count"], 1)
        self.goal.target_count = 0
        snapshot = json.loads(
            run_prompt(self.run).split("Scheduled progress snapshot:\n", 1)[1]
        )
        self.assertIsNone(snapshot["remaining_count"])

    def test_runtime_keeps_chat_memory_and_discards_scheduled_memory(self):
        old = Path(self.temp.name) / ("g" + str(self.goal.id))
        old.mkdir()
        (old / "session.jsonl").write_text("OLD SESSION")
        message = {
            "role": "assistant",
            "content": [{"type": "text", "text": "Done"}],
            "stopReason": "stop",
        }
        for is_chat in (False, True):
            with self.subTest(is_chat=is_chat):
                self.goal.is_chat = is_chat
                self.run.goal = self.goal
                gateway = Path(self.temp.name) / ("r" + self.run.id.hex[:12])
                path = session_directory(self.run, Path(self.temp.name), gateway)
                self.assertEqual(path, old if is_chat else gateway / "history")
                process = MagicMock()
                process.stdout = io.StringIO(
                    json.dumps({"type": "message_end", "message": message})
                    + "\n"
                    + json.dumps({"type": "agent_settled"})
                    + "\n"
                )
                process.stderr = io.StringIO("")
                process.stdin = io.StringIO()
                self.run.expires_at = timezone.now() + timedelta(minutes=10)
                self.run.status = "running"
                self.run.save(update_fields=["expires_at", "status"])
                with (
                    patch("agent.runtime.claim_run", return_value=self.run),
                    patch("agent.runtime.os.getuid", return_value=1000),
                    patch("agent.runtime.os.chmod"),
                    patch("agent.runtime.GatewayServer"),
                    patch(
                        "agent.runtime.subprocess.Popen", return_value=process
                    ) as launch,
                    patch("agent.runtime.ensure_sandbox"),
                    patch("agent.runtime.control"),
                    patch("agent.runtime.backup_workspace", return_value=True),
                    patch("agent.runtime.save_session") as persist,
                    patch("agent.runtime.stop_container"),
                    patch("agent.runtime.complete_finite_goal"),
                    patch("agent.runtime.close_old_connections"),
                ):
                    self.assertTrue(run_agent_runtime(self.run.id))
                    self.assertEqual(
                        json.loads(launch.call_args.kwargs["env"]["AGENT_RUN_CONFIG"])[
                            "history"
                        ],
                        "/gateway/" + str(path.relative_to(Path(self.temp.name))),
                    )
                    if is_chat:
                        persist.assert_called_once_with(self.run.id, old, self.goal.id)
                        self.assertEqual(
                            json.loads(process.stdin.getvalue())["message"],
                            self.run.prompt,
                        )
                    else:
                        persist.assert_not_called()
                        self.assertIn(
                            "Scheduled progress snapshot", process.stdin.getvalue()
                        )
                self.assertFalse(gateway.exists())
                self.assertEqual((old / "session.jsonl").read_text(), "OLD SESSION")

    @override_settings(AGENT_MAX_CONCURRENT_RUNS=5)
    def test_five_runs_are_admitted_and_the_sixth_waits(self):
        admitted = [self.run]
        for index in range(5):
            goal = AgentGoal.objects.create(
                owner=self.user,
                title="Parallel %d" % index,
                prompt="Synthetic parallel run",
            )
            run = make_run(goal.id)
            claimed = claim_run(run.id)
            if index < 4:
                self.assertIsNotNone(claimed)
                admitted.append(claimed)
            else:
                self.assertIsNone(claimed)
                run.refresh_from_db()
                self.assertEqual(run.status, "queued")
        self.assertEqual(len(admitted), 5)

    def test_dst_and_timezone_validation(self):
        self.goal.timezone_name, self.goal.daily_time = (
            "America/Los_Angeles",
            datetime.strptime("02:30", "%H:%M").time(),
        )
        due = next_daily(
            self.goal, datetime(2027, 3, 14, 8, 0, tzinfo=datetime_timezone.utc)
        )
        self.assertEqual(due.astimezone(datetime_timezone.utc).hour, 10)
        form = GoalForm(
            data={
                "title": "x",
                "prompt": "work",
                "model": "Gemini-3-Flash",
                "review_model": "Claude-Sonnet-4.6",
                "timezone_name": "bad/zone",
                "daily_time": "04:00",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("timezone_name", form.errors)

    def test_expired_revoked_and_published_drafts_reject_mutation(self):
        self.tool("save_problem", self.package)
        problem = Problem.objects.get(code="agenttest")
        problem.is_public = True
        problem.save(update_fields=["is_public"])
        with self.assertRaises(ValueError):
            self.tool("save_problem", self.package)
        self.run.expires_at = timezone.now() - timedelta(seconds=1)
        self.run.save(update_fields=["expires_at"])
        with self.assertRaises(ValueError):
            self.tool("get_context", {})

    def test_external_package_edits_invalidate_evidence(self):
        self.tool("save_problem", self.package)
        problem = Problem.objects.get(code="agenttest")
        problem.time_limit = 3
        problem.save(update_fields=["time_limit"])
        with self.assertRaises(ValueError):
            self.tool("submit_solution", {"code": "agenttest", "solution": "reference"})

    def test_control_worker_reaps_expired_container_and_revokes_token(self):
        self.run.expires_at = timezone.now() - timedelta(seconds=1)
        self.run.token_digest = "capability"
        self.run.save(update_fields=["expires_at", "token_digest"])
        with (
            patch("agent.tasks.stop_container") as stop,
            patch("agent.tasks.retry_workspace_checkpoints"),
            patch("agent.tasks.rotate_idle_sandbox"),
        ):
            reap_runs()
        stop.assert_called_once_with(self.run.id)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "timed_out")
        self.assertEqual(self.run.token_digest, "")

    def test_finite_goal_completion_and_human_contest_selection(self):
        self.tool("save_problem", self.package)
        draft = AgentDraft.objects.get(kind="problem")
        draft.ready_revision = draft.revision
        draft.save(update_fields=["ready_revision"])
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        self.goal.target_count = 1
        self.goal.save(update_fields=["target_count"])
        complete_finite_goal(self.goal.id)
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.state, "complete")
        result = select_contest(
            self.goal.id,
            {
                "key": "humancontest",
                "name": "Human selection",
                "description": "",
                "problems": [draft.key],
                "start": "2030-01-01T08:00:00+07:00",
                "end": "2030-01-01T10:00:00+07:00",
            },
        )
        self.assertFalse(Contest.objects.get(id=result["result"]["id"]).is_visible)

    def test_another_owner_and_non_admin_cannot_access_goal(self):
        user = User.objects.create_user("agent_other", password="pw")
        Profile.objects.get_or_create(user=user, defaults={"language": self.language})
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("agent:index")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("agent:events", args=[self.run.id])).status_code,
            403,
        )
        user.is_superuser = True
        user.save(update_fields=["is_superuser"])
        self.assertEqual(
            self.client.get(reverse("agent:goal", args=[self.goal.id])).status_code, 404
        )

    def test_workspace_access_matrix_and_owner_private_drafts(self):
        self.tool("save_problem", self.package)
        own_draft = AgentDraft.objects.get(goal=self.goal)
        other = User.objects.create_superuser(
            "private_other", "other@example.com", "pw"
        )
        Profile.objects.get_or_create(user=other, defaults={"language": self.language})
        other_goal = AgentGoal.objects.create(
            owner=other, title="Secret other thread", prompt="secret"
        )
        other_run = make_run(other_goal.id)
        AgentDraft.objects.create(
            goal=other_goal,
            run=other_run,
            kind="post",
            object_id=999999,
            key="secret-other-draft",
            package={"title": "Secret other title"},
        )
        response = self.client.get(reverse("agent:drafts"))
        self.assertContains(response, 'data-draft-id="%s"' % own_draft.id)
        self.assertNotContains(response, "Secret other")
        self.assertNotContains(response, "secret-other-draft")
        self.assertEqual(
            self.client.get(
                reverse("agent:drafts"), {"goal": other_goal.id}
            ).status_code,
            404,
        )
        self.assertNotContains(
            self.client.get(reverse("agent:index")), "Secret other thread"
        )
        pages = [
            ("agent:index", []),
            ("agent:schedules", []),
            ("agent:drafts", []),
            ("agent:chat", [self.goal.id]),
            ("agent:goal", [self.goal.id]),
        ]
        get_apis = [
            ("agent:grant", [self.goal.id]),
            ("agent:events", [self.run.id]),
            ("agent:problem_search", []),
            ("agent:semantic_search", []),
        ]
        post_apis = [("agent:send", [self.goal.id]), ("agent:cancel", [self.run.id])]
        self.client.logout()
        for name, args in pages:
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 302)
            self.assertIn("next=", response.url)
        for name, args in get_apis:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 401)
        for name, args in post_apis:
            self.assertEqual(
                self.client.post(reverse(name, args=args)).status_code, 401
            )
        ordinary = User.objects.create_user(
            "ordinary_agent_denied", password="pw", is_staff=True
        )
        Profile.objects.get_or_create(
            user=ordinary, defaults={"language": self.language}
        )
        self.client.force_login(ordinary)
        for name, args in pages + get_apis:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403)
        for name, args in post_apis + [
            ("agent:action", [self.goal.id]),
            ("agent:thread_settings", [self.goal.id]),
            ("agent:new_thread", []),
        ]:
            self.assertEqual(
                self.client.post(reverse(name, args=args)).status_code, 403
            )
        self.client.force_login(other)
        for name, args in [
            ("agent:chat", [self.goal.id]),
            ("agent:goal", [self.goal.id]),
        ] + get_apis[:2]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 404)
        for name, args in post_apis + [
            ("agent:action", [self.goal.id]),
            ("agent:thread_settings", [self.goal.id]),
        ]:
            self.assertEqual(
                self.client.post(reverse(name, args=args)).status_code, 404
            )
        self.assertEqual(
            self.client.get(
                reverse("agent:problem_search"),
                {"query": "test", "goal_id": self.goal.id},
            ).status_code,
            404,
        )

    def test_problem_saves_reject_invalid_format_before_writes(self):
        bad = {**self.package, "statement": "### Input\nPlain sample table"}
        with self.assertRaises(ValueError):
            self.tool("save_problem", bad)
        self.assertFalse(Problem.objects.filter(code="agenttest").exists())
        self.assertFalse(self.goal.drafts.exists())
        bad_extra_section = {
            **self.package,
            "statement": self.package["statement"]
            + "\n### Constraints\nLimits above apply.\n",
        }
        with self.assertRaises(ValueError):
            self.tool("save_problem", bad_extra_section)
        self.assertFalse(Problem.objects.filter(code="agenttest").exists())
        self.tool("save_problem", self.package)
        draft = self.goal.drafts.get()
        original_revision = draft.revision
        with self.assertRaises(ValueError):
            self.tool("save_problem", bad)
        draft.refresh_from_db()
        self.assertEqual(draft.revision, original_revision)
        self.assertEqual(draft.package, self.package)
        self.assertEqual(
            Problem.objects.get(code="agenttest").description, self.package["statement"]
        )

    def test_shared_authoring_docs_and_statement_format(self):
        guide = self.tool("get_authoring_guide", {"topic": "statement"})
        self.assertIn("!!! question", guide["instructions"])
        for section in ("generator", "checker", "validator", "scoring"):
            doc = self.tool("get_test_data_docs", {"section": section})
            self.assertIn("#", doc["content"])
            self.assertGreater(doc["total_characters"], 100)
        self.assertIn(
            "validator",
            self.tool("get_test_data_docs", {"section": "validator"})[
                "content"
            ].lower(),
        )
        first = self.tool("get_test_data_docs", {"section": "checker", "limit": 100})
        second = self.tool(
            "get_test_data_docs",
            {"section": "checker", "offset": first["next_offset"], "limit": 100},
        )
        self.assertNotEqual(first["content"], second["content"])
        with self.assertRaises(ValueError):
            self.tool("get_test_data_docs", {"language": "../../settings"})
        self.assertTrue(statement_format(self.package)["passed"])
        bad = copy.deepcopy(self.package)
        bad["cases"] = [{"input": "100 100", "output": "200"}]
        self.assertFalse(statement_format(bad)["passed"])
        bad["statement"] = self.package["statement"].replace("```sample", "```text")
        self.assertFalse(statement_format(bad)["passed"])
        bad["statement"] = self.package["statement"].replace(
            '??? warning "Note"', '???+ warning "Note"'
        )
        self.assertFalse(statement_format(bad)["passed"])

    def test_auto_tag_tool_removed_and_legacy_pending_job_cancelled(self):
        self.tool("save_problem", self.package)
        with self.assertRaisesMessage(ValueError, _("Invalid tool request")):
            self.tool("auto_tag_problem", {"code": "agenttest"})
        draft = self.goal.drafts.get(key="agenttest")
        legacy = AgentExecution.objects.create(
            draft=draft,
            run=self.run,
            revision=draft.revision,
            role="tagging",
            evidence={"status": "P"},
        )
        with patch("agent.authoring.LLMService") as service:
            result = run_analysis(legacy.id, site_revision)
        service.assert_not_called()
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(Problem.objects.get(code="agenttest").types.exists())

    def test_statement_review_jobs_require_current_revision(self):
        self.tool("save_problem", self.package)
        with (
            patch("agent.authoring.current_app.send_task") as send,
            self.captureOnCommitCallbacks(execute=True),
        ):
            review = self.tool("review_statement", {"code": "agenttest"})
            again = self.tool("review_statement", {"code": "agenttest"})
        send.assert_called_once()
        self.assertEqual(review["execution_id"], again["execution_id"])
        response = MagicMock(status_code=200)
        response.json.return_value = {
            "choices": [{"message": {"content": ""}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }
        response.json.return_value["choices"][0]["message"]["content"] = (
            "*Thinking...*\n> Checking the task...\n\nReview result:\n```json\n"
            + json.dumps({"passed": True, "summary": "consistent", "issues": []})
            + "\n```"
        )
        with patch("agent.authoring.LLMService") as service:
            service.return_value._remove_thinking_content.side_effect = (
                lambda text: LLMService._remove_thinking_content(None, text)
            )
            service.return_value.open_chat_completion.return_value.__enter__.return_value = (
                response
            )
            result = run_analysis(review["execution_id"], site_revision)
        self.assertTrue(result["passed"])
        self.tool("save_problem", {**self.package, "editorial": "A new proof"})
        self.assertTrue(
            self.tool("execution_status", {"execution_id": review["execution_id"]})[
                "stale"
            ]
        )
        with (
            patch("agent.authoring.current_app.send_task"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            stale = self.tool("review_statement", {"code": "agenttest"})
        self.tool("save_problem", {**self.package, "editorial": "Changed again"})
        with patch("agent.authoring.LLMService") as service:
            result = run_analysis(stale["execution_id"], site_revision)
        service.assert_not_called()
        self.assertEqual(result["status"], "cancelled")

    def test_analysis_rejects_malformed_and_unsafe_model_results(self):
        ProblemType.objects.create(name="Implementation", full_name="Implementation")
        self.tool("save_problem", self.package)
        responses = (
            (
                "review_statement",
                {
                    "passed": True,
                    "summary": "ok",
                    "issues": ["Input bounds contradict validator."],
                },
            ),
            ("review_statement", {"passed": "true", "summary": "ok", "issues": []}),
        )
        for tool, answer in responses:
            with (
                patch("agent.authoring.current_app.send_task"),
                self.captureOnCommitCallbacks(execute=True),
            ):
                job = self.tool(tool, {"code": "agenttest"})
            response = MagicMock(status_code=200)
            response.json.return_value = {
                "choices": [{"message": {"content": json.dumps(answer)}}]
            }
            with (
                patch("agent.authoring.LLMService") as service,
                patch("agent.authoring.logger"),
            ):
                service.return_value._remove_thinking_content.side_effect = (
                    lambda text: LLMService._remove_thinking_content(None, text)
                )
                service.return_value.open_chat_completion.return_value.__enter__.return_value = (
                    response
                )
                result = run_analysis(job["execution_id"], site_revision)
            self.assertFalse(result["passed"])
        self.assertFalse(Problem.objects.get(code="agenttest").types.exists())

    def test_statement_review_does_not_certify_after_permission_revoked(self):
        self.tool("save_problem", self.package)
        with (
            patch("agent.authoring.current_app.send_task"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            job = self.tool("review_statement", {"code": "agenttest"})
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        with patch("agent.authoring.LLMService") as service:
            result = run_analysis(job["execution_id"], site_revision)
        service.assert_not_called()
        self.assertEqual(result["status"], "cancelled")

    def test_analysis_pending_on_stopped_run_can_be_retried(self):
        self.tool("save_problem", self.package)
        with (
            patch("agent.authoring.current_app.send_task"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            first = self.tool("review_statement", {"code": "agenttest"})
        AgentRun.objects.filter(id=self.run.id).update(status="failed")
        self.run = claim_run(make_run(self.goal.id).id)
        with (
            patch("agent.authoring.current_app.send_task") as send,
            self.captureOnCommitCallbacks(execute=True),
        ):
            retry = self.tool("review_statement", {"code": "agenttest"})
        self.assertNotEqual(first["execution_id"], retry["execution_id"])
        send.assert_called_once()

    def test_draft_pagination_preserves_owner_filter(self):
        AgentDraft.objects.bulk_create(
            [
                AgentDraft(
                    goal=self.goal,
                    run=self.run,
                    kind="post",
                    object_id=100000 + index,
                    key="draft-%s" % index,
                    package={"title": "Draft %s" % index},
                )
                for index in range(31)
            ]
        )
        response = self.client.get(
            reverse("agent:drafts"), {"kind": "post", "goal": self.goal.id}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.count(b"data-draft-id="), 30)
        self.assertContains(response, "page=2")
        response = self.client.get(
            reverse("agent:drafts"), {"kind": "post", "goal": self.goal.id, "page": 2}
        )
        self.assertEqual(response.content.count(b"data-draft-id="), 1)
        self.assertEqual(
            self.client.get(reverse("agent:drafts"), {"goal": "invalid"}).status_code,
            404,
        )

    def test_post_search_cannot_read_another_agents_hidden_org_draft(self):
        mine = self.tool(
            "save_post",
            {"key": "mine", "title": "Workspace mine", "content": "My draft"},
        )
        other = User.objects.create_superuser("post_other", "other@example.com", "pw")
        other_profile, _ = Profile.objects.get_or_create(
            user=other, defaults={"language": self.language}
        )
        other_profile.organizations.add(self.org)
        goal = AgentGoal.objects.create(
            owner=other, organization=self.org, title="Other", prompt="Other"
        )
        run = claim_run(make_run(goal.id).id)
        secret = invoke_tool(
            run.id,
            "save_post",
            {
                "key": "secret",
                "title": "Workspace secret",
                "content": "Secret private contents",
            },
            "other-post",
        )["result"]
        result = self.tool("search_site", {"kind": "post", "query": "Workspace"})
        self.assertEqual([item["id"] for item in result], [mine["id"]])
        self.assertNotIn(secret["id"], [item["id"] for item in result])

    def test_composer_uses_real_community_flag_before_starting_runtime(self):
        with (
            patch(
                "judge.tasks.blog_composer.run_agent_runtime", return_value=False
            ) as runtime,
            patch.object(compose_blog_task, "update_state"),
        ):
            result = compose_blog_task.apply(
                args=[self.user.id, None, "Write a tutorial", self.org.id, "Tutorial"],
                throw=True,
            ).result
        self.assertFalse(result["success"])
        runtime.assert_called_once()
        self.assertTrue(AgentRun.objects.filter(purpose="composer").exists())

    def test_unix_gateway_rejects_bad_run_capability(self):
        directory = Path(self.temp.name)
        server = GatewayServer(
            directory / "gateway.sock", self.run.id, "secret-test-capability"
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(3)
                connection.connect(str(directory / "gateway.sock"))
                connection.sendall(
                    b"POST /tools/get_context HTTP/1.0\r\nAuthorization: Bearer wrong\r\nContent-Length: 2\r\n\r\n{}"
                )
                response = connection.recv(4096)
                self.assertIn(b"401", response.split(b"\r\n", 1)[0])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_owner_permission_revocation_stops_site_tools(self):
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        with self.assertRaises(ValueError):
            self.tool("get_context", {})

    def test_large_packages_offer_bounded_parts_and_chunked_case_reads(self):
        package = {
            **self.package,
            "cases": [
                {"input": "1 " * 100000, "output": "200000\n"},
                self.package["cases"][0],
            ],
        }
        self.tool("save_problem", package)
        info = self.tool("read_site", {"kind": "problem", "key": "agenttest"})
        self.assertEqual(info["part"], "metadata")
        self.assertEqual(info["package"]["case_count"], 2)
        chunk = self.tool(
            "read_site",
            {
                "kind": "problem",
                "key": "agenttest",
                "part": "case_input",
                "limit": 1000,
            },
        )
        self.assertEqual(len(chunk["package"]["content"]), 1000)
        self.assertEqual(chunk["package"]["next_offset"], 1000)

    def test_problem_attachments_upload_update_review_and_resave(self):
        self.tool("save_problem", self.package)
        draft = AgentDraft.objects.get(kind="problem")
        original_revision = draft.revision
        draft.ready_revision = draft.revision
        draft.accepted_at = timezone.now()
        draft.save()
        result = self.tool(
            "upload_problem_attachment",
            {
                "code": "agenttest",
                "filename": "starter.cpp",
                "data_base64": base64.b64encode(b"// starter\n").decode(),
                "description": "Starter",
            },
            "attach-one",
        )
        item = result["attachment"]
        self.assertEqual(item["text_preview"], "// starter\n")
        self.assertEqual(item["size"], 11)
        self.assertNotIn("storage_key", item)
        self.assertIn("/attachments/", item["url"])
        self.assertEqual(ProblemAttachment.objects.count(), 1)
        self.assertEqual(
            self.tool(
                "upload_problem_attachment",
                {
                    "code": "agenttest",
                    "filename": "starter.cpp",
                    "data_base64": base64.b64encode(b"// starter\n").decode(),
                    "description": "Starter",
                },
                "attach-one",
            ),
            result,
        )
        draft.refresh_from_db()
        self.assertNotEqual(original_revision, draft.revision)
        self.assertEqual(draft.ready_revision, "")
        self.assertIsNone(draft.accepted_at)
        self.assertEqual(
            analysis_context(draft)["attachments"][0]["sha256"], item["sha256"]
        )
        old_path = ProblemAttachment.objects.get().file.path
        with self.captureOnCommitCallbacks(execute=True):
            updated = self.tool(
                "update_problem_attachment",
                {
                    "code": "agenttest",
                    "attachment_id": item["id"],
                    "filename": "template.cpp",
                    "description": "Use this template",
                    "order": 4,
                },
            )["attachment"]
        self.assertEqual(updated["filename"], "template.cpp")
        self.assertEqual(updated["order"], 4)
        self.assertEqual(updated["sha256"], item["sha256"])
        self.assertFalse(Path(old_path).exists())
        self.assertEqual(
            self.tool("list_problem_attachments", {"code": "agenttest"})["attachments"],
            [updated],
        )
        self.tool(
            "save_problem", {**self.package, "attachments": [{"filename": "fake"}]}
        )
        draft.refresh_from_db()
        self.assertEqual(draft.package["attachments"], [updated])
        self.assertEqual(
            draft.site_hash,
            site_revision(Problem.get_cached_instances(draft.object_id)[0]),
        )
        # The normal site attachment endpoint supplies the file with problem permissions.
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(item["url"]).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(item["url"]).status_code, 302)

    def test_problem_attachments_thread_source_scope_and_external_changes(self):
        self.tool("save_problem", self.package)
        source = AgentAttachment.objects.create(
            goal=self.goal,
            name="figure.png",
            kind="image",
            mime_type="image/png",
            size=3,
            sha256=hashlib.sha256(b"abc").hexdigest(),
        )
        path = attachment_path(source.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"abc")
        item = self.tool(
            "upload_problem_attachment",
            {"code": "agenttest", "thread_attachment_id": str(source.id)},
        )["attachment"]
        self.assertEqual(item["sha256"], source.sha256)
        other = AgentGoal.objects.create(owner=self.user, title="Other", prompt="Other")
        source.goal = other
        source.save()
        with self.assertRaises(AgentAttachment.DoesNotExist):
            self.tool(
                "upload_problem_attachment",
                {"code": "agenttest", "thread_attachment_id": str(source.id)},
            )
        with self.assertRaises(AgentDraft.DoesNotExist):
            self.tool("list_problem_attachments", {"code": "notmine"})
        stored = ProblemAttachment.objects.get(id=item["id"])
        Path(stored.file.path).write_bytes(b"xyz")
        with self.assertRaises(ValueError):
            self.tool("list_problem_attachments", {"code": "agenttest"})
        Path(stored.file.path).write_bytes(b"abc")
        ProblemAttachment.objects.filter(id=item["id"]).update(
            description="External edit"
        )
        with self.assertRaises(ValueError):
            self.tool("list_problem_attachments", {"code": "agenttest"})

    def test_problem_attachments_validation_quota_and_rollback(self):
        self.tool("save_problem", self.package)
        valid = {"code": "agenttest", "filename": "file.txt", "data_base64": "YWJj"}
        for extra in (
            {"filename": "../bad.txt"},
            {"data_base64": "!"},
            {"order": True},
            {"description": "x" * 256},
            {"thread_attachment_id": str(uuid.uuid4())},
        ):
            with self.assertRaises(ValueError):
                self.tool("upload_problem_attachment", {**valid, **extra})
        with patch(
            "agent.tools.AgentToolCall.objects.create",
            side_effect=RuntimeError("record failure"),
        ):
            with self.assertRaisesMessage(RuntimeError, "record failure"):
                self.tool("upload_problem_attachment", valid)
        self.assertFalse(ProblemAttachment.objects.exists())
        self.assertFalse(
            any(
                path.is_file()
                for path in Path(self.temp.name, "problem_attachments").rglob("*")
            )
        )
        item = self.tool("upload_problem_attachment", valid)["attachment"]
        with self.assertRaisesMessage(
            ValueError, _("Attachment filename already exists")
        ):
            self.tool("upload_problem_attachment", valid)
        with self.assertRaisesMessage(
            ValueError, _("Renaming must preserve the attachment extension")
        ):
            self.tool(
                "update_problem_attachment",
                {
                    "code": "agenttest",
                    "attachment_id": item["id"],
                    "filename": "file.exe",
                },
            )
        old_path = ProblemAttachment.objects.get().file.path
        with patch(
            "agent.tools.AgentToolCall.objects.create",
            side_effect=RuntimeError("record failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.tool(
                    "update_problem_attachment",
                    {
                        "code": "agenttest",
                        "attachment_id": item["id"],
                        "filename": "renamed.txt",
                    },
                )
        self.assertTrue(Path(old_path).exists())
        self.assertEqual(ProblemAttachment.objects.get().filename, "file.txt")
        self.assertEqual(
            len(
                [
                    p
                    for p in Path(self.temp.name, "problem_attachments").rglob("*")
                    if p.is_file()
                ]
            ),
            1,
        )
        for index in range(1, 10):
            self.tool(
                "upload_problem_attachment", {**valid, "filename": "file%d.txt" % index}
            )
        with self.assertRaisesMessage(
            ValueError, _("Problem attachment quota exceeded")
        ):
            self.tool(
                "upload_problem_attachment", {**valid, "filename": "overflow.txt"}
            )

    def test_problem_attachment_goal_scope_and_published_guard(self):
        self.tool("save_problem", self.package)
        attachment = self.tool(
            "upload_problem_attachment",
            {"code": "agenttest", "filename": "example.txt", "data_base64": "AA=="},
        )["attachment"]
        self.assertNotIn("text_preview", attachment)
        self.tool("save_problem", {**self.package, "code": "agentother"})
        with self.assertRaises(ProblemAttachment.DoesNotExist):
            self.tool(
                "update_problem_attachment",
                {
                    "code": "agentother",
                    "attachment_id": attachment["id"],
                    "description": "Wrong problem",
                },
            )
        other_goal = AgentGoal.objects.create(
            owner=self.user, title="Other", prompt="Other"
        )
        other_run = claim_run(make_run(other_goal.id).id)
        for name in (
            "list_problem_attachments",
            "upload_problem_attachment",
            "update_problem_attachment",
        ):
            with self.assertRaises(AgentDraft.DoesNotExist):
                invoke_tool(other_run.id, name, {"code": "agenttest"}, uuid.uuid4().hex)
        problem = Problem.objects.get(code="agenttest")
        problem.is_public = True
        problem.save()
        for name in (
            "list_problem_attachments",
            "upload_problem_attachment",
            "update_problem_attachment",
        ):
            with self.assertRaises(ValueError):
                self.tool(name, {"code": "agenttest"})

    def test_poe_web_search_alias_preserves_session_history(self):
        payload = {
            "tools": [{"type": "function", "function": {"name": "web_search"}}],
            "tool_choice": {"type": "function", "function": {"name": "web_search"}},
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call1",
                            "function": {"name": "web_search", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "name": "web_search",
                    "tool_call_id": "call1",
                    "content": "web_search is quoted source text",
                },
            ],
        }
        clean = compatible_tool_names(payload)
        self.assertEqual(clean["tools"][0]["function"]["name"], "research_web")
        self.assertEqual(clean["tool_choice"]["function"]["name"], "research_web")
        self.assertEqual(
            clean["messages"][0]["tool_calls"][0]["function"]["name"], "research_web"
        )
        self.assertEqual(clean["messages"][1]["name"], "research_web")
        self.assertEqual(
            clean["messages"][1]["content"], payload["messages"][1]["content"]
        )
        self.assertEqual(payload["tools"][0]["function"]["name"], "web_search")
        with patch("agent.tools.web_search", return_value={"searched": True}) as search:
            invoke_tool(self.run.id, "research_web", {"query": "docs"}, "alias")
            self.assertEqual(search.call_args.args[2], "alias")

    def test_binary_problem_upload_streams_beyond_json_limit_and_retries(self):
        self.tool("save_problem", self.package)
        content = b"x" * (13 * 1024 * 1024)
        metadata = {
            "code": "agenttest",
            "filename": "data.bin",
            "request_id": "large-binary",
        }
        handler = GatewayHandler.__new__(GatewayHandler)
        handler.headers = {
            "Content-Length": str(len(content)),
            "X-Agent-Metadata": base64.b64encode(
                json.dumps(metadata).encode()
            ).decode(),
        }
        handler.send_json = MagicMock()
        for attempt in range(2):
            handler.rfile = io.BytesIO(content)
            handler.upload_problem_file(self.run)
            status, payload = handler.send_json.call_args.args
            self.assertEqual(status, 200)
            self.assertEqual(payload["result"]["attachment"]["size"], len(content))
            self.assertEqual(
                payload["result"]["attachment"]["sha256"],
                hashlib.sha256(content).hexdigest(),
            )
        self.assertEqual(ProblemAttachment.objects.count(), 1)
        self.assertEqual(
            AgentToolCall.objects.filter(name="upload_problem_attachment").count(), 1
        )
        handler.headers["Content-Length"] = str(100 * 1024 * 1024 + 1)
        handler.rfile = MagicMock()
        handler.upload_problem_file(self.run)
        self.assertEqual(handler.send_json.call_args.args[0], 413)
        handler.rfile.read.assert_not_called()
        handler.headers["Content-Length"] = "0"
        metadata["host_path"] = "/etc/passwd"
        handler.headers["X-Agent-Metadata"] = base64.b64encode(
            json.dumps(metadata).encode()
        ).decode()
        with self.assertRaises(ValueError):
            handler.upload_problem_file(self.run)

    @override_settings(PAGEDOWN_IMAGE_UPLOAD_ENABLED=True)
    def test_pagedown_image_upload_binary_retry_and_dimensions(self):
        stream = io.BytesIO()
        Image.new("RGB", (120, 80), "white").save(stream, format="PNG")
        content = stream.getvalue()
        metadata = {"filename": "diagram.png", "request_id": "image-upload"}
        handler = GatewayHandler.__new__(GatewayHandler)
        handler.headers = {
            "Content-Length": str(len(content)),
            "X-Agent-Metadata": base64.b64encode(
                json.dumps(metadata).encode()
            ).decode(),
        }
        handler.send_json = MagicMock()
        for attempt in range(2):
            handler.rfile = io.BytesIO(content)
            handler.upload_problem_file(self.run, tool_name="upload_image")
            status, payload = handler.send_json.call_args.args
            self.assertEqual(status, 200)
            image = payload["result"]
            self.assertEqual((image["width"], image["height"]), (120, 80))
            self.assertEqual(image["content_type"], "image/png")
            self.assertEqual(image["sha256"], hashlib.sha256(content).hexdigest())
            self.assertIn(image["url"], image["markdown"])
            self.assertRegex(image["url"], r"/[0-9a-f]{32}/diagram\.png$")
        self.assertEqual(AgentToolCall.objects.filter(name="upload_image").count(), 1)
        paths = list(Path(self.temp.name).rglob("diagram.png"))
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0].read_bytes(), content)

    @override_settings(
        PAGEDOWN_IMAGE_UPLOAD_ENABLED=True, PAGEDOWN_IMAGE_UPLOAD_MAX_SIZE=500
    )
    def test_pagedown_image_upload_rejects_invalid_and_oversized_images(self):
        handler = GatewayHandler.__new__(GatewayHandler)
        handler.send_json = MagicMock()
        handler.headers = {"Content-Length": "501"}
        handler.rfile = MagicMock()
        handler.upload_problem_file(self.run, tool_name="upload_image")
        self.assertEqual(handler.send_json.call_args.args[0], 413)
        handler.rfile.read.assert_not_called()
        for name, content in (("fake.png", b"not an image"), ("image.svg", b"<svg/>")):
            handler.headers = {
                "Content-Length": str(len(content)),
                "X-Agent-Metadata": base64.b64encode(
                    json.dumps({"filename": name, "request_id": name}).encode()
                ).decode(),
            }
            handler.rfile = io.BytesIO(content)
            with self.assertRaises(ValueError):
                handler.upload_problem_file(self.run, tool_name="upload_image")
        self.assertEqual(AgentToolCall.objects.filter(name="upload_image").count(), 0)
        self.assertEqual(list(Path(self.temp.name).rglob("fake.png")), [])

    @override_settings(PAGEDOWN_IMAGE_UPLOAD_ENABLED=True)
    def test_pagedown_image_upload_cleans_storage_on_transaction_failure(self):
        stream = io.BytesIO()
        Image.new("RGB", (2, 2)).save(stream, format="PNG")
        content = stream.getvalue()
        handler = GatewayHandler.__new__(GatewayHandler)
        handler.headers = {
            "Content-Length": str(len(content)),
            "X-Agent-Metadata": base64.b64encode(
                json.dumps(
                    {"filename": "rollback.png", "request_id": "rollback"}
                ).encode()
            ).decode(),
        }
        handler.rfile = io.BytesIO(content)
        handler.send_json = MagicMock()
        with patch(
            "agent.tools.AgentToolCall.objects.create",
            side_effect=RuntimeError("database failure"),
        ):
            with self.assertRaises(RuntimeError):
                handler.upload_problem_file(self.run, tool_name="upload_image")
        self.assertEqual(list(Path(self.temp.name).rglob("rollback.png")), [])

    def test_problem_attachment_sandbox_loader_boundary(self):
        root = Path(self.temp.name)
        workspace = root / "workspace"
        attachments = root / "attachments"
        workspace.mkdir()
        attachments.mkdir()
        (workspace / "binary.zip").write_bytes(b"\x00\xffZIP")
        (attachments / "figure.png").write_bytes(b"image")
        (root / "secret").write_text("secret")
        (workspace / "escape").symlink_to(root / "secret")
        with (workspace / "big").open("wb") as stream:
            stream.truncate(100 * 1024 * 1024 + 1)
        script = """
import assert from 'node:assert/strict';
import {loadAttachmentFile} from './agent/docker/attachment-files.mjs';
const roots=JSON.parse(process.argv[1]);
const binary=await loadAttachmentFile('binary.zip', roots);
const chunks=[];for await(const chunk of binary.stream)chunks.push(chunk);
assert.equal(Buffer.concat(chunks).toString('base64'), 'AP9aSVA=');await binary.close();
const image=await loadAttachmentFile(roots[1]+'/figure.png', roots);
assert.equal(image.filename, 'figure.png');await image.close();
for (const path of ['escape', '../secret', 'big', '.']) await assert.rejects(loadAttachmentFile(path, roots));
"""
        subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                script,
                json.dumps([str(workspace), str(attachments)]),
            ],
            check=True,
            capture_output=True,
        )

    def test_file_manifest_upload_loader_and_workspace_boundary(self):
        workspace = Path(self.temp.name) / "files"
        workspace.mkdir()
        manifest = {
            "code": "filetest",
            "name": "Files",
            "statement_path": "statement.md",
            "editorial_path": "editorial.md",
            "generator_path": "gen.py",
            "validator_path": "validator.py",
            "solutions": [
                {
                    "name": "reference",
                    "language": "CPP17",
                    "source_path": "solution.cpp",
                }
            ],
            "cases": [
                {"input_path": "input.txt", "output_path": "output.txt"},
                {"input_path": "sample.in", "output_path": "sample.out"},
            ],
        }
        files = {
            "statement.md": self.package["statement"],
            "editorial.md": self.package["editorial"],
            "gen.py": self.package["generator"],
            "validator.py": self.package["validator"],
            "solution.cpp": self.package["solutions"][0]["source"],
            "input.txt": "1 " * 100000,
            "output.txt": "200000\n",
            "sample.in": self.package["cases"][0]["input"],
            "sample.out": self.package["cases"][0]["output"],
        }
        for name, content in files.items():
            (workspace / name).write_text(content)
        (workspace / "manifest.json").write_text(json.dumps(manifest))
        module = (Path(__file__).parent / "docker" / "package-files.mjs").as_uri()
        script = "const {loadProblemFiles}=await import(process.argv[1]);console.log(JSON.stringify(await loadProblemFiles('manifest.json',process.argv[2])));"
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, module, str(workspace)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(len(payload["cases"][0]["input"]), 200000)
        self.tool("save_problem", payload)
        (Path(self.temp.name) / "outside.txt").write_text("outside")
        manifest["statement_path"] = "../outside.txt"
        (workspace / "manifest.json").write_text(json.dumps(manifest))
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, module, str(workspace)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("escapes workspace", result.stderr)
        manifest["statement_path"] = "statement.md"
        (workspace / "manifest.json").write_text(json.dumps(manifest))
        (workspace / "input.txt").write_bytes(b"\xff")
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, module, str(workspace)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("encoded data", result.stderr)

    def test_new_conversation_is_separate_from_schedules(self):
        with patch("agent.tasks.publish_run") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("agent:new_thread"),
                    {
                        "title": "Graphs",
                        "message": "Help with graph problems",
                        "model": "Gemini-3-Flash",
                        "review_model": "Claude-Sonnet-4.6",
                        "organization": self.org.id,
                    },
                )
        thread = AgentGoal.objects.get(title="Graphs")
        self.assertRedirects(response, reverse("agent:chat", args=[thread.id]))
        self.assertTrue(thread.is_chat)
        self.assertFalse(thread.daily)
        self.assertIsNone(thread.next_run_at)
        self.assertEqual(thread.runs.get().prompt, "Help with graph problems")
        publish.assert_called_once()
        self.assertContains(self.client.get(reverse("agent:index")), "Graphs")
        schedules = self.client.get(reverse("agent:schedules"))
        self.assertContains(schedules, self.goal.title)
        self.assertNotContains(schedules, "Graphs")

    def test_disabled_new_chat_rolls_back_and_invalid_models_rejected(self):
        data = {
            "message": "hello",
            "model": "Gemini-3-Flash",
            "review_model": "Claude-Sonnet-4.6",
        }
        initial = AgentGoal.objects.count()
        with override_settings(AGENT_ENABLED=False):
            self.assertEqual(
                self.client.post(reverse("agent:new_thread"), data).status_code, 400
            )
        self.assertEqual(AgentGoal.objects.count(), initial)
        data["model"] = "unsupported-model"
        self.assertEqual(
            self.client.post(reverse("agent:new_thread"), data).status_code, 400
        )
        self.assertEqual(AgentGoal.objects.count(), initial)

    def test_chat_shows_multiple_turns_and_escapes_generated_content(self):
        AgentEvent.objects.create(
            run=self.run,
            kind="assistant",
            content="**First answer** <script>alert(1)</script>",
        )
        AgentEvent.objects.create(
            run=self.run, kind="execution", content='{"tool":"bash"}'
        )
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        second = make_run(self.goal.id, "Next question")
        AgentEvent.objects.create(run=second, kind="assistant", content="Second answer")
        other = AgentGoal.objects.create(
            owner=self.user, title="Other", prompt="Other", is_chat=True
        )
        other_run = make_run(other.id, "Other private message")
        AgentEvent.objects.create(
            run=other_run, kind="assistant", content="Other private answer"
        )
        response = self.client.get(reverse("agent:chat", args=[self.goal.id]))
        self.assertContains(response, "First answer")
        self.assertContains(response, "Second answer")
        self.assertContains(response, "Next question")
        self.assertContains(response, "agent-tool-event")
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertNotContains(response, "Other private answer")
        event = self.client.get(reverse("agent:events", args=[self.run.id])).json()[
            "events"
        ][0]
        self.assertIn("<strong>First answer</strong>", event["content_html"])
        self.assertNotIn("<script>", event["content_html"])

    def test_glm_thread_model_persists_after_reload_and_next_run(self):
        response = self.client.post(
            reverse("agent:thread_settings", args=[self.goal.id]),
            {
                "title": self.goal.title,
                "model": "glm-5.3",
                "review_model": "glm-5.3",
                "organization": self.org.id,
                "max_tokens": 8192,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.model, "glm-5.3")
        self.assertEqual(self.goal.review_model, "glm-5.3")
        reloaded = self.client.get(reverse("agent:chat", args=[self.goal.id]))
        self.assertEqual(reloaded.status_code, 200)
        self.assertIn('value="glm-5.3" selected', reloaded.content.decode())
        self.assertEqual(AgentRun.objects.get(id=self.run.id).model, "Gemini-3-Flash")
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        with patch("agent.tasks.publish_run"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("agent:send", args=[self.goal.id]), {"message": "Hello"}
                )
        self.assertEqual(response.status_code, 201)
        fresh = AgentRun.objects.get(id=response.json()["id"])
        self.assertEqual(fresh.model, "glm-5.3")
        self.assertEqual(fresh.review_model, "glm-5.3")

    def test_thread_settings_autosave_json_and_validation(self):
        endpoint = reverse("agent:thread_settings", args=[self.goal.id])
        data = {
            "title": self.goal.title,
            "model": "glm-5.3",
            "review_model": "Gemini-3-Flash",
            "max_tokens": 8192,
        }
        response = self.client.post(endpoint, data, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.model, "glm-5.3")
        invalid = self.client.post(
            endpoint, {**data, "model": "unknown"}, HTTP_ACCEPT="application/json"
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("model", invalid.json()["fields"])
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.model, "glm-5.3")

    def test_chat_send_overlap_settings_and_private_scope(self):
        endpoint = reverse("agent:send", args=[self.goal.id])
        self.assertEqual(self.client.post(endpoint, {"message": ""}).status_code, 400)
        self.assertEqual(
            self.client.post(endpoint, {"message": "hello"}).status_code, 409
        )
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        with patch("agent.tasks.publish_run") as publish:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(endpoint, {"message": "hello"})
        self.assertEqual(response.status_code, 201)
        self.assertIn("events_url", response.json())
        publish.assert_called_once()
        self.goal.daily = True
        self.goal.save(update_fields=["daily"])
        response = self.client.post(
            reverse("agent:thread_settings", args=[self.goal.id]),
            {
                "title": "Renamed",
                "model": "Claude-Sonnet-4.6",
                "review_model": "Gemini-3-Flash",
                "organization": self.org.id,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.title, "Renamed")
        self.assertTrue(self.goal.daily)
        fresh = self.goal.runs.order_by("-created_at").first()
        self.assertEqual(fresh.model, "Gemini-3-Flash")
        other_user = User.objects.create_superuser(
            "other_chat_owner", "other@example.com", "pw"
        )
        Profile.objects.create(user=other_user, language=self.language)
        self.client.force_login(other_user)
        self.assertEqual(
            self.client.get(reverse("agent:chat", args=[self.goal.id])).status_code, 404
        )
        self.assertEqual(
            self.client.post(endpoint, {"message": "hello"}).status_code, 404
        )
        self.client.logout()
        self.assertEqual(
            self.client.post(endpoint, {"message": "hello"}).status_code, 401
        )

    def test_chat_context_batches_history_queries(self):
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        for number in range(10):
            run = AgentRun.objects.create(
                goal=self.goal,
                prompt="turn " + str(number),
                model=self.goal.model,
                review_model=self.goal.review_model,
                status="succeeded",
            )
            AgentEvent.objects.create(run=run, kind="assistant", content="answer")
        request = RequestFactory().get("/agent/")
        request.user = self.user
        # History, events, attachments, drafts and the thread sidebar: constant in turn count.
        with self.assertNumQueries(5):
            context = chat_context(request, self.goal)
            list(context["threads"])
        self.assertEqual(len(context["turns"]), 11)

    def test_json_cancel_and_chat_redirect(self):
        response = self.client.post(
            reverse("agent:cancel", args=[self.run.id]), HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.json(), {"cancel_requested": True})
        response = self.client.post(
            reverse("agent:action", args=[self.goal.id]),
            {"action": "paused", "return_to": "chat"},
        )
        self.assertRedirects(response, reverse("agent:chat", args=[self.goal.id]))

    def test_problem_review_findings_and_shared_human_comments(self):
        self.tool("save_problem", {**self.package, "organization_id": None})
        problem = Problem.objects.get(code="agenttest")
        first = ProblemReviewRun.objects.create(
            problem=problem, input_hash="old", status="D"
        )
        latest = ProblemReviewRun.objects.create(
            problem=problem,
            input_hash="new",
            status="E",
            summary_report="Review failed",
        )
        first.superseded_by = latest
        first.save(update_fields=["superseded_by"])
        ProblemReviewCheckResult.objects.create(
            run=latest,
            check_id="validator",
            status="F",
            reason="Rejects valid input",
            details_json={"case": 2},
        )
        ct = ContentType.objects.get_for_model(ProblemReviewRun)
        human = Comment.objects.create(
            author=self.profile, content_type=ct, object_id=first.id, body="Fix case 2"
        )
        reply = Comment.objects.create(
            author=self.profile,
            content_type=ct,
            object_id=first.id,
            body="More detail",
            parent=human,
        )
        hidden = Comment.objects.create(
            author=self.profile,
            content_type=ct,
            object_id=first.id,
            body="Hidden feedback",
            hidden=True,
        )
        comment_id = "review-read-live"
        found = self.tool(
            "read_problem_review", {"code": problem.code, "limit": 1}, comment_id
        )
        self.assertEqual(found["review"]["id"], latest.id)
        self.assertEqual(found["checks"][0]["status"], "F")
        self.assertEqual(found["comments"][0]["body"]["text"], "Fix case 2")
        self.assertEqual(found["next_comment_offset"], 1)
        second = self.tool(
            "read_problem_review",
            {"code": problem.code, "part": "comments", "offset": 1},
        )
        self.assertEqual([item["id"] for item in second["comments"]], [reply.id])
        self.assertEqual(
            self.tool(
                "read_problem_review", {"code": problem.code, "review_id": first.id}
            )["review"]["id"],
            first.id,
        )
        details = self.tool(
            "read_problem_review",
            {"code": problem.code, "part": "check", "check_id": "validator"},
        )
        self.assertEqual(json.loads(details["details"]["text"]), {"case": 2})
        with self.assertRaises(Comment.DoesNotExist):
            self.tool(
                "read_problem_review",
                {"code": problem.code, "part": "comment", "comment_id": hidden.id},
            )
        human.hidden = True
        human.save(update_fields=["hidden"])
        refreshed = self.tool(
            "read_problem_review", {"code": problem.code, "limit": 1}, comment_id
        )
        self.assertEqual(refreshed["comments"][0]["id"], reply.id)
        reply.body = "Đ" * 4000
        reply.save(update_fields=["body"])
        recovered, offset = "", 0
        while True:
            page = self.tool(
                "read_problem_review",
                {
                    "code": problem.code,
                    "part": "comment",
                    "comment_id": reply.id,
                    "offset": offset,
                },
            )
            body = page["comment"]["body"]
            self.assertLessEqual(len(json.dumps(body["text"])), 8000)
            recovered += body["text"]
            if body["next_offset"] is None:
                break
            offset = body["next_offset"]
        self.assertEqual(recovered, reply.body)

    def test_problem_reviews_do_not_follow_public_statement_visibility(self):
        other, _ = self.save_problem_in_other_thread("oldreview")
        review = ProblemReviewRun.objects.create(
            problem_id=other.object_id, input_hash="old"
        )
        self.assertEqual(
            self.tool("read_problem_review", {"code": other.key})["review"]["id"],
            review.id,
        )
        problem = Problem.objects.get(id=other.object_id)
        problem.authors.remove(self.profile)
        with self.assertRaises(Problem.DoesNotExist):
            self.tool("read_problem_review", {"code": other.key})
        problem.authors.add(self.profile)
        self.run.purpose = "public_authoring"
        self.run.save(update_fields=["purpose"])
        with self.assertRaises(Problem.DoesNotExist):
            self.tool("read_problem_review", {"code": other.key})
        public = Problem.objects.create(
            code="publicreview",
            name="Public",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=True,
        )
        external_review = ProblemReviewRun.objects.create(
            problem=public, input_hash="external"
        )
        self.run.purpose = "authoring"
        self.run.save(update_fields=["purpose"])
        with self.assertRaises(Problem.DoesNotExist):
            self.tool("read_problem_review", {"code": public.code})
        self.tool("save_problem", {**self.package, "organization_id": None})
        with self.assertRaises(ProblemReviewRun.DoesNotExist):
            self.tool(
                "read_problem_review",
                {"code": "agenttest", "review_id": external_review.id},
            )

    def test_random_candidate_ids_respect_public_scope(self):
        empty = self.tool("get_context", {})["public_problem_ids"]
        self.assertEqual(empty, {"min_id": None, "max_id": None, "count": 0})
        public = Problem.objects.create(
            code="randompublic",
            name="Public random seed",
            description="Public",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=True,
        )
        private = Problem.objects.create(
            code="randomprivate",
            name="Private random seed",
            description="Secret",
            time_limit=1,
            memory_limit=65536,
            points=1,
            is_public=False,
        )
        private.authors.add(self.profile)
        self.run.purpose = "public_authoring"
        self.run.save(update_fields=["purpose"])
        self.assertEqual(
            self.tool("get_context", {})["public_problem_ids"],
            {
                "min_id": public.id,
                "max_id": public.id,
                "count": 1,
            },
        )
        found = self.tool(
            "search_problems", {"ids": [public.id, private.id, private.id + 999]}
        )
        self.assertEqual([row["id"] for row in found["results"]], [public.id])
        for ids in ([], [public.id] * 51, [True], [-1], "123", ["bad"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.tool("search_problems", {"ids": ids})
        response = self.client.post(
            reverse("agent:problem_search"),
            json.dumps({"ids": [public.id]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["id"], public.id)

    def test_regular_problem_search_filters_pagination_and_scope(self):
        group = ProblemGroup.objects.create(name="graphset", full_name="Graph set")
        category = ProblemType.objects.create(name="graph", full_name="Graphs")
        public = Problem.objects.create(
            code="findpublic",
            name="Shortest path graphs",
            description="source",
            group=group,
            points=25,
            time_limit=1,
            memory_limit=65536,
            is_public=True,
        )
        public.types.add(category)
        hidden = Problem.objects.create(
            code="findhidden",
            name="Hidden graph",
            description="secret",
            time_limit=1,
            memory_limit=65536,
            is_public=False,
            points=1,
        )
        restricted = Problem.objects.create(
            code="findrestricted",
            name="Restricted graph",
            description="secret",
            time_limit=1,
            memory_limit=65536,
            is_public=True,
            is_organization_private=True,
            points=1,
        )
        self.tool("save_problem", self.package)
        result = self.tool(
            "search_problems",
            {
                "query": "find",
                "group": "graphset",
                "type": "graph",
                "min_points": 20,
                "max_points": 30,
            },
        )
        self.assertEqual([row["code"] for row in result["results"]], [public.code])
        self.assertEqual(result["results"][0]["types"], ["Graphs"])
        result = self.client.get(
            reverse("agent:problem_search"), {"q": "find", "limit": 1}
        ).json()
        self.assertEqual([row["code"] for row in result["results"]], [public.code])
        self.assertNotIn(hidden.code, str(result))
        self.assertNotIn(restricted.code, str(result))
        self.assertEqual(
            self.tool("search_problems", {"code": "agenttest"})["results"][0]["code"],
            "agenttest",
        )
        self.assertEqual(
            self.client.get(
                reverse("agent:problem_search"), {"code": "agenttest"}
            ).json()["results"][0]["code"],
            "agenttest",
        )
        result = self.client.post(
            reverse("agent:problem_search"),
            json.dumps({"code": "agenttest", "goal_id": self.goal.id}),
            content_type="application/json",
        )
        self.assertEqual(result.json()["results"][0]["code"], "agenttest")
        self.assertEqual(
            self.client.get(
                reverse("agent:problem_search"), {"goal_id": 999999999}
            ).status_code,
            404,
        )
        for params in (
            {"limit": 51},
            {"offset": -1},
            {"min_points": "nan"},
            {"min_points": 30, "max_points": 20},
        ):
            self.assertEqual(
                self.client.get(reverse("agent:problem_search"), params).status_code,
                400,
            )
        self.assertEqual(
            self.client.post(
                reverse("agent:problem_search"), "[]", content_type="application/json"
            ).status_code,
            400,
        )
        self.client.logout()
        self.assertEqual(
            self.client.get(reverse("agent:problem_search")).status_code, 401
        )

    @override_settings(USE_ML=True)
    def test_semantic_search_rechecks_visibility_and_limits_source_scope(self):
        public = Problem.objects.create(
            code="semanticpublic",
            name="Graph task",
            description="source",
            points=20,
            time_limit=1,
            memory_limit=65536,
            is_public=True,
        )
        hidden = Problem.objects.create(
            code="semantichidden",
            name="Hidden graph",
            description="secret",
            time_limit=1,
            memory_limit=65536,
            is_public=False,
            points=1,
        )
        candidates = [
            {"code": hidden.code, "score": 0.99},
            {"code": public.code, "score": 0.9},
        ]
        with patch(
            "agent.search.semantic_problem_search", return_value=candidates
        ) as search:
            result = self.tool(
                "semantic_search", {"query": "shortest paths", "limit": 5}
            )
            self.assertTrue(result["available"])
            self.assertEqual([row["code"] for row in result["results"]], [public.code])
            self.assertEqual(result["results"][0]["score"], 0.9)
            search.assert_called_once_with("shortest paths", limit=5)
            response = self.client.get(
                reverse("agent:semantic_search"), {"q": "shortest paths", "limit": 5}
            )
            self.assertEqual(response.status_code, 200)
        with patch("agent.search.similar_problems", return_value=candidates) as search:
            response = self.client.get(
                reverse("agent:semantic_search"), {"similar_to": hidden.code}
            )
            self.assertEqual(response.status_code, 400)
            search.assert_not_called()
            self.tool("save_problem", self.package)
            result = self.tool("semantic_search", {"similar_to": "agenttest"})
            self.assertTrue(result["available"])
            self.assertEqual(search.call_args.args[0].code, "agenttest")
        with override_settings(USE_ML=False):
            response = self.client.get(
                reverse("agent:semantic_search"), {"query": "graphs"}
            )
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()["available"])
            self.assertFalse(
                self.tool("semantic_search", {"query": "graphs"})["available"]
            )
        self.assertEqual(
            self.client.get(
                reverse("agent:semantic_search"),
                {"query": "graphs", "similar_to": public.code},
            ).status_code,
            400,
        )

    def test_problem_search_pagination_and_batch_query_count(self):
        for number in range(5):
            Problem.objects.create(
                code="findbatch" + str(number),
                name="Search batch",
                description="source",
                time_limit=1,
                memory_limit=65536,
                is_public=True,
                points=1,
            )
        first = search_problems({"query": "findbatch", "limit": 2})
        self.assertTrue(first["has_more"])
        second = search_problems({"query": "findbatch", "limit": 2, "offset": 2})
        self.assertNotEqual(first["results"][0]["code"], second["results"][0]["code"])
        # Cached metadata and tags need no per-result DB lookups.
        search_problems({"query": "findbatch", "limit": 5})
        with self.assertNumQueries(1):
            self.assertEqual(
                len(search_problems({"query": "findbatch", "limit": 5})["results"]), 5
            )

    @override_settings(AGENT_WEBSOCKET_ENABLED=True, EVENT_DAEMON_USE=True)
    def test_stream_snapshot_throttling_recovery_and_final_replacement(self):
        stream = AssistantStream(self.run)
        stream.start()
        with patch("agent.realtime.event_poster.post") as post:
            with patch("agent.realtime.time.monotonic", return_value=10):
                stream.update(
                    {
                        "assistantMessageEvent": {
                            "type": "text_delta",
                            "delta": "# Hello",
                        },
                        "message": {
                            "content": [
                                {"type": "text", "text": "# Hello"},
                                {"type": "thinking", "thinking": "Secret reasoning"},
                            ]
                        },
                    }
                )
            with patch("agent.realtime.time.monotonic", return_value=10.1):
                stream.update(
                    {"assistantMessageEvent": {"type": "text_delta", "delta": " world"}}
                )
            self.assertEqual(post.call_count, 1)
            with patch("agent.realtime.time.monotonic", return_value=10.5):
                stream.flush()
            self.assertEqual(post.call_count, 2)
            payload = post.call_args.args[1]
            self.assertEqual(payload["type"], "agent_stream")
            self.assertIn("<h1", payload["stream"]["content_html"])
            self.assertNotIn("Secret reasoning", str(payload))
            state = self.client.get(reverse("agent:events", args=[self.run.id])).json()
            self.assertEqual(state["stream"]["content"], "# Hello world")
            self.assertEqual(state["stream"]["revision"], 2)
            event = AgentEvent.objects.create(
                run=self.run,
                kind="assistant",
                content=stream.content,
                message_key=stream.message_key,
            )
            stream.finish()
            recovered = self.client.get(
                reverse("agent:events", args=[self.run.id])
            ).json()
            self.assertIsNone(recovered["stream"])
            self.assertEqual(recovered["events"][-1]["message_key"], event.message_key)

    def test_partial_and_final_markdown_are_sanitized(self):
        source = "# Heading\n\n```cpp\nint answer = 42;\n```\n\n<img src=x onerror=alert(1)><script>alert(1)</script>"
        rendered = render_markdown(source)
        self.assertIn("<h1", rendered)
        self.assertIn("<code", rendered)
        self.assertNotIn("onerror", rendered)
        self.assertNotIn("<script>", rendered)
        event = serialize_event(
            {"id": 1, "kind": "assistant", "content": source, "message_key": "example"}
        )
        self.assertEqual(event["content_html"], rendered)
        with patch("agent.realtime.markdown", return_value="x" * 200000):
            bounded = render_markdown("<script>payload</script>")
        self.assertIn("&lt;script&gt;", bounded)
        self.assertNotIn("<script>", bounded)

    def test_interrupted_reply_is_recovered_without_fake_final_message(self):
        stream = AssistantStream(self.run)
        stream.start()
        stream.update(
            {
                "assistantMessageEvent": {
                    "type": "text_delta",
                    "delta": "A partial reply",
                }
            }
        )
        self.run.status = "cancelled"
        self.run.save(update_fields=["status"])
        stream.content = "This arrived after cancellation"
        stream.flush(force=True)
        response = self.client.get(reverse("agent:chat", args=[self.goal.id]))
        self.assertContains(response, "A partial reply")
        self.assertContains(response, _("Interrupted reply"))
        self.assertNotContains(response, "This arrived after cancellation")
        self.assertFalse(self.run.events.filter(kind="assistant").exists())

    @override_settings(AGENT_WEBSOCKET_ENABLED=True, EVENT_DAEMON_USE=True)
    def test_realtime_events_publish_only_after_commit_and_outages_are_safe(self):
        with patch("agent.realtime.event_poster.post") as post:
            with self.captureOnCommitCallbacks(execute=True):
                AgentEvent.objects.create(
                    run=self.run, kind="assistant", content="**Safe reply**"
                )
                post.assert_not_called()
            post.assert_called_once()
            self.assertEqual(post.call_args.args[1]["type"], "agent_event")
            self.assertIn(
                "<strong>Safe reply</strong>",
                post.call_args.args[1]["event"]["content_html"],
            )
        with patch(
            "agent.realtime.event_poster.post", side_effect=RuntimeError("disconnected")
        ):
            stream = AssistantStream(self.run)
            stream.update(
                {
                    "assistantMessageEvent": {
                        "type": "text_delta",
                        "delta": "Still durable",
                    }
                }
            )
        self.run.refresh_from_db()
        self.assertEqual(self.run.stream["content"], "Still durable")

    @override_settings(AGENT_WEBSOCKET_ENABLED=True, EVENT_DAEMON_USE=True)
    def test_thread_grant_scope_expiry_and_permission_checks(self):
        response = self.client.get(reverse("agent:grant", args=[self.goal.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        encoded = response.json()["grant"].split(".")[0]
        claims = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        )
        self.assertEqual(claims["user_id"], self.user.id)
        self.assertEqual(claims["channels"], [response.json()["channel"]])
        self.assertLessEqual(claims["exp"] - int(time.time()), 60)
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        self.assertEqual(
            self.client.get(reverse("agent:grant", args=[self.goal.id])).status_code,
            403,
        )
        self.client.logout()
        self.assertEqual(
            self.client.get(reverse("agent:grant", args=[self.goal.id])).status_code,
            401,
        )

    def test_new_thread_ajax_returns_chat_workspace_without_reload(self):
        with patch("agent.tasks.publish_run"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("agent:new_thread"),
                    {
                        "message": "A smooth new chat",
                        "model": "Gemini-3-Flash",
                        "review_model": "Claude-Sonnet-4.6",
                    },
                    HTTP_ACCEPT="application/json",
                )
        self.assertEqual(response.status_code, 201)
        self.assertIn('id="agent-chat-page"', response.json()["html"])
        self.assertIn("A smooth new chat", response.json()["html"])
        self.assertIn("/agent/chat/", response.json()["url"])

    def test_gateway_preserves_context_overflow_for_pi_recovery(self):
        handler = GatewayHandler.__new__(GatewayHandler)
        handler.send_json = MagicMock()
        with patch("agent.gateway.LLMService") as service:
            response = (
                service.return_value.open_chat_completion.return_value.__enter__.return_value
            )
            response.status_code = 400
            response.json.return_value = {
                "error": {"message": "maximum context length exceeded"}
            }
            handler.completion(
                self.run,
                {
                    "model": self.run.model,
                    "messages": [{"role": "user", "content": "Hi"}],
                },
            )
        status, body = handler.send_json.call_args.args
        self.assertEqual(status, 400)
        self.assertIn("maximum context length exceeded", body["error"])

    def test_gateway_uses_saved_settings_and_discards_agent_overrides(self):
        self.run.model = "gpt-5.4"
        self.run.model_settings = {
            "reasoning": "low",
            "temperature": 0.3,
            "max_tokens": 4096,
        }
        self.run.save(update_fields=["model", "model_settings"])
        handler = GatewayHandler.__new__(GatewayHandler)
        handler.wfile = MagicMock()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        with patch("agent.gateway.LLMService") as service:
            response = (
                service.return_value.open_chat_completion.return_value.__enter__.return_value
            )
            response.status_code = 200
            response.iter_lines.return_value = [
                b'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}',
                b"data: [DONE]",
            ]
            handler.completion(
                self.run,
                {
                    "model": "gpt-5.4",
                    "messages": [{"role": "user", "content": "Hello"}],
                    "temperature": 2,
                    "max_tokens": 50000,
                    "max_completion_tokens": 50000,
                    "extra_body": {"reasoning_effort": "high"},
                },
            )
            sent = service.return_value.open_chat_completion.call_args.args[0]
        self.assertEqual(sent["temperature"], 0.3)
        self.assertNotIn("max_tokens", sent)
        self.assertNotIn("max_completion_tokens", sent)
        self.assertEqual(sent["extra_body"], {"reasoning_effort": "low"})

    def test_web_research_permission_usage_and_idempotency(self):
        with (
            patch("agent.research.LLMService.open_response") as provider,
            patch("agent.research.LLMService._record_usage"),
        ):
            with self.assertRaisesMessage(
                ValueError,
                _("Enable web search in the conversation or goal settings first."),
            ):
                invoke_tool(
                    self.run.id, "web_search", {"query": "Official docs"}, "search-1"
                )
            provider.assert_not_called()
            self.run.model_settings = {"web_search": True}
            self.run.save(update_fields=["model_settings"])
            response = provider.return_value.__enter__.return_value
            response.status_code = 200
            response.json.return_value = {
                "usage": {"input_tokens": 25, "output_tokens": 10},
                "output": [
                    {"type": "web_search_call"},
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Verified source",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://creator.poe.com",
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
            result = invoke_tool(
                self.run.id, "web_search", {"query": "Official docs"}, "search-1"
            )
            self.assertTrue(result["result"]["searched"])
            self.assertEqual(
                result,
                invoke_tool(
                    self.run.id, "web_search", {"query": "Official docs"}, "search-1"
                ),
            )
            provider.assert_called_once()
            self.run.refresh_from_db()
            self.assertEqual(
                (
                    self.run.request_count,
                    self.run.tool_count,
                    self.run.input_tokens,
                    self.run.output_tokens,
                ),
                (1, 1, 25, 10),
            )
            with self.assertRaises(ValueError):
                invoke_tool(
                    self.run.id, "web_search", {"query": "Other query"}, "search-1"
                )
            self.run.cancel_requested = True
            self.run.save(update_fields=["cancel_requested"])
            with self.assertRaises(ValueError):
                invoke_tool(
                    self.run.id, "web_search", {"query": "Official docs"}, "search-2"
                )

    def test_failed_search_retry_does_not_bill_again_and_missing_usage_is_reported(
        self,
    ):
        self.run.model_settings = {"web_search": True}
        self.run.save(update_fields=["model_settings"])
        with (
            patch(
                "agent.research.LLMService.open_response",
                side_effect=RuntimeError("provider unavailable"),
            ) as provider,
            patch("agent.research.LLMService._record_usage"),
        ):
            result = invoke_tool(
                self.run.id, "web_search", {"query": "Official docs"}, "failed-search"
            )
            self.assertIn("error", result["result"])
            self.assertEqual(
                result,
                invoke_tool(
                    self.run.id,
                    "web_search",
                    {"query": "Official docs"},
                    "failed-search",
                ),
            )
            provider.assert_called_once()
        self.run.refresh_from_db()
        self.assertFalse(self.run.usage_complete)
        self.assertEqual(self.run.request_count, 1)


class ModelSettingsTests(TestCase):
    @override_settings(AGENT_ENABLED=True)
    def test_text_only_model_cannot_start_a_tool_run(self):
        user = User.objects.create_superuser(
            "text-only-model", "text-only@example.com", "pw"
        )
        goal = AgentGoal.objects.create(
            owner=user,
            title="Test",
            prompt="Research",
            model="Gemini-3.8-Flash",
            review_model="Claude-Opus-4.8",
        )
        for field in ("model", "review_model"):
            self.assertNotIn("Gemini-3.8-Flash", dict(GoalForm().fields[field].choices))
        with self.assertRaises(ValueError):
            make_run(goal.id)
        self.assertFalse(goal.runs.exists())

    def test_reasoning_parameters_limits_and_unsupported_combinations(self):
        for model in ("gpt-5.4", "Claude-Opus-4.8", "Gemini-3-Flash"):
            self.assertNotIn("max_tokens", completion_options(model, {}))
            self.assertNotIn(
                "max_tokens", completion_options(model, {"max_tokens": 8192})
            )
            self.assertNotIn(
                "max_tokens", validate_options(model, {"max_tokens": 4096})
            )
        self.assertNotIn("max_tokens", ThreadSettingsForm().fields)
        self.assertNotIn("max_tokens", GoalForm().fields)
        self.assertEqual(
            completion_options("gpt-5.4", {"reasoning": "high", "max_tokens": 8192})[
                "extra_body"
            ],
            {"reasoning_effort": "high"},
        )
        self.assertEqual(
            completion_options("Claude-Sonnet-4.6", {"reasoning": "medium"})[
                "extra_body"
            ],
            {"thinking_budget": 4096},
        )
        for model, options in (
            ("Gemini-3-Flash", {"reasoning": "high"}),
            ("gpt-5.4", {"temperature": float("nan")}),
            ("gpt-5.4", {"web_search": "true"}),
            ("Claude-Sonnet-4.6", {"reasoning": "low", "temperature": 0.5}),
        ):
            with (
                self.subTest(model=model, options=options),
                self.assertRaises(ValueError),
            ):
                validate_options(model, options)

    @override_settings(AGENT_ENABLED=True, AGENT_WEBSOCKET_ENABLED=False)
    def test_settings_saved_restored_and_snapshotted(self):
        user = User.objects.create_superuser(
            "model-settings", "settings@example.com", "pw"
        )
        goal = AgentGoal.objects.create(owner=user, title="Test", prompt="Research")
        form = ThreadSettingsForm(
            {
                "title": "Test",
                "model": "gpt-5.4",
                "review_model": "Claude-Sonnet-4.6",
                "reasoning": "high",
                "review_reasoning": "medium",
                "web_search": "on",
                "max_tokens": 8192,
            },
            instance=goal,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertNotIn("max_tokens", form.instance.model_settings)
        self.assertNotIn("max_tokens", form.instance.review_settings)
        run = make_run(goal.id)
        goal.model_settings["reasoning"] = "low"
        goal.save()
        run.refresh_from_db()
        self.assertEqual(run.model_settings["reasoning"], "high")
        self.assertTrue(run.model_settings["web_search"])
        self.assertEqual(run.review_settings["reasoning"], "medium")
        restored = ThreadSettingsForm(instance=goal)
        self.assertEqual(restored.initial["reasoning"], "low")
        invalid = ThreadSettingsForm(
            {
                "title": "Test",
                "model": "Gemini-3-Flash",
                "review_model": "Claude-Sonnet-4.6",
                "reasoning": "high",
            },
            instance=goal,
        )
        self.assertFalse(invalid.is_valid())
