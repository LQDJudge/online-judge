import logging
from collections import namedtuple
from dataclasses import dataclass, replace
from operator import attrgetter
from threading import RLock

from django import db
from django.utils import timezone

from judge.bridge.invocations import InvocationQueue, Run
from judge.bridge.jobs import StatisticsItem, SubmissionItem, ValidateItem
from judge.bridge.utils import VanishedSubmission
from judge.bridge.validation import pending_validations, reset_validation

try:
    from llist import dllist
except ImportError:
    from pyllist import dllist

logger = logging.getLogger("judge.bridge")

PriorityMarker = namedtuple("PriorityMarker", "priority")
# Priorities 0, 1, 2 are user-initiated (official contest, private contest,
# default). Priorities 3, 4 are admin-initiated rejudges. User-tier entries
# are subject to the per-user "at most one judging at a time" cap; admin-tier
# entries bypass the cap.
USER_TIER_THRESHOLD = 3


@dataclass
class Assignment:
    job: SubmissionItem | ValidateItem | StatisticsItem
    priority: int
    cancelled: bool = False


class JudgeList:
    """Own each job from admission to completion, including worker replacement.

    Queue and assignment changes are atomic under lock. Eligibility checks
    that touch the database and all socket operations run outside the lock.
    """

    priorities = 5

    def __init__(self):
        self.queue = dllist()
        self.priority = [
            self.queue.append(PriorityMarker(i)) for i in range(self.priorities)
        ]
        self.judges = set()
        self.node_map = {}
        self.submission_map = {}
        # sub_id -> (user_id, is_user_tier). Populated on every dispatch,
        # cleared on every completion.
        self.submission_users = {}
        # user_ids with a currently-judging user-tier submission. A user
        # appears here at most once.
        self.running_users = set()
        self.validate_map = {}
        self._assignments = {}
        # Interrupted jobs remain visible in the queue while their partial
        # case results are cleared outside the scheduler lock.
        self._resetting = set()
        self._failed_resets = []
        self.lock = RLock()
        self.invocations = InvocationQueue(self)

    @staticmethod
    def _is_user_tier(priority, user_id):
        return priority < USER_TIER_THRESHOLD and user_id is not None

    def _mark_dispatched(self, sub_id, user_id, is_user_tier):
        self.submission_users[sub_id] = (user_id, is_user_tier)
        if is_user_tier:
            self.running_users.add(user_id)

    def _mark_finished(self, sub_id):
        info = self.submission_users.pop(sub_id, None)
        if info is None:
            return
        user_id, is_user_tier = info
        if is_user_tier:
            self.running_users.discard(user_id)

    def _owners(self, item):
        return (
            self.submission_map
            if isinstance(item, SubmissionItem)
            else self.validate_map
        )

    def _capped(self, item):
        return (
            isinstance(item, SubmissionItem)
            and item.is_user_tier
            and item.user_id in self.running_users
        )

    def _enqueue(self, item, priority):
        self.node_map[item.id] = self.queue.insert(item, self.priority[priority])

    def _reserve(self, judge, item, priority):
        # Keep ownership and the full job together until completion or disconnect.
        self._assignments[judge] = Assignment(item, priority)
        self._owners(item)[item.id] = judge
        if isinstance(item, SubmissionItem):
            self._mark_dispatched(item.id, item.user_id, item.is_user_tier)
            judge._working = item.id
        else:
            judge._working = True
            judge._validating = item.id
            judge._validating_problem = item.problem_id

    def _release(self, judge):
        assignment = self._assignments.pop(judge)
        item = assignment.job
        owners = self._owners(item)
        owned = owners.get(item.id) is judge
        if owned:
            del owners[item.id]
            if isinstance(item, SubmissionItem):
                self._mark_finished(item.id)
        retry = owned and not assignment.cancelled
        judge._working = False
        judge._validating = None
        judge._validating_problem = None
        return item if retry else None, assignment.priority

    def _schedule(self, item, priority):
        with self.lock:
            if item.id in self._owners(item) or item.id in self.node_map:
                return
            if self._capped(item):
                self._enqueue(item, min(priority + 1, self.priorities - 1))
                return
            candidates = (
                j
                for j in self.judges
                if not j.working and j not in self._assignments and item.supports(j)
            )
            judge = min(candidates, key=attrgetter("load"), default=None)
            if judge is None:
                self._enqueue(item, priority)
                return
            self._reserve(judge, item, priority)
        if not self._dispatch(judge, item):
            self._handle_free_judge(judge)

    def judge(self, id, problem, language, source, judge_id, priority, user_id=None):
        item = SubmissionItem(
            id,
            problem,
            language,
            source,
            judge_id,
            user_id,
            self._is_user_tier(priority, user_id),
        )
        self._schedule(item, priority)

    def validate(self, validate_id, problem_id):
        self._schedule(ValidateItem(validate_id, problem_id), self.priorities - 1)
        return True

    def extract_statistics(self, identity, problem_id, request, protocol=1):
        self._schedule(
            StatisticsItem(identity, problem_id, protocol, request), self.priorities - 1
        )
        return True

    def _reserve_free_judge_work(self, judge):
        with self.lock:
            if judge not in self.judges or judge.working or judge in self._assignments:
                return None
            tier = 0
            node = self.queue.first
            while node is not None:
                next_node = node.next
                item = node.value
                if isinstance(item, PriorityMarker):
                    tier = item.priority + 1
                elif self._capped(item):
                    # Push a second user submission down one tier at a time.
                    if tier < self.priorities - 1:
                        self.queue.remove(node)
                        self._enqueue(item, tier + 1)
                elif item.id not in self._resetting and item.supports(judge):
                    self.queue.remove(node)
                    del self.node_map[item.id]
                    self._reserve(judge, item, tier)
                    return item
                node = next_node
            return self.invocations.reserve(judge)

    def _dispatch(self, judge, item):
        """Perform socket I/O outside the scheduler lock."""
        try:
            logger.info("Dispatching %s to %s", item.id, judge.name)
            item.dispatch(judge)
        except VanishedSubmission:
            with self.lock:
                if self._owns(judge, item):
                    self._release(judge)
            return False
        except Exception:
            logger.exception("Failed to dispatch %s to %s", item.id, judge.name)
            self._fail_judge(judge)
        return True

    def _owns(self, judge, item):
        assignment = self._assignments.get(judge)
        return assignment is not None and assignment.job is item

    def _handle_free_judge(self, judge):
        while (item := self._reserve_free_judge_work(judge)) is not None:
            if isinstance(item, Run):
                self.invocations.dispatch(judge, item)
                return
            if isinstance(item, ValidateItem):
                # A judge may reconnect between sweeps. Never do DB I/O under
                # the scheduler lock or use a reservation lost during that I/O.
                try:
                    db.close_old_connections()
                    valid = pending_validations({item.id: item}, timezone.now())
                except db.DatabaseError:
                    logger.exception("Could not verify queued validation")
                    with self.lock:
                        if self._owns(judge, item):
                            _, priority = self._release(judge)
                            self._enqueue(item, priority)
                    return
                with self.lock:
                    if not self._owns(judge, item):
                        return
                    if not valid:
                        self._release(judge)
                        continue
            if self._dispatch(judge, item):
                return

    def _remove_judge_locked(self, judge):
        self.judges.discard(judge)
        self.invocations.disconnected(judge)
        if judge not in self._assignments:
            return None
        item, priority = self._release(judge)
        if item is None:
            return None
        if isinstance(item, ValidateItem):
            item = replace(item, retry_at=timezone.now())
            self._resetting.add(item.id)
        self._enqueue(item, priority)
        logger.info("Requeued %s from disconnected judge %s", item.id, judge.name)
        return item

    def _resume(self, item):
        if item is None:
            return
        if isinstance(item, ValidateItem):
            try:
                db.close_old_connections()
                pending = reset_validation(item.id)
            except db.DatabaseError:
                logger.exception(
                    "Could not reset validation %s, retrying next sweep", item.id
                )
                with self.lock:
                    self._failed_resets.append(item)
                return
            with self.lock:
                self._resetting.discard(item.id)
                if not pending:
                    self.queue.remove(self.node_map.pop(item.id))
                    return

        with self.lock:
            available = sorted(
                (j for j in self.judges if not j.working and item.supports(j)),
                key=attrgetter("load"),
            )
        for judge in available:
            with self.lock:
                if item.id not in self.node_map:
                    break
            self._handle_free_judge(judge)

    def remove(self, judge):
        with self.lock:
            item = self._remove_judge_locked(judge)
        self._resume(item)

    def _fail_judge(self, judge):
        self.remove(judge)
        try:
            judge.disconnect(force=True)
        except Exception:
            logger.exception("Failed to disconnect failed judge %s", judge.name)

    def register(self, judge):
        # A new connection can arrive before the old socket reports its EOF.
        with self.lock:
            stale = [j for j in self.judges if j.name == judge.name]
            retries = [(j, self._remove_judge_locked(j)) for j in stale]
            self.judges.add(judge)
        for current, item in retries:
            try:
                current.disconnect(force=True)
            except Exception:
                logger.exception("Failed to disconnect stale judge %s", current.name)
            self._resume(item)
        self._handle_free_judge(judge)

    def disconnect(self, judge_id, force=False):
        with self.lock:
            judges = [judge for judge in self.judges if judge.name == judge_id]
        for judge in judges:
            try:
                judge.disconnect(force=force)
            except Exception:
                logger.exception("Failed to disconnect judge %s", judge.name)
                self._fail_judge(judge)

    def update_problems(self, judge):
        self._handle_free_judge(judge)

    def broadcast_update_problems(self):
        """Tell all connected judges to rescan their problem list."""
        with self.lock:
            judges = list(self.judges)
        for judge in judges:
            try:
                judge.send({"name": "update-problems"})
            except Exception:
                logger.exception("Failed to send update-problems to %s", judge.name)
                self._fail_judge(judge)

    def __iter__(self):
        return iter(self.judges)

    def _finish(self, judge, identity, submission):
        with self.lock:
            assignment = self._assignments.get(judge)
            if (
                not assignment
                or assignment.job.id != identity
                or isinstance(assignment.job, SubmissionItem) != submission
            ):
                logger.warning(
                    "Ignoring stale completion for %s from %s", identity, judge.name
                )
                return
            self._release(judge)
        self._handle_free_judge(judge)

    def on_judge_free(self, judge, submission):
        self._finish(judge, submission, submission=True)

    def on_judge_free_validation(self, judge, validate_id):
        self._finish(judge, validate_id, submission=False)

    def abort(self, submission):
        with self.lock:
            logger.info("Abort request: %d", submission)
            judge = self.submission_map.get(submission)
            if judge is None:
                node = self.node_map.get(submission)
                if node is not None and isinstance(node.value, SubmissionItem):
                    self.queue.remove(node)
                    del self.node_map[submission]
                return False

            del self.submission_map[submission]
            self._mark_finished(submission)
        try:
            judge.abort()
        except Exception:
            logger.exception(
                "Failed to abort submission %d on %s", submission, judge.name
            )
            self._fail_judge(judge)
        return False

    def prune_validations(self):
        with self.lock:
            failed, self._failed_resets = self._failed_resets, []
        for item in failed:
            self._resume(item)

        # Never hold the scheduler lock across database I/O. Statistics jobs
        # share this queue but use separate leases, not ProblemValidation rows.
        with self.lock:
            now = timezone.now()
            queued = {
                key: node.value
                for key, node in self.node_map.items()
                if isinstance(node.value, ValidateItem) and key not in self._resetting
            }
        if not queued:
            return
        eligible = pending_validations(queued, now)
        with self.lock:
            for key in queued.keys() - eligible:
                node = self.node_map.get(key)
                # A dispatch or requeue may have replaced the snapshot.
                if node is not None and node.value is queued[key]:
                    self.queue.remove(node)
                    del self.node_map[key]

    def cancel_statistics(self, identities):
        """Drop queued work and ask reserved judges to stop without freeing early."""
        active = []
        with self.lock:
            for identity in identities:
                node = self.node_map.get(identity)
                if node is not None and isinstance(node.value, StatisticsItem):
                    self.queue.remove(node)
                    del self.node_map[identity]
                judge = self.validate_map.get(identity)
                if judge is not None and isinstance(
                    self._assignments[judge].job, StatisticsItem
                ):
                    self._assignments[judge].cancelled = True
                    active.append((judge, identity))
        for judge, identity in active:
            try:
                judge.send(
                    {"name": "terminate-test-statistics", "request-id": identity}
                )
            except Exception:
                logger.warning("Could not cancel test statistics on %s", judge.name)

    def check_priority(self, priority):
        return 0 <= priority < self.priorities

    @staticmethod
    def _source_length(source):
        if source is None:
            return 0
        return len(source)

    @staticmethod
    def _source_bytes(source):
        if source is None:
            return 0
        if isinstance(source, bytes):
            return len(source)
        return len(str(source).encode("utf-8"))

    @staticmethod
    def _judge_name(judge):
        return getattr(judge, "name", None)

    @staticmethod
    def _judge_current_submission(judge):
        try:
            return judge.get_current_submission()
        except Exception:
            return getattr(judge, "_working", None) or None

    def _submission_status_entry(self, item, judge=None):
        return {
            "submission-id": item.id,
            "judge": self._judge_name(judge),
            "problem": item.problem_id,
            "language": item.language,
            "judge-id": item.judge_id,
            "user-id": item.user_id,
            "user-tier": item.is_user_tier,
            "source-length": self._source_length(item.source),
            "source-bytes": self._source_bytes(item.source),
        }

    def _validation_status_entry(self, item, judge=None):
        return {
            "validate-id": item.id,
            "judge": self._judge_name(judge),
            "problem-id": item.problem_id,
        }

    def _judge_status_entry(self, judge, include_problems):
        executors = getattr(judge, "executors", {})
        executor_keys = list(
            executors.keys() if hasattr(executors, "keys") else executors
        )
        problems = sorted(getattr(judge, "problems", ()))
        entry = {
            "name": self._judge_name(judge),
            "working": bool(getattr(judge, "working", False)),
            "current-submission": self._judge_current_submission(judge),
            "current-validation": getattr(judge, "_validating", None),
            "current-validation-problem": getattr(judge, "_validating_problem", None),
            "load": getattr(judge, "load", None),
            "latency": getattr(judge, "latency", None),
            "problem-count": len(problems),
            "executor-count": len(executor_keys),
            "executors": sorted(executor_keys),
            "address": getattr(judge, "judge_address", None),
            "client-address": getattr(judge, "client_address", None),
        }
        if include_problems:
            entry["problems"] = problems
        return entry

    def _queue_status_entries(self):
        entries = []
        current_tier = 0
        node = self.queue.first
        while node is not None:
            value = node.value
            if isinstance(value, PriorityMarker):
                current_tier = value.priority + 1
            elif isinstance(value, SubmissionItem):
                entry = self._submission_status_entry(value)
                entry.update({"type": "submission", "priority": current_tier})
                entries.append(entry)
            else:
                entry = self._validation_status_entry(value)
                entry.update({"type": "validation", "priority": current_tier})
                entries.append(entry)
            node = node.next
        return entries

    def status(self, detail=False, include_problems=False):
        with self.lock:
            queued_submissions = 0
            queued_validations = 0
            node = self.queue.first
            while node is not None:
                value = node.value
                if isinstance(value, SubmissionItem):
                    queued_submissions += 1
                elif not isinstance(value, PriorityMarker):
                    queued_validations += 1
                node = node.next

            status = {
                "judges": len(self.judges),
                "queued-submissions": queued_submissions,
                "active-submissions": len(self.submission_map),
                "queued-validations": queued_validations,
                "active-validations": len(self.validate_map),
            }
            if detail or self.invocations.pending or self.invocations.active:
                status.update(
                    {
                        "queued-runs": len(self.invocations.pending),
                        "active-runs": len(self.invocations.active),
                    }
                )
            if not detail:
                return status

            status.update(
                {
                    "judges-detail": [
                        self._judge_status_entry(judge, include_problems)
                        for judge in sorted(self.judges, key=attrgetter("name"))
                    ],
                    "queue": self._queue_status_entries(),
                    "active-submissions-detail": [
                        self._submission_status_entry(
                            self._assignments[judge].job, judge
                        )
                        for id, judge in sorted(self.submission_map.items())
                    ],
                    "active-validations-detail": [
                        self._validation_status_entry(
                            self._assignments[judge].job, judge
                        )
                        for validate_id, judge in sorted(
                            self.validate_map.items(), key=lambda item: str(item[0])
                        )
                    ],
                    "running-users": sorted(self.running_users),
                    "node-map-size": len(self.node_map),
                    "submission-map-size": len(self.submission_map),
                    "validate-map-size": len(self.validate_map),
                }
            )
            return status
