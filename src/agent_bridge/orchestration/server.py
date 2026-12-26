"""Standalone stdio MCP server for orchestration and automatic local intake."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import threading
from typing import Any

from ..capacity_router import StageRouter
from .. import revision, store
from ..localq.intake import AutomaticIntake
from ..localq.service import Service
from . import autoroute, delegation, gate
from .config import load
from .execution_queue import ExecutionQueue
from .harness_probe import HarnessReadinessProbe
from .mcp import build_tools

PROTOCOL_VERSION = "2025-06-18"
SERVER_VERSION = "0.2.0"
MAX_FRAME_CHARS = 2 * 1024 * 1024
INSTRUCTIONS = (
    "Durable work orchestration and local mechanical processing. This is separate "
    "from peer consultation. Route mechanical work, client-derived included, through "
    "work_checkpoint and work_route_local with its true classification; the on-device "
    "lane accepts client_derived. Peer and execution routes refuse client-derived input "
    "unless the operator enables their matching client_derived_routes setting. "
    "Coordinator chores default to local even when short: {log_triage}"
    "summarize for execution receipts, Codex last messages, and short PR/commit/checkpoint "
    "drafts from diff stats and bullet facts. Use work_checkpoint/work_route_local; "
    "backend contracts and opt-ins still apply. If doing a chore in cloud, record "
    "work_chore_waiver with its checkpoint and a fixed reason. Missing dispositions "
    "appear in local-status --work-split. Local drafts require review; silent cloud fallback is refused."
)


class Server:
    def __init__(self, caller: str, service: Service, router: StageRouter, *,
                 execution: ExecutionQueue | None = None, interval: float = 5.0,
                 state_root: str | None = None,
                 protected: tuple[str, ...] = (), dependency_check: object | None = None):
        if caller not in {"claude", "codex", "gemini"}:
            raise ValueError("caller_invalid")
        if interval <= 0:
            raise ValueError("interval_invalid")
        self.caller, self.service, self.router = caller, service, router
        self.execution, self.interval = execution, interval
        self._code_revision = revision.capture()
        self._revision_record_path: str | None = None
        self._revision_started_at: str | None = None
        if state_root is not None:
            self._revision_record_path = revision.process_record_path(
                state_root, "orchestration-server", caller)
            try:
                self._revision_started_at = store.utc_now()
                revision.record(self._revision_record_path, self._code_revision,
                                pid=os.getpid(), started_at=self._revision_started_at)
            except OSError:
                sys.stderr.write("agent-bridge: revision marker unavailable\n")
        self._state_root = state_root
        if state_root is not None:
            service.queue.state_root = Path(state_root)
        self.intake = AutomaticIntake(service.queue)
        self.tools = build_tools(caller, router, service.queue, self.intake, execution,
                                 state_root=state_root, protected=protected,
                                 revision_status=lambda: revision.report(self._code_revision))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._dependency_check = dependency_check

    def start(self) -> None:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._executor, daemon=True,
                                            name="orchestration-local-worker")
            self._thread.start()

    def _executor(self) -> None:
        while not self._stop.is_set():
            try:
                if self._state_root is not None:
                    from ..localq import quality
                    queue = self.service.queue
                    try:
                        quality.update(self._state_root, queue.db_path, queue.backend_id,
                                       queue.allowed_task_types)
                    except Exception:
                        # Quality evaluation must not stall drift checks or
                        # the worker heartbeat. Readers still hold jobs when
                        # persisted quality state is unavailable.
                        self._record_loop_error()
                    try:
                        queue.hold_quality()
                    except Exception:
                        self._record_loop_error()
                held = None
                if self._dependency_check is not None:
                    held = self._dependency_check() or None
                    self.service.queue.hold_dependency(held)
                self.service.once(held)
            except Exception:
                self._record_loop_error()
            self._stop.wait(self.interval)

    def _record_loop_error(self) -> None:
        reporter = getattr(self.service, "record_loop_error", None)
        if callable(reporter):
            try:
                reporter()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval + 1)
            self._thread = None
        if self._revision_record_path is not None:
            try:
                revision.remove_record(self._revision_record_path)
            except OSError:
                pass

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": code, "message": message}}

    @staticmethod
    def _valid_id(value: Any) -> bool:
        return isinstance(value, str) or (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and (not isinstance(value, float) or math.isfinite(value)))

    @staticmethod
    def _content(payload: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps(payload, sort_keys=True)}],
                "structuredContent": payload, "isError": not payload.get("ok", False)}

    def handle(self, message: Any) -> dict[str, Any] | None:
        if self._revision_record_path is not None and self._revision_started_at is not None:
            try:
                revision.touch_record(self._revision_record_path, self._code_revision,
                                      pid=os.getpid(), started_at=self._revision_started_at)
            except OSError:
                pass
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return self._error(None, -32600, "invalid request")
        request_id = message.get("id")
        if request_id is None:
            return None
        if not self._valid_id(request_id):
            return self._error(None, -32600, "invalid request")
        method = message["method"]
        if method == "initialize":
            result: Any = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": f"agent-bridge-orchestration ({self.caller} caller)",
                               "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS.format(
                    log_triage="log_triage for test/CI logs; "
                    if "log_triage" in self.service.queue.allowed_task_types else ""
                ),
            }
        elif method == "ping":
            result = {}
        elif method in {"tools/list", "tools/listChanged"}:
            result = {"tools": [{"name": name, "description": spec["description"],
                                 "inputSchema": spec["inputSchema"]}
                                for name, spec in self.tools.items()]}
        elif method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return self._error(request_id, -32602, "invalid params")
            spec = self.tools.get(params["name"])
            arguments = params.get("arguments", {})
            if spec is None:
                if delegation.is_windows() and params["name"] in {"execution_dispatch", "review_dispatch"}:
                    # Not listed without a queue, but asked for by name: say why, not "unknown".
                    refusal = self._content({"ok": False, "error": delegation.BUILD_UNAVAILABLE_ON_WINDOWS})
                    return {"jsonrpc": "2.0", "id": request_id, "result": refusal}
                return self._error(request_id, -32602, "unknown tool")
            if not isinstance(arguments, dict):
                return self._error(request_id, -32602, "invalid params")
            try:
                result = self._content(spec["handler"](arguments))
            except Exception:
                result = self._content({"ok": False, "error": "internal_error"})
        else:
            return self._error(request_id, -32601, "method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def serve(self, stdin: Any = None, stdout: Any = None) -> int:
        stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
        self.start()
        try:
            while True:
                line = stdin.readline(MAX_FRAME_CHARS + 1)
                if not line:
                    break
                if len(line) > MAX_FRAME_CHARS:
                    stdout.write(json.dumps(self._error(None, -32600, "request exceeds frame limit")) + "\n")
                    stdout.flush()
                    return 1
                try:
                    request = json.loads(line)
                except (ValueError, RecursionError):
                    reply = self._error(None, -32700, "parse error")
                else:
                    reply = self.handle(request)
                if reply is not None:
                    stdout.write(json.dumps(reply, ensure_ascii=True) + "\n")
                    stdout.flush()
        finally:
            self.stop()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Standalone orchestration and local-worker MCP server. Does not install configuration.")
    parser.add_argument("--caller", required=True, choices=["claude", "codex", "gemini"])
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    cfg = load(args.config)
    cfg.state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The local backend (gemma_certified or the existing private worker) is
    # chosen exactly once, here, from the operator's own configuration file.
    # Nothing this server exposes to a caller can change it.
    service = Service.for_config(cfg, config_path=args.config)
    router = StageRouter(cfg.capacity_db, harness_probe=(
        HarnessReadinessProbe.for_config(cfg) if cfg.execution_queue_root is not None else None))
    execution = None
    if cfg.execution_queue_root is not None:
        # Provider execution is deliberately not performed inside an MCP
        # process. Desktop app sandboxes can deny Keychain access.  This
        # surface only admits requests and reads durable status/receipts; the
        # standalone execution worker consumes the same queue.
        from .. import drift
        execution = ExecutionQueue(
            cfg.execution_queue_root, None, recover_interrupted=False,
            model_reserved=autoroute.model_reserved_for(str(cfg.state_root)),
            state_root=str(cfg.state_root),
            model_catalog=drift.admission_model_catalog(),
            client_derived_routes=cfg.legacy_client_derived_routes,
            stage_router=router, jobs_per_provider=cfg.execution_jobs_per_provider)
    # The same protected list the delegation-first hook computes, so
    # work_digest_file refuses a target the hook would also refuse to write:
    # the gate's own state, the stage router's database, the local queue's
    # own database and heartbeat, and the hook installation files.
    protected = gate.protected_paths(str(cfg.state_root), args.config, os.path.expanduser("~"),
                                     str(cfg.capacity_db), str(cfg.local_queue_root))
    def dependency_check() -> str | None:
        from .. import drift
        status = drift.quick_check(args.config)
        from ..localq import quality
        lines = quality.attention(cfg.state_root, service.queue.backend_id)
        status = {**status, "attention": [*status.get("attention", []), *lines]}
        drift.report_attention(None, status)
        try:
            drift.requalify_on_detect(args.config, status)
        except Exception:
            pass
        changed = set(status.get("local_blocking_changed", status["changed"]))
        # The model comes last: it holds only client-derived jobs, so a change
        # that holds everything must win.
        for name in ("ollama", "gemma_delegate", "gemma_validator", "gemma_model"):
            if name in changed:
                return name
        return None
    return Server(args.caller, service, router, execution=execution,
                  interval=cfg.interval_seconds, state_root=str(cfg.state_root),
                  protected=protected, dependency_check=dependency_check).serve()


if __name__ == "__main__":
    raise SystemExit(main())
