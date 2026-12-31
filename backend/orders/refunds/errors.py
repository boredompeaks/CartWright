"""The refund seam's exception taxonomy."""

from common.error_codes import ErrorCode


class RefundGatewayError(Exception):
    """The gateway outcome is unknown: money may or may not have moved.

    The PENDING reservation is left untouched. Never show the provider's
    message in an API response.

    Raised for a missing payment reference, any timeout, connection, server or
    unexpected error, and a 2xx with no refund id. The row is held until
    ``reserved_until`` so a possibly-moved refund is not issued twice. Callers must
    surface it, never roll back or blindly retry.
    """


class RefundGatewayRefused(RefundGatewayError):
    """The provider definitively refused: no money moved, release the row.

    ``razorpay.errors.BadRequestError``: the row settles FAILED
    ``provider_refused``. A subclass, so callers of the base keep working; the
    writer must catch it first.
    """


class RefundGatewayFailed(RefundGatewayRefused):
    """The gateway failed a refund it had accepted: no money moved.

    The row is closed for good. A new refund is a new attempt.
    """


class RefundRecoveryPending(Exception):
    """The gateway paid but neither the settle nor its marker committed.

    Not retryable: the lease and sweep reconcile the attempt.

    The provider id is known only in memory. Raised instead of the retryable
    timeout, so a task never retries into a no-op success.
    """


class RefundRefused(Exception):
    """A refusal before any money moves.

    ``message`` is shown to the operator; ``code`` maps to 404/400/409 and
    ``cause`` is what an API client is told to branch on.
    """

    cause: ErrorCode | None = None

    def __init__(self, message, code="conflict", cause=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.cause = cause or self.cause


class RefundKeyLimit(RefundRefused):
    """The API key making the refund is not allowed this much."""

    cause = ErrorCode.API_KEY_LIMIT


class ListingInconclusive(RefundGatewayError):
    """The provider listed its refunds, and they do not decide this attempt."""
