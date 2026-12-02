"""Read trusted instructions from canonical or staged agent skill Markdown."""

from pathlib import Path

from django.conf import settings


def read_skill_instructions(relative_path, root=None):
    root = (
        Path(root) if root is not None else Path(settings.BASE_DIR) / "agent" / "skills"
    )
    content = (root / relative_path).read_text(encoding="utf-8")
    if content.startswith("---\n"):
        _, separator, content = content.partition("\n---\n")
        if not separator:
            raise ValueError("Invalid skill frontmatter")
    return content.strip()


def run_instructions(run, root):
    if run.purpose == "package_import":
        return "\n\n".join(
            read_skill_instructions(path, root)
            for path in (
                "package-import/SKILL.md",
                "package-import/references/field-import.md",
                "problem-authoring/references/statement-format.md",
                "problem-authoring/references/generator.en.md",
                "problem-authoring/references/checker.en.md",
                "problem-authoring/references/scoring.en.md",
            )
        )
    paths = ["agent-workflow/SKILL.md"]
    if run.purpose != "composer" and run.goal.target_kind == "problem":
        paths.extend(
            (
                "problem-authoring/SKILL.md",
                "problem-authoring/references/statement-format.md",
                "problem-authoring/references/testcase-planning.md",
                "problem-authoring/references/generator.en.md",
            )
        )
    return "\n\n".join(read_skill_instructions(path, root) for path in paths)
