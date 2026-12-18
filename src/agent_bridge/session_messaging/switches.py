"""Persistent operator switches; only trusted callers inject approval verification."""
import hashlib
import sqlite3
from pathlib import Path


class Switches:
    def __init__(self, path, audit, *, approval_verifier=lambda reference: False):
        self.path, self.audit, self.approval_verifier = Path(path), audit, approval_verifier
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS switches (scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL)')

    def _set(self, scope, enabled, approval_reference):
        if type(enabled) is not bool:
            raise ValueError('Expected boolean')
        if enabled and (not approval_reference or not self.approval_verifier(approval_reference)):
            raise ValueError('Verified approval required')
        with sqlite3.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT enabled FROM switches WHERE scope=?', (scope,)).fetchone()
            changed = bool(old and old[0]) != enabled
            if changed:
                db.execute('INSERT OR REPLACE INTO switches VALUES (?, ?)', (scope, int(enabled)))
        if changed:
            self.audit.append('switch_change', hashlib.sha256(scope.encode()).hexdigest(), 'on' if enabled else 'off')

    def set_global(self, enabled, approval_reference=None):
        self._set('global', enabled, approval_reference)

    def set_session(self, session, enabled, approval_reference=None):
        if not isinstance(session, str) or not session:
            raise ValueError('Session required')
        self._set('session:' + session, enabled, approval_reference)

    def global_enabled(self):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT enabled FROM switches WHERE scope='global'").fetchone()
        return bool(row and row[0])

    def is_enabled(self, session):
        if not isinstance(session, str) or not session:
            return False
        with sqlite3.connect(self.path) as db:
            rows = dict(db.execute('SELECT scope, enabled FROM switches WHERE scope IN (?, ?)', ('global', 'session:' + session)))
        return bool(rows.get('global') and rows.get('session:' + session))
