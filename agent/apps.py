from importlib import import_module

from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class AgentConfig(AppConfig):
    default_auto_field = "django.db.models.AutoField"
    name = "agent"
    verbose_name = _("Agent")

    def ready(self):
        import_module("agent.signals")
