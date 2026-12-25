"""Settings for an isolated Actions runner and its disposable database."""

import os
import tempfile
from pathlib import Path

from dmoj.settings import *  # noqa: F403

root = Path(tempfile.mkdtemp(prefix="lqdoj-tests-"))
STATIC_ROOT = str(root / "static")
MEDIA_ROOT = str(root / "media")
DMOJ_PROBLEM_DATA_ROOT = str(root / "problems")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.mysql",
        "NAME": "dmoj",
        "HOST": os.environ.get("TEST_DB_HOST", "127.0.0.1"),
        "USER": "root",
        "PASSWORD": os.environ["TEST_DB_PASSWORD"],
        "TEST": {"CHARSET": "utf8mb4", "COLLATION": "utf8mb4_general_ci"},
    }
}
CACHES = {
    "default": {"BACKEND": "judge.cache_handler.CacheHandler"},
    "primary": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}
LANGUAGE_CODE = "en"
POE_API_KEY = "offline-test-placeholder"
CELERY_BROKER_URL_SECRET = "memory://"
CELERY_RESULT_BACKEND_SECRET = "cache+memory://"
COMPRESS_ENABLED = COMPRESS_OFFLINE = False
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
