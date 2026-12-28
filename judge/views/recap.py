from functools import cache

from django.core.files.storage import default_storage
from django.http import HttpResponseNotFound
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.decorators.vary import vary_on_cookie

from judge.models import RecapEdition, RecapSnapshot
from judge.services.recap.slides import select_slides


def recap_media(filename):
    path = f"recap/2026/{filename}"
    if not hasattr(default_storage, "bucket_name"):
        return default_storage.url(path)

    # CDN challenges can block cross-origin canvas exports. Use R2's CORS
    # rules directly, without changing how other site media is delivered.
    location = default_storage.location.strip("/")
    return default_storage.connection.meta.client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": default_storage.bucket_name,
            "Key": f"{location}/{path}" if location else path,
        },
        ExpiresIn=3600,
    )


@never_cache
@vary_on_cookie
@require_safe
def recap(request):
    edition = RecapEdition.objects.filter(
        is_live=True, is_ready=True, year=2026
    ).first()
    if not edition:
        return HttpResponseNotFound()
    profile = (
        request.profile
        if request.user.is_authenticated and request.user.is_active
        else None
    )
    snapshot = None
    if profile:
        snapshot = RecapSnapshot.objects.filter(
            edition=edition, profile=profile
        ).first()
    return render(
        request,
        "recap.html",
        {
            "title": _("LQDOJ Year in Review"),
            "media": cache(recap_media),
            "slides": select_slides(edition, profile, snapshot),
        },
    )
