"""Prepare existing Import-page previews with the agent; writes remain human-led."""

import json
import mimetypes
import subprocess
import uuid
import zipfile
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils.translation import gettext as _

from agent.archive import inspect_archive
from agent.attachments import (
    prepare_file,
    save_attachments,
    discard_prepared,
    attachment_path,
)
from agent.docker.snapshot import restore
from agent.models import AgentGoal, AgentRun
from agent.import_cache import latest_import_run_id
from agent.sandbox import container_name
from agent.scheduling import make_run
from judge.package_import.parser import get_import_result
from judge.package_import.storage import create_result_directory


def create_import_run(user, problem, upload, hint=""):
    if not user.is_active or not user.is_superuser:
        raise ValueError(_("Only active administrators can run the agent"))
    if not settings.AGENT_ENABLED:
        raise ValueError(
            _("Agent is disabled; configure its dedicated Docker worker first")
        )
    prepared = prepare_file(upload.name, upload)
    try:
        with transaction.atomic():
            goal = AgentGoal.objects.create(
                owner=user,
                is_chat=True,
                title=_("Import %(code)s") % {"code": problem.code},
                prompt="Prepare an import preview for " + problem.code,
                model=settings.AGENT_DEFAULT_MODEL,
                review_model=settings.AGENT_DEFAULT_REVIEW_MODEL,
            )
            prompt = (
                "Prepare the uploaded package for the existing Import page. Target code: "
                + problem.code
                + ". Read get_context and the package-import field-import reference. "
                "Write all converted artifacts into the thread work/import-result directory, "
                "with summary.json. Do not modify the site problem; the human applies fields."
            )
            if hint:
                prompt += "\n\nAuthor notes:\n" + hint[:1000]
            run = make_run(goal.id, prompt, purpose="package_import")
            run.result = {
                "package_import_target": problem.code,
                "package_import_requirements": package_requirements(
                    attachment_path(prepared.id)
                ),
            }
            run.save(update_fields=["result"])
            save_attachments(goal, run, [prepared])
            transaction.on_commit(
                lambda: latest_import_run_id.dirty(user.id, problem.code)
            )
        return run
    except Exception:
        discard_prepared([prepared])
        raise


@transaction.atomic
def export_import_result(run):
    goal = AgentGoal.objects.select_for_update().get(id=run.goal_id)
    if goal.state == "deleted":
        raise ValueError(_("Run is no longer active"))
    code = run.result["package_import_target"]
    directory = create_result_directory(run.goal.owner_id, code, run.id)
    archive = directory.parent / (run.id.hex + ".tar")
    try:
        with archive.open("wb") as target:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "--user",
                    "%d:%d" % (100000 + run.goal_id, 100000 + run.goal_id),
                    container_name(),
                    "python3",
                    "/opt/agent/snapshot.py",
                    "export-import",
                    str(run.goal_id),
                ],
                stdout=target,
                stderr=subprocess.PIPE,
                check=True,
                timeout=120,
            )
        with archive.open("rb") as source:
            restore(directory, source, None)
        summary_path = directory / "summary.json"
        if not summary_path.is_file() or summary_path.stat().st_size > 100000:
            raise ValueError(_("The agent did not create a valid summary.json"))
        summary = json.loads(summary_path.read_text())
        if not isinstance(summary, dict):
            raise ValueError(_("The import summary must be a JSON object"))
        validate_import_outputs(directory, summary)
        if "function_grader" in run.result.get("package_import_requirements", []):
            summary["unsupported_features"] = ["function_grader"]
            summary["warnings"] = [
                str(
                    _(
                        "This package needs a function grader that the current import workflow cannot apply. Review the agent conversation before applying fields."
                    )
                )
            ]
            summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
        files = [
            {
                "name": path.name,
                "size": path.stat().st_size,
                "path": str(path),
                "content_type": mimetypes.guess_type(path.name)[0]
                or "application/octet-stream",
            }
            for path in sorted(directory.iterdir())
            if path.is_file()
        ]
        result = {
            "success": True,
            "problem_code": code,
            **get_import_result(str(directory), files),
            "goal_id": run.goal_id,
            "run_id": str(run.id),
            "thread_url": reverse("agent:chat", args=[run.goal_id]),
        }
        AgentRun.objects.filter(id=run.id).update(
            result={**run.result, "package_import": result}
        )
        return result
    finally:
        archive.unlink(missing_ok=True)


def validate_import_outputs(directory, summary):
    structure = summary.get("test_structure") or {}
    cases = list(structure.get("cases") or [])
    for group in structure.get("subtasks") or []:
        cases.extend(group.get("cases") or [])
    zip_path = directory / "testdata.zip"
    if cases and not zip_path.is_file():
        raise ValueError(_("The import lists test cases without testdata.zip"))
    if zip_path.is_file():
        with zipfile.ZipFile(zip_path) as archive:
            inspect_archive(archive)
            names = set(archive.namelist())
            for case in cases:
                for field in ("input", "output"):
                    name = case.get(field)
                    if name and name not in names:
                        raise ValueError(
                            _("Test file %(name)s is missing from testdata.zip")
                            % {"name": name}
                        )
    checker = summary.get("checker") or {}
    if (
        checker.get("source_file")
        and not (directory / Path(checker["source_file"]).name).is_file()
    ):
        raise ValueError(_("The checker source file is missing"))


def package_requirements(path):
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if Path(info.filename).name != "problem.json" or info.file_size > 100000:
                continue
            try:
                data = json.loads(archive.read(info))
                if not isinstance(data, dict):
                    continue
                params = data.get("task_type_params") or {}
                if isinstance(params, str):
                    params = json.loads(params)
                if (
                    isinstance(params, dict)
                    and params.get("task_type_parameters_Batch_compilation") == "grader"
                ):
                    return ["function_grader"]
            except (ValueError, UnicodeDecodeError):
                continue
    return []
