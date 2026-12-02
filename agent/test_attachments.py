import base64
import io
import json
import os
import queue
import stat
import tempfile
import zipfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from PIL import Image

from agent.archive import inspect_archive
from agent.attachment_cleanup import cleanup_temporary_attachments
from agent.attachments import (
    attachment_path,
    check_download_url,
    discard_prepared,
    own_file_from_url,
    prepare_file,
    prompt_images,
    save_attachments,
    stage_attachments,
)
from agent.models import AgentAttachment, AgentGoal, AgentRun
from agent.runtime import read_rpc
from agent.scheduling import claim_run, make_run
from agent.skill_bundle import skill_files, write_skill_bundle
from agent.tools import invoke_tool
from judge.models import Language, Profile, Problem, ProblemAttachment


def package_bytes(name="problem.xml", contents="<problem/>", mode=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo(name)
        if mode:
            info.external_attr = mode << 16
        archive.writestr(info, contents)
    return data.getvalue()


@override_settings(
    AGENT_ENABLED=True, AGENT_REALTIME_SYNC=True, AGENT_WEBSOCKET_ENABLED=False
)
class AttachmentTests(TestCase):
    def setUp(self):
        cache.clear()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        config = override_settings(
            AGENT_STATE_ROOT=self.directory.name,
            MEDIA_ROOT=self.directory.name,
            STORAGES={
                "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
                },
            },
        )
        config.enable()
        self.addCleanup(config.disable)
        self.user = User.objects.create_superuser(
            "attachment_owner", "a@example.com", "pw"
        )
        self.language, _ = Language.objects.get_or_create(
            key="PY3",
            defaults={
                "name": "Python 3",
                "short_name": "PY3",
                "common_name": "Python",
                "ace": "python",
                "pygments": "python",
            },
        )
        Profile.objects.create(user=self.user, language=self.language)
        self.goal = AgentGoal.objects.create(
            owner=self.user, title="Import", prompt="Import files", is_chat=True
        )
        self.run = claim_run(make_run(self.goal.id).id)
        self.client.force_login(self.user)
        self.files = [
            {
                "name": "task.zip",
                "url": "https://mybucket.s3.us-east-1.amazonaws.com/user_uploads/attachment_owner/task.zip?signature=expired",
                "size": 120,
            }
        ]

    def download(self, url, request_id="download", **args):
        return invoke_tool(
            self.run.id, "download_file", {"url": url, **args}, request_id
        )["result"]

    def test_my_files_url_uses_owner_storage_and_stages_into_running_container(self):
        directory = (
            Path(self.directory.name) / ("r" + self.run.id.hex[:12]) / "attachments"
        )
        directory.mkdir(parents=True)
        with patch("agent.attachments.get_user_files", return_value=self.files), patch(
            "agent.attachments.default_storage"
        ) as storage, patch("agent.attachments.requests.get") as request:
            storage.open.return_value.__enter__.return_value = io.BytesIO(
                package_bytes()
            )
            result = self.download(self.files[0]["url"])
            storage.open.assert_called_once_with(
                "user_uploads/attachment_owner/task.zip", "rb"
            )
            request.assert_not_called()
            self.assertEqual(self.download(self.files[0]["url"]), result)
        item = AgentAttachment.objects.get()
        self.assertEqual(item.goal_id, self.goal.id)
        self.assertEqual(item.my_file, "task.zip")
        self.assertEqual(
            (directory / Path(result["path"]).name).read_bytes(), package_bytes()
        )
        response = self.client.get(result["url"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        other = User.objects.create_superuser("other_attachment", "b@example.com", "pw")
        Profile.objects.create(user=other, language=self.language)
        self.client.force_login(other)
        self.assertEqual(self.client.get(result["url"]).status_code, 404)
        regular = User.objects.create_user("ordinary_attachment", password="pw")
        Profile.objects.create(user=regular, language=self.language)
        self.client.force_login(regular)
        self.assertEqual(self.client.get(result["url"]).status_code, 403)
        self.assertEqual(self.client.get(reverse("agent:my_files")).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(result["url"]).status_code, 302)
        self.assertEqual(self.client.get(reverse("agent:my_files")).status_code, 401)

    def test_raw_owned_s3_url_and_local_my_files_url(self):
        with patch("agent.attachments.get_user_files", return_value=self.files), patch(
            "agent.attachments.default_storage"
        ) as storage:
            storage.bucket_name = "mybucket"
            self.assertEqual(
                own_file_from_url(
                    self.user, "s3://mybucket/user_uploads/attachment_owner/task.zip"
                ),
                "task.zip",
            )
            self.assertIsNone(
                own_file_from_url(
                    self.user, "s3://mybucket/user_uploads/someone_else/task.zip"
                )
            )
        local = [
            {
                **self.files[0],
                "url": "http://localhost/media/user_uploads/attachment_owner/task.zip",
            }
        ]
        with patch("agent.attachments.get_user_files", return_value=local):
            self.assertEqual(own_file_from_url(self.user, local[0]["url"]), "task.zip")

    def test_public_presigned_s3_request_does_not_send_host_credentials(self):
        url = "https://other.s3.amazonaws.com/task.zip?X-Amz-Signature=provided"
        response = MagicMock(
            status_code=200,
            headers={"Content-Length": str(len(package_bytes()))},
            raw=io.BytesIO(package_bytes()),
        )
        response.__enter__.return_value = response
        with patch("agent.attachments.get_user_files", return_value=[]), patch(
            "agent.attachments.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("54.231.1.1", 443))],
        ), patch("agent.attachments.requests.get", return_value=response) as request:
            result = self.download(url)
        self.assertEqual(AgentAttachment.objects.count(), 1)
        self.assertTrue(
            result["path"].startswith(f"/workspaces/t{self.goal.id}/attachments/")
        )
        request.assert_called_once_with(
            url,
            stream=True,
            allow_redirects=False,
            timeout=(10, 20),
            headers={"Accept-Encoding": "identity"},
        )

    def test_redirect_targets_are_checked_and_failed_downloads_leave_no_files(self):
        response = MagicMock(
            status_code=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data"},
        )
        response.__enter__.return_value = response
        with patch("agent.attachments.get_user_files", return_value=[]), patch(
            "agent.attachments.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("54.231.1.1", 443))],
        ), patch("agent.attachments.requests.get", return_value=response) as request:
            with self.assertRaises(ValueError):
                self.download("https://other.s3.amazonaws.com/task.zip")
        self.assertEqual(request.call_count, 1)
        self.assertFalse(AgentAttachment.objects.exists())
        self.assertEqual(list(Path(self.directory.name).glob("uploads/*")), [])

    def test_oversized_download_and_quota_failures_leave_no_snapshot(self):
        url = "https://other.s3.amazonaws.com/task.zip"
        response = MagicMock(
            status_code=200, headers={"Content-Length": str(101 * 1024 * 1024)}
        )
        response.__enter__.return_value = response
        with patch("agent.attachments.get_user_files", return_value=[]), patch(
            "agent.attachments.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("54.231.1.1", 443))],
        ), patch("agent.attachments.requests.get", return_value=response):
            with self.assertRaises(ValueError):
                self.download(url)
        with patch("agent.attachments.get_user_files", return_value=self.files), patch(
            "agent.attachments.default_storage"
        ) as storage, patch("agent.attachments.MAX_GOAL_BYTES", 1):
            storage.open.return_value.__enter__.return_value = io.BytesIO(
                package_bytes()
            )
            with self.assertRaises(ValueError):
                self.download(self.files[0]["url"])
        self.assertFalse(AgentAttachment.objects.exists())
        self.assertEqual(list(Path(self.directory.name).glob("uploads/*")), [])

    def test_download_deadline_and_relative_owned_urls(self):
        with self.assertRaises(ValueError):
            prepare_file("task.zip", io.BytesIO(package_bytes()), deadline=0)
        self.assertEqual(list(Path(self.directory.name).glob("uploads/*")), [])
        files = [
            {**self.files[0], "url": "/media/user_uploads/attachment_owner/task.zip"}
        ]
        with patch("agent.attachments.get_user_files", return_value=files):
            self.assertEqual(own_file_from_url(self.user, files[0]["url"]), "task.zip")

    def test_download_rejects_unsafe_urls_and_private_dns(self):
        for value in (
            "https://evil.example/task.zip",
            "https://s3.amazonaws.com.evil.example/task.zip",
            "http://s3.amazonaws.com/task.zip",
            "https://u:p@s3.amazonaws.com/task.zip",
            "https://s3.amazonaws.com:8000/task.zip",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                check_download_url(value)
        with patch(
            "agent.attachments.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("127.0.0.1", 443))],
        ), self.assertRaises(ValueError):
            check_download_url("https://s3.amazonaws.com/task.zip")

    def test_failure_after_database_insert_rolls_back_and_removes_snapshot(self):
        directory = (
            Path(self.directory.name) / ("r" + self.run.id.hex[:12]) / "attachments"
        )
        directory.mkdir(parents=True)
        with patch("agent.attachments.get_user_files", return_value=self.files), patch(
            "agent.attachments.default_storage"
        ) as storage, patch("agent.attachments.os.link", side_effect=OSError("full")):
            storage.open.return_value.__enter__.return_value = io.BytesIO(
                package_bytes()
            )
            with self.assertRaises(ValueError):
                self.download(self.files[0]["url"])
        self.assertFalse(AgentAttachment.objects.exists())
        self.assertEqual(list(Path(self.directory.name).glob("uploads/*")), [])

    def test_archives_reject_traversal_symlinks_and_expansion_bombs(self):
        for name, mode in (
            ("../escape", None),
            ("/escape", None),
            ("a\\escape", None),
            ("symlink", stat.S_IFLNK | 0o777),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                prepare_file("task.zip", io.BytesIO(package_bytes(name, mode=mode)))
        with zipfile.ZipFile(io.BytesIO(package_bytes())) as archive:
            archive.infolist()[0].file_size = 257 * 1024 * 1024
            with self.assertRaises(ValueError):
                inspect_archive(archive)
        self.assertEqual(list(Path(self.directory.name).glob("uploads/*")), [])

    def test_uploaded_image_reaches_pi_as_image_content_and_is_private(self):
        stream = io.BytesIO()
        Image.new("RGBA", (20, 10), (0, 0, 0, 0)).save(stream, format="PNG")
        item = prepare_file("statement.png", stream)
        save_attachments(self.goal, self.run, [item])
        images = prompt_images(self.run.id)
        self.assertEqual(images[0]["type"], "image")
        with Image.open(io.BytesIO(base64.b64decode(images[0]["data"]))) as image:
            self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
        directory = Path(self.directory.name) / "staged"
        stage_attachments(self.goal.id, directory)
        self.assertEqual(len(list(directory.iterdir())), 1)
        discard_prepared([item])

    def test_file_only_message_and_rejected_upload_do_not_queue_a_run(self):
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        url = reverse("agent:send", args=[self.goal.id])
        response = self.client.post(
            url, {"attachment": SimpleUploadedFile("task.zip", package_bytes())}
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.json()["attachments"]), 1)
        self.assertTrue(response.json()["prompt"])
        self.assertEqual(self.goal.runs.count(), 2)
        response = self.client.post(
            url,
            {
                "message": "Invalid",
                "attachment": SimpleUploadedFile("task.zip", b"not a zip"),
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.goal.runs.count(), 2)
        self.assertEqual(len(list(Path(self.directory.name).glob("uploads/*"))), 1)

    def test_new_thread_can_start_with_only_a_file_and_library_selection_is_owned(self):
        response = self.client.post(
            reverse("agent:new_thread"),
            {
                "model": "Claude-Sonnet-4.6",
                "review_model": "Gemini-3.1-Pro",
                "attachment": SimpleUploadedFile("task.zip", package_bytes()),
            },
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        thread = AgentGoal.objects.get(
            id=int(response.json()["url"].strip("/").split("/")[-1])
        )
        self.assertEqual(thread.owner_id, self.user.id)
        self.assertEqual(thread.attachments.count(), 1)
        self.assertTrue(thread.runs.get().prompt)
        with patch("agent.attachments.get_user_files", return_value=[]), patch(
            "agent.attachments.default_storage"
        ) as storage:
            response = self.client.post(
                reverse("agent:send", args=[self.goal.id]),
                {"message": "Import", "my_file": "someone-elses.zip"},
            )
            self.assertEqual(response.status_code, 409)
            storage.open.assert_not_called()

    def test_large_pi_image_events_are_redacted_before_the_bounded_queue(self):
        event = {
            "type": "tool_execution_end",
            "result": {
                "content": [
                    {"type": "image", "mimeType": "image/png", "data": "a" * 300000}
                ]
            },
        }
        output = queue.Queue()
        read_rpc(io.StringIO(json.dumps(event) + "\n"), output)
        parsed = output.get_nowait()
        self.assertEqual(parsed["type"], "tool_execution_end")
        self.assertTrue(parsed["result"]["content"][0]["omitted"])
        self.assertNotIn("data", parsed["result"]["content"][0])
        output = queue.Queue()
        read_rpc(
            io.StringIO(json.dumps({"type": "message", "text": "a" * 300000}) + "\n"),
            output,
        )
        self.assertEqual(output.get_nowait()["type"], "runner_error")

    def old_attachment(self):
        item = prepare_file(
            "old.zip", io.BytesIO(package_bytes()), my_file="original.zip"
        )
        save_attachments(self.goal, self.run, [item])
        old = timezone.now() - timedelta(days=4)
        AgentAttachment.objects.filter(id=item.id).update(created_at=old)
        os.utime(attachment_path(item.id), (old.timestamp(), old.timestamp()))
        item.refresh_from_db()
        return item

    def test_expiration_skips_running_and_queued_then_preserves_history(self):
        item = self.old_attachment()
        self.assertEqual(cleanup_temporary_attachments()["expired"], 0)
        self.run.status = "queued"
        self.run.save(update_fields=["status"])
        self.assertEqual(cleanup_temporary_attachments()["expired"], 0)
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        original = default_storage.save(
            "user_uploads/attachment_owner/original.zip", ContentFile(package_bytes())
        )
        problem = Problem.objects.create(
            code="retainfile",
            name="Retain",
            description="",
            time_limit=1,
            memory_limit=65536,
            points=100,
            partial=True,
        )
        permanent = ProblemAttachment.objects.create(
            problem=problem, file=SimpleUploadedFile("original.zip", package_bytes())
        )
        self.assertEqual(cleanup_temporary_attachments()["expired"], 1)
        item.refresh_from_db()
        self.assertIsNotNone(item.expired_at)
        self.assertFalse(attachment_path(item.id).exists())
        self.assertTrue(default_storage.exists(original))
        self.assertTrue(permanent.file.storage.exists(permanent.file.name))
        self.assertEqual(
            self.client.get(reverse("agent:attachment", args=[item.id])).status_code,
            404,
        )
        page = self.client.get(reverse("agent:chat", args=[self.goal.id]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "old.zip")
        self.assertNotContains(
            page, 'href="' + reverse("agent:attachment", args=[item.id]) + '"'
        )
        self.assertEqual(cleanup_temporary_attachments()["expired"], 0)
        staged = Path(self.directory.name) / "stage-after-expiry"
        stage_attachments(self.goal.id, staged)
        self.assertEqual(list(staged.iterdir()), [])
        self.run = claim_run(make_run(self.goal.id).id)
        context = invoke_tool(self.run.id, "get_context", {}, "expired-context")[
            "result"
        ]
        self.assertEqual(context["attachments"], [])
        with patch("agent.attachments.MAX_GOAL_BYTES", len(package_bytes())):
            new = prepare_file("new.zip", io.BytesIO(package_bytes()))
            save_attachments(self.goal, self.run, [new])
        self.assertEqual(AgentAttachment.objects.count(), 2)

    def test_cleanup_reclaims_orphans_and_staging_hardlinks_without_following_symlinks(
        self,
    ):
        item = self.old_attachment()
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        old = timezone.now() - timedelta(days=4)
        AgentRun.objects.filter(id=self.run.id).update(created_at=old)
        folder = Path(self.directory.name) / ("r" + self.run.id.hex[:12])
        folder.mkdir()
        os.link(attachment_path(item.id), folder / "staged.bin")
        os.utime(folder, (old.timestamp(), old.timestamp()))
        history = Path(self.directory.name) / ("g" + str(self.goal.id))
        history.mkdir()
        (history / "session.jsonl").write_text("history")
        orphan = attachment_path(uuid.uuid4())
        orphan.write_bytes(b"orphan")
        os.utime(orphan, (old.timestamp(), old.timestamp()))
        outside = Path(self.directory.name) / "original.txt"
        outside.write_text("keep")
        linked = attachment_path(uuid.uuid4())
        linked.symlink_to(outside)
        result = cleanup_temporary_attachments()
        self.assertEqual(result, {"expired": 1, "orphans": 1, "run_directories": 1})
        self.assertFalse(folder.exists())
        self.assertFalse(orphan.exists())
        self.assertTrue(linked.is_symlink())
        self.assertEqual(outside.read_text(), "keep")
        self.assertTrue((history / "session.jsonl").exists())

    def test_cleanup_failure_keeps_metadata_retryable_and_protects_active_staging(self):
        item = self.old_attachment()
        self.run.status = "succeeded"
        self.run.save(update_fields=["status"])
        with patch("agent.attachment_cleanup.attachment_path") as path:
            path.return_value.unlink.side_effect = PermissionError("busy")
            with self.assertLogs("agent.attachment_cleanup", level="ERROR"):
                self.assertEqual(cleanup_temporary_attachments()["expired"], 0)
        item.refresh_from_db()
        self.assertIsNone(item.expired_at)
        self.assertTrue(attachment_path(item.id).exists())
        self.run.status = "running"
        self.run.save(update_fields=["status"])
        old = timezone.now() - timedelta(days=4)
        folder = Path(self.directory.name) / ("r" + self.run.id.hex[:12])
        folder.mkdir()
        os.utime(folder, (old.timestamp(), old.timestamp()))
        result = cleanup_temporary_attachments()
        self.assertEqual(result["expired"], 0)
        self.assertEqual(result["run_directories"], 0)
        self.assertTrue(folder.exists())

    def test_large_zip_upload_accepts_100_mib_and_rejects_larger(self):
        # An exact 100 MiB ZIP, streamed from disk rather than a giant request buffer.
        source = Path(self.directory.name) / "large.zip"
        with zipfile.ZipFile(source, "w", zipfile.ZIP_STORED) as archive:
            with archive.open("data.bin", "w") as output:
                remaining = 100 * 1024 * 1024 - 114
                block = b"x" * 65536
                while remaining:
                    chunk = block[: min(remaining, len(block))]
                    output.write(chunk)
                    remaining -= len(chunk)
        self.assertEqual(source.stat().st_size, 100 * 1024 * 1024)
        with source.open("rb") as stream:
            item = prepare_file("large.zip", stream)
        self.assertEqual(item.size, 100 * 1024 * 1024)
        discard_prepared([item])
        with source.open("ab") as stream:
            stream.write(b"x")
        with source.open("rb") as stream:
            with self.assertRaises(ValueError):
                prepare_file("large.zip", stream)

    def test_skills_are_canonical_and_readonly_without_shared_config_dependency(self):
        files = skill_files()
        self.assertEqual(len([name for name in files if name.endswith("/SKILL.md")]), 6)
        self.assertIn("download_file", files["package-import/SKILL.md"])
        self.assertIn("testlib", files["problem-authoring/references/checker.en.md"])
        self.assertIn(
            "Status-only questions are read-only", files["agent-workflow/SKILL.md"]
        )
        self.assertIn(
            "Return ONLY a JSON object", files["problem-review/references/criteria.md"]
        )
        destination = Path(self.directory.name) / "skills"
        version = write_skill_bundle(destination)
        self.assertEqual(len(version), 64)
        self.assertEqual(
            (destination / "package-import/SKILL.md").stat().st_mode & 0o222, 0
        )
