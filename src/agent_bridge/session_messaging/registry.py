"""Internal registry. Verified launch paths are injected by the host."""
from dataclasses import dataclass
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3


@dataclass(frozen=True)
class SessionRecord:
    provider: str
    session_id: str
    provider_pid: int
    hook_pid: int
    launch_path: str
    cwd: str
    provider_start: str = ""


def pid_absent(pid):
    if os.name != 'posix':
        return False  # signal 0 would end a Windows process
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


class Registry:
    def __init__(self, path, audit, verified_paths=(), *, process_info=lambda pid: None, approval_verifier=lambda reference: False, providers=None, pid_absent=pid_absent):
        self.path, self.audit = Path(path), audit
        self.pid_absent = pid_absent
        self.process_info, self.approval_verifier = process_info, approval_verifier
        self.providers = providers if providers is not None else {'claude': ('read', {'read', 'write'}), 'codex': ('read-only', {'read-only', 'workspace-write'})}
        self.verified_paths = frozenset(verified_paths)
        self.verified_modes = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS sessions (provider TEXT, session_id TEXT UNIQUE, provider_pid INTEGER UNIQUE, hook_pid INTEGER, launch_path TEXT, cwd TEXT, provider_start TEXT, ceiling TEXT, act INTEGER, wake_tools TEXT)')

            columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
            for name, definition in (('opted_in', 'INTEGER NOT NULL DEFAULT 0'), ('label', 'TEXT'), ('task_record', 'TEXT'), ('ceiling_request', 'TEXT')):
                if name not in columns:
                    db.execute(f'ALTER TABLE sessions ADD COLUMN {name} {definition}')

    def _caller(self, record):
        return isinstance(record, SessionRecord) and self.lookup_caller(record.provider_pid) == record

    def opt_in(self, caller_record, label=None, task_record=None, *, ceiling_request=None):
        from . import screen
        if not self._caller(caller_record):
            raise ValueError('Unregistered caller')
        if label is not None and (not isinstance(label, str) or not screen.screen('', 'internal', {'label': label}).accepted):
            raise ValueError('Invalid label')
        if task_record is not None and (not isinstance(task_record, str) or not task_record or len(task_record) > 4096 or any(ord(c) < 32 for c in task_record)):
            raise ValueError('Invalid task record')
        if ceiling_request is not None and (not isinstance(ceiling_request, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', ceiling_request)):
            raise ValueError('Invalid ceiling request')
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE sessions SET opted_in=1, label=?, task_record=?, ceiling_request=? WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND launch_path=? AND cwd=? AND provider_start=?', (label, task_record, ceiling_request, *caller_record.__dict__.values()))

    def opt_out(self, caller_record):
        if not self._caller(caller_record):
            raise ValueError('Unregistered caller')
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE sessions SET opted_in=0 WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND launch_path=? AND cwd=? AND provider_start=?', tuple(caller_record.__dict__.values()))

    def is_opted_in(self, session_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT opted_in FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        return bool(row and row[0])

    def register(self, record, *, verified_mode=None):
        digest = hashlib.sha256(str(getattr(record, 'session_id', '')).encode()).hexdigest()
        if not isinstance(record, SessionRecord) or record.provider not in self.providers or not isinstance(record.session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', record.session_id) or type(record.provider_pid) is not int or record.provider_pid <= 0 or type(record.hook_pid) is not int or record.hook_pid <= 0 or not isinstance(record.launch_path, str) or not isinstance(record.cwd, str) or not record.cwd or not isinstance(record.provider_start, str) or not record.provider_start:
            self.audit.append('registration_refuse', digest, 'invalid')
            return False
        if verified_mode is None or verified_mode[0] != record.provider or not any(m(record.launch_path) if callable(m) else m == record.launch_path for m in self.verified_modes.get(verified_mode, ())):
            self.audit.append('registration_refuse', digest, 'unverified_launch_mode')
            return False
        try:
            with sqlite3.connect(self.path) as db:
                db.execute('BEGIN IMMEDIATE')
                old = db.execute('SELECT provider_pid, provider_start FROM sessions WHERE provider=? AND session_id=?', (record.provider, record.session_id)).fetchone()
                # A resumed session is a new process under the same id. Its old
                # row would block it from opting out, so replace it, opted out,
                # once that process has ended.
                if old and self._ended(*old):
                    db.execute('DELETE FROM sessions WHERE provider_pid=? AND provider_start=?', old)
                db.execute('INSERT INTO sessions(provider,session_id,provider_pid,hook_pid,launch_path,cwd,provider_start,ceiling,act,wake_tools) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)', (record.provider, record.session_id, record.provider_pid, record.hook_pid, record.launch_path, record.cwd, record.provider_start, self.providers[record.provider][0], '[]'))
        except sqlite3.IntegrityError:
            self.audit.append('registration_refuse', digest, 'duplicate')
            return False
        self.audit.append('registration_accept', digest)
        return True

    def _ended(self, pid, start):
        try:
            current = self.process_info(pid)
        except Exception:
            return False
        # No details can mean a live process that could not be read, so only
        # the kernel's word that the pid is gone counts as an exit.
        return self.pid_absent(pid) if current is None else current != start

    def lookup_session_by_pid(self, pid):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE provider_pid=?', (pid,)).fetchone()
        return SessionRecord(*row) if row else None

    def remove_stale_pid(self, pid, start):
        with sqlite3.connect(self.path) as db:
            db.execute('DELETE FROM sessions WHERE provider_pid=? AND provider_start=?', (pid, start))

    def request_ceiling(self, record, ceiling):
        if not self._caller(record) or (ceiling is not None and (not isinstance(ceiling, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', ceiling))):
            raise ValueError('Invalid ceiling request')
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE sessions SET ceiling_request=? WHERE provider_pid=? AND provider_start=?', (ceiling, record.provider_pid, record.provider_start))

    def lookup_caller(self, provider_pid):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE provider_pid=?', (provider_pid,)).fetchone()
        if not row:
            return None
        try:
            start = self.process_info(provider_pid)
        except Exception:
            return None
        return SessionRecord(*row) if start is not None and start == row[6] else None

    def lookup_session(self, session_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        return SessionRecord(*row) if row else None

    def settings(self, session_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT ceiling, act, wake_tools FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown session')
        return {'ceiling': row[0], 'act': bool(row[1]), 'wake_tools': json.loads(row[2])}

    def operator_settings(self, session_id, *, approval_reference, ceiling, act=False, wake_tools=()):
        # Only approval-receipt or direct-instruction host paths may inject the
        # verifier or call this method; never expose it to MCP or sessions.
        if not isinstance(approval_reference, str) or not approval_reference.strip() or not self.approval_verifier(approval_reference):
            raise ValueError('Approval reference required')
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT provider FROM sessions WHERE session_id=?', (session_id,)).fetchone()
            if not row or ceiling not in self.providers[row[0]][1] or type(act) is not bool or not isinstance(wake_tools, (list, tuple)) or any(not isinstance(t, str) or not t for t in wake_tools):
                raise ValueError('Invalid settings')
            db.execute('UPDATE sessions SET ceiling=?, act=?, wake_tools=? WHERE session_id=?', (ceiling, int(act), json.dumps(wake_tools), session_id))
