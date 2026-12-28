"""Static files, media storage and upload limits."""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from .core import DEBUG
from .env import BASE_DIR, _env_dotted_path, _env_int

STATIC_URL = "static/"

# collectstatic needs a destination; env-driven because container and host
# deployments differ, with the conventional in-backend default.
STATIC_ROOT = os.getenv("DJANGO_STATIC_ROOT") or str(BASE_DIR / "staticfiles")

# USE_FINDERS follows DEBUG so a dev server finds assets without collectstatic;
# production reads only STATIC_ROOT.
WHITENOISE_USE_FINDERS = DEBUG

WHITENOISE_AUTOREFRESH = DEBUG
MEDIA_URL = "/media/"

# Uploads are MEDIA, not STATIC; MEDIA_ROOT is env-driven because a container
# volume and a host deployment differ.
MEDIA_ROOT = Path(os.getenv("DJANGO_MEDIA_ROOT") or (BASE_DIR / "media"))

# STORAGES makes the media backend env-switchable with no code change. Defaults
# are Django's own; staticfiles deliberately stays StaticFilesStorage because
# whitenoise serves collectstatic's output.
MEDIA_BACKEND = _env_dotted_path(
    "DJANGO_MEDIA_BACKEND", "django.core.files.storage.FileSystemStorage"
)

# Object-storage options for the S3-compatible backend (R2 or S3). No bucket,
# credential or endpoint lives in the repo; selecting this backend without a
# bucket is refused at boot.
_S3_MEDIA_BACKEND = "storages.backends.s3.S3Storage"


def _env_media_storage_options(backend):
    """STORAGES options for the media backend.

    Only the S3 backend carries any; an unset endpoint means AWS itself, and
    ``file_overwrite=False`` matches FileSystemStorage's collision behaviour.
    """
    if backend != _S3_MEDIA_BACKEND:
        return {}
    bucket = (os.getenv("AWS_STORAGE_BUCKET_NAME") or "").strip()
    if not bucket:
        raise ImproperlyConfigured(
            "DJANGO_MEDIA_BACKEND selects the S3-compatible storage backend "
            "but AWS_STORAGE_BUCKET_NAME is unset or empty; set it (see "
            ".env.reference) or point DJANGO_MEDIA_BACKEND at another backend."
        )
    options = {
        "bucket_name": bucket,
        "file_overwrite": False,
    }
    for env_name, option_name in (
        ("AWS_S3_ENDPOINT_URL", "endpoint_url"),
        ("AWS_S3_REGION_NAME", "region_name"),
        ("AWS_ACCESS_KEY_ID", "access_key"),
        ("AWS_SECRET_ACCESS_KEY", "secret_key"),
        ("AWS_S3_CUSTOM_DOMAIN", "custom_domain"),
    ):
        value = (os.getenv(env_name) or "").strip()
        if value:
            options[option_name] = value
    return options


STORAGES = {
    "default": {
        "BACKEND": MEDIA_BACKEND,
        "OPTIONS": _env_media_storage_options(MEDIA_BACKEND),
    },
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# Product image size ceiling in MB, enforced on every upload surface; a
# deployment raising it should raise its web server body limit too.
MAX_UPLOAD_MB = _env_int("MAX_UPLOAD_MB", 5)
