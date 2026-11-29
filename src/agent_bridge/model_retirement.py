"""Trusted, scoped snapshot of the last consultation retirement check."""
from __future__ import annotations

import os
from typing import Any
from . import operator_settings, store


def write(state_root: str, *, configured_model: str | None, effort: str | None, state: dict[str, Any]) -> None:
    store.secure_mkdir(state_root)
    with store.file_lock(os.path.join(state_root, "model-retirement.lock"), timeout=2.0):
        store.atomic_write_json(os.path.join(state_root, "model-retirement.json"), {
            "lane": "consultation", "peer": "codex", "configured_model": configured_model,
            "effort": effort, "state": state.get("state"), "reason": state.get("reason"),
            "model": state.get("model")})


def held(state_root: str, *, configured_model: str | None, effort: str | None) -> bool:
    try:
        row, _ = operator_settings._read_document(os.path.join(state_root, "model-retirement.json"))
        return (isinstance(row, dict) and row.get("lane") == "consultation" and row.get("peer") == "codex"
                and "configured_model" in row and row["configured_model"] == configured_model
                and "effort" in row and row["effort"] == effort and row.get("state") == "held"
                and row.get("reason") in {"consent_missing", "settings_refused", "no_eligible_replacement", "blocked_by_map", "successor_failed_qualification"})
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def _candidate(state_root: str, *, configured_model: str | None, effort: str | None,
               state: str) -> str | None:
    try:
        row, _ = operator_settings._read_document(os.path.join(state_root, "model-retirement.json"))
        if (isinstance(row, dict) and row.get("lane") == "consultation" and row.get("peer") == "codex"
                and "configured_model" in row and row["configured_model"] == configured_model
                and "effort" in row and row["effort"] == effort and row.get("state") == state
                and isinstance(row.get("model"), str) and row["model"]):
            return row["model"]
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return None


def candidate(state_root: str, *, configured_model: str | None, effort: str | None) -> str | None:
    return _candidate(state_root, configured_model=configured_model, effort=effort, state="candidate")


def upgrade_candidate(state_root: str, *, configured_model: str | None, effort: str | None) -> str | None:
    return _candidate(state_root, configured_model=configured_model, effort=effort, state="upgrade_candidate")
