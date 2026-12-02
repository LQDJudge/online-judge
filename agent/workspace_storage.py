"""Private durable checkpoints, transferred only by the trusted controller."""

import hashlib
import hmac
import json
import posixpath
import subprocess
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.core.files.storage import storages
from django.db import transaction

from storages.backends.s3 import S3Storage

from agent.models import AgentGoal


def workspace_storage():
    alias = getattr(settings, "AGENT_WORKSPACE_STORAGE_ALIAS", "")
    if alias:
        return storages[alias]
    # Ignore the public media CDN/ACL configuration for authoring archives.
    bucket = settings.AGENT_WORKSPACE_S3_BUCKET or settings.AWS_STORAGE_BUCKET_NAME
    return S3Storage(
        bucket_name=bucket,
        default_acl=None,
        custom_domain=None,
        querystring_auth=True,
        file_overwrite=True,
        object_parameters={},
        location="",
    )


def prefix(goal):
    # Media bucket may have a public CDN. Do not expose enumerable backup keys.
    name = "agent-workspace/u%d/t%d" % (goal.owner_id, goal.id)
    opaque = hmac.new(
        settings.SECRET_KEY.encode(), name.encode(), hashlib.sha256
    ).hexdigest()
    return settings.AGENT_WORKSPACE_STORAGE_PREFIX.rstrip("/") + "/" + opaque


def cache_directory():
    root = Path(settings.AGENT_STATE_ROOT).resolve() / "checkpoints"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def restore_workspace(goal, container):
    storage = workspace_storage()
    latest = prefix(goal) + "/latest.json"
    if not storage.exists(latest):
        return False
    with storage.open(latest, "rb") as source:
        data = json.loads(source.read(10001))
    key = data["key"]
    if not key.startswith(prefix(goal) + "/snapshots/"):
        raise ValueError("Invalid workspace checkpoint")
    path = cache_directory() / (uuid.uuid4().hex + ".tar")
    try:
        source = (
            storage.bucket.Object(posixpath.join(storage.location, key)).get()["Body"]
            if isinstance(storage, S3Storage)
            else storage.open(key, "rb")
        )
        with source, path.open("xb") as target:
            total = 0
            while chunk := source.read(65536):
                total += len(chunk)
                if total > 2 * settings.AGENT_MAX_WORKSPACE_BYTES + 64 * 1024 * 1024:
                    raise ValueError("Workspace backup exceeds storage budget")
                target.write(chunk)
        with path.open("rb") as source:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "--interactive",
                    "--user",
                    "0",
                    container,
                    "python3",
                    "/opt/agent/snapshot.py",
                    "restore",
                    str(goal.id),
                ],
                stdin=source,
                check=True,
                capture_output=True,
                timeout=120,
            )
        return True
    finally:
        path.unlink(missing_ok=True)


def backup_workspace(goal, run_id, container):
    path = cache_directory() / (uuid.uuid4().hex + ".tar")
    try:
        with path.open("xb") as target:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    "--user",
                    "%d:%d" % (100000 + goal.id, 100000 + goal.id),
                    container,
                    "python3",
                    "/opt/agent/snapshot.py",
                    "export",
                    str(goal.id),
                ],
                stdout=target,
                stderr=subprocess.PIPE,
                check=True,
                timeout=120,
            )
        storage = workspace_storage()
        key = prefix(goal) + "/snapshots/" + str(run_id) + ".tar"
        with transaction.atomic():
            current = (
                AgentGoal.objects.select_for_update().only("state").get(id=goal.id)
            )
            if current.state == "deleted":
                return False
            with path.open("rb") as source:
                stored = storage.save(key, File(source))
            # Publish latest only after the archive upload has succeeded.
            latest = path.with_suffix(".json")
            try:
                latest.write_text(json.dumps({"key": stored, "run_id": str(run_id)}))
                with latest.open("rb") as source:
                    # S3 backend overwrites. Local test storage needs exact names too.
                    name = prefix(goal) + "/latest.json"
                    if not isinstance(storage, S3Storage) and storage.exists(name):
                        storage.delete(name)
                    storage.save(name, File(source))
            finally:
                latest.unlink(missing_ok=True)
        return True
    finally:
        path.unlink(missing_ok=True)


def delete_workspace_backups(goal):
    storage = workspace_storage()
    root = prefix(goal)
    if storage.exists(root + "/latest.json"):
        storage.delete(root + "/latest.json")
    try:
        directories, files = storage.listdir(root + "/snapshots")
    except FileNotFoundError:
        files = []
    for name in files:
        storage.delete(root + "/snapshots/" + name)
