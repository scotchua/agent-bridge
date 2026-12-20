"""Standalone consumer for queued cross-provider execution jobs.

This process must run as the logged-in user outside either desktop app's MCP
sandbox.  MCP servers submit and inspect jobs only; they never invoke provider
CLIs.  One advisory lock covers the complete queue so two launch agents or a
foreground test cannot send the same request twice.
"""

from __future__ import annotations

import argparse
import os
import signal
import shutil
import socket
import sqlite3
import sys
import time
from pathlib import Path

from .. import health, preflight, runner
from .. import config as bridge_config
from ..execution import claude_config, claude_task, codex_promotion, codex_task
from ..platform import platform as host_platform
from .. import revision
from .. import store
from ..capacity_router import StageRouter
from . import autoroute
from .config import load
from .execution_queue import (
    ExecutionAdmissionError,
    ExecutionQueue,
    Harnesses,
    SubprocessHarnessExecutor,
)
from .windows_privacy import PrivacyError, require_private_file


REFRESH_REQUEST_NAME = ".drift-refresh-requested"
REFRESH_REQUEST_INVALID = "drift_refresh_request_invalid"


class WorkerAlreadyRunning(RuntimeError):
    """Another process owns the queue-level worker lock."""


class QueueNotPrivate(RuntimeError):
    """The queue root could not be confirmed readable only by its owner."""


# This is deliberately one fixed, public-safe dependency annotation.  The
# status endpoint adds its own ``waiting_on_dependency:`` prefix and exposes
# no provider output, account details, task material, or inferred quota.
READINESS_UNAVAILABLE = "provider_readiness_unavailable"


def _provider_executable(provider: str) -> str | None:
    """Resolve the CLI used for readiness and dispatch."""

    if provider == "aider":
        import shutil
        return shutil.which("aider")
    try:
        cfg = bridge_config.load()
    except (OSError, ValueError):
        cfg = None
    executable = preflight.resolve_executable(cfg, provider)
    return executable if executable and os.path.isabs(executable) else None


def _claude_ready(cfg: object) -> bool:
    """Read the isolated Claude lane's login status without changing it."""

    directory = getattr(cfg, "claude_config_dir", None)
    if not claude_config.is_ready(directory):
        return False
    executable = _provider_executable("claude")
    if executable is None:
        return False
    try:
        report = health.auth_status("claude", executable,
                                    claude_task._env(Path(directory)))
    except Exception:
        # A probe exception is unknown readiness, never permission to claim.
        return False
    return (report.get("state") == "signed_in"
            and report.get("authMethod") == "claude.ai"
            and report.get("subscriptionType") in claude_task.ALLOWED_SUBSCRIPTIONS)


def _codex_ready() -> bool:
    """Read the isolated Codex lane's ChatGPT login status without changing it."""

    # The same isolated home the harness defaults to, so the probe can never
    # check a different login from the one the job will use.
    home = codex_task.DEFAULT_CODEX_HOME
    if not home.is_dir():
        return False
    executable = _provider_executable("codex")
    if executable is None:
        return False
    try:
        # Match the harness's source-integrity guard before allowing the CLI
        # to inspect its isolated home.  This probe must not read a local MCP
        # configuration merely to decide whether to hold work.
        preflight.assert_peer_home_has_no_config(str(home))
        # Match the execution lane exactly: admission holds its shared lock,
        # rejects a maintenance gate or invalid promotion record, and returns
        # the verified executable instead of a mutable PATH launcher.
        child_env = runner.env_with_script_runtime(executable, codex_task._env())
        node_bin = shutil.which("node", path=child_env["PATH"])
        with codex_promotion.admit(Path(executable), node_bin=node_bin) as admission:
            report = health.auth_status(
                "codex", str(admission.exec_path),
                {**child_env, "CODEX_HOME": str(home)})
    except Exception:
        # A probe exception is unknown readiness, never permission to claim.
        return False
    return report.get("state") == "signed_in" and report.get("authMethod") == "chatgpt"


def _gemini_ready() -> bool:
    """Read the Gemini CLI's subscription login status without changing it."""
    executable = _provider_executable("gemini")
    if executable is None:
        return False
    try:
        from ..execution import gemini_task
        child_env = runner.env_with_script_runtime(executable, gemini_task._env())
        report = health.auth_status("gemini", executable, child_env)
    except Exception:
        return False
    return report.get("state") == "signed_in"


def readiness_holds(cfg: object, providers: set[str]) -> dict[str, str]:
    """Return fixed holds for queued providers whose login cannot be proved.

    This is a login-status probe only.  It makes no generation request and
    does not infer remaining subscription quota from a successful login.  The
    Windows lane has no equivalent same-lane read-only status command: its
    credentials live in the WSL guest capsule, so this function deliberately
    holds nothing there rather than guessing from host-side credentials.
    """

    if os.name == "nt":
        return {}
    holds: dict[str, str] = {}
    if "claude" in providers and not _claude_ready(cfg):
        holds["claude"] = READINESS_UNAVAILABLE
    if "codex" in providers and not _codex_ready():
        holds["codex"] = READINESS_UNAVAILABLE
    if "gemini" in providers and not _gemini_ready():
        holds["gemini"] = READINESS_UNAVAILABLE
    return holds


class WorkerLock:
    """One advisory lock over the whole queue, held for the worker's lifetime.

    Taken through the platform abstraction rather than ``fcntl`` directly.
    ``fcntl`` does not exist on Windows, so importing it at module scope made
    this module unimportable there, which meant a Windows host could not even
    read the worker's own error messages. The platform layer already provides
    an exclusive lock with the same guarantee on both systems.
    """

    def __init__(self, queue_root: Path, platform: object | None = None):
        self.path = queue_root / ".execution-worker.lock"
        self._fd: int | None = None
        self._release: object = None
        self._platform = platform if platform is not None else host_platform

    def __enter__(self) -> "WorkerLock":
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # O_NOFOLLOW is POSIX-only; on Windows the same protection comes from
        # the owner-only ACL the platform layer applies to the directory.
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            self._platform.enforce_owner_only_file(fd)
        except OSError:
            os.close(fd)
            raise
        except (AttributeError, NotImplementedError) as exc:
            # Not "the platform cannot do this, carry on". The queue holds job
            # requests and their outcomes; if this process cannot establish
            # that only its owner can read them, it must not start. mkdir's
            # mode argument is a no-op on Windows, so swallowing this was
            # exactly the case where the directory stayed world-readable and
            # nothing said so.
            os.close(fd)
            raise QueueNotPrivate("queue_root_acl_unenforceable") from exc
        self._verify_queue_root(fd)
        # timeout=0: this is a liveness question, not a queue to wait in. A
        # second worker must report that one is already running, not block.
        release = self._platform.lock_exclusive(fd, str(self.path), 0.0)
        try:
            release.__enter__()
        except TimeoutError as exc:
            os.close(fd)
            raise WorkerAlreadyRunning("execution_worker_already_running") from exc
        except OSError as exc:
            os.close(fd)
            raise WorkerAlreadyRunning("execution_worker_already_running") from exc
        # Write first, then truncate to what was written. Truncating to zero
        # first would momentarily drop byte 0, which is exactly the byte the
        # Windows lock is taken on.
        os.lseek(fd, 0, os.SEEK_SET)
        written = os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
        os.ftruncate(fd, written)
        os.fsync(fd)
        self._fd = fd
        self._release = release
        return self

    def _verify_queue_root(self, fd: int) -> None:
        """Set and read back the directory's own permissions, then trust them.

        ``enforce_owner_only_file`` covers the lock file. The directory is a
        separate object with separate permissions, and on Windows it inherits
        whatever its parent grants unless something says otherwise. The
        platform call both applies and re-reads, so a failure here means the
        protection is genuinely absent rather than merely unrequested.
        """

        verify = getattr(self._platform, "verify_owner_only_path", None)
        if verify is None:
            os.close(fd)
            raise QueueNotPrivate("queue_root_acl_unenforceable")
        try:
            verified, _evidence = verify(str(self.path.parent), str(self.path))
        except OSError as exc:
            os.close(fd)
            raise QueueNotPrivate("queue_root_acl_unverified") from exc
        if not verified:
            os.close(fd)
            # The evidence mapping can name a pathname; the exception carries
            # only the reason code, matching every other durable refusal here.
            raise QueueNotPrivate("queue_root_not_owner_only")

    def __exit__(self, *_: object) -> None:
        if self._fd is not None:
            if self._release is not None:
                self._release.__exit__(None, None, None)
                self._release = None
            os.close(self._fd)
            self._fd = None


def _refresh_request_path(queue_root: Path) -> Path:
    return queue_root / REFRESH_REQUEST_NAME


def _refresh_request_exists(path: Path) -> bool:
    """Check for the name without resolving a possible symlink."""

    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True


def _discard_refresh_request(path: Path) -> bool:
    """Remove an untrusted request without ever opening what it names."""

    try:
        os.unlink(path)
    except FileNotFoundError:
        return True
    except OSError:
        # The worker must not act on an unverified request. A later pass can
        # retry removal, but this pass remains an ordinary cached check.
        return False
    return True


def _refresh_request_is_private(queue_root: Path) -> bool:
    """Confirm a request is a plain owner-only file before acting on it."""

    path = _refresh_request_path(queue_root)
    try:
        # This checks the queue directory and request through the same
        # platform verification used for the worker lock, while also proving
        # the descriptor is regular, not a link, and owned by this account.
        require_private_file(path, root=queue_root, platform=host_platform)
    except PrivacyError:
        _discard_refresh_request(path)
        print(REFRESH_REQUEST_INVALID, file=sys.stderr)
        return False
    return True


def _request_drift_refresh(queue_root: Path) -> None:
    """Durably ask a lock-owning worker to bypass its drift cache once."""

    queue_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _refresh_request_path(queue_root)
    if _refresh_request_exists(path):
        if _refresh_request_is_private(queue_root):
            return
        # An invalid prior request was removed above. If a race replaced it,
        # exclusive creation below refuses to overwrite the replacement.
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise QueueNotPrivate("drift_refresh_request_unwritable") from exc
    try:
        try:
            host_platform.enforce_owner_only_file(descriptor)
        except OSError as exc:
            raise QueueNotPrivate("drift_refresh_request_unverified") from exc
        except (AttributeError, NotImplementedError) as exc:
            raise QueueNotPrivate("drift_refresh_request_unverified") from exc
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if not _refresh_request_is_private(queue_root):
        raise QueueNotPrivate("drift_refresh_request_unverified")


def _consume_drift_refresh_request(queue_root: Path) -> bool:
    """Return whether this pass must refresh, removing the request first."""

    path = _refresh_request_path(queue_root)
    if not _refresh_request_exists(path):
        return False
    if not _refresh_request_is_private(queue_root):
        return False
    return _discard_refresh_request(path)


def select_executor(cfg, *, os_name: str | None = None):
    """Choose the executor this platform actually has.

    On Windows the POSIX harness executor cannot run at all, so the queue gets
    the WSL2 executor instead. That executor refuses rather than runs today,
    but it refuses with the specific reason (provisioning stage, or the
    provider authentication blocker), which is what an operator needs, instead
    of a generic "platform unsupported" from a harness that was never going to
    work here.
    """

    name = os.name if os_name is None else os_name
    if name == "nt":
        if cfg.windows_wsl_runtime_root is None:
            raise ExecutionAdmissionError("windows_wsl_configuration_missing")
        # Imported here so POSIX workers never pay for, or depend on, the
        # Windows delegation stack.
        from .windows_delegation import DelegationConfig, verified_executor
        # verified_executor, not the bare class: the worker must not decide for
        # itself that the host is provisioned. It reads the machine-bound
        # verification record, and gets an executor that refuses by name when
        # there is not one.
        return verified_executor(DelegationConfig(
            runtime_root=cfg.windows_wsl_runtime_root,
            rootfs_path=cfg.windows_wsl_rootfs_path,
            manifest_path=cfg.windows_wsl_manifest_path,
            sidecar_path=cfg.windows_wsl_sidecar_path,
        ))
    required = (cfg.codex_task_executable, cfg.claude_task_executable,
                cfg.python_executable)
    if any(value is None for value in required):
        raise ExecutionAdmissionError("execution_configuration_missing")
    exec_dir = Path(__file__).resolve().parents[1] / "execution"
    gemini_task = getattr(cfg, "gemini_task_executable", None) or (exec_dir / "gemini_task.py")
    gemini_review = getattr(cfg, "gemini_review_executable", None) or (exec_dir / "gemini_review.py")
    return SubprocessHarnessExecutor(Harnesses(
        codex=cfg.codex_task_executable, claude=cfg.claude_task_executable,
        python=cfg.python_executable,
        claude_config_dir=cfg.claude_config_dir,
        codex_review=exec_dir / "codex_review.py",
        aider=exec_dir / "aider_task.py",
        aider_config=getattr(cfg, "aider_config", None),
        gemini=gemini_task,
        gemini_review=gemini_review,
        gemini_allowed_account_domains=getattr(cfg, "gemini_allowed_account_domains", ()),
        provider_executable=_provider_executable),
        client_derived_routes=cfg.client_derived_routes,
        state_root=str(cfg.state_root) if getattr(cfg, "state_root", None) is not None else None)


def _configured_queue(config_path: str) -> ExecutionQueue:
    cfg = load(config_path)
    if cfg.execution_queue_root is None:
        raise ExecutionAdmissionError("execution_configuration_missing")
    try:
        revision.record(str(cfg.execution_queue_root / "execution-worker-status.json"), revision.capture(),
                        pid=os.getpid(), started_at=store.utc_now())
    except OSError as exc:
        raise ExecutionAdmissionError("execution_worker_status_unavailable") from exc
    try:
        stage_router = StageRouter(cfg.capacity_db)
    except (OSError, sqlite3.Error):
        # A configured worker may consume only after its independent live
        # ledger check.  Preserve that requirement when opening the ledger
        # itself fails so queued jobs become fixed-reason blocks, not an
        # unguarded provider invocation or a worker crash.
        stage_router = None
    from .. import drift
    return ExecutionQueue(
        cfg.execution_queue_root, select_executor(cfg), recover_interrupted=True,
        model_reserved=autoroute.model_reserved_for(str(cfg.state_root)),
        state_root=str(cfg.state_root),
        model_catalog=drift.admission_model_catalog(),
        client_derived_routes=cfg.client_derived_routes,
        stage_router=stage_router, require_stage_binding=True)


def run(config_path: str, *, once: bool, interval: float,
        worker_id: str | None = None, refresh: bool = False) -> int:
    if interval <= 0:
        raise ExecutionAdmissionError("interval_invalid")
    cfg = load(config_path)
    if cfg.execution_queue_root is None:
        raise ExecutionAdmissionError("execution_configuration_missing")
    stop = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    previous_term = signal.signal(signal.SIGTERM, request_stop)
    previous_int = signal.signal(signal.SIGINT, request_stop)
    identity = worker_id or f"{socket.gethostname()}-{os.getpid()}"
    try:
        with WorkerLock(cfg.execution_queue_root):
            # Recovery happens only after this process owns the global lock.
            # Any uncertain prior send becomes blocked and is never repeated.
            queue = _configured_queue(config_path)
            restart_lock = str(cfg.execution_queue_root / ".execution-restart.lock")
            restart_request = cfg.execution_queue_root / ".execution-restart-request.json"

            def run_checked_once() -> tuple[dict | None, bool]:
                # The restart command takes this lock while it scans durable
                # state and writes its request.  It intentionally does not
                # cover queue.run_once(): a provider run may last an hour and
                # restart-worker needs a prompt, conservative answer while it
                # does.  A request that lands after this check is consumed at
                # the next idle pass; it never signals a provider run.
                with store.file_lock(restart_lock):
                    if restart_request.is_file():
                        try:
                            restart_request.unlink()
                        except OSError:
                            raise ExecutionAdmissionError("execution_worker_restart_request_unavailable")
                        return None, True
                # A drift refresh request is consumed only by a pass that
                # will actually run the check, never by one that restarts.
                force_refresh = _consume_drift_refresh_request(cfg.execution_queue_root)
                return _run_checked_once(force_refresh=force_refresh), False

            def _run_checked_once(*, force_refresh: bool = False) -> dict | None:
                from .. import drift
                status = drift.quick_check(config_path, force_refresh=force_refresh)
                changed = set(status.get("blocking_changed", []))
                drift.report_attention(None, status)
                # This only schedules the existing doctor path after explicit
                # consent.  It is non-blocking and every error leaves these
                # conservative holds unchanged.
                try:
                    drift.requalify_on_detect(config_path, status)
                except Exception:
                    pass
                holds: dict[str, str] = {}
                if "codex" in changed:
                    holds["codex"] = "codex"
                if "claude" in changed:
                    holds["claude"] = "claude"
                if "gemini" in changed:
                    holds["gemini"] = "gemini"
                providers = queue.queued_providers()
                readiness = readiness_holds(cfg, providers)
                proven_ready = providers - set(readiness)
                for provider, reason in readiness.items():
                    # Drift is the more specific dependency when both are
                    # present.  Neither condition changes the requested
                    # route, and the next pass rechecks both before release.
                    holds.setdefault(provider, reason)
                # Re-read after the bounded probes. A provider which appeared
                # since the initial snapshot has not been proved ready, so it
                # remains held. The allowed-provider check in ``run_once``
                # also covers arrivals after this second snapshot.
                queued_now = queue.queued_providers()
                for provider in queued_now - proven_ready:
                    holds.setdefault(provider, READINESS_UNAVAILABLE)
                queue.hold_dependencies(holds, drift_status=status)
                # Do not even enter the claim path when every queued job is
                # waiting on a dependency.  Apart from avoiding a needless
                # scan, this makes the pre-claim guarantee explicit.
                if queued_now and queued_now.issubset(holds):
                    return None
                return queue.run_once(identity, allowed_providers=proven_ready - set(holds))
            if refresh:
                # This is a status repair operation, not a dispatch command.
                # It repeats the strict comparison but never accepts a new
                # baseline and never sends a queued job.
                from .. import drift
                status = drift.quick_check(config_path, force_refresh=True)
                changed = set(status.get("blocking_changed", []))
                drift.report_attention(None, status)
                try:
                    drift.requalify_on_detect(config_path, status)
                except Exception:
                    pass
                holds = {name: name for name in ("codex", "claude", "gemini") if name in changed}
                # hold_dependencies replaces every queued job's hold, so a
                # refresh rechecks readiness too; otherwise it would release a
                # login hold while the login is still unproved.
                for provider, reason in readiness_holds(cfg, queue.queued_providers()).items():
                    holds.setdefault(provider, reason)
                queue.hold_dependencies(holds, drift_status=status)
                print("drift_refresh_complete")
                return 0
            if once:
                result, requested_restart = run_checked_once()
                if requested_restart:
                    return 0
                if result is not None:
                    print(f"{result['job_id']} {result['state']}")
                return 0
            while not stop:
                result, requested_restart = run_checked_once()
                if requested_restart:
                    return 0
                if result is None:
                    time.sleep(interval)
            return 0
    except WorkerAlreadyRunning:
        if not refresh:
            raise
        # The normal launchd worker owns this lock for its complete lifetime.
        # Signal it instead of treating a healthy running worker as an error.
        _request_drift_refresh(cfg.execution_queue_root)
        print("drift_refresh_requested")
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Consume agent-bridge execution jobs outside desktop app sandboxes.")
    parser.add_argument("--config", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true",
                      help="Process at most one job in the foreground, then exit.")
    mode.add_argument("--refresh", action="store_true",
                      help="Refresh drift evidence and queue holds without dispatching a job.")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--worker-id")
    args = parser.parse_args(argv)
    try:
        return run(args.config, once=args.once, interval=args.interval,
                   worker_id=args.worker_id, refresh=args.refresh)
    except (ExecutionAdmissionError, WorkerAlreadyRunning, QueueNotPrivate,
            ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
