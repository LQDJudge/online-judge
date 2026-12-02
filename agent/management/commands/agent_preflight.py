"""Readiness checks for the trusted controller; never enables agent admission."""

import json
import subprocess
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils.translation import gettext as _

from storages.backends.s3 import S3Storage

from agent.workspace_storage import workspace_storage


def docker_json(*args):
    result = subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=30
    )
    return json.loads(result.stdout)


def storage_probe(storage):
    """Synthetic round trip, with cleanup even if verification fails."""
    key = settings.AGENT_WORKSPACE_STORAGE_PREFIX.rstrip("/")
    key += "/readiness/" + uuid.uuid4().hex + ".txt"
    content = b"lqdoj-agent-storage-readiness"
    name = storage.save(key, ContentFile(content))
    try:
        with storage.open(name, "rb") as source:
            if source.read(len(content) + 1) != content:
                raise CommandError(_("Workspace storage round trip failed"))
        if isinstance(storage, S3Storage):
            # Check the origin without printing credentials or signed URLs.
            results = {"origin": anonymous_status(storage.url(name).split("?", 1)[0])}
            domain = getattr(settings, "AWS_S3_CUSTOM_DOMAIN", "")
            if domain and storage.bucket_name == settings.AWS_STORAGE_BUCKET_NAME:
                object_path = "/".join(
                    part for part in (storage.location, name) if part
                )
                results["cdn"] = anonymous_status(
                    "https://" + domain + "/" + quote(object_path, safe="/")
                )
            return results
        return None
    finally:
        storage.delete(name)


def anonymous_status(url):
    try:
        with urlopen(url, timeout=15) as response:
            if 200 <= response.status < 300:
                raise CommandError(_("Workspace storage allows anonymous reads"))
            return response.status
    except HTTPError as error:
        return error.code


class Command(BaseCommand):
    help = "Check agent controller prerequisites without enabling or running Pi"

    def add_arguments(self, parser):
        parser.add_argument(
            "--storage-probe",
            action="store_true",
            help="Write, read and delete a synthetic workspace object",
        )

    def handle(self, *args, **options):
        executor = MigrationExecutor(connection)
        if executor.migration_plan(executor.loader.graph.leaf_nodes()):
            raise CommandError(_("Apply pending database migrations first"))
        self.stdout.write(_("Database migrations are current"))

        root = Path(settings.AGENT_STATE_ROOT)
        if not root.is_absolute() or not root.is_dir():
            raise CommandError(
                _("Agent state root must be an existing absolute directory")
            )
        if (
            len(str(root.resolve()).encode()) + len("/r" + "0" * 12 + "/gateway.sock")
            >= 108
        ):
            raise CommandError(_("Agent state root is too long for Unix socket paths"))
        # Validate write permissions as the actual controller identity.
        probe = root / (".preflight-" + uuid.uuid4().hex)
        try:
            probe.write_bytes(b"")
        except OSError as error:
            raise CommandError(_("Agent state root is not writable")) from error
        finally:
            probe.unlink(missing_ok=True)
        if root.stat().st_mode & 0o077:
            raise CommandError(_("Agent state root must have mode 0700"))
        self.stdout.write(_("Agent state root is private and writable"))

        try:
            info = docker_json("info", "--format", "{{json .}}")
            images = docker_json("image", "inspect", settings.AGENT_DOCKER_IMAGE)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise CommandError(
                _("Docker or the configured sandbox image is unavailable")
            ) from error
        if info.get("OSType") != "linux":
            raise CommandError(_("The sandbox requires a Linux Docker host"))
        if not all(
            info.get(name) for name in ("MemoryLimit", "CpuCfsQuota", "PidsLimit")
        ):
            raise CommandError(
                _("Docker memory, CPU and PID resource controls are required")
            )
        if not any("seccomp" in value for value in info.get("SecurityOptions", [])):
            raise CommandError(_("Docker seccomp support is required"))
        self.stdout.write(_("Docker resource controls and sandbox image are available"))
        self.stdout.write(_("Sandbox image ID: %(id)s") % {"id": images[0]["Id"]})
        if ":latest" in settings.AGENT_DOCKER_IMAGE:
            raise CommandError(_("Choose a versioned sandbox image or registry digest"))
        if "@sha256:" not in settings.AGENT_DOCKER_IMAGE:
            self.stderr.write(
                _("Record or pin the sandbox image digest before release")
            )

        if settings.AGENT_MAX_CONCURRENT_RUNS != 5:
            self.stderr.write(
                _(
                    "Configured concurrency differs from the five-slot release configuration"
                )
            )
        if settings.AGENT_QUEUE == settings.AGENT_CONTROL_QUEUE:
            raise CommandError(_("Agent and control workers require distinct queues"))
        if settings.AGENT_WEBSOCKET_ENABLED and not (
            settings.EVENT_DAEMON_USE
            and settings.EVENT_DAEMON_KEY
            and settings.EVENT_DAEMON_PUBLIC_URL
        ):
            raise CommandError(
                _("Configure the event daemon before enabling agent WebSockets")
            )

        storage = workspace_storage()
        if not isinstance(storage, S3Storage):
            self.stderr.write(
                _(
                    "Workspace storage is not S3; verify durable production storage explicitly"
                )
            )
        if options["storage_probe"]:
            status = storage_probe(storage)
            self.stdout.write(
                _("Workspace storage round trip passed and probe was deleted")
            )
            if status is not None:
                self.stdout.write(
                    _("Anonymous storage HTTP statuses: %(statuses)s")
                    % {"statuses": status}
                )
                if any(value not in (403, 404) for value in status.values()):
                    self.stderr.write(
                        _(
                            "Anonymous access result is inconclusive; verify bucket and CDN policy"
                        )
                    )
        else:
            self.stderr.write(
                _("Storage round trip was not tested; use --storage-probe")
            )

        self.stdout.write(
            _(
                "Agent prerequisites passed; confirm workers, Beat, gateway connectivity and capacity separately"
            )
        )
        if not settings.AGENT_ENABLED:
            self.stdout.write(_("Agent admission remains disabled"))
