"""Exactly-once writes for clients that retry.

The claim row and the write commit together, so a retry either replays the
first answer or runs the write for the first time, never half of each. A
concurrent duplicate waits on the unique constraint until the first one ends.
"""

import hashlib
import json
import re
from datetime import timedelta
from functools import wraps

from django.core.files import File
from django.db import IntegrityError, transaction
from django.http import QueryDict
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter
from rest_framework import status
from rest_framework.permissions import SAFE_METHODS
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from orders.locking import lock_user

from .dry_run import is_dry_run
from .models import IdempotencyRecord

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY_MAX_LENGTH = IdempotencyRecord._meta.get_field("key").max_length
# Printable and stable, because it is matched by equality: no whitespace,
# controls or look-alike characters.
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]+")
# How long a retry is recognised; the daily purge deletes older rows.
IDEMPOTENCY_RETENTION = timedelta(days=30)

IDEMPOTENCY_PARAMETER = OpenApiParameter(
    name=IDEMPOTENCY_KEY_HEADER,
    type=str,
    location=OpenApiParameter.HEADER,
    required=False,
    description="Required with an API key, optional otherwise: one value per "
    "intended action. A retry with the same body returns the first result; a "
    "different request under the same value is refused (409).",
)


def expired_records():
    cutoff = timezone.now() - IDEMPOTENCY_RETENTION
    return IdempotencyRecord.objects.filter(created_at__lt=cutoff)


def _canonical(value):
    if not isinstance(value, File):
        return str(value)
    # ``str`` of an upload is its name alone, so two images would look alike.
    digest = hashlib.sha256()
    for chunk in value.chunks():
        digest.update(chunk)
    value.seek(0)
    return [value.name, digest.hexdigest()]


def _fingerprint(request):
    data = request.data
    if isinstance(data, QueryDict):
        data = dict(data.lists())
    canonical = json.dumps(
        [request.method, request.get_full_path(), data],
        sort_keys=True,
        default=_canonical,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _error(message, code):
    return Response({"error": message}, status=code)


def idempotent_write(view):
    """Honour ``Idempotency-Key``, and require it from credentials that ask for it.

    Sits under ``@permission_classes`` so a replay is authorised like a first
    call. A refused write is not remembered: the retry is evaluated afresh.
    """

    @wraps(view)
    def handler(request, *args, **kwargs):
        if request.method in SAFE_METHODS or is_dry_run(view, request):
            return view(request, *args, **kwargs)
        key = (request.headers.get(IDEMPOTENCY_KEY_HEADER) or "").strip()
        if not key:
            if not getattr(request.auth, "requires_idempotency_key", False):
                return view(request, *args, **kwargs)
            return _error(
                f"{IDEMPOTENCY_KEY_HEADER} header is required",
                status.HTTP_400_BAD_REQUEST,
            )
        if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH or not (
            IDEMPOTENCY_KEY_PATTERN.fullmatch(key)
        ):
            return _error(
                f"{IDEMPOTENCY_KEY_HEADER} is not valid", status.HTTP_400_BAD_REQUEST
            )
        fingerprint = _fingerprint(request)
        with transaction.atomic():
            # The record's user FK locks this row at COMMIT, and User is outermost.
            lock_user(request.user)
            try:
                with transaction.atomic():
                    record = IdempotencyRecord.objects.create(
                        user=request.user, key=key, fingerprint=fingerprint
                    )
            except IntegrityError:
                record = IdempotencyRecord.objects.get(user=request.user, key=key)
                if record.fingerprint != fingerprint:
                    return _error(
                        f"{IDEMPOTENCY_KEY_HEADER} was already used for a "
                        "different request",
                        status.HTTP_409_CONFLICT,
                    )
                return Response(record.body, status=record.status_code)
            response = view(request, *args, **kwargs)
            if response.status_code >= 400:
                transaction.set_rollback(True)
                return response
            record.status_code = response.status_code
            if response.data is not None:
                record.body = json.loads(JSONRenderer().render(response.data))
            record.save(update_fields=["status_code", "body"])
        return response

    return handler
