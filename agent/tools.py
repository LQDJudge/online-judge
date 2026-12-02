"""Site capabilities available to Pi. Every write is restricted to goal-owned drafts."""

import hashlib
import io
import json
import logging
import math
import re
import uuid
from datetime import timedelta
from zipfile import ZIP_DEFLATED, ZipFile

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.dateparse import parse_datetime
from django.utils.text import slugify

from agent.authoring import (
    authoring_guide,
    schedule_analysis,
    statement_format,
    test_data_docs,
)
from agent.models import (
    AgentDraft,
    AgentEvent,
    AgentExecution,
    AgentGoal,
    AgentRun,
    AgentToolCall,
)
from agent.images import upload_image
from agent.judging_budget import judging_budget
from agent.problem_attachments import (
    cleanup as cleanup_attachment,
    public_records as public_attachment_records,
    records as problem_attachment_records,
    upload as upload_attachment,
    update as update_attachment,
)
from agent.research import web_search
from agent.problem_reviews import read_problem_review
from agent.attachments import attachment_data, download_file
from agent.sandbox_paths import skills as sandbox_skills, workspace as sandbox_workspace
from agent.search import public_problem_id_range, search_problems, semantic_search
from judge.judgeapi import bridge_status, notify_problem_update, validate_testcases
from judge.ml.semantic_search import SemanticSearchUnavailable
from judge.models import (
    BlogPost,
    Contest,
    ContestProblem,
    Language,
    Organization,
    Problem,
    ProblemData,
    ProblemAttachment,
    ProblemSolutionCode,
    ProblemTestCase,
    ProblemType,
    ProblemValidation,
    Solution,
    Submission,
    SubmissionSource,
    problem_data_storage,
)
from judge.review.triggers import trigger_problem_review_for
from judge.utils.problem_data import ProblemDataCompiler

logger = logging.getLogger(__name__)
KEY = re.compile(r"^[a-z][a-z0-9]{2,19}$")
TERMINAL = ("D", "CE", "IE", "AB")


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def text(value, maximum=100000, required=True):
    if (
        not isinstance(value, str)
        or len(value.encode()) > maximum
        or (required and not value.strip())
    ):
        raise ValueError(_("Invalid or oversized text"))
    return value


def integer(value, minimum, maximum):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(_("Invalid integer"))
    return value


def owned_draft(run, kind, key):
    draft = AgentDraft.objects.select_for_update().get(
        goal_id=run.goal_id, kind=kind, key=key
    )
    check_draft_membership(run, draft)
    return draft


def check_draft_membership(run, draft):
    model = {"problem": Problem, "contest": Contest, "post": BlogPost}[draft.kind]
    if (
        Organization.objects.filter(
            id__in=model.objects.filter(id=draft.object_id).values("organizations")
        )
        .exclude(member=run.goal.owner.profile)
        .exists()
    ):
        raise ValueError(_("Choose an organization you belong to"))


def site_revision(
    problem,
    data=None,
    case_records=None,
    solution_records=None,
    attachment_records=None,
):
    if data is None:
        data = ProblemData.objects.get(problem_id=problem.id)
    files = {}
    for field in (
        data.zipfile,
        data.testcase_validator,
        data.custom_checker_cpp,
        data.generator,
    ):
        if field:
            with field.open("rb") as source:
                checksum = hashlib.sha256()
                for chunk in iter(lambda: source.read(65536), b""):
                    checksum.update(chunk)
                files[field.name] = checksum.hexdigest()
    with problem_data_storage.open(f"{problem.code}/init.yml", "rb") as source:
        files["init.yml"] = hashlib.sha256(source.read()).hexdigest()
    revision = {
        "statement": problem.description,
        "time": float(problem.time_limit),
        "memory": int(problem.memory_limit),
        "points": float(problem.points),
        "partial": problem.partial,
        "files": files,
        "checker": data.checker,
        "checker_args": data.checker_args,
        "cases": (
            case_records
            if case_records is not None
            else list(
                ProblemTestCase.objects.filter(dataset_id=problem.id)
                .order_by("order")
                .values(
                    "order",
                    "input_file",
                    "output_file",
                    "points",
                    "is_pretest",
                    "generator_args",
                )
            )
        ),
        "solutions": (
            solution_records
            if solution_records is not None
            else list(
                ProblemSolutionCode.objects.filter(problem_id=problem.id)
                .order_by("order")
                .values("name", "source_code", "language_id", "expected_result")
            )
        ),
    }
    if data.generator:
        revision["generator_script"] = data.generator_script
    else:
        # Preserve existing static-package fingerprints.
        revision["cases"] = [
            {key: value for key, value in case.items() if key != "generator_args"}
            for case in revision["cases"]
        ]
    attachments = problem_attachment_records(problem, attachment_records)
    if attachments:
        revision["attachments"] = attachments
    return digest(revision)


def unchanged_problem(draft):
    problem = private_problem(draft)
    if not draft.site_hash or site_revision(problem) != draft.site_hash:
        raise ValueError(
            _(
                "The site package changed outside the agent; upload a fresh revision and rerun verification"
            )
        )
    return problem


def private_problem(draft):
    problem = Problem.get_cached_instances(draft.object_id)[0]
    if problem.is_public:
        raise ValueError(_("Published problems cannot be changed by the agent"))
    return problem


def ensure_capacity(run):
    if AgentDraft.objects.filter(run=run).count() >= settings.AGENT_MAX_DRAFTS_PER_RUN:
        raise ValueError(_("Draft limit reached"))


def context(run, args):
    organizations = list_organizations(run, {})["organizations"]
    return {
        "goal": run.goal.prompt,
        "purpose": run.purpose,
        "package_import": (
            {
                "target_code": run.result.get("package_import_target"),
                "output_directory": sandbox_workspace(run.goal_id) + "/import-result",
                "unsupported_features": run.result.get(
                    "package_import_requirements", []
                ),
            }
            if run.purpose == "package_import"
            else None
        ),
        "organization_id": (
            run.organization_id_snapshot
            if run.organization_id_snapshot
            in {organization["id"] for organization in organizations}
            else None
        ),
        "organizations": organizations,
        "model": run.model,
        "review_model": run.review_model,
        "model_settings": run.model_settings,
        "review_settings": run.review_settings,
        "attachments": [
            attachment_data(item, sandbox=True)
            for item in run.goal.attachments.filter(expired_at__isnull=True).order_by(
                "created_at"
            )
        ],
        "drafts": list(
            AgentDraft.objects.filter(goal_id=run.goal_id).values(
                "kind", "key", "object_id", "revision", "ready_revision", "accepted_at"
            )
        ),
        "languages": list(Language.objects.values("key", "name")),
        "public_problem_ids": public_problem_id_range(),
        "limits": {
            "default_judging_time_seconds": settings.DMOJ_PROBLEM_MAX_TOTAL_TIME_LIMIT,
            "drafts_per_run": settings.AGENT_MAX_DRAFTS_PER_RUN,
            "request_limit": settings.AGENT_MAX_MODEL_REQUESTS,
            "attachment_retention_days": settings.AGENT_ATTACHMENT_RETENTION_DAYS,
        },
        "scope": {
            "private_drafts_only": True,
            "publication_allowed": False,
            "public_reference_problems_only": run.purpose == "public_authoring",
        },
        "skill_root": sandbox_skills(run.goal_id),
        "workflow_skill": sandbox_skills(run.goal_id) + "/agent-workflow/SKILL.md",
    }


def list_organizations(run, args):
    return {
        "organizations": list(
            Organization.objects.filter(member=run.goal.owner.profile)
            .order_by("name", "id")
            .values("id", "name", "slug", "short_name")
        )
    }


def list_drafts(run, args):
    """Discover owner-wide drafts without loading testcase/source packages."""
    rows = AgentDraft.objects.filter(goal__owner_id=run.goal.owner_id)
    if run.purpose == "public_authoring":
        rows = rows.filter(goal_id=run.goal_id)
    kind = args.get("kind")
    if kind is not None:
        if kind not in ("problem", "contest", "post"):
            raise ValueError(_("Invalid tool request"))
        rows = rows.filter(kind=kind)
    if args.get("goal_id") is not None:
        rows = rows.filter(goal_id=integer(args["goal_id"], 1, 2147483647))
    query = text(args.get("query", ""), 200, required=False).strip()
    if query:
        rows = rows.filter(
            Q(key__icontains=query)
            | Q(package__name__icontains=query)
            | Q(package__title__icontains=query)
        )
    if "ready" in args:
        if not isinstance(args["ready"], bool):
            raise ValueError(_("Invalid tool request"))
        ready = Q(kind="problem", ready_revision=F("revision")) & ~Q(revision="")
        rows = rows.filter(ready) if args["ready"] else rows.exclude(ready)
    # Match live organization permissions with a bounded number of subqueries.
    for draft_kind, model in (
        ("problem", Problem),
        ("contest", Contest),
        ("post", BlogPost),
    ):
        forbidden = Organization.objects.exclude(member=run.goal.owner.profile)
        rows = rows.exclude(
            kind=draft_kind,
            object_id__in=model.objects.filter(organizations__in=forbidden).values(
                "id"
            ),
        )
    limit = integer(args.get("limit", 20), 1, 50)
    offset = integer(args.get("offset", 0), 0, 10000)
    total = rows.count()
    items = []
    rows = rows.annotate(
        problem_is_public=Exists(
            Problem.objects.filter(id=OuterRef("object_id"), is_public=True)
        )
    )
    for draft in rows.order_by("-id").values(
        "id",
        "kind",
        "key",
        "object_id",
        "goal_id",
        "goal__title",
        "goal__is_chat",
        "goal__state",
        "revision",
        "ready_revision",
        "accepted_at",
        "package__name",
        "package__title",
        "package__summary",
        "problem_is_public",
    )[offset : offset + limit]:
        item = {
            "draft_id": draft["id"],
            "kind": draft["kind"],
            "key": draft["key"],
            "object_id": draft["object_id"],
            "title": draft["package__name"] or draft["package__title"] or draft["key"],
            "summary": (draft["package__summary"] or "")[:300],
            "goal_id": draft["goal_id"],
            "goal_title": (
                "" if draft["goal__state"] == "deleted" else draft["goal__title"]
            ),
            "current_thread": draft["goal_id"] == run.goal_id,
            "workspace_url": (
                None
                if draft["goal__state"] == "deleted"
                else reverse(
                    "agent:chat" if draft["goal__is_chat"] else "agent:goal",
                    args=[draft["goal_id"]],
                )
            ),
            "revision": draft["revision"],
            "ready": bool(
                draft["kind"] == "problem"
                and draft["revision"]
                and draft["ready_revision"] == draft["revision"]
            ),
            "accepted": draft["accepted_at"] is not None,
        }
        if draft["kind"] == "problem":
            item["is_public"] = draft["problem_is_public"]
            item["contest_eligible"] = item["ready"] and not item["is_public"]
        item["url"] = reverse(
            {
                "problem": "problem_detail",
                "contest": "contest_view",
                "post": "blog_post",
            }[draft["kind"]],
            args=(
                [draft["object_id"], ""] if draft["kind"] == "post" else [draft["key"]]
            ),
        )
        items.append(item)
    return {
        "drafts": items,
        "total": total,
        "offset": offset,
        "next_offset": offset + limit if offset + limit < total else None,
    }


def readable_draft(run, args):
    rows = AgentDraft.objects.filter(
        goal__owner_id=run.goal.owner_id, kind=args.get("kind"), key=args.get("key")
    )
    if run.purpose == "public_authoring":
        rows = rows.filter(goal_id=run.goal_id)
    if args.get("draft_id") is not None:
        draft = rows.get(id=integer(args["draft_id"], 1, 2147483647))
    else:
        draft = rows.filter(goal_id=run.goal_id).first()
        if draft is None:
            matches = list(rows[:2])
            if len(matches) > 1:
                raise ValueError(
                    _("Multiple drafts match; specify draft_id from list_drafts.")
                )
            if not matches:
                raise AgentDraft.DoesNotExist
            draft = matches[0]
    check_draft_membership(run, draft)
    return draft


def target_organization(run, args, required=False, draft=None):
    # Preserve a draft's destination on edits and old scheduled targets, while
    # checking live membership even for superusers. New prompts pass an ID.
    if draft:
        check_draft_membership(run, draft)
    default_organization = run.organization_id_snapshot
    if draft and "organization_id" in draft.package:
        default_organization = draft.package["organization_id"]
    organization_id = args.get("organization_id", default_organization)
    if organization_id is None:
        if required:
            raise ValueError(_("Choose an organization for post tools"))
        return None
    organization_id = integer(organization_id, 1, 2147483647)
    if not Organization.objects.filter(
        id=organization_id, member=run.goal.owner.profile
    ).exists():
        raise ValueError(_("Choose an organization you belong to"))
    return organization_id


def list_problem_types(run, args):
    return {
        "types": list(
            ProblemType.objects.order_by("id").values("id", "name", "full_name")
        )
    }


def check_judging_budget(run, args):
    code = args.get("code", "")
    if not isinstance(code, str) or not KEY.fullmatch(code):
        raise ValueError(_("Problem code must match [a-z][a-z0-9]{2,19}"))
    time_limit = args.get("time_limit", 2)
    if (
        isinstance(time_limit, bool)
        or not isinstance(time_limit, (int, float))
        or not math.isfinite(time_limit)
        or not settings.DMOJ_PROBLEM_MIN_TIME_LIMIT
        <= time_limit
        <= settings.DMOJ_PROBLEM_MAX_TIME_LIMIT
    ):
        raise ValueError(_("Invalid time limit"))
    return judging_budget(
        run, code, time_limit, integer(args.get("case_count"), 1, 200)
    )


def search_site(run, args):
    query = text(args.get("query", ""), 200)
    kind = args.get("kind", "problem")
    if kind == "problem":
        scope = Q(is_public=True, is_organization_private=False)
        if run.purpose != "public_authoring":
            scope |= Q(authors__user_id=run.goal.owner_id)
        qs = Problem.objects.filter(scope).filter(
            Q(name__icontains=query) | Q(code__icontains=query)
        )
        return list(qs.values("code", "name", "description").distinct()[:10])
    if kind == "contest":
        return list(
            Contest.objects.filter(
                is_visible=True, is_private=False, is_organization_private=False
            )
            .filter(Q(name__icontains=query) | Q(key__icontains=query))
            .values("key", "name", "description")[:10]
        )
    if kind == "post":
        if run.purpose == "public_authoring":
            raise ValueError(_("Invalid tool request"))
        organization_id = target_organization(run, args, required=True)
        return list(
            BlogPost.objects.filter(organizations=organization_id)
            .filter(
                Q(visible=True, publish_on__lte=timezone.now())
                | Q(
                    id__in=AgentDraft.objects.filter(
                        goal_id=run.goal_id, kind="post"
                    ).values("object_id")
                )
            )
            .filter(Q(title__icontains=query) | Q(content__icontains=query))
            .values("id", "title", "summary", "content", "visible")[:10]
        )
    raise ValueError(_("Unknown search kind"))


def problem_search_tool(run, args):
    if run.purpose == "public_authoring":
        return search_problems(args)
    return search_problems(args, goal_id=run.goal_id, owner_id=run.goal.owner_id)


def semantic_search_tool(run, args):
    try:
        if run.purpose == "public_authoring":
            return semantic_search(args)
        return semantic_search(args, goal_id=run.goal_id, owner_id=run.goal.owner_id)
    except SemanticSearchUnavailable:
        return {
            "available": False,
            "error": _(
                "Semantic search is unavailable. Use regular problem search or check the embedding service and index."
            ),
            "results": [],
        }


def read_problem_reference(run, args):
    """Read live site content, without entering another user's agent workspace."""
    scope = Q(is_public=True, is_organization_private=False)
    if run.purpose != "public_authoring":
        scope |= Q(authors=run.goal.owner.profile)
    problem_id = (
        Problem.objects.filter(scope, code=args.get("key"))
        .values_list("id", flat=True)
        .first()
    )
    if problem_id is None:
        raise Problem.DoesNotExist
    problem = Problem.get_cached_instances(problem_id)[0]
    metadata = {
        "id": problem.id,
        "code": problem.code,
        "name": problem.name,
        "time_limit": float(problem.time_limit),
        "memory_limit": problem.memory_limit,
        "is_public": problem.is_public,
        "url": problem.get_absolute_url(),
        "read_only": True,
        "available_parts": ["metadata", "statement", "editorial"],
    }
    part = args.get("part", "package")
    if part == "metadata":
        content = metadata
    elif part == "statement":
        content = problem.description
    elif part == "editorial":
        editorial_scope = Q(is_public=True, publish_on__lte=timezone.now())
        if run.purpose != "public_authoring":
            editorial_scope |= Q(problem__authors__user_id=run.goal.owner_id)
        content = (
            Solution.objects.filter(editorial_scope, problem_id=problem_id)
            .values_list("content", flat=True)
            .first()
        )
    elif part == "package":
        content = {**metadata, "statement": problem.description}
    else:
        raise ValueError(_("Unknown package part"))
    return {
        **metadata,
        "description": problem.description,
        "part": part,
        "package": content,
    }


def read_site(run, args):
    kind, key = args.get("kind"), args.get("key")
    if kind == "problem" and args.get("draft_id") is None:
        drafts = AgentDraft.objects.filter(
            goal__owner_id=run.goal.owner_id, kind="problem", key=key
        )
        if run.purpose == "public_authoring":
            drafts = drafts.filter(goal_id=run.goal_id)
        if not drafts.exists():
            return read_problem_reference(run, args)
    if kind == "contest" and args.get("draft_id") is None:
        public = (
            Contest.objects.filter(
                key=key,
                is_visible=True,
                is_private=False,
                is_organization_private=False,
            )
            .values("id", "key", "name", "description")
            .first()
        )
        if public:
            public["problems"] = list(
                ContestProblem.objects.filter(
                    contest_id=public["id"], problem__is_public=True
                ).values("problem__code", "problem__name", "order")
            )
            return public
    draft = readable_draft(run, args)
    part = args.get("part", "package")
    package = draft.package
    if part == "package" and len(json.dumps(package)) > 160000:
        part = "metadata"
    if part == "metadata":
        content = {
            key: value
            for key, value in package.items()
            if key
            not in (
                "cases",
                "solutions",
                "statement",
                "editorial",
                "generator",
                "validator",
                "checker_source",
            )
        }
        content["case_count"] = len(package.get("cases", []))
        content["solution_names"] = [
            source["name"] for source in package.get("solutions", [])
        ]
        content["available_parts"] = [
            "statement",
            "editorial",
            "generator",
            "validator",
            "checker_source",
            "solutions",
            "case_input",
            "case_output",
        ]
    elif part in ("solutions", "case_input", "case_output"):
        maximum_index = (
            len(package.get("solutions" if part == "solutions" else "cases", [])) - 1
        )
        index = integer(args.get("index", 0), 0, maximum_index)
        if part == "solutions":
            content = package["solutions"][index]
        else:
            offset = integer(args.get("offset", 0), 0, 2 * 1024 * 1024)
            limit = integer(args.get("limit", 20000), 1, 20000)
            value = package["cases"][index][
                "input" if part == "case_input" else "output"
            ]
            content = {
                "content": value[offset : offset + limit],
                "offset": offset,
                "next_offset": offset + limit if len(value) > offset + limit else None,
            }
    elif part == "package":
        content = package
    elif part in ("statement", "editorial", "generator", "validator", "checker_source"):
        content = package.get(part, "")
    else:
        raise ValueError(_("Unknown package part"))
    return {
        "id": draft.object_id,
        "draft_id": draft.id,
        "goal_id": draft.goal_id,
        "revision": draft.revision,
        "ready": bool(draft.ready_revision and draft.ready_revision == draft.revision),
        "part": part,
        "package": content,
    }


def save_problem(run, args):
    """Save static or native-generator cases. Never execute source in Django."""
    code = args.get("code", "")
    if not isinstance(code, str) or not KEY.fullmatch(code):
        raise ValueError(_("Problem code must match [a-z][a-z0-9]{2,19}"))
    name, statement, editorial = (
        text(args.get("name"), 100),
        text(args.get("statement")),
        text(args.get("editorial")),
    )
    time_limit = args.get("time_limit", 2)
    if (
        isinstance(time_limit, bool)
        or not isinstance(time_limit, (int, float))
        or not math.isfinite(time_limit)
        or not settings.DMOJ_PROBLEM_MIN_TIME_LIMIT
        <= time_limit
        <= settings.DMOJ_PROBLEM_MAX_TIME_LIMIT
    ):
        raise ValueError(_("Invalid time limit"))
    memory = integer(
        args.get("memory_limit", 262144),
        settings.DMOJ_PROBLEM_MIN_MEMORY_LIMIT,
        settings.DMOJ_PROBLEM_MAX_MEMORY_LIMIT,
    )
    cases, solutions = args.get("cases"), args.get("solutions")
    if (
        not isinstance(cases, list)
        or not 1 <= len(cases) <= 200
        or not isinstance(solutions, list)
        or not 1 <= len(solutions) <= 12
    ):
        raise ValueError(_("Provide 1-200 test cases and 1-12 solutions"))
    budget = judging_budget(run, code, time_limit, len(cases))
    if budget["requires_approval"]:
        raise ValueError(
            _(
                "Total judging time is %(total)s seconds; the allowed budget is %(limit)s seconds. Reduce the time limit or case count, or obtain human approval with a reason at %(url)s."
            )
            % {
                "total": budget["total_seconds"],
                "limit": budget["approved_limit_seconds"],
                "url": budget["approval_url"],
            }
        )
    language_map = {
        lang.key: lang
        for lang in Language.objects.filter(
            key__in=[s.get("language") for s in solutions]
        )
    }
    rows = []
    for i, source in enumerate(solutions):
        language = language_map.get(source.get("language"))
        expected = source.get("expected", "AC")
        if not language or expected not in dict(
            ProblemSolutionCode.EXPECTED_RESULT_CHOICES
        ):
            raise ValueError(_("Unknown language or expected result"))
        rows.append(
            ProblemSolutionCode(
                order=i,
                name=text(source.get("name"), 128),
                source_code=text(source.get("source"), 65536),
                language=language,
                expected_result=expected,
            )
        )
    if len({s.name for s in rows}) != len(rows) or not any(
        s.expected_result == "AC" for s in rows
    ):
        raise ValueError(
            _("Provide unique solution names and an accepted reference solution")
        )
    validator, generator = text(args.get("validator"), 65536), text(
        args.get("generator"), 65536
    )
    validator_language, generator_language = args.get(
        "validator_language", "python"
    ), args.get("generator_language", "python")
    if validator_language not in ("cpp", "python") or generator_language not in (
        "cpp",
        "python",
    ):
        raise ValueError(_("Validator and generator languages must be cpp or python"))
    test_data_mode = args.get("test_data_mode", "static")
    if test_data_mode not in ("static", "generator") or (
        test_data_mode == "generator" and generator_language != "cpp"
    ):
        raise ValueError(_("Use static test data or a native C++ generator"))
    generator_arguments = []
    if test_data_mode == "generator":
        for index, case in enumerate(cases, start=1):
            arguments = case.get("generator_args")
            if (
                not isinstance(arguments, str)
                or not arguments.strip()
                or len(arguments.encode()) > 2000
            ):
                raise ValueError(
                    _(
                        "Case %(case)s: generator_args must be a nonempty string of at most 2000 bytes. In generator mode every case, including samples, needs arguments that reproduce its verified input and output. Add a sample mode to the C++ generator; removing generator_args does not make a case static."
                    )
                    % {"case": index}
                )
            if "\n" in arguments or "\r" in arguments or "\x00" in arguments:
                raise ValueError(_("Generator arguments must occupy one line per test"))
            generator_arguments.append(arguments)
    checker = args.get("checker", "standard")
    if checker not in (
        "standard",
        "identical",
        "rstripped",
        "sorted",
        "floats",
        "floatsabs",
        "floatsrel",
        "customcpp",
        "testlib",
    ):
        raise ValueError(
            _(
                "Unsupported checker. Use standard for token comparison; allowed: standard, identical, rstripped, sorted, floats, floatsabs, floatsrel, customcpp, testlib."
            )
        )
    checker_source = text(args.get("checker_source", ""), 65536, required=False)
    if checker in ("customcpp", "testlib") and not checker_source:
        raise ValueError(_("Custom checkers require C++ source"))
    checker_args = args.get("checker_args", {})
    if not isinstance(checker_args, dict) or len(json.dumps(checker_args)) > 4000:
        raise ValueError(_("Invalid checker arguments"))
    total_bytes = 0
    archive = io.BytesIO()
    case_rows, files = [], []
    with ZipFile(archive, "w", ZIP_DEFLATED) as zipfile:
        for i, case in enumerate(cases):
            input_text, output_text = text(
                case.get("input"), 2 * 1024 * 1024, required=False
            ), text(case.get("output"), 2 * 1024 * 1024, required=False)
            total_bytes += len(input_text.encode()) + len(output_text.encode())
            if total_bytes > 20 * 1024 * 1024:
                raise ValueError(_("Test data exceeds 20 MiB"))
            names = (f"{i + 1}.in", f"{i + 1}.out")
            for filename, contents in zip(names, (input_text, output_text)):
                zipfile.writestr(filename, contents)
                files.append(filename)
            case_rows.append(
                ProblemTestCase(
                    order=i,
                    type="C",
                    input_file=names[0] if test_data_mode == "static" else "",
                    output_file=names[1] if test_data_mode == "static" else "",
                    generator_args=(
                        generator_arguments[i] if generator_arguments else ""
                    ),
                    points=integer(case.get("points", 1), 1, 10000),
                    is_pretest=False,
                )
            )
    format_result = statement_format({"statement": statement, "cases": cases})
    if not format_result["passed"]:
        raise ValueError("; ".join(format_result["issues"]))
    draft = AgentDraft.objects.filter(
        goal_id=run.goal_id, kind="problem", key=code
    ).first()
    organization_id = target_organization(run, args, draft=draft)
    if draft:
        private_problem(draft)
        problem = Problem.objects.select_for_update().get(id=draft.object_id)
        if (
            Submission.objects.filter(
                problem_id=problem.id, status__in=("QU", "P", "G")
            ).exists()
            or ProblemValidation.objects.filter(
                problem_id=problem.id, status__in=("P", "V")
            ).exists()
        ):
            raise ValueError(
                _("Wait for active judging/validation before changing the package")
            )
    else:
        ensure_capacity(run)
        if Problem.objects.filter(code=code).exists():
            raise ValueError(_("Problem code belongs to an existing problem"))
        problem = Problem(code=code)
    problem.name, problem.description, problem.time_limit, problem.memory_limit = (
        name,
        statement,
        time_limit,
        memory,
    )
    problem.points, problem.partial, problem.is_public = 100, True, False
    problem.is_organization_private = bool(organization_id)
    problem.full_clean(exclude=("types", "allowed_languages"))
    problem.save()
    profile = run.goal.owner.profile
    problem.authors.set([profile])
    problem.allowed_languages.set(language_map.values())
    problem.organizations.set([organization_id] if organization_id else [])
    solution, solution_created = Solution.objects.update_or_create(
        problem=problem,
        defaults={
            "content": editorial,
            "is_public": False,
            "publish_on": timezone.now(),
        },
    )
    solution.authors.set([profile])
    data, data_created = ProblemData.objects.get_or_create(problem=problem)
    data.zipfile.save(
        f"tests-{digest(args)[:12]}.zip", ContentFile(archive.getvalue()), save=False
    )
    # Keep verified offline cases in the archive for auditing/fallback. Native
    # rows omit in/out paths so the judge actually executes the generator.
    if test_data_mode == "generator":
        data.generator.save(
            "generator.cpp", ContentFile(generator.encode()), save=False
        )
        data.generator_script = "\n".join(generator_arguments) + "\n"
    else:
        data.generator = ""
        data.generator_script = ""
    data.testcase_validator.save(
        "validator.cpp" if validator_language == "cpp" else "validator.py",
        ContentFile(validator.encode()),
        save=False,
    )
    data.testcase_validator_language = validator_language
    data.checker, data.checker_args = checker, json.dumps(checker_args)
    if checker_source:
        data.custom_checker_cpp.save(
            "checker.cpp", ContentFile(checker_source.encode()), save=False
        )
    data.save()
    problem.cases.all().delete()
    for row in case_rows:
        row.dataset = problem
    ProblemTestCase.objects.bulk_create(case_rows)
    problem.solution_codes.all().delete()
    for row in rows:
        row.problem = problem
    ProblemSolutionCode.objects.bulk_create(rows)
    compile_problem(problem, data, files)
    if not draft:
        draft = AgentDraft(
            goal=run.goal, run=run, kind="problem", object_id=problem.id, key=code
        )
    package = dict(args)
    package["organization_id"] = organization_id
    package.pop("attachments", None)
    attachments = public_attachment_records(problem_attachment_records(problem))
    if attachments:
        package["attachments"] = attachments
    draft.package, draft.revision, draft.ready_revision, draft.accepted_at = (
        package,
        digest(package),
        "",
        None,
    )
    draft.site_hash = site_revision(problem)
    draft.save()
    return {
        "id": problem.id,
        "code": code,
        "revision": draft.revision,
        "is_public": False,
        "compiled": True,
        "case_count": len(case_rows),
        "test_data_mode": test_data_mode,
        "generator_execution": (
            "judge" if test_data_mode == "generator" else "offline_only"
        ),
        "generator_configured_for_judge": bool(data.generator),
        "solution_count": len(rows),
        "url": problem.get_absolute_url(),
    }


def update_problem_statement(run, args):
    """Edit only an owned private statement; preserve all judge artifacts."""
    draft = owned_draft(run, "problem", args.get("code", ""))
    problem = unchanged_problem(draft)
    # Cache-only instances are for reads; load all fields before saving changes.
    problem = Problem.objects.select_for_update().get(id=problem.id)
    package = {**draft.package, "statement": text(args.get("statement"))}
    format_result = statement_format(package)
    if not format_result["passed"]:
        raise ValueError("; ".join(format_result["issues"]))
    if package != draft.package:
        problem.description = package["statement"]
        problem.save(update_fields=["description"])
        draft.package = package
        draft.revision = digest(package)
        draft.ready_revision, draft.accepted_at = "", None
        draft.site_hash = site_revision(problem)
        draft.save(
            update_fields=[
                "package",
                "revision",
                "ready_revision",
                "accepted_at",
                "site_hash",
            ]
        )
    return {
        "id": problem.id,
        "code": draft.key,
        "revision": draft.revision,
        "url": problem.get_absolute_url(),
        "ready": bool(draft.ready_revision == draft.revision),
        "format": format_result,
    }


def list_problem_attachments(run, args):
    draft = owned_draft(run, "problem", args.get("code", ""))
    problem = unchanged_problem(draft)
    return {
        "attachments": public_attachment_records(problem_attachment_records(problem))
    }


def mutate_problem_attachment(run, args, operation):
    draft = owned_draft(run, "problem", args.get("code", ""))
    problem = unchanged_problem(draft)
    attachment_id = operation(run, args, problem)
    attachments = public_attachment_records(problem_attachment_records(problem))
    draft.package = {**draft.package, "attachments": attachments}
    draft.revision = digest(draft.package)
    draft.ready_revision, draft.accepted_at = "", None
    draft.site_hash = site_revision(problem)
    draft.save(
        update_fields=[
            "package",
            "revision",
            "ready_revision",
            "accepted_at",
            "site_hash",
        ]
    )
    return {
        "attachment": next(row for row in attachments if row["id"] == attachment_id),
        "code": draft.key,
        "revision": draft.revision,
        "ready": False,
    }


def upload_problem_attachment(run, args):
    return mutate_problem_attachment(run, args, upload_attachment)


def update_problem_attachment(run, args):
    return mutate_problem_attachment(run, args, update_attachment)


def compile_problem(problem, data, files):
    ProblemDataCompiler.generate(problem, data, problem.cases.order_by("order"), files)
    data.refresh_from_db()
    if data.feedback or not problem_data_storage.exists(f"{problem.code}/init.yml"):
        raise ValueError(data.feedback or "Judge package was not generated")


def dispatch_submission(submission_id):
    try:
        Submission.objects.get(id=submission_id).judge(
            rejudge=False, batch_rejudge=True
        )
    except Exception:
        logger.exception("Agent submission dispatch failed")
        Submission.objects.filter(id=submission_id).update(
            status="IE", result="IE", error="Bridge dispatch failed"
        )


def submit_solution(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    problem = unchanged_problem(draft)
    if (
        Submission.objects.filter(
            user_id=run.goal.owner.profile.id, status__in=("QU", "P", "G")
        ).count()
        >= settings.DMOJ_SUBMISSION_LIMIT
    ):
        raise ValueError(_("Too many active submissions"))
    source = problem.solution_codes.get(name=args.get("solution"))
    submission = Submission.objects.create(
        user=run.goal.owner.profile, problem=problem, language=source.language
    )
    SubmissionSource.objects.create(submission=submission, source=source.source_code)
    source.last_submission = submission
    source.save(update_fields=["last_submission"])
    execution = AgentExecution.objects.create(
        draft=draft,
        run=run,
        submission=submission,
        revision=draft.revision,
        role=source.expected_result,
        evidence={
            "source_hash": hashlib.sha256(source.source_code.encode()).hexdigest(),
            "solution": source.name,
        },
    )
    transaction.on_commit(lambda: dispatch_submission(submission.id))
    return {
        "execution_id": execution.id,
        "submission_id": submission.id,
        "code": problem.code,
        "revision": draft.revision,
        "status": "QU",
    }


def rejudge(run, args):
    # Preserve old results: a rejudge is a fresh submission with the same source.
    # The judge's native rejudge deletes testcase evidence in place.
    old = AgentExecution.objects.select_related("submission", "draft").get(
        id=args.get("execution_id"),
        draft__goal_id=run.goal_id,
        submission__isnull=False,
    )
    return submit_solution(
        run, {"code": old.draft.key, "solution": old.evidence["solution"]}
    )


def dispatch_validation(validation_id):
    job = ProblemValidation.objects.select_related("problem").get(id=validation_id)
    try:
        validate_testcases(job.problem.code, str(job.validate_id))
    except Exception:
        logger.exception("Agent validation dispatch failed")
        ProblemValidation.objects.filter(id=validation_id).update(
            status="E", error="Bridge dispatch failed"
        )


def validate_problem(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    problem = unchanged_problem(draft)
    if ProblemValidation.objects.filter(
        problem=problem, status__in=("P", "V")
    ).exists():
        raise ValueError(_("Validation already active"))
    job = ProblemValidation.objects.create(
        problem=problem,
        user=run.goal.owner.profile,
        validate_id=uuid.uuid4(),
        status="P",
        total_cases=problem.cases.count(),
    )
    execution = AgentExecution.objects.create(
        draft=draft, run=run, validation=job, revision=draft.revision, role="validator"
    )
    transaction.on_commit(lambda: dispatch_validation(job.id))
    return {
        "execution_id": execution.id,
        "validation_id": job.id,
        "code": problem.code,
        "revision": draft.revision,
    }


def review_statement(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    unchanged_problem(draft)
    return {**schedule_analysis(run, draft, "statement_review"), "code": draft.key}


def check_statement_format(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    unchanged_problem(draft)
    return {
        "code": draft.key,
        "revision": draft.revision,
        **statement_format(draft.package),
    }


def get_test_data_config(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    problem = unchanged_problem(draft)
    data = ProblemData.objects.get(problem=problem)
    return {
        "code": draft.key,
        "revision": draft.revision,
        "checker": data.checker,
        "checker_args": data.checker_args,
        "validator_language": data.testcase_validator_language,
        "case_count": problem.cases.count(),
        "test_data_mode": "generator" if data.generator else "static",
        "generator_configured_for_judge": bool(data.generator),
        "generator_script": data.generator_script,
        "cases": list(
            problem.cases.order_by("order").values(
                "order",
                "type",
                "points",
                "is_pretest",
                "input_file",
                "output_file",
                "generator_args",
            )
        ),
        "solutions": list(
            problem.solution_codes.order_by("order").values(
                "name", "language__key", "expected_result", "last_submission_id"
            )
        ),
    }


def review_problem(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    problem = unchanged_problem(draft)
    review = trigger_problem_review_for(
        problem, run.goal.owner.profile, emit_notifications=False
    )
    execution = AgentExecution.objects.create(
        draft=draft, run=run, review=review, revision=draft.revision, role="review"
    )
    return {"execution_id": execution.id, "review_id": review.id, "code": problem.code}


def execution_status(run, args):
    execution = AgentExecution.objects.select_related(
        "submission", "validation", "review", "draft"
    ).get(id=args.get("execution_id"), draft__goal_id=run.goal_id)
    check_draft_membership(run, execution.draft)
    identifiers = {
        "code": execution.draft.key,
        "submission_id": execution.submission_id,
        "validation_id": execution.validation_id,
        "review_id": execution.review_id,
    }
    if execution.role in ("tagging", "statement_review"):
        return {
            **identifiers,
            "execution_id": execution.id,
            "revision": execution.revision,
            "current_revision": execution.draft.revision,
            **execution.evidence,
            "stale": execution.revision != execution.draft.revision,
        }
    if execution.submission_id:
        sub = execution.submission
        evidence = {
            "status": sub.status,
            "result": sub.result,
            "points": sub.points,
            "case_points": sub.case_points,
            "case_total": sub.case_total,
            "pretested": sub.is_pretested,
            "time": sub.time,
            "memory": sub.memory,
            "error": sub.error,
            "cases": list(
                sub.test_cases.values(
                    "case", "status", "time", "memory", "points", "total"
                )[:200]
            ),
        }
    elif execution.validation_id:
        job = execution.validation
        evidence = {
            "status": job.status,
            "passed": job.passed,
            "failed_count": job.failed_count,
            "total_cases": job.total_cases,
            "error": job.error,
            "cases": list(job.results.values("case", "status", "feedback")[:200]),
        }
    else:
        review = execution.review
        evidence = {
            "status": review.status,
            "checks": list(review.check_results.values("check_id", "status", "reason")),
        }
    execution.evidence = {**execution.evidence, **evidence}
    execution.save(update_fields=["evidence"])
    return {
        **identifiers,
        "execution_id": execution.id,
        "revision": execution.revision,
        **evidence,
    }


def mark_ready(run, args):
    draft = owned_draft(run, "problem", args.get("code"))
    unchanged_problem(draft)
    format_result = statement_format(draft.package)
    if not format_result["passed"]:
        raise ValueError(
            _(
                "Fix the statement format and include every sample in the judge cases before marking ready."
            )
        )
    executions = list(
        AgentExecution.objects.filter(
            draft=draft, revision=draft.revision
        ).select_related("submission", "validation")
    )
    expected_total = sum(case.get("points", 1) for case in draft.package["cases"])
    names = {
        e.evidence.get("solution")
        for e in executions
        if e.submission_id
        and e.role == "AC"
        and e.submission.status == "D"
        and e.submission.result == "AC"
        and not e.submission.is_pretested
        and e.submission.case_total == expected_total
        and e.submission.case_points == expected_total
    }
    required = {
        s["name"] for s in draft.package["solutions"] if s.get("expected", "AC") == "AC"
    }
    negative_required = {
        s["name"] for s in draft.package["solutions"] if s.get("expected", "AC") != "AC"
    }
    negative_names = {
        e.evidence.get("solution")
        for e in executions
        if e.submission_id
        and e.role != "AC"
        and e.submission.status == "D"
        and e.submission.result == e.role
        and not e.submission.is_pretested
    }
    valid = any(
        e.validation_id
        and e.validation.status == "D"
        and e.validation.passed is True
        and e.validation.failed_count == 0
        and e.validation.total_cases == len(draft.package["cases"])
        for e in executions
    )
    if not required <= names or not negative_required <= negative_names or not valid:
        raise ValueError(
            _(
                "All reference and negative solutions must match expected verdicts, and input validation must pass at the current revision"
            )
        )
    successful = {
        execution.role
        for execution in executions
        if execution.evidence.get("status") == "D"
        and execution.evidence.get("passed") is True
    }
    if "statement_review" not in successful:
        raise ValueError(
            _(
                "Independent statement review must pass at the current revision before marking ready."
            )
        )
    draft.ready_revision = draft.revision
    draft.save(update_fields=["ready_revision"])
    return {
        "code": draft.key,
        "ready": True,
        "revision": draft.revision,
        "human_accepted": bool(draft.accepted_at),
    }


def save_post(run, args):
    key = text(args.get("key"), 100)
    title, summary, content = (
        text(args.get("title"), 100),
        text(args.get("summary", ""), 10000, required=False),
        text(args.get("content")),
    )
    draft = AgentDraft.objects.filter(goal_id=run.goal_id, kind="post", key=key).first()
    organization_id = target_organization(run, args, required=True, draft=draft)
    if draft:
        post = BlogPost.objects.get(id=draft.object_id, visible=False)
    else:
        ensure_capacity(run)
        post = BlogPost(publish_on=timezone.now())
    post.title, post.summary, post.content = title, summary, content
    post.slug, post.visible, post.is_organization_private = (
        slugify(title)[:50] or "draft",
        False,
        True,
    )
    post.full_clean()
    post.save()
    post.authors.set([run.goal.owner.profile])
    post.organizations.set([organization_id])
    if not draft:
        draft = AgentDraft(
            goal=run.goal, run=run, kind="post", object_id=post.id, key=key
        )
    draft.package, draft.revision, draft.ready_revision, draft.accepted_at = (
        {**args, "organization_id": organization_id},
        digest({**args, "organization_id": organization_id}),
        "",
        None,
    )
    draft.save()
    return {"id": post.id, "visible": False, "url": post.get_absolute_url()}


def save_contest(run, args):
    key = args.get("key", "")
    if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9]{2,19}", key):
        raise ValueError(_("Invalid contest key"))
    codes = args.get("problems", [])
    if (
        not isinstance(codes, list)
        or not 1 <= len(codes) <= 30
        or any(not isinstance(code, str) or not KEY.fullmatch(code) for code in codes)
        or len(set(codes)) != len(codes)
    ):
        raise ValueError(_("Choose 1-30 distinct problems"))
    selected = list(
        AgentDraft.objects.select_for_update()
        .filter(goal__owner_id=run.goal.owner_id, kind="problem", key__in=codes)
        .order_by("id")
    )
    if len(selected) != len(codes) or any(
        not d.revision or d.revision != d.ready_revision for d in selected
    ):
        raise ValueError(
            _("Contest problems must be ready drafts owned by the current user")
        )
    problems = Problem.get_cached_instances(*(d.object_id for d in selected))
    if any(p.is_public for p in problems):
        raise ValueError(_("Agent contests require private problem drafts"))
    problem_ids = [draft_problem.object_id for draft_problem in selected]
    if (
        Organization.objects.filter(
            id__in=Problem.objects.filter(id__in=problem_ids).values("organizations")
        )
        .exclude(member=run.goal.owner.profile)
        .exists()
    ):
        raise ValueError(_("Choose an organization you belong to"))
    data_map = {
        data.problem_id: data
        for data in ProblemData.objects.filter(problem_id__in=problem_ids)
    }
    cases_map = {problem_id: [] for problem_id in problem_ids}
    solutions_map = {problem_id: [] for problem_id in problem_ids}
    for case in (
        ProblemTestCase.objects.filter(dataset_id__in=problem_ids)
        .order_by("order")
        .values(
            "dataset_id",
            "order",
            "input_file",
            "output_file",
            "points",
            "is_pretest",
            "generator_args",
        )
    ):
        cases_map[case.pop("dataset_id")].append(case)
    for source in (
        ProblemSolutionCode.objects.filter(problem_id__in=problem_ids)
        .order_by("order")
        .values("problem_id", "name", "source_code", "language_id", "expected_result")
    ):
        solutions_map[source.pop("problem_id")].append(source)
    attachments_map = {problem_id: [] for problem_id in problem_ids}
    for attachment in ProblemAttachment.objects.filter(problem_id__in=problem_ids):
        attachments_map[attachment.problem_id].append(attachment)
    problem_map = {problem.id: problem for problem in problems}
    for draft_problem in selected:
        problem_id = draft_problem.object_id
        data = data_map.get(problem_id)
        if (
            data is None
            or site_revision(
                problem_map[problem_id],
                data,
                cases_map[problem_id],
                solutions_map[problem_id],
                attachments_map[problem_id],
            )
            != draft_problem.site_hash
        ):
            raise ValueError(
                _(
                    "The site package changed outside the agent; upload a fresh revision and rerun verification"
                )
            )
    start, end = parse_datetime(args.get("start", "")), parse_datetime(
        args.get("end", "")
    )
    if (
        not start
        or not end
        or timezone.is_naive(start)
        or timezone.is_naive(end)
        or not start < end
    ):
        raise ValueError(_("Provide ordered ISO-8601 start/end with timezones"))
    draft = AgentDraft.objects.filter(
        goal_id=run.goal_id, kind="contest", key=key
    ).first()
    organization_id = target_organization(run, args, draft=draft)
    if draft:
        contest = Contest.objects.get(id=draft.object_id, is_visible=False)
    else:
        ensure_capacity(run)
        if Contest.objects.filter(key=key).exists():
            raise ValueError(_("Contest key already exists"))
        contest = Contest(key=key)
    contest.name, contest.description = text(args.get("name"), 100), text(
        args.get("description", ""), required=False
    )
    contest.start_time, contest.end_time = start, end
    contest.is_visible, contest.is_private, contest.is_rated = False, True, False
    contest.is_organization_private = bool(organization_id)
    contest.format_name = args.get("format", "default")
    if contest.format_name not in ("default", "icpc", "ioi", "atcoder"):
        raise ValueError(_("Unsupported contest format"))
    contest.full_clean()
    contest.save()
    contest.authors.set([run.goal.owner.profile])
    contest.organizations.set([organization_id] if organization_id else [])
    ContestProblem.objects.filter(contest=contest).delete()
    by_code = {d.key: d.object_id for d in selected}
    ContestProblem.objects.bulk_create(
        [
            ContestProblem(
                contest=contest,
                problem_id=by_code[code],
                order=i,
                points=100,
                partial=True,
            )
            for i, code in enumerate(codes)
        ]
    )
    if not draft:
        draft = AgentDraft(
            goal=run.goal, run=run, kind="contest", object_id=contest.id, key=key
        )
    draft.package, draft.revision, draft.ready_revision, draft.accepted_at = (
        {**args, "organization_id": organization_id},
        digest({**args, "organization_id": organization_id}),
        "",
        None,
    )
    draft.save()
    return {
        "id": contest.id,
        "key": key,
        "is_visible": False,
        "url": contest.get_absolute_url(),
    }


def propose_post(run, args):
    if run.purpose != "composer":
        raise ValueError(_("Proposal tool is only available in the blog composer"))
    value = {
        "title": text(args.get("title"), 100),
        "summary": text(args.get("summary", ""), 10000, required=False),
        "content": text(args.get("content")),
    }
    run.result = {"proposal": value}
    run.save(update_fields=["result"])
    return {"proposed": True, "saved_to_site": False}


def judge_status(run, args):
    return bridge_status(detail=True, include_problems=True)


TOOLS = {
    "read_problem_review": read_problem_review,
    "list_drafts": list_drafts,
    "check_judging_budget": check_judging_budget,
    "list_organizations": list_organizations,
    "upload_image": upload_image,
    "download_file": download_file,
    "list_problem_types": list_problem_types,
    "get_context": context,
    "get_authoring_guide": authoring_guide,
    "get_test_data_docs": test_data_docs,
    "get_test_data_config": get_test_data_config,
    "check_statement_format": check_statement_format,
    "review_statement": review_statement,
    "search_site": search_site,
    "search_problems": problem_search_tool,
    "semantic_search": semantic_search_tool,
    "read_site": read_site,
    "save_problem": save_problem,
    "update_problem_statement": update_problem_statement,
    "upload_problem_attachment": upload_problem_attachment,
    "list_problem_attachments": list_problem_attachments,
    "update_problem_attachment": update_problem_attachment,
    "submit_solution": submit_solution,
    "rejudge": rejudge,
    "validate_problem": validate_problem,
    "review_problem": review_problem,
    "execution_status": execution_status,
    "mark_ready": mark_ready,
    "save_post": save_post,
    "save_contest": save_contest,
    "propose_post": propose_post,
    "judge_status": judge_status,
}


def invoke_tool(run_id, name, arguments, request_id, upload=None):
    # Keep existing tool records/idempotency keys compatible with older sessions.
    if name == "research_web":
        name = "web_search"
    created_files = []
    try:
        return _invoke_tool(run_id, name, arguments, request_id, created_files, upload)
    except Exception:
        for storage, path in created_files:
            cleanup_attachment(storage, path)
        raise


def _invoke_tool(run_id, name, arguments, request_id, created_files, upload):
    if (
        (name not in TOOLS and name != "web_search")
        or not isinstance(arguments, dict)
        or not isinstance(request_id, str)
        or not 1 <= len(request_id) <= 80
    ):
        raise ValueError(_("Invalid tool request"))
    arguments_hash = digest(arguments)
    if name == "web_search":
        return web_search(run_id, arguments, request_id, arguments_hash)
    goal_id = AgentRun.objects.values_list("goal_id", flat=True).get(id=run_id)
    with transaction.atomic():
        AgentGoal.objects.select_for_update().get(id=goal_id)
        run = (
            AgentRun.objects.select_for_update()
            .select_related("goal__owner")
            .get(id=run_id)
        )
        if (
            run.status != "running"
            or run.cancel_requested
            or run.expires_at <= timezone.now()
            or not run.goal.owner.is_active
            or not run.goal.owner.is_superuser
        ):
            raise ValueError(_("Run is no longer active"))
        previous = AgentToolCall.objects.filter(run=run, request_id=request_id).first()
        if previous:
            if previous.arguments_hash != arguments_hash or previous.name != name:
                raise ValueError(_("Idempotency key reused with different arguments"))
            # Retries must not resurrect revoked membership. Discovery should
            # also reflect the current list rather than the first response.
            if name in (
                "get_context",
                "list_organizations",
                "check_judging_budget",
                "list_drafts",
                "read_site",
                "read_problem_review",
            ):
                return {"result": TOOLS[name](run, arguments)}
            if arguments.get("organization_id") is not None or (
                name == "search_site" and arguments.get("kind") == "post"
            ):
                target_organization(run, arguments)
            kind = (
                arguments.get("kind")
                if name == "read_site"
                else (
                    "problem"
                    if arguments.get("code")
                    else "post" if name == "save_post" else "contest"
                )
            )
            key = arguments.get("code") or arguments.get("key")
            if key:
                draft = AgentDraft.objects.filter(
                    goal_id=goal_id, kind=kind, key=key
                ).first()
                if draft:
                    check_draft_membership(run, draft)
            return previous.result
        if run.tool_count >= settings.AGENT_MAX_TOOL_CALLS:
            raise ValueError(_("Tool budget exhausted"))
        if run.purpose == "package_import" and name not in (
            "get_context",
            "get_authoring_guide",
            "get_test_data_docs",
            "read_site",
            "search_site",
            "search_problems",
            "semantic_search",
            "list_problem_types",
            "list_organizations",
            "list_drafts",
            "download_file",
            "read_problem_review",
        ):
            raise ValueError(
                _("Package import prepares previews; apply fields in the Import page")
            )
        if run.purpose == "composer" and name not in (
            "read_problem_review",
            "list_drafts",
            "get_context",
            "list_organizations",
            "get_authoring_guide",
            "list_problem_types",
            "get_test_data_docs",
            "search_site",
            "search_problems",
            "semantic_search",
            "read_site",
            "propose_post",
            "upload_image",
        ):
            raise ValueError(_("Composer is limited to research and proposals"))
        run._created_attachment_files = created_files
        run._attachment_upload = upload
        result = TOOLS[name](run, arguments)
        wrapped = {"result": result}
        AgentToolCall.objects.create(
            run=run,
            request_id=request_id,
            name=name,
            arguments_hash=arguments_hash,
            result=wrapped,
        )
        run.tool_count += 1
        run.save(update_fields=["tool_count"])
        AgentEvent.objects.create(
            run=run,
            kind="tool",
            content=json.dumps(
                {"name": name, "request_id": request_id, "result": result},
                ensure_ascii=False,
            )[:24000],
        )
        return wrapped
