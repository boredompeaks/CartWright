"""Refusals raised to roll a whole placement back."""


class CouponUsageUnavailable(Exception):
    def __init__(self):
        super().__init__("This coupon has reached its usage limit")


class CodDisabled(Exception):
    pass


class CodTotalOverCap(Exception):
    pass


class TotalChanged(Exception):
    def __init__(self, total):
        super().__init__(total)
        self.total = total
