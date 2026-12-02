import tempfile
from io import StringIO
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from storages.backends.s3 import S3Storage

from agent.management.commands.agent_preflight import storage_probe


@override_settings(LANGUAGE_CODE="en")
class PreflightTests(SimpleTestCase):
    def test_round_trip_cleans_up_local_object(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(storage_probe(FileSystemStorage(location=directory)))
            self.assertFalse(any(path.is_file() for path in Path(directory).rglob("*")))

    def s3(self):
        storage = MagicMock(spec=S3Storage)
        storage.bucket_name = "unit-test-bucket"
        storage.save.side_effect = lambda name, content: name
        storage.open.return_value.__enter__.return_value.read.return_value = (
            b"lqdoj-agent-storage-readiness"
        )
        storage.url.return_value = "https://example.test/object?secret=signature"
        return storage

    def test_public_storage_fails_and_still_deletes_probe(self):
        storage = self.s3()
        with patch("agent.management.commands.agent_preflight.urlopen") as request:
            request.return_value.__enter__.return_value.status = 200
            with self.assertRaisesMessage(CommandError, "anonymous reads"):
                storage_probe(storage)
        request.assert_called_once_with("https://example.test/object", timeout=15)
        storage.delete.assert_called_once_with(storage.save.call_args.args[0])

    def test_denied_anonymous_access_passes_and_deletes_probe(self):
        storage = self.s3()
        with patch("agent.management.commands.agent_preflight.urlopen") as request:
            request.side_effect = HTTPError(
                "https://example.test/object", 403, "Denied", {}, None
            )
            self.assertEqual(storage_probe(storage), {"origin": 403})
        storage.delete.assert_called_once()

    def test_corrupt_round_trip_is_rejected_and_deleted(self):
        storage = self.s3()
        storage.open.return_value.__enter__.return_value.read.return_value = b"wrong"
        with self.assertRaisesMessage(CommandError, "round trip failed"):
            storage_probe(storage)
        storage.delete.assert_called_once()

    def test_preflight_rejects_missing_seccomp_before_claiming_readiness(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(
            AGENT_STATE_ROOT=directory
        ), patch(
            "agent.management.commands.agent_preflight.MigrationExecutor"
        ) as migrations, patch(
            "agent.management.commands.agent_preflight.docker_json"
        ) as docker:
            migrations.return_value.migration_plan.return_value = []
            docker.side_effect = [
                {
                    "OSType": "linux",
                    "MemoryLimit": True,
                    "CpuCfsQuota": True,
                    "PidsLimit": True,
                    "SecurityOptions": [],
                },
                [{"Id": "sha256:test"}],
            ]
            with self.assertRaisesMessage(CommandError, "seccomp"):
                call_command("agent_preflight", stdout=StringIO())
