"""drf-spectacular hooks for the Cartwright schema (S10).

``only_v1_endpoints`` is the v1-only boundary (owner-approved default D7):
config/urls.py mounts the same urlconfs at legacy ``/api/...`` and at
``/api/v1/...``, and the published contract describes ``/api/v1/...``
only. The hook runs inside every generation -- the live staff-only
endpoint and the ``manage.py spectacular`` CLI alike -- so the two can
never disagree about which paths exist. Generator warnings are NOT
suppressed anywhere: views the generator cannot describe (the
function-based ones) still warn loudly; annotating them is S12.
"""


def only_v1_endpoints(endpoints, **kwargs):
    """Keep only operations under the versioned ``/api/v1/`` prefix."""
    return [
        (path, path_regex, method, callback)
        for path, path_regex, method, callback in endpoints
        if path.startswith("/api/v1/")
    ]
