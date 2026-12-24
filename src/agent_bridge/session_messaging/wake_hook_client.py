"""Standalone PreToolUse command for the read-only wake policy."""
import json
import os
import re
import socket
import sys
import time


HOOKS = ('delegation_gate', 'approval_receipt')
CLAUDE_READ_TOOLS = frozenset({'Read', 'Grep', 'Glob'})
MAX_INPUT = 1024 * 1024


def _pipe(path):
    """Windows: a file object for the private pipe, open for both directions.
    Claude's own time limit ends a call that waits too long."""
    import _winapi
    import msvcrt
    deadline = time.monotonic() + 0.5
    while True:
        try:
            # Read and write only; the other end may never act as us.
            handle = _winapi.CreateFile(path, 0x0012019B, 0, 0, _winapi.OPEN_EXISTING, 0x00110000, 0)
            return open(msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY), 'r+b', buffering=0)
        except OSError as exc:
            if exc.winerror != 231 or time.monotonic() >= deadline:  # busy
                raise
        time.sleep(0.01)


def report(path, message):
    if sys.platform == 'win32':
        with _pipe(path) as conn:
            conn.write(json.dumps(message, separators=(',', ':')).encode('ascii') + b'\n')
            answer = b''
            while chunk := conn.read(32 - len(answer)):
                answer += chunk
                if answer.endswith(b'\n'):
                    break
            return answer == b'{"ok":true}\n'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.5)
        conn.connect(path)
        conn.sendall(json.dumps(message, separators=(',', ':')).encode('ascii') + b'\n')
        with conn.makefile('rb') as response:
            return response.readline(32) == b'{"ok":true}\n'


def _shared(value, cwd, shared):
    if not isinstance(value, str) or not value or not isinstance(cwd, str) or not os.path.isabs(cwd):
        return False
    path = _real(os.path.join(cwd, value))
    # A file that has taken a shared folder's place is not the folder.
    return path is not None and any(
        (path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)) and os.path.isdir(folder)
        for folder in map(os.path.normcase, shared))


def _real(path):
    """Where a path really leads, or None when that cannot be told."""
    if sys.platform != 'win32':
        return os.path.realpath(path)
    # Not strict, Windows would hand back a path whose link it may not follow.
    path, missing = os.path.abspath(path), []
    while True:
        try:
            return os.path.normcase(os.path.join(os.path.realpath(path, strict=True), *reversed(missing)))
        except FileNotFoundError:
            above, name = os.path.split(path)
            if not name or os.path.lexists(path):  # a link to nowhere
                return None
            missing.append(name)
            path = above
        except OSError:
            return None


def _confined(pattern):
    # Escapes, braces, brackets and groups can hide an absolute path or a
    # parent folder, and so can wildcards next to a leading dot: refuse all.
    # A colon names a drive on Windows.
    return (isinstance(pattern, str) and not pattern.startswith(('/', '~'))
            and not (sys.platform == 'win32' and ':' in pattern)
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
