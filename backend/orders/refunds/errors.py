"""The refund seam's exception taxonomy."""


class RefundGatewayError(Exception):
    """The gateway outcome is unknown: money may or may not have moved.

    The PENDING reservation is left untouched. Never show the provider's
    message in an API response.
    """


class RefundGatewayRefused(RefundGatewayError):
    """The provider definitively refused: no money moved, release the row."""


class RefundRecoveryPending(Exception):
    """The gateway paid but neither the settle nor its marker committed.

    Not retryable: the lease and sweep reconcile the attempt.
    """


class RefundRefused(Exception):
    """A refusal before any money moves.

    ``message`` is shown to the operator; ``code`` maps to 404/400/409.
    """

    def __init__(self, message, code="conflict"):
        super().__init__(message)
        self.message = message
        self.code = code
