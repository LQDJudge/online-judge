from django.db import models
from django.utils.translation import gettext_lazy as _


class Background(models.Model):
    """A saved wallpaper. Shared samples have no owner."""

    owner = models.ForeignKey(
        "Profile", on_delete=models.CASCADE, related_name="backgrounds", null=True
    )
    image = models.ImageField(_("Image"), unique=True, max_length=255)
    name = models.CharField(_("Name"), max_length=100)
    size = models.PositiveBigIntegerField(_("File size"))
    created = models.DateTimeField(auto_now_add=True)
