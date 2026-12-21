"""Standalone PreToolUse command for the read-only wake policy."""
import json
import socket
import sys


HOOKS = ('delegation_gate', 'approval_receipt')
CLAUDE_READ_TOOLS = frozenset({'Read', 'Grep', 'Glob'})
MAX_INPUT = 1024 * 1024


def report(path, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.5)
        conn.connect(path)
        conn.sendall(json.dumps(message, separators=(',', ':')).encode('ascii') + b'\n')
        with conn.makefile('rb') as response:
            return response.readline(32) == b'{"ok":true}\n'


def run(provider, path, source):
    try:
        raw = source.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            return 2
        payload = json.loads(raw)
        tool, call = payload['tool_name'], payload['tool_use_id']
        if (payload.get('hook_event_name') != 'PreToolUse'
                or not isinstance(tool, str) or not isinstance(call, str)):
            return 2
        # A wake cannot delegate or originate an approved action. Its only
        # currently defined tool permissions are Claude's built-in reads.
        decision = 'allow' if provider == 'claude' and tool in CLAUDE_READ_TOOLS else 'deny'
        for hook in HOOKS:
            if not report(path, {'hook': hook, 'call': call, 'tool': tool, 'decision': decision}):
                return 2
        return 0 if decision == 'allow' else 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return 2


if __name__ == '__main__':
    result = run(sys.argv[1], sys.argv[2], sys.stdin.buffer)
    if result:
        # Exit 2 blocks in Claude. Codex's structured deny is needed when
        # its hook trust and completion contract are established.
        if sys.argv[1] == 'codex':
            print('{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny"}}')
            result = 0
        else:
            print('Tool blocked by the read-only wake policy', file=sys.stderr)
    raise SystemExit(result)
