"""
Key-authenticated API for organization (group) integrations.

A superuser issues an OrganizationApiKey in the admin site, scoped to a few
organizations and to a few abilities. See OrganizationApiKey for the format.
"""

import json
import secrets
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import (
    require_GET,
    require_http_methods,
    require_POST,
)
from reversion import revisions

from judge.models import Contest, Organization, Profile
from judge.models.notification import NotificationCategory
from judge.models.organization_api import OrganizationApiKey
from judge.models.profile import get_profile_public_identity
from judge.models.submission import BestSubmission
from judge.models import Notification
from judge.services.member_batches import (
    organization_member_plan,
    resolve_member_usernames,
)
from judge.utils.hidden_results import (
    format_data_key,
    hidden_result_format_keys,
    mark_hidden_result_submissions,
)
from judge.views.contests import get_ranking_queryset

MAX_NAMES = 100
MAX_PROBLEMS = 1000
MAX_RESULT_ROWS = 5000
RATE_PER_MINUTE = 120
LINK_TTL = 300


def fail(status, code):
    return JsonResponse({"error": code}, status=status)


def over_rate(key):
    """Fixed-window limiter: RATE_PER_MINUTE calls per key per minute."""
    bucket = f"orgapi:{key.prefix}:{int(time.time() // 60)}"
    if cache.add(bucket, 1, 120):
        return False
    try:
        return cache.incr(bucket) > RATE_PER_MINUTE
    except ValueError:
        # The window expired between add() and incr().
        return False


def touch(key):
    now = timezone.now()
    OrganizationApiKey.objects.filter(pk=key.pk).filter(
        Q(last_used_at__isnull=True) | Q(last_used_at__lt=now - timedelta(minutes=1))
    ).update(last_used_at=now)


def authorize(request, org_id, permission):
    key = OrganizationApiKey.from_request(request)
    if key is None:
        return None, None, fail(401, "bad_key")
    if over_rate(key):
        return None, None, fail(429, "slow_down")
    org = key.organizations.filter(pk=org_id).first()
    if org is None:
        return None, None, fail(404, "no_such_organization")
    if not getattr(key, permission):
        return None, None, fail(403, "not_allowed")
    if org.has_school():
        return None, None, fail(400, "school_not_supported")
    touch(key)
    return key, org, None


def body_of(request):
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def names_of(value, limit=MAX_NAMES):
    """Validate a list of strings; None means invalid, [] means absent."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        return None
    if not all(isinstance(v, str) and 0 < len(v) <= 150 for v in value):
        return None
    return value


@csrf_exempt
@require_http_methods(["GET", "POST"])
def org_members(request, org_id):
    key, org, error = authorize(request, org_id, "can_manage_members")
    if error:
        return error
    if request.method == "GET":
        names = list(
            org.members.order_by("id").values_list("user__username", flat=True)
        )
        return JsonResponse({"members": names, "total": len(names)})

    body = body_of(request)
    add = names_of(body.get("add")) if body is not None else None
    remove = names_of(body.get("remove")) if body is not None else None
    if add is None or remove is None:
        return fail(400, "bad_names")
    if {n.casefold() for n in add} & {n.casefold() for n in remove}:
        return fail(400, "same_name_in_add_and_remove")

    with transaction.atomic(), revisions.create_revision():
        # Serialize capacity checks with this batch's membership writes.
        org = Organization.objects.select_for_update().get(pk=org.pk)
        plan, new_profiles = organization_member_plan(org, add)
        if new_profiles:
            org.members.add(*new_profiles)

        admin_ids = set(org.admins.values_list("pk", flat=True))
        to_remove, removed, not_member, refused = [], [], [], []
        profiles, unknown = resolve_member_usernames(remove)
        member_ids = set(
            org.members.filter(pk__in=[p.pk for p in profiles]).values_list(
                "pk", flat=True
            )
        )
        for profile in profiles:
            username = profile.user.username
            if profile.pk in admin_ids:
                refused.append(username)
            elif profile.pk in member_ids:
                to_remove.append(profile)
                removed.append(username)
            else:
                not_member.append(username)
        if to_remove:
            org.members.remove(*to_remove)
        not_member += unknown

        revisions.set_comment(
            f"API key {key.name}: +{len(new_profiles)} -{len(removed)}"
        )
        if key.created_by_id:
            revisions.set_user(key.created_by.user)
        revisions.add_to_revision(org)

    if new_profiles:
        Notification.objects.bulk_create_notifications(
            user_ids=[p.id for p in new_profiles],
            category=NotificationCategory.ORGANIZATION,
            html_link=format_html(
                '<a href="{}">{}</a>', org.get_absolute_url(), org.name
            ),
            author=key.created_by,
            deduplicate=False,
        )
    return JsonResponse(
        {**plan, "removed": removed, "not_member": not_member, "admin": refused}
    )


@csrf_exempt
@require_POST
def org_results(request, org_id):
    key, org, error = authorize(request, org_id, "can_read_results")
    if error:
        return error
    body = body_of(request)
    users = names_of(body.get("users")) if body is not None else None
    codes = names_of(body.get("problems"), MAX_PROBLEMS) if body is not None else None
    since = body.get("since") if body is not None else None
    if (
        not users
        or codes is None
        or (
            since is not None
            and (isinstance(since, bool) or not isinstance(since, int))
        )
    ):
        return fail(400, "bad_request")

    members = Profile.objects.filter(user__username__in=users, organizations=org)
    rows = BestSubmission.objects.filter(user__in=members).filter(
        Q(problem__organizations=org)
        | Q(problem__is_public=True, problem__is_organization_private=False)
    )
    if codes:
        rows = rows.filter(problem__code__in=codes)
    if since is not None:
        try:
            moment = datetime.fromtimestamp(since, tz=dt_timezone.utc)
        except (OverflowError, OSError, ValueError):
            return fail(400, "bad_request")
        rows = rows.filter(submission__judged_date__gte=moment)
    rows = list(
        rows.distinct()
        .order_by("id")
        .select_related("problem", "submission", "user__user")[: MAX_RESULT_ROWS + 1]
    )
    truncated = len(rows) > MAX_RESULT_ROWS
    rows = rows[:MAX_RESULT_ROWS]
    mark_hidden_result_submissions([r.submission for r in rows], AnonymousUser())

    results = {}
    for row in rows:
        if getattr(row.submission, "_is_result_hidden", False):
            continue
        judged = row.submission.judged_date
        results.setdefault(row.user.user.username, []).append(
            {
                "problem": row.problem.code,
                "points": row.points,
                "total": row.case_total,
                "solved": row.case_total > 0 and row.points >= row.case_total,
                "at": int(judged.timestamp()) if judged else None,
            }
        )
    member_names = {
        n.casefold() for n in members.values_list("user__username", flat=True)
    }
    return JsonResponse(
        {
            "results": results,
            "not_members": [u for u in users if u.casefold() not in member_names],
            "truncated": truncated,
            "now": int(time.time()),
        }
    )


def timestamp(moment):
    return int(moment.timestamp()) if moment else None


@csrf_exempt
@require_GET
def org_contest_ranking(request, org_id, contest):
    """Scoreboard of a contest of the organization, as an anonymous visitor sees it."""
    key, org, error = authorize(request, org_id, "can_read_results")
    if error:
        return error
    contest = Contest.objects.filter(key=contest, organizations=org).first()
    if contest is None:
        return fail(404, "no_such_contest")

    viewer = AnonymousUser()
    problems = list(
        contest.contest_problems.select_related("problem").order_by("order", "id")
    )
    hidden_keys = hidden_result_format_keys(contest, viewer)
    visible = contest.can_see_full_scoreboard(viewer)
    rows = []
    if visible:
        rows = list(
            get_ranking_queryset(contest).select_related("user__user")[
                : MAX_RESULT_ROWS + 1
            ]
        )
    truncated = len(rows) > MAX_RESULT_ROWS
    rows = rows[:MAX_RESULT_ROWS]
    identities = get_profile_public_identity.batch([(row.user_id,) for row in rows])

    rankings = []
    for row, identity in zip(rows, identities):
        format_data = row.format_data or {}
        rankings.append(
            {
                "user": (
                    None
                    if identity.get("public_identity_hidden")
                    else row.user.user.username
                ),
                "points": row.score,
                "cumtime": row.cumtime,
                "is_disqualified": row.is_disqualified,
                "solutions": [
                    (
                        None
                        if format_data_key(cp) in hidden_keys
                        else format_data.get(format_data_key(cp))
                    )
                    for cp in problems
                ],
            }
        )
    return JsonResponse(
        {
            "contest": {
                "key": contest.key,
                "name": contest.name,
                "start_time": timestamp(contest.start_time),
                "end_time": timestamp(contest.end_time),
                "time_limit": (
                    int(contest.time_limit.total_seconds())
                    if contest.time_limit
                    else None
                ),
                "format": contest.format_name,
            },
            "problems": [
                {
                    "problem": cp.problem.code if cp.problem_id else None,
                    "points": cp.points,
                    "partial": cp.partial,
                }
                for cp in problems
            ],
            "scoreboard_hidden": not visible,
            "rankings": rankings,
            "truncated": truncated,
            "now": int(time.time()),
        }
    )


@login_required
@require_http_methods(["GET", "POST"])
def link_start(request):
    key = OrganizationApiKey.objects.filter(
        prefix=request.GET.get("key", ""), is_active=True, can_link_accounts=True
    ).first()
    state = request.GET.get("state", "")
    if key is None or not key.link_return_url or not 8 <= len(state) <= 128:
        return HttpResponseBadRequest(_("This link request is not valid."))
    if request.method == "POST":
        code = secrets.token_urlsafe(24)
        cache.set(
            f"orglink:{code}",
            {"key": key.pk, "profile": request.profile.pk},
            LINK_TTL,
        )
        separator = "&" if "?" in key.link_return_url else "?"
        query = urlencode({"code": code, "state": state})
        return HttpResponseRedirect(f"{key.link_return_url}{separator}{query}")
    return render(
        request,
        "organization/api-link.html",
        {"key": key, "state": state, "title": _("Link your account")},
    )


@csrf_exempt
@require_POST
def link_exchange(request):
    key = OrganizationApiKey.from_request(request)
    if key is None or not key.can_link_accounts:
        return fail(401, "bad_key")
    if over_rate(key):
        return fail(429, "slow_down")
    body = body_of(request) or {}
    code = body.get("code") if isinstance(body.get("code"), str) else ""
    data = cache.get(f"orglink:{code}") if code else None
    # cache.add is atomic, so of two simultaneous exchanges only one wins.
    if (
        not data
        or data["key"] != key.pk
        or not cache.add(f"orglink-used:{code}", 1, LINK_TTL)
    ):
        return fail(400, "bad_code")
    cache.delete(f"orglink:{code}")
    profile = Profile.objects.select_related("user").get(pk=data["profile"])
    touch(key)
    return JsonResponse({"username": profile.user.username, "id": profile.pk})
