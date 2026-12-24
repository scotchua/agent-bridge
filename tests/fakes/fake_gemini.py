#!/usr/bin/env python3
"""Fake `agy` CLI for offline Gemini peer testing.

Reproduces the `--output-format stream-json` NDJSON event shapes captured from
`agy` 1.6.0 (`init`, `step_update`, `result`, and plain `AGY_ERROR:` lines).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid

VALID = {
    "contract_version": "2",
    "status": "answer",
    "summary": "fake gemini answer",
    "analysis": ["point one", "point two"],
    "disagreements": ["I disagree with the premise"],
    "risks": [{"severity": "medium", "issue": "a risk", "mitigation": "a control"}],
    "questions": [],
    "confidence": "medium",
}


def _flag_value(argv: list[str], flag: str) -> str | None:
    for idx, tok in enumerate(argv):
        if tok == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    return None


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _emit_turn_events(cid: str, response_text: str, *, resume: bool = False) -> None:
    _emit({"event": "init", "conversation_id": cid, "init": {"agent": _AGENT[0], "tools": [], "permission_mode": "request-review"}})
    _emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": cid,
            "step_index": 0,
            "state": "DONE",
            "step_type": "user_input",
            "text": "question",
        },
    })
    if resume:
        _emit({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 1,
                "state": "DONE",
                "step_type": "system_message",
                "text": "system context",
            },
        })
    _emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": cid,
            "step_index": 2 if resume else 1,
            "state": "DONE",
            "step_type": "agent_response",
            "text": response_text,
        },
    })
    _emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": cid,
            "step_index": 3 if resume else 2,
            "state": "DONE",
            "step_type": "finish",
        },
    })


_AGENT = [None]


def _tool_gate_check() -> dict:
    """Like agy: load .agents/hooks.json from the workspace and run its
    PreToolUse command for a tool call and for finish, reporting decisions."""
    import subprocess
    path = os.path.join(os.getcwd(), ".agents", "hooks.json")
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except Exception:  # noqa: BLE001
        return {"present": False}
    decisions = {}
    for hook_name, events in config.items():
        for group in events.get("PreToolUse", []):
            for handler in group.get("hooks", []):
                for tool in ("manage_task", "finish"):
                    proc = subprocess.run(
                        ["/bin/sh", "-c", handler["command"]],
                        cwd=os.path.dirname(path),
                        input=json.dumps({"toolCall": {"name": tool, "args": {}}}),
                        capture_output=True, text=True, timeout=30,
                    )
                    decisions[f"{hook_name}:{tool}"] = json.loads(proc.stdout).get("decision")
    return {"present": True, "decisions": decisions}


def main() -> int:
    argv = sys.argv[1:]
    # Like agy: the init event names the agent selected with --agent.
    _AGENT[0] = _flag_value(argv, "--agent")
    if "--version" in argv:
        time.sleep(float(os.environ.get("FAKE_GEMINI_VERSION_DELAY", "0")))
        print(os.environ.get("FAKE_GEMINI_VERSION", "1.6.0"))
        return 0
    if argv[:2] == ["login", "--status"]:
        mode = os.environ.get("FAKE_GEMINI_AUTH_STATUS", "signed_in")
        if mode == "not_signed_in":
            sys.stderr.write("not authenticated; please run `agy login`\n")
            return 1
        print("Signed in as fake-gemini@example.test")
        return 0

    mode = os.environ.get("FAKE_GEMINI_MODE", "ok")
    requested_cid = _flag_value(argv, "--conversation")
    resume = requested_cid is not None
    # Like agy 1.6.0 with --input-format stream-json: one user turn on stdin.
    prompt = None
    if _flag_value(argv, "--input-format") == "stream-json":
        for raw in sys.stdin.read().splitlines():
            if raw.strip():
                message = json.loads(raw)
                if message.get("event") != "user":
                    sys.stdout.write("AGY_ERROR: stream input message is missing the \"event\" field\n")
                    return 1
                prompt = message["message"]["content"]
    else:
        prompt = _flag_value(argv, "-p")

    log_path = os.environ.get("FAKE_GEMINI_LOG")
    if log_path:
        banned_present = [
            key for key in (
                "GEMINI_API_KEY", "GOOGLE_API_KEY",
                "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
            )
            if key in os.environ
        ]
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "argv": argv,
                "cwd": os.getcwd(),
                "prompt": prompt,
                "agent_bridge_depth": os.environ.get("AGENT_BRIDGE_DEPTH"),
                "banned_env_present": banned_present,
                "tool_gate": _tool_gate_check(),
            }) + "\n")

    if mode == "hang":
        pid_log = os.environ.get("FAKE_GEMINI_PID_LOG")
        if pid_log:
            with open(pid_log, "a", encoding="utf-8") as handle:
                handle.write(str(os.getpid()) + "\n")
        child_code = (
            "import os,time\n"
            f"p={pid_log!r}\n"
            "if p:\n"
            "    open(p,'a',encoding='utf-8').write(str(os.getpid())+'\\n')\n"
            "time.sleep(120)\n"
        )
        subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(120)
        return 0

    cid = (
        os.environ.get("FAKE_GEMINI_SESSION_ID")
        or requested_cid
        or f"agy-conv-{uuid.uuid4().hex[:12]}"
    )

    if mode == "tool_call":
        tool_name = os.environ.get("FAKE_GEMINI_TOOL_NAME", "search_web")
        pid_log = os.environ.get("FAKE_GEMINI_PID_LOG")
        if pid_log:
            with open(pid_log, "a", encoding="utf-8") as handle:
                handle.write(str(os.getpid()) + "\n")
            child_code = (
                "import os,time\n"
                f"open({pid_log!r},'a',encoding='utf-8').write(str(os.getpid())+'\\n')\n"
                "time.sleep(120)\n"
            )
            subprocess.Popen(
                [sys.executable, "-c", child_code],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        _emit({"event": "init", "conversation_id": cid, "init": {"agent": _AGENT[0], "tools": [], "permission_mode": "request-review"}})
        _emit({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 0,
                "state": "DONE",
                "step_type": "user_input",
                "text": prompt or "",
            },
        })
        _emit({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text": f"Calling {tool_name} now.",
            },
        })
        _emit({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid,
                "step_index": 2,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": tool_name,
                "tool_info": {"name": tool_name, "parameters": {"query": "test"}},
            },
        })
        time.sleep(float(os.environ.get("FAKE_GEMINI_SLEEP", "60")))
        return 0

    if mode.startswith("error_step"):
        # Shape captured from agy 1.6.3: the step names no tool and no reason.
        _emit({"event": "init", "conversation_id": cid, "init": {"agent": _AGENT[0], "tools": [], "permission_mode": "request-review"}})
        step = {"conversation_id": cid, "step_index": 1, "state": "DONE", "step_type": "error_message"}
        if mode == "error_step_tool":
            step["tool_name"] = "search_web"
        _emit({"event": "step_update", "step_update": step})
        if mode == "error_step_tool":
            time.sleep(60)
        if mode == "error_step_agy_error":
            sys.stdout.write("AGY_ERROR: failed to execute model stream\n")
            return 1
        if mode == "error_step_silent":
            return 0
        if mode == "error_step_then_tool":
            _emit({"event": "step_update", "step_update": {
                "conversation_id": cid, "step_index": 2, "state": "ACTIVE", "step_type": "tool",
                "tool_name": "search_web", "tool_info": {"name": "search_web"}}})
            time.sleep(60)
        answer = "" if mode == "error_step_empty" else json.dumps(VALID)
        result = {"status": "SUCCESS", "num_turns": 1, "response": answer, "conversation_id": cid}
        if answer:
            result["structured_output"] = VALID
        _emit({"event": "result", "result": result})
        return 0

    if mode == "agy_error":
        _emit({"event": "init", "conversation_id": cid, "init": {"agent": _AGENT[0], "tools": [], "permission_mode": "request-review"}})
        sys.stdout.write("AGY_ERROR: failed to execute model stream\n")
        sys.stdout.flush()
        return 1

    if mode == "auth_error":
        sys.stdout.write("AGY_ERROR: not authenticated; please run `agy login`\n")
        sys.stdout.flush()
        return 1

    if mode == "nonzero":
        sys.stderr.write("unexpected crash\n")
        sys.stderr.flush()
        return 1

    if mode == "status_error":
        _emit_turn_events(cid, "Model execution failed.", resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "ERROR",
                "num_turns": 1,
                "response": "Model execution failed.",
                "conversation_id": cid,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 5},
            },
        })
        return 0

    if mode in ("print_timeout", "migrate_timeout"):
        if mode == "migrate_timeout":
            cid = f"agy-migrated-{uuid.uuid4().hex[:8]}"
        # Recorded from agy 1.6.2: exit 0, SUCCESS, and the cutoff only on stderr.
        _emit_turn_events(cid, "", resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": os.environ.get("FAKE_GEMINI_PARTIAL", ""),
                "conversation_id": cid,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 0},
            },
        })
        sys.stderr.write(
            "[agy] print timeout after 4m52s with turn in progress; returning partial output\n"
            'AGY_ERROR: {"short_error":"print timeout after 4m52s","status":"DEADLINE_EXCEEDED",'
            '"retryable":false,"reason":"print_timeout"}\n')
        return 0

    if mode == "empty":
        _emit_turn_events(cid, "", resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": "",
                "conversation_id": cid,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 0},
            },
        })
        return 0

    if mode == "schema_miss":
        _emit_turn_events(cid, "Plain text without structured output.", resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": "Plain text without structured output.",
                "conversation_id": cid,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 20},
            },
        })
        return 0

    if mode == "schema_invalid":
        bad = {"contract_version": "2", "summary": "incomplete schema payload"}
        _emit_turn_events(cid, json.dumps(bad), resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": json.dumps(bad),
                "structured_output": bad,
                "conversation_id": cid,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 20},
            },
        })
        return 0

    if mode == "migrate_session":
        new_cid = f"agy-migrated-{uuid.uuid4().hex[:8]}"
        payload = {**VALID, "summary": "migrated session"}
        _emit_turn_events(new_cid, json.dumps(payload), resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": json.dumps(payload),
                "structured_output": payload,
                "conversation_id": new_cid,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 30},
            },
        })
        return 0

    if mode == "missing_session":
        payload = {**VALID}
        _emit({"event": "init", "init": {"agent": _AGENT[0]}})
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": json.dumps(payload),
                "structured_output": payload,
                "usage": {"total_input_tokens": 100, "total_output_tokens": 30},
            },
        })
        return 0

    if mode == "missing_usage":
        payload = {**VALID}
        _emit_turn_events(cid, json.dumps(payload), resume=resume)
        _emit({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "num_turns": 1,
                "response": json.dumps(payload),
                "structured_output": payload,
                "conversation_id": cid,
            },
        })
        return 0

    payload = {
        **VALID,
        "summary": "fake gemini continuation answer" if resume else VALID["summary"],
    }
    response_text = json.dumps(payload)
    if prompt and "TASK BRIEF" in prompt:
        response_text += "\nBRIDGE-STATUS: complete"
    _emit_turn_events(cid, response_text, resume=resume)
    _emit({
        "event": "result",
        "result": {
            "status": "SUCCESS",
            "num_turns": 2 if resume else 1,
            "response": response_text,
            "structured_output": payload,
            "conversation_id": cid,
            # Shape captured from agy 1.6 stream-json result events.
            "usage": {"input_tokens": 250, "output_tokens": 80,
                      "thinking_tokens": 40, "cache_read_tokens": 100,
                      "total_tokens": 330},
        },
    })
    return 0


if __name__ == "__main__":
    sys.exit(main())
