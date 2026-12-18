"""Gemini consultation backend: `agy --sandbox --no-server --disable-slash-commands --output-format stream-json`.

Verified against agy 1.6.0. Key properties of the headless CLI that drive
this backend:

1. Passing `--output-format stream-json` emits one JSON object per line (`init`,
   `step_update`, `result`), plus optional plain `AGY_ERROR: ...` diagnostics.
2. In agy 1.6.0, write/shell/read tools are auto-denied headless (producing an
   empty response with exit 0), while `search_web`, `invoke_subagent`,
   `schedule`, and `send_message` are NOT gated by `--settings` or `--mode`.
   To enforce consultation-only behaviour, stdout is inspected line-by-line as
   it arrives: the moment ANY tool-call event appears (`step_type == "tool"`,
   `tool_name`, `tool_info`, or unknown non-response step/tool event), the
   entire peer process group is killed immediately and the job fails closed
   with `PEER_TOOL_USE_REFUSED` (deterministic, never retried).
3. `-p <prompt>` requires the prompt as an argument (stdin is closed with empty
   string), and `--conversation <id>` resumes an existing session whose
   `conversation_id` is echoed in `init`, `step_update`, and `result`.
4. Runs in a fresh empty per-attempt workspace directory with scrubbed env,
   `AGENT_BRIDGE_DEPTH=1`, and paid/API-key/Vertex/ADC variables stripped.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any

from .. import preflight, runner, store
from ..config import Config
from ..errors import ErrorCategory
from .base import PeerOutcome, auth_failure_reason

PEER = "gemini"

BANNED_GEMINI_ENV_KEYS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "AGY_ADC_AUTH",
)

#: The only top-level stream-json events agy 1.6.0 emits for a plain answer.
KNOWN_EVENTS = frozenset({"init", "step_update", "result"})

SAFE_STEP_TYPES = frozenset({
    "user_input",
    "system_message",
    "agent_response",
    "finish",
    "thought",
    "thinking",
})


def _executable(cfg: Config) -> str:
    return preflight.resolve_executable(cfg, PEER) or "agy"


def _scrub_gemini_env(cfg: Config) -> dict[str, str]:
    env = runner.scrubbed_env(cfg.peer_extra_env(PEER))
    env["AGENT_BRIDGE_DEPTH"] = "1"
    for banned in BANNED_GEMINI_ENV_KEYS:
        env.pop(banned, None)
    return env


def build_argv(
    cfg: Config,
    *,
    prompt: str,
    schema_file: str,
    conversation_id: str | None,
    resume: bool,
    timeout_seconds: float,
) -> list[str]:
    spec = cfg.peer(PEER)
    timeout_s = max(1, int(math.ceil(max(1.0, float(timeout_seconds)))))
    argv: list[str] = [
        _executable(cfg),
        "--sandbox",
        "--no-server",
        "--disable-slash-commands",
        "--output-format", "stream-json",
        "--json-schema", schema_file,
        "--print-timeout", f"{timeout_s}s",
    ]
    if spec.get("model"):
        argv += ["--model", str(spec["model"])]
    effort = cfg.peer_reasoning_effort(PEER)
    if effort:
        argv += ["--effort", effort]
    if resume and conversation_id:
        argv += ["--conversation", conversation_id]
    argv += ["-p", prompt]
    return argv


def detect_tool_call_line(raw_line: bytes) -> dict[str, str] | None:
    """Inspect a single stdout line from `agy --output-format stream-json`.

    Returns a short closed-shape descriptor dict when the event attempts to use
    any tool (triggering immediate process-group termination), or None when safe.
    """
    text = raw_line.decode("utf-8", "replace").strip()
    if not text or not text.startswith("{"):
        return None
    try:
        event = json.loads(text)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None

    ev_type = event.get("event")
    if ev_type not in KNOWN_EVENTS:
        # Fail closed: an event shape this backend was not verified against
        # (a newer agy, a subagent or timer update) is treated as tool use.
        return {
            "reason": "unknown_event",
            "event": str(ev_type)[:64],
            "tool_name": "unknown",
        }
    if isinstance(ev_type, str) and "tool" in ev_type.lower():
        raw_name = event.get("tool_name") or event.get("name")
        return {
            "reason": "tool_event",
            "event": ev_type[:64],
            "tool_name": str(raw_name)[:64] if isinstance(raw_name, str) else "unknown",
        }

    su = event.get("step_update")
    if isinstance(su, dict):
        step_type = str(su.get("step_type") or "")
        if "tool_name" in su or "tool_info" in su or (step_type and step_type not in SAFE_STEP_TYPES):
            info = su.get("tool_info")
            raw_name = su.get("tool_name") or (info.get("name") if isinstance(info, dict) else None)
            return {
                "reason": "tool_step",
                "step_type": step_type[:64] or "unknown",
                "tool_name": str(raw_name)[:64] if isinstance(raw_name, str) else "unknown",
            }
    return None


def _parse_stream_json(stdout: bytes) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    agy_errors: list[str] = []
    observed_ids: list[str] = []
    init_event: dict[str, Any] | None = None
    result_event: dict[str, Any] | None = None
    tool_events: list[dict[str, str]] = []

    for raw_line in stdout.splitlines():
        tool = detect_tool_call_line(raw_line)
        if tool:
            tool_events.append(tool)
        text = raw_line.decode("utf-8", "replace").strip()
        if not text:
            continue
        if text.startswith("AGY_ERROR"):
            agy_errors.append(text[:400])
            continue
        if not text.startswith("{"):
            continue
        try:
            event = json.loads(text)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)

        cid = event.get("conversation_id")
        if isinstance(cid, str) and cid and cid not in observed_ids:
            observed_ids.append(cid)

        ev_name = event.get("event")
        if ev_name == "init":
            init_event = event
        elif ev_name == "result" and isinstance(event.get("result"), dict):
            result_event = event["result"]
            rcid = result_event.get("conversation_id")
            if isinstance(rcid, str) and rcid and rcid not in observed_ids:
                observed_ids.append(rcid)
        elif ev_name == "step_update" and isinstance(event.get("step_update"), dict):
            scid = event["step_update"].get("conversation_id")
            if isinstance(scid, str) and scid and scid not in observed_ids:
                observed_ids.append(scid)

    return {
        "events": events,
        "agy_errors": agy_errors,
        "observed_ids": observed_ids,
        "init": init_event,
        "result": result_event,
        "tool_events": tool_events,
    }


def run_consultation(
    cfg: Config,
    *,
    prompt: str,
    schema_file: str,
    conversation_id: str | None,
    resume: bool,
    workspace: str,
    attempt_dir: str,
    deadline: float | None = None,
    research: bool = False,
) -> PeerOutcome:
    spec = cfg.peer(PEER)
    peer_workspace = store.secure_mkdir(os.path.join(attempt_dir, "workspace"))
    preflight.assert_workspace_clean(
        peer_workspace, record_to=cfg.state("last-contamination.json"), peer=PEER,
    )
    preflight.assert_workspace_empty(peer_workspace)

    configured_timeout = float(spec.get("timeout_seconds", 300))
    argv = build_argv(
        cfg,
        prompt=prompt,
        schema_file=schema_file,
        conversation_id=conversation_id if resume else None,
        resume=resume,
        timeout_seconds=configured_timeout,
    )
    env = _scrub_gemini_env(cfg)
    env = runner.env_with_script_runtime(argv[0], env)
    preflight.assert_peer_mcp_disabled(PEER, argv, env)

    result = runner.run(
        argv,
        cwd=peer_workspace,
        env=env,
        stdin_data="",
        timeout=configured_timeout,
        deadline=deadline,
        grace=float(spec.get("grace_seconds", 5)),
        stdout_cap=cfg.limit("peer_stdout_max_bytes"),
        stderr_cap=cfg.limit("peer_stderr_capture_max_bytes"),
        pgid_file=os.path.join(attempt_dir, "peer.pgid"),
        abort_on_stdout_line=detect_tool_call_line,
    )

    outcome = PeerOutcome(
        category=ErrorCategory.OK,
        argv=argv,
        returncode=result.returncode,
        duration_seconds=result.duration_seconds,
        elapsed_stages=result.elapsed_stages,
        timed_out=result.timed_out,
        group_kill=result.group_kill,
        raw_stdout=result.stdout,
        raw_stderr=result.stderr,
        notes={
            "credential_context": runner.credential_context(env),
            "mcp_disabled_verified": True,
            "peer_workspace": peer_workspace,
            "research_requested": bool(research),
        },
    )

    if result.aborted:
        outcome.category = ErrorCategory.PEER_TOOL_USE_REFUSED
        if isinstance(result.abort_detail, dict):
            outcome.notes["tool_use_refused"] = result.abort_detail
        return outcome
    if result.spawn_failed:
        outcome.category = ErrorCategory.PEER_SPAWN_FAILURE
        return outcome
    if result.timed_out:
        outcome.category = ErrorCategory.PEER_TIMEOUT
        return outcome
    if result.cap_exceeded or len(result.stdout) >= cfg.limit("peer_stdout_max_bytes"):
        outcome.category = ErrorCategory.PEER_OUTPUT_TOO_LARGE
        return outcome
    if result.descendant_held_pipes:
        outcome.category = ErrorCategory.PEER_OUTPUT_INCOMPLETE
        return outcome

    parsed = _parse_stream_json(result.stdout)
    if parsed["tool_events"]:
        outcome.category = ErrorCategory.PEER_TOOL_USE_REFUSED
        outcome.notes["tool_use_refused"] = parsed["tool_events"][0]
        return outcome

    observed_ids: list[str] = parsed["observed_ids"]
    res_obj: dict[str, Any] | None = parsed["result"]
    returned_cid = (
        res_obj.get("conversation_id")
        if isinstance(res_obj, dict) and isinstance(res_obj.get("conversation_id"), str)
        else (observed_ids[0] if observed_ids else None)
    )
    migrated = bool(
        (len(observed_ids) > 1)
        or (resume and conversation_id and returned_cid and returned_cid != conversation_id)
    )
    outcome.peer_session_id = conversation_id if (resume and conversation_id) else returned_cid

    usage = res_obj.get("usage") if isinstance(res_obj, dict) and isinstance(res_obj.get("usage"), dict) else None
    outcome.notes.update({
        "descendant_held_pipes": result.descendant_held_pipes,
        "requested_model": spec.get("model"),
        "requested_reasoning_effort": cfg.peer_reasoning_effort(PEER),
        "event_count": len(parsed["events"]),
        "agy_error_count": len(parsed["agy_errors"]),
        "result_status": res_obj.get("status") if isinstance(res_obj, dict) else None,
        "num_turns": res_obj.get("num_turns") if isinstance(res_obj, dict) else None,
        "resumed": bool(resume),
        "requested_conversation_id": conversation_id if resume else None,
        "returned_conversation_id": returned_cid,
        "observed_conversation_ids": observed_ids,
        "session_id_honoured": (
            bool(returned_cid) if not resume else (returned_cid == conversation_id and not migrated)
        ),
        "session_migrated": migrated,
        "token_usage": {
            "aggregation": "per_event_as_reported",
            "usage_present": usage is not None,
            "usage": usage,
        },
    })

    if parsed["agy_errors"] or result.returncode not in (0, None):
        diag_text = (result.stdout + b"\n" + result.stderr).decode("utf-8", "replace").lower()
        reason = auth_failure_reason(result.stdout, result.stderr, *parsed["agy_errors"])
        if reason:
            outcome.notes.update(auth_failure_reason=reason, auth_failure_source="failed_process_diagnostics")
            outcome.category = ErrorCategory.PEER_AUTH_FAILURE
        elif result.returncode == 3 and "timeout" in diag_text:
            outcome.category = ErrorCategory.PEER_TIMEOUT
        else:
            outcome.category = ErrorCategory.PEER_NONZERO_EXIT
        return outcome

    if not isinstance(res_obj, dict):
        outcome.category = ErrorCategory.PEER_OUTPUT_MALFORMED
        return outcome

    status_val = res_obj.get("status")
    if status_val != "SUCCESS":
        if isinstance(status_val, str) and "TIMEOUT" in status_val.upper():
            outcome.category = ErrorCategory.PEER_TIMEOUT
            return outcome
        reason = auth_failure_reason(str(res_obj.get("response") or ""), result.stderr)
        if reason:
            outcome.notes.update(auth_failure_reason=reason, auth_failure_source="error_result_event")
            outcome.category = ErrorCategory.PEER_AUTH_FAILURE
        else:
            outcome.category = ErrorCategory.PEER_NONZERO_EXIT
        return outcome

    if migrated:
        outcome.category = ErrorCategory.PEER_SESSION_MIGRATED
        return outcome
    if not returned_cid or not outcome.peer_session_id:
        outcome.category = ErrorCategory.PEER_SESSION_ID_MISSING
        return outcome

    response_text = res_obj.get("response")
    structured = res_obj.get("structured_output")
    if not isinstance(response_text, str) or not response_text.strip():
        outcome.category = ErrorCategory.PEER_OUTPUT_MALFORMED
        return outcome
    if not isinstance(structured, dict) or not structured:
        outcome.category = ErrorCategory.PEER_OUTPUT_MALFORMED
        return outcome

    outcome.payload = structured
    outcome.extraction_path = "stream_json.structured_output"
    return outcome
