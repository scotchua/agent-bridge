"""Minimal bridge audit records; content and identifiers never enter this store."""
import json
import sqlite3
import time
from pathlib import Path

from . import database

_EVENTS = {'registration_accept', 'registration_refuse', 'message_submit', 'wake_egress',
           'message_refuse', 'message_deliver', 'wake_failure', 'wake_release', 'wake_enable', 'cap_refuse', 'thread_continue', 'switch_change', 'wake_refuse', 'folder_change'}
_REASONS = {'', 'unverified_path', 'unverified_launch_mode', 'suspected_forgery', 'unknown_session', 'duplicate', 'invalid', 'classification',
            'connect_allowed', 'connect_denied', 'original_changed', 'safety_unavailable', 'hook_report_missing', 'tool_denied', 'r19_hook_trust',
            'marker', 'termination_unconfirmed', 'deletion_unconfirmed', 'size', 'metadata', 'identifier', 'secret', 'screen error', 'thread', 'session_hour', 'global_day', 'on', 'off', 'switch_off', 'provenance_unverified', 'usage_cap', 'usage_missing', 'no_model_call', 'input_bound', 'session_busy'}


class Audit:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with database.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS audit (event TEXT, digest TEXT, reason TEXT, created REAL, provenance TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS wake_egress (host TEXT, path TEXT, size INTEGER, decision TEXT)')
            db.execute('''CREATE TABLE IF NOT EXISTS wake_egress_refusals
                          (reason TEXT NOT NULL, fields TEXT NOT NULL)''')
            db.executescript('''CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT, 'append only'); END;
                CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT, 'append only'); END;
                CREATE TRIGGER IF NOT EXISTS wake_egress_no_update BEFORE UPDATE ON wake_egress BEGIN SELECT RAISE(ABORT, 'append only'); END;
                CREATE TRIGGER IF NOT EXISTS wake_egress_no_delete BEFORE DELETE ON wake_egress BEGIN SELECT RAISE(ABORT, 'append only'); END;
                CREATE TRIGGER IF NOT EXISTS wake_egress_refusals_no_update BEFORE UPDATE ON wake_egress_refusals BEGIN SELECT RAISE(ABORT, 'append only'); END;
                CREATE TRIGGER IF NOT EXISTS wake_egress_refusals_no_delete BEFORE DELETE ON wake_egress_refusals BEGIN SELECT RAISE(ABORT, 'append only'); END;''')

    def egress(self, host, path, size, allowed, *, reason='transport', fields=()):
        with database.connect(self.path) as db:
            if allowed:
                db.execute('INSERT INTO wake_egress VALUES (?, ?, ?, ?)', (host, path, size, 'allow'))
            else:
                db.execute('INSERT INTO wake_egress_refusals VALUES (?, ?)', (reason, json.dumps(fields)))

    def egress_refusals(self):
        with database.connect(self.path) as db:
            return [{'reason': reason, 'fields': json.loads(fields)} for reason, fields in
                    db.execute('SELECT reason, fields FROM wake_egress_refusals ORDER BY rowid')]

    def append(self, event, digest='', reason=''):
        if event not in _EVENTS or reason not in _REASONS or (digest and (len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest))):
            raise ValueError('Invalid audit record')
        with database.connect(self.path) as db:
            db.execute('INSERT INTO audit VALUES (?, ?, ?, ?, ?)', (event, digest, reason, time.time(), 'bridge_non_approval'))

    def records(self):
        with database.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM audit ORDER BY rowid')]


def is_approval_evidence(record):
    """No bridge or restored session data establishes trusted human origin."""
    return False
