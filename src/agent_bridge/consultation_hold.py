"""Restart-safe consultation dependency holds, driven by broker polling."""
from __future__ import annotations

import os
import time
from typing import Any

from . import consultation_admission, drift, model_activation, model_qualification, model_retirement, packaged, preflight, qualification, registry, requalify_consent, store
from .errors import BrokerError, ErrorCategory


def allowed(cfg: Any, home: str | None = None) -> bool:
    home = drift._home(home)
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


def mark(cfg: Any, job_id: str, peer: str, *, model: bool = False) -> None:
    request = store.read_json(os.path.join(cfg.job_dir(job_id), "request.json"))
    remaining = max(0.0, request.get("deadline_monotonic", time.monotonic() + cfg.request_timeout(peer)) - time.monotonic())
    scope = {}
    if model:
        configured = cfg.peer(peer).get("model")
        effort = cfg.peer_reasoning_effort(peer)
        scope = {"hold_model_scope": [configured, effort, model_retirement.candidate(
            cfg.state_root, configured_model=configured, effort=effort)], "hold_started_at": time.time()}
    prior = request.get("job_time_prior_attempts", []) if model else []
    attempts = len(prior) if isinstance(prior, list) else 0
    registry.write_status(cfg, job_id, f"waiting_on_{'model' if model else 'dependency'}:{peer}:consultation",
                          worker_pid=None, attempts=attempts, hold_order=request.get("submission_order", 0), hold_remaining=remaining, **scope)


def _baseline_stamp(home: str) -> tuple[int, int] | None:
    try:
        st = os.stat(drift.paths(home)["baseline"])
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _executable_stamp(path: str | None) -> tuple[str | None, int | None, int | None]:
    if not path:
        return (None, None, None)
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return (path, None, None)


def _peer_only_inventory(cfg: Any, resolved: str | None,
                         peer_paths: dict[str, str | None]) -> dict[str, Any]:
    """Probe only consultation peer executables, skipping Ollama and local-model checks."""
    executables = {name: {"path": peer_paths[name]} for name in ("claude", "codex")}
    for name, item in executables.items():
        item.update(
            version=drift._version(item["path"], drift._quick_run),
            sha256=drift._sha256(item["path"]),
        )
        if name == "codex":
            item["native_kind"], item["native_sha256"] = drift._codex_native_identity(
                item["path"], drift._quick_run,
            )
            uses_node, node = drift._codex_node(item["path"])
            if uses_node and not node:
                item["runtime_missing"] = "node"
        else:
            item["native_kind"] = "file_v1"
            item["native_sha256"] = (
                item["sha256"] if drift._is_native_executable(item["path"]) else None
            )
    return {
        "version": 1,
        "at": time.time(),
        "config_path": resolved,
        "executables": executables,
    }


def _inventory(cfg: Any) -> dict[str, Any]:
    home = drift._home()
    resolved = drift.discover_config(None, home=home)
    baseline_stamp = _baseline_stamp(home)
    peer_paths = {name: drift._executable(name, cfg) for name in ("claude", "codex")}
    now_mono = time.monotonic()

    # 1. Reuse a warm drift.quick_check() cache entry when its baseline and
    #    resolved peer paths match this bridge configuration.
    quick_cached = drift._quick_cache.get((resolved, home))
    if (quick_cached and len(quick_cached) == 3
            and quick_cached[1] == baseline_stamp
            and now_mono - quick_cached[0] < drift.CACHE_SECONDS):
        payload = quick_cached[2]
        inv = payload.get("inventory") if isinstance(payload, dict) else None
        exes = inv.get("executables") if isinstance(inv, dict) else None
        if (isinstance(exes, dict)
                and all(isinstance(exes.get(name), dict)
                        and exes[name].get("path") == peer_paths[name]
                        for name in ("claude", "codex"))):
            return inv

    # 2. Reuse a peer-only entry stored in drift._quick_cache (cleared
    #    automatically whenever drift.doctor() / tests clear _quick_cache, and
    #    keyed by each peer binary's (path, mtime_ns, size) so binary upgrades
    #    or supersessions invalidate immediately).
    peer_stamp = tuple((name, *_executable_stamp(peer_paths[name])) for name in ("claude", "codex"))
    peer_key = ("consultation_peers", home, peer_stamp)
    cached = drift._quick_cache.get(peer_key)
    if (cached and len(cached) == 3
            and cached[1] == baseline_stamp
            and now_mono - cached[0] < drift.CACHE_SECONDS):
        return cached[2]

    # 3. Cold miss: probe only the consultation peers (no Ollama/Gemma/hook
    #    probes) with drift's bounded _quick_run timeout.
    inv = _peer_only_inventory(cfg, resolved, peer_paths)
    codex = inv["executables"]["codex"]
    transient = (
        any(item.get("path") and item.get("version") is None for item in inv["executables"].values())
        or bool(codex.get("path") and codex.get("native_sha256") is None
                and not codex.get("runtime_missing"))
    )
    if not transient:
        drift._quick_cache[peer_key] = (time.monotonic(), baseline_stamp, inv)
    return inv


def schedule(cfg: Any, peer: str, candidate: dict[str, Any] | None = None, *, model: bool = False) -> dict[str, Any]:
    try:
        snapshot = candidate or _inventory(cfg)
        if model:
            snapshot = drift._model_qualification_inventory(cfg, snapshot)
        return drift.requalify_on_detect(None, {"changed": ["codex_model" if model else peer], "inventory": snapshot},
                                         **({"bridge": cfg} if model else {}))
    except (OSError, ValueError, TypeError, KeyError, TimeoutError):
        return {"started": False, "reason": "state_unavailable"}



def schedule_waiter(cfg: Any, job_id: str, peer: str, *, model: bool = False) -> None:
    with registry.admission_gate(cfg):
        status = registry.read_status(cfg, job_id)
        waiting = status.get("status") == f"waiting_on_{'model' if model else 'dependency'}:{peer}:consultation"
    if waiting:
        if model:
            refresh(cfg)
        else:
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
                if registry.is_held(str(status.get("status", ""))):
                    request = store.read_json(os.path.join(cfg.job_dir(entry.name), "request.json"))
                    held.append((status.get("hold_order", 0), entry.name, status, request))
            except (OSError, ValueError, BrokerError):
                continue
    model_held = [row for row in held if row[2].get("status") == "waiting_on_model:codex:consultation"]
    if model_held:
        _refresh_models(cfg, model_held)
    held = [row for row in held if str(row[2].get("status", "")).startswith("waiting_on_dependency:")]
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


def _refresh_models(cfg: Any, held: list) -> None:
    """Resolve the current model scope before publishing any job transitions."""
    from . import broker, config
    try:
        current_cfg = config.load(cfg.path)
        if os.path.realpath(current_cfg.state_root) != os.path.realpath(cfg.state_root):
            return
        cfg = current_cfg
    except (OSError, ValueError, TypeError):
        _fail_unavailable_models(cfg, held)
        return
    configured = cfg.peer("codex").get("model")
    effort = cfg.peer_reasoning_effort("codex")
    candidate = model_retirement.candidate(cfg.state_root, configured_model=configured, effort=effort)
    scope = [configured, effort, candidate]
    matching = [row for row in held if row[2].get("hold_model_scope") == scope and candidate]
    decision = None
    attention = None
    outcome = None
    recheck_state = None
    if matching:
        try:
            inventory = _inventory(cfg)
            scoped = drift._model_qualification_inventory(cfg, inventory)
            key = qualification.key("codex_model", scoped)
            outcome = model_qualification.lookup(cfg.state_root, configured_model=configured, effort=effort)
            if outcome and outcome["candidate_model"] == candidate and outcome["qualification_key"] == key:
                if outcome["passed"]:
                    catalog = drift._model_catalog(inventory.get("executables", {}).get("codex", {}).get("path"))
                    rejected = {row[3].get("job_time_rejected_model") for row in matching
                                if row[3].get("job_time_reresolved")}
                    for model in rejected:
                        if isinstance(model, str):
                            catalog = drift.without_rejected_model(catalog, model)
                    state = drift.model_retirement_state(cfg, catalog, state_root=cfg.state_root, home=drift._home())
                    recheck_state = state
                    if state.get("state") == "candidate":
                        decision = "activate" if state.get("model") == candidate else "requeue"
                    elif state.get("state") == "ok":
                        decision = "requeue"
                    elif state.get("state") == "held":
                        reason = state.get("reason")
                        if reason in {"consent_missing", "settings_refused"}:
                            decision, attention = "refused", reason
                        elif reason in {"no_eligible_replacement", "blocked_by_map", "successor_failed_qualification"}:
                            decision = "failed_candidate"
                else:
                    decision = "failed_candidate"
            else:
                result = schedule(cfg, "codex", inventory, model=True)
                if not result.get("started") and result.get("reason") != "single_flight":
                    decision = "refused"
                    attention = ("no_eligible_replacement" if result.get("reason") == "attempts_exhausted"
                                 else "qualification_refused")
        except (OSError, ValueError, TypeError, KeyError, TimeoutError, RecursionError):
            decision, attention = "refused", "qualification_refused"
    launches = []
    with registry.admission_gate(cfg):
        try:
            latest = config.load(cfg.path)
            if os.path.realpath(latest.state_root) != os.path.realpath(cfg.state_root):
                return
            cfg = latest
        except (OSError, ValueError, TypeError):
            return
        current_scope = [cfg.peer("codex").get("model"), cfg.peer_reasoning_effort("codex"),
                         model_retirement.candidate(cfg.state_root, configured_model=cfg.peer("codex").get("model"),
                                                    effort=cfg.peer_reasoning_effort("codex"))]
        scope_changed = current_scope != scope
        if scope_changed:
            decision, attention = None, None
        if decision == "activate":
            model_activation.activate(cfg.state_root, lane="consultation", peer="codex", configured_model=configured,
                                      effort=effort, active_model=candidate, trigger="retirement", qualification_key=outcome["qualification_key"])
            model_retirement.write(cfg.state_root, configured_model=configured, effort=effort, state={"state": "ok"})
        elif decision == "failed_candidate":
            model_activation.record_failure(cfg.state_root, lane="consultation", peer="codex", configured_model=configured, effort=effort, model=candidate)
            model_retirement.write(cfg.state_root, configured_model=configured, effort=effort, state={"state": "held", "reason": "successor_failed_qualification"})
            attention = "no_eligible_replacement"
        elif decision == "requeue":
            model_retirement.write(cfg.state_root, configured_model=configured, effort=effort, state=recheck_state)
        expired_any = False
        for _, job_id, status, request in sorted(held):
            current = registry.read_status(cfg, job_id)
            if current.get("seq") != status.get("seq") or current.get("status") != status.get("status"):
                continue
            stale = status.get("hold_model_scope") != scope or not candidate
            started = status.get("hold_started_at")
            expired = (isinstance(started, (int, float)) and not isinstance(started, bool)
                       and time.time() - started > status.get("hold_remaining", cfg.request_timeout("codex")))
            if scope_changed and not expired:
                continue
            if expired or (not stale and decision in {"failed_candidate", "refused"}):
                expired_any |= expired
                registry.write_status(cfg, job_id, "failed", error_category=ErrorCategory.PEER_MODEL_UNAVAILABLE.value,
                                      finished_at=store.utc_now(), worker_pid=None, attempts=0)
                broker._release_quietly(cfg, status["conversation_id"], job_id)
            elif stale or decision in {"activate", "requeue"}:
                now = time.monotonic()
                remaining = status.get("hold_remaining", cfg.request_timeout("codex"))
                if stale or (decision == "requeue" and recheck_state.get("state") == "candidate"):
                    request["prior_model_hold_scope"] = status.get("hold_model_scope") or [configured, effort, None]
                else:
                    request.pop("prior_model_hold_scope", None)
                request["budget_started_monotonic"] = now
                request["deadline_monotonic"] = now + remaining
                store.atomic_write_json(os.path.join(cfg.job_dir(job_id), "request.json"), request)
                registry.write_status(cfg, job_id, "queued", worker_pid=None, attempts=0, resuming_from_hold=True,
                                      hold_order=status.get("hold_order", 0), hold_remaining=remaining,
                                      hold_model_scope=status.get("hold_model_scope"),
                                      hold_started_at=status.get("hold_started_at"))
                launches.append((status["peer"], status["conversation_id"], job_id))
        messages = [attention] if attention else []
        if expired_any and "qualification_refused" not in messages:
            messages.append("qualification_refused")
        for message in messages:
            try:
                drift.append_attention(drift._home(), drift._RETIREMENT_MESSAGES[message])
            except (OSError, ValueError, TypeError, TimeoutError):
                pass
    for peer, conversation_id, job_id in launches:
        try:
            broker._dispatch(cfg, peer, conversation_id, job_id)
        except BrokerError:
            broker._release_quietly(cfg, conversation_id, job_id)


def _fail_unavailable_models(cfg: Any, held: list) -> None:
    from . import broker
    with registry.admission_gate(cfg):
        try:
            drift.append_attention(drift._home(), drift._RETIREMENT_MESSAGES["qualification_refused"])
        except (OSError, ValueError, TypeError, TimeoutError):
            pass
        for _, job_id, status, _ in sorted(held):
            current = registry.read_status(cfg, job_id)
            if current.get("seq") != status.get("seq") or current.get("status") != status.get("status"):
                continue
            registry.write_status(cfg, job_id, "failed", error_category=ErrorCategory.PEER_MODEL_UNAVAILABLE.value,
                                  finished_at=store.utc_now(), worker_pid=None, attempts=0)
            broker._release_quietly(cfg, status["conversation_id"], job_id)
