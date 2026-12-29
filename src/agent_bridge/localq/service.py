"""Explicit foreground service loop for the local queue. It installs nothing."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import tempfile
import time
from pathlib import Path
import sys
from typing import Any, Iterator

from .runtime import MacSampler
from .spool import CLIENT_ONLY_DEPENDENCIES, Backend, LocalQueue, QueueCaps, SubprocessBackend
from . import worker_child


LOOP_ERROR_CODE = "local_worker_loop_error"

#: How long an idle service trusts the last shared state before it samples the
#: machine again. Every open session runs one of these loops over one queue
#: root, and a sample starts several system commands, so idle loops share it.
IDLE_REFRESH_SECONDS = 20.0


def atomic_state(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Service:
    def __init__(self, root: str, worker: str, worker_state: str, *, sampler: MacSampler | None = None,
                 backend: Backend | None = None, caps: QueueCaps | None = None,
                 allowed_task_types: "frozenset[str] | None" = None,
                 backend_id: str = "private_worker", client_data_health_gate: Any | None = None,
                 state_root: str | Path | None = None, thinking: str | None = None):
        """Build the queue for one local backend.

        ``worker``/``worker_state`` build the default private-worker
        ``SubprocessBackend`` command exactly as before, and remain the only
        thing most callers ever pass. ``backend`` (with ``caps`` and
        ``allowed_task_types``) lets a caller substitute a different,
        already-built backend entirely -- what :meth:`for_config` does for
        ``local_backend: "gemma_certified"`` -- without this constructor
        knowing anything about that backend's own contract.
        """
        if not isinstance(backend_id, str) or not backend_id:
            raise ValueError("backend_id_invalid")
        self.root = Path(root).absolute()
        self.backend_id = backend_id
        self.sampler = sampler or MacSampler()
        if backend is None:
            command = [sys.executable, str(Path(worker_child.__file__).resolve()), "--worker", worker, "--state", worker_state,
                       "--queue-root", str(self.root)]
            backend = SubprocessBackend(command, bridge_child=True)
        self.queue = LocalQueue(self.root, sampler=self.sampler, backend=backend,
                                caps=caps or QueueCaps(), allowed_task_types=allowed_task_types,
                                backend_id=backend_id, client_data_health_gate=client_data_health_gate,
                                state_root=state_root, thinking=thinking)
        self.state_path = self.root / "runtime-state.json"
        self._last_loop_error = self._load_last_loop_error()
        self._last_state: dict | None = None

    def _load_last_loop_error(self) -> dict[str, float | str] | None:
        """Retain only the fixed loop diagnostic from a prior service process."""
        try:
            value = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        error = value.get("loop_error") if isinstance(value, dict) else None
        recorded_at = error.get("recorded_at") if isinstance(error, dict) else None
        if (isinstance(error, dict) and error.get("code") == LOOP_ERROR_CODE
                and isinstance(recorded_at, (int, float)) and not isinstance(recorded_at, bool)
                and math.isfinite(recorded_at)):
            return {"code": LOOP_ERROR_CODE, "recorded_at": recorded_at}
        return None

    def record_loop_error(self) -> None:
        """Persist a fixed, content-free worker-loop failure diagnostic."""
        recorded_at = time.time()
        self._last_loop_error = {"code": LOOP_ERROR_CODE, "recorded_at": recorded_at}
        self._last_state = None
        atomic_state(self.state_path, {"version": 1, "updated_at": recorded_at,
                                       "backend_id": self.backend_id, "thinking": self.queue.thinking,
                                       "last_result": None,
                                       "loop_error": self._last_loop_error})

    @classmethod
    def for_config(cls, cfg: Any, *, root: str | None = None,
                   sampler: MacSampler | None = None,
                   config_path: str | Path | None = None) -> "Service":
        """Build the Service the way production does: the backend is
        chosen exactly once, from the operator's own configuration file,
        never from anything an assistant-facing request supplies.

        ``root`` overrides ``cfg.local_queue_root`` for a caller that must
        use a disposable queue (calibration, delegation verification) and
        must never touch the operator's real one; production omits it.
        With ``config_path``, Gemma pins are reloaded for every execution;
        callers omitting it retain the fixed configuration they supplied.
        """
        from .backend_select import (GemmaPinSource, RefreshingGemmaBackend,
                                     build_backend_and_caps)  # deferred: avoids a light import cycle
        from .client_data_health import ClientDataHealthGate

        queue_root = str(root) if root is not None else str(cfg.local_queue_root)
        backend, caps, allowed = build_backend_and_caps(cfg, queue_root)
        health_gate = ClientDataHealthGate.from_config(cfg)
        if config_path is not None and cfg.local_backend == "gemma_certified":
            pins = GemmaPinSource(cfg, config_path)
            backend = RefreshingGemmaBackend(backend, pins)
            if health_gate is not None:
                health_gate.delegate_pin_source = pins.current
        return cls(queue_root, str(cfg.worker_executable), str(cfg.worker_state),
                  sampler=sampler, backend=backend, caps=caps, allowed_task_types=allowed,
                  backend_id=str(getattr(cfg, "local_backend", "private_worker")),
                  client_data_health_gate=health_gate,
                  thinking=getattr(cfg, "local_model_thinking", None),
                  state_root=Path(queue_root).parent if root is not None else cfg.state_root)

    def once(self, hold: str | None = None) -> dict:
        """Run at most one job. ``hold`` names a change that needs a check first.

        A changed model holds only client-derived jobs; any other change holds
        them all. The heartbeat names the hold, so nobody is told to wait for a
        local job that cannot run.
        """
        hold = hold or None
        client_only = hold in CLIENT_ONLY_DEPENDENCIES
        result = None
        if hold is None or client_only:
            result = self.queue.run_once("localq-service", skip_client_derived=client_only)
        held = {"dependency": hold, "client_derived_only": client_only} if hold else None
        if result is not None:
            return self._publish(result, held)
        recent = self._recent_state(held)
        if recent is None:
            with self._sampling_turn() as mine:
                # Another service may have published while this one waited to look.
                recent = self._recent_state(held) if mine else {
                    "version": 1, "backend_id": self.backend_id}
                if recent is None:
                    return self._publish(None, held)
        return {**recent, "last_result": None}

    @contextlib.contextmanager
    def _sampling_turn(self) -> Iterator[bool]:
        """Whether this idle service may sample now. One at a time per queue root."""
        try:
            import fcntl
        except ImportError:  # pragma: no cover - supported POSIX deployments use flock
            yield True
            return
        fd = os.open(self.root, os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    def _publish(self, result: dict | None, held: dict | None) -> dict:
        state = {"version": 1, "updated_at": time.time(), "backend_id": self.backend_id,
                 "thinking": self.queue.thinking,
                 "last_result": result,
                 "queue": {**self.queue.state_report(), "dependency_hold": held},
                 "sampler": getattr(self.sampler, "last_details", {}),
                 "loop_error": self._last_loop_error}
        atomic_state(self.state_path, state)
        self._last_state = state
        return state

    def _recent_state(self, held: dict | None) -> dict | None:
        """The state an idle pass can keep, or None when it is time to sample.

        That is the shared one. When a service with another backend wrote it
        (sessions started before and after a configuration change), it is this
        process's own, or the two would sample on every pass to correct each
        other.
        """
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(state, dict) and state.get("backend_id") != self.backend_id:
            state = self._last_state
        if not isinstance(state, dict):
            return None
        queue, updated_at = state.get("queue"), state.get("updated_at")
        if (isinstance(queue, dict) and queue.get("dependency_hold") == held
                and isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool)
                and 0 <= time.time() - updated_at < IDLE_REFRESH_SECONDS):
            return state
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Foreground local queue service; does not install or activate anything.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--worker-state", required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=5.0)
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("interval must be positive")
    service = Service(args.root, args.worker, args.worker_state)
    if args.once:
        service.once()
        return 0
    while True:
        service.once()
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
