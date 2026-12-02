"""Private, bounded attachment snapshots; existing My Files remain reusable."""

import base64
import hashlib
import io
import ipaddress
import os
import re
import socket
import time
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from django.conf import settings
from django.core.files.storage import default_storage
from django.db.models import Count, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from PIL import Image, ImageOps, UnidentifiedImageError
import requests
from urllib3.exceptions import HTTPError as HTTPStreamError

from agent.archive import inspect_archive
from agent.sandbox_paths import attachments as sandbox_attachments
from agent.models import AgentAttachment, AgentRun
from judge.views.custom_file_upload import get_user_files, get_user_storage_path

MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_IMAGE_BYTES = 100 * 1024 * 1024
MAX_GOAL_BYTES = 500 * 1024 * 1024
IMAGE_FORMATS = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}
EXTENSIONS = {
    "zip": ".zip",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def attachment_path(attachment_id):
    return (
        Path(settings.AGENT_STATE_ROOT).resolve()
        / "uploads"
        / (uuid.UUID(str(attachment_id)).hex + ".bin")
    )


def sandbox_name(attachment):
    return attachment.id.hex + EXTENSIONS.get(attachment.mime_type, ".zip")


def attachment_data(attachment, sandbox=False):
    result = {
        "id": str(attachment.id),
        "name": attachment.name,
        "kind": attachment.kind,
        "size": attachment.size,
        "url": (
            None
            if attachment.expired_at
            else reverse("agent:attachment", args=[attachment.id])
        ),
        "expired": attachment.expired_at is not None,
        "expires_at": (
            (
                attachment.created_at
                + timedelta(days=settings.AGENT_ATTACHMENT_RETENTION_DAYS)
            ).isoformat()
            if attachment.created_at
            else None
        ),
    }
    if sandbox and not attachment.expired_at:
        result["path"] = (
            sandbox_attachments(attachment.goal_id) + "/" + sandbox_name(attachment)
        )
    return result


def prepare_file(name, stream, my_file="", deadline=None):
    name = Path(name).name
    extension = Path(name).suffix.lower()
    if (
        extension not in (".zip", ".png", ".jpg", ".jpeg", ".webp", ".gif")
        or len(name) > 255
        or any(ord(char) < 32 for char in name)
    ):
        raise ValueError(_("Attach a ZIP, PNG, JPEG, WebP or GIF file."))
    attachment_id = uuid.uuid4()
    path = attachment_path(attachment_id)
    path.parent.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.mkdir(exist_ok=True, mode=0o700)
    maximum = MAX_FILE_BYTES if extension == ".zip" else MAX_IMAGE_BYTES
    size, digest = 0, hashlib.sha256()
    try:
        try:
            stream.seek(0)
        except OSError:
            pass
        reader = getattr(stream, "read1", stream.read)
        with os.fdopen(
            os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as output:
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    raise ValueError(_("File download timed out."))
                chunk = reader(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > maximum:
                    raise ValueError(_("Files may be up to 100 MiB."))
                digest.update(chunk)
                output.write(chunk)
        if not size:
            raise ValueError(_("The attachment is empty."))
        if extension == ".zip":
            with zipfile.ZipFile(path) as archive:
                try:
                    inspect_archive(archive)
                except ValueError as error:
                    raise ValueError(
                        _("The attachment is not a valid ZIP or image.")
                    ) from error
            kind, mime = "zip", "application/zip"
        else:
            with Image.open(path) as image:
                if (
                    image.format not in IMAGE_FORMATS
                    or image.width * image.height > 20000000
                ):
                    raise ValueError(
                        _("Choose an image with at most 20 million pixels.")
                    )
                mime = IMAGE_FORMATS[image.format]
                image.verify()
            kind = "image"
        return AgentAttachment(
            id=attachment_id,
            name=name,
            kind=kind,
            mime_type=mime,
            size=size,
            sha256=digest.hexdigest(),
            my_file=my_file,
        )
    except (
        zipfile.BadZipFile,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
    ) as error:
        path.unlink(missing_ok=True)
        raise ValueError(_("The attachment is not a valid ZIP or image.")) from error
    except Exception:
        path.unlink(missing_ok=True)
        raise


def discard_prepared(prepared):
    for attachment in prepared:
        attachment_path(attachment.id).unlink(missing_ok=True)


def prepare_attachments(request):
    uploads = request.FILES.getlist("attachment")
    selected = [name for name in request.POST.getlist("my_file") if name]
    if len(uploads) + len(selected) > 4:
        raise ValueError(_("Attach at most four files per message."))
    prepared = []
    try:
        if selected:
            allowed = {file["name"] for file in get_user_files(request.user.username)}
            if any(name not in allowed or Path(name).name != name for name in selected):
                raise ValueError(_("Choose a file from your own My Files library."))
        for upload in uploads:
            prepared.append(prepare_file(upload.name, upload))
        for name in selected:
            with default_storage.open(
                get_user_storage_path(request.user.username) + "/" + name, "rb"
            ) as stream:
                prepared.append(prepare_file(name, stream, my_file=name))
        return prepared
    except OSError as error:
        discard_prepared(prepared)
        raise ValueError(_("The selected file is no longer available.")) from error
    except Exception:
        discard_prepared(prepared)
        raise


def save_attachments(goal, run, prepared):
    usage = goal.attachments.filter(expired_at__isnull=True).aggregate(
        count=Count("id"), size=Sum("size")
    )
    if (
        usage["count"] + len(prepared) > 20
        or (usage["size"] or 0) + sum(item.size for item in prepared) > MAX_GOAL_BYTES
    ):
        raise ValueError(
            _(
                "This conversation has reached its attachment limit (20 files or 500 MiB)."
            )
        )
    for attachment in prepared:
        attachment.goal, attachment.run = goal, run
    AgentAttachment.objects.bulk_create(prepared)


def stage_attachments(goal_id, destination):
    destination = Path(destination)
    destination.mkdir(mode=0o700)
    for attachment in AgentAttachment.objects.filter(
        goal_id=goal_id, expired_at__isnull=True
    ):
        source = attachment_path(attachment.id)
        os.link(source, destination / sandbox_name(attachment))


def prompt_images(run_id):
    images = []
    for attachment in AgentAttachment.objects.filter(
        run_id=run_id, kind="image", expired_at__isnull=True
    ).order_by("created_at"):
        with Image.open(attachment_path(attachment.id)) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((2048, 2048))
            rgba = image.convert("RGBA")
            converted = Image.new("RGB", image.size, "white")
            converted.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            converted.save(output, format="JPEG", quality=90)
            images.append(
                {
                    "type": "image",
                    "data": base64.b64encode(output.getvalue()).decode(),
                    "mimeType": "image/jpeg",
                }
            )
    return images


def s3_host(host):
    return bool(
        re.fullmatch(
            r"(?:[a-z0-9.-]+\.)?s3(?:[.-](?:dualstack\.)?[a-z0-9-]+)?\.amazonaws\.com",
            host or "",
        )
        or re.fullmatch(
            r"(?:[a-z0-9.-]+\.)?[a-f0-9]{32}\.r2\.cloudflarestorage\.com", host or ""
        )
    )


def own_file_from_url(user, value):
    parsed = urlsplit(value)
    files = get_user_files(user.username)
    decoded = unquote(parsed.path)
    for item in files:
        known = urlsplit(item["url"])
        if (
            parsed.scheme == known.scheme
            and parsed.scheme in ("", "http", "https")
            and parsed.netloc == known.netloc
            and decoded == unquote(known.path)
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
        ):
            return item["name"]
    bucket = getattr(default_storage, "bucket_name", "")
    is_own_bucket = bucket and (
        (parsed.scheme == "s3" and parsed.netloc == bucket)
        or (
            parsed.scheme == "https"
            and s3_host(parsed.hostname)
            and (
                parsed.hostname.startswith(bucket + ".")
                or decoded.startswith("/" + bucket + "/")
            )
        )
    )
    if is_own_bucket:
        prefix = get_user_storage_path(user.username) + "/"
        for item in files:
            if decoded.endswith("/" + prefix + item["name"]):
                return item["name"]
    return None


def check_download_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.port not in (None, 443)
        or not s3_host(parsed.hostname)
    ):
        raise ValueError(_("Use a My Files URL or an HTTPS S3/R2 object URL."))
    addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(item[4][0]).is_global for item in addresses
    ):
        raise ValueError(_("The download host must resolve to public addresses."))


def download_file(run, args):
    value = args.get("url")
    if not isinstance(value, str) or not 1 <= len(value) <= 8192:
        raise ValueError(_("Provide a valid file URL."))
    own_name = own_file_from_url(run.goal.owner, value)
    prepared = None
    staged = None
    completed = False
    deadline = time.monotonic() + 60
    try:
        if own_name:
            with default_storage.open(
                get_user_storage_path(run.goal.owner.username) + "/" + own_name, "rb"
            ) as source:
                prepared = prepare_file(own_name, source, my_file=own_name)
        else:
            if value.startswith("s3://"):
                parsed = urlsplit(value)
                value = "https://s3.amazonaws.com/" + parsed.netloc + parsed.path
            for attempt in range(4):
                check_download_url(value)
                with requests.get(
                    value,
                    stream=True,
                    allow_redirects=False,
                    timeout=(10, 20),
                    headers={"Accept-Encoding": "identity"},
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        value = urljoin(value, response.headers.get("Location", ""))
                        continue
                    if response.status_code != 200:
                        raise ValueError(
                            _(
                                "The object could not be downloaded. For private objects, provide a valid presigned URL."
                            )
                        )
                    if int(response.headers.get("Content-Length", 0)) > MAX_FILE_BYTES:
                        raise ValueError(_("The downloaded file exceeds 100 MiB."))
                    name = (
                        args.get("filename")
                        or unquote(urlsplit(value).path).rsplit("/", 1)[-1]
                    )
                    if not isinstance(name, str):
                        raise ValueError(_("Provide a valid filename."))
                    prepared = prepare_file(name, response.raw, deadline=deadline)
                    break
            if prepared is None:
                raise ValueError(_("Too many download redirects."))
        if not AgentRun.objects.filter(
            id=run.id,
            status="running",
            cancel_requested=False,
            expires_at__gt=timezone.now(),
            goal__owner__is_active=True,
            goal__owner__is_superuser=True,
        ).exists():
            raise ValueError(_("Run is no longer active"))
        save_attachments(run.goal, run, [prepared])
        directory = (
            Path(settings.AGENT_STATE_ROOT).resolve()
            / ("r" + run.id.hex[:12])
            / "attachments"
        )
        if directory.is_dir():
            staged = directory / sandbox_name(prepared)
            os.link(attachment_path(prepared.id), staged)
        result = attachment_data(prepared, sandbox=True)
        completed = True
        return result
    except (
        requests.RequestException,
        HTTPStreamError,
        socket.gaierror,
        OSError,
    ) as error:
        raise ValueError(
            _("File download failed. Check the object URL and try again.")
        ) from error
    finally:
        if prepared is not None and not completed:
            discard_prepared([prepared])
            if staged is not None:
                staged.unlink(missing_ok=True)
