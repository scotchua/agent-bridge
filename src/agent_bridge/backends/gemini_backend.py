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
import re
import shlex
import sys
import time
from typing import Any

from ..random_id import random_hex_id
from .. import model_rejection, preflight, runner, store, token_usage
from ..config import Config, DEFAULT_PEER_TIMEOUT_SECONDS
from ..errors import BrokerError, ErrorCategory
from .base import PeerOutcome, auth_failure_reason

PEER = "gemini"


class GeminiEffortConflict(ValueError):
    """The configured model and reasoning effort cannot be combined."""


BANNED_GEMINI_ENV_KEYS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "AGY_ADC_AUTH",
)

#: Seconds left between agy's own --print-timeout and the runner's read deadline,
#: so agy's timeout result can be emitted and drained.
CLI_TIMEOUT_MARGIN_SECONDS = 3.0

#: The only top-level stream-json events agy 1.6.0 emits for a plain answer.
KNOWN_EVENTS = frozenset({"init", "step_update", "result"})

#: Review GP2-C1: the first layer of the safeguard. agy 1.6.0 reads custom
#: agents from <workspace>/.agents/agents/<name>.md, and the frontmatter tool
#: list removes every other tool declaration from the model before the turn
#: starts (measured 2026-12-18: with `tools: []`, search_web, invoke_subagent,
#: schedule, send_message and read_url_content were all unavailable, while the
#: same agent without the line ran search_web). `finish` is kept because agy
#: delivers --json-schema structured output through it; it streams as
#: step_type "finish", never as a tool step. Live check through this backend:
#: plain, search and schedule requests all returned structured answers with no
#: tool step.
#: The live stdout kill below remains as the second layer, and an init event
#: naming any other agent fails closed.
#:
#: Review GP2-C1 (round 2): the agent name is random per attempt, so no agent
#: definition anywhere else (user-level, plugin, an older workspace) can share
#: it and be loaded in its place. init.agent must echo this exact name.
AGENT_PREFIX = "agent-bridge-consult-"
AGENT_NAME_RE = re.compile(r"^agent-bridge-consult-[0-9a-f]{16}$")


def new_agent_name() -> str:
    return AGENT_PREFIX + random_hex_id(16, prefix=AGENT_PREFIX)


def agent_definition(name: str) -> str:
    if not AGENT_NAME_RE.match(name):
        raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
    return (
        "---\n"
        f"name: {name}\n"
        "description: Consultation only. Answers from its own knowledge with no tools.\n"
        "tools: [finish]\n"
        "---\n"
        "Answer the question directly from your own knowledge. Do not use tools.\n"
    )


#: agy's documented plain-text diagnostic prefix; the only non-JSON record
#: allowed on stdout (review GP2-C2, round 2).
AGY_ERROR_PREFIX = "AGY_ERROR:"


def print_timed_out(stderr: bytes) -> bool:
    """Whether agy stopped at its own ``--print-timeout``.

    agy 1.6.2 then exits 0 with a ``SUCCESS`` result holding whatever partial
    text it had, often none. Only its stderr diagnostic says the turn was cut
    off, so a caller that trusts the result would misread it.
    """
    for raw_line in stderr.splitlines():
        text = raw_line.decode("utf-8", "replace").strip()
        if not text.startswith(AGY_ERROR_PREFIX):
            continue
        try:
            detail = json.loads(text[len(AGY_ERROR_PREFIX):])
        except ValueError:
            continue
        if isinstance(detail, dict) and detail.get("reason") == "print_timeout":
            return True
    return False


SAFE_STEP_TYPES = frozenset({
    "user_input",
    "system_message",
    "agent_response",
    "finish",
    "thought",
    "thinking",
})


def _executable(cfg: Config) -> str:
    # Review GP2-C3: never fall back to a bare name on PATH. Only the operator's
    # explicit, existing executable may be launched.
    resolved = preflight.resolve_executable(cfg, PEER)
    if not resolved:
        raise BrokerError(ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)
    return resolved


def _scrub_gemini_env(cfg: Config) -> dict[str, str]:
    env = runner.scrubbed_env(cfg.peer_extra_env(PEER))
    env["AGENT_BRIDGE_DEPTH"] = "1"
    for banned in BANNED_GEMINI_ENV_KEYS:
        env.pop(banned, None)
    return env


def write_agent_definition(peer_workspace: str, agent_name: str) -> str:
    """Write the no-tools agent into the attempt workspace and verify it."""
    agents_dir = store.secure_mkdir(os.path.join(peer_workspace, ".agents", "agents"))
    path = os.path.join(agents_dir, f"{agent_name}.md")
    data = agent_definition(agent_name).encode("utf-8")
    store.atomic_write_bytes(path, data)
    with open(path, "rb") as handle:
        if handle.read() != data:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
    return path


#: Review GP2-C1 (new approach, approved by Scott 2026-12-18): agy keeps
#: manage_task declared even under ``tools: [finish]``, so a workspace
#: PreToolUse hook denies every tool except finish before it runs. Measured on
#: agy 1.6.0: a forced manage_task call came back as TOOL_ERROR "tool call
#: denied by pre-tool hook" and finish still delivered structured output.
#: agy fails open on a workspace hook that errors, times out or prints
#: unparseable output, so the gate is stdlib-only, always prints one JSON line,
#: and the live stdout kill stays as the second layer.
TOOL_GATE_HOOK_NAME = "agent-bridge-tool-gate"
TOOL_GATE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_tool_gate.py")
TOOL_GATE_TIMEOUT_SECONDS = 10


def tool_gate_config(python: str | None = None) -> dict[str, Any]:
    interpreter = python or sys.executable
    # Review GP2-C10: the interpreter must exist and be executable, so a gate
    # that could never start (and would fail open in agy) is refused up front.
    if (not interpreter or not os.path.isabs(interpreter)
            or not os.path.isfile(interpreter) or not os.access(interpreter, os.X_OK)):
        raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
    if not os.path.isfile(TOOL_GATE_SCRIPT):
        raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
    return {
        TOOL_GATE_HOOK_NAME: {
            "PreToolUse": [{
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": shlex.join([interpreter, "-I", TOOL_GATE_SCRIPT]),
                    "timeout": TOOL_GATE_TIMEOUT_SECONDS,
                }],
            }],
        },
    }


def write_tool_gate(peer_workspace: str) -> str:
    """Write the PreToolUse gate into the attempt workspace and verify it."""
    hooks_dir = store.secure_mkdir(os.path.join(peer_workspace, ".agents"))
    path = os.path.join(hooks_dir, "hooks.json")
    data = (json.dumps(tool_gate_config(), indent=2) + "\n").encode("utf-8")
    store.atomic_write_bytes(path, data)
    with open(path, "rb") as handle:
        if handle.read() != data:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
    return path


def stdin_message(prompt: str) -> str:
    """The one stream-json user turn agy reads from stdin (verified on agy 1.6.0)."""
    return json.dumps({"event": "user", "message": {"role": "user", "content": prompt}}) + "\n"


def build_argv(
    cfg: Config,
    *,
    schema_file: str,
    conversation_id: str | None,
    resume: bool,
    timeout_seconds: float,
    agent_name: str,
) -> list[str]:
    spec = cfg.peer(PEER)
    timeout_s = max(1, int(math.ceil(max(1.0, float(timeout_seconds)))))
    argv: list[str] = [
        _executable(cfg),
        "--sandbox",
        "--no-server",
        "--disable-slash-commands",
        "--output-format", "stream-json",
        # Review GP2-C4: the prompt travels on stdin, never in argv.
        "--input-format", "stream-json",
        "--json-schema", schema_file,
        "--print-timeout", f"{timeout_s}s",
        "--agent", agent_name,
    ]
    model = spec.get("model")
    if model:
        argv += ["--model", str(model)]
    effort = cfg.peer_reasoning_effort(PEER)
    if effort and effort != "default":
        model_low = str(model or "").lower()
        pinned_suffix = next(
            (s for s in ("low", "medium", "high", "xhigh", "max")
             if model_low.endswith(f"-{s}") and len(model_low) > len(s) + 1),
            None,
        )
        is_orch = "orchestrator" in re.findall(r"[a-z0-9]+", model_low)
        if pinned_suffix is not None:
            if effort.lower() != pinned_suffix:
                raise GeminiEffortConflict(f"Gemini model {model!r} conflicts with effort {effort!r}")
        elif is_orch:
            raise GeminiEffortConflict(f"Gemini model {model!r} does not support effort {effort!r}")
        else:
            argv += ["--effort", effort]
    if resume and conversation_id:
        argv += ["--conversation", conversation_id]
    return argv


def detect_tool_call_line(raw_line: bytes, agent_name: str | None = None) -> dict[str, str] | None:
    """Inspect a single stdout line from `agy --output-format stream-json`.

    Returns a short closed-shape descriptor dict when the event attempts to use
    any tool (triggering immediate process-group termination), or None when safe.
    Record order (init first) is enforced by StreamGuard, not here.
    """
    text = raw_line.decode("utf-8", "replace").strip()
    if not text or text.startswith(AGY_ERROR_PREFIX):
        # Blank lines and agy's documented plain-text diagnostics are the only
        # non-JSON records allowed through; failure is classified later.
        return None
    try:
        event = json.loads(text) if text.startswith("{") else None
    except ValueError:
        event = None
    if not isinstance(event, dict):
        # Review GP2-C2: any other record is unverified and fails closed.
        return {"reason": "unparseable_record", "event": "unknown", "tool_name": "unknown"}

    ev_type = event.get("event")
    # Review GP2-C9: check the type before the set lookup, so a list or object
    # discriminator fails closed instead of raising.
    if not isinstance(ev_type, str) or ev_type not in KNOWN_EVENTS:
        # Fail closed: an event shape this backend was not verified against
        # (a newer agy, a subagent or timer update) is treated as tool use.
        return {
            "reason": "unknown_event",
            "event": str(ev_type)[:64],
            "tool_name": "unknown",
        }
    if ev_type == "init":
        init = event.get("init")
        reported = init.get("agent") if isinstance(init, dict) else None
        expected_ok = (reported == agent_name) if agent_name is not None else (
            isinstance(reported, str) and bool(AGENT_NAME_RE.match(reported)))
        if not expected_ok:
            # The no-tools agent was not applied, so tools are declared.
            return {"reason": "agent_not_applied", "event": "init", "tool_name": "unknown"}
    if (isinstance(ev_type, str) and "tool" in ev_type.lower()) or _names_tool(event):
        raw_name = event.get("tool_name") or event.get("name")
        return {
            "reason": "tool_event",
            "event": ev_type[:64],
            "tool_name": str(raw_name)[:64] if isinstance(raw_name, str) else "unknown",
        }

    if is_provider_error_step(event):
        return None
    su = event.get("step_update")
    if ev_type == "step_update" and not isinstance(su, dict):
        return {"reason": "malformed_step", "step_type": "unknown", "tool_name": "unknown"}
    if isinstance(su, dict):
        step_type = str(su.get("step_type") or "")
        # A step with no recognised type fails closed as well (review GP2-C2).
        if _names_tool(su) or step_type not in SAFE_STEP_TYPES:
            info = su.get("tool_info")
            raw_name = su.get("tool_name") or (info.get("name") if isinstance(info, dict) else None)
            return {
                "reason": "tool_step",
                "step_type": step_type[:64] or "unknown",
                "tool_name": str(raw_name)[:64] if isinstance(raw_name, str) else "unknown",
            }
    return None


def _names_tool(record: dict[str, Any]) -> bool:
    """Whether any field name mentions a tool. No answer stored from agy 1.6 has one."""
    return any("tool" in key.lower() for key in record)


def is_provider_error_step(event: dict[str, Any]) -> bool:
    """Whether this is agy's note that a request to the model failed.

    agy often recovers after one and still answers (seen on 1.6.3), so it does
    not end the run. A step that also carries any tool field is still tool use.
    """
    step = event.get("step_update")
    return (event.get("event") == "step_update" and isinstance(step, dict)
            and step.get("step_type") == "error_message"
            and not _names_tool(event) and not _names_tool(step))


class StreamGuard:
    """Per-run live check (review GP2-C8, GP2-C9).

    Every line goes through detect_tool_call_line. In addition the first JSON
    record must be exactly one init naming this run's agent; a step or result
    before it, or a second init, fails closed. Any exception while checking
    is itself a refusal, never a pass.
    """

    def __init__(self, agent_name: str | None) -> None:
        self.agent_name = agent_name
        self.init_verified = False

    def __call__(self, raw_line: bytes) -> dict[str, str] | None:
        try:
            detail = detect_tool_call_line(raw_line, self.agent_name)
            if detail:
                return detail
            text = raw_line.decode("utf-8", "replace").strip()
            if not text or text.startswith(AGY_ERROR_PREFIX):
                return None
            ev_type = json.loads(text).get("event")
            if ev_type == "init":
                if self.init_verified:
                    return {"reason": "duplicate_init", "event": "init", "tool_name": "unknown"}
                self.init_verified = True
                return None
            if not self.init_verified:
                return {"reason": "record_before_init", "event": str(ev_type)[:64], "tool_name": "unknown"}
            return None
        except Exception:  # noqa: BLE001 - any checker failure must refuse
            return {"reason": "detector_error", "event": "unknown", "tool_name": "unknown"}


def _parse_stream_json(stdout: bytes, agent_name: str | None = None) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    agy_errors: list[str] = []
    observed_ids: list[str] = []
    init_event: dict[str, Any] | None = None
    result_event: dict[str, Any] | None = None
    tool_events: list[dict[str, str]] = []
    guard = StreamGuard(agent_name)

    for raw_line in stdout.splitlines():
        tool = guard(raw_line)
        if tool:
            tool_events.append(tool)
        text = raw_line.decode("utf-8", "replace").strip()
        if not text:
            continue
        if text.startswith(AGY_ERROR_PREFIX):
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
        "init_verified": guard.init_verified,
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
    agent_name = new_agent_name()
    write_agent_definition(peer_workspace, agent_name)
    write_tool_gate(peer_workspace)

    configured_timeout = float(spec.get("timeout_seconds", DEFAULT_PEER_TIMEOUT_SECONDS))
    grace = float(spec.get("grace_seconds", 5))
    # Review GP2-C6: give agy its own --print-timeout inside the runner's read
    # window (budget less kill grace, reap and a drain margin), so agy times
    # out and reports first instead of being cut off mid-answer.
    budget = configured_timeout
    if deadline is not None:
        budget = min(budget, max(0.0, deadline - time.monotonic()))
    cli_timeout = budget - min(grace, budget / 2) - runner.REAP_SECONDS - CLI_TIMEOUT_MARGIN_SECONDS
    try:
        argv = build_argv(
            cfg,
            schema_file=schema_file,
            conversation_id=conversation_id if resume else None,
            resume=resume,
            timeout_seconds=max(1.0, cli_timeout),
            agent_name=agent_name,
        )
    except GeminiEffortConflict as exc:
        return PeerOutcome(
            category=ErrorCategory.PEER_MODEL_UNAVAILABLE,
            argv=[],
            returncode=None,
            duration_seconds=0.0,
            elapsed_stages=[],
            timed_out=False,
            group_kill={},
            raw_stdout=b"",
            raw_stderr=b"",
            notes={"effort_conflict": True, "detail": str(exc)},
        )
    env = _scrub_gemini_env(cfg)
    env = runner.env_with_script_runtime(argv[0], env)
    preflight.assert_peer_mcp_disabled(PEER, argv, env)

    result = runner.run(
        argv,
        cwd=peer_workspace,
        env=env,
        stdin_data=stdin_message(prompt),
        timeout=configured_timeout,
        deadline=deadline,
        grace=grace,
        stdout_cap=cfg.limit("peer_stdout_max_bytes"),
        stderr_cap=cfg.limit("peer_stderr_capture_max_bytes"),
        pgid_file=os.path.join(attempt_dir, "peer.pgid"),
        abort_on_stdout_line=StreamGuard(agent_name),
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
            # Review GP2-C7: Gemini cannot research. Web search is a tool, and any
            # tool use ends the consultation, so research has no effect here.
            "research_effective": False,
        },
    )

    requested_model = spec.get("model")
    if result.aborted:
        abort_detail = getattr(result, "abort_detail", None)
        abort_reason = abort_detail.get("reason") if isinstance(abort_detail, dict) else None
        if abort_reason in {"unparseable_record", "record_before_init"}:
            rejection = model_rejection.gemini(result.stdout, result.stderr, result.returncode, requested_model)
            if rejection:
                outcome.category = ErrorCategory.PEER_MODEL_UNAVAILABLE
                outcome.notes["model_rejection"] = rejection
                return outcome
        outcome.category = ErrorCategory.PEER_TOOL_USE_REFUSED
        if isinstance(abort_detail, dict):
            outcome.notes["tool_use_refused"] = abort_detail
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

    parsed = _parse_stream_json(result.stdout, agent_name)
    tool_events = parsed.get("tool_events")
    if tool_events:
        reasons = {ev.get("reason") for ev in tool_events if isinstance(ev, dict)}
        if reasons <= {"unparseable_record", "record_before_init"}:
            rejection = model_rejection.gemini(result.stdout, result.stderr, result.returncode, requested_model)
            if rejection:
                outcome.category = ErrorCategory.PEER_MODEL_UNAVAILABLE
                outcome.notes["model_rejection"] = rejection
                return outcome
        outcome.category = ErrorCategory.PEER_TOOL_USE_REFUSED
        outcome.notes["tool_use_refused"] = tool_events[0]
        return outcome

    rejection = model_rejection.gemini(result.stdout, result.stderr, result.returncode, requested_model)
    if rejection:
        outcome.category = ErrorCategory.PEER_MODEL_UNAVAILABLE
        outcome.notes["model_rejection"] = rejection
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

    error_steps = sum(is_provider_error_step(event) for event in parsed["events"])
    if error_steps:
        outcome.notes["provider_error_steps"] = error_steps
    # After a failed model request, a missing or empty answer is the service's
    # failure, not a badly formed answer that a reworded prompt could correct.
    no_answer = ErrorCategory.PEER_NONZERO_EXIT if error_steps else ErrorCategory.PEER_OUTPUT_MALFORMED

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
        "token_usage": token_usage.gemini_stream_usage(parsed["events"], res_obj),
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

    if print_timed_out(result.stderr):
        # A reply from another conversation must not look like one to resume.
        outcome.category = ErrorCategory.PEER_SESSION_MIGRATED if migrated else ErrorCategory.PEER_TIMEOUT
        return outcome

    if not isinstance(res_obj, dict):
        outcome.category = no_answer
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
        outcome.category = no_answer
        return outcome
    if not isinstance(structured, dict) or not structured:
        outcome.category = ErrorCategory.PEER_OUTPUT_MALFORMED
        return outcome
    # Review GP2-C8: success needs proof that this run's no-tools agent loaded.
    if not parsed["init_verified"]:
        outcome.category = ErrorCategory.PEER_TOOL_USE_REFUSED
        outcome.notes["tool_use_refused"] = {"reason": "agent_not_verified", "event": "init", "tool_name": "unknown"}
        return outcome

    outcome.payload = structured
    outcome.extraction_path = "stream_json.structured_output"
    return outcome
