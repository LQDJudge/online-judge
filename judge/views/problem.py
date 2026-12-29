import logging
import os
from collections import defaultdict
from copy import deepcopy
from math import ceil
from operator import itemgetter
from random import randrange

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.db.utils import ProgrammingError
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.functional import cached_property
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _, gettext_lazy, pgettext
from django.views.generic import ListView, View, CreateView
from django.views.generic.base import TemplateResponseMixin
from django.views.generic.detail import SingleObjectMixin

from judge.views.comment import CommentableMixin
from judge.views.comment.forms import CommentForm
from judge import invocation
from judge.auto_review.execution_freshness import solution_execution_hash
from judge.forms import (
    ProblemCloneForm,
    ProblemSubmitForm,
    ProblemEditForm,
    ProblemAddForm,
    LanguageLimitEditForm,
    LanguageTemplateEditForm,
    ProblemSolutionEditForm,
    ProblemTranslationEditForm,
)
from judge.models import (
    ContestSubmission,
    Judge,
    Language,
    LanguageLimit,
    LanguageTemplate,
    Problem,
    ProblemData,
    ContestProblemClarification,
    ProblemTranslation,
    RuntimeVersion,
    Solution,
    Submission,
    SubmissionSource,
    Profile,
    Contest,
    BestSubmission,
)
from judge.models.problem_data import ProblemSolutionCode, ProblemTestCase
from judge.models.problem_review import (
    ProblemReviewRun,
)
from judge.models.public_request import PublicRequest
from judge.content_mutation import publication_confirmation_token
from judge.auto_review.workflow import publication_blockers
from judge.auto_review.presentation import publication_request_hint
from judge.pdf_problems import DefaultPdfMaker, HAS_PDF
from judge.utils.diggpaginator import DiggPaginator
from judge.utils.public_visibility import is_site_public
from judge.utils.hidden_results import (
    hidden_result_best_submission_problem_ids,
    hidden_result_problem_ids,
    is_problem_result_hidden,
    mark_hidden_result_submissions,
)
from judge.utils.opengraph import generate_opengraph
from judge.utils.problems import (
    contest_attempted_ids,
    contest_completed_ids,
    get_contest_problems,
    user_attempted_ids,
    user_completed_ids,
    get_related_problems,
    get_user_recommended_problems,
    RecommendationType,
)
from judge.utils.contest_recommendation import get_contests_for_problem
from judge.utils.storage_helpers import serve_file_inline
from judge.utils.permissions import can_use_ai_features
from judge.utils.strings import safe_float_or_none, safe_int_or_none
from judge.utils.tickets import own_ticket_filter
from judge.utils.views import (
    QueryStringSortMixin,
    SingleObjectFormView,
    TitleMixin,
    generic_message,
    paginate_query_context,
)
from judge.views.pagevote import PageVoteDetailView
from judge.views.bookmark import BookMarkDetailView
from judge.views.feed import FeedView
from judge.models.problem import (
    get_distinct_problem_points,
    get_all_problem_types,
    get_all_problem_groups,
)
from judge.models.runtime import get_all_languages

import reversion
from reversion.models import Version

from judge.tasks import rescore_problem
from judge.auto_review.publication import (
    publication_decision_blockers,
    publish_without_review,
)
from judge.auto_review.verdict import verdict_for_run
from judge.tasks.llm import (
    generate_solution_task,
    improve_markdown_task,
    tag_problem_task,
)
from judge.utils.history import RevisionDiffMixin


def get_contest_problem(problem, profile):
    try:
        return problem.contests.get(contest_id=profile.current_contest.contest_id)
    except ObjectDoesNotExist:
        return None


def get_contest_submission_count(problem, profile, virtual):
    return (
        profile.current_contest.submissions.exclude(submission__status__in=["IE"])
        .filter(problem__problem=problem, participation__virtual=virtual)
        .count()
    )


def can_submit_current_contest_problem(request, participation):
    if participation is None or not participation.spectate:
        return True

    contest = participation.contest
    profile = request.profile
    return contest.can_manage_activity_by(request.user) or (
        profile is not None and profile.id in contest.tester_ids
    )


def get_problems_in_organization(request, organization):
    problem_list = ProblemList(request=request)
    problem_list.setup_problem_list(request)
    problem_list.org_query = [organization.id]
    problems = problem_list.get_normal_queryset()
    return problems


class ProblemMixin(object):
    model = Problem
    slug_url_kwarg = "problem"
    slug_field = "code"

    def can_access_editor(self, problem):
        """Lock prevents writes, not the existing editorial team's read access."""
        if self.request.method in ("GET", "HEAD"):
            return problem.can_manage_activity_by(self.request.user)
        return problem.is_editable_by(self.request.user)

    def get_object(self, queryset=None):
        problem = super(ProblemMixin, self).get_object(queryset)
        if not problem.is_accessible_by(self.request.user):
            raise Http404()
        return problem

    def no_such_problem(self):
        code = self.kwargs.get(self.slug_url_kwarg, None)
        return generic_message(
            self.request,
            _("No such problem"),
            _('Could not find a problem with the code "%s".') % code,
            status=404,
        )

    def get(self, request, *args, **kwargs):
        try:
            return super(ProblemMixin, self).get(request, *args, **kwargs)
        except Http404:
            return self.no_such_problem()


class SolvedProblemMixin(object):
    @cached_property
    def hidden_result_best_submission_problem_ids(self):
        if self.in_contest or self.profile is None:
            return set()
        return hidden_result_best_submission_problem_ids(
            self.profile, self.request.user
        )

    def get_completed_problems(self):
        if self.in_contest:
            return contest_completed_ids(self.profile.current_contest)
        else:
            if self.profile is None:
                return ()
            return (
                user_completed_ids(self.profile)
                - self.hidden_result_best_submission_problem_ids
            )

    def get_attempted_problems(self):
        if self.in_contest:
            return contest_attempted_ids(self.profile.current_contest)
        else:
            if self.profile is None:
                return ()
            return {
                problem_id: data
                for problem_id, data in user_attempted_ids(self.profile).items()
                if problem_id not in self.hidden_result_best_submission_problem_ids
            }

    def get_latest_attempted_problems(self, limit=None, queryset_ids=None):
        if self.in_contest or not self.profile:
            return ()
        result = user_attempted_ids(self.profile)
        hidden_problem_ids = self.hidden_result_best_submission_problem_ids
        if hidden_problem_ids:
            result = {
                problem_id: data
                for problem_id, data in result.items()
                if problem_id not in hidden_problem_ids
            }
        if queryset_ids is not None:
            problem_ids = set(queryset_ids)
            result = {i: v for i, v in result.items() if i in problem_ids}
        result = list(result.values())
        result = sorted(result, key=lambda d: -d["last_submission"])
        if limit:
            result = result[:limit]
        return result

    @cached_property
    def in_contest(self):
        # General problem views are not contest-scoped
        return False

    @cached_property
    def contest(self):
        return self.request.profile.current_contest.contest

    @cached_property
    def profile(self):
        if not self.request.user.is_authenticated:
            return None
        return self.request.profile


class ProblemRaw(
    ProblemMixin, TitleMixin, TemplateResponseMixin, SingleObjectMixin, View
):
    context_object_name = "problem"
    template_name = "problem/raw.html"

    def get_title(self):
        return self.object.name

    def get_context_data(self, **kwargs):
        context = super(ProblemRaw, self).get_context_data(**kwargs)
        user = self.request.user
        authed = user.is_authenticated
        context["problem_name"] = self.object.name
        contest_problem = (
            None
            if not authed or user.profile.current_contest is None
            else get_contest_problem(self.object, user.profile)
        )
        context["contest_problem"] = contest_problem
        context["url"] = self.request.build_absolute_uri()
        context["description"] = self.object.description
        if hasattr(self.object, "data_files"):
            context["fileio_input"] = self.object.data_files.fileio_input
            context["fileio_output"] = self.object.data_files.fileio_output
        else:
            context["fileio_input"] = None
            context["fileio_output"] = None
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        with translation.override(settings.LANGUAGE_CODE):
            return self.render_to_response(
                self.get_context_data(
                    object=self.object,
                )
            )


class ProblemDetail(
    ProblemMixin,
    SolvedProblemMixin,
    CommentableMixin,
    PageVoteDetailView,
    BookMarkDetailView,
    TemplateResponseMixin,
    SingleObjectMixin,
    View,
):
    context_object_name = "problem"
    template_name = "problem/problem.html"

    editorial = False

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if request.GET.get("panel") == "1":
            panel = "editorial" if self.editorial else "statement"
            self.template_name = f"problem/{panel}.html"
            context = self.get_panel_context(object=self.object)
            if not self.editorial and request.in_contest:
                self.add_clarifications(
                    context, get_contest_problem(self.object, request.profile)
                )
            response = self.render_to_response(context)
            response["Cache-Control"] = "private, no-store"
            response["X-Problem-Panel"] = panel
            return response
        return self.render_to_response(self.get_context_data(object=self.object))

    @staticmethod
    def add_clarifications(context, contest_problem):
        context["contest_problem"] = contest_problem
        if contest_problem:
            clarifications = contest_problem.clarifications
            context["has_clarifications"] = clarifications.count() > 0
            context["clarifications"] = clarifications.order_by("-date")

    def add_problem_switcher(self, context, problem):
        participation = self.request.participation
        contest = participation.contest
        if not contest.can_see_problems(self.request.user):
            return
        # Keep quiz positions in the label sequence, but switch only between code editors.
        tasks = [
            (entry.problem, contest.get_label_for_problem(index))
            for index, entry in enumerate(get_contest_problems(contest))
            if entry.problem_id
        ]
        for index, (task, _) in enumerate(tasks):
            if task.pk == problem.pk:
                context["switch_index"] = index
                break
        else:
            return
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE, *(task.pk for task, _ in tasks)
        )
        context["switch_problems"] = tasks
        context["hide_progress"] = contest.format.has_hidden_subtasks
        context["result_hidden_problem_ids"] = hidden_result_problem_ids(
            contest, self.request.user
        )

    @cached_property
    def in_contest(self):
        return self.request.in_contest and not self.editorial

    def get_panel_context(self, **kwargs):
        # Vote, bookmark and comment mixins must see the actual content object.
        context = super().get_context_data(**kwargs)
        problem = self.object.problem if self.editorial else self.object
        context["problem"] = problem
        context["can_edit_problem"] = problem.is_editable_by(self.request.user)
        context["can_view_problem_editor"] = problem.can_manage_activity_by(
            self.request.user
        )
        context["completed_problem_ids"] = self.get_completed_problems()
        if hasattr(problem, "data_files"):
            context["fileio_input"] = problem.data_files.fileio_input
            context["fileio_output"] = problem.data_files.fileio_output
        else:
            context["fileio_input"] = None
            context["fileio_output"] = None
        return self.get_comment_context(context)

    def get_context_data(self, **kwargs):
        context = self.get_panel_context(**kwargs)
        problem = context["problem"]
        user = self.request.user
        authed = user.is_authenticated
        context["statement_label"] = pgettext("problem tab", "Statement")
        context["editorial_active"] = self.editorial
        context["show_editorial"] = self.editorial or (
            not self.request.in_contest and problem.has_public_editorial()
        )
        if context["show_editorial"] and context.get("comments_hidden"):
            # The other tab may have comments enabled and need the editor assets.
            context["comment_form"] = CommentForm(self.request)
        name = problem.translated_name(self.request.LANGUAGE_CODE)
        context["problem_title"] = name
        context["editorial_title"] = _("Editorial for {0}").format(name)
        context["title"] = context["editorial_title"] if self.editorial else name
        if authed:
            context.update(
                editor_context(self.request, problem, context.get("editor_form"))
            )
        contest_problem = context.get("contest_problem")
        context["problem_result_hidden"] = (
            contest_problem is not None
            and is_problem_result_hidden(
                contest_problem.contest, problem.id, self.request.user
            )
        )
        if authed and not context["problem_result_hidden"]:
            best_submission = (
                BestSubmission.objects.filter(user=user.profile, problem=problem)
                .select_related("submission")
                .first()
            )
            if best_submission and best_submission.submission:
                mark_hidden_result_submissions(
                    [best_submission.submission], self.request.user
                )
                context["problem_result_hidden"] = getattr(
                    best_submission.submission, "_is_result_hidden", False
                )

        if contest_problem and self.request.in_contest:
            self.add_problem_switcher(context, problem)
        self.add_clarifications(context, contest_problem)
        context["available_judges"] = Judge.objects.filter(
            online=True, problems=problem
        )
        context["show_languages"] = len(problem.get_allowed_languages()) != len(
            get_all_languages()
        )
        context["has_pdf_render"] = HAS_PDF
        context["attempted_problems"] = self.get_attempted_problems()

        if authed:
            tickets = problem.tickets
            if not context["can_view_problem_editor"]:
                tickets = tickets.filter(own_ticket_filter(user.profile.id))
            tickets = list(tickets.values("id", "is_open"))

            context["has_tickets"] = len(tickets) > 0
            context["num_open_tickets"] = len([t for t in tickets if t["is_open"]])

        context["language"] = self.request.LANGUAGE_CODE
        context["description"] = problem.translated_description(
            self.request.LANGUAGE_CODE
        )

        if not problem.og_image or not problem.summary:
            metadata = generate_opengraph(
                "generated-meta-problem:%s:%d" % (context["language"], problem.id),
                context["description"],
            )
        context["meta_description"] = problem.summary or metadata[0]
        context["og_image"] = problem.og_image or metadata[1]
        if not self.in_contest and getattr(settings, "USE_ML", False):
            context["related_problems"] = get_related_problems(self.profile, problem)

        if not self.in_contest and not (self.profile and self.profile.current_contest):
            context["contest_list"] = get_contests_for_problem(problem.id)

        return context


def can_read_editorial(request, solution):
    if request.in_contest and not request.user.has_perm("judge.see_private_solution"):
        return False
    return solution.is_accessible_by(request.user)


class ProblemSolution(ProblemDetail):
    context_object_name = "solution"
    editorial = True

    def get_object(self, queryset=None):
        problem = super().get_object(queryset)
        solution = get_object_or_404(Solution, problem=problem)
        if not can_read_editorial(self.request, solution):
            raise Http404
        solution.problem = problem
        return solution


class LatexError(Exception):
    pass


class ProblemPdfView(ProblemMixin, SingleObjectMixin, View):
    logger = logging.getLogger("judge.problem.pdf")
    languages = set(map(itemgetter(0), settings.LANGUAGES))

    def get(self, request, *args, **kwargs):
        if not HAS_PDF:
            raise Http404()

        language = kwargs.get("language", self.request.LANGUAGE_CODE)
        if language not in self.languages:
            raise Http404()

        problem = self.get_object()
        try:
            trans = problem.translations.get(language=language)
        except ProblemTranslation.DoesNotExist:
            trans = None

        # Use default_storage for PDF cache (works with S3 and local)
        cache_path = "pdf_cache/%s.%s.pdf" % (problem.code, language)

        if not default_storage.exists(cache_path):
            self.logger.info("Rendering: %s.%s.pdf", problem.code, language)
            with DefaultPdfMaker() as maker, translation.override(language):
                problem_name = problem.name if trans is None else trans.name
                maker.html = (
                    get_template("problem/raw.html")
                    .render(
                        {
                            "problem": problem,
                            "problem_name": problem_name,
                            "description": (
                                problem.description
                                if trans is None
                                else trans.description
                            ),
                            "url": request.build_absolute_uri(),
                        }
                    )
                    .replace('"//', '"https://')
                    .replace("'//", "'https://")
                )
                maker.title = problem_name
                assets = ["style.css"]
                for file in assets:
                    maker.load(file, os.path.join(settings.DMOJ_RESOURCES, file))
                maker.make()
                if not maker.success:
                    self.logger.error("Failed to render PDF for %s", problem.code)
                    return HttpResponse(
                        maker.log, status=500, content_type="text/plain"
                    )
                # Save rendered PDF to storage
                with open(maker.pdffile, "rb") as f:
                    default_storage.save(cache_path, ContentFile(f.read()))

        return serve_file_inline(
            request,
            default_storage,
            cache_path,
            content_type="application/pdf",
            inline_filename="%s.%s.pdf" % (problem.code, language),
        )


class ProblemPdfDescriptionView(ProblemMixin, SingleObjectMixin, View):
    def get(self, request, *args, **kwargs):
        problem = self.get_object()
        if not problem.pdf_description:
            raise Http404()

        return serve_file_inline(
            request,
            problem.pdf_description.storage,
            problem.pdf_description.name,
            content_type="application/pdf",
            inline_filename="%s.pdf" % problem.code,
        )


class ProblemList(QueryStringSortMixin, TitleMixin, SolvedProblemMixin, ListView):
    model = Problem
    title = gettext_lazy("Problems")
    context_object_name = "problems"
    template_name = "problem/list-top.html"
    paginate_by = 50
    problem_list_path = None
    sql_sort = frozenset(("date", "points", "ac_rate", "user_count", "code"))
    manual_sort = frozenset(("name", "group", "solved"))
    all_sorts = sql_sort | manual_sort
    default_desc = frozenset(("date", "points", "ac_rate", "user_count"))

    def get_default_sort_order(self, request):
        if "search" in request.GET and settings.ENABLE_FTS:
            return "-relevance"
        return "-date"

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        paginator = DiggPaginator(
            queryset,
            per_page,
            body=6,
            padding=2,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            count=queryset.values("pk").count() if not self.in_contest else None,
            **kwargs,
        )
        if not self.in_contest:
            queryset = self.sort_queryset(queryset)
            paginator.object_list = queryset
        return paginator

    def sort_queryset(self, queryset):
        sort_key = self.order.lstrip("-")
        if sort_key in self.sql_sort:
            queryset = queryset.order_by(self.order, "id")
        elif sort_key == "name":
            queryset = queryset.order_by(self.order, "id")
        elif sort_key == "group":
            queryset = queryset.order_by(self.order + "__name", "id")
        elif sort_key == "solved":
            if self.request.user.is_authenticated:
                solved = self.get_completed_problems()
                attempted = self.get_attempted_problems()

                def _solved_sort_order(problem_id):
                    if problem_id in solved:
                        return 1
                    if problem_id in attempted:
                        return 0
                    return -1

                queryset = list(queryset.order_by("id"))
                queryset.sort(
                    key=_solved_sort_order, reverse=self.order.startswith("-")
                )

        return queryset

    @cached_property
    def profile(self):
        if not self.request.user.is_authenticated:
            return None
        return self.request.profile

    def get_contest_queryset(self):
        # Filter out quiz-only entries (where problem_id is None)
        return (
            self.profile.current_contest.contest.contest_problems.filter(
                problem_id__isnull=False
            )
            .order_by("order", "id")
            .values_list("problem_id", flat=True)
        )

    def get_org_query(self, query):
        if not self.profile:
            return []
        return [
            i
            for i in query
            if i in self.profile.organizations.values_list("id", flat=True)
        ][:3]

    def get_organization_scope(self):
        if not self.org_query and self.request.organization:
            self.org_query = [self.request.organization.id]
        if self.org_query:
            self.org_query = self.get_org_query(self.org_query)
            return self.org_query
        return None

    def get_normal_queryset(self):
        queryset = Problem.get_visible_problems(self.request.user, for_listing=True)
        if self.profile is not None and self.hide_solved:
            solved_problems = self.get_completed_problems()
            queryset = queryset.exclude(id__in=solved_problems)
        organization_scope = self.get_organization_scope()
        if organization_scope is not None:
            contest_problems = (
                Contest.objects.filter(organizations__in=organization_scope)
                .select_related("problems")
                .values_list("contest_problems__problem__id")
                .distinct()
            )
            queryset = queryset.filter(
                Q(organizations__in=organization_scope) | Q(id__in=contest_problems)
            )
        if self.author_query:
            queryset = queryset.filter(authors__in=self.author_query)
        if self.show_types:
            queryset = queryset.prefetch_related("types")
        if self.category is not None:
            queryset = queryset.filter(group__id=self.category)
        if self.selected_types:
            queryset = queryset.filter(types__in=self.selected_types)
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
                        translations__language=self.request.LANGUAGE_CODE,
                    )
                )
                if settings.ENABLE_FTS:
                    queryset = (
                        queryset.search(query, queryset.BOOLEAN).extra(
                            order_by=["-relevance", "pk"]
                        )
                        | substr_queryset
                    )
                else:
                    queryset = substr_queryset
        if self.point_start is not None:
            queryset = queryset.filter(points__gte=self.point_start)
        if self.point_end is not None:
            queryset = queryset.filter(points__lte=self.point_end)

        return queryset.distinct().values_list("id", flat=True)

    def get_queryset(self):
        if self.in_contest:
            return self.get_contest_queryset()
        else:
            return self.get_normal_queryset()

    def get_context_data(self, **kwargs):
        context = super(ProblemList, self).get_context_data(**kwargs)

        context["hide_solved"] = 0 if self.in_contest else int(self.hide_solved)
        context["show_types"] = 0 if self.in_contest else int(self.show_types)
        context["full_text"] = 0 if self.in_contest else int(self.full_text)
        context["show_editorial"] = 0 if self.in_contest else int(self.show_editorial)
        context["show_solved_only"] = (
            0 if self.in_contest else int(self.show_solved_only)
        )

        if self.request.profile and not self.problem_list_path:
            context["organizations"] = self.request.profile.get_organizations()
        context["category"] = self.category
        context["categories"] = get_all_problem_groups()
        if self.show_types or self.selected_types:
            context["selected_types"] = self.selected_types
            context["problem_types"] = get_all_problem_types()
        context["has_fts"] = settings.ENABLE_FTS
        context["org_query"] = self.org_query
        context["author_query"] = Profile.get_cached_instances(*self.author_query)
        context["search_query"] = self.search_query
        context["completed_problem_ids"] = self.get_completed_problems()
        context["attempted_problems"] = self.get_attempted_problems()
        if self.org_query or self.problem_list_path:
            context["last_attempted_problems"] = self.get_latest_attempted_problems(
                15, context["problems"]
            )
        context["page_type"] = "list"
        context["problem_list_path"] = self.problem_list_path
        context.update(
            paginate_query_context(self.request, path=self.problem_list_path)
        )
        if not self.in_contest:
            context.update(
                self.get_sort_context(first_page_path=self.problem_list_path)
            )
            (
                context["point_start"],
                context["point_end"],
                context["point_values"],
            ) = self.get_noui_slider_points()
        else:
            context["point_start"], context["point_end"], context["point_values"] = (
                0,
                0,
                {},
            )
            context["hide_contest_scoreboard"] = self.contest.scoreboard_visibility in (
                self.contest.SCOREBOARD_AFTER_CONTEST,
                self.contest.SCOREBOARD_AFTER_PARTICIPATION,
            )
            context["has_clarifications"] = False

            participation = self.request.profile.current_contest
            clarifications = ContestProblemClarification.objects.filter(
                Q(problem__contest=participation.contest)
                | Q(contest=participation.contest, problem__isnull=True)
            ).select_related("contest", "problem__problem")
            context["has_clarifications"] = clarifications.count() > 0
            context["clarifications"] = clarifications.order_by("-date")
            context["current_contest"] = participation.contest
            if participation.contest.can_manage_activity_by(self.request.user):
                context["can_edit_contest"] = True

        context["has_show_editorial_option"] = True

        context["problem_filter_count"] = (
            len(self.selected_types)
            + len(self.author_query)
            + len(self.org_query)
            + int(self.category is not None)
            + int(self.point_start is not None)
            + int(self.point_end is not None)
            + int(self.hide_solved and self.request.user.is_authenticated)
        )
        clear_filters = self.request.GET.copy()
        for key in list(clear_filters):
            if key not in {"order", "show_types", "show_editorial"}:
                del clear_filters[key]
        clear_filters["hide_solved"] = "0"
        clear_filters["show_solved_only"] = "0"
        context["clear_problem_filters_url"] = (
            (self.problem_list_path or self.request.path)
            + "?"
            + clear_filters.urlencode()
        )
        view_filters = self.request.GET.copy()
        view_filters.pop("page", None)
        context["problem_view_query_string"] = view_filters.urlencode()

        Problem.prefetch_cache_has_public_editorial(*context["problems"])
        if context["show_types"]:
            Problem.prefetch_cache_types_name(*context["problems"])

        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE, *context["problems"]
        )

        context["problems"] = Problem.get_cached_instances(*context["problems"])

        if self.in_contest:
            contest = self.contest
            entries = list(
                contest.contest_problems.select_related("quiz").order_by("order", "id")
            )
            page_problems = {problem.id: problem for problem in context["problems"]}
            contest_problems = []
            for entry in entries:
                if entry.problem_id in page_problems:
                    entry.problem = page_problems[entry.problem_id]
                    contest_problems.append(entry)
            context["contest"] = contest
            context["contest_problems"] = contest_problems
            context["contest_item_indices"] = {
                entry.id: index for index, entry in enumerate(entries)
            }
            context["contest_quizzes"] = [entry for entry in entries if entry.quiz_id]
            context["has_contest_quizzes"] = bool(context["contest_quizzes"])
            context["result_hidden_problem_ids"] = hidden_result_problem_ids(
                contest, self.request.user
            )

        return context

    def get_noui_slider_points(self):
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

    def GET_with_session(self, request, key):
        if not request.GET.get(key):
            return request.session.get(key, False)
        return request.GET.get(key, None) == "1"

    def setup_problem_list(self, request):
        self.hide_solved = self.GET_with_session(request, "hide_solved")
        self.show_types = self.GET_with_session(request, "show_types")
        self.full_text = self.GET_with_session(request, "full_text")
        self.show_editorial = self.GET_with_session(request, "show_editorial")
        self.show_solved_only = self.GET_with_session(request, "show_solved_only")

        self.search_query = None
        self.category = None
        self.org_query = []
        self.author_query = []
        self.selected_types = []

        # This actually copies into the instance dictionary...
        self.all_sorts = set(self.all_sorts)
        if not self.show_types:
            self.all_sorts.discard("type")

        self.category = safe_int_or_none(request.GET.get("category"))
        if "type" in request.GET:
            try:
                self.selected_types = list(map(int, request.GET.getlist("type")))
            except ValueError:
                pass
        if "orgs" in request.GET:
            try:
                self.org_query = list(map(int, request.GET.getlist("orgs")))
            except ValueError:
                pass
        if "authors" in request.GET:
            try:
                self.author_query = list(map(int, request.GET.getlist("authors")))
            except ValueError:
                pass

        self.point_start = safe_float_or_none(request.GET.get("point_start"))
        self.point_end = safe_float_or_none(request.GET.get("point_end"))

    def get(self, request, *args, **kwargs):
        self.setup_problem_list(request)

        try:
            return super(ProblemList, self).get(request, *args, **kwargs)
        except ProgrammingError as e:
            return generic_message(request, "FTS syntax error", e.args[1], status=400)

    def post(self, request, *args, **kwargs):
        to_update = (
            "hide_solved",
            "show_types",
            "full_text",
            "show_editorial",
            "show_solved_only",
        )
        for key in to_update:
            if key in request.GET:
                val = request.GET.get(key) == "1"
                request.session[key] = val
            else:
                request.session[key] = False
        return HttpResponseRedirect(request.get_full_path())


class ProblemFeed(ProblemList, FeedView):
    model = Problem
    context_object_name = "problems"
    template_name = "problem/feed.html"
    feed_content_template_name = "problem/feed/items.html"
    paginate_by = 4
    title = _("Problem feed")
    feed_type = None

    def get_recommended_problem_ids(self, problem_ids):
        user_id = self.request.profile.id

        rec_types = [
            RecommendationType.TWO_TOWER,
            RecommendationType.CF,
            RecommendationType.CF_TIME,
            RecommendationType.HOT_PROBLEM,
        ]
        limits = [200, 100, 100, 20]
        shuffle = True

        allow_debug_type = (
            self.request.user.is_impersonate or self.request.user.is_superuser
        )
        if allow_debug_type and "debug_type" in self.request.GET:
            try:
                debug_type = int(self.request.GET.get("debug_type"))
            except ValueError:
                raise Http404()
            rec_types = [debug_type]
            limits = [100]
            shuffle = False

        return get_user_recommended_problems(
            user_id, problem_ids, rec_types, limits, shuffle
        )

    def get_queryset(self):
        queryset = super(ProblemFeed, self).get_queryset()

        if self.feed_type == "new":
            return queryset.order_by("-date").values_list("id", flat=True)

        if "search" in self.request.GET:
            # Empty searches and searches without FTS have no default ordering.
            # Every page needs a stable order to avoid repeated or skipped cards.
            if not queryset.ordered:
                queryset = queryset.order_by("pk")
            return queryset.values_list("id", flat=True)

        if not getattr(settings, "USE_ML", False) or not self.request.profile:
            return queryset.order_by("?").values_list("id", flat=True)

        return self.get_recommended_problem_ids(queryset.values_list("id", flat=True))

    def get_feed_context(self, object_list):
        Problem.prefetch_cache_description(self.request.LANGUAGE_CODE, *object_list)
        if self.show_editorial:
            Problem.prefetch_cache_has_public_editorial(*object_list)
        if self.show_types:
            Problem.prefetch_cache_types_name(*object_list)

        return {
            "completed_problem_ids": self.get_completed_problems(),
            "attempted_problems": self.get_attempted_problems(),
            "show_types": self.show_types,
            "show_editorial": self.show_editorial,
            "problems": Problem.get_cached_instances(*object_list),
        }

    def get_context_data(self, **kwargs):
        context = super(ProblemFeed, self).get_context_data(**kwargs)
        context["page_type"] = "feed"
        context["title"] = self.title
        context["feed_type"] = self.feed_type

        problem_ids = [problem.id for problem in context["problems"]]
        Problem.prefetch_cache_description(self.request.LANGUAGE_CODE, *problem_ids)

        return context

    def get(self, request, *args, **kwargs):
        return super(ProblemFeed, self).get(request, *args, **kwargs)


class LanguageTemplateAjax(View):
    def get(self, request, *args, **kwargs):
        try:
            problem = request.GET.get("problem", None)
            lang_id = int(request.GET.get("id", 0))
            res = None
            if problem:
                try:
                    res = LanguageTemplate.objects.get(
                        language__id=lang_id, problem__id=problem
                    ).source
                except ObjectDoesNotExist:
                    pass
            if not res:
                res = get_object_or_404(Language, id=lang_id).template
        except ValueError:
            raise Http404()
        return HttpResponse(res, content_type="text/plain")


class RandomProblem(ProblemList):
    def get(self, request, *args, **kwargs):
        self.setup_problem_list(request)

        if self.in_contest:
            raise Http404()

        try:
            problem_ids = self.get_normal_queryset()
            count = problem_ids.count()
        except ProgrammingError as e:
            return generic_message(request, "FTS syntax error", e.args[1], status=400)

        if count:
            try:
                problem = Problem.objects.get(pk=problem_ids[randrange(count)])
                return HttpResponseRedirect(problem.get_absolute_url())
            except (IndexError, Problem.DoesNotExist):
                # The result set can change between counting and fetching.
                pass

        filters = request.GET.copy()
        filters.pop("page", None)
        query = filters.urlencode()
        list_path = self.problem_list_path or reverse("problem_list")
        return HttpResponseRedirect(f"{list_path}?{query}" if query else list_path)


user_logger = logging.getLogger("judge.user")


def last_nth_submitted_date_in_contest(profile, contest, n):
    return (
        Submission.objects.filter(user=profile, contest_object=contest)
        .order_by("-id")
        .values_list("date", flat=True)[n - 1 : n]
        .first()
    )


def has_too_many_submissions(request):
    return (
        not request.user.has_perm("judge.spam_submission")
        and Submission.objects.filter(user=request.profile, was_rejudged=False)
        .exclude(status__in=["D", "IE", "CE", "AB"])
        .count()
        >= settings.DMOJ_SUBMISSION_LIMIT
    )


def editor_policy(request, problem):
    """Compute submission and run eligibility for rendering, admission and updates."""
    profile = request.profile
    participation = profile.current_contest
    contest_problem = get_contest_problem(problem, profile) if participation else None
    banned = (
        not request.user.is_superuser
        and problem.banned_users.filter(pk=profile.pk).exists()
    )
    restricted = bool(
        contest_problem
        and not can_submit_current_contest_problem(request, participation)
    )
    limit = contest_problem.max_submissions if contest_problem else None
    left = None
    if limit:
        left = max(
            0,
            limit
            - get_contest_submission_count(problem, profile, participation.virtual),
        )
    allowed = not banned and not restricted and left != 0
    pending = allowed and has_too_many_submissions(request)
    allowed = allowed and not pending
    next_time = None
    if participation and participation.contest.rate_limit:
        last = last_nth_submitted_date_in_contest(
            profile, participation.contest, participation.contest.rate_limit
        )
        if last and last + timezone.timedelta(minutes=1) > timezone.now():
            next_time = last + timezone.timedelta(minutes=1)
    return {
        "contest_problem": contest_problem,
        "submission_context": (
            f"{participation.pk}:{contest_problem.pk}"
            if contest_problem
            else "practice"
        ),
        "submission_banned": banned,
        "submission_restricted": restricted,
        "submission_disabled_message": (
            _("You’re spectating. You can edit code, but you can’t run or submit it.")
            if restricted
            else _("Submissions are disabled for this problem.")
        ),
        "submission_limit": limit,
        "submissions_left": left,
        "can_submit_to_problem": allowed,
        "submission_busy": pending,
        "next_valid_submit_time": next_time,
        "can_run": allowed and invocation.supports_run(problem),
    }


def editor_judges(request, problem):
    if problem.can_manage_activity_by(request.user):
        return tuple(
            Judge.objects.filter(online=True, problems=problem).values_list(
                "name", "name"
            )
        )
    return ()


def editor_context(request, problem, form=None):
    profile = request.profile
    if form is None:
        form = ProblemSubmitForm(
            judge_choices=editor_judges(request, problem),
            initial={"language": profile.language},
        )
    default_lang = (
        form.cleaned_data.get("language")
        if form.is_bound
        else form.initial.get("language")
    )
    default_lang = default_lang or profile.language
    form.fields["language"].queryset = problem.usable_languages.order_by(
        "name", "key"
    ).prefetch_related(
        Prefetch("runtimeversion_set", RuntimeVersion.objects.order_by("priority"))
    )
    widget = form.fields["source"].widget
    widget.mode = default_lang.ace
    # Match the solution viewer in dark mode while retaining custom Ace themes.
    widget.theme = (
        "monokai"
        if request.session.get("darkmode") and profile.ace_theme == "github"
        else profile.ace_theme
    )
    widget.toolbar = False
    policy = editor_policy(request, problem)
    next_time = policy.pop("next_valid_submit_time")
    return {
        **policy,
        "editor_form": form,
        "live_events": settings.EVENT_DAEMON_USE,
        "no_judges": not form.fields["language"].queryset,
        "run_label": pgettext("editor action", "Run"),
        "run_languages": invocation.LANGUAGES,
        "run_cooldown": settings.INVOCATION_COOLDOWN,
        "ACE_URL": settings.ACE_URL,
        "default_lang": default_lang,
        "output_only": getattr(
            getattr(problem, "data_files", None), "output_only", False
        ),
        "next_valid_submit_time": next_time.isoformat() if next_time else None,
    }


def previous_editor_attempt(profile, problem, participation, form):
    language = form.cleaned_data["language"]
    if language.key in ("OUTPUT", "SCAT"):
        # These store an upload URL, not the submitted file contents.
        return None
    attempts = Submission.objects.filter(
        user=profile, problem=problem, language=language
    )
    if participation:
        attempts = attempts.filter(contest__participation=participation)
    else:
        attempts = attempts.filter(contest_object__isnull=True)
    # A second tab can send A, B, A while A is still grading. Compare in
    # Python because database collations may ignore case or accents.
    rows = attempts.order_by("-pk").values("pk", "status", "source__source")
    source = form.cleaned_data["source"]
    for pending in rows.filter(
        status__in=Submission.IN_PROGRESS_GRADING_STATUS
    ).iterator(chunk_size=10):
        if pending["source__source"] == source:
            return pending
    previous = rows.first()
    if previous and previous["source__source"] == source:
        return previous
    return None


def editor_policy_data(policy):
    return {
        "context": policy["submission_context"],
        "left": policy["submissions_left"],
        "busy": policy["submission_busy"],
        "allowed": policy["can_submit_to_problem"],
        "can_run": policy["can_run"],
        "next": (
            policy["next_valid_submit_time"].isoformat()
            if policy["next_valid_submit_time"]
            else None
        ),
    }


def editor_submit_result(policy, submission_id, *, confirm=False):
    return JsonResponse(
        {
            **editor_policy_data(policy),
            "id": submission_id,
            "url": reverse("submission_status", args=[submission_id]),
            "confirm": confirm,
        },
        status=409 if confirm else 200,
    )


def editor_rejection(message, status, policy=None):
    data = editor_policy_data(policy) if policy else {"allowed": False}
    response = JsonResponse({**data, "errors": [message]}, status=status)
    if status == 429 and policy and policy["next_valid_submit_time"]:
        delay = (policy["next_valid_submit_time"] - timezone.now()).total_seconds()
        response["Retry-After"] = str(max(1, ceil(delay)))
    return response


@login_required
def problem_submit(request, problem, submission=None):
    if (
        submission is not None
        and not request.user.has_perm("judge.resubmit_other")
        and get_object_or_404(Submission, id=int(submission)).user.user != request.user
    ):
        raise PermissionDenied()

    profile = request.profile
    editor_request = (
        request.method == "POST"
        and request.headers.get("X-Requested-With") == "ProblemEditor"
    )
    problem = get_object_or_404(Problem, code=problem)
    if not problem.is_accessible_by(request.user):
        if editor_request:
            return editor_rejection(
                _("Submissions are disabled for this problem."), 403
            )
        if request.method == "POST":
            user_logger.info(
                "Naughty user %s wants to submit to %s without permission",
                request.user.username,
                problem.code,
            )
            return HttpResponseForbidden("<h1>Not allowed to submit. Try later.</h1>")
        raise Http404()

    if request.method == "POST":
        form = ProblemSubmitForm(
            request.POST,
            request.FILES,
            judge_choices=editor_judges(request, problem),
            instance=Submission(user=profile, problem=problem),
            request=request,
            problem=problem,
        )
        if form.is_valid():
            if not problem.allowed_languages.filter(
                id=form.cleaned_data["language"].id
            ).exists():
                if editor_request:
                    return JsonResponse(
                        {
                            "errors": [
                                _("This language is unavailable for this problem.")
                            ]
                        },
                        status=400,
                    )
                raise PermissionDenied()
            with transaction.atomic():
                # The lock protects concurrent writes. The rendered context also
                # catches contest changes between opening the editor and posting.
                stale = _("Your contest changed. Reload the page before submitting.")
                if profile.lock_current_contest_id() != profile.current_contest_id:
                    if editor_request:
                        return editor_rejection(stale, 409)
                    raise PermissionDenied()
                participation = profile.current_contest
                policy = editor_policy(request, problem)
                contest_problem = policy["contest_problem"]
                if editor_request or "submission_context" in request.POST:
                    if (
                        request.POST.get("submission_context")
                        != policy["submission_context"]
                    ):
                        if editor_request:
                            return editor_rejection(stale, 409)
                        return HttpResponse(stale, status=409)
                if policy["submission_banned"]:
                    if editor_request:
                        return editor_rejection(
                            _("Banned from submitting"), 403, policy
                        )
                    return generic_message(
                        request,
                        _("Banned from submitting"),
                        _(
                            "You have been declared persona non grata for this problem. "
                            "You are permanently barred from submitting this problem."
                        ),
                    )
                if policy["submission_restricted"]:
                    if editor_request:
                        return editor_rejection(
                            _("Submissions are disabled for this problem."), 403, policy
                        )
                    raise PermissionDenied()

                if editor_request:
                    previous = previous_editor_attempt(
                        profile,
                        problem,
                        participation if contest_problem else None,
                        form,
                    )
                    if previous:
                        if previous["status"] in Submission.IN_PROGRESS_GRADING_STATUS:
                            return editor_submit_result(policy, previous["pk"])
                        if request.POST.get("repeat_of") != str(previous["pk"]):
                            return editor_submit_result(
                                policy, previous["pk"], confirm=True
                            )

                if policy["submissions_left"] == 0:
                    message = _(
                        "You have exceeded the submission limit for this problem."
                    )
                    if editor_request:
                        return editor_rejection(message, 409, policy)
                    return generic_message(request, _("Too many submissions"), message)
                if policy["submission_busy"] or policy["next_valid_submit_time"]:
                    if editor_request:
                        return editor_rejection(_("Too many submissions"), 429, policy)
                    return HttpResponse(
                        _("<h1>You have submitted too many submissions.</h1>"),
                        status=429,
                    )

                model = form.save()
                if contest_problem:
                    model.contest_object_id = participation.contest_id
                    ContestSubmission.objects.create(
                        submission=model,
                        problem=contest_problem,
                        participation=participation,
                    )

                # Create the SubmissionSource object
                source = SubmissionSource(
                    submission=model, source=form.cleaned_data["source"]
                )
                source.save()
                profile.update_contest()

            # Save a query
            model.source = source
            if model.language.key == "OUTPUT" and problem.can_manage_activity_by(
                request.user
            ):
                model.review_evidence = {"output_portfolio": True}
                model.execution_hash = solution_execution_hash(
                    problem, source.source, model.language_id
                )
                model.save(update_fields=["review_evidence", "execution_hash"])
            model.judge(rejudge=False, judge_id=form.cleaned_data["judge"])

            if editor_request:
                return editor_submit_result(editor_policy(request, problem), model.pk)
            return HttpResponseRedirect(reverse("submission_status", args=[model.pk]))
        if editor_request:
            return JsonResponse({"errors": list(form.errors.values())}, status=400)
    elif submission is not None:
        sub = get_object_or_404(
            Submission.objects.select_related("source", "language"),
            id=submission,
            problem=problem,
        )
        form = ProblemSubmitForm(
            judge_choices=editor_judges(request, problem),
            initial={"language": sub.language, "source": sub.source.source},
        )
    else:
        form = None

    # Keep the same statement, permissions, comments and tools on direct editor links.
    view = ProblemDetail()
    view.setup(request, problem=problem.code)
    view.object = problem
    return view.render_to_response(
        view.get_context_data(
            object=problem,
            editor_form=form,
            open_editor=True,
            explicit_source=submission is not None or request.method == "POST",
        )
    )


class ProblemClone(
    ProblemMixin, PermissionRequiredMixin, TitleMixin, SingleObjectFormView
):
    title = _("Clone Problem")
    template_name = "problem/clone.html"
    form_class = ProblemCloneForm
    permission_required = "judge.clone_problem"

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        # Ensure the user has clone_problem permission
        if not self.request.user.has_perm("judge.clone_problem"):
            return False

        # Additional checks to ensure problem is accessible
        problem = self.get_object()
        return problem.is_accessible_by(self.request.user)

    def form_valid(self, form):
        languages = self.object.allowed_languages.all()
        language_limits = self.object.language_limits.all()
        types = self.object.types.all()
        organization_ids = list(self.object.organizations.values_list("id", flat=True))

        with transaction.atomic():
            problem = deepcopy(self.object)

            problem.pk = None
            problem.is_public = False
            problem.is_locked = False
            problem.is_organization_private = bool(organization_ids)
            problem.ac_rate = 0
            problem.user_count = 0
            problem.code = form.cleaned_data["code"]
            problem._bypass_points_cap = self.request.user.is_superuser
            problem.save(should_move_data=False)
            problem.authors.add(self.request.profile)
            problem.organizations.set(organization_ids)
            problem.allowed_languages.set(languages)
            problem.language_limits.set(language_limits)
            problem.types.set(types)

        return HttpResponseRedirect(
            reverse("admin:judge_problem_change", args=(problem.id,))
        )


class ProblemEdit(
    ProblemMixin, PermissionRequiredMixin, TitleMixin, SingleObjectFormView
):
    title = _("Edit Problem")
    template_name = "problem/edit.html"
    form_class = ProblemEditForm

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if self.object.is_locked and not self.request.user.is_superuser:
            for field in form.fields.values():
                field.disabled = True
        return form

    def get_title(self):
        return _("Edit {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Editing problem for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        problem = self.get_object()
        return self.can_access_editor(problem)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        # Add the instance to form kwargs (since SingleObjectFormView doesn't include ModelFormMixin)
        if hasattr(self, "object"):
            kwargs.update({"instance": self.object})

        # Pass the user to the form for validation
        kwargs["user"] = self.request.user
        # Pass profile for DirectUploadFormMixin
        kwargs["profile"] = self.request.profile

        # Set initial memory unit based on current memory_limit
        if self.object and self.object.memory_limit:
            # If memory is divisible by 1024, show in MB
            if self.object.memory_limit % 1024 == 0:
                kwargs.setdefault("initial", {})
                kwargs["initial"]["memory_unit"] = "MB"
                kwargs["initial"]["memory_limit"] = self.object.memory_limit // 1024
            else:
                kwargs.setdefault("initial", {})
                kwargs["initial"]["memory_unit"] = "KB"
        return kwargs

    def form_valid(self, form):
        was_site_public = is_site_public(Problem.objects.get(pk=self.object.pk))
        with reversion.create_revision():
            # Save the main form
            problem = form.save(commit=False)
            if not self.request.user.is_superuser:
                problem.is_organization_private = bool(
                    form.cleaned_data.get("organizations")
                )

            # Handle memory unit conversion (already done in clean method)
            (
                form.changed_data.remove("memory_unit")
                if "memory_unit" in form.changed_data
                else None
            )

            problem._bypass_points_cap = self.request.user.is_superuser
            problem.save()
            if not self.request.user.is_superuser and problem.is_public:
                # Add replacements before ModelForm removes old organizations.
                problem.organizations.add(*form.cleaned_data.get("organizations", ()))
            form.save_m2m()

            if (
                self.request.user.is_superuser
                and not was_site_public
                and is_site_public(problem)
            ):
                reason = _("Published directly by a superuser from Content.")
                publish_without_review(problem, self.request.user, reason)
                problem.refresh_from_db()

            reversion.set_user(self.request.user)

        # Add the current user as a curator if they're not already an author/curator
        if not problem.is_editor(self.request.profile):
            problem.curators.add(self.request.profile)

        # Rescore if necessary fields changed
        if form.changed_data and any(
            f in form.changed_data for f in ("is_public", "points", "partial")
        ):
            transaction.on_commit(rescore_problem.s(problem.id).delay)

        # Redirect to refresh the page with updated data (POST-REDIRECT-GET pattern)
        return HttpResponseRedirect(self.request.path)

    def form_invalid(self, form):
        """Handle invalid form with formsets"""
        # Model validation can leave an invalid code on the instance. Restore
        # saved page context without losing the bound form's POST data/errors.
        self.object.refresh_from_db()
        return self.render_to_response(self.get_context_data(form=form))

    def post(self, request, *args, **kwargs):
        """Handle POST requests - either AI tagging, markdown improvement, or regular form submission"""
        self.object = self.get_object()

        # Check if this is an AI tagging request
        if request.POST.get("problem_tag") == "1":
            return self.handle_problem_tag(request)

        # Check if this is a markdown improvement request
        if request.POST.get("improve_markdown") == "1":
            return self.handle_improve_markdown(request)

        # Otherwise, handle regular form submission
        return super().post(request, *args, **kwargs)

    def handle_problem_tag(self, request):
        """Handle AI tagging request - dispatches async Celery task"""
        try:
            if not can_use_ai_features(request.user):
                return JsonResponse({"success": False, "error": "Permission denied"})

            problem_code = request.POST.get("problem_code")
            if not problem_code:
                return JsonResponse(
                    {"success": False, "error": "Problem code is required"}
                )

            try:
                problem = Problem.objects.get(code=problem_code)
            except Problem.DoesNotExist:
                return JsonResponse({"success": False, "error": "Problem not found"})
            if not problem.is_editable_by(request.user):
                return JsonResponse({"success": False, "error": "Permission denied"})

            # Dispatch async Celery task
            description = request.POST.get("description", "").strip()
            task = tag_problem_task.delay(
                problem.id, description=description, user_id=request.user.id
            )

            return JsonResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": "processing",
                    "problem_code": problem.code,
                }
            )

        except Exception as e:
            logger = logging.getLogger(__name__)
            logger.error(f"Error in AI tagging: {e}")
            return JsonResponse(
                {"success": False, "error": "An unexpected error occurred"}
            )

    def handle_improve_markdown(self, request):
        """Handle markdown improvement request - dispatches async Celery task"""
        try:
            if not can_use_ai_features(request.user):
                return JsonResponse({"success": False, "error": "Permission denied"})

            problem_code = request.POST.get("problem_code")
            if not problem_code:
                return JsonResponse(
                    {"success": False, "error": "Problem code is required"}
                )

            try:
                problem = Problem.objects.get(code=problem_code)
            except Problem.DoesNotExist:
                return JsonResponse({"success": False, "error": "Problem not found"})
            if not problem.is_editable_by(request.user):
                return JsonResponse({"success": False, "error": "Permission denied"})

            # Get description from form (current editor content) or fall back to DB
            description = request.POST.get("description", "").strip()

            # Dispatch async Celery task
            task = improve_markdown_task.delay(
                problem.id, description=description, user_id=request.user.id
            )

            return JsonResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": "processing",
                    "problem_code": problem.code,
                }
            )

        except Exception as e:
            logger = logging.getLogger(__name__)
            logger.error(f"Error in markdown improvement: {e}")
            return JsonResponse(
                {"success": False, "error": "An unexpected error occurred"}
            )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["problem"] = self.object

        try:
            context["public_request"] = self.object.public_request
        except PublicRequest.DoesNotExist:
            context["public_request"] = None
        context["publication_confirmation_token"] = publication_confirmation_token(
            context["public_request"]
        )

        # Flag for template: are critical fields restricted?
        # Only lock when the problem is public to the whole site (not merely org-private).
        context["is_restricted"] = (
            self.object.is_public
            and not self.object.is_organization_private
            and not self.request.user.is_superuser
        )

        # Latest non-superseded review run + an aggregated verdict so the
        # edit page can show what the bot decided (separate from the admin
        # decision tracked by PublicRequest.status).
        latest_run = (
            ProblemReviewRun.objects.filter(
                problem=self.object, superseded_by__isnull=True
            )
            .order_by("-started_at")
            .first()
        )
        context["latest_review_run"] = latest_run
        context["published_contest_warning"] = ""
        contests = list(
            Contest.objects.filter(
                is_visible=True, contest_problems__problem_id=self.object.pk
            )
            .values_list("name", flat=True)
            .distinct()
        )
        if contests:
            context["published_contest_warning"] = _(
                "This problem is used by published contests: %(contests)s. Saving changes will affect their live problem content and invalidate review readiness."
            ) % {"contests": ", ".join(contests)}
        context["publication_ready"] = False
        context["publication_blockers"] = []
        context["publication_blockers"] = publication_blockers(latest_run, self.object)
        context["publication_ready"] = bool(
            latest_run and not context["publication_blockers"]
        )
        pending = context["public_request"]
        if pending and pending.status == "P":
            context["publication_blockers"] = publication_decision_blockers(
                self.object, pending.review_run
            )
        context["publication_request_hint"] = (
            publication_request_hint(
                latest_run,
                context["publication_blockers"],
                pending=bool(pending and pending.status == "P"),
            )
            if (pending and pending.status == "P")
            or (not context["publication_ready"] and not self.request.user.is_superuser)
            else ""
        )
        context["review_verdict"] = verdict_for_run(latest_run)

        return context


class ProblemLog(LoginRequiredMixin, RevisionDiffMixin, TitleMixin, ListView):
    template_name = "problem/log.html"
    context_object_name = None
    paginate_by = 50
    text_diff_fields = {
        "description",
        "summary",
        "content",
        "generator_script",
        "source_code",
    }
    id_fields = {
        "authors": ("judge.Profile", "user__username"),
        "curators": ("judge.Profile", "user__username"),
        "testers": ("judge.Profile", "user__username"),
        "banned_users": ("judge.Profile", "user__username"),
        "types": ("judge.ProblemType", "name"),
        "allowed_languages": ("judge.Language", "name"),
        "organizations": ("judge.Organization", "name"),
        "group": ("judge.ProblemGroup", "name"),
        "license": ("judge.License", "name"),
        "language": ("judge.Language", "name"),
    }
    profile_fields = {"authors", "curators", "testers", "banned_users"}
    skip_fields = {"id", "ac_rate", "user_count", "problem"}
    test_case_fields = (
        "order",
        "type",
        "input_file",
        "output_file",
        "generator_args",
        "points",
        "is_pretest",
        "batch_scoring",
    )

    def get_title(self):
        return _("Edit history for %s") % self.problem.name

    def get_content_title(self):
        return mark_safe(
            escape(_("Edit history for %s"))
            % format_html(
                '<a href="{1}">{0}</a>',
                self.problem.name,
                reverse("problem_detail", args=[self.problem.code]),
            )
        )

    def get(self, request, *args, **kwargs):
        self.problem = get_object_or_404(Problem, code=self.kwargs["problem"])
        if not self.problem.can_manage_activity_by(request.user):
            raise Http404()
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        # Problem versions
        problem_versions = list(
            Version.objects.get_for_object(self.problem)
            .select_related("revision__user__profile")
            .order_by("-revision__date_created")
        )

        # Solution versions
        solution_ids = list(
            Solution.objects.filter(problem=self.problem).values_list("id", flat=True)
        )
        solution_versions = self._get_versions_for_objects(Solution, solution_ids)

        # Use raw serialized_data instead of field_dict, because field_dict
        # deserializes through the live model and can mask actual changes
        # Process problem versions
        raw_fields = [self._get_raw_fields(v) for v in problem_versions]
        self._name_cache = self._build_name_cache(raw_fields)

        for i, version in enumerate(problem_versions):
            version.object_type = "problem"
            if i < len(problem_versions) - 1:
                version.changes = self._compute_changes(
                    raw_fields[i + 1], raw_fields[i], model=Problem
                )
            else:
                version.changes = []

        # Process solution versions
        sol_raw = [self._get_raw_fields(v) for v in solution_versions]
        previous_solution_raw = self._previous_raw_by_version_id(
            solution_versions, sol_raw
        )
        for i, version in enumerate(solution_versions):
            version.object_type = "solution"
            prev_raw = previous_solution_raw.get(version.id)
            if prev_raw is not None:
                version.changes = self._compute_changes(
                    prev_raw, sol_raw[i], model=Solution
                )
            else:
                version.changes = []

        # ProblemData (test data) versions
        test_data_versions = []
        if hasattr(self.problem, "data_files"):
            test_data_versions = list(
                Version.objects.get_for_object(self.problem.data_files)
                .select_related("revision__user__profile")
                .order_by("-revision__date_created")
            )
            td_raw = [self._get_raw_fields(v) for v in test_data_versions]
            for i, version in enumerate(test_data_versions):
                version.object_type = "test_data"
                if i < len(test_data_versions) - 1:
                    version.changes = self._compute_changes(
                        td_raw[i + 1], td_raw[i], model=ProblemData
                    )
                else:
                    version.changes = []

        test_case_versions = self._get_test_case_history_entries(test_data_versions)
        test_case_revision_ids = {version.revision_id for version in test_case_versions}
        test_data_versions = [
            version
            for version in test_data_versions
            if version.changes or version.revision_id not in test_case_revision_ids
        ]

        # ProblemSolutionCode versions
        solution_code_ids = list(
            ProblemSolutionCode.objects.filter(problem=self.problem).values_list(
                "id", flat=True
            )
        )
        solution_code_versions = self._get_versions_for_objects(
            ProblemSolutionCode, solution_code_ids
        )
        solution_code_raw = [self._get_raw_fields(v) for v in solution_code_versions]
        solution_code_name_cache = self._build_name_cache(solution_code_raw)
        previous_solution_code_raw = self._previous_raw_by_version_id(
            solution_code_versions, solution_code_raw
        )
        for i, version in enumerate(solution_code_versions):
            version.object_type = "solution_code"
            prev_raw = previous_solution_code_raw.get(version.id)
            if prev_raw is not None:
                version.changes = self._compute_changes(
                    prev_raw,
                    solution_code_raw[i],
                    model=ProblemSolutionCode,
                    name_cache=solution_code_name_cache,
                )
            else:
                version.changes = []

        # Merge and sort by date
        all_versions = (
            problem_versions
            + solution_versions
            + test_data_versions
            + test_case_versions
            + solution_code_versions
        )
        all_versions.sort(key=lambda v: v.revision.date_created, reverse=True)

        return all_versions

    def _get_versions_for_objects(self, model, object_ids):
        if not object_ids:
            return []
        content_type = ContentType.objects.get_for_model(model)
        return list(
            Version.objects.filter(
                content_type=content_type,
                db=self.problem._state.db,
                object_id__in=[str(object_id) for object_id in object_ids],
            )
            .select_related("revision__user__profile")
            .order_by("-id")
        )

    def _previous_raw_by_version_id(self, versions, raw_fields):
        previous_raw = {}
        latest_raw_by_object = {}
        for version, raw in reversed(list(zip(versions, raw_fields))):
            previous_raw[version.id] = latest_raw_by_object.get(version.object_id)
            latest_raw_by_object[version.object_id] = raw
        return previous_raw

    def _format_value(self, key, val, name_cache=None):
        if key == "memory_limit" and val:
            val = int(val)
            if val % 1024 == 0:
                return "%d MB" % (val // 1024)
            return "%d KB" % val
        return super()._format_value(key, val, name_cache=name_cache)

    def _get_test_case_history_entries(self, test_data_versions):
        revision_ids = {version.revision_id for version in test_data_versions}
        if not revision_ids:
            return []

        case_content_type = ContentType.objects.get_for_model(ProblemTestCase)
        candidate_versions = list(
            Version.objects.filter(
                content_type=case_content_type,
                db=self.problem._state.db,
                revision_id__in=revision_ids,
            )
            .select_related("revision__user__profile")
            .order_by("-id")
        )
        case_versions = []
        for version in candidate_versions:
            raw_fields = self._get_raw_fields(version)
            if raw_fields.get("dataset") == self.problem.id:
                version._raw_fields = raw_fields
                case_versions.append(version)

        if not case_versions:
            return []

        object_ids = {version.object_id for version in case_versions}
        all_case_versions = []
        for version in Version.objects.filter(
            content_type=case_content_type,
            db=self.problem._state.db,
            object_id__in=object_ids,
        ).order_by("id"):
            raw_fields = self._get_raw_fields(version)
            if raw_fields.get("dataset") == self.problem.id:
                all_case_versions.append((version, raw_fields))

        versions_by_object = defaultdict(list)
        latest_version_ids = {}
        for version, raw_fields in all_case_versions:
            versions_by_object[version.object_id].append((version, raw_fields))
            latest_version_ids[version.object_id] = version.id

        current_case_ids = set(
            str(case_id)
            for case_id in ProblemTestCase.objects.filter(
                dataset=self.problem
            ).values_list("id", flat=True)
        )
        entries_by_revision = {}
        for version in case_versions:
            changes = self._summarize_test_case_version(
                version,
                version._raw_fields,
                versions_by_object.get(version.object_id, []),
                current_case_ids,
                latest_version_ids,
            )
            if not changes:
                continue
            entry = entries_by_revision.setdefault(version.revision_id, version)
            entry.object_type = "test_case"
            entry.object_label = _("Test Cases")
            entry.object_label_class = "log-type-test-data"
            if entry is version:
                entry.changes = []
            entry.changes.extend(changes)

        return list(entries_by_revision.values())

    def _summarize_test_case_version(
        self, version, raw_fields, object_versions, current_case_ids, latest_version_ids
    ):
        previous_raw = None
        for other_version, other_raw_fields in object_versions:
            if other_version.id == version.id:
                break
            previous_raw = other_raw_fields

        if (
            version.object_id not in current_case_ids
            and latest_version_ids.get(version.object_id) == version.id
        ):
            return [
                {
                    "field": _("Removed test case"),
                    "old": self._format_test_case(raw_fields),
                    "new": "",
                }
            ]

        if previous_raw is None:
            return [
                {
                    "field": _("Added test case"),
                    "old": "",
                    "new": self._format_test_case(raw_fields),
                }
            ]

        changed_fields = [
            self._test_case_field_label(field)
            for field in self.test_case_fields
            if previous_raw.get(field) != raw_fields.get(field)
        ]
        if not changed_fields:
            return []

        return [
            {
                "field": _("Changed test case (%(fields)s)")
                % {"fields": ", ".join(changed_fields)},
                "old": self._format_test_case(previous_raw),
                "new": self._format_test_case(raw_fields),
            }
        ]

    def _test_case_field_label(self, field):
        try:
            return str(ProblemTestCase._meta.get_field(field).verbose_name)
        except Exception:
            return field

    def _format_test_case(self, fields):
        order = fields.get("order") or "?"
        parts = [_("case #%(order)s") % {"order": order}]
        type_label = self._format_test_case_type(fields.get("type"))
        if type_label:
            parts.append(_("type=%(type)s") % {"type": type_label})
        input_file = fields.get("input_file")
        if input_file:
            parts.append(_("input=%(input)s") % {"input": input_file})
        output_file = fields.get("output_file")
        if output_file:
            parts.append(_("output=%(output)s") % {"output": output_file})
        generator_args = fields.get("generator_args")
        if generator_args:
            parts.append(_("generator=%(generator)s") % {"generator": generator_args})
        points = fields.get("points")
        if points not in (None, ""):
            parts.append(_("points=%(points)s") % {"points": points})
        if fields.get("is_pretest") is not None:
            parts.append(
                _("pretest=%(pretest)s")
                % {"pretest": self._format_history_bool(fields.get("is_pretest"))}
            )
        batch_scoring = fields.get("batch_scoring")
        if batch_scoring:
            parts.append(_("batch=%(batch)s") % {"batch": batch_scoring})
        return "\n".join(parts)

    def _format_test_case_type(self, value):
        return {
            "C": _("normal"),
            "S": _("batch start"),
            "E": _("batch end"),
        }.get(value, value or "")

    def _format_history_bool(self, value):
        return _("yes") if value in (True, "True", "true", "1", 1) else _("no")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["problem"] = self.problem
        context["history_entries"] = context.get("object_list", self.object_list)
        context["page_prefix"] = "?page="
        context["first_page_href"] = reverse("problem_log", args=[self.problem.code])
        return context


class ProblemAdd(PermissionRequiredMixin, CreateView):
    title = _("Add Problem")
    template_name = "problem/add.html"
    form_class = ProblemAddForm
    model = Problem

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        # Check if user is superuser or has explicit add problem permission
        user = self.request.user
        return user.is_superuser or user.has_perm("judge.add_problem")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    @transaction.atomic
    def form_valid(self, form):
        """Handle valid form submission"""
        problem = form.save(commit=False)
        if not self.request.user.is_superuser:
            problem.is_organization_private = bool(
                form.cleaned_data.get("organizations")
            )
        try:
            # Validation can race with another request creating the same code.
            # Roll back the failed INSERT before querying inside this transaction.
            with transaction.atomic():
                problem.save()
        except IntegrityError:
            if not Problem.objects.filter(code=problem.code).exists():
                raise
            form.add_error("code", _("A problem with this code already exists."))
            return self.form_invalid(form)
        form.save_m2m()

        # Set default values for new problem
        if not problem.date:
            problem.date = timezone.now()

        problem._bypass_points_cap = self.request.user.is_superuser
        problem.save()

        # Add success message
        messages.success(
            self.request,
            _("Problem '%(name)s' has been created successfully!")
            % {"name": problem.name},
        )

        return HttpResponseRedirect(reverse("problem_detail", args=[problem.code]))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["page_type"] = "add"
        return context


class ProblemEditLanguageLimits(
    ProblemMixin,
    PermissionRequiredMixin,
    TitleMixin,
    TemplateResponseMixin,
    SingleObjectMixin,
    View,
):
    """Manage language-specific limits for a problem"""

    template_name = "problem/language_limits.html"

    def get_title(self):
        return _("Edit Language Limits - {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Editing language limits for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        problem = self.get_object()
        return self.can_access_editor(problem)

    def _is_restricted(self):
        """Check if language limits editing is restricted (site-public problem + non-superuser)."""
        return (
            self.object.is_public
            and not self.object.is_organization_private
            and not self.request.user.is_superuser
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        language_limits = self.object.language_limits.all().order_by("language__name")

        # Create form for adding new language limit
        form = LanguageLimitEditForm(problem=self.object, user=request.user)

        return self.render_to_response(
            {
                "language_limits": language_limits,
                "problem": self.object,
                "form": form,
                "title": self.get_title(),
                "content_title": self.get_content_title(),
                "is_restricted": self._is_restricted(),
            }
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        # Block all modifications on public problems for non-superusers
        if self._is_restricted():
            return HttpResponseForbidden()

        # Handle delete requests
        if "delete_limit" in request.POST:
            limit_id = request.POST.get("limit_id")
            try:
                limit = self.object.language_limits.get(id=limit_id)
                limit.delete()
            except LanguageLimit.DoesNotExist:
                pass
            return HttpResponseRedirect(
                reverse("problem_edit_language_limits", args=[self.object.code])
            )

        # Handle add form submission
        form = LanguageLimitEditForm(
            request.POST, problem=self.object, user=request.user
        )

        if form.is_valid():
            language_limit = form.save(commit=False)
            language_limit.problem = self.object
            language_limit.save()
            return HttpResponseRedirect(
                reverse("problem_edit_language_limits", args=[self.object.code])
            )

        # Form is invalid, redisplay with errors
        language_limits = self.object.language_limits.all().order_by("language__name")
        return self.render_to_response(
            {
                "language_limits": language_limits,
                "problem": self.object,
                "form": form,
                "title": self.get_title(),
                "content_title": self.get_content_title(),
                "is_restricted": self._is_restricted(),
            }
        )


class ProblemEditLanguageTemplates(
    ProblemMixin,
    PermissionRequiredMixin,
    TitleMixin,
    TemplateResponseMixin,
    SingleObjectMixin,
    View,
):
    """Manage language templates for a problem"""

    template_name = "problem/language_templates.html"

    def get_title(self):
        return _("Edit Language Templates - {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Editing language templates for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        problem = self.get_object()
        return self.can_access_editor(problem)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        language_templates = self.object.language_templates.all().order_by(
            "language__name"
        )

        # Create form for adding new language template
        form = LanguageTemplateEditForm(problem=self.object)

        return self.render_to_response(
            {
                "language_templates": language_templates,
                "problem": self.object,
                "form": form,
                "title": self.get_title(),
                "content_title": self.get_content_title(),
                "ACE_URL": settings.ACE_URL,
            }
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        # Handle delete requests
        if "delete_template" in request.POST:
            template_id = request.POST.get("template_id")
            try:
                template = self.object.language_templates.get(id=template_id)
                template.delete()
                messages.success(request, _("Language template deleted successfully."))
            except LanguageTemplate.DoesNotExist:
                messages.error(request, _("Language template not found."))
            return HttpResponseRedirect(
                reverse("problem_edit_language_templates", args=[self.object.code])
            )

        # Handle edit requests
        if "edit_template" in request.POST:
            template_id = request.POST.get("template_id")
            try:
                template = self.object.language_templates.get(id=template_id)
                # Update the template directly without using form validation for simplicity
                new_source = request.POST.get("source", "")
                template.source = new_source
                template.save()
                messages.success(request, _("Language template updated successfully."))
                return HttpResponseRedirect(
                    reverse("problem_edit_language_templates", args=[self.object.code])
                )
            except LanguageTemplate.DoesNotExist:
                messages.error(request, _("Language template not found."))
                return HttpResponseRedirect(
                    reverse("problem_edit_language_templates", args=[self.object.code])
                )

        # Handle add form submission
        form = LanguageTemplateEditForm(request.POST, problem=self.object)

        if form.is_valid():
            language_template = form.save(commit=False)
            language_template.problem = self.object
            language_template.save()
            messages.success(request, _("Language template added successfully."))
            return HttpResponseRedirect(
                reverse("problem_edit_language_templates", args=[self.object.code])
            )

        # Form is invalid, redisplay with errors
        language_templates = self.object.language_templates.all().order_by(
            "language__name"
        )
        return self.render_to_response(
            {
                "language_templates": language_templates,
                "problem": self.object,
                "form": form,
                "title": self.get_title(),
                "content_title": self.get_content_title(),
                "ACE_URL": settings.ACE_URL,
            }
        )


class ProblemEditSolutions(
    ProblemMixin,
    PermissionRequiredMixin,
    TitleMixin,
    TemplateResponseMixin,
    SingleObjectMixin,
    View,
):
    """Manage solutions for a problem"""

    template_name = "problem/solutions.html"

    def get_title(self):
        return _("Editorial for {0}").format(self.object.name)

    def get_content_title(self):
        return format_html(
            _('Editorial for <a href="{1}">{0}</a>'),
            self.object.name,
            reverse("problem_detail", args=[self.object.code]),
        )

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        problem = self.get_object()
        return self.can_access_editor(problem)

    def render_editor(self, form, solution):
        can_edit = self.object.is_editable_by(self.request.user)
        if not can_edit:
            # Select2 needs disabled on the control itself, not only the fieldset.
            for field in form.fields.values():
                field.disabled = True
        return self.render_to_response(
            {
                "problem": self.object,
                "form": form,
                "existing_solution": solution,
                "can_edit_problem": can_edit,
                "can_read_editorial": solution
                and can_read_editorial(self.request, solution),
                "title": self.get_title(),
                "content_title": self.get_content_title(),
            }
        )

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        solution = Solution.objects.filter(problem=self.object).first()
        return self.render_editor(ProblemSolutionEditForm(instance=solution), solution)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        # Handle AJAX request for auto-generating solution
        if "generate_solution" in request.POST:
            return self.handle_generate_solution(request)

        solutions = Solution.objects.filter(problem=self.object)
        existing_solution = solutions.first()

        # Handle delete requests
        if "delete_solution" in request.POST:
            solution_id = request.POST.get("solution_id")
            try:
                solution = Solution.objects.get(id=solution_id, problem=self.object)
                solution.delete()

                messages.success(request, _("Solution deleted successfully."))
            except Solution.DoesNotExist:
                messages.error(request, _("Solution not found."))
            return HttpResponseRedirect(
                reverse("problem_edit_solutions", args=[self.object.code])
            )

        if not existing_solution and solutions.exists():
            messages.error(request, _("A solution already exists for this problem."))
            return HttpResponseRedirect(
                reverse("problem_edit_solutions", args=[self.object.code])
            )

        form = ProblemSolutionEditForm(request.POST, instance=existing_solution)
        if form.is_valid():
            with reversion.create_revision():
                solution = form.save(commit=False)
                if not existing_solution:
                    solution.problem = self.object
                solution.save()
                form.save_m2m()
                reversion.set_user(request.user)

            messages.success(request, _("Editorial saved."))
            return HttpResponseRedirect(
                reverse("problem_edit_solutions", args=[self.object.code])
            )

        # An invalid bound form may have changed its instance, including visibility.
        return self.render_editor(form, solutions.first())

    def handle_generate_solution(self, request):
        """Handle AJAX request for auto-generating solution using LLM - dispatches async Celery task"""
        if not can_use_ai_features(request.user):
            return JsonResponse({"success": False, "error": "Permission denied"})

        try:
            problem = self.object
            rough_ideas = request.POST.get("rough_ideas", "").strip()

            # Dispatch async Celery task
            task = generate_solution_task.delay(
                problem.id, rough_ideas, user_id=request.user.id
            )

            return JsonResponse(
                {
                    "success": True,
                    "task_id": task.id,
                    "status": "processing",
                    "problem_code": problem.code,
                }
            )

        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)})


class ProblemEditTranslations(
    ProblemMixin,
    PermissionRequiredMixin,
    TitleMixin,
    TemplateResponseMixin,
    SingleObjectMixin,
    View,
):
    """Manage translations for a problem"""

    template_name = "problem/translations.html"

    def get_title(self):
        return _("Edit Translations - {0}").format(self.object.name)

    def get_content_title(self):
        return mark_safe(
            escape(_("Editing translations for %s"))
            % (
                format_html(
                    '<a href="{1}">{0}</a>',
                    self.object.name,
                    reverse("problem_detail", args=[self.object.code]),
                )
            )
        )

    def has_permission(self):
        if not self.request.user.is_authenticated:
            return False

        problem = self.get_object()
        return self.can_access_editor(problem)

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        translations = self.object.translations.all()
        form = ProblemTranslationEditForm(prefix="add")

        # Create individual forms for each existing translation
        translation_forms = []
        for translation in translations:
            translation_form = ProblemTranslationEditForm(
                instance=translation, prefix=f"edit_{translation.id}"
            )
            translation_forms.append(
                {"translation": translation, "form": translation_form}
            )

        return self.render_to_response(
            {
                "translations": translations,
                "translation_forms": translation_forms,
                "problem": self.object,
                "form": form,
                "title": self.get_title(),
                "content_title": self.get_content_title(),
            }
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        # Handle delete requests
        if "delete_translation" in request.POST:
            translation_id = request.POST.get("translation_id")
            try:
                translation = self.object.translations.get(id=translation_id)
                translation.delete()
                messages.success(request, _("Translation deleted successfully."))
            except ProblemTranslation.DoesNotExist:
                messages.error(request, _("Translation not found."))
            return HttpResponseRedirect(
                reverse("problem_edit_translations", args=[self.object.code])
            )

        # Handle edit requests
        if "edit_translation" in request.POST:
            translation_id = request.POST.get("translation_id")
            try:
                translation = self.object.translations.get(id=translation_id)
                prefix = f"edit_{translation.id}"

                # Use Django's built-in prefix handling - pass the full POST data with prefix
                form = ProblemTranslationEditForm(
                    request.POST, instance=translation, prefix=prefix
                )

                if form.is_valid():
                    form.save()
                    messages.success(request, _("Translation updated successfully."))
                    return HttpResponseRedirect(
                        reverse("problem_edit_translations", args=[self.object.code])
                    )
                else:
                    # If form has errors, render the page with errors
                    translations = self.object.translations.all()
                    translation_forms = []
                    for trans in translations:
                        if trans.id == translation.id:
                            # Use the submitted form with errors for this translation
                            translation_forms.append(
                                {"translation": trans, "form": form}
                            )
                        else:
                            # Create clean forms for other translations
                            translation_forms.append(
                                {
                                    "translation": trans,
                                    "form": ProblemTranslationEditForm(
                                        instance=trans, prefix=f"edit_{trans.id}"
                                    ),
                                }
                            )

                    return self.render_to_response(
                        {
                            "translations": translations,
                            "translation_forms": translation_forms,
                            "problem": self.object,
                            "form": ProblemTranslationEditForm(prefix="add"),
                            "title": self.get_title(),
                            "content_title": self.get_content_title(),
                        }
                    )
            except ProblemTranslation.DoesNotExist:
                messages.error(request, _("Translation not found."))
                return HttpResponseRedirect(
                    reverse("problem_edit_translations", args=[self.object.code])
                )

        # Handle add form submission
        form = ProblemTranslationEditForm(request.POST, prefix="add")
        if form.is_valid():
            # Check for duplicate language
            language = form.cleaned_data["language"]
            if self.object.translations.filter(language=language).exists():
                messages.error(
                    request, _("A translation for this language already exists.")
                )
                return HttpResponseRedirect(
                    reverse("problem_edit_translations", args=[self.object.code])
                )

            translation = form.save(commit=False)
            translation.problem = self.object
            translation.save()
            messages.success(request, _("Translation added successfully."))
            return HttpResponseRedirect(
                reverse("problem_edit_translations", args=[self.object.code])
            )

        # If form is invalid, show the page with errors
        translations = self.object.translations.all()

        # Create individual forms for each existing translation
        translation_forms = []
        for translation in translations:
            translation_form = ProblemTranslationEditForm(
                instance=translation, prefix=f"edit_{translation.id}"
            )
            translation_forms.append(
                {"translation": translation, "form": translation_form}
            )

        # Keep the form with errors (it already has the prefix)

        return self.render_to_response(
            {
                "translations": translations,
                "translation_forms": translation_forms,
                "problem": self.object,
                "form": form,
                "title": self.get_title(),
                "content_title": self.get_content_title(),
            }
        )
