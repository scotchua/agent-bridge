"""Operator-owned negative-test records for wake transports.

Only the trusted offline/live test runner should write this store. It is not a
broker or MCP operation. Unknown channels and unpinned versions fail closed.
"""
from dataclasses import dataclass
import hashlib
import inspect
import re
import sqlite3
from pathlib import Path


@dataclass(frozen=True)
class Route:
    channel: str
    origin_kind: str | None
    eligible: bool = True


ROUTES = {
    'codex_queue': Route('codex live queue', 'bridge', False),
    'codex_resume': Route('codex exec resume stdin', None),
    'claude_resume': Route('claude -p --resume', None),
    'peer_rounds': Route('headless resume stdin', None),
}
HUMAN_ORIGINS = frozenset(('composer', 'bridge', 'remote control', 'composer injection'))


def adapter_fingerprint(adapter, provider_version):
    if not isinstance(provider_version, str) or not provider_version.strip():
        raise ValueError('A pinned provider version is required')
    # Include the entire adapter class: helper and run changes can affect launch.
    source = inspect.getsource(inspect.getmodule(type(adapter)))
    return hashlib.sha256((source + '\0' + provider_version).encode()).hexdigest()


class ProvenanceGate:
    def __init__(self, path, adapter, provider_versions, *, routes=None, provider_routes=None):
        self.path, self.adapter = Path(path), adapter
        self.versions = dict(provider_versions)
        self.routes = dict(ROUTES)
        if routes:
            if set(routes) & set(ROUTES):
                raise ValueError('Built-in routes cannot be redefined')
            self.routes.update(routes)
        self.provider_routes = dict(provider_routes or {'codex': 'codex_resume', 'claude': 'claude_resume'})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS negative_tests (route TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, evidence_digest TEXT NOT NULL)')

    def fingerprint(self, route):
        return adapter_fingerprint(self.adapter, self.versions[route])

    def route_enabled(self, route):
        entry = self.routes.get(route)
        if route == 'codex_queue' or not entry or not entry.eligible or entry.origin_kind is not None:
            return False
        try:
            fingerprint = self.fingerprint(route)
            with sqlite3.connect(self.path) as db:
                row = db.execute('SELECT fingerprint, evidence_digest FROM negative_tests WHERE route=?', (route,)).fetchone()
            return bool(row and row[0] == fingerprint and re.fullmatch(r'[0-9a-f]{64}', row[1]))
        except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            return False

    def record_negative_test(self, route, fingerprint, evidence_digest):
        """Trusted test runner only; evidence is a SHA-256 digest, never text."""
        if route not in self.routes or any(not isinstance(x, str) or not re.fullmatch(r'[0-9a-f]{64}', x) for x in (fingerprint, evidence_digest)):
            raise ValueError('Invalid negative-test record')
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO negative_tests VALUES (?, ?, ?)', (route, fingerprint, evidence_digest))
