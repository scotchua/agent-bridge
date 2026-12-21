"""A wake-scoped Unix receiver for mandatory hooks (R19)."""

from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from types import MappingProxyType

from .broker import PeerCredentials
from .branches import private_directory


class HookReports:
    def __init__(self, wake, record, authenticate_peer):
        self.wake, self.record, self.authenticate_peer = wake, record, authenticate_peer
        self.credentials = {hook: secrets.token_hex(32) for hook in ('delegation_gate', 'approval_receipt')}

    def dispatch(self, pid, uid, report):
        if uid != os.geteuid() or not isinstance(report, dict):
            return False
        if set(report) != {'hook', 'credential', 'decision'}:
            return False
        hook, credential, decision = (report[key] for key in ('hook', 'credential', 'decision'))
        if not all(isinstance(value, str) for value in (hook, credential, decision)):
            return False
        expected = self.credentials.get(hook)
        if (expected is None or decision not in ('allow', 'deny') or not credential.isascii()
                or not hmac.compare_digest(expected, credential)):
            return False
        if not self.authenticate_peer(pid, self.wake, hook):
            return False
        # The report concerns only this wake. The receiver exposes no approval,
        # relay, general broker dispatch or caller-selected state path.
        return self.record(self.wake, hook, decision) is True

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
            except (OSError, ValueError, TypeError):
                return


@contextmanager
def listen(path, reports, *, peers=None):
    """The caller supplies a private parent and handles hook-only delivery."""
    path = Path(path)
    private_directory(path.parent)
    peers = peers or PeerCredentials()
    stopped = threading.Event()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(os.fspath(path))
        try:
            path.chmod(0o600)
            listener.listen(4)
            listener.settimeout(0.2)

            def accept_reports():
                while not stopped.is_set():
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        return
                    reports.serve(conn, peers)

            thread = threading.Thread(target=accept_reports, daemon=True)
            thread.start()
            try:
                yield path
            finally:
                stopped.set()
                thread.join()
        finally:
            path.unlink(missing_ok=True)


@contextmanager
def hook_socket(launch, wake, directory, transport=None):
    # Only a trusted host integration can supply this transport. In
    # particular, neither provider can receive the secrets through Launch.env.
    if transport is None:
        raise RuntimeError('R19 hook-only credential delivery is unavailable')
    with transport.bind(launch, wake) as binding:
        reports = HookReports(wake, binding.record, binding.authenticate_peer)
        with listen(directory / 'h', reports) as path, binding.install(
                path, MappingProxyType(reports.credentials)):
            yield path
