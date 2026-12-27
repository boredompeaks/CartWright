import csv
import io
import logging
import os
import re
import tempfile
import uuid

from django.core.files import File
from django.core.files.storage import default_storage
from django.http import HttpResponseRedirect, StreamingHttpResponse

try:
    from storages.backends.s3 import S3Storage
except ImportError:  # pragma: no cover - optional dependency
    S3Storage = None

logger = logging.getLogger(__name__)

EXPORT_OFFLOAD_THRESHOLD = 5000
EXPORT_CHUNK_SIZE = 500
CSV_CONTENT_TYPE = "text/csv"
_OFFLOAD_SPOOL_BYTES = 1024 * 1024
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]")


class CsvStreamingResponse(StreamingHttpResponse):
    """Streaming response that also exposes ``content`` once for clients (the
    Django test client) that never consume a streaming body."""

    @property
    def content(self):
        if not hasattr(self, "_consumed_content"):
            self._consumed_content = b"".join(self.streaming_content)
        return self._consumed_content


def _write_row(buffer, writer, row):
    writer.writerow(row)
    chunk = buffer.getvalue()
    buffer.seek(0)
    buffer.truncate(0)
    return chunk


def iter_csv(header, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    yield _write_row(buffer, writer, header)
    for row in rows:
        yield _write_row(buffer, writer, row)


def _sanitize_filename(filename):
    name = os.path.basename(str(filename or "")) or "export.csv"
    return _UNSAFE_FILENAME.sub("_", name)


def csv_stream_response(filename, header, rows):
    response = CsvStreamingResponse(
        iter_csv(header, rows), content_type=CSV_CONTENT_TYPE
    )
    response["Content-Disposition"] = (
        f'attachment; filename="{_sanitize_filename(filename)}"'
    )
    return response


def is_object_storage(storage):
    """S3-compatible storages only; an explicit ``is_object_store`` flag lets
    injected test doubles opt in without the S3 backend."""
    flag = getattr(storage, "is_object_store", None)
    if flag is not None:
        return bool(flag)
    if S3Storage is None:
        return False
    return isinstance(storage, S3Storage)


def _resolve_rows(rows):
    # A callable re-runs the queryset after a failed offload; a plain
    # generator would only replay its exhausted self.
    return rows() if callable(rows) else rows


def export_csv_response_or_offload(
    *,
    filename,
    header,
    rows,
    storage=None,
    row_count_hint=None,
    offload_threshold=EXPORT_OFFLOAD_THRESHOLD,
):
    storage = default_storage if storage is None else storage
    if (
        row_count_hint is not None
        and row_count_hint >= offload_threshold
        and is_object_storage(storage)
    ):
        key = f"exports/{uuid.uuid4().hex}.csv"
        try:
            with tempfile.SpooledTemporaryFile(
                max_size=_OFFLOAD_SPOOL_BYTES, mode="w+b"
            ) as spool:
                text = io.TextIOWrapper(spool, encoding="utf-8", newline="")
                writer = csv.writer(text)
                writer.writerow(header)
                for row in _resolve_rows(rows):
                    writer.writerow(row)
                text.flush()
                text.detach()
                spool.seek(0)
                saved_name = storage.save(key, File(spool, name=key))
            url = storage.url(saved_name)
        except Exception as exc:
            logger.warning(
                "CSV export offload failed (%s); streaming response instead",
                type(exc).__name__,
            )
        else:
            return HttpResponseRedirect(url)
    return csv_stream_response(filename, header, _resolve_rows(rows))
