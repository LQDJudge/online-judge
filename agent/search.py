"""Bounded problem discovery shared by the UI API and run-scoped Pi tools."""

import math

from django.conf import settings
from django.db.models import Case, Count, IntegerField, Max, Min, Q, When
from django.utils.translation import gettext as _

from judge.ml.semantic_search import (
    SemanticSearchUnavailable,
    search_problems as semantic_problem_search,
    similar_problems,
)
from agent.models import AgentDraft
from judge.models import Problem


def string_arg(args, name, maximum=200):
    value = args.get(name, "")
    if not isinstance(value, str) or len(value.encode()) > maximum:
        raise ValueError(_("Invalid search text"))
    return value.strip()


def int_arg(args, name, default, minimum, maximum):
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(_("Invalid search limit or offset"))
    try:
        value = int(value)
    except ValueError:
        raise ValueError(_("Invalid search limit or offset"))
    if not minimum <= value <= maximum:
        raise ValueError(_("Invalid search limit or offset"))
    return value


def problem_scope(goal_id=None, owner_id=None):
    public = Q(is_public=True, is_organization_private=False)
    if owner_id is not None:
        public |= Q(authors__user_id=owner_id)
    if goal_id is not None:
        draft_ids = AgentDraft.objects.filter(goal_id=goal_id, kind="problem").values(
            "object_id"
        )
        public |= Q(id__in=draft_ids)
    return Problem.objects.filter(public)


def problem_records(ids):
    if not ids:
        return []
    problems = {problem.id: problem for problem in Problem.get_cached_instances(*ids)}
    Problem.prefetch_cache_types_name(*ids)
    return [
        {
            "id": problem.id,
            "code": problem.get_code(),
            "name": problem.get_name(),
            "url": problem.get_absolute_url(),
            "points": problem.get_points(),
            "group": problem.get_group_name(),
            "types": problem.get_types_name(),
            "is_public": problem.get_is_public(),
            "time_limit": problem.get_time_limit(),
            "memory_limit": problem.get_memory_limit(),
        }
        for problem_id in ids
        if (problem := problems.get(problem_id)) is not None
    ]


def public_problem_id_range():
    return problem_scope().aggregate(
        min_id=Min("id"), max_id=Max("id"), count=Count("id")
    )


def search_problems(args, goal_id=None, owner_id=None):
    query = string_arg(args, "query")
    code = string_arg(args, "code", 20)
    group, problem_type = string_arg(args, "group"), string_arg(args, "type")
    limit = int_arg(args, "limit", 20, 1, 50)
    offset = int_arg(args, "offset", 0, 0, 10000)
    problems = problem_scope(goal_id, owner_id)
    if "ids" in args:
        ids = args["ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 50:
            raise ValueError(_("Invalid search request"))
        ids = [int_arg({"id": value}, "id", 0, 1, 2147483647) for value in ids]
        problems = problems.filter(id__in=ids)
    if query:
        problems = problems.filter(Q(code__icontains=query) | Q(name__icontains=query))
    if code:
        problems = problems.filter(code=code)
    if group:
        problems = problems.filter(
            Q(group__name=group) | Q(group__full_name__iexact=group)
        )
    if problem_type:
        problems = problems.filter(
            Q(types__name=problem_type) | Q(types__full_name__iexact=problem_type)
        )
    bounds = {}
    for name, operator in (("min_points", "gte"), ("max_points", "lte")):
        if name not in args or args[name] == "":
            continue
        value = args[name]
        if isinstance(value, bool) or not isinstance(value, (str, float, int)):
            raise ValueError(_("Invalid point range"))
        try:
            value = float(value)
        except ValueError:
            raise ValueError(_("Invalid point range"))
        if not math.isfinite(value) or value < 0:
            raise ValueError(_("Invalid point range"))
        bounds[name] = value
        problems = problems.filter(**{"points__" + operator: value})
    if bounds.get("min_points", 0) > bounds.get("max_points", math.inf):
        raise ValueError(_("Invalid point range"))
    problems = (
        problems.annotate(
            exact=Case(When(code=query, then=0), default=1, output_field=IntegerField())
        )
        .order_by("exact", "code")
        .distinct()
    )
    ids = list(problems.values_list("id", flat=True)[offset : offset + limit + 1])
    return {
        "query": query,
        "limit": limit,
        "offset": offset,
        "has_more": len(ids) > limit,
        "results": problem_records(ids[:limit]),
    }


def semantic_search(args, goal_id=None, owner_id=None):
    query = string_arg(args, "query", 4000)
    code = string_arg(args, "similar_to", 20)
    limit = int_arg(args, "limit", 10, 1, 50)
    if bool(query) == bool(code):
        raise ValueError(_("Provide a query or a similar problem code, but not both"))
    if not getattr(settings, "USE_ML", False):
        raise SemanticSearchUnavailable(_("Semantic search is disabled"))
    if code:
        source_id = (
            problem_scope(goal_id, owner_id)
            .filter(code=code)
            .values_list("id", flat=True)
            .first()
        )
        if source_id is None:
            raise ValueError(_("Problem not found"))
        source = Problem.get_cached_instances(source_id)[0]
        results = similar_problems(source, limit=limit)
    else:
        results = semantic_problem_search(query, limit=limit)
    # Recheck current visibility even when the semantic service or its cache
    # contains stale results. Results are always public, including similarities
    # computed from a permitted private source draft.
    rows = list(
        problem_scope()
        .filter(code__in=[row["code"] for row in results])
        .values_list("code", "id")
    )
    id_map = dict(rows)
    scores = {row["code"]: row["score"] for row in results}
    ids = [id_map[row["code"]] for row in results if row["code"] in id_map][:limit]
    records = problem_records(ids)
    for record in records:
        record["score"] = scores[record["code"]]
    return {
        "available": True,
        "query": query,
        "similar_to": code,
        "limit": limit,
        "results": records,
    }
