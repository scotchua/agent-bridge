"""Standalone PreToolUse command for the read-only wake policy."""
import json
import os
import re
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


def _shared(value, cwd, shared):
    if not isinstance(value, str) or not value or not isinstance(cwd, str) or not os.path.isabs(cwd):
        return False
    path = os.path.realpath(os.path.join(cwd, value))
    # A file that has taken a shared folder's place is not the folder.
    return any((path == folder or path.startswith(folder + '/')) and os.path.isdir(folder) for folder in shared)


def _confined(pattern):
    # Escapes, braces, brackets and groups can hide an absolute path or a
    # parent folder, and so can wildcards next to a leading dot: refuse all.
    return (isinstance(pattern, str) and not pattern.startswith(('/', '~'))
            and not re.search(r'[\\{\[(]|(?:^|/)[.?][.?*]+(?:/|$)', pattern))


def permitted(tool, arguments, cwd, shared):
    if tool not in CLAUDE_READ_TOOLS or not isinstance(arguments, dict):
        return False
    if tool == 'Read':
        return _shared(arguments.get('file_path'), cwd, shared)
    pattern = 'pattern' if tool == 'Glob' else 'glob'
    if (tool == 'Glob' or pattern in arguments) and not _confined(arguments.get(pattern)):
        return False
    # Without a path the search would cover the wake's own private folder.
    return _shared(arguments.get('path'), cwd, shared)


def run(provider, path, source, shared=()):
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
        # tool permissions are Claude's built-in reads, in shared folders.
        allowed = provider == 'claude' and permitted(tool, payload.get('tool_input'), payload.get('cwd'), shared)
        decision = 'allow' if allowed else 'deny'
        for hook in HOOKS:
            if not report(path, {'hook': hook, 'call': call, 'tool': tool, 'decision': decision}):
                return 2
        return 0 if decision == 'allow' else 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return 2


if __name__ == '__main__':
    result = run(sys.argv[1], sys.argv[2], sys.stdin.buffer, json.loads(sys.argv[3]))
    if result:
        # Exit 2 blocks in Claude. Codex's structured deny is needed when
        # its hook trust and completion contract are established.
        if sys.argv[1] == 'codex':
            print('{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny"}}')
            result = 0
        else:
            print('Tool blocked by the read-only wake policy', file=sys.stderr)
    raise SystemExit(result)
