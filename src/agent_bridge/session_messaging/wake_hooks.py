"""Wake-scoped, ancestry-authenticated PreToolUse reports (R19)."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import socket
import sys
import tempfile
import threading
import time

from . import account
from .broker import PeerCredentials
from .branches import private_directory
from .wake_hook_client import HOOKS

_TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,128}')


class HookTrustUnavailable(RuntimeError):
    reason = 'r19_hook_trust'


def require_hook_trust(provider):
    if provider == 'codex':
        # A fresh wake home has no provider-issued trust for its hooks.json.
        raise HookTrustUnavailable('R19 Codex wake hook trust is unavailable')


class HookReports:
    def __init__(self, authenticate_peer):
        self.authenticate_peer = authenticate_peer
        self.failed = threading.Event()
        self._lock = threading.Lock()
        self._pending = {}
        self._completed = set()

    def dispatch(self, pid, uid, report):
        if uid != account.current() or not isinstance(report, dict):
            return False
        if set(report) != {'hook', 'call', 'tool', 'decision'}:
            return False
        hook, call, tool, decision = (report[key] for key in ('hook', 'call', 'tool', 'decision'))
        if (hook not in HOOKS or decision not in ('allow', 'deny')
                or not all(isinstance(value, str) and _TOKEN.fullmatch(value) for value in (call, tool))
                or not self.authenticate_peer(pid)):
            return False
        with self._lock:
            if call in self._completed or (len(self._pending) >= 4096 and call not in self._pending):
                return False
            reports = self._pending.setdefault(call, {})
            if hook in reports:
                return False
            reports[hook] = (tool, decision)
            return True

    def complete(self, call, tool):
        with self._lock:
            if call in self._completed or len(self._completed) >= 4096:
                return None
            self._completed.add(call)
            reports = self._pending.pop(call, {})
            if (tool, 'deny') in reports.values():
                return 'deny'
            if all(reports.get(hook) == (tool, 'allow') for hook in HOOKS):
                return 'allow'
            return None

    def open_decision(self):
        """'deny' or 'allow' for reports whose call never completed, None if there are none."""
        with self._lock:
            decisions = {decision for reports in self._pending.values() for _, decision in reports.values()}
            return 'deny' if 'deny' in decisions else 'allow' if decisions else None

    def serve(self, conn, peers):
        with conn:
            try:
                deadline, data = time.monotonic() + 0.5, b''
                while b'\n' not in data and len(data) < 1025:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    conn.settimeout(remaining)
                    chunk = conn.recv(1025 - len(data))
                    if not chunk:
                        return
                    data += chunk
                ok = len(data) <= 1024 and data.endswith(b'\n') and data.count(b'\n') == 1 and self.dispatch(
                    peers.pid(conn), peers.uid(conn), json.loads(data))
                conn.sendall(b'{"ok":true}\n' if ok else b'{"ok":false}\n')
            except (OSError, ValueError, TypeError, RecursionError):
                return


@contextmanager
def _receive(listener, reports, peers):
    stopped = threading.Event()
    listener.settimeout(0.2)

    def accept_reports():
        try:
            while not stopped.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                reports.serve(conn, peers)
        except Exception:
            reports.failed.set()

    thread = threading.Thread(target=accept_reports, daemon=True)
    thread.start()
    try:
        if reports.failed.is_set() or not thread.is_alive():
            raise RuntimeError('Wake hook receiver failed to start')
        yield
    finally:
        stopped.set()
        thread.join()
        if reports.failed.is_set():
            raise RuntimeError('Wake hook receiver failed')


@contextmanager
def listen(path, reports, *, peers=None):
    path = Path(path)
    private_directory(path.parent)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(os.fspath(path))
        try:
            path.chmod(0o600)
            listener.listen(4)
            with _receive(listener, reports, peers or PeerCredentials()):
                yield path
        finally:
            path.unlink(missing_ok=True)


def install(provider, branch, path, shared=()):
    branch = private_directory(branch)
    script = branch / 'wake-hook.py'
    arguments = ['-I', '-S', str(script), provider, str(path), json.dumps(list(shared))]
    if sys.platform != 'darwin':
        # Started directly, so no shell reads the line.
        hook = {'type': 'command', 'command': account.python(), 'args': arguments, 'timeout': 5}
    else:
        hook = {'type': 'command', 'command': shlex.join((str(Path(sys.executable).resolve()), *arguments)),
                'timeout': 5}
    if provider == 'claude':
        # A hook that cannot start, crashes or times out must block the read.
        # Claude ignores this before 2.1.295, so the launcher refuses those.
        hook['onFailure'] = 'block'
    config = {'hooks': {'PreToolUse': [{'matcher': '*', 'hooks': [hook]}]}}
    name = 'settings.json' if provider == 'claude' else 'hooks.json'
    files = {script: Path(__file__).with_name('wake_hook_client.py').read_bytes(),
             branch / name: json.dumps(config).encode('utf-8')}
    if provider == 'codex':
        files[branch / 'config.toml'] = b'[features]\nhooks = true\n'
    for target, contents in files.items():
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as output:
            output.write(contents)
    return ('--settings', str(branch / name)) if provider == 'claude' else ()


@contextmanager
def hook_socket(launch, directory, reports, *, container=None):
    require_hook_trust(launch.provider)
    if container is not None:  # the Windows sandbox this wake runs in
        from .win_pipe import Listener
        with Listener(directory / 'hook', container) as listener, _receive(listener, reports, PeerCredentials()):
            yield listener.name, install(launch.provider, directory / 'branch', listener.name, launch.shared)
        return
    # Keep the AF_UNIX path short even when the state root is deeply nested.
    with tempfile.TemporaryDirectory(prefix='bridge-hook-', dir='/tmp') as temp:
        with listen(Path(temp).resolve() / 'h', reports) as path:
            args = install(launch.provider, directory / 'branch', path, launch.shared)
            yield path, args
