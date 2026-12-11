"""Central non-object JSON body guard for write endpoints.

DRF's JSON parser happily returns a list/scalar for a non-object body, so
every hand-parsed write view that assumed a dict 500ed on ``.get`` — the
per-endpoint ``_object_body`` sprawl (#72). This parser centralises the
house rule those guards already encode: a non-object JSON body on a write
request reads as the empty object ``{}``, so the endpoint's own
missing-field 400 (or empty-object flow) answers it, byte-identical to
posting ``{}``. Valid objects pass through untouched (plain ``dict``),
invalid JSON still raises DRF's ParseError, and form/multipart parsers
are not involved. Safe/read methods (GET/DELETE/HEAD/OPTIONS) keep the
parsed value unchanged: they carry no object body contract.

The coerced empty body is a ``dict`` subclass, not a plain ``dict``: a
carrier that merges credentials only into a real object body (the refresh
view's cookie merge keys on ``type(body) is dict``) must not treat a
coerced list/scalar as a presented object.
"""

from rest_framework.parsers import JSONParser

_SAFE_METHODS = frozenset({"GET", "DELETE", "HEAD", "OPTIONS"})


class _NonObjectBody(dict):
    """Empty-body marker: reads as ``{}`` but is not a plain ``dict``."""


class ObjectJSONParser(JSONParser):
    """JSONParser that coerces non-dict bodies to empty on writes."""

    def parse(self, stream, media_type=None, parser_context=None):
        data = super().parse(stream, media_type, parser_context)
        request = (parser_context or {}).get("request")
        if getattr(request, "method", None) in _SAFE_METHODS:
            return data
        return data if isinstance(data, dict) else _NonObjectBody()
