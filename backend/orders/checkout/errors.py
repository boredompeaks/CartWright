"""Refusals raised to roll a whole placement back."""

COUPON_LIMIT_MESSAGE = "This coupon has reached its usage limit"


class CouponUsageUnavailable(Exception):
    def __init__(self):
        super().__init__(COUPON_LIMIT_MESSAGE)


class CodDisabled(Exception):
    pass


class CodTotalOverCap(Exception):
    pass


class TotalChanged(Exception):
    def __init__(self, total):
        super().__init__(total)
        self.total = total
