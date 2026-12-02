"""Bounded access to author-only review findings and their shared discussion."""

import json

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext as _

from agent.models import AgentDraft
from agent.search import int_arg
from judge.models import Comment, Organization, Problem, ProblemReviewRun


def excerpt(value, offset=0, budget=2000):
    """Bound escaped JSON text, with offsets for retrieving the complete value."""
    value = str(value or "")
    candidate = value[offset : offset + budget]
    while len(json.dumps(candidate)) > budget:
        candidate = candidate[: max(0, len(candidate) * 3 // 4)]
    end = offset + len(candidate)
    return {
        "text": candidate,
        "offset": offset,
        "next_offset": end if end < len(value) else None,
        "total_characters": len(value),
    }


def read_problem_review(run, args):
    drafts = AgentDraft.objects.filter(goal__owner_id=run.goal.owner_id, kind="problem")
    scope = Q(authors__user_id=run.goal.owner_id)
    if run.purpose == "public_authoring":
        scope &= Q(id__in=drafts.filter(goal_id=run.goal_id).values("object_id"))
    problem_id = (
        Problem.objects.filter(scope, code=args.get("code"))
        .exclude(
            organizations__in=Organization.objects.exclude(
                member=run.goal.owner.profile
            )
        )
        .values_list("id", flat=True)
        .first()
    )
    if problem_id is None:
        raise Problem.DoesNotExist
    reviews = ProblemReviewRun.objects.filter(problem_id=problem_id)
    review_id = args.get("review_id")
    selected = (
        reviews.get(id=int_arg(args, "review_id", 0, 1, 2147483647))
        if review_id is not None
        else reviews.order_by("-started_at", "-id").first()
    )
    url = reverse("problem_review_dashboard", args=[args.get("code")])
    result = {"code": args.get("code"), "url": url, "read_only": True, "review": None}
    if selected is None:
        return result
    result["review_id"] = selected.id
    result["review"] = {
        "id": selected.id,
        "status": selected.status,
        "input_hash": selected.input_hash,
        "started_at": selected.started_at.isoformat(),
        "finished_at": (
            selected.finished_at.isoformat() if selected.finished_at else None
        ),
        "superseded_by": selected.superseded_by_id,
    }
    part = args.get("part", "overview")
    offset = int_arg(args, "offset", 0, 0, 1000000)
    if part == "summary":
        result["summary"] = excerpt(selected.summary_report, offset, 8000)
        return result
    if part == "check":
        check = selected.check_results.get(check_id=args.get("check_id"))
        result["check"] = {
            "check_id": check.check_id,
            "status": check.status,
            "reason": excerpt(check.reason),
        }
        field = args.get("field", "details")
        if field not in ("details", "reason"):
            raise ValueError(_("Invalid tool request"))
        content = (
            check.reason
            if field == "reason"
            else json.dumps(check.details_json, ensure_ascii=False)
        )
        result[field] = excerpt(content, offset, 8000)
        return result
    anchor = reviews.order_by("started_at", "id").values_list("id", flat=True).first()
    comments = Comment.objects.filter(
        content_type=ContentType.objects.get_for_model(ProblemReviewRun),
        object_id=anchor,
        hidden=False,
    )
    if part == "comment":
        comment = comments.values(
            "id", "parent_id", "author__user__username", "time", "body"
        ).get(id=int_arg(args, "comment_id", 0, 1, 2147483647))
        result["comment"] = {
            "id": comment["id"],
            "parent_id": comment["parent_id"],
            "author": comment["author__user__username"],
            "posted_at": comment["time"].isoformat(),
            "body": excerpt(comment["body"], offset, 8000),
        }
        return result
    if part not in ("overview", "comments"):
        raise ValueError(_("Invalid tool request"))
    limit = int_arg(args, "limit", 5, 1, 10)
    page = list(
        comments.order_by("time", "id").values(
            "id", "parent_id", "author__user__username", "time", "body"
        )[offset : offset + limit + 1]
    )
    result.update(
        comment_anchor_id=anchor,
        comment_offset=offset,
        next_comment_offset=offset + limit if len(page) > limit else None,
        comments=[
            {
                "id": item["id"],
                "parent_id": item["parent_id"],
                "author": item["author__user__username"],
                "posted_at": item["time"].isoformat(),
                "body": excerpt(item["body"], budget=1000),
            }
            for item in page[:limit]
        ],
    )
    if part == "overview":
        result["summary"] = excerpt(selected.summary_report, budget=8000)
        result["history"] = list(
            reviews.order_by("-started_at", "-id").values(
                "id", "status", "input_hash", "superseded_by_id"
            )[:10]
        )
        result["checks"] = [
            {
                "check_id": item["check_id"],
                "status": item["status"],
                "reason": excerpt(item["reason"], budget=500),
            }
            for item in selected.check_results.values("check_id", "status", "reason")[
                :20
            ]
        ]
    return result
