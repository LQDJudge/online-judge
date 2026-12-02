import json
import logging
import shutil
import uuid
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from agent.import_cache import latest_import_run_id
from agent.forms import (
    GoalForm,
    JudgingBudgetApprovalForm,
    NewThreadForm,
    ThreadSettingsForm,
)
from agent.judging_budget import APPROVAL_KIND
from agent.sandbox import dirty_path
from agent.models import (
    AgentAttachment,
    AgentDraft,
    AgentEvent,
    AgentGoal,
    AgentRun,
    AgentToolCall,
)
from agent.activity import activity_timeline
from agent.attachments import (
    attachment_data,
    attachment_path,
    discard_prepared,
    prepare_attachments,
    save_attachments,
)
from judge.views.custom_file_upload import get_user_files
from agent.scheduling import next_daily
from agent.search import int_arg, search_problems, semantic_search
from agent.services import accept_draft, select_contest
from agent.tasks import queue_run, queue_thread_title, queue_workspace_purge
from agent.realtime import (
    create_grant,
    enabled as realtime_enabled,
    publish_statuses,
    run_snapshot,
    serialize_event,
)
from judge.ml.semantic_search import SemanticSearchUnavailable
from judge.utils.ratelimit import ratelimit

logger = logging.getLogger(__name__)


def administrator(view):
    @login_required
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return guarded


def thread_list(user):
    latest = AgentRun.objects.filter(goal_id=OuterRef("pk")).order_by("-created_at")
    return (
        visible_goals(user)
        .annotate(
            latest_status=Subquery(latest.values("status")[:1]),
            activity_at=Coalesce(
                Subquery(latest.values("created_at")[:1]), "updated_at"
            ),
        )
        .order_by("-activity_at")[:100]
    )


def visible_goals(user):
    return AgentGoal.objects.filter(owner=user).exclude(state="deleted")


@administrator
@require_POST
def delete_thread(request, goal_id):
    with transaction.atomic():
        goal = get_object_or_404(
            visible_goals(request.user).select_for_update(), id=goal_id, is_chat=True
        )
        goal.state, goal.daily, goal.next_run_at = "deleted", False, None
        goal.prompt, goal.title = "", _("Deleted conversation")
        goal.save(update_fields=["state", "daily", "next_run_at", "prompt", "title"])
        run_ids = list(
            goal.runs.filter(status__in=("queued", "running")).values_list(
                "id", flat=True
            )
        )
        AgentRun.objects.filter(id__in=run_ids).update(
            cancel_requested=True,
            token_digest="",
            status="cancelled",
            finished_at=timezone.now(),
        )
        import_targets = list(
            goal.runs.filter(purpose="package_import")
            .values_list("result__package_import_target", flat=True)
            .distinct()
        )
        for code in import_targets:
            if code:
                latest_import_run_id.dirty(goal.owner_id, code)
        goal.runs.update(prompt="", stream={}, error="", result={})
        AgentEvent.objects.filter(run__goal=goal).delete()
        AgentToolCall.objects.filter(run__goal=goal).delete()
        history = Path(settings.AGENT_STATE_ROOT).resolve() / ("g" + str(goal.id))
        # Runtime session exports take this same goal lock, so a stopped run
        # cannot recreate the session after this removal.
        if history.exists():
            shutil.rmtree(history)
        transaction.on_commit(lambda: publish_statuses(run_ids))
        # Keep deletion retryable if storage or the worker is temporarily down.
        dirty_path(goal.id).write_text("deleted")
        transaction.on_commit(lambda: queue_workspace_purge(goal.id))
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({"deleted": True, "url": reverse("agent:index")})
    return redirect("agent:index")


@administrator
@require_http_methods(["GET", "POST"])
def approve_judging_budget(request, goal_id):
    goal = get_object_or_404(visible_goals(request.user), pk=goal_id)
    form = JudgingBudgetApprovalForm(
        request.POST if request.method == "POST" else None,
        initial={
            name: request.GET.get(name) for name in ("code", "time_limit", "case_count")
        },
    )
    if request.method == "POST" and form.is_valid():
        run = goal.runs.order_by("-created_at").first()
        if run is None:
            raise Http404
        total = form.cleaned_data["time_limit"] * form.cleaned_data["case_count"]
        AgentEvent.objects.create(
            run=run,
            kind=APPROVAL_KIND,
            message_key=form.cleaned_data["code"],
            content=json.dumps(
                {
                    **form.cleaned_data,
                    "total_seconds": total,
                    "approved_by": request.user.id,
                }
            ),
        )
        messages.success(
            request, _("Higher judging budget approved. Ask the agent to continue.")
        )
        return redirect("agent:chat" if goal.is_chat else "agent:goal", goal.id)
    return render(
        request,
        "agent/judging_budget.html",
        {
            "title": _("Approve a higher judging budget"),
            "goal": goal,
            "form": form,
            "default_limit": settings.DMOJ_PROBLEM_MAX_TOTAL_TIME_LIMIT,
            "budget_description": _(
                "Default judging budget: %(limit)s seconds per problem (time limit × number of test cases)."
            )
            % {"limit": settings.DMOJ_PROBLEM_MAX_TOTAL_TIME_LIMIT},
        },
        status=400 if request.method == "POST" else 200,
    )


def chat_context(request, goal=None, form=None):
    runs = list(goal.runs.order_by("-created_at")[:30]) if goal else []
    events = list(
        AgentEvent.objects.filter(run_id__in=[run.id for run in runs]).order_by("-id")[
            :1500
        ]
    )
    by_run = {run.id: [] for run in runs}
    for event in reversed(events):
        by_run[event.run_id].append(event)
    by_attachment = {run.id: [] for run in runs}
    for attachment in AgentAttachment.objects.filter(run_id__in=list(by_attachment)):
        by_attachment[attachment.run_id].append(attachment)
    turns = [
        {
            "run": run,
            "events": by_run[run.id],
            "timeline": activity_timeline(
                [serialize_event(event) for event in by_run[run.id]], run.status
            ),
            "attachments": by_attachment[run.id],
        }
        for run in reversed(runs)
    ]
    latest = runs[0] if runs else None
    return {
        "title": _("Agent chat"),
        "threads": thread_list(request.user),
        "goal": goal,
        "turns": turns,
        "latest": latest,
        "active_run": (
            latest if latest and latest.status in ("queued", "running") else None
        ),
        "settings_form": form
        or (ThreadSettingsForm(instance=goal) if goal else NewThreadForm()),
        "drafts": list(goal.drafts.order_by("-id")) if goal else [],
        "enabled": settings.AGENT_ENABLED,
        "realtime_enabled": realtime_enabled(),
        "older_turns": bool(goal and len(runs) == 30),
        "attachment_retention_days": settings.AGENT_ATTACHMENT_RETENTION_DAYS,
    }


@administrator
def index(request):
    return render(request, "agent/chat.html", chat_context(request))


@administrator
def drafts(request):
    rows = AgentDraft.objects.filter(goal__owner=request.user).select_related("goal")
    kind = request.GET.get("kind", "")
    query = request.GET.get("q", "").strip()[:150]
    goal_id = request.GET.get("goal", "")
    if goal_id:
        try:
            goal_id = str(int_arg({"goal": goal_id}, "goal", 0, 1, 2147483647))
        except ValueError:
            raise Http404
        goal = get_object_or_404(AgentGoal, id=goal_id, owner=request.user)
        rows = rows.filter(goal=goal)
    if kind in ("problem", "contest", "post"):
        rows = rows.filter(kind=kind)
    else:
        kind = ""
    if query:
        rows = rows.filter(key__icontains=query)
    page = Paginator(rows.order_by("-id").defer("goal__prompt"), 30).get_page(
        request.GET.get("page")
    )
    # Titles are part of the saved package; no related-object query per card.
    items = [
        {
            "draft": row,
            "title": row.package.get("name") or row.package.get("title") or row.key,
        }
        for row in page
    ]
    return render(
        request,
        "agent/draft_list.html",
        {
            "title": _("Agent drafts"),
            "items": items,
            "page": page,
            "kind": kind,
            "query": query,
            "goal_id": goal_id,
            "page_label": _("Page %(number)s of %(total)s")
            % {"number": page.number, "total": page.paginator.num_pages},
            "goals": visible_goals(request.user).only("id", "title").order_by("-id"),
        },
    )


@administrator
def chat_detail(request, goal_id):
    goal = get_object_or_404(visible_goals(request.user), id=goal_id)
    return render(request, "agent/chat.html", chat_context(request, goal))


@administrator
@require_POST
def new_thread(request):
    data = request.POST.copy()
    if not data.get("message", "").strip() and (request.FILES or data.get("my_file")):
        data["message"] = _(
            "Inspect the attached files and create private problem drafts from them."
        )
    form = NewThreadForm(data)
    prepared = []
    if form.is_valid():
        try:
            prepared = prepare_attachments(request)
            with transaction.atomic():
                goal = form.save(commit=False)
                goal.owner = request.user
                goal.is_chat = True
                goal.prompt = form.cleaned_data["message"]
                goal.title = form.cleaned_data["title"] or goal.prompt[:70]
                goal.save()
                if not form.cleaned_data["title"]:
                    transaction.on_commit(
                        lambda: queue_thread_title(goal.id, goal.title)
                    )
                run = queue_run(goal.id, goal.prompt)
                save_attachments(goal, run, prepared)
            if request.headers.get("Accept") == "application/json":
                return JsonResponse(
                    {
                        "url": reverse("agent:chat", args=[goal.id]),
                        "html": render_to_string(
                            "agent/chat.html",
                            chat_context(request, goal),
                            request=request,
                        ),
                    },
                    status=201,
                )
            return redirect("agent:chat", goal_id=goal.id)
        except ValueError as exc:
            discard_prepared(prepared)
            form.add_error(None, str(exc))
    if request.headers.get("Accept") == "application/json":
        return JsonResponse(
            {
                "error": _("Please check the conversation settings."),
                "fields": form.errors.get_json_data(),
            },
            status=400,
        )
    return render(
        request, "agent/chat.html", chat_context(request, form=form), status=400
    )


@administrator
@require_POST
@transaction.atomic
def thread_settings(request, goal_id):
    goal = get_object_or_404(
        visible_goals(request.user).select_for_update(), id=goal_id
    )
    form = ThreadSettingsForm(request.POST, instance=goal)
    if form.is_valid():
        form.save()
        if request.headers.get("Accept") == "application/json":
            return JsonResponse(
                {
                    "saved": True,
                    "title": goal.title,
                    "model": goal.model,
                    "review_model": goal.review_model,
                }
            )
        messages.success(request, _("Conversation settings saved."))
        return redirect("agent:chat", goal_id=goal.id)
    if request.headers.get("Accept") == "application/json":
        return JsonResponse(
            {
                "error": _("Please check the conversation settings."),
                "fields": form.errors.get_json_data(),
            },
            status=400,
        )
    return render(
        request, "agent/chat.html", chat_context(request, goal, form), status=400
    )


@require_POST
def chat_send(request, goal_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": _("Please log in.")}, status=401)
    if not request.user.is_superuser:
        return JsonResponse({"error": _("Permission denied.")}, status=403)
    goal = get_object_or_404(visible_goals(request.user), id=goal_id)
    message = request.POST.get("message", "").strip()
    if not message and (request.FILES or request.POST.get("my_file")):
        message = _(
            "Inspect the attached files and create private problem drafts from them."
        )
    if not message:
        return JsonResponse({"error": _("Write a message first.")}, status=400)
    prepared = []
    try:
        prepared = prepare_attachments(request)
        with transaction.atomic():
            run = queue_run(goal.id, message)
            save_attachments(goal, run, prepared)
    except ValueError as exc:
        discard_prepared(prepared)
        return JsonResponse({"error": str(exc)}, status=409)
    return JsonResponse(
        {
            "id": str(run.id),
            "status": run.status,
            "status_label": run.get_status_display(),
            "model": run.model,
            "prompt": run.prompt,
            "attachments": [attachment_data(item) for item in prepared],
            "events_url": reverse("agent:events", args=[run.id]),
            "cancel_url": reverse("agent:cancel", args=[run.id]),
        },
        status=201,
    )


@administrator
def attachment_download(request, attachment_id):
    attachment = get_object_or_404(
        AgentAttachment,
        id=attachment_id,
        goal__owner=request.user,
        goal__state__in=("active", "paused", "complete"),
        expired_at__isnull=True,
    )
    path = attachment_path(attachment.id)
    if not path.is_file():
        raise Http404
    response = FileResponse(
        path.open("rb"),
        content_type=attachment.mime_type,
        as_attachment=attachment.kind != "image",
        filename=attachment.name,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def my_files(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": _("Please log in.")}, status=401)
    if not request.user.is_superuser:
        return JsonResponse({"error": _("Permission denied.")}, status=403)
    extensions = (".zip", ".png", ".jpg", ".jpeg", ".webp", ".gif")
    return JsonResponse(
        {
            "files": [
                {"name": item["name"], "size": item["size"]}
                for item in get_user_files(request.user.username)
                if item["name"].lower().endswith(extensions)
            ]
        }
    )


@administrator
def schedules(request):
    form = GoalForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        goal = form.save(commit=False)
        goal.owner = request.user
        if goal.daily:
            goal.next_run_at = next_daily(goal)
        goal.save()
        return redirect("agent:goal", goal_id=goal.id)
    return render(
        request,
        "agent/index.html",
        {
            "title": _("Agent schedules"),
            "form": form,
            "goals": visible_goals(request.user)
            .filter(is_chat=False)
            .select_related("organization"),
            "enabled": settings.AGENT_ENABLED,
        },
    )


@administrator
def goal_detail(request, goal_id, form=None):
    goal = get_object_or_404(visible_goals(request.user), id=goal_id)
    runs = list(goal.runs.order_by("-created_at")[:20])
    latest = runs[0] if runs else None
    selected_run = request.GET.get("run")
    if selected_run:
        try:
            selected_run = uuid.UUID(selected_run)
        except ValueError:
            raise Http404
        latest = get_object_or_404(AgentRun, id=selected_run, goal=goal)
    return render(
        request,
        "agent/goal.html",
        {
            "title": goal.title,
            "goal": goal,
            "form": form or GoalForm(instance=goal),
            "runs": runs,
            "latest": latest,
            "events": (
                list(reversed(list(latest.events.order_by("-id")[:500])))
                if latest
                else []
            ),
            "drafts": goal.drafts.order_by("-id"),
            "enabled": settings.AGENT_ENABLED,
        },
    )


@administrator
@require_POST
@transaction.atomic
def goal_action(request, goal_id):
    goal = get_object_or_404(
        AgentGoal.objects.select_for_update(), id=goal_id, owner=request.user
    )
    action = request.POST.get("action")
    if goal.state == "deleted" and action != "accept":
        raise Http404
    if action == "save":
        form = GoalForm(request.POST, instance=goal)
        if form.is_valid():
            goal = form.save(commit=False)
            goal.next_run_at = next_daily(goal) if goal.daily else None
            goal.save()
        else:
            messages.error(request, _("Please check the goal settings."))
            response = goal_detail(request, goal_id, form=form)
            response.status_code = 400
            return response
    elif action in ("paused", "active", "complete"):
        goal.state = action
        goal.next_run_at = (
            next_daily(goal) if goal.daily and action == "active" else None
        )
        goal.save(update_fields=["state", "next_run_at"])
    elif action == "accept":
        draft = get_object_or_404(
            AgentDraft, id=request.POST.get("draft_id"), goal=goal
        )
        try:
            accept_draft(draft)
        except ValueError as exc:
            messages.error(
                request,
                _("Unable to accept the draft: %(reason)s") % {"reason": str(exc)},
            )
    elif action == "contest":
        try:
            select_contest(
                goal.id,
                {
                    "key": request.POST.get("key"),
                    "name": request.POST.get("name"),
                    "description": request.POST.get("description", ""),
                    "problems": request.POST.getlist("problems"),
                    "start": request.POST.get("start"),
                    "end": request.POST.get("end"),
                },
            )
            messages.success(request, _("Private contest created."))
        except (ValueError, TypeError) as exc:
            messages.error(
                request,
                _("Unable to create the contest: %(reason)s") % {"reason": str(exc)},
            )
    elif action == "run":
        try:
            queue_run(goal.id, request.POST.get("message", "").strip())
        except ValueError as exc:
            messages.error(
                request,
                _("Unable to start the agent: %(reason)s") % {"reason": str(exc)},
            )
    else:
        raise PermissionDenied
    if request.POST.get("return_to") == "drafts" or goal.state == "deleted":
        return redirect("agent:drafts")
    return redirect(
        "agent:chat" if request.POST.get("return_to") == "chat" else "agent:goal",
        goal_id=goal.id,
    )


def api_run(request, run_id):
    if not request.user.is_authenticated:
        return None, JsonResponse({"error": _("Please log in.")}, status=401)
    if not request.user.is_superuser:
        return None, JsonResponse({"error": _("Permission denied.")}, status=403)
    return (
        get_object_or_404(
            AgentRun.objects.exclude(goal__state="deleted"),
            id=run_id,
            goal__owner=request.user,
        ),
        None,
    )


def run_events(request, run_id):
    run, error = api_run(request, run_id)
    if error is not None:
        return error
    try:
        after = max(0, int(request.GET.get("after", "0")))
    except ValueError:
        return JsonResponse({"error": _("Invalid event cursor.")}, status=400)
    event_rows = list(
        run.events.filter(id__gt=after).values("id", "kind", "content", "message_key")[
            :100
        ]
    )
    # Read events before refreshing the stream: if a final event commits during
    # these reads it will be recovered on the next request, without a stale
    # partial snapshot resurrecting a finalized message.
    run.refresh_from_db()
    return JsonResponse(
        {
            **run_snapshot(run),
            "events": [serialize_event(event) for event in event_rows],
            **(
                {
                    "attachments": [
                        attachment_data(item) for item in run.attachments.all()
                    ]
                }
                if after == 0
                else {}
            ),
        }
    )


@require_GET
def event_grant(request, goal_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": _("Please log in.")}, status=401)
    if not request.user.is_superuser:
        return JsonResponse({"error": _("Permission denied.")}, status=403)
    goal = get_object_or_404(visible_goals(request.user), id=goal_id)
    payload = {"enabled": realtime_enabled()}
    if payload["enabled"]:
        payload.update(create_grant(request.user.id, goal.id))
        payload["url"] = (
            getattr(
                settings,
                "EVENT_DAEMON_PUBLIC_URL_SSL",
                settings.EVENT_DAEMON_PUBLIC_URL,
            )
            if request.is_secure()
            else settings.EVENT_DAEMON_PUBLIC_URL
        )
    response = JsonResponse(payload)
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def cancel_run(request, run_id):
    run, error = api_run(request, run_id)
    if error is not None:
        return error
    AgentRun.objects.filter(id=run.id, status__in=("queued", "running")).update(
        cancel_requested=True, token_digest=""
    )
    if run.status == "queued":
        AgentRun.objects.filter(id=run.id, status="queued").update(
            status="cancelled", finished_at=timezone.now()
        )
    publish_statuses([run.id])
    if request.headers.get("Accept") == "application/json":
        return JsonResponse({"cancel_requested": True})
    return redirect(
        "agent:chat" if request.POST.get("return_to") == "chat" else "agent:goal",
        goal_id=run.goal_id,
    )


@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="60/m")
def problem_search_api(request):
    return handle_problem_search(request)


@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate=settings.RL_SEMANTIC_SEARCH)
def semantic_search_api(request):
    return handle_problem_search(request, semantic=True)


def handle_problem_search(request, semantic=False):
    if not request.user.is_authenticated:
        return JsonResponse({"error": _("Please log in.")}, status=401)
    if not request.user.is_superuser:
        return JsonResponse({"error": _("Permission denied.")}, status=403)
    try:
        if request.method == "POST" and request.content_type == "application/json":
            if len(request.body) > 16000:
                return JsonResponse(
                    {"error": _("Search request is too large")}, status=413
                )
            args = json.loads(request.body)
            if not isinstance(args, dict):
                raise ValueError(_("Invalid search request"))
        else:
            args = (request.POST if request.method == "POST" else request.GET).dict()
        if "q" in args and "query" not in args:
            args["query"] = args.pop("q")
        goal_id = args.pop("goal_id", None)
        if goal_id is not None:
            try:
                goal_id = int_arg({"goal_id": goal_id}, "goal_id", 0, 1, 2147483647)
            except ValueError:
                raise ValueError(_("Invalid goal ID"))
            get_object_or_404(AgentGoal, id=goal_id, owner=request.user)
        result = (
            semantic_search(args, goal_id, owner_id=request.user.id)
            if semantic
            else search_problems(args, goal_id, owner_id=request.user.id)
        )
        return JsonResponse(result)
    except Http404:
        return JsonResponse({"error": _("Goal not found")}, status=404)
    except (ValueError, TypeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except SemanticSearchUnavailable:
        return JsonResponse(
            {
                "available": False,
                "error": _(
                    "Semantic search is unavailable. Use regular problem search or check the embedding service and index."
                ),
                "results": [],
            },
            status=503,
        )
    except Exception:
        logger.exception("Agent problem search failed")
        return JsonResponse(
            {"error": _("Problem search failed. Please try again later.")}, status=500
        )
