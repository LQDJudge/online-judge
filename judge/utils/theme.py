from io import BytesIO
from posixpath import split

from django.conf import settings
from django.core.files.storage import default_storage

from PIL import Image, ImageOps

from judge.caching import cache_wrapper
from judge.models import Background

SAMPLE_BACKGROUNDS_PREFIX = "sample_backgrounds"
PERSONAL_BACKGROUNDS_PREFIX = "background_images"


def is_background_path(path):
    folder, filename = split(path)
    return folder in (SAMPLE_BACKGROUNDS_PREFIX, PERSONAL_BACKGROUNDS_PREFIX) or (
        folder == settings.DMOJ_PROFILE_IMAGE_ROOT and filename.startswith("bg_user_")
    )


def is_legacy_background(path, owner_id):
    # Both the old ImageField and direct uploads included the profile ID.
    # Do not grant gallery deletion rights based on a profile reference alone.
    folder, filename = split(path)
    return (
        folder in (settings.DMOJ_PROFILE_IMAGE_ROOT, PERSONAL_BACKGROUNDS_PREFIX)
        and filename.startswith((f"bg_user_{owner_id}.", f"bg_user_{owner_id}_"))
        and "\\" not in filename
    )


@cache_wrapper("background_thumb", timeout=86400)
def background_thumbnail(path):
    # Render only the first frame of older animated wallpapers.
    with default_storage.open(path, "rb") as source, Image.open(source) as image:
        image.thumbnail((360, 360))
        output = BytesIO()
        ImageOps.exif_transpose(image).convert("RGBA").save(output, "WEBP", quality=80)
        return output.getvalue()


# Set to None when the holiday ends. Saved themes never depend on this value.
CHRISTMAS_BACKGROUND = "sample_backgrounds/Giáng_Sinh.jpg"


@cache_wrapper("christmas_url", timeout=300)
def christmas_url(path):
    # Reuse a public sample's signed URL across page loads so the browser can
    # cache the full image. Storage signs links for one hour.
    if Background.objects.filter(owner=None, image=path).exists():
        return default_storage.url(path)
    return ""


def christmas_context(request):
    enabled = bool(CHRISTMAS_BACKGROUND)
    active = enabled and request.session.get("christmas_mode", True)
    url = christmas_url(CHRISTMAS_BACKGROUND) if active else ""
    return {
        "christmas_season": enabled,
        "christmas_mode": active,
        "christmas_path": CHRISTMAS_BACKGROUND if url else "",
        "christmas_url": url,
        "christmas_greeting": active and not request.session.get("christmas_greeted"),
    }
