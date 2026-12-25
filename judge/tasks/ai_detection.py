"""Manually requested, contest-scoped screening with no grading side effects."""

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


def _best_submissions(contest_id, problem_id, language):
    # Mirror the MOSS tab. Resolve points ties by newest ID and exclude pending work.
    rows = (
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
        .order_by("user_id", "-points", "-pk")
        .values_list("user_id", "pk", "language_id")
    )
    previous = None
    for user_id, pk, runtime in rows.iterator():
        if user_id != previous:
            yield pk, runtime
            previous = user_id


def _screen(contest_id, problem_id, language, states, templates, unsupported):
    from judge.ai_detector import predict

    selected = _best_submissions(contest_id, problem_id, language)
    while batch := list(islice(selected, 100)):
        sources = {}
        if not unsupported:
            sources = dict(
                SubmissionSource.objects.filter(
                    submission_id__in=[pk for pk, runtime in batch]
                ).values_list("submission_id", "source")
            )
        for pk, runtime in batch:
            decision, benchmark_probability = predict(
                states, sources.get(pk), language, templates.get((problem_id, runtime))
            )
            yield ContestAIResult(
                submission_id=pk,
                decision=decision,
                benchmark_probability=benchmark_probability,
            )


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
            for language in LANGUAGES:
                results.extend(
                    _screen(
                        contest_id,
                        problem,
                        language,
                        states,
                        templates,
                        problem in unsupported,
                    )
                )
                progress.did(1)

    # Only publish the complete report. A later rerun or deletion invalidates this job.
    with transaction.atomic():
        report = current.select_for_update().first()
        if not report:
            return 0
        report.results.all().delete()
        for result in results:
            result.report_id = report.pk
        ContestAIResult.objects.bulk_create(results, batch_size=500)
        report.completed_at = timezone.now()
        report.model_digest = digest
        report.save(update_fields=["completed_at", "model_digest"])
    return len(results)
