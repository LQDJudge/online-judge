from unittest import TestCase
from unittest.mock import Mock, call, patch

import deploy


def fleet(*names):
    return {
        "judges-detail": [
            {
                "name": name,
                "executor-count": 68,
                "problem-count": 100,
                "latency": 0.01,
                "current-validation": None,
            }
            for name in names
        ]
    }


class JudgeRolloutTests(TestCase):
    def setUp(self):
        self.names = ["judge1", "judge2", "judge10"]
        self.online = fleet(*self.names)
        self.hooks = Mock()
        for name in ("status", "run", "read", "inspect"):
            mock = getattr(self.hooks, name)
            patcher = patch.object(deploy, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.hooks.read.side_effect = [f"new-{name}" for name in self.names]
        self.hooks.inspect.side_effect = self.inspect

    @staticmethod
    def inspect(container, field):
        if field == "Id":
            return "old-" + container
        if field == "Name":
            return "/" + container.removeprefix("old-")
        return "running" if container.startswith("new-") else "exited"

    @patch("deploy.time.sleep")
    def test_waits_for_fresh_heartbeat_between_judges(self, sleep):
        states = []
        for name in self.names:
            reconnecting = fleet(*self.names)
            for judge in reconnecting["judges-detail"]:
                if judge["name"] == name:
                    judge["latency"] = None
            others = fleet(*(n for n in self.names if n != name))
            states.extend([self.online, others, reconnecting, self.online])
        self.hooks.status.side_effect = states
        deploy.roll_judges("abc123", self.names)
        self.assertEqual(sleep.call_count, len(self.names))
        actions = [
            c.args
            for c in self.hooks.run.call_args_list
            if c.args[0] in ("docker stop -t 25", "docker start")
        ]
        self.assertEqual(
            actions,
            [
                action
                for name in self.names
                for action in [
                    ("docker stop -t 25", "old-" + name),
                    ("docker start", "new-" + name),
                ]
            ],
        )

    def test_failed_replacement_restores_previous_judge_and_stops(self):
        self.hooks.status.side_effect = [
            self.online,
            fleet("judge2", "judge10"),
            TimeoutError(),
            self.online,
        ]
        with self.assertRaises(TimeoutError):
            deploy.roll_judges("abc123", self.names)
        self.hooks.run.assert_has_calls(
            [call("docker rm -f", "new-judge1"), call("docker start", "old-judge1")]
        )
        self.assertEqual(self.hooks.read.call_count, 1)

    def test_does_not_stop_when_capacity_drops_or_validation_is_active(self):
        self.online["judges-detail"][0]["current-validation"] = "test"
        self.hooks.status.side_effect = [self.online, fleet("judge1")]
        self.assertFalse(deploy.can_stop("judge1", set(self.names)))
        with self.assertRaises(RuntimeError):
            deploy.can_stop("judge1", set(self.names))
