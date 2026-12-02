"""Export curated Pi skills with references from the site's canonical sources."""

import hashlib
from pathlib import Path

from django.conf import settings

from agent.authoring import authoring_guide, test_data_docs
from agent.sandbox_paths import rewrite_paths

SKILL_NAMES = (
    "agent-workflow",
    "problem-authoring",
    "problem-review",
    "contest-authoring",
    "organization-post",
    "package-import",
)


def skill_files():
    root = Path(settings.BASE_DIR) / "agent" / "skills"
    files = {
        name + "/SKILL.md": (root / name / "SKILL.md").read_text(encoding="utf-8")
        for name in SKILL_NAMES
    }
    prefix = "problem-authoring/references/"
    for topic, name in (
        ("statement", "statement-format"),
        ("editorial_template", "editorial"),
        ("generator_template", "generator-template"),
    ):
        guide = authoring_guide(None, {"topic": topic})
        files[prefix + name + ".md"] = (
            guide["instructions"]
            + "\n\n"
            + guide.get("authoring_note", guide.get("runtime_note", ""))
        )
    for language in ("en", "vi"):
        for section in ("generator", "checker", "validator", "scoring"):
            parts, offset = [], 0
            while True:
                page = test_data_docs(
                    None, {"language": language, "section": section, "offset": offset}
                )
                parts.append(page["content"])
                if page["next_offset"] is None:
                    break
                offset = page["next_offset"]
            files[prefix + section + "." + language + ".md"] = "".join(parts)
    for reference in (
        "agent-workflow/references/chat-title.md",
        "package-import/references/field-import.md",
        "problem-review/references/criteria.md",
        "problem-authoring/references/statement-note.md",
        "problem-authoring/references/sandbox-note.md",
        "problem-authoring/references/testcase-planning.md",
        "problem-authoring/references/diagrams.md",
    ):
        files[reference] = (root / reference).read_text(encoding="utf-8")
    files["package-import/references/create-problem-notes.md"] = (
        root / "package-import" / "references" / "create-problem-notes.md"
    ).read_text(encoding="utf-8")
    files["package-import/scripts/unpack.py"] = (
        Path(settings.BASE_DIR) / "agent" / "archive.py"
    ).read_text(encoding="utf-8")
    return files


def write_skill_bundle(destination, goal_id=None):
    destination = Path(destination)
    files = skill_files()
    digest = hashlib.sha256()
    for name, content in sorted(files.items()):
        if goal_id is not None and name.endswith(".md"):
            content = rewrite_paths(content, goal_id)
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(0o444)
        digest.update(name.encode() + b"\0" + content.encode() + b"\0")
    version = digest.hexdigest()
    (destination / "VERSION").write_text(version + "\n")
    return version
