"""Process and settings helpers for peers that return plain answers."""
from __future__ import annotations

import os
import re

from .. import operator_settings, runner
from ..errors import BrokerError, ErrorCategory
from .base import PeerOutcome, looks_like_auth_failure

# Without this, a model used to having tools answers with a pretend tool call.
NO_TOOLS_NOTE = ("You have no tools in this chat, so nothing you try to run will work. "
                 "Answer directly in plain text.\n\n")
SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")


def require_client_choice(peer):
    choice = operator_settings.peer_client_choice(peer)
    allowed = (isinstance(choice, dict) and choice.get("allow") is True
               if peer == "hermes" else choice is True)
    if not allowed:
        raise BrokerError(ErrorCategory.PEER_CLIENT_CHOICE_REQUIRED)
    return choice


def resume_args(session_id):
    if session_id is None:
        return []
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        raise BrokerError(ErrorCategory.PEER_SESSION_ID_MISSING)
    return ["--resume", session_id]


def failure_category(result):
    if result.timed_out:
        return ErrorCategory.PEER_TIMEOUT
    if result.spawn_failed:
        return ErrorCategory.PEER_SPAWN_FAILURE
    if result.cap_exceeded:
        return ErrorCategory.PEER_OUTPUT_TOO_LARGE
    if result.descendant_held_pipes:
        return ErrorCategory.PEER_OUTPUT_INCOMPLETE
    if result.returncode == 0:
        return ErrorCategory.OK

    return diagnostic_category((result.stdout + b"\n" + result.stderr).decode("utf-8", "replace"))


def diagnostic_category(text):
    text = text.lower()
    if any(marker in text for marker in ("unrecognized argument", "unexpected argument",
                                         "unknown option", "unknown flag", "unknown argument", "invalid choice")):
        return ErrorCategory.PEER_CLI_UNSUPPORTED
    if (looks_like_auth_failure(text)
            or re.search(r"\b401\b|sign in|not signed in|grok login|authentication required|authentication failed|no api key", text)):
        return ErrorCategory.PEER_AUTH_FAILURE
    if ("model" in text and any(marker in text for marker in
            ("not found", "does not exist", "unknown model", "invalid model", "model_not_found"))):
        return ErrorCategory.PEER_MODEL_UNAVAILABLE
    if re.search(r"\b402\b|quota|usage limit|plan limit|plan (?:used up|exhausted)|allowance|out of credits|insufficient credits", text):
        return ErrorCategory.PEER_PLAN_USED_UP
    if re.search(r"\b429\b|rate.limit|too many requests", text):
        return ErrorCategory.PEER_TEMPORARILY_LIMITED
    if re.search(r"timed out|timeout|run budget|deadline exceeded", text):
        return ErrorCategory.PEER_TIMEOUT
    return ErrorCategory.PEER_NONZERO_EXIT


def run(cfg, peer, argv, *, workspace, attempt_dir, deadline, stdin_data="", probe=False):
    if os.name == "nt" and argv[0].lower().endswith((".cmd", ".bat")):
        # Windows can route a batch launcher through cmd even with shell=False.
        if any(re.search(r'[%!&|^<>"\r\n]', arg) for arg in argv):
            raise BrokerError(ErrorCategory.PEER_CLI_UNSUPPORTED)
    result = runner.run(
        argv, cwd=workspace, env=runner.answer_peer_env(cfg, peer, argv[0]),
        stdin_data=stdin_data, deadline=deadline,
        timeout=min(20, cfg.request_timeout(peer)) if probe else cfg.request_timeout(peer),
        grace=0.1 if probe else float(cfg.peer(peer).get("grace_seconds", 5)),
        stdout_cap=200000 if probe else cfg.limit("peer_stdout_max_bytes"),
        stderr_cap=10000 if probe else cfg.limit("peer_stderr_capture_max_bytes"),
        pgid_file=os.path.join(attempt_dir, "peer.pgid"),
    )
    return PeerOutcome(
        category=failure_category(result), argv=argv, returncode=result.returncode,
        duration_seconds=result.duration_seconds, elapsed_stages=result.elapsed_stages,
        timed_out=result.timed_out, group_kill=result.group_kill,
        raw_stdout=result.stdout, raw_stderr=result.stderr,
    )
