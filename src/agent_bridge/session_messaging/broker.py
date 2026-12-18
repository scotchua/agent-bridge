"""Disabled-by-default local identity broker. No launcher starts this service."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
import subprocess
import sys
import threading

MODES = frozenset(('desktop', 'tui', 'headless', 'resume', 'nested'))


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    start: str
    executable: str
    argv: tuple[str, ...]


class ProcessTable:
    def get(self, pid):
        try:
            if sys.platform.startswith('linux'):
                root = Path('/proc') / str(pid)
                stat = (root / 'stat').read_text().rsplit(')', 1)[1].split()
                return Process(pid, int(stat[1]), stat[19], os.readlink(root / 'exe'), tuple(x.decode(errors='surrogateescape') for x in (root / 'cmdline').read_bytes().split(b'\0') if x))
            # ps exposes the kernel's process data; lstart is stable for the process lifetime.
            output = subprocess.check_output(['ps', '-p', str(pid), '-o', 'ppid=', '-o', 'lstart=', '-o', 'command='], text=True, stderr=subprocess.DEVNULL).strip().split(None, 6)
            if len(output) != 7:
                return None
            import shlex
            argv = tuple(shlex.split(output[6]))
            # macOS ps command is not a trustworthy executable path. Fail closed.
            return None
        except (OSError, ValueError, subprocess.SubprocessError, IndexError):
            return None


class PeerCredentials:
    def pid(self, sock):
        if sys.platform.startswith('linux'):
            return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[0]
        if sys.platform == 'darwin':
            return struct.unpack('i', sock.getsockopt(0, 2, 4))[0]  # SOL_LOCAL, LOCAL_PEERPID
        raise OSError('peer pid unavailable')


@dataclass(frozen=True)
class Provider:
    matches: object  # callable(executable) -> bool
    store: object  # callable(session_id) -> bool
    classifier: object  # callable(process, ancestor processes) -> iterable of modes


class IdentityBroker:
    def __init__(self, registry, providers, verified_launch_paths=(), process_table=None, peer_credentials=None):
        self.registry, self.providers = registry, dict(providers)
        self.verified = dict(verified_launch_paths) if not isinstance(verified_launch_paths, dict) else verified_launch_paths
        self.registry.verified_modes = self.verified
        self.processes = process_table or ProcessTable()
        self.peers = peer_credentials or PeerCredentials()
        self.lock = threading.RLock()

    def _chain(self, pid):
        seen = set()
        while type(pid) is int and pid > 0 and pid not in seen:
            seen.add(pid)
            process = self.processes.get(pid)
            if process is None or process.pid != pid:
                break
            yield process
            pid = process.ppid

    def _provider(self, process):
        matches = [name for name, config in self.providers.items() if config.matches(process.executable)]
        return matches[0] if len(matches) == 1 else None

    def _refuse(self, reason, session_id=''):
        digest = hashlib.sha256(str(session_id).encode()).hexdigest()
        self.registry.audit.append('registration_refuse', digest, reason)
        return False

    def start_hook(self, hook_pid, session_id):
        from .registry import SessionRecord
        with self.lock:
            chain = list(self._chain(hook_pid))
            for index, process in enumerate(chain[1:], 1):
                name = self._provider(process)
                if name:
                    break
            else:
                return self._refuse('invalid', session_id)
            old = self.registry.lookup_session_by_pid(process.pid)
            if old and old.provider_start == process.start:
                return self._refuse('suspected_forgery', session_id)
            try:
                modes = set(self.providers[name].classifier(process, tuple(chain[index + 1:])))
                if len(modes) != 1 or not modes <= MODES:
                    return self._refuse('unverified_launch_mode', session_id)
                mode = next(iter(modes))
                matchers = self.verified.get((name, mode), ())
                if not any(m(process.executable) if callable(m) else m == process.executable for m in matchers):
                    return self._refuse('unverified_launch_mode', session_id)
                if not self.providers[name].store(session_id):
                    return self._refuse('unknown_session', session_id)
            except Exception:
                return self._refuse('invalid', session_id)
            if old:
                self.registry.remove_stale_pid(process.pid, old.provider_start)
            record = SessionRecord(name, session_id, process.pid, hook_pid, process.executable, '/', process.start)
            return self.registry.register(record, verified_mode=(name, mode))

    def identity(self, caller_pid):
        for process in self._chain(caller_pid):
            name = self._provider(process)
            if name:
                record = self.registry.lookup_caller(process.pid)
                return record if record and record.provider == name and record.provider_start == process.start else None
        return None

    def dispatch(self, pid, request):
        if not isinstance(request, dict):
            return {'ok': False}
        action = request.get('action')
        if action == 'start_hook':
            return {'ok': self.start_hook(pid, request.get('session_id'))}
        record = self.identity(pid)
        if not record:
            return {'ok': False}
        try:
            if action in ('register', 'update'):
                if not self.providers[record.provider].store(record.session_id):
                    return {'ok': False}
                self.registry.opt_in(record, request.get('label'), request.get('task_record'))
                self.registry.request_ceiling(record, request.get('ceiling_request'))
            elif action == 'deregister':
                self.registry.opt_out(record)
            elif action == 'identity':
                return {'ok': True, 'provider': record.provider, 'session_id': record.session_id}
            else:
                return {'ok': False}
            return {'ok': True}
        except (ValueError, TypeError):
            return {'ok': False}

    def serve_connection(self, conn):
        try:
            pid = self.peers.pid(conn)
            data = b''
            while b'\n' not in data and len(data) <= 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            if len(data) > 65536 or b'\n' not in data:
                return
            result = self.dispatch(pid, json.loads(data.split(b'\n', 1)[0]))
            conn.sendall(json.dumps(result).encode() + b'\n')
        except (OSError, ValueError, TypeError):
            return

    def bind(self, path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.listen()
            return sock
        except BaseException:
            sock.close()
            raise
