import logging
import signal
import threading
from functools import partial

from django import db
from django.conf import settings

from judge.bridge.django_handler import DjangoHandler
from judge.bridge.judge_handler import JudgeHandler, _synchronize_terminal_failure
from judge.bridge.judge_list import JudgeList
from judge.bridge.server import Server
from judge.bridge.validation import fail_interrupted_validations
from judge.models import Judge, Submission

logger = logging.getLogger("judge.bridge")


def reset_judges():
    Judge.objects.update(online=False, ping=None, load=None)


def judge_daemon():
    reset_judges()
    interrupted = fail_interrupted_validations()
    if interrupted:
        logger.warning("Interrupted %d validations on bridge restart", interrupted)
    interrupted_submission_ids = list(
        Submission.objects.filter(
            status__in=Submission.IN_PROGRESS_GRADING_STATUS
        ).values_list("id", flat=True)
    )
    Submission.objects.filter(id__in=interrupted_submission_ids).update(
        status="IE", result="IE", error=None
    )
    for submission_id in interrupted_submission_ids:
        _synchronize_terminal_failure(submission_id)
    judges = JudgeList()

    judge_server = Server(
        settings.BRIDGED_JUDGE_ADDRESS, partial(JudgeHandler, judges=judges)
    )
    django_server = Server(
        settings.BRIDGED_DJANGO_ADDRESS, partial(DjangoHandler, judges=judges)
    )

    django_thread = threading.Thread(
        target=django_server.serve_forever, name="django-server", daemon=True
    )
    judge_thread = threading.Thread(
        target=judge_server.serve_forever, name="judge-server", daemon=True
    )
    django_thread.start()
    judge_thread.start()

    stop = threading.Event()

    def signal_handler(signum, _):
        logger.info("Exiting due to %s", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGQUIT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        ticks = 0
        while not stop.wait(1):
            try:
                judges.invocations.sweep()
            except Exception:
                logger.exception("Could not sweep editor runs")
            ticks += 1
            if ticks % 30:
                continue
            try:
                db.close_old_connections()
                judges.prune_validations()
            except Exception:
                # The next sweep retries failed database operations.
                logger.exception("Failed to reconcile queued validations")
    finally:
        django_server.shutdown()
        judge_server.shutdown()
        django_thread.join(timeout=10)
        judge_thread.join(timeout=10)
