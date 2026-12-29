"""Chooses the local queue's execution backend from strict, server-only
configuration.

No assistant-facing request selects a backend. The choice is made exactly
once, when the queue's own :class:`~.service.Service` is built from its
configuration file (:func:`~.service.Service.for_config`, called by
``orchestration/server.py``'s ``main`` and nowhere else in production); the
MCP tool surface a caller actually talks to (``localq.mcp``,
``orchestration.server``) never reads a "backend" field out of a request and
has no such field in its schemas.

When the Service knows the operator's config path, only the certified Gemma
pins refresh per job. The backend choice and executable paths stay fixed.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

from . import gemma_child, worker_child
from .spool import Backend, MECHANICAL_TASKS, QueueCaps, SubprocessBackend

#: The certified delegate's own budget, unchanged from its existing
#: certification. This adapter never shortens it; see
#: ``gemma_queue_caps_for``.
GEMMA_CERTIFIED_TIMEOUT_SECONDS = 600.0
#: Headroom the *queue's own* per-job timeout/lease need over the child
#: timeout actually handed to the delegate, so the queue's own SIGKILL on
#: an inner timeout never races the delegate's own clean exit at the same
#: instant. Purely a margin around the delegate's certified figure, not a
#: second certified number of its own.
GEMMA_QUEUE_MARGIN_SECONDS = 60.0

LOCAL_BACKENDS = frozenset({"private_worker", "gemma_certified"})


class BackendSelectionError(ValueError):
    """The configured ``local_backend`` cannot be built."""


class GemmaPinSource:
    """Reload only from the operator's config; never retain last-good pins."""

    PATH_FIELDS = ("gemma_delegate_executable", "gemma_python_executable",
                   "gemma_receipt_root", "gemma_receipt_validator_executable")
    RESTART_FIELDS = (*PATH_FIELDS, "gemma_timeout_seconds", "local_model_thinking", "gemma_pilot_tasks",
                      "client_data_health_command", "client_data_health_path",
                      "client_data_health_timeout_seconds", "client_data_health_record")
    PIN_FLAGS = {"gemma_delegate_sha256": "--delegate-sha256",
                 "gemma_receipt_validator_sha256": "--validator-sha256"}

    def __init__(self, cfg: Any, config_path: str | Path):
        self.config_path = Path(config_path).expanduser().absolute()
        self.settings = tuple(getattr(cfg, field) for field in self.RESTART_FIELDS)

    def current(self) -> Any:
        from ..orchestration.config import load

        try:
            cfg = load(self.config_path)
        except Exception:
            # Never expose loader diagnostics that could contain config data.
            raise BackendSelectionError("gemma_config_reload_failed") from None
        if (cfg.local_backend != "gemma_certified"
                or tuple(getattr(cfg, field) for field in self.RESTART_FIELDS) != self.settings):
            raise BackendSelectionError("gemma_config_restart_required")
        if any(getattr(cfg, field, None) is None for field in self.PIN_FLAGS):
            raise BackendSelectionError("gemma_config_reload_failed")
        return cfg


class RefreshingGemmaBackend(SubprocessBackend):
    """Keep the complete subprocess interface and per-job immutable argv."""

    def __init__(self, backend: SubprocessBackend, pins: GemmaPinSource):
        super().__init__(list(backend.command), capture_limit_bytes=backend.capture_limit_bytes,
                         bridge_child=backend.bridge_child)
        self.pins = pins
        # LocalQueue._run_once_under_lock prepares, gates, runs and discards
        # synchronously on one thread. Payload job IDs cannot confer access to
        # that thread's preparation on unrelated callers.
        self._preparation = threading.local()

    @property
    def _job_snapshots(self) -> dict[str, Any]:
        if not hasattr(self._preparation, "snapshots"):
            self._preparation.snapshots = {}
            self._preparation.prepared = set()
        return self._preparation.snapshots

    def prepare_job(self, job_id: str) -> Any:
        """Bind one operator config snapshot to the gate and child for this job."""
        cfg = self.pins.current()
        self._job_snapshots[job_id] = cfg
        self._preparation.prepared.add(job_id)
        return cfg

    def discard_job(self, job_id: str) -> None:
        """Also called when the queue refuses a job before launching its child."""
        self._job_snapshots.pop(job_id, None)
        self._preparation.prepared.discard(job_id)

    def run(self, payload: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        snapshots = self._job_snapshots
        job_id = payload.get("job_id")
        if job_id in self._preparation.prepared:
            cfg = snapshots.pop(job_id, None)
            if cfg is None:
                raise BackendSelectionError("gemma_config_reload_failed")
            # Keep the marker until discard_job: a consumed or lost snapshot
            # must never turn a prepared execution into a fresh config read.
        else:  # Direct callers have no preparation on this thread.
            cfg = self.pins.current()
        command = list(self.command)
        for field, flag in self.pins.PIN_FLAGS.items():
            command[command.index(flag) + 1] = str(getattr(cfg, field))
        if "--model-digest" in command:
            index = command.index("--model-digest")
            del command[index:index + 2]
        if cfg.gemma_model_digest is not None:
            command += ["--model-digest", cfg.gemma_model_digest]
        child = SubprocessBackend(command, capture_limit_bytes=self.capture_limit_bytes,
                                  bridge_child=self.bridge_child)
        # Share the active process registry so inherited cancel() still kills
        # the actual child's process group, including during a config change.
        child._lock = self._lock
        child._processes = self._processes
        return child.run(payload, timeout_seconds)


def gemma_queue_caps_for(cfg: Any) -> QueueCaps:
    """``QueueCaps`` sized for the certified delegate's own budget.

    ``QueueCaps()``'s defaults (60s timeout, 120s lease) are sized for the
    private worker's own short-lived calls, not this delegate's 600s
    certified budget: at the defaults, the queue itself would SIGKILL the
    child (and, per the fix in ``spool.SubprocessBackend``, its whole
    process group) long before a legitimate certified run could finish, and
    a lease that expired mid-run would be recorded ``executor_lease_lost``
    while the job was still genuinely running. Both numbers are widened
    here, never narrowed below the configured child timeout, so "make the
    queue's own timeout/lease long enough" is a fact about this
    configuration rather than a hope about ``QueueCaps``'s unrelated
    defaults.
    """
    timeout = float(getattr(cfg, "gemma_timeout_seconds", GEMMA_CERTIFIED_TIMEOUT_SECONDS))
    # An extract job carries an explicit batch manifest. Each document is
    # capped independently by the adapter, while the spool must hold the
    # whole manifest long enough to process that one durable job.
    return QueueCaps(max_input_bytes=400_000, timeout_seconds=timeout + GEMMA_QUEUE_MARGIN_SECONDS,
                     lease_seconds=timeout + (2 * GEMMA_QUEUE_MARGIN_SECONDS))


def build_backend_and_caps(cfg: Any, queue_root: str) -> "tuple[Backend, QueueCaps, frozenset[str]]":
    """Return ``(backend, caps, allowed_task_types)`` for ``cfg.local_backend``.

    Raises :class:`BackendSelectionError` for anything else -- an
    unsupported name, or a ``gemma_certified`` selection missing one of its
    required paths -- rather than silently falling back to the private
    worker (that would be exactly the substitution this adapter exists to
    prevent).
    """
    name = getattr(cfg, "local_backend", "private_worker")
    if name not in LOCAL_BACKENDS:
        raise BackendSelectionError("local_backend_unsupported")

    if name == "private_worker":
        command = [sys.executable, str(Path(worker_child.__file__).resolve()),
                  "--worker", str(cfg.worker_executable), "--state", str(cfg.worker_state),
                  "--queue-root", str(queue_root)]
        return SubprocessBackend(command, bridge_child=True), QueueCaps(), MECHANICAL_TASKS

    # name == "gemma_certified"
    if os.name != "posix":
        # This backend nests the installed delegate under an adapter. Until
        # the local queue has a verified native-Windows tree-termination
        # implementation, admitting it there could leave the delegate alive
        # after an adapter timeout. Refuse at construction, not after work.
        raise BackendSelectionError("gemma_certified_platform_unsupported")
    required = ("gemma_delegate_executable", "gemma_python_executable",
               "gemma_receipt_root", "gemma_receipt_validator_executable",
               "gemma_delegate_sha256", "gemma_receipt_validator_sha256")
    missing = [field for field in required if getattr(cfg, field, None) is None]
    if missing:
        raise BackendSelectionError("gemma_certified_configuration_incomplete")
    timeout = float(getattr(cfg, "gemma_timeout_seconds", GEMMA_CERTIFIED_TIMEOUT_SECONDS))
    command = [sys.executable, str(Path(gemma_child.__file__).resolve()),
              "--delegate", str(cfg.gemma_delegate_executable),
              "--python", str(cfg.gemma_python_executable),
              "--receipt-root", str(cfg.gemma_receipt_root),
              "--receipt-validator", str(cfg.gemma_receipt_validator_executable),
              "--delegate-sha256", str(cfg.gemma_delegate_sha256),
              "--validator-sha256", str(cfg.gemma_receipt_validator_sha256),
              "--timeout", str(timeout)]
    model_digest = getattr(cfg, "gemma_model_digest", None)
    if model_digest is not None:
        command += ["--model-digest", model_digest]
    thinking = getattr(cfg, "local_model_thinking", None)
    if thinking is not None:
        command += ["--thinking", str(thinking)]
    pilot_tasks = getattr(cfg, "gemma_pilot_tasks", ())
    # Config validation owns this vocabulary.  Keep this defensive check so a
    # hand-built config object cannot activate an unreviewed task type.
    if (not isinstance(pilot_tasks, (tuple, list))
            or any(not isinstance(task, str) or task not in {"extract", "classify", "log_triage"}
                   for task in pilot_tasks)
            or len(set(pilot_tasks)) != len(pilot_tasks)):
        raise BackendSelectionError("gemma_pilot_tasks_invalid")
    return (SubprocessBackend(command, bridge_child=True), gemma_queue_caps_for(cfg),
            frozenset({"summarize", *pilot_tasks}))
