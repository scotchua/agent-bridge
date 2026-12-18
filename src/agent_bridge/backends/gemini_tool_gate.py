"""agy PreToolUse hook for Gemini consultations (review GP2-C1, new approach).

agy runs this before every tool step, with the call as JSON on stdin, and reads
one JSON object from stdout. Only the ``finish`` tool (which carries the
structured answer) is allowed. Every other tool, and any input this script
cannot read, is denied before the tool runs.

Standalone on purpose: stdlib only, run as ``python -I`` with an absolute path,
no imports from agent_bridge, so it behaves the same under agy's scrubbed
environment. Every path ends in exactly one JSON line on stdout and exit 0,
because agy ignores a workspace hook whose output does not parse.
"""
from __future__ import annotations

import json
import sys

ALLOWED_TOOLS = frozenset({"finish"})
DENY_REASON = "agent-bridge consultation: tools are not allowed"


def decide(raw: str) -> dict[str, str]:
    try:
        payload = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {"decision": "deny", "reason": DENY_REASON}
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    name = call.get("name") if isinstance(call, dict) else None
    if isinstance(name, str) and name in ALLOWED_TOOLS:
        return {"decision": "allow"}
    return {"decision": "deny", "reason": DENY_REASON}


def main() -> int:
    try:
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001
        raw = ""
    try:
        out = decide(raw)
    except Exception:  # noqa: BLE001
        out = {"decision": "deny", "reason": DENY_REASON}
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
