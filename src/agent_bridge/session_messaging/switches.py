"""Persistent operator switches; only trusted callers inject approval verification."""
import hashlib
from pathlib import Path

from . import database


# What a folder rule answers for a session that is not signed up at the moment.
WAITING = 'waiting'


class Switches:
    def __init__(self, path, audit, *, approval_verifier=lambda reference: False):
        self.path, self.audit, self.approval_verifier = Path(path), audit, approval_verifier
        # callable(session) -> whether the operator's folder list lets a session
        # be woken, or None when the list says nothing about it and only its own
        # switch counts. WAITING: not now, but it may sign up again. A session
        # shut off stays off either way.
        self.folder_rule = lambda session: None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with database.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS switches (scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(typeof(enabled) = 'integer' AND enabled IN (0, 1)))")

    def _set(self, scope, enabled, approval_reference):
        if type(enabled) is not bool:
            raise ValueError('Expected boolean')
        if enabled and (not approval_reference or not self.approval_verifier(approval_reference)):
            raise ValueError('Verified approval required')
        with database.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT enabled FROM switches WHERE scope=?', (scope,)).fetchone()
            changed = (old is None or type(old[0]) is not int or old[0] not in (0, 1) or bool(old[0]) != enabled)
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
        with database.connect(self.path) as db:
            row = db.execute("SELECT enabled FROM switches WHERE scope='global'").fetchone()
        return bool(row and type(row[0]) is int and row[0] == 1)

    def _own_switch(self, session):
        """False when switched off, else the session's own switch: True or None."""
        own = 'session:' + session
        with database.connect(self.path) as db:
            rows = dict(db.execute('SELECT scope, enabled FROM switches WHERE scope IN (?, ?)', ('global', own)))
        on = lambda key: type(rows.get(key)) is int and rows[key] == 1
        if not on('global') or (own in rows and not on(own)):
            return False
        return True if own in rows else None

    def is_enabled(self, session):
        return self.standing(session) is True

    def standing(self, session):
        """True when a session may be woken, WAITING when only its sign-up is
        missing, else False. One look, so a sign-up in between cannot be
        mistaken for a stop."""
        if not isinstance(session, str) or not session:
            return False
        if self._own_switch(session) is False:
            return False
        ruling = self.folder_rule(session)
        # Read last: "off" may have come while the folder rule was looked up.
        own = self._own_switch(session)
        if own is False:
            return False
        if ruling == WAITING:
            return WAITING
        return own is True if ruling is None else ruling is True
