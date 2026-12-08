import json
from datetime import datetime, timezone as datetime_timezone
from collections import defaultdict
from itertools import groupby
from operator import itemgetter
from urllib.parse import urlencode

from django.core.cache import cache
from django.conf import settings
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import (
    Http404,
    HttpResponseRedirect,
    JsonResponse,
    HttpResponseForbidden,
    HttpResponseBadRequest,
    HttpResponse,
)
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.html import json_script
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _, gettext_lazy
from django.views.generic import DetailView, ListView, TemplateView
from django.template.loader import render_to_string
from reversion import revisions

from judge.forms import UserForm, ProfileForm, ProfileInfoForm
from judge.models import (
    Profile,
    Friend,
    ProfileInfo,
    BlogPost,
    Problem,
    Contest,
    ContestParticipation,
    Solution,
    BestSubmission,
    ProfileModerationCase,
    UsernameModerationCase,
)
from judge.models.contest import get_global_rating_range
from judge.models.submission import (
    get_user_submission_dates,
    get_user_min_submission_year,
)
from judge.performance_points import get_pp_breakdown
from judge.ratings import rating_class, rating_progress
from judge.tasks import import_users
from judge.tasks.profile_moderation import queue_profile_moderation_case
from judge.utils.hidden_results import (
    hidden_result_best_submission_problem_ids,
    mark_hidden_result_submissions,
)
from judge.utils.profile_ranks import better_rank_condition, build_profile_rank_map
from judge.utils.problems import contest_completed_ids, user_completed_ids
from judge.utils.unicode import utf8text
from judge.models.profile import get_rating_rank, get_points_rank, get_contribution_rank
from judge.utils.users import (
    get_awards,
    get_contest_ratings,
    get_user_rating_stats,
)
from judge.utils.views import (
    QueryStringSortMixin,
    TitleMixin,
    generic_message,
    DiggPaginatorMixin,
)
from judge.utils.infinite_paginator import InfinitePaginationMixin
from judge.utils.celery import redirect_to_task_status

from .contests import ContestRanking, LIVE_RANKING_ORDER, compute_ranks
from .select2 import UserSearchSelect2View

__all__ = [
    "UserPage",
    "UserAboutPage",
    "UserProblemsPage",
    "UserBookMarkPage",
    "users",
    "edit_profile",
]


class UserMixin(object):
    model = Profile
    slug_field = "user__username"
    slug_url_kwarg = "user"
    context_object_name = "user"

    def render_to_response(self, context, **response_kwargs):
        return super(UserMixin, self).render_to_response(context, **response_kwargs)


class UserPage(TitleMixin, UserMixin, DetailView):
    template_name = "user/user-base.html"

    def get_object(self, queryset=None):
        if self.kwargs.get(self.slug_url_kwarg, None) is None:
            return self.request.profile
        return super(UserPage, self).get_object(queryset)

    def dispatch(self, request, *args, **kwargs):
        if self.kwargs.get(self.slug_url_kwarg, None) is None:
            if not self.request.user.is_authenticated:
                return redirect_to_login(self.request.get_full_path())
        try:
            return super(UserPage, self).dispatch(request, *args, **kwargs)
        except Http404:
            return generic_message(
                request,
                _("No such user"),
                _('No user handle "%s".') % self.kwargs.get(self.slug_url_kwarg, None),
            )

    def get_title(self):
        return (
            _("My account")
            if self.request.profile == self.object
            else _("User %s") % self.object.get_public_username(self.request.user)
        )

    def get_content_title(self):
        username = self.object.get_public_username(self.request.user)
        css_class = self.object.css_class
        return mark_safe(f'<span class="{css_class}">{username}</span>')

    # TODO: the same code exists in problem.py, maybe move to problems.py?
    @cached_property
    def profile(self):
        if not self.request.user.is_authenticated:
            return None
        return self.request.profile

    @cached_property
    def in_contest(self):
        return False

    @cached_property
    def hidden_result_best_submission_problem_ids(self):
        if self.profile is None:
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

    def get_context_data(self, **kwargs):
        context = super(UserPage, self).get_context_data(**kwargs)
        is_staff_viewer = self.request.user.is_authenticated and (
            self.request.user.is_staff or self.request.user.is_superuser
        )
        hide_public_identity = self.object.should_hide_public_identity(
            self.request.user
        )
        context["hide_public_identity"] = hide_public_identity
        context["show_disabled_profile_only"] = self.object.is_disabled() and not (
            is_staff_viewer
        )

        context["followed"] = self.object.is_followed_by(self.request.profile)
        context["hide_solved"] = int(self.hide_solved)
        context["authored"] = self.object.authored_problems.filter(
            is_public=True, is_organization_private=False
        ).order_by("code")

        context["points_rank"] = get_points_rank(self.object)

        if self.object.rating:
            context["rating_rank"] = get_rating_rank(self.object)

        if self.object.contribution_points:
            context["contribution_rank"] = get_contribution_rank(self.object)

        user_rating_stats = get_user_rating_stats(self.object.id)
        if user_rating_stats["min_rating"] is not None:
            context.update(user_rating_stats)
        return context

    def get(self, request, *args, **kwargs):
        self.hide_solved = (
            request.GET.get("hide_solved") == "1"
            if "hide_solved" in request.GET
            else False
        )
        return super(UserPage, self).get(request, *args, **kwargs)


EPOCH = datetime(1970, 1, 1, tzinfo=datetime_timezone.utc)


class UserAboutPage(UserPage):
    template_name = "user/user-about.html"

    def get_recent_rated_contests(self, ratings, rating_data):
        recent = ratings[:5]
        contests = {
            contest.key: contest
            for contest in Contest.get_visible_contests(self.request.user).filter(
                key__in=[rating["contest_key"] for rating in recent]
            )
        }
        rows = (
            ContestParticipation.objects.filter(
                contest_id__in=[
                    contest.pk
                    for contest in contests.values()
                    if contest.show_scoreboard
                ],
                virtual=ContestParticipation.LIVE,
            )
            .order_by("contest_id", *LIVE_RANKING_ORDER)
            .values_list("contest_id", "user_id", "score", "cumtime", "tiebreaker")
            .iterator()
        )
        ranks = {
            contest_id: compute_ranks(
                (row[1:] for row in contest_rows), target_ids={self.object.pk}
            ).get(self.object.pk)
            for contest_id, contest_rows in groupby(rows, key=itemgetter(0))
        }
        entries = []
        for rating, entry in zip(recent, rating_data):
            contest = contests.get(rating["contest_key"])
            if contest is None:
                continue
            entries.append(
                dict(
                    entry,
                    contest_link=contest.get_absolute_url(),
                    ranking=ranks.get(contest.pk),
                    rank_link=reverse("contest_ranking", args=(contest.key,))
                    + "?"
                    + urlencode({"user": self.object.username, "virtual": "0"}),
                )
            )
        return entries

    def get_context_data(self, **kwargs):
        context = super(UserAboutPage, self).get_context_data(**kwargs)
        ratings = get_contest_ratings(self.object.id)

        if ratings:
            rating_data = [
                {
                    "label": rating["contest_name"],
                    "rating": rating["rating"],
                    "ranking": rating["rank"],
                    "link": reverse("contest_ranking", args=(rating["contest_key"],))
                    + "?user="
                    + self.object.username,
                    "timestamp": (rating["contest_end_time"] - EPOCH).total_seconds()
                    * 1000,
                    "date": date_format(
                        timezone.localtime(rating["contest_end_time"]),
                        _("M j, Y, G:i"),
                    ),
                    "class": rating_class(rating["rating"]),
                    "height": "%.3fem" % rating_progress(rating["rating"]),
                }
                for rating in ratings
            ]
            context["rating_data_script"] = json_script(
                rating_data, "rating-history-data"
            )
            if not (
                context["show_disabled_profile_only"] or context["hide_public_identity"]
            ):
                context["recent_rated_contests"] = self.get_recent_rated_contests(
                    ratings, rating_data
                )

        context["awards"] = get_awards(self.object)

        if ratings:
            # Use cached global rating range
            global_data = get_global_rating_range()
            min_ever, max_ever = global_data["rating__min"], global_data["rating__max"]
            min_user, max_user = context["min_rating"], context["max_rating"]
            delta = max_user - min_user
            ratio = (
                (max_ever - max_user) / (max_ever - min_ever)
                if max_ever != min_ever
                else 1.0
            )
            context["max_graph"] = max_user + ratio * delta
            context["min_graph"] = min_user + ratio * delta - delta

        # Use cached submission dates
        submission_dates = get_user_submission_dates(self.object.id)
        context["submission_data_script"] = json_script(
            submission_dates, "submission-activity-data"
        )

        # Use cached min submission year
        min_year = get_user_min_submission_year(self.object.id)
        context["submission_metadata_script"] = json_script(
            {
                "min_year": min_year,
            },
            "submission-metadata-data",
        )

        return context


class UserProblemsPage(UserPage):
    template_name = "user/user-problems.html"

    @cached_property
    def hidden_result_problem_codes(self):
        hidden_problem_ids = (
            self.hidden_result_best_submission_problem_ids
            if self.object == self.profile
            else hidden_result_best_submission_problem_ids(
                self.object, self.request.user
            )
        )
        return {
            problem.code
            for problem in Problem.get_cached_instances(*hidden_problem_ids)
        }

    def filter_hidden_result_breakdown(self, breakdown):
        if not self.hidden_result_problem_codes:
            return breakdown
        return [
            entry
            for entry in breakdown
            if entry.problem_code not in self.hidden_result_problem_codes
        ]

    def get_context_data(self, **kwargs):
        context = super(UserProblemsPage, self).get_context_data(**kwargs)

        # Get best submissions using the BestSubmission cache table
        best_subs = BestSubmission.objects.filter(
            user=self.object,
            points__gt=0,
            problem__is_public=True,
            problem__is_organization_private=False,
        ).select_related("problem", "submission")

        if self.hide_solved:
            completed_problems = self.get_completed_problems()
            best_subs = best_subs.exclude(problem__in=completed_problems)

        best_subs = list(best_subs)
        mark_hidden_result_submissions(
            [bs.submission for bs in best_subs if bs.submission], self.request.user
        )

        # Build a mapping of problem_id to best submission data
        problem_ids = []
        best_sub_map = {}
        for bs in best_subs:
            if bs.submission and getattr(bs.submission, "_is_result_hidden", False):
                continue
            problem_ids.append(bs.problem_id)
            best_sub_map[bs.problem_id] = {
                "points": bs.submission.points if bs.submission else bs.points,
                "total": bs.problem.points,
            }

        problems = Problem.get_cached_instances(*problem_ids)

        group_problems = defaultdict(list)
        group_points = defaultdict(float)

        for problem in problems:
            if problem.id not in best_sub_map:
                continue
            sub_data = best_sub_map[problem.id]
            group_name = problem.get_group_name()
            # Create a dict-like object that template can access
            problem_entry = {
                "code": problem.code,
                "name": problem.name,
                "points": sub_data["points"],
                "total": sub_data["total"],
            }
            group_problems[group_name].append(problem_entry)
            group_points[group_name] += sub_data["points"] or 0

        context["best_submissions"] = [
            {"name": name, "problems": problems, "points": group_points[name]}
            for name, problems in group_problems.items()
        ]
        breakdown, has_more = get_pp_breakdown(self.object, start=0, end=10)
        breakdown = self.filter_hidden_result_breakdown(breakdown)
        context["pp_breakdown"] = breakdown
        context["pp_has_more"] = has_more

        return context


class UserBookMarkPage(DiggPaginatorMixin, ListView, UserPage):
    template_name = "user/user-bookmarks.html"
    context_object_name = "bookmarks"
    paginate_by = 20
    bookmark_models = {
        "problems": Problem,
        "contests": Contest,
        "editorials": Solution,
        "posts": BlogPost,
    }

    @cached_property
    def current_tab(self):
        tab = self.request.GET.get("tab", "problems")
        return tab if tab in self.bookmark_models else "problems"

    @cached_property
    def saved_bookmarks(self):
        model = self.bookmark_models[self.current_tab]
        return self.request.profile.bookmarked_objects.filter(
            content_type=ContentType.objects.get_for_model(model)
        )

    def bookmark_page_url(self):
        return f"{reverse('user_bookmark')}?tab={self.current_tab}"

    def get(self, request, *args, **kwargs):
        try:
            self.page = int(request.GET.get("page", 1))
        except ValueError:
            return HttpResponseRedirect(self.bookmark_page_url())
        if self.page < 1:
            return HttpResponseRedirect(self.bookmark_page_url())
        self.user = self.object = self.get_object()
        return super(UserBookMarkPage, self).get(request, *args, **kwargs)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        try:
            object_id = int(request.POST.get("remove_object", ""))
        except ValueError:
            return HttpResponseBadRequest()
        bookmark = (
            self.saved_bookmarks.select_for_update().filter(object_id=object_id).first()
        )
        if bookmark:
            bookmark.remove_bookmark(request.profile)
        query = urlencode({"page": request.GET.get("page", "1")})
        return HttpResponseRedirect(f"{self.bookmark_page_url()}&{query}")

    def get_queryset(self):
        model = self.bookmark_models[self.current_tab]
        object_ids = self.saved_bookmarks.values_list("object_id", flat=True)
        queryset = model.objects.filter(id__in=object_ids).order_by("pk")
        if model is Solution:
            queryset = queryset.filter(problem__isnull=False).select_related("problem")

        # Build enough of the accessible list for pagination without loading all
        # bookmarked objects for an ordinary page request.
        user = self.request.user
        needed_count = self.page * self.paginate_by * 2
        batch_size = 100

        result = []
        for i in range(0, queryset.count(), batch_size):
            batch = queryset[i : i + batch_size]
            for obj in batch:
                if obj.is_accessible_by(user):
                    result.append(obj)
                if len(result) >= needed_count:
                    return result

        return result

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(queryset, page_size)
        page = paginator.get_page(self.page)
        return paginator, page, page.object_list, page.has_other_pages()

    def get_context_data(self, **kwargs):
        context = super(UserBookMarkPage, self).get_context_data(**kwargs)

        context["current_tab"] = self.current_tab
        context["user"] = self.user

        context["first_page_href"] = self.bookmark_page_url()
        context["page_prefix"] = f"{context['first_page_href']}&page="

        return context


class UserPerformancePointsAjax(UserProblemsPage):
    template_name = "user/pp-table-body.html"

    def get_context_data(self, **kwargs):
        context = dict(kwargs)
        try:
            start = int(self.request.GET.get("start", 0))
            end = int(self.request.GET.get("end", settings.DMOJ_PP_ENTRIES))
            if start < 0 or end < 0 or start > end:
                raise ValueError
        except ValueError:
            start, end = 0, 100
        breakdown, self.has_more = get_pp_breakdown(self.object, start=start, end=end)
        breakdown = self.filter_hidden_result_breakdown(breakdown)
        context["pp_breakdown"] = breakdown
        return context

    def get(self, request, *args, **kwargs):
        httpresp = super(UserPerformancePointsAjax, self).get(request, *args, **kwargs)
        httpresp.render()

        return JsonResponse(
            {
                "results": utf8text(httpresp.content),
                "has_more": self.has_more,
            }
        )


@login_required
def edit_profile(request):
    profile = request.profile
    profile_info, created = ProfileInfo.objects.get_or_create(profile=profile)
    old_about = profile.about or ""
    if request.method == "POST":
        form_user = UserForm(request.POST, instance=request.user)
        form = ProfileForm(
            request.POST, request.FILES, instance=profile, profile=request.profile
        )
        form_info = ProfileInfoForm(request.POST, instance=profile_info)
        if form_user.is_valid() and form.is_valid():
            new_about = form.cleaned_data.get("about") or ""
            about_changed = new_about != old_about
            with revisions.create_revision():
                form_user.save()
                form.save()
                form_info.save()
                revisions.set_user(request.user)
                revisions.set_comment(_("Updated on site"))
                if about_changed and new_about.strip():
                    moderation_case = ProfileModerationCase.objects.create(
                        user=request.user,
                        target=ProfileModerationCase.TARGET_ABOUT,
                        username=request.user.username,
                        value_snapshot=new_about,
                        source=ProfileModerationCase.SOURCE_PROFILE_EDIT,
                        decision=ProfileModerationCase.DECISION_PENDING,
                        category=ProfileModerationCase.CATEGORY_OTHER,
                        reason=_("Queued for AI profile self-description moderation."),
                    )
                    transaction.on_commit(
                        lambda: queue_profile_moderation_case(moderation_case.id)
                    )
            return HttpResponseRedirect(request.path)
    else:
        form_user = UserForm(instance=request.user)
        form = ProfileForm(instance=profile, profile=request.profile)
        form_info = ProfileInfoForm(instance=profile_info)

    tzmap = settings.TIMEZONE_MAP

    return render(
        request,
        "user/edit-profile.html",
        {
            "require_staff_2fa": settings.DMOJ_REQUIRE_STAFF_2FA,
            "form_user": form_user,
            "form": form,
            "form_info": form_info,
            "title": _("Edit profile"),
            "profile": profile,
            "TIMEZONE_MAP": tzmap or "http://momentjs.com/static/img/world.png",
            "TIMEZONE_BG": settings.TIMEZONE_BG if tzmap else "#4E7CAD",
        },
    )


def leaderboard_profiles(request):
    profiles = Profile.objects.filter(is_unlisted=False)
    if request.organization:
        profiles = profiles.filter(organizations=request.organization)
    if request.GET.get("friend") == "true":
        if not request.profile:
            return profiles.none()
        profiles = profiles.filter(id__in=request.profile.get_following_ids(True))
    return profiles


def visible_leaderboard_handles(queryset, viewer):
    if viewer.is_staff or viewer.is_superuser:
        return queryset
    hidden_identity = UsernameModerationCase.objects.filter(
        user_id=OuterRef("user_id"), public_identity_hidden=True
    )
    return queryset.filter(~Exists(hidden_identity))


class LeaderboardUserSearch(UserSearchSelect2View):
    def get_queryset(self):
        return visible_leaderboard_handles(
            leaderboard_profiles(self.request).filter(
                user__username__icontains=self.term.strip()
            ),
            self.request.user,
        ).order_by("pk")


class UserList(QueryStringSortMixin, InfinitePaginationMixin, TitleMixin, ListView):
    model = Profile
    title = gettext_lazy("Leaderboard")
    context_object_name = "users"
    template_name = "user/list.html"
    paginate_by = 20
    infinite_pagination_max_page = 10000
    all_sorts = frozenset(
        (
            "points",
            "problem_count",
            "rating",
            "performance_points",
            "contribution_points",
        )
    )
    default_desc = all_sorts
    default_sort = "-performance_points"
    find_user = False

    @cached_property
    def filter_friend(self):
        return self.request.GET.get("friend") == "true"

    def get(self, request, *args, **kwargs):
        if self.filter_friend and not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if self.find_user:
            self.order = self.get_sort_order(request)
            return self.jump_to_user()
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        return (
            leaderboard_profiles(self.request)
            .order_by(self.order, "id")
            .only(
                "id",
                # Ranks and displayed scores must use the same database values
                # as the ordering, even when a profile cache is stale.
                *self.all_sorts,
            )
        )

    def jump_to_user(self):
        username = self.request.GET.get("handle", "").strip()
        field = self.order.lstrip("-")
        profiles = leaderboard_profiles(self.request)
        target = get_object_or_404(
            visible_leaderboard_handles(profiles, self.request.user).values(
                "pk", field, "user__username"
            ),
            user__username=username,
        )
        better = better_rank_condition(field, target[field], self.order.startswith("-"))
        tie = Q(**{field: target[field], "pk__lt": target["pk"]})
        position = profiles.filter(better | tie).count()
        page = position // self.paginate_by + 1
        if page > self.get_infinite_pagination_max_page():
            raise Http404()
        query = {
            "order": self.order,
            "page": page,
            "user": target["user__username"],
        }
        if self.filter_friend:
            query["friend"] = "true"
        return HttpResponseRedirect(f"{reverse('user_list')}?{urlencode(query)}")

    def get_context_data(self, **kwargs):
        context = super(UserList, self).get_context_data(**kwargs)
        user_ids = [u.id for u in context["users"]]
        Profile.get_cached_instances(*user_ids)
        Profile.prefetch_cache_about(*user_ids)
        Profile.prefetch_cache_public_identity(*user_ids)
        if context["users"]:
            rank_map = build_profile_rank_map(
                self.object_list, context["users"], self.order, self.all_sorts
            )
            context["users"] = [(rank_map[u.id], u) for u in context["users"]]
        else:
            context["users"] = []
        context["page_type"] = "friends" if self.filter_friend else "list"
        context["leaderboard_order"] = self.order
        list_url = reverse("user_list")
        context["leaderboard_tab_url"] = (
            f"{list_url}?{urlencode({'order': self.order})}"
        )
        context["friends_tab_url"] = f"{context['leaderboard_tab_url']}&friend=true"
        context.update(self.get_sort_context(first_page_path=self.request.path))
        context.update(self.get_sort_paginate_context())
        return context


user_list_view = UserList.as_view()
user_ranking_redirect = UserList.as_view(find_user=True)


class FixedContestRanking(ContestRanking):
    contest = None

    def get_object(self, queryset=None):
        return self.contest


def users(request):
    return user_list_view(request)


class UserLogoutView(TitleMixin, TemplateView):
    template_name = "registration/logout.html"
    title = gettext_lazy("You have been successfully logged out.")

    def post(self, request, *args, **kwargs):
        auth_logout(request)
        return HttpResponseRedirect(request.get_full_path())


class ImportUsersView(TitleMixin, TemplateView):
    template_name = "user/import/index.html"
    title = _("Import Users")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_authenticated and self.request.user.is_superuser:
            cache_key = f"import_users_log_{self.request.profile.id}"
            context["import_log"] = cache.get(cache_key)
        return context

    def get(self, *args, **kwargs):
        if self.request.user.is_superuser:
            return super().get(self, *args, **kwargs)
        return HttpResponseForbidden()


def import_users_post_file(request):
    if not request.user.is_superuser or request.method != "POST":
        return HttpResponseForbidden()
    users = import_users.csv_to_dict(request.FILES["csv_file"])

    if not users:
        return JsonResponse(
            {
                "done": False,
                "msg": "No valid row found. Make sure row containing username.",
            }
        )

    table_html = render_to_string("user/import/table_csv.html", {"data": users})
    return JsonResponse({"done": True, "html": table_html, "data": users})


def import_users_submit(request):
    if not request.user.is_superuser or request.method != "POST":
        return HttpResponseForbidden()

    try:
        if "user_data" in request.POST:
            users_data = json.loads(request.POST["user_data"])
            users = users_data.get("users", [])
            muted = users_data.get("muted", True)
        else:
            body = json.loads(request.body)
            users = body["users"]
            muted = body.get("muted", True)

        status = import_users.import_users.delay(
            users, profile_id=request.profile.id, muted=muted
        )
        cache.delete(f"import_users_log_{request.profile.id}")

        return redirect_to_task_status(
            status,
            message=_("Importing users..."),
            redirect=reverse("import_users"),
        )
    except (KeyError, json.JSONDecodeError) as e:
        return HttpResponseBadRequest(f"Invalid request format: {e}")


def sample_import_users(request):
    if not request.user.is_superuser or request.method != "GET":
        return HttpResponseForbidden()
    filename = "import_sample.csv"
    content = ",".join(import_users.fields) + "\n" + ",".join(import_users.descriptions)
    response = HttpResponse(content, content_type="text/plain")
    response["Content-Disposition"] = "attachment; filename={0}".format(filename)
    return response


def toggle_darkmode(request):
    path = request.GET.get("next")
    if not path:
        return HttpResponseBadRequest()
    request.session["darkmode"] = not request.session.get("darkmode", False)
    return HttpResponseRedirect(path)


@login_required
def toggle_follow(request, user):
    if request.method != "POST":
        raise Http404()

    profile_to_follow = get_object_or_404(Profile, user__username=user)

    if request.profile.id == profile_to_follow.id:
        raise Http404()

    Friend.toggle_follow(request.profile, profile_to_follow)
    return HttpResponseRedirect(reverse("user_page", args=(user,)))
