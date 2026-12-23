"""Operator-owned negative-test records for wake transports.

Only the trusted offline/live test runner should write this store. It is not a
broker or MCP operation. Unknown channels and unpinned versions fail closed.
"""
from dataclasses import dataclass
import hashlib
import inspect
import json
import os
import shutil
import re
from pathlib import Path

from . import database
from .registry import SessionRecord


@dataclass(frozen=True)
class Route:
    channel: str
    origin_kind: str | None
    eligible: bool = True


ROUTES = {
    'codex_queue': Route('codex live queue', 'bridge', False),
    'codex_resume': Route('codex exec resume stdin', None),
    # Keep the stored route key. The channel and launch fingerprint invalidate old evidence.
    'claude_resume': Route('claude -p with the message on stdin', None),
    'peer_rounds': Route('headless resume stdin', None),
}
HUMAN_ORIGINS = frozenset(('composer', 'bridge', 'remote control', 'composer injection'))


def adapter_fingerprint(adapter, provider_version, route, executable, provider, *, ceiling=None, cwd=None):
    if not isinstance(provider_version, str) or not provider_version.strip():
        raise ValueError('A pinned provider version is required')
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError('A verified absolute executable path is required')
    prompt = '__agent_bridge_provenance_prompt__'
    # S1R-11 round 2: the record carries the real session folder, so the
    # launch folder the adapter derives from it is what the evidence binds.
    record = SessionRecord(provider, 'synthetic-session', 1, 2, executable, cwd or '/synthetic-cwd')
    if ceiling is None:
        from .providers import PROVIDER_CONFIG
        ceiling = PROVIDER_CONFIG.get(provider, {}).get('default_ceiling')
    if not isinstance(ceiling, str) or not ceiling:
        raise ValueError('A default ceiling is required')
    launch = adapter.build(record, prompt, ceiling)
    runner = adapter.runner
    identity = runner.provenance_identity()
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError('A runner identity is required')
    resolve = getattr(runner, 'provider_executable', None)
    resolved = (resolve(launch) if resolve is not None
                else shutil.which(launch.argv[0], path=launch.env.get('PATH', '')))
    if not resolved:
        raise ValueError('Launch executable cannot be resolved')
    resolved = os.path.realpath(resolved)
    with open(resolved, 'rb') as binary:
        executable_digest = hashlib.file_digest(binary, 'sha256').hexdigest()
    runner_cls = type(runner)
    cls = type(adapter)
    payload = {'class': cls.__module__ + '.' + cls.__qualname__,
               'source': inspect.getsource(inspect.getmodule(cls)),
               'route': [route.channel, route.origin_kind, route.eligible],
               'executable': executable, 'version': provider_version,
               'argv': [arg.replace(prompt, '<prompt>') for arg in launch.argv],
               'stdin': bool(launch.stdin), 'provider': provider, 'ceiling': ceiling,
               'runner': [runner_cls.__module__ + '.' + runner_cls.__qualname__, identity],
               'resolved': [resolved, executable_digest],
               # S1R-11: the launch folder can select project configuration
               # (Claude's wake_dir), so evidence is bound to it as well.
               'cwd': os.path.realpath(launch.cwd) if launch.cwd else None,
               'env': sorted((k, hashlib.sha256(v.encode()).hexdigest()) for k, v in launch.env.items())}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def revoke(path, route):
    """A failed check removes what earlier ones recorded for the route."""
    if os.path.exists(path):
        with database.connect(path) as db:
            db.execute('DELETE FROM negative_tests_by_folder WHERE route=?', (route,))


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
        with database.connect(self.path) as db:
            # Evidence is keyed by session folder too (S1R-11); old rows are not honoured.
            db.execute('CREATE TABLE IF NOT EXISTS negative_tests_by_folder (route TEXT NOT NULL, provider TEXT NOT NULL, cwd TEXT NOT NULL, fingerprint TEXT NOT NULL, evidence_digest TEXT NOT NULL, PRIMARY KEY (route, provider, cwd))')

    @staticmethod
    def _folder(cwd):
        return os.path.realpath(cwd) if cwd else ''

    def fingerprint(self, route, provider, cwd=None):
        if self.provider_routes.get(provider) != route:
            raise KeyError((route, provider))
        return adapter_fingerprint(self.adapter, self.versions[route], self.routes[route], self.executable_paths[route], provider,
                                   ceiling=self.default_ceilings.get(provider), cwd=self._folder(cwd) or None)

    def route_enabled(self, route, provider, cwd=None):
        entry = self.routes.get(route)
        if route == 'codex_queue' or not entry or not entry.eligible or entry.origin_kind is not None:
            return False
        try:
            fingerprint = self.fingerprint(route, provider, cwd)
            with database.connect(self.path) as db:
                row = db.execute('SELECT fingerprint, evidence_digest FROM negative_tests_by_folder WHERE route=? AND provider=? AND cwd=?', (route, provider, self._folder(cwd))).fetchone()
            return bool(row and row[0] == fingerprint and re.fullmatch(r'[0-9a-f]{64}', row[1]))
        except Exception:
            return False

    def record_negative_test(self, route, provider, fingerprint, evidence_digest, cwd=None):
        """Trusted test runner only; evidence is a SHA-256 digest, never text."""
        if self.provider_routes.get(provider) != route or route not in self.routes or any(not isinstance(x, str) or not re.fullmatch(r'[0-9a-f]{64}', x) for x in (fingerprint, evidence_digest)):
            raise ValueError('Invalid negative-test record')
        with database.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO negative_tests_by_folder VALUES (?, ?, ?, ?, ?)', (route, provider, self._folder(cwd), fingerprint, evidence_digest))
