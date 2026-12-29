"""Short-lived, best-effort editor runs owned by the single bridge process."""

import logging
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic

from django.conf import settings

logger = logging.getLogger("judge.bridge")


@dataclass
class Run:
    id: str
    user: int
    problem: str
    request: dict
    deadline: float
    stopping: bool = False
    sent: bool = False

    def supports(self, judge):
        return getattr(judge, "invocation_protocol", 0) == 1 and judge.can_judge(
            self.problem, self.request["language"], None
        )


def public_result(result):
    """Never return a worker packet wholesale or retain arbitrary binary data."""
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        return {"status": "INTERNAL_ERROR"}
    output = {"status": result["status"][:40]}
    for key in ("stdout", "stderr", "compile_error"):
        if isinstance(result.get(key), str):
            output[key] = result[key][:65536]
    for key in ("time", "memory", "returncode"):
        value = result.get(key)
        if type(value) in (float, int) and abs(value) < 2**53:
            output[key] = value
    return output


class InvocationQueue:
    """Shares the scheduler lock and working flag, but never retries a run."""

    def __init__(self, pool):
        self.pool = pool
        self.pending = OrderedDict()
        self.active = {}  # judge -> Run
        self.users = {}  # user -> outstanding Run, including cancellation
        self.results = OrderedDict()

    def _limit(self):
        # Small installations can lend one idle worker.
        return max(1, len(self.pool.judges) * settings.INVOCATION_JUDGE_PERCENT // 100)

    def _finish(self, run, result):
        del self.users[run.user]
        if run.stopping:
            result = {"status": "CANCELLED"}
        self.results[run.id] = (run.user, run.problem, monotonic() + 90, result)
        if len(self.results) > 256:
            self.results.popitem(last=False)
        logger.info("Editor run user=%s status=%s", run.user, result["status"])

    def _expire(self):
        now = monotonic()
        while self.results and next(iter(self.results.values()))[2] <= now:
            self.results.popitem(last=False)
        while self.pending and next(iter(self.pending.values())).deadline <= now:
            _, run = self.pending.popitem(last=False)
            self._finish(run, {"status": "EXPIRED"})

    def enqueue(self, identity, user, problem, request):
        with self.pool.lock:
            self._expire()
            if user in self.users:
                return {"status": "ALREADY_RUNNING"}
            if len(self.pending) >= settings.INVOCATION_QUEUE_SIZE:
                return {"status": "BUSY"}
            run = Run(identity, user, problem, request, monotonic() + 15)
            if not any(run.supports(j) for j in self.pool.judges):
                return {"status": "UNAVAILABLE"}
            self.users[user] = self.pending[identity] = run
        self.pump()
        return {"status": "QUEUED", "id": identity}

    def reserve(self, judge):
        """Called under the scheduler lock only after all ordinary tiers."""
        if not self.pending or len(self.active) >= self._limit():
            return None
        self._expire()
        run = next((r for r in self.pending.values() if r.supports(judge)), None)
        if run:
            del self.pending[run.id]
            self.active[judge] = run
            judge._working = True
            # Compilation (20s), execution (9s) and a transport grace period.
            run.deadline = monotonic() + 40
        return run

    def dispatch(self, judge, run):
        try:
            judge.send(
                {
                    "name": "custom-invocation-request",
                    "request-id": run.id,
                    "request": run.request,
                }
            )
            with self.pool.lock:
                if self.active.get(judge) is not run:
                    return
                run.sent = True
                stopping = run.stopping
            if stopping:
                self._terminate(judge, run)
        except Exception:
            logger.exception("Could not start editor run on %s", judge.name)
            self.pool._fail_judge(judge)

    def _terminate(self, judge, run):
        try:
            judge.send({"name": "terminate-custom-invocation", "request-id": run.id})
        except Exception:
            self.pool._fail_judge(judge)

    def lookup(self, identity, user, problem, cancel=False):
        with self.pool.lock:
            self._expire()
            completed = self.results.get(identity)
            if completed and completed[:2] == (user, problem):
                return completed[3]
            run = self.users.get(user)
            if not run or (run.id, run.problem) != (identity, problem):
                return {"status": "NOT_FOUND"}
            if identity in self.pending:
                if not cancel:
                    return {"status": "QUEUED"}
                del self.pending[identity]
                self._finish(run, {"status": "CANCELLED"})
                return {"status": "CANCELLED"}
            if not cancel or run.stopping:
                return {"status": "STOPPING" if run.stopping else "RUNNING"}
            run.stopping = True
            judge = next(j for j, r in self.active.items() if r is run)
            sent = run.sent
        if sent:
            self._terminate(judge, run)
        return {"status": "STOPPING"}

    def complete(self, judge, packet):
        with self.pool.lock:
            run = self.active.get(judge)
            if not run or packet.get("request-id") != run.id:
                return
            del self.active[judge]
            judge._working = False
            self._finish(run, public_result(packet.get("result")))
        self.pool._handle_free_judge(judge)
        self.pump()

    def disconnected(self, judge):
        run = self.active.pop(judge, None)
        if run:
            judge._working = False
            self._finish(run, {"status": "DISCONNECTED"})

    def pump(self):
        with self.pool.lock:
            if not self.pending or len(self.active) >= self._limit():
                return
            idle = sorted(
                (j for j in self.pool.judges if not j.working), key=lambda j: j.load
            )
        for judge in idle:
            self.pool._handle_free_judge(judge)

    def sweep(self):
        with self.pool.lock:
            self._expire()
            stuck = [
                (j, r) for j, r in self.active.items() if r.deadline <= monotonic()
            ]
        for judge, run in stuck:
            with self.pool.lock:
                if self.active.get(judge) is not run:
                    continue
                self.pool._remove_judge_locked(judge)
            judge.disconnect(force=True)
        self.pump()
