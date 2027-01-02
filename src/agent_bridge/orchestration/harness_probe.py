"""Broker-owned, non-inference readiness checks for execution harnesses.

No tool, command-line interface, or caller-supplied readiness assertion lives
here. Resolve each CLI once from the broker's execution environment and run
only version and subscription login-status commands in the lane's own store.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping

from .. import claude_token, config, runner
from ..execution import claude_config, claude_task, codex_task

PROBE_TIMEOUT_SECONDS = 4.0
PROBE_OUTPUT_BYTES = 16 * 1024


class HarnessReadinessProbe:
    def __init__(self, executables: Mapping[str, Path], *, home: Path,
                 env: Mapping[str, str], claude_config_dir: Path | None,
                 codex_home: Path | None = None,
                 run: Callable = runner.run,
                 monotonic: Callable[[], float] = time.monotonic):
        self.executables = dict(executables)
        self.home = home
        # Match the harness's stripped environment: no inherited API keys,
        # plugins, config selectors, or caller-provided CLI arguments.
        self.env = {key: env[key] for key in
                    ("PATH", "USER", "LOGNAME", "SYSTEMROOT", "COMSPEC", "PATHEXT")
                    if key in env}
        self.env.update(HOME=str(home), LANG="C.UTF-8")
        self.claude_config_dir = claude_config_dir
        self.codex_home = codex_home or codex_task.configured_codex_home(None, home=home)
        self.run = run
        self.monotonic = monotonic

    @classmethod
    def for_config(cls, cfg):
        # Only POSIX has an executor, so nothing is ready anywhere else.
        executables = {}
        if os.name == "posix":
            for provider in ("claude", "codex", "gemini", "aider"):
                if provider == "aider":
                    binary = shutil.which("aider")
                    if binary:
                        executables[provider] = Path(binary).resolve()
                    continue
                if provider == "gemini":
                    configured_harness = getattr(cfg, "gemini_task_executable", None)
                    configured_bin = getattr(cfg, "gemini_executable", None)
                    if configured_harness is None and configured_bin is None:
                        continue
                    harness = configured_harness or (
                        Path(__file__).resolve().parents[1] / "execution" / "gemini_task.py"
                    )
                    if configured_bin is None:
                        which_agy = shutil.which("agy")
                        configured_bin = Path(which_agy) if which_agy else None
                    if (cfg.python_executable and cfg.python_executable.is_file()
                            and os.access(cfg.python_executable, os.X_OK)
                            and harness and harness.is_file()
                            and configured_bin and configured_bin.is_file()):
                        executables["gemini"] = configured_bin.resolve()
                    continue
                harness = getattr(cfg, f"{provider}_task_executable")
                if (cfg.python_executable and cfg.python_executable.is_file()
                        and os.access(cfg.python_executable, os.X_OK)
                        and harness and harness.is_file()):
                    resolved = shutil.which(provider)
                    if resolved:
                        executables[provider] = Path(resolved).resolve()
        home = Path.home()
        try:
            codex = config.load().peer("codex")
            codex_home = codex_task.configured_codex_home(codex.get("codex_home"), home=home)
        except (OSError, ValueError, TypeError):
            executables.pop("codex", None)
            codex_home = None
        return cls(executables, home=home, env=os.environ, claude_config_dir=cfg.claude_config_dir,
                   codex_home=codex_home)

    def __call__(self, provider: str) -> bool:
        binary = self.executables.get(provider)
        if (binary is None or not binary.is_absolute() or not binary.is_file()
                or not os.access(binary, os.X_OK)):
            return False
        if provider == "aider":
            # No inference or credential read here. The lane checks Keychain and
            # the regional guardrail immediately before each generation.
            import platform
            return platform.system() == "Darwin"
        env = dict(self.env)
        if provider == "codex":
            directory = self.codex_home
            env["CODEX_HOME"] = str(directory)
            auth = ["login", "status"]
        elif provider == "claude":
            directory = self.claude_config_dir
            if not claude_config.is_ready(directory, home=self.home):
                return False
            env["CLAUDE_CONFIG_DIR"] = str(directory)
            env.update(claude_token.child_auth_env())
            auth = ["--safe-mode", "--setting-sources", "", "auth", "status", "--json"]
        elif provider == "gemini":
            directory = self.home
            from ..execution import gemini_task
            env = gemini_task._env()
            if "PATH" in self.env:
                env["PATH"] = self.env["PATH"]
            if "HOME" in self.env:
                env["HOME"] = self.env["HOME"]
            auth = ["login", "--status"]
        else:
            return False
        if directory is None or not directory.is_dir():
            return False
        deadline = self.monotonic() + PROBE_TIMEOUT_SECONDS
        try:
            for arguments in (["--version"], auth):
                remaining = deadline - self.monotonic()
                if remaining <= 0:
                    return False
                result = self.run(
                    [str(binary), *arguments], cwd=str(directory), env=env,
                    stdin_data="", timeout=remaining, deadline=deadline, grace=0,
                    stdout_cap=PROBE_OUTPUT_BYTES, stderr_cap=PROBE_OUTPUT_BYTES)
                if (result.returncode != 0 or result.spawn_failed or result.timed_out
                        or result.cap_exceeded or result.descendant_held_pipes):
                    return False
                if not (result.stdout + result.stderr).strip():
                    return False
            if provider == "codex":
                text = (result.stdout + result.stderr).decode("utf-8", "replace").lower()
                return ("logged in using chatgpt" in text
                        and "not logged in" not in text and "no credentials" not in text)
            if provider == "gemini":
                text = (result.stdout + result.stderr).decode("utf-8", "replace")
                low = text.lower()
                from ..execution import gemini_task
                return (
                    bool(gemini_task._SIGNED_IN_RE.search(text))
                    and not any(bad in low for bad in (
                        "not authenticated", "not logged in", "not signed in", "api key", "vertex",
                    ))
                )
            status = json.loads(result.stdout)
            return (isinstance(status, dict) and status.get("loggedIn") is True
                    and claude_task.subscription_auth(status, setup_token=bool(env.get("CLAUDE_CODE_OAUTH_TOKEN"))))
        except (OSError, TimeoutError, ValueError, subprocess.SubprocessError):
            return False
