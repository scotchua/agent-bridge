"""Trusted, scoped result of a consultation model qualification."""
from __future__ import annotations

import os
import time
from typing import Any

from . import operator_settings, store


def _path(state_root: str) -> str:
    return os.path.join(state_root, "model-qualification-outcome.json")


def write(state_root: str, *, configured_model: str | None, effort: str | None,
          candidate_model: str, passed: bool, qualification_key: str) -> None:
    if (not isinstance(candidate_model, str) or not candidate_model
            or not isinstance(qualification_key, str) or not qualification_key
            or type(passed) is not bool
            or any(value is not None and not isinstance(value, str) for value in (configured_model, effort))):
        raise ValueError("invalid model qualification outcome")
    store.secure_mkdir(state_root)
    with store.file_lock(os.path.join(state_root, "model-qualification-outcome.lock"), timeout=2.0):
        store.atomic_write_json(_path(state_root), dict(
            lane="consultation", peer="codex", configured_model=configured_model, effort=effort,
            candidate_model=candidate_model, passed=passed, qualification_key=qualification_key, time=time.time()))


def lookup(state_root: str, *, configured_model: str | None, effort: str | None) -> dict[str, Any] | None:
    try:
        row, _ = operator_settings._read_document(_path(state_root))
        if (isinstance(row, dict) and row.get("lane") == "consultation" and row.get("peer") == "codex"
                and "configured_model" in row and row["configured_model"] == configured_model
                and "effort" in row and row["effort"] == effort
                and isinstance(row.get("candidate_model"), str) and row["candidate_model"]
                and isinstance(row.get("qualification_key"), str) and row["qualification_key"]
                and type(row.get("passed")) is bool and type(row.get("time")) in (int, float)):
            return row
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return None
