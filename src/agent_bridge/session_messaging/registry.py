"""Internal registry. Verified launch paths are injected by the host."""
from dataclasses import dataclass
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3

from . import database


@dataclass(frozen=True)
class SessionRecord:
    provider: str
    session_id: str
    provider_pid: int
    hook_pid: int
    launch_path: str
    cwd: str
    provider_start: str = ""


@dataclass(frozen=True)
class Announcement:
    """A verified process said it is switching to a session that its own record
    does not name yet. It grants nothing: it only holds wakes back."""
    provider: str
    session_id: str
    provider_pid: int
    hook_pid: int
    provider_start: str
    announced: float


ANNOUNCEMENT_CAP = 256
EARLIER_RUN = 'earlier run '  # before the start of a process that ended with it


def pid_absent(pid):
    if os.name == 'nt':  # signal 0 would end a Windows process
        from . import win_process
        return win_process.absent(pid)
    if os.name != 'posix':
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


class Registry:
    def __init__(self, path, audit, verified_paths=(), *, process_info=lambda pid: None, approval_verifier=lambda reference: False, providers=None, pid_absent=pid_absent, run=None):
        self.path, self.audit = Path(path), audit
        self.pid_absent = pid_absent
        self.process_info, self.approval_verifier = process_info, approval_verifier
        self.providers = providers if providers is not None else {'claude': ('read', {'read', 'write'}), 'codex': ('read-only', {'read-only', 'workspace-write'})}
        self.verified_paths = frozenset(verified_paths)
        self.verified_modes = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with database.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS sessions (provider TEXT, session_id TEXT UNIQUE, provider_pid INTEGER UNIQUE, hook_pid INTEGER, launch_path TEXT, cwd TEXT, provider_start TEXT, ceiling TEXT, act INTEGER, wake_tools TEXT)')

            columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
            for name, definition in (('opted_in', 'INTEGER NOT NULL DEFAULT 0'), ('label', 'TEXT'), ('task_record', 'TEXT'), ('ceiling_request', 'TEXT')):
                if name not in columns:
                    db.execute(f'ALTER TABLE sessions ADD COLUMN {name} {definition}')
            # Kept here so the listener and the delivery worker both see it.
            db.execute('CREATE TABLE IF NOT EXISTS announcements (provider_pid INTEGER PRIMARY KEY, provider TEXT, session_id TEXT, hook_pid INTEGER, provider_start TEXT, announced REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS registry_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            if run is None:
                # Rows of this unnamed run must not count as an earlier one's.
                db.execute("DELETE FROM registry_meta WHERE key='run'")
        if run is not None:
            self._begin_run(run)

    def _begin_run(self, run):
        """After a restart of the computer, no row's process is running, and
        its number and start may be another's. The sessions stay, as closed.
        Without a stored run nothing tells of a restart, so the rows stay."""
        with database.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT value FROM registry_meta WHERE key='run'").fetchone()
            if row is not None and row[0] != run:
                db.execute('UPDATE sessions SET provider_start=? || provider_start WHERE provider_start NOT LIKE ?', (EARLIER_RUN, EARLIER_RUN + '%'))
                db.execute('DELETE FROM announcements')
            if row is None or row[0] != run:
                db.execute("INSERT OR REPLACE INTO registry_meta VALUES ('run', ?)", (run,))

    def announce(self, note, opened=False):
        """Keep the latest announcement of each process. Past the cap, only
        processes that have ended lose theirs: dropping a live one would let a
        wake start beside a person. There is one row a process, so the table
        stays bounded by the processes that are running. ``opened`` also ends
        the session's earlier sign-up, in the same transaction."""
        if not isinstance(note.session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', note.session_id):
            return False
        with database.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR REPLACE INTO announcements(provider,session_id,provider_pid,hook_pid,provider_start,announced) VALUES (?, ?, ?, ?, ?, ?)', tuple(note.__dict__.values()))
            if opened:
                db.execute('UPDATE sessions SET opted_in=0 WHERE provider=? AND session_id=?', (note.provider, note.session_id))
            pids = [row[0] for row in db.execute('SELECT provider_pid FROM announcements')]
            if len(pids) > ANNOUNCEMENT_CAP:
                db.executemany('DELETE FROM announcements WHERE provider_pid=?',
                               [(pid,) for pid in pids if pid != note.provider_pid and self.pid_absent(pid)])
        return True

    def announcements(self, provider_pid=None):
        query = 'SELECT provider, session_id, provider_pid, hook_pid, provider_start, announced FROM announcements'
        with database.connect(self.path) as db:
            rows = (db.execute(query) if provider_pid is None
                    else db.execute(query + ' WHERE provider_pid=?', (provider_pid,))).fetchall()
        return [Announcement(*row) for row in rows]

    def drop_announcement(self, note):
        """Remove exactly this one; a newer one from the same process stays."""
        with database.connect(self.path) as db:
            db.execute('DELETE FROM announcements WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND provider_start=? AND announced=?', tuple(note.__dict__.values()))

    def opened(self, provider, session_id):
        """A person opened this session again: it signs up again before use."""
        with database.connect(self.path) as db:
            db.execute('UPDATE sessions SET opted_in=0 WHERE provider=? AND session_id=?', (provider, session_id))

    def opted_in_as(self, record):
        """Whether this very record, not only its session id, is opted in."""
        with database.connect(self.path) as db:
            row = db.execute('SELECT opted_in FROM sessions WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND launch_path=? AND cwd=? AND provider_start=?', tuple(record.__dict__.values())).fetchone()
        return bool(row and row[0])

    def reopened(self, note, record):
        """Remove the note, and the opt-in the session had before it was left."""
        with database.connect(self.path) as db:
            db.execute('UPDATE sessions SET opted_in=0 WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND launch_path=? AND cwd=? AND provider_start=?', tuple(record.__dict__.values()))
            db.execute('DELETE FROM announcements WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND provider_start=? AND announced=?', tuple(note.__dict__.values()))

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
        with database.connect(self.path) as db:
            db.execute('UPDATE sessions SET opted_in=1, label=?, task_record=?, ceiling_request=? WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND launch_path=? AND cwd=? AND provider_start=?', (label, task_record, ceiling_request, *caller_record.__dict__.values()))

    def opt_out(self, caller_record):
        if not self._caller(caller_record):
            raise ValueError('Unregistered caller')
        with database.connect(self.path) as db:
            db.execute('UPDATE sessions SET opted_in=0 WHERE provider=? AND session_id=? AND provider_pid=? AND hook_pid=? AND launch_path=? AND cwd=? AND provider_start=?', tuple(caller_record.__dict__.values()))

    def is_opted_in(self, session_id):
        with database.connect(self.path) as db:
            row = db.execute('SELECT opted_in FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        return bool(row and row[0])

    def register(self, record, *, verified_mode=None, replaces=None, moved=lambda record: False):
        """``replaces`` is this same process's row under its previous session
        id. It goes in the same transaction, so a refusal keeps it. ``moved``
        says whether another row's live process now holds another session."""
        digest = hashlib.sha256(str(getattr(record, 'session_id', '')).encode()).hexdigest()
        if not isinstance(record, SessionRecord) or record.provider not in self.providers or not isinstance(record.session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', record.session_id) or type(record.provider_pid) is not int or record.provider_pid <= 0 or type(record.hook_pid) is not int or record.hook_pid <= 0 or not isinstance(record.launch_path, str) or not isinstance(record.cwd, str) or not record.cwd or not isinstance(record.provider_start, str) or not record.provider_start:
            self.audit.append('registration_refuse', digest, 'invalid')
            return False
        if replaces is not None and (not isinstance(replaces, SessionRecord) or (replaces.provider, replaces.provider_pid, replaces.provider_start) != (record.provider, record.provider_pid, record.provider_start)):
            self.audit.append('registration_refuse', digest, 'invalid')
            return False
        if verified_mode is None or verified_mode[0] != record.provider or not any(m(record.launch_path) if callable(m) else m == record.launch_path for m in self.verified_modes.get(verified_mode, ())):
            self.audit.append('registration_refuse', digest, 'unverified_launch_mode')
            return False
        try:
            with database.connect(self.path) as db:
                db.execute('BEGIN IMMEDIATE')
                if replaces is not None:
                    db.execute('DELETE FROM sessions WHERE provider=? AND session_id=? AND provider_pid=? AND provider_start=?', (replaces.provider, replaces.session_id, replaces.provider_pid, replaces.provider_start))
                old = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE provider=? AND session_id=?', (record.provider, record.session_id)).fetchone()
                old = SessionRecord(*old) if old else None
                # A resumed session is a new process under the same id. Its old
                # row would block it from opting out, so replace it, opted out,
                # once that process has ended or moved on to another session.
                if old and (self._ended(old.provider_pid, old.provider_start) or moved(old) is True):
                    db.execute('DELETE FROM sessions WHERE provider_pid=? AND provider_start=?', (old.provider_pid, old.provider_start))
                db.execute('INSERT INTO sessions(provider,session_id,provider_pid,hook_pid,launch_path,cwd,provider_start,ceiling,act,wake_tools) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)', (record.provider, record.session_id, record.provider_pid, record.hook_pid, record.launch_path, record.cwd, record.provider_start, self.providers[record.provider][0], '[]'))
                # Only this session's own note. Another one says that a person is
                # opening that session in this process, which still holds.
                db.execute('DELETE FROM announcements WHERE provider_pid=? AND session_id=?', (record.provider_pid, record.session_id))
        except sqlite3.IntegrityError:
            self.audit.append('registration_refuse', digest, 'duplicate')
            return False
        self.audit.append('registration_accept', digest)
        return True

    def _ended(self, pid, start):
        if start.startswith(EARLIER_RUN):
            return True
        try:
            current = self.process_info(pid)
        except Exception:
            return False
        # No details can mean a live process that could not be read, so only
        # the kernel's word that the pid is gone counts as an exit.
        return self.pid_absent(pid) if current is None else current != start

    def lookup_session_by_pid(self, pid):
        with database.connect(self.path) as db:
            row = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE provider_pid=?', (pid,)).fetchone()
        return SessionRecord(*row) if row else None

    def remove_stale_pid(self, pid, start):
        with database.connect(self.path) as db:
            db.execute('DELETE FROM sessions WHERE provider_pid=? AND provider_start=?', (pid, start))

    def request_ceiling(self, record, ceiling):
        if not self._caller(record) or (ceiling is not None and (not isinstance(ceiling, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', ceiling))):
            raise ValueError('Invalid ceiling request')
        with database.connect(self.path) as db:
            db.execute('UPDATE sessions SET ceiling_request=? WHERE provider_pid=? AND provider_start=?', (ceiling, record.provider_pid, record.provider_start))

    def lookup_caller(self, provider_pid):
        with database.connect(self.path) as db:
            row = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE provider_pid=?', (provider_pid,)).fetchone()
        if not row:
            return None
        try:
            start = self.process_info(provider_pid)
        except Exception:
            return None
        return SessionRecord(*row) if start is not None and start == row[6] else None

    def lookup_session(self, session_id):
        with database.connect(self.path) as db:
            row = db.execute('SELECT provider, session_id, provider_pid, hook_pid, launch_path, cwd, provider_start FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        return SessionRecord(*row) if row else None

    def settings(self, session_id):
        with database.connect(self.path) as db:
            row = db.execute('SELECT ceiling, act, wake_tools FROM sessions WHERE session_id=?', (session_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown session')
        return {'ceiling': row[0], 'act': bool(row[1]), 'wake_tools': json.loads(row[2])}

    def operator_settings(self, session_id, *, approval_reference, ceiling, act=False, wake_tools=()):
        # Only approval-receipt or direct-instruction host paths may inject the
        # verifier or call this method; never expose it to MCP or sessions.
        if not isinstance(approval_reference, str) or not approval_reference.strip() or not self.approval_verifier(approval_reference):
            raise ValueError('Approval reference required')
        with database.connect(self.path) as db:
            row = db.execute('SELECT provider FROM sessions WHERE session_id=?', (session_id,)).fetchone()
            if not row or ceiling not in self.providers[row[0]][1] or type(act) is not bool or not isinstance(wake_tools, (list, tuple)) or any(not isinstance(t, str) or not t for t in wake_tools):
                raise ValueError('Invalid settings')
            db.execute('UPDATE sessions SET ceiling=?, act=?, wake_tools=? WHERE session_id=?', (ceiling, int(act), json.dumps(wake_tools), session_id))
