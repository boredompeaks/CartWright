"""Refusals the placement raises so the whole transaction rolls back."""


class CouponUsageUnavailable(Exception):
    """No coupon usage slot remains for the order being created."""

    def __init__(self):
        super().__init__("This coupon has reached its usage limit")


class CodDisabled(Exception):
    """A new COD order while the store has COD switched off."""


class CodTotalOverCap(Exception):
    """A COD checkout priced above the store's COD cap (settings)."""


class TotalChanged(Exception):
    """The priced total is not the one the shopper was shown."""

    def __init__(self, total):
        super().__init__(total)
        self.total = total
