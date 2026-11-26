"""Standalone settings for the campus upload gateway.

The gateway deliberately has no business database. It only receives uploads,
writes files, and calls the public site's internal prepare/complete APIs.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("BNUSPARKS_GATEWAY_SECRET") or "accelerator-local-only"
DEBUG = False
ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("BNUSPARKS_ACCELERATOR_HOSTS", "bnu.jort.top,127.0.0.1,localhost").split(",")
    if host.strip()
]

INSTALLED_APPS = []
MIDDLEWARE = []
ROOT_URLCONF = "gateway.urls"
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = False
LANGUAGE_CODE = "zh-hans"

MEDIA_ROOT = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_MEDIA_ROOT", BASE_DIR / "data" / "materials")
)
MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
ACCELERATOR_BY_ID = Path(
    os.environ.get("BNUSPARKS_ACCELERATOR_BY_ID", MEDIA_ROOT.parent / "by-id")
)
ACCELERATOR_BY_ID.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_FILE_SIZE = int(
    os.environ.get("MAX_UPLOAD_FILE_SIZE", 50 * 1024 * 1024)
)
DATA_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024

PUBLIC_BASE_URL = (
    os.environ.get("BNUSPARKS_PUBLIC_BASE_URL", "https://bnusparks.cn")
).rstrip("/")
ACCELERATOR_INTERNAL_SECRET = os.environ.get("BNUSPARKS_ACCELERATOR_SECRET", "")
ACCELERATOR_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get(
        "BNUSPARKS_ACCELERATOR_ALLOWED_ORIGINS",
        "https://bnusparks.cn,https://www.bnusparks.cn,http://localhost:8000,http://127.0.0.1:8000",
    ).split(",")
    if origin.strip()
]
