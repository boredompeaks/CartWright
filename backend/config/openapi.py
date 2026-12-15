"""drf-spectacular hooks for the Cartwright schema (S10).

``only_v1_endpoints`` is the v1-only boundary (owner-approved default D7):
config/urls.py mounts the same urlconfs at legacy ``/api/...`` and at
``/api/v1/...``, and the published contract describes ``/api/v1/...``
only. The hook runs inside every generation -- the live staff-only
endpoint and the ``manage.py spectacular`` CLI alike -- so the two can
never disagree about which paths exist. Generator warnings are NOT
suppressed anywhere. S12 annotated the function-based/APIView views the
generator could not describe, so the remaining warnings are deliberate:
``SessionCartCSRFAuthentication`` is a pure CSRF gate that authenticates
nobody (``common.authentication``), so it carries no security scheme, and
the operationId collision warnings are the pre-S10 numeral-suffix
resolution, kept so published operationIds do not change.
"""

# The one wire shape every error takes (common/errors.py), declared as a
# component in SPECTACULAR_SETTINGS["APPEND_COMPONENTS"]. A dict response in
# @extend_schema bypasses serializer resolution and is emitted verbatim, so
# this ``$ref`` is how annotated operations point at that component instead
# of restating (and eventually drifting from) the envelope shape.
ERROR_ENVELOPE_REF = {"$ref": "#/components/schemas/ErrorEnvelope"}


def only_v1_endpoints(endpoints, **kwargs):
    """Keep only operations under the versioned ``/api/v1/`` prefix."""
    return [
        (path, path_regex, method, callback)
        for path, path_regex, method, callback in endpoints
        if path.startswith("/api/v1/")
    ]
