"""Persistent, shared wake reservations. Construct with trusted operator settings."""
import hashlib
import sqlite3
import time
from pathlib import Path
from types import MappingProxyType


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
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS reservations (thread TEXT NOT NULL, session TEXT NOT NULL, created REAL NOT NULL)')

    @property
    def limits(self):
        return self._limits

    def check_and_consume(self, thread, session):
        if not isinstance(thread, str) or not thread or not isinstance(session, str) or not session:
            raise ValueError('Thread and session required')
        now = self.clock()
        with sqlite3.connect(self.path, timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            counts = (
                db.execute('SELECT COUNT(*) FROM reservations WHERE thread=?', (thread,)).fetchone()[0],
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
