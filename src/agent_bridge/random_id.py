"""Random bridge IDs that can appear in screened provider text."""
from __future__ import annotations

import secrets

from .send_binding import identifier_classes

_MAX_ATTEMPTS = 32


def random_hex_id(length: int, *, prefix: str = "", suffix: str = "") -> str:
    """Return lowercase hex of the given character length, screened in context."""
    if length < 1:
        raise ValueError("random hex ID length must be positive")

    # Rejection sampling keeps the accepted IDs uniformly random. Excluding
    # roughly a fifth of 32-character values costs less than one bit of entropy.
    for _ in range(_MAX_ATTEMPTS):
        value = secrets.token_hex((length + 1) // 2)[:length]
        if not identifier_classes(value) and not identifier_classes(prefix + value + suffix):
            return value
    raise RuntimeError("could not generate an identifier-free random hex ID")
