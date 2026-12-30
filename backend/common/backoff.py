"""Spacing repeats of something that may stay true forever."""

from datetime import timedelta

_LONGEST_WAIT = timedelta(days=1)


def repeat_due(earlier, *, now, first_wait):
    """True when it may happen again after the times in ``earlier``.

    The wait after the last one doubles with each repeat, up to a day.
    """
    if not earlier:
        return True
    doublings = min(len(earlier) - 1, 16)
    return now - max(earlier) >= min(first_wait * 2**doublings, _LONGEST_WAIT)
