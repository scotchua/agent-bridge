"""Operator-owned negative-test records for wake transports.

Only the trusted offline/live test runner should write this store. It is not a
broker or MCP operation. Unknown channels and unpinned versions fail closed.
"""
from dataclasses import dataclass
import hashlib
import inspect
import json
from .registry import SessionRecord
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


def adapter_fingerprint(adapter, provider_version, route, executable, provider, *, ceiling=None):
    if not isinstance(provider_version, str) or not provider_version.strip():
        raise ValueError('A pinned provider version is required')
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError('A verified absolute executable path is required')
    prompt = '__agent_bridge_provenance_prompt__'
    record = SessionRecord(provider, 'synthetic-session', 1, 2, executable, '/synthetic-cwd')
    if ceiling is None:
        from .providers import PROVIDER_CONFIG
        ceiling = PROVIDER_CONFIG.get(provider, {}).get('default_ceiling')
    if not isinstance(ceiling, str) or not ceiling:
        raise ValueError('A default ceiling is required')
    launch = adapter.build(record, prompt, ceiling)
    cls = type(adapter)
    payload = {'class': cls.__module__ + '.' + cls.__qualname__,
               'source': inspect.getsource(inspect.getmodule(cls)),
               'route': [route.channel, route.origin_kind, route.eligible],
               'executable': executable, 'version': provider_version,
               'argv': [arg.replace(prompt, '<prompt>') for arg in launch.argv],
               'stdin': bool(launch.stdin), 'env_keys': sorted(launch.env)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class ProvenanceGate:
    def __init__(self, path, adapter, provider_versions, *, routes=None, provider_routes=None, executable_paths=None, default_ceilings=None):
        self.path, self.adapter = Path(path), adapter
        self.default_ceilings = dict(default_ceilings or {})
        self.versions = dict(provider_versions)
        self.executable_paths = dict(executable_paths or {})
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
        # Provider-neutral: the provider is whichever one routes here; the
        # synthetic launch uses that provider's configured default ceiling.
        provider = next((p for p, r in sorted(self.provider_routes.items()) if r == route), None)
        if provider is None:
            raise KeyError(route)
        return adapter_fingerprint(self.adapter, self.versions[route], self.routes[route], self.executable_paths[route], provider,
                                   ceiling=self.default_ceilings.get(provider))

    def route_enabled(self, route):
        entry = self.routes.get(route)
        if route == 'codex_queue' or not entry or not entry.eligible or entry.origin_kind is not None:
            return False
        try:
            fingerprint = self.fingerprint(route)
            with sqlite3.connect(self.path) as db:
                row = db.execute('SELECT fingerprint, evidence_digest FROM negative_tests WHERE route=?', (route,)).fetchone()
            return bool(row and row[0] == fingerprint and re.fullmatch(r'[0-9a-f]{64}', row[1]))
        except (KeyError, OSError, TypeError, ValueError, RuntimeError, AttributeError, sqlite3.Error):
            return False

    def record_negative_test(self, route, fingerprint, evidence_digest):
        """Trusted test runner only; evidence is a SHA-256 digest, never text."""
        if route not in self.routes or any(not isinstance(x, str) or not re.fullmatch(r'[0-9a-f]{64}', x) for x in (fingerprint, evidence_digest)):
            raise ValueError('Invalid negative-test record')
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO negative_tests VALUES (?, ?, ?)', (route, fingerprint, evidence_digest))
