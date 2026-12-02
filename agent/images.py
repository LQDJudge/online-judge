"""Upload validated images into the site's ordinary PageDown storage."""

import uuid
from pathlib import PurePosixPath

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.utils.translation import gettext as _

from pagedown.forms import ImageUploadForm

from agent.problem_attachments import filename


def image_size_limit():
    return getattr(settings, "PAGEDOWN_IMAGE_UPLOAD_MAX_SIZE", 5 * 1024 * 1024)


def upload_image(run, args):
    if not getattr(settings, "PAGEDOWN_IMAGE_UPLOAD_ENABLED", False):
        raise ValueError(_("Image upload is disabled"))
    upload = getattr(run, "_attachment_upload", None)
    if upload is None or args.get("sha256") != upload.sha256:
        raise ValueError(_("Invalid attachment content"))
    if not 0 < upload.size <= image_size_limit():
        raise ValueError(_("File size exceeds maximum allowed"))
    name = filename(args.get("filename"))
    image_file = UploadedFile(upload.stream, name=name, size=upload.size)
    form = ImageUploadForm(files={"image": image_file})
    if not form.is_valid():
        raise ValueError("; ".join(str(error) for error in form.errors["image"]))
    image = form.cleaned_data["image"].image
    width, height = image.size
    # Retain PageDown's formats/validation while bounding decoding resources.
    if width * height > 20000000:
        raise ValueError(_("Choose an image with at most 20 million pixels."))
    prefix = getattr(settings, "PAGEDOWN_IMAGE_UPLOAD_PATH", "pagedown-uploads")
    key = str(PurePosixPath(prefix) / uuid.uuid4().hex / name)
    image_file.seek(0)
    saved = default_storage.save(key, image_file)
    run._created_attachment_files.append((default_storage, saved))
    url = default_storage.url(saved)
    return {
        "url": url,
        "markdown": "![%s](<%s>)" % (_("Image"), url),
        "filename": name,
        "size": upload.size,
        "sha256": upload.sha256,
        "width": width,
        "height": height,
        "content_type": image_file.content_type,
    }
