"""Explicit local-only live-test settings. Never use these on production."""

from dmoj.settings import *

AGENT_ENABLED = True
AGENT_QUEUE = "agent-e2e"
AGENT_CONTROL_QUEUE = "agent-e2e-control"
AGENT_RUN_TIMEOUT = 600
AGENT_STATE_ROOT = str(BASE_DIR) + "/var/agent/e2e"
CELERY_BROKER_URL = CELERY_BROKER_URL_SECRET
CELERY_RESULT_BACKEND = CELERY_RESULT_BACKEND_SECRET
CELERY_TASK_DEFAULT_QUEUE = "agent-e2e-site"
MEDIA_ROOT = str(BASE_DIR) + "/var/agent/e2e-media"
MEDIA_URL = "/agent-e2e-media/"
STORAGES = {
    **STORAGES,
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
}

BRIDGED_JUDGE_ADDRESS = [("localhost", 19999)]
BRIDGED_DJANGO_ADDRESS = [("localhost", 19998)]
BRIDGED_DJANGO_CONNECT = None

AGENT_WORKSPACE_STORAGE_ALIAS = "agent_workspace"
STORAGES["agent_workspace"] = {
    "BACKEND": "django.core.files.storage.FileSystemStorage",
    "OPTIONS": {"location": str(BASE_DIR) + "/var/agent/e2e-backups"},
}
