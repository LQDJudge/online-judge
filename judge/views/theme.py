import logging
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Q
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.utils.translation import gettext as _, ngettext
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from PIL import Image

from judge.models import Background, DYNAMIC_EFFECT_CHOICES, Profile
from judge.utils import theme
from judge.utils.ratelimit import ratelimit
from judge.utils.theme import (
    PERSONAL_BACKGROUNDS_PREFIX,
    SAMPLE_BACKGROUNDS_PREFIX,
    background_thumbnail,
)
from judge.views.custom_file_upload import get_user_files, get_user_storage_usage

logger = logging.getLogger(__name__)


class ThemeSettingsView(LoginRequiredMixin, TemplateView):
    template_name = "user/theme-settings.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.profile
        context.update(
            profile=profile,
            title=_("Theme Settings"),
            personal=Background.objects.filter(owner=profile).order_by("-pk"),
            samples=Background.objects.filter(owner=None).order_by("name", "pk"),
            storage=get_user_storage_usage(
                self.request.user.username, self.request.user
            ),
            dynamic_effects=DYNAMIC_EFFECT_CHOICES,
            use_darkmode=self.request.session.get("darkmode", False),
            is_superuser=self.request.user.is_superuser,
        )
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "update_effect":
            effect = request.POST.get("dynamic_effect", "none")
            if effect in dict(DYNAMIC_EFFECT_CHOICES):
                _restore_theme(request)
                request.profile.dynamic_effect = effect
                request.profile.save(update_fields=["dynamic_effect"])
        return HttpResponseRedirect(reverse("theme_settings"))


def _restore_theme(request):
    if theme.CHRISTMAS_BACKGROUND:
        request.session["christmas_mode"] = False


@require_POST
def christmas(request):
    if not theme.CHRISTMAS_BACKGROUND:
        raise Http404
    state = request.POST.get("state")
    if state == "greet":
        show = not request.session.get("christmas_greeted") and request.session.get(
            "christmas_mode", True
        )
        request.session["christmas_greeted"] = True
        return JsonResponse({"show": show})
    if state not in ("on", "off"):
        return _error(_("Invalid request data"))
    request.session["christmas_mode"] = state == "on"
    request.session["christmas_greeted"] = True
    return JsonResponse(theme.christmas_context(request))


@login_required
def thumbnail(request, pk):
    bg = get_object_or_404(Background, Q(owner=None) | Q(owner=request.profile), pk=pk)
    try:
        data = background_thumbnail(bg.image.name)
    except (OSError, ValueError, Image.DecompressionBombError):
        raise Http404
    response = HttpResponse(data, content_type="image/webp")
    patch_cache_control(response, private=True, max_age=3600)
    return response


def _error(message, status=400):
    return JsonResponse({"error": message}, status=status)


def _select(request, path, *, only_if_selected=None):
    profile = request.profile
    selection = Profile.objects.filter(pk=profile.pk)
    if only_if_selected is not None:
        selection = selection.filter(background_image=only_if_selected)
    if not selection.update(background_image=path):
        return
    _restore_theme(request)
    Profile.dirty_cache(profile.pk)
    transaction.on_commit(lambda: Profile.dirty_cache(profile.pk))


def _upload(request, sample):
    upload = request.FILES.get("image")
    limit = 10 if sample else 5
    if not upload or upload.size > limit * 1024 * 1024:
        return _error(_("Choose an image up to %(limit)s MB.") % {"limit": limit})

    formats = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
    if sample:
        formats["GIF"] = ".gif"
    try:
        with Image.open(upload, formats=list(formats)) as image:
            extension = formats[image.format]
            if not sample and getattr(image, "is_animated", False):
                return _error(_("Choose a still image for your background."))
            content_type = Image.MIME[image.format]
            # verify() alone accepts JPEGs with missing pixel data. Decode the
            # first frame at thumbnail resolution before replacing a selection.
            image.thumbnail((360, 360))
            image.load()
        upload.seek(0)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return _error(_("Invalid or unsupported image."))

    if not sample:
        get_user_files.dirty(request.user.username)
        usage = get_user_storage_usage(request.user.username, request.user)
        if usage["count"] >= settings.DMOJ_MAX_FILES_PER_USER:
            return _error(_("File limit reached. Delete a file or background first."))
        if usage["used"] + upload.size > usage["max"]:
            return _error(
                _("Storage limit reached. Delete a file or background first.")
            )

    folder = SAMPLE_BACKGROUNDS_PREFIX if sample else PERSONAL_BACKGROUNDS_PREFIX
    upload.content_type = content_type
    path = default_storage.save(f"{folder}/{uuid4().hex}{extension}", upload)
    try:
        bg = Background.objects.create(
            owner=None if sample else request.profile,
            image=path,
            name=Path(upload.name).stem.strip()[:100] or _("Background"),
            size=upload.size,
        )
        if not sample:
            _select(request, path)
    except Exception:
        default_storage.delete(path)
        raise
    return JsonResponse({"id": bg.pk})


def _remove_file(path):
    try:
        default_storage.delete(path)
        background_thumbnail.dirty(path)
    except Exception:
        logger.exception("Failed to remove background file %s", path)


def _delete_prompt(bg, count):
    message = _("Delete “%(name)s”?") % {"name": bg.name}
    if count:
        message += "\n" + ngettext(
            "This will clear the background for %(count)d user.",
            "This will clear the background for %(count)d users.",
            count,
        ) % {"count": count}
    else:
        message += "\n" + _("No one has selected this background.")
    if bg.image.name == theme.CHRISTMAS_BACKGROUND:
        message += "\n" + _("Christmas mode will also lose its background.")
    message += "\n" + _("This cannot be undone.")
    return JsonResponse({"confirmation": message, "count": count})


@login_required
@require_POST
@ratelimit(key="user", rate="60/m")
@transaction.atomic
def manage_background(request):
    action = request.POST.get("action")
    profile = request.profile
    if action == "upload":
        # Serialize with My Files quota checks.
        Profile.objects.select_for_update().values_list("pk", flat=True).get(
            pk=profile.pk
        )
    if action in ("upload", "upload_sample"):
        sample = action == "upload_sample"
        if sample and not request.user.is_superuser:
            return _error(_("Permission denied"), 403)
        return _upload(request, sample)
    if action == "clear":
        _select(request, "")
        return JsonResponse({"success": True})

    try:
        pk = int(request.POST.get("id", ""))
    except ValueError:
        return _error(_("Invalid request data"))
    if not 0 < pk <= 2147483647:
        return _error(_("Invalid request data"))
    bg = get_object_or_404(
        Background.objects.select_for_update(),
        Q(owner=None) | Q(owner=profile),
        pk=pk,
    )
    path = bg.image.name
    if action == "select":
        _select(request, path)
        return JsonResponse({"success": True})
    if bg.owner_id is None and not request.user.is_superuser:
        return _error(_("Permission denied"), 403)
    if action == "rename":
        name = request.POST.get("name", "").strip()
        if not name or len(name) > 100:
            return _error(_("Enter a name between 1 and 100 characters."))
        bg.name = name
        bg.save(update_fields=["name"])
        return JsonResponse({"name": name})
    if action in ("preview_delete", "delete"):
        if bg.owner_id is None:
            users = Profile.objects.filter(background_image=path)
            if action == "preview_delete":
                return _delete_prompt(bg, users.count())
            # Selection takes the same background lock before updating a profile.
            ids = list(users.select_for_update().values_list("pk", flat=True))
            if request.POST.get("confirmed_count") != str(len(ids)):
                return _delete_prompt(bg, len(ids))
            if ids:
                users.update(background_image="")
                transaction.on_commit(lambda: Profile.dirty_cache(*ids))
            if path == theme.CHRISTMAS_BACKGROUND:
                transaction.on_commit(lambda: theme.christmas_url.dirty(path))
        elif action == "preview_delete":
            return _error(_("Invalid request data"))
        else:
            _select(request, "", only_if_selected=path)
        bg.delete()
        transaction.on_commit(lambda: _remove_file(path))
        return JsonResponse({"success": True})
    return _error(_("Invalid request data"))


@login_required
def toggle_darkmode_ajax(request):
    """AJAX endpoint to set dark mode."""
    if request.method != "POST":
        return HttpResponseBadRequest()

    # Check if a specific mode is requested
    mode = request.POST.get("mode")
    if mode == "dark":
        request.session["darkmode"] = True
    elif mode == "light":
        request.session["darkmode"] = False
    else:
        # Fallback: toggle if no mode specified
        current = request.session.get("darkmode", False)
        request.session["darkmode"] = not current

    return JsonResponse({"darkmode": request.session.get("darkmode", False)})
