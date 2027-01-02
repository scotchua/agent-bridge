"""Identity-bound admission records for consultation executables.

An admission requires a finished qualification. Claude and Codex require
evidence for both contracts. The caller supplies fresh inventory at activation.
"""
from __future__ import annotations

import os
from typing import Any, Callable

from . import qualification, store


def _path(state_root: str) -> str:
    return os.path.join(state_root, "consultation-admissions.json")


def records(state_root: str) -> list[dict[str, Any]]:
    path = _path(state_root)
    if not os.path.exists(path):
        return []
    value = store.read_json(path)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("invalid consultation admissions")
    return value


def activate(home: str, state_root: str, component: str, candidate: dict[str, Any],
             read_live: Callable[[], dict[str, Any]]) -> bool:
    """Activate a qualified identity if it is still live.

    This operation never changes configured version pins or removes records.
    """
    if component not in {"claude", "codex", "gemini"}:
        return False
    identity = qualification.identity(component, candidate)
    details = identity["identity"]
    if not all(isinstance(details.get(k), str) and details[k] for k in ("path", "version", "sha256")):
        return False
    identity_key = qualification.key(component, candidate)
    locations = qualification.paths(home)
    store.secure_mkdir(locations["root"])
    with store.file_lock(locations["lock"], timeout=2.0):
        state = store.read_json_or_none(os.path.join(locations["root"], identity_key + ".json"))
        if not isinstance(state, dict) or state.get("last_result") != "passed" or state.get("identity") != identity:
            return False
        unprovable = {}
        if component != "gemini":
            outcomes = state.get("matrix_outcomes")
            expected = {f"{component}_consultation", f"{component}_execution"}
            if not isinstance(outcomes, dict) or set(outcomes) != expected or any(
                not isinstance(outcomes[lane], dict) or outcomes[lane].get("admissible") is not True
                or not isinstance(outcomes[lane].get("unprovable"), list)
                or not all(isinstance(name, str) for name in outcomes[lane]["unprovable"])
                or outcomes[lane].get("contract") != identity["contract"][lane] for lane in expected
            ):
                return False
            unprovable = {lane: outcomes[lane]["unprovable"] for lane in sorted(expected)}
        try:
            if identity != qualification.identity(component, read_live()):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            return False
        store.secure_mkdir(state_root)
        with store.file_lock(os.path.join(state_root, "consultation-admissions.lock"), timeout=2.0):
            admitted = records(state_root)
            record = {"peer": component, "realpath": details["path"], "version": details["version"],
                      "sha256": details["sha256"], "qualification_key": identity_key,
                      "unprovable": unprovable}
            if record not in admitted:
                store.atomic_write_json(_path(state_root), [*admitted, record])
    return True
