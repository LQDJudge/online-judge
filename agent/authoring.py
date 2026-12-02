"""Shared authoring guidance and revision-bound, host-run problem analysis."""

import json
import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext as _

from bs4 import BeautifulSoup
from celery import current_app

from agent.model_settings import completion_options
from agent.models import AgentDraft, AgentExecution, AgentGoal, AgentRun
from agent.prompts import read_skill_instructions
from ai_features.markdown_improver import MarkdownImprover
from judge.chatbot.tools import execute_tool
from judge.markdown import markdown
from judge.models import Problem
from llm_service.config import get_config
from llm_service.llm_api import LLMService
from llm_service.prompt_guidelines import get_markdown_rules_for_prompt

logger = logging.getLogger(__name__)


def authoring_guide(run, args):
    topic = args.get("topic", "statement")
    if topic == "statement":
        return {
            "instructions": MarkdownImprover.get_system_prompt(),
            "authoring_note": read_skill_instructions(
                "problem-authoring/references/statement-note.md"
            ),
        }
    tools = {
        "generator_template": "get_generator_template",
        "checker_template": "get_checker_template",
        "editorial_template": "get_solution_template",
    }
    if topic not in tools:
        raise ValueError(_("Unknown authoring guide."))
    return {
        "instructions": execute_tool(tools[topic], None),
        "runtime_note": read_skill_instructions(
            "problem-authoring/references/sandbox-note.md"
        ),
    }


def test_data_docs(run, args):
    language = args.get("language", "en")
    section = args.get("section", "all")
    if language not in ("en", "vi") or section not in (
        "all",
        "generator",
        "checker",
        "validator",
        "scoring",
    ):
        raise ValueError(_("Choose a supported documentation section and language."))
    offset, limit = args.get("offset", 0), args.get("limit", 12000)
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
        or isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= 12000
    ):
        raise ValueError(_("Invalid documentation pagination."))
    path = (
        Path(settings.BASE_DIR)
        / "templates"
        / "docs"
        / ("test-data-instructions.%s.md" % language)
    )
    content = path.read_text(encoding="utf-8")
    anchors = {
        "generator": "test-generator",
        "checker": "checker",
        "validator": "testcase-validator",
        "scoring": "batches-and-scoring",
    }
    if section != "all":
        heading = re.search(
            r"^#{2,3} .+\{#" + anchors[section] + r"\}.*$", content, re.M
        )
        if not heading:
            raise ValueError(_("Documentation section is unavailable."))
        following = re.search(
            r"^## " if section != "scoring" else r"^#{2,3} ",
            content[heading.end() :],
            re.M,
        )
        end = heading.end() + following.start() if following else len(content)
        content = content[heading.start() : end]
    return {
        "source": str(path.relative_to(settings.BASE_DIR)),
        "language": language,
        "section": section,
        "content": content[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(content) else None,
        "total_characters": len(content),
    }


def statement_format(package):
    html = BeautifulSoup(str(markdown(package["statement"])), "html.parser")
    headings = {
        node.get_text(strip=True).casefold(): node for node in html.find_all("h4")
    }
    issues = []
    for heading in html.find_all(("h1", "h2", "h3", "h5", "h6")):
        issues.append(
            _("Use a level-four heading for %(section)s.")
            % {"section": heading.get_text(strip=True)}
        )
    for alternatives, label in (
        ({"input", "dữ liệu vào", "đầu vào"}, "Input"),
        ({"output", "dữ liệu ra", "đầu ra"}, "Output"),
        ({"example", "examples", "ví dụ", "sample", "samples"}, "Example"),
    ):
        if not alternatives.intersection(headings):
            issues.append(
                _("Use a level-four heading for %(section)s.") % {"section": label}
            )
    samples = []
    for block in html.select(".admonition.question"):
        pair = {}
        for panel in block.find_all("details", recursive=False):
            summary = panel.find("summary")
            label = summary.get_text(strip=True).casefold() if summary else ""
            if label not in ("input", "output"):
                if panel.has_attr("open"):
                    issues.append(
                        _("Sample explanations must be collapsed by default.")
                    )
                continue
            code = panel.select_one("pre.no-border code")
            if code is not None:
                pair[label] = code.get_text()
        if set(pair) != {"input", "output"}:
            issues.append(
                _(
                    "Each sample needs nested Input and Output panels with sample code fences."
                )
            )
        else:
            samples.append(pair)
    if not samples:
        issues.append(_("Add samples using the LQDOJ question admonition format."))
    case_pairs = {
        (case["input"].strip(), case["output"].strip()) for case in package["cases"]
    }
    for index, sample in enumerate(samples, 1):
        if (sample["input"].strip(), sample["output"].strip()) not in case_pairs:
            issues.append(
                _(
                    "Include sample %(number)s with its exact input and output in the saved judge cases."
                )
                % {"number": index}
            )
    return {
        "passed": not issues,
        "reference_path": "/opt/agent/skills/problem-authoring/references/statement-format.md",
        "issues": [str(issue) for issue in issues],
        "samples": samples,
    }


def schedule_analysis(run, draft, kind):
    if kind != "statement_review":
        raise ValueError(_("Invalid tool request"))
    existing = (
        draft.executions.filter(revision=draft.revision, role=kind)
        .select_related("run")
        .order_by("-id")
        .first()
    )
    if existing and (
        (
            existing.evidence.get("status") in ("P", "R")
            and existing.run.status == "running"
            and not existing.run.cancel_requested
            and existing.run.expires_at > timezone.now()
        )
        or existing.evidence.get("passed") is True
    ):
        return {
            "execution_id": existing.id,
            "revision": existing.revision,
            **existing.evidence,
        }
    evidence = {"status": "P", "model": run.review_model, "site_hash": draft.site_hash}
    if kind == "statement_review":
        evidence["format"] = statement_format(draft.package)
        if not evidence["format"]["passed"]:
            evidence.update(
                status="D", passed=False, issues=evidence["format"]["issues"]
            )
    if evidence["status"] == "P":
        if run.request_count >= settings.AGENT_MAX_MODEL_REQUESTS:
            raise ValueError(_("Model budget exhausted"))
        run.request_count += 1
        run.save(update_fields=["request_count"])
    execution = AgentExecution.objects.create(
        draft=draft, run=run, revision=draft.revision, role=kind, evidence=evidence
    )
    if evidence["status"] == "P":
        transaction.on_commit(
            lambda: current_app.send_task(
                "agent.tasks.analyze_problem",
                args=[execution.id],
                queue=settings.CELERY_TASK_DEFAULT_QUEUE,
            )
        )
    return {"execution_id": execution.id, "revision": execution.revision, **evidence}


def analysis_current(execution, fingerprint):
    run, draft = execution.run, execution.draft
    if (
        run.status != "running"
        or run.cancel_requested
        or run.expires_at <= timezone.now()
        or not run.goal.owner.is_active
        or not run.goal.owner.is_superuser
        or draft.revision != execution.revision
    ):
        return False
    problem = Problem.objects.get(id=draft.object_id)
    return (
        not problem.is_public
        and problem.is_organization_private == bool(run.organization_id_snapshot)
        and draft.site_hash == execution.evidence.get("site_hash")
        and fingerprint(problem) == draft.site_hash
    )


def analysis_context(draft):
    package = draft.package
    return {
        "name": package["name"],
        "statement": package["statement"],
        "editorial": package["editorial"],
        "references": [
            item for item in package["solutions"] if item.get("expected", "AC") == "AC"
        ],
        "generator": package["generator"],
        "validator": package["validator"],
        "checker": package.get("checker", "standard"),
        "checker_source": package.get("checker_source", ""),
        "checker_args": package.get("checker_args", {}),
        "time_limit": package.get("time_limit", 1),
        "memory_limit": package.get("memory_limit", 256),
        "case_count": len(package["cases"]),
        "case_points": [case.get("points", 1) for case in package["cases"]],
        "sample_checks": statement_format(package),
        "attachments": package.get("attachments", []),
    }


def run_analysis(execution_id, fingerprint):
    try:
        return perform_analysis(execution_id, fingerprint)
    except Exception:
        logger.exception("Unable to complete agent analysis %s", execution_id)
        with transaction.atomic():
            execution = AgentExecution.objects.select_for_update().get(id=execution_id)
            execution.evidence.update(
                status="E",
                passed=False,
                error=str(
                    _("Problem analysis failed. Request a new analysis to retry.")
                ),
            )
            execution.save(update_fields=["evidence"])
        return execution.evidence


def perform_analysis(execution_id, fingerprint):
    goal_id = AgentExecution.objects.values_list("draft__goal_id", flat=True).get(
        id=execution_id
    )
    with transaction.atomic():
        AgentGoal.objects.select_for_update().get(id=goal_id)
        execution = (
            AgentExecution.objects.select_for_update()
            .select_related("run__goal__owner", "draft")
            .get(id=execution_id)
        )
        if execution.evidence.get("status") != "P":
            return execution.evidence
        if execution.role != "statement_review" or not analysis_current(
            execution, fingerprint
        ):
            execution.evidence.update(
                status="cancelled",
                passed=False,
                error=str(_("Analysis is stale or the run stopped.")),
            )
            execution.save(update_fields=["evidence"])
            return execution.evidence
        execution.evidence["status"] = "R"
        execution.save(update_fields=["evidence"])
        prompt = (
            read_skill_instructions("problem-review/references/criteria.md")
            + "\nFormatting criteria:\n"
            + get_markdown_rules_for_prompt()
            + "\nThe following is a formatting example only; its task and constraints do not apply to the reviewed problem:\n"
            + MarkdownImprover.get_format_template()
        )
        context = analysis_context(execution.draft)
        if len(json.dumps(context, ensure_ascii=False).encode()) > 200000:
            raise ValueError("Analysis context exceeds the complete-evidence limit")
    run = execution.run
    config = get_config()
    service = LLMService(
        config.api_key,
        bot_name=run.review_model,
        timeout=min(config.timeout, 180),
        feature="agent",
        user_id=run.goal.owner_id,
        metadata={
            "run_id": str(run.id),
            "execution_id": execution.id,
            "analysis": execution.role,
        },
    )
    messages = [
        {"role": "system", "content": prompt},
        {
            "role": "user",
            "content": "Analyze the following saved package. Return ONLY the required JSON object.\n"
            + json.dumps(context, ensure_ascii=False),
        },
    ]
    started, usage, answer = time.monotonic(), None, ""
    result = {}
    try:
        with service.open_chat_completion(
            {
                "model": run.review_model,
                "messages": messages,
                "stream": False,
                **completion_options(run.review_model, run.review_settings),
            }
        ) as response:
            if response.status_code != 200:
                raise ValueError("Poe HTTP %s" % response.status_code)
            payload = response.json()
            usage = payload.get("usage")
            answer = payload["choices"][0]["message"]["content"]
            cleaned = service._remove_thinking_content(answer)
            json_match = re.search(r"\{.*\}", cleaned, re.S)
            if not json_match:
                raise ValueError("Analysis did not return JSON")
            data = json.loads(json_match.group(0))
            if not isinstance(data, dict):
                raise ValueError("Analysis did not return a JSON object")
            if (
                not isinstance(data.get("passed"), bool)
                or not isinstance(data.get("issues"), list)
                or any(not isinstance(issue, str) for issue in data["issues"])
                or not isinstance(data.get("summary"), str)
            ):
                raise ValueError("Invalid statement review result")
            result = {
                "status": "D",
                "passed": data["passed"] and not data["issues"],
                "issues": data["issues"],
                "summary": data["summary"],
            }
    except Exception:
        logger.exception("Agent analysis failed for execution %s", execution.id)
        result = {
            "status": "E",
            "passed": False,
            "error": str(
                _("Problem analysis failed. Request a new analysis to retry.")
            ),
        }
    finally:
        if usage:
            AgentRun.objects.filter(id=run.id).update(
                input_tokens=F("input_tokens") + int(usage.get("prompt_tokens", 0)),
                output_tokens=F("output_tokens")
                + int(usage.get("completion_tokens", 0)),
            )
            service.metadata["usage"] = usage
        else:
            AgentRun.objects.filter(id=run.id).update(usage_complete=False)
        service._record_usage(
            [
                SimpleNamespace(content=item["content"], attachments=[])
                for item in messages
            ],
            None,
            started,
            response=answer,
            status="success" if result.get("status") == "D" else "error",
            error=result.get("error", ""),
        )
    with transaction.atomic():
        AgentGoal.objects.select_for_update().get(id=goal_id)
        current = (
            AgentExecution.objects.select_for_update()
            .select_related("run__goal__owner", "draft")
            .get(id=execution_id)
        )
        if not analysis_current(current, fingerprint):
            result = {
                "status": "cancelled",
                "passed": False,
                "error": str(_("Analysis is stale or the run stopped.")),
            }
        current.evidence.update(result)
        current.save(update_fields=["evidence"])
    return current.evidence
