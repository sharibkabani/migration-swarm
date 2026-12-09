"""Number helpers."""

from pkg._native import pkg_calc as _rs


class ClampError(ValueError):
    """Raised for an empty range."""


clamp = _rs.clamp
