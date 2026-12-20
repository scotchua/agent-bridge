"""Fail-closed content screening for future session-message routes."""

import hashlib
import re
from dataclasses import dataclass
from collections.abc import Mapping

from agent_bridge.send_binding import identifier_classes
from .secrets import contains_secret

_SAFE = re.compile(r"[A-Za-z0-9 _.-]{1,80}\Z")
_CLASSIFICATIONS = frozenset({"internal", "synthetic", "public"})


@dataclass(frozen=True)
class ScreenResult:
    accepted: bool
    digest: str
    classes: tuple[str, ...] = ()
    reason: str = ""


def screen(body: str, classification: str, metadata: Mapping[str, str],
           *, local_first_min_bytes: int | None = None) -> ScreenResult:
    """Return only a digest and identifier classes on refusal, never values."""
    digest = ""
    try:
        if not isinstance(body, str) or not isinstance(classification, str):
            raise ValueError("invalid input")
        encoded = body.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        if classification not in _CLASSIFICATIONS:
            return ScreenResult(False, digest, reason="classification")
        if len(body) > 16000 or (local_first_min_bytes is not None and
                                 len(encoded) >= local_first_min_bytes):
            return ScreenResult(False, digest, reason="size")
        if not isinstance(metadata, Mapping) or len(metadata) > 16:
            return ScreenResult(False, digest, reason="metadata")
        keys, values = list(metadata.keys()), list(metadata.values())
        if any(not isinstance(v, str) or not _SAFE.fullmatch(v) for v in [*keys, *values]):
            return ScreenResult(False, digest, reason="metadata")
        contents = [body, *keys, *values]  # keys are persisted too
        classes = tuple(sorted({c for value in contents for c in identifier_classes(value)}))
        if classes:
            return ScreenResult(False, digest, classes, "identifier")
        if any(contains_secret(value) for value in contents):
            return ScreenResult(False, digest, reason="secret")
        return ScreenResult(True, digest)
    except Exception:
        return ScreenResult(False, digest, reason="screen error")
