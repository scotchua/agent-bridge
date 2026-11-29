"""Restart-safe consultation dependency holds, driven by broker polling."""
from __future__ import annotations

import os
import time
from typing import Any

from . import consultation_admission, drift, packaged, preflight, qualification, registry, requalify_consent, store
from .errors import BrokerError, ErrorCategory


def allowed(cfg: Any) -> bool:
    home = drift._home()
    try:
        return (not packaged.enabled() or requalify_consent.read(cfg) == "granted") and qualification.enabled(home, drift.schedule_path(home))
    except (OSError, ValueError):
        return False


def submission_order(cfg: Any) -> int:
    """Allocate a durable order independent of clock changes and restarts."""
    path = cfg.state("consultation-order.json")
    with store.file_lock(cfg.state("consultation-order.lock")):
        value = store.read_json_or_none(path)
        number = value.get("last", 0) if isinstance(value, dict) else 0
        if not isinstance(number, int) or isinstance(number, bool) or number < 0:
            raise ValueError("invalid consultation order")
        number += 1
        store.atomic_write_json(path, {"last": number})
        return number


def mark(cfg: Any, job_id: str, peer: str) -> None:
    request = store.read_json(os.path.join(cfg.job_dir(job_id), "request.json"))
    remaining = max(0.0, request.get("deadline_monotonic", time.monotonic() + cfg.request_timeout(peer)) - time.monotonic())
    registry.write_status(cfg, job_id, f"waiting_on_dependency:{peer}:consultation",
                          worker_pid=None, attempts=0, hold_order=request.get("submission_order", 0), hold_remaining=remaining)


def _inventory(cfg: Any) -> dict[str, Any]:
    return drift.inventory(home=drift._home(), bridge=cfg)


def schedule(cfg: Any, peer: str, candidate: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        return drift.requalify_on_detect(None, {"changed": [peer], "inventory": candidate or _inventory(cfg)})
    except (OSError, ValueError, TypeError, KeyError, TimeoutError):
        return {"started": False, "reason": "state_unavailable"}



def schedule_waiter(cfg: Any, job_id: str, peer: str) -> None:
    with registry.admission_gate(cfg):
        status = registry.read_status(cfg, job_id)
        waiting = status.get("status") == f"waiting_on_dependency:{peer}:consultation"
    if waiting:
        schedule(cfg, peer)

def _admitted(cfg: Any, peer: str, candidate: dict[str, Any], records: list[dict[str, Any]] | None = None) -> bool:
    identity = qualification.identity(peer, candidate)["identity"]
    key = qualification.key(peer, candidate)
    if not all(identity.get(k) for k in ("path", "version", "sha256")):
        return False
    return any(row.get("peer") == peer and row.get("realpath") == identity["path"]
               and row.get("version") == identity["version"] and row.get("sha256") == identity["sha256"]
               and row.get("qualification_key") == key
               for row in (records if records is not None else consultation_admission.records(cfg.state_root)))


def refresh(cfg: Any) -> None:
    """Decide outside the gate, then publish transitions under it."""
    from . import broker
    held = []
    with registry.admission_gate(cfg):
        root = cfg.state("active")
        if not os.path.isdir(root):
            return
        for entry in os.scandir(root):
            try:
                status = registry.read_status(cfg, entry.name)
                if str(status.get("status", "")).startswith("waiting_on_dependency:"):
                    request = store.read_json(os.path.join(cfg.job_dir(entry.name), "request.json"))
                    held.append((status.get("hold_order", 0), entry.name, status, request))
            except (OSError, ValueError, BrokerError):
                continue
    if not held:
        return
    try:
        candidate = _inventory(cfg)
    except (OSError, ValueError, TypeError, KeyError):
        return
    peers = {row[2].get("peer") for row in held}
    decisions = {}
    schedules = set()
    try:
        records = consultation_admission.records(cfg.state_root)
    except (OSError, ValueError, TypeError, RecursionError):
        for peer in peers:
            decisions[peer] = "fail"
            try:
                qualification.report_refusal(drift._home(), peer, candidate, "admissions_unreadable")
            except (OSError, ValueError, TypeError, KeyError, TimeoutError):
                pass
    for peer in peers:
        if peer in decisions:
            continue
        try:
            if _admitted(cfg, peer, candidate, records):
                preflight.check_peer(cfg, peer)
                decisions[peer] = "release"
            else:
                state = qualification._read_state(drift._home(), qualification.key(peer, candidate))
                passed_at = state.get("last_result_at", 0)
                if state.get("last_result") == "passed" and isinstance(passed_at, (int, float)) and time.time() - passed_at < 30:
                    continue
                if state.get("last_result") in {"attempts_exhausted", "daily_budget_exhausted"}:
                    decisions[peer] = "fail"
                else:
                    schedules.add(peer)
        except (OSError, ValueError, TypeError, KeyError, BrokerError, TimeoutError):
            continue
    for peer in schedules:
        result = schedule(cfg, peer, candidate)
        if result.get("reason") in {"attempts_exhausted", "daily_budget_exhausted"}:
            decisions[peer] = "fail"
    launches = []
    with registry.admission_gate(cfg):
        for _, job_id, status, request in sorted(held):
            current = registry.read_status(cfg, job_id)
            if current.get("seq") != status.get("seq") or current.get("status") != status.get("status"):
                continue
            decision = decisions.get(status.get("peer"))
            if decision == "fail":
                registry.write_status(cfg, job_id, "failed", error_category=ErrorCategory.PREFLIGHT_VERSION_MISMATCH.value,
                                      finished_at=store.utc_now(), worker_pid=None)
                broker._release_quietly(cfg, status["conversation_id"], job_id)
            elif decision == "release":
                now = time.monotonic()
                request["budget_started_monotonic"] = now
                request["deadline_monotonic"] = now + status.get("hold_remaining", cfg.request_timeout(status["peer"]))
                store.atomic_write_json(os.path.join(cfg.job_dir(job_id), "request.json"), request)
                registry.write_status(cfg, job_id, "queued", worker_pid=None, attempts=0,
                                      resuming_from_hold=True, hold_order=status.get("hold_order", 0),
                                      hold_remaining=status.get("hold_remaining", cfg.request_timeout(status["peer"])))
                launches.append((status["peer"], status["conversation_id"], job_id))
    for peer, conversation_id, job_id in launches:
        try:
            broker._dispatch(cfg, peer, conversation_id, job_id)
        except BrokerError:
            broker._release_quietly(cfg, conversation_id, job_id)
