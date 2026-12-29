import logging
import math
import re

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters

from judge import invocation
from judge.models import Problem
from judge.utils.ratelimit import RateLimitUnavailable, ratelimit
from judge.views.problem import editor_policy

logger = logging.getLogger("judge.user")


def limited(seconds):
    response = JsonResponse({"status": "RATE_LIMITED"}, status=429)
    response["Retry-After"] = str(max(1, math.ceil(seconds)))
    return response


def start(request, code):
    profile = request.profile
    with transaction.atomic():
        if profile.lock_current_contest_id() != profile.current_contest_id:
            raise PermissionDenied
        problem = get_object_or_404(Problem, code=code)
        if not problem.is_accessible_by(request.user):
            raise PermissionDenied
        policy = editor_policy(request, problem)
        if not policy["can_run"]:
            return JsonResponse({"status": "DISABLED"}, status=403)
        if policy["next_valid_submit_time"]:
            return limited(
                (policy["next_valid_submit_time"] - timezone.now()).total_seconds()
            )
        key = request.POST.get("language")
        language = problem.usable_languages.filter(key=key).first()
        if not language or language.key != key:
            return JsonResponse({"status": "UNAVAILABLE"}, status=400)
        if language.requires_upload:
            return JsonResponse({"status": "UNSUPPORTED"}, status=400)
        source = request.POST.get("source", "")
        stdin = request.POST.get("stdin", "")
        if (
            not source.strip()
            or len(source) > 65536
            or len(stdin.encode()) > invocation.MAX_INPUT
        ):
            return JsonResponse({"status": "INVALID_REQUEST"}, status=400)
        packet = invocation.run_packet(problem, profile, language, source, stdin)
    response = dispatch(request, packet)
    if response.status_code == 429:
        return limited(int(response["Retry-After"]))
    return response


@ratelimit(key="user", rate=settings.RL_EDITOR_RUN, fail_open=False)
def dispatch(request, packet):
    result = invocation.bridge(packet)
    status = {"QUEUED": 202, "ALREADY_RUNNING": 409}.get(result["status"], 503)
    logger.info(
        "Editor admission user=%s status=%s", request.profile.pk, result["status"]
    )
    return JsonResponse(result, status=status)


def request_bucket(request):
    # Repeated start attempts must not exhaust the budget for checking or stopping a run.
    kind = "start" if request.POST.get("action") == "start" else "control"
    return f"{request.user.pk}:{kind}"


@sensitive_post_parameters("source", "stdin")
@login_required
@require_POST
@never_cache
@ratelimit(key=request_bucket, rate="180/m")
def editor_run(request, problem):
    action = request.POST.get("action")
    try:
        if action == "start":
            return start(request, problem)
        identity = request.POST.get("id", "")
        if action not in ("status", "cancel") or not re.fullmatch(
            "[0-9a-f]{32}", identity
        ):
            return JsonResponse({"status": "INVALID_REQUEST"}, status=400)
        # Owners can still stop or read their own run after a contest ends.
        result = invocation.bridge(
            {
                "name": "editor-run",
                "action": action,
                "request-id": identity,
                "problem-id": problem,
                "user-id": request.profile.pk,
            }
        )
        return JsonResponse(
            result, status=404 if result["status"] == "NOT_FOUND" else 200
        )
    except (OSError, ValueError, RateLimitUnavailable):
        logger.warning("Editor run service unavailable", exc_info=True)
        return JsonResponse({"status": "UNAVAILABLE"}, status=503)
