import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from django.test import TestCase as DatabaseTestCase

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
        self.containers = dict.fromkeys(self.names, "running")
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
        deploy.roll_judges(
            "image", self.names, self.containers, {"completed": []}, Mock()
        )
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
            deploy.roll_judges(
                "image", self.names, self.containers, {"completed": []}, Mock()
            )
        self.hooks.run.assert_has_calls(
            [call("docker rm -f", "new-judge1"), call("docker start", "old-judge1")]
        )
        self.assertEqual(self.hooks.read.call_count, 1)

    @patch("deploy.time.sleep")
    def test_rolls_during_validation_without_waiting(self, sleep):
        self.online["judges-detail"][0]["current-validation"] = "test"
        self.hooks.status.side_effect = [
            self.online,
            fleet("judge2", "judge10"),
            self.online,
        ]
        deploy.replace("judge1", set(self.names), "always", "image")
        sleep.assert_not_called()
        self.hooks.run.assert_any_call("docker stop -t 25", "old-judge1")

    def test_does_not_stop_when_capacity_drops(self):
        self.hooks.status.return_value = fleet("judge1")
        with self.assertRaisesRegex(RuntimeError, "capacity dropped"):
            deploy.check_capacity(set(self.names))

    @patch("builtins.print")
    def test_bridge_reports_work_and_requires_all_queues_idle(self, output):
        counts = {
            "active-submissions": 0,
            "queued-submissions": 0,
            "active-validations": 0,
            "queued-validations": 0,
        }
        self.hooks.status.return_value = {**self.online, **counts}
        self.assertTrue(deploy.bridge_idle(set(self.names)))
        output.assert_not_called()
        for key in counts:
            with self.subTest(key=key):
                self.hooks.status.return_value = {**self.online, **counts, key: 1}
                self.assertFalse(deploy.bridge_idle(set(self.names)))
        self.hooks.status.return_value = {
            **self.online,
            **dict(zip(counts, [1, 2, 3, 4])),
        }
        self.assertFalse(deploy.bridge_idle(set(self.names)))
        output.assert_called_with(
            "Bridge busy. Submissions 1 active, 2 queued. Validations 3 active, 4 queued.",
            flush=True,
        )

    @patch("deploy.time.sleep")
    @patch("deploy.time.monotonic", side_effect=[0, 599, 600])
    def test_busy_bridge_waits_ten_minutes_and_keeps_old_container(self, clock, sleep):
        self.hooks.status.return_value = {
            **self.online,
            "active-submissions": 1,
            "queued-submissions": 0,
            "active-validations": 0,
            "queued-validations": 0,
        }
        self.hooks.read.side_effect = ["candidate"]
        self.hooks.inspect.side_effect = ["old-bridge", "/bridge", "running"]
        with self.assertRaisesRegex(RuntimeError, "Timed out waiting for bridge"):
            deploy.replace("bridge", set(self.names), "unless-stopped", "image")
        sleep.assert_called_once_with(2)
        self.hooks.run.assert_called_once_with("docker rm -f", "candidate")

    def test_first_launch_failure_removes_only_candidate(self):
        self.hooks.status.side_effect = [fleet(), TimeoutError()]
        self.hooks.read.side_effect = ["new-id"]
        with self.assertRaises(TimeoutError):
            deploy.replace("judge1", {"judge1"}, "always", "image", prior=None)
        self.assertEqual(
            self.hooks.run.call_args_list,
            [
                call("docker rename", "new-id", "judge1"),
                call("docker start", "new-id"),
                call("docker rm -f", "new-id"),
            ],
        )

    def test_stopped_container_reuses_previous_id(self):
        self.hooks.status.side_effect = [fleet(), fleet("judge1")]
        self.hooks.inspect.side_effect = ["old-judge1", "running"]
        deploy.replace(
            "judge1", {"judge1"}, "always", "image", prior="exited", update=False
        )
        self.hooks.run.assert_called_once_with("docker start", "old-judge1")

    def test_refuses_to_displace_an_existing_judge_or_second_bridge(self):
        self.hooks.status.return_value = self.online
        with self.assertRaisesRegex(RuntimeError, "already connected"):
            deploy.replace("judge1", {"judge1"}, "always", "image", prior=None)
        self.hooks.read.side_effect = ["LISTEN 0 5 127.0.0.1:9999 0.0.0.0:*"]
        with self.assertRaisesRegex(RuntimeError, "ports already in use"):
            deploy.replace("bridge", set(), "unless-stopped", "image", prior=None)
        self.hooks.run.assert_not_called()


class DockerCleanupTests(TestCase):
    @patch("deploy.run")
    @patch("deploy.read", return_value="new")
    def test_promote_keeps_latest_only_image_and_retires_old_rollback(self, read, run):
        repo = deploy.JUDGE_IMAGE
        tags = {
            f"{repo}:latest": "current",
            f"{repo}:previous": "sha256:123456789abcdef",
        }
        deploy.promote(repo, "candidate", tags)
        self.assertEqual(
            run.call_args_list,
            [
                call(
                    "docker tag",
                    tags[f"{repo}:previous"],
                    f"{repo}:previous-123456789abc",
                ),
                call("docker tag", "current", f"{repo}:previous"),
                call("docker tag", "candidate", f"{repo}:latest"),
            ],
        )

    @patch("deploy.run")
    @patch("deploy.read", return_value="current")
    def test_no_rotation_on_identical_rebuild_or_first_install(self, read, run):
        for tags in ({}, {"bridge:latest": "current", "bridge:previous": "older"}):
            with self.subTest(tags=tags):
                run.reset_mock()
                deploy.promote("bridge", "candidate", tags)
                run.assert_called_once_with("docker tag", "candidate", "bridge:latest")

    @patch("deploy.run")
    @patch("deploy.read")
    def test_removes_only_stale_deployment_tags_and_week_old_cache(self, read, run):
        tags = {
            "bridge:latest": "live",
            "bridge:previous": "rollback",
            "bridge:release-aaaaaaaaaaaa": "live",
            "bridge:release-bbbbbbbbbbbb": "rollback",
            "bridge:release-cccccccccccc": "used",
            "bridge:previous-deadbeef": "stopped",
            "bridge:release-01234567": "old",
            "bridge:previous-0123456789ab": "old",
            "bridge:manual": "old",
            "bridge:release-test": "custom",
            "other/bridge:release-12345678": "unrelated",
            "python:3.12": "base",
            f"{deploy.JUDGE_IMAGE}:latest": "worker",
            f"{deploy.JUDGE_IMAGE}:previous": "spare",
            f"{deploy.JUDGE_IMAGE}:release-0123456789ab": "obsolete",
        }
        read.side_effect = [
            "running-id\nexited-id",
            "used\nstopped",
            "\n".join(f"{ref} {image}" for ref, image in tags.items()),
        ]
        deploy.cleanup_docker()
        read.assert_any_call("docker ps -aq --no-trunc")
        read.assert_any_call(
            "docker container inspect -f", "{{.Image}}", "running-id", "exited-id"
        )
        self.assertEqual(
            run.call_args_list,
            [
                call("docker image rm --no-prune", "bridge:release-01234567"),
                call("docker image rm --no-prune", "bridge:previous-0123456789ab"),
                call(
                    "docker image rm --no-prune",
                    f"{deploy.JUDGE_IMAGE}:release-0123456789ab",
                ),
                call("docker builder prune --all --force --filter", "until=168h"),
            ],
        )

    def test_no_image_removal_without_distinct_known_rollback(self):
        tags = {"bridge:release-0123456789ab": "legacy"}
        for ref in ("latest", "previous"):
            tags[f"bridge:{ref}"] = "same"
            self.assertEqual(list(deploy.old_releases(tags, set())), [])

    @patch("deploy.run")
    @patch(
        "deploy.read", side_effect=["id", subprocess.CalledProcessError(1, "inspect")]
    )
    def test_failed_inventory_never_deletes_images(self, read, run):
        with self.assertRaises(subprocess.CalledProcessError):
            deploy.cleanup_docker()
        run.assert_not_called()


class DeploymentPlanTests(TestCase):
    def test_changes_select_only_affected_services(self):
        for path, expected in {
            "templates/contest/example.html": {"web"},
            "judge/views/submission.py": {"web"},
            "resources/style.scss": {"styles", "static"},
            "resources/common.js": {"static"},
            "locale/vi/LC_MESSAGES/django.po": {"messages", "web"},
            "locale/vi/LC_MESSAGES/djangojs.po": {
                "messages",
                "jsi18n",
                "static",
                "web",
            },
            "judge/migrations/0288_next.py": {"migrate", "web"},
            "judge/tasks/contest.py": {"celery"},
            "judge/bridge/daemon.py": {"bridge"},
            ".docker/bridge/Dockerfile": {"bridge"},
            "judge/models/submission.py": {"bridge", "web", "celery"},
            "requirements.txt": {"dependencies", "migrate", "web", "celery", "bridge"},
            "README.md": set(),
            "deploy.py": set(),
            "judge/tests/test_manual_deploy.py": set(),
        }.items():
            with self.subTest(path=path):
                self.assertEqual(deploy.affected(path), expected)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        site = Path(temp.name)
        (site / ".git").mkdir()
        (site / "problems/__conf__").mkdir(parents=True)
        (site / "problems/__conf__/general.yml").touch()
        self.marker = site / ".git/lqdoj-deployed.json"
        self.commands = Mock()
        for patcher in [
            patch.dict(os.environ),
            patch.object(deploy, "SITE", site),
            patch.object(deploy, "HOME", site),
            patch.object(deploy, "PYTHON", Path(sys.executable)),
            *(
                patch.object(deploy, key, getattr(self.commands, key))
                for key in (
                    "revisions",
                    "inventory",
                    "build_judges",
                    "run",
                    "read",
                    "check_site",
                    "status",
                    "build_bridge",
                    "switch_bridge",
                    "replace",
                    "cleanup_docker",
                )
            ),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.containers = dict.fromkeys(
            ["judge3", "judge1", "judge2", "bridge"], "running"
        )
        self.images = {
            "bridge:latest": "old-bridge",
            deploy.JUDGE_IMAGE + ":latest": "old-judge",
        }
        self.commands.inventory.return_value = self.containers, self.images
        self.commands.status.return_value = fleet("judge1", "judge2", "judge3")
        self.paths = ""
        self.commands.read.side_effect = lambda cmd, *a: self.paths

    def invoke(self, site, judges, *flags):
        self.commands.revisions.side_effect = [site, judges]
        with patch.object(sys, "argv", ["deploy.py", *flags]):
            deploy.main()

    def test_no_updates_and_first_run(self):
        self.invoke(("a", "a"), ("j", "j"))
        self.commands.run.assert_not_called()
        self.commands.status.assert_not_called()
        self.commands.cleanup_docker.assert_not_called()
        self.assertEqual(json.loads(self.marker.read_text())["web"], "a")

    def test_preview_does_not_change_deployed_state(self):
        self.paths = "judge/models/submission.py"
        self.invoke(("a", "b"), ("j", "k"), "--dry-run")
        self.commands.cleanup_docker.assert_not_called()
        self.commands.run.assert_not_called()
        self.commands.build_bridge.assert_not_called()
        self.commands.replace.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_retry_after_bridge_failure_skips_successful_services(self):
        self.paths = "judge/models/submission.py"
        self.commands.switch_bridge.side_effect = [RuntimeError(), None]
        with self.assertRaises(RuntimeError):
            self.invoke(("a", "b"), ("j", "j"))
        self.commands.cleanup_docker.assert_not_called()
        self.assertEqual(
            json.loads(self.marker.read_text()),
            dict(
                web="b",
                celery="b",
                bridge="a",
                judges="j",
                judge_names=["judge1", "judge2", "judge3"],
            ),
        )
        self.commands.run.reset_mock()
        self.invoke(("b", "b"), ("j", "j"))
        self.commands.run.assert_any_call("docker tag", "old-bridge", "bridge:previous")
        self.commands.run.assert_called_with(
            "docker tag", self.commands.build_bridge.return_value, "bridge:latest"
        )
        self.assertEqual(self.commands.switch_bridge.call_count, 2)
        self.assertEqual(json.loads(self.marker.read_text())["bridge"], "b")

    def test_cleanup_only_after_both_rollouts_succeed(self):
        self.commands.replace.side_effect = [None, RuntimeError(), None, None]
        with self.assertRaises(RuntimeError):
            self.invoke(("a", "a"), ("j", "k"), "--bridge")
        self.commands.cleanup_docker.assert_not_called()
        self.invoke(("a", "a"), ("k", "k"))
        self.commands.cleanup_docker.assert_called_once_with()
        self.assertEqual(self.commands.mock_calls[-1], call.cleanup_docker())

    @patch("sys.stderr")
    def test_cleanup_failure_warns_without_repeating_successful_rollout(self, stderr):
        self.commands.cleanup_docker.side_effect = subprocess.CalledProcessError(
            1, "prune"
        )
        self.invoke(("a", "a"), ("j", "k"))
        self.assertIn("Docker cleanup incomplete", str(stderr.write.call_args_list))
        self.invoke(("a", "a"), ("k", "k"))
        self.assertEqual(self.commands.replace.call_count, 3)
        self.commands.cleanup_docker.assert_called_once_with()

    def test_partial_rollout_resumes_at_failed_judge(self):
        self.commands.replace.side_effect = [None, RuntimeError(), None, None]
        with self.assertRaises(RuntimeError):
            self.invoke(("a", "a"), ("j", "k"))
        self.invoke(("a", "a"), ("k", "k"))
        self.assertEqual(
            [c.args[0] for c in self.commands.replace.call_args_list],
            ["judge1", "judge2", "judge2", "judge3"],
        )
        self.assertEqual(json.loads(self.marker.read_text())["judges"], "k")
        self.commands.check_site.assert_not_called()

    def test_force_flags_add_to_automatic_steps(self):
        self.paths = "judge/migrations/0010_new.py"
        self.invoke(("a", "b"), ("j", "j"), "--bridge", "--judges")
        self.commands.run.assert_any_call("python manage.py migrate --noinput")
        self.commands.switch_bridge.assert_called_once()
        self.assertEqual(self.commands.replace.call_count, 3)

    def test_empty_host_builds_bridge_first_and_launches_requested_judges(self):
        self.containers.clear()
        self.images.clear()
        self.invoke(("a", "a"), ("j", "j"), "--judge-range", "2", "4")
        self.commands.build_bridge.assert_called_once_with("a")
        self.commands.build_judges.assert_called_once_with("j")
        self.commands.switch_bridge.assert_called_once_with(
            self.commands.build_bridge.return_value, set(), None, False
        )
        events = [c[0] for c in self.commands.mock_calls]
        self.assertLess(events.index("switch_bridge"), events.index("replace"))
        launches = self.commands.replace.call_args_list
        self.assertEqual([c.args[0] for c in launches], ["judge2", "judge3", "judge4"])
        self.assertEqual(launches[0].args[1], {"judge2"})
        for c in launches:
            self.assertIsNone(c.kwargs["prior"])
            self.assertFalse(c.kwargs["update"])
        self.assertEqual(
            json.loads(self.marker.read_text())["judge_names"],
            ["judge2", "judge3", "judge4"],
        )

    def test_restores_missing_and_stopped_judges_without_rolling_peers(self):
        self.invoke(("a", "a"), ("j", "j"))
        del self.containers["judge3"]
        self.containers["judge1"] = "exited"
        self.commands.status.return_value = fleet("judge2")
        self.invoke(("a", "a"), ("j", "j"))
        launches = self.commands.replace.call_args_list
        self.assertEqual([c.args[0] for c in launches], ["judge1", "judge3"])
        self.assertEqual([c.kwargs["prior"] for c in launches], ["exited", None])
        self.commands.build_judges.assert_not_called()
        self.commands.switch_bridge.assert_not_called()

    def test_images_missing_while_containers_healthy(self):
        self.images.clear()
        self.invoke(("a", "a"), ("j", "j"))
        self.commands.build_bridge.assert_called_once_with("a")
        self.commands.build_judges.assert_called_once_with("j")
        self.commands.switch_bridge.assert_not_called()
        self.commands.replace.assert_not_called()

    def test_missing_bridge_with_existing_image(self):
        del self.containers["bridge"]
        self.invoke(("a", "a"), ("j", "j"))
        self.commands.build_bridge.assert_not_called()
        self.commands.switch_bridge.assert_called_once_with(
            "bridge:latest", {"judge1", "judge2", "judge3"}, None, False
        )
        self.commands.replace.assert_not_called()
        self.commands.status.assert_not_called()

    def test_empty_host_preview_never_writes(self):
        self.containers.clear()
        self.images.clear()
        self.invoke(("a", "a"), ("j", "j"), "--dry-run", "--judge-range", "1", "10")
        self.commands.run.assert_not_called()
        self.commands.build_bridge.assert_not_called()
        self.commands.build_judges.assert_not_called()
        self.commands.switch_bridge.assert_not_called()
        self.commands.replace.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_failed_registration_does_not_adopt_new_names(self):
        self.invoke(("a", "a"), ("j", "j"))
        self.commands.run.side_effect = RuntimeError("Registration failed")
        with self.assertRaisesRegex(RuntimeError, "Registration failed"):
            self.invoke(("a", "a"), ("j", "j"), "--judge-range", "4", "5")
        self.assertEqual(
            json.loads(self.marker.read_text())["judge_names"],
            ["judge1", "judge2", "judge3"],
        )
        self.commands.replace.assert_not_called()


class JudgeRegistrationTests(DatabaseTestCase):
    def test_idempotent_and_conflicting_keys_are_not_overwritten(self):
        from judge.models import Judge

        with TemporaryDirectory() as tmp, patch.object(deploy, "HOME", Path(tmp)):
            config = Path(tmp) / "problems/__conf__/general.yml"
            config.parent.mkdir(parents=True)
            config.write_text("key: sample-key")
            deploy.register_judges(2, 3)
            deploy.register_judges(2, 3)
            self.assertEqual(
                Judge.objects.filter(name__in=["judge2", "judge3"]).count(), 2
            )
            config.write_text("key: other-key")
            with self.assertRaises(RuntimeError):
                deploy.register_judges(1, 3)
            self.assertFalse(Judge.objects.filter(name="judge1").exists())
            self.assertEqual(Judge.objects.get(name="judge2").auth_key, "sample-key")
