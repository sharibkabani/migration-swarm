"""Number helpers."""


class ClampError(ValueError):
    """Raised for an empty range."""


def clamp(value, low, high):
    if low > high:
        raise ClampError(f"empty range {low}..{high}")
    return max(low, min(value, high))
