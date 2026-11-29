"""Versioned, fail-closed contract assertions for CLI qualification.

Outputs must come from the invocation whose argv is being checked.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .backends import claude_backend, codex_backend
from .backends.base import parse_single_object
from .execution import claude_task, codex_task

FIXTURES = Path(__file__).resolve().parent / "contract_matrix_fixtures"


def _a(name: str, prop: str, check: str, **kwargs: Any) -> dict[str, Any]:
    return {"name": name, "property": prop, "check": check, **kwargs}


_CLAUDE = [
    _a("strict_empty_mcp", "mcp_servers", "claude_mcp_v1"),
    _a("isolated_settings", "settings_sources", "claude_settings_v1"),
    _a("no_fallback_model", "no_fallback_model", "no_fallback_v1"),
    _a("json_output", "structured_output", "json_flag_v1"),
]
_CODEX = [
    _a("isolated_settings", "settings_sources", "codex_settings_v1"),
    _a("no_fallback_model", "no_fallback_model", "no_fallback_v1"),
    _a("json_output", "structured_output", "json_flag_v1"),
    _a("tool_list", "tool_list", "unprovable", reason="invocation output does not report the effective tool list"),
    _a("mcp_servers", "mcp_servers", "unprovable", reason="invocation output does not report the effective MCP server list"),
    _a("permission_mode", "permission_mode", "unprovable", reason="invocation output does not report the effective permission mode"),
]
MATRIX = {
    "claude_consultation": _CLAUDE + [
        _a("tool_list", "tool_list", "value_v1", flag="--tools", value=""),
        _a("permission_mode", "permission_mode", "unprovable", reason="invocation output does not report the effective permission mode"),
        _a("sandbox", "sandbox", "unprovable", reason="invocation output does not establish workspace confinement"),
        _a("structured_response", "builder_parser_output", "claude_consultation_output_v1"),
    ],
    "codex_consultation": _CODEX + [
        _a("sandbox", "sandbox", "codex_readonly_v1"),
        _a("structured_response", "builder_parser_output", "codex_consultation_output_v1"),
    ],
    "claude_execution": _CLAUDE + [
        _a("tool_list", "tool_list", "value_v1", flag="--tools", value="Read,Grep,Glob,Edit,Write"),
        _a("permission_mode", "permission_mode", "value_v1", flag="--permission-mode", value="auto"),
        _a("sandbox", "sandbox", "unprovable", reason="invocation output does not establish the generation fence"),
        _a("structured_response", "builder_parser_output", "claude_execution_output_v1"),
    ],
    "codex_execution": _CODEX + [
        _a("sandbox", "sandbox", "codex_workspace_v1"),
        _a("structured_response", "builder_parser_output", "codex_execution_output_v1"),
    ],
}


def _identity_and_availability(lane: str) -> tuple[str, bool]:
    definition = json.dumps(MATRIX[lane], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    h = hashlib.sha256(definition)
    try:
        directory = FIXTURES / lane
        paths = sorted(directory.iterdir(), key=lambda p: p.name)
        # Both fixtures are required, even if a directory is partially installed.
        if not {"valid.json", "invalid.json"}.issubset({p.name for p in paths}):
            raise FileNotFoundError("required fixture missing")
        for path in paths:
            if path.is_file():
                name, data = path.name.encode(), path.read_bytes()
                h.update(len(name).to_bytes(8, "big"))
                h.update(name)
                h.update(len(data).to_bytes(8, "big"))
                h.update(data)
        # Ensure required entries were regular files and readable.
        for name in ("valid.json", "invalid.json"):
            if not (directory / name).is_file():
                raise OSError("required fixture is not a file")
    except OSError:
        h = hashlib.sha256(definition)
        h.update(b"fixtures_unavailable")
        return h.hexdigest(), False
    return h.hexdigest(), True


def contract_identity(lane: str) -> str:
    return _identity_and_availability(lane)[0]


def _value(argv: list[str], flag: str, expected: str) -> bool:
    return [argv[i + 1] for i, token in enumerate(argv[:-1]) if token == flag] == [expected]


def _output(check: str, output: dict[str, bytes]) -> bool:
    try:
        raw = output["stdout"]
        if check == "claude_consultation_output_v1":
            env = json.loads(raw.decode("utf-8"))
            return (isinstance(env, dict) and env.get("is_error") is False
                    and bool(env.get("session_id")) and claude_backend._extract_payload(env)[0] is not None)
        if check == "codex_consultation_output_v1":
            thread, errors, events, ids = codex_backend.parse_events(raw)
            return bool(thread and len(ids) == 1 and not errors and not any(e.get("type") == "turn.failed" for e in events)
                        and parse_single_object(output["last_message"].decode("utf-8")) is not None)
        if check == "claude_execution_output_v1":
            response = claude_task._json(raw, "Claude output")
            return response.get("is_error") is False and isinstance(response.get("result"), str)
        if check == "codex_execution_output_v1":
            thread, errors, events = codex_task._parse_events(raw)
            return bool(thread and not errors and any(e.get("type") == "turn.completed" for e in events))
    except (KeyError, ValueError, UnicodeError, claude_task.TaskError, TypeError):
        return False
    return False


def _check(item: dict[str, Any], argv: list[str], output: dict[str, bytes]) -> bool:
    check = item["check"]
    if check == "unprovable":
        return False
    if check == "value_v1":
        return _value(argv, item["flag"], item["value"])
    if check == "claude_mcp_v1":
        return "--strict-mcp-config" in argv and _value(argv, "--mcp-config", '{"mcpServers":{}}')
    if check == "claude_settings_v1":
        return "--safe-mode" in argv and _value(argv, "--setting-sources", "")
    if check == "codex_settings_v1":
        return all(x in argv for x in ("--ignore-user-config", "--ignore-rules", "--strict-config"))
    if check == "no_fallback_v1":
        return not any(x == "--fallback-model" or x.startswith("--fallback-model=") for x in argv)
    if check == "json_flag_v1":
        return "--json" in argv or _value(argv, "--output-format", "json")
    if check == "codex_readonly_v1":
        return _value(argv, "-s", "read-only") and 'sandbox_mode="read-only"' in argv
    if check == "codex_workspace_v1":
        return _value(argv, "-s", "workspace-write") and 'sandbox_mode="workspace-write"' in argv and 'sandbox_workspace_write.network_access=false' in argv
    return _output(check, output)


def evaluate(lane: str, argv: list[str], output: dict[str, bytes]) -> dict[str, Any]:
    """Evaluate all named checks; unknown or unprovable assertions fail closed."""
    failures = [item["name"] for item in MATRIX[lane] if not _check(item, argv, output)]
    contract, available = _identity_and_availability(lane)
    if not available:
        failures.append("fixtures_unavailable")
    unprovable = [item["name"] for item in MATRIX[lane] if item["check"] == "unprovable"]
    # Evaluate individual assertions here rather than comparing names: a
    # duplicate name must never hide a failing, checkable assertion.
    admissible = available and all(
        item["check"] == "unprovable" or _check(item, argv, output)
        for item in MATRIX[lane]
    )
    return {"ok": not failures, "failures": failures, "contract": contract,
            "unprovable": unprovable, "admissible": admissible}
