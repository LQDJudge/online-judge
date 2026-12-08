import hmac
import secrets
import string
from collections import defaultdict

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils.text import slugify
from django.db.models import Count, Exists, Q, Subquery, OuterRef
from django.forms import BaseModelFormSet, Form, modelformset_factory
from django.http import (
    Http404,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape, format_html
from django.utils.http import urlencode
from django.utils.functional import cached_property
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _, gettext_lazy, ngettext
from django.views.generic import (
    DetailView,
    FormView,
    ListView,
    UpdateView,
    View,
    CreateView,
)
from django.views.generic.detail import (
    SingleObjectMixin,
    SingleObjectTemplateResponseMixin,
)
from django.contrib.sites.shortcuts import get_current_site
from reversion import revisions

from chat_box.models import Room, RoomBan, UserRoom
from judge.caching import cache_wrapper
from judge.forms import (
    EditOrganizationForm,
    AddOrganizationForm,
    AddOrganizationMemberForm,
    OrganizationBlogForm,
    OrganizationAdminBlogForm,
    AddOrganizationContestForm,
)
from judge.models import (
    BlogPost,
    Comment,
    CommentVote,
    Organization,
    OfficialSchool,
    OrganizationRequest,
    OrganizationModerationLog,
    Profile,
    UsernameModerationCase,
    Contest,
    OrganizationProfile,
    Block,
    Course,
    PageVote,
    PageVoteVoter,
)
from judge.models.notification import Notification, NotificationCategory
from judge.models.block import get_all_blocked_pairs
from judge.utils.diggpaginator import DiggPaginator
from judge.utils.views import (
    TitleMixin,
    generic_message,
    QueryStringSortMixin,
    DiggPaginatorMixin,
    paginate_query_context,
)
from judge.utils.formsets import validate_max_active_forms
from judge.utils.profile_ranks import build_profile_rank_map
from judge.views.problem import ProblemList, RandomProblem
from judge.views.contests import ContestList
from judge.views.course import CourseList
from judge.views.select2 import user_search_result
from judge.views.submission import SubmissionsListBase
from judge.utils.feed import build_home_feed
from judge.views.feed import FeedView
from judge.models.profile import (
    get_top_rating_profile,
    get_top_score_profile,
)
from judge.services.member_batches import organization_member_plan
from judge.services.official_school import (
    bulk_enroll_school,
    can_manage_school,
    enroll_school,
    remove_school_member,
    school_for_profile,
)

MAX_ORGANIZATION_REQUESTS = 100
ORGANIZATION_REQUEST_STATES = {
    "P": gettext_lazy("Pending"),
    "A": gettext_lazy("Approved"),
    "R": gettext_lazy("Rejected"),
}


def _pending_join_request_id(organization, profile):
    return (
        OrganizationRequest.objects.filter(
            organization=organization, user=profile, state="P"
        )
        .order_by("id")
        .values_list("id", flat=True)
        .first()
    )


@cache_wrapper(
    prefix="organization-contribution-scores",
    timeout=1800,
    expected_type=list,
    transaction_sensitive=True,
)
def _get_organization_contribution_scores(organization_id):
    """
    Calculate contribution scores for users in a community.
    All contributions are credited to authors (post authors get post votes, comment authors get comment votes).
    Score = (posts * 3) + (post_votes_received * 3) + (comments * 1) + (comment_votes_received * 1)
    """
    scores = defaultdict(
        lambda: {"posts": 0, "post_votes": 0, "comments": 0, "comment_votes": 0}
    )

    # Get blog posts in this organization with their authors
    blog_posts = BlogPost.objects.filter(
        organizations=organization_id, visible=True
    ).values("id", "authors")

    if not blog_posts:
        return []

    blog_post_ids = [p["id"] for p in blog_posts]
    # Map post_id -> author_id
    post_author_map = {p["id"]: p["authors"] for p in blog_posts if p["authors"]}

    blog_content_type = ContentType.objects.get_for_model(BlogPost)

    # Count blog posts per author (3 points each)
    for author_id in post_author_map.values():
        scores[author_id]["posts"] += 1

    # Count post votes and credit to POST AUTHORS (3 points each)
    pagevotes = PageVote.objects.filter(
        content_type=blog_content_type,
        object_id__in=blog_post_ids,
    ).values("id", "object_id")

    pagevote_to_post = {pv["id"]: pv["object_id"] for pv in pagevotes}
    if pagevote_to_post:
        vote_counts = (
            PageVoteVoter.objects.filter(pagevote_id__in=pagevote_to_post.keys())
            .values("pagevote_id")
            .annotate(count=Count("id"))
        )
        for item in vote_counts:
            post_id = pagevote_to_post[item["pagevote_id"]]
            author_id = post_author_map.get(post_id)
            if author_id:
                scores[author_id]["post_votes"] += item["count"]

    # Get all comments with authors (single query for both counting and vote mapping)
    comments = list(
        Comment.objects.filter(
            content_type=blog_content_type,
            object_id__in=blog_post_ids,
        ).values("id", "author", "hidden")
    )

    # Count comments per author (1 point each) - only visible comments
    for c in comments:
        if c["author"] and not c["hidden"]:
            scores[c["author"]]["comments"] += 1

    # Build comment_id -> author map for vote attribution
    comment_author_map = {c["id"]: c["author"] for c in comments if c["author"]}
    if comment_author_map:
        vote_counts = (
            CommentVote.objects.filter(comment_id__in=comment_author_map.keys())
            .values("comment_id")
            .annotate(count=Count("id"))
        )
        for item in vote_counts:
            author_id = comment_author_map.get(item["comment_id"])
            if author_id:
                scores[author_id]["comment_votes"] += item["count"]

    # Calculate total scores: posts*3 + post_votes*3 + comments*1 + comment_votes*1
    results = []
    for profile_id, data in scores.items():
        total = (
            data["posts"] * 3
            + data["post_votes"] * 3
            + data["comments"] * 1
            + data["comment_votes"] * 1
        )
        if total > 0:
            results.append(
                (
                    profile_id,
                    total,
                    data["posts"],
                    data["post_votes"],
                    data["comments"],
                    data["comment_votes"],
                )
            )

    # Sort by total score descending
    results.sort(key=lambda x: -x[1])
    return results


def get_top_contributors(organization_id):
    """Get top contributors for a community organization"""
    scores = _get_organization_contribution_scores(organization_id)
    eligible_ids = set(
        Profile.eligible_for_standings()
        .filter(pk__in=[row[0] for row in scores])
        .values_list("pk", flat=True)
    )
    results = [row for row in scores if row[0] in eligible_ids][:10]
    if not results:
        return []

    profile_ids = [r[0] for r in results]
    score_data = {
        r[0]: {
            "score": r[1],
            "posts": r[2],
            "post_votes": r[3],
            "comments": r[4],
            "comment_votes": r[5],
        }
        for r in results
    }

    profiles = Profile.get_cached_instances(*profile_ids)
    # Attach contribution data to each profile for template use
    for profile in profiles:
        data = score_data.get(profile.id, {})
        profile.contribution_score = data.get("score", 0)
        profile.post_count = data.get("posts", 0)
        profile.post_vote_count = data.get("post_votes", 0)
        profile.comment_count = data.get("comments", 0)
        profile.comment_vote_count = data.get("comment_votes", 0)
    return profiles


def _attach_rejection_info(blogs, organization, model_class):
    """
    Attach rejection info from moderation logs to a list of blog posts.
    Each blog will have a rejection_info attribute with moderator, reason, etc.
    """
    if not blogs:
        return

    content_type = ContentType.objects.get_for_model(model_class)
    blog_ids = [blog.id for blog in blogs]

    # Get the most recent reject_post action for each blog
    rejection_logs = (
        OrganizationModerationLog.objects.filter(
            organization=organization,
            content_type=content_type,
            object_id__in=blog_ids,
            action="reject_post",
        )
        .order_by("-created_at")
        .select_related("moderator")
    )

    # Build a map of blog_id -> rejection info (most recent only)
    rejection_info = {}
    for log in rejection_logs:
        if log.object_id not in rejection_info:
            rejection_info[log.object_id] = {
                "moderator": log.moderator,
                "reason": log.reason,
                "created_at": log.created_at,
                "is_automated": log.is_automated,
            }

    # Attach to each blog
    for blog in blogs:
        blog.rejection_info = rejection_info.get(blog.id)


__all__ = [
    "OrganizationList",
    "OrganizationHome",
    "OrganizationUsers",
    "OrganizationProblems",
    "OrganizationContests",
    "OrganizationMembershipChange",
    "JoinOrganization",
    "LeaveOrganization",
    "EditOrganization",
    "RequestJoinOrganization",
    "OrganizationRequestDetail",
    "OrganizationRequestView",
    "OrganizationRequestLog",
    "KickUserWidgetView",
    "OrganizationCourses",
]


class OrganizationBase(object):
    def can_edit_organization(self, org=None):
        if org is None:
            org = self.object
        if org.has_school():
            return can_manage_school(self.request.user, org.pk)
        if self.request.profile:
            return self.request.profile.can_edit_organization(org)
        return False

    def is_member(self, org=None):
        if org is None:
            org = self.object
        if self.request.profile:
            return org.is_member(self.request.profile)
        return False

    def is_admin(self, org=None):
        if org is None:
            org = self.object
        if self.request.profile:
            return org.is_admin(self.request.profile)
        return False

    def is_blocked(self, org=None):
        if org is None:
            org = self.object
        if self.request.profile:
            block = Block()
            return block.is_blocked(self.request.profile, org)
        return False

    def can_access(self, org):
        if self.request.user.is_superuser:
            return True
        if org is None:
            org = self.object
        return self.is_member(org) or self.can_edit_organization(org)


def school_notice(request, title, message, status=404):
    # No school object is passed: invalid links and access failures must not
    # disclose names, descriptions, teachers, or rosters.
    return render(
        request,
        "organization/school-notice.html",
        {"title": title, "message": message},
        status=status,
    )


def unavailable_school_invitation(request):
    return school_notice(
        request,
        _("Invitation unavailable"),
        _(
            "This invitation is invalid or has been revoked. Ask a school administrator for a new link."
        ),
    )


class OrganizationMixin(OrganizationBase):
    organization_access = None
    school_invitation = False
    school_unblock = False
    is_school = False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_member"] = self.is_member(self.organization)
        context["is_admin"] = self.is_admin(self.organization)
        context["is_moderator"] = (
            self.request.profile
            and self.organization.can_moderate(self.request.profile)
        )
        context["is_blocked"] = self.is_blocked(self.organization)
        context["can_edit"] = self.can_edit_organization(self.organization)
        context["organization"] = self.organization
        context["is_school"] = self.is_school
        context["organization_image"] = self.organization.organization_image
        context["cover_image"] = self.organization.cover_image
        context["organization_subdomain"] = (
            ("http" if settings.DMOJ_SSL == 0 else "https")
            + "://"
            + self.organization.slug
            + "."
            + get_current_site(self.request).domain
        )
        if "organizations" in context:
            context.pop("organizations")
        return context

    def dispatch(self, request, *args, **kwargs):
        try:
            self.organization_id = int(kwargs["pk"])
            self.organization = get_object_or_404(Organization, id=self.organization_id)
        except Http404:
            if self.school_invitation:
                return unavailable_school_invitation(request)
            key = None
            if hasattr(self, "slug_url_kwarg"):
                key = kwargs.get(self.slug_url_kwarg, None)
            if key:
                return generic_message(
                    request,
                    _("No such organization"),
                    _("Could not find an organization with the key %s.") % key,
                    status=403,
                )
            else:
                return generic_message(
                    request,
                    _("No such organization"),
                    _("Could not find such organization."),
                    status=403,
                )
        is_school = self.organization.has_school()
        self.is_school = is_school
        if is_school and not self.school_invitation:
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            unblocking_own_school = self.school_unblock and Block.is_blocked(
                request.profile, self.organization
            )
            if not (
                unblocking_own_school
                or self.organization.school_accessible_by(request.user)
            ):
                return school_notice(
                    request,
                    _("School unavailable"),
                    _(
                        "You do not have access to this school. If you changed schools, your previous school's private pages are no longer available. You can find your current school in My groups."
                    ),
                )
        if self.organization_access:
            allowed = self.can_edit_organization(self.organization)
            if self.organization_access in ("member", "community", "roster"):
                allowed = allowed or self.is_member(self.organization)
            if self.organization_access == "community":
                allowed = allowed or self.organization.is_community
            if self.organization_access == "roster":
                allowed = allowed or self.organization.is_open
            if self.organization_access == "moderator":
                allowed = allowed or self.organization.can_moderate(request.profile)
            if not allowed:
                if not request.user.is_authenticated:
                    return redirect_to_login(request.get_full_path())
                raise PermissionDenied
        if self.organization.slug != kwargs["slug"] and not (
            is_school and self.school_invitation
        ):
            return HttpResponsePermanentRedirect(
                request.get_full_path().replace(kwargs["slug"], self.organization.slug)
            )
        if self.request.user.is_authenticated and not (
            is_school and (self.school_invitation or self.school_unblock)
        ):
            OrganizationProfile.add_organization(
                self.request.profile, self.organization
            )

        return super(OrganizationMixin, self).dispatch(request, *args, **kwargs)


class AdminOrganizationMixin(OrganizationMixin):
    organization_access = "admin"


class MemberOrganizationMixin(OrganizationMixin):
    organization_access = "member"


class CommunityOrMemberMixin(OrganizationMixin):
    """
    Mixin that allows access if:
    - The organization is a community (anyone can access), OR
    - The user is a member/admin of the organization
    """

    organization_access = "community"


class OrganizationHomeView(OrganizationMixin):
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if not hasattr(self, "organization"):
            self.organization = self.object
        if context["can_edit"]:
            context["pending_count"] = OrganizationRequest.objects.filter(
                state="P", organization=self.organization
            ).count()
        pending_blogs = BlogPost.objects.filter(
            visible=False, organizations=self.organization, is_rejected=False
        )
        if not (context["can_edit"] or context["is_moderator"]):
            pending_blogs = pending_blogs.filter(authors=self.request.profile)
        context["pending_blog_count"] = pending_blogs.count()
        context["top_contributors"] = get_top_contributors(self.organization.id)
        context["top_rated"] = get_top_rating_profile(self.organization.id)
        context["top_scorer"] = get_top_score_profile(self.organization.id)

        return context


class OrganizationList(
    QueryStringSortMixin, DiggPaginatorMixin, TitleMixin, ListView, OrganizationBase
):
    model = Organization
    context_object_name = "organizations"
    template_name = "organization/list.html"
    title = gettext_lazy("Groups")
    paginate_by = 12
    all_sorts = frozenset(("name", "member_count", "last_visit"))
    default_desc = frozenset(("name", "member_count", "last_visit"))

    def get_default_sort_order(self, request):
        # Default to last visit time for "mine" and "public", member count for "private"
        if self.current_tab in ("public", "mine") and self.request.profile:
            return "-last_visit"
        return "-member_count"

    def get(self, request, *args, **kwargs):
        default_tab = "mine" if self.request.user.is_authenticated else "community"
        allowed_tabs = {"community", "public", "private"}
        if self.request.user.is_authenticated:
            allowed_tabs.update(("mine", "blocked"))
        requested_tab = self.request.GET.get("tab", default_tab)
        self.current_tab = (
            requested_tab if requested_tab in allowed_tabs else default_tab
        )
        self.organization_query = request.GET.get("organization", "").strip()

        # Handle order parameter validation
        order = request.GET.get("order", "")

        # If user is not authenticated and tries to use last_visit ordering,
        # fallback to default ordering
        if not self.request.user.is_authenticated and order.lstrip("-") == "last_visit":
            order = self.get_default_sort_order(request)

        # Validate order parameter against available sorts
        if not (
            (not order.startswith("-") or order.count("-") == 1)
            and (order.lstrip("-") in self.all_sorts)
        ):
            order = self.get_default_sort_order(request)

        self.order = order

        # Call ListView.get() directly to skip QueryStringSortMixin.get()
        # since we've already handled the order validation above
        return super(QueryStringSortMixin, self).get(request, *args, **kwargs)

    def _get_queryset(self):
        profile = self.request.profile

        # Join with OrganizationProfile to get the last visit time
        if profile:
            queryset = (
                super(OrganizationList, self)
                .get_queryset()
                .annotate(member_count=Count("member"))
                .annotate(
                    last_visit=Subquery(
                        OrganizationProfile.objects.filter(
                            profile=profile, organization_id=OuterRef("id")
                        ).values("last_visit_time")[:1]
                    )
                )
                .defer("about")
            )
        else:
            queryset = (
                super(OrganizationList, self)
                .get_queryset()
                .annotate(member_count=Count("member"))
                .defer("about")
            )

        if self.organization_query:
            queryset = queryset.filter(
                Q(slug__icontains=self.organization_query)
                | Q(name__icontains=self.organization_query)
                | Q(short_name__icontains=self.organization_query)
            )
        return queryset

    def get_queryset(self):
        organization_list = self._get_queryset()

        profile = self.request.profile
        organization_type = ContentType.objects.get_for_model(Organization)

        blocked_organization_ids = set()
        if profile:
            blocked_pairs = get_all_blocked_pairs(profile)
            blocked_organization_ids = {
                blocked_id
                for blocked_type, blocked_id in blocked_pairs
                if blocked_type == organization_type.id
            }

        my_organizations = organization_list.none()
        if profile:
            my_organizations = organization_list.filter(
                id__in=profile.get_content_organizations().values("id")
            ).exclude(id__in=blocked_organization_ids)

        if self.current_tab == "community":
            queryset = organization_list.filter(is_community=True).exclude(
                id__in=blocked_organization_ids
            )
        elif self.current_tab == "public":
            queryset = organization_list.exclude(
                Q(id__in=my_organizations) | Q(id__in=blocked_organization_ids)
            ).filter(is_open=True)
        elif self.current_tab == "private":
            queryset = organization_list.exclude(
                Q(id__in=my_organizations) | Q(id__in=blocked_organization_ids)
            ).filter(is_open=False, official_school__isnull=True)
        elif self.current_tab == "blocked":
            queryset = organization_list.filter(id__in=blocked_organization_ids)
        else:
            # "mine" tab - all joined groups including communities
            queryset = my_organizations

        queryset = queryset.annotate(
            is_official_school=Exists(OfficialSchool.objects.filter(pk=OuterRef("pk")))
        )
        # Keep ties stable across pages.
        if self.current_tab == "mine":
            return queryset.order_by(self.order, "pk")
        return queryset.order_by("-is_community", self.order, "pk")

    def get_context_data(self, **kwargs):
        context = super(OrganizationList, self).get_context_data(**kwargs)

        context["current_tab"] = self.current_tab
        context["page_type"] = self.current_tab
        context["organization_query"] = self.organization_query
        context["selected_order"] = self.order
        tab_query = self.request.GET.copy()
        tab_query.pop("page", None)
        tab_query.pop("ajax", None)
        tab_links = {}
        for tab in ("mine", "community", "public", "private", "blocked"):
            tab_query["tab"] = tab
            tab_links[tab] = f"{self.request.path}?{tab_query.urlencode()}"
        context["tab_links"] = tab_links
        profile = self.request.profile
        context["admin_organization_ids"] = (
            set(profile.get_admin_organization_ids()) if profile else set()
        )
        context["all_sort_options"] = [
            ("name", _("Name (asc.)")),
            ("-name", _("Name (desc.)")),
            ("member_count", _("Member count (asc.)")),
            ("-member_count", _("Member count (desc.)")),
        ]

        # Only add last visit options if user is authenticated
        if self.request.user.is_authenticated:
            context["all_sort_options"].extend(
                [
                    ("-last_visit", _("Last visit")),
                ]
            )

        context.update(self.get_sort_context())
        context.update(self.get_sort_paginate_context())

        return context


class OrganizationHome(OrganizationHomeView, FeedView):
    template_name = "organization/home.html"
    paginate_by = 4
    context_object_name = "posts"
    feed_content_template_name = "home/feed-content.html"

    def get(self, request, *args, **kwargs):
        if not hasattr(self, "organization"):
            self.object = self.get_object()
            self.organization = self.object

        if request.user.is_authenticated:
            only_content = request.GET.get("only_content")
            cursor_str = request.GET.get("cursor")

            self.ensure_feed_token(request)
            feed_result = build_home_feed(
                request, cursor_str=cursor_str, organization=self.organization
            )

            if only_content and self.feed_content_template_name:
                context = {
                    "feed_items": feed_result["items"],
                    "has_next_page": feed_result["has_next_page"],
                    "next_cursor": feed_result["next_cursor"],
                }
                return render(request, self.feed_content_template_name, context)

            self.feed_result = feed_result
        else:
            self.feed_result = None

        return super(FeedView, self).get(request, *args, **kwargs)

    def get_queryset(self):
        """Fallback queryset for logged-out users."""
        return BlogPost.objects.filter(
            visible=True,
            publish_on__lte=timezone.now(),
            is_organization_private=True,
            organizations=self.organization,
        ).order_by("-sticky", "-publish_on")

    def get_context_data(self, **kwargs):
        context = super(OrganizationHome, self).get_context_data(**kwargs)
        context["title"] = self.organization.name

        now = timezone.now()
        visible_contests = (
            Contest.get_visible_contests(self.request.user, show_own_contests_only=True)
            .filter(
                is_visible=True,
                is_organization_private=True,
                organizations=self.organization,
            )
            .order_by("start_time")
        )
        context["current_contests"] = visible_contests.filter(
            start_time__lte=now, end_time__gt=now
        )[:5]
        context["future_contests"] = visible_contests.filter(start_time__gt=now)[:5]
        context["page_type"] = "home"

        if (
            self.request.user.is_authenticated
            and not self.is_school
            and not self.organization.is_open
            and not (
                context["is_member"] or context["can_edit"] or context["is_blocked"]
            )
        ):
            context["pending_join_request_id"] = _pending_join_request_id(
                self.organization, self.request.profile
            )

        # Stats for header (using cached member IDs)
        member_ids = self.organization.get_member_ids()
        context["member_count"] = len(member_ids)

        # Member avatars for preview (up to 5, using cached instances)
        preview_ids = member_ids[:5]
        context["member_preview"] = Profile.get_cached_instances(*preview_ids)

        if self.request.user.is_authenticated:
            chat_room = (
                Room.objects.filter(
                    organization=self.organization,
                    room_type=Room.Type.CHANNEL,
                    channel_kind=Room.ChannelKind.ORGANIZATION,
                )
                .only("id")
                .first()
            )
            if chat_room is not None:
                chat_membership = UserRoom.objects.filter(
                    room=chat_room,
                    user=self.request.profile,
                ).first()
                context["organization_chat_room_id"] = chat_room.id
                context["organization_chat_membership_active"] = bool(
                    chat_membership and chat_membership.state == UserRoom.State.ACTIVE
                )
                organization_chat_eligible = False
                if not context["organization_chat_membership_active"]:
                    organization_chat_eligible = Organization.objects.filter(
                        Q(id=self.organization.id),
                        Q(member=self.request.profile)
                        | Q(
                            moderators=self.request.profile,
                            official_school__isnull=True,
                        )
                        | Q(admins=self.request.profile),
                    ).exists()
                context["can_join_organization_chat"] = bool(
                    organization_chat_eligible
                    and not context["organization_chat_membership_active"]
                    and not RoomBan.objects.filter(
                        room=chat_room,
                        target=self.request.profile,
                        revoked_at__isnull=True,
                    ).exists()
                )

        # Mixed feed
        if hasattr(self, "feed_result") and self.feed_result:
            context["feed_items"] = self.feed_result["items"]
            context["has_next_page"] = self.feed_result["has_next_page"]
            context["next_cursor"] = self.feed_result["next_cursor"]
        else:
            BlogPost.prefetch_organization_ids(
                *[post.id for post in context.get("posts", [])]
            )

        return context


class OrganizationUsers(
    DiggPaginatorMixin, QueryStringSortMixin, OrganizationMixin, ListView
):
    template_name = "organization/users.html"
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
    paginate_by = 100
    context_object_name = "users"
    organization_access = "roster"

    @cached_property
    def roster_queryset(self):
        return self.organization.members.filter(is_unlisted=False)

    @cached_property
    def search(self):
        return self.request.GET.get("search", "").strip()

    def get_queryset(self):
        queryset = self.roster_queryset
        if self.search:
            queryset = queryset.filter(user__username__icontains=self.search)
            if not (self.request.user.is_staff or self.request.user.is_superuser):
                hidden_identity = UsernameModerationCase.objects.filter(
                    user_id=OuterRef("user_id"), public_identity_hidden=True
                )
                queryset = queryset.filter(~Exists(hidden_identity))
        return (
            queryset.order_by(self.order, "id")
            .select_related("user")
            .only(
                "display_rank",
                "user__username",
                "points",
                "rating",
                "performance_points",
                "problem_count",
                "contribution_points",
                "about",
            )
        )

    def get_context_data(self, **kwargs):
        context = super(OrganizationUsers, self).get_context_data(**kwargs)
        context["title"] = _("%s Members") % self.organization.name
        context["partial"] = True
        context["search"] = self.search
        context["selected_order"] = self.order
        context["roster_url"] = self.organization.get_users_url()
        if self.request.user.is_superuser or (self.is_school and context["can_edit"]):
            context["add_members_url"] = reverse(
                "add_organization_member",
                args=[self.organization.id, self.organization.slug],
            )
        context["kick_url"] = reverse(
            "organization_user_kick",
            args=[self.organization.id, self.organization.slug],
        )
        if context["users"]:
            page_ids = [user.pk for user in context["users"]]
            Profile.prefetch_cache_public_identity(*page_ids)
            standings = Profile.eligible_for_standings().filter(
                organizations=self.organization
            )
            eligible_ids = set(
                standings.filter(pk__in=page_ids).values_list("pk", flat=True)
            )
            rank_map = build_profile_rank_map(
                standings,
                [user for user in context["users"] if user.pk in eligible_ids],
                self.order,
                self.all_sorts,
                combine_counts=True,
            )
            context["users"] = [(rank_map.get(u.id), u) for u in context["users"]]
        else:
            context["users"] = []

        context["page_type"] = "users"
        context.update(self.get_sort_context(first_page_path=context["roster_url"]))
        context.update(paginate_query_context(self.request, path=context["roster_url"]))
        return context


class OrganizationProblems(LoginRequiredMixin, MemberOrganizationMixin, ProblemList):
    template_name = "organization/problems.html"

    @cached_property
    def problem_list_path(self):
        return self.organization.get_problems_url()

    def get_organization_scope(self):
        # OrganizationMixin already authorizes access to this group.
        self.org_query = []
        return (self.organization_id,)

    def get_context_data(self, **kwargs):
        context = super(OrganizationProblems, self).get_context_data(**kwargs)
        context["page_type"] = "problems"
        context["show_contest_mode"] = False
        context["problem_random_url"] = reverse(
            "organization_problem_random",
            args=[self.organization.pk, self.organization.slug],
        )
        return context


class OrganizationRandomProblem(OrganizationProblems, RandomProblem):
    pass


class OrganizationContestMixin(
    LoginRequiredMixin,
    TitleMixin,
    OrganizationHomeView,
):
    model = Contest


class OrganizationCourseMixin(
    LoginRequiredMixin,
    TitleMixin,
    OrganizationHomeView,
):
    model = Course

    def is_course_editable(self, request, course):
        """Check if course is editable by current user or organization admin"""
        if self.is_school:
            return Course.is_editable_by(course, request.profile)
        return Course.is_editable_by(
            course, request.profile
        ) or self.can_edit_organization(self.organization)


class OrganizationContests(
    OrganizationContestMixin, MemberOrganizationMixin, ContestList
):
    template_name = "organization/contests.html"
    prefetch_organization_metadata = False

    @cached_property
    def contest_list_path(self):
        return self.organization.get_contests_url()

    def setup_contest_list(self, request):
        self.contest_query = request.GET.get("contest", "").strip()
        self.show_only_rated_contests = (
            request.GET.get("show_only_rated_contests") == "1"
        )
        self.org_query = [self.organization_id]
        self.hide_organization_contests = False

    def post(self, request, *args, **kwargs):
        return HttpResponseRedirect(request.get_full_path())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "contests"
        can_edit_group = context["can_edit"]
        if can_edit_group:
            context["create_url"] = reverse(
                "organization_contest_add",
                args=[self.organization.id, self.organization.slug],
            )

        user = self.request.user
        for item in context["contests"]:
            contest = item.contest if self.current_tab == "active" else item
            can_edit_here = can_edit_group and (
                not self.is_school or not contest.is_locked
            )
            contest.is_editable = can_edit_here or contest.is_editable_by(user)
        return context


class OrganizationSubmissions(
    LoginRequiredMixin, MemberOrganizationMixin, SubmissionsListBase
):
    template_name = "organization/submissions.html"

    @cached_property
    def in_contest(self):
        return False

    @cached_property
    def contest(self):
        return None

    @cached_property
    def submission_user_query(self):
        return self.request.GET.get("user", "").strip()[:150]

    @cached_property
    def submitted_by(self):
        scope = self.request.GET.get("submitted_by")
        return scope if scope in ("me", "friends") else None

    def get_visible_queryset(self):
        visible_contests = Contest.get_visible_contests(self.request.user)
        return (
            super()
            .get_queryset()
            .filter(contest_object_id__in=visible_contests.values("pk"))
        )

    def filter_public_submitters(self, queryset):
        user = self.request.user
        if not (user.is_staff or user.is_superuser):
            hidden_identity = UsernameModerationCase.objects.filter(
                user_id=OuterRef("user__user_id"), public_identity_hidden=True
            )
            queryset = queryset.filter(~Exists(hidden_identity))
        return queryset

    def get_queryset(self):
        queryset = self.get_visible_queryset()
        if self.submitted_by == "me":
            return queryset.filter(user_id=self.request.profile.id)
        if self.submitted_by == "friends":
            return queryset.filter(
                user_id__in=self.request.profile.get_following_ids(True)
            )
        if self.submission_user_query:
            return self.filter_public_submitters(queryset).filter(
                user__user__username__iexact=self.submission_user_query
            )
        return queryset

    def get(self, request, *args, **kwargs):
        if "submitter_search" not in request.GET:
            return super().get(request, *args, **kwargs)

        term = request.GET.get("term", "").strip()[:150]
        if not term:
            return JsonResponse({"results": []})

        self.selected_statuses = []
        self.selected_languages = []
        queryset = self.filter_public_submitters(self.get_visible_queryset())
        ids = list(
            queryset.filter(user__user__username__icontains=term)
            .order_by("user__user__username", "user_id")
            .values_list("user_id", flat=True)
            .distinct()[:20]
        )
        profiles = Profile.get_cached_instances(*ids)
        return JsonResponse(
            {"results": [user_search_result(profile) for profile in profiles]}
        )

    def get_all_submissions_page(self):
        return reverse(
            "organization_submissions",
            args=[self.organization.id, self.organization.slug],
        )

    def get_my_submissions_page(self):
        return self.get_all_submissions_page() + "?submitted_by=me"

    def get_friend_submissions_page(self):
        return self.get_all_submissions_page() + "?submitted_by=friends"

    def get_user_submissions_url_template(self):
        return self.get_all_submissions_page() + "?user=__username__"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["sidebar_page_type"] = "submissions"
        path = context["all_submissions_link"]
        params = {}
        if self.submitted_by:
            context["page_type"] = (
                "my_submissions_tab" if self.submitted_by == "me" else "friend_tab"
            )
            params["submitted_by"] = self.submitted_by
        elif self.submission_user_query:
            context["page_type"] = "user_submissions_tab"
            context["tab_username"] = self.submission_user_query
            context["selected_user_submissions_link"] = (
                path + "?" + urlencode({"user": self.submission_user_query})
            )
            params["user"] = self.submission_user_query
        context["submission_filter_path"] = path
        context["submission_filter_params"] = params
        context["submission_user_search_url"] = path + "?submitter_search=1"
        context.update(
            paginate_query_context(self.request, preserve_user=True, path=path)
        )
        context["submission_stats_path"] = context["first_page_href"]
        return context

    def get_content_title(self):
        link = format_html(
            '<a href="{}">{}</a>',
            self.organization.get_absolute_url(),
            self.organization.name,
        )
        return mark_safe(
            escape(_("Contest submissions in %(group)s")) % {"group": link}
        )

    def get_title(self):
        return _("Contest submissions in %(group)s") % {"group": self.organization.name}


class OrganizationMembershipChange(
    LoginRequiredMixin, OrganizationMixin, SingleObjectMixin, View
):
    model = Organization
    context_object_name = "organization"

    def post(self, request, *args, **kwargs):
        org = self.get_object()
        response = self.handle(request, org, request.profile)
        if response is not None:
            return response
        return HttpResponseRedirect(org.get_absolute_url())

    def handle(self, request, org, profile):
        raise NotImplementedError()


class JoinOrganization(LoginRequiredMixin, OrganizationMixin, SingleObjectMixin, View):
    school_invitation = True
    model = Organization
    context_object_name = "organization"

    def _validate_join(self, request, org, profile, code=None):
        """Common validation for joining. Returns error response or None if OK."""
        if profile.organizations.filter(id=org.id).exists():
            return generic_message(
                request,
                _("Joining group"),
                _("You are already in the group."),
            )

        if Block.is_blocked(blocker=profile, blocked=org):
            return generic_message(
                request,
                _("Joining group"),
                _("You cannot join since you have already blocked %s.")
                % org.short_name,
            )

        has_valid_code = (
            code
            and org.access_code
            and hmac.compare_digest(
                code.encode("utf-8"), org.access_code.encode("utf-8")
            )
        )

        if not org.is_open and not has_valid_code:
            return generic_message(
                request, _("Joining group"), _("This group is not open.")
            )

        # Communities don't count towards the join limit
        if not org.is_community:
            max_orgs = settings.DMOJ_USER_MAX_ORGANIZATION_COUNT
            current_count = profile.organizations.filter(
                is_open=True, is_community=False
            ).count()
            if current_count >= max_orgs:
                return generic_message(
                    request,
                    _("Joining group"),
                    _("You may not be part of more than {count} public groups.").format(
                        count=max_orgs
                    ),
                )

        return None

    def get(self, request, *args, **kwargs):
        org = self.get_object()
        code = request.GET.get("code")
        if org.has_school():
            if (
                not code
                or not org.access_code
                or not hmac.compare_digest(
                    code.encode("utf-8"), org.access_code.encode("utf-8")
                )
            ):
                return unavailable_school_invitation(request)
            if not OfficialSchool.objects.filter(pk=org.pk, is_active=True).exists():
                return school_notice(
                    request,
                    _("Official school"),
                    _("This school's enrollment is disabled."),
                    status=400,
                )
            current = school_for_profile(request.profile.pk)
            return render(
                request,
                "organization/school-confirm.html",
                {
                    "title": _("Confirm school membership"),
                    "school": org,
                    "already_member": bool(current and current.pk == org.pk),
                    "old_school": current.organization if current else None,
                    "transfer_message": (
                        _("You will leave %(old)s and join %(new)s.")
                        % {"old": current.organization.name, "new": org.name}
                        if current and current.pk != org.pk
                        else ""
                    ),
                    "code": code,
                    "expected_school": current.pk if current else "",
                    "leaving": False,
                },
            )
        if not code:
            return HttpResponseRedirect(org.get_absolute_url())

        if not org.access_code or not hmac.compare_digest(
            code.encode("utf-8"), org.access_code.encode("utf-8")
        ):
            return generic_message(
                request,
                _("Joining group"),
                _("This invite link is invalid or has been revoked."),
            )

        error = self._validate_join(request, org, request.profile, code)
        if error is not None:
            return error

        return render(
            request,
            "organization/invite_join.html",
            {
                "organization": org,
                "code": code,
                "title": _("Join %s") % org.name,
            },
        )

    def post(self, request, *args, **kwargs):
        org = self.get_object()
        profile = request.profile
        code = request.POST.get("code")

        if org.has_school():
            if "expected_school" not in request.POST or not code:
                return school_notice(
                    request,
                    _("Confirmation required"),
                    _(
                        "Please open the invitation again to confirm your school membership."
                    ),
                    status=400,
                )
            try:
                expected = (
                    int(request.POST["expected_school"])
                    if request.POST["expected_school"]
                    else None
                )
                enroll_school(
                    request.user,
                    org.pk,
                    profile.pk,
                    code=code,
                    expected_school=expected,
                )
            except PermissionDenied:
                return unavailable_school_invitation(request)
            except (ValueError, ValidationError) as error:
                return school_notice(
                    request,
                    _("Unable to join school"),
                    (
                        "; ".join(error.messages)
                        if isinstance(error, ValidationError)
                        else _(
                            "Please open the invitation again to confirm your school membership."
                        )
                    ),
                    status=400,
                )
            return HttpResponseRedirect(org.get_absolute_url())

        error = self._validate_join(request, org, profile, code)
        if error is not None:
            return error

        profile.organizations.add(org)
        profile.save()
        return HttpResponseRedirect(org.get_absolute_url())


class LeaveOrganization(OrganizationMembershipChange):
    def get(self, request, *args, **kwargs):
        org = self.get_object()
        return HttpResponseRedirect(org.get_absolute_url())

    def handle(self, request, org, profile):
        if org.has_school():
            if request.POST.get("confirm") != "yes":
                return school_notice(
                    request,
                    _("Confirmation required"),
                    _("Please confirm this action from the school page."),
                    status=400,
                )
            remove_school_member(request.user, org.pk, profile.pk)
            return HttpResponseRedirect(reverse("organization_list"))
        if not profile.organizations.filter(id=org.id).exists():
            return generic_message(
                request,
                _("Leaving group"),
                _("You are not in %s.") % org.short_name,
            )
        profile.organizations.remove(org)


class BlockOrganization(OrganizationMembershipChange):
    @transaction.atomic
    def handle(self, request, org, profile):
        if (
            org.has_school()
            and org.members.filter(pk=profile.pk).exists()
            and request.POST.get("confirm") != "yes"
        ):
            return school_notice(
                request,
                _("Confirmation required"),
                _("Please confirm this action from the school page."),
                status=400,
            )
        if Block.is_blocked(blocker=profile, blocked=org):
            return generic_message(
                request,
                _("Blocking group"),
                _("You have already blocked %s.") % org.short_name,
            )

        try:
            Block.add_block(blocker=profile, blocked=org)
        except Exception as e:
            return generic_message(
                request,
                _("Blocking group"),
                _("An error occurred while blocking %(org)s. Reason: %(reason)s")
                % {"org": org.short_name, "reason": str(e)},
            )

        if profile.organizations.filter(id=org.id).exists():
            if org.has_school():
                remove_school_member(request.user, org.pk, profile.pk)
            else:
                profile.organizations.remove(org)

        return HttpResponseRedirect(reverse("organization_list") + "?tab=blocked")


class UnblockOrganization(OrganizationMembershipChange):
    school_unblock = True

    def handle(self, request, org, profile):
        if not Block.is_blocked(blocker=profile, blocked=org):
            return generic_message(
                request,
                _("Blocking group"),
                _("You have not blocked %s.") % org.short_name,
            )

        try:
            Block.remove_block(blocker=profile, blocked=org)
        except Exception as e:
            return generic_message(
                request,
                _("Blocking group"),
                _("An error occurred while unblocking %(org)s. Reason: %(reason)s")
                % {"org": org.short_name, "reason": str(e)},
            )

        return HttpResponseRedirect(reverse("organization_list") + "?tab=blocked")


class GenerateInviteLink(
    LoginRequiredMixin, AdminOrganizationMixin, SingleObjectMixin, View
):
    model = Organization

    def post(self, request, *args, **kwargs):
        org = self.get_object()
        if not self.can_edit_organization(org):
            raise PermissionDenied()
        if (
            org.has_school()
            and not OfficialSchool.objects.filter(pk=org.pk, is_active=True).exists()
        ):
            return generic_message(
                request,
                _("Official school"),
                _("This school's enrollment is disabled."),
                status=400,
            )
        code = "".join(
            secrets.choice(string.ascii_letters + string.digits) for _ in range(7)
        )
        org.access_code = code
        org.save(update_fields=["access_code"])
        messages.success(request, _("Invite link generated successfully."))
        return HttpResponseRedirect(org.get_absolute_url())


class RevokeInviteLink(
    LoginRequiredMixin, AdminOrganizationMixin, SingleObjectMixin, View
):
    model = Organization

    def post(self, request, *args, **kwargs):
        org = self.get_object()
        if not self.can_edit_organization(org):
            raise PermissionDenied()
        org.access_code = None
        org.save(update_fields=["access_code"])
        messages.success(request, _("Invite link revoked."))
        return HttpResponseRedirect(org.get_absolute_url())


class OrganizationRequestForm(Form):
    reason = forms.CharField(widget=forms.Textarea)


class RequestJoinOrganization(LoginRequiredMixin, SingleObjectMixin, FormView):
    model = Organization
    slug_field = "key"
    slug_url_kwarg = "key"
    template_name = "organization/requests/request.html"
    form_class = OrganizationRequestForm

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        self.object = self.get_object()
        if self.object.has_school() or self.object.is_open:
            raise Http404

        profile = request.profile
        org = self.object

        if Block.is_blocked(blocker=profile, blocked=org):
            return generic_message(
                request,
                _("Request to join group"),
                _("You cannot request since you have already blocked %s.")
                % org.short_name,
            )

        if org.is_member(profile):
            return HttpResponseRedirect(org.get_absolute_url())

        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        pending_id = _pending_join_request_id(self.object, request.profile)
        if pending_id:
            return self._redirect_to_request(pending_id)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Request to join %s") % self.object.name
        return context

    def form_valid(self, form):
        profile = self.request.profile
        with transaction.atomic():
            # Serialize submissions from the same applicant, even across tabs.
            Profile.objects.select_for_update().only("pk").get(pk=profile.pk)
            pending_id = _pending_join_request_id(self.object, profile)
            if pending_id is None:
                if self.object.is_member(profile):
                    return HttpResponseRedirect(self.object.get_absolute_url())
                pending_id = OrganizationRequest.objects.create(
                    organization=self.object,
                    user=profile,
                    reason=form.cleaned_data["reason"],
                    state="P",
                ).pk
        return self._redirect_to_request(pending_id)

    def _redirect_to_request(self, request_id):
        return HttpResponseRedirect(
            reverse(
                "request_organization_detail",
                args=(self.object.pk, self.object.slug, request_id),
            )
        )


class OrganizationRequestDetail(
    LoginRequiredMixin,
    TitleMixin,
    OrganizationHomeView,
    DetailView,
):
    model = OrganizationRequest
    template_name = "organization/requests/detail.html"
    title = gettext_lazy("Join request detail")
    pk_url_kwarg = "rpk"

    def get_queryset(self):
        return super().get_queryset().filter(organization=self.organization)

    def get_object(self, queryset=None):
        join_request = super().get_object(queryset)
        if (
            join_request.user_id != self.request.profile.id
            and not self.can_edit_organization(self.organization)
        ):
            raise PermissionDenied()
        return join_request

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["in_join_requests"] = True
        context["request_states"] = ORGANIZATION_REQUEST_STATES
        context["tab"] = {"P": "pending", "A": "approved", "R": "rejected"}.get(
            self.object.state, "log"
        )
        return context


class OrganizationRequestDecisionForm(forms.ModelForm):
    state = forms.ChoiceField(
        label=gettext_lazy("Status"),
        choices=ORGANIZATION_REQUEST_STATES.items(),
        widget=forms.Select(attrs={"aria-label": gettext_lazy("Status")}),
    )


class OrganizationRequestModelFormSet(BaseModelFormSet):
    def is_valid(self):
        valid = super().is_valid()
        if not valid:
            return valid
        return validate_max_active_forms(
            self,
            MAX_ORGANIZATION_REQUESTS,
            _("Update at most %(count)d join requests at a time.")
            % {"count": MAX_ORGANIZATION_REQUESTS},
        )


OrganizationRequestFormSet = modelformset_factory(
    OrganizationRequest,
    form=OrganizationRequestDecisionForm,
    extra=0,
    fields=("state",),
    formset=OrganizationRequestModelFormSet,
    can_delete=True,
    max_num=MAX_ORGANIZATION_REQUESTS,
)


class OrganizationRequestBaseView(
    AdminOrganizationMixin,
    DetailView,
    OrganizationHomeView,
    TitleMixin,
    LoginRequiredMixin,
    SingleObjectTemplateResponseMixin,
    SingleObjectMixin,
):
    model = Organization
    slug_field = "key"
    slug_url_kwarg = "key"
    tab = None

    def get_content_title(self):
        return _("Manage join requests")

    def get_context_data(self, **kwargs):
        context = super(OrganizationRequestBaseView, self).get_context_data(**kwargs)
        context["title"] = _("Managing join requests for %s") % self.object.name
        context["tab"] = self.tab
        context["in_join_requests"] = True
        context["request_states"] = ORGANIZATION_REQUEST_STATES
        return context


class OrganizationRequestView(OrganizationRequestBaseView):
    template_name = "organization/requests/pending.html"
    tab = "pending"

    def get_context_data(self, **kwargs):
        context = super(OrganizationRequestView, self).get_context_data(**kwargs)
        context["formset"] = self.formset
        profile_ids = {
            form.instance.user_id
            for form in self.formset.initial_forms
            if form.instance.pk
        }
        Profile.get_cached_instances(*profile_ids)
        Profile.prefetch_cache_public_identity(*profile_ids)
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        self.formset = OrganizationRequestFormSet(
            queryset=OrganizationRequest.objects.filter(
                state="P", organization=self.object
            ),
        )
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def post(self, request, *args, **kwargs):
        self.object = organization = self.get_object()
        if organization.has_school():
            raise Http404
        self.formset = formset = OrganizationRequestFormSet(
            request.POST,
            request.FILES,
            queryset=OrganizationRequest.objects.filter(
                state="P", organization=organization
            ),
        )
        if formset.is_valid():
            if organization.slots is not None:
                deleted_set = set(formset.deleted_forms)
                to_approve = sum(
                    form.cleaned_data["state"] == "A"
                    for form in formset.forms
                    if form not in deleted_set
                )
                can_add = organization.slots - organization.members.count()
                if to_approve > can_add:
                    messages.error(
                        request,
                        _(
                            "Your organization can only receive %(can_add)d more members. "
                            "You cannot approve %(to_approve)d users."
                        )
                        % {"can_add": can_add, "to_approve": to_approve},
                    )
                    return self.render_to_response(
                        self.get_context_data(object=organization)
                    )

            approved, rejected = 0, 0
            with transaction.atomic():
                for obj in formset.save():
                    if obj.state == "A":
                        obj.user.organizations.add(obj.organization)
                        approved += 1
                    elif obj.state == "R":
                        rejected += 1
            messages.success(
                request,
                ngettext("Approved %d user.", "Approved %d users.", approved) % approved
                + "\n"
                + ngettext("Rejected %d user.", "Rejected %d users.", rejected)
                % rejected,
            )
            return HttpResponseRedirect(request.get_full_path())
        return self.render_to_response(self.get_context_data(object=organization))

    put = post


class OrganizationRequestLog(OrganizationRequestBaseView):
    states = ("A", "R")
    tab = "log"
    template_name = "organization/requests/log.html"
    paginate_by = 50

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super(OrganizationRequestLog, self).get_context_data(**kwargs)
        queryset = self.object.requests.filter(state__in=self.states).order_by(
            "-time", "-pk"
        )
        page = DiggPaginator(queryset, self.paginate_by).get_page(
            self.request.GET.get("page")
        )
        requests = list(page)
        profile_ids = {row.user_id for row in requests}
        Profile.get_cached_instances(*profile_ids)
        Profile.prefetch_cache_public_identity(*profile_ids)
        context.update(requests=requests, page_obj=page)
        context.update(paginate_query_context(self.request))
        return context


class AddOrganizationMember(
    LoginRequiredMixin,
    TitleMixin,
    AdminOrganizationMixin,
    OrganizationHomeView,
    UpdateView,
):
    template_name = "organization/add-member.html"
    model = Organization
    form_class = AddOrganizationMemberForm

    def get_title(self):
        return _("Add member for %s") % self.object.name

    def get_object(self, queryset=None):
        object = super(AddOrganizationMember, self).get_object()
        if not self.request.user.is_superuser and not (
            object.has_school() and can_manage_school(self.request.user, object.pk)
        ):
            raise PermissionDenied()
        return object

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["organization"] = self.object
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "users"
        context["member_plan_labels"] = (
            ("added", _("Ready to add")),
            ("existing", _("Already a member; skipped")),
            ("unknown", _("Username not found; skipped")),
            ("blocked", _("Blocked this organization; skipped")),
            ("conflict", _("In another official school; skipped")),
            ("full", _("Member limit reached; skipped")),
        )
        return context

    @transaction.atomic
    def form_valid(self, form):
        usernames = form.cleaned_data["member_usernames"]
        is_school = self.object.has_school()
        try:
            if is_school:
                plan = bulk_enroll_school(
                    self.request.user, self.object.pk, usernames, preview=True
                )
            else:
                # Serialize capacity checks and this batch's membership write.
                self.object = Organization.objects.select_for_update().get(
                    pk=self.object.pk
                )
                plan, new_users = organization_member_plan(self.object, usernames)
        except ValidationError as error:
            form.add_error(None, error)
            return self.form_invalid(form)
        payload = {
            "organization": self.object.pk,
            "actor": self.request.user.pk,
            "school": is_school,
            "usernames": usernames,
            "profiles": list(
                Profile.objects.filter(user__username__in=usernames)
                .order_by("pk")
                .values("user__username", "pk")
            ),
            "plan": plan,
        }
        if self.request.POST.get("action") != "confirm":
            return self.render_to_response(
                self.get_context_data(
                    form=form,
                    member_plan=plan,
                    batch_confirmation=signing.dumps(
                        payload, salt="organization-members", compress=True
                    ),
                )
            )
        try:
            confirmed = signing.loads(
                form.cleaned_data["confirmation"],
                salt="organization-members",
                max_age=900,
            )
            if confirmed != payload:
                raise signing.BadSignature
        except signing.BadSignature:
            form.add_error(
                None,
                _(
                    "The member list changed or the preview expired. Preview additions again."
                ),
            )
            return self.form_invalid(form)
        if is_school:
            try:
                result = bulk_enroll_school(
                    self.request.user,
                    self.object.pk,
                    usernames,
                    expected={
                        "plan": plan,
                        "profiles": [profile["pk"] for profile in payload["profiles"]],
                    },
                )
            except ValidationError as error:
                form.add_error(None, error)
                return self.form_invalid(form)
            feedback = [
                (key, label % {"users": ", ".join(result[key])})
                for key, label in (
                    ("added", _("Added students: %(users)s.")),
                    ("existing", _("Already in this school: %(users)s.")),
                    ("unknown", _("Usernames not found: %(users)s.")),
                    (
                        "blocked",
                        _("These students have blocked the school: %(users)s."),
                    ),
                    (
                        "conflict",
                        _(
                            "Not added because they belong to another official school: %(users)s."
                        ),
                    ),
                    (
                        "full",
                        _(
                            "Not added because the school has reached its member limit: %(users)s."
                        ),
                    ),
                )
                if result[key]
            ]
            retry_users = (
                result["unknown"]
                + result["blocked"]
                + result["conflict"]
                + result["full"]
            )
            retry_form = self.form_class(
                instance=self.object,
                organization=self.object,
                initial={"new_users": "\n".join(retry_users)},
            )
            return self.render_to_response(
                self.get_context_data(
                    form=retry_form,
                    school_add_feedback=feedback,
                    school_add_conflicts=bool(result["conflict"]),
                )
            )
        if new_users:
            self.object.members.add(*new_users)
        messages.success(
            self.request,
            _("Added %(added)d members; skipped %(skipped)d.")
            % {
                "added": len(new_users),
                "skipped": sum(len(rows) for rows in plan.values()) - len(new_users),
            },
        )
        if not new_users:
            return HttpResponseRedirect(self.get_success_url())
        link = reverse("organization_home", args=[self.object.id, self.object.slug])
        html = format_html('<a href="{}">{}</a>', link, self.object.name)
        Notification.objects.bulk_create_notifications(
            user_ids=[u.id for u in new_users],
            category=NotificationCategory.ORGANIZATION,
            html_link=html,
            author=self.request.profile,
            deduplicate=False,
        )
        with revisions.create_revision():
            usernames = ", ".join(u.user.username for u in new_users)
            revisions.set_comment(_("Added members from site") + ": " + usernames)
            revisions.set_user(self.request.user)
            revisions.add_to_revision(self.object)
            return HttpResponseRedirect(self.get_success_url())

    def get_success_url(self):
        return reverse("organization_users", args=[self.object.id, self.object.slug])


class KickUserWidgetView(
    LoginRequiredMixin, AdminOrganizationMixin, SingleObjectMixin, View
):
    model = Organization

    def post(self, request, *args, **kwargs):
        organization = self.get_object()
        try:
            user = Profile.objects.get(id=request.POST.get("user", None))
        except Profile.DoesNotExist:
            return generic_message(
                request,
                _("Can't kick user"),
                _("The user you are trying to kick does not exist!"),
                status=400,
            )

        if not organization.is_member(user):
            return generic_message(
                request,
                _("Can't kick user"),
                _("The user you are trying to kick is not in group: %s.")
                % organization.name,
                status=400,
            )

        if organization.is_admin(user):
            return generic_message(
                request,
                _("Can't kick user"),
                _("The user you are trying to kick is a group admin."),
                status=400,
            )

        with revisions.create_revision():
            revisions.set_comment(_("Kicked member") + " " + user.username)
            revisions.set_user(self.request.user)
            if organization.has_school():
                remove_school_member(request.user, organization.pk, user.pk)
            else:
                organization.members.remove(user)
            organization.save()

        return HttpResponseRedirect(organization.get_users_url())


class EditOrganization(
    LoginRequiredMixin,
    TitleMixin,
    AdminOrganizationMixin,
    OrganizationHomeView,
    UpdateView,
):
    template_name = "organization/edit.html"
    model = Organization
    form_class = EditOrganizationForm

    def get_title(self):
        return _("Edit %s") % self.object.name

    def get_object(self, queryset=None):
        object = super(EditOrganization, self).get_object()
        if not self.can_edit_organization(object):
            raise PermissionDenied()
        return object

    def get_form_kwargs(self):
        kwargs = super(EditOrganization, self).get_form_kwargs()
        kwargs["org_id"] = self.organization.id
        kwargs["profile"] = self.request.profile
        return kwargs

    def form_valid(self, form):
        with revisions.create_revision():
            revisions.set_comment(_("Edited from site"))
            revisions.set_user(self.request.user)
            if self.object.has_school():
                locked = Organization.objects.select_for_update().get(pk=self.object.pk)
                if not can_manage_school(self.request.user, locked.pk):
                    raise PermissionDenied
                if not self.request.user.is_superuser:
                    for field in ("name", "slug", "short_name"):
                        setattr(self.object, field, getattr(locked, field))
            return super(EditOrganization, self).form_valid(form)


class AddOrganization(LoginRequiredMixin, TitleMixin, CreateView):
    template_name = "organization/add.html"
    model = Organization
    form_class = AddOrganizationForm

    def get_title(self):
        return _("Create group")

    def get_form_kwargs(self):
        kwargs = super(AddOrganization, self).get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def form_valid(self, form):
        if self.request.profile.mute:
            return generic_message(
                self.request,
                _("Muted"),
                _("Muted users are not allowed to create groups."),
                status=403,
            )
        if (
            not self.request.user.is_staff
            and Organization.objects.filter(registrant=self.request.profile).count()
            >= settings.DMOJ_USER_MAX_ORGANIZATION_ADD
        ):
            return generic_message(
                self.request,
                _("Exceeded limit"),
                _("You created too many groups. You can only create at most %d groups")
                % settings.DMOJ_USER_MAX_ORGANIZATION_ADD,
                status=400,
            )
        with revisions.create_revision():
            revisions.set_comment(_("Added from site"))
            revisions.set_user(self.request.user)
            res = super(AddOrganization, self).form_valid(form)
            self.object.admins.add(self.request.profile)
            self.object.members.add(self.request.profile)
            self.object.save()
            return res


class AddOrganizationContest(
    AdminOrganizationMixin, OrganizationContestMixin, CreateView
):
    template_name = "organization/contest/add.html"
    form_class = AddOrganizationContestForm

    def get_title(self):
        return _("Add contest")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_type"] = "contests"
        return context

    def get_form_kwargs(self):
        kwargs = super(AddOrganizationContest, self).get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def form_valid(self, form):
        with revisions.create_revision():
            revisions.set_comment(_("Added from site"))
            revisions.set_user(self.request.user)

            res = super(AddOrganizationContest, self).form_valid(form)

            self.object.organizations.add(self.organization)
            self.object.is_organization_private = True
            self.object.authors.add(self.request.profile)
            self.object.save()
            return res

    def get_success_url(self):
        return reverse("contest_edit", args=[self.object.key])


class OrganizationContestEditRedirect(View):
    """
    Backward-compat redirect: org-scoped contest editing was consolidated
    into the standalone /contest/<key>/edit page. Old URL still resolves
    so external links (and existing reverse() calls under the same name)
    keep working. Permission is enforced by ContestEdit.dispatch.
    """

    def get(self, request, pk, slug, contest, *args, **kwargs):
        return HttpResponseRedirect(reverse("contest_edit", args=[contest]))


class AddOrganizationBlog(
    LoginRequiredMixin,
    TitleMixin,
    OrganizationHomeView,
    CommunityOrMemberMixin,
    CreateView,
):
    template_name = "organization/blog/add.html"
    model = BlogPost
    form_class = OrganizationBlogForm

    def get_form_class(self):
        if self.can_edit_organization(self.organization):
            return OrganizationAdminBlogForm
        return OrganizationBlogForm

    def get_title(self):
        return _("Add blog for %s") % self.organization.name

    def form_valid(self, form):
        if self.request.profile.mute:
            return generic_message(
                self.request,
                _("Muted"),
                _("Muted users are not allowed to create blog posts."),
                status=403,
            )
        with revisions.create_revision():
            res = super(AddOrganizationBlog, self).form_valid(form)
            self.object.is_organization_private = True
            self.object.authors.add(self.request.profile)
            self.object.slug = slugify(self.object.title)[:50]
            self.object.organizations.add(self.organization)
            self.object.save()

            revisions.set_comment(_("Added from site"))
            revisions.set_user(self.request.user)

            link = reverse(
                "edit_organization_blog",
                args=[self.organization.id, self.organization.slug, self.object.id],
            )
            html = (
                f'<a href="{link}">{self.object.title} - {self.organization.name}</a>'
            )
            Notification.objects.bulk_create_notifications(
                user_ids=self.organization.get_admin_ids()
                + self.organization.get_moderator_ids(),
                category=NotificationCategory.ADD_BLOG,
                html_link=html,
                author=self.request.profile,
            )

            # Add success message for user feedback
            success_message = _(
                "Your blog post has been submitted successfully and is waiting for admin approval."
            )
            if not self.object.visible:
                messages.success(
                    self.request,
                    success_message,
                )

            return res

    def get_success_url(self):
        if not self.object.visible:
            return reverse(
                "organization_pending_blogs",
                args=[self.organization.id, self.organization.slug],
            )
        return reverse(
            "organization_home", args=[self.organization.id, self.organization.slug]
        )


class EditOrganizationBlog(
    LoginRequiredMixin,
    TitleMixin,
    OrganizationHomeView,
    CommunityOrMemberMixin,
    UpdateView,
):
    template_name = "organization/blog/edit.html"
    model = BlogPost

    def get_form_class(self):
        if self.can_edit_organization(
            self.organization
        ) or self.organization.can_moderate(self.request.profile):
            return OrganizationAdminBlogForm
        return OrganizationBlogForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.get_form_class() is OrganizationAdminBlogForm:
            kwargs["is_admin"] = self.request.user.is_superuser
        return kwargs

    def setup_blog(self, request, *args, **kwargs):
        try:
            self.blog_id = kwargs["blog_pk"]
            self.blog = BlogPost.objects.get(id=self.blog_id)
            if self.organization not in self.blog.organizations.all():
                raise Exception(_("This blog does not belong to this group"))

            self.is_org_admin = self.request.profile.can_edit_organization(
                self.organization
            )
            self.is_org_moderator = self.organization.can_moderate(self.request.profile)
            self.is_blog_author = self.request.profile.id in self.blog.get_author_ids()

            if not (self.is_org_admin or self.is_org_moderator or self.is_blog_author):
                raise Exception(_("Not allowed to edit this blog"))

            if (
                self.request.profile.mute
                and not self.is_org_admin
                and not self.is_org_moderator
            ):
                raise Exception(_("Muted users are not allowed to edit blog posts."))

            # Prevent authors from accessing edit page after post is approved (visible=True)
            # Only allow admins and moderators to edit approved posts
            if self.blog.visible and not (self.is_org_admin or self.is_org_moderator):
                raise Exception(_("Cannot edit approved blog posts"))

        except BlogPost.DoesNotExist:
            return generic_message(
                request,
                _("Permission denied"),
                _("Blog post not found"),
                status=404,
            )
        except Exception as e:
            return generic_message(
                request,
                _("Permission denied"),
                str(e),
                status=403,
            )

    def publish_blog(self, request, *args, **kwargs):
        self.blog_id = kwargs["blog_pk"]
        BlogPost.objects.filter(pk=self.blog_id).update(visible=True, is_rejected=False)

    def reject_blog(self, request, *args, **kwargs):
        self.blog_id = kwargs["blog_pk"]
        BlogPost.objects.filter(pk=self.blog_id).update(is_rejected=True)

    def delete_blog(self, request, *args, **kwargs):
        self.blog_id = kwargs["blog_pk"]
        BlogPost.objects.get(pk=self.blog_id).delete()

    def get(self, request, *args, **kwargs):
        res = self.setup_blog(request, *args, **kwargs)
        if res:
            return res
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        res = self.setup_blog(request, *args, **kwargs)
        if res:
            return res
        action = request.POST.get("action")

        if action == "Delete":
            # Only admin or author can delete posts (not moderators)
            if not (self.is_org_admin or self.is_blog_author):
                return generic_message(
                    request,
                    _("Permission denied"),
                    _("You are not allowed to delete this blog."),
                    status=403,
                )
            self.create_notification("Delete blog")
            self.delete_blog(request, *args, **kwargs)
            cur_url = reverse(
                "organization_home",
                args=(self.organization_id, self.organization.slug),
            )
            return HttpResponseRedirect(cur_url)
        elif action == "Reject":
            if not (self.is_org_admin or self.is_org_moderator):
                return generic_message(
                    request,
                    _("Permission denied"),
                    _("Only organization admins and moderators can reject blog posts."),
                    status=403,
                )

            # Log the moderation action (also sends notification)
            note = request.POST.get("note", "")
            OrganizationModerationLog.log_action(
                organization=self.organization,
                content_object=self.blog,
                action="reject_post",
                moderator=request.profile,
                reason=note,
            )
            self.reject_blog(request, *args, **kwargs)
            cur_url = (
                reverse(
                    "organization_pending_blogs",
                    args=(self.organization_id, self.organization.slug),
                )
                + "?tab=rejected"
            )
            return HttpResponseRedirect(cur_url)
        elif action == "Approve":
            if not (self.is_org_admin or self.is_org_moderator):
                return generic_message(
                    request,
                    _("Permission denied"),
                    _(
                        "Only organization admins and moderators can approve blog posts."
                    ),
                    status=403,
                )
            # Log the moderation action (also sends notification)
            note = request.POST.get("note", "")
            OrganizationModerationLog.log_action(
                organization=self.organization,
                content_object=self.blog,
                action="approve_post",
                moderator=request.profile,
                reason=note,
            )
            self.publish_blog(request, *args, **kwargs)
            cur_url = reverse(
                "organization_pending_blogs",
                args=(self.organization_id, self.organization.slug),
            )
            return HttpResponseRedirect(cur_url)
        else:
            return super().post(request, *args, **kwargs)

    def get_object(self):
        return self.blog

    def get_title(self):
        return _("Edit blog %s") % self.object.title

    def create_notification(self, action):
        blog = BlogPost.objects.get(pk=self.blog_id)

        # Use different links based on action - post link for approve/reject, edit link for edit/delete
        if action in ["Approve blog", "Reject blog"]:
            # For approve/reject, link to the actual blog post
            link = blog.get_absolute_url()
        else:
            # For edit/delete, link to the edit page
            link = reverse(
                "edit_organization_blog",
                args=[self.organization.id, self.organization.slug, self.blog_id],
            )

        html = f'<a href="{link}">{blog.title} - {self.organization.name}</a>'
        to_users = list(set(self.organization.get_admin_ids() + blog.get_author_ids()))

        # Use different categories based on action
        if action == "Delete blog":
            category = NotificationCategory.DELETE_BLOG
        elif action == "Reject blog":
            category = NotificationCategory.REJECT_BLOG
        elif action == "Approve blog":
            category = NotificationCategory.APPROVE_BLOG
        else:  # "Edit blog"
            category = NotificationCategory.EDIT_BLOG

        Notification.objects.bulk_create_notifications(
            user_ids=to_users,
            category=category,
            html_link=html,
            author=self.request.profile,
        )

    def form_valid(self, form):
        with revisions.create_revision():
            res = super(EditOrganizationBlog, self).form_valid(form)
            revisions.set_comment(_("Edited from site"))
            revisions.set_user(self.request.user)
            self.create_notification("Edit blog")

            self.object.slug = slugify(self.object.title)[:50]
            # Privacy is derived from org membership: a post is org-private
            # iff it has any organizations attached. Only admins can change
            # the M2M from this page (the field is hidden otherwise), so
            # this is a no-op for non-admins.
            self.object.is_organization_private = self.object.organizations.exists()
            self.object.save()
            return res

    def get_success_url(self):
        if not self.object.visible:
            return reverse(
                "organization_pending_blogs",
                args=[self.organization.id, self.organization.slug],
            )
        return reverse(
            "organization_home", args=[self.organization.id, self.organization.slug]
        )


class PendingBlogs(
    LoginRequiredMixin,
    TitleMixin,
    CommunityOrMemberMixin,
    OrganizationHomeView,
    ListView,
):
    model = BlogPost
    template_name = "organization/blog/pending.html"
    context_object_name = "blogs"

    def get(self, request, *args, **kwargs):
        self.current_tab = (
            "rejected" if request.GET.get("tab") == "rejected" else "pending"
        )
        return super().get(request, *args, **kwargs)

    @cached_property
    def review_posts(self):
        queryset = BlogPost.objects.filter(
            organizations=self.organization, visible=False
        )
        # Admins and moderators can see all blogs
        if not (
            self.can_edit_organization(self.organization)
            or self.organization.can_moderate(self.request.profile)
        ):
            queryset = queryset.filter(authors=self.request.profile)
        return queryset

    def get_queryset(self):
        is_rejected = self.current_tab == "rejected"
        queryset = self.review_posts.filter(is_rejected=is_rejected)
        if is_rejected:
            return queryset.order_by("-publish_on", "-pk")
        return queryset.order_by("publish_on", "pk")

    def get_title(self):
        if self.current_tab == "rejected":
            return _("Rejected blogs in %s") % self.organization.name
        return _("Pending blogs in %s") % self.organization.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["org"] = self.organization
        context["current_tab"] = self.current_tab
        context["page_type"] = "pending_blogs"
        context["rejected_blog_count"] = self.review_posts.filter(
            is_rejected=True
        ).count()

        # For rejected tab, attach rejection info to each post
        if self.current_tab == "rejected" and context.get("blogs"):
            _attach_rejection_info(context["blogs"], self.organization, BlogPost)

        return context


class OrganizationModerationLogView(
    LoginRequiredMixin,
    TitleMixin,
    OrganizationHomeView,
    DiggPaginatorMixin,
    ListView,
):
    model = OrganizationModerationLog
    template_name = "organization/moderation_log.html"
    context_object_name = "logs"
    paginate_by = 50
    organization_access = "moderator"

    @cached_property
    def selected_action(self):
        action = self.request.GET.get("action", "")
        return action if action in dict(self.model.ACTIONS) else ""

    def get_queryset(self):
        queryset = (
            OrganizationModerationLog.objects.filter(organization=self.organization)
            .select_related("content_type")
            .prefetch_related(
                GenericPrefetch(
                    "content_object",
                    [Comment.objects.prefetch_related("linked_object")],
                )
            )
            .order_by("-created_at", "-pk")
        )
        if self.selected_action:
            queryset = queryset.filter(action=self.selected_action)
        return queryset

    def get_title(self):
        return _("Moderation Log - %s") % self.organization.name

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs = list(context["logs"])
        profile_ids = {log.moderator_id for log in logs if log.moderator_id}
        profile_ids.update(
            log.content_object.author_id
            for log in logs
            if isinstance(log.content_object, Comment)
        )
        Profile.get_cached_instances(*profile_ids)
        Profile.prefetch_cache_public_identity(*profile_ids)
        context.update(
            logs=logs,
            page_type="moderation_log",
            action_choices=self.model.ACTIONS,
            selected_action=self.selected_action,
        )
        context.update(paginate_query_context(self.request))
        return context


class OrganizationCourses(OrganizationCourseMixin, MemberOrganizationMixin, CourseList):
    template_name = "organization/course_list.html"

    @cached_property
    def course_list_path(self):
        return reverse(
            "organization_courses", args=[self.organization.pk, self.organization.slug]
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = _("Courses in %s") % self.organization.name
        context["page_type"] = "courses"
        context["course_join_return_path"] = context["course_tab_links"]["joinable"]
        context["can_create_course"] = context["can_edit"]
        if context["can_create_course"]:
            context["course_create_url"] = (
                f"{reverse('course_add')}?organization={self.organization.pk}"
            )
        return context
