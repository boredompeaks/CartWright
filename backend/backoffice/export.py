import csv
import io
import os
import re
from decimal import Decimal

from django.http import StreamingHttpResponse

EXPORT_CHUNK_SIZE = 500
CSV_CONTENT_TYPE = "text/csv"
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]")
# Spreadsheets evaluate a cell that opens with one of these.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


class CsvStreamingResponse(StreamingHttpResponse):
    """Streaming response that also exposes ``content`` once for clients (the
    Django test client) that never consume a streaming body."""

    @property
    def content(self):
        if not hasattr(self, "_consumed_content"):
            self._consumed_content = b"".join(self.streaming_content)
        return self._consumed_content


def _safe_cell(value):
    """Quote-prefix text a spreadsheet would run; numbers stay numbers."""
    if value is None or isinstance(value, (bool, int, float, Decimal)):
        return value
    text = str(value)
    return f"'{text}" if text.startswith(_FORMULA_PREFIXES) else text


def _write_row(buffer, writer, row):
    writer.writerow([_safe_cell(value) for value in row])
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
