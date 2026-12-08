import difflib
import logging
import math
import uuid
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Avg, Count, Exists, OuterRef, Prefetch, Q, Subquery, Sum
from django.http import (
    Http404,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, get_language
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView, View

from registration.models import RegistrationProfile

from chat_box.models import (
    ChatModerationLog,
    Room,
    RoomModerationLog,
    RoomMute,
    UserRoom,
)
from chat_box.utils import encrypt_channel
from chat_box.services.moderation import hide_message as hide_room_message
from chat_box.views import hide_lobby_message, site_mute_chat_user
from judge import event_poster as event
from judge.blog_composer.cache import get_session
from judge.judgeapi import bridge_status
from judge.ml.problem_duplicates import (
    DuplicateProblemMergePending,
    DuplicateProblemReportOptions,
    DuplicateProblemReportRefreshPending,
    create_pending_duplicate_problem_merge,
    get_cached_duplicate_problem_candidates,
    get_done_duplicate_problem_merges,
    get_duplicate_problem_merge_history,
    get_duplicate_problem_report_refresh_state,
    get_pending_duplicate_problem_merges,
    mark_duplicate_candidate_false_positive,
    schedule_duplicate_problem_report_refresh,
)
from judge.ml.semantic_search import (
    SemanticSearchUnavailable,
)
from judge.moderation_status import MuseStatus
from judge.moderation_visibility import set_moderated_visibility
from judge.models import (
    AIUsageLog,
    BlogPost,
    CommentModerationLog,
    Contest,
    ContestProblem,
    ContestPublicRequest,
    ContestReviewRun,
    CourseContest,
    Organization,
    Problem,
    ProblemTranslation,
    ProblemType,
    Profile,
    ProfileModerationCase,
    RequestMetric,
    Submission,
    get_comment_context_details,
    hide_comment_for_moderation,
    mute_comment_author,
)
from judge.models.notification import Notification, NotificationCategory
from judge.models.problem import get_distinct_problem_points
from judge.models.public_request import PublicRequest
from judge.models.problem_review import ProblemReviewRun
from judge.models.profile import (
    dirty_profile_public_identity_for_user,
    get_profile_public_identity,
    invalidate_top_users_on_commit,
)
from judge.auto_review.verdict import batched_verdicts, verdict_for_run
from judge.auto_review.publication import (
    decide_publication,
    publication_decision_token,
    submit_publication,
    withdraw_publication,
)
from judge.auto_review import workflow
from judge.tasks import rescore_problem
from judge.tasks.llm import improve_markdown_task, tag_problem_task
from judge.tasks.profile_moderation import queue_profile_moderation_case
from judge.utils.diggpaginator import DiggPaginator
from judge.utils.problem_equivalence import (
    ProblemEquivalenceError,
    ProblemEquivalenceVerifier,
)
from judge.utils.problem_merge import ProblemMerge
from judge.utils.public_visibility import is_site_public, site_public_contest_q
from judge.utils.strings import safe_float_or_none
from llm_service.config import CHATBOT_SUPPORTED_MODELS, DEFAULT_BOT_NAME

logger = logging.getLogger(__name__)


class InternalView(object):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if request.user.is_superuser:
            return super(InternalView, self).dispatch(request, *args, **kwargs)
        return HttpResponseForbidden()

    def get(self, request, *args, **kwargs):
        if request.user.is_superuser:
            return super(InternalView, self).get(request, *args, **kwargs)
        return HttpResponseForbidden()


class InternalProblemDuplicates(InternalView, TemplateView):
    title = _("Duplicate Problems")
    template_name = "internal/problem_duplicates.html"

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, "USE_ML", False):
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "false_positive":
            source_code = request.POST.get("source")
            target_code = request.POST.get("target")
            updated = mark_duplicate_candidate_false_positive(
                source_code,
                target_code,
                user=request.user,
            )
            if updated:
                messages.success(
                    request,
                    _("Marked %(source)s and %(target)s as not duplicated.")
                    % {"source": source_code, "target": target_code},
                )
            else:
                messages.warning(
                    request,
                    _(
                        "No open duplicate candidate was found for %(source)s and %(target)s."
                    )
                    % {"source": source_code, "target": target_code},
                )
            return redirect("internal_problem_duplicates")

        options = self._options_from_request(request.POST)
        try:
            schedule_duplicate_problem_report_refresh(
                options, requested_by=request.user
            )
        except SemanticSearchUnavailable as exc:
            messages.error(request, str(exc))
        except DuplicateProblemReportRefreshPending:
            messages.error(request, _("A duplicate report refresh is already pending."))
        else:
            messages.success(request, _("Duplicate report refresh queued."))
        return redirect("internal_problem_duplicates")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        options = self._options_from_request(self.request.GET)
        current_tab = self.request.GET.get("tab", "report")
        candidates = get_cached_duplicate_problem_candidates(options)
        refresh_state = get_duplicate_problem_report_refresh_state()
        error = None
        if not getattr(settings, "USE_ML", False):
            error = _("USE_ML is disabled")
        context["page_type"] = "problem_duplicates"
        context["title"] = self.title
        context["current_tab"] = current_tab
        context["candidates"] = candidates or []
        context["has_cached_report"] = candidates is not None
        context["merge_history"] = get_duplicate_problem_merge_history()
        context["pending_merges"] = get_pending_duplicate_problem_merges()
        context["done_merges"] = get_done_duplicate_problem_merges()
        context["refresh_state"] = refresh_state
        context["refresh_pending"] = refresh_state.get("status") == "PENDING"
        context["error"] = error
        context["min_score"] = options.min_score
        context["limit"] = options.limit
        context["neighbors"] = options.neighbors
        return context

    def _options_from_request(self, params):
        return DuplicateProblemReportOptions(
            min_score=self._safe_float(params.get("min_score"), 0.97, 0.5, 1.0),
            limit=self._safe_int(params.get("limit"), 100, 1, 500),
            neighbors=self._safe_int(params.get("neighbors"), 10, 1, 50),
        )

    def _safe_int(self, value, default, min_value, max_value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = default
        return max(min_value, min(value, max_value))

    def _safe_float(self, value, default, min_value, max_value):
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = default
        return max(min_value, min(value, max_value))


class InternalProblemDuplicateDetail(InternalView, TemplateView):
    title = _("Duplicate Problem Review")
    template_name = "internal/problem_duplicate_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        source, target = self._get_merge_pair()
        verification_ids = self._verification_ids_from_request()
        context["page_type"] = "problem_duplicates"
        context["title"] = self.title
        context["source"] = source
        context["target"] = target
        context["is_reverse_merge_direction"] = source.id < target.id
        context["swap_merge_url"] = self._swap_merge_url(source, target)
        context["merge_report"] = self._merge_dry_run(source, target)
        context["statement_diff"] = self._statement_diff(source, target)
        context["source_ac_submissions"] = self._accepted_submissions(source)
        context["target_ac_submissions"] = self._accepted_submissions(target)
        context["verification_submissions"] = self._verification_submissions(
            verification_ids
        )
        context["verification_ids"] = ",".join(map(str, verification_ids))
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        source, target = self._get_merge_pair()
        if action == "verify":
            return self._post_verify(request, source, target)
        if action == "merge":
            return self._post_merge(request, source, target)
        if action == "false_positive":
            return self._post_false_positive(request, source, target)
        raise Http404()

    def _get_merge_pair(self):
        source_code = self.request.GET.get("source") or self.request.POST.get("source")
        target_code = self.request.GET.get("target") or self.request.POST.get("target")
        if not source_code or not target_code:
            raise Http404()
        try:
            first = Problem.objects.get(code=source_code)
            second = Problem.objects.get(code=target_code)
        except Problem.DoesNotExist as exc:
            raise Http404() from exc
        if first.id == second.id:
            raise Http404()
        larger, smaller = (first, second) if first.id > second.id else (second, first)
        if self._is_reverse_direction():
            return smaller, larger
        return larger, smaller

    def _merge_dry_run(self, source, target):
        try:
            return ProblemMerge(
                source.code,
                target.code,
                force=source.id < target.id,
            ).run()
        except Exception as exc:
            logger.warning(
                "Failed to build duplicate merge dry-run for %s -> %s: %s",
                source.code,
                target.code,
                exc,
                exc_info=True,
            )
            return {"error": str(exc)}

    def _is_reverse_direction(self):
        return (
            self.request.GET.get("direction") == "reverse"
            or self.request.POST.get("direction") == "reverse"
        )

    def _swap_merge_url(self, source, target):
        url = "%s?source=%s&target=%s" % (
            reverse("internal_problem_duplicate_detail"),
            source.code,
            target.code,
        )
        if source.id > target.id:
            url += "&direction=reverse"
        return url

    def _statement_diff(self, source, target):
        source_text = source.description or ""
        target_text = target.description or ""
        diff_lines = list(
            difflib.unified_diff(
                target_text.splitlines(),
                source_text.splitlines(),
                lineterm="",
                n=2,
            )
        )
        return {
            "old": target_text,
            "new": source_text,
            "diff_lines": [
                line
                for line in diff_lines
                if not line.startswith("---") and not line.startswith("+++")
            ],
        }

    def _accepted_submissions(self, problem, limit=10):
        return (
            Submission.objects.filter(
                problem=problem,
                status="D",
                result="AC",
                source__isnull=False,
            )
            .select_related("user__user", "language", "source")
            .order_by("-case_points", "-points", "-date", "-id")[:limit]
        )

    def _verification_ids_from_request(self):
        raw_ids = self.request.GET.get("verification_ids", "")
        ids = []
        for raw_id in raw_ids.split(","):
            try:
                ids.append(int(raw_id))
            except ValueError:
                continue
        return ids[:20]

    def _verification_submissions(self, ids):
        if not ids:
            return []
        submissions = Submission.objects.filter(id__in=ids).select_related(
            "problem", "user__user", "language"
        )
        submission_map = {submission.id: submission for submission in submissions}
        return [
            submission_map[submission_id]
            for submission_id in ids
            if submission_id in submission_map
        ]

    def _post_verify(self, request, source, target):
        verify_source_code = request.POST.get("verify_source")
        verify_target_code = request.POST.get("verify_target")
        count = self._safe_int(request.POST.get("count"), 3, 1, 5)
        try:
            verify_source = Problem.objects.get(code=verify_source_code)
            verify_target = Problem.objects.get(code=verify_target_code)
        except Problem.DoesNotExist:
            messages.error(request, _("Problem not found."))
            return self._redirect_to_detail(source, target)

        submissions = self._accepted_submissions(verify_source, limit=count)
        if not submissions:
            messages.error(
                request,
                _("No accepted source submissions with stored source code were found."),
            )
            return self._redirect_to_detail(source, target)

        verification_ids = []
        for submission in submissions:
            try:
                report = ProblemEquivalenceVerifier(
                    verify_source.code,
                    verify_target.code,
                    source_submission_id=submission.id,
                    apply=True,
                ).run()
            except ProblemEquivalenceError as exc:
                messages.error(request, str(exc))
                continue
            verification_ids.append(report["verification_submission_id"])

        if verification_ids:
            messages.success(
                request,
                _("Queued %(count)s verification submissions.")
                % {"count": len(verification_ids)},
            )
        return self._redirect_to_detail(source, target, verification_ids)

    def _post_merge(self, request, source, target):
        if request.POST.get("confirm") != "MERGE":
            messages.error(request, _("Type MERGE to confirm the merge."))
            return self._redirect_to_detail(source, target)

        task_id = str(uuid.uuid4())
        try:
            merge = create_pending_duplicate_problem_merge(
                source,
                target,
                user=request.user,
                task_id=task_id,
                force=source.id < target.id,
            )
        except DuplicateProblemMergePending:
            messages.error(request, _("A merge for these problems is already pending."))
            return redirect(
                "%s?tab=pending_merges" % reverse("internal_problem_duplicates")
            )

        from judge.tasks.semantic_search import merge_duplicate_problem

        merge_duplicate_problem.apply_async((merge.id,), task_id=task_id)
        messages.success(
            request,
            _("Merge queued for %(source)s into %(target)s.")
            % {"source": source.code, "target": target.code},
        )
        return redirect("internal_problem_duplicates")

    def _post_false_positive(self, request, source, target):
        candidate_source, candidate_target = (
            (source, target) if source.id > target.id else (target, source)
        )
        mark_duplicate_candidate_false_positive(
            candidate_source.code,
            candidate_target.code,
            user=request.user,
        )
        messages.success(
            request,
            _("Marked %(source)s and %(target)s as not duplicated.")
            % {"source": candidate_source.code, "target": candidate_target.code},
        )
        return redirect("internal_problem_duplicates")

    def _redirect_to_detail(self, source, target, verification_ids=None):
        url = "%s?source=%s&target=%s" % (
            reverse("internal_problem_duplicate_detail"),
            source.code,
            target.code,
        )
        if source.id < target.id:
            url += "&direction=reverse"
        if verification_ids:
            url += "&verification_ids=%s" % ",".join(map(str, verification_ids))
        return redirect(url)

    def _safe_int(self, value, default, min_value, max_value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = default
        return max(min_value, min(value, max_value))


class InternalProblemDuplicateStatusApi(InternalView, View):
    def get(self, request, *args, **kwargs):
        ids = []
        for raw_id in request.GET.get("ids", "").split(","):
            try:
                ids.append(int(raw_id))
            except ValueError:
                continue
        submissions = Submission.objects.filter(id__in=ids).select_related(
            "problem", "language"
        )
        submission_map = {submission.id: submission for submission in submissions}
        results = []
        for submission_id in ids:
            submission = submission_map.get(submission_id)
            if not submission:
                continue
            results.append(
                {
                    "id": submission.id,
                    "problem": submission.problem.code,
                    "language": submission.language.key,
                    "status": submission.status,
                    "result": submission.result,
                    "points": submission.points,
                    "case_points": submission.case_points,
                    "case_total": submission.case_total,
                    "passed": submission.status == "D"
                    and submission.result == "AC"
                    and (
                        not submission.case_total
                        or submission.case_points == submission.case_total
                    ),
                }
            )
        return JsonResponse({"submissions": results})


class InternalAIUsage(InternalView, ListView):
    model = AIUsageLog
    title = _("AI Usage")
    template_name = "internal/ai_usage.html"
    paginate_by = 100
    context_object_name = "logs"
    system_user_filter_value = "__system__"

    window_options = (
        ("24h", _("Last 24 hours")),
        ("7d", _("Last 7 days")),
        ("30d", _("Last 30 days")),
        ("all", _("All time")),
    )
    group_options = (
        ("feature", _("Feature")),
        ("username", _("User")),
        ("bot_name", _("Bot")),
        ("status", _("Status")),
    )
    group_fields = {value for value, _label in group_options}
    group_filter_params = {
        "feature": "feature",
        "username": "username",
        "bot_name": "bot",
        "status": "status",
    }

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        return DiggPaginator(
            queryset,
            per_page,
            body=6,
            padding=2,
            margin=2,
            tail=2,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            **kwargs,
        )

    def get_window_queryset(self):
        queryset = AIUsageLog.objects.select_related("user")
        window = self.request.GET.get("window", "7d")
        if window == "24h":
            queryset = queryset.filter(time__gte=timezone.now() - timedelta(hours=24))
        elif window == "30d":
            queryset = queryset.filter(time__gte=timezone.now() - timedelta(days=30))
        elif window != "all":
            window = "7d"
            queryset = queryset.filter(time__gte=timezone.now() - timedelta(days=7))
        self.window = window
        return queryset

    def get_base_queryset(self):
        queryset = self.get_window_queryset()
        feature = self.request.GET.get("feature", "").strip()
        username = self.request.GET.get("username", "").strip()
        bot_name = self.request.GET.get("bot", "").strip()
        status = self.request.GET.get("status", "").strip()
        group = self.request.GET.get("group", "feature").strip()
        include_system = self.request.GET.get("include_system") == "1"
        if group not in self.group_fields:
            group = "feature"

        if feature:
            queryset = queryset.filter(feature=feature)
        if username == self.system_user_filter_value:
            queryset = queryset.filter(username="")
        elif username:
            queryset = queryset.filter(username=username)
        elif not include_system:
            queryset = queryset.exclude(username="")
        if bot_name:
            queryset = queryset.filter(bot_name=bot_name)
        if status:
            queryset = queryset.filter(status=status)

        self.filters = {
            "window": self.window,
            "feature": feature,
            "username": username,
            "bot": bot_name,
            "status": status,
            "group": group,
            "include_system": include_system,
            "window_options": self.window_options,
            "status_options": AIUsageLog.STATUS_CHOICES,
            "group_options": self.group_options,
        }
        return queryset

    def get_queryset(self):
        return self.get_base_queryset().order_by("-time")

    def query_with(self, **kwargs):
        params = self.request.GET.copy()
        params.pop("page", None)
        for key, value in kwargs.items():
            if value is None:
                params.pop(key, None)
            else:
                params[key] = value
        query_string = params.urlencode()
        return "?%s" % query_string if query_string else ""

    def get_summary_rows(self, queryset, *fields):
        return queryset.values(*fields).annotate(
            count=Count("id"),
            total_duration_ms=Sum("duration_ms"),
            avg_duration_ms=Avg("duration_ms"),
            input_chars=Sum("input_chars"),
            output_chars=Sum("output_chars"),
        )

    def get_filter_options(self):
        queryset = self.get_window_queryset()
        features = set(AIUsageLog.FEATURE_LABELS)
        features.update(
            queryset.exclude(feature="")
            .order_by()
            .values_list("feature", flat=True)
            .distinct()
        )
        bots = {DEFAULT_BOT_NAME}
        bots.update(model["id"] for model in CHATBOT_SUPPORTED_MODELS)
        for setting_name in (
            "POE_BOT_NAME",
            "POE_BOT_NAME_TAGGING",
            "POE_BOT_NAME_MARKDOWN",
            "POE_BOT_NAME_SOLUTION",
            "POE_BOT_NAME_CHATBOT",
            "POE_BOT_NAME_REVIEW",
            "POE_BOT_NAME_MODERATION",
            "MAGAZINE_LLM_BOT",
        ):
            bot_name = getattr(settings, setting_name, None)
            if bot_name:
                bots.add(bot_name)
        bots.update(
            queryset.exclude(bot_name="")
            .order_by()
            .values_list("bot_name", flat=True)
            .distinct()
        )
        return {
            "features": [
                (feature, AIUsageLog.get_feature_label(feature))
                for feature in sorted(features)
            ],
            "users": list(
                queryset.exclude(username="")
                .order_by("username")
                .values_list("username", flat=True)
                .distinct()
            ),
            "has_system_usage": queryset.filter(username="").exists(),
            "bots": sorted(bots),
        }

    def format_group_rows(self, rows, group):
        status_labels = dict(AIUsageLog.STATUS_CHOICES)
        formatted = []
        for row in rows:
            value = row[group] or ""
            if group == "status":
                label = status_labels.get(value, value)
            elif group == "feature":
                label = AIUsageLog.get_feature_label(value)
            else:
                label = value
            input_chars = row["input_chars"] or 0
            output_chars = row["output_chars"] or 0
            row.update(
                {
                    "value": value,
                    "label": label,
                    "filter_value": (
                        self.system_user_filter_value
                        if group == "username" and not value
                        else value
                    ),
                    "input_tokens": AIUsageLog.estimate_tokens(input_chars),
                    "output_tokens": AIUsageLog.estimate_tokens(output_chars),
                }
            )
            formatted.append(row)
        return formatted

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        queryset = self.get_base_queryset()
        total_count = queryset.count()
        success_count = queryset.filter(status=AIUsageLog.STATUS_SUCCESS).count()
        total_duration = queryset.aggregate(total=Sum("duration_ms"))["total"] or 0
        context["page_type"] = "ai_usage"
        context["title"] = self.title
        context["filters"] = self.filters
        context["filter_options"] = self.get_filter_options()
        context["clear_filters_url"] = self.request.path
        context["group_field"] = self.filters["group"]
        context["group_title"] = dict(self.group_options)[self.filters["group"]]
        context["group_heading"] = _("By %(field)s") % {"field": context["group_title"]}
        context["group_query"] = lambda field, value: self.query_with(
            **{self.group_filter_params[field]: value}
        )
        page_params = self.request.GET.copy()
        page_params.pop("page", None)
        page_query = page_params.urlencode()
        context["page_prefix"] = "?%spage=" % (
            ("%s&" % page_query) if page_query else ""
        )
        context["first_page_href"] = (
            "?%s" % page_query if page_query else self.request.path
        )
        context["overview"] = {
            "count": total_count,
            "success_count": success_count,
            "error_count": total_count - success_count,
            "success_rate": success_count / total_count * 100 if total_count else None,
            "total_duration_ms": total_duration,
            "avg_duration_ms": total_duration / total_count if total_count else None,
            "estimated_input_tokens": AIUsageLog.estimate_tokens(
                queryset.aggregate(total=Sum("input_chars"))["total"] or 0
            ),
            "estimated_output_tokens": AIUsageLog.estimate_tokens(
                queryset.aggregate(total=Sum("output_chars"))["total"] or 0
            ),
        }
        rows = self.get_summary_rows(queryset, self.filters["group"]).order_by(
            "-count"
        )[:100]
        context["group_rows"] = self.format_group_rows(rows, self.filters["group"])
        return context


class InternalBridgeStatus(InternalView, TemplateView):
    title = _("Bridge Status")
    template_name = "internal/bridge_status.html"
    queue_limit = 100

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "bridge_status"
        context["title"] = self.title
        context["bridge_error"] = None
        context["status"] = {}

        try:
            status = bridge_status(detail=True, include_problems=False)
            if status.get("name") != "bridge-status":
                raise ValueError(_("Malformed bridge status response."))
        except Exception as exc:
            logger.warning("Failed to load bridge status: %s", exc, exc_info=True)
            context["bridge_error"] = _("Bridge status is unavailable: %(error)s") % {
                "error": str(exc),
            }
            return context

        judges = []
        for judge in status.get("judges-detail", []):
            judge = dict(judge)
            judge.pop("problems", None)
            judge["load-display"] = self._format_number(judge.get("load"))
            judge["latency-display"] = self._format_number(judge.get("latency"))
            judge["address-display"] = self._format_address(judge.get("address"))
            judge["client-address-display"] = self._format_address(
                judge.get("client-address")
            )
            if judge["client-address-display"] == judge["address-display"]:
                judge["client-address-display"] = None
            judges.append(judge)

        queue = status.get("queue", [])
        displayed_queue = queue[: self.queue_limit]
        active_submissions = status.get("active-submissions-detail", [])
        running_users = status.get("running-users", [])
        user_display = self._profile_user_display(
            running_users,
            active_submissions,
            displayed_queue,
        )

        context["status"] = status
        context["queue"] = self._with_user_display(displayed_queue, user_display)
        context["queue_total"] = len(queue)
        context["queue_limit"] = self.queue_limit
        active_submissions = self._with_user_display(
            active_submissions,
            user_display,
        )
        submission_user_display = {
            item["submission-id"]: item["user-username"] for item in active_submissions
        }
        for judge in judges:
            judge["current-submission-user-username"] = submission_user_display.get(
                judge.get("current-submission")
            )
        context["judges"] = judges
        context["active_submissions"] = active_submissions
        context["active_validations"] = status.get("active-validations-detail", [])
        context["running_users"] = [
            {
                "id": user_id,
                "display": user_display.get(user_id, "#%s" % user_id),
                "username": user_display.get(user_id),
            }
            for user_id in running_users
        ]
        return context

    def _profile_user_display(self, running_users, *item_groups):
        user_ids = {user_id for user_id in running_users if user_id is not None}
        for items in item_groups:
            for item in items:
                user_id = item.get("user-id")
                if user_id is not None:
                    user_ids.add(user_id)

        profiles = Profile.get_cached_instances(*sorted(user_ids))
        return {profile.id: profile.username for profile in profiles}

    def _with_user_display(self, items, user_display):
        enriched = []
        for item in items:
            item = dict(item)
            user_id = item.get("user-id")
            username = user_display.get(user_id)
            item["user-username"] = username
            item["user-display"] = (
                username or "#%s" % user_id if user_id is not None else None
            )
            enriched.append(item)
        return enriched

    def _format_number(self, value):
        if value is None:
            return None
        try:
            return ("%.3f" % float(value)).rstrip("0").rstrip(".")
        except (TypeError, ValueError):
            return value

    def _format_address(self, value):
        if value is None:
            return None
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return "%s:%s" % (value[0], value[1])
        if not isinstance(value, str):
            return value
        if value.startswith("[") and "]:" in value:
            host, port = value[1:].split("]:", 1)
            if ":" not in host:
                return "%s:%s" % (host, port)
        return value


class InternalProblemQueue(InternalView, ListView):
    model = Problem
    title = _("Publication Queue")
    template_name = "internal/problem_queue.html"
    paginate_by = 20
    context_object_name = "problems"

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        return DiggPaginator(
            queryset,
            per_page,
            body=6,
            padding=2,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            **kwargs,
        )

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(queryset, page_size)
        page_number = self.request.GET.get(self.page_kwarg, 1)
        # A queue action can remove the last row from the current page.
        page = paginator.get_page(
            paginator.num_pages if page_number == "last" else page_number
        )
        return paginator, page, page.object_list, page.has_other_pages()

    def setup_problem_filter(self, request):
        """Setup filter parameters similar to ProblemList.setup_problem_list"""
        self.search_query = None
        self.point_start = safe_float_or_none(request.GET.get("point_start"))
        self.point_end = safe_float_or_none(request.GET.get("point_end"))
        default_status = (
            PublicRequest.PENDING
            if self.current_tab == "request_public" and "problem_id" not in request.GET
            else ""
        )
        self.status_filter = request.GET.get("status", default_status)
        verdict = request.GET.get("verdict", "")
        self.verdict_filter = verdict if verdict in ("pass", "fail", "stale") else ""

    def get_queryset(self):
        self.current_tab = self.request.GET.get("tab", "public")
        if self.current_tab not in (
            "public",
            "request_public",
            "public_contests",
            "contest_requests",
        ):
            self.current_tab = "public"
        try:
            self.author_query = list(map(int, self.request.GET.getlist("authors")))
        except ValueError:
            self.author_query = []
        if self.is_contest_tab:
            return self._get_contest_queryset()

        self.setup_problem_filter(self.request)

        if self.current_tab == "request_public":
            return self._get_request_public_queryset()
        return self._get_public_queue_queryset()

    @property
    def is_contest_tab(self):
        return self.current_tab in ("public_contests", "contest_requests")

    def get_template_names(self):
        if self.is_contest_tab:
            return ["internal/contest_queue.html"]
        return super().get_template_names()

    def get_context_object_name(self, object_list):
        if self.is_contest_tab:
            return "contests"
        return super().get_context_object_name(object_list)

    @staticmethod
    def _pending_contests():
        return Contest.objects.filter(
            public_request__status=ContestPublicRequest.PENDING
        ).exclude(site_public_contest_q())

    def _get_contest_queryset(self):
        self.search_query = self.request.GET.get("search", "").strip()
        if self.current_tab == "contest_requests":
            self.status_filter = self.request.GET.get(
                "status", ContestPublicRequest.PENDING
            )
            if (
                self.status_filter not in dict(ContestPublicRequest.STATUS_CHOICES)
                and self.status_filter != "all"
            ):
                self.status_filter = ContestPublicRequest.PENDING
            queryset = (
                Contest.objects.filter(public_request__isnull=False)
                .select_related(
                    "public_request__requested_by__user",
                    "public_request__reviewed_by__user",
                    "public_request__review_run",
                )
                .order_by("public_request__updated_at", "pk")
            )
            if self.status_filter != "all":
                queryset = queryset.filter(public_request__status=self.status_filter)
            if self.status_filter == ContestPublicRequest.PENDING:
                queryset = queryset.exclude(site_public_contest_q())
        else:
            queryset = Contest.objects.filter(site_public_contest_q()).order_by(
                "-start_time", "-pk"
            )
        if self.search_query:
            queryset = queryset.filter(
                Q(key__icontains=self.search_query)
                | Q(name__icontains=self.search_query)
            )
        if self.author_query:
            queryset = queryset.filter(
                Exists(
                    Contest.authors.through.objects.filter(
                        contest_id=OuterRef("pk"), profile_id__in=self.author_query
                    )
                )
            )
        if self.current_tab == "contest_requests":
            if self.request.GET.get("verdict") in ("pass", "fail", "stale"):
                self.verdict_filter = self.request.GET["verdict"]
                verdicts = self._contest_review_verdicts(
                    queryset.select_related(None)
                    .select_related("public_request__review_run")
                    .only(
                        "public_request__review_run__status",
                        "public_request__review_run__readiness",
                        "public_request__review_run__current_stale",
                    )
                )
                queryset = queryset.filter(
                    pk__in=[
                        pk
                        for pk, verdict in verdicts.items()
                        if verdict == self.verdict_filter
                    ]
                )
            queryset = queryset.annotate(
                queue_site_public=site_public_contest_q(),
                queue_course_name=Subquery(
                    CourseContest.objects.filter(contest_id=OuterRef("pk")).values(
                        "course__name"
                    )[:1]
                ),
            )
        translated_name = ProblemTranslation.objects.filter(
            problem_id=OuterRef("problem_id"), language=self.request.LANGUAGE_CODE
        ).values("name")[:1]
        return queryset.prefetch_related(
            Prefetch(
                "authors",
                queryset=Profile.objects.select_related("user"),
                to_attr="queue_authors",
            ),
            Prefetch(
                "contest_problems",
                queryset=ContestProblem.objects.filter(problem__isnull=False)
                .select_related("problem")
                .only("contest_id", "problem__code", "problem__name", "order", "points")
                .annotate(translated_problem_name=Subquery(translated_name))
                .order_by("order", "pk"),
                to_attr="queue_problems",
            ),
        )

    @staticmethod
    def _contest_review_verdicts(contests):
        contests = list(contests)
        unbound_ids = [
            contest.id
            for contest in contests
            if not contest.public_request.review_run_id
        ]
        _, verdicts = batched_verdicts(unbound_ids, ContestReviewRun, "contest_id")
        verdicts.update(
            (contest.id, verdict_for_run(contest.public_request.review_run))
            for contest in contests
            if contest.public_request.review_run_id
        )
        return verdicts

    def _get_public_queue_queryset(self):
        """Original public queue: public, non-org-private problems."""
        queryset = Problem.objects.filter(is_public=True, is_organization_private=False)
        queryset = self._apply_search_filters(queryset)
        return queryset.distinct().order_by("-id")

    def _get_request_public_queryset(self):
        """Request public queue: problems with a PublicRequest.

        The Pending sub-filter is the actionable work list, so there we hide
        problems that are already site-public (public AND not
        organization-private) — they need no further action, whether they were
        published via approval here or through some other path (admin edit,
        contest publish, etc.) that left a stale pending request behind. The
        other sub-filters (All / Approved / Rejected) keep the full record for
        reference.
        """
        queryset = Problem.objects.filter(public_request__isnull=False).select_related(
            "public_request",
            "public_request__requested_by",
            "public_request__reviewed_by",
            "public_request__review_run",
        )

        # Dashboard deep links must locate one exact record, regardless of
        # pagination or other problems sharing its code as a substring.
        target_id = self.request.GET.get("problem_id")
        if target_id is not None:
            try:
                target_id = int(target_id)
            except (TypeError, ValueError):
                return queryset.none()
            if not 0 < target_id <= 9223372036854775807:
                return queryset.none()
            queryset = queryset.filter(pk=target_id)

        if self.status_filter not in ("", "all"):
            queryset = queryset.filter(public_request__status=self.status_filter)

        if self.status_filter == PublicRequest.PENDING:
            queryset = queryset.exclude(is_public=True, is_organization_private=False)

        queryset = self._apply_search_filters(queryset)

        # Auto-review verdict is a derived value (no DB column), so we can't
        # express it as a plain .filter(). Resolve the candidate ids first,
        # compute verdicts in 2 batched queries, then narrow by id. Only runs
        # when a verdict is actually selected. Mirrors ProblemReviewListView.
        if self.verdict_filter:
            candidate_ids = list(queryset.values_list("id", flat=True).distinct())
            _latest, verdicts = batched_verdicts(
                candidate_ids,
                ProblemReviewRun,
                "problem_id",
            )
            for publication_request in PublicRequest.objects.filter(
                problem_id__in=candidate_ids, review_run__isnull=False
            ).select_related("review_run"):
                bound = publication_request.review_run
                verdicts[publication_request.problem_id] = verdict_for_run(bound)
            matching = [pid for pid, v in verdicts.items() if v == self.verdict_filter]
            queryset = queryset.filter(id__in=matching)

        return queryset.distinct().order_by("-public_request__created_at")

    def _apply_search_filters(self, queryset):
        """Apply common search/author/point filters."""
        if "search" in self.request.GET:
            self.search_query = query = " ".join(
                self.request.GET.getlist("search")
            ).strip()
            if query:
                substr_queryset = queryset.filter(
                    Q(code__icontains=query)
                    | Q(name__icontains=query)
                    | Q(
                        translations__name__icontains=query,
                        translations__language=get_language(),
                    )
                )
                if settings.ENABLE_FTS:
                    queryset = (
                        queryset.search(query, queryset.BOOLEAN).extra(
                            order_by=["-relevance"]
                        )
                        | substr_queryset
                    )
                else:
                    queryset = substr_queryset

        if self.author_query:
            queryset = queryset.filter(authors__in=self.author_query)

        if self.point_start is not None:
            queryset = queryset.filter(points__gte=self.point_start)
        if self.point_end is not None:
            queryset = queryset.filter(points__lte=self.point_end)

        return queryset

    def get_noui_slider_points(self):
        """Get point range data for slider (same logic as ProblemList)"""
        points = get_distinct_problem_points()
        if not points:
            return 0, 0, {}
        if len(points) == 1:
            return (
                points[0],
                points[0],
                {
                    "min": points[0] - 1,
                    "max": points[0] + 1,
                },
            )

        start, end = points[0], points[-1]
        if self.point_start is not None:
            start = self.point_start
        if self.point_end is not None:
            end = self.point_end
        points_map = {0.0: "min", 1.0: "max"}
        size = len(points) - 1
        return (
            start,
            end,
            {
                points_map.get(i / size, "%.2f%%" % (100 * i / size,)): j
                for i, j in enumerate(points)
            },
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "problem_queue"
        context["title"] = self.title
        context["current_tab"] = self.current_tab
        context["author_query"] = Profile.get_cached_instances(*self.author_query)
        # Request counts for tab badges. Mirror the request_public queue's
        # exclusion of already-site-public problems so the badge matches the
        # number of rows actually shown under the Pending filter.
        context["pending_request_count"] = (
            PublicRequest.objects.filter(status=PublicRequest.PENDING)
            .exclude(
                problem__is_public=True,
                problem__is_organization_private=False,
            )
            .count()
        )

        context["pending_contest_request_count"] = self._pending_contests().count()

        # Build pagination URLs that preserve filter parameters
        query_params = self.request.GET.copy()
        if "page" in query_params:
            del query_params["page"]

        if query_params:
            query_string = query_params.urlencode()
            context["page_prefix"] = self.request.path + "?" + query_string + "&page="
            context["first_page_href"] = self.request.path + "?" + query_string
        else:
            context["page_prefix"] = self.request.path + "?page="
            context["first_page_href"] = self.request.path

        if self.is_contest_tab:
            context.update(
                search_query=self.search_query,
                queue_now=timezone.now(),
                status_filter=(
                    self.status_filter if self.current_tab == "contest_requests" else ""
                ),
                verdict_filter=getattr(self, "verdict_filter", ""),
                request_statuses=ContestPublicRequest.STATUS_CHOICES,
            )
            if self.current_tab == "contest_requests":
                contests = list(context["contests"])
                context["review_verdicts"] = self._contest_review_verdicts(contests)
                context["contest_decision_tokens"] = {
                    contest.id: publication_decision_token(contest.public_request)
                    for contest in contests
                    if contest.public_request.status == ContestPublicRequest.PENDING
                }
            return context

        context["status_filter"] = self.status_filter
        context["request_statuses"] = PublicRequest.STATUS_CHOICES
        context["verdict_filter"] = self.verdict_filter

        # Add filter context data
        context["search_query"] = getattr(self, "search_query", None)

        # Point range context
        (
            context["point_start"],
            context["point_end"],
            context["point_values"],
        ) = self.get_noui_slider_points()

        # Auto-review status for the request_public tab.
        if self.current_tab == "request_public":
            problems_in_page = list(context.get("problems", []))
            problem_ids = [p.id for p in problems_in_page]
            latest_runs, verdicts = batched_verdicts(
                problem_ids,
                ProblemReviewRun,
                "problem_id",
            )
            context["latest_review_runs"] = latest_runs
            # A publication candidate is bound to the requested report, not a
            # subsequently started review. Keep its verdict and link together.
            for problem in problems_in_page:
                bound = problem.public_request.review_run
                if bound is not None:
                    latest_runs[problem.id] = bound
                    verdicts[problem.id] = verdict_for_run(bound)
            # Ensure every problem on the page has a key (even if no run).
            context["review_verdicts"] = {
                p.id: verdicts.get(p.id) for p in problems_in_page
            }
        else:
            context["latest_review_runs"] = {}
            context["review_verdicts"] = {}

        return context


class InternalCommunityBlogQueue(InternalView, ListView):
    model = BlogPost
    title = _("Community blog review queue")
    template_name = "internal/community_blog_queue.html"
    paginate_by = 20
    context_object_name = "posts"

    def get_queryset(self):
        self.current_tab = self.request.GET.get("tab", "pending")
        if self.current_tab not in ("pending", "composer"):
            self.current_tab = "pending"
        if self.current_tab == "composer":
            return BlogPost.objects.none()
        self.search_query = self.request.GET.get("search", "").strip()
        self.sort_order = self.request.GET.get("sort", "oldest")
        if self.sort_order not in ("oldest", "newest"):
            self.sort_order = "oldest"
        queryset = (
            BlogPost.objects.filter(
                organizations__is_community=True,
                visible=False,
                is_rejected=False,
            )
            .prefetch_related("authors", "organizations")
            .distinct()
        )
        if self.search_query:
            queryset = queryset.filter(
                Q(title__icontains=self.search_query)
                | Q(content__icontains=self.search_query)
                | Q(organizations__name__icontains=self.search_query)
                | Q(organizations__slug__icontains=self.search_query)
            ).distinct()
        if self.sort_order == "newest":
            return queryset.order_by("-publish_on", "-id")
        return queryset.order_by("publish_on", "id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        posts = list(context["posts"])
        for post in posts:
            community_orgs = [
                org for org in post.organizations.all() if org.is_community
            ]
            post.review_organization = community_orgs[0] if community_orgs else None
            post.review_organizations = community_orgs
        context["posts"] = posts
        context["title"] = self.title
        context["page_type"] = "community_blog_queue"
        context["current_tab"] = self.current_tab
        context["is_admin"] = True
        context["is_moderator"] = True
        context["hide_texts_on_mobile"] = False
        context["show_organization_tags"] = True
        context["search_query"] = getattr(self, "search_query", "")
        context["sort_order"] = getattr(self, "sort_order", "oldest")
        context["pending_count"] = (
            BlogPost.objects.filter(
                organizations__is_community=True,
                visible=False,
                is_rejected=False,
            )
            .distinct()
            .count()
        )
        context["community_count"] = (
            Organization.objects.filter(
                is_community=True,
                blogpost__visible=False,
                blogpost__is_rejected=False,
            )
            .distinct()
            .count()
        )
        if self.current_tab == "composer":
            try:
                composer_post_id = int(self.request.GET.get("post", "") or 0) or None
            except ValueError:
                composer_post_id = None
            context["composer_post"] = (
                BlogPost.objects.filter(
                    id=composer_post_id, organizations__is_community=True
                )
                .distinct()
                .first()
                if composer_post_id
                else None
            )
            context["composer_session"] = get_session(
                self.request.user.id, composer_post_id
            )
            context["composer_organizations"] = Organization.objects.filter(
                is_community=True
            ).order_by("name")
            context["composer_default_author"] = getattr(
                settings, "MAGAZINE_AUTHOR_USERNAME", "admin"
            )
        return context


@require_POST
def mark_problem_private(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden()
    try:
        problem_id = int(request.POST.get("id"))
        problem = Problem.objects.get(id=problem_id)
    except Exception:
        return HttpResponseForbidden()

    problem.is_public = False
    problem.save()
    return JsonResponse({"success": True})


@require_POST
@transaction.atomic
def mark_contest_private(request, contest):
    if not request.user.is_superuser:
        return HttpResponseForbidden()
    obj = get_object_or_404(Contest.objects.select_for_update(), key=contest)
    if not is_site_public(obj):
        return JsonResponse(
            {
                "success": False,
                "error": _("This contest is no longer public site-wide."),
            },
            status=409,
        )
    obj.is_visible = False
    obj.save(update_fields=["is_visible"])
    return JsonResponse({"success": True})


@require_POST
def publish_problem(request):
    """Publish a problem: set is_public=True, clear orgs, mark request as approved."""
    if not request.user.is_superuser:
        return HttpResponseForbidden()
    try:
        problem_id = int(request.POST.get("id"))
        problem = Problem.objects.get(id=problem_id)
    except Exception:
        return JsonResponse({"success": False, "error": "Problem not found"})
    try:
        with transaction.atomic():
            problem = Problem.objects.select_for_update().get(pk=problem.pk)
            pending = PublicRequest.objects.filter(
                problem=problem, status=PublicRequest.PENDING
            ).first()
            if pending:
                decide_publication(
                    problem,
                    request.user,
                    publish=True,
                    feedback=request.POST.get("feedback", ""),
                    override_reason=request.POST.get("override_reason", ""),
                )
            else:
                problem.is_public = True
                problem.is_organization_private = False
                problem.is_locked = True
                problem._bypass_points_cap = True
                problem.save(
                    update_fields=[
                        "is_public",
                        "is_organization_private",
                        "is_locked",
                    ]
                )
                problem.organizations.clear()
                transaction.on_commit(lambda: workflow.invalidate_readiness(problem))
            transaction.on_commit(lambda: rescore_problem.delay(problem.id))
        return JsonResponse({"success": True})
    except ValidationError as exc:
        return JsonResponse(
            {
                "success": False,
                "error": " ".join(exc.messages),
                "requires_override": any(
                    error.code == "publication_override_required"
                    for error in exc.error_list
                ),
            },
            status=409,
        )


@require_POST
def reject_problem(request):
    """Reject a public request with feedback."""
    if not request.user.is_superuser:
        return HttpResponseForbidden()
    try:
        problem_id = int(request.POST.get("id"))
        problem = Problem.objects.get(id=problem_id)
    except Exception:
        return JsonResponse({"success": False, "error": "Problem not found"})

    feedback = request.POST.get("feedback", "").strip()

    if not feedback:
        return JsonResponse(
            {
                "success": False,
                "error": _("Please explain why this publication request is rejected."),
            },
            status=400,
        )
    try:
        decide_publication(
            problem,
            request.user,
            approve=False,
            feedback=feedback,
            expected_request_token=request.POST.get("request_token"),
        )
    except ValidationError as exc:
        return JsonResponse(
            {"success": False, "error": " ".join(exc.messages)}, status=409
        )
    return JsonResponse(
        {
            "success": True,
            "redirect": reverse("problem_review_dashboard", args=[problem.code])
            + "?tab=discussion",
        }
    )


def improve_markdown_queue(request):
    """Handle improve markdown from the queue page."""
    if not request.user.is_superuser:
        return HttpResponseForbidden()

    if request.method == "GET":
        problem_code = request.GET.get("problem_code")
        if not problem_code:
            return JsonResponse({"success": False, "error": "Problem code is required"})

        try:
            problem = Problem.objects.get(code=problem_code)
        except Problem.DoesNotExist:
            return JsonResponse({"success": False, "error": "Problem not found"})

        task = improve_markdown_task.delay(problem.id, user_id=request.user.id)
        return JsonResponse({"success": True, "task_id": task.id})

    elif request.method == "POST":
        problem_code = request.POST.get("problem_code")
        improved_markdown = request.POST.get("improved_markdown", "")

        if not problem_code or not improved_markdown:
            return JsonResponse({"success": False, "error": "Missing required fields"})

        try:
            problem = Problem.objects.get(code=problem_code)
        except Problem.DoesNotExist:
            return JsonResponse({"success": False, "error": "Problem not found"})

        problem.description = improved_markdown
        problem.save(update_fields=["description"])
        return JsonResponse({"success": True})

    return JsonResponse({"success": False, "error": "Invalid method"})


@require_POST
def request_public(request):
    """Request publication of an existing review; this never starts AI work."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": _("Authentication required.")}, status=401)
    try:
        problem_id = int(request.POST.get("id", ""))
        problem = Problem.objects.get(pk=problem_id)
    except (ValueError, TypeError, Problem.DoesNotExist):
        return JsonResponse(
            {"success": False, "error": _("Problem not found.")}, status=404
        )
    try:
        run_id = request.POST.get("run_id")
        publication_request = submit_publication(
            problem, request.user, int(run_id) if run_id else None
        )
        if publication_request.new_submission:
            transaction.on_commit(
                lambda: _notify_superusers_new_request(problem, request.profile)
            )
    except (ValidationError, ValueError) as exc:
        error = (
            " ".join(exc.messages)
            if isinstance(exc, ValidationError)
            else str(_("Invalid review run."))
        )
        return JsonResponse({"success": False, "error": error}, status=409)
    except PermissionDenied:
        return JsonResponse(
            {"success": False, "error": _("Permission denied.")}, status=403
        )
    return JsonResponse(
        {
            "success": True,
            "request_id": publication_request.pk,
            "run_id": publication_request.review_run_id,
            "status": "SUBMITTED",
            "redirect": reverse("problem_review_dashboard", args=[problem.code]),
        }
    )


@require_POST
def cancel_request_public(request):
    """Author withdraws their PENDING PublicRequest so it disappears from
    the admin queue (e.g., misclicked, or wants to keep the problem private
    because they'll use it in a contest instead).

    Deletes the row outright — the prior request never produced state worth
    preserving (admin hadn't acted). Any ProblemReviewRun rows the request
    triggered remain (they're the review audit trail, separate from the
    publish-request state). Author can click Request Public again later.
    """
    if not request.user.is_authenticated:
        return HttpResponseForbidden()
    try:
        problem_id = int(request.POST.get("id"))
        problem = Problem.objects.get(id=problem_id)
    except Exception:
        return JsonResponse({"success": False, "error": "Problem not found"})
    if not problem.can_request_public_by(request.user):
        return JsonResponse({"success": False, "error": "Permission denied"})
    pr = withdraw_publication(problem, request.user, _("Withdrawn by the requester."))
    return JsonResponse({"success": True, "cancelled": int(pr is not None)})


def _notify_superusers_new_request(problem, requester):
    """Notify superusers about a new public request."""
    superuser_profiles = Profile.objects.filter(user__is_superuser=True).exclude(
        id=requester.id
    )
    queue_url = reverse("internal_problem_queue") + "?tab=request_public&status=P"
    problem_url = reverse("problem_detail", args=[problem.code])
    review_text = _("Review")
    html_link = (
        '<a href="%(problem_url)s">%(name)s</a>'
        ' (<a href="%(queue_url)s">%(review)s</a>)'
    ) % {
        "problem_url": problem_url,
        "name": problem.name,
        "queue_url": queue_url,
        "review": review_text,
    }

    for profile in superuser_profiles:
        Notification.objects.create_notification(
            owner=profile,
            category=NotificationCategory.PUBLIC_REQUEST_NEW,
            html_link=html_link,
            author=requester,
        )


def problem_tag(request):
    """Handle AI tagging requests from the problem queue"""
    if not request.user.is_superuser:
        return HttpResponseForbidden()

    try:
        # Handle GET request - dispatch async Celery task for AI tagging
        if request.method == "GET":
            problem_code = request.GET.get("problem_code")
            if not problem_code:
                return JsonResponse(
                    {"success": False, "error": "Problem code is required"}
                )

            try:
                problem = Problem.objects.get(code=problem_code)
            except Problem.DoesNotExist:
                return JsonResponse({"success": False, "error": "Problem not found"})

            # Get current problem types and all types for the modal
            current_types = list(problem.types.values("id", "name"))
            all_types = list(ProblemType.objects.all().values("id", "name"))

            # Dispatch async Celery task
            task = tag_problem_task.delay(problem.id, user_id=request.user.id)

            return JsonResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": "processing",
                    "problem_code": problem.code,
                    "problem_name": problem.name,
                    "current_points": problem.points,
                    "current_types": current_types,
                    "all_types": all_types,
                }
            )

        # Handle POST request - apply the changes
        elif request.method == "POST":
            problem_code = request.POST.get("problem_code")
            if not problem_code:
                return JsonResponse(
                    {"success": False, "error": "Problem code is required"}
                )

            try:
                problem = Problem.objects.get(code=problem_code)
            except Problem.DoesNotExist:
                return JsonResponse({"success": False, "error": "Problem not found"})

            updated_info = []
            points_updated = False

            # Update points if provided
            points = request.POST.get("points")
            if points:
                try:
                    new_points = int(points)
                    old_points = problem.points
                    problem.points = new_points
                    points_updated = old_points != new_points
                    updated_info.append(f"Points: {new_points}")
                except ValueError:
                    return JsonResponse(
                        {"success": False, "error": "Invalid points value"}
                    )

            # Update types - handle both provided types and clearing all types
            type_ids = request.POST.getlist("types")
            try:
                if type_ids:
                    type_ids = [
                        int(tid) for tid in type_ids if tid
                    ]  # Filter out empty strings
                    type_objects = ProblemType.objects.filter(id__in=type_ids)
                    problem.types.set(type_objects)
                    type_names = ", ".join([t.name for t in type_objects])
                    updated_info.append(
                        f"Types: {type_names}" if type_names else "Types: (cleared)"
                    )
                else:
                    # If no types provided, clear all types
                    problem.types.clear()
                    updated_info.append("Types: (cleared)")
            except ValueError:
                return JsonResponse({"success": False, "error": "Invalid type IDs"})

            # Save the problem, bypassing points cap for non-public problems
            problem._bypass_points_cap = True
            problem.save()

            # Trigger rescoring if points changed
            if points_updated:
                transaction.on_commit(lambda: rescore_problem.delay(problem.id))

            return JsonResponse(
                {
                    "success": True,
                    "updated_info": " | ".join(updated_info) if updated_info else None,
                    "problem_code": problem.code,
                }
            )

    except Exception as e:
        logger = logging.getLogger(__name__)
        logger.error(f"Error in problem AI tagging: {e}")
        return JsonResponse({"success": False, "error": "An unexpected error occurred"})


class RequestTimeMixin(object):
    log_sort_fields = ()
    default_window = "24h"
    summary_limit = 50000

    def get_slow_threshold_ms(self):
        return getattr(settings, "SLOW_REQUEST_THRESHOLD_SECONDS", 5) * 1000

    def get_order(self, default):
        order = self.request.GET.get("order", default)
        if order not in self.log_sort_fields:
            return default
        return order

    def get_window_options(self):
        return (
            ("1h", _("1 hour")),
            ("6h", _("6 hours")),
            ("24h", _("24 hours")),
            ("7d", _("7 days")),
            ("all", _("Retained")),
        )

    def get_window_delta(self, window):
        return {
            "1h": timedelta(hours=1),
            "6h": timedelta(hours=6),
            "24h": timedelta(hours=24),
            "7d": timedelta(days=7),
        }.get(window)

    def get_retention_cutoff(self):
        retention_days = getattr(settings, "REQUEST_METRICS_RETENTION_DAYS", 7)
        if retention_days <= 0:
            return None
        return timezone.now() - timedelta(days=retention_days)

    def get_window(self):
        window = self.request.GET.get("window", self.default_window)
        valid_windows = {value for value, label in self.get_window_options()}
        if window not in valid_windows:
            return self.default_window
        return window

    def get_summary_limit(self):
        return getattr(settings, "REQUEST_METRICS_SUMMARY_LIMIT", self.summary_limit)

    def get_metric_queryset(self):
        if hasattr(self, "_metric_queryset"):
            return self._metric_queryset

        queryset = RequestMetric.objects.all()
        retention_cutoff = self.get_retention_cutoff()
        if retention_cutoff is not None:
            queryset = queryset.filter(time__gte=retention_cutoff)
        window_delta = self.get_window_delta(self.get_window())
        if window_delta is not None:
            queryset = queryset.filter(time__gte=timezone.now() - window_delta)

        route_query = self.request.GET.get("route", "").strip()
        if route_query:
            queryset = queryset.filter(
                Q(url_name__icontains=route_query) | Q(path__icontains=route_query)
            )

        username_query = self.request.GET.get("username", "").strip()
        if username_query:
            queryset = queryset.filter(username__icontains=username_query)

        auth_filter = self.request.GET.get("auth", "").strip()
        if auth_filter == "logged_in":
            queryset = queryset.filter(is_authenticated=True)
        elif auth_filter == "logged_out":
            queryset = queryset.filter(is_authenticated=False)

        method = self.request.GET.get("method", "").strip().upper()
        if method:
            queryset = queryset.filter(method=method)

        status = self.request.GET.get("status", "").strip()
        if status:
            try:
                queryset = queryset.filter(status_code=int(status))
            except ValueError:
                pass

        min_time = safe_float_or_none(self.request.GET.get("min_time"))
        if min_time is not None:
            queryset = queryset.filter(response_time_ms__gte=min_time)

        self._metric_queryset = self.apply_page_filter(queryset)
        return self._metric_queryset

    def apply_page_filter(self, queryset):
        return queryset

    def get_filter_context(self):
        return {
            "window": self.get_window(),
            "window_options": self.get_window_options(),
            "route_query": self.request.GET.get("route", "").strip(),
            "username_query": self.request.GET.get("username", "").strip(),
            "auth_filter": self.request.GET.get("auth", "").strip(),
            "method_filter": self.request.GET.get("method", "").strip().upper(),
            "status_filter": self.request.GET.get("status", "").strip(),
            "min_time_filter": self.request.GET.get("min_time", "").strip(),
        }

    def query_with(self, **overrides):
        params = self.request.GET.copy()
        for key, value in overrides.items():
            if value is None:
                params.pop(key, None)
            else:
                params[key] = value
        query_string = params.urlencode()
        return "?%s" % query_string if query_string else ""

    def get_url_name_param(self, url_name):
        return "None" if url_name is None else url_name

    def percentile(self, values, percentile):
        if not values:
            return None
        sorted_values = sorted(values)
        index = math.ceil(len(sorted_values) * percentile) - 1
        return sorted_values[max(index, 0)]

    def build_overview(self, metrics, route_count):
        response_times = [metric["response_time_ms"] for metric in metrics]
        db_times = [
            metric["db_time_ms"]
            for metric in metrics
            if metric["db_time_ms"] is not None
        ]
        cache_times = [
            metric["cache_time_ms"]
            for metric in metrics
            if metric["cache_time_ms"] is not None
        ]
        slow_count = sum(
            1
            for metric in metrics
            if metric["response_time_ms"] >= self.get_slow_threshold_ms()
        )
        profiled_count = sum(1 for metric in metrics if metric["profiler"])
        total_count = len(metrics)
        return {
            "sample_count": total_count,
            "route_count": route_count,
            "avg_time": sum(response_times) / total_count if total_count else None,
            "p95_time": self.percentile(response_times, 0.95),
            "max_time": max(response_times) if response_times else None,
            "slow_count": slow_count,
            "slow_rate": (slow_count / total_count * 100) if total_count else None,
            "avg_db_time": sum(db_times) / len(db_times) if db_times else None,
            "avg_cache_time": (
                sum(cache_times) / len(cache_times) if cache_times else None
            ),
            "profiled_count": profiled_count,
            "summary_limit": self.get_summary_limit(),
        }

    def build_route_summary(self, metrics):
        overview = self.build_overview(metrics, route_count=1 if metrics else 0)
        query_counts = [
            metric["db_query_count"]
            for metric in metrics
            if metric["db_query_count"] is not None
        ]
        cache_call_counts = [
            metric["cache_call_count"]
            for metric in metrics
            if metric["cache_call_count"] is not None
        ]
        response_times = [metric["response_time_ms"] for metric in metrics]
        db_times = [
            metric["db_time_ms"]
            for metric in metrics
            if metric["db_time_ms"] is not None
        ]
        cache_times = [
            metric["cache_time_ms"]
            for metric in metrics
            if metric["cache_time_ms"] is not None
        ]
        status_counts = {}
        method_counts = {}
        authenticated_count = 0
        for metric in metrics:
            status_counts[metric["status_code"]] = (
                status_counts.get(metric["status_code"], 0) + 1
            )
            method_counts[metric["method"]] = method_counts.get(metric["method"], 0) + 1
            if metric["is_authenticated"]:
                authenticated_count += 1

        overview.update(
            {
                "min_time": min(response_times) if response_times else None,
                "max_db_time": max(db_times) if db_times else None,
                "max_cache_time": max(cache_times) if cache_times else None,
                "avg_query_count": (
                    sum(query_counts) / len(query_counts) if query_counts else None
                ),
                "avg_cache_call_count": (
                    sum(cache_call_counts) / len(cache_call_counts)
                    if cache_call_counts
                    else None
                ),
                "db_ratio": (
                    overview["avg_db_time"] / overview["avg_time"] * 100
                    if overview["avg_db_time"] is not None and overview["avg_time"]
                    else None
                ),
                "cache_ratio": (
                    overview["avg_cache_time"] / overview["avg_time"] * 100
                    if overview["avg_cache_time"] is not None and overview["avg_time"]
                    else None
                ),
                "status_counts": sorted(status_counts.items()),
                "method_counts": sorted(method_counts.items()),
                "authenticated_count": authenticated_count,
                "anonymous_count": len(metrics) - authenticated_count,
            }
        )
        return overview


class InternalRequestTime(InternalView, ListView, RequestTimeMixin):
    title = _("Request times")
    template_name = "internal/request_time.html"
    context_object_name = "pages"
    list_url_name = "internal_request_time"
    detail_url_name = "internal_request_time_detail"
    page_type = "request_time"
    log_sort_fields = (
        "impact_ms",
        "avg_time",
        "p95_time",
        "max_time",
        "slow_count",
        "slow_rate",
        "count",
        "avg_db_time",
        "avg_query_count",
        "db_ratio",
        "avg_cache_time",
        "avg_cache_call_count",
        "cache_ratio",
    )

    def get_queryset(self):
        metrics = list(
            self.get_metric_queryset()
            .order_by("-time")
            .values(
                "url_name",
                "path",
                "response_time_ms",
                "db_query_count",
                "db_time_ms",
                "cache_call_count",
                "cache_time_ms",
                "time",
                "profiler",
            )[: self.get_summary_limit()]
        )
        table = {}
        for metric in metrics:
            url_name = metric["url_name"]
            if url_name not in table:
                table[url_name] = {
                    "total_time": 0,
                    "times": [],
                    "db_times": [],
                    "query_counts": [],
                    "cache_times": [],
                    "cache_call_counts": [],
                    "count": 0,
                    "slow_count": 0,
                    "max_time": 0,
                    "profiled_count": 0,
                    "latest": None,
                    "sample_path": metric["path"],
                    "url_name": url_name,
                    "url_name_display": url_name or _("Unresolved"),
                    "detail_query": self.query_with(
                        url_name=self.get_url_name_param(url_name), order=None
                    ),
                    "latest_query": self.query_with(
                        url_name=self.get_url_name_param(url_name), order="time"
                    ),
                    "db_query": self.query_with(
                        url_name=self.get_url_name_param(url_name), order="db_time_ms"
                    ),
                    "cache_query": self.query_with(
                        url_name=self.get_url_name_param(url_name),
                        order="cache_time_ms",
                    ),
                }
            response_time = metric["response_time_ms"]
            table[url_name]["count"] += 1
            table[url_name]["total_time"] += response_time
            table[url_name]["times"].append(response_time)
            table[url_name]["max_time"] = max(
                table[url_name]["max_time"], response_time
            )
            if response_time >= self.get_slow_threshold_ms():
                table[url_name]["slow_count"] += 1
            if metric["db_time_ms"] is not None:
                table[url_name]["db_times"].append(metric["db_time_ms"])
            if metric["db_query_count"] is not None:
                table[url_name]["query_counts"].append(metric["db_query_count"])
            if metric["cache_time_ms"] is not None:
                table[url_name]["cache_times"].append(metric["cache_time_ms"])
            if metric["cache_call_count"] is not None:
                table[url_name]["cache_call_counts"].append(metric["cache_call_count"])
            if metric["profiler"]:
                table[url_name]["profiled_count"] += 1
            if (
                table[url_name]["latest"] is None
                or metric["time"] > table[url_name]["latest"]
            ):
                table[url_name]["latest"] = metric["time"]

        pages = []
        for page in table.values():
            times = page.pop("times")
            db_times = page.pop("db_times")
            query_counts = page.pop("query_counts")
            cache_times = page.pop("cache_times")
            cache_call_counts = page.pop("cache_call_counts")
            page["avg_time"] = page["total_time"] / page["count"]
            page["p95_time"] = self.percentile(times, 0.95)
            page["impact_ms"] = page["total_time"]
            page["slow_rate"] = page["slow_count"] / page["count"] * 100
            page["avg_db_time"] = sum(db_times) / len(db_times) if db_times else None
            page["avg_query_count"] = (
                sum(query_counts) / len(query_counts) if query_counts else None
            )
            page["avg_cache_time"] = (
                sum(cache_times) / len(cache_times) if cache_times else None
            )
            page["avg_cache_call_count"] = (
                sum(cache_call_counts) / len(cache_call_counts)
                if cache_call_counts
                else None
            )
            page["db_ratio"] = (
                page["avg_db_time"] / page["avg_time"] * 100
                if page["avg_db_time"] is not None and page["avg_time"]
                else None
            )
            page["cache_ratio"] = (
                page["avg_cache_time"] / page["avg_time"] * 100
                if page["avg_cache_time"] is not None and page["avg_time"]
                else None
            )
            pages.append(page)

        self.overview = self.build_overview(metrics, len(pages))
        order = self.get_order("impact_ms")
        return sorted(
            pages,
            key=lambda x: x[order] if x[order] is not None else -1,
            reverse=True,
        )

    def get_context_data(self, **kwargs):
        context = super(InternalRequestTime, self).get_context_data(**kwargs)
        context["page_type"] = self.page_type
        context["title"] = self.title
        context["current_path"] = self.request.path
        context["detail_path"] = reverse(self.detail_url_name)
        context["slow_threshold_ms"] = self.get_slow_threshold_ms()
        context["overview"] = getattr(
            self, "overview", self.build_overview([], route_count=0)
        )
        context["filters"] = self.get_filter_context()
        context["order_query"] = lambda order: self.query_with(order=order)
        context["clear_filters_url"] = self.request.path
        return context


class InternalRequestTimeDetail(InternalRequestTime):
    template_name = "internal/request_time_detail.html"
    context_object_name = "requests"
    log_sort_fields = (
        "time",
        "response_time_ms",
        "status_code",
        "db_time_ms",
        "db_query_count",
        "cache_time_ms",
        "cache_call_count",
    )

    def get_profile_url(self, metric_id):
        query_string = urlencode({"return": self.request.get_full_path()})
        return "%s?%s" % (
            reverse("internal_request_metric_profile", kwargs={"metric_id": metric_id}),
            query_string,
        )

    def get_queryset(self):
        url_name = self.request.GET.get("url_name", None)
        if not url_name:
            return HttpResponseForbidden()
        if url_name == "None":
            url_name = None
        self.title = url_name
        queryset = self.get_metric_queryset().filter(url_name=url_name)
        order = self.get_order("response_time_ms")
        return queryset.order_by("-%s" % order)[:200]

    def get_context_data(self, **kwargs):
        context = super(InternalRequestTimeDetail, self).get_context_data(**kwargs)
        url_name = self.request.GET.get("url_name", None)
        if url_name == "None":
            url_name = None
        route_metrics = list(
            self.get_metric_queryset()
            .filter(url_name=url_name)
            .order_by("-time")
            .values(
                "response_time_ms",
                "db_query_count",
                "db_time_ms",
                "cache_call_count",
                "cache_time_ms",
                "status_code",
                "method",
                "is_authenticated",
                "profiler",
            )[: self.get_summary_limit()]
        )
        context["url_name"] = self.request.GET.get("url_name", None)
        context["url_name_display"] = self.title or _("Unresolved")
        context["order_query"] = lambda order: self.query_with(order=order)
        context["back_path"] = reverse(self.list_url_name)
        context["back_query"] = self.query_with(url_name=None, order=None)
        context["route_summary"] = self.build_route_summary(route_metrics)
        context["profile_url"] = self.get_profile_url
        return context


class InternalRequestMetricProfile(InternalView, TemplateView):
    title = _("Request profile")
    template_name = "internal/request_metric_profile.html"

    def get_context_data(self, **kwargs):
        context = super(InternalRequestMetricProfile, self).get_context_data(**kwargs)
        metric = get_object_or_404(RequestMetric, id=kwargs["metric_id"])
        back_url = self.request.GET.get("return") or reverse("internal_request_time")
        if not (
            back_url.startswith("/internal/request_time")
            or back_url.startswith("/internal/internal_slow_request")
        ):
            back_url = reverse("internal_request_time")
        cache_profile = metric.profiler.get("cache", {}) if metric.profiler else {}
        context["title"] = self.title
        context["page_type"] = "request_time"
        context["metric"] = metric
        context["back_url"] = back_url
        context["cache_profile"] = cache_profile
        context["slowest_queries"] = metric.profiler.get("slowest_queries", [])
        context["cache_operations"] = sorted(
            cache_profile.get("by_operation", {}).items()
        )
        return context


class InternalSlowRequest(InternalRequestTime):
    title = _("Slow requests")
    list_url_name = "internal_slow_request"
    detail_url_name = "internal_slow_request_detail"
    page_type = "slow_request"

    def apply_page_filter(self, queryset):
        return queryset.filter(response_time_ms__gte=self.get_slow_threshold_ms())


class InternalSlowRequestDetail(InternalRequestTimeDetail):
    title = _("Slow requests")
    list_url_name = "internal_slow_request"

    def apply_page_filter(self, queryset):
        return queryset.filter(response_time_ms__gte=self.get_slow_threshold_ms())


class InternalChatModeration(InternalView, ListView):
    model = ChatModerationLog
    title = _("Chat Moderation")
    template_name = "internal/chat_moderation.html"
    paginate_by = 50
    context_object_name = "logs"

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        return DiggPaginator(
            queryset,
            per_page,
            body=6,
            padding=2,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            **kwargs,
        )

    def get_queryset(self):
        scope = self.request.GET.get("scope", "legacy")
        search = self.request.GET.get("search", "").strip()
        action_filter = self.request.GET.get("action", "")
        room_type_filter = self.request.GET.get("room_type", "")
        accessible_room_ids = UserRoom.objects.filter(
            user=self.request.profile,
            state=UserRoom.State.ACTIVE,
        ).values("room_id")

        if scope == "rooms":
            queryset = RoomModerationLog.objects.select_related(
                "room", "actor__user", "target__user"
            ).filter(room_id__in=accessible_room_ids)
            if action_filter in RoomModerationLog.Action.values:
                queryset = queryset.filter(action=action_filter)
            if room_type_filter in Room.Type.values:
                queryset = queryset.filter(room__room_type=room_type_filter)
            if search:
                queryset = queryset.filter(
                    Q(room__name__icontains=search)
                    | Q(actor__user__username__icontains=search)
                    | Q(target__user__username__icontains=search)
                    | Q(reason__icontains=search)
                )
            return queryset.order_by("-created_at")

        if scope == "room_mutes":
            queryset = RoomMute.objects.select_related(
                "room", "target__user", "muted_by__user", "revoked_by__user"
            ).filter(room_id__in=accessible_room_ids)
            if action_filter == "active":
                queryset = queryset.filter(
                    revoked_at__isnull=True,
                    expires_at__gt=timezone.now(),
                )
            elif action_filter == "revoked":
                queryset = queryset.filter(revoked_at__isnull=False)
            elif action_filter == "expired":
                queryset = queryset.filter(
                    revoked_at__isnull=True,
                    expires_at__lte=timezone.now(),
                )
            if room_type_filter in Room.Type.values:
                queryset = queryset.filter(room__room_type=room_type_filter)
            if search:
                queryset = queryset.filter(
                    Q(room__name__icontains=search)
                    | Q(target__user__username__icontains=search)
                    | Q(muted_by__user__username__icontains=search)
                    | Q(reason__icontains=search)
                )
            return queryset.order_by("-created_at")

        queryset = (
            ChatModerationLog.objects.exclude(action="keep")
            .exclude(
                muse_status__in=[
                    MuseStatus.PENDING_OMNI,
                    MuseStatus.PENDING_VISIBLE,
                    MuseStatus.PENDING_HIDDEN,
                    MuseStatus.SUPERSEDED,
                ]
            )
            .select_related("message__author__user", "moderator__user")
            .filter(message__room_id__in=accessible_room_ids)
        )

        if action_filter == "mute":
            queryset = queryset.filter(action__in=["mute", "mute_temp", "mute_perm"])
        elif action_filter:
            queryset = queryset.filter(action=action_filter)

        if search:
            queryset = queryset.filter(
                Q(message__author__user__username__icontains=search)
                | Q(message__body__icontains=search)
            )

        return queryset.order_by("-created_at")

    def _resolve_log(
        self,
        log,
        action,
        reason,
        moderator,
        mute_until=None,
        mute_duration_days=None,
    ):
        if log.muse_status in (
            MuseStatus.PENDING_OMNI,
            MuseStatus.PENDING_VISIBLE,
            MuseStatus.PENDING_HIDDEN,
        ):
            log.muse_status = MuseStatus.NONE
            log.muse_retry_after = None
        log.action = action
        log.reason = reason
        log.is_automated = False
        log.moderator = moderator
        log.mute_until = mute_until
        log.mute_duration_days = mute_duration_days
        log.save(
            update_fields=[
                "action",
                "muse_status",
                "muse_retry_after",
                "reason",
                "is_automated",
                "moderator",
                "mute_until",
                "mute_duration_days",
            ]
        )

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        accessible_room_ids = UserRoom.objects.filter(
            user=request.profile,
            state=UserRoom.State.ACTIVE,
        ).values("room_id")
        log = get_object_or_404(
            ChatModerationLog.objects.select_for_update()
            .select_related("message", "message__author", "message__room")
            .filter(message__room_id__in=accessible_room_ids),
            id=request.POST.get("log"),
        )
        action = request.POST.get("action")
        reason = (request.POST.get("reason") or log.reason or "").strip()
        moderator = request.profile
        pending_hidden = log.muse_status == MuseStatus.PENDING_HIDDEN
        if action in ("keep", "hide", "mute_temp", "mute_perm"):
            pending = (
                ChatModerationLog.objects.select_for_update()
                .filter(
                    message_id=log.message_id,
                    is_automated=True,
                    muse_status__in=[
                        MuseStatus.PENDING_OMNI,
                        MuseStatus.PENDING_VISIBLE,
                        MuseStatus.PENDING_HIDDEN,
                    ],
                )
                .exclude(pk=log.pk)
            )
            pending_hidden = (
                pending_hidden
                or pending.filter(muse_status=MuseStatus.PENDING_HIDDEN).exists()
            )
            pending.update(
                muse_status=MuseStatus.NONE, muse_retry_after=None, action="keep"
            )

        if action == "keep":
            if pending_hidden and log.message.hidden:
                set_moderated_visibility(log.message, "chat", False)
            self._resolve_log(log, "keep", reason, moderator)
            messages.success(request, _("Chat moderation case kept."))
        elif action == "hide":
            if log.message.room.channel_kind == Room.ChannelKind.LOBBY:
                hide_lobby_message(
                    log.message,
                    moderator=moderator,
                    reason=reason,
                    log_action=False,
                )
            else:
                hide_room_message(
                    log.message,
                    request.user,
                    moderator,
                    reason,
                )
            self._resolve_log(log, "hide", reason, moderator)
            messages.success(request, _("Chat message hidden."))
        elif action == "mute_temp":
            mute_result = site_mute_chat_user(
                log.message,
                request.user,
                moderator,
                reason=reason,
                mute_type="temporary",
                log_action=False,
            )
            self._resolve_log(
                log,
                "mute_temp",
                reason,
                moderator,
                mute_until=mute_result["mute_until"],
                mute_duration_days=mute_result["mute_duration_days"],
            )
            messages.success(request, _("User temporarily muted."))
        elif action == "mute_perm":
            mute_result = site_mute_chat_user(
                log.message,
                request.user,
                moderator,
                reason=reason,
                mute_type="permanent",
                log_action=False,
            )
            self._resolve_log(
                log,
                "mute_perm",
                reason,
                moderator,
                mute_until=mute_result["mute_until"],
                mute_duration_days=mute_result["mute_duration_days"],
            )
            messages.success(request, _("User permanently muted."))
        else:
            messages.error(request, _("Unknown moderation action."))

        return HttpResponseRedirect(
            request.META.get("HTTP_REFERER", reverse("internal_chat_moderation"))
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "chat_moderation"
        context["title"] = self.title
        context["action_filter"] = self.request.GET.get("action", "")
        context["search_query"] = self.request.GET.get("search", "")
        scope = self.request.GET.get("scope", "legacy")
        context["moderation_scope"] = (
            scope if scope in ("legacy", "rooms", "room_mutes") else "legacy"
        )
        context["room_type_filter"] = self.request.GET.get("room_type", "")
        context["room_type_choices"] = Room.Type.choices
        query_params = self.request.GET.copy()
        if "page" in query_params:
            del query_params["page"]
        if query_params:
            query_string = query_params.urlencode()
            context["page_prefix"] = self.request.path + "?" + query_string + "&page="
            context["first_page_href"] = self.request.path + "?" + query_string
        else:
            context["page_prefix"] = self.request.path + "?page="
            context["first_page_href"] = self.request.path

        return context


class InternalCommentModeration(InternalView, ListView):
    model = CommentModerationLog
    title = _("Comment Moderation")
    template_name = "internal/comment_moderation.html"
    paginate_by = 50
    context_object_name = "logs"

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        return DiggPaginator(
            queryset,
            per_page,
            body=6,
            padding=2,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            **kwargs,
        )

    def get_queryset(self):
        queryset = (
            CommentModerationLog.objects.exclude(
                action=CommentModerationLog.ACTION_KEEP
            )
            .exclude(
                muse_status__in=[
                    MuseStatus.PENDING_OMNI,
                    MuseStatus.PENDING_VISIBLE,
                    MuseStatus.PENDING_HIDDEN,
                    MuseStatus.SUPERSEDED,
                ]
            )
            .select_related(
                "comment",
                "comment__author__user",
                "comment__content_type",
                "moderator__user",
            )
        )

        action_filter = self.request.GET.get("action", "")
        if action_filter == "mute":
            queryset = queryset.filter(
                action__in=[
                    CommentModerationLog.ACTION_MUTE_TEMP,
                    CommentModerationLog.ACTION_MUTE_PERM,
                ]
            )
        elif action_filter:
            queryset = queryset.filter(action=action_filter)

        search = self.request.GET.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(comment__author__user__username__icontains=search)
                | Q(comment__body__icontains=search)
            )

        return queryset.order_by("-created_at")

    def _resolve_log(
        self,
        log,
        action,
        reason,
        moderator,
        mute_until=None,
        mute_duration_days=None,
    ):
        if log.muse_status in (
            MuseStatus.PENDING_OMNI,
            MuseStatus.PENDING_VISIBLE,
            MuseStatus.PENDING_HIDDEN,
        ):
            log.muse_status = MuseStatus.NONE
            log.muse_retry_after = None
        log.action = action
        log.reason = reason
        log.is_automated = False
        log.moderator = moderator
        log.mute_until = mute_until
        log.mute_duration_days = mute_duration_days
        log.save(
            update_fields=[
                "action",
                "muse_status",
                "muse_retry_after",
                "reason",
                "is_automated",
                "moderator",
                "mute_until",
                "mute_duration_days",
            ]
        )

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        log = get_object_or_404(
            CommentModerationLog.objects.select_for_update().select_related(
                "comment", "comment__author"
            ),
            id=request.POST.get("log"),
        )
        action = request.POST.get("action")
        reason = (request.POST.get("reason") or log.reason or "").strip()
        moderator = request.profile
        pending_hidden = log.muse_status == MuseStatus.PENDING_HIDDEN
        if action in ("keep", "hide", "mute_temp", "mute_perm"):
            pending = (
                CommentModerationLog.objects.select_for_update()
                .filter(
                    comment_id=log.comment_id,
                    is_automated=True,
                    muse_status__in=[
                        MuseStatus.PENDING_OMNI,
                        MuseStatus.PENDING_VISIBLE,
                        MuseStatus.PENDING_HIDDEN,
                    ],
                )
                .exclude(pk=log.pk)
            )
            pending_hidden = (
                pending_hidden
                or pending.filter(muse_status=MuseStatus.PENDING_HIDDEN).exists()
            )
            pending.update(
                muse_status=MuseStatus.NONE, muse_retry_after=None, action="keep"
            )

        if action == "keep":
            if pending_hidden and log.comment.hidden:
                set_moderated_visibility(log.comment, "comment", False)
            self._resolve_log(
                log,
                CommentModerationLog.ACTION_KEEP,
                reason,
                moderator,
            )
            messages.success(request, _("Comment moderation case kept."))
        elif action == "hide":
            hide_comment_for_moderation(
                log.comment,
                reason=reason,
                moderator=moderator,
                log_action=False,
            )
            self._resolve_log(
                log,
                CommentModerationLog.ACTION_HIDE,
                reason,
                moderator,
            )
            messages.success(request, _("Comment hidden."))
        elif action == "mute_temp":
            mute_result = mute_comment_author(
                log.comment,
                reason=reason,
                moderator=moderator,
                mute_type="temporary",
                log_action=False,
            )
            self._resolve_log(
                log,
                CommentModerationLog.ACTION_MUTE_TEMP,
                reason,
                moderator,
                mute_until=mute_result["mute_until"],
                mute_duration_days=mute_result["mute_duration_days"],
            )
            messages.success(request, _("User temporarily muted."))
        elif action == "mute_perm":
            mute_result = mute_comment_author(
                log.comment,
                reason=reason,
                moderator=moderator,
                mute_type="permanent",
                log_action=False,
            )
            self._resolve_log(
                log,
                CommentModerationLog.ACTION_MUTE_PERM,
                reason,
                moderator,
                mute_until=mute_result["mute_until"],
                mute_duration_days=mute_result["mute_duration_days"],
            )
            messages.success(request, _("User permanently muted."))
        else:
            messages.error(request, _("Unknown moderation action."))

        return HttpResponseRedirect(
            request.META.get("HTTP_REFERER", reverse("internal_comment_moderation"))
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "comment_moderation"
        context["title"] = self.title
        context["action_filter"] = self.request.GET.get("action", "")
        context["search_query"] = self.request.GET.get("search", "")
        logs = list(context["logs"])
        context_details = get_comment_context_details([log.comment for log in logs])
        for log in logs:
            detail = context_details.get(log.comment_id, {})
            log.comment_context_title = detail.get("title", "")
            log.comment_context_url = detail.get("url", "")
        context["logs"] = logs
        query_params = self.request.GET.copy()
        if "page" in query_params:
            del query_params["page"]
        if query_params:
            query_string = query_params.urlencode()
            context["page_prefix"] = self.request.path + "?" + query_string + "&page="
            context["first_page_href"] = self.request.path + "?" + query_string
        else:
            context["page_prefix"] = self.request.path + "?page="
            context["first_page_href"] = self.request.path

        return context


class InternalProfileModeration(InternalView, ListView):
    model = ProfileModerationCase
    title = _("Profile Moderation")
    template_name = "internal/username_moderation.html"
    paginate_by = 50
    context_object_name = "cases"

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        return DiggPaginator(
            queryset,
            per_page,
            body=6,
            padding=2,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            **kwargs,
        )

    def get_queryset(self):
        latest_hidden_case = (
            ProfileModerationCase.objects.filter(
                user_id=OuterRef("user_id"), public_identity_hidden=True
            )
            .order_by("-updated_at", "-pk")
            .values("updated_at")[:1]
        )
        queryset = ProfileModerationCase.objects.select_related(
            "user", "user__profile", "moderator__user"
        ).annotate(account_hidden_at=Subquery(latest_hidden_case))

        target_filter = self.request.GET.get("target", "")
        if target_filter:
            queryset = queryset.filter(target=target_filter)

        status_filter = self.request.GET.get("status", "")
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        decision_filter = self.request.GET.get("decision", "")
        if decision_filter:
            queryset = queryset.filter(decision=decision_filter)
        else:
            queryset = queryset.exclude(decision=ProfileModerationCase.DECISION_ALLOW)

        category_filter = self.request.GET.get("category", "")
        if category_filter:
            queryset = queryset.filter(category=category_filter)

        search = self.request.GET.get("search", "").strip()
        if search:
            queryset = queryset.filter(
                Q(username__icontains=search)
                | Q(user__username__icontains=search)
                | Q(value_snapshot__icontains=search)
            )

        return queryset.order_by("-created_at")

    def get_bulk_case_ids(self, request):
        try:
            case_ids = list(
                dict.fromkeys(int(case_id) for case_id in request.POST.getlist("cases"))
            )
        except (TypeError, ValueError):
            return []
        if not case_ids or len(case_ids) > self.paginate_by:
            return []
        return case_ids

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        moderator = request.profile

        if action == "disable_page":
            case_ids = self.get_bulk_case_ids(request)
            if not case_ids:
                messages.error(request, _("Invalid bulk moderation request."))
            else:
                cases = ProfileModerationCase.objects.filter(pk__in=case_ids)
                user_ids = list(
                    User.objects.select_for_update()
                    .filter(pk__in=cases.values("user_id"), is_active=True)
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                profile_ids = list(
                    Profile.objects.filter(user_id__in=user_ids).values_list(
                        "pk", flat=True
                    )
                )
                decided_at = timezone.now()
                disabled_user_count = User.objects.filter(pk__in=user_ids).update(
                    is_active=False
                )
                if profile_ids:
                    invalidate_top_users_on_commit(profile_ids)
                updated_case_count = cases.filter(user_id__in=user_ids).update(
                    status=ProfileModerationCase.STATUS_REVIEWED,
                    decision=ProfileModerationCase.DECISION_BLOCK,
                    public_identity_hidden=True,
                    moderator=moderator,
                    is_automated=False,
                    decided_at=decided_at,
                    updated_at=decided_at,
                )

                def dirty_profile_caches():
                    Profile.dirty_cache(*profile_ids)
                    get_profile_public_identity.dirty_multi(
                        [(profile_id,) for profile_id in profile_ids]
                    )

                transaction.on_commit(dirty_profile_caches)

                messages.success(
                    request,
                    _(
                        "Disabled %(user_count)d active users and resolved "
                        "%(case_count)d moderation cases from this page."
                    )
                    % {
                        "user_count": disabled_user_count,
                        "case_count": updated_case_count,
                    },
                )
            return HttpResponseRedirect(request.get_full_path())

        if action == "rerun_page":
            case_ids = self.get_bulk_case_ids(request)
            if not case_ids:
                messages.error(request, _("Invalid bulk moderation request."))
            else:
                with transaction.atomic():
                    rerun_case_ids = list(
                        ProfileModerationCase.objects.select_for_update()
                        .filter(
                            id__in=case_ids,
                            status=ProfileModerationCase.STATUS_PENDING,
                            decision=ProfileModerationCase.DECISION_REVIEW,
                            is_automated=True,
                        )
                        .values_list("id", flat=True)
                    )
                    rerun_count = ProfileModerationCase.objects.filter(
                        id__in=rerun_case_ids,
                        status=ProfileModerationCase.STATUS_PENDING,
                        decision=ProfileModerationCase.DECISION_REVIEW,
                        is_automated=True,
                    ).update(
                        decision=ProfileModerationCase.DECISION_PENDING,
                        category=ProfileModerationCase.CATEGORY_OTHER,
                        confidence=None,
                        reason=_("Queued for AI moderation rerun."),
                        raw_response=None,
                        updated_at=timezone.now(),
                    )

                    def enqueue_moderation_cases():
                        for case_id in rerun_case_ids:
                            queue_profile_moderation_case(case_id)

                    transaction.on_commit(enqueue_moderation_cases)

                messages.success(
                    request,
                    _("Queued %(case_count)d moderation cases for AI rerun.")
                    % {"case_count": rerun_count},
                )
            return HttpResponseRedirect(request.get_full_path())

        case = get_object_or_404(
            ProfileModerationCase.objects.only("user_id"), pk=request.POST.get("case")
        )
        user = get_object_or_404(User.objects.select_for_update(), pk=case.user_id)
        case = get_object_or_404(
            ProfileModerationCase.objects.select_for_update(), pk=case.pk
        )
        case.user = user
        if action == "allow":
            if case.decision == ProfileModerationCase.DECISION_BLOCK:
                messages.error(
                    request,
                    _("Use Restore account to lift a profile moderation suspension."),
                )
            else:
                case.is_automated = False
                case.allow(moderator=moderator)
                messages.success(request, _("Profile moderation case allowed."))
        elif action == "disable":
            if user.is_active:
                case.is_automated = False
                case.disable_user(moderator=moderator)
                messages.success(
                    request, _("User disabled and public identity hidden.")
                )
        elif action == "restore":
            self.restore_account(request, user)
        else:
            messages.error(request, _("Unknown moderation action."))

        return HttpResponseRedirect(
            request.META.get("HTTP_REFERER", reverse("internal_profile_moderation"))
        )

    def restore_account(self, request, user):
        reason = request.POST.get("reason", "").strip()
        if (
            request.POST.get("confirm_restore") != "yes"
            or not reason
            or len(reason) > 1000
        ):
            messages.error(
                request,
                _(
                    "Confirm the account can be restored and give a reason of at most 1,000 characters."
                ),
            )
            return

        cases = ProfileModerationCase.objects.filter(user_id=user.pk)
        hidden_cases = cases.filter(public_identity_hidden=True)
        account_hidden_at = (
            hidden_cases.select_for_update()
            .order_by("-updated_at", "-pk")
            .values_list("updated_at", flat=True)
            .first()
        )
        if user.is_active or account_hidden_at is None:
            messages.error(
                request,
                _("This account has no profile moderation suspension to restore."),
            )
            return
        if request.POST.get("account_hidden_at") != account_hidden_at.isoformat():
            messages.error(
                request,
                _(
                    "The suspension changed. Reload the page and review the cases before restoring the account."
                ),
            )
            return
        if (
            cases.select_for_update()
            .filter(status=ProfileModerationCase.STATUS_PENDING)
            .exists()
        ):
            messages.error(
                request,
                _(
                    "Resolve pending profile moderation cases before restoring this account."
                ),
            )
            return

        if RegistrationProfile.objects.filter(user=user, activated=False).exists():
            messages.error(
                request,
                _("Verify the user's registration before restoring this account."),
            )
            return

        user.is_active = True
        user.save(update_fields=["is_active"])
        hidden_cases.update(public_identity_hidden=False, updated_at=timezone.now())
        LogEntry.objects.create(
            user=request.user,
            content_type=ContentType.objects.get_for_model(User),
            object_id=str(user.pk),
            object_repr=user.get_username(),
            action_flag=CHANGE,
            change_message=_("Restored account and public identity. Reason: %(reason)s")
            % {"reason": reason},
        )
        transaction.on_commit(lambda: dirty_profile_public_identity_for_user(user.pk))
        messages.success(request, _("Account and public identity restored."))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "profile_moderation"
        context["title"] = self.title
        context["target_filter"] = self.request.GET.get("target", "")
        context["status_filter"] = self.request.GET.get("status", "")
        context["decision_filter"] = self.request.GET.get("decision", "")
        context["category_filter"] = self.request.GET.get("category", "")
        context["search_query"] = self.request.GET.get("search", "")
        context["target_choices"] = ProfileModerationCase.TARGET_CHOICES
        context["status_choices"] = ProfileModerationCase.STATUS_CHOICES
        context["decision_choices"] = ProfileModerationCase.DECISION_CHOICES
        context["category_choices"] = ProfileModerationCase.CATEGORY_CHOICES
        cases = list(context["cases"])
        context["cases"] = cases
        context["bulk_disable_case_ids"] = [
            case.id for case in cases if case.user.is_active
        ]
        context["bulk_disable_user_count"] = len(
            {case.user_id for case in cases if case.user.is_active}
        )
        context["bulk_rerun_case_ids"] = [
            case.id
            for case in cases
            if case.status == ProfileModerationCase.STATUS_PENDING
            and case.decision == ProfileModerationCase.DECISION_REVIEW
            and case.is_automated
        ]

        query_params = self.request.GET.copy()
        if "page" in query_params:
            del query_params["page"]
        if query_params:
            query_string = query_params.urlencode()
            context["page_prefix"] = self.request.path + "?" + query_string + "&page="
            context["first_page_href"] = self.request.path + "?" + query_string
        else:
            context["page_prefix"] = self.request.path + "?page="
            context["first_page_href"] = self.request.path
        return context


InternalUsernameModeration = InternalProfileModeration


@require_POST
def unmute_user(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden()
    try:
        profile_id = int(request.POST.get("id"))
        profile = Profile.objects.get(id=profile_id)
    except Exception:
        return JsonResponse({"success": False, "error": "User not found"})

    profile.mute = False
    profile.mute_until = None
    profile.mute_reason = ""
    profile.save(update_fields=["mute", "mute_until", "mute_reason"])
    Profile.dirty_cache(profile.id)
    event.post(
        encrypt_channel("chat_" + str(profile.id)),
        {
            "type": "chat_unmuted",
        },
    )
    return JsonResponse({"success": True})
