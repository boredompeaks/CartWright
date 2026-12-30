"""One operation's published text, as an ``extend_schema`` decorator.

Each app keeps its wording in its own ``api_docs.py``; views carry one line.
"""

from drf_spectacular.utils import OpenApiExample, extend_schema

from config.api_tags import ADMIN_OPERATIONS

# Moved onto the response objects by config.openapi.apply_response_notes.
RESPONSE_NOTES = "x-response-notes"


def operation(
    tag,
    summary,
    description,
    *,
    sends=None,
    returns=None,
    status=200,
    errors=None,
    **overrides,
):
    """``sends``/``returns`` are example bodies; ``errors`` maps a status code
    the view already declares to what the caller should do about it."""
    examples = []
    if sends is not None:
        examples.append(OpenApiExample("Request", value=sends, request_only=True))
    if returns is not None:
        examples.append(
            OpenApiExample(
                "Response",
                value=returns,
                response_only=True,
                status_codes=[str(status)],
            )
        )
    if errors:
        overrides["extensions"] = {
            RESPONSE_NOTES: {str(code): text for code, text in errors.items()}
        }
    return extend_schema(
        tags=[tag],
        summary=summary,
        description=description,
        examples=examples or None,
        **overrides,
    )


schema = operation(
    ADMIN_OPERATIONS,
    "Download this API schema",
    "Returns this OpenAPI document to staff. It only lists what your account may use.",
)
