"""drf-spectacular hooks for the Cartwright schema (S10).

``only_v1_endpoints`` is the v1-only boundary (owner-approved default D7):
the published contract describes ``/api/v1/...`` only, and the hook stays as
a permanent guard after the legacy mount's removal (cutover plan §7).
The hook runs inside every generation -- the live staff-only
endpoint and the ``manage.py spectacular`` CLI alike -- so the two can
never disagree about which paths exist. Generator warnings are NOT
suppressed anywhere. S12 annotated the function-based/APIView views the
generator could not describe, so the remaining warnings are deliberate:
``SessionCartCSRFAuthentication`` is a pure CSRF gate that authenticates
nobody (``common.authentication``), so it carries no security scheme, and
the operationId collision warnings are the pre-S10 numeral-suffix
resolution, kept so published operationIds do not change.
"""

from django.core.exceptions import ImproperlyConfigured
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from config.api_docs import RESPONSE_NOTES

# The one wire shape every error takes (common/errors.py), declared as a
# component in SPECTACULAR_SETTINGS["APPEND_COMPONENTS"]. A dict response in
# @extend_schema bypasses serializer resolution and is emitted verbatim, so
# this ``$ref`` is how annotated operations point at that component instead
# of restating (and eventually drifting from) the envelope shape.
ERROR_ENVELOPE_REF = {"$ref": "#/components/schemas/ErrorEnvelope"}


def enum_ref_schema(component_name):
    """Schema for a value whose vocabulary is an already-published enum.

    ``allOf`` around the single ``$ref`` keeps the reference readable beside
    sibling keywords (``readOnly``, descriptions) that OAS 3.0 would ignore
    next to a bare ``$ref``.
    """
    return {"allOf": [{"$ref": f"#/components/schemas/{component_name}"}]}


def enum_ref_field(component_name, **kwargs):
    """A plain ``CharField`` published as a reference to an enum component.

    Runtime behaviour is untouched -- this is still the same ``CharField`` --
    only the generated schema is swapped in. Use it where the vocabulary
    already has a component, so the document never mints a second, identical
    enum (and never renames the first one through enum-name postprocessing).

    The annotation lives on a per-component subclass, not the instance:
    DRF deep-copies serializer fields (reconstructing them from their class),
    so instance attributes would be silently dropped before schema generation.
    """
    field_class = type(f"{component_name}RefField", (serializers.CharField,), {})
    extend_schema_field(enum_ref_schema(component_name))(field_class)
    return field_class(**kwargs)


def only_v1_endpoints(endpoints, **kwargs):
    """Keep only operations under the versioned ``/api/v1/`` prefix."""
    return [
        (path, path_regex, method, callback)
        for path, path_regex, method, callback in endpoints
        if path.startswith("/api/v1/")
    ]


def type_blank_string_alternatives(result, generator, request, public):
    """OAS 3.0: give blank-string ``oneOf`` alternatives a top-level type.

    drf-spectacular renders a blank-able, format/pattern-constrained string as
    ``oneOf[<typed string>, {type: string, maxLength: 0}]``. The alternative is
    accurate (DRF really accepts the empty string), but without a top-level
    ``type`` OAS 3.0 clients read the property as untyped and a sibling
    ``nullable: true`` is a no-op (the product ``slug`` fields, ``Register.email``).
    Declare the shared string type and keep both alternatives.
    """
    blank = {"type": "string", "maxLength": 0}

    def type_node(node):
        if isinstance(node, dict):
            alternatives = node.get("oneOf")
            if (
                isinstance(alternatives, list)
                and len(alternatives) == 2
                and isinstance(alternatives[0], dict)
                and alternatives[0].get("type") == "string"
                and alternatives[1] == blank
            ):
                node.setdefault("type", "string")
            for value in node.values():
                type_node(value)
        elif isinstance(node, list):
            for value in node:
                type_node(value)

    type_node(result)
    return result


# Older spellings that mount the same views as their canonical path.
DEPRECATED_ALIASES = (
    "/api/v1/store/orders/guest-claim/",
    "/api/v1/store/orders/guest-claim-account/",
    "/api/v1/store/orders/guest-recovery/",
    "/api/v1/store/products/inventory/adjustments/",
)


def deprecate_aliases(result, generator, request, public):
    """Flag alias paths; a view-level flag would mark the canonical path too."""
    for path in DEPRECATED_ALIASES:
        for operation in result["paths"].get(path, {}).values():
            operation["deprecated"] = True
    return result


def apply_response_notes(result, generator, request, public):
    """Set each response description declared through ``config.api_docs``."""
    for path, methods in result["paths"].items():
        for method, operation in methods.items():
            for code, note in operation.pop(RESPONSE_NOTES, {}).items():
                if code not in operation["responses"]:
                    raise ImproperlyConfigured(
                        f"{method.upper()} {path} has a note for {code}, "
                        "which it does not declare."
                    )
                operation["responses"][code]["description"] = note
    return result
