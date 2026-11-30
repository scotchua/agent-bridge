"""Closed, immutable standing-grant payloads; issuer labels convey no trust."""

from __future__ import annotations

from dataclasses import dataclass, fields
import hashlib
import json
from types import MappingProxyType
from typing import Mapping

from .envelope import ActionType, _canonical, _utc_datetime
from .errors import GrantSchemaError, InvalidEnvelopeError


@dataclass(frozen=True)
class Grant:
    id: str
    issuer: str
    action: ActionType
    resource: str
    allowed_effects: tuple[str, ...]
    forbidden_effects: tuple[str, ...]
    requires: tuple[str, ...]
    caps: Mapping[str, int]
    expires: str
    on_missing_evidence: str

    def __post_init__(self) -> None:
        for name in ("id", "issuer", "resource"):
            if not isinstance(getattr(self, name), str):
                raise GrantSchemaError(f"invalid {name}")
        try:
            object.__setattr__(self, "action", ActionType(self.action))
        except (ValueError, TypeError) as exc:
            raise GrantSchemaError("unknown action") from exc
        for name in ("allowed_effects", "forbidden_effects", "requires"):
            value = getattr(self, name)
            if (not isinstance(value, (list, tuple))
                    or any(not isinstance(item, str) for item in value)
                    or list(value) != sorted(value)):
                raise GrantSchemaError(f"invalid {name}")
            object.__setattr__(self, name, tuple(value))
        if (not isinstance(self.caps, Mapping)
                or set(self.caps) != {"max_attempts"}
                or type(self.caps["max_attempts"]) is not int
                or self.caps["max_attempts"] < 0):
            raise GrantSchemaError("invalid caps")
        object.__setattr__(self, "caps", MappingProxyType(dict(self.caps)))
        try:
            _utc_datetime(self.expires)
        except InvalidEnvelopeError as exc:
            raise GrantSchemaError("invalid expires") from exc
        if self.on_missing_evidence not in ("stage", "refuse"):
            raise GrantSchemaError("invalid on_missing_evidence")
        try:
            self.canonical_json().encode("utf-8")
        except (UnicodeError, ValueError, TypeError) as exc:
            raise GrantSchemaError("invalid UTF-8 payload") from exc

    def canonical_json(self) -> str:
        value = {field.name: getattr(self, field.name) for field in fields(self)}
        value["action"] = self.action.value
        value["caps"] = dict(self.caps)
        return _canonical(value)

    def payload_digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise GrantSchemaError("duplicate JSON key")
        result[key] = value
    return result


def parse_grant(raw_bytes: bytes) -> Grant:
    if not isinstance(raw_bytes, bytes):
        raise GrantSchemaError("expected UTF-8 bytes")
    try:
        value = json.loads(raw_bytes.decode("utf-8"),
                           object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise GrantSchemaError("invalid grant JSON") from exc
    if not isinstance(value, dict) or set(value) != {f.name for f in fields(Grant)}:
        raise GrantSchemaError("grant fields must match the closed schema")
    for name in ("allowed_effects", "forbidden_effects", "requires"):
        if not isinstance(value[name], list):
            raise GrantSchemaError(f"invalid {name}")
    return Grant(**value)
