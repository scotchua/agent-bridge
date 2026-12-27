"""A bounded SQLite spool for mechanically-scoped local work.

It has no network client and no alternate execution route.  A caller supplies
an executor; a timed-out child leaves an explicit ``unknown`` disposition
instead of being retried automatically.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from .. import claude_token
from ..bounded_capture import capture_process
from . import quality


TERMINAL = frozenset({"complete", "failed", "cancelled", "expired", "unknown"})
FEEDBACK_REASONS = frozenset({"missed_key_point", "wrong_fact", "too_long", "too_short", "wrong_format", "other"})
MECHANICAL_TASKS = frozenset({"summarize", "extract", "classify", "checklist", "log_triage", "test_draft"})
# Summarize also covers short PR/commit/checkpoint drafts from supplied facts.
# Reusing the certified summary contract avoids inventing a new backend kind.
COORDINATOR_CHORES = frozenset({"log_triage", "summarize"})
#: Includes client_derived: this queue's only worker is the on-device model.
ALLOWED_CLASSIFICATIONS = frozenset({"synthetic", "public", "internal_nonclient", "client_derived"})
#: Fixed refusal reason for a mechanical task type that is real (it is in
#: ``MECHANICAL_TASKS``) but not carried by the queue's *currently configured*
#: backend -- e.g. disabled pilot kinds when the backend is
#: ``gemma_certified``. Kept separate from ``task_type_refused`` (a task type
#: that is not mechanical at all): one is "this queue never does that kind of
#: work"; this one is "this backend does not, today". Both refuse before
#: anything is queued.
UNSUPPORTED_KIND_REASON = "unsupported_kind"
SUMMARY_FLOOR_CHARS = 200
SUMMARY_INPUT_REFUSAL = "gemma_summary_input_too_short"


def _summary_input_refusal(text: str) -> str | None:
    # The delegate is the source of truth for this budget, sentence split,
    # and rendered bullet cost. Keep these in sync with its summarize contract.
    source_chars = len(text)
    budget = max(source_chars // 10, min(SUMMARY_FLOOR_CHARS, source_chars // 2))
    sentences = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n", text) if p.strip()]
    return None if any(len(sentence) + 3 <= budget for sentence in sentences) else SUMMARY_INPUT_REFUSAL


class AdmissionError(ValueError):
    """The job was not admitted to the durable queue."""


class JobNotFound(KeyError):
    pass


@dataclass(frozen=True)
class ResourceSnapshot:
    observed_at: float
    memory_pressure: str
    thermal_state: str
    ac_power: bool
    idle_seconds: float
    cpu_load_ratio: float = 0.0
    #: Fraction of CPU idle from a direct measurement (e.g. `top`), or None
    #: when that probe was unavailable. Load-average-per-core conflates
    #: waiting-on-I/O with genuine CPU contention; this is a second,
    #: independent signal that can rescue admission when load looks high
    #: but the CPU is demonstrably not busy. It never revokes admission
    #: that cpu_load_ratio alone already grants.
    cpu_idle_ratio: float | None = None


class Sampler(Protocol):
    def sample(self) -> ResourceSnapshot: ...


class Backend(Protocol):
    def run(self, payload: dict[str, Any], timeout_seconds: float) -> dict[str, Any]: ...


@dataclass(frozen=True)
class QueueCaps:
    max_jobs: int = 100
    max_input_bytes: int = 24_000
    bulk_ttl_seconds: float = 3600.0
    sample_max_age_seconds: float = 10.0
    # Aggressive local-first defaults. Bulk work may start while the operator
    # is active; actual pressure and heat remain hard stops below.
    bulk_min_idle_seconds: float = 0.0
    lease_seconds: float = 120.0
    timeout_seconds: float = 60.0
    max_load_per_core: float = 1.25
    #: Alternate admission threshold: a directly measured CPU idle fraction
    #: at or above this rescues admission when cpu_load_ratio alone would
    #: refuse it. See ResourceSnapshot.cpu_idle_ratio.
    min_cpu_idle_ratio: float = 0.10

    def __post_init__(self) -> None:
        for field in ("bulk_ttl_seconds", "sample_max_age_seconds", "lease_seconds", "timeout_seconds"):
            value = getattr(self, field)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{field} must be finite and positive")


_RUNTIME_REASONS = frozenset({
    "child payload lacks job id", "child did not return a JSON object",
    "executor result must be an object", "child output exceeded bounded capture",
    "child output capture failed",
})
_BACKEND_EXCEPTION_NAMES = frozenset({
    "RuntimeError", "ValueError", "TypeError", "OSError", "PermissionError",
    "FileNotFoundError", "KeyError", "IndexError", "UnicodeError",
    "UnicodeDecodeError", "JSONDecodeError", "TimeoutExpired",
})
#: The settings changed after this worker started; a restarted one has them.
RESTART_NEEDED = "gemma_config_restart_required"
_BACKEND_FIXED_REASONS = {
    "BackendSelectionError": frozenset({
        "gemma_config_reload_failed", RESTART_NEEDED,
    }),
}
_WORKER_VALUE_REASONS = frozenset({
    "worker path must be an existing absolute regular file",
    "worker state must be an existing absolute directory",
    "queue database unavailable", "queue provenance unavailable",
    "unsupported queue payload", "instruction must be text",
    "provider must be auto, apple, or qwen", "payload is not JSON",
    "payload must be an object",
})
_WORKER_RUNTIME_REASONS = frozenset({
    "private worker exited unsuccessfully", "private worker protocol response invalid",
    "private worker rejected request", "private worker response invalid",
})
_GEMMA_VALUE_REASONS = frozenset({
    "unsupported_kind", "input_invalid", "params_invalid",
    "params_invalid_for_gemma_certified", "job_id_invalid", "timeout_invalid",
    "model_digest_invalid", "delegate_sha256_invalid", "validator_sha256_invalid",
    "extract_documents_invalid", "payload_invalid", "log_triage_input_invalid",
    "delegate must be an existing absolute regular file",
    "python must be an existing absolute regular file",
    "receipt_validator must be an existing absolute regular file",
    "receipt_root must be an existing absolute directory",
})
_GEMMA_REFUSAL_REASONS = frozenset({
    "custom_instruction_unsupported", "delegate_source_changed",
    "receipt_validator_source_changed", "gemma_delegate_timeout",
    "gemma_delegate_unavailable", "gemma_delegate_output_overflow",
    "gemma_delegate_config_invalid", "gemma_delegate_usage_error",
    "gemma_delegate_import_error", "gemma_delegate_model_mismatch",
    "gemma_delegate_endpoint_unreachable", "gemma_delegate_input_invalid",
    "gemma_summary_input_too_short", "gemma_summary_budget_refused",
    "gemma_delegate_invalid_result", "gemma_delegate_internal_error",
    "classify_line_count_mismatch", "log_triage_output_invalid",
    "summary_empty_output", "local_model_thinking_unavailable",
    "local_model_thinking_ignored",
})
_GEMMA_RECEIPT_REASONS = frozenset({
    "receipt_validator_unloadable", "receipt_validator_contract_missing",
    "receipt_missing", "receipt_unreadable", "receipt_invalid",
    "receipt_contract_unsupported", "receipt_task_mismatch", "receipt_not_success",
    "receipt_model_digest_mismatch", "receipt_output_hash_kind_invalid",
    "output_not_utf8",
})
_CHILD_REASONS = {
    "ValueError": _WORKER_VALUE_REASONS | _GEMMA_VALUE_REASONS,
    "RuntimeError": _WORKER_RUNTIME_REASONS,
    "GemmaRefusal": _GEMMA_REFUSAL_REASONS,
    "GemmaReceiptError": _GEMMA_RECEIPT_REASONS,
}
FAILURE_TEXT_LIMIT = 200
# Local child protocols are JSON and normally tiny.  Four MiB leaves room for
# a deliberately verbose, mechanically-scoped response while retaining a
# hard refusal before a child can exhaust the queue worker's memory.
LOCAL_CHILD_CAPTURE_MAX_BYTES = 4 * 1024 * 1024


def _fixed_child_detail(error: str, detail: str) -> bool:
    if detail in _CHILD_REASONS[error]:
        return True
    match = re.fullmatch(r"extract_document_(\d+)_(invalid|oversize|deadline_exceeded|json_invalid|schema_invalid|value_absent)", detail)
    if match and error in {"ValueError", "GemmaRefusal"} and len(match[1]) <= 2 and int(match[1]) < 16:
        return True
    match = re.fullmatch(r"classify_line_(\d+)_invalid", detail)
    if match and error == "GemmaRefusal" and len(match[1]) <= 5 and 1 <= int(match[1]) <= 24_000:
        return True
    if error == "GemmaRefusal" and re.fullmatch(
            r"gemma_certification_refused_[a-z][a-z0-9_]{0,63}", detail):
        return True
    if error == "GemmaRefusal" and detail.startswith("classify_failed:"):
        reason = detail[len("classify_failed:"):]
        return any(_fixed_child_detail(kind, reason)
                   for kind in ("GemmaRefusal", "GemmaReceiptError", "ValueError"))
    if error == "GemmaRefusal":
        match = re.fullmatch(r"extract_document_(\d+)_failed:(.+)", detail)
        if match and len(match[1]) <= 2 and int(match[1]) < 16:
            return any(_fixed_child_detail(kind, match[2])
                       for kind in ("GemmaRefusal", "GemmaReceiptError", "ValueError"))
    return False


class _ChildFailure(RuntimeError):
    def __init__(self, output: str):
        super().__init__("child exited unsuccessfully" + _child_failure_suffix(output))


def _failure_text(exc: BaseException) -> str:
    """Record only known local diagnostics, never arbitrary exception text."""
    if type(exc) is _ChildFailure:
        return f"RuntimeError: {exc}"
    name = type(exc).__name__
    for reason in _BACKEND_FIXED_REASONS.get(name, ()):
        if exc.args == (reason,):
            return reason
    if type(exc) is RuntimeError and str(exc) in _RUNTIME_REASONS:
        return f"RuntimeError: {exc}"
    return name if name in _BACKEND_EXCEPTION_NAMES else "backend_failure"


def failure_code(error: Any) -> str:
    """Map stored failures to a closed vocabulary for content-free reports.

    Old records can contain only an exception class. Do not infer a cause from
    those, or expose arbitrary text (including certification identifiers).
    Document/line positions are deliberately collapsed across jobs.
    """
    if not isinstance(error, str):
        return "unknown_failure"
    classes = (_BACKEND_EXCEPTION_NAMES | frozenset(_CHILD_REASONS) | {"backend_failure"}
               | frozenset().union(*_BACKEND_FIXED_REASONS.values()))
    if error in classes:
        return error
    if error == "payload_unreadable":
        return error
    for reason in _RUNTIME_REASONS:
        if error == "RuntimeError: " + reason:
            return reason.replace(" ", "_")
    prefix = "RuntimeError: child exited unsuccessfully"
    if error == prefix:
        return "child_failed"
    for kind, reasons in _CHILD_REASONS.items():
        if error == prefix + ": " + kind:
            return kind
        detail_prefix = prefix + ": " + kind + ": "
        if not error.startswith(detail_prefix):
            continue
        detail = error[len(detail_prefix):]
        if len(detail) > FAILURE_TEXT_LIMIT or not _fixed_child_detail(kind, detail):
            return "unknown_failure"
        if kind == "GemmaRefusal":
            nested = re.fullmatch(r"(?:extract_document_\d+|classify)_failed:(.+)", detail)
            if nested:
                # Reuse the same fixed mapping for the underlying cause.
                return next((code for child_kind in _CHILD_REASONS
                             if (code := failure_code(prefix + ": " + child_kind + ": " + nested[1]))
                             != "unknown_failure"), "unknown_failure")
            if detail.startswith("gemma_certification_refused_"):
                return "gemma_certification_refused"
        if detail in reasons:
            return detail.replace(" ", "_").replace(",", "").replace("-", "_")
        match = re.fullmatch(r"extract_document_\d+_(invalid|oversize|deadline_exceeded|json_invalid|schema_invalid|value_absent)", detail)
        if match:
            return "extract_" + match[1]
        if re.fullmatch(r"classify_line_\d+_invalid", detail):
            return "classify_line_invalid"
    return "unknown_failure"


class FakeBackend:
    """Deterministic in-process executor for unit tests."""

    def __init__(self, fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None):
        self.fn = fn or (lambda payload: {"output": payload})
        self.calls: list[dict[str, Any]] = []

    def run(self, payload: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        self.calls.append(payload)
        return self.fn(payload)


def _child_failure_suffix(output: str) -> str:
    """Return only fixed diagnostics defined by the bundled child adapters."""
    try:
        value = json.loads(output or "")
    except (TypeError, ValueError):
        return ""
    if not isinstance(value, dict) or value.get("ok") is not False:
        return ""
    error, detail = value.get("error"), value.get("error_detail")
    if not isinstance(error, str) or error not in _CHILD_REASONS:
        return ""
    if isinstance(detail, str) and len(detail) <= FAILURE_TEXT_LIMIT and _fixed_child_detail(error, detail):
        return f": {error}: {detail}"
    return f": {error}"


class SubprocessBackend:
    """Run one side-effect-free child command with a hard timeout.

    The child reads one JSON payload from stdin and writes one JSON object to
    stdout.  It is intentionally not given environment overrides or any route
    selection option, except that bundled bridge adapters may receive the
    test-only Keychain-reader disable switch.
    """

    def __init__(self, command: list[str], *, capture_limit_bytes: int = LOCAL_CHILD_CAPTURE_MAX_BYTES,
                 bridge_child: bool = False):
        if not command or not all(isinstance(part, str) and part for part in command):
            raise ValueError("command must be a non-empty argv list")
        if isinstance(capture_limit_bytes, bool) or not isinstance(capture_limit_bytes, int) \
                or capture_limit_bytes <= 0:
            raise ValueError("capture_limit_bytes must be positive")
        self.command = tuple(command)
        self.capture_limit_bytes = capture_limit_bytes
        self.bridge_child = bridge_child
        self._lock = threading.Lock()
        self._processes: dict[str, subprocess.Popen[bytes]] = {}

    def run(self, payload: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        job_id = payload.get("job_id")
        if not isinstance(job_id, str):
            raise RuntimeError("child payload lacks job id")
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        if self.bridge_child:
            env.update(claude_token.disable_child_env())
        # Child stdout can be client-derived.  Allocate its anonymous capture
        # before the child starts so an allocation failure cannot orphan it;
        # a forced termination closes the descriptor without leaving a path.
        with tempfile.TemporaryFile(mode="w+b", prefix="agent-bridge-local-child-") as output_file:
            proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, start_new_session=True,
                                    env=env, shell=False)
            with self._lock:
                self._processes[job_id] = proc
            try:
                capture = capture_process(
                    proc, stdout_file=output_file,
                    limit=self.capture_limit_bytes, timeout=timeout_seconds,
                    stdin_data=json.dumps(payload).encode("utf-8"))
                if capture.failure == "timeout":
                    raise TimeoutError("child exceeded local execution timeout")
                if capture.failure == "output_overflow":
                    raise RuntimeError("child output exceeded bounded capture")
                if capture.failure is not None:
                    raise RuntimeError("child output capture failed")
                try:
                    output_file.seek(0)
                    output = output_file.read().decode("utf-8")
                except (OSError, UnicodeError) as exc:
                    raise RuntimeError("child output capture failed") from exc
            finally:
                with self._lock:
                    self._processes.pop(job_id, None)
        if capture.returncode != 0:
            raise _ChildFailure(output)
        try:
            value = json.loads(output)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("child did not return a JSON object") from exc
        if not isinstance(value, dict):
            raise RuntimeError("child did not return a JSON object")
        return value

    @staticmethod
    def _terminate_group(proc: "subprocess.Popen[bytes]", sig: int = getattr(signal, "SIGKILL", signal.SIGTERM)) -> None:
        """Kill the whole isolated process group, not only the immediate child.

        ``start_new_session=True`` above makes this child its own
        process-group leader, so anything it spawns (a further certified
        delegate process, in particular) shares that group unless it starts
        its own new session. A plain ``proc.kill()``/``proc.terminate()``
        signals only the immediate process by pid; a timed-out or cancelled
        job could leave a grandchild running past the queue's own deadline.
        Found by review: the timeout branch here used ``proc.kill()`` alone
        while ``cancel()`` a few lines down already used ``killpg`` -- the
        same bug fixed in one place and left live in the other.
        """
        if os.name != "posix":  # pragma: no cover - Windows is covered by Popen termination semantics
            proc.kill()
            return
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:  # macOS says this when the group has already finished.
            proc.send_signal(sig)

    def cancel(self, job_id: str) -> bool:
        """Terminate the isolated child process group for an active job."""
        with self._lock:
            proc = self._processes.get(job_id)
        if proc is None or proc.poll() is not None:
            return False
        self._terminate_group(proc, signal.SIGTERM)
        return True


#: Changes that hold only client-derived jobs. Everything else keeps running.
CLIENT_ONLY_DEPENDENCIES = frozenset({"gemma_model"})


#: The levels a result can have been produced at (see ``local_model_thinking``).
THINKING_LEVELS = ("low", "medium", "high")


class LocalQueue:
    """SQLite/WAL queue with content-addressed JSON blobs and one lease owner."""

    def __init__(self, root: str | Path, *, sampler: Sampler,
                 backend: Backend | None = None, caps: QueueCaps = QueueCaps(),
                 clock: Callable[[], float] = time.time,
                 allowed_task_types: "frozenset[str] | None" = None,
                 backend_id: str = "private_worker", client_data_health_gate: Any | None = None,
                 state_root: str | Path | None = None, thinking: str | None = None):
        self.root = Path(root)
        self.thinking = thinking
        self.state_root = Path(state_root) if state_root is not None else self.root.parent
        self.blobs = self.root / "blobs"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.blobs.mkdir(mode=0o700, exist_ok=True)
        self.db_path = self.root / "localq.sqlite3"
        self.lock_path = self.root / "executor.lock"
        self.sampler, self.backend, self.caps, self.clock = sampler, backend, caps, clock
        if not isinstance(backend_id, str) or not backend_id:
            raise ValueError("backend_id_invalid")
        self.backend_id = backend_id
        self.client_data_health_gate = client_data_health_gate
        # The kinds *this* backend actually carries. Defaults to every
        # mechanical task, unchanged from before this existed. A backend
        # that supports fewer kinds (``gemma_certified`` supports only
        # ``summarize`` by default) passes a narrower set here so an unsupported
        # kind is refused at submission, before anything is queued, rather
        # than discovered only when the executor finally runs it.
        self.allowed_task_types = (MECHANICAL_TASKS if allowed_task_types is None
                                  else frozenset(allowed_task_types))
        if not self.allowed_task_types <= MECHANICAL_TASKS:
            raise ValueError("allowed_task_types must be a subset of MECHANICAL_TASKS")
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _db(self):
        db = self._connect()
        try:
            yield db
        finally:
            db.close()

    def _init_db(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, idem_key TEXT UNIQUE NOT NULL, content_key TEXT UNIQUE NOT NULL,
                task_type TEXT NOT NULL, priority TEXT NOT NULL, classification TEXT NOT NULL,
                caller TEXT NOT NULL, purpose TEXT NOT NULL,
                params_json TEXT NOT NULL, input_blob TEXT NOT NULL, status TEXT NOT NULL,
                submitted_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL,
                lease_owner TEXT, lease_until REAL, cancel_requested INTEGER NOT NULL DEFAULT 0,
                result_blob TEXT, disposition_json TEXT, feedback_json TEXT, error TEXT)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if "backend_id" not in columns:
                try:
                    db.execute("ALTER TABLE jobs ADD COLUMN backend_id TEXT")
                except sqlite3.OperationalError:
                    # Another starter may have migrated after our PRAGMA.
                    # Only accept the error if the column now exists.
                    if "backend_id" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                        raise
            db.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, submitted_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS executor_lock (
                name TEXT PRIMARY KEY, owner TEXT NOT NULL, lease_until REAL NOT NULL)""")

    def _level_keys(self, normalized: str) -> dict[str | None, str]:
        """This work's key at each thinking level.

        The same work at another level is new work. With no level set the key
        is unchanged, so earlier results are still found.
        """
        return {level: hashlib.sha256(
            (normalized if level is None else f"{normalized}\nthinking={level}").encode("utf-8")).hexdigest()
                for level in {None, self.thinking, *THINKING_LEVELS}}

    @staticmethod
    def _normalized(value: Any) -> str:
        return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))

    def _blob(self, value: Any) -> str:
        raw = self._normalized(value).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        target = self.blobs / digest
        if not target.exists():
            temporary = self.blobs / ("." + digest + "." + uuid.uuid4().hex)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.replace(temporary, target)
            except PermissionError:
                # Windows refuses to replace a file another writer is
                # replacing or reading. A pre-existing name alone is not
                # enough, though: accept that race only when it really is
                # this content-addressed blob.
                if self._existing_blob_digest(target) != digest:
                    raise
            finally:
                # A successful replace has already removed this name. On a
                # Windows sharing failure, clean it after checking the target
                # so every error path leaves no private staging blob behind.
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        return digest

    #: Windows also refuses the *read* while the other writer's replace is
    #: in flight, so the verifying read retries briefly before concluding.
    BLOB_VERIFY_ATTEMPTS = 20
    BLOB_VERIFY_SLEEP_SECONDS = 0.025

    def _existing_blob_digest(self, target: Path) -> str | None:
        """The digest of an existing blob, or None if it cannot be read."""
        for attempt in range(self.BLOB_VERIFY_ATTEMPTS):
            try:
                return hashlib.sha256(target.read_bytes()).hexdigest()
            except OSError:
                if attempt + 1 < self.BLOB_VERIFY_ATTEMPTS:
                    time.sleep(self.BLOB_VERIFY_SLEEP_SECONDS)
        return None

    def _read_blob(self, digest: str) -> Any:
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("blob digest invalid")
        raw = (self.blobs / digest).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("blob content mismatch")
        return json.loads(raw.decode("utf-8"))

    def _admit(self, priority: str) -> ResourceSnapshot:
        try:
            snapshot = self.sampler.sample()
        except Exception as exc:  # sampling failure is conservative refusal
            raise AdmissionError("resource_sample_unavailable") from exc
        if not isinstance(snapshot, ResourceSnapshot):
            raise AdmissionError("resource_sample_invalid")
        age = self.clock() - snapshot.observed_at
        if age < -1 or age > self.caps.sample_max_age_seconds:
            raise AdmissionError("resource_sample_stale")
        if snapshot.memory_pressure != "normal" or snapshot.thermal_state != "normal":
            raise AdmissionError("resource_pressure")
        load_ok = 0 <= snapshot.cpu_load_ratio <= self.caps.max_load_per_core
        idle_ok = snapshot.cpu_idle_ratio is not None and snapshot.cpu_idle_ratio >= self.caps.min_cpu_idle_ratio
        if not (load_ok or idle_ok):
            raise AdmissionError("resource_cpu_load")
        if priority == "bulk" and (not snapshot.ac_power or snapshot.idle_seconds < self.caps.bulk_min_idle_seconds):
            raise AdmissionError("resource_bulk_policy")
        return snapshot

    def admit(self, priority: str) -> ResourceSnapshot:
        """Check current resource admission without changing queue state.

        Callers that need to decide whether to submit work must not reach
        into ``_admit``.  This intentionally exposes the identical caps and
        sampler check used immediately before execution; it does not reserve
        capacity and it does not weaken the authoritative check in
        :meth:`_run_once_under_lock`.
        """
        if priority not in {"interactive", "bulk"}:
            raise AdmissionError("priority_invalid")
        return self._admit(priority)

    def submit(self, *, task_type: str, input: str, params: dict[str, Any] | None,
               priority: str, classification: str, caller: str, purpose: str,
               idempotency_key: str | None = None,
               summary_preflight: bool = False) -> dict[str, Any]:
        if task_type not in MECHANICAL_TASKS:
            raise AdmissionError("task_type_refused")
        if task_type not in self.allowed_task_types:
            raise AdmissionError(UNSUPPORTED_KIND_REASON)
        if classification not in ALLOWED_CLASSIFICATIONS:
            raise AdmissionError("classification_refused")
        if (self.backend_id == "gemma_certified" and task_type == "log_triage"
                and classification not in {"synthetic", "public", "internal_nonclient"}):
            raise AdmissionError("classification_refused")
        if classification == "client_derived":
            reason = self._client_data_health_refusal()
            if reason is not None:
                raise AdmissionError(reason)
        if caller not in {"codex", "claude", "gemini"} or purpose not in {"work", "test"}:
            raise AdmissionError("provenance_invalid")
        if priority not in {"interactive", "bulk"}:
            raise AdmissionError("priority_invalid")
        if not isinstance(params or {}, dict):
            raise AdmissionError("params_invalid")
        if self.backend_id == "gemma_certified":
            from . import gemma_child  # deferred: only the gemma lane needs it
            reason = gemma_child.params_refusal(params or {}, task_type)
            if reason is not None:
                raise AdmissionError(reason)
        if not isinstance(input, str):
            raise AdmissionError("input_invalid")
        if self.backend_id == "gemma_certified" and task_type == "log_triage":
            try:
                gemma_child._triage_input_ids(input)
            except ValueError as exc:
                raise AdmissionError(str(exc)) from exc
        payload = {"task_type": task_type, "input": input, "params": params or {},
                   "priority": priority, "classification": classification,
                   "caller": caller, "purpose": purpose}
        normalized = self._normalized(payload)
        if len(normalized.encode("utf-8")) > self.caps.max_input_bytes:
            raise AdmissionError("input_too_large")
        # ``gemma_queue_caps_for`` widens the common spool only for extract
        # manifests.  Direct queue users bypass AutomaticIntake, so retain
        # the old certified cap here too for the single-call task contracts.
        if (self.backend_id == "gemma_certified" and task_type in {"summarize", "classify", "log_triage"}
                and len(normalized.encode("utf-8")) > QueueCaps().max_input_bytes):
            raise AdmissionError("input_too_large")
        keys = self._level_keys(normalized)
        content_key = keys[self.thinking]
        idem = idempotency_key or content_key
        if not isinstance(idem, str) or not idem or len(idem) > 256:
            raise AdmissionError("idempotency_key_invalid")
        with self._db() as db:
            existing = db.execute("SELECT * FROM jobs WHERE idem_key=? OR content_key=?", (idem, content_key)).fetchone()
        if existing is not None:
            if existing["idem_key"] == idem and existing["content_key"] not in keys.values():
                raise AdmissionError("idempotency_key_conflict")
            return self._public(existing, deduplicated=True)
        if self.quality_disabled(task_type):
            raise AdmissionError("quality_disabled")
        now = self.clock()
        expires = now + self.caps.bulk_ttl_seconds if priority == "bulk" else None
        job_id = uuid.uuid4().hex
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                count = db.execute("SELECT COUNT(*) FROM jobs WHERE status NOT IN ('complete','failed','cancelled','expired','unknown')").fetchone()[0]
                if count >= self.caps.max_jobs:
                    raise AdmissionError("queue_full")
                # Intake opts in here so every existing admission check,
                # including health and capacity, wins over a summary refusal.
                # Refuse before creating either a queued job or an input blob.
                if summary_preflight and self.backend_id == "gemma_certified" and task_type == "summarize":
                    reason = _summary_input_refusal(input)
                    if reason is not None:
                        raise AdmissionError(reason)
                blob = self._blob(input)
                db.execute("""INSERT INTO jobs(job_id,idem_key,content_key,task_type,priority,classification,caller,purpose,params_json,input_blob,status,submitted_at,updated_at,expires_at,backend_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (job_id, idem, content_key, task_type, priority, classification, caller, purpose, self._normalized(params or {}), blob,
                     "queued", now, now, expires, self.backend_id))
                db.execute("COMMIT")
        except sqlite3.IntegrityError:
            with self._db() as db:
                existing = db.execute("SELECT * FROM jobs WHERE idem_key=? OR content_key=?", (idem, content_key)).fetchone()
            if existing is not None:
                if existing["idem_key"] == idem and existing["content_key"] not in keys.values():
                    raise AdmissionError("idempotency_key_conflict")
                return self._public(existing, deduplicated=True)
            raise
        return {"job_id": job_id, "status": "queued", "deduplicated": False}

    def quality_disabled(self, task_type: str) -> bool:
        return task_type in quality.disabled_types(self.state_root, self.backend_id)

    def hold_quality(self) -> None:
        """Keep queued jobs durable and unclaimed while below the quality bar.

        A job waiting on a dependency keeps that mark. Replacing it would let
        the job run as soon as its type is allowed again, check or no check.
        """
        disabled = quality.disabled_types(self.state_root, self.backend_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT job_id,task_type,error FROM jobs WHERE status='queued'").fetchall():
                if str(row["error"] or "").startswith("waiting_on_dependency:"):
                    continue
                if row["task_type"] in disabled:
                    db.execute("UPDATE jobs SET error=?,updated_at=? WHERE job_id=?",
                               ("quality_disabled:" + row["task_type"], self.clock(), row["job_id"]))
                elif str(row["error"] or "").startswith("quality_disabled:"):
                    db.execute("UPDATE jobs SET error=NULL,updated_at=? WHERE job_id=?",
                               (self.clock(), row["job_id"]))
            db.execute("COMMIT")

    def _client_data_health_refusal(self, config_snapshot: Any | None = None) -> str | None:
        """Check the backend-specific client-data admission invariant.

        The health gate is intentionally consulted only after confirming the
        active backend can be bound to its delegate.  A bad/missing gate is a
        conservative health refusal, never an implicit admission.
        """
        if self.backend_id != "gemma_certified":
            return "client_data_backend_unsupported"
        gate = self.client_data_health_gate
        if gate is None:
            return "client_data_health_unverified"
        try:
            reason = (gate.check() if config_snapshot is None
                      else gate.check(config_snapshot=config_snapshot))
        except Exception:
            return "client_data_health_unverified"
        if reason in {None, "client_data_health_unverified", "client_data_health_failed",
                      "client_data_health_binding_mismatch"}:
            return reason
        return "client_data_health_unverified"

    def _get(self, db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFound(job_id)
        return row

    def _public(self, row: sqlite3.Row, *, deduplicated: bool = False) -> dict[str, Any]:
        return {"job_id": row["job_id"], "status": row["status"], "task_type": row["task_type"],
                "priority": row["priority"], "classification": row["classification"],
                "caller": row["caller"], "purpose": row["purpose"],
                "submitted_at": row["submitted_at"], "updated_at": row["updated_at"],
                "expires_at": row["expires_at"], "deduplicated": deduplicated,
                "cancel_requested": bool(row["cancel_requested"]), "error": row["error"],
                "admission": "deferred" if row["status"] == "queued" and str(row["error"] or "").startswith("deferred:") else "admitted"}

    def status(self, job_id: str) -> dict[str, Any]:
        with self._db() as db:
            return self._public(self._get(db, job_id))

    def hold_dependency(self, dependency: str | None) -> None:
        """Annotate queued local work without claiming or failing it."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if dependency in CLIENT_ONLY_DEPENDENCIES:
                db.execute("UPDATE jobs SET error=?,updated_at=? WHERE status='queued' AND classification='client_derived'",
                           ("waiting_on_dependency:" + str(dependency), self.clock()))
                db.execute("UPDATE jobs SET error=NULL,updated_at=? WHERE status='queued' "
                           "AND classification!='client_derived' AND error LIKE 'waiting_on_dependency:%'",
                           (self.clock(),))
            elif dependency:
                db.execute("UPDATE jobs SET error=?,updated_at=? WHERE status='queued'",
                           ("waiting_on_dependency:" + dependency, self.clock()))
            else:
                db.execute("UPDATE jobs SET error=NULL,updated_at=? WHERE status='queued' AND error LIKE 'waiting_on_dependency:%'",
                           (self.clock(),))
            db.execute("COMMIT")

    def result(self, job_id: str) -> dict[str, Any]:
        with self._db() as db:
            row = self._get(db, job_id)
        public = self._public(row)
        if row["status"] not in TERMINAL:
            return {**public, "ready": False}
        return {**public, "ready": True,
                "result": self._read_blob(row["result_blob"]) if row["result_blob"] else None,
                "disposition": json.loads(row["disposition_json"]) if row["disposition_json"] else None,
                "feedback": json.loads(row["feedback_json"]) if row["feedback_json"] else None}

    def cancel(self, job_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, job_id)
            if row["status"] == "queued":
                db.execute("UPDATE jobs SET status='cancelled',updated_at=?,disposition_json=? WHERE job_id=?",
                           (now, self._normalized({"outcome": "cancelled_before_execution"}), job_id))
            elif row["status"] == "running":
                db.execute("UPDATE jobs SET cancel_requested=1,updated_at=? WHERE job_id=?", (now, job_id))
            db.execute("COMMIT")
            public = self._public(self._get(db, job_id))
        if row["status"] == "running":
            cancel = getattr(self.backend, "cancel", None)
            if callable(cancel):
                cancel(job_id)
        return public

    def feedback(self, job_id: str, outcome: str, reason: str | None = None) -> dict[str, Any]:
        """Record one immutable usefulness observation for completed work only."""
        if outcome not in {"used", "reworked", "discarded"}:
            raise AdmissionError("feedback_invalid")
        if reason is not None and (outcome == "used" or not isinstance(reason, str)
                                   or reason not in FEEDBACK_REASONS):
            raise AdmissionError("feedback_reason_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, job_id)
            if row["status"] != "complete" or row["purpose"] != "work":
                raise AdmissionError("feedback_not_eligible")
            if row["feedback_json"] is not None:
                raise AdmissionError("feedback_immutable")
            value: dict[str, Any] = {"outcome": outcome, "recorded_at": self.clock()}
            if reason is not None:
                value["reason"] = reason
            db.execute("UPDATE jobs SET feedback_json=? WHERE job_id=?", (self._normalized(value), job_id))
            db.execute("COMMIT")
            return {"job_id": job_id, "feedback": value}

    def _recover_locked(self, db: sqlite3.Connection, now: float) -> int:
        """Recovery used only by a caller that already owns the executor lease."""
        cur = db.execute("""UPDATE jobs SET status='unknown',updated_at=?,error='executor_lease_lost',
            disposition_json=?,lease_owner=NULL,lease_until=NULL
            WHERE status='running' AND lease_until < ?""",
            (now, self._normalized({"outcome": "unknown", "reason": "executor_lease_lost"}), now))
        return cur.rowcount

    def _fail_unreadable_payload(self, job_id: str) -> dict[str, Any]:
        """Fail a claimed job whose stored input or parameters cannot be read.

        This happens before the backend receives anything, so it is known not
        to have executed.  Keep the diagnostic fixed: storage exceptions and
        corrupt contents can include task material.
        """
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE jobs SET status='failed',updated_at=?,lease_owner=NULL,lease_until=NULL,
                error='payload_unreadable',disposition_json=? WHERE job_id=?""",
                       (now, self._normalized({"outcome": "failed", "reason": "payload_unreadable"}),
                        job_id))
            db.execute("COMMIT")
        return self.result(job_id)

    def _acquire(self, db: sqlite3.Connection, owner: str, now: float) -> bool:
        until = now + self.caps.lease_seconds
        row = db.execute("SELECT owner,lease_until FROM executor_lock WHERE name='executor'").fetchone()
        if row is None:
            db.execute("INSERT INTO executor_lock(name,owner,lease_until) VALUES('executor',?,?)", (owner, until))
            return True
        if row["owner"] == owner or row["lease_until"] < now:
            db.execute("UPDATE executor_lock SET owner=?,lease_until=? WHERE name='executor'", (owner, until))
            return True
        return False

    def run_once(self, owner: str | None = None, *,
                 skip_client_derived: bool = False) -> dict[str, Any] | None:
        """Run at most one job while holding an OS file lock and SQLite lease.

        ``skip_client_derived`` keeps the claim itself off those jobs, so one
        submitted after the hold was marked, or whose mark was replaced, waits.
        """
        try:
            import fcntl
        except ImportError:  # pragma: no cover - supported POSIX deployments use flock
            return self._run_once_under_lock(owner, skip_client_derived)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
            return self._run_once_under_lock(owner, skip_client_derived)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _renew_lease_while_running(self, job_id: str, owner: str,
                                   stop: threading.Event) -> None:
        """Keep a live executor's lease from expiring while its job runs.

        Renews at a third of the lease, so two consecutive misses are still
        survivable. It only extends leases this owner still holds unexpired:
        the job must be running under this owner and the executor lock must
        be this owner's. A lease that lapsed (laptop sleep) or a lock another
        executor took stays lost, and renewal stops for good.
        """
        while not stop.wait(self.caps.lease_seconds / 3):
            try:
                with self._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    # Read the clock only once the write lock is held, so a
                    # sleep or lock wait cannot make an expired lease look live.
                    now = self.clock()
                    until = now + self.caps.lease_seconds
                    lock = db.execute("SELECT owner,lease_until FROM executor_lock WHERE name='executor'").fetchone()
                    renewed = 0
                    if lock is not None and lock["owner"] == owner and lock["lease_until"] >= now:
                        renewed = db.execute("UPDATE jobs SET lease_until=? WHERE job_id=? AND status='running' "
                                             "AND lease_owner=? AND lease_until>=?",
                                             (until, job_id, owner, now)).rowcount
                        if renewed:
                            db.execute("UPDATE executor_lock SET lease_until=? WHERE name='executor' AND owner=?",
                                       (until, owner))
                    db.execute("COMMIT")
                    if not renewed:
                        return
            except sqlite3.Error:
                # A busy database skips this beat; the next one retries.
                continue

    def _run_once_under_lock(self, owner: str | None = None, skip_client_derived: bool = False) -> dict[str, Any] | None:
        if self.backend is None:
            raise RuntimeError("no local executor configured")
        self.hold_quality()
        owner = owner or uuid.uuid4().hex
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._acquire(db, owner, now):
                db.execute("COMMIT")
                return None
            self._recover_locked(db, now)
            db.execute("UPDATE jobs SET status='expired',updated_at=?,disposition_json=? WHERE status='queued' AND expires_at IS NOT NULL AND expires_at < ?",
                       (now, self._normalized({"outcome": "expired"}), now))
            row = db.execute("SELECT * FROM jobs WHERE status='queued' AND (error IS NULL OR (error NOT LIKE 'waiting_on_dependency:%' AND error NOT LIKE 'quality_disabled:%')) AND (?=0 OR classification!='client_derived') ORDER BY CASE priority WHEN 'interactive' THEN 0 ELSE 1 END,submitted_at LIMIT 1",
                             (int(skip_client_derived),)).fetchone()
            if row is None:
                db.execute("COMMIT")
                return None
            try:
                self._admit(row["priority"])
            except AdmissionError as exc:
                db.execute("UPDATE jobs SET updated_at=?,error=? WHERE job_id=?",
                           (now, "deferred:" + str(exc), row["job_id"]))
                db.execute("COMMIT")
                return self.status(row["job_id"])
            db.execute("UPDATE jobs SET status='running',lease_owner=?,lease_until=?,updated_at=?,backend_id=? WHERE job_id=?",
                       (owner, now + self.caps.lease_seconds, now, self.backend_id, row["job_id"]))
            db.execute("COMMIT")
        outcome, result, error = "complete", None, None
        stop_renewal = threading.Event()
        renewer = None
        prepare = getattr(self.backend, "prepare_job", None)
        discard = getattr(self.backend, "discard_job", None)
        try:
            # An optional backend hook binds the health check and execution to
            # one operator config read. Never put this snapshot in the payload.
            try:
                snapshot = prepare(row["job_id"]) if prepare is not None else None
            except Exception as exc:
                if _failure_text(exc) != RESTART_NEEDED:
                    raise
                # Nothing is wrong with the job: this worker started before the
                # settings changed. It waits for one that has the new settings.
                return self._put_back(row["job_id"], owner, RESTART_NEEDED)
            if row["classification"] == "client_derived":
                reason = (self._client_data_health_refusal() if snapshot is None
                          else self._client_data_health_refusal(snapshot))
                if reason is not None:
                    now = self.clock()
                    with self._db() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("""UPDATE jobs SET status='failed',updated_at=?,lease_owner=NULL,lease_until=NULL,
                            error=?,disposition_json=? WHERE job_id=?""",
                                   (now, reason, self._normalized({"outcome": "failed", "reason": reason}),
                                    row["job_id"]))
                        db.execute("COMMIT")
                    return self.result(row["job_id"])
            try:
                input_value = self._read_blob(row["input_blob"])
                params = json.loads(row["params_json"])
                if not isinstance(input_value, str) or not isinstance(params, dict):
                    raise ValueError("stored payload has an invalid shape")
            except Exception:
                return self._fail_unreadable_payload(row["job_id"])
            payload = {"task_type": row["task_type"], "input": input_value,
                       "params": params, "job_id": row["job_id"]}
            if self.backend_id == "gemma_certified":
                # A job runs at the level it was asked for, even when the setting
                # changed while it waited. Its key says which level that was.
                keys = self._level_keys(self._normalized({
                    "task_type": row["task_type"], "input": input_value, "params": params,
                    "priority": row["priority"], "classification": row["classification"],
                    "caller": row["caller"], "purpose": row["purpose"]}))
                level = next((name for name, key in keys.items() if key == row["content_key"]), self.thinking)
                if level != self.thinking:
                    payload["thinking"] = level
            renewer = threading.Thread(target=self._renew_lease_while_running,
                                       args=(row["job_id"], owner, stop_renewal), daemon=True)
            renewer.start()
            result = self.backend.run(payload, self.caps.timeout_seconds)
            if not isinstance(result, dict):
                raise RuntimeError("executor result must be an object")
        except TimeoutError:
            outcome, error = "unknown", "execution_timeout"
        except Exception as exc:  # backend error was observed, so it is not indeterminate
            outcome, error = "failed", _failure_text(exc)
        finally:
            try:
                if renewer is not None and renewer.ident is not None:
                    stop_renewal.set()
                    renewer.join()
            finally:
                if discard is not None:
                    discard(row["job_id"])
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._get(db, row["job_id"])
            if current["cancel_requested"]:
                outcome, result, error = "cancelled", None, "cancel_requested"
            result_blob = self._blob(result) if result is not None else None
            disposition = {"outcome": outcome, "executor": "child" if isinstance(self.backend, SubprocessBackend) else "local"}
            db.execute("UPDATE jobs SET status=?,updated_at=?,lease_owner=NULL,lease_until=NULL,result_blob=?,error=?,disposition_json=? WHERE job_id=?",
                       (outcome, now, result_blob, error, self._normalized(disposition), row["job_id"]))
            db.execute("COMMIT")
        return self.result(row["job_id"])

    def _put_back(self, job_id: str, owner: str, reason: str) -> dict[str, Any]:
        """Return a claimed job that never started to its place in the queue."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            db.execute("UPDATE jobs SET status='cancelled',updated_at=?,lease_owner=NULL,lease_until=NULL,"
                       "error='cancel_requested',disposition_json=? "
                       "WHERE job_id=? AND status='running' AND lease_owner=? AND cancel_requested",
                       (now, self._normalized({"outcome": "cancelled"}), job_id, owner))
            db.execute("UPDATE jobs SET status='queued',updated_at=?,lease_owner=NULL,lease_until=NULL,error=? "
                       "WHERE job_id=? AND status='running' AND lease_owner=?",
                       (now, "deferred:" + reason, job_id, owner))
            db.execute("COMMIT")
        return self.status(job_id)

    def state_report(self) -> dict[str, Any]:
        with self._db() as db:
            rows = db.execute("SELECT status,COUNT(*) AS count FROM jobs GROUP BY status").fetchall()
            classes = db.execute("SELECT priority,COUNT(*) AS count FROM jobs WHERE status NOT IN ('complete','failed','cancelled','expired','unknown') GROUP BY priority").fetchall()
            held = db.execute("SELECT job_id,error FROM jobs WHERE status='queued' AND (error LIKE 'waiting_on_dependency:%' OR error LIKE 'quality_disabled:%')").fetchall()
        try:
            snapshot = self.sampler.sample()
            age = self.clock() - snapshot.observed_at
            fresh = isinstance(snapshot, ResourceSnapshot) and -1 <= age <= self.caps.sample_max_age_seconds
            base_ok = fresh and snapshot.memory_pressure == "normal" and snapshot.thermal_state == "normal"
            load_ok = 0 <= snapshot.cpu_load_ratio <= self.caps.max_load_per_core
            idle_ok = snapshot.cpu_idle_ratio is not None and snapshot.cpu_idle_ratio >= self.caps.min_cpu_idle_ratio
            base_ok = base_ok and (load_ok or idle_ok)
            interactive_verdict = "admissible" if base_ok else "deferred"
            bulk_verdict = "admissible" if base_ok and snapshot.ac_power and snapshot.idle_seconds >= self.caps.bulk_min_idle_seconds else "deferred"
            sample = {"age_seconds": age, "fresh": fresh, "memory_pressure": snapshot.memory_pressure,
                      "thermal_state": snapshot.thermal_state, "ac_power": snapshot.ac_power,
                      "idle_seconds": snapshot.idle_seconds, "cpu_load_ratio": snapshot.cpu_load_ratio,
                      "cpu_idle_ratio": snapshot.cpu_idle_ratio,
                      "verdict": {"interactive": interactive_verdict, "bulk": bulk_verdict}}
        except Exception:
            sample = {"fresh": False, "verdict": "deferred", "reason": "resource_sample_unavailable"}
        return {"schema": 1, "state": "local_queue", "counts": {row["status"]: row["count"] for row in rows},
                "queue_depth_by_class": {row["priority"]: row["count"] for row in classes},
                "waiting_jobs": {row["job_id"]: row["error"] for row in held},
                "disabled_for_quality": sorted(quality.disabled_types(self.state_root, self.backend_id)),
                "resource": sample, "caps": asdict(self.caps), "executor": "single_flock_lease"}
