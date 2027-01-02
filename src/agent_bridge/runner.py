"""Peer process execution.

Fixed argument arrays only.  There is no code path in this module that accepts
a command string, and shell=False is passed explicitly on every call so a
future edit cannot flip it by omission.

Every peer starts in its own process group.  On timeout the whole group is
signalled, given a grace period, then killed.

The limit of that guarantee, stated precisely: it covers descendants that
remain in the peer's process group.  A descendant that calls setsid() and
creates its own session leaves the group and will survive group termination. Nothing
here is an OS-level containment mechanism, and no such claim is made.  Closing
that gap would need a supervisor outside this process, which version 1 does
not have.  Group kill is measured to work on a forked child in the normal
case; it is not a boundary against a process that deliberately escapes.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from . import store
from .platform import platform


#: How long to keep draining after the peer process itself has exited, when a
#: descendant still holds a pipe open.
POST_EXIT_DRAIN_SECONDS = 0.5

# The execution harness and its CLI run in different process groups. The
# queue supplies this private path so it can account for both after a crash.
EXECUTION_PROCESS_ENV = "AGENT_BRIDGE_EXECUTION_PROCESS_RECORD"
EXECUTION_PROCESS_FILENAME = "provider.process.json"

# Reserved inside the timeout for SIGKILL observation and reaping the leader.
REAP_SECONDS = 0.1

# Test-only rendezvous used to kill a real worker immediately after a marker
# transition. It is carried in the fake peer's declared environment, never
# inherited from the broker process.
MARKER_FAULT_PHASE_ENV = "AGENT_BRIDGE_TEST_PAUSE_AFTER_MARKER_PHASE"
MARKER_FAULT_PAUSE_SECONDS = 30.0


@dataclass
class RunResult:
    argv: list[str]
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    duration_seconds: float
    pgid: int | None
    spawn_failed: bool = False
    #: True when the run was refused because its in-flight marker could not be
    #: written. No peer process was created.
    marker_write_failed: bool = False
    group_kill: dict[str, Any] = field(default_factory=dict)
    cap_exceeded: bool = False
    descendant_held_pipes: bool = False
    elapsed_stages: list[dict[str, Any]] = field(default_factory=list)
    aborted: bool = False
    abort_detail: Any = None

    def sanitized_argv(self) -> list[str]:
        """argv shape for provenance. Paths kept, no secrets are ever in argv."""
        return list(self.argv)


def env_with_script_runtime(executable: str, env: dict[str, str]) -> dict[str, str]:
    """Add only the Node directory needed by an env-node launcher."""
    child = dict(env)
    try:
        with open(executable, "rb") as handle:
            first = handle.readline(256).strip()
    except OSError:
        return child
    current_path = child.get("PATH", "")
    if first != b"#!/usr/bin/env node" or (current_path and shutil.which("node", path=current_path)):
        return child
    for directory in (os.path.dirname(os.path.abspath(executable)),
                      os.path.dirname(os.path.realpath(executable)),
                      os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin"):
        node = shutil.which("node", path=directory) if directory else None
        if node:
            node_dir = os.path.dirname(os.path.abspath(node))
            child["PATH"] = node_dir + (os.pathsep + current_path if current_path else "")
            break
    return child


def can_hold_stdin() -> bool:
    return bool(getattr(platform, "can_hold_stdin", False))


def run(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    stdin_data: str,
    timeout: float,
    grace: float,
    stdout_cap: int,
    stderr_cap: int,
    pgid_file: str | None = None,
    deadline: float | None = None,
    abort_on_stdout_line: Any = None,
    hold_stdin: Any = None,
) -> RunResult:
    """Run a peer CLI with a fixed argv. Never a shell string.

    pgid_file, when given, receives the peer's process group id immediately
    after spawn. If this worker is killed mid-call the peer survives, because
    it lives in its own session by design; the recorded pgid is what lets a
    later reconcile reap it instead of leaving an unbounded orphan.

    timeout includes termination grace and reaping. Grace is capped at half
    the budget so a short timeout still leaves time to execute the peer. An
    absolute monotonic deadline shares that budget with earlier invocations.

    hold_stdin, when given with abort_on_stdout_line, is asked repeatedly
    before anything is written to the peer: None keeps waiting, True sends
    stdin_data, and anything else stops the run with that as abort_detail.
    """
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a list of strings")
    if abort_on_stdout_line is not None and not hasattr(platform, "read_streams_with_line_abort"):
        # No silent fallback: a caller that asked for a live line check must
        # get one, so refuse before anything is spawned.
        raise RuntimeError("platform cannot enforce abort_on_stdout_line")
    if hold_stdin is not None and (abort_on_stdout_line is None or not can_hold_stdin()):
        raise RuntimeError("platform cannot hold stdin back")
    if not math.isfinite(timeout) or not math.isfinite(grace):
        raise ValueError("timeout and grace must be finite")
    started = time.monotonic()
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("deadline must be finite")
    deadline = min(started + max(0.0, timeout), deadline) if deadline is not None \
        else started + max(0.0, timeout)
    timeout = max(0.0, deadline - started)
    grace = min(max(0.0, grace), max(0.0, timeout) / 2)
    reap_seconds = min(REAP_SECONDS, max(0.0, timeout) / 4)
    read_deadline = deadline - grace - reap_seconds
    if timeout <= 0:
        return RunResult(
            argv=argv, returncode=None, stdout=b"", stderr=b"", timed_out=True,
            duration_seconds=time.monotonic() - started, pgid=None,
        )

    execution_marker = os.environ.get(EXECUTION_PROCESS_ENV) if pgid_file is None else None
    if execution_marker:
        # A previous call that could not confirm cleanup owns this record.
        if os.path.lexists(execution_marker):
            return RunResult(argv, None, b"", b"", False, 0.0, None,
                             spawn_failed=True, marker_write_failed=True)
        pgid_file = execution_marker

    # Write the in-flight marker BEFORE the peer exists. The identity fields are
    # unknown at this point and are filled in immediately after spawn, but the
    # marker's presence is what blocks a conversation from being reassigned.
    # Writing it only after Popen left a window in which a worker could die with
    # a live peer and no durable evidence of it, which is an invisible orphan.
    # A surviving pre_spawn marker is therefore treated as indeterminate even
    # though it names no process: not knowing whether a peer was created is
    # itself a reason to hold.
    write_marker = _write_execution_marker if execution_marker else _write_marker
    if pgid_file:
        if not write_marker(pgid_file, {"phase": "pre_spawn", "argv0": argv[0],
                                         "marker_written_at": time.time()}):
            # Fail before creating anything. Without the marker a crash would
            # leave a peer nothing could see, quarantine or reap.
            return RunResult(
                argv=argv, returncode=None, stdout=b"", stderr=b"",
                timed_out=False, duration_seconds=time.monotonic() - started,
                pgid=None, spawn_failed=True, marker_write_failed=True,
            )
        pause_after_marker_transition(env, "pre_spawn")

    if time.monotonic() >= read_deadline:
        if pgid_file:
            try:
                os.unlink(pgid_file)
            except OSError:
                pass
        return RunResult(
            argv=argv, returncode=None, stdout=b"", stderr=b"", timed_out=True,
            duration_seconds=time.monotonic() - started, pgid=None,
        )

    try:
        if pgid_file and env.get(MARKER_FAULT_PHASE_ENV) == "spawn_failed":
            # This fault mode is exercised from another process.  Keep the
            # pre-spawn marker observable long enough for the crash-injection
            # test to prove it saw the marker before it watches the confirmed
            # failure retire it; otherwise a fast host can confuse the two
            # marker-absent states on either side of this transition.
            time.sleep(0.25)
            raise OSError("injected peer spawn failure")
        proc = platform.spawn_isolated(argv, cwd=cwd, env=env)
    except (OSError, ValueError):
        # A confirmed spawn failure proves no child was created, so the
        # pre_spawn marker is retired: holding a conversation for a peer that
        # never existed is a pointless outage. If retirement itself fails the
        # evidence stays and the conversation holds, which is the safe
        # direction.
        if pgid_file:
            try:
                os.unlink(pgid_file)
            except OSError:
                pass
            pause_after_marker_transition(env, "spawn_failed")
        return RunResult(
            argv=argv, returncode=None, stdout=b"", stderr=b"", timed_out=False,
            duration_seconds=time.monotonic() - started, pgid=None, spawn_failed=True,
        )

    pgid = platform.isolated_process_group(proc.pid)
    if pgid is None and execution_marker:
        # macOS cannot name the group of a process that already exited. It was
        # started as its own group and is not reaped yet, so the group is its pid.
        pgid = proc.pid
    if pgid_file:
        # Enrich the pre-spawn marker with spawn identity. A bare PGID is not
        # identity: it can be recycled, and signalling a recycled group would be
        # worse than leaving an orphan. The leader pid plus its ps start time is
        # what lets a later reaper prove the group is still ours.
        leader_start = platform.process_identity(proc.pid) if pgid is not None else ""
        execution_owner = ({"worker_pid": os.getpid(), "worker_start": platform.process_identity(os.getpid())}
                           if execution_marker else {})
        write_marker(pgid_file, {
            **execution_owner,
            "phase": "spawned",
            "pgid": pgid,
            "leader_pid": proc.pid,
            "leader_start": leader_start,
            "argv0": argv[0],
            "spawned_at": time.time(),
        })
        pause_after_marker_transition(env, "spawned")

    group_kill: dict[str, Any] = {}
    execution_started = time.monotonic()
    # Named fields, not positional unpacking: see StreamReadResult for why.
    read_timeout = max(0.0, read_deadline - time.monotonic())
    aborted = False
    abort_detail: Any = None
    if abort_on_stdout_line is not None:
        check = abort_on_stdout_line

        def guarded_check(line: bytes) -> Any:
            # Review GP2-C9: a checker that raises refuses the line; it never
            # lets the peer run on unchecked.
            try:
                return check(line)
            except Exception:  # noqa: BLE001
                return {"reason": "detector_error"}

        try:
            read, aborted, abort_detail = platform.read_streams_with_line_abort(
                proc, stdin_data, read_timeout,
                stdout_cap, stderr_cap, POST_EXIT_DRAIN_SECONDS,
                guarded_check, **({"hold_stdin": hold_stdin} if hold_stdin is not None else {}),
            )
        except BaseException:
            # The reader itself failed: kill and reap the peer before raising,
            # so no consultation peer outlives an unchecked stream.
            if pgid is not None:
                platform.terminate_process_tree(pgid, 0.0)
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=max(REAP_SECONDS, 1.0))
            except Exception:  # noqa: BLE001
                pass
            raise
    else:
        read = platform.read_streams_with_caps(
            proc, stdin_data, read_timeout,
            stdout_cap, stderr_cap,
            POST_EXIT_DRAIN_SECONDS)
    stdout, stderr = read.stdout, read.stderr
    timed_out = read.timed_out
    cap_exceeded = read.cap_exceeded
    descendant_held_pipes = read.descendant_held_pipes
    termination_started = time.monotonic()
    if timed_out or cap_exceeded or aborted:
        kill_grace = 0.0 if (cap_exceeded or aborted) else min(grace, max(0.0, deadline - time.monotonic() - reap_seconds))
        if pgid is not None:
            group_kill = platform.terminate_process_tree(pgid, kill_grace)
        else:
            try:
                proc.kill()
            except OSError:
                pass

    # Reap and confirm the group is gone even on the normal path, so a peer
    # that forked a lingering child is recorded rather than silently leaked.
    returncode = proc.poll()
    if returncode is None:
        try:
            returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            if pgid is not None:
                group_kill = platform.terminate_process_tree(pgid, 0.0)
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
            returncode = proc.poll()
    if pgid is not None and not group_kill:
        if platform.process_tree_alive(pgid):
            group_kill = platform.terminate_process_tree(
                pgid, min(grace, max(0.0, deadline - time.monotonic() - reap_seconds)))
            group_kill["killed_lingering_group"] = True

    # The local process is done, but the ATTEMPT is not: the worker has yet to
    # durably commit the peer's session id, the turn increment and the claim
    # release. A worker dying in that interval would leave a conversation whose
    # remote turn may well have completed, and deleting the marker here would
    # let admission resume it as though nothing had happened.
    #
    # So the marker is transitioned, not removed. Its lifetime spans the whole
    # attempt: written before the peer exists, and retired only once the worker
    # has committed. That is what makes the set of lifecycle windows closed
    # rather than a sequence of ever-narrower ones to patch individually.
    if execution_marker:
        if returncode is not None and pgid is not None and not platform.process_tree_alive(pgid):
            try:
                os.unlink(execution_marker)
            except OSError:
                pass
    elif pgid_file:
        _write_marker(pgid_file, {
            "phase": "peer_exited_uncommitted",
            "argv0": argv[0],
            "pgid": pgid,
            "returncode": returncode,
            "peer_exited_at": time.time(),
        })
        pause_after_marker_transition(env, "peer_exited_uncommitted")

    # A Claude child (and its tool subprocesses) can echo its setup token.
    # Redact at the common capture boundary before any caller can persist it.
    stdout = redact_child_output(stdout, env)
    stderr = redact_child_output(stderr, env)
    return RunResult(
        argv=argv,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_seconds=time.monotonic() - started,
        pgid=pgid,
        group_kill=group_kill,
        cap_exceeded=cap_exceeded,
        descendant_held_pipes=descendant_held_pipes,
        aborted=aborted,
        abort_detail=abort_detail,
        elapsed_stages=[
            {"stage": "spawn", "elapsed_seconds": round(execution_started - started, 3)},
            {"stage": "execution", "elapsed_seconds": round(
                termination_started - execution_started, 3)},
            {"stage": "termination", "elapsed_seconds": round(
                time.monotonic() - termination_started, 3)},
        ],
    )


def redact_child_output(payload: bytes, env: dict[str, str]) -> bytes:
    """Remove the Keychain setup token from captured output and patches."""
    token = env.get("CLAUDE_CODE_OAUTH_TOKEN")
    needle = token.encode("ascii", "ignore") if token else b""
    return payload.replace(needle, b"[redacted]") if needle else payload


def _write_execution_marker(path: str, payload: dict[str, Any]) -> bool:
    try:
        store.atomic_write_json(path, payload)
    except OSError:
        return False
    return True


def _write_marker(path: str, payload: dict[str, Any]) -> bool:
    """Write an in-flight marker durably. Returns whether it landed.

    The caller must check this for the PRE-SPAWN write. Treating a safety
    mechanism as best-effort is a contradiction: if the marker cannot be
    written there is no durable evidence, and spawning anyway produces exactly
    the invisible orphan the marker exists to prevent.
    """
    try:
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            platform.enforce_owner_only_file(handle.fileno())
            handle.write(json.dumps(payload, sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except OSError:
        return False


def pause_after_marker_transition(env: dict[str, str], phase: str) -> None:
    """Pause a fake-backed run so the suite can kill its worker at a boundary."""
    if env.get(MARKER_FAULT_PHASE_ENV) == phase:
        time.sleep(MARKER_FAULT_PAUSE_SECONDS)


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for a peer. No inherited API keys, no TMPDIR."""
    keep = ["PATH", "HOME", "LANG", "LC_ALL", "TERM", "SHELL", "USER", "LOGNAME"]
    if os.name == "nt":
        # Windows essentials. A Python child without SYSTEMROOT frequently fails
        # to initialise at all, and without PATHEXT it cannot resolve a command
        # by name. Scrubbing is about credentials, not about breaking the OS.
        keep += ["SYSTEMROOT", "SystemRoot", "COMSPEC", "PATHEXT", "WINDIR",
                 "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                 "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"]
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["AGENT_BRIDGE_PEER"] = "1"
    # Explicitly drop credentials and paid API/ADC selectors that would otherwise leak into a peer run.
    for banned in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                   "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
                   "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "TMPDIR"):
        env.pop(banned, None)
    if extra:
        env.update(extra)
    # ``extra`` is configuration in normal callers and Config rejects this
    # name. Keep the low-level helper equally safe for future/direct callers:
    # only claude_token.child_auth_env(), merged after scrubbing by a Claude
    # launcher, may introduce this variable.
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    for gemini_paid_key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH"):
        env.pop(gemini_paid_key, None)
    env["AGENT_BRIDGE_DEPTH"] = "1"
    return env


def answer_peer_env(cfg, peer: str, executable: str) -> dict[str, str]:
    """Only pass the platform environment and the CLI's profile location."""
    env = scrubbed_env()
    home_key = f"{peer.upper()}_HOME"
    location = (cfg.peer(peer).get("extra_env") or {}).get(home_key) or os.environ.get(home_key)
    if location:
        env[home_key] = os.path.abspath(os.path.expanduser(location))
    if peer == "grok":
        env["GROK_MEMORY"] = "0"
        env["GROK_DISABLE_AUTOUPDATER"] = "1"
    return env_with_script_runtime(executable, env)


def credential_context(env: dict[str, str]) -> dict[str, str]:
    """Non-secret identity/store selectors only; never tokens or full env."""
    return {k: env[k] for k in ("HOME", "USER", "LOGNAME", "CODEX_HOME",
                                "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR")
            if k in env}
