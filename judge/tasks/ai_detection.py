"""Manually requested, contest-scoped screening with no grading side effects."""

import json
from hashlib import sha256
from itertools import islice

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from judge.models import (
    ContestAIReport,
    ContestAIResult,
    ContestParticipation,
    LanguageTemplate,
    ProblemData,
    Submission,
    SubmissionSource,
)
from judge.utils.celery import Progress

__all__ = ("run_contest_ai_detection",)


def _submissions(contest_id, problem_id, language):
    return (
        Submission.objects.filter(
            contest_object_id=contest_id,
            contest__participation__contest_id=contest_id,
            contest__participation__virtual__in=(
                ContestParticipation.LIVE,
                ContestParticipation.SPECTATE,
            ),
            problem_id=problem_id,
            language__common_name=language,
            status="D",
        )
        .order_by("pk")
        .values_list("pk", "language_id")
        .iterator()
    )


def _input_digest(source, language, starter):
    from judge.ai_detector.evidence import normalized_inputs

    normalized = normalized_inputs(source, starter)
    if normalized is None:
        return ""
    # Bump the version when preprocessing, features or decision rules change.
    inputs = (1, language, *normalized)
    return sha256(json.dumps(inputs, ensure_ascii=False).encode()).hexdigest()


def _screen(contest_id, problem_id, language, states, templates, unsupported, scores):
    from judge.ai_detector import predict

    selected = _submissions(contest_id, problem_id, language)
    while batch := list(islice(selected, 100)):
        sources = {}
        if not unsupported:
            sources = dict(
                SubmissionSource.objects.filter(
                    submission_id__in=[pk for pk, runtime in batch]
                ).values_list("submission_id", "source")
            )
        for pk, runtime in batch:
            source = sources.get(pk)
            starter = templates.get((problem_id, runtime))
            key = _input_digest(source, language, starter)
            if not key:
                yield pk, key, ContestAIResult.Decision.INSUFFICIENT, None
                continue
            if key not in scores:
                scores[key] = predict(states, source, language, starter)
            yield pk, key, *scores[key]


@shared_task(bind=True)
def run_contest_ai_detection(self, contest_id, request_id):
    current = ContestAIReport.objects.filter(
        contest_id=contest_id, request_id=request_id
    )
    try:
        return _run_report(self, contest_id, current)
    finally:
        # Failed jobs must not appear to be in progress. Never clear a newer job.
        current.update(request_id=None)


def _run_report(task, contest_id, current):
    from judge.ai_detector import LANGUAGES, load_model

    report = current.select_related("contest").first()
    if not report or not settings.AI_DETECTOR_MODEL_PATH:
        return 0
    digest, states = load_model(settings.AI_DETECTOR_MODEL_PATH)
    problems = list(report.contest.problems.values_list("pk", flat=True).distinct())
    templates = {
        (p, lang): code
        for p, lang, code in LanguageTemplate.objects.filter(
            problem_id__in=problems
        ).values_list("problem_id", "language_id", "source")
    }
    unsupported = set(
        ProblemData.objects.filter(
            Q(use_ioi_signature=True) | Q(output_only=True) | Q(is_communication=True),
            problem_id__in=problems,
        ).values_list("problem_id", flat=True)
    )
    results = []
    with Progress(
        task, len(problems) * len(LANGUAGES), stage=_("Running AI detection")
    ) as progress:
        for problem in problems:
            if not current.exists():
                return 0
            scores = {}
            if report.model_digest == digest:
                previous = report.results.filter(
                    submission__problem_id=problem
                ).exclude(input_digest="")
                scores = {
                    key: (decision, probability)
                    for key, decision, probability in previous.values_list(
                        "input_digest", "decision", "benchmark_probability"
                    ).iterator()
                }
            for language in LANGUAGES:
                results.extend(
                    _screen(
                        contest_id,
                        problem,
                        language,
                        states,
                        templates,
                        problem in unsupported,
                        scores,
                    )
                )
                progress.did(1)

    # Only publish the complete report. A later rerun or deletion invalidates this job.
    with transaction.atomic():
        report = current.select_for_update().first()
        if not report:
            return 0
        report.results.all().delete()
        # Keep only compact tuples during the scan. Build ORM instances in batches.
        for start in range(0, len(results), 500):
            ContestAIResult.objects.bulk_create(
                [
                    ContestAIResult(
                        report_id=report.pk,
                        submission_id=pk,
                        input_digest=key,
                        decision=decision,
                        benchmark_probability=probability,
                    )
                    for pk, key, decision, probability in results[start : start + 500]
                ]
            )
        report.completed_at = timezone.now()
        report.model_digest = digest
        report.save(update_fields=["completed_at", "model_digest"])
    return len(results)
