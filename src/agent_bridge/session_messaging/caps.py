"""Persistent, shared wake reservations. Construct with trusted operator settings."""
import hashlib
import time
from pathlib import Path
from types import MappingProxyType

from . import database


class Caps:
    DEFAULTS = MappingProxyType({'thread': 6, 'session_hour': 4, 'global_day': 30})

    def __init__(self, path, audit, settings=None, *, clock=time.time):
        self.path, self.audit, self.clock = Path(path), audit, clock
        supplied = dict(settings or {})
        if supplied.keys() - self.DEFAULTS.keys():
            raise ValueError('Unknown cap')
        limits = {**self.DEFAULTS, **supplied}
        if any(type(value) is not int or value < 0 for value in limits.values()):
            raise ValueError('Invalid cap')
        self._limits = MappingProxyType(limits)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with database.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS reservations (thread TEXT NOT NULL, session TEXT NOT NULL, created REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS continuations (thread TEXT NOT NULL, created REAL NOT NULL)')

    @property
    def limits(self):
        return self._limits

    def blocked_threads(self):
        with database.connect(self.path) as db:
            return [row[0] for row in db.execute('SELECT thread FROM reservations GROUP BY thread HAVING COUNT(*) >= ? * (1 + (SELECT COUNT(*) FROM continuations WHERE continuations.thread = reservations.thread))', (self._limits['thread'],))]

    def continue_thread(self, thread):
        if not isinstance(thread, str) or not thread:
            raise ValueError('Thread required')
        with database.connect(self.path, timeout=30) as db:
            db.execute('ATTACH DATABASE ? AS audit_db', (str(self.audit.path),))
            db.execute('BEGIN IMMEDIATE')
            count = db.execute('SELECT COUNT(*) FROM reservations WHERE thread=?', (thread,)).fetchone()[0]
            continuations = db.execute('SELECT COUNT(*) FROM continuations WHERE thread=?', (thread,)).fetchone()[0]
            if not count or self._limits['thread'] == 0 or count < self._limits['thread'] * (1 + continuations):
                raise ValueError('Thread is not blocked')
            now = self.clock()
            db.execute('INSERT INTO continuations VALUES (?, ?)', (thread, now))
            db.execute('INSERT INTO audit_db.audit VALUES (?, ?, ?, ?, ?)', ('thread_continue', hashlib.sha256(thread.encode()).hexdigest(), 'thread', now, 'bridge_non_approval'))

    def check_and_consume(self, thread, session):
        if not isinstance(thread, str) or not thread or not isinstance(session, str) or not session:
            raise ValueError('Thread and session required')
        now = self.clock()
        with database.connect(self.path, timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            counts = (
                db.execute('SELECT COUNT(*) FROM reservations WHERE thread=?', (thread,)).fetchone()[0] - self._limits['thread'] * db.execute('SELECT COUNT(*) FROM continuations WHERE thread=?', (thread,)).fetchone()[0],
                db.execute('SELECT COUNT(*) FROM reservations WHERE session=? AND created>?', (session, now - 3600)).fetchone()[0],
                db.execute('SELECT COUNT(*) FROM reservations WHERE created>?', (now - 86400,)).fetchone()[0],
            )
            reason = next((key for key, count in zip(self.DEFAULTS, counts) if count >= self._limits[key]), None)
            if reason is None:
                db.execute('INSERT INTO reservations VALUES (?, ?, ?)', (thread, session, now))
        if reason:
            self.audit.append('cap_refuse', hashlib.sha256(thread.encode()).hexdigest(), reason)
            return False
        return True

    def release(self, thread, session):
        """Give back the latest reservation of a wake that never started."""
        with database.connect(self.path, timeout=30) as db:
            db.execute('DELETE FROM reservations WHERE rowid = (SELECT MAX(rowid) FROM reservations '
                       'WHERE thread=? AND session=?)', (thread, session))
