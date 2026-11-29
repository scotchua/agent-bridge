"""Immutable, canonical descriptions of staged actions."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .errors import InvalidEnvelopeError


class ActionType(str, Enum):
    MERGE_AND_RELEASE_INTERNAL = "merge_and_release_internal"
    TEST_EXTERNAL_WRITE = "test_external_write"


def _hex(value: str, lengths: tuple[int, ...], name: str) -> None:
    if (not isinstance(value, str) or len(value) not in lengths
            or re.fullmatch(r"[0-9a-fA-F]+", value) is None):
        raise InvalidEnvelopeError(f"invalid {name}")


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _utc_datetime(value: str) -> datetime:
    try:
        if not isinstance(value, str) or re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)",
                value) is None:
            raise ValueError("expected UTC ISO 8601")
        result = datetime.fromisoformat(value)
        if result.utcoffset() != timedelta(0):
            raise ValueError("expected UTC")
        return result
    except ValueError as exc:
        raise InvalidEnvelopeError("invalid expires_at") from exc


@dataclass(frozen=True)
class ActionEnvelope:
    action_type: ActionType
    target: str
    source_commit: str
    destination_commit: str
    inputs: Mapping[str, str]
    artifacts: Mapping[str, str]
    effective_policy_digest: str
    acceptance_version: int
    lease_generation: int
    expires_at: str
    job_id: str

    def __post_init__(self) -> None:
        try:
            action_type = ActionType(self.action_type)
        except (ValueError, TypeError) as exc:
            raise InvalidEnvelopeError("unknown action_type") from exc
        object.__setattr__(self, "action_type", action_type)
        for name in ("target", "job_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise InvalidEnvelopeError(f"invalid {name}")
        for name in ("source_commit", "destination_commit"):
            _hex(getattr(self, name), (40, 64), name)
        _hex(self.effective_policy_digest, (64,), "effective_policy_digest")
        for name in ("acceptance_version", "lease_generation"):
            if type(getattr(self, name)) is not int:
                raise InvalidEnvelopeError(f"invalid {name}")
        _utc_datetime(self.expires_at)
        for name in ("inputs", "artifacts"):
            value = getattr(self, name)
            if not isinstance(value, Mapping):
                raise InvalidEnvelopeError(f"invalid {name}")
            copied = dict(value)
            for key, digest in copied.items():
                if not isinstance(key, str) or not key:
                    raise InvalidEnvelopeError(f"invalid {name} name")
                _hex(digest, (64,), name)
            object.__setattr__(self, name, MappingProxyType(copied))

    def canonical_json(self) -> str:
        value = {field.name: getattr(self, field.name) for field in fields(self)}
        value["action_type"] = self.action_type.value
        value["inputs"] = dict(self.inputs)
        value["artifacts"] = dict(self.artifacts)
        return _canonical(value)

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BatchEnvelope:
    members: tuple[str, ...]

    def __post_init__(self) -> None:
        try:
            members = tuple(self.members)
        except TypeError as exc:
            raise InvalidEnvelopeError("invalid batch members") from exc
        for member in members:
            _hex(member, (64,), "batch member")
        object.__setattr__(self, "members", tuple(sorted(members)))

    def canonical_json(self) -> str:
        return _canonical({"members": self.members})

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
