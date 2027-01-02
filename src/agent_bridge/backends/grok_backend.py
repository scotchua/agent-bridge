"""Ask Grok Build for one headless answer with tools disabled."""
from __future__ import annotations

import json
import os
import re
import stat
import tomllib
from pathlib import Path

from .. import runner, store
from ..errors import BrokerError, ErrorCategory
from . import answer_only

PEER = "grok"
MCP_TOOLS = "search_tool,use_tool"


def _profile(cfg, executable):
    env = runner.answer_peer_env(cfg, PEER, executable)
    return Path(env.get("GROK_HOME") or Path.home() / ".grok")


def _has_sign_in(cfg, executable):
    try:
        cached = (_profile(cfg, executable) / "auth.json").stat()
        return stat.S_ISREG(cached.st_mode) and cached.st_size > 2
    except FileNotFoundError:
        return False


def _uses_other_auth(settings):
    if isinstance(settings, dict):
        auth_keys = {"api_key", "env_key", "authorization", "x_api_key", "auth_provider_command", "auth_provider"}
        return any((key.lower().replace("-", "_") in auth_keys and value)
                   or (key == "preferred_method" and value == "api_key")
                   or _uses_other_auth(value) for key, value in settings.items())
    return isinstance(settings, list) and any(_uses_other_auth(item) for item in settings)


def require_plan(cfg, executable):
    if not _has_sign_in(cfg, executable):
        raise BrokerError(ErrorCategory.PEER_AUTH_FAILURE)
    home = _profile(cfg, executable)
    system = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "grok" if os.name == "nt" else Path("/etc/grok")
    for folder, files in ((home, ("config.toml", "managed_config.toml", "requirements.toml")),
                          (system, ("managed_config.toml", "requirements.toml"))):
        for name in files:
            try:
                with open(folder / name, "rb", opener=lambda path, flags: os.open(
                        path, flags | getattr(os, "O_NONBLOCK", 0))) as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        raise BrokerError(ErrorCategory.GROK_API_KEY_CONFIGURED)
                    settings = tomllib.load(handle)
                if _uses_other_auth(settings):
                    raise BrokerError(ErrorCategory.GROK_API_KEY_CONFIGURED)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError):
                raise BrokerError(ErrorCategory.GROK_API_KEY_CONFIGURED) from None


def run_consultation(cfg, *, executable, prompt, session_id, workspace, attempt_dir, deadline,
                     client_content, route=None):
    if client_content:
        answer_only.require_client_choice(PEER)
    require_plan(cfg, executable)
    # Both MCP tools need explicit removal even with a built-in allowlist.
    # A nonempty allowlist also avoids the CLI's default tool selection.
    prompt_file = os.path.join(attempt_dir, "question.txt")
    argv = [executable, "--prompt-file", os.path.relpath(prompt_file, workspace),
            "--output-format", "json", "--max-turns", "1", "--tools", MCP_TOOLS,
            "--disallowed-tools", MCP_TOOLS + ",Agent", "--deny", "MCPTool",
            "--no-subagents", "--no-plan", "--disable-web-search", "--no-auto-update"]
    # The same tool restrictions apply on Windows, where the CLI has no sandbox flag.
    if os.name != "nt":
        argv += ["--sandbox", "read-only"]
    model = cfg.peer(PEER).get("model")
    if model:
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}", model):
            raise BrokerError(ErrorCategory.PEER_MODEL_UNAVAILABLE)
        argv += ["--model", model]
    argv += answer_only.resume_args(session_id)

    store.atomic_write_bytes(prompt_file, prompt.encode("utf-8"))
    try:
        outcome = answer_only.run(cfg, PEER, argv, workspace=workspace, attempt_dir=attempt_dir,
                                  deadline=deadline)
    finally:
        os.unlink(prompt_file)
    if outcome.category is not ErrorCategory.OK:
        return outcome
    diagnostics = outcome.raw_stderr.decode("utf-8", "replace").splitlines()
    if any(re.search(r"ignored|ignoring|unsupported|unrecognized|not supported", line, re.I)
           and re.search(r"tools|sandbox|deny|subagents|web-search", line, re.I)
           for line in diagnostics):
        outcome.category = ErrorCategory.PEER_CLI_UNSUPPORTED
        return outcome
    try:
        answer = json.loads(outcome.raw_stdout)
    except (ValueError, RecursionError):
        answer = None
    if isinstance(answer, dict) and answer.get("type") == "error":
        category = answer_only.diagnostic_category(outcome.raw_stdout.decode("utf-8", "replace"))
        outcome.category = (ErrorCategory.PEER_CLI_UNSUPPORTED
                            if category is ErrorCategory.PEER_NONZERO_EXIT else category)
    elif (not isinstance(answer, dict) or answer.get("stopReason") not in ("end_turn", "stop_sequence")
            or not isinstance(answer.get("text"), str) or re.search(r"[\ud800-\udfff]", answer["text"])
            or not isinstance(answer.get("sessionId"), str)
            or not answer_only.SESSION_ID.fullmatch(answer["sessionId"])):
        outcome.category = ErrorCategory.PEER_CLI_UNSUPPORTED
    elif not answer["text"].strip():
        outcome.category = ErrorCategory.PEER_BLANK_ANSWER
    elif session_id is not None and answer["sessionId"] != session_id:
        outcome.category = ErrorCategory.PEER_SESSION_MIGRATED
    else:
        outcome.payload = answer["text"].strip()
        outcome.peer_session_id = answer["sessionId"]
        outcome.extraction_path = "json.text"
    return outcome
