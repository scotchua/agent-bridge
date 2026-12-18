"""Opt-in launcher helpers for session messaging (internal_nonclient)."""

import argparse
import json
import os
import select
import socket
import sys
import time

from .. import config


def settings():
    value = config.load().raw.get('session_messaging', {})
    return value if isinstance(value, dict) else {}


def request(path, payload, timeout=0.5):
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(os.fspath(path))
        sock.sendall(json.dumps(payload).encode('utf-8') + b'\n')
        data = b''
        while b'\n' not in data and len(data) <= 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        if len(data) > 65536 or b'\n' not in data:
            return None
        return json.loads(data.split(b'\n', 1)[0])


def start_hook():
    try:
        cfg = settings()
        if cfg.get('enabled') is not True or not isinstance(cfg.get('socket'), str):
            return 0
        deadline = time.monotonic() + 0.5
        data = b''
        while len(data) <= 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([sys.stdin], [], [], remaining)[0]:
                return 0
            chunk = os.read(sys.stdin.fileno(), 4096)
            if not chunk:
                break
            data += chunk
        if len(data) > 65536:
            return 0
        payload = json.loads(data)
        session_id = payload.get('session_id') if isinstance(payload, dict) else None
        if isinstance(session_id, str) and session_id:
            request(cfg['socket'], {'action': 'start_hook', 'session_id': session_id})
    except Exception:
        pass
    return 0


HOOKS = {
    'claude': {'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'agent-bridge session-hook start'}]}]}},
}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-bridge')
    commands = parser.add_subparsers(dest='command', required=True)
    hook = commands.add_parser('session-hook').add_subparsers(dest='action', required=True)
    hook.add_parser('start')
    messaging = commands.add_parser('session-messaging').add_subparsers(dest='action', required=True)
    snippet = messaging.add_parser('hook-config')
    snippet.add_argument('--provider', required=True, choices=tuple(HOOKS))
    args = parser.parse_args(argv)
    if args.command == 'session-hook':
        return start_hook()
    print(json.dumps(HOOKS[args.provider], indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
