import json
from collections import defaultdict
from operator import attrgetter
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import default_storage
from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import PermissionDenied
from django.db.models import Prefetch, prefetch_related_objects
from django.db.models import Q
from django.http import Http404
from django.http import HttpResponse
from django.http import HttpResponseBadRequest
from django.http import HttpResponseRedirect
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import escape
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
from django.views.generic import DetailView
from django.views.generic import ListView
from django.views import View

from judge import event_poster as event
from judge.highlight_code import highlight_code
from judge.models import (
    Contest,
    ContestParticipation,
    Language,
    Problem,
    ProblemTestCase,
    ProblemTranslation,
    Profile,
    Submission,
)
from judge.models.contest import get_contest_problem_ids
from judge.caching import cache_wrapper
from judge.utils.points import format_points
from judge.utils.hidden_results import (
    HIDDEN_RESULT_STATUS,
    _get_result_counts,
    _subtract_result_counts,
    get_result_data_with_hidden,
    hidden_result_submission_ids,
    is_problem_result_hidden,
    hidden_subtask_formats,
    mark_hidden_result_submissions,
    mark_submission_result_hidden,
)
from judge.utils.problems import (
    _get_result_data,
    contest_attempted_ids,
    contest_completed_ids,
)
from judge.utils.raw_sql import join_sql_subquery, use_straight_join
from judge.utils.submission_results import submission_result_url
from judge.utils.views import DiggPaginatorMixin, paginate_query_context
from judge.utils.infinite_paginator import InfinitePaginationMixin
from judge.utils.views import TitleMixin
from judge.utils.timedelta import nice_repr
from judge.views.contests import ContestMixin
from judge.views.problem import editor_policy, editor_policy_data
from judge.models.runtime import get_all_languages


def get_submission_result_colors():
    return settings.DMOJ_STATS_SUBMISSION_RESULT_COLORS


def is_generator_timeout_error(error):
    return bool(error and "generator timed out" in error.casefold())


def is_checker_timeout_error(error):
    return bool(error and "checker timed out" in error.casefold())


def submission_related(queryset):
    return queryset.select_related(
        "user", "problem", "language", "contest_object"
    ).only(
        "id",
        "user__id",
        "problem__name",
        "problem__code",
        "problem__is_public",
        "language__short_name",
        "language__key",
        "date",
        "time",
        "memory",
        "points",
        "result",
        "status",
        "case_points",
        "case_total",
        "current_testcase",
        "contest_object__format_name",
        "contest_object__format_config",
        "contest_object__key",
        "contest_object__name",
        "contest_object__start_time",
        "contest_object__end_time",
        "contest_object__scoreboard_visibility",
    )


class SubmissionMixin(object):
    model = Submission
    context_object_name = "submission"
    pk_url_kwarg = "submission"


class SubmissionDetailBase(LoginRequiredMixin, TitleMixin, SubmissionMixin, DetailView):
    queryset = (
        Submission.objects.select_related(
            "language",
            "problem",
            "user",
            "contest_object",
            "source",
            "contest__problem",
        )
        .prefetch_related("test_cases")
        .defer("problem__description", "user__about", "contest_object__description")
    )

    def get_object(self, queryset=None):
        submission = super(SubmissionDetailBase, self).get_object(queryset)
        if submission.is_accessible_by(self.request.profile):
            return submission

        raise PermissionDenied()

    @staticmethod
    def highlight_submission(submission):
        if not hasattr(submission, "source"):
            raise Http404()
        return highlight_code(
            submission.source.source,
            submission.language.pygments,
            linenos=False,
            title=submission.language,
        )

    def get_title(self):
        submission = self.object
        return _("Submission of %(problem)s by %(user)s") % {
            "problem": submission.problem.translated_name(self.request.LANGUAGE_CODE),
            "user": submission.user.username,
        }

    def get_content_title(self):
        submission = self.object
        return mark_safe(
            escape(_("Submission of %(problem)s by %(user)s"))
            % {
                "problem": format_html(
                    '<a href="{0}">{1}</a>',
                    reverse("problem_detail", args=[submission.problem.code]),
                    submission.problem.translated_name(self.request.LANGUAGE_CODE),
                ),
                "user": format_html(
                    '<a href="{0}">{1}</a>',
                    reverse("user_page", args=[submission.user.username]),
                    submission.user.username,
                ),
            }
        )


def get_hidden_subtasks(request, submission):
    contest = submission.contest_object
    if contest and contest.can_manage_activity_by(request.user):
        return set()
    # Per-problem is_result_hidden: hide ALL batches
    if contest:
        try:
            if submission.contest.is_result_hidden:
                all_batches = {
                    c.batch for c in submission.test_cases.all() if c.batch is not None
                }
                return all_batches if all_batches else {-1}
        except Exception:
            pass
    if contest and contest.format.has_hidden_subtasks:
        try:
            return contest.format.get_hidden_subtasks().get(
                str(submission.contest.problem.id), set()
            )
        except Exception:
            pass
    return set()


def make_batch(batch, cases, batch_scoring=None, include_cases=True):
    result = {"id": batch, "scoring": batch_scoring}
    if include_cases:
        result["cases"] = cases
    if batch:
        batch_total = sum(map(attrgetter("total"), cases))
        if batch_scoring == "min" and batch_total > 0:
            min_fraction = min(c.points / c.total if c.total else 0.0 for c in cases)
            result["points"] = min_fraction * batch_total
        else:
            result["points"] = sum(map(attrgetter("points"), cases))
        result["total"] = batch_total
        result["AC"] = abs(result["points"] - result["total"]) < 1e-5

    return result


def batch_scoring_by_problem(problem_ids):
    # Batch numbers correspond to S rows in order within each problem.
    scorings = defaultdict(dict)
    for problem_id, scoring in (
        ProblemTestCase.objects.filter(dataset_id__in=problem_ids, type="S")
        .order_by("dataset_id", "order")
        .values_list("dataset_id", "batch_scoring")
    ):
        batches = scorings[problem_id]
        batches[len(batches) + 1] = scoring
    return scorings


def group_test_cases(
    submission, hidden_subtasks, include_cases=True, batch_scorings=None
):
    cases = [c for c in submission.test_cases.all() if c.batch not in hidden_subtasks]
    if batch_scorings is None:
        batch_scorings = batch_scoring_by_problem([submission.problem_id])[
            submission.problem_id
        ]

    result = []
    buf = []
    last = None
    for case in cases:
        if case.batch != last and buf:
            result.append(
                make_batch(last, buf, batch_scorings.get(last), include_cases)
            )
            buf = []
        buf.append(case)
        last = case.batch
    if buf:
        result.append(make_batch(last, buf, batch_scorings.get(last), include_cases))
    return result


class SubmissionStatus(SubmissionDetailBase):
    template_name = "submission/status.html"
    highlight_source = True

    def can_manage_test_data(self):
        if not hasattr(self, "_can_manage_test_data"):
            self._can_manage_test_data = self.object.problem.can_manage_activity_by(
                self.request.user
            )
        return self._can_manage_test_data

    def can_see_testcases(self):
        contest_submission = self.object.contest_or_none
        if contest_submission is None:
            return True

        contest_problem = contest_submission.problem
        problem = self.object.problem
        contest = self.object.contest_object

        if contest_problem.show_testcases:
            return True
        if self.can_manage_test_data():
            return True
        if contest.can_manage_activity_by(self.request.user):
            return True
        if not problem.is_public:
            return False
        if contest.is_in_contest(self.request.user):
            return False
        if not contest.ended:
            return False
        if contest_submission.participation.ended:
            return True
        return False

    def get_context_data(self, **kwargs):
        context = super(SubmissionStatus, self).get_context_data(**kwargs)
        submission = self.object

        context["hidden_subtasks"] = get_hidden_subtasks(self.request, self.object)
        context["is_result_hidden"] = False
        contest_sub = submission.contest_or_none
        if contest_sub and contest_sub.is_result_hidden:
            if not submission.contest_object.can_manage_activity_by(self.request.user):
                context["is_result_hidden"] = True
        context["last_msg"] = event.last()
        context["batches"] = group_test_cases(
            submission, context["hidden_subtasks"], True
        )
        context["time_limit"] = submission.problem.time_limit
        context["can_see_testcases"] = False
        context["can_manage_test_data"] = self.can_manage_test_data()
        context["test_data_feedback"] = ""
        context["test_data_timeout_component"] = None
        if context["can_manage_test_data"] and submission.status == "IE":
            if is_generator_timeout_error(submission.error):
                context["test_data_timeout_component"] = "generator"
            elif is_checker_timeout_error(submission.error):
                context["test_data_timeout_component"] = "checker"
        context["result_json_url"] = ""
        if self.highlight_source:
            context["highlighted_source"] = self.highlight_submission(submission)

        if self.can_see_testcases():
            context["can_see_testcases"] = True
            if (
                submission.status == "D"
                and not context["is_result_hidden"]
                and not context["hidden_subtasks"]
            ):
                context["result_json_url"] = submission_result_url(submission.id)
        if context["can_manage_test_data"]:
            try:
                context["test_data_feedback"] = submission.problem.data_files.feedback
            except ObjectDoesNotExist:
                pass
        try:
            lang_limit = submission.problem.language_limits.get(
                language=submission.language
            )
        except ObjectDoesNotExist:
            pass
        else:
            context["time_limit"] = lang_limit.time_limit
        return context


class SubmissionTestCaseQuery(SubmissionStatus):
    template_name = "submission/status-testcases.html"
    highlight_source = False

    def get(self, request, *args, **kwargs):
        if "id" not in request.GET or not request.GET["id"].isdigit():
            return HttpResponseBadRequest()
        self.kwargs[self.pk_url_kwarg] = kwargs[self.pk_url_kwarg] = int(
            request.GET["id"]
        )
        return super(SubmissionTestCaseQuery, self).get(request, *args, **kwargs)


class SubmissionSourcePreview(SubmissionStatus):
    # Use the same access check as the full page without fetching test cases.
    queryset = SubmissionDetailBase.queryset.prefetch_related(None)

    def get(self, request, *args, **kwargs):
        self.object = submission = self.get_object()
        if request.GET.get("editor") == "1":
            if not hasattr(submission, "source"):
                raise Http404()
            return JsonResponse(
                {
                    "source": submission.source.source,
                    "highlighted_source": highlight_code(
                        submission.source.source,
                        submission.language.pygments,
                        linenos=False,
                    ),
                },
                headers={"Cache-Control": "private, no-store"},
            )
        return JsonResponse(
            {"highlighted_source": self.highlight_submission(submission)},
            headers={"Cache-Control": "private, no-store"},
        )


class SubmissionSourceRaw(SubmissionDetailBase):
    def get(self, request, *args, **kwargs):
        submission = self.get_object()
        return HttpResponse(submission.source.source, content_type="text/plain")


@require_POST
def abort_submission(request, submission):
    submission = get_object_or_404(Submission, id=int(submission))
    # if (not request.user.is_authenticated or (submission.was_rejudged or (request.profile != submission.user)) and
    #         not request.user.has_perm('abort_any_submission')):
    #     raise PermissionDenied()
    if not request.user.is_authenticated or not request.user.has_perm(
        "abort_any_submission"
    ):
        raise PermissionDenied()
    submission.abort()
    return HttpResponseRedirect(reverse("submission_status", args=(submission.id,)))


def prepare_submission_rows(request, submissions):
    """Apply the same viewer permissions to full lists, editor history and live rows."""
    rows = list(submissions)
    Profile.get_cached_instances(*[s.user_id for s in rows])
    mark_hidden_result_submissions(rows, request.user)
    hidden_by_contest = {}
    partial = []
    for sub in rows:
        contest = sub.contest_object
        if (
            not contest
            or not contest.format_class.has_hidden_subtasks
            or getattr(sub, "_is_result_hidden", False)
        ):
            continue
        if contest.pk not in hidden_by_contest:
            hidden_by_contest[contest.pk] = (
                None
                if contest.can_manage_activity_by(request.user)
                else contest.format.get_hidden_subtasks()
            )
        if hidden_by_contest[contest.pk] is not None:
            mark_submission_result_hidden(sub)
            if sub.status == "D":
                partial.append(sub)

    # Only these rows need case data. Never fall back to the private total
    # if the contest link or the batch configuration is missing.
    if partial:
        prefetch_related_objects(partial, "contest", "test_cases")
        scoring = batch_scoring_by_problem({s.problem_id for s in partial})
        for sub in partial:
            if not sub.contest_or_none:
                continue
            hidden = hidden_by_contest[sub.contest_object_id].get(
                str(sub.contest.problem_id)
            )
            if hidden is None:
                continue
            batches = group_test_cases(sub, hidden, False, scoring[sub.problem_id])
            sub.batches = [batch for batch in batches if batch["id"]]
            sub.case_points = sum(batch["points"] for batch in sub.batches)
    return rows


class SubmissionsListBase(DiggPaginatorMixin, TitleMixin, ListView):
    model = Submission
    paginate_by = 50
    limit_anonymous_pages = True
    show_problem = True
    title = gettext_lazy("All submissions")
    content_title = gettext_lazy("All submissions")
    page_type = "all_submissions_list"
    template_name = "submission/list.html"
    context_object_name = "submissions"
    include_frozen = False
    editor_history = False
    organization = None

    def get_result_data(self):
        result = self._get_result_data()
        for category in result["categories"]:
            category["name"] = _(category["name"])
        return result

    def _get_result_data(self):
        return get_result_data_with_hidden(
            self.get_queryset().order_by(), self.request.user
        )

    def access_check(self, request):
        pass

    def get_status_filter(self):
        submission_results = {i for i, _ in Submission.RESULT}
        submission_statuses = {i for i, _ in Submission.STATUS}
        selected_results = [
            status for status in self.selected_statuses if status in submission_results
        ]
        selected_statuses = [
            status
            for status in self.selected_statuses
            if status in submission_statuses and status not in submission_results
        ]

        status_filter = Q(pk__in=[])
        if selected_results:
            status_filter |= Q(result__in=selected_results)
        if selected_statuses:
            status_filter |= Q(status__in=selected_statuses)
        return status_filter

    def apply_status_filter(self, queryset):
        status_filter = self.get_status_filter()
        hidden_filter = Q(
            pk__in=hidden_result_submission_ids(
                self.request.user, include_subtasks=True
            )
        )
        visible_filter = ~hidden_filter
        show_hidden = HIDDEN_RESULT_STATUS in self.selected_statuses
        has_real_status = any(
            status != HIDDEN_RESULT_STATUS for status in self.selected_statuses
        )
        if show_hidden and has_real_status:
            return queryset.filter((status_filter & visible_filter) | hidden_filter)
        if show_hidden:
            return queryset.filter(hidden_filter)
        return queryset.filter(status_filter & visible_filter)

    def get_queryset_without_status_filter(self):
        selected_statuses = self.selected_statuses
        self.selected_statuses = []
        try:
            return self.get_queryset()
        finally:
            self.selected_statuses = selected_statuses

    def hide_contest_in_row(self):
        return self.in_contest

    @cached_property
    def in_contest(self):
        # Only True for contest-specific views (e.g. ContestSubmissions)
        # General submission views should not filter by contest
        return False

    @cached_property
    def contest(self):
        return self.request.profile.current_contest.contest

    def _get_entire_queryset(self):
        organization = self.organization or self.request.organization
        if organization:
            queryset = Submission.objects.filter(
                contest_object__organizations=organization
            )
        else:
            queryset = Submission.objects.all()
        use_straight_join(queryset)
        queryset = submission_related(queryset.order_by("-id"))
        if self.show_problem:
            queryset = queryset.prefetch_related(
                Prefetch(
                    "problem__translations",
                    queryset=ProblemTranslation.objects.filter(
                        language=self.request.LANGUAGE_CODE
                    ),
                    to_attr="_trans",
                )
            )
        if self.in_contest:
            queryset = queryset.filter(contest_object=self.contest)
            if not self.can_see_other_contest_submissions:
                queryset = queryset.filter(user=self.request.profile)
            if self.contest.freeze_after and not self.include_frozen:
                queryset = queryset.exclude(
                    ~Q(user=self.request.profile),
                    date__gte=self.contest.freeze_after + self.contest.start_time,
                )
        else:
            queryset = queryset.select_related("contest_object").defer(
                "contest_object__description"
            )

            # This is not technically correct since contest organizers *should* see these, but
            # the join would be far too messy
            if not self.request.user.has_perm("judge.see_private_contest"):
                # Show submissions for any contest you can edit or visible scoreboard
                contest_queryset = Contest.objects.filter(
                    Q(authors=self.request.profile)
                    | Q(curators=self.request.profile)
                    | Q(scoreboard_visibility=Contest.SCOREBOARD_VISIBLE)
                    | Q(end_time__lt=timezone.now())
                ).distinct()
                queryset = queryset.filter(
                    Q(user=self.request.profile)
                    | Q(contest_object__in=contest_queryset)
                    | Q(contest_object__isnull=True)
                )

        if self.selected_languages:
            queryset = queryset.filter(language__in=self.selected_languages)
        if self.selected_statuses:
            queryset = self.apply_status_filter(queryset)

        return queryset

    def get_queryset(self):
        queryset = self._get_entire_queryset()
        if not self.in_contest:
            join_sql_subquery(
                queryset,
                subquery=str(
                    Problem.get_visible_problems(self.request.user)
                    .distinct()
                    .only("id")
                    .query
                ),
                params=[],
                join_fields=[("problem_id", "id")],
                alias="visible_problems",
                related_model=Problem,
            )
        return queryset

    def get_my_submissions_page(self):
        return None

    def get_friend_submissions_page(self):
        return None

    def get_all_submissions_page(self):
        return reverse("all_submissions")

    def get_user_submissions_url_template(self):
        return reverse("all_user_submissions", kwargs={"user": "__username__"})

    def get_searchable_status_codes(self):
        all_statuses = list(Submission.RESULT)
        all_statuses.extend([i for i in Submission.STATUS if i not in all_statuses])
        hidden_codes = ["SC"]
        if not self.request.user.is_staff:
            hidden_codes += ["IE"]
        all_statuses = [
            (key, value) for key, value in all_statuses if key not in hidden_codes
        ]
        all_statuses.append((HIDDEN_RESULT_STATUS, _("Hidden")))
        return all_statuses

    def in_hidden_subtasks_contest(self):
        return (
            self.in_contest
            and self.contest.format.has_hidden_subtasks
            and not self.contest.can_manage_activity_by(self.request.user)
        )

    @cached_property
    def can_see_other_contest_submissions(self):
        return (
            not self.in_hidden_subtasks_contest()
            and self.contest.can_see_full_scoreboard(self.request.user)
        )

    def get_context_data(self, **kwargs):
        context = super(SubmissionsListBase, self).get_context_data(**kwargs)
        context["dynamic_update"] = False
        context["show_problem"] = self.show_problem
        context["profile"] = self.request.profile
        context["all_languages"] = get_all_languages()
        context["selected_languages"] = self.selected_languages_key
        context["all_statuses"] = self.get_searchable_status_codes()
        context["selected_statuses"] = self.selected_statuses
        context["can_show_result_data"] = not self.in_hidden_subtasks_contest()
        context["my_submissions_link"] = self.get_my_submissions_page()
        context["friend_submissions_link"] = self.get_friend_submissions_page()
        context["all_submissions_link"] = self.get_all_submissions_page()
        context["user_submissions_url_template"] = (
            self.get_user_submissions_url_template()
        )
        context["page_type"] = self.page_type
        context["hide_contest_in_row"] = self.hide_contest_in_row()

        context["can_filter_contest_friends"] = (
            self.in_contest and self.can_see_other_contest_submissions
        )
        prepare_submission_rows(self.request, context["submissions"])
        # Add pagination context for parameter-based pagination
        context.update(paginate_query_context(self.request))

        # Prefetch data
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE, *[s.problem_id for s in context["submissions"]]
        )

        return context

    def get(self, request, *args, **kwargs):
        check = self.access_check(request)
        if check is not None:
            return check

        self.selected_languages = request.GET.getlist("language")
        self.selected_statuses = request.GET.getlist("status")
        self.selected_languages_key = []

        if self.selected_languages:
            languages = Language.objects.filter(key__in=self.selected_languages).values(
                "id", "key"
            )
            self.selected_languages = [i["id"] for i in languages]
            self.selected_languages_key = [i["key"] for i in languages]
        if self.selected_statuses:
            allowed_statuses = [i for i, _ in Submission.RESULT + Submission.STATUS] + [
                HIDDEN_RESULT_STATUS
            ]
            self.selected_statuses = [
                i for i in self.selected_statuses if i in allowed_statuses
            ]

        if self.in_contest and self.contest.can_manage_activity_by(self.request.user):
            self.include_frozen = True

        # Use the normal list's access checks, filters and ordering. The editor
        # only needs a short first page, without a COUNT or source blobs.
        if self.editor_history and request.GET.get("editor") == "1":
            last_msg = (
                event.last()
                if request.user.is_authenticated and "refresh" not in request.GET
                else 0
            )
            queryset = self.get_queryset()
            own = getattr(self, "is_own", False)
            if own and "watch" in request.GET:
                # Keep long-running attempts visible even after they leave page one.
                ids = request.GET["watch"].split(",")
                if len(ids) > 15 or any(
                    not (key.isdecimal() and len(key) <= 18) for key in ids
                ):
                    return HttpResponseBadRequest()
                queryset = queryset.filter(pk__in=ids)
            submissions = prepare_submission_rows(request, queryset[:15])
            response = render(
                request,
                "problem/history_rows.html",
                {
                    "submissions": submissions,
                    "last_msg": last_msg,
                },
            )
            # Recheck quota on the first page and on completion, not on each
            # pending poll. An internal judge error restores a contest attempt.
            if (
                own
                and request.GET.get("policy") == "1"
                and (
                    "watch" not in request.GET or any(s.is_graded for s in submissions)
                )
            ):
                policy = editor_policy(request, self.problem)
                data = editor_policy_data(policy)
                # Use the same participation and full score as the problem list.
                # A single verdict may be partial or worse than a previous attempt.
                entry = policy["contest_problem"]
                if (
                    entry
                    and not entry.is_result_hidden
                    and not entry.contest.format.has_hidden_subtasks
                ):
                    if self.problem.pk in contest_completed_ids(request.participation):
                        data["progress"] = "solved"
                    elif self.problem.pk in contest_attempted_ids(
                        request.participation
                    ):
                        data["progress"] = "attempted"
                response["X-Editor-Policy"] = json.dumps(data)
            response["Cache-Control"] = "private, no-store"
            return response

        if "results" in request.GET:
            response = {}
            if not self.in_hidden_subtasks_contest():
                response["results_json"] = self.get_result_data()
                response["results_colors_json"] = get_submission_result_colors()
            else:
                response["results_json"] = None
            return JsonResponse(response)

        return super(SubmissionsListBase, self).get(request, *args, **kwargs)


class UserMixin(object):
    def get(self, request, *args, **kwargs):
        if "user" not in kwargs and "participation" not in kwargs:
            raise ImproperlyConfigured("Must pass a user or participation")
        if "user" in kwargs:
            self.profile = get_object_or_404(Profile, user__username=kwargs["user"])
            self.username = kwargs["user"]
        else:
            self.participation = get_object_or_404(
                ContestParticipation, id=kwargs["participation"]
            )
            self.profile = self.participation.user
            self.username = self.profile.username
        if self.profile == request.profile:
            self.include_frozen = True
        return super(UserMixin, self).get(request, *args, **kwargs)


class ConditionalUserTabMixin(object):
    def get_context_data(self, **kwargs):
        context = super(ConditionalUserTabMixin, self).get_context_data(**kwargs)
        if self.request.user.is_authenticated and self.request.profile == self.profile:
            context["page_type"] = "my_submissions_tab"
        else:
            context["page_type"] = "user_submissions_tab"
            context["tab_username"] = self.profile.username
        return context


class GeneralSubmissions(SubmissionsListBase):
    def get_my_submissions_page(self):
        if self.request.user.is_authenticated:
            return reverse(
                "all_user_submissions", kwargs={"user": self.request.user.username}
            )
        return None

    def get_friend_submissions_page(self):
        if self.request.user.is_authenticated:
            return reverse("all_friend_submissions")
        return None


class AllUserSubmissions(ConditionalUserTabMixin, UserMixin, GeneralSubmissions):
    def get_queryset(self):
        return (
            super(AllUserSubmissions, self)
            .get_queryset()
            .filter(user_id=self.profile.id)
        )

    def get_title(self):
        if self.request.user.is_authenticated and self.request.profile == self.profile:
            return _("All my submissions")
        return _("All submissions by %s") % self.username

    def get_content_title(self):
        if self.request.user.is_authenticated and self.request.profile == self.profile:
            return format_html(_("All my submissions"))
        return format_html(
            _('All submissions by <a href="{1}">{0}</a>'),
            self.username,
            reverse("user_page", args=[self.username]),
        )

    def get_context_data(self, **kwargs):
        context = super(AllUserSubmissions, self).get_context_data(**kwargs)
        context["dynamic_update"] = context["page_obj"].number == 1
        context["dynamic_user_id"] = self.profile.id
        context["last_msg"] = event.last()
        return context


class AllFriendSubmissions(
    LoginRequiredMixin, InfinitePaginationMixin, GeneralSubmissions
):
    def get_queryset(self):
        friends = self.request.profile.get_following_ids(True)
        return (
            super(AllFriendSubmissions, self).get_queryset().filter(user_id__in=friends)
        )

    def get_title(self):
        return _("All friend submissions")

    def get_context_data(self, **kwargs):
        context = super(AllFriendSubmissions, self).get_context_data(**kwargs)
        context["dynamic_update"] = False
        context["page_type"] = "friend_tab"
        return context


class ProblemSubmissionsBase(SubmissionsListBase):
    editor_history = True
    show_problem = False
    dynamic_update = True
    check_contest_in_access_check = False

    def get_queryset(self):
        if (
            self.in_contest
            and not self.contest.contest_problems.filter(
                problem_id=self.problem.id
            ).exists()
        ):
            raise Http404()
        return (
            super(ProblemSubmissionsBase, self)
            ._get_entire_queryset()
            .filter(problem_id=self.problem.id)
        )

    def get_title(self):
        return _("All submissions for %s") % self.problem_name

    def get_content_title(self):
        problem_link = format_html(
            '<a href="{}">{}</a>',
            reverse("problem_detail", args=[self.problem.code]),
            self.problem_name,
        )
        return mark_safe(
            escape(_("Submissions for %(problem)s")) % {"problem": problem_link}
        )

    def access_check_contest(self, request):
        if self.in_contest:
            if not self.contest.can_see_own_scoreboard(request.user):
                raise Http404()
            if not self.contest.is_accessible_by(request.user):
                raise Http404()

    def access_check(self, request):
        if self.check_contest_in_access_check:
            self.access_check_contest(request)
        else:
            is_own = hasattr(self, "is_own") and self.is_own
            if not is_own and not self.problem.is_accessible_by(
                request.user, request.in_contest
            ):
                raise Http404()

    def get(self, request, *args, **kwargs):
        if "problem" not in kwargs:
            raise ImproperlyConfigured(_("Must pass a problem"))
        self.problem = get_object_or_404(Problem, code=kwargs["problem"])
        self.problem_name = self.problem.translated_name(self.request.LANGUAGE_CODE)
        return super(ProblemSubmissionsBase, self).get(request, *args, **kwargs)

    def get_all_submissions_page(self):
        return reverse(
            "chronological_submissions", kwargs={"problem": self.problem.code}
        )

    def get_user_submissions_url_template(self):
        return reverse(
            "user_submissions",
            kwargs={"problem": self.problem.code, "user": "__username__"},
        )

    def get_context_data(self, **kwargs):
        context = super(ProblemSubmissionsBase, self).get_context_data(**kwargs)
        if self.dynamic_update:
            context["dynamic_update"] = context["page_obj"].number == 1
            context["dynamic_problem_id"] = self.problem.id
            context["last_msg"] = event.last()
        context["best_submissions_link"] = reverse(
            "ranked_submissions", kwargs={"problem": self.problem.code}
        )
        filter_query = urlencode(
            {"status": self.selected_statuses, "language": self.selected_languages_key},
            doseq=True,
        )
        context["problem_submissions_filter_suffix"] = (
            f"?{filter_query}" if filter_query else ""
        )
        context["problem_result_hidden"] = (
            self.request.in_contest
            and is_problem_result_hidden(
                self.request.participation.contest, self.problem.id, self.request.user
            )
        )
        context["problem"] = self.problem
        return context


class ProblemSubmissions(ProblemSubmissionsBase):
    def get_my_submissions_page(self):
        if self.request.user.is_authenticated:
            return reverse(
                "user_submissions",
                kwargs={
                    "problem": self.problem.code,
                    "user": self.request.user.username,
                },
            )


class UserProblemSubmissions(ConditionalUserTabMixin, UserMixin, ProblemSubmissions):
    check_contest_in_access_check = False

    @cached_property
    def is_own(self):
        return (
            self.request.user.is_authenticated and self.request.profile == self.profile
        )

    def access_check(self, request):
        super(UserProblemSubmissions, self).access_check(request)

        if not self.is_own:
            self.access_check_contest(request)

    def get_queryset(self):
        return (
            super(UserProblemSubmissions, self)
            .get_queryset()
            .filter(user_id=self.profile.id)
        )

    def get_title(self):
        if self.is_own:
            return _("My submissions for %(problem)s") % {"problem": self.problem_name}
        return _("%(user)s's submissions for %(problem)s") % {
            "user": self.username,
            "problem": self.problem_name,
        }

    def get_content_title(self):
        if self.is_own:
            return super().get_content_title()
        return format_html(
            """<a href="{1}">{0}</a>'s submissions for <a href="{3}">{2}</a>""",
            self.username,
            reverse("user_page", args=[self.username]),
            self.problem_name,
            reverse("problem_detail", args=[self.problem.code]),
        )

    def get_context_data(self, **kwargs):
        context = super(UserProblemSubmissions, self).get_context_data(**kwargs)
        context["dynamic_user_id"] = self.profile.id
        return context


def single_submission(request, submission_id, show_problem=True):
    request.no_profile_update = True
    authenticated = request.user.is_authenticated
    submission = get_object_or_404(
        submission_related(Submission.objects.all()), id=int(submission_id)
    )

    if not submission.problem.is_accessible_by(request.user):
        raise Http404()

    if (
        authenticated
        and submission.contest_object_id
        and not submission.contest_object.can_see_full_scoreboard(request.user)
        and submission.user_id != request.profile.id
        and not submission.contest_object.can_manage_activity_by(request.user)
    ):
        raise Http404()

    prepare_submission_rows(request, [submission])

    return render(
        request,
        "submission/row.html",
        {
            "submission": submission,
            "show_problem": show_problem,
            "problem_name": show_problem
            and submission.problem.translated_name(request.LANGUAGE_CODE),
            "profile": request.profile if authenticated else None,
        },
    )


def single_submission_query(request):
    request.no_profile_update = True
    if "id" not in request.GET or not request.GET["id"].isdigit():
        return HttpResponseBadRequest()
    try:
        show_problem = int(request.GET.get("show_problem", "1"))
    except ValueError:
        return HttpResponseBadRequest()
    return single_submission(request, int(request.GET["id"]), bool(show_problem))


class AllSubmissions(InfinitePaginationMixin, GeneralSubmissions):
    stats_update_interval = 3600

    @property
    def use_infinite_pagination(self):
        return not self.in_contest

    def get_context_data(self, **kwargs):
        context = super(AllSubmissions, self).get_context_data(**kwargs)
        context["dynamic_update"] = (
            context["page_obj"].number == 1
        ) and not self.request.organization
        context["last_msg"] = event.last()
        context["stats_update_interval"] = self.stats_update_interval
        return context

    def _get_global_hidden_result_scope(self):
        if self.request.user.is_authenticated and self.request.user.has_perm(
            "judge.edit_all_contest"
        ):
            return None
        if not self.request.user.is_authenticated:
            return ()
        editable_contest_ids = tuple(
            Contest.objects.filter(
                Q(authors=self.request.profile) | Q(curators=self.request.profile)
            )
            .order_by("id")
            .values_list("id", flat=True)
            .distinct()
        )
        return editable_contest_ids

    def _get_result_data(self):
        if self.request.organization or self.in_contest:
            return super(AllSubmissions, self)._get_result_data()

        editable_contest_ids = self._get_global_hidden_result_scope()
        return _get_global_submission_result_data(
            tuple(sorted(self.selected_statuses)),
            tuple(sorted(self.selected_languages)),
            editable_contest_ids,
        )


class ForceContestMixin(object):
    @property
    def in_contest(self):
        return True

    @property
    def contest(self):
        return self._contest

    def access_check(self, request):
        super(ForceContestMixin, self).access_check(request)

        if not request.user.has_perm("judge.see_private_contest"):
            if not self.contest.is_visible:
                raise Http404()
            if (
                self.contest.start_time is not None
                and self.contest.start_time > timezone.now()
            ):
                raise Http404()

    def get_problem_number(self, problem):
        return (
            self.contest.contest_problems.select_related("problem")
            .get(problem=problem)
            .order
        )

    def get(self, request, *args, **kwargs):
        if "contest" not in kwargs:
            raise ImproperlyConfigured(_("Must pass a contest"))
        self._contest = get_object_or_404(Contest, key=kwargs["contest"])
        return super(ForceContestMixin, self).get(request, *args, **kwargs)


class ContestSubmissions(
    LoginRequiredMixin, ContestMixin, ForceContestMixin, SubmissionsListBase
):
    editor_history = True
    check_contest_in_access_check = True
    template_name = "contest/submissions.html"
    context_object_name = "submissions"

    def hide_contest_in_row(self):
        return True

    def access_check(self, request):
        super().contest_access_check(self.contest)
        super().access_check(request)

    def get_title(self):
        return _("Submissions in") + " " + self.contest.name

    def get_content_title(self):
        return format_html(
            _('Submissions in <a href="{0}">{1}</a>'),
            reverse("contest_view", args=[self.contest.key]),
            self.contest.name,
        )

    @cached_property
    def user_filter(self):
        selected = self.request.GET.get("user_filter")
        if selected == "all":
            return selected
        if selected == "friends" and self.can_see_other_contest_submissions:
            return selected
        return "me"

    @cached_property
    def selected_problem(self):
        problem_code = self.request.GET.get("problem")
        if problem_code:
            try:
                cp = self.contest.contest_problems.get(problem__code=problem_code)
                return cp.problem
            except self.contest.contest_problems.model.DoesNotExist:
                pass
        return None

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.user_filter == "me":
            queryset = queryset.filter(user=self.request.profile)
        elif self.user_filter == "friends":
            queryset = queryset.filter(
                user_id__in=self.request.profile.get_following_ids(True)
            )
        if self.selected_problem:
            queryset = queryset.filter(problem=self.selected_problem)
        return queryset

    def get_context_data(self, **kwargs):
        self.object = self.contest
        context = super(ContestSubmissions, self).get_context_data(**kwargs)
        context["contest"] = self.contest
        context["page_type"] = "submissions"
        context["user_filter"] = self.user_filter
        contest_problem_ids = get_contest_problem_ids(self.contest.id)
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE, *contest_problem_ids
        )
        context["contest_problems"] = Problem.get_cached_instances(*contest_problem_ids)
        context["selected_problem"] = (
            self.selected_problem.code if self.selected_problem else ""
        )
        return context


class UserContestSubmissions(ForceContestMixin, UserProblemSubmissions):
    check_contest_in_access_check = True
    template_name = "contest/submissions.html"

    def get_title(self):
        if self.problem.is_accessible_by(self.request.user):
            return "%s's submissions for %s in %s" % (
                self.username,
                self.problem_name,
                self.contest.name,
            )
        return "%s's submissions for problem %s in %s" % (
            self.username,
            self.get_problem_number(self.problem),
            self.contest.name,
        )

    def access_check(self, request):
        super(UserContestSubmissions, self).access_check(request)
        if not self.contest.users.filter(user_id=self.profile.id).exists():
            raise Http404()

    def get_content_title(self):
        if self.problem.is_accessible_by(self.request.user):
            return format_html(
                _(
                    '<a href="{1}">{0}</a>\'s submissions for '
                    '<a href="{3}">{2}</a> in <a href="{5}">{4}</a>'
                ),
                self.username,
                reverse("user_page", args=[self.username]),
                self.problem_name,
                reverse("problem_detail", args=[self.problem.code]),
                self.contest.name,
                reverse("contest_view", args=[self.contest.key]),
            )
        return format_html(
            _(
                '<a href="{1}">{0}</a>\'s submissions for '
                'problem {2} in <a href="{4}">{3}</a>'
            ),
            self.username,
            reverse("user_page", args=[self.username]),
            self.get_problem_number(self.problem),
            self.contest.name,
            reverse("contest_view", args=[self.contest.key]),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["contest"] = self.contest
        context["page_type"] = "submissions"
        context["can_edit"] = self.contest.can_manage_activity_by(self.request.user)
        context["can_access"] = self.contest.is_accessible_by(self.request.user)
        context["now"] = timezone.now()
        context["user_filter"] = "me" if self.is_own else "participant"
        if not self.is_own:
            context["contest_submission_username"] = self.username
        contest_problem_ids = get_contest_problem_ids(self.contest.id)
        Problem.prefetch_cache_i18n_name(
            self.request.LANGUAGE_CODE, *contest_problem_ids
        )
        context["contest_problems"] = Problem.get_cached_instances(*contest_problem_ids)
        context["selected_problem"] = self.problem.code
        return context


class UserContestSubmissionsAjax(UserContestSubmissions):
    template_name = "submission/user-ajax.html"

    def access_check(self, request):
        if self.participation.contest_id != self.contest.id:
            raise Http404()
        return super().access_check(request)

    def get_queryset(self):
        return super().get_queryset().filter(contest__participation=self.participation)

    def contest_time(self, s):
        return None
        if s.contest.participation.live:
            if self.contest.time_limit:
                return s.date - s.contest.participation.real_start
            return s.date - self.contest.start_time
        return None

    def get_best_subtask_points(self):
        if self.contest.format.has_hidden_subtasks:
            contest_problem = self.contest.contest_problems.get(problem=self.problem)
            best_subtasks = {}
            total_points = 0
            problem_points = 0
            achieved_points = 0
            hidden_subtasks = self.contest.format.get_hidden_subtasks()

            for (
                problem_id,
                pp,
                time,
                subtask_points,
                total_subtask_points,
                subtask,
                sub_id,
            ) in self.contest.format.get_results_by_subtask(
                self.participation, self.include_frozen
            ):
                if contest_problem.id != problem_id or total_subtask_points == 0:
                    continue

                if not subtask:
                    subtask = 0

                problem_points = pp
                submission = Submission.objects.get(id=sub_id)

                if subtask in hidden_subtasks.get(
                    str(problem_id), set()
                ) and not self.contest.can_manage_activity_by(self.request.user):
                    best_subtasks[subtask] = {
                        "submission": None,
                        "contest_time": None,
                        "points": "???",
                        "total": total_subtask_points,
                    }
                else:
                    submission_time = self.contest_time(submission)
                    if submission_time:
                        contest_time = nice_repr(submission_time, "noday")
                    else:
                        contest_time = None
                    best_subtasks[subtask] = {
                        "submission": submission,
                        "contest_time": contest_time,
                        "points": subtask_points,
                        "total": total_subtask_points,
                    }
                    achieved_points += subtask_points

                total_points += total_subtask_points

            for subtask in best_subtasks.values():
                if subtask["points"] != "???":
                    subtask["points"] = format_points(
                        subtask["points"] / total_points * problem_points,
                        self.contest.points_precision,
                    )
                subtask["total"] = format_points(
                    subtask["total"] / total_points * problem_points,
                    self.contest.points_precision,
                )

            if total_points > 0 and best_subtasks:
                achieved_points = achieved_points / total_points * problem_points
                return best_subtasks, achieved_points, problem_points

        return None

    def get_context_data(self, **kwargs):
        context = super(UserContestSubmissionsAjax, self).get_context_data(**kwargs)
        context["contest"] = self.contest
        context["problem"] = self.problem
        context["profile"] = self.profile

        contest_problem = self.contest.contest_problems.get(problem=self.problem)
        result_hidden = (
            contest_problem.is_result_hidden
            and not self.contest.can_manage_activity_by(self.request.user)
        )
        context["is_result_hidden"] = result_hidden

        filtered_submissions = []

        # Only show this for some users when using ioi16
        if (
            result_hidden
            or not self.contest.format.has_hidden_subtasks
            or self.contest.can_manage_activity_by(self.request.user)
        ):
            for s in context["submissions"]:
                if not hasattr(s, "contest"):
                    continue
                contest_time = self.contest_time(s)
                if contest_time:
                    s.contest_time = nice_repr(contest_time, "noday")
                else:
                    s.contest_time = None
                total = format_points(
                    contest_problem.points, self.contest.points_precision
                )
                if not result_hidden:
                    points = format_points(
                        s.contest.points, self.contest.points_precision
                    )
                    s.display_point = f"{points} / {total}"
                filtered_submissions.append(s)
            context["submissions"] = filtered_submissions
        else:
            context["submissions"] = None

        if not result_hidden:
            best_subtasks = self.get_best_subtask_points()
            if best_subtasks:
                (
                    context["best_subtasks"],
                    context["points"],
                    context["total"],
                ) = best_subtasks
                if context["points"] != "???":
                    context["points"] = format_points(
                        context["points"], self.contest.points_precision
                    )
                context["total"] = format_points(
                    context["total"], self.contest.points_precision
                )
                context["subtasks"] = sorted(context["best_subtasks"].keys())
        return context

    def get(self, request, *args, **kwargs):
        try:
            return super(UserContestSubmissionsAjax, self).get(request, *args, **kwargs)
        except Http404:
            return HttpResponse(_("You don't have permission to access."))


class SubmissionSourceFileView(View):
    def get(self, request, filename):
        # Redirect to storage URL (works with both local media and S3)
        storage_path = f"submissions/{filename}"
        if not default_storage.exists(storage_path):
            raise Http404("File not found")
        return HttpResponseRedirect(default_storage.url(storage_path))


def _get_global_hidden_submission_queryset(queryset, editable_contest_ids):
    if editable_contest_ids is None:
        return queryset.none()

    queryset = queryset.filter(
        Q(contest__is_result_hidden=True)
        | Q(contest_object__format_name__in=hidden_subtask_formats()),
        contest__problem__problem__isnull=False,
    )
    if editable_contest_ids:
        queryset = queryset.exclude(
            contest__problem__contest_id__in=editable_contest_ids
        )
    return queryset


def _get_visible_result_data(queryset, hidden_queryset):
    hidden_counts = _get_result_counts(hidden_queryset)
    return (
        _get_result_data(
            _subtract_result_counts(_get_result_counts(queryset), hidden_counts)
        ),
        sum(hidden_counts.values()),
    )


def _get_empty_result_data():
    return _get_result_data(defaultdict(int))


def _get_hidden_count(hidden_queryset):
    return sum(_get_result_counts(hidden_queryset).values())


def _get_status_filter(statuses):
    submission_results = {i for i, _ in Submission.RESULT}
    submission_statuses = {i for i, _ in Submission.STATUS}
    selected_results = [status for status in statuses if status in submission_results]
    selected_statuses = [
        status
        for status in statuses
        if status in submission_statuses and status not in submission_results
    ]

    status_filter = Q(pk__in=[])
    if selected_results:
        status_filter |= Q(result__in=selected_results)
    if selected_statuses:
        status_filter |= Q(status__in=selected_statuses)
    return status_filter


@cache_wrapper(prefix="gsrd_hidden_v2", timeout=3600, expected_type=dict)
def _get_global_submission_result_data(statuses, languages, editable_contest_ids):
    queryset = Submission.objects.all()
    if languages:
        queryset = queryset.filter(language_id__in=languages)
    hidden_queryset = _get_global_hidden_submission_queryset(
        queryset, editable_contest_ids
    )

    if statuses:
        status_filter = _get_status_filter(statuses)
        show_hidden = HIDDEN_RESULT_STATUS in statuses
        has_real_status = any(status != HIDDEN_RESULT_STATUS for status in statuses)
        if has_real_status:
            queryset = queryset.filter(status_filter)
            hidden_status_queryset = hidden_queryset.filter(status_filter)
            result, _ = _get_visible_result_data(queryset, hidden_status_queryset)
        else:
            result = _get_empty_result_data()
        hidden_count = _get_hidden_count(hidden_queryset) if show_hidden else 0
    else:
        result, hidden_count = _get_visible_result_data(queryset, hidden_queryset)

    if hidden_count:
        result["categories"].append(
            {
                "code": HIDDEN_RESULT_STATUS,
                "name": gettext_noop("Hidden"),
                "count": hidden_count,
            }
        )
        result["total"] += hidden_count
    return result
