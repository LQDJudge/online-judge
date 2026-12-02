"""Private problem files; host storage paths never come from the model."""

import base64
import binascii
import hashlib
import logging
from contextlib import ExitStack
from pathlib import PurePosixPath

from django.core.files.base import ContentFile, File
from django.db import transaction
from django.urls import reverse
from django.utils.translation import gettext as _

from agent.attachments import attachment_path
from agent.models import AgentAttachment
from judge.models import ProblemAttachment

logger = logging.getLogger(__name__)
WORKSPACE_LIMIT = 12 * 1024 * 1024
THREAD_LIMIT = 100 * 1024 * 1024
TOTAL_LIMIT = 500 * 1024 * 1024


def filename(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode()) > 180
        or value in (".", "..")
        or any(ord(c) < 32 or c in "/\\" for c in value)
    ):
        raise ValueError(_("Invalid attachment filename"))
    return value


def metadata(args, current=None):
    description = args.get("description", current.description if current else "")
    order = args.get("order", current.order if current else 0)
    if not isinstance(description, str) or len(description) > 255:
        raise ValueError(_("Attachment description must be at most 255 characters"))
    if isinstance(order, bool) or not isinstance(order, int) or not 0 <= order <= 10000:
        raise ValueError(_("Invalid attachment display order"))
    return description, order


def records(problem, items=None):
    if items is None:
        items = ProblemAttachment.objects.filter(problem_id=problem.id)
    result = []
    for item in items:
        checksum = hashlib.sha256()
        size = 0
        preview = bytearray()
        with item.file.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                size += len(chunk)
                if size > THREAD_LIMIT:
                    raise ValueError(_("Problem attachment size limit exceeded"))
                checksum.update(chunk)
                if len(preview) <= 8192:
                    preview.extend(chunk[: 8193 - len(preview)])
        row = {
            "id": item.id,
            "filename": item.filename,
            "storage_key": item.file.name,
            "description": item.description,
            "order": item.order,
            "size": size,
            "sha256": checksum.hexdigest(),
            "url": reverse("problem_attachment_download", args=[problem.code, item.id]),
        }
        if size <= 8192 and PurePosixPath(item.filename).suffix.lower() in (
            ".txt",
            ".md",
            ".cpp",
            ".h",
            ".hpp",
            ".py",
            ".json",
            ".csv",
            ".yaml",
            ".yml",
        ):
            try:
                decoded = preview.decode("utf-8")
                if all(ord(char) >= 32 or char in "\r\n\t" for char in decoded):
                    row["text_preview"] = decoded
            except UnicodeDecodeError:
                pass
        result.append(row)
    return sorted(result, key=lambda row: (row["order"], row["id"]))


def public_records(rows):
    return [
        {key: value for key, value in row.items() if key != "storage_key"}
        for row in rows
    ]


def cleanup(storage, path):
    try:
        storage.delete(path)
    except Exception:
        logger.exception("Could not clean up problem attachment %s", path)


def save_file(run, item, name, content):
    item.file.save(
        name,
        ContentFile(content) if isinstance(content, bytes) else content,
        save=False,
    )
    run._created_attachment_files.append((item.file.storage, item.file.name))
    item.full_clean()
    item.save()


def upload(run, args, problem):
    has_thread = "thread_attachment_id" in args
    has_data = "data_base64" in args
    host_upload = getattr(run, "_attachment_upload", None)
    if int(has_thread) + int(has_data) + int(host_upload is not None) != 1:
        raise ValueError(_("Choose one attachment source"))
    with ExitStack() as stack:
        if host_upload is not None:
            size = host_upload.size
            if size > THREAD_LIMIT or args.get("sha256") != host_upload.sha256:
                raise ValueError(_("Invalid attachment content"))
            content = File(host_upload.stream)
            name = filename(args.get("filename"))
        elif has_thread:
            source = AgentAttachment.objects.get(
                id=args["thread_attachment_id"],
                goal_id=run.goal_id,
                expired_at__isnull=True,
            )
            if source.size > THREAD_LIMIT:
                raise ValueError(_("Problem attachment size limit exceeded"))
            stream = stack.enter_context(attachment_path(source.id).open("rb"))
            checksum, size = hashlib.sha256(), 0
            for chunk in iter(lambda: stream.read(65536), b""):
                size += len(chunk)
                if size > THREAD_LIMIT:
                    raise ValueError(_("Problem attachment size limit exceeded"))
                checksum.update(chunk)
            if size != source.size or checksum.hexdigest() != source.sha256:
                raise ValueError(_("Uploaded attachment changed; upload it again"))
            stream.seek(0)
            content = File(stream)
            name = filename(args.get("filename", source.name))
        else:
            # Legacy JSON API remains bounded; native Pi uploads stream binary.
            encoded = args["data_base64"]
            if not isinstance(encoded, str) or len(encoded) > 4 * (
                (WORKSPACE_LIMIT + 2) // 3
            ):
                raise ValueError(_("Problem attachment size limit exceeded"))
            try:
                content = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ValueError(_("Invalid attachment content")) from exc
            size = len(content)
            if size > WORKSPACE_LIMIT:
                raise ValueError(_("Problem attachment size limit exceeded"))
            name = filename(args.get("filename"))
        rows = records(problem)
        if len(rows) >= 10 or sum(row["size"] for row in rows) + size > TOTAL_LIMIT:
            raise ValueError(_("Problem attachment quota exceeded"))
        if any(row["filename"] == name for row in rows):
            raise ValueError(_("Attachment filename already exists"))
        description, order = metadata(args)
        if "order" not in args:
            order = max((row["order"] for row in rows), default=-1) + 1
        item = ProblemAttachment(problem=problem, description=description, order=order)
        save_file(run, item, name, content)
        return item.id


def update(run, args, problem):
    attachment_id = args.get("attachment_id")
    if isinstance(attachment_id, bool) or not isinstance(attachment_id, int):
        raise ValueError(_("Invalid attachment ID"))
    item = ProblemAttachment.objects.get(id=attachment_id, problem_id=problem.id)
    item.description, item.order = metadata(args, item)
    name = filename(args.get("filename", item.filename))
    if name != item.filename:
        if (
            PurePosixPath(name).suffix.lower()
            != PurePosixPath(item.filename).suffix.lower()
        ):
            raise ValueError(_("Renaming must preserve the attachment extension"))
        if any(
            row["filename"] == name for row in records(problem) if row["id"] != item.id
        ):
            raise ValueError(_("Attachment filename already exists"))
        storage, old_path = item.file.storage, item.file.name
        with item.file.open("rb") as stream:
            if stream.size > THREAD_LIMIT:
                raise ValueError(_("Problem attachment size limit exceeded"))
            # New randomized path; stream storage bytes rather than buffering them.
            save_file(run, item, name, File(stream))
        transaction.on_commit(lambda: cleanup(storage, old_path))
    else:
        item.full_clean()
        item.save(update_fields=["description", "order"])
    return item.id
