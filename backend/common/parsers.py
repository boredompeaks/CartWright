"""Central non-object JSON body guard for write endpoints.

DRF's JSON parser happily returns a list/scalar for a non-object body, so
a hand-parsed write view that assumed a dict 500ed on ``.get`` — the
per-endpoint ``_object_body`` sprawl (#72). This parser centralises the
protection: on writes, a non-object JSON body becomes an empty
``.get``-safe placeholder (so an unguarded hand-parsed endpoint reads it
as missing fields and answers its own 400, never a 500 AttributeError).

It is deliberately neither a ``dict`` nor a ``Mapping``: guarded views keep their own
``isinstance(data, dict)`` branch (byte-identical ``{}`` flow), serializer
views keep DRF's shape validation (a list body still fails ``is_valid``
with a 400 rather than becoming a valid empty partial update), and
carriers that merge only into a real object body are unaffected. Valid
objects pass through untouched (plain ``dict``), invalid JSON still
raises DRF's ParseError, and form/multipart parsers are not involved.
Safe/read methods (GET/DELETE/HEAD/OPTIONS) keep the parsed value
unchanged: they carry no object body contract.
"""

from rest_framework.parsers import JSONParser

_SAFE_METHODS = frozenset({"GET", "DELETE", "HEAD", "OPTIONS"})


class _NonObjectBody:
    """Empty, ``.get``-safe placeholder that is neither dict nor Mapping.

    Only ``.get`` is offered — the one read hand-parsed views make —
    because adding ``__getitem__`` would make ``Mapping``'s subclasshook
    claim it and serializer shape validation would accept it as ``{}``.
    """

    def get(self, key, default=None):
        return default

    def __bool__(self):
        return False


def is_non_object_body(data):
    return isinstance(data, _NonObjectBody)


class ObjectJSONParser(JSONParser):
    """JSONParser swapping non-dict write bodies for ``_NonObjectBody``."""

    def parse(self, stream, media_type=None, parser_context=None):
        data = super().parse(stream, media_type, parser_context)
        request = (parser_context or {}).get("request")
        if getattr(request, "method", None) in _SAFE_METHODS:
            return data
        return data if isinstance(data, dict) else _NonObjectBody()
