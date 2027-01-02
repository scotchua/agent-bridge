"""Durable, caller-bound dispatch to the two bounded implementation harnesses.

This module is deliberately a scheduler, not a new execution sandbox.  It
invokes the existing provider-specific harness and returns only durable receipt
metadata.  It never applies a patch to the operator checkout, commits, pushes,
merges, or injects work into a desktop conversation.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
import functools
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Mapping

_LOG = logging.getLogger(__name__)
_GEMINI_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _valid_gemini_session_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or ".." in cleaned or not _GEMINI_SESSION_ID_RE.fullmatch(cleaned):
        return None
    return cleaned

from agent_bridge.platform import platform as host_platform
from agent_bridge.bounded_capture import capture_process

from ..execution import claude_config, gemini_sessions, slot_home, verify_policy
from . import autoroute
from ..execution import job_source
from .. import operator_settings, runner, store
from .. import claude_token, config as bridge_config, send_binding, model_resolver, model_rejection_memory
from ..rulebook import attach as rulebook_attach
from ..capacity_router import MAX_QUEUED_JOB_AGE_SECONDS, RoutingError, StageRouter
from ..random_id import random_hex_id
from . import windows_privacy as wpv


ALLOWED_CLASSIFICATIONS = frozenset({"synthetic", "public", "internal_nonclient"})
CLIENT_DERIVED = "client_derived"
AIDER_CLASSIFICATIONS = frozenset({"synthetic", "public", "internal_nonclient"})
PROVIDER_FOR_CALLER = {"claude": "codex", "codex": "claude"}
PROVIDERS_FOR_CALLER = {
    "claude": ("codex", "gemini"),
    "codex": ("claude", "gemini"),
    "gemini": ("claude", "codex"),
}
EXECUTION_PROVIDERS = ("claude", "codex", "gemini", "aider")
REVIEW_PROVIDERS = ("claude", "codex", "gemini")
BRIEF_SNAPSHOT = "brief.snapshot"
MAX_BRIEF_BYTES = 100_000
WAIT_AT_LAUNCH = frozenset({"execution_stage_ledger_unavailable", "active_session_conflict",
                            "project_policy_unavailable"})
LAUNCH_RETRY_SECONDS = 60
# The stage ledger is shared, so a short outage is retried soon and in order.
# After this many tries the job steps aside like any other that cannot launch.
LEDGER_RETRY_SECONDS = 5
LEDGER_ORDERED_RETRIES = 3
provider_spawn_guard: ContextVar[Callable[[], None] | None] = ContextVar(
    "provider_spawn_guard", default=None)
TERMINAL = frozenset({"complete", "failed", "blocked"})
_OMITTED = object()
_SELECTION_FIELDS = ("model_selection", "work_profile", "tier", "step_down_reason",
                     "model", "model_requested", "model_resolved", "effort")

# Execution is deliberately one finite job, not a generation call followed by
# unaccounted-for verification and cleanup.  The generation limit remains the
# public ``timeout_seconds`` field for compatibility with existing callers.
DEFAULT_VERIFY_TIMEOUT_SECONDS = 300
DEFAULT_CLEANUP_TIMEOUT_SECONDS = 60
DEFAULT_JOB_OVERHEAD_SECONDS = 300
#: How each provider says the model itself has no room. A used-up allowance is not this.
MODEL_FULL = re.compile(r"Selected model is at capacity|UNAVAILABLE \(code 503\)|\b529\b.*overloaded|overloaded.*\b529\b",
                        re.IGNORECASE)
#: Written in a request only when given.
OPTIONAL_IDENTITY = ("resume_session_id", "parent_job_id", "target_branch", "exception_id")
#: What automatic selection decides. Two requests that both leave the choice to
#: the bridge are the same request, also when the choice comes out differently.
AUTOMATIC_CHOICE = frozenset({"model", "model_resolved", "tier", "step_down_reason", "effort"})
MAX_GENERATION_TIMEOUT_SECONDS = 7200
MAX_VERIFY_TIMEOUT_SECONDS = 3600
MAX_CLEANUP_TIMEOUT_SECONDS = 300
MAX_TOTAL_TIMEOUT_SECONDS = 14_400
# The harness's own commands retain their 16 MiB stream cap.  Its parent gets
# a larger, still finite cap so verbose verification does not fail merely
# because several bounded command transcripts were reported together.
HARNESS_CAPTURE_MAX_BYTES = 64 * 1024 * 1024
# Only the final JSON receipt line is interpreted by this parent.  Its maximum
# size is the bounded harness capture, not an arbitrary diagnostic tail: a
# receipt includes the complete before/after porcelain snapshots and can
# legitimately exceed 64 KiB in a dirty checkout.


def _posix_job_sources_enabled() -> bool:
    """Keep source admission deliberately unavailable outside POSIX."""
    return os.name == "posix"


class ExecutionAdmissionError(ValueError):
    """A dispatch request does not satisfy the execution-lane contract."""

    def __init__(self, reason: str, *, suggested_model: str | None = None,
                 details: dict[str, Any] | None = None,
                 project_refusal: dict[str, str] | None = None):
        super().__init__(reason)
        self.suggested_model = suggested_model
        self.details = details
        self.project_refusal = project_refusal


def _work_profile(kind: str, value: object = _OMITTED) -> dict[str, str]:
    if value is _OMITTED:
        return {"kind": "review" if kind == "review" else "production", "difficulty": "routine"}
    if (not isinstance(value, dict) or set(value) != {"kind", "difficulty"}
            or value["kind"] not in bridge_config.WORK_KINDS
            or value["difficulty"] not in bridge_config.DIFFICULTIES):
        raise ExecutionAdmissionError("work_profile_invalid")
    return dict(value)


@dataclass(frozen=True)
class Harnesses:
    codex: Path
    claude: Path
    python: Path
    # The configuration directory the Claude harness signs in against. It
    # selects a store, it is not a credential. Keeping the lane off the
    # default ~/.claude store stops a concurrent desktop refresh from signing
    # the lane out; claude_config decides which directory is allowed.
    claude_config_dir: Path | None = None
    # The review harness is bundled with the bridge.  Keeping it optional
    # preserves existing configuration objects and makes an absent review
    # installation a named refusal rather than an implementation fallback.
    codex_review: Path | None = None
    provider_executable: Callable[[str], str | None] | None = None
    aider: Path | None = None
    aider_config: Path | None = None
    gemini: Path | None = None
    gemini_review: Path | None = None
    gemini_allowed_account_domains: tuple[str, ...] = ()
    codex_home: Path | None = None
    claude_review: Path | None = None


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        try:
            host_platform.enforce_owner_only_file(fd)
        except BaseException:
            # Windows cannot unlink an open file. Close before cleanup while
            # preserving the original ACL-enforcement failure.
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


STEPS_FILENAME = "steps.jsonl"
STEP_PROVIDER_SPAWNED = "provider_spawned"
# A job interrupted before any provider process began may go back in the queue
# this many times. Beyond that it is held for a person, as before.
MAX_RESUMES = 2


def _step_id(job_id: str, step: str, attempt: int) -> str:
    return hashlib.sha256(f"{job_id}\0{step}\0{attempt}".encode("utf-8")).hexdigest()


def _read_steps(job_dir: Path) -> list[dict[str, Any]] | None:
    """Return the job's step records, or None when it has no ledger.

    A torn final line (a crash mid-append) is ignored; every earlier line was
    fsynced whole.
    """
    try:
        text = (job_dir / STEPS_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


HARNESS_PROCESS_FILENAME = "harness.process.json"
ORPHAN_REAP_GRACE_SECONDS = 2.0


def _send_began(job_dir: Path, steps: list[dict[str, Any]] | None, attempt: Any) -> bool:
    """Whether this run reached a provider. An earlier run that ended says nothing about this one."""
    begun = [step.get("step_id") for step in steps or ()
             if step.get("step") == STEP_PROVIDER_SPAWNED and step.get("phase") == "begin"]
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
        return bool(begun)  # The run can't be told apart, so assume it did.
    return _step_id(job_dir.name, STEP_PROVIDER_SPAWNED, attempt) in begun


def _record_harness_process(job_dir: Path, pid: int) -> bool:
    """Record the harness's process group so a restarted worker can reap it.

    The harness runs in its own session, so killing the worker leaves it
    running with nobody reading its output. The record identifies the group,
    its leader's start time and the worker that owns it.
    """
    try:
        pgid = host_platform.isolated_process_group(pid)
        worker = os.getpid()
        record = {"leader_pid": pid, "pgid": pgid,
                  "leader_start": host_platform.process_identity(pid),
                  "worker_pid": worker,
                  "worker_start": host_platform.process_identity(worker)}
        if pgid != pid:
            return False
        store.atomic_write_json(str(job_dir / HARNESS_PROCESS_FILENAME), record)
        return True
    except (OSError, subprocess.SubprocessError, ExecutionAdmissionError) as exc:
        _LOG.warning("harness process record not written for %s (pid %s): %s",
                     job_dir.name, pid, type(exc).__name__)
        return False


def _forget_harness_process(job_dir: Path) -> None:
    try:
        (job_dir / HARNESS_PROCESS_FILENAME).unlink()
    except FileNotFoundError:
        pass


SCRATCH_FILENAME = "scratch.path"
SCRATCH_PREFIX = "agent-bridge-job-"


def _make_scratch(job_dir: Path) -> Path:
    """Create the job's private temporary folder and record where it is.

    It is outside the queue because a local socket path is limited to 104
    bytes on macOS, which a folder inside the queue can exceed.
    """
    _clear_scratch(job_dir)
    # Recorded first, so a crash here cannot leave a folder nobody knows about.
    scratch = Path("/tmp").resolve() / f"{SCRATCH_PREFIX}{secrets.token_hex(8)}"
    store.atomic_write_json(str(job_dir / SCRATCH_FILENAME), {"path": str(scratch)})
    try:
        scratch.mkdir(mode=0o700)
    except FileExistsError:
        # Somebody else's folder: forget it, so cleanup cannot remove it.
        (job_dir / SCRATCH_FILENAME).unlink()
        raise
    return scratch


def _is_own_folder(folder: Path) -> bool:
    """A real folder of this user. Others cannot replace one in sticky /tmp."""
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _open_folders(folder: Path) -> None:
    """Let the owner remove a tree in which a tool left read-only folders."""
    os.chmod(folder, 0o700)
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                _open_folders(Path(entry.path))


def _clear_scratch(job_dir: Path) -> None:
    """Remove the job's temporary folder once no recorded process can use it."""
    record = job_dir / SCRATCH_FILENAME
    if ((job_dir / HARNESS_PROCESS_FILENAME).exists()
            or (job_dir / runner.EXECUTION_PROCESS_FILENAME).exists()):
        return
    try:
        scratch = Path(json.loads(record.read_text(encoding="utf-8"))["path"])
        if (scratch.parent == Path("/tmp").resolve() and scratch.name.startswith(SCRATCH_PREFIX)
                and _is_own_folder(scratch)):
            shutil.rmtree(scratch, ignore_errors=True)
            if _is_own_folder(scratch):
                _open_folders(scratch)
                shutil.rmtree(scratch)
        record.unlink()
    except FileNotFoundError:
        record.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError):
        _LOG.warning("temporary folder could not be removed for %s", job_dir.name)


def _positive_int(value: object, floor: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > floor


GROUP_GONE = "group is gone"


def _orphan_identity(record: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether a recorded harness group is still the one this job started."""
    pgid, leader, worker = (record.get("pgid"), record.get("leader_pid"),
                            record.get("worker_pid"))
    if not _positive_int(pgid, 1) or not _positive_int(leader, 1):
        return False, "no usable process group recorded"
    if not _positive_int(worker, 0):
        return False, "no worker recorded"
    if host_platform.is_own_process_group(pgid):
        return False, "refuses to signal the worker's own group"
    worker_identity = host_platform.process_group_identity(worker)
    identity = host_platform.process_group_identity(leader)
    if identity is None:
        failed_probe = "worker" if worker_identity is None else "process"
        return False, f"{failed_probe} identity could not be verified"
    observed_start, observed_pgid = identity
    if observed_start == "-":  # Some ps versions print this for a zombie.
        observed_start = ""
    recorded_start = str(record.get("leader_start") or "").strip()
    if observed_start and recorded_start and observed_start != recorded_start:
        return False, GROUP_GONE
    if observed_pgid != str(pgid):
        if host_platform.process_tree_alive(pgid):
            return False, "recorded group still has live members"
        return False, GROUP_GONE
    if not recorded_start or not observed_start:
        return False, "no spawn identity recorded"
    # A live process with the recorded worker's pid is that worker only if it
    # also has its start time; a recycled pid (after a reboot, or this very
    # restarted worker reusing the pid) is not, and does not block the reap.
    # A failed probe proves nothing, so it blocks.
    if worker_identity is None:
        return False, "worker identity could not be verified"
    observed_worker = worker_identity[0]
    recorded_worker = str(record.get("worker_start") or "").strip()
    if observed_worker and (not recorded_worker or observed_worker == recorded_worker):
        return False, "the worker that started it is still running"
    return True, "identity verified"


def _reap_orphaned_harness(job_dir: Path, filename: str = HARNESS_PROCESS_FILENAME) -> dict[str, Any] | None:
    """Stop a harness group a dead worker left running, if it is provably ours.

    Only a record that outlived its run is a candidate: the worker deletes
    it when it sees the harness finish. Returns what was done, for the
    receipt, or None when there was no record. The record itself is kept:
    the caller deletes it (``_forget_harness_process``) only after the
    receipt holding this outcome is durable and only when the outcome says
    nothing is left to clean up, so a crash during the reap is retried.
    Never raises for an operating-system failure: recovery of other jobs
    must go on.
    """
    path = job_dir / filename
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict):
        return {"identity": "process record unreadable", "signalled": False,
                "manual_cleanup_may_be_needed": True}
    try:
        safe, reason = _orphan_identity(record)
    except (OSError, subprocess.SubprocessError) as exc:
        safe, reason = False, f"process identity check failed: {type(exc).__name__}"
    outcome: dict[str, Any] = {"pgid": record.get("pgid"), "identity": reason,
                               "signalled": False}
    if safe:
        try:
            report = host_platform.terminate_process_tree(int(record["pgid"]),
                                                          ORPHAN_REAP_GRACE_SECONDS)
        except OSError as exc:
            report = {"error": type(exc).__name__}
        outcome.update({key: value for key, value in report.items() if key != "pgid"})
        outcome["signalled"] = bool(report.get("sigterm") or report.get("sigkill"))
        cleared = bool(report.get("group_gone_after_sigterm")
                       or report.get("group_gone_after_sigkill"))
        if not cleared:
            outcome["manual_cleanup_may_be_needed"] = True
    elif reason != GROUP_GONE:
        outcome["manual_cleanup_may_be_needed"] = True
    return outcome


def _append_step(job_dir: Path, step: str, phase: str, at: float,
                 attempt: int = 0) -> None:
    """Append one step record, once per (step_id, phase), and fsync it.

    The record is durable before this returns, so a begin record written
    ahead of a provider spawn survives the process dying right after it.
    """
    record = {"step_id": _step_id(job_dir.name, step, attempt), "step": step,
              "phase": phase, "at": at}
    path = job_dir / STEPS_FILENAME
    created = not path.exists()
    for existing in _read_steps(job_dir) or ():
        if (existing.get("step_id"), existing.get("phase")) == (record["step_id"], phase):
            return
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    if created:
        # Make the new directory entry durable too, where the OS allows it.
        try:
            dir_fd = os.open(job_dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)


def _harness_group_state(process: subprocess.Popen[bytes], job_dir: Path) -> str:
    """Whether this worker's harness group is "ours", "gone" or "unknown".

    An unreaped leader holds its pid, so its group is ours. Once it is reaped
    the pid can be given to an unrelated process, so the group is "ours" only
    when the recorded start time is known and nothing contradicts it.
    """
    if process.poll() is None:
        return "ours"
    if not host_platform.process_tree_alive(process.pid):
        return "gone"
    try:
        recorded = _read_json(job_dir / HARNESS_PROCESS_FILENAME).get("leader_start")
    except ExecutionAdmissionError:
        recorded = None
    identity = host_platform.process_group_identity(process.pid)
    if identity is None or identity[0] == "-" or not isinstance(recorded, str) or recorded in ("", "-"):
        return "unknown"
    # No start time means the leader is gone and only its helpers remain.
    return "ours" if identity[0] in ("", recorded) else "gone"


def _close_harness_group(process: subprocess.Popen[bytes], job_dir: Path) -> bool:
    """Stop helpers that outlived a finished harness. True when none remain.

    A tool can leave a quiet background process in the harness's group. It is
    stopped here, and the finished job keeps its result.
    """
    if process.poll() is None:
        return False
    if _harness_group_state(process, job_dir) == "ours":
        host_platform.terminate_process_tree(process.pid, 0)
    deadline = time.monotonic() + ORPHAN_REAP_GRACE_SECONDS
    while _harness_group_state(process, job_dir) != "gone":
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    provider = _reap_orphaned_harness(job_dir, runner.EXECUTION_PROCESS_FILENAME)
    if provider is None:
        return True
    if provider.get("manual_cleanup_may_be_needed"):
        return False
    (job_dir / runner.EXECUTION_PROCESS_FILENAME).unlink(missing_ok=True)
    return True


def _attempt_of(job_dir: Path) -> int:
    try:
        value = json.loads((job_dir / "receipt.json").read_text(encoding="utf-8")).get("resume_count", 0)
    except (OSError, ValueError, AttributeError):
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ExecutionAdmissionError("execution_receipt_unreadable") from exc
    if not isinstance(value, dict):
        raise ExecutionAdmissionError("execution_receipt_invalid")
    return value


class SubprocessHarnessExecutor:
    """Invoke only a configured bounded harness, with no shell or fallback."""

    # The queue writes the provider_spawned begin record for an executor that
    # does not, before calling it. This one writes it itself, immediately
    # before the process spawn, so earlier refusals cost the job nothing.
    records_provider_spawn = True

    def __init__(self, harnesses: Harnesses, *, client_derived_routes: frozenset[str] = frozenset(),
                 capture_limit_bytes: int = HARNESS_CAPTURE_MAX_BYTES, state_root: str | None = None):
        # Construction stays portable so Windows MCP clients can inspect queue
        # work. Dispatch and the worker both refuse on Windows.
        for name in ("codex", "claude", "python"):
            path = getattr(harnesses, name)
            if not path.is_absolute() or not path.is_file():
                raise ExecutionAdmissionError(f"{name}_harness_unavailable")
        if not os.access(harnesses.python, os.X_OK):
            raise ExecutionAdmissionError("python_harness_not_executable")
        directory = harnesses.claude_config_dir
        # Checked at construction as well as at dispatch. A wrong store found
        # here is a setup problem an operator can fix before any job is
        # claimed; found at dispatch it is a failed job.
        if directory is not None and not claude_config.is_ready(directory):
            raise ExecutionAdmissionError("claude_config_dir_unavailable")
        self.harnesses = harnesses
        self.state_root = state_root
        self.client_derived_routes = client_derived_routes
        if isinstance(capture_limit_bytes, bool) or not isinstance(capture_limit_bytes, int) \
                or capture_limit_bytes <= 0:
            raise ExecutionAdmissionError("execution_capture_limit_invalid")
        self.capture_limit_bytes = capture_limit_bytes

    def __call__(self, request: dict[str, Any], job_dir: Path, *,
                 before_spawn: Callable[[], None] | None = None,
                 claim: ExecutionClaim | None = None) -> dict[str, Any]:
        generation_timeout = request.get("timeout_seconds")
        # A request queued before the deadline contract carries none of the
        # three phase fields.  Give it the defaults it would have been admitted
        # with rather than failing work that was valid when it was queued.
        legacy = not any(key in request for key in (
            "verify_timeout_seconds", "cleanup_timeout_seconds", "total_timeout_seconds"))
        verify_timeout = request.get("verify_timeout_seconds",
                                     DEFAULT_VERIFY_TIMEOUT_SECONDS if legacy else None)
        cleanup_timeout = request.get("cleanup_timeout_seconds",
                                      DEFAULT_CLEANUP_TIMEOUT_SECONDS if legacy else None)
        total_timeout = request.get("total_timeout_seconds")
        provider = request["provider"]
        is_review = request.get("kind") == "review"
        if is_review and provider not in REVIEW_PROVIDERS:
            raise ExecutionAdmissionError("review_provider_unsupported")
        if is_review and provider == "claude":
            if request["classification"] not in ALLOWED_CLASSIFICATIONS:
                raise ExecutionAdmissionError("claude_review_classification_not_eligible")
            if request.get("author_provider") == provider:
                raise ExecutionAdmissionError("review_direction_invalid")
            if request.get("verify_argv") != []:
                raise ExecutionAdmissionError("review_verify_argv_forbidden")
        if provider == "aider":
            if request["classification"] not in AIDER_CLASSIFICATIONS or is_review:
                raise ExecutionAdmissionError("aider_classification_or_kind_refused")
            if self.harnesses.aider is None:
                raise ExecutionAdmissionError("aider_harness_unavailable")
        if provider == "gemini":
            req_harness = self.harnesses.gemini_review if is_review else self.harnesses.gemini
            if req_harness is None or not req_harness.is_absolute() or not req_harness.is_file():
                raise ExecutionAdmissionError("gemini_harness_unavailable")
        slot = claim.receipt["provider_slot"] if claim is not None else 1
        if provider == "claude" and not claude_config.is_ready(
                self.harnesses.claude_config_dir):
            # Checked before the platform check, on every platform. A missing
            # or wrong store is the operator's setup problem and is reported
            # as such wherever the dispatcher runs; the platform refusal below
            # is about this executor, not about the request.
            raise ExecutionAdmissionError("claude_config_dir_unavailable")
        if os.name != "posix":
            raise ExecutionAdmissionError("execution_worker_platform_unsupported")
        # Before any provider run. The verify step runs with this worker's
        # PATH; a command that cannot start here would otherwise fail only
        # after the whole generation, minutes later (live jobs 9e66f13c,
        # 2039124c, c0849b26, beffeccc, 7dcda0b7).
        if not is_review:
            try:
                verify_policy.check_runnable(request["verify_argv"],
                                             os.environ.get("PATH", "/usr/bin:/bin"))
            except verify_policy.VerifyPolicyError as exc:
                raise ExecutionAdmissionError(f"verify_not_runnable: {exc}") from None
        # Imported only at execution time so the queue/status MCP remains
        # importable on Windows, where the persistent worker is not supported.
        import pwd
        base = request["base_commit"] if "base_commit" in request else request["base"]
        pinned_job_source = not is_review and "base_commit" in request
        if is_review:
            harness = getattr(self.harnesses, f"{provider}_review")
            if harness is None or not harness.is_absolute() or not harness.is_file():
                raise ExecutionAdmissionError("review_harness_unavailable")
            argv = [str(self.harnesses.python), "-P", str(harness), "run", request["brief"],
                   "--repo", request["repo"], "--base", base, "--head", request["head"],
                   "--classification", request["classification"], "--author-provider", request["author_provider"],
                   "--reviewer-provider", request["provider"], "--model", request["model"],
                   "--reasoning-effort", request["effort"], "--tasks-dir", str(job_dir / "harness"),
                   "--dispatch-record", str(job_dir / "request.json"),
                   "--timeout", str(request["timeout_seconds"])]
        else:
            harness = getattr(self.harnesses, provider)
            argv = [str(self.harnesses.python), "-P", str(harness), request["brief"],
                   "--repo", request["repo"], "--base", base,
                   "--timeout", str(generation_timeout),
                   "--verify-timeout", str(verify_timeout),
                   "--cleanup-timeout", str(cleanup_timeout)]
        executable = (self.harnesses.provider_executable(provider)
                      if self.harnesses.provider_executable else None)
        if self.harnesses.provider_executable and not executable:
            raise ExecutionAdmissionError("provider_executable_unavailable")
        if executable:
            argv += [f"--{provider}-bin", executable]
        if provider != "aider":
            try:
                home = slot_home.prepare(provider, slot)
            except (ValueError, OSError) as exc:
                raise ExecutionAdmissionError("execution_slot_home_unavailable") from exc
        if provider == "codex":
            if self.harnesses.codex_home is not None:
                argv += ["--codex-home", str(self.harnesses.codex_home)]
            if not is_review:
                argv += ["--classification", request["classification"],
                         "--model", request["model"], "--reasoning-effort", request["effort"],
                         "--tasks-dir", str(job_dir / "harness")]
        elif provider == "aider":
            argv += ["--classification", request["classification"], "--model", request["model"],
                     "--task-root", str(job_dir / "harness")]
            if self.harnesses.aider_config is not None:
                argv += ["--config", str(self.harnesses.aider_config)]
        elif provider == "gemini":
            if not is_review:
                argv += ["--classification", request["classification"],
                         "--model", request["model"], "--effort", request["effort"],
                         "--task-root", str(job_dir / "harness")]
                if request.get("resume_session_id"):
                    argv += ["--resume-session-id", str(request["resume_session_id"])]
                    if "resume_binding" in request:
                        argv += ["--resume-binding-json", json.dumps(request["resume_binding"])]
        else:
            # Fail closed rather than let the harness fall back to the shared
            # default store; an unisolated lane is the recurring login-loss
            # bug, and a store that is not the lane's own is not a store this
            # dispatcher may point a subscription login at.
            directory = self.harnesses.claude_config_dir
            if not claude_config.is_ready(directory, home=home):
                raise ExecutionAdmissionError("claude_config_dir_unavailable")
            argv += ["--claude-config-dir", str(directory)]
            if not is_review:
                argv += ["--classification", request["classification"],
                         "--model", request["model"], "--effort", request["effort"],
                         "--task-root", str(job_dir / "harness")]
        if provider == "gemini":
            for domain in self.harnesses.gemini_allowed_account_domains:
                argv += ["--allowed-account-domain", domain]
        if ("execution" in operator_settings.client_derived_routes(legacy=[self.client_derived_routes])
                and provider != "aider"
                and (not is_review or request["classification"] == CLIENT_DERIVED)):
            argv += ["--client-derived-routes", "execution"]
        if request.get("exception_id") is not None and not is_review:
            argv += ["--exception-id", request["exception_id"]]
        if pinned_job_source:
            argv += ["--job-source", str(job_dir)]
        if provider in {"codex", "gemini"} and not is_review:
            # Legacy queued jobs already selected their checks too. Never
            # reload a newer repo default behind their recorded deadline.
            source = request.get("verification_default", "explicit" if request["verify_argv"] else "none")
            argv += ["--verification-default", source]
        for command in request["verify_argv"]:
            argv += ["--verify-json", json.dumps(command, separators=(",", ":"))]
        # Reject a stale or tampered durable request immediately before it can
        # reach the process boundary.  Earlier configuration and runnable
        # checks deliberately retain their more useful fixed refusals.
        deadlines = ((generation_timeout, MAX_GENERATION_TIMEOUT_SECONDS),
                     (verify_timeout, MAX_VERIFY_TIMEOUT_SECONDS),
                     (cleanup_timeout, MAX_CLEANUP_TIMEOUT_SECONDS))
        if not legacy:
            deadlines += ((total_timeout, MAX_TOTAL_TIMEOUT_SECONDS),)
        if any(isinstance(value, bool) or not isinstance(value, int)
               or not 1 <= value <= maximum for value, maximum in deadlines):
            raise ExecutionAdmissionError("execution_deadline_invalid")
        checks = request.get("verify_argv")
        if not isinstance(checks, list):
            raise ExecutionAdmissionError("execution_deadline_invalid")
        required_total = (generation_timeout + len(checks) * verify_timeout
                          + 3 * cleanup_timeout + DEFAULT_JOB_OVERHEAD_SECONDS)
        if legacy:
            total_timeout = required_total
        if total_timeout < required_total:
            raise ExecutionAdmissionError("execution_deadline_invalid")
        account = pwd.getpwuid(os.getuid()).pw_name
        scratch = _make_scratch(job_dir)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": str(Path.home()), "LANG": "C.UTF-8",
               "USER": account, "LOGNAME": account, "AGENT_BRIDGE_UNATTENDED": "1",
               "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch),
               runner.EXECUTION_PROCESS_ENV: str(job_dir / runner.EXECUTION_PROCESS_FILENAME)}
        if provider != "aider":
            env[slot_home.SLOT_ENV] = str(slot)
        if self.state_root:
            env["AGENT_BRIDGE_STATE_ROOT"] = self.state_root
        env.update(claude_token.disable_child_env())
        # Only the worker selects the rulebook. Keep the admitted file and
        # request unchanged, and pass a snapshot so later edits cannot race
        # the scan or leak rule text through argv or the environment.
        try:
            section, evidence = rulebook_attach.build(bridge_config.load().rulebook)
        except (OSError, ValueError):
            section, evidence = "", rulebook_attach.skipped("configuration unavailable")
        evidence['offered'] = evidence.pop('attached')
        with (tempfile.TemporaryFile(dir=job_dir) if section else nullcontext(subprocess.DEVNULL)) as stream:
            if section:
                data = section.encode("utf-8")
                stream.write(data)
                stream.seek(0)
                env[rulebook_attach.DISPATCH_DIGEST] = rulebook_attach.dispatch_digest(request["brief_sha256"], data)
            process = self._spawn(argv, job_dir, cwd=job_dir if pinned_job_source else request["repo"],
                                  env=env, stream=stream, before_spawn=before_spawn, claim=claim)
        _append_step(job_dir, STEP_PROVIDER_SPAWNED, "commit", time.time(), _attempt_of(job_dir))
        # ``total_timeout_seconds`` is admitted from the complete phase
        # budget, not guessed from generation.  The harness still owns each
        # generation, verification and cleanup timeout; this outer deadline
        # only guarantees that a wedged harness cannot outlive the finite job.
        # Capture to private files as it runs: a chatty harness must not make
        # the queue worker allocate unbounded memory.
        capture = capture_process(
            process, stdout_path=job_dir / "harness.stdout",
            stderr_path=job_dir / "harness.stderr", limit=self.capture_limit_bytes,
            timeout=total_timeout)
        # Close the group before dropping the identity used by lane failure
        # handling and recovery. The outcome stands once nothing is left.
        if not _close_harness_group(process, job_dir):
            raise RuntimeError("execution_harness_group_unresolved")
        if claim is not None:
            claim.process = None
        _forget_harness_process(job_dir)
        _clear_scratch(job_dir)
        _atomic_json(job_dir / "harness.capture.json", {
            "stdout_sha256": capture.stdout.sha256, "stderr_sha256": capture.stderr.sha256,
            "stdout_bytes": capture.stdout.bytes, "stderr_bytes": capture.stderr.bytes,
            "stdout_overflow": capture.stdout.overflowed,
            "stderr_overflow": capture.stderr.overflowed,
            "capture_failure": capture.failure,
        })
        if capture.failure == "timeout":
            raise ExecutionAdmissionError("execution_harness_timeout")
        if capture.failure == "output_overflow":
            raise ExecutionAdmissionError("execution_harness_output_overflow")
        if capture.failure is not None:
            raise ExecutionAdmissionError("execution_harness_capture_failed")
        summary = _harness_summary_file(job_dir / "harness.stdout",
                                        limit=self.capture_limit_bytes,
                                        expected_binding=request.get("resume_binding"))
        if request.get("verification_default") == "repo" and summary.get("harness_ok"):
            observed = [row["argv"] for row in summary.get("verification", [])]
            if observed != request["verify_argv"]:
                raise ExecutionAdmissionError("verification_default_evidence_missing")
        if is_review and "review_receipt_path" in summary:
            # The worker records a review receipt only when the harness put it
            # inside this queue job's private harness directory.  A printed
            # path is otherwise merely model output, not a capability to make
            # verification open an arbitrary file.
            try:
                receipt = Path(summary["review_receipt_path"]).resolve()
                receipt.relative_to((job_dir / "harness").resolve())
            except (OSError, ValueError):
                raise ExecutionAdmissionError("review_receipt_outside_job") from None
        if "patch_path" in summary:
            printed = summary.pop("patch_path")
            reported = summary.pop("patch_sha256_reported", None)
            try:
                summary.update(_check_patch(job_dir, printed, reported))
            except ExecutionAdmissionError:
                # A completed job whose patch the worker cannot vouch for is
                # not complete. A job that already failed keeps its own
                # error; the unverifiable patch is simply not reported.
                if summary.get("harness_ok"):
                    raise
        return {"returncode": capture.returncode,
                "stdout_sha256": capture.stdout.sha256,
                "stderr_sha256": capture.stderr.sha256,
                "stdout_bytes": capture.stdout.bytes, "stderr_bytes": capture.stderr.bytes,
                "rulebook": evidence, **summary}

    @staticmethod
    def _spawn(argv, job_dir, *, cwd, env, stream, before_spawn, claim):
        if claim is None:
            # Direct harness invocation keeps its standalone interface.
            if before_spawn is not None:
                before_spawn()
            _append_step(job_dir, STEP_PROVIDER_SPAWNED, "begin", time.time(), _attempt_of(job_dir))
            process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stream,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True, shell=False)
            _record_harness_process(job_dir, process.pid)
            return process

        # The child waits for one byte before exec. If the worker dies before
        # recording its identity, EOF makes the child exit without a send.
        bootstrap = (
            "import os, sys\n"
            "fd = int(sys.argv[1])\n"
            "ready = os.read(fd, 1)\n"
            "os.close(fd)\n"
            "if ready == b'1': os.execv(sys.argv[2], sys.argv[2:])\n"
        )
        read_fd, write_fd = os.pipe()
        try:
            with os.fdopen(write_fd, "wb", buffering=0) as release:
                process = subprocess.Popen(
                    [argv[0], "-I", "-S", "-c", bootstrap, str(read_fd), *argv],
                    cwd=cwd, env=env, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True, shell=False, pass_fds=(read_fd,), bufsize=0)
                claim.process = process
                if not _record_harness_process(job_dir, process.pid):
                    raise RuntimeError("execution_harness_process_record_unavailable")
                try:
                    before_spawn()
                except ExecutionAdmissionError:
                    # EOF makes the launcher exit without invoking the
                    # harness. Leave its record in place if exit is uncertain.
                    release.close()
                    process.wait(timeout=ORPHAN_REAP_GRACE_SECONDS)
                    process.stdout.close()
                    process.stderr.close()
                    _forget_harness_process(job_dir)
                    _clear_scratch(job_dir)
                    claim.process = None
                    raise
                claim.launch_started = True
                _append_step(job_dir, STEP_PROVIDER_SPAWNED, "begin", time.time(), _attempt_of(job_dir))
                release.write(b"1")
                return process
        finally:
            os.close(read_fd)


#: The only harness status that means the work is done and verified. Every
#: other value, including "verification_failed" and "no_patch", is a task
#: that did not pass.
HARNESS_COMPLETE = "complete"

#: The complete outcome vocabulary, shared by every executor.
#:
#: There is exactly one semantic schema for an execution outcome, and every
#: executor speaks it, starting with the POSIX ``SubprocessHarnessExecutor``
#: reading a harness receipt. Two executors with two different notions of "done" is how a
#: verification failure became a completed job once already; a single
#: vocabulary, enforced at the point the queue records a state, is what stops
#: it becoming one again.
HARNESS_VERIFICATION_FAILED = "verification_failed"
HARNESS_NO_PATCH = "no_patch"
HARNESS_FAILED = "failed"
HARNESS_ABORTED = "aborted"
HARNESS_STATUSES = frozenset({HARNESS_COMPLETE, HARNESS_VERIFICATION_FAILED,
                              HARNESS_NO_PATCH, HARNESS_FAILED, HARNESS_ABORTED})

#: How an execution harness arrived at its status.  These are fixed
#: diagnostics, not provider text; the guest and runtime ones are retired and
#: kept so older records stay readable.  Status reports expose
#: only this vocabulary so an executor cannot turn a status poll into a route
#: for arbitrary harness output.
PUBLIC_HARNESS_VERDICTS = frozenset({
    "read", "read_failure", "receipt_absent", "receipt_not_an_object",
    "receipt_status_unknown", "receipt_unparseable", "runtime_aborted",
    "refused", "translation_refused", "guest_receipt",
    "guest_response_rejected", "result_not_stored",
})

DRIFT_HOLD_REASONS = frozenset({
    "provider_missing",
    "provider_probe_failed",
    "provider_flags_missing",
    "provider_runtime_missing",
})
DRIFT_HOLD_PROBES = frozenset({
    "version",
    "help",
    "exec_help",
    "resume_help",
})
DRIFT_HOLD_CAUSES = frozenset({
    "timeout",
    "exit_code",
    "start_error",
    "empty_output",
})


def _drift_hold_fields(drift_status: Mapping[str, Any] | None,
                       provider: object, dependency: str) -> dict[str, str]:
    if (not isinstance(drift_status, Mapping)
            or not isinstance(provider, str)
            or dependency != provider
            or dependency not in {"codex", "claude", "gemini"}):
        return {}
    reasons = drift_status.get("blocking_reasons")
    if not isinstance(reasons, Mapping):
        return {}
    detail = reasons.get(provider)
    if not isinstance(detail, Mapping):
        return {}
    reason = detail.get("reason")
    if not isinstance(reason, str) or reason not in DRIFT_HOLD_REASONS:
        return {}
    fields = {"drift_hold_reason": reason}
    if reason == "provider_probe_failed":
        probe = detail.get("probe")
        if isinstance(probe, str) and probe in DRIFT_HOLD_PROBES:
            fields["drift_hold_probe"] = probe
        cause = detail.get("cause")
        if isinstance(cause, str) and cause in DRIFT_HOLD_CAUSES:
            fields["drift_hold_cause"] = cause
    return fields

#: Fields every outcome must carry. ``harness_verdict`` says how the status was
#: learned, which is what distinguishes "the harness said it failed" from "the
#: harness said nothing we could read".
OUTCOME_REQUIRED_KEYS = ("returncode", "harness_ok", "harness_status",
                         "harness_verdict")


def validate_outcome(outcome: object) -> Mapping[str, Any]:
    """Hold an executor to the outcome contract before anything is recorded.

    Fail closed: an executor that returns a shape the queue does not
    understand is a bug that must surface as a failed job with a named
    reason, never as a job whose state was decided by whichever keys happened
    to be missing.
    """

    if not isinstance(outcome, Mapping):
        raise ExecutionAdmissionError("execution_outcome_not_a_mapping")
    for key in OUTCOME_REQUIRED_KEYS:
        if key not in outcome:
            raise ExecutionAdmissionError("execution_outcome_incomplete")
    returncode = outcome["returncode"]
    if isinstance(returncode, bool) or not isinstance(returncode, int):
        raise ExecutionAdmissionError("execution_outcome_returncode_invalid")
    if not isinstance(outcome["harness_ok"], bool):
        raise ExecutionAdmissionError("execution_outcome_harness_ok_invalid")
    if outcome["harness_status"] not in HARNESS_STATUSES:
        raise ExecutionAdmissionError("execution_outcome_harness_status_invalid")
    if not isinstance(outcome["harness_verdict"], str) or not outcome["harness_verdict"]:
        raise ExecutionAdmissionError("execution_outcome_harness_verdict_invalid")
    # A status and an ok flag that disagree is a contradiction, not a result.
    if outcome["harness_ok"] != (outcome["harness_status"] == HARNESS_COMPLETE):
        raise ExecutionAdmissionError("execution_outcome_inconsistent")
    return outcome


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
#: The worker hashes at most this much. Matches the harnesses' own worktree
#: snapshot limit; no real patch comes near it.
MAX_PATCH_BYTES = 256 * 1024 * 1024


def _check_patch(job_dir: Path, printed: object, reported_sha256: object) -> dict[str, Any]:
    """Record the harness's patch only once the worker has checked it.

    Like a review receipt, a printed path is not a capability: it is kept
    only when it resolves (symlinks followed) to a regular file inside this
    job's own harness directory. Size and hash come from the worker reading
    that file, not from the harness's say-so, and the harness must have
    reported the same lowercase sha256 (every harness prints one with its
    patch). The patch is still unapplied and needs review.
    """
    try:
        if not isinstance(printed, str) or not printed:
            raise ValueError
        patch = Path(printed).resolve(strict=True)
        patch.relative_to((job_dir / "harness").resolve(strict=True))
    except (OSError, ValueError):
        raise ExecutionAdmissionError("patch_outside_job") from None
    if not isinstance(reported_sha256, str) or not _SHA256_HEX.fullmatch(reported_sha256):
        raise ExecutionAdmissionError("patch_hash_mismatch")
    # Open the resolved path without following a link swapped in since, and
    # without blocking on a FIFO; then check what was opened is a file.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    digest, size = hashlib.sha256(), 0
    try:
        fd = os.open(patch, flags)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise ExecutionAdmissionError("patch_outside_job")
            if opened.st_size > MAX_PATCH_BYTES:
                raise ExecutionAdmissionError("patch_too_large")
            for chunk in iter(lambda: handle.read(65536), b""):
                size += len(chunk)
                if size > MAX_PATCH_BYTES:
                    raise ExecutionAdmissionError("patch_too_large")
                digest.update(chunk)
    except OSError:
        raise ExecutionAdmissionError("patch_unreadable") from None
    sha256 = digest.hexdigest()
    if reported_sha256 != sha256:
        raise ExecutionAdmissionError("patch_hash_mismatch")
    return {"patch_path": str(patch), "patch_bytes": size, "patch_sha256": sha256}


def _harness_summary(stdout: bytes, *, expected_binding: object = None) -> dict[str, Any]:
    """Read the harness's own verdict out of its final JSON line.

    A process that exits 0 is not a task that succeeded, and treating it as
    one is how a verification failure became a completed job. The harness
    states its verdict in the receipt it prints; that verdict is what counts.
    Unreadable output is a refusal, never an assumption of success.
    """

    for line in reversed(stdout.splitlines()):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _unreadable("receipt_unparseable")
        if not isinstance(parsed, dict):
            return _unreadable("receipt_not_an_object")
        status = parsed.get("status")
        diagnostics = _harness_diagnostics(parsed)
        if status == "refused" and parsed.get("error") == "ReviewSendRefused" and parsed.get("ok") is False:
            reason = parsed.get("reason")
            classes = parsed.get("identifier_classes")
            if (isinstance(reason, str) and reason in send_binding.REFUSAL_REASONS
                    and isinstance(classes, list) and len(classes) <= len(send_binding.IDENTIFIER_CLASSES)
                    and all(isinstance(name, str) and name in send_binding.IDENTIFIER_CLASSES for name in classes)):
                status = HARNESS_FAILED
                diagnostics = {
                    "error": "ReviewSendRefused", "error_detail": f"review send refused: {reason}",
                    "reason": reason, "identifier_classes": sorted(set(classes)),
                }
                if reason == send_binding.REFUSED_IDENTIFIERS:
                    diagnostics["error_detail"] += (
                        ". If you have a tool named ask_to_allow_review, use it with this job's id. "
                        "Otherwise, to allow this exact review once, the operator can run "
                        "agent-bridge-admin approve-review with this job's id, then send it again unchanged.")
        rejection = _safe_rejection(parsed.get("model_rejection"))
        if rejection and diagnostics.get("error") == "ModelUnavailable":
            diagnostics["model_rejection"] = rejection
            diagnostics["error_detail"] = "The requested model is unavailable."
        if status not in HARNESS_STATUSES:
            if parsed.get("ok") is False and "error" in diagnostics:
                # The harness refused before it had a job to give a status:
                # its failure line names the error class and, for its own
                # fixed diagnostics, the text. That is a failed job with a
                # reason, not an unreadable one.
                return {"harness_ok": False, "harness_status": HARNESS_FAILED,
                        "harness_verdict": "read_failure", **diagnostics}
            # A status outside the vocabulary is output nobody agreed on. It
            # is not a completion, and it is not silently renamed to one.
            return _unreadable("receipt_status_unknown")
        receipt_path = parsed.get("receipt_path")
        review_receipt = ({"review_receipt_path": receipt_path}
                          if isinstance(receipt_path, str) and receipt_path else {})
        # Only the path and the hash the harness reported are kept here. The
        # worker checks the file is inside the job's harness directory and
        # hashes it itself before anything is recorded (see _check_patch).
        # Raw values: _check_patch refuses anything it cannot verify.
        patch_info = ({"patch_path": parsed["patch"],
                       "patch_sha256_reported": parsed.get("patch_sha256")}
                      if parsed.get("patch") is not None else {})
        verification = {}
        if "verification" in parsed:
            rows = parsed["verification"]
            if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)):
                return _unreadable("receipt_verification_invalid")
            try:
                commands = verify_policy.check_verify_argv([row.get("argv") for row in rows])
            except verify_policy.VerifyPolicyError:
                return _unreadable("receipt_verification_invalid")
            if any(isinstance(row.get("returncode"), bool) or not isinstance(row.get("returncode"), int) for row in rows):
                return _unreadable("receipt_verification_invalid")
            verification["verification"] = [{"argv": command, "returncode": row["returncode"]}
                                              for command, row in zip(commands, rows)]
        # Files git ignores are not in the patch. Say so next to it.
        names = parsed.get("ignored_artifact_paths")
        left_out = [text if len(text) == sum(map(str.isprintable, name)) else text[:-3] + "..."
                    for name in (names[:20] if isinstance(names, list) else [])
                    if (text := _clean_diagnostic(name))]
        raw_sid = _valid_gemini_session_id(parsed.get("gemini_session_id"))
        if raw_sid is None and isinstance(parsed.get("response_metadata"), Mapping):
            raw_sid = _valid_gemini_session_id(parsed["response_metadata"].get("session_id"))
        session_info = {"gemini_session_id": raw_sid} if raw_sid is not None else {}
        binding = parsed.get("resume_binding")
        if isinstance(binding, dict):
            source = binding.get("source")
            verified = (binding.get("verified") is True
                        and source in ("parent_job_id", "session_registry")
                        and isinstance(expected_binding, Mapping)
                        and source == expected_binding.get("source"))
            session_info["resume_binding"] = {"source": source if verified else "unverified",
                                              "verified": verified}
        return {"harness_ok": parsed.get("ok") is True and status == HARNESS_COMPLETE,
                "harness_status": status, "harness_verdict": "read", **diagnostics,
                **({"files_left_out_of_patch": left_out} if left_out else {}),
                **review_receipt, **patch_info, **verification, **session_info}
    return _unreadable("receipt_absent")


def _harness_summary_file(path: Path, *, limit: int = HARNESS_CAPTURE_MAX_BYTES,
                          expected_binding: object = None) -> dict[str, Any]:
    """Read the complete final receipt line without loading an unbounded file.

    The capture limit is also the largest permissible receipt line.  Search
    within that bounded suffix for the line's leading newline; never hand a
    partial line to the JSON parser.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            start = max(0, end - limit)
            handle.seek(start)
            suffix = handle.read(limit)
    except OSError:
        return _unreadable("receipt_unparseable")
    final_end = len(suffix.rstrip(b"\r\n"))
    if final_end == 0:
        return _unreadable("receipt_absent")
    line_start = suffix.rfind(b"\n", 0, final_end)
    if line_start < 0:
        if start:
            # A line exactly as large as the cap begins at the suffix
            # boundary.  Anything else began before it and is partial.
            try:
                with path.open("rb") as handle:
                    handle.seek(start - 1)
                    if handle.read(1) != b"\n":
                        return _unreadable("receipt_unparseable")
            except OSError:
                return _unreadable("receipt_unparseable")
        line_start = -1
    return _harness_summary(suffix[line_start + 1:final_end], expected_binding=expected_binding)


#: Longest diagnostic text copied from a harness line into a receipt.
DIAGNOSTIC_LIMIT = 512
#: Recorded in place of an unexpected exception's own text.
UNEXPECTED_FAILURE_DETAIL = "unexpected failure of a kind the worker does not record"


def _clean_diagnostic(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    text = "".join(char for char in value if char.isprintable())
    return text[:DIAGNOSTIC_LIMIT] or None


def _safe_rejection(value: object) -> dict[str, str] | None:
    if (isinstance(value, dict) and value.get("provider") in {"codex", "claude", "gemini"}
            and value.get("code") == "model_not_found"
            and isinstance(value.get("model"), str) and value["model"]
            and _clean_diagnostic(value["model"]) == value["model"]):
        return {key: value[key] for key in ("provider", "model", "code")}
    return None


def _without_models(catalog, models):
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        return catalog
    return {**catalog, "models": [row for row in catalog["models"]
                                  if not isinstance(row, dict) or row.get("slug") not in models]}


def _harness_diagnostics(parsed: Mapping[str, Any]) -> dict[str, Any]:
    """The harness's own ``error`` and ``error_detail``, bounded and printable.

    Both harnesses print fixed, operator-safe text in ``error_detail`` for
    their TaskError refusals. Copying it into the receipt is what lets an
    operator tell a refused verification command from a failed login without
    opening the job directory.
    """
    diagnostics: dict[str, Any] = {}
    for key in ("error", "error_detail"):
        text = _clean_diagnostic(parsed.get(key))
        if text is not None:
            diagnostics[key] = text
    return diagnostics


def _unreadable(verdict: str) -> dict[str, Any]:
    """No usable verdict is an aborted job, never an assumed one."""

    return {"harness_ok": False, "harness_status": HARNESS_ABORTED,
            "harness_verdict": verdict}


def outcome_is_success(outcome: Mapping[str, Any]) -> bool:
    """Both gates: the process exited 0 *and* the harness said it completed.

    Either alone is insufficient. A zero exit with a "verification_failed"
    receipt is the case this exists for; a nonzero exit with a "complete"
    receipt would mean the harness contradicted itself, which is equally not
    a success. When per-command verification evidence is present, each check
    must also have exited successfully. This remains the one success rule.
    """

    if outcome.get("returncode") != 0:
        return False
    if not outcome.get("harness_ok"):
        return False
    checks = outcome.get("verification", [])
    if not isinstance(checks, list):
        return False
    for row in checks:
        if (not isinstance(row, Mapping) or isinstance(row.get("returncode"), bool)
                or not isinstance(row.get("returncode"), int) or row["returncode"] != 0):
            return False
    return outcome.get("harness_status") == HARNESS_COMPLETE


def _failed_checks(harness: Any, folder: Path) -> list[dict[str, Any]]:
    """The checks that failed after a build, each with the log that says why."""
    if not isinstance(harness, Mapping) or harness.get("harness_status") != HARNESS_VERIFICATION_FAILED:
        return []
    failed = []
    root = folder.parent.resolve() / folder.name  # Not where a linked folder leads.
    rows = harness.get("verification")
    for number, row in enumerate(rows if isinstance(rows, list) else [], 1):
        if (not isinstance(row, Mapping) or not isinstance(row.get("argv"), list)
                or outcome_is_success({"returncode": 0, "harness_ok": True,
                                       "harness_status": HARNESS_COMPLETE, "verification": [row]})):
            continue
        logs = [str(path) for name in ("stderr", "stdout")
                for path in sorted(folder.glob(f"*/verify-{number}.{name}"))
                # A build can leave links behind; only a real file of this job's own is named.
                if not path.is_symlink() and path.resolve().is_relative_to(root)
                and path.is_file() and path.stat().st_size]
        failed.append({"command": shlex.join(map(str, row["argv"])), "exit_code": row.get("returncode"),
                       "logs": logs})
    return failed


def require_private_queue(path: Path, *, platform: Any = None,
                         root: Path | None = None) -> None:
    """Establish and read back an owner-only ACL, or refuse to use the path.

    ``mkdir(mode=0o700)`` and ``chmod`` are no-ops on Windows: the directory
    inherits whatever its parent grants and nothing says so. This queue holds
    brief paths, repository paths, model choices and job outcomes, so a
    directory whose privacy cannot be established is one nothing may be
    written into. It is called at creation and again for each job directory
    *before* the request is written, not afterwards by the worker: by the time
    a worker takes its lock the content is already on disk.
    """

    try:
        wpv.require_private_directory(path, root=root or path, platform=platform)
    except wpv.PrivacyError as exc:
        raise ExecutionAdmissionError(f"queue_{exc.reason}") from exc


def reserve_nothing(model: str) -> str | None:
    """A matcher that reserves no model at all.

    Exists so that a queue enforcing nothing has to say so. ``model_reserved``
    is a required argument rather than one defaulting to None, because the
    default was the failure: a queue built without it enforced nothing and
    said nothing, and the only thing standing between that and production was
    a test grepping the source for a literal. A cross-provider review called
    that what it was. Now the constructor refuses, and every caller that
    genuinely wants no restriction names this function.
    """
    return None


def _serialize_idempotent_submit(method):
    """Serialize keyed admissions across instances and processes, including preparation."""
    @functools.wraps(method)
    def wrapped(self, **kwargs):
        if not kwargs.get("idempotency_key"):
            return method(self, **kwargs)
        lock_path = self._idempotency_index_path.with_suffix(".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            host_platform.enforce_owner_only_file(fd)
            with host_platform.lock_exclusive(fd, str(lock_path), 120.0):
                return method(self, **kwargs)
        finally:
            os.close(fd)
    return wrapped


@dataclass
class ExecutionClaim:
    directory: Path
    receipt: dict[str, Any]
    process: subprocess.Popen[bytes] | None = None
    launch_started: bool = False
    external_process_pending: bool = False

    @property
    def provider(self) -> str:
        return self.receipt["provider"]


def _submission_key(job: tuple[Path, dict[str, Any]]) -> tuple[float, str]:
    directory, receipt = job
    submitted_at = receipt.get("submitted_at")
    if (type(submitted_at) is not int
            and not (isinstance(submitted_at, float) and math.isfinite(submitted_at))):
        submitted_at = math.inf
    return submitted_at, directory.name


class ExecutionQueue:
    """Filesystem queue whose request and terminal receipts survive restarts."""

    def __init__(self, root: str | Path,
                 executor: Callable[[dict[str, Any], Path], dict[str, Any]] | None,
                 *, clock: Callable[[], float] = time.time,
                 recover_interrupted: bool = True,
                 platform: Any = None,
                 model_reserved: Callable[[str], str | None],
                 client_derived_routes: frozenset[str] = frozenset(),
                 stage_router: StageRouter | None = None,
                 require_stage_binding: bool = False,
                 state_root: str | None = None, home: str | None = None,
                 model_catalog: Callable[[str], dict | None] | None = None,
                 jobs_per_provider: Mapping[str, int] | None = None):
        # A matcher, not a list, and resolved per call rather than captured
        # here. Not a list because the one implementation of what counts as a
        # reserved name lives in ``autoroute``, and two layers enforcing the
        # same rule through two copies of the matching is how they come to
        # disagree. Not captured because a worker process outlives an
        # operator's edit to their policy, and a reservation that only takes
        # effect on the next restart is not one.
        #
        # Required, with no default. See ``reserve_nothing`` for why.
        self._model_reserved = model_reserved
        self._resolver_state_root = state_root
        self._resolver_home = home
        self._model_catalog = model_catalog
        # The standalone worker receives the same durable ledger the MCP
        # dispatcher used. It is absent only from status-only MCP processes
        # and reusable isolated queue fixtures; the configured worker always
        # supplies it and therefore always performs the recheck below.
        self._stage_router = stage_router
        self._require_stage_binding = require_stage_binding
        self.client_derived_routes = client_derived_routes
        self.jobs_per_provider = dict(jobs_per_provider or {})
        self.ready_slots: dict[str, set[int]] = {}
        self.slot_holds: dict[tuple[str, int], str] = {}
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            # Windows: st_mode is not the mechanism. The ACL check below is.
            pass
        self._platform = platform
        require_private_queue(self.root, platform=platform)
        self.executor, self.clock = executor, clock
        self._lock = threading.RLock()
        # Preparing a private source can take long enough that it must not
        # serialize unrelated admissions.  This small in-memory reservation
        # preserves the old first-admission-wins idempotency rule while the
        # first caller prepares outside the queue lock.
        self._admission_condition = threading.Condition(self._lock)
        self._admitting: dict[tuple[str, str], dict[str, Any]] = {}
        resolved_root = self.root.resolve()
        self._idempotency_index_path = (
            resolved_root.parent / f".{resolved_root.name}.idempotency-index.json"
        )
        self._idempotency_index_stamp: tuple[int, int, int] | None = None
        self._idempotency_entries: dict[str, str] = {}
        self._idempotency_seen_jobs: set[str] = set()
        self._receipt_lock_path = str(self.root / ".execution-receipts.lock")
        if recover_interrupted:
            with self._lock:
                self._recover_interrupted()

    def _recover_interrupted(self) -> None:
        """Never silently repeat a provider send after process interruption."""
        for directory in self.root.iterdir():
            receipt_path = directory / "receipt.json"
            if not receipt_path.is_file():
                continue
            receipt = self._receipt_for_scan(receipt_path)
            if receipt is None:
                # Keep the original bytes as evidence.  A later state report
                # exposes the fixed queue-health code, but recovery must not
                # let one damaged receipt prevent unrelated work recovering.
                continue
            # The worker already owns its lifetime lock. A status-only
            # instance can inspect the queue without creating a receipt lock.
            has_claim = (directory / "claim.lock").exists()
            has_process = self._has_process_record(directory)
            state = receipt.get("state")
            if state != "running" and not (state == "queued" and has_claim or has_process):
                if (state in TERMINAL and (directory / SCRATCH_FILENAME).exists()
                        and not self._process_unresolved(directory, receipt)):
                    _clear_scratch(directory)
                continue
            with store.file_lock(self._receipt_lock_path):
                receipt = self._receipt_for_scan(receipt_path)
                if receipt is None:
                    continue
                state = receipt.get("state")
                if state == "running" or (state == "queued" and (
                        (directory / "claim.lock").exists() or self._has_process_record(directory))):
                    self._reconcile_interrupted(directory, receipt)
                elif state in TERMINAL and self._has_process_record(directory):
                    self._record_orphan_cleanup(directory, receipt)

    @staticmethod
    def _has_process_record(directory: Path) -> bool:
        return ((directory / HARNESS_PROCESS_FILENAME).exists()
                or (directory / runner.EXECUTION_PROCESS_FILENAME).exists())

    def _record_orphan_cleanup(self, directory: Path, receipt: dict[str, Any]) -> None:
        reaped = _reap_orphaned_harness(directory)
        provider_path = directory / runner.EXECUTION_PROCESS_FILENAME
        provider = (_reap_orphaned_harness(directory, provider_path.name)
                    if provider_path.exists() else None)
        if provider is not None:
            receipt["orphaned_provider"] = provider
        if reaped is not None:
            receipt["orphaned_harness"] = reaped
        if provider is not None or reaped is not None:
            _atomic_json(directory / "receipt.json", receipt)
        if reaped is not None and not reaped.get("manual_cleanup_may_be_needed"):
            _forget_harness_process(directory)
        if provider is not None and not provider.get("manual_cleanup_may_be_needed"):
            provider_path.unlink(missing_ok=True)
        _clear_scratch(directory)

    @staticmethod
    def _receipt_for_scan(path: Path) -> dict[str, Any] | None:
        """Read one receipt for a queue-wide scan without blocking its peers.

        A receipt that cannot be read remains untouched, because changing it
        would replace the evidence of why the queue cannot decide its state.
        Callers that expose aggregate health account for it with a fixed code;
        no receipt contents or parse error text leave the queue.
        """
        try:
            return _read_json(path)
        except ExecutionAdmissionError:
            return None

    def _reconcile_interrupted(self, directory: Path, receipt: dict[str, Any]) -> None:
        """Requeue where nothing external can have happened, else hold.

        The step ledger is the evidence. A job with no ledger predates it and
        is held exactly as before. A ledger with no provider_spawned begin
        record proves no provider process was started, so the job can go back
        in the queue, at most MAX_RESUMES times. Anything else is held, with
        the last recorded step named for the reconcile card.
        """
        receipt_path = directory / "receipt.json"
        steps = _read_steps(directory)
        last_step = steps[-1].get("step") if steps else None
        resumes = receipt.get("resume_count", 0)
        spawn_began = self._has_process_record(directory) or _send_began(directory, steps, resumes)
        if (spawn_began or steps is None or not isinstance(resumes, int) or isinstance(resumes, bool)
                or resumes < 0 or resumes - len(receipt.get("full_models", ())) >= MAX_RESUMES):
            if last_step is not None:
                receipt["last_step"] = last_step
            if spawn_began:
                receipt["provider_send_may_have_happened"] = True
                # Stop the orphan while the job still reads "running", then
                # save the outcome before releasing the job's claim. A
                # crash during the reap leaves the process record in place.
                self._record_orphan_cleanup(directory, receipt)
                if os.name == "nt":
                    receipt["orphaned_harness"] = {"manual_cleanup_may_be_needed": True}
                self._block_for_reconciliation(receipt_path, receipt)
                return
            self._block_for_reconciliation(receipt_path, receipt)
            _clear_scratch(directory)
            return
        # Drop the claim first. A death before the receipt write leaves a
        # running job with no claim, which this method requeues again.
        try:
            (directory / "claim.lock").unlink()
        except FileNotFoundError:
            pass
        for key in ("worker_id", "started_at", "finished_at", "error", "error_detail"):
            receipt.pop(key, None)
        receipt.update(state="queued", resume_count=resumes + 1,
                       resume_reason="resumed_after_interruption", last_step=last_step)
        _atomic_json(receipt_path, receipt)

    def _block_for_reconciliation(self, receipt_path: Path,
                                  receipt: dict[str, Any]) -> None:
        """Hold a claimed job when its send outcome cannot be known."""
        receipt.update(state="blocked", error="interrupted_requires_reconciliation",
                       finished_at=self.clock())
        _atomic_json(receipt_path, receipt)

    @staticmethod
    def _clean_text(value: Any, label: str, maximum: int = 256) -> str:
        if (not isinstance(value, str) or not value or len(value) > maximum
                or any(c in value for c in "\0\r\n")):
            raise ExecutionAdmissionError(f"{label}_invalid")
        return value

    def _reservation(self, model: str) -> str | None:
        """Whether automatic choice should save this model. An unreadable policy refuses."""
        try:
            return self._model_reserved(model)
        except Exception as exc:  # noqa: BLE001  any failure is a refusal
            raise ExecutionAdmissionError("reservation_policy_check_failed") from exc

    def _automatic_choice(self, provider: str, profile: Mapping[str, str], effort: str,
                          selection: Mapping[str, Any], catalog: Any, skip: Collection[str],
                          reserved_models: tuple[str, ...] = ()) -> tuple[str, str, str | None]:
        try:
            excluded, _ = model_resolver.load_resolver_settings(home=self._resolver_home)
        except (OSError, ValueError) as exc:
            raise ExecutionAdmissionError("auto_model_unavailable") from exc

        def reserved(slug: str) -> str | None:
            if profile["difficulty"] == "named_risk":
                return None  # What a reserved model is saved for.
            return autoroute.reserved_model_match(slug, reserved_models) or self._reservation(slug)

        key = f"{profile['kind']}.{profile['difficulty']}"
        choice = model_resolver.auto_model(
            provider, selection["table"][key][0], effort, selection["candidates"][provider], catalog=catalog,
            excluded=excluded.union(skip), reserved=reserved,
            profile_candidates=selection.get("profile_candidates", {}).get(provider, {}).get(key),
            floor="standard" if profile["kind"] == "design" or profile["difficulty"] == "named_risk" else "light")
        if choice is None:
            raise ExecutionAdmissionError("auto_model_unavailable")
        return choice

    def _move_to_another_model(self, directory: Path, request: dict[str, Any], receipt: dict[str, Any],
                               outcome: Mapping[str, Any]) -> bool:
        """Put a job back in line on another model when its own had no room.

        Only when the bridge chose the model. A caller's own choice is never replaced.
        """
        moved = receipt.get("full_models", [])
        if (outcome_is_success(outcome) or not MODEL_FULL.search(str(outcome.get("error_detail") or ""))
                or request.get("model_selection") != "auto" or request.get("resume_session_id")
                or len(moved) >= MAX_RESUMES):
            return False
        provider, full, runs = request["provider"], [*moved, request["model"]], receipt.get("resume_count", 0)
        try:
            remembered = model_rejection_memory.active(self._resolver_state_root, provider, self.clock())
            catalog = _without_models(self._model_catalog(provider) if self._model_catalog else None,
                                      remembered.union(full))
            model, tier, _ = self._automatic_choice(
                provider, request["work_profile"], request["effort"], bridge_config.load().dispatch_selection,
                catalog, remembered.union(full))
        except Exception:  # noqa: BLE001  no other model: the job fails as it would have
            return False
        change = {"model": model, "model_resolved": model, "tier": tier,
                  "step_down_reason": f"{', '.join(full)} had no room"}
        with self._lock, store.file_lock(self._receipt_lock_path):
            # Request first: if this stops part way, the job is held, never run twice.
            _atomic_json(directory / "request.json", {**_read_json(directory / "request.json"), **change})
            for name in ("harness.stdout", "harness.stderr"):
                # Kept under another name. The next run must create its own.
                if (directory / name).exists():
                    os.replace(directory / name, directory / f"{name}.{runs + 1}")
            (directory / "claim.lock").unlink()
            for key in ("worker_id", "started_at", "harness"):
                receipt.pop(key, None)
            receipt.update(change, state="queued", full_models=full, resume_count=runs + 1,
                           resume_reason="model_had_no_room")
            _atomic_json(directory / "receipt.json", receipt)
        return True

    def _suggestable(self, model: str | None) -> str | None:
        """A reserved model is never suggested as an ordinary replacement."""
        try:
            return model if model and self._reservation(model) is None else None
        except ExecutionAdmissionError:
            return None

    @staticmethod
    def _idempotency_index_key(caller: str, key: str) -> str:
        return json.dumps([caller, key], separators=(",", ":"))

    def _save_idempotency_index(self) -> None:
        doc = {
            "schema": 1,
            "entries": dict(self._idempotency_entries),
            "seen_jobs": sorted(self._idempotency_seen_jobs),
        }
        _atomic_json(self._idempotency_index_path, doc)
        try:
            st = os.stat(self._idempotency_index_path)
            self._idempotency_index_stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            self._idempotency_index_stamp = None

    def _load_idempotency_index(self, *, skip_job_id: str | None = None) -> None:
        """Load or rebuild the durable idempotency index under ``_lock``.

        Unseen requests are indexed after interruption. A request without a
        receipt fails closed for operator reconciliation; it is never re-admitted.
        Keyed submit holds the inter-process admission lock throughout this call.
        """
        loaded = False
        try:
            st = os.stat(self._idempotency_index_path)
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if stamp is not None and stamp == self._idempotency_index_stamp:
            loaded = True
        elif stamp is not None:
            try:
                raw = json.loads(self._idempotency_index_path.read_text(encoding="utf-8"))
                entries = raw.get("entries") if isinstance(raw, dict) else None
                seen = raw.get("seen_jobs") if isinstance(raw, dict) else None
                if (isinstance(raw, dict) and raw.get("schema") == 1
                        and isinstance(entries, dict) and isinstance(seen, list)
                        and all(isinstance(k, str) and isinstance(v, str) for k, v in entries.items())
                        and all(isinstance(item, str) for item in seen)):
                    self._idempotency_entries = dict(entries)
                    self._idempotency_seen_jobs = set(seen)
                    self._idempotency_index_stamp = stamp
                    loaded = True
            except (OSError, ValueError, TypeError):
                loaded = False

        dirty = False
        if not loaded:
            self._idempotency_entries = {}
            self._idempotency_seen_jobs = set()
            self._idempotency_index_stamp = None
            dirty = True

        # Incremental catch-up: inspect only job directories not yet recorded
        # in seen_jobs (0 request.json opens in steady state).
        for entry in os.scandir(self.root):
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.name == skip_job_id or entry.name in self._idempotency_seen_jobs:
                continue
            request_path = Path(entry.path) / "request.json"
            if not request_path.is_file():
                continue
            previous = _read_json(request_path)
            self._idempotency_seen_jobs.add(entry.name)
            prev_caller = previous.get("caller")
            prev_key = previous.get("idempotency_key")
            if isinstance(prev_caller, str) and isinstance(prev_key, str) and prev_key:
                self._idempotency_entries.setdefault(
                    self._idempotency_index_key(prev_caller, prev_key),
                    entry.name,
                )
            dirty = True

        if dirty and skip_job_id is None:
            self._save_idempotency_index()

    def _record_idempotency_entry(self, caller: str, key: str | None, job_id: str) -> None:
        """Record a newly admitted job in the durable idempotency index under ``_lock``."""
        if not key:
            return
        self._load_idempotency_index(skip_job_id=job_id)
        self._idempotency_seen_jobs.add(job_id)
        self._idempotency_entries[self._idempotency_index_key(caller, key)] = job_id
        self._save_idempotency_index()

    def _idempotent_job(self, caller: str, key: str,
                         identity: Mapping[str, Any]) -> str | None:
        """Return the admitted matching job, or refuse a conflicting key.

        The caller holds ``_lock``.  Pending source preparations are tracked
        separately by ``submit`` because they intentionally do not have a
        request file yet.
        """
        self._load_idempotency_index()
        index_key = self._idempotency_index_key(caller, key)
        job_id = self._idempotency_entries.get(index_key)
        if job_id is None:
            return None
        request_path = self.root / job_id / "request.json"
        if not request_path.is_file():
            self._idempotency_entries.pop(index_key, None)
            self._idempotency_seen_jobs.discard(job_id)
            self._save_idempotency_index()
            return None
        previous = _read_json(request_path)
        if previous.get("caller") != caller or previous.get("idempotency_key") != key:
            self._idempotency_entries.pop(index_key, None)
            self._save_idempotency_index()
            return None
        if not (self.root / job_id / "receipt.json").is_file():
            raise ExecutionAdmissionError("idempotency_incomplete_requires_reconciliation")
        # Legacy requests have no provenance field. Preserve
        # idempotent retries when their selected checks match.
        comparison = dict(previous)
        comparison.setdefault("effort_requested", previous.get("effort"))
        comparison.setdefault("model_requested", previous.get("model"))
        comparison.setdefault("model_resolved", previous.get("model"))
        comparison.setdefault("model_selection", "caller_pinned")
        comparison.setdefault("work_profile", _work_profile(previous.get("kind")))
        comparison.setdefault("tier", identity["tier"])
        comparison.setdefault("verification_default", "explicit" if previous.get("verify_argv") else "none")
        if comparison.get("model_selection") == "auto" and identity.get("model_selection") == "auto":
            identity = {k: v for k, v in identity.items() if k not in AUTOMATIC_CHOICE}
        if any(comparison.get(name) != value for name, value in identity.items()):
            raise ExecutionAdmissionError("idempotency_conflict")
        return job_id

    @staticmethod
    def _discard_unadmitted_source(directory: Path) -> None:
        """Best-effort cleanup for a source that never became a queue job."""
        try:
            job_source.remove_job_source(directory)
        except job_source.JobSourceError:
            pass
        try:
            if not (directory / "request.json").exists():
                (directory / BRIEF_SNAPSHOT).unlink(missing_ok=True)
            directory.rmdir()
        except OSError:
            pass

    @staticmethod
    def _stage_binding(request: Mapping[str, Any]) -> dict[str, Any]:
        return {"item_id": request.get("item_id"), "stage": request.get("stage"),
                "owner_id": request.get("owner_id"), "route": request.get("provider"),
                "revision": request.get("stage_revision"), "assignment": request.get("stage_assignment")}

    @staticmethod
    def _has_no_stage(request: Mapping[str, Any]) -> bool:
        return all(request.get(name) is None for name in
                   ("item_id", "stage", "owner_id", "stage_revision", "stage_assignment"))

    def _too_old_to_start(self, request: Mapping[str, Any]) -> bool:
        """Also when the request no longer says when it was sent."""
        submitted = request.get("submitted_at")
        if isinstance(submitted, bool) or not isinstance(submitted, (int, float)):
            return True
        now = self.clock()
        return not now - MAX_QUEUED_JOB_AGE_SECONDS < submitted <= now

    def _require_live_stage_binding(self, request: Mapping[str, Any], *, launch: bool = False) -> None:
        """Recheck the binding, extending numbered assignments at launch."""
        if self._has_no_stage(request):
            # Nothing to own, but yesterday's request must not start by surprise.
            if launch and self._too_old_to_start(request):
                raise ExecutionAdmissionError("queued_job_expired")
            return
        if self._stage_router is None:
            if self._require_stage_binding:
                raise ExecutionAdmissionError("execution_stage_ledger_unavailable")
            return
        try:
            timing = {}
            if launch and request.get("stage_assignment") is not None:
                cleanup = request.get("cleanup_timeout_seconds", DEFAULT_CLEANUP_TIMEOUT_SECONDS)
                total = request.get("total_timeout_seconds")
                if total is None:
                    total = (request["timeout_seconds"]
                             + len(request["verify_argv"]) * DEFAULT_VERIFY_TIMEOUT_SECONDS
                             + 3 * cleanup + DEFAULT_JOB_OVERHEAD_SECONDS)
                timing["launch"] = (request.get("submitted_at"), total + cleanup)
            self._stage_router.require_live_execution_binding(**self._stage_binding(request), **timing)
        except RoutingError as exc:
            raise ExecutionAdmissionError("execution_stage_binding_invalid") from exc
        except Exception as exc:
            raise ExecutionAdmissionError("execution_stage_ledger_unavailable") from exc

    def _project_access(self, provider: str, repo: str, classification: str) -> tuple[str | None, float | None]:
        """Refuse a project the policy does not allow, else name its main checkout.

        When the operator's yes is what allows it, also say when that was given.
        """
        # Configured dispatchers must see the deny-by-default policy even
        # when the file is missing. Standalone queues also use state_root
        # for model selection and session metadata.
        if not self._resolver_state_root or not (
                self._stage_router is not None or self._require_stage_binding
                or not autoroute.absent(autoroute.policy_path(self._resolver_state_root))):
            return None, None
        try:
            policy = autoroute.load_policy(self._resolver_state_root)
        except (OSError, ValueError) as exc:
            raise ExecutionAdmissionError("classification_not_eligible") from exc
        # Read now, like the policy above. A value kept from startup would
        # disagree with it after every change until the next restart.
        setting = operator_settings.resolve(legacy=[self.client_derived_routes])
        if setting.fail_closed and classification == CLIENT_DERIVED:
            raise ExecutionAdmissionError("project_policy_unavailable")
        access = policy.for_explicit_repo(repo)
        try:
            allowed = policy.explicit_route_classifications(provider, setting.routes)
        except autoroute.PolicyError as exc:
            raise ExecutionAdmissionError(str(exc)) from exc
        refusal = access.refusal(provider, allowed, submitted_classification=classification)
        if refusal:
            raise ExecutionAdmissionError("classification_not_eligible", project_refusal=refusal)
        if access.rule != "approved":
            return access.project, None
        approved_at = self._approved_at(access.project)
        if approved_at is None:  # Taken back since the policy above was read.
            raise ExecutionAdmissionError("project_access_changed")
        return access.project, approved_at

    def _approved_at(self, project: str | None) -> float | None:
        return autoroute.approved_projects(self._resolver_state_root).get(project, {}).get("approved_at")

    def _recheck_project_access(self, request: Mapping[str, Any]) -> None:
        """Apply the policy again before anything is sent; a job can wait for hours."""
        repo, project = request["repo"], request.get("access_project")
        if project is not None and "base_commit" in request and autoroute.absent(repo):
            # The job works from its own pinned copy, so a worktree removed
            # since then is fine. Its project must still be allowed.
            repo = project
        try:
            current, _approved = self._project_access(request["provider"], repo, request["classification"])
        except ExecutionAdmissionError as exc:
            # Settings that cannot be read, or are half changed, decide nothing.
            raise ExecutionAdmissionError(
                "project_access_changed" if exc.project_refusal or str(exc) == "project_access_changed"
                else "project_policy_unavailable") from exc
        if project is not None and current != project:
            raise ExecutionAdmissionError("project_access_changed")
        # Taking back a yes stops the work queued under it, whatever allows the project now.
        approved_at = request.get("access_approved_at")
        if approved_at is not None and self._approved_at(project) != approved_at:
            raise ExecutionAdmissionError("project_access_changed")

    def _publish_job(self, directory: Path, request: dict, receipt: dict) -> None:
        try:
            admission = (self._stage_router.execution_admission(
                             receipt=directory / "receipt.json", **self._stage_binding(request))
                         if self._stage_router is not None and not self._has_no_stage(request)
                         else nullcontext())
            with admission:
                if request.get("provider") == "gemini":
                    # None explicitly marks a new conversation. Older receipts
                    # may resume a conversation from the original CLI home.
                    receipt["resume_slot"] = request.get("resume_slot")
                _atomic_json(directory / "request.json", request)
                _atomic_json(directory / "receipt.json", receipt)
        except RoutingError as exc:
            raise ExecutionAdmissionError("execution_stage_binding_invalid") from exc

    @_serialize_idempotent_submit
    def submit(self, *, caller: str, provider: str, repo: str, brief: str,
               base: str, classification: str, model: str = "auto", effort: str = "auto",
               work_profile: object = _OMITTED, reserved_models: tuple[str, ...] = (),
               item_id: str | None = None, stage: str | None = None,
               owner_id: str | None = None, stage_revision: int | None = None,
               stage_assignment: int | None = None,
               verify_argv: list[list[str]] | None = None,
               timeout_seconds: int = 900, paid_fallback: bool = False,
               verify_timeout_seconds: int | None = None,
               cleanup_timeout_seconds: int = DEFAULT_CLEANUP_TIMEOUT_SECONDS,
               total_timeout_seconds: int | None = None,
               idempotency_key: str | None = None, kind: str = "execution",
               head: str | None = None, author_provider: str | None = None,
               client_derived_admitted: bool = False,
               exception_id: str | None = None,
               resume_session_id: str | None = None,
               parent_job_id: str | None = None,
               target_branch: str | None = None,
               check_active_sessions: bool = True) -> dict[str, Any]:
        if exception_id is not None and (kind != "execution"
                                         or not send_binding.valid_exception_id(exception_id)):
            raise ExecutionAdmissionError("exception_id_invalid")
        if caller not in PROVIDERS_FOR_CALLER or (provider != "aider" and provider not in PROVIDERS_FOR_CALLER[caller]):
            raise ExecutionAdmissionError("provider_not_eligible_for_caller")
        if provider == "aider" and (classification not in AIDER_CLASSIFICATIONS or kind != "execution"):
            raise ExecutionAdmissionError("aider_classification_or_kind_refused")
        if paid_fallback:
            raise ExecutionAdmissionError("paid_fallback_forbidden")
        if kind not in {"execution", "review"}:
            raise ExecutionAdmissionError("job_kind_invalid")
        if kind == "review":
            if (provider not in REVIEW_PROVIDERS or not isinstance(head, str) or not head
                    or author_provider not in {*REVIEW_PROVIDERS, "local"}):
                raise ExecutionAdmissionError("review_request_invalid")
            if author_provider == provider:
                raise ExecutionAdmissionError("review_direction_invalid")
            if provider == "claude" and classification not in ALLOWED_CLASSIFICATIONS:
                raise ExecutionAdmissionError("claude_review_classification_not_eligible")
        repo_path, brief_path = Path(repo), Path(brief)
        if not repo_path.is_absolute() or not brief_path.is_absolute():
            raise ExecutionAdmissionError("repo_and_brief_must_be_absolute")
        # Bind the request to the resolved checkout so a later change to a
        # caller's symlink cannot redirect the worker to a different checkout.
        repo_path = Path(autoroute.disk_path(repo_path))
        access = access_project, approved_at = self._project_access(provider, str(repo_path), classification)
        if not repo_path.is_dir() or not (repo_path / ".git").exists():
            raise ExecutionAdmissionError("repo_invalid")
        if (classification not in ALLOWED_CLASSIFICATIONS
                and not (classification == CLIENT_DERIVED
                         and "execution" in operator_settings.client_derived_routes(
                             legacy=[self.client_derived_routes]))):
            raise ExecutionAdmissionError("classification_not_eligible")
        if (kind == "review" and classification == CLIENT_DERIVED
                and client_derived_admitted is not True):
            raise ExecutionAdmissionError("client_derived_dispatch_not_admitted")
        if not brief_path.is_file() or brief_path.is_symlink():
            raise ExecutionAdmissionError("brief_invalid")
        brief_bytes = brief_path.read_bytes()
        if not brief_bytes or len(brief_bytes) > MAX_BRIEF_BYTES:
            raise ExecutionAdmissionError("brief_size_invalid")
        try:
            brief_text = brief_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExecutionAdmissionError("brief_not_utf8") from exc
        if (kind == "execution" and exception_id is None and provider in {"claude", "codex", "gemini"}
                and classification in send_binding.CLIENT_DERIVED):
            # The harness scans everything it sends and would refuse this
            # brief too, after a wait and without saying where to look.
            found = send_binding.identifier_note(brief_text)
            if found:
                raise ExecutionAdmissionError(
                    f"brief_has_identifiers: the brief looks like it holds an identifier ({found}). "
                    "Nothing was sent. Take it out and send the build again.")
        if provider == "aider" and model == "auto":
            raise ExecutionAdmissionError("auto_model_unavailable")
        if provider == "aider":
            from ..execution.aider_task import declared_files, settings, TaskError
            try:
                declared_files(brief_bytes)
                config = getattr(getattr(self.executor, "harnesses", None), "aider_config", None)
                cfg = settings(config if config is not None else (
                    Path.home()/".agent-bridge"/"aider.json" if (Path.home()/".agent-bridge"/"aider.json").exists() else None))
                if model not in cfg["models"]:
                    raise TaskError("aider model not allowlisted")
            except TaskError as exc:
                raise ExecutionAdmissionError(str(exc)) from None
            if not verify_argv:
                raise ExecutionAdmissionError("aider_requires_explicit_tests")
        base = self._clean_text(base, "base")
        if kind == "review":
            head = self._clean_text(head, "head")
        model = self._clean_text(model, "model")
        if model.startswith("-"):
            raise ExecutionAdmissionError("model_invalid")
        effort = self._clean_text(effort, "effort")
        profile = _work_profile(kind, work_profile)
        profile_key = f"{profile['kind']}.{profile['difficulty']}"
        requested_effort = effort
        replay = None
        if idempotency_key and model == "auto":
            with self._lock:
                self._load_idempotency_index()
                prior_id = self._idempotency_entries.get(self._idempotency_index_key(caller, idempotency_key))
                if prior_id and (self.root / prior_id / "request.json").is_file():
                    prior = _read_json(self.root / prior_id / "request.json")
                    if prior.get("model_selection") == "auto":
                        replay = prior
        if replay is not None:
            requested = model
            model = replay["model"]
            resolved_model = replay["model_resolved"]
            effort = replay["effort"]
            tier = replay["tier"]
            step_down_reason = replay.get("step_down_reason")
        else:
            selection = None
            tier = None
            profile_effort = None
            if model == "auto" or effort == "auto" or work_profile is not _OMITTED:
                try:
                    selection = bridge_config.load().dispatch_selection
                except (OSError, ValueError) as exc:
                    raise ExecutionAdmissionError("dispatch_config_invalid") from exc
                tier, profile_effort = selection["table"][profile_key]
            if effort == "auto":
                effort = model_resolver.dispatch_effort(provider, model, profile_effort)
            if provider == "gemini":
                effort = effort.lower()
                if effort not in {"low", "medium", "high", "xhigh", "max", "default"}:
                    raise ExecutionAdmissionError("effort_invalid")
            try:
                catalog = self._model_catalog(provider) if self._model_catalog else None
            except Exception:
                catalog = None
            remembered = model_rejection_memory.active(self._resolver_state_root, provider, self.clock())
            rows = catalog.get("models") if isinstance(catalog, dict) else None
            filtered = _without_models(catalog, remembered)
            requested = model
            step_down_reason = None
            if model == "auto":
                model, tier, step_down_reason = self._automatic_choice(
                    provider, profile, effort, selection, filtered, remembered, reserved_models)
                if provider == "gemini" and effort == "default":
                    effort = model_resolver.dispatch_effort(provider, model, effort)
            else:
                tier = None
            listed = isinstance(rows, list) and any(isinstance(row, dict) and row.get("slug") == model for row in rows)
            resolved_model, outcome = model_resolver.resolve_for_lane(
                provider, model, effort, catalog=filtered, home=self._resolver_home,
                state_root=self._resolver_state_root)
            if outcome.action != "requested" or (model in remembered and (catalog is None or listed)):
                suggestion = self._suggestable(outcome.model if outcome.action != "requested" else None)
                raise ExecutionAdmissionError("model_unavailable", suggested_model=suggestion)
        # A job may come with a stage from the ledger, or with none at all.
        if any(value is not None for value in (item_id, stage, owner_id, stage_revision, stage_assignment)):
            item_id = self._clean_text(item_id, "item_id")
            stage = self._clean_text(stage, "stage")
            owner_id = self._clean_text(owner_id, "owner_id")
            if isinstance(stage_revision, bool) or not isinstance(stage_revision, int) or stage_revision < 0:
                raise ExecutionAdmissionError("stage_revision_invalid")
        if (stage_assignment is not None
                and (isinstance(stage_assignment, bool)
                     or not isinstance(stage_assignment, int)
                     or stage_assignment < 0)):
            raise ExecutionAdmissionError("stage_assignment_invalid")
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
                or not 1 <= timeout_seconds <= MAX_GENERATION_TIMEOUT_SECONDS):
            raise ExecutionAdmissionError("timeout_invalid")
        requested_verify_timeout = verify_timeout_seconds
        if verify_timeout_seconds is None:
            verify_timeout_seconds = DEFAULT_VERIFY_TIMEOUT_SECONDS
        if (isinstance(verify_timeout_seconds, bool)
                or not isinstance(verify_timeout_seconds, int)
                or not 1 <= verify_timeout_seconds <= MAX_VERIFY_TIMEOUT_SECONDS):
            raise ExecutionAdmissionError("verify_timeout_invalid")
        if (isinstance(cleanup_timeout_seconds, bool)
                or not isinstance(cleanup_timeout_seconds, int)
                or not 1 <= cleanup_timeout_seconds <= MAX_CLEANUP_TIMEOUT_SECONDS):
            raise ExecutionAdmissionError("cleanup_timeout_invalid")
        checks = verify_argv or []
        verification_default = "explicit" if checks else "none"
        if kind == "review" and checks:
            raise ExecutionAdmissionError("review_verify_argv_forbidden")
        if kind == "execution" and provider == "claude" and not checks:
            raise ExecutionAdmissionError("claude_verification_required")
        if target_branch is not None:
            target_branch = self._clean_text(target_branch, "target_branch")
            if target_branch.startswith("-") or ".." in target_branch or not re.fullmatch(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}", target_branch):
                raise ExecutionAdmissionError("target_branch_invalid")
            try:
                ref_chk = subprocess.run(
                    ["git", "check-ref-format", "--branch", target_branch],
                    capture_output=True, text=True, check=False, timeout=5, shell=False,
                )
            except (OSError, subprocess.SubprocessError):
                raise ExecutionAdmissionError("target_branch_invalid") from None
            if ref_chk.returncode != 0:
                raise ExecutionAdmissionError("target_branch_invalid")
        if (resume_session_id is not None or parent_job_id is not None) and (
                provider != "gemini" or kind != "execution"):
            raise ExecutionAdmissionError("resume_session_mismatch")
        if resume_session_id is not None:
            resume_session_id = self._clean_text(resume_session_id, "resume_session_id")
            validated_sid = _valid_gemini_session_id(resume_session_id)
            if validated_sid is None:
                raise ExecutionAdmissionError("resume_session_id_invalid")
            resume_session_id = validated_sid
        inherited_from_parent = False
        if parent_job_id is not None:
            parent_job_id = self._clean_text(parent_job_id, "parent_job_id")
            parent_dir = self._directory(parent_job_id)
            parent_request = _read_json(parent_dir / "request.json")
            parent_receipt = _read_json(parent_dir / "receipt.json")
            parent_repo = parent_request.get("repo")
            parent_repo_real = os.path.realpath(parent_repo) if isinstance(parent_repo, str) and os.path.exists(parent_repo) else parent_repo
            if (parent_receipt.get("state") not in TERMINAL
                    or parent_receipt.get("provider") != provider
                    or parent_receipt.get("caller") != caller
                    or parent_receipt.get("classification") != classification
                    or parent_repo_real != str(repo_path.resolve())):
                raise ExecutionAdmissionError("resume_session_mismatch")
            if resume_session_id is None and provider == "gemini":
                parent_harness = parent_receipt.get("harness") if isinstance(parent_receipt.get("harness"), Mapping) else {}
                inherited = _valid_gemini_session_id(parent_harness.get("gemini_session_id"))
                if inherited is None and isinstance(parent_harness.get("response_metadata"), Mapping):
                    inherited = _valid_gemini_session_id(parent_harness["response_metadata"].get("session_id"))
                if inherited is not None:
                    resume_session_id = inherited
                    inherited_from_parent = True
        if provider == "gemini" and resume_session_id is not None and not inherited_from_parent:
            if not self._resolver_state_root:
                raise ExecutionAdmissionError("resume_session_mismatch")
            recorded = gemini_sessions.get_session(self._resolver_state_root, resume_session_id)
            if not isinstance(recorded, Mapping):
                raise ExecutionAdmissionError("resume_session_mismatch")
            rec_repo = recorded.get("repo")
            rec_repo_real = os.path.realpath(rec_repo) if isinstance(rec_repo, str) and os.path.exists(rec_repo) else rec_repo
            rec_cls = recorded.get("classification")
            if rec_repo_real != str(repo_path.resolve()) or rec_cls != classification:
                raise ExecutionAdmissionError("resume_session_mismatch")
        # Keep the checked facts separate from the caller's idempotency identity.
        resume_metadata = {} if access_project is None else {"access_project": access_project}
        if approved_at is not None:
            resume_metadata["access_approved_at"] = approved_at
        if resume_session_id is not None:
            origin = parent_receipt if inherited_from_parent else recorded
            resume_slot = origin.get("provider_slot", 1)
            if type(resume_slot) is not int or not 1 <= resume_slot <= 3:
                raise ExecutionAdmissionError("resume_session_mismatch")
            resume_metadata["resume_slot"] = resume_slot
            resume_metadata["resume_binding"] = {
                "source": "parent_job_id" if inherited_from_parent else "session_registry",
                "session_id": resume_session_id, "repo": str(repo_path), "classification": classification,
            }
        policy_commit: str | None = None
        try:
            # The harness's own policy, applied at admission. A command the
            # harness would refuse is refused here, now, with the harness's
            # words, instead of after a claim, a worker slot and a receipt
            # that said only "TaskError".
            if provider in {"codex", "gemini"} and kind == "execution":
                # Repository defaults come from the job's base commit, not
                # from whatever the operator checkout holds right now.
                if not checks:
                    policy_commit = job_source.resolve_commit(repo_path, base)
                checks, verification_default, verify_timeout_seconds = verify_policy.resolve_verification(
                    repo_path, verify_argv, commit=policy_commit, timeout=requested_verify_timeout)
            else:
                checks = verify_policy.check_verify_argv(checks)
        except job_source.JobSourceError as exc:
            raise ExecutionAdmissionError(f"job_source_refused:{exc.reason}") from None
        except verify_policy.VerifyPolicyError as exc:
            if str(exc) == verify_policy.MESSAGE_SHAPE:
                raise ExecutionAdmissionError("verify_argv_invalid") from None
            raise ExecutionAdmissionError(f"verify_argv_rejected: {exc}") from None
        # A generation worktree can be removed once before verification and
        # retried during final cleanup if that first removal fails; the fresh
        # verification worktree is then removed too.  Reserve all three
        # bounded attempts in the parent deadline rather than letting a
        # legitimate cleanup race an arbitrary grace period.
        required_total = (timeout_seconds
                          + len(checks) * verify_timeout_seconds
                          + 3 * cleanup_timeout_seconds
                          + DEFAULT_JOB_OVERHEAD_SECONDS)
        if total_timeout_seconds is None:
            total_timeout_seconds = required_total
        if (isinstance(total_timeout_seconds, bool)
                or not isinstance(total_timeout_seconds, int)
                or total_timeout_seconds < required_total
                or total_timeout_seconds > MAX_TOTAL_TIMEOUT_SECONDS):
            raise ExecutionAdmissionError("total_timeout_invalid")
        key = self._clean_text(idempotency_key, "idempotency_key") if idempotency_key else None
        choice_fields = {"model_selection": "auto" if requested == "auto" else "caller_pinned",
                         "work_profile": profile, "tier": tier, "step_down_reason": step_down_reason,
                         "model": model, "model_requested": requested, "model_resolved": resolved_model,
                         "effort": effort, "effort_requested": requested_effort}
        identity = {"caller": caller, "provider": provider, "repo": str(repo_path),
                    "brief": str(brief_path), "brief_sha256": hashlib.sha256(brief_bytes).hexdigest(),
                    "base": base, "classification": classification, **choice_fields,
                    "verify_argv": checks, "timeout_seconds": timeout_seconds,
                    "verify_timeout_seconds": verify_timeout_seconds,
                    "cleanup_timeout_seconds": cleanup_timeout_seconds,
                    "total_timeout_seconds": total_timeout_seconds,
                    "item_id": item_id, "stage": stage, "owner_id": owner_id,
                    "stage_revision": stage_revision,
                    "stage_assignment": stage_assignment, "kind": kind, "head": head,
                    "author_provider": author_provider,
                    "client_derived_admitted": client_derived_admitted}
        if provider in {"codex", "gemini"} and kind == "execution":
            identity["verification_default"] = verification_default
        if resume_session_id is not None:
            identity["resume_session_id"] = resume_session_id
        if parent_job_id is not None:
            identity["parent_job_id"] = parent_job_id
        if target_branch is not None:
            identity["target_branch"] = target_branch
        # Only when given, so jobs submitted before U3 keep the same identity.
        if exception_id is not None:
            identity["exception_id"] = exception_id

        # Check idempotency before running active-session conflict checks so retries
        # against a queued or running Gemini job return the existing job cleanly.
        if key:
            with self._lock:
                existing = self._idempotent_job(caller, key, identity)
                if existing is not None:
                    return self.status(existing)
        # Reviews and non-POSIX workers keep their existing admission shape;
        # only POSIX execution jobs receive a private pinned source here.
        pin_source = kind == "execution" and _posix_job_sources_enabled()
        same: dict[str, Any] | None = None
        # Without a pinned source the start may be a name that moves, so only a
        # full commit id says that two requests start at the same place.
        fixed_start = pin_source or re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", base) is not None
        if not key and item_id is None and fixed_start:
            # Sent twice while the first is still waiting or running: one job.
            # Checked again under a lock when the job is published.
            same = {**dict.fromkeys(OPTIONAL_IDENTITY), **identity,
                    "check_active_sessions": bool(check_active_sessions)}
            if choice_fields["model_selection"] == "auto":
                same = {name: value for name, value in same.items() if name not in AUTOMATIC_CHOICE}
            if pin_source:
                try:
                    same["base_commit"] = job_source.resolve_commit(repo_path, base)
                except job_source.JobSourceError as exc:
                    raise ExecutionAdmissionError(f"job_source_refused:{exc.reason}") from None
            existing = self._live_twin(same)
            if existing is not None:
                return self.status(existing)

        if provider == "gemini" and kind == "execution" and check_active_sessions:
            if not self._resolver_state_root:
                raise ExecutionAdmissionError("active_session_guard_unavailable")
            agy_bin = self._gemini_executable()
            conflict = gemini_sessions.check_active_conflict(
                self._resolver_state_root,
                str(repo_path),
                base=base,
                target_branch=target_branch,
                item_id=item_id,
                resume_session_id=resume_session_id,
                agy_bin=agy_bin,
            )
            if conflict is not None:
                existing = self._live_twin(same)  # The conflict may be this very request.
                if existing is not None:
                    return self.status(existing)
                raise ExecutionAdmissionError("active_session_conflict", details=conflict)

        if pin_source:
            reservation = (caller, key) if key else None
            directory: Path | None = None
            try:
                with self._admission_condition:
                    if reservation is not None:
                        while True:
                            existing = self._idempotent_job(caller, key, identity)
                            if existing is not None:
                                return self.status(existing)
                            pending = self._admitting.get(reservation)
                            if pending is None:
                                self._admitting[reservation] = dict(identity)
                                break
                            if pending != identity:
                                raise ExecutionAdmissionError("idempotency_conflict")
                            self._admission_condition.wait()
                    if provider == "gemini" and kind == "execution" and check_active_sessions:
                        self._refuse_queued_gemini_conflict(str(repo_path), item_id)
                    job_id = random_hex_id(32, prefix="/", suffix="/harness/")
                    directory = self.root / job_id
                    directory.mkdir(mode=0o700)
                    # Before the source or request, never after either.
                    require_private_queue(directory, platform=self._platform,
                                          root=self.root)

                # Keep the queue lock free while Git packs the source.  A
                # directory without request.json is deliberately not a job.
                manifest = job_source.prepare_job_source(repo_path, base, directory)
                # ``base`` may be a moving name. Checks read from one commit
                # must not be attached to a job pinned at another.
                if policy_commit is not None and manifest["commit"] != policy_commit:
                    raise ExecutionAdmissionError("base_moved_during_admission")
                if self._project_access(provider, str(repo_path), classification) != access:
                    raise ExecutionAdmissionError("project_access_changed")
                store.atomic_write_bytes(str(directory / BRIEF_SNAPSHOT), brief_bytes)
                request = {"schema": 1, "job_id": job_id, **identity, **resume_metadata,
                           "brief_snapshot": BRIEF_SNAPSHOT,
                           "base_commit": manifest["commit"],
                           "job_source_manifest_sha256": manifest["manifest_sha256"],
                           "check_active_sessions": bool(check_active_sessions),
                           "paid_fallback": False, "idempotency_key": key,
                           "submitted_at": self.clock()}
                if same is not None:
                    same["base_commit"] = manifest["commit"]  # What this job really starts at.
                with self._admission_condition, self._one_submission(same) as existing:
                    if existing is not None:
                        self._discard_unadmitted_source(directory)
                        return self.status(existing)
                    _atomic_json(directory / "job-source-manifest.json", manifest)
                    self._publish_job(directory, request, {
                        **choice_fields,
                        "schema": 1, "job_id": job_id, "state": "queued", "caller": caller,
                        "provider": provider, "classification": classification,
                        "verification_default": verification_default,
                        "permission_to_apply": False, "permission_to_commit": False,
                        "permission_to_push": False, "permission_to_merge": False,
                        "submitted_at": request["submitted_at"],
                        "acknowledged_at": request["submitted_at"]})
                    self._record_idempotency_entry(caller, key, job_id)
                    if reservation is not None:
                        self._admitting.pop(reservation, None)
                        self._admission_condition.notify_all()
            except job_source.JobSourceError as exc:
                if directory is not None:
                    self._discard_unadmitted_source(directory)
                raise ExecutionAdmissionError(f"job_source_refused:{exc.reason}") from None
            except Exception:
                if directory is not None:
                    self._discard_unadmitted_source(directory)
                raise
            finally:
                if reservation is not None:
                    with self._admission_condition:
                        if self._admitting.get(reservation) == identity:
                            self._admitting.pop(reservation, None)
                            self._admission_condition.notify_all()
            return self.status(job_id)

        with self._lock, self._one_submission(same) as existing:
            if key:
                existing = self._idempotent_job(caller, key, identity)
            if existing is not None:
                return self.status(existing)
            if provider == "gemini" and kind == "execution" and check_active_sessions:
                self._refuse_queued_gemini_conflict(str(repo_path), item_id)
            job_id = random_hex_id(32, prefix="/", suffix="/harness/")
            directory = self.root / job_id
            directory.mkdir(mode=0o700)
            # Before the request, never after it. The request names the brief
            # and the repository; a job directory that turned out to be
            # readable by other accounts would have leaked them already.
            require_private_queue(directory, platform=self._platform,
                                  root=self.root)
            store.atomic_write_bytes(str(directory / BRIEF_SNAPSHOT), brief_bytes)
            request = {"schema": 1, "job_id": job_id, **identity, **resume_metadata,
                       "brief_snapshot": BRIEF_SNAPSHOT,
                       "check_active_sessions": bool(check_active_sessions),
                       "paid_fallback": False, "idempotency_key": key,
                       "submitted_at": self.clock()}
            self._publish_job(directory, request, {
                **choice_fields,
                "schema": 1, "job_id": job_id, "state": "queued", "caller": caller,
                "provider": provider, "classification": classification,
                "verification_default": verification_default,
                "permission_to_apply": False, "permission_to_commit": False,
                "permission_to_push": False, "permission_to_merge": False,
                "submitted_at": request["submitted_at"],
                "acknowledged_at": request["submitted_at"]})
            self._record_idempotency_entry(caller, key, job_id)
        return self.status(job_id)

    def _gemini_executable(self) -> str | None:
        harnesses = getattr(self.executor, "harnesses", None)
        resolve = getattr(harnesses, "provider_executable", None)
        return resolve("gemini") if resolve is not None else None

    @contextmanager
    def _one_submission(self, same: Mapping[str, Any] | None) -> Iterator[str | None]:
        """Yield the live twin, if any, while no other program can publish one."""
        if same is None:
            yield None
            return
        with store.file_lock(str(self.root / ".submission.lock")):
            yield self._live_twin(same)

    def _live_twin(self, identity: Mapping[str, Any] | None) -> str | None:
        """A queued or running job for exactly this request, sent without a key."""
        if identity is None:
            return None
        with self._lock:
            for directory, receipt in self._jobs():
                if receipt.get("state") not in ("queued", "running"):  # A tuple: a damaged state can be a list.
                    continue
                request = self._receipt_for_scan(directory / "request.json")
                if (request is not None and request.get("idempotency_key") is None
                        and receipt.get("provider") == request.get("provider")
                        and all(request.get(name) == value for name, value in identity.items())
                        and (receipt["state"] == "running" or not self._too_old_to_start(request))):
                    try:
                        self.status(directory.name)
                    except (ExecutionAdmissionError, OSError, KeyError, TypeError, ValueError):
                        continue  # Its record is damaged, so it can't answer for this request.
                    return directory.name
        return None

    def _refuse_queued_gemini_conflict(
        self,
        repo_path: str,
        item_id: str | None,
    ) -> None:
        repo_real = os.path.realpath(repo_path) if os.path.exists(repo_path) else repo_path
        for entry in os.scandir(self.root):
            if not entry.is_dir(follow_symlinks=False):
                continue
            directory = Path(entry.path)
            rpath = directory / "receipt.json"
            qpath = directory / "request.json"
            if not rpath.is_file() or not qpath.is_file():
                continue
            rec = self._receipt_for_scan(rpath)
            if rec is None or rec.get("state") not in ("queued", "running"):
                continue
            if rec.get("provider") != "gemini":
                continue
            req = self._receipt_for_scan(qpath)
            if req is None or req.get("kind") != "execution":
                continue
            req_repo = req.get("repo")
            req_repo_real = os.path.realpath(req_repo) if isinstance(req_repo, str) and os.path.exists(req_repo) else req_repo
            # Another follow-up to the same conversation is not refused here:
            # claim_next runs them one after the other.
            if item_id is not None and req_repo_real == repo_real and req.get("item_id") == item_id:
                raise ExecutionAdmissionError(
                    "active_session_conflict",
                    details={"reason": "queued_or_running_job_exists", "job_id": directory.name, "state": rec.get("state")},
                )

    def _directory(self, job_id: str) -> Path:
        if (not isinstance(job_id, str) or len(job_id) != 32
                or any(c not in "0123456789abcdef" for c in job_id)):
            raise ExecutionAdmissionError("job_id_invalid")
        directory = self.root / job_id
        if not directory.is_dir():
            raise ExecutionAdmissionError("execution_job_not_found")
        return directory

    def status(self, job_id: str) -> dict[str, Any]:
        directory = self._directory(job_id)
        with self._lock:
            receipt = _read_json(directory / "receipt.json")
            queue_fields = {}
            if receipt["state"] == "queued":
                provider = receipt["provider"]
                key = _submission_key((directory, receipt))
                queued_ahead = running_ahead = 0
                for other, row in self._jobs():
                    state = row.get("state")
                    same_lane = row.get("provider") == provider
                    if same_lane and _submission_key((other, row)) < key:
                        queued_ahead += state == "queued"
                        running_ahead += state == "running"
                retry_at = receipt.get("retry_at", 0)
                now = self.clock()
                worker = self.worker_state()
                if worker == "draining":
                    reason = "draining"
                elif receipt.get("waiting_on_dependency") or receipt.get("launch_wait_reason") in {
                        "execution_stage_ledger_unavailable", "project_policy_unavailable"}:
                    reason = "dependency_hold"
                elif receipt.get("launch_wait_reason") == "active_session_conflict":
                    reason = "active_session_conflict"
                elif worker == "worker_not_running":
                    reason = "worker_not_running"
                else:
                    reason = "lane_busy"
                queue_fields = {"lane_position": queued_ahead + 1,
                                "queued_ahead": queued_ahead, "running_ahead": running_ahead,
                                "wait_seconds": self._wait_seconds(receipt, now),
                                "wait_reason": reason}
                if retry_at:
                    queue_fields["retry_at"] = retry_at
        answer = {"job_id": job_id, "state": receipt["state"],
                "caller": receipt["caller"], "provider": receipt["provider"],
                "classification": receipt["classification"], **queue_fields}
        answer.update({key: receipt[key] for key in _SELECTION_FIELDS if key in receipt})
        if any(isinstance(cleanup, Mapping) and cleanup.get("manual_cleanup_may_be_needed")
               for cleanup in (receipt.get("orphaned_harness"), receipt.get("orphaned_provider"))):
            answer["attention"] = "orphaned_harness_unresolved"
        if receipt["provider"] == "gemini":
            acked = receipt.get("acknowledged_at", receipt.get("submitted_at"))
            if isinstance(acked, (int, float)) and not isinstance(acked, bool):
                answer["acknowledgment"] = {
                    "job_id": job_id,
                    "provider": receipt["provider"],
                    "acknowledged_at": acked,
                }
            steps = _read_steps(directory)
            if steps:
                answer["progress"] = [
                    {"step": s.get("step"), "phase": s.get("phase"), "at": s.get("at")}
                    for s in steps
                ]
            harness = receipt.get("harness")
            if isinstance(harness, Mapping) and isinstance(harness.get("gemini_session_id"), str):
                answer["gemini_session_id"] = harness["gemini_session_id"]
        # A harness snapshots its source checkout for the full provider run.
        # Naming that checkout while the job is running lets an operator avoid
        # concurrent Git operations.  It is not task or model output, and it
        # disappears from the status surface once the job is terminal.
        if receipt["state"] == "running":
            request = _read_json(directory / "request.json")
            repo = request.get("repo")
            if "base_commit" in request:
                answer["operator_checkout"] = "free_to_change"
            elif isinstance(repo, str):
                answer["active_repository"] = repo
        # Keep status a deliberately small, safe projection of the private
        # receipt.  In particular, stdout, stderr, a brief, and arbitrary
        # executor fields never belong on this read-only polling surface.
        # Harness diagnostics have already passed _harness_diagnostics()
        # before they are recorded; require the stored value to still be
        # printable and bounded rather than cleaning new text while exposing
        # it.
        harness = receipt.get("harness")
        sources = (receipt, harness) if isinstance(harness, Mapping) else (receipt,)
        for name in ("error", "error_detail"):
            for source in sources:
                value = source.get(name)
                cleaned = _clean_diagnostic(value)
                if cleaned is not None and cleaned == value:
                    answer[name] = value
                    break
        if isinstance(harness, Mapping):
            status = harness.get("harness_status")
            if status in HARNESS_STATUSES:
                answer["harness_status"] = status
            verdict = harness.get("harness_verdict")
            if verdict in PUBLIC_HARNESS_VERDICTS:
                answer["harness_verdict"] = verdict
        finished_at = receipt.get("finished_at")
        if isinstance(finished_at, (int, float)) and not isinstance(finished_at, bool):
            answer["finished_at"] = finished_at
        if receipt.get("waiting_on_dependency"):
            answer["waiting_on_dependency"] = "waiting_on_dependency:" + str(receipt["waiting_on_dependency"])
            # Drift holds are written only by the worker from its fixed
            # metadata comparison.  Show its timing and closed reason, never
            # a probe's raw output or inventory details.
            checked_at = receipt.get("drift_checked_at")
            cache_age = receipt.get("drift_cache_age_seconds")
            dependency = receipt.get("waiting_on_dependency")
            if (dependency in {"codex", "claude", "gemini"}
                    and isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool)
                    and isinstance(cache_age, (int, float)) and not isinstance(cache_age, bool)
                    and checked_at >= 0 and cache_age >= 0):
                answer["drift_checked_at"] = checked_at
                answer["drift_cache_age_seconds"] = cache_age
                reason = receipt.get("drift_hold_reason")
                if isinstance(reason, str) and reason in DRIFT_HOLD_REASONS:
                    answer["drift_hold_reason"] = f"{reason}:{dependency}"
                    if reason == "provider_probe_failed":
                        probe = receipt.get("drift_hold_probe")
                        if isinstance(probe, str) and probe in DRIFT_HOLD_PROBES:
                            answer["drift_hold_probe"] = probe
                        cause = receipt.get("drift_hold_cause")
                        if isinstance(cause, str) and cause in DRIFT_HOLD_CAUSES:
                            answer["drift_hold_cause"] = cause
                else:
                    answer["drift_hold_reason"] = "provider_changed:" + dependency
        return answer

    def hold_dependencies(self, dependencies: dict[str, str], *,
                          drift_status: Mapping[str, Any] | None = None,
                          providers: set[str] | None = None) -> None:
        """Keep matching queued work queued and make the reason visible.

        This is deliberately an in-place receipt annotation, not an admission
        error: a provider unrelated to the drift must continue to run.
        """
        checked_at: int | float | None = None
        cache_age: int | float | None = None
        has_drift_timing = False
        if drift_status is not None:
            raw_checked = drift_status.get("checked_at")
            raw_age = drift_status.get("cache_age_seconds")
            if (isinstance(raw_checked, (int, float)) and not isinstance(raw_checked, bool)
                    and isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool)
                    and raw_checked >= 0 and raw_age >= 0):
                checked_at = raw_checked
                cache_age = raw_age
                has_drift_timing = True
        with self._lock, store.file_lock(self._receipt_lock_path):
            for directory in self.root.iterdir():
                path = directory / "receipt.json"
                if not path.is_file():
                    continue
                receipt = self._receipt_for_scan(path)
                if receipt is None:
                    continue
                if receipt.get("state") != "queued":
                    continue
                provider = receipt.get("provider")
                if providers is not None and provider not in providers:
                    continue
                dependency = dependencies.get(provider)
                if not dependency and provider == "gemini":
                    dependency = self.slot_holds.get((provider, self._pinned_slot(directory, receipt) or 1))
                changed = False
                if dependency:
                    if receipt.get("waiting_on_dependency") != dependency:
                        receipt["waiting_on_dependency"] = dependency
                        changed = True
                    if has_drift_timing:
                        if (receipt.get("drift_checked_at") != checked_at
                                or "drift_cache_age_seconds" not in receipt):
                            receipt["drift_checked_at"] = checked_at
                            receipt["drift_cache_age_seconds"] = cache_age
                            changed = True
                    hold_fields = _drift_hold_fields(drift_status, receipt.get("provider"), dependency)
                    for field in ("drift_hold_reason", "drift_hold_probe", "drift_hold_cause"):
                        if field in hold_fields:
                            if receipt.get(field) != hold_fields[field]:
                                receipt[field] = hold_fields[field]
                                changed = True
                        elif field in receipt:
                            receipt.pop(field, None)
                            changed = True
                else:
                    for field in ("waiting_on_dependency", "drift_checked_at", "drift_cache_age_seconds",
                                  "drift_hold_reason", "drift_hold_probe", "drift_hold_cause"):
                        if field in receipt:
                            receipt.pop(field, None)
                            changed = True
                if changed:
                    _atomic_json(path, receipt)

    def queued_providers(self, *, free_only: bool = False) -> set[str]:
        """Providers named by queued work, including dependency-held work."""
        providers: set[str] = set()
        running: Counter[str] = Counter()
        with self._lock:
            for _, receipt in self._jobs():
                provider = receipt.get("provider")
                if provider not in EXECUTION_PROVIDERS:
                    continue
                if receipt.get("state") == "queued":
                    providers.add(provider)
                if free_only and receipt.get("state") == "running":
                    running[provider] += 1
        if os.name == "nt" and running:
            return set()
        return {provider for provider in providers
                if running[provider] < self.jobs_per_provider.get(provider, 1)}

    def cancel(self, job_id: str, *, caller: str, owner_id: str | None = None) -> dict[str, Any]:
        """Take a waiting job out of line. It must be the caller's own and not started.

        A job sent without a stage has no owner_id, so the caller alone owns it.
        The worker claims a job under the same lock, so a job is either
        cancelled or started, never both. Nothing is deleted.
        """
        directory = self._directory(job_id)
        with self._lock, store.file_lock(self._receipt_lock_path):
            request = _read_json(directory / "request.json")
            if request.get("caller") != caller or request.get("owner_id") != owner_id:
                raise ExecutionAdmissionError("execution_cancel_not_your_job")
            receipt = _read_json(directory / "receipt.json")
            if (receipt["state"] != "queued" or (directory / "claim.lock").exists()
                    or self._has_process_record(directory)):
                raise ExecutionAdmissionError("execution_cancel_already_started_or_finished")
            receipt.pop("retry_at", None)
            receipt.pop("waiting_on_dependency", None)
            receipt.update(state="failed", error="cancelled_by_sender",
                           error_detail="Cancelled before it started. To send it again, use a new idempotency_key.",
                           finished_at=self.clock())
            _atomic_json(directory / "receipt.json", receipt)
        return self.status(job_id)

    def result(self, job_id: str) -> dict[str, Any]:
        directory = self._directory(job_id)
        receipt = _read_json(directory / "receipt.json")
        if receipt["state"] not in TERMINAL:
            raise ExecutionAdmissionError("execution_job_not_terminal")
        answer = {**receipt, "receipt_path": str(directory / "receipt.json")}
        harness = receipt.get("harness")
        if (isinstance(harness, Mapping) and isinstance(harness.get("patch_path"), str)
                and harness["patch_path"]
                and isinstance(harness.get("patch_bytes"), int)
                and not isinstance(harness["patch_bytes"], bool)
                and isinstance(harness.get("patch_sha256"), str)):
            # Checked by the worker (_check_patch). Unapplied: the
            # permission_to_* fields above are unchanged.
            answer["patch"] = {"path": harness["patch_path"],
                               "bytes": harness.get("patch_bytes"),
                               "sha256": harness.get("patch_sha256")}
        failed_checks = _failed_checks(harness, directory / "harness")
        if failed_checks and receipt["state"] == "failed" and not receipt.get("error"):
            answer["error"] = HARNESS_VERIFICATION_FAILED
            answer["error_detail"] = (
                f"The build finished{' and its patch was kept' if 'patch' in answer else ''}, but "
                f"{len(failed_checks)} of {len(harness['verification'])} checks failed; the logs in "
                "failed_checks say why.")
            answer["failed_checks"] = failed_checks
        if receipt.get("provider") == "gemini":
            acked = receipt.get("acknowledged_at", receipt.get("submitted_at"))
            if isinstance(acked, (int, float)) and not isinstance(acked, bool) and "acknowledgment" not in answer:
                answer["acknowledgment"] = {
                    "job_id": job_id,
                    "provider": receipt["provider"],
                    "acknowledged_at": acked,
                }
            if isinstance(harness, Mapping) and isinstance(harness.get("gemini_session_id"), str):
                answer.setdefault("gemini_session_id", harness["gemini_session_id"])
        rejection = _safe_rejection(harness.get("model_rejection")) if isinstance(harness, Mapping) else None
        if rejection and harness.get("error") == "ModelUnavailable":
            answer["error"] = "model_unavailable"
            answer["model_rejection"] = rejection
            request = _read_json(directory / "request.json")
            provider, model = rejection["provider"], rejection["model"]
            suggestion = None
            try:
                catalog = self._model_catalog(provider) if self._model_catalog else None
                catalog = _without_models(catalog, {model} | model_rejection_memory.active(self._resolver_state_root, provider, self.clock()))
                _, outcome = model_resolver.resolve_for_lane(provider, model, request["effort"], catalog=catalog,
                    home=self._resolver_home, state_root=self._resolver_state_root)
                suggestion = outcome.model if outcome.action != "requested" else None
            except Exception:
                pass
            if not suggestion and provider == "claude":
                match = re.match(r"^claude-(opus|sonnet|haiku)-.+$", model)
                suggestion = match.group(1) if match else None
            suggestion = self._suggestable(suggestion)
            if suggestion:
                answer["suggested_model"] = suggestion
        return answer

    def _jobs(self) -> Iterator[tuple[Path, dict[str, Any]]]:
        for directory in self.root.iterdir():
            path = directory / "receipt.json"
            if path.is_file():
                receipt = self._receipt_for_scan(path)
                if receipt is not None:
                    yield directory, receipt

    def worker_state(self) -> str:
        if (self.root / ".execution-restart-request.json").is_file():
            return "draining"
        lock_path = self.root / ".execution-worker.lock"
        try:
            fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            try:
                with host_platform.lock_exclusive(fd, str(lock_path), 0.0):
                    pass
            finally:
                os.close(fd)
        except TimeoutError:
            return "running"
        except OSError:
            pass
        return "worker_not_running"

    @staticmethod
    def _wait_seconds(receipt: Mapping, now: float) -> float:
        submitted = receipt.get("submitted_at")
        return max(0.0, now - submitted) if type(submitted) in (int, float) and math.isfinite(submitted) else 0.0

    def wait_report(self) -> dict[str, Any]:
        longest = dict.fromkeys(EXECUTION_PROVIDERS, 0.0)
        now = self.clock()
        for _, receipt in self._jobs():
            provider = receipt.get("provider")
            if receipt.get("state") == "queued" and provider in EXECUTION_PROVIDERS:
                longest[provider] = max(longest[provider], self._wait_seconds(receipt, now))
        return {"execution_longest_wait_seconds": longest,
                "execution_attention": [f"{name} has a queued job waiting more than 60 minutes."
                                        for name, seconds in longest.items() if seconds > 3600]}

    def lane_status(self) -> dict[str, str | list[str]]:
        running = {provider: [] for provider in EXECUTION_PROVIDERS}
        with self._lock:
            for directory, receipt in sorted(self._jobs(), key=_submission_key):
                if receipt.get("provider") in EXECUTION_PROVIDERS and receipt.get("state") == "running":
                    running[receipt["provider"]].append(directory.name)
        return {provider: ("free" if not jobs else jobs[0] if len(jobs) == 1 else jobs)
                for provider, jobs in running.items()}

    def run_once(self, worker_id: str, *,
                 allowed_providers: set[str] | None = None) -> dict[str, Any] | None:
        claim = self.claim_next(worker_id, allowed_providers=allowed_providers)
        if claim is None:
            return None
        try:
            return self.execute_claim(claim)
        except Exception as exc:
            self.fail_claim(claim, error=type(exc).__name__)
            return self.status(claim.directory.name)

    def _conversation(self, directory: Path) -> str | None:
        """The conversation a queued follow-up continues."""
        request = self._receipt_for_scan(directory / "request.json")
        name = request.get("resume_session_id") if request is not None else None
        return name if isinstance(name, str) else None  # A damaged one must not stop the other jobs.

    def _busy(self, jobs: list[tuple[Path, dict]]) -> tuple[Counter[str], set[str | None]]:
        """Jobs that may still have a process, by provider, and their conversations.

        A child that outlived its job counts until it is gone, also when the
        job's receipt can no longer be read. A job from before processes were
        recorded shows no way to tell: it holds its conversation for a day,
        longer than any job may run, but no place in the count.

        None stands for a job whose request cannot be read: it may be using any
        conversation, so every follow-up waits for it.
        """
        occupied: Counter[str] = Counter()
        talking: set[str | None] = set()
        recent = self.clock() - MAX_QUEUED_JOB_AGE_SECONDS
        readable = {directory for directory, _ in jobs}
        unreadable = [(directory, {}) for directory in self.root.iterdir() if directory not in readable]
        for directory, row in jobs + unreadable:
            state, recorded = row.get("state"), self._has_process_record(directory)
            if state == "queued" or state in TERMINAL and row.get("provider") == "aider" or not row and not recorded:
                continue
            counts = state == "running" or recorded and self._process_unresolved(directory, row)
            stopped = row.get("finished_at", row.get("started_at"))
            if not counts and (type(stopped) not in (int, float) or stopped < recent
                               or not self._process_unresolved(directory, row)):
                continue
            request = self._receipt_for_scan(directory / "request.json")
            provider = row.get("provider") or (request or {}).get("provider")
            if counts:
                occupied[provider] += 1
            if request is None and provider in (None, "gemini"):
                talking.add(None)
            harness = row.get("harness")
            for name in ((request or {}).get("resume_session_id"),
                         harness.get("gemini_session_id") if isinstance(harness, Mapping) else None):
                if isinstance(name, str):
                    talking.add(name)
        return occupied, talking

    def _has_room(self, provider: str, running: int, occupied: int) -> bool:
        return running < self.jobs_per_provider.get(provider, 1) and occupied < 3

    def slots_to_probe(self, providers: set[str]) -> dict[str, set[int]]:
        """Sign-ins a queued job could use now. Login probes run outside the claim lock."""
        with self._lock:
            jobs = list(self._jobs())
            occupied, _ = self._busy(jobs)
            running = Counter(row.get("provider") for _, row in jobs if row.get("state") == "running")
            candidates = {provider: {1} if self._has_room(provider, running[provider], occupied[provider])
                          else set() for provider in providers}
            if candidates.get("gemini"):
                candidates["gemini"].update(
                    self._pinned_slot(directory, row) or 1 for directory, row in jobs
                    if row.get("provider") == "gemini" and row.get("state") == "queued")
            return candidates

    def _owning_slot(self, directory: Path) -> int | None:
        """The store that owns a queued follow-up's conversation, or None for a new one.

        Raises when no record shows the owner. A record without a store is
        from before lanes, when every job ran in the first one.
        """
        request = _read_json(directory / "request.json")
        session_id = request.get("resume_session_id")
        if not session_id:
            return None
        origin = gemini_sessions.get_session(self._resolver_state_root, session_id)
        if origin is None and request.get("parent_job_id"):
            origin = _read_json(self._directory(request["parent_job_id"]) / "receipt.json")
        slot = origin.get("provider_slot", 1) if isinstance(origin, Mapping) else None
        if type(slot) is not int or not 1 <= slot <= 3:
            raise ExecutionAdmissionError("resume_session_mismatch")
        return slot

    def _pinned_slot(self, directory: Path, receipt: Mapping[str, Any]) -> int | None:
        """The store a Gemini job waits for, or None when any free one will do.

        A session opened before an upgrade still submits without the field.
        If the owner cannot be found, waiting for one store could last forever,
        so any free one may take the job. execute_claim then refuses to launch it.
        """
        if "resume_slot" in receipt:
            return receipt["resume_slot"]
        try:
            return self._owning_slot(directory)
        except Exception:
            return None

    def claim_next(self, worker_id: str, *,
                   allowed_providers: set[str] | None = None) -> ExecutionClaim | None:
        """Claim the oldest eligible job, with job ID breaking ties."""
        self._clean_text(worker_id, "worker_id")
        if self.executor is None:
            raise ExecutionAdmissionError("execution_worker_not_configured")
        with self._lock, store.file_lock(self._receipt_lock_path):
            jobs = list(self._jobs())
            running = Counter(row.get("provider") for _, row in jobs
                              if row.get("state") == "running" and row.get("provider") in EXECUTION_PROVIDERS)
            occupied, talking = self._busy(jobs)
            now = self.clock()
            if os.name == "nt" and running:
                return None
            in_order = set()
            for selected, receipt in sorted(jobs, key=_submission_key):
                provider = receipt.get("provider")
                if provider in in_order:
                    continue
                if (receipt.get("state") == "queued" and receipt.get("retry_at", 0) > now
                        and 0 < receipt.get("ledger_retries", 0) <= LEDGER_ORDERED_RETRIES):
                    in_order.add(provider)
                    continue
                if receipt.get("state") != "queued":
                    continue
                # Whatever keeps a follow-up waiting, the ones sent after it to
                # the same conversation wait too.
                conversation = self._conversation(selected) if provider == "gemini" else None
                taken = conversation is not None and (conversation in talking or None in talking)
                if conversation is not None:
                    talking.add(conversation)
                if (taken or provider not in EXECUTION_PROVIDERS
                        or receipt.get("waiting_on_dependency")
                        or not self._has_room(provider, running[provider], occupied[provider])
                        or receipt.get("retry_at", 0) > now
                        or (allowed_providers is not None and provider not in allowed_providers)):
                    continue
                # A follow-up must use the store that owns its conversation.
                slot = (self._pinned_slot(selected, receipt) if provider == "gemini" else None) or 1
                ready = self.ready_slots.get(provider)
                if ready is not None and slot not in ready:
                    continue
                if (selected / "claim.lock").exists() or self._has_process_record(selected):
                    self._reconcile_interrupted(selected, receipt)
                    continue
                try:
                    descriptor = os.open(selected / "claim.lock",
                                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    return None
                os.close(descriptor)
                attempt = receipt.get("resume_count", 0)
                try:
                    _append_step(selected, "claimed", "commit", self.clock(), attempt)
                except Exception:
                    receipt.update(state="failed", error="execution_lane_failed",
                                   error_detail=UNEXPECTED_FAILURE_DETAIL, finished_at=self.clock())
                    _atomic_json(selected / "receipt.json", receipt)
                    continue
                receipt.update(state="running", worker_id=worker_id, started_at=self.clock(), provider_slot=slot)
                if isinstance(self.executor, SubprocessHarnessExecutor):
                    receipt["provider_process_tracking"] = True
                receipt.pop("launch_wait_reason", None)
                receipt.pop("retry_at", None)
                _atomic_json(selected / "receipt.json", receipt)
                return ExecutionClaim(selected, receipt)
            return None

    def execute_claim(self, claim: ExecutionClaim) -> dict[str, Any]:
        selected, receipt = claim.directory, claim.receipt
        attempt = receipt.get("resume_count", 0)

        def before_spawn() -> None:
            self._require_live_stage_binding(request, launch=True)
            _append_step(selected, "stage_rechecked", "commit", self.clock(), attempt)
            # Last, because the checks above can wait and a yes can be taken back meanwhile.
            self._recheck_project_access(request)

        try:
            request = _read_json(selected / "request.json")
            if request["provider"] != receipt["provider"]:
                raise ExecutionAdmissionError("execution_provider_mismatch")
            if request.get("resume_session_id") and receipt["provider_slot"] != (
                    request["resume_slot"] if "resume_slot" in request else self._owning_slot(selected)):
                raise ExecutionAdmissionError("resume_session_mismatch")
            if "brief_snapshot" in request:
                if request["brief_snapshot"] != BRIEF_SNAPSHOT:
                    raise ExecutionAdmissionError("brief_snapshot_invalid")
                request["brief"] = str((selected / BRIEF_SNAPSHOT).absolute())
            current = Path(request["brief"]).read_bytes()
            if hashlib.sha256(current).hexdigest() != request["brief_sha256"]:
                raise ExecutionAdmissionError("brief_changed_after_admission")
            if "base_commit" in request:
                manifest_path = selected / "job-source-manifest.json"
                try:
                    manifest = _read_json(manifest_path)
                except ExecutionAdmissionError:
                    raise ExecutionAdmissionError("job_source_manifest_missing") from None
                if (manifest.get("manifest_sha256") != request.get("job_source_manifest_sha256")
                        or manifest.get("commit") != request.get("base_commit")):
                    raise ExecutionAdmissionError("job_source_integrity:manifest_mismatch")
                reasons = job_source.verify_job_source(selected, manifest)
                if reasons:
                    raise ExecutionAdmissionError(f"job_source_integrity:{reasons[0]}")
            # Read back from a file, so not known to be a model name at all.
            for model in (request.get("model"), request.get("model_resolved", request.get("model"))):
                if not isinstance(model, str) or not model or model.startswith("-"):
                    raise ExecutionAdmissionError("model_invalid")
            if request.get("stage_assignment") is None:
                # Before the conversation check, which can put the job back in line.
                self._require_live_stage_binding(request, launch=self._has_no_stage(request))
            if (request.get("provider") == "gemini"
                    and request.get("kind") == "execution"
                    and request.get("check_active_sessions", True)
                    and self._resolver_state_root):
                agy_bin = self._gemini_executable()
                conflict = gemini_sessions.check_active_conflict(
                    self._resolver_state_root,
                    request["repo"],
                    base=request.get("base_commit") or request.get("base"),
                    target_branch=request.get("target_branch"),
                    item_id=request.get("item_id"),
                    resume_session_id=request.get("resume_session_id"),
                    agy_bin=agy_bin,
                    exclude_worktrees=(selected,),
                    exclude_job_id=selected.name,
                )
                if conflict is not None:
                    raise ExecutionAdmissionError("active_session_conflict", details=conflict)
            if isinstance(self.executor, SubprocessHarnessExecutor):
                outcome = self.executor(request, selected, before_spawn=before_spawn, claim=claim)
            else:
                def record_spawn() -> None:
                    before_spawn()
                    claim.launch_started = True
                    _append_step(selected, STEP_PROVIDER_SPAWNED, "begin", self.clock(), attempt)

                if getattr(self.executor, "records_provider_spawn", False):
                    def record_external_spawn() -> None:
                        record_spawn()
                        claim.external_process_pending = True

                    token = provider_spawn_guard.set(record_external_spawn)
                    try:
                        outcome = self.executor(request, selected)
                        cleanup = outcome.get("cleanup")
                        if isinstance(cleanup, Mapping) and cleanup.get("complete") is False:
                            receipt["harness"] = outcome
                            claim.external_process_pending = True
                            raise RuntimeError("execution_harness_group_unresolved")
                        claim.external_process_pending = False
                    finally:
                        provider_spawn_guard.reset(token)
                else:
                    record_spawn()
                    outcome = self.executor(request, selected)
            _append_step(selected, "provider_exited", "commit", self.clock(), attempt)
            validate_outcome(outcome)
            if "rulebook" in outcome:
                outcome = dict(outcome)
                receipt["rulebook"] = outcome.pop("rulebook")
            if self._move_to_another_model(selected, request, receipt, outcome):
                return self.status(selected.name)
            receipt.update(
                state="complete" if outcome_is_success(outcome) else "failed",
                harness=outcome, finished_at=self.clock())
            if request.get("provider") == "gemini" and self._resolver_state_root:
                sid = _valid_gemini_session_id(outcome.get("gemini_session_id"))
                if sid is not None:
                    try:
                        gemini_sessions.record_session(
                            self._resolver_state_root,
                            sid,
                            repo=request.get("repo"),
                            classification=request.get("classification"),
                            item_id=request.get("item_id"),
                            stage=request.get("stage"),
                            target_branch=request.get("target_branch"),
                            base_commit=request.get("base_commit") or request.get("base"),
                            provider_slot=receipt["provider_slot"],
                            last_job_id=selected.name,
                            last_status=receipt["state"],
                            last_job_kind=request.get("kind"),
                            last_patch_sha256=outcome.get("patch_sha256"),
                            acknowledgment=receipt.get("acknowledged_at"),
                        )
                    except Exception as exc:  # noqa: BLE001
                        _LOG.warning("Failed to record Gemini session metadata for %s: %s", selected.name, type(exc).__name__)
        except (ExecutionAdmissionError, OSError) as exc:
            if claim.process is not None or claim.external_process_pending:
                raise
            _clear_scratch(selected)
            reason = str(exc)
            if reason == "reservation_policy_check_failed":
                # The same unreadable policy file, met by an earlier check.
                reason = "project_policy_unavailable"
            if (not claim.launch_started and isinstance(exc, ExecutionAdmissionError)
                    and reason in WAIT_AT_LAUNCH
                    and not _send_began(selected, _read_steps(selected), attempt)):
                with self._lock, store.file_lock(self._receipt_lock_path):
                    (selected / "claim.lock").unlink()
                    receipt.pop("worker_id", None)
                    receipt.pop("started_at", None)
                    retries = (receipt.get("ledger_retries", 0) + 1
                               if reason == "execution_stage_ledger_unavailable" else 0)
                    delay = LEDGER_RETRY_SECONDS if 0 < retries <= LEDGER_ORDERED_RETRIES else LAUNCH_RETRY_SECONDS
                    receipt.update(state="queued", launch_wait_reason=reason, ledger_retries=retries,
                                   retry_at=self.clock() + delay)
                    _atomic_json(selected / "receipt.json", receipt)
                return self.status(selected.name)
            blocked = isinstance(exc, ExecutionAdmissionError) and reason == "execution_stage_binding_invalid"
            receipt.update(state="blocked" if blocked else "failed",
                           error=type(exc).__name__, finished_at=self.clock())
            detail = _clean_diagnostic(reason)
            if detail is not None:
                receipt["error_detail"] = detail
        with self._lock, store.file_lock(self._receipt_lock_path):
            _atomic_json(selected / "receipt.json", receipt)
            _append_step(selected, "result_written", "commit", self.clock(), attempt)
        return self.status(selected.name)

    def fail_claim(self, claim: ExecutionClaim, *, error: str = "execution_lane_failed") -> bool:
        """Clean up a failed claim and record whether a process could remain."""
        directory, receipt = claim.directory, claim.receipt
        path = directory / "receipt.json"
        process = claim.process
        unresolved = claim.external_process_pending or (
            process is None and (directory / HARNESS_PROCESS_FILENAME).exists())
        receipt.update(error=error, error_detail=UNEXPECTED_FAILURE_DETAIL)
        if claim.launch_started:
            receipt["provider_send_may_have_happened"] = True
        if process is not None:
            cleanup = {"pgid": process.pid, "identity": "owned by this worker"}
            try:
                if _harness_group_state(process, directory) == "ours":
                    cleanup.update(host_platform.terminate_process_tree(process.pid, 0))
                process.wait(timeout=ORPHAN_REAP_GRACE_SECONDS)
                unresolved = _harness_group_state(process, directory) != "gone"
            except Exception:
                unresolved = True
            cleanup["manual_cleanup_may_be_needed"] = unresolved
            if not unresolved:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
        provider_path = directory / runner.EXECUTION_PROCESS_FILENAME
        provider = (_reap_orphaned_harness(directory, provider_path.name)
                    if provider_path.exists() else None)
        provider_unresolved = provider is not None and bool(provider.get("manual_cleanup_may_be_needed"))
        if provider is not None:
            receipt["orphaned_provider"] = provider
        with self._lock, store.file_lock(self._receipt_lock_path):
            if process is not None:
                receipt["orphaned_harness"] = cleanup
            elif unresolved:
                receipt["orphaned_harness"] = {"manual_cleanup_may_be_needed": True}
            receipt.update(state="failed", finished_at=self.clock())
            _atomic_json(path, receipt)
            if not unresolved:
                try:
                    _forget_harness_process(directory)
                except OSError:
                    _LOG.warning("harness process record could not be removed for %s", directory.name)
            if provider is not None and not provider_unresolved:
                try:
                    provider_path.unlink(missing_ok=True)
                except OSError:
                    _LOG.warning("provider process record could not be removed for %s", directory.name)
            if not unresolved:
                _clear_scratch(directory)
        return unresolved or provider_unresolved

    def stage_job_evidence(self, stage: Mapping, now: float) -> tuple[bool, list[str]]:
        """Read queue evidence during a stage claim's ledger transaction."""
        protected = False
        all_terminal = True
        current_assignment_seen = False
        evidence = []
        reconciling = stage["state"] == "reconcile_required"
        assignment = stage["assignment"] - int(reconciling)
        revision = stage["revision"] - int(reconciling)
        try:
            for directory in self.root.iterdir():
                if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
                    continue
                if directory.is_symlink():
                    all_terminal = False
                    continue
                request_path = directory / "request.json"
                receipt_path = directory / "receipt.json"
                try:
                    request = _read_json(request_path)
                except ExecutionAdmissionError:
                    if not request_path.exists() and not receipt_path.exists():
                        continue
                    all_terminal = False
                    continue
                if (request.get("item_id"), request.get("stage")) != (stage["item_id"], stage["stage"]):
                    continue
                receipt = self._receipt_for_scan(receipt_path)
                if receipt is None:
                    all_terminal = False
                    continue
                numbered = request.get("stage_assignment")
                matches = (request.get("owner_id") == stage["owner_id"]
                           and request.get("provider") == stage["owner_route"]
                           and (request.get("stage_revision") == revision if numbered is None
                                else numbered == assignment))
                current_assignment_seen |= matches
                submitted = request.get("submitted_at")
                if (matches and numbered is not None and receipt.get("state") in {"queued", "running"}
                        and type(submitted) in (float, int)
                        and 0 <= now - submitted < MAX_QUEUED_JOB_AGE_SECONDS):
                    protected = True
                if receipt.get("state") not in TERMINAL or self._process_unresolved(directory, receipt):
                    all_terminal = False
                evidence.append(directory.name)
        except (OSError, ValueError, ExecutionAdmissionError):
            return protected, []
        return protected, sorted(evidence) if all_terminal and current_assignment_seen else []

    @staticmethod
    def _process_unresolved(directory: Path, receipt: Mapping) -> bool:
        if (receipt.get("error") == "interrupted_requires_reconciliation"
                and receipt.get("provider_send_may_have_happened")
                and not receipt.get("provider_process_tracking")
                and not any(step.get("step") == "provider_exited" and step.get("phase") == "commit"
                            for step in _read_steps(directory) or ())):
            return True
        harness = receipt.get("harness")
        runtime_cleanup = harness.get("cleanup") if isinstance(harness, Mapping) else None
        if isinstance(runtime_cleanup, Mapping) and runtime_cleanup.get("complete") is False:
            return True
        for filename, key in ((HARNESS_PROCESS_FILENAME, "orphaned_harness"),
                              (runner.EXECUTION_PROCESS_FILENAME, "orphaned_provider")):
            path = directory / filename
            try:
                record = _read_json(path)
            except ExecutionAdmissionError:
                cleanup = receipt.get(key)
                if path.exists() or (isinstance(cleanup, Mapping) and cleanup.get("manual_cleanup_may_be_needed")):
                    return True
            else:
                try:
                    if _orphan_identity(record)[1] != GROUP_GONE:
                        return True
                except (OSError, subprocess.SubprocessError):
                    return True
        return False

    def state_report(self) -> dict[str, int]:
        states: dict[str, int] = {}
        for directory in self.root.iterdir():
            if (directory.is_dir() and not (directory / "request.json").is_file()
                    and (directory / job_source.JOB_SOURCE_DIRNAME).exists()):
                states["orphan_job_source"] = states.get("orphan_job_source", 0) + 1
            path = directory / "receipt.json"
            if path.is_file():
                receipt = self._receipt_for_scan(path)
                if receipt is None:
                    # This is intentionally a fixed diagnostic rather than a
                    # parse error or any untrusted receipt content.
                    state = "queue_health_receipt_unreadable"
                else:
                    state = receipt.get("state", "unknown")
                states[state] = states.get(state, 0) + 1
        return states
