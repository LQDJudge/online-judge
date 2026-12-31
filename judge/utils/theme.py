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


# Switch manually between "christmas", "new_year" and None.
ACTIVE_SEASON = "new_year"
NEW_YEAR = 2027
SEASONS = {
    "christmas": ("Giáng_Sinh.jpg", "snow"),
    "new_year": (f"Happy_New_Year_{NEW_YEAR}.png", "fireflies"),
}


def seasonal_background():
    if ACTIVE_SEASON:
        return SAMPLE_BACKGROUNDS_PREFIX + "/" + SEASONS[ACTIVE_SEASON][0]
    return ""


def season_key():
    return f"new_year_{NEW_YEAR}" if ACTIVE_SEASON == "new_year" else ACTIVE_SEASON


@cache_wrapper("seasonal_url", timeout=300)
def seasonal_url(path):
    # Reuse a signed URL across loads so the browser can cache the full image.
    if Background.objects.filter(owner=None, image=path).exists():
        return default_storage.url(path)
    return ""


def seasonal_context(request):
    key = season_key()
    active = bool(key) and request.session.get(f"{key}_mode", True)
    path = seasonal_background()
    url = seasonal_url(path) if active else ""
    return {
        "season": ACTIVE_SEASON,
        "season_year": NEW_YEAR if ACTIVE_SEASON == "new_year" else None,
        "season_icons": (ACTIVE_SEASON or "").replace("_", "-"),
        "season_effect": SEASONS[ACTIVE_SEASON][1] if key else "none",
        "seasonal_mode": active,
        "seasonal_path": path if url else "",
        "seasonal_url": url,
        "seasonal_greeting": active and not request.session.get(f"{key}_greeted"),
    }
