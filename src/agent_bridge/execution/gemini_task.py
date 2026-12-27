"""Bounded Gemini subscription implementation lane (`agy`).

Mirrors `claude_task.py` and `codex_task.py`:
- Disposable detached git generation worktree and separate fresh verification
  worktree (pinned POSIX job source when supplied by the queue).
- Scoped `PreToolUse` hook (`gemini_exec_tool_gate.py`) + scoped `--settings`
  permissions within the generation worktree only (never
  `--dangerously-skip-permissions`), with symlink & guard-tamper checks plus
  per-job nonce invocation logging and post-run write-path cross-checks.
- Paid API/Vertex/ADC variables stripped, non-subscription third-party models
  refused, and `send_binding.guard` enforced over exact wire bytes before dispatch.
- Resumable context via `--conversation=<id>`; same-repo/classification binding
  is enforced by `ExecutionQueue.submit` and checked when `resume_binding` is
  supplied directly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any, Mapping

try:
    from .. import model_rejection, operator_settings, runner, token_usage
    from ..backends import gemini_backend
    from . import claude_task, codex_task, gemini_exec_tool_gate, verify_policy
except ImportError:  # Invoked directly by the execution worker.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from agent_bridge import model_rejection, operator_settings, runner, token_usage
    from agent_bridge.backends import gemini_backend
    from agent_bridge.execution import claude_task, codex_task, gemini_exec_tool_gate, verify_policy

from agent_bridge.execution import slot_home
from agent_bridge.orchestration import delegation
from agent_bridge.random_id import random_hex_id


TaskError = claude_task.TaskError
NoPatchError = claude_task.NoPatchError
ALLOWED_CLASSIFICATIONS = claude_task.ALLOWED_CLASSIFICATIONS
DEFAULT_TASK_ROOT = claude_task.DEFAULT_TASK_ROOT
MAX_BRIEF_BYTES = claude_task.MAX_BRIEF_BYTES

EXEC_TOOL_GATE_SCRIPT = Path(__file__).with_name("gemini_exec_tool_gate.py")
# agy lets a tool run when this hook times out. On a busy machine 10 seconds
# was not always enough to start Python, so steps ran unchecked.
HOOK_TIMEOUT_SECONDS = 60
UNCHECKED_STEP = "Gemini ran a step that the safety check did not approve, so the run was stopped"
# agy sometimes starts work before it has loaded the check. A new process loads it again.
MAX_UNCHECKED_RESTARTS = 2
# After signing in, agy fetches its settings from Google. If they do not arrive
# within a minute it starts work without them, and then it never loads the
# check. A slow fetch rarely finishes, but a new process usually gets them.
SETTINGS_SECONDS = 90
SETTINGS_BUDGET_SECONDS = 600
LOG_START_SECONDS = 10
ALLOWED_SUBSCRIPTION_ALIASES = frozenset({"", "default", "pro", "flash", "flash_lite"})
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "default"})
EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
BANNED_ENV_KEYS = gemini_backend.BANNED_GEMINI_ENV_KEYS


def _resolve_cli_effort(model: str | None, effort: str) -> str | None:
    if model is None:
        return None if effort in ("", "default") else effort
    low = model.lower()
    for suffix in EFFORT_SUFFIXES:
        token = f"-{suffix}"
        if low.endswith(token) and len(low) > len(token):
            if effort not in ("", "default", suffix):
                raise TaskError(f"Gemini model {model!r} conflicts with effort {effort!r}")
            return None
    if "orchestrator" in re.findall(r"[a-z0-9]+", low):
        if effort not in ("", "default"):
            raise TaskError(f"Gemini model {model!r} does not support effort {effort!r}; use effort='default'")
        return None
    return None if effort in ("", "default") else effort


def _checked_model(model: str | None) -> str | None:
    if model is None:
        return None
    val = model.strip()
    if not val or val.lower() == "default":
        return None
    low = val.lower()
    if low in ALLOWED_SUBSCRIPTION_ALIASES or low.startswith("gemini-"):
        return val
    raise TaskError(f"Gemini subscription lane refuses non-Gemini model {val!r}")


def _checked_effort(effort: str | None) -> str:
    val = "medium" if effort is None else effort.strip().lower()
    if val not in VALID_EFFORTS:
        raise TaskError(f"Gemini effort {effort!r} is invalid")
    return val


def _checked_session_id(session_id: str | None) -> str | None:
    if session_id is None:
        return None
    val = session_id.strip()
    if ".." in val or not SESSION_ID_RE.fullmatch(val):
        raise TaskError("resume_session_id format is invalid")
    return val


def _env(worktree: Path | None = None, *, readonly: bool = False) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "LANG": "C.UTF-8",
        "AGENT_BRIDGE_UNATTENDED": "1",
        "AGENT_BRIDGE_DEPTH": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    for key in ("USER", "LOGNAME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if os.name == "nt":
        for key in (
            "SYSTEMROOT", "SystemRoot", "COMSPEC", "PATHEXT", "WINDIR",
            "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        ):
            if os.environ.get(key):
                env[key] = os.environ[key]
    env.update(slot_home.child_env("gemini"))
    for banned in BANNED_ENV_KEYS:
        env.pop(banned, None)
    if worktree is not None:
        env["AGENT_BRIDGE_GEMINI_WORKTREE"] = os.path.realpath(worktree)
        env["AGENT_BRIDGE_GEMINI_READONLY"] = "1" if readonly else "0"
    return env


_SIGNED_IN_RE = re.compile(r"signed\s+in\s+as\s+[^\s@]+@([^\s\)]+)", re.IGNORECASE)


def _redact_output(payload: bytes, env: dict[str, str]) -> bytes:
    redacted = runner.redact_child_output(payload, {**os.environ, **env})
    for key in BANNED_ENV_KEYS:
        secret = os.environ.get(key)
        if secret:
            needle = secret.encode("utf-8", "ignore")
            if needle:
                redacted = redacted.replace(needle, b"[redacted]")
    return redacted


def _auth(
    gemini_bin: Path,
    env: dict[str, str],
    *,
    classification: str = "synthetic",
    allowed_account_domains: tuple[str, ...] = (),
) -> dict[str, Any]:
    r = claude_task._run([str(gemini_bin), "login", "--status"], cwd=gemini_bin.parent, env=env, timeout=30)
    if r.returncode != 0:
        raise TaskError("Gemini CLI is not signed in via `agy login`")
    text = (r.stdout + r.stderr).decode("utf-8", "replace")
    low = text.lower()
    if any(bad in low for bad in ("not signed in", "not logged in", "not authenticated", "api key", "vertex")):
        raise TaskError("Gemini CLI subscription login check failed")
    match = _SIGNED_IN_RE.search(text)
    if not match:
        raise TaskError("Gemini CLI login status missing Google OAuth sign-in confirmation")
    auth_method = "google_oauth" if "(google oauth)" in low else "agy_login"
    account_domain = match.group(1).lower()
    allowed = {d.strip().lower() for d in allowed_account_domains if isinstance(d, str) and d.strip()}
    if classification == "client_derived":
        if auth_method != "google_oauth" or not allowed or account_domain not in allowed:
            raise TaskError("Gemini client_derived execution requires verified firm Google OAuth domain match")
    elif allowed and account_domain not in allowed:
        raise TaskError(f"Gemini signed-in account domain {account_domain!r} is not in allowed_account_domains")
    return {
        "method": auth_method,
        "account_domain": account_domain,
        "account_binding": "firm_domain_verified" if allowed and account_domain in allowed else "google_oauth",
        "verified": True,
    }


# Agent frontmatter must select one canonical name per resolved tool. Hook and
# permission allowlists also accept aliases; their union cannot be used here.
EXECUTION_AGENT_TOOLS = (
    "view_file", "write_to_file", "replace_file_content",
    "multi_replace_file_content", "grep_search", "find_by_name", "list_dir", "finish",
)
REVIEW_AGENT_TOOLS = ("view_file", "grep_search", "find_by_name", "list_dir", "finish")


def _agent_definition(name: str, *, readonly: bool = False) -> str:
    tools = REVIEW_AGENT_TOOLS if readonly else EXECUTION_AGENT_TOOLS
    tools_line = f"tools: [{', '.join(tools)}]\n"
    if readonly:
        return (
            "---\n"
            f"name: {name}\n"
            "description: Read-only independent code review agent.\n"
            f"{tools_line}"
            "---\n"
            "Perform an independent read-only code review of the repository and diff. "
            "Do not edit any file, run shell commands, or use web tools.\n"
        )
    return (
        "---\n"
        f"name: {name}\n"
        "description: Bounded repository implementation agent inside this isolated git worktree.\n"
        f"{tools_line}"
        "---\n"
        "Implement the requested change inside the current git worktree using file tools only. "
        "Do not run shell commands, search the web, or spawn subagents.\n"
    )


def _error_detail(
    parsed: Mapping[str, Any],
    res_obj: Mapping[str, Any] | None,
    stderr_bytes: bytes,
    returncode: int,
    *,
    label: str = "Gemini",
) -> str:
    agy_errors = parsed.get("agy_errors")
    if isinstance(agy_errors, list) and agy_errors and isinstance(agy_errors[0], str) and agy_errors[0].strip():
        return agy_errors[0].strip()
    if isinstance(res_obj, Mapping) and isinstance(res_obj.get("error"), str) and res_obj["error"].strip():
        return res_obj["error"].strip()
    stderr_text = stderr_bytes.decode("utf-8", "replace")
    for line in stderr_text.splitlines():
        if line.strip():
            return line.strip()
    return f"{label} exited with status {returncode}"


def _assert_not_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise TaskError(f"worktree refuses symlink at {path.name}")


def _assert_under_worktree(path: Path, worktree_real: str) -> None:
    if not Path(os.path.realpath(path)).is_relative_to(Path(worktree_real)):
        raise TaskError("worktree guard path escaped worktree root")


def _write_nofollow(path: Path, data: bytes, *, worktree_real: str, mode: int = 0o600) -> None:
    _assert_not_symlink(path)
    _assert_under_worktree(path.parent, worktree_real)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)


def _read_nofollow(path: Path) -> bytes:
    _assert_not_symlink(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _check_untrusted_workspace_configs(worktree: Path, *, readonly: bool) -> None:
    del readonly
    worktree_real = os.path.realpath(worktree)
    for rel in (".agents", ".agents/agents", ".agents/hooks.json", ".gemini", ".mcp.json", ".agents/mcp.json"):
        candidate = worktree / rel
        _assert_not_symlink(candidate)
        if candidate.exists():
            _assert_under_worktree(candidate, worktree_real)
    for dangerous in (
        ".gemini/settings.json", ".gemini/hooks.json", ".gemini/.env",
        ".gemini/extensions", ".mcp.json", ".agents/mcp.json", ".env",
    ):
        if os.path.lexists(worktree / dangerous):
            raise TaskError(f"worktree contains untrusted workspace config: {dangerous}")


def _install_worktree_guards(
    gen: Path,
    agent_name: str,
    *,
    readonly: bool = False,
    nonce: str | None = None,
    log_path: Path | None = None,
) -> dict[str, object]:
    """Install temporary `.agents/` agent & PreToolUse hook with symlink/tamper guards."""
    gen_real = os.path.realpath(gen)
    _check_untrusted_workspace_configs(gen, readonly=readonly)

    agents_root = gen / ".agents"
    agents_sub = agents_root / "agents"
    existed_root = os.path.lexists(agents_root)
    existed_sub = os.path.lexists(agents_sub)
    if existed_root and not stat.S_ISDIR(os.lstat(agents_root).st_mode):
        raise TaskError("worktree .agents is not a directory")
    if existed_sub and not stat.S_ISDIR(os.lstat(agents_sub).st_mode):
        raise TaskError("worktree .agents/agents is not a directory")
    agents_sub.mkdir(mode=0o700, parents=True, exist_ok=True)
    _assert_under_worktree(agents_sub, gen_real)

    agent_path = agents_sub / f"{agent_name}.md"
    agent_bytes = _agent_definition(agent_name, readonly=readonly).encode("utf-8")
    _write_nofollow(agent_path, agent_bytes, worktree_real=gen_real)

    hooks_path = agents_root / "hooks.json"
    prior_hooks = _read_nofollow(hooks_path) if os.path.lexists(hooks_path) else None
    prior_hooks_mode = stat.S_IMODE(os.lstat(hooks_path).st_mode) if prior_hooks is not None else 0o600
    lane = "review" if readonly else "execution"
    cmd_parts = [
        sys.executable, "-I", str(EXEC_TOOL_GATE_SCRIPT),
        "--lane", lane,
        "--worktree", gen_real,
    ]
    if nonce and log_path is not None:
        cmd_parts += ["--nonce", nonce, "--log", str(log_path)]
    hook_name = "agent-bridge-review-gate" if readonly else "agent-bridge-exec-gate"
    hook_doc = {
        hook_name: {
            "PreToolUse": [{
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": shlex.join(cmd_parts),
                    "timeout": HOOK_TIMEOUT_SECONDS,
                }],
            }],
        },
    }
    hooks_bytes = (json.dumps(hook_doc, indent=2) + "\n").encode("utf-8")
    _write_nofollow(hooks_path, hooks_bytes, worktree_real=gen_real)
    return {
        "worktree_real": gen_real,
        "agent_path": agent_path,
        "agent_sha256": hashlib.sha256(agent_bytes).hexdigest(),
        "hooks_path": hooks_path,
        "hooks_sha256": hashlib.sha256(hooks_bytes).hexdigest(),
        "prior_hooks": prior_hooks,
        "prior_hooks_mode": prior_hooks_mode,
        "existed_root": existed_root,
        "existed_sub": existed_sub,
    }


def _verify_guard_integrity(guard_state: dict[str, object] | None) -> None:
    if not guard_state:
        return
    for key_path, key_hash in (("agent_path", "agent_sha256"), ("hooks_path", "hooks_sha256")):
        path = guard_state[key_path]
        expected = guard_state[key_hash]
        if not isinstance(path, Path) or not os.path.lexists(path):
            raise TaskError(f"Gemini deleted worktree guard {key_path}")
        data = _read_nofollow(path)
        if hashlib.sha256(data).hexdigest() != expected:
            raise TaskError(f"Gemini modified worktree guard {key_path}")


def _restore_worktree_guards(gen: Path, guard_state: dict[str, object] | None) -> None:
    if not guard_state:
        return
    gen_real = str(guard_state.get("worktree_real") or os.path.realpath(gen))
    agent_path = guard_state["agent_path"]
    hooks_path = guard_state["hooks_path"]
    prior_hooks = guard_state["prior_hooks"]
    prior_hooks_mode = int(guard_state.get("prior_hooks_mode") or 0o600)
    if isinstance(agent_path, Path) and os.path.lexists(agent_path):
        _assert_not_symlink(agent_path)
        _assert_under_worktree(agent_path, gen_real)
        agent_path.unlink()
    if isinstance(hooks_path, Path):
        if prior_hooks is not None:
            _write_nofollow(hooks_path, bytes(prior_hooks), worktree_real=gen_real, mode=prior_hooks_mode)
        elif os.path.lexists(hooks_path):
            _assert_not_symlink(hooks_path)
            _assert_under_worktree(hooks_path, gen_real)
            hooks_path.unlink()
    agents_sub = gen / ".agents" / "agents"
    agents_root = gen / ".agents"
    if not guard_state["existed_sub"] and agents_sub.is_dir() and not os.path.islink(agents_sub):
        try:
            agents_sub.rmdir()
        except OSError:
            pass
    if not guard_state["existed_root"] and agents_root.is_dir() and not os.path.islink(agents_root):
        try:
            agents_root.rmdir()
        except OSError:
            pass


def _read_gate_entries(log_path: Path, nonce: str) -> list[dict[str, Any]]:
    if not log_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    # A row without its newline was cut short, and the check refused that step.
    for line in log_path.read_text(encoding="utf-8", errors="replace").split("\n")[:-1]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("nonce") == nonce:
            entries.append(row)
    return entries


class StepRecordGuard:
    """Stop Gemini at the first finished step that its check did not approve.

    agy runs a tool anyway when the PreToolUse hook is not loaded yet, times
    out or crashes. The hook writes its record before it answers, so a checked
    step always has one by the time agy reports that step finished. agy gives
    the hook the same step number and conversation id that it prints, so a
    record can only vouch for its own step.
    """

    def __init__(self, log_path: Path, nonce: str) -> None:
        self.log_path = log_path
        self.nonce = nonce

    def __call__(self, raw_line: bytes) -> dict[str, str] | None:
        text = raw_line.decode("utf-8", "replace").strip()
        if not text.startswith("{"):
            return None
        try:
            event = json.loads(text)
        except ValueError:
            return {"reason": "unreadable_event", "tool_name": "unknown"}
        step = event.get("step_update")
        if not isinstance(step, dict):
            return None
        if step.get("step_type") != "tool" and "tool_name" not in step and "tool_info" not in step:
            return None
        state, tool = step.get("state"), step.get("tool_name")
        if state == "ACTIVE":
            return None
        number, conversation = step.get("step_index"), step.get("conversation_id")
        if type(number) is int and isinstance(conversation, str) and conversation:
            decisions = {row.get("decision") for row in _read_gate_entries(self.log_path, self.nonce)
                         if type(row.get("step")) is int and row["step"] == number
                         and row.get("conversation") == conversation and row.get("tool") == tool}
            # A refused step can only fail. One that finished was not stopped by the check.
            if decisions == {"allow"} or (decisions and state == "ERROR"):
                return None
        return {"reason": "step_without_check_record", "tool_name": str(tool)[:64], "state": str(state)[:32]}


class SettingsWait:
    """Keeps the prompt back until agy's own log says its settings arrived.

    Only a hint: StepRecordGuard still stops a run whose check did not load.
    So when the log is missing or worded differently, the prompt is sent. It is
    also sent after a ``limit`` shorter than the usual wait, because then there
    is no time left for another start.
    """

    def __init__(self, log: Path, limit: float | None = None) -> None:
        self.log = log
        self.limit = SETTINGS_SECONDS if limit is None else limit
        self.started = time.monotonic()
        self.looked = 0.0

    def __call__(self) -> bool | dict[str, str] | None:
        now = time.monotonic()
        if now - self.looked < 0.2:
            return None
        self.looked = now
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        waited = now - self.started
        if "Experiments refreshed after login" in text:
            return True
        if not text:
            return True if waited >= min(LOG_START_SECONDS, self.limit) else None
        if waited < self.limit:
            return None
        if self.limit < SETTINGS_SECONDS:
            return True
        signing_in = "trying silent auth" in text and "silent auth succeeded" not in text
        return {"reason": "settings_not_loaded"} if signing_in or "experiment" in text.lower() else True


def _run_checked(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float, input_bytes: bytes,
    guard: StepRecordGuard, job: Path, receipt: dict[str, object],
) -> Any:
    """Run Gemini, stopping it at the first unchecked step. Keeps its output for diagnosis."""
    receipt["gemini_starts"] = receipt.get("gemini_starts", 0) + 1
    log = job / "agy.log"
    argv = [argv[0], "--log-file", str(log), *argv[1:]]
    deadline = time.monotonic() + timeout
    budget = min(SETTINGS_BUDGET_SECONDS, timeout / 2)
    # agy's own limit starts when it gets the prompt. It must end before ours,
    # or a run out of time is killed and its output is lost.
    own_limit = argv.index("--print-timeout") + 1
    margin = timeout - int(argv[own_limit].removesuffix("s"))
    try:
        while True:
            log.unlink(missing_ok=True)
            began = time.monotonic()
            waited = receipt.get("settings_wait_seconds", 0)
            hold = (SettingsWait(log, min(SETTINGS_SECONDS, budget - waited))
                    if waited < budget and runner.can_hold_stdin() else None)
            try:
                return claude_task._run(argv, cwd=cwd, env=env, timeout=deadline - began, input_bytes=input_bytes,
                                        line_check=guard, hold=hold)
            except claude_task.StreamStopped as exc:
                if exc.detail != {"reason": "settings_not_loaded"}:
                    raise
                # Nothing was sent, so a new process can take the same prompt.
                receipt["settings_waits"] = receipt.get("settings_waits", 0) + 1
                receipt["settings_wait_seconds"] = round(waited + time.monotonic() - began, 1)
                argv[own_limit] = f"{max(1, int(deadline - time.monotonic() - margin))}s"
            finally:
                if log.exists():
                    os.chmod(log, 0o600)
    except claude_task.StreamStopped as exc:
        for name, data in (("gemini.stdout", exc.stdout), ("gemini.stderr", exc.stderr)):
            (job / name).write_bytes(_redact_output(data, env))
            os.chmod(job / name, 0o600)
        receipt.setdefault("unchecked_steps", []).append(exc.detail)
        raise TaskError(UNCHECKED_STEP) from exc


def _start_over(gen: Path, job: Path, receipt: dict[str, object], gate_log: Path, nonce: str,
                env: dict[str, str], guard_state: dict[str, object]) -> bool:
    """Set a stopped run aside, if the check left no trace and the worktree is exactly as handed over."""
    stopped = len(receipt["unchecked_steps"])
    if stopped > MAX_UNCHECKED_RESTARTS:
        return False
    try:
        try:
            if os.lstat(gate_log).st_size:
                return False
        except FileNotFoundError:
            pass
        _verify_guard_integrity(guard_state)
        if _verify_modified_paths(gen, gate_log, nonce, env, guard_state):
            return False
        for name in ("stdout", "stderr"):
            os.replace(job / f"gemini.{name}", job / f"gemini.unchecked-{stopped}.{name}")
    except (OSError, TaskError):
        return False
    return True


def _read_gate_invocations(log_path: Path, nonce: str) -> int:
    return len(_read_gate_entries(log_path, nonce))


def _norm_rel(path_str: str) -> str:
    cleaned = path_str.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return unicodedata.normalize("NFC", cleaned).casefold()


def _modified_worktree_paths(gen: Path, env: dict[str, str]) -> list[str]:
    proc = claude_task._run(
        claude_task._git_argv("status", "--porcelain", "-z", "-uall"),
        cwd=gen,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise TaskError("failed to inspect modified paths in generation worktree")
    tokens = proc.stdout.decode("utf-8", "surrogateescape").split("\x00")
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status_code = entry[:2]
        rel = entry[3:]
        if rel:
            paths.append(rel)
        if status_code[0] in {"R", "C"} or status_code[1] in {"R", "C"}:
            if idx < len(tokens) and tokens[idx]:
                paths.append(tokens[idx])
            idx += 1
    return paths


def _guard_paths(gen: Path, guard_state: dict[str, object] | None) -> set[str]:
    """The two files the harness itself keeps in the worktree while Gemini runs."""
    return {str(Path(guard_state[key]).relative_to(gen)) for key in ("agent_path", "hooks_path")} if guard_state else set()


def _refuse_protected(rel: str) -> None:
    """Refuse a protected path, naming only the protected entry: the rest is Gemini's own text."""
    parts = [p for p in _norm_rel(rel).split("/") if p and p != "."]
    if any(p == ".git" for p in parts):
        raise TaskError("Gemini edited forbidden git path")
    if parts and parts[0] in gemini_exec_tool_gate.FORBIDDEN_WRITE_TOP_ENTRIES:
        raise TaskError(f"Gemini edited protected workspace path: {parts[0]}")


def _verify_modified_paths(
    gen: Path,
    gate_log: Path,
    gate_nonce: str,
    env: dict[str, str],
    guard_state: dict[str, object] | None = None,
) -> list[str]:
    guards = _guard_paths(gen, guard_state)
    # An ignore rule must not hide a protected file from this check.
    for raw in claude_task._ignored_files(gen, env):
        if os.fsdecode(raw) not in guards:
            _refuse_protected(os.fsdecode(raw))
    modified = [p for p in _modified_worktree_paths(gen, env) if p not in guards]
    if not modified:
        return []
    entries = _read_gate_entries(gate_log, gate_nonce)
    if not entries:
        raise TaskError("Gemini PreToolUse gate recorded zero invocations for edited worktree")
    allowed_writes: set[str] = set()
    allowed_deletes: set[str] = set()
    for row in entries:
        if row.get("decision") == "allow" and row.get("tool") in gemini_exec_tool_gate.WRITE_TOOLS:
            raw_paths = row.get("rel_paths")
            if isinstance(raw_paths, list):
                for p in raw_paths:
                    if isinstance(p, str) and p:
                        allowed_writes.add(_norm_rel(p))
                        if row.get("tool") in gemini_exec_tool_gate.DELETE_TOOLS:
                            allowed_deletes.add(_norm_rel(p))
    for rel in modified:
        norm = _norm_rel(rel)
        _refuse_protected(rel)
        # Recursive deletion logs the directory target, whereas git reports
        # each removed file. Only delete tools authorize descendant removals,
        # and only when that descendant is actually absent.
        deleted_under_allow = (not os.path.lexists(gen / rel) and any(
            norm.startswith(parent + "/") for parent in allowed_deletes
        ))
        if norm not in allowed_writes and not deleted_under_allow:
            raise TaskError(f"Gemini edited path without matching PreToolUse write gate allow: "
                            + os.fsdecode(_redact_output(os.fsencode(rel), env)))
    return modified


def _scoped_settings(worktree: Path, settings_path: Path, *, readonly: bool = False) -> Path:
    real = os.path.realpath(worktree)
    read_tools = sorted(gemini_exec_tool_gate.READ_TOOLS)
    write_tools = sorted(gemini_exec_tool_gate.WRITE_TOOLS)
    allowed_tools = read_tools if readonly else (read_tools + write_tools)
    deny_rules: list[str] = sorted(gemini_exec_tool_gate.COMMAND_TOOLS)
    for tool in write_tools:
        deny_rules.extend([
            f"{tool}({real}/.agents/**)",
            f"{tool}({real}/.git/**)",
            f"{tool}({real}/.agent-bridge-hooks/**)",
            f"{tool}({real}/.gemini/**)",
            f"{tool}({real}/.mcp.json)",
            f"{tool}({real}/.vscode/**)",
            f"{tool}({real}/GEMINI.md)",
        ])
    doc = {
        "permissions": {
            "allow": [f"{tool}({real}/**)" for tool in allowed_tools],
            "deny": deny_rules,
        },
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(settings_path, flags, 0o600)
    try:
        os.write(fd, json.dumps(doc).encode("utf-8"))
    finally:
        os.close(fd)
    return settings_path


def _command(
    gemini_bin: Path,
    *,
    settings_file: Path,
    agent_name: str,
    model: str | None,
    effort: str,
    timeout: int,
    resume_session_id: str | None = None,
) -> list[str]:
    timeout_s = max(1, int(math.ceil(max(1.0, float(timeout)))))
    argv = [
        str(gemini_bin),
        "--sandbox",
        "--no-server",
        "--disable-slash-commands",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--print-timeout", f"{timeout_s}s",
        "--settings", str(settings_file),
        "--agent", agent_name,
    ]
    if model:
        argv += [f"--model={model}"]
    cli_effort = _resolve_cli_effort(model, effort)
    if cli_effort:
        argv += [f"--effort={cli_effort}"]
    if resume_session_id:
        argv += [f"--conversation={resume_session_id}"]
    return argv


def run_task(
    *,
    brief: Path,
    repo: Path,
    task_root: Path,
    gemini_bin: Path,
    classification: str,
    model: str = "default",
    effort: str = "medium",
    client_derived_routes: tuple[str, ...] = (),
    exception_id: str | None = None,
    verify_argv: list[list[str]] | None = None,
    base: str = "HEAD",
    timeout: int = 900,
    verify_timeout: int = 300,
    cleanup_timeout: int = 60,
    job_source: Path | None = None,
    verification_default: str = "explicit",
    resume_session_id: str | None = None,
    resume_binding: Mapping[str, Any] | None = None,
    allowed_account_domains: tuple[str, ...] = (),
    max_continuations: int = 6,
) -> dict[str, object]:
    if isinstance(max_continuations, bool) or not isinstance(max_continuations, int) or max_continuations < 0:
        raise TaskError("max_continuations invalid")
    max_continuations = min(max_continuations, 20)
    if os.name == "nt":
        raise TaskError("Gemini POSIX hook quoting does not support Windows execution lane")
    client_derived_routes = operator_settings.client_derived_routes(legacy=[client_derived_routes])
    if classification not in ALLOWED_CLASSIFICATIONS and not (
            classification == "client_derived" and "execution" in client_derived_routes):
        raise TaskError("execution lane refuses client-derived material")
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in (timeout, verify_timeout, cleanup_timeout)):
        raise TaskError("execution deadline invalid")
    paths = (brief, repo, task_root, gemini_bin) + ((job_source,) if job_source is not None else ())
    if any(not p.is_absolute() for p in paths):
        raise TaskError("all paths must be absolute")
    if job_source is None and (not repo.is_dir() or not (repo / ".git").exists()):
        raise TaskError("repo must be a git checkout")
    if not gemini_bin.is_file() or not os.access(gemini_bin, os.X_OK):
        raise TaskError("Gemini executable unavailable")

    resolved_model = _checked_model(model)
    resolved_effort = _checked_effort(effort)
    _resolve_cli_effort(resolved_model, resolved_effort)
    resolved_resume_id = _checked_session_id(resume_session_id)
    if resolved_resume_id and resume_binding is not None:
        bound_repo = resume_binding.get("repo")
        bound_repo_real = os.path.realpath(str(bound_repo)) if isinstance(bound_repo, str) and os.path.exists(bound_repo) else bound_repo
        if (bound_repo_real != os.path.realpath(str(repo))
                or resume_binding.get("classification") != classification
                or resume_binding.get("session_id", resolved_resume_id) != resolved_resume_id):
            raise TaskError("resume_session_mismatch")

    raw = brief.read_bytes()
    if not raw or len(raw) > MAX_BRIEF_BYTES:
        raise TaskError("brief empty or too large")
    try:
        brief_text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TaskError("brief must be UTF-8") from exc

    checks = verify_policy.check_verify_argv(verify_argv or [])
    env = _env()
    runtime_env = runner.env_with_script_runtime(str(gemini_bin), env)
    manifest, manifest_sha256, pinned_git_dir = claude_task._pinned_source(job_source, base)
    source_before = None if manifest is not None else claude_task._source_state(repo, env)
    source_checks: list[dict] = []
    backend = claude_task._require_confinement(
        classification,
        client_derived_opt_in=(classification == "client_derived" and "execution" in client_derived_routes),
    )
    base_sha = (
        manifest["commit"]
        if manifest is not None
        else claude_task._git(repo, "rev-parse", "--verify", f"{base}^{{commit}}", env=env)
    )
    version = claude_task._run([str(gemini_bin), "--version"], cwd=gemini_bin.parent, env=runtime_env, timeout=30)
    if version.returncode:
        raise TaskError("could not identify Gemini executable")

    task_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(task_root, 0o700)
    try:
        claude_task.wpv.require_private_directory(task_root, root=task_root)
    except claude_task.wpv.PrivacyError as exc:
        raise TaskError(f"execution task root could not be protected [{exc.reason}]") from exc
    job = task_root / random_hex_id(32, prefix="/harness/", suffix="/generation-worktree")
    job.mkdir(mode=0o700)
    gen = job / "generation-worktree"
    fresh = job / "verification-worktree"
    try:
        claude_task.wpv.require_private_directory(job, root=task_root)
    except claude_task.wpv.PrivacyError as exc:
        raise TaskError(f"execution job directory could not be protected [{exc.reason}]") from exc

    receipt: dict[str, object] = {
        "schema": 2,
        "job_id": job.name,
        "status": "running",
        "route": "gemini-subscription-cli",
        "classification": classification,
        "base_sha": base_sha,
        "brief_sha256": hashlib.sha256(raw).hexdigest(),
        "model_requested": model,
        "model_resolved": resolved_model or "default",
        "effort_requested": effort,
        "effort_resolved": resolved_effort,
        "permission_to_land": False,
        "started_at": time.time(),
        "executable_realpath": str(gemini_bin.resolve()),
        "host_platform": platform.system(),
        "git_executable": str(claude_task._git_bin()),
        "verification_confinement": backend.name,
        "confinement_denies_network": backend.denies_network,
        "confinement_confines_reads": backend.confines_reads,
        "confinement_confines_writes": backend.confines_writes,
        "executable_sha256": claude_task._sha(gemini_bin.resolve()),
        "executable_version": version.stdout.decode("utf-8", "replace").strip(),
        "source_mode": "pinned_job_source" if manifest is not None else "operator_checkout",
        "verification_default": verification_default,
        "resumed_from_session_id": resolved_resume_id,
        "resume_binding": (
            {"source": str(resume_binding.get("source") or "caller"), "verified": True}
            if resolved_resume_id and resume_binding is not None
            else ({"source": "unverified", "verified": False} if resolved_resume_id else None)
        ),
        "credential_source": "agy_login",
        "generation_capabilities": {
            "read_edit_write": "worktree_pre_tool_gate",
            "delete": "refused",
            "list": "refused",
            "search": "refused",
            "command_execution": "refused",
        },
        "technical_gaps": [{
            "capability": "command_execution",
            "reason": gemini_exec_tool_gate.COMMAND_GAP,
        }, {
            "capability": "delete",
            "reason": gemini_exec_tool_gate.DELETE_GAP,
        }, *[{
            "capability": capability,
            "reason": (
                "agy 1.6.1 exposes no listing or search tool (observed live); "
                "these operations are available only through run_command, "
                "which is refused until command confinement is verified."
            ),
        } for capability in ("list", "search")]],
    }
    if manifest is not None:
        receipt.update(job_source_manifest_sha256=manifest_sha256, job_source_checks=source_checks)
    else:
        receipt["source_before"] = source_before
    claude_task._atomic_json(job / "receipt.json", receipt)

    pending_exc: Exception | None = None
    guard_state: dict[str, object] | None = None
    try:
        receipt["auth"] = _auth(
            gemini_bin,
            runtime_env,
            classification=classification,
            allowed_account_domains=tuple(allowed_account_domains),
        )
        if manifest is not None:
            claude_task._source_checkpoint(job_source, manifest, "before_generation_worktree", source_checks)
            claude_task._add_pinned_worktree(pinned_git_dir, gen, base_sha, env)
        else:
            claude_task._git(repo, "worktree", "add", "--detach", str(gen), base_sha, timeout=120, env=env)
        marker = (gen / ".git").read_bytes()

        agent_prefix = "agent-bridge-exec-"
        agent_name = agent_prefix + random_hex_id(16, prefix=agent_prefix)
        gate_nonce = secrets.token_hex(16)
        gate_log = job / "gate-invocations.jsonl"
        guard_state = _install_worktree_guards(
            gen, agent_name, readonly=False, nonce=gate_nonce, log_path=gate_log,
        )
        step_guard = StepRecordGuard(gate_log, gate_nonce)
        settings_file = _scoped_settings(gen, job / "agy-settings.json", readonly=False)
        gen_command = _command(
            gemini_bin,
            settings_file=settings_file,
            agent_name=agent_name,
            model=resolved_model,
            effort=resolved_effort,
            timeout=timeout,
            resume_session_id=resolved_resume_id,
        )
        gen_env = runner.env_with_script_runtime(str(gemini_bin), _env(gen, readonly=False))
        workspace = (
            f"Current execution worktree: {gen.resolve()}\n"
            "This is the allowed root for this turn, including a resumed conversation. "
            "Use this path instead of any workspace path from earlier turns.\n\n"
        )
        outbound_text = (
            "TASK BRIEF\n\n"
            f"{brief_text}\n\n"
            "Instructions: Read, edit, delete, list and search only inside the current worktree "
            "using the file tools. Command execution is unavailable because the native "
            "tool cannot guarantee the required confinement. "
            "Do not use shell commands, web search, or subagents." + codex_task.STATUS_INSTRUCTION
        )
        rules = claude_task.rulebook_attach.read_dispatch(raw).decode("utf-8")
        if rules:
            receipt['rulebook'] = {'attached': True}
        deadline = time.monotonic() + timeout
        session_id = resolved_resume_id
        previous_hash = None
        previous_patch = b""
        previous_paths: list[str] = []
        previous_ignored: list[bytes] = []
        timed_out_patch = None
        flat_rounds = 0
        first_message = (workspace, rules)
        receipt.update(rounds=0, round_status=[], stop_reason=None, token_usage_per_round=[])
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                receipt["stop_reason"] = "timeout"
                if not previous_patch:
                    raise TaskError(f"command timed out after {math.ceil(timeout)}s")
                break
            gen_command = _command(gemini_bin, settings_file=settings_file, agent_name=agent_name,
                                   model=resolved_model, effort=resolved_effort, timeout=remaining,
                                   resume_session_id=session_id)
            outbound = (workspace + rules + outbound_text).encode("utf-8")
            stdin_payload = claude_task.rulebook_attach.release_payload(
                outbound_text, rules, claude_task._release_send, "gemini", classification,
                job, client_derived_routes, exception_id=exception_id,
                encode=lambda text: gemini_backend.stdin_message(workspace + text).encode("utf-8"))
            receipt["outbound_text_sha256"] = hashlib.sha256(outbound).hexdigest()
            receipt["stdin_payload_sha256"] = hashlib.sha256(stdin_payload).hexdigest()
            workspace = rules = ""

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                receipt["stop_reason"] = "timeout"
                if not previous_patch:
                    raise TaskError(f"command timed out after {math.ceil(timeout)}s")
                break
            try:
                r = _run_checked(gen_command, cwd=gen, env=gen_env, timeout=remaining + 15,
                                 input_bytes=stdin_payload, guard=step_guard, job=job, receipt=receipt)
            except TaskError as exc:
                if str(exc).startswith("command timed out after "):
                    receipt["stop_reason"] = "timeout"
                    if previous_patch:
                        timed_out_patch = previous_patch
                        break
                if (str(exc) == UNCHECKED_STEP and receipt["rounds"] == 0 and not resolved_resume_id
                        and exception_id is None
                        and _start_over(gen, job, receipt, gate_log, gate_nonce, env, guard_state)):
                    workspace, rules = first_message
                    continue
                raise
            receipt["rounds"] += 1
            for name, data in (("gemini.stdout", r.stdout), ("gemini.stderr", r.stderr)):
                redacted = _redact_output(data, env)
                (job / name).write_bytes(redacted)
                os.chmod(job / name, 0o600)
                receipt[name.replace(".", "_") + "_sha256"] = hashlib.sha256(redacted).hexdigest()

            parsed = gemini_backend._parse_stream_json(r.stdout)
            res_obj = parsed["result"] if isinstance(parsed.get("result"), dict) else None
            raw_cid = (
                res_obj.get("conversation_id") or res_obj.get("session_id")
                if isinstance(res_obj, dict)
                else None
            )
            try:
                cid = _checked_session_id(raw_cid) if isinstance(raw_cid, str) and raw_cid.strip() else None
            except TaskError:
                cid = None
            observed_ids = list(parsed.get("observed_ids") or [])
            if session_id and cid and session_id != cid:
                raise TaskError("Gemini reported a different session id")
            session_id = session_id or cid
            receipt["gemini_session_id"] = cid
            receipt["observed_session_ids"] = observed_ids
            receipt["response_metadata"] = {
                "session_id": cid,
                "gemini_session_id": cid,
                "observed_session_ids": observed_ids,
                "num_turns": res_obj.get("num_turns") if isinstance(res_obj, dict) else None,
                "result_status": res_obj.get("status") if isinstance(res_obj, dict) else None,
                "resumed": bool(resolved_resume_id) or receipt["rounds"] > 1,
                "token_usage": token_usage.gemini_stream_usage(parsed["events"], res_obj),
            }
            usage = receipt["response_metadata"]["token_usage"]
            usage["resumed"] = bool(resolved_resume_id) or receipt["rounds"] > 1
            receipt["token_usage_per_round"].append(usage)
            receipt["round_status"].append(codex_task._round_status((res_obj.get("response", "") if isinstance(res_obj, dict) and isinstance(res_obj.get("response"), str) else "").encode()))
            gate_count = _read_gate_invocations(gate_log, gate_nonce)
            receipt["gate_invocations"] = gate_count
            if parsed.get("agy_errors") or r.returncode:
                receipt["stop_reason"] = "failed_turn"
                rejection = model_rejection.gemini(r.stdout, r.stderr, r.returncode, resolved_model)
                if rejection:
                    receipt["stop_reason"] = "model_rejection"
                    receipt["model_rejection"] = rejection
                    from agent_bridge import model_rejection_memory
                    model_rejection_memory.record(rejection)
                    receipt["response_metadata"] = {}
                    raise claude_task.ModelUnavailable(claude_task.MODEL_UNAVAILABLE_DETAIL, rejection)
                detail_raw = _error_detail(parsed, res_obj, r.stderr, r.returncode, label="Gemini")
                detail = _redact_output(detail_raw.encode("utf-8", "replace"), env).decode("utf-8", "replace")
                raise TaskError(detail[:300])
            if gemini_backend.print_timed_out(r.stderr):
                # agy's own limit ends before the runner's, so this is how a
                # round normally runs out of time. Keep the last finished round.
                receipt["stop_reason"] = "timeout"
                receipt["round_status"][-1] = "timeout"
                if previous_patch:
                    timed_out_patch = previous_patch
                    break
                raise TaskError(f"command timed out after {math.ceil(timeout)}s")
            if not isinstance(res_obj, dict) or res_obj.get("status") != "SUCCESS":
                raise TaskError("Gemini output failed success contract")
            resp_text = res_obj.get("response") if isinstance(res_obj.get("response"), str) else ""
            if not resp_text.strip():
                raise TaskError("Gemini produced empty response (check tool permissions)")
            receipt["last_message_sha256"] = hashlib.sha256(resp_text.encode("utf-8", "surrogatepass")).hexdigest()

            _verify_guard_integrity(guard_state)
            if manifest is not None:
                claude_task._worktree_checkpoint(gen, pinned_git_dir, base_sha, "generation_round", source_checks, env, marker_bytes=marker)
            elif (gen / ".git").read_bytes() != marker:
                raise TaskError("Gemini altered git metadata")
            round_paths = _verify_modified_paths(gen, gate_log, gate_nonce, env, guard_state)
            status = receipt["round_status"][-1]
            if status == "complete" or status.startswith("blocked: "):
                receipt["stop_reason"] = "blocked" if status.startswith("blocked:") else "complete"
                break
            if not session_id:
                raise TaskError("Gemini did not report a session id")
            snapshot_env = {**env, "GIT_INDEX_FILE": str(job / "snapshot-index")}
            claude_task._git(gen, "read-tree", base_sha, env=snapshot_env)
            previous_patch, previous_paths = b"", round_paths
            harness_files = _guard_paths(gen, guard_state)
            previous_ignored = [raw for raw in claude_task._leftovers(gen, env)
                                if os.fsdecode(raw) not in harness_files]
            if round_paths:
                pathspecs = [":(literal)" + path for path in round_paths]
                added = claude_task._run(claude_task._git_argv("add", "-N", "--", *pathspecs), cwd=gen, env=snapshot_env, timeout=30)
                if added.returncode:
                    raise TaskError("could not stage intent-to-add entries")
                captured = claude_task._run(claude_task._git_argv("diff", "--binary", "--no-ext-diff", "--no-textconv", base_sha, "--", *pathspecs), cwd=gen, env=snapshot_env, timeout=60)
                if captured.returncode:
                    raise TaskError("could not capture patch")
                previous_patch = captured.stdout
            digest = claude_task._content_snapshot(gen, env)["sha256"]
            flat_rounds = flat_rounds + 1 if digest == previous_hash else 0
            previous_hash = digest
            if flat_rounds >= 2:
                receipt["stop_reason"] = "no_progress"
                break
            if receipt["rounds"] - 1 >= max_continuations:
                receipt["stop_reason"] = "max_continuations"
                break
            outbound_text = codex_task.CONTINUATION_PROMPT.decode()
        _verify_guard_integrity(guard_state)
        _restore_worktree_guards(gen, guard_state)
        guard_state = None

        if manifest is not None:
            claude_task._worktree_checkpoint(
                gen, pinned_git_dir, base_sha, "generation_worktree_before_patch",
                source_checks, env, marker_bytes=marker,
            )
        elif (gen / ".git").read_bytes() != marker:
            raise TaskError("Gemini altered git metadata")

        # The whole worktree is checked, but the receipt lists the paths of the
        # patch it comes with: a cut-off round's own edits are not in it.
        receipt["modified_paths"] = _verify_modified_paths(gen, gate_log, gate_nonce, env)
        if timed_out_patch is not None:
            receipt["modified_paths"] = previous_paths
            # The cut-off round's leftovers go with the worktree too, so name them.
            # The saved patch's own index knows which files are in that patch.
            late = claude_task._leftovers(gen, snapshot_env)
            left_out = codex_task._ignored_artifact_paths(
                list(dict.fromkeys(previous_ignored + late)), env, redact=_redact_output)
            if left_out:
                receipt["ignored_artifact_paths"] = left_out
        patch = _redact_output(timed_out_patch if timed_out_patch is not None else claude_task._patch(gen, base_sha, env, receipt, _redact_output), env)
        if patch and gate_count == 0:
            raise TaskError("Gemini PreToolUse gate recorded zero invocations for edited worktree")
        pp = job / "changes.patch"
        pp.write_bytes(patch)
        os.chmod(pp, 0o600)

        claude_task._remove(repo, gen, env, cleanup_timeout, git_dir=pinned_git_dir if manifest is not None else None)
        if manifest is not None:
            claude_task._source_checkpoint(job_source, manifest, "before_verification_worktree", source_checks)
            claude_task._add_pinned_worktree(pinned_git_dir, fresh, base_sha, env)
        else:
            claude_task._git(repo, "worktree", "add", "--detach", str(fresh), base_sha, timeout=120, env=env)
        fresh_marker = (fresh / ".git").read_bytes()
        applied_res = claude_task._run(
            claude_task._git_argv("apply", "--binary", "--whitespace=nowarn", str(pp)),
            cwd=fresh, env=env, timeout=60,
        )
        if applied_res.returncode:
            raise TaskError("exact patch did not apply to fresh worktree")
        try:
            applied = claude_task._patch(fresh, base_sha, env)
        except NoPatchError:
            raise TaskError("fresh patch differs from generated patch") from None
        if hashlib.sha256(applied).digest() != hashlib.sha256(patch).digest():
            raise TaskError("fresh patch differs from generated patch")

        verification_env = verify_policy.verification_env()
        evidence = []
        capability_skips: dict[str, int] = {}
        for idx, cmd in enumerate(checks, 1):
            scratch = job / f"verify-{idx}-scratch"
            extra = (str(repo),) if manifest is not None else ()
            v = claude_task._sandboxed(
                cmd, fresh, scratch, verification_env, verify_timeout, backend, extra_canaries=extra,
            )
            outlog = job / f"verify-{idx}.stdout"
            errlog = job / f"verify-{idx}.stderr"
            outlog.write_bytes(v.stdout)
            errlog.write_bytes(v.stderr)
            os.chmod(outlog, 0o600)
            os.chmod(errlog, 0o600)
            skipped = claude_task.verification_diagnostics.skip_counts(
                scratch / claude_task.verification_diagnostics.SKIP_RECORD_NAME,
            )
            for reason, count in skipped.items():
                capability_skips[reason] = capability_skips.get(reason, 0) + count
            evidence.append({
                "argv": cmd,
                "returncode": v.returncode,
                "sandbox": v.sandbox_backend,
                "sandbox_profile_sha256": v.sandbox_profile_sha256,
                "duration_seconds": v.duration_seconds,
                "stdout_sha256": hashlib.sha256(v.stdout).hexdigest(),
                "stderr_sha256": hashlib.sha256(v.stderr).hexdigest(),
                "capability_skips": skipped,
            })

        if manifest is not None:
            claude_task._worktree_checkpoint(
                fresh, pinned_git_dir, base_sha, "verification_worktree_after_verification",
                source_checks, env, marker_bytes=fresh_marker,
            )
            claude_task._source_checkpoint(job_source, manifest, "after_verification", source_checks)
        if hashlib.sha256(pp.read_bytes()).digest() != hashlib.sha256(patch).digest():
            raise TaskError("delivered patch changed during verification")

        receipt.update(
            status="verification_passed_pending_integrity"
            if all(item["returncode"] == 0 for item in evidence)
            else "verification_failed_pending_integrity",
            generated_patch_sha256=hashlib.sha256(patch).hexdigest(),
            applied_patch_sha256=hashlib.sha256(applied).hexdigest(),
            patch_sha256=hashlib.sha256(patch).hexdigest(),
            patch_bytes=len(patch),
            verification=evidence,
            verification_capability_skips=capability_skips,
            fresh_worktree_patch_match=True,
            finished_at=time.time(),
        )
    except Exception as exc:  # noqa: BLE001
        pending_exc = exc
        detail = str(exc) if isinstance(exc, TaskError) else None
        receipt.update(
            status="failed_pending_integrity",
            error=type(exc).__name__,
            error_detail=detail,
            finished_at=time.time(),
        )
    finally:
        if guard_state and gen.exists():
            try:
                _restore_worktree_guards(gen, guard_state)
            except Exception as exc:  # noqa: BLE001
                receipt["guard_restore_error"] = type(exc).__name__
        cleanup_errors: list[str] = []
        try:
            generation_removed = bool(claude_task._remove(
                repo, gen, env, cleanup_timeout, git_dir=pinned_git_dir if manifest is not None else None,
            ))
        except Exception as exc:  # noqa: BLE001
            generation_removed = False
            cleanup_errors.append(f"gen:{type(exc).__name__}")
        try:
            verification_removed = bool(claude_task._remove(
                repo, fresh, env, cleanup_timeout, git_dir=pinned_git_dir if manifest is not None else None,
            ))
        except Exception as exc:  # noqa: BLE001
            verification_removed = False
            cleanup_errors.append(f"fresh:{type(exc).__name__}")
        cleanup_ok = generation_removed and verification_removed
        receipt["cleanup"] = {
            "generation_worktree": str(gen),
            "generation_removed": generation_removed,
            "verification_worktree": str(fresh),
            "verification_removed": verification_removed,
            **({"errors": cleanup_errors} if cleanup_errors else {}),
        }

    if manifest is not None:
        reasons = claude_task._source_reasons(job_source, manifest)
        source_checks.append({"checkpoint": "after_cleanup", "reasons": reasons})
        source_reasons: list[str] = []
        for check in source_checks:
            for reason in check["reasons"]:
                if reason not in source_reasons:
                    source_reasons.append(reason)
        source_match = not source_reasons
        receipt["source_integrity_reasons"] = source_reasons
    else:
        try:
            source_after = claude_task._source_state(repo, env)
            source_match = source_after == source_before
            receipt["source_after"] = source_after
            if not source_match:
                receipt["source_integrity_reasons"] = claude_task._source_integrity_reasons(
                    source_before, source_after,
                )
        except Exception:  # noqa: BLE001
            source_match = False
            receipt["source_integrity_reasons"] = ["source_snapshot_unavailable"]
    receipt["source_integrity_match"] = source_match

    if not cleanup_ok:
        receipt.update(status="failed", error="WorktreeCleanupError", finished_at=time.time())
    elif not source_match:
        if pending_exc is not None:
            receipt["prior_harness_failure"] = {
                key: receipt[key] for key in ("error", "error_detail") if key in receipt
            }
        receipt.update(status="failed", error="SourceIntegrityError", finished_at=time.time())
    elif isinstance(pending_exc, NoPatchError):
        receipt.update(status="no_patch", error=type(pending_exc).__name__, finished_at=time.time())
    elif pending_exc is not None:
        receipt.update(status="failed", error=type(pending_exc).__name__, finished_at=time.time())
    elif receipt["status"] == "verification_passed_pending_integrity":
        receipt["status"] = "complete"
    elif receipt["status"] == "verification_failed_pending_integrity":
        receipt["status"] = "verification_failed"

    claude_task._atomic_json(job / "receipt.json", receipt)
    if not cleanup_ok:
        raise TaskError("disposable worktree cleanup failed")
    if not source_match:
        raise TaskError("source repository integrity changed: " + ",".join(receipt["source_integrity_reasons"]))
    if pending_exc is not None and not isinstance(pending_exc, NoPatchError):
        raise pending_exc
    result = {**receipt, "job_dir": str(job)}
    if receipt["status"] != "no_patch":
        result["patch"] = str(job / "changes.patch")
    return result


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("brief", type=Path)
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--job-source", type=Path, default=None)
    p.add_argument("--task-root", type=Path, default=DEFAULT_TASK_ROOT)
    p.add_argument("--gemini-bin", type=Path, default=Path(shutil.which("agy") or "agy"))
    p.add_argument(
        "--classification",
        required=True,
        choices=sorted(ALLOWED_CLASSIFICATIONS | {"client_derived"}),
    )
    p.add_argument("--client-derived-routes", action="append", default=[], choices=["execution"])
    p.add_argument("--exception-id", default=None, dest="exception_id", type=claude_task._exception_id)
    p.add_argument("--model", default="default")
    p.add_argument("--effort", default="medium", choices=sorted(VALID_EFFORTS))
    p.add_argument("--base", default="HEAD")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--verify-timeout", type=int, default=300)
    p.add_argument("--cleanup-timeout", type=int, default=60)
    p.add_argument("--verification-default", default="explicit")
    p.add_argument("--max-continuations", type=int, default=6)
    p.add_argument("--resume-session-id", default=None)
    p.add_argument("--resume-binding-json", default=None, help=argparse.SUPPRESS)
    p.add_argument("--allowed-account-domain", action="append", default=[], dest="allowed_account_domains")
    p.add_argument("--verify-json", action="append", default=[])
    a = p.parse_args(argv)
    if delegation.is_windows():
        print(json.dumps({"ok": False, "error": "TaskError",
                          "error_detail": delegation.BUILD_UNAVAILABLE_ON_WINDOWS}, sort_keys=True))
        return 1
    try:
        binding_json = vars(a).pop("resume_binding_json")
        if binding_json is not None:
            binding = json.loads(binding_json)
            if (not isinstance(binding, dict) or not a.resume_session_id
                    or binding.get("session_id") != a.resume_session_id
                    or binding.get("source") not in ("parent_job_id", "session_registry")):
                raise TaskError("resume_session_mismatch")
            a.resume_binding = binding
        checks = [json.loads(item) for item in a.verify_json]
        del a.verify_json
        result = run_task(**vars(a), verify_argv=checks)
    except (OSError, ValueError, TaskError, subprocess.SubprocessError) as exc:
        failure: dict[str, object] = {"ok": False, "error": type(exc).__name__}
        if isinstance(exc, TaskError):
            failure["error_detail"] = str(exc)
        if isinstance(exc, claude_task.ModelUnavailable):
            failure["model_rejection"] = exc.model_rejection
        print(json.dumps(failure, sort_keys=True))
        return 1
    ok = result.get("status") == "complete"
    print(json.dumps({"ok": ok, **result}, sort_keys=True))
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
