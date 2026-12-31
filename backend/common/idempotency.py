"""Exactly-once writes for clients that retry.

The claim row and the write commit together, so a retry either replays the
first answer or runs the write for the first time, never half of each. A
concurrent duplicate waits on its user's row until the first one ends.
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

from .dry_run import is_dry_run
from .error_codes import ErrorCode
from .errors import error_response
from .locking import lock_user
from .models import IdempotencyRecord
from .parsers import is_non_object_body

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY_MAX_LENGTH = IdempotencyRecord._meta.get_field("key").max_length
# Printable and stable, because it is matched by equality: no whitespace,
# controls or look-alike characters.
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]+")
IDEMPOTENCY_KEY_RULE = (
    f"1 to {IDEMPOTENCY_KEY_MAX_LENGTH} characters from A-Z a-z 0-9 . _ : - (no spaces)"
)
IDEMPOTENCY_KEY_INVALID = f"{IDEMPOTENCY_KEY_HEADER} must be {IDEMPOTENCY_KEY_RULE}"
IDEMPOTENCY_KEY_SCHEMA = {
    "type": "string",
    "maxLength": IDEMPOTENCY_KEY_MAX_LENGTH,
    "pattern": f"^{IDEMPOTENCY_KEY_PATTERN.pattern}$",
}
# How long a retry is recognised; the daily purge deletes older rows.
IDEMPOTENCY_RETENTION = timedelta(days=30)

IDEMPOTENCY_PARAMETER = OpenApiParameter(
    name=IDEMPOTENCY_KEY_HEADER,
    type=IDEMPOTENCY_KEY_SCHEMA,
    location=OpenApiParameter.HEADER,
    required=False,
    description="Required with an API key, optional otherwise: one value per "
    f"intended action, {IDEMPOTENCY_KEY_RULE}. A retry with the same body "
    "returns the first result; a different request under the same value is "
    "refused (409).",
)


def is_valid_idempotency_key(raw):
    """Judged as received: ``strip()`` would hide non-ASCII edge whitespace."""
    return len(raw) <= IDEMPOTENCY_KEY_MAX_LENGTH and bool(
        IDEMPOTENCY_KEY_PATTERN.fullmatch(raw)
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


def key_required():
    return error_response(
        ErrorCode.IDEMPOTENCY_KEY_REQUIRED,
        f"{IDEMPOTENCY_KEY_HEADER} header is required",
        status.HTTP_400_BAD_REQUEST,
    )


def _bad_request(message):
    return Response({"error": message}, status=status.HTTP_400_BAD_REQUEST)


def idempotent_write(view):
    """Honour ``Idempotency-Key``, and require it from credentials that ask for it.

    Sits under ``@permission_classes`` so a replay is authorised like a first
    call. A refused write is not remembered: the retry is evaluated afresh.
    """

    @wraps(view)
    def handler(request, *args, **kwargs):
        if request.method in SAFE_METHODS or is_dry_run(view, request):
            return view(request, *args, **kwargs)
        key = request.headers.get(IDEMPOTENCY_KEY_HEADER)
        if key is None:
            if not getattr(request.auth, "requires_idempotency_key", False):
                return view(request, *args, **kwargs)
            return key_required()
        if not is_valid_idempotency_key(key):
            return _bad_request(IDEMPOTENCY_KEY_INVALID)
        # Every non-object body parses to the same placeholder, so two
        # different ones could not be told apart under one key.
        if is_non_object_body(request.data):
            return _bad_request("The request body must be a JSON object")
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
                    return error_response(
                        ErrorCode.IDEMPOTENCY_KEY_REUSED,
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
