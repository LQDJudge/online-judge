import csv
import io
from copy import deepcopy
import math
import random
from calendar import Calendar, SUNDAY
from collections import defaultdict, namedtuple
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import partial
from operator import attrgetter, itemgetter
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import (
    ImproperlyConfigured,
    PermissionDenied,
    ObjectDoesNotExist,
    ValidationError,
)
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    F,
    Max,
    Min,
    Prefetch,
    Q,
    When,
    Window,
)
from django.db.models.functions import RowNumber
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render
from django.template.defaultfilters import date as date_filter
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.decorators import method_decorator
from django.utils.html import format_html, escape, json_script
from django.utils.http import urlencode
from django.utils.safestring import mark_safe
from django.utils.timezone import make_aware
from django.utils.translation import gettext as _, gettext_lazy, ngettext
from django.views.decorators.cache import never_cache
from django.views.generic import ListView, TemplateView
from django.views.generic.detail import (
    BaseDetailView,
    DetailView,
    SingleObjectMixin,
    View,
)

from reversion import revisions
from reversion.models import Version

from judge import event_poster as event
from judge.views.comment import CommentableMixin
from judge.forms import (
    ContestCloneForm,
    ContestEditForm,
    ContestRowFormSet,
    CONTEST_EDIT_FIELD_SECTIONS,
)
from judge.utils.contest import maybe_trigger_contest_rescore
from judge.utils.public_visibility import is_site_public
from judge.services.contest_summary import calculate_summary, read_summary
from judge.services.official_school import school_map, school_for_profile
from judge.models.profile import get_profile_public_identity
from judge.models import (
    BestSubmission,
    Contest,
    ContestMoss,
    ContestAIReport,
    ContestAIResult,
    ContestParticipation,
    ContestProblem,
    ContestTag,
    ContestSubmission,
    Language,
    Organization,
    Problem,
    Profile,
    Quiz,
    QuizAttempt,
    Submission,
    ContestProblemClarification,
    ContestsSummary,
    OfficialContestCategory,
    OfficialContestLocation,
    Course,
    CourseContest,
)
from judge.models.course import EDITABLE_ROLES
from judge.models.contest import (
    get_contest_problem_ids,
    get_latest_contest_clarification_id,
    get_recent_contest_clarification_data,
)
from judge.models.contest_review import ContestPublicRequest
from judge.auto_review.workflow import publication_blockers
from judge.auto_review.presentation import publication_request_hint
from judge.auto_review.publication import (
    publication_decision_blockers,
    publish_without_review,
)
from judge.content_mutation import publication_confirmation_token
from judge.tasks import run_contest_ai_detection, run_moss
from judge.utils.identity import build_semantic_formset_plan
from judge.utils.celery import redirect_to_task_status
from judge.utils.hidden_results import (
    format_data_key,
    hidden_result_contest_problem_ids,
    hidden_result_problem_ids,
)
from judge.utils.history import RevisionDiffMixin
from judge.utils.opengraph import generate_opengraph
from judge.utils.tickets import unread_ticket_replies
from judge.utils.problems import (
    _get_result_data,
    contest_attempted_ids,
    contest_completed_ids,
    contest_problem_labels,
    get_contest_problems,
)
from judge.views.problem import SolvedProblemMixin
from judge.utils.stats import get_bar_chart, get_pie_chart, get_histogram
from judge.utils.diggpaginator import DiggPaginator
from judge.utils.views import (
    DiggPaginatorMixin,
    QueryStringSortMixin,
    SingleObjectFormView,
    TitleMixin,
    generic_message,
    paginate_query_context,
)
from judge.widgets import HeavyPreviewPageDownWidget
from judge.views.pagevote import PageVoteDetailView
from judge.views.bookmark import BookMarkDetailView

__all__ = [
    "ContestList",
    "ContestDetail",
    "ContestProblems",
    "ContestRanking",
    "ContestJoin",
    "ContestLeave",
    "ContestCalendar",
    "ContestClone",
    "ContestStats",
    "ContestMossView",
    "ContestMossDelete",
    "ContestParticipationList",
    "ContestParticipationDisqualify",
    "get_ranking_queryset",
    "get_contest_problems",
    "build_ranking_profiles",
    "compute_ranks",
    "ContestClarificationView",
    "OfficialContestList",
    "RecommendedContestList",
    "ContestProblemset",
]


def _find_contest(request, key):
    try:
        contest = Contest.objects.get(key=key)
        private_check = not contest.public_scoreboard
        if private_check and not contest.is_accessible_by(request.user):
            raise ObjectDoesNotExist()
    except ObjectDoesNotExist:
        return (
            generic_message(
                request,
                _("No such contest"),
                _('Could not find a contest with the key "%s".') % key,
                status=404,
            ),
            False,
        )
    return contest, True


class ContestListMixin(object):
    official = False
    include_official_live = False

    def get_queryset(self):
        q = Contest.get_visible_contests(self.request.user, show_own_contests_only=True)
        if self.official:
            q = q.filter(official__isnull=False).select_related(
                "official", "official__category", "official__location"
            )
        elif self.include_official_live:
            q = q.select_related("official", "official__category", "official__location")
        else:
            q = q.filter(official__isnull=True)
        return q


class ContestList(
    QueryStringSortMixin, DiggPaginatorMixin, TitleMixin, ContestListMixin, ListView
):
    model = Contest
    paginate_by = 10
    template_name = "contest/list.html"
    title = gettext_lazy("Contests")
    all_sorts = frozenset(("name", "user_count", "start_time"))
    default_desc = frozenset(("name", "user_count"))
    context_object_name = "contests"
    contest_list_path = None
    include_official_live = True
    prefetch_list_metadata = True
    prefetch_organization_metadata = True

    def get_default_sort_order(self, request):
        if request.GET.get("contest") and settings.ENABLE_FTS:
            return "-relevance"
        if self.current_tab == "future":
            return "start_time"
        return "-start_time"

    @cached_property
    def _now(self):
        return timezone.now()

    def GET_with_session(self, request, key):
        if request.GET.get("filters") == "1":
            return request.GET.get(key) == "1"
        if key not in request.GET:
            return request.session.get(key, False)
        return request.GET.get(key) == "1"

    def setup_contest_list(self, request):
        self.contest_query = request.GET.get("contest", "")

        self.hide_organization_contests = 0
        if self.GET_with_session(request, "hide_organization_contests"):
            self.hide_organization_contests = 1

        self.show_only_rated_contests = 0
        if self.GET_with_session(request, "show_only_rated_contests"):
            self.show_only_rated_contests = 1

        self.org_query = []
        if request.GET.get("orgs") and request.profile:
            try:
                self.org_query = list(map(int, request.GET.getlist("orgs")))
                if not request.user.is_superuser:
                    member_org_ids = set(
                        request.profile.organizations.values_list("id", flat=True)
                    )
                    self.org_query = [
                        org_id for org_id in self.org_query if org_id in member_org_ids
                    ]
            except ValueError:
                pass

        # An explicit group takes precedence over the hide filter in shared URLs.
        if self.org_query:
            self.hide_organization_contests = 0
        if request.GET.get("filters") == "1":
            request.session["hide_organization_contests"] = bool(
                self.hide_organization_contests
            )
            request.session["show_only_rated_contests"] = bool(
                self.show_only_rated_contests
            )

    def get(self, request, *args, **kwargs):
        tab_priority = ("active", "current", "future", "past")
        requested_tab = self.request.GET.get("tab")
        fallback_tab = "active" if self.request.user.is_authenticated else "current"
        if requested_tab == "active" and not request.user.is_authenticated:
            requested_tab = None
        self.requested_status_tab = (
            requested_tab if requested_tab in tab_priority else None
        )
        self.current_tab = self.requested_status_tab or fallback_tab
        self.setup_contest_list(request)

        return super(ContestList, self).get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        to_update = ("hide_organization_contests", "show_only_rated_contests")
        for key in to_update:
            if key in request.GET:
                val = request.GET.get(key) == "1"
                request.session[key] = val
            else:
                request.session[key] = False
        return HttpResponseRedirect(request.get_full_path())

    def extra_queryset_filters(self, queryset):
        return queryset

    def _get_queryset(self):
        queryset = super(ContestList, self).get_queryset()
        if self.prefetch_list_metadata:
            queryset = queryset.prefetch_related(
                "tags",
                Prefetch(
                    "course",
                    queryset=CourseContest.objects.select_related("course"),
                ),
            )

        if self.contest_query:
            substr_queryset = queryset.filter(
                Q(key__icontains=self.contest_query)
                | Q(name__icontains=self.contest_query)
            )
            if settings.ENABLE_FTS:
                queryset = (
                    queryset.search(self.contest_query).extra(order_by=["-relevance"])
                    | substr_queryset
                )
            else:
                queryset = substr_queryset
        if not self.org_query and self.request.organization:
            self.org_query = [self.request.organization.id]
        if self.hide_organization_contests:
            queryset = queryset.filter(organizations=None, is_in_course=False)
        if self.show_only_rated_contests:
            queryset = queryset.filter(is_rated=True)
        if self.org_query:
            queryset = queryset.filter(organizations__in=self.org_query)
        queryset = self.extra_queryset_filters(queryset)
        return queryset

    def _get_past_contests_queryset(self):
        queryset = self._get_queryset().filter(end_time__lt=self._now)
        if self.include_official_live and not self.official:
            queryset = queryset.filter(official__isnull=True)
        return queryset.order_by(self.order, "key")

    @cached_property
    def _recommended_contests_queryset(self):
        """Get recommended contests for the current user. Computed once per request."""
        use_ml = getattr(settings, "USE_ML", False)
        if use_ml:
            from judge.utils.contest_recommendation import (
                get_recommended_contests,
                get_recommended_contests_for_anonymous,
            )

            if self.request.user.is_authenticated and self.request.profile:
                scored = get_recommended_contests(self.request.profile, limit=100)
                if scored:
                    contest_ids = [cid for cid, _ in scored]
                    preserved = Case(
                        *[When(pk=pk, then=pos) for pos, pk in enumerate(contest_ids)]
                    )
                    return Contest.objects.filter(id__in=contest_ids).order_by(
                        preserved
                    )

            contest_ids = get_recommended_contests_for_anonymous(limit=100)
            if not contest_ids:
                return Contest.objects.none()
            return Contest.objects.filter(id__in=contest_ids).order_by(
                "-user_count", "key"
            )

        queryset = Contest.objects.filter(
            is_visible=True,
            is_private=False,
            is_organization_private=False,
            is_in_course=False,
        )
        if self.request.user.is_authenticated and self.request.profile:
            participated_ids = ContestParticipation.objects.filter(
                user=self.request.profile
            ).values_list("contest_id", flat=True)
            queryset = queryset.exclude(id__in=participated_ids)

        contest_ids = list(queryset.values_list("id", flat=True))
        if not contest_ids:
            return Contest.objects.none()

        rng = random.Random(timezone.localdate().isoformat())
        rng.shuffle(contest_ids)
        contest_ids = contest_ids[:100]
        preserved = Case(*[When(pk=pk, then=pos) for pos, pk in enumerate(contest_ids)])
        return Contest.objects.filter(id__in=contest_ids).order_by(preserved)

    def _active_participations(self):
        return ContestParticipation.objects.filter(
            virtual=0,
            user=self.request.profile,
            contest__start_time__lte=self._now,
            contest__end_time__gte=self._now,
        ).select_related(
            "contest",
            "contest__official",
            "contest__official__category",
            "contest__official__location",
        )

    @cached_property
    def _active_contests_ids(self):
        return [
            participation.contest_id
            for participation in self._active_participations().select_related("contest")
            if not participation.ended
        ]

    def _get_current_contests_queryset(self):
        return (
            self._get_queryset()
            .filter(start_time__lte=self._now, end_time__gte=self._now)
            .order_by(self.order, "key")
        )

    def _get_future_contests_queryset(self):
        return (
            self._get_queryset()
            .filter(start_time__gt=self._now)
            .order_by(self.order, "key")
        )

    def _get_active_participations_queryset(self):
        active_contests = (
            self._get_queryset()
            .filter(id__in=self._active_contests_ids)
            .order_by(self.order, "key")
        )
        ordered_ids = list(active_contests.values_list("id", flat=True))

        participations = (
            self._active_participations()
            .filter(contest_id__in=ordered_ids)
            .prefetch_related(
                "contest__tags",
                Prefetch(
                    "contest__course",
                    queryset=CourseContest.objects.select_related("course"),
                ),
            )
        )
        order_by_id = {
            contest_id: position for position, contest_id in enumerate(ordered_ids)
        }
        participations = sorted(
            participations,
            key=lambda participation: order_by_id[participation.contest_id],
        )
        return participations

    def _get_tab_counts(self):
        active_count = 0
        if self.request.user.is_authenticated:
            active_count = (
                self._get_queryset().filter(id__in=self._active_contests_ids).count()
            )
        past_filter = Q(end_time__lt=self._now)
        if self.include_official_live and not self.official:
            past_filter &= Q(official__isnull=True)
        temporal_counts = (
            self._get_queryset()
            .values("id", "start_time", "end_time")
            .aggregate(
                current=Count(
                    "id",
                    filter=Q(start_time__lte=self._now, end_time__gte=self._now),
                    distinct=True,
                ),
                future=Count("id", filter=Q(start_time__gt=self._now), distinct=True),
                past=Count("id", filter=past_filter, distinct=True),
            )
        )
        return {
            "active": active_count,
            "current": temporal_counts["current"],
            "future": temporal_counts["future"],
            "past": temporal_counts["past"],
        }

    def _add_contest_card_context(self, context):
        rendered_contests = [
            item.contest if isinstance(item, ContestParticipation) else item
            for item in context["contests"]
        ]
        contest_ids = [contest.id for contest in rendered_contests]

        if self.prefetch_organization_metadata:
            Contest.prefetch_organization_ids(*contest_ids)

        spectatable_contest_ids = set()
        if self.request.profile:
            live_contest_ids = [
                contest.id
                for contest in rendered_contests
                if contest.start_time <= self._now <= contest.end_time
            ]
            if live_contest_ids:
                spectatable_contest_ids = set(
                    Contest.objects.filter(id__in=live_contest_ids)
                    .filter(
                        Q(authors=self.request.profile)
                        | Q(curators=self.request.profile)
                        | Q(testers=self.request.profile)
                        | Q(
                            pk__in=ContestParticipation.objects.filter(
                                user=self.request.profile,
                                virtual=ContestParticipation.LIVE,
                                ended_early_at__isnull=False,
                            ).values("contest_id")
                        )
                    )
                    .values_list("id", flat=True)
                    .distinct()
                )
        context["spectatable_contest_ids"] = spectatable_contest_ids
        context["contest_progress"] = self._get_past_contest_progress(rendered_contests)
        return context

    def _get_past_contest_progress(self, contests):
        if not self.request.profile:
            return {}

        past_contest_ids = [
            contest.id for contest in contests if contest.end_time < self._now
        ]
        if not past_contest_ids:
            return {}

        contest_rows = list(
            ContestProblem.objects.filter(contest_id__in=past_contest_ids).values(
                "contest_id",
                "problem_id",
                "points",
                "partial",
                "is_result_hidden",
            )
        )

        # Omit the entire contest if any result is hidden.
        excluded_contest_ids = {
            row["contest_id"] for row in contest_rows if row["is_result_hidden"]
        }
        problem_rows = [
            row
            for row in contest_rows
            if row["contest_id"] not in excluded_contest_ids
            and row["problem_id"] is not None
        ]
        if not problem_rows:
            return {}

        problem_ids = {row["problem_id"] for row in problem_rows}
        best_rows = list(
            BestSubmission.objects.filter(
                user=self.request.profile,
                problem_id__in=problem_ids,
                case_total__gt=0,
            ).values("problem_id", "points", "case_total")
        )

        best_by_problem = {row["problem_id"]: row for row in best_rows}

        achieved_by_contest = defaultdict(float)
        total_by_contest = defaultdict(float)
        for row in problem_rows:
            contest_id = row["contest_id"]
            contest_points = float(row["points"] or 0)
            total_by_contest[contest_id] += contest_points

            best = best_by_problem.get(row["problem_id"])
            if not best or not best["case_total"]:
                continue
            ratio = max(0.0, min(float(best["points"]) / best["case_total"], 1.0))
            if not row["partial"] and ratio < 1.0:
                continue
            achieved_by_contest[contest_id] += ratio * contest_points

        return {
            contest_id: {
                "achieved": round(achieved_by_contest[contest_id], 3),
                "total": total,
            }
            for contest_id, total in total_by_contest.items()
            if total > 0
        }

    def get_queryset(self):
        if not hasattr(self, "tab_counts"):
            original_tab = self.current_tab
            self.tab_counts = self._get_tab_counts()
            tab_priority = ("active", "current", "future", "past")
            available_tabs = [
                tab for tab in tab_priority if self.tab_counts.get(tab, 0) > 0
            ]
            if not self.requested_status_tab and available_tabs:
                self.current_tab = available_tabs[0]
            if self.current_tab != original_tab:
                requested_order = self.request.GET.get("order", "")
                if requested_order.lstrip("-") not in self.all_sorts:
                    self.order = self.get_default_sort_order(self.request)

        if self.current_tab == "past":
            return self._get_past_contests_queryset()
        elif self.current_tab == "current":
            return self._get_current_contests_queryset()
        elif self.current_tab == "future":
            return self._get_future_contests_queryset()
        else:  # Default to active
            return self._get_active_participations_queryset()

    def get_context_data(self, **kwargs):
        context = super(ContestList, self).get_context_data(**kwargs)

        context["current_tab"] = self.current_tab

        tab_counts = getattr(self, "tab_counts", None)
        if tab_counts is None:
            tab_counts = self._get_tab_counts()
        context["has_contest_filters"] = bool(
            self.contest_query.strip()
            or self.hide_organization_contests
            or self.show_only_rated_contests
            or (
                not self.contest_list_path
                and self.org_query
                and self.request.GET.get("orgs")
            )
        )
        context["active_count"] = tab_counts["active"]
        context["current_count"] = tab_counts["current"]
        context["future_count"] = tab_counts["future"]
        context["past_count"] = tab_counts["past"]
        context["now"] = self._now
        context["contest_list_path"] = self.contest_list_path
        context["first_page_href"] = "."
        context["contest_query"] = self.contest_query
        context["org_query"] = self.org_query
        context["hide_organization_contests"] = int(self.hide_organization_contests)
        context["show_only_rated_contests"] = int(self.show_only_rated_contests)
        context["active_contest_ids"] = (
            set(self._active_contests_ids)
            if self.request.user.is_authenticated
            and self.current_tab in ("active", "current")
            else set()
        )
        if self.prefetch_organization_metadata and self.request.profile:
            context["organizations"] = self.request.profile.get_organizations()
        context["page_type"] = "list"
        context["selected_order"] = self.request.GET.get("order")
        context["all_sort_options"] = [
            ("start_time", _("Start time (asc.)")),
            ("-start_time", _("Start time (desc.)")),
            ("name", _("Name (asc.)")),
            ("-name", _("Name (desc.)")),
            ("user_count", _("User count (asc.)")),
            ("-user_count", _("User count (desc.)")),
        ]
        if hasattr(self, "requested_status_tab"):
            query = self.request.GET.copy()
            query.pop("page", None)
            list_url = self.contest_list_path or reverse("contest_list")
            tab_links = {}
            for tab in ("active", "current", "future", "past"):
                query["tab"] = tab
                tab_links[tab] = f"{list_url}?{query.urlencode()}"
            context["contest_status_tab_links"] = tab_links

            default_order = self.get_default_sort_order(self.request)
            if default_order == "-relevance":
                context["all_sort_options"].insert(0, ("-relevance", _("Relevance")))
            context["default_contest_order"] = default_order
            context["effective_contest_order"] = self.order
            if self.contest_list_path:
                first_page = tab_links[self.current_tab]
                context.update(
                    first_page_href=first_page, page_prefix=f"{first_page}&page="
                )
        context.update(self.get_sort_context(first_page_path=self.contest_list_path))
        if not self.contest_list_path:
            context.update(self.get_sort_paginate_context())
        return self._add_contest_card_context(context)


class PrivateContestError(Exception):
    def __init__(self, name, is_private, is_organization_private, orgs):
        self.name = name
        self.is_private = is_private
        self.is_organization_private = is_organization_private
        self.orgs = orgs


def contest_navigation(request, contest):
    """Shared sidebar permissions for contest pages and problem ticket views."""
    manage = contest.can_manage_activity_by(request.user)
    hidden = contest.format.has_hidden_subtasks
    return {
        "contest": contest,
        "now": timezone.now(),
        "can_access": contest.is_accessible_by(request.user),
        "can_edit": contest.is_editable_by(request.user),
        "can_view_editor": manage,
        "can_manage_contest_activity": manage,
        "can_view_clarifications": can_view_contest_clarifications(contest, request),
        "has_moss_api_key": settings.MOSS_API_KEY is not None,
        "has_ai_detector": bool(settings.AI_DETECTOR_MODEL_PATH),
        "contest_has_hidden_subtasks": hidden,
        "show_final_ranking": manage
        and (hidden or contest.contest_problems.filter(is_result_hidden=True).exists()),
        "is_clonable": is_contest_clonable(request, contest),
    }


class ContestMixin(object):
    context_object_name = "contest"
    model = Contest
    slug_field = "key"
    slug_url_kwarg = "contest"

    @cached_property
    def is_editor(self):
        if not self.request.user.is_authenticated:
            return False
        return self.request.profile.id in self.object.editor_ids

    @cached_property
    def is_tester(self):
        if not self.request.user.is_authenticated:
            return False
        return self.request.profile.id in self.object.tester_ids

    @cached_property
    def can_edit(self):
        return self.object.is_editable_by(self.request.user)

    @cached_property
    def can_access(self):
        return self.object.is_accessible_by(self.request.user)

    @cached_property
    def active_participation(self):
        if self.request.in_contest:
            participation = self.request.participation
            if participation.contest_id == self.object.id:
                return participation
        return None

    @cached_property
    def can_view_problemset(self):
        return self.object.can_view_problemset(
            self.request.user, self.active_participation
        )

    def should_bypass_access_check(self, contest):
        return False

    def get_context_data(self, **kwargs):
        context = super(ContestMixin, self).get_context_data(**kwargs)
        if self.request.user.is_authenticated:
            try:
                context["live_participation"] = (
                    self.request.profile.contest_history.get(
                        contest=self.object,
                        virtual=ContestParticipation.LIVE,
                    )
                )
            except ContestParticipation.DoesNotExist:
                context["live_participation"] = None
                context["has_joined"] = False
            else:
                context["has_joined"] = True
        else:
            context["live_participation"] = None
            context["has_joined"] = False

        context["is_editor"] = self.is_editor
        context["is_tester"] = self.is_tester
        context.update(contest_navigation(self.request, self.object))

        if not self.object.og_image or not self.object.summary:
            metadata = generate_opengraph(
                "generated-meta-contest:%d" % self.object.id,
                self.object.description,
            )
        context["meta_description"] = self.object.summary or metadata[0]
        context["og_image"] = self.object.og_image or metadata[1]
        context["logo_override_image"] = self.object.logo_override_image
        context["organizations"] = self.object.get_visible_organizations(
            self.request.user
        )

        if not context["logo_override_image"] and len(context["organizations"]) > 0:
            org_image = context["organizations"][0].get_organization_image_url()
            if org_image:
                context["logo_override_image"] = org_image

        return context

    def contest_access_check(self, contest):
        try:
            contest.access_check(self.request.user)
        except Contest.PrivateContest:
            raise PrivateContestError(
                contest.name,
                contest.is_private,
                contest.is_organization_private,
                contest.organizations.all(),
            )
        except Contest.Inaccessible:
            raise Http404()

    def get_object(self, queryset=None):
        contest = super(ContestMixin, self).get_object(queryset)
        profile = self.request.profile

        if (
            profile is not None
            and ContestParticipation.objects.filter(
                id=profile.current_contest_id, contest_id=contest.id
            ).exists()
        ):
            return contest

        if self.should_bypass_access_check(contest):
            return contest

        self.contest_access_check(contest)

        return contest

    def dispatch(self, request, *args, **kwargs):
        try:
            return super(ContestMixin, self).dispatch(request, *args, **kwargs)
        except Http404:
            key = kwargs.get(self.slug_url_kwarg, None)
            if key:
                return generic_message(
                    request,
                    _("No such contest"),
                    _('Could not find a contest with the key "%s".') % key,
                )
            else:
                return generic_message(
                    request, _("No such contest"), _("Could not find such contest.")
                )
        except PrivateContestError as e:
            return render(
                request,
                "contest/private.html",
                {
                    "error": e,
                    "title": _('Access to contest "%s" denied') % e.name,
                },
                status=403,
            )


class ContestDetail(
    ContestMixin,
    TitleMixin,
    SolvedProblemMixin,
    CommentableMixin,
    DetailView,
    PageVoteDetailView,
    BookMarkDetailView,
):
    template_name = "contest/contest.html"

    def get_title(self):
        return self.object.name

    @cached_property
    def profile(self):
        if not self.request.user.is_authenticated:
            return None
        return self.request.profile

    @cached_property
    def in_contest(self):
        return self.request.in_contest

    def _is_editable_organization(self, organization):
        if self.request.profile.can_edit_organization(organization):
            return True
        if self.request.profile in organization and self.object.is_editable_by(
            self.request.user
        ):
            return True
        return False

    def get_editable_organizations(self):
        if not self.request.profile:
            return []
        res = []
        for organization in self.object.get_organizations():
            if self._is_editable_organization(organization):
                res.append(organization)
        return res

    def get_context_data(self, **kwargs):
        context = super(ContestDetail, self).get_context_data(**kwargs)
        contest_problem_ids = get_contest_problem_ids(self.object.id)
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE, *contest_problem_ids
        )
        context["contest_problems"] = Problem.get_cached_instances(*contest_problem_ids)
        context["problems"] = context["contest_problems"]
        context["editable_organizations"] = self.get_editable_organizations()

        # Get quizzes in this contest
        contest_quizzes = (
            ContestProblem.objects.filter(contest=self.object, quiz__isnull=False)
            .select_related("quiz")
            .order_by("order")
        )
        context["contest_quizzes"] = contest_quizzes
        context["result_hidden_contest_quiz_ids"] = set(
            cq.id for cq in contest_quizzes if cq.is_result_hidden
        )

        if self.object.is_in_course:
            course = CourseContest.get_course_of_contest(self.object)
            context["course"] = course
            context["is_editable_course"] = Course.is_editable_by(
                course, self.request.profile
            )

        is_in_viewed_contest = (
            self.request.in_contest
            and self.request.participation.contest_id == self.object.id
        )
        # User's quiz attempt data for display
        if self.profile and is_in_viewed_contest:
            quiz_user_data = {}
            for cq in context["contest_quizzes"]:
                attempts = QuizAttempt.objects.filter(
                    quiz=cq.quiz,
                    user=self.profile,
                    contest_participation=self.request.participation,
                    is_submitted=True,
                )
                best = attempts.order_by("-score").first()
                contest_score = None
                if best and best.score is not None and best.max_score:
                    contest_score = (
                        float(best.score) / float(best.max_score) * cq.points
                    )
                quiz_user_data[cq.quiz.id] = {
                    "best_score": contest_score,
                    "best_attempt_id": best.id if best else None,
                    "attempt_count": attempts.count(),
                }
            context["quiz_user_data"] = quiz_user_data

        context["has_hidden_subtasks"] = self.object.format.has_hidden_subtasks
        context["hide_contest_scoreboard"] = self.object.scoreboard_visibility in (
            self.object.SCOREBOARD_AFTER_CONTEST,
            self.object.SCOREBOARD_AFTER_PARTICIPATION,
        )

        context["result_hidden_problem_ids"] = hidden_result_problem_ids(
            self.object, self.request.user
        )

        if self.profile:
            if is_in_viewed_contest:
                context["completed_problem_ids"] = self.get_completed_problems()
                context["attempted_problems"] = self.get_attempted_problems()
            else:
                from judge.utils.problems import user_attempted_ids, user_completed_ids

                context["completed_problem_ids"] = user_completed_ids(self.profile)
                context["attempted_problems"] = user_attempted_ids(self.profile)

        context = self.get_comment_context(context)

        return context


class ContestProblems(ContestMixin, TitleMixin, DetailView):
    template_name = "contest/problems.html"

    def get_title(self):
        return _("Problems in %s") % self.object.name

    def get_context_data(self, **kwargs):
        if not self.object.can_see_problems(self.request.user):
            raise Http404()
        context = super().get_context_data(**kwargs)
        contest = self.object
        entries = get_contest_problems(contest)
        contest_problems = [entry for entry in entries if entry.problem_id]
        contest_quizzes = [entry for entry in entries if entry.quiz_id]
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE,
            *(entry.problem_id for entry in contest_problems),
        )
        context["contest_problems"] = contest_problems
        context["contest_item_indices"] = {
            entry.id: index for index, entry in enumerate(entries)
        }
        context["contest_quizzes"] = contest_quizzes
        context["result_hidden_contest_quiz_ids"] = set(
            cq.id for cq in contest_quizzes if cq.is_result_hidden
        )

        # User's quiz attempt data for display
        participation = self.active_participation
        if participation is not None and contest_quizzes:
            quiz_points = {entry.quiz_id: entry.points for entry in contest_quizzes}
            best_attempts = (
                QuizAttempt.objects.filter(
                    quiz_id__in=quiz_points,
                    user=self.request.profile,
                    contest_participation=participation,
                    is_submitted=True,
                )
                .annotate(
                    attempt_count=Window(Count("id"), partition_by="quiz_id"),
                    rank=Window(
                        RowNumber(),
                        partition_by="quiz_id",
                        order_by=[F("score").desc(nulls_last=True), F("id").asc()],
                    ),
                )
                .filter(rank=1)
                .order_by()
            )
            quiz_user_data = {}
            for best in best_attempts:
                contest_score = None
                if best.score is not None and best.max_score:
                    contest_score = (
                        float(best.score)
                        / float(best.max_score)
                        * quiz_points[best.quiz_id]
                    )
                quiz_user_data[best.quiz_id] = {
                    "best_score": contest_score,
                    "best_attempt_id": best.id,
                    "attempt_count": best.attempt_count,
                }
            context["quiz_user_data"] = quiz_user_data

        context["is_in_contest"] = participation is not None
        context["can_view_problemset"] = self.can_view_problemset

        context["has_hidden_subtasks"] = contest.format.has_hidden_subtasks
        context["hide_contest_scoreboard"] = contest.scoreboard_visibility in (
            contest.SCOREBOARD_AFTER_CONTEST,
            contest.SCOREBOARD_AFTER_PARTICIPATION,
        )

        context["result_hidden_problem_ids"] = hidden_result_problem_ids(
            contest, self.request.user
        )

        if participation is not None and not contest.format.has_hidden_subtasks:
            context["completed_problem_ids"] = contest_completed_ids(participation)
            context["attempted_problems"] = contest_attempted_ids(participation)

        return context


class ContestUpdates(ContestMixin, TitleMixin, DetailView):
    template_name = "contest/updates.html"

    def get_title(self):
        return _("Updates for %s") % self.object.name

    def get_context_data(self, **kwargs):
        contest = self.object
        if not contest.use_clarifications or not can_view_contest_clarifications(
            contest, self.request
        ):
            raise PermissionDenied()
        context = super().get_context_data(**kwargs)
        context["problem_labels"] = contest_problem_labels(contest)
        context["clarifications"] = (
            ContestProblemClarification.for_contest(contest.pk)
            .select_related("problem__problem")
            .order_by("-date", "-pk")
        )
        return context


def can_view_contest_clarifications(contest, request):
    user = request.user
    if not user.is_authenticated:
        return False
    if (
        getattr(request, "in_contest", False)
        and getattr(request, "participation", None) is not None
        and request.participation.contest_id == contest.id
    ):
        return True
    if contest.can_manage_activity_by(user):
        return True
    if user.has_perm("judge.see_private_contest"):
        return True

    profile = request.profile
    return profile is not None and profile.id in contest.tester_ids


def is_contest_clonable(request, contest):
    if not request.profile:
        return False

    if (
        not request.profile.get_admin_organization_ids()
        and not Course.objects.filter(
            courserole__user=request.profile,
            courserole__role__in=EDITABLE_ROLES,
        ).exists()
    ):
        return False

    # A clone gives its organizer access to the original problem statements.
    if contest.end_time is None or contest._now <= contest.end_time + timedelta(days=1):
        return (
            request.user.is_superuser
            or contest.authors.filter(pk=request.profile.pk).exists()
        )

    return (
        not contest.access_code
        or request.user.has_perm("judge.clone_contest")
        or contest.can_manage_activity_by(request.user)
    )


class ContestClone(ContestMixin, TitleMixin, SingleObjectFormView):
    title = _("Clone Contest")
    template_name = "contest/clone.html"
    form_class = ContestCloneForm

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not is_contest_clonable(self.request, contest):
            raise Http404()
        return contest

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["org_choices"] = tuple(
            Organization.objects.filter(admins=self.request.profile).values_list(
                "id", "name"
            )
        )
        kwargs["course_choices"] = tuple(
            Course.objects.filter(
                courserole__user=self.request.profile,
                courserole__role__in=EDITABLE_ROLES,
            ).values_list("id", "name")
        )
        kwargs["profile"] = self.request.profile
        return kwargs

    def form_valid(self, form):
        tags = self.object.tags.all()
        private_contestants = self.object.private_contestants.all()
        view_contest_scoreboard = self.object.view_contest_scoreboard.all()
        contest_problems = self.object.contest_problems.all()

        contest = deepcopy(self.object)

        contest.pk = None
        contest.is_visible = False
        contest.is_locked = False
        contest.user_count = 0
        contest.key = form.cleaned_data["key"]
        contest.is_rated = False
        contest.save()

        contest.tags.set(tags)
        contest.private_contestants.set(private_contestants)
        contest.view_contest_scoreboard.set(view_contest_scoreboard)
        contest.authors.add(self.request.profile)

        target_type = form.cleaned_data["target_type"]
        if target_type == "organization":
            contest.is_in_course = False
            organization = form.cleaned_data["organization"]
            contest.organizations.set([organization])
        elif target_type == "course":
            course = form.cleaned_data["course"]
            contest.is_in_course = True
            contest.organizations.clear()

            # Create a CourseContest entry that links the cloned contest to the course
            CourseContest.objects.create(
                course=course,
                contest=contest,
                order=CourseContest.objects.filter(course=course).count() + 1,
                points=0,  # Default points, can be adjusted as needed
            )
        else:
            raise Http404("Invalid target type selected.")

        redirect_url = reverse("contest_edit", args=(contest.key,))

        for problem in contest_problems:
            problem.contest = contest
            problem.pk = None
        ContestProblem.objects.bulk_create(contest_problems)

        contest.save()

        return HttpResponseRedirect(redirect_url)


class ContestAccessDenied(Exception):
    pass


class ContestAccessCodeForm(forms.Form):
    access_code = forms.CharField(max_length=255)

    def __init__(self, *args, **kwargs):
        super(ContestAccessCodeForm, self).__init__(*args, **kwargs)
        self.fields["access_code"].widget.attrs.update({"autocomplete": "off"})


class ContestJoin(LoginRequiredMixin, ContestMixin, BaseDetailView):
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.ask_for_access_code()

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = (
            ContestAccessCodeForm(request.POST)
            if "access_code" in request.POST
            else None
        )
        access_code = (
            form.cleaned_data["access_code"]
            if form is not None and form.is_valid()
            else None
        )
        try:
            return self.join_contest(request, access_code)
        except ContestAccessDenied:
            if form is not None:
                return self.ask_for_access_code(form)
            return HttpResponseRedirect(request.path)

    @transaction.atomic
    def join_contest(self, request, access_code=None):
        contest = self.object

        if not contest.can_join and not (self.is_editor or self.is_tester):
            return generic_message(
                request,
                _("Contest not ongoing"),
                _('"%s" is not currently ongoing.') % contest.name,
            )

        profile = request.profile

        if (
            not request.user.is_superuser
            and contest.banned_users.filter(id=profile.id).exists()
        ):
            return generic_message(
                request,
                _("Banned from joining"),
                _(
                    "You have been declared persona non grata for this contest. "
                    "You are permanently barred from joining this contest."
                ),
            )

        requires_access_code = (
            not self.can_edit
            and contest.access_code
            and access_code != contest.access_code
        )
        if contest.ended and requires_access_code:
            raise ContestAccessDenied()

        # Serialize this user's joins so concurrent virtual starts allocate distinct IDs.
        current_id = profile.lock_current_contest_id()
        if current_id is not None:
            current = ContestParticipation.objects.select_related("contest").get(
                pk=current_id
            )
            if current.contest_id != contest.pk and current.requires_explicit_finish:
                return generic_message(
                    request,
                    _("Finish your current contest"),
                    _("End your attempt in %(contest)s before joining another contest.")
                    % {"contest": current.contest.name},
                    409,
                )
        if contest.ended:
            last_virtual_id = ContestParticipation.objects.filter(
                contest=contest, user=profile, virtual__gt=0
            ).aggregate(last_virtual_id=Max("virtual"))["last_virtual_id"]
            participation = ContestParticipation.objects.create(
                contest=contest,
                user=profile,
                virtual=(last_virtual_id or 0) + 1,
                real_start=timezone.now(),
            )
        else:
            SPECTATE = ContestParticipation.SPECTATE
            LIVE = ContestParticipation.LIVE
            try:
                participation = ContestParticipation.objects.get(
                    contest=contest,
                    user=profile,
                    virtual=(SPECTATE if self.is_editor or self.is_tester else LIVE),
                )
            except ContestParticipation.DoesNotExist:
                if requires_access_code:
                    raise ContestAccessDenied()

                participation = ContestParticipation.objects.create(
                    contest=contest,
                    user=profile,
                    virtual=(SPECTATE if self.is_editor or self.is_tester else LIVE),
                    real_start=timezone.now(),
                )
            else:
                if participation.ended:
                    participation = ContestParticipation.objects.get_or_create(
                        contest=contest,
                        user=profile,
                        virtual=SPECTATE,
                        defaults={"real_start": timezone.now()},
                    )[0]

        profile.current_contest = participation
        profile.save(update_fields=["current_contest"])
        contest._updating_stats_only = True
        contest.update_user_count()
        return HttpResponseRedirect(reverse("contest_problems", args=(contest.key,)))

    def ask_for_access_code(self, form=None):
        contest = self.object
        return render(
            self.request,
            "contest/access_code.html",
            {
                "form": form if form is not None else ContestAccessCodeForm(),
                "wrong_code": form is not None and form.is_valid(),
                "title": _('Enter access code for "%s"') % contest.name,
                "virtual_duration": contest.virtual_duration if contest.ended else None,
            },
        )


class ContestLeave(LoginRequiredMixin, ContestMixin, BaseDetailView):
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        contest = self.get_object()
        profile = request.profile
        current_id = profile.lock_current_contest_id()
        participation = (
            ContestParticipation.objects.select_related("contest")
            .filter(pk=current_id, contest=contest, user=profile)
            .first()
        )
        if participation is None:
            return generic_message(
                request,
                _("No such contest"),
                _('You are not in contest "%s".') % contest.key,
                404,
            )

        confirmation = request.POST.get("finish_attempt")
        if participation.requires_explicit_finish:
            if confirmation != str(participation.pk):
                return render(
                    request,
                    "contest/confirm-finish.html",
                    {
                        "title": _("End attempt"),
                        "contest": contest,
                        "participation": participation,
                    },
                )
            # Quiz deadlines are snapshotted at start. Cap them too so an open
            # tab cannot keep saving answers after the official attempt ends.
            finished_at = timezone.now()
            QuizAttempt.objects.filter(
                contest_participation=participation,
                is_submitted=False,
                deadline_initialized=True,
            ).filter(
                Q(deadline_at__isnull=True) | Q(deadline_at__gt=finished_at)
            ).update(
                deadline_at=finished_at
            )
            participation.ended_early_at = finished_at
            participation.save(update_fields=["ended_early_at"])
        elif confirmation is not None:
            # A second tab may already have switched to a spectator or virtual attempt.
            return HttpResponseRedirect(reverse("contest_view", args=(contest.key,)))

        profile.current_contest = None
        profile.save(update_fields=["current_contest"])
        return HttpResponseRedirect(reverse("contest_view", args=(contest.key,)))


ContestDay = namedtuple("ContestDay", "date weekday is_pad is_today starts ends oneday")


class ContestCalendar(TitleMixin, TemplateView):
    firstweekday = SUNDAY
    weekday_classes = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]
    template_name = "contest/calendar.html"

    def get(self, request, *args, **kwargs):
        try:
            self.year = int(kwargs["year"])
            self.month = int(kwargs["month"])
        except (KeyError, ValueError):
            raise ImproperlyConfigured(
                _("ContestCalendar requires integer year and month")
            )
        self.today = timezone.localdate()
        return self.render()

    def render(self):
        context = self.get_context_data()
        return self.render_to_response(context)

    def get_contest_data(self, start, end):
        end += timedelta(days=1)
        visible_contests = Contest.get_visible_contests(
            self.request.user, show_own_contests_only=True
        )
        contests = visible_contests.filter(
            Q(start_time__gte=start, start_time__lt=end)
            | Q(end_time__gte=start, end_time__lt=end)
        )
        starts, ends, oneday = (defaultdict(list) for i in range(3))
        for contest in contests:
            start_date = timezone.localtime(contest.start_time).date()
            end_date = timezone.localtime(
                contest.end_time - timedelta(seconds=1)
            ).date()
            if start_date == end_date:
                oneday[start_date].append(contest)
            else:
                starts[start_date].append(contest)
                ends[end_date].append(contest)
        return starts, ends, oneday

    def get_table(self):
        calendar = Calendar(self.firstweekday).monthdatescalendar(self.year, self.month)
        starts, ends, oneday = self.get_contest_data(
            make_aware(datetime.combine(calendar[0][0], time.min)),
            make_aware(datetime.combine(calendar[-1][-1], time.min)),
        )
        return [
            [
                ContestDay(
                    date=date,
                    weekday=self.weekday_classes[weekday],
                    is_pad=date.month != self.month,
                    is_today=date == self.today,
                    starts=starts[date],
                    ends=ends[date],
                    oneday=oneday[date],
                )
                for weekday, date in enumerate(week)
            ]
            for week in calendar
        ]

    def get_context_data(self, **kwargs):
        context = super(ContestCalendar, self).get_context_data(**kwargs)

        try:
            month = date(self.year, self.month, 1)
        except ValueError:
            raise Http404()
        else:
            context["title"] = _("Contests in %(month)s") % {
                "month": date_filter(month, _("F Y"))
            }

        dates = Contest.objects.aggregate(min=Min("start_time"), max=Max("end_time"))
        current_month = self.today.year, self.today.month
        min_month = max_month = current_month
        if dates["min"] is not None:
            earliest = timezone.localtime(dates["min"])
            min_month = min((earliest.year, earliest.month), current_month)
        if dates["max"] is not None:
            latest = timezone.localtime(dates["max"])
            max_month = max((latest.year, latest.month), current_month)

        month = (self.year, self.month)
        if month < min_month or month > max_month:
            # 404 is valid because it merely declares the lack of existence, without any reason
            raise Http404()

        context["now"] = self.today
        calendar = self.get_table()
        context["calendar"] = calendar
        context["month_has_events"] = any(
            not day.is_pad and (day.starts or day.oneday or day.ends)
            for week in calendar
            for day in week
        )
        context["curr_month"] = date(self.year, self.month, 1)

        if month > min_month:
            context["prev_month"] = date(
                self.year - (self.month == 1),
                12 if self.month == 1 else self.month - 1,
                1,
            )
        else:
            context["prev_month"] = None

        if month < max_month:
            context["next_month"] = date(
                self.year + (self.month == 12),
                1 if self.month == 12 else self.month + 1,
                1,
            )
        else:
            context["next_month"] = None
        return context


class CachedContestCalendar(ContestCalendar):
    def render(self):
        key = "contest_cal:%d:%d" % (self.year, self.month)
        cached = cache.get(key)
        if cached is not None:
            return HttpResponse(cached)
        response = super(CachedContestCalendar, self).render()
        response.render()
        cached.set(key, response.content)
        return response


class ContestStats(TitleMixin, ContestMixin, DetailView):
    template_name = "contest/stats.html"
    POINT_BIN = 10  # in point distribution

    def get_title(self):
        return _("%s Statistics") % self.object.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if not (
            self.object.ended or self.object.can_manage_activity_by(self.request.user)
        ):
            raise Http404()

        hidden_problem_ids = hidden_result_problem_ids(self.object, self.request.user)
        contest_problems = self.object.contest_problems.filter(
            problem_id__isnull=False
        ).order_by("order", "id")
        if hidden_problem_ids:
            contest_problems = contest_problems.exclude(
                problem_id__in=hidden_problem_ids
            )
        problem_rows = list(contest_problems.values_list("problem_id", "problem__name"))
        problem_indices = {
            problem_id: index for index, (problem_id, _) in enumerate(problem_rows)
        }
        labels = [label for _, label in problem_rows]
        queryset = Submission.objects.filter(
            contest_object=self.object, problem_id__in=problem_indices
        )
        judged_filter = (
            Q(result__isnull=False)
            & ~Q(result="")
            & ~Q(status__in=Submission.IN_PROGRESS_GRADING_STATUS)
        )
        language_rows = list(
            queryset.values("language_id")
            .annotate(
                total=Count("pk"),
                judged=Count("pk", filter=judged_filter),
                accepted=Count("pk", filter=judged_filter & Q(result="AC")),
            )
            .order_by("-total", "language_id")
            .values_list("language_id", "total", "judged", "accepted")
        )
        if not language_rows:
            return context

        language_names = dict(
            Language.objects.filter(
                id__in=[row[0] for row in language_rows]
            ).values_list("id", "name")
        )
        language_count = [
            (language_names[language_id], total)
            for language_id, total, _, _ in language_rows
        ]
        language_ac_rate = [
            (language_names[language_id], 100 * accepted / judged)
            for language_id, _, judged, accepted in language_rows
            if judged
        ]
        context["has_judged_submissions"] = bool(language_ac_rate)

        judged_submissions = queryset.filter(judged_filter)
        status_counts = [defaultdict(int) for _ in labels]
        for problem_id, result, count in (
            judged_submissions.values("problem_id", "result")
            .annotate(count=Count("pk"))
            .values_list("problem_id", "result", "count")
        ):
            status_counts[problem_indices[problem_id]][result] = count

        result_data = defaultdict(partial(list, [0] * len(labels)))
        problem_ac_rate = []
        for index, counts in enumerate(status_counts):
            result = _get_result_data(counts)
            if result["total"]:
                problem_ac_rate.append(
                    (labels[index], 100 * counts["AC"] / result["total"])
                )
            for category in result["categories"]:
                result_data[category["code"]][index] = category["count"]

        point_bins = [[0] * (self.POINT_BIN + 1) for _ in labels]
        for problem_id, points, max_points, count in (
            judged_submissions.filter(contest__points__isnull=False)
            .values("problem_id", "contest__points", "contest__problem__points")
            .annotate(count=Count("pk"))
            .values_list(
                "problem_id", "contest__points", "contest__problem__points", "count"
            )
        ):
            index = (
                math.floor(points * self.POINT_BIN / max_points) if max_points else 0
            )
            bin_index = max(0, min(index, self.POINT_BIN))
            point_bins[problem_indices[problem_id]][bin_index] += count

        stats = {
            "problem_status_count": {
                "labels": labels,
                "datasets": [
                    {
                        "label": name,
                        "backgroundColor": settings.DMOJ_STATS_SUBMISSION_RESULT_COLORS[
                            name
                        ],
                        "data": data,
                    }
                    for name, data in result_data.items()
                ],
            },
            "problem_ac_rate": get_bar_chart(problem_ac_rate),
            "problem_point": [
                get_histogram(
                    [
                        (index * 100 / self.POINT_BIN, count)
                        for index, count in enumerate(bins)
                    ]
                )
                for bins in point_bins
            ],
            "language_count": get_pie_chart(language_count),
            "language_ac_rate": get_bar_chart(language_ac_rate),
        }

        context["stats_script"] = json_script(stats, "contest-stats-data")
        context["problems"] = labels
        return context


ContestRankingProfile = namedtuple(
    "ContestRankingProfile",
    "id user points cumtime tiebreaker participation "
    "participation_rating problem_cells result_cell",
)

BestSolutionData = namedtuple("BestSolutionData", "code points time state is_pretested")
LIVE_RANKING_ORDER = ("is_disqualified", "-score", "cumtime", "tiebreaker", "id")


def get_ranking_queryset(contest, queryset=None, show_final=False):
    """Return an ordered ContestParticipation queryset."""
    if queryset is None:
        queryset = contest.users.filter(virtual=0)
    if show_final:
        return queryset.order_by(
            "is_disqualified", "-score_final", "cumtime_final", "tiebreaker", "id"
        )
    return queryset.order_by(*LIVE_RANKING_ORDER)


class RankingHighlights:
    """Mark the request's problem objects so page and pinned rows agree."""

    def __init__(self, contest, problems, show_final=False):
        self.problems = {
            format_data_key(cp): cp
            for cp in problems
            if cp.problem_id and (show_final or not cp.is_result_hidden)
        }
        self.field = (
            contest.format.first_solve_field(show_final) if self.problems else None
        )
        self.precision = Decimal(1).scaleb(-contest.points_precision)
        self.best = {}

    def consider(self, participation_id, data):
        for key, result in (data or {}).items():
            problem = self.problems.get(key)
            if problem is None or not result or result.get("time") is None:
                continue
            points = result.get("points")
            if not points:
                continue
            # Match the displayed precision and whole-second solving time.
            # A frozen cell may still have a visible pre-freeze score.
            if isinstance(points, float) and not points.is_integer():
                points = Decimal(str(points)).quantize(
                    self.precision, rounding=ROUND_HALF_UP
                )
                if not points:
                    continue
            value = (points, -int(result["time"]))
            # Exact ties keep the first row in the unfiltered ranking order.
            if key not in self.best or value > self.best[key]:
                self.best[key] = value
                problem.first_solve_id = participation_id


def build_ranking_profiles(contest, problems, participations, show_final=False):
    """Convert participations into ContestRankingProfile list with rendered cells."""
    if not hasattr(contest, "_result_hidden_ids"):
        contest._result_hidden_ids = set(
            contest.contest_problems.filter(is_result_hidden=True).values_list(
                "id", flat=True
            )
        )
    result_hidden_ids = contest._result_hidden_ids if not show_final else set()

    # Ensure full objects are loaded with relations
    if hasattr(participations, "select_related"):
        participations = participations.select_related("user", "rating")

    res = []
    for participation in participations:
        points = participation.score_final if show_final else participation.score
        cumtime = participation.cumtime_final if show_final else participation.cumtime

        format_data = participation.format_data or {}
        problem_cells = []
        for cp in problems:
            if result_hidden_ids and cp.id in result_hidden_ids:
                key = format_data_key(cp)
                if key in format_data:
                    # Masked cell: show "?" (no score/state/time leak) but keep the
                    # popup link so it stays clickable like a normal cell. The popup
                    # itself masks the score/verdict for non-editors.
                    cell = format_html(
                        '<td class="problem-score-col" title="{tooltip}">'
                        '<a data-featherlight="{url}" '
                        'data-featherlight-variant="contest-tag-lightbox" href="#">'
                        "<span>?</span></a></td>",
                        tooltip=contest.format.get_problem_tooltip(cp),
                        url=contest.format.get_submission_url(participation, cp),
                    )
                else:
                    cell = contest.format.display_empty_cell(cp)
            else:
                cell = contest.format.display_user_problem(
                    participation, cp, show_final
                )
            problem_cells.append(cell)

        res.append(
            ContestRankingProfile(
                id=participation.user_id,
                user=participation.user,
                points=points,
                cumtime=cumtime,
                tiebreaker=participation.tiebreaker,
                participation_rating=(
                    participation.rating.rating
                    if hasattr(participation, "rating")
                    else None
                ),
                problem_cells=problem_cells,
                result_cell=contest.format.display_participation_result(
                    participation, show_final
                ),
                participation=participation,
            )
        )

    Profile.get_cached_instances(*[p.id for p in res])
    return res


def compute_ranks(rows, target_ids=None, include_position=False):
    """Compute ranks from ordered rows using ranker() tie logic.

    Args:
        rows: iterable of (id, score, cumtime, tiebreaker) tuples (already ordered)
        target_ids: if set, only return results for these IDs (and stop early if all found)
        include_position: if True, return {id: (rank, position)} instead of {id: rank}

    Returns:
        dict {id: rank} or {id: (rank, position)}
    """
    result = {}
    rank = 0
    delta = 1
    last_key = None
    remaining = set(target_ids) if target_ids else None

    for i, (pid, score, cumtime, tb) in enumerate(rows):
        key = (score, cumtime, tb)
        if key != last_key:
            rank += delta
            delta = 0
        delta += 1
        last_key = key

        if remaining is None or pid in remaining:
            result[pid] = (rank, i) if include_position else rank
            if remaining:
                remaining.discard(pid)
                if not remaining:
                    break

    return result


class ContestRankingBase(ContestMixin, TitleMixin, DetailView):
    template_name = "contest/ranking.html"
    page_type = None

    def get_title(self):
        raise NotImplementedError()

    def get_content_title(self):
        return self.object.name

    def get_ranking_list(self):
        raise NotImplementedError()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        if not self.object.can_see_own_scoreboard(self.request.user):
            raise Http404()

        context["can_manage_disqualifications"] = (
            self.object.can_manage_disqualifications_by(self.request.user)
        )
        users, problems = self.get_ranking_list()
        context["users"] = users
        context["problems"] = problems
        context["page_type"] = self.page_type
        has_hidden_results = self.object.contest_problems.filter(
            is_result_hidden=True
        ).exists()
        context["show_final_ranking"] = (
            self.object.format.has_hidden_subtasks or has_hidden_results
        ) and self.object.can_manage_activity_by(self.request.user)
        return context


RANKING_PAGE_SIZE = 100


class ContestRanking(ContestRankingBase):
    page_type = "ranking"
    show_final = False

    def should_bypass_access_check(self, contest):
        return contest.public_scoreboard

    def get_title(self):
        return _("%s Rankings") % self.object.name

    def get(self, request, *args, **kwargs):
        if request.GET.get("format") == "csv":
            self.object = self.get_object()
            self.setup_filters()
            return self._render_csv()
        return super().get(request, *args, **kwargs)

    def _render_csv(self):
        contest = self.object
        if not contest.can_see_full_scoreboard(self.request.user):
            raise Http404()

        problems = get_contest_problems(contest)
        hidden_contest_problem_ids = hidden_result_contest_problem_ids(
            contest, self.request.user
        )
        filtered_rows = self._get_filtered_rows(for_csv=True)
        filtered_ids = [r[0] for r in filtered_rows]
        qs = get_ranking_queryset(
            contest, contest.users.filter(id__in=filtered_ids), self.show_final
        )
        s = "score_final" if self.show_final else "score"

        # Fetch only what CSV needs: username, names, score, format_data
        participations = qs.select_related("user__user").only(
            "id",
            "user__user__username",
            "user__user__first_name",
            "user__user__last_name",
            s,
            "cumtime",
            "tiebreaker",
            "format_data",
        )

        # Compute ranks from lightweight rows
        rows = ((pid, s_, c_, tb) for pid, _uid, s_, c_, tb in filtered_rows)
        rank_map = compute_ranks(rows)

        output = io.StringIO()
        # Help spreadsheet applications reliably detect UTF-8, especially for
        # Vietnamese names and schools.
        output.write("\ufeff")
        writer = csv.writer(output)

        header = [_("Rank"), _("Username"), _("Full Name"), _("School"), _("Score")]
        for index, _cp in enumerate(problems):
            # Match the labels rendered by ranking-table.html. ContestProblem.order
            # controls sorting, but may be sparse or start at a non-zero value.
            header.append(contest.get_label_for_problem(index))
        writer.writerow(header)

        for p in participations:
            fd = p.format_data or {}
            row = [
                rank_map.get(p.id, ""),
                p.user.user.username,
                p.user.user.first_name or "",
                p.user.user.last_name or "",
                getattr(p, s),
            ]
            for cp in problems:
                k = format_data_key(cp)
                pdata = fd.get(k)
                if cp.id in hidden_contest_problem_ids:
                    row.append("?" if pdata else "")
                else:
                    row.append(pdata["points"] if pdata else "")
            writer.writerow(row)

        response = HttpResponse(
            output.getvalue(), content_type="text/csv; charset=utf-8"
        )
        safe_key = contest.key.replace('"', "").replace(";", "")
        response["Content-Disposition"] = (
            f'attachment; filename="{safe_key}_ranking.csv"'
        )
        return response

    def _get_filtered_rows(self, *, for_csv=False, problems=()):
        """Keep the scoreboard order before narrowing it to the visible users."""
        if self.include_virtual:
            queryset = self.object.users.filter(virtual__gte=0)
        else:
            queryset = self.object.users.filter(virtual=ContestParticipation.LIVE)
        qs = get_ranking_queryset(self.object, queryset, self.show_final)
        score = "score_final" if self.show_final else "score"
        cumtime = "cumtime_final" if self.show_final else "cumtime"
        fields = ("id", "user_id", score, cumtime, "tiebreaker")

        matches = Q(user__user__username__icontains=self.search_query) | Q(
            user__user__first_name__icontains=self.search_query
        )
        if for_csv:
            if self.search_query:
                qs = qs.filter(matches)
            self.all_rows = rows = list(qs.values_list(*fields))
        else:
            # Select the search predicate and score data in the same ordered
            # scan. Retain only rank tuples, not every participant's JSON.
            highlights = RankingHighlights(self.object, problems, self.show_final)
            extra = [highlights.field] if highlights.field else []
            if self.search_query:
                extra.append(matches)
            self.all_rows = []
            rows = [] if self.search_query else self.all_rows
            for row in qs.values_list(*fields, *extra).iterator():
                entry = row[: len(fields)]
                self.all_rows.append(entry)
                if highlights.field:
                    highlights.consider(entry[0], row[len(fields)])
                if self.search_query and row[-1]:
                    rows.append(entry)

        if self.friend_only:
            followings = set(self.request.profile.get_following_ids(True))
            rows = [r for r in rows if r[1] in followings]
        if self.favorite_ids is not None:
            fav_set = set(self.favorite_ids)
            rows = [r for r in rows if r[1] in fav_set]
        return rows

    def get_ranking_list(self):
        contest = self.object

        if not contest.can_see_full_scoreboard(self.request.user):
            qs = get_ranking_queryset(
                contest,
                contest.users.filter(
                    user=self.request.profile, virtual=ContestParticipation.LIVE
                ),
                self.show_final,
            )
            problems = get_contest_problems(contest)
            profiles = build_ranking_profiles(contest, problems, qs, self.show_final)
            users = ((_("???"), user) for user in profiles)
            return users, problems

        problems = get_contest_problems(contest)

        filtered_rows = self._get_filtered_rows(problems=problems)

        # Paginate in Python
        total = len(filtered_rows)
        page_number = 1

        # ?user=username → find their page
        highlight_user = self.request.GET.get("user", "").strip()
        if highlight_user:
            target_uid = (
                Profile.objects.filter(user__username=highlight_user)
                .values_list("id", flat=True)
                .first()
            )
            if target_uid:
                for i, (pid, uid, *_rest) in enumerate(filtered_rows):
                    if uid == target_uid:
                        page_number = (i // RANKING_PAGE_SIZE) + 1
                        self.highlight_username = highlight_user
                        break

        if not highlight_user:
            try:
                page_number = int(self.request.GET.get("page", 1))
            except ValueError:
                page_number = 1
        num_pages = max(1, (total + RANKING_PAGE_SIZE - 1) // RANKING_PAGE_SIZE)
        page_number = max(1, min(page_number, num_pages))

        start = (page_number - 1) * RANKING_PAGE_SIZE
        page_rows = filtered_rows[start : start + RANKING_PAGE_SIZE]

        # Fetch full objects for this page only
        page_ids = [row[0] for row in page_rows]
        qs = get_ranking_queryset(
            contest, contest.users.filter(id__in=page_ids), self.show_final
        )
        profiles = build_ranking_profiles(contest, problems, qs, self.show_final)

        rank_map = compute_ranks(
            ((pid, s, c, tb) for pid, _uid, s, c, tb in filtered_rows),
            target_ids=set(page_ids),
        )
        users = ((rank_map[p.participation.id], p) for p in profiles)

        # Build page_obj for template pagination
        self.page_obj = DiggPaginator(
            filtered_rows, RANKING_PAGE_SIZE, body=3, tail=1, padding=1
        ).get_page(page_number)
        self.filtered_rows = filtered_rows

        return users, problems

    def _get_default_include_virtual(self):
        if hasattr(self.object, "official"):
            return "1"
        return "0"

    def setup_filters(self):
        if self.request.profile:
            self.friend_only = bool(self.request.GET.get("friend") == "1")
        else:
            self.friend_only = False
        self.include_virtual = bool(
            self.request.GET.get("virtual", self._get_default_include_virtual()) == "1"
        )
        self.search_query = self.request.GET.get("search", "").strip()
        self.ajax_only = bool(self.request.GET.get("ajax") == "1")
        self.page_obj = None
        self.all_rows = None
        self.filtered_rows = None
        self.highlight_username = None

        # Parse favorite user IDs (max 50, from localStorage via JS)
        self.favorite_ids = None
        fav_param = self.request.GET.get("favorites")
        if fav_param is not None:
            self.favorite_ids = []
            for x in fav_param.split(",")[:50]:
                try:
                    self.favorite_ids.append(int(x))
                except ValueError:
                    pass

        if self.ajax_only:
            self.template_name = "contest/ranking-ajax.html"

    def _find_my_position(self):
        """Find current user's position and rank in filtered_rows (no extra queries)."""
        if not self.request.user.is_authenticated or not self.filtered_rows:
            return None
        my_pid = (
            self.object.users.filter(
                user=self.request.profile, virtual=ContestParticipation.LIVE
            )
            .values_list("id", flat=True)
            .first()
        )
        if not my_pid:
            return None

        rows = ((pid, s, c, tb) for pid, uid, s, c, tb in self.filtered_rows)
        ranks = compute_ranks(rows, target_ids={my_pid}, include_position=True)
        if my_pid not in ranks:
            return None
        rank, position = ranks[my_pid]
        return {
            "rank": rank,
            "page": (position // RANKING_PAGE_SIZE) + 1,
            "participation_id": my_pid,
        }

    def get_context_data(self, **kwargs):
        self.setup_filters()
        context = super().get_context_data(**kwargs)
        context["has_rating"] = self.object.ratings.exists()
        context["search_query"] = self.search_query
        context["page_obj"] = self.page_obj
        if self.page_obj is not None:
            context.update(paginate_query_context(self.request))
            my_info = self._find_my_position()
            if my_info:
                context["my_page"] = my_info["page"]
                context["my_rank"] = my_info["rank"]
                if my_info["page"] != self.page_obj.number:
                    participation = (
                        self.object.users.filter(id=my_info["participation_id"])
                        .select_related("user", "rating")
                        .first()
                    )
                    if participation:
                        context["my_profile"] = build_ranking_profiles(
                            self.object,
                            context["problems"],
                            [participation],
                            self.show_final,
                        )[0]
            if self.search_query or self.friend_only or self.favorite_ids is not None:
                # Identify attempts, since the same profile can have multiple
                # virtual entries and a live entry pinned above the page.
                visible_ids = {row[0] for row in self.page_obj.object_list}
                if my_info:
                    visible_ids.add(my_info["participation_id"])
                if visible_ids:
                    context["global_ranks"] = compute_ranks(
                        ((pid, s, c, tb) for pid, _uid, s, c, tb in self.all_rows),
                        target_ids=visible_ids,
                    )
        context["highlight_username"] = self.highlight_username
        if not self.ajax_only:
            context["include_virtual"] = self.include_virtual
            context["friend_only"] = self.friend_only
            context["favorites_only"] = self.favorite_ids is not None
            context["can_export_ranking"] = self.page_obj is not None
            filters = {
                "friend": int(self.friend_only),
                "virtual": int(self.include_virtual),
            }
            if self.search_query:
                filters["search"] = self.search_query
            if self.favorite_ids is not None:
                filters["favorites"] = ",".join(map(str, self.favorite_ids))
            context["ranking_filter_query"] = "?" + urlencode(filters)
            context["last_msg"] = event.last()
        return context


class ContestFinalRanking(LoginRequiredMixin, ContestRanking):
    page_type = "final_ranking"
    show_final = True

    def get_title(self):
        return _("%(contest)s Final rankings") % {"contest": self.object.name}

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.can_manage_activity_by(self.request.user):
            raise Http404()
        if not (
            contest.format.has_hidden_subtasks
            or contest.contest_problems.filter(is_result_hidden=True).exists()
        ):
            raise Http404()
        return contest


class ContestParticipationList(LoginRequiredMixin, ContestRankingBase):
    page_type = "participation"

    def get_title(self):
        if self.profile == self.request.profile:
            return _("Your participation in %s") % self.object.name
        return _("%(username)s's participation in %(contest)s") % {
            "username": self.profile.username,
            "contest": self.object.name,
        }

    def get_ranking_list(self):
        if (
            not self.object.can_see_full_scoreboard(self.request.user)
            and self.profile != self.request.profile
        ):
            raise Http404()

        contest = self.object
        qs = contest.users.filter(user=self.profile, virtual__gte=0).order_by(
            "-virtual"
        )

        problems = get_contest_problems(contest)
        # Participation history compares only this user's own attempts.
        participations = list(qs.select_related("user", "rating"))
        highlights = RankingHighlights(contest, problems)
        if highlights.field:
            for participation in participations:
                highlights.consider(participation.id, participation.format_data)
        profiles = build_ranking_profiles(contest, problems, participations)

        live_link = format_html(
            '<a href="{}?{}">{}</a>',
            reverse("contest_ranking", args=[contest.key]),
            urlencode({"user": self.profile.username, "virtual": 0}),
            _("Live"),
        )
        users = [
            (
                (
                    _("Virtual %(number)s") % {"number": user.participation.virtual}
                    if user.participation.virtual
                    else live_link
                ),
                user,
            )
            for user in profiles
        ]
        return users, problems

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["has_rating"] = False
        context["now"] = timezone.now()
        context["rank_header"] = _("Attempt")
        context["participation_tab"] = True
        return context

    def get(self, request, *args, **kwargs):
        if "user" in kwargs:
            self.profile = get_object_or_404(Profile, user__username=kwargs["user"])
        else:
            self.profile = self.request.profile
        return super().get(request, *args, **kwargs)


class ContestParticipationDisqualify(ContestMixin, SingleObjectMixin, View):
    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.can_manage_disqualifications_by(self.request.user):
            raise PermissionDenied
        return contest

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        try:
            participation = self.object.users.get(pk=request.POST.get("participation"))
        except ObjectDoesNotExist:
            pass
        else:
            with transaction.atomic(), revisions.create_revision():
                participation.set_disqualified(not participation.is_disqualified)
                revisions.add_to_revision(self.object)
                revisions.set_user(request.user)
                revisions.set_comment(_("Edited from site"))
        return HttpResponseRedirect(reverse("contest_ranking", args=(self.object.key,)))


class ContestBulkDisqualify(ContestMixin, SingleObjectMixin, View):
    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.can_manage_disqualifications_by(self.request.user):
            raise PermissionDenied
        return contest

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        usernames_raw = request.POST.get("usernames", "")
        # Split by comma, space, or newline and remove empty strings
        usernames = set()
        for part in usernames_raw.replace(",", " ").replace("\n", " ").split():
            username = part.strip()
            if username:
                usernames.add(username)

        # A user can have multiple participations; load all matching rows once.
        participations = self.object.users.filter(
            user__user__username__in=usernames,
            is_disqualified=False,
        )
        disqualified_count = 0
        for participation in participations:
            participation.set_disqualified(True)
            disqualified_count += 1
        if disqualified_count:
            with revisions.create_revision():
                revisions.add_to_revision(self.object)
                revisions.set_user(request.user)
                revisions.set_comment(_("Edited from site"))

        return HttpResponseRedirect(reverse("contest_ranking", args=(self.object.key,)))


class ContestAIDetectionMixin(ContestMixin, LoginRequiredMixin):
    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not settings.AI_DETECTOR_MODEL_PATH or not contest.can_manage_activity_by(
            self.request.user
        ):
            raise PermissionDenied
        return contest


@method_decorator(never_cache, name="dispatch")
class ContestAIDetectionView(ContestAIDetectionMixin, TitleMixin, DetailView):
    template_name = "contest/ai-detection.html"

    def get_title(self):
        return _("%s AI detection") % self.object.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        report = ContestAIReport.objects.filter(contest=self.object).first()
        context["report"] = report
        context["cooldown"] = report and report.next_run_at > context["now"]
        if not report or not report.completed_at:
            return context

        # Quizzes occupy positions in the ranking even though they have no code.
        entries = get_contest_problems(self.object)
        problems = [item for item in entries if item.problem_id]
        context["problem_labels"] = {
            item.pk: self.object.get_label_for_problem(index)
            for index, item in enumerate(entries)
            if item.problem_id
        }
        results = report.results.filter(
            submission__contest_object=self.object,
            submission__problem_id__in=[p.problem_id for p in problems],
        )
        ai_like = Q(decision=ContestAIResult.Decision.AI)
        context.update(
            results.aggregate(
                participant_count=Count("submission__user_id", distinct=True),
                review_count=Count(
                    "submission__user_id", distinct=True, filter=ai_like
                ),
            )
        )
        review_only = self.request.GET.get("filter") == "review"
        by_name = self.request.GET.get("sort") == "name"
        users = results.values(
            "submission__user_id", "submission__user__user__username"
        ).annotate(
            highest=Max("benchmark_probability"),
            flagged=Count("submission__problem_id", distinct=True, filter=ai_like),
        )
        if review_only:
            users = users.filter(flagged__gt=0)
        ordering = ["submission__user__user__username"]
        if not by_name:
            ordering.insert(0, F("highest").desc(nulls_last=True))
        page = Paginator(users.order_by(*ordering), 50).get_page(
            self.request.GET.get("page")
        )
        participants = {
            row["submission__user_id"]: row["flagged"] for row in page.object_list
        }
        Profile.get_cached_instances(*participants)
        Profile.prefetch_cache_public_identity(*participants)
        context.update(
            review_only=review_only,
            by_name=by_name,
            decisions=list(ContestAIResult.Decision),
        )
        cells = defaultdict(list)
        for user, problem, language, submission, decision, benchmark_probability in (
            results.filter(submission__user_id__in=participants.keys())
            .order_by(
                F("benchmark_probability").desc(nulls_last=True), "-submission_id"
            )
            .values_list(
                "submission__user_id",
                "submission__problem_id",
                "submission__language__common_name",
                "submission_id",
                "decision",
                "benchmark_probability",
            )
        ):
            cells[user, problem].append(
                (
                    language,
                    submission,
                    ContestAIResult.Decision(decision),
                    benchmark_probability,
                )
            )
        context.update(
            problems=problems,
            page=page,
            rows=[
                (uid, [cells[uid, p.problem_id] for p in problems], total)
                for uid, total in participants.items()
            ],
        )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        request_id = uuid4()
        # Lock the one-to-one row across all managers and web workers. Its
        # uniqueness also serializes concurrent attempts to create the first run.
        with transaction.atomic():
            now = timezone.now()
            report, created = ContestAIReport.objects.select_for_update().get_or_create(
                contest=self.object,
                defaults={"request_id": request_id, "requested_at": now},
            )
            if not created:
                if report.next_run_at > now:
                    return HttpResponseRedirect(request.path)
                report.request_id = request_id
                report.requested_at = now
                report.save(update_fields=["request_id", "requested_at"])
        try:
            status = run_contest_ai_detection.delay(self.object.pk, str(request_id))
        except Exception:
            ContestAIReport.objects.filter(pk=report.pk, request_id=request_id).update(
                request_id=None
            )
            raise
        return redirect_to_task_status(
            status,
            message=_("Running AI detection for %s...") % self.object.name,
            redirect=reverse("contest_ai_detection", args=(self.object.key,)),
        )


class ContestAIDetectionDelete(ContestAIDetectionMixin, SingleObjectMixin, View):
    def post(self, request, *args, **kwargs):
        contest = self.get_object()
        with transaction.atomic():
            report = (
                ContestAIReport.objects.select_for_update()
                .filter(contest=contest)
                .first()
            )
            if report:
                # Keep only the reservation so deleting can't bypass the cooldown.
                report.results.all().delete()
                report.request_id = report.completed_at = None
                report.model_digest = ""
                report.save(
                    update_fields=["request_id", "completed_at", "model_digest"]
                )
        return HttpResponseRedirect(
            reverse("contest_ai_detection", args=(contest.key,))
        )


class ContestMossMixin(ContestMixin, PermissionRequiredMixin):
    permission_required = "judge.moss_contest"

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if settings.MOSS_API_KEY is None or not contest.can_manage_activity_by(
            self.request.user
        ):
            raise Http404()
        if not contest.can_manage_activity_by(self.request.user):
            raise Http404()
        return contest


class ContestMossView(ContestMossMixin, TitleMixin, DetailView):
    template_name = "contest/moss.html"

    def get_title(self):
        return _("%s MOSS Results") % self.object.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        problems = list(
            map(
                attrgetter("problem"),
                self.object.contest_problems.order_by("order").select_related(
                    "problem"
                ),
            )
        )
        languages = list(map(itemgetter(0), ContestMoss.LANG_MAPPING))

        results = ContestMoss.objects.filter(contest=self.object)
        moss_results = defaultdict(list)
        for result in results:
            moss_results[result.problem].append(result)

        for result_list in moss_results.values():
            result_list.sort(key=lambda x: languages.index(x.language))

        context["languages"] = languages
        context["has_results"] = results.exists()
        context["moss_results"] = [
            (problem, moss_results[problem]) for problem in problems
        ]

        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        status = run_moss.delay(self.object.key)
        return redirect_to_task_status(
            status,
            message=_("Running MOSS for %s...") % (self.object.name,),
            redirect=reverse("contest_moss", args=(self.object.key,)),
        )


class ContestMossDelete(ContestMossMixin, SingleObjectMixin, View):
    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        ContestMoss.objects.filter(contest=self.object).delete()
        return HttpResponseRedirect(reverse("contest_moss", args=(self.object.key,)))


class ContestTagDetailAjax(DetailView):
    model = ContestTag
    slug_field = slug_url_kwarg = "name"
    context_object_name = "tag"
    template_name = "contest/tag-ajax.html"


class ContestTagDetail(TitleMixin, ContestTagDetailAjax):
    template_name = "contest/tag.html"

    def get_title(self):
        return _("Contest tag: %s") % self.object.name


class ContestProblemClarificationForm(forms.Form):
    body = forms.CharField(
        widget=HeavyPreviewPageDownWidget(
            preview=reverse_lazy("comment_preview"),
            preview_timeout=1000,
            hide_preview_button=True,
        )
    )

    def __init__(self, request, *args, **kwargs):
        self.request = request
        super(ContestProblemClarificationForm, self).__init__(*args, **kwargs)
        self.fields["body"].widget.attrs.update({"placeholder": _("Issue description")})


class NewContestClarificationView(ContestMixin, TitleMixin, SingleObjectFormView):
    form_class = ContestProblemClarificationForm
    template_name = "contest/clarification.html"

    def get_form_kwargs(self):
        kwargs = super(NewContestClarificationView, self).get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_object(self, queryset=None):
        contest = super().get_object(queryset)
        if not contest.use_clarifications or not contest.can_manage_activity_by(
            self.request.user
        ):
            raise PermissionDenied()
        return contest

    def form_valid(self, form):
        contest = self.object
        problem_code = self.request.POST.get("problem")
        description = form.cleaned_data["body"]

        clarification = ContestProblemClarification(
            contest=contest,
            description=description,
        )
        if problem_code != "__contest__":
            clarification.problem = get_object_or_404(
                ContestProblem, contest=contest, problem__code=problem_code
            )
        clarification.save()

        return HttpResponseRedirect(reverse("contest_updates", args=(contest.key,)))

    def get_title(self):
        return _("New clarification for %(contest)s") % {"contest": self.object.name}

    def get_content_title(self):
        return mark_safe(
            escape(_("New clarification for %(contest)s"))
            % {
                "contest": format_html(
                    '<a href="{0}">{1}</a>',
                    reverse("contest_view", args=[self.object.key]),
                    self.object.name,
                )
            }
        )

    def get_context_data(self, **kwargs):
        context = super(NewContestClarificationView, self).get_context_data(**kwargs)
        context["problem_labels"] = contest_problem_labels(self.object)
        context["problems"] = (
            ContestProblem.objects.filter(contest=self.object, problem__isnull=False)
            .select_related("problem")
            .order_by("order")
        )
        return context


@method_decorator(never_cache, name="dispatch")
class ContestClarificationAjax(ContestMixin, DetailView):
    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.object.use_clarifications or not can_view_contest_clarifications(
            self.object, request
        ):
            return JsonResponse({"error": _("Access denied")}, status=403)

        if request.GET.get("latest") == "1":
            result = {"latest": get_latest_contest_clarification_id(self.object.pk)}
            if (
                request.GET.get("tickets") == "1"
                and self.active_participation
                and self.active_participation.live
                and self.object.can_see_problems(request.user)
            ):
                result["replies"] = (
                    unread_ticket_replies(self.active_participation)
                    if request.profile.get_num_unseen_notifications()
                    else []
                )
            return JsonResponse(result)

        res = []
        for clarification in get_recent_contest_clarification_data(self.object.id):
            if not clarification["contest_wide"]:
                order = self.object.get_label_for_problem(
                    clarification["problem_index"]
                )
                problem_name = clarification["problem__name"]
                value = {
                    "target_label": _("Problem %(order)s (%(name)s)")
                    % {
                        "order": order,
                        "name": problem_name,
                    },
                    "contest_wide": False,
                    "order": order,
                    "problem__name": problem_name,
                    "description": clarification["description"],
                }
            else:
                problem_name = _("Entire contest")
                value = {
                    "target_label": problem_name,
                    "contest_wide": True,
                    "order": "",
                    "problem__name": problem_name,
                    "description": clarification["description"],
                }
            value["id"] = clarification["id"]
            res.append(value)

        return JsonResponse(res, safe=False, json_dumps_params={"ensure_ascii": False})


class ContestsSummaryView(DiggPaginatorMixin, ListView):
    paginate_by = 50
    template_name = "contest/contests_summary.html"

    def get(self, *args, **kwargs):
        try:
            self.contests_summary = ContestsSummary.objects.get(key=kwargs["key"])
        except ContestsSummary.DoesNotExist:
            raise Http404()
        return super().get(*args, **kwargs)

    def get_queryset(self):
        rows, self.summary_contest_ids, self.summary_needs_refresh = read_summary(
            self.contests_summary.results
        )
        self.summary_total = len(rows)
        ids = [item["user_id"] for rank, item in rows]
        self.summary_profiles = {
            profile.pk: profile for profile in Profile.get_cached_instances(*ids)
        }
        self.summary_identities = {
            profile.pk: {
                "user__username": profile.username,
                "user__first_name": profile.first_name or "",
            }
            for profile in self.summary_profiles.values()
        }
        identities = get_profile_public_identity.batch([(pk,) for pk in ids])
        self.summary_hidden = {
            pk
            for pk, identity in zip(ids, identities)
            if identity.get("public_identity_hidden", False)
        }
        visible_ids = set(self.summary_profiles) - self.summary_hidden
        self.summary_schools = school_map(visible_ids)
        school_ids = set(self.summary_schools.values())
        self.summary_school_options = sorted(
            Organization.get_cached_instances(*school_ids), key=lambda org: org.name
        )
        self.summary_selected = set(self.request.GET.getlist("school"))
        self.summary_highlights = set(self.request.GET.getlist("highlight")) & {
            str(pk) for pk in school_ids
        }
        self.summary_search = self.request.GET.get("search", "").strip()[:100]
        if self.summary_search:
            term = self.summary_search.casefold()
            matches = {
                pk
                for pk, identity in self.summary_identities.items()
                if pk in visible_ids
                and (
                    term in identity["user__username"].casefold()
                    or term in identity["user__first_name"].casefold()
                )
            }
            rows = [row for row in rows if row[1]["user_id"] in matches]
        if self.summary_selected:
            rows = [
                row
                for row in rows
                if row[1]["user_id"] in visible_ids
                and str(self.summary_schools.get(row[1]["user_id"], "none"))
                in self.summary_selected
            ]
        # Sort the complete filtered board before pagination. Stored ranks never change.
        allowed = {"rank", "points", "school"} | {
            "contest%d" % (i + 1) for i in range(len(self.summary_contest_ids))
        }
        self.summary_sort = self.request.GET.get("sort", "-points")
        field = self.summary_sort.removeprefix("-")
        if field not in allowed:
            self.summary_sort, field = "-points", "points"
        descending = self.summary_sort.startswith("-")
        rows.sort(key=lambda row: (row[0], row[1]["user_id"]))
        if field == "school":
            names = {org.pk: org.name.casefold() for org in self.summary_school_options}
            # Unknown affiliations stay last in either direction.
            known = [row for row in rows if row[1]["user_id"] in self.summary_schools]
            unknown = [
                row for row in rows if row[1]["user_id"] not in self.summary_schools
            ]
            known.sort(
                key=lambda row: names[self.summary_schools[row[1]["user_id"]]],
                reverse=descending,
            )
            rows = known + unknown
        elif field.startswith("contest"):
            index = int(field[7:]) - 1
            rows.sort(
                key=lambda row: row[1]["point_contests"][index][0], reverse=descending
            )
        elif field == "points":
            rows.sort(key=lambda row: row[1]["points"], reverse=descending)
        else:
            rows.sort(key=lambda row: row[0], reverse=descending)
        return rows

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        contest_map = Contest.objects.in_bulk(self.summary_contest_ids)
        context["contests"] = [contest_map.get(pk) for pk in self.summary_contest_ids]
        context["title"] = _("Overall standings")
        context["summary_key"] = self.contests_summary.key
        context["summary_total"] = self.summary_total
        context["first_page_href"] = "."

        # Prefetch all user profiles using cached instances
        user_ids = [item[1]["user_id"] for item in context["object_list"]]
        profiles = {
            user_id: self.summary_profiles[user_id]
            for user_id in user_ids
            if user_id in self.summary_profiles
        }

        # Add profile lookup to context
        context["profiles"] = profiles
        context["summary_needs_refresh"] = self.summary_needs_refresh
        context["school_options"] = self.summary_school_options
        context["selected_schools"] = self.summary_selected
        context["highlight_schools"] = self.summary_highlights
        context["summary_search"] = self.summary_search
        context["school_by_id"] = {org.pk: org for org in self.summary_school_options}
        context["profile_schools"] = self.summary_schools
        context["hidden_profiles"] = self.summary_hidden
        context["my_school"] = (
            school_for_profile(self.request.profile.pk)
            if self.request.user.is_authenticated
            else None
        )
        context["participating"] = set(
            ContestParticipation.objects.filter(
                user_id__in=user_ids,
                contest_id__in=self.summary_contest_ids,
                virtual=0,
            ).values_list("user_id", "contest_id")
        )
        query = self.request.GET.copy()
        query.pop("page", None)
        context["first_page_href"] = "?" + query.urlencode()
        context["page_prefix"] = (
            "?" + query.urlencode() + ("&" if query else "") + "page="
        )
        context["page_suffix"] = ""

        school_query = query.copy()
        school_query.pop("school", None)
        school_query = school_query.urlencode()
        context["summary_school_href"] = (
            "?" + (school_query + "&" if school_query else "") + "school="
        )
        context["summary_sort"] = self.summary_sort
        columns = {"rank": _("Rank"), "points": _("Points"), "school": _("School")}
        columns.update(
            {
                "contest%d" % (i + 1): _("Contest %(number)s") % {"number": i + 1}
                for i in range(len(self.summary_contest_ids))
            }
        )
        sort_headers = {}
        for field, label in columns.items():
            active = self.summary_sort.removeprefix("-") == field
            descending = self.summary_sort.startswith("-")
            next_descending = (
                (not descending) if active else field not in {"rank", "school"}
            )
            sort_query = query.copy()
            sort_query["sort"] = ("-" if next_descending else "") + field
            sort_headers[field] = {
                "title": label,
                "href": "?" + sort_query.urlencode(),
                "direction": (
                    ("descending" if descending else "ascending") if active else "none"
                ),
                "icon": (
                    ("sort-desc" if descending else "sort-asc") if active else "sort"
                ),
                "label": (
                    _("Sort %(column)s descending")
                    if next_descending
                    else _("Sort %(column)s ascending")
                )
                % {"column": label},
            }
        context["summary_sort_headers"] = sort_headers
        context["summary_highlight_count"] = sum(
            str(self.summary_schools.get(row[1]["user_id"])) in self.summary_highlights
            for row in self.object_list
        )
        page = context["page_obj"]
        context["summary_range_message"] = _(
            "Showing %(start)s–%(end)s of %(count)s contestants"
        ) % {
            "start": page.start_index(),
            "end": page.end_index(),
            "count": page.paginator.count,
        }
        context["summary_highlight_message"] = _("Highlighted: %(count)s") % {
            "count": context["summary_highlight_count"]
        }

        return context


def recalculate_contest_summary_result(request, contest_summary):
    return calculate_summary(contest_summary)


class OfficialContestList(ContestList):
    official = True
    template_name = "contest/official_list.html"
    all_sorts = frozenset(("name", "official_participant_count", "start_time"))
    default_desc = frozenset(("name", "official_participant_count"))
    prefetch_list_metadata = False
    prefetch_organization_metadata = False

    def get(self, request, *args, **kwargs):
        self.current_tab = "all"
        self.tab_counts = {"active": 0, "current": 0, "future": 0, "past": 0}
        self.setup_contest_list(request)
        return super(ContestList, self).get(request, *args, **kwargs)

    def get_queryset(self):
        if self._show_collection_browser:
            return Contest.objects.none()
        return self._get_queryset().order_by(self.order, "key")

    @property
    def _show_collection_browser(self):
        return (
            not self.contest_query
            and not self.selected_categories
            and not self.selected_locations
            and self.year_from is None
            and self.year_to is None
        )

    def setup_contest_list(self, request):
        self.contest_query = request.GET.get("contest", "")
        self.org_query = []
        self.hide_organization_contests = False
        self.show_only_rated_contests = False

        self.selected_categories = []
        self.selected_locations = []
        self.year_from = None
        self.year_to = None

        if "category" in request.GET:
            try:
                self.selected_categories = list(
                    map(int, request.GET.getlist("category"))
                )
            except ValueError:
                pass
        if "location" in request.GET:
            try:
                self.selected_locations = list(
                    map(int, request.GET.getlist("location"))
                )
            except ValueError:
                pass
        if "year_from" in request.GET:
            try:
                self.year_from = int(request.GET.get("year_from"))
            except ValueError:
                pass
        if "year_to" in request.GET:
            try:
                self.year_to = int(request.GET.get("year_to"))
            except ValueError:
                pass

    def extra_queryset_filters(self, queryset):
        if self.selected_categories:
            queryset = queryset.filter(official__category__in=self.selected_categories)
        if self.selected_locations:
            queryset = queryset.filter(official__location__in=self.selected_locations)
        if self.year_from:
            queryset = queryset.filter(official__year__gte=self.year_from)
        if self.year_to:
            queryset = queryset.filter(official__year__lte=self.year_to)
        return queryset.annotate(
            official_participant_count=Count(
                "users__user",
                filter=Q(users__virtual__gte=0),
                distinct=True,
            )
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "official"
        context["is_official"] = True
        visible_official_contests = Contest.get_visible_contests(
            self.request.user, show_own_contests_only=True
        ).filter(official__isnull=False)
        visible_categories = OfficialContestCategory.objects.filter(
            officialcontest__contest__in=visible_official_contests
        )
        if self._show_collection_browser:
            category_summaries = visible_categories.annotate(
                contest_count=Count("officialcontest__contest", distinct=True),
                earliest_year=Min("officialcontest__year"),
                latest_year=Max("officialcontest__year"),
            ).order_by("name")
            categories = category_summaries
        else:
            category_summaries = ()
            categories = visible_categories.distinct().order_by("name")
        context["categories"] = categories
        context["category_summaries"] = category_summaries
        context["locations"] = OfficialContestLocation.objects.all()
        context["selected_categories"] = self.selected_categories
        context["selected_locations"] = self.selected_locations
        context["year_from"] = self.year_from
        context["year_to"] = self.year_to
        context["show_collection_browser"] = self._show_collection_browser
        context["all_sort_options"] = [
            ("start_time", _("Start time (asc.)")),
            ("-start_time", _("Start time (desc.)")),
            ("name", _("Name (asc.)")),
            ("-name", _("Name (desc.)")),
            ("official_participant_count", _("Participant count (asc.)")),
            ("-official_participant_count", _("Participant count (desc.)")),
        ]
        default_order = self.get_default_sort_order(self.request)
        if default_order == "-relevance":
            context["all_sort_options"].insert(0, ("-relevance", _("Relevance")))
        context["default_contest_order"] = default_order
        context["effective_contest_order"] = self.order

        return context


class RecommendedContestList(ContestList):
    title = gettext_lazy("For you")
    template_name = "contest/recommended_list.html"

    def setup_contest_list(self, request):
        self.contest_query = request.GET.get("contest", "")
        self.org_query = []
        self.hide_organization_contests = False

        self.show_only_rated_contests = 0
        if self.GET_with_session(request, "show_only_rated_contests"):
            self.show_only_rated_contests = 1
        if request.GET.get("filters") == "1":
            request.session["show_only_rated_contests"] = bool(
                self.show_only_rated_contests
            )

    def get(self, request, *args, **kwargs):
        self.current_tab = "recommended"
        self.setup_contest_list(request)
        return super(ContestList, self).get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        key = "show_only_rated_contests"
        if key in request.GET:
            request.session[key] = request.GET.get(key) == "1"
        else:
            request.session[key] = False
        return HttpResponseRedirect(request.get_full_path())

    def get_queryset(self):
        queryset = self._recommended_contests_queryset.select_related(
            "official", "official__category", "official__location"
        ).prefetch_related(
            "tags",
            Prefetch(
                "course",
                queryset=CourseContest.objects.select_related("course"),
            ),
        )
        if self.contest_query:
            queryset = queryset.filter(
                Q(key__icontains=self.contest_query)
                | Q(name__icontains=self.contest_query)
            )
        if self.show_only_rated_contests:
            queryset = queryset.filter(is_rated=True)
        return queryset

    def get_context_data(self, **kwargs):
        context = super(ContestList, self).get_context_data(**kwargs)
        context["page_type"] = "for_you"
        context["now"] = self._now
        context["first_page_href"] = "."
        context["contest_query"] = self.contest_query
        context["show_only_rated_contests"] = int(self.show_only_rated_contests)
        context["hide_order"] = True
        context.update(self.get_sort_context())
        context.update(self.get_sort_paginate_context())
        return self._add_contest_card_context(context)


class ContestProblemset(ContestMixin, TitleMixin, DetailView):
    template_name = "contest/problemset.html"

    def get_title(self):
        contest_name = self.object.name or ""
        return _("{contest_name} Problemset").format(contest_name=contest_name)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.can_view_problemset:
            return self.render_to_response(self.get_context_data(object=self.object))
        message = (
            _("You must join the contest to view the problemset.")
            if self.object.can_join
            else _(
                "The contest has not started yet. Please wait until the contest begins."
            )
        )
        return generic_message(request, _("Problemset not available"), message)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        entries = self.object.contest_problems.select_related(
            "problem", "problem__data_files"
        ).order_by("order", "id")
        contest_problems = [
            (index, entry) for index, entry in enumerate(entries) if entry.problem_id
        ]
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE,
            *(entry.problem_id for _, entry in contest_problems),
        )
        context["contest_problems"] = contest_problems
        return context


class ContestRowsUpdate:
    identity_fields = ("problem", "quiz")
    parent_field = "contest"

    def __init__(self, contest, formset):
        self.contest = contest
        self.formset = formset
        self.plan = build_semantic_formset_plan(
            formset,
            parent_field=self.parent_field,
            parent=contest,
            identity_fields=self.identity_fields,
        )

    def deleted_submission_count(self):
        if not self.plan.deleted_objects:
            return 0
        return ContestSubmission.objects.filter(
            problem__in=self.plan.deleted_objects
        ).count()

    def save(self):
        saved_objects = []
        self.formset.new_objects = []
        self.formset.changed_objects = []
        self.has_changes = bool(self.plan.deleted_objects)

        for obj in self.plan.deleted_objects:
            obj.delete()

        for key, form in self.plan.desired:
            obj = self.plan.existing_by_key.get(key)
            if obj is None:
                obj = ContestProblem(contest=self.contest)
                is_new = True
                self.has_changes = True
            else:
                is_new = False
                if not self._has_model_changes(obj, form):
                    saved_objects.append(obj)
                    continue
                self.has_changes = True

            self._copy_form_values(obj, form)
            obj.contest = self.contest
            obj.save(recompute_participations=False)
            saved_objects.append(obj)

            if is_new:
                self.formset.new_objects.append(obj)
            else:
                self.formset.changed_objects.append((obj, form.changed_data))

        self.formset.deleted_objects = self.plan.deleted_objects
        return saved_objects

    def _form_fields(self, form):
        fields = form._meta.fields
        if fields is None:
            fields = form.cleaned_data.keys()
        return fields

    def _has_model_changes(self, obj, form):
        for field in self._form_fields(form):
            if self._skip_form_field(field, form):
                continue
            model_field = obj._meta.get_field(field)
            old_value = getattr(obj, model_field.attname)
            new_value = form.cleaned_data[field]
            if hasattr(new_value, "pk"):
                new_value = new_value.pk
            if self._normalize_form_value(old_value, model_field) != (
                self._normalize_form_value(new_value, model_field)
            ):
                return True
        return False

    def _copy_form_values(self, obj, form):
        for field in self._form_fields(form):
            if self._skip_form_field(field, form):
                continue
            setattr(obj, field, form.cleaned_data[field])

    def _skip_form_field(self, field, form):
        if field == self.parent_field or field in {"id", "DELETE"}:
            return True
        return field not in form.cleaned_data

    def _normalize_form_value(self, value, model_field):
        if model_field.null and value == "":
            return None
        return value


class ContestEdit(LoginRequiredMixin, ContestMixin, TitleMixin, SingleObjectFormView):
    """
    Unified edit page for all three contest types (public, org-private,
    course-private). Permission paths:
      1. Authors / curators / superusers / `edit_all_contest` perm holders.
      2. Org admins of any organization owning the contest.
      3. Teachers / assistants of the course owning the contest.
    """

    template_name = "contest/edit.html"
    form_class = ContestEditForm
    row_delete_confirm_field = "confirm_contest_problem_submission_delete"
    row_delete_preview_field = "preview_contest_problem_submission_delete"

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if self.object.is_locked and not self.request.user.is_superuser:
            for field in form.fields.values():
                field.disabled = True
        return form

    def _user_can_access_editor(self, user, contest):
        if not user.is_authenticated:
            return False
        if contest.can_manage_activity_by(user):
            return True
        if hasattr(user, "profile"):
            for org in contest.organizations.all():
                if user.profile.can_edit_organization(org):
                    return True
            if contest.is_in_course:
                course_contest = contest.course.first()
                if course_contest and Course.is_editable_by(
                    course_contest.course, user.profile
                ):
                    return True
        return False

    def _user_can_edit(self, user, contest):
        return (
            user.is_superuser or not contest.is_locked
        ) and self._user_can_access_editor(user, contest)

    def should_bypass_access_check(self, contest):
        # Editors don't need to "join" a contest to edit it. NOTE: this hook
        # is invoked from inside ContestMixin.get_object() *before* self.object
        # is set — use the `contest` argument, never self.object.
        return self._user_can_access_editor(self.request.user, contest)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)
        try:
            self.object = self.get_object()
        except PrivateContestError:
            # Non-editor of an org-private contest: collapse the access-check
            # exception into the same permission-denied response as below so
            # the user sees a clean 403, not a 500.
            return generic_message(
                request,
                _("Permission denied"),
                _("You do not have permission to edit this contest."),
                status=403,
            )
        if not self._user_can_access_editor(request.user, self.object):
            return generic_message(
                request,
                _("Permission denied"),
                _("You do not have permission to edit this contest."),
                status=403,
            )
        if request.method not in ("GET", "HEAD", "OPTIONS") and not self._user_can_edit(
            request.user, self.object
        ):
            return generic_message(
                request,
                _("Permission denied"),
                _("This content is locked. Contact a superuser to request an edit."),
                status=403,
            )
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        kwargs["instance"] = self.object
        return kwargs

    def get_rows_formset(self, post=False):
        formset = ContestRowFormSet(
            data=self.request.POST if post else None,
            prefix="rows",
            queryset=ContestProblem.objects.filter(contest=self.object).order_by(
                "order"
            ),
        )
        if self.object.is_locked and not self.request.user.is_superuser:
            for form in formset:
                for field in form.fields.values():
                    field.disabled = True
        return formset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if "rows_form" not in context:
            context["rows_form"] = self.get_rows_formset()
        context["field_sections"] = CONTEST_EDIT_FIELD_SECTIONS
        context["can_view_editor"] = self._user_can_access_editor(
            self.request.user, self.object
        )
        # `page_type` is read by `make_tab_item` (templates/three-column-content.html)
        # to highlight the active sidebar tab.
        context["page_type"] = "edit"
        # Expose a PENDING publish request so the edit page can show a
        # "Cancel request" button next to "Awaiting admin approval", mirroring
        # the problem edit page. None when there's nothing to cancel.
        context["contest_public_request"] = ContestPublicRequest.objects.filter(
            contest=self.object, status=ContestPublicRequest.PENDING
        ).first()
        context["publication_confirmation_token"] = publication_confirmation_token(
            context["contest_public_request"]
        )
        latest_run = self.object.review_runs.order_by("-started_at", "-pk").first()
        context["publication_blockers"] = publication_blockers(latest_run, self.object)
        context["publication_ready"] = bool(
            latest_run and not context["publication_blockers"]
        )
        pending = context["contest_public_request"]
        if pending:
            context["publication_blockers"] = publication_decision_blockers(
                self.object, pending.review_run
            )
        context["publication_request_hint"] = (
            publication_request_hint(
                latest_run, context["publication_blockers"], pending=bool(pending)
            )
            if (
                pending
                or (
                    not context["publication_ready"]
                    and not self.request.user.is_superuser
                )
            )
            else ""
        )
        return context

    def get_title(self):
        return _("Edit %s") % self.object.name

    def post(self, request, *args, **kwargs):
        # self.object was set in dispatch(); skip the redundant lookup that
        # SingleObjectFormView.post() would otherwise do.
        rows_formset = self.get_rows_formset(True)
        form = self.get_form()

        rows_valid = rows_formset.is_valid()
        if request.POST.get(self.row_delete_preview_field) == "1":
            if not rows_valid:
                return JsonResponse(
                    {
                        "success": False,
                        "validation_error": True,
                        "error": str(_("Please fix below errors")),
                    },
                    status=400,
                )
            try:
                rows_update = ContestRowsUpdate(self.object, rows_formset)
                delete_count = rows_update.deleted_submission_count()
            except ValidationError as error:
                return self._rows_validation_error_json(error)
            return JsonResponse(
                {
                    "success": True,
                    "requires_confirmation": delete_count > 0,
                    "delete_count": delete_count,
                    "message": str(self._delete_confirmation_message(delete_count)),
                }
            )

        # Validate BOTH formset and main form before touching the DB.
        # Otherwise a malformed `format_config` would leave already-deleted
        # or already-saved rows persisted while the user sees a form error.
        form_valid = form.is_valid()
        if not rows_valid or not form_valid:
            return self._render_unsaved_form(form, rows_formset)

        try:
            rows_update = ContestRowsUpdate(self.object, rows_formset)
            delete_count = rows_update.deleted_submission_count()
        except ValidationError as error:
            return self._rows_validation_error_response(form, rows_formset, error)
        if delete_count > 0 and request.POST.get(self.row_delete_confirm_field) != str(
            delete_count
        ):
            messages.error(
                self.request, self._delete_confirmation_message(delete_count)
            )
            return self._render_unsaved_form(form, rows_formset)

        try:
            with transaction.atomic(), revisions.create_revision():
                revisions.set_comment(_("Edited from site"))
                revisions.set_user(self.request.user)
                rows_update.save()
                self.rows_changed = rows_update.has_changes
                return self.form_valid(form)
        except (IntegrityError, ValidationError) as error:
            return self._rows_validation_error_response(form, rows_formset, error)

    def _rows_validation_error_json(self, error):
        return JsonResponse(
            {
                "success": False,
                "validation_error": True,
                "error": self._validation_error_message(error),
            },
            status=400,
        )

    def _rows_validation_error_response(self, form, rows_formset, error):
        messages.error(self.request, self._validation_error_message(error))
        return self._render_unsaved_form(form, rows_formset)

    def _render_unsaved_form(self, form, rows_formset):
        # ModelForm validation mutates its instance even when invalid. Keep
        # navigation/context on saved values; bound forms retain POST data/errors.
        self.object.refresh_from_db()
        return self.render_to_response(
            self.get_context_data(form=form, rows_form=rows_formset)
        )

    def _validation_error_message(self, error):
        if hasattr(error, "messages"):
            return " ".join(str(message) for message in error.messages)
        return str(error)

    def _delete_confirmation_message(self, delete_count):
        return ngettext(
            "Saving this edit will delete %(count)d contest submission. Continue?",
            "Saving this edit will delete %(count)d contest submissions. Continue?",
            delete_count,
        ) % {"count": delete_count}

    @transaction.atomic
    def form_valid(self, form):
        was_site_public = is_site_public(Contest.objects.get(pk=self.object.pk))
        # Add replacements before ModelForm removes old private contestants.
        if not self.request.user.is_superuser:
            self.object.private_contestants.add(
                *form.cleaned_data.get("private_contestants", ())
            )
        # SingleObjectFormView inherits FormView (not ModelFormMixin), so
        # FormView.form_valid does NOT save — call form.save() directly.
        self.object = form.save()
        if (
            self.request.user.is_superuser
            and not was_site_public
            and is_site_public(self.object)
        ):
            reason = _("Published directly by a superuser from Content.")
            publish_without_review(self.object, self.request.user, reason)
            self.object.refresh_from_db()
        maybe_trigger_contest_rescore(
            form, self.object, getattr(self, "rows_changed", False)
        )
        messages.success(self.request, _("Contest saved."))
        return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("contest_edit", args=[self.object.key])


class ContestLog(
    LoginRequiredMixin,
    RevisionDiffMixin,
    ContestMixin,
    TitleMixin,
    SingleObjectMixin,
    ListView,
):
    template_name = "contest/log.html"
    context_object_name = None
    paginate_by = 50
    text_diff_fields = {"description", "summary", "problem_label_script"}
    id_fields = {
        "authors": ("judge.Profile", "user__username"),
        "curators": ("judge.Profile", "user__username"),
        "testers": ("judge.Profile", "user__username"),
        "view_contest_scoreboard": ("judge.Profile", "user__username"),
        "rate_exclude": ("judge.Profile", "user__username"),
        "private_contestants": ("judge.Profile", "user__username"),
        "banned_users": ("judge.Profile", "user__username"),
        "organizations": ("judge.Organization", "name"),
        "tags": ("judge.ContestTag", "name"),
    }
    profile_fields = {
        "authors",
        "curators",
        "testers",
        "view_contest_scoreboard",
        "rate_exclude",
        "private_contestants",
        "banned_users",
    }
    skip_fields = {"id", "user_count"}
    row_fields = (
        "problem",
        "quiz",
        "order",
        "points",
        "initial_ac_score",
        "partial",
        "is_pretested",
        "show_testcases",
        "max_submissions",
        "hidden_subtasks",
        "is_result_hidden",
    )

    def get_object(self, queryset=None):
        if not hasattr(self, "object"):
            self.object = get_object_or_404(
                Contest, key=self.kwargs[self.slug_url_kwarg]
            )
        return self.object

    def _user_can_edit(self, user, contest):
        if not user.is_authenticated:
            return False
        if contest.can_manage_activity_by(user):
            return True
        if hasattr(user, "profile"):
            for org in contest.organizations.all():
                if user.profile.can_edit_organization(org):
                    return True
            if contest.is_in_course:
                course_contest = contest.course.first()
                if course_contest and Course.is_editable_by(
                    course_contest.course, user.profile
                ):
                    return True
        return False

    def should_bypass_access_check(self, contest):
        return self._user_can_edit(self.request.user, contest)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self._user_can_edit(request.user, self.object):
            return generic_message(
                request,
                _("Permission denied"),
                _("You do not have permission to view this contest history."),
                status=403,
            )
        return super().get(request, *args, **kwargs)

    def get_title(self):
        return _("Edit history for %s") % self.object.name

    def get_queryset(self):
        contest_versions = list(
            Version.objects.get_for_object(self.object)
            .select_related("revision__user__profile")
            .order_by("-revision__date_created", "-id")
        )
        raw_fields = [self._get_raw_fields(version) for version in contest_versions]
        self._name_cache = self._build_name_cache(raw_fields)

        for i, version in enumerate(contest_versions):
            version.object_type = "contest"
            if i < len(contest_versions) - 1:
                version.changes = self._compute_changes(
                    raw_fields[i + 1], raw_fields[i], model=Contest
                )
            else:
                version.changes = []

        row_versions = self._get_contest_row_history_entries(contest_versions)
        row_revision_ids = {version.revision_id for version in row_versions}
        contest_versions = [
            version
            for version in contest_versions
            if version.changes or version.revision_id not in row_revision_ids
        ]
        all_versions = contest_versions + row_versions
        all_versions.sort(
            key=lambda version: version.revision.date_created, reverse=True
        )
        return all_versions

    def _get_contest_row_history_entries(self, contest_versions):
        revision_ids = {version.revision_id for version in contest_versions}
        if not revision_ids:
            return []

        row_content_type = ContentType.objects.get_for_model(ContestProblem)
        candidate_versions = list(
            Version.objects.filter(
                content_type=row_content_type,
                db=self.object._state.db,
                revision_id__in=revision_ids,
            )
            .select_related("revision__user__profile")
            .order_by("-id")
        )
        row_versions = []
        for version in candidate_versions:
            raw_fields = self._get_raw_fields(version)
            if raw_fields.get("contest") == self.object.id:
                version._raw_fields = raw_fields
                row_versions.append(version)

        if not row_versions:
            return []

        object_ids = {version.object_id for version in row_versions}
        all_row_versions = []
        for version in Version.objects.filter(
            content_type=row_content_type,
            db=self.object._state.db,
            object_id__in=object_ids,
        ).order_by("id"):
            raw_fields = self._get_raw_fields(version)
            if raw_fields.get("contest") == self.object.id:
                all_row_versions.append((version, raw_fields))

        versions_by_object = defaultdict(list)
        latest_version_ids = {}
        name_cache = self._build_contest_row_name_cache(
            [raw_fields for _, raw_fields in all_row_versions]
        )
        for version, raw_fields in all_row_versions:
            versions_by_object[version.object_id].append((version, raw_fields))
            latest_version_ids[version.object_id] = version.id

        current_row_ids = set(
            str(row_id)
            for row_id in ContestProblem.objects.filter(
                contest=self.object
            ).values_list("id", flat=True)
        )
        entries_by_revision = {}
        for version in row_versions:
            changes = self._summarize_contest_row_version(
                version,
                version._raw_fields,
                versions_by_object.get(version.object_id, []),
                current_row_ids,
                latest_version_ids,
                name_cache,
            )
            if not changes:
                continue
            entry = entries_by_revision.setdefault(version.revision_id, version)
            entry.object_type = "contest_row"
            entry.object_label = _("Contest Rows")
            entry.object_label_class = "log-type-test-data"
            if entry is version:
                entry.changes = []
            entry.changes.extend(changes)

        return list(entries_by_revision.values())

    def _summarize_contest_row_version(
        self,
        version,
        raw_fields,
        object_versions,
        current_row_ids,
        latest_version_ids,
        name_cache,
    ):
        previous_raw = None
        for other_version, other_raw_fields in object_versions:
            if other_version.id == version.id:
                break
            previous_raw = other_raw_fields

        if (
            version.object_id not in current_row_ids
            and latest_version_ids.get(version.object_id) == version.id
        ):
            return [
                {
                    "field": _("Removed contest row"),
                    "old": self._format_contest_row(raw_fields, name_cache),
                    "new": "",
                }
            ]

        if previous_raw is None:
            return [
                {
                    "field": _("Added contest row"),
                    "old": "",
                    "new": self._format_contest_row(raw_fields, name_cache),
                }
            ]

        changed_fields = [
            self._contest_row_field_label(field)
            for field in self.row_fields
            if previous_raw.get(field) != raw_fields.get(field)
        ]
        if not changed_fields:
            return []

        return [
            {
                "field": _("Changed contest row (%(fields)s)")
                % {"fields": ", ".join(changed_fields)},
                "old": self._format_contest_row(previous_raw, name_cache),
                "new": self._format_contest_row(raw_fields, name_cache),
            }
        ]

    def _build_contest_row_name_cache(self, raw_fields_list):
        problem_ids = {
            fields.get("problem") for fields in raw_fields_list if fields.get("problem")
        }
        quiz_ids = {
            fields.get("quiz") for fields in raw_fields_list if fields.get("quiz")
        }
        problem_names = {
            problem.id: problem.name
            for problem in Problem.get_cached_instances(*problem_ids)
        }
        quiz_names = dict(
            Quiz.objects.filter(id__in=quiz_ids).values_list("id", "title")
        )
        return {"problem": problem_names, "quiz": quiz_names}

    def _contest_row_field_label(self, field):
        try:
            return str(ContestProblem._meta.get_field(field).verbose_name)
        except Exception:
            return field

    def _format_contest_row(self, fields, name_cache):
        order = fields.get("order") or "?"
        problem = fields.get("problem")
        quiz = fields.get("quiz")
        if problem:
            item = name_cache["problem"].get(problem, str(problem))
        elif quiz:
            item = name_cache["quiz"].get(quiz, str(quiz))
        else:
            item = _("empty row")

        parts = [_("row #%(order)s: %(item)s") % {"order": order, "item": item}]
        points = fields.get("points")
        if points not in (None, ""):
            parts.append(_("points=%(points)s") % {"points": points})
        initial_ac_score = fields.get("initial_ac_score")
        if initial_ac_score not in (None, ""):
            parts.append(
                _("initial AC score=%(initial_ac_score)s")
                % {"initial_ac_score": initial_ac_score}
            )
        parts.append(
            _("partial=%(partial)s")
            % {"partial": self._format_history_bool(fields.get("partial"))}
        )
        parts.append(
            _("pretest=%(pretest)s")
            % {"pretest": self._format_history_bool(fields.get("is_pretested"))}
        )
        max_submissions = fields.get("max_submissions")
        if max_submissions not in (None, ""):
            parts.append(
                _("max submissions=%(max_submissions)s")
                % {"max_submissions": max_submissions}
            )
        hidden_subtasks = fields.get("hidden_subtasks")
        if hidden_subtasks:
            parts.append(
                _("hidden subtasks=%(hidden_subtasks)s")
                % {"hidden_subtasks": hidden_subtasks}
            )
        parts.append(
            _("hidden result=%(hidden_result)s")
            % {
                "hidden_result": self._format_history_bool(
                    fields.get("is_result_hidden")
                )
            }
        )
        return "\n".join(parts)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["contest"] = self.object
        context["history_entries"] = context.get("object_list", self.object_list)
        context["page_type"] = "log"
        context["can_edit"] = True
        context["page_prefix"] = "?page="
        context["first_page_href"] = reverse("contest_log", args=[self.object.key])
        context["empty_message"] = _("No edit history available for this contest.")
        return context
