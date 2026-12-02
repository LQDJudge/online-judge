import tempfile
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase

from agent.prompts import read_skill_instructions, run_instructions


class SkillPromptTests(SimpleTestCase):
    def test_problem_runs_receive_canonical_format_upfront(self):
        with tempfile.TemporaryDirectory() as root:
            documents = {
                "agent-workflow/SKILL.md": "Core workflow",
                "problem-authoring/SKILL.md": "Authoring workflow",
                "problem-authoring/references/statement-format.md": "Canonical sample panels",
                "problem-authoring/references/testcase-planning.md": "Generator execution and verified judge cases",
                "problem-authoring/references/generator.en.md": "Native C++ stdout/stderr protocol and case arguments",
            }
            for name, content in documents.items():
                path = Path(root) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            run = SimpleNamespace(
                purpose="authoring", goal=SimpleNamespace(target_kind="problem")
            )
            self.assertEqual(
                run_instructions(run, root), "\n\n".join(documents.values())
            )
            run.purpose = "composer"
            self.assertEqual(run_instructions(run, root), "Core workflow")
            run.purpose = "authoring"
            run.goal.target_kind = "post"
            self.assertEqual(run_instructions(run, root), "Core workflow")

    def test_staged_workflow_is_loaded_without_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "agent-workflow" / "SKILL.md"
            path.parent.mkdir()
            path.write_text(
                "---\nname: agent-workflow\ndescription: Test\n---\n\n# Workflow\n\nUse the saved draft.\n"
            )
            self.assertEqual(
                read_skill_instructions("agent-workflow/SKILL.md", root),
                "# Workflow\n\nUse the saved draft.",
            )
            path.write_text("# Updated workflow\n\nReport failed checks.\n")
            self.assertIn(
                "Report failed checks.",
                read_skill_instructions("agent-workflow/SKILL.md", root),
            )

    def test_missing_or_malformed_instructions_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(FileNotFoundError):
                read_skill_instructions("missing.md", root)
            (Path(root) / "bad.md").write_text(
                "---\nname: broken\nNo closing delimiter"
            )
            with self.assertRaises(ValueError):
                read_skill_instructions("bad.md", root)
