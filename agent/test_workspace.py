import io
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from agent.docker.snapshot import export, restore
from agent.sandbox import create_command
from agent.sandbox_paths import rewrite_paths
from agent.workspace_storage import prefix


class WorkspaceTests(SimpleTestCase):
    def test_checkpoint_preserves_files_tmp_and_internal_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original, restored = root / "original", root / "restored"
            (original / "tmp").mkdir(parents=True)
            (original / "work").mkdir()
            (original / "tmp" / "generator.log").write_text("temp file survives")
            (original / "work" / "solution.cpp").write_text("int main() {}")
            (original / "work" / "solution-link").symlink_to("solution.cpp")
            output = io.BytesIO()
            export(original, output)
            output.seek(0)
            with patch("agent.docker.snapshot.os.chown"):
                restore(restored, output, 100001)
            self.assertEqual(
                (restored / "tmp" / "generator.log").read_text(), "temp file survives"
            )
            self.assertEqual(
                (restored / "work" / "solution-link").read_text(), "int main() {}"
            )

    def test_restore_rejects_traversal_and_device_files(self):
        for name, kind in [
            ("../escape", tarfile.REGTYPE),
            ("device", tarfile.CHRTYPE),
            ("/absolute", tarfile.REGTYPE),
        ]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                output = io.BytesIO()
                with tarfile.open(fileobj=output, mode="w") as archive:
                    info = tarfile.TarInfo(name)
                    info.type = kind
                    archive.addfile(info)
                output.seek(0)
                with self.assertRaises(ValueError):
                    restore(Path(directory) / "restored", output, 100001)

    def test_export_rejects_external_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "external").symlink_to("/etc/passwd")
            with self.assertRaises(ValueError):
                export(root, io.BytesIO())

    def test_export_rejects_symlink_root_before_copying_peer_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            peer = root / "peer"
            peer.mkdir()
            (peer / "private.txt").write_text("peer secret")
            selected = root / "import-result"
            selected.symlink_to(peer, target_is_directory=True)
            output = io.BytesIO()
            with self.assertRaisesMessage(ValueError, "real directory"):
                export(selected, output)
            self.assertEqual(output.getvalue(), b"")

    def test_paths_remain_valid_after_replacement(self):
        value = rewrite_paths(
            "/workspace/a /attachments/b /opt/agent/skills /tmp/c", 13
        )
        self.assertEqual(
            value,
            "/workspaces/t13/work/a /workspaces/t13/attachments/b /workspaces/t13/skills /workspaces/t13/tmp/c",
        )

    def test_workspace_names_are_opaque_and_scoped(self):
        a = prefix(SimpleNamespace(owner_id=1, id=13))
        b = prefix(SimpleNamespace(owner_id=2, id=13))
        self.assertNotEqual(a, b)
        self.assertEqual(len(a.rsplit("/", 1)[1]), 64)
        self.assertNotIn("/u1/t13", a)

    def test_shared_container_keeps_credentials_out_and_bounds_resources(self):
        command = create_command()
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("--read-only", command)
        self.assertEqual(command[command.index("--pids-limit") + 1], "384")
        self.assertEqual(command[command.index("--memory") + 1], "5g")
        self.assertEqual(command[command.index("--cpus") + 1], "5")
        self.assertIn("AGENT_MAX_CONCURRENT_RUNS=5", command)
        self.assertIn("AGENT_THREAD_MAX_PROCESSES=64", command)
        self.assertIn("AGENT_THREAD_MAX_MEMORY_BYTES=805306368", command)
        self.assertIn("noexec", command[command.index("--tmpfs") + 1])
        self.assertIn("type=volume,dst=/workspaces", command)
        self.assertNotIn("/var/run/docker.sock", " ".join(command))
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", " ".join(command))
