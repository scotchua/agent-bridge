"""Owner-only model activation records for consultation and future lanes."""
from __future__ import annotations

import os
from typing import Any

from . import operator_settings, store


def _path(state_root: str) -> str:
    return os.path.join(state_root, "model-activations.json")


def _failures_path(state_root: str) -> str:
    return os.path.join(state_root, "model-qualification-failures.json")


def _read_failures(state_root: str) -> list[dict[str, Any]]:
    document, reason = operator_settings._read_document(_failures_path(state_root))
    if document is None:
        if reason == operator_settings.REASON_ABSENT:
            return []
        raise ValueError("qualification failures unreadable")
    rows = document.get("records")
    if not isinstance(rows, list):
        raise ValueError("invalid qualification failures")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict)
                or not all(isinstance(row.get(k), str) and row[k] for k in ("lane", "peer", "model"))
                or any(k not in row or (row[k] is not None and not isinstance(row[k], str))
                       for k in ("configured_model", "effort"))):
            raise ValueError("invalid qualification failure")
        key = tuple(row[k] for k in ("lane", "peer", "configured_model", "effort", "model"))
        if key in seen:
            raise ValueError("duplicate qualification failure")
        seen.add(key)
    return rows


def failed_qualification(state_root: str, *, lane: str, peer: str,
                         configured_model: str | None, effort: str | None) -> frozenset[str]:
    return frozenset(row["model"] for row in _read_failures(state_root)
                     if (row["lane"], row["peer"], row["configured_model"], row["effort"])
                     == (lane, peer, configured_model, effort))


def record_failure(state_root: str, *, lane: str, peer: str, configured_model: str | None,
                   effort: str | None, model: str) -> None:
    row = dict(lane=lane, peer=peer, configured_model=configured_model, effort=effort, model=model)
    if (not all(isinstance(row[k], str) and row[k] for k in ("lane", "peer", "model"))
            or any(row[k] is not None and not isinstance(row[k], str) for k in ("configured_model", "effort"))):
        raise ValueError("invalid qualification failure")
    store.secure_mkdir(state_root)
    with store.file_lock(os.path.join(state_root, "model-activations.lock"), timeout=2.0):
        rows = _read_failures(state_root)
        if row not in rows:
            store.atomic_write_json(_failures_path(state_root), {"records": [*rows, row]})


def _read(state_root: str) -> list[dict[str, Any]]:
    document, reason = operator_settings._read_document(_path(state_root))
    if document is None:
        if reason == operator_settings.REASON_ABSENT:
            return []
        raise ValueError("activation unreadable")
    rows = document.get("records")
    if not isinstance(rows, list):
        raise ValueError("invalid activations")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.get("trigger") not in {"retirement", "upgrade"}
                or not all(isinstance(row.get(k), str) and row[k] for k in
                           ("lane", "peer", "active_model", "trigger", "qualification_key"))
                or any(row.get(k) is not None and not isinstance(row.get(k), str)
                       for k in ("configured_model", "effort"))
                or "configured_model" not in row or "effort" not in row):
            raise ValueError("invalid activation")
        key = (row["lane"], row["peer"])
        if key in seen:
            raise ValueError("duplicate activation")
        seen.add(key)
    return rows


def activate(state_root: str, *, lane: str, peer: str, configured_model: str | None,
             effort: str | None, active_model: str, trigger: str, qualification_key: str) -> None:
    record = dict(lane=lane, peer=peer, configured_model=configured_model, effort=effort,
                  active_model=active_model, trigger=trigger, qualification_key=qualification_key)
    if (trigger not in {"retirement", "upgrade"}
            or not all(isinstance(record[k], str) and record[k] for k in
                       ("lane", "peer", "active_model", "qualification_key"))
            or any(record[k] is not None and not isinstance(record[k], str)
                   for k in ("configured_model", "effort"))):
        raise ValueError("invalid activation")
    store.secure_mkdir(state_root)
    with store.file_lock(os.path.join(state_root, "model-activations.lock"), timeout=2.0):
        rows = [row for row in _read(state_root) if (row["lane"], row["peer"]) != (lane, peer)]
        store.atomic_write_json(_path(state_root), {"records": [*rows, record]})


def lookup(state_root: str, *, lane: str, peer: str, configured_model: str | None,
           effort: str | None) -> tuple[str | None, str, str | None]:
    try:
        for row in _read(state_root):
            if (row["lane"], row["peer"]) == (lane, peer):
                if row["configured_model"] == configured_model and row["effort"] == effort:
                    return row["active_model"], "activated", None
                break
    except (OSError, ValueError, TypeError, RecursionError):
        return configured_model, "configured", "activation_unreadable"
    return configured_model, "configured", None


def effective_model(state_root: str, *, lane: str, peer: str, configured_model: str | None,
                    effort: str | None) -> tuple[str | None, str]:
    model, source, _ = lookup(state_root, lane=lane, peer=peer,
                              configured_model=configured_model, effort=effort)
    return model, source


def clear(state_root: str, *, lane: str, peer: str) -> None:
    store.secure_mkdir(state_root)
    with store.file_lock(os.path.join(state_root, "model-activations.lock"), timeout=2.0):
        rows = [row for row in _read(state_root) if (row["lane"], row["peer"]) != (lane, peer)]
        if rows:
            store.atomic_write_json(_path(state_root), {"records": rows})
        else:
            try:
                os.unlink(_path(state_root))
            except FileNotFoundError:
                pass
