import hashlib
import hmac
import secrets

from django.db import models
from django.utils.translation import gettext_lazy as _

__all__ = ["OrganizationApiKey"]


class OrganizationApiKey(models.Model):
    """A key issued by a superuser that can act on a few organizations only."""

    name = models.CharField(_("name"), max_length=100)
    prefix = models.CharField(max_length=8, unique=True, editable=False)
    secret_hash = models.CharField(max_length=64, editable=False)
    organizations = models.ManyToManyField(
        "judge.Organization",
        related_name="api_keys",
        verbose_name=_("organizations"),
    )
    can_manage_members = models.BooleanField(_("manage members"), default=False)
    can_read_results = models.BooleanField(_("read member results"), default=False)
    can_link_accounts = models.BooleanField(_("verify accounts"), default=False)
    link_return_url = models.URLField(
        _("return URL after linking"),
        blank=True,
        help_text=_("Where a user is sent after agreeing to link their account."),
    )
    is_active = models.BooleanField(_("active"), default=True)
    created_by = models.ForeignKey(
        "judge.Profile",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name=_("created by"),
    )
    created_at = models.DateTimeField(_("created at"), auto_now_add=True)
    last_used_at = models.DateTimeField(_("last used at"), null=True, blank=True)

    class Meta:
        verbose_name = _("organization API key")
        verbose_name_plural = _("organization API keys")

    def __str__(self):
        return f"{self.name} ({self.prefix})"

    @staticmethod
    def digest(secret):
        return hashlib.sha256(secret.encode()).hexdigest()

    def issue(self):
        """Fill prefix and hash; return the full key, which is shown only once."""
        while True:
            prefix = secrets.token_hex(4)
            if not type(self).objects.filter(prefix=prefix).exists():
                break
        secret = secrets.token_urlsafe(32)
        self.prefix = prefix
        self.secret_hash = self.digest(secret)
        return f"lqdoj_{prefix}_{secret}"

    @classmethod
    def from_request(cls, request):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer lqdoj_"):
            return None
        try:
            _scheme, prefix, secret = header[len("Bearer ") :].split("_", 2)
        except ValueError:
            return None
        key = cls.objects.filter(prefix=prefix, is_active=True).first()
        if key and hmac.compare_digest(key.secret_hash, cls.digest(secret)):
            return key
        return None
