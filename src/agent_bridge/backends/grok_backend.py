"""Ask Grok Build for one headless answer with tools disabled."""
from __future__ import annotations

import json
import os
import re

from .. import store
from ..errors import BrokerError, ErrorCategory
from . import answer_only

PEER = "grok"
MCP_TOOLS = "search_tool,use_tool"


def run_consultation(cfg, *, executable, prompt, session_id, workspace, attempt_dir, deadline,
                     client_content, route=None):
    if client_content:
        answer_only.require_client_choice(PEER)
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
    if (not isinstance(answer, dict) or answer.get("type") == "error"
            or answer.get("stopReason") not in ("end_turn", "stop_sequence")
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
