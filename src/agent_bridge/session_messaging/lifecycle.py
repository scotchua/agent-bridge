"""Durable wake lifecycle. Host supplies process, store and approval interfaces.

ProcessTree exposes find(wake), terminate(wake, found), confirm_none_survive(wake).
BranchStore exposes create(wake), delete(wake), verify_gone(wake).
Only trusted operator paths may supply the approval verifier.
"""
from contextlib import closing
from enum import Enum
import hashlib
import json
import sqlite3
import time
from pathlib import Path

from . import database, file_lock


class WakeState(str, Enum):
    REGISTERED = 'registered'
    LAUNCHING = 'launching'
    RUNNING = 'running'
    ENDED = 'ended'
    CLEANED = 'cleaned'
    RELEASED = 'released'
    RELEASED_POSSIBLE = 'released with possible child'


FAILED_PROBE = object()


def probe_active_wake(path, session):
    """S1R-3: read-only probe returning the active wake id, None when no wake
    is active, or FAILED_PROBE when the store exists but cannot be read."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        return _active_wake(path, session)
    except sqlite3.Error:
        return FAILED_PROBE


def cancel_probed_wake(cancel_path, session, wake, seen):
    """S1R-3: write the request for exactly the wake the hook was told about.
    When the probe could not read which, it is for any wake there was at
    ``seen``, the time of the probe, and never for a later one."""
    wake = wake if isinstance(wake, str) else None
    with closing(_cancel_db(cancel_path)) as db, db:
        db.execute('INSERT INTO cancel_requests_v2 VALUES (?, ?, ?)', (session, wake, seen))
    return True


def session_has_active_wake(path, session):
    """S1R-3: read-only lease probe for the broker, which runs in another
    process and never takes lifecycle ownership. Fails closed to True when
    the store exists but cannot be read, so a human start still cancels."""
    path = Path(path)
    if not path.exists():
        return False
    try:
        # S1R-41: an escaped file URI, so a path with ? or # cannot change the mode.
        with database.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            return bool(db.execute("SELECT 1 FROM wakes WHERE session=? AND state NOT IN ('released', 'released with possible child')", (session,)).fetchone())
    except sqlite3.Error:
        return True


def _cancel_db(path):
    import os
    path = Path(path)
    if not path.exists():
        # S1R-41: private like the other state stores.
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    os.chmod(path, 0o600)
    db = sqlite3.connect(path, timeout=30)
    # S1R-3: a request names the wake it was meant for (NULL only when the
    # broker could not read which wake was active).
    db.execute('CREATE TABLE IF NOT EXISTS cancel_requests_v2 (session TEXT NOT NULL, wake TEXT, requested REAL NOT NULL)')
    return db


def request_cancel(path, session, clock=time.time, wake=None):
    """Durable cancel request for the coordinator."""
    with closing(_cancel_db(path)) as db, db:
        db.execute('INSERT INTO cancel_requests_v2 VALUES (?, ?, ?)', (session, wake, clock()))


def _active_wake(lifecycle_path, session):
    path = Path(lifecycle_path)
    if not path.exists():
        return None
    with database.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
        row = db.execute("SELECT wake FROM wakes WHERE session=? AND state NOT IN ('released', 'released with possible child')", (session,)).fetchone()
    return row[0] if row else None


def cancel_active_wake(cancel_path, lifecycle_path, session, clock=time.time):
    """S1R-3: the broker's lease probe and cancel write as one step under
    the cancel store's write lock. The request names the wake that was
    active, so it can never cancel a later wake. Returns True when a wake was
    active (or the lifecycle store was unreadable, which fails toward the
    person with a request any wake started before it honours)."""
    with closing(_cancel_db(cancel_path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        try:
            wake = _active_wake(lifecycle_path, session)
        except sqlite3.Error:
            db.execute('INSERT INTO cancel_requests_v2 VALUES (?, NULL, ?)', (session, clock()))
            return True
        if wake is None:
            return False
        db.execute('INSERT INTO cancel_requests_v2 VALUES (?, ?, ?)', (session, wake, clock()))
        return True


def _take(db, session, wake, created, own_only=False):
    if wake is None:
        honoured = bool(db.execute('SELECT 1 FROM cancel_requests_v2 WHERE session=?', (session,)).fetchone())
        db.execute('DELETE FROM cancel_requests_v2 WHERE session=?', (session,))
        return honoured
    if own_only:
        # S1R-3: a wake that already released its lease removes only rows
        # naming it. Unattributed rows may belong to a successor wake.
        return db.execute('DELETE FROM cancel_requests_v2 WHERE session=? AND wake=?', (session, wake)).rowcount > 0
    created = created if created is not None else 0
    match = 'session=? AND (wake=? OR (wake IS NULL AND requested>=?))'
    honoured = bool(db.execute('SELECT 1 FROM cancel_requests_v2 WHERE ' + match, (session, wake, created)).fetchone())
    db.execute('DELETE FROM cancel_requests_v2 WHERE ' + match, (session, wake, created))
    # A row naming another wake can only ever match that wake, so this wake
    # never deletes it: no clock comparison can tell a successor's row from a
    # predecessor's. Each wake removes its own rows when it drains, so the
    # only rows left behind are late writes for an already released wake, one
    # per such race, which match nothing. Unattributed rows older than this
    # wake belong to earlier wakes and are stale.
    db.execute('DELETE FROM cancel_requests_v2 WHERE session=? AND wake IS NULL AND requested<?',
               (session, created))
    return honoured


def take_cancel_request(path, session, wake=None, created=None, own_only=False):
    """Consume the session's requests; True if one applies to this wake."""
    if not Path(path).exists():
        return False
    with closing(_cancel_db(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        return _take(db, session, wake, created, own_only)


class CancelGate:
    """S1R-3: holds the cancel store's write lock while the launch decision
    is made. A broker request committed before the gate is seen here; one
    the broker tries to write meanwhile waits for the gate and is then seen
    by the run's watcher."""
    def __init__(self, path, session, wake, created):
        self.args, self.path, self.db = (session, wake, created), path, None

    def __enter__(self):
        self.db = _cancel_db(self.path)
        self.db.execute('BEGIN IMMEDIATE')
        return _take(self.db, *self.args)

    def __exit__(self, kind, value, tb):
        try:
            if kind is None:
                self.db.commit()
            else:
                self.db.rollback()
        finally:
            self.db.close()
        return False


class Lifecycle:
    def __init__(self, path, audit, processes, branches, *, clock=time.time,
                 approval_verifier=lambda wake, reference: False, run=None):
        self.path, self.audit = Path(path), audit
        self.processes, self.branches = processes, branches
        self.clock, self.approval_verifier = clock, approval_verifier
        self.ready = False
        self.accounting_recover = None
        self._before = frozenset()  # wakes that ended with an earlier run of the computer
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = open(str(self.path.resolve()) + '.lock', 'a+b')
        try:
            file_lock.take(self._lock)
        except OSError:
            self._lock.close()
            raise RuntimeError('Lifecycle database already owned') from None
        with database.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS wakes (wake TEXT PRIMARY KEY, session TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL)')
            db.execute("DROP INDEX IF EXISTS active_wake")
            db.execute("CREATE UNIQUE INDEX active_wake ON wakes(session) WHERE state NOT IN ('released', 'released with possible child')")
            db.execute("CREATE TABLE IF NOT EXISTS held_releases (wake TEXT PRIMARY KEY, receipt TEXT NOT NULL, processes TEXT NOT NULL, released REAL NOT NULL)")
            db.execute('CREATE TABLE IF NOT EXISTS accounting_pending (wake TEXT PRIMARY KEY, provider TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS disabled (session TEXT PRIMARY KEY, reason TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS unbound_launches (wake TEXT PRIMARY KEY)')
            # S1R-9/S1R-32: a store written before durable accounting existed
            # has no schema marker. Only then, every unreleased wake that may
            # have run (running, launching, ended, cleaned) is treated as
            # missing usage. Current stores record accounting at 'launching',
            # so a wake that crashed before launch is never backfilled.
            db.execute('CREATE TABLE IF NOT EXISTS lifecycle_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            # S1R-37: durable record that a wake reached launching, so a wake
            # that never launched is known to have no process to scan.
            db.execute('CREATE TABLE IF NOT EXISTS launched_wakes (wake TEXT PRIMARY KEY)')
            # Launches whose runner has not yet reached process creation.
            db.execute('CREATE TABLE IF NOT EXISTS unspawned_wakes (wake TEXT PRIMARY KEY)')
            if not db.execute("SELECT 1 FROM lifecycle_meta WHERE key='accounting_schema'").fetchone():
                db.execute("INSERT OR IGNORE INTO accounting_pending SELECT wake, 'unknown' FROM wakes WHERE state IN ('running', 'launching', 'ended', 'cleaned')")
                db.execute("INSERT OR IGNORE INTO launched_wakes SELECT wake FROM wakes WHERE state IN ('running', 'launching', 'ended', 'cleaned')")
                db.execute("INSERT INTO lifecycle_meta VALUES ('accounting_schema', '1')")
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='started_wakes'").fetchone():
                # An older store cannot tell a start from an intent, so its
                # messages stay delivered rather than run twice.
                db.execute('CREATE TABLE started_wakes AS SELECT wake FROM launched_wakes')
                db.execute('CREATE UNIQUE INDEX started_wake ON started_wakes(wake)')
            # Kept until released, as a recovery can be cut short.
            db.execute('CREATE TABLE IF NOT EXISTS earlier_run_wakes (wake TEXT PRIMARY KEY)')
            active = "SELECT wake FROM wakes WHERE state NOT IN ('released', 'released with possible child')"
            db.execute(f'DELETE FROM earlier_run_wakes WHERE wake NOT IN ({active})')
            last = db.execute("SELECT value FROM lifecycle_meta WHERE key='run'").fetchone()
            if run is not None and (last is None or last[0] != run):
                if last is not None:
                    db.execute(f'INSERT OR IGNORE INTO earlier_run_wakes {active}')
                db.execute("INSERT OR REPLACE INTO lifecycle_meta VALUES ('run', ?)", (run,))
            elif run is None:
                # Wakes of this unnamed run must not count as an earlier one's.
                db.execute("DELETE FROM lifecycle_meta WHERE key='run'")
            self._before = frozenset(row[0] for row in db.execute('SELECT wake FROM earlier_run_wakes'))
        self.recover()

    def close(self):
        self.ready = False
        if not self._lock.closed:
            self._lock.close()

    def acquire(self, session, wake):
        if not self.ready or not session or not wake:
            return False
        try:
            with database.connect(self.path) as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM disabled WHERE session=?', (session,)).fetchone():
                    return False
                db.execute('INSERT INTO wakes VALUES (?, ?, ?, ?)', (wake, session, 'registered', self.clock()))
        except sqlite3.IntegrityError:
            return False
        try:
            self.branches.create(wake)
        except Exception:
            self.finish(wake)
            return False
        return True

    def created(self, wake):
        with database.connect(self.path) as db:
            row = db.execute('SELECT created FROM wakes WHERE wake=?', (wake,)).fetchone()
        return row[0] if row else None

    def active_wakes(self, session=None):
        with database.connect(self.path) as db:
            if session is None:
                rows = db.execute("SELECT wake FROM wakes WHERE state NOT IN ('released', 'released with possible child')").fetchall()
            else:
                rows = db.execute("SELECT wake FROM wakes WHERE session=? AND state NOT IN ('released', 'released with possible child')", (session,)).fetchall()
        return [row[0] for row in rows]

    def running(self, wake):
        if self._lock.closed:
            raise RuntimeError('Lifecycle is closed')
        with database.connect(self.path) as db:
            cur = db.execute("UPDATE wakes SET state='running' WHERE wake=? AND state='registered'", (wake,))
            if cur.rowcount != 1:
                raise ValueError('Wake is not registered')

    def launching(self, wake, provider, reports_spawn=False):
        """reports_spawn: the runner promises to call spawning() before it
        creates a process. Until then, a crash is known to have left none."""
        with database.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute("UPDATE wakes SET state='launching' WHERE wake=? AND state='running'", (wake,))
            if cur.rowcount != 1:
                return False
            db.execute('INSERT INTO accounting_pending VALUES (?,?)', (wake, provider))
            db.execute('INSERT OR IGNORE INTO launched_wakes VALUES (?)', (wake,))
            if reports_spawn:
                db.execute('INSERT OR IGNORE INTO unspawned_wakes VALUES (?)', (wake,))
        return True

    def spawning(self, wake):
        with database.connect(self.path) as db:
            db.execute('DELETE FROM unspawned_wakes WHERE wake=?', (wake,))

    def not_started(self, wake):
        """Undo launching when it is certain that no process was created."""
        with database.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("UPDATE wakes SET state='running' WHERE wake=? AND state='launching'", (wake,)).rowcount != 1:
                raise ValueError('Wake is not launching')
            db.execute('DELETE FROM accounting_pending WHERE wake=?', (wake,))
            db.execute('DELETE FROM launched_wakes WHERE wake=?', (wake,))
            db.execute('DELETE FROM unspawned_wakes WHERE wake=?', (wake,))

    def was_started(self, wake):
        """Whether the provider could have received the message. Its input is
        withheld until handing_over() has committed this."""
        with database.connect(self.path) as db:
            return db.execute('SELECT 1 FROM started_wakes WHERE wake=?', (wake,)).fetchone() is not None

    def launched(self, wake):
        with database.connect(self.path) as db:
            cur = db.execute("UPDATE wakes SET state='running' WHERE wake=? AND state='launching'", (wake,))
            if cur.rowcount != 1:
                raise ValueError('Wake is not launching')

    def handing_over(self, wake):
        """Right before the provider gets its input: from here on the message
        counts as received."""
        with database.connect(self.path) as db:
            db.execute('INSERT OR IGNORE INTO started_wakes VALUES (?)', (wake,))

    def hold_unconfirmed(self, wake):
        with database.connect(self.path) as db:
            row = db.execute('SELECT session FROM wakes WHERE wake=?', (wake,)).fetchone()
            db.execute('INSERT OR IGNORE INTO unbound_launches VALUES (?)', (wake,))
        return self._fail(wake, row[0], 'termination_unconfirmed')

    def accounting_done(self, wake):
        with database.connect(self.path) as db:
            db.execute('DELETE FROM accounting_pending WHERE wake=?', (wake,))

    def _fail(self, wake, session, reason):
        with database.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO disabled VALUES (?, ?)', (session, reason))
        self.audit.append('wake_failure', hashlib.sha256(wake.encode()).hexdigest(), reason)
        return False

    def finish(self, wake, outcome=None):
        if self._lock.closed:
            raise RuntimeError('Lifecycle is closed')
        if outcome not in (None, 'reply_posted', 'reply_failed', 'cancelled', 'timed_out', 'tool_denied'):
            raise ValueError('Invalid outcome')
        with database.connect(self.path) as db:
            row = db.execute('SELECT session,state FROM wakes WHERE wake=?', (wake,)).fetchone()
        if not row:
            raise ValueError('Unknown wake')
        session, state = row
        try:
            WakeState(state)
        except ValueError:
            return self._fail(wake, session, 'invalid')
        if state in ('released', 'released with possible child'):
            return True
        with database.connect(self.path) as db:
            if db.execute('SELECT 1 FROM unbound_launches WHERE wake=?', (wake,)).fetchone():
                return False
        if state in ('registered', 'running', 'launching'):
            from .tracker import MarkerUnavailable
            with database.connect(self.path) as db:
                launched = bool(db.execute('SELECT 1 FROM launched_wakes WHERE wake=?', (wake,)).fetchone())
            try:
                # A restart of the computer ended all the wake had, and its
                # process numbers may be another program's by now.
                if wake not in self._before:
                    found = self.processes.find(wake)
                    self.processes.terminate(wake, found)
                    if not self.processes.confirm_none_survive(wake):
                        return self._fail(wake, session, 'termination_unconfirmed')
            except MarkerUnavailable:
                # S1R-37: no marker because no process was ever launched.
                # A launched wake without a marker stays held.
                if launched:
                    return self._fail(wake, session, 'termination_unconfirmed')
            except Exception:
                return self._fail(wake, session, 'termination_unconfirmed')
            with database.connect(self.path) as db:
                db.execute("UPDATE wakes SET state='ended' WHERE wake=?", (wake,))
        if wake in self._before and not self.was_started(wake):
            self.accounting_done(wake)  # it never got the message, so it used nothing
        with database.connect(self.path) as db:
            pending = db.execute('SELECT provider FROM accounting_pending WHERE wake=?', (wake,)).fetchone()
        if pending:
            if self.accounting_recover is None:
                return False
            try:
                self.accounting_recover(wake, session, pending[0])
                self.accounting_done(wake)
            except Exception:
                return self._fail(wake, session, 'usage_missing')
        self._check_original(wake, session)
        try:
            self.branches.delete(wake)
            if not self.branches.verify_gone(wake):
                return self._fail(wake, session, 'deletion_unconfirmed')
        except Exception:
            return self._fail(wake, session, 'deletion_unconfirmed')
        with database.connect(self.path) as db:
            db.execute("UPDATE wakes SET state='cleaned' WHERE wake=?", (wake,))
            db.execute("UPDATE wakes SET state='released' WHERE wake=? AND state='cleaned'", (wake,))
        self.audit.append('wake_release', hashlib.sha256(wake.encode()).hexdigest())
        return True

    def _check_original(self, wake, session):
        verify = getattr(self.branches, 'verify_original', None)
        if verify is not None:
            try:
                unchanged = verify(wake)
            except Exception:
                unchanged = False
            if not unchanged:
                self._fail(wake, session, 'original_changed')

    def recover(self):
        if self._lock.closed:
            raise RuntimeError('Lifecycle is closed')
        self.ready = False
        with database.connect(self.path) as db:
            wakes = [r[0] for r in db.execute("SELECT wake FROM wakes WHERE state NOT IN ('released', 'released with possible child')")]
        for wake in wakes:
            # Recheck known previously ended trees after a crash.
            with database.connect(self.path) as db:
                db.execute("UPDATE wakes SET state='registered' WHERE wake=? AND state IN ('ended', 'cleaned')", (wake,))
                unspawned = db.execute("SELECT 1 FROM unspawned_wakes JOIN wakes USING (wake) WHERE wake=? AND state='launching'", (wake,)).fetchone()
            if unspawned:
                # The crash came before any process: nothing ran or was billed.
                self.not_started(wake)
            with database.connect(self.path) as db:
                # Its worker is gone and never gave it the message, so it used
                # nothing. 'unknown': an older store, which cannot tell.
                db.execute("DELETE FROM accounting_pending WHERE wake=? AND provider != 'unknown' "
                           'AND wake NOT IN (SELECT wake FROM started_wakes)', (wake,))
            self.finish(wake)
        self.ready = True

    def release_held(self, wake, receipt_reference):
        if self._lock.closed:
            raise RuntimeError('Lifecycle is closed')
        if not receipt_reference or not self.approval_verifier(wake, receipt_reference):
            raise ValueError('Verified approval required')
        with database.connect(self.path) as db:
            row = db.execute("SELECT session,state FROM wakes WHERE wake=?", (wake,)).fetchone()
        if not row or row[1] not in ('registered', 'running', 'launching'):
            raise ValueError('Wake lease is not held')
        with database.connect(self.path) as db:
            held = db.execute("SELECT 1 FROM disabled WHERE session=? AND reason='termination_unconfirmed'", (row[0],)).fetchone()
        with database.connect(self.path) as db:
            unbound = bool(db.execute('SELECT 1 FROM unbound_launches WHERE wake=?', (wake,)).fetchone()) or row[1] == 'launching'
            pending = db.execute('SELECT provider FROM accounting_pending WHERE wake=?', (wake,)).fetchone()
        if not held and not unbound:
            raise ValueError('Wake lease is not held for unconfirmed termination')
        if not unbound and pending:
            raise ValueError('Wake accounting is pending')
        from .tracker import MarkerUnavailable
        unverifiable = False
        try:
            found = [] if wake in self._before else self.processes.find(wake)
        except MarkerUnavailable:
            # S1R-23: binding failed before any marker was stored, so absence
            # cannot be verified at all. Only an unbound launch may proceed,
            # on the verified approval, and it is recorded as unverifiable.
            if not unbound:
                raise
            found, unverifiable = [], True
        # S1R-39: a verified release covers processes that cannot be
        # attributed (marker_only, responsibility_unknown); they are recorded
        # as possible children. Bound or unreadable-bound processes still block.
        # Round 2: an unbound launch (including a wake left in launching) may
        # release over responsibility_unknown survivors only; a marker_only
        # survivor there may be the provider itself and must be ended first.
        if (unbound and any(p.reason != 'responsibility_unknown' for p in found)) or any(p.reason not in ('marker_only', 'responsibility_unknown') for p in found):
            raise ValueError('Bound processes remain')
        if unbound:
            if self.accounting_recover is None:
                raise ValueError('Wake accounting is pending')
            self.accounting_recover(wake, row[0], pending[0] if pending else 'unknown')
            self.accounting_done(wake)
        remaining = [{'pid': p.pid, 'start': p.start, 'executable': p.executable} for p in found]
        if unverifiable:
            remaining = [{'unverifiable': 'no launch marker was recorded'}]
        self._check_original(wake, row[0])
        self.branches.delete(wake)
        if not self.branches.verify_gone(wake):
            raise ValueError('Branch deletion unconfirmed')
        with database.connect(self.path) as db:
            db.execute('DELETE FROM unbound_launches WHERE wake=?', (wake,))
            db.execute('INSERT INTO held_releases VALUES (?,?,?,?)',
                       (wake, receipt_reference, json.dumps(remaining), self.clock()))
            db.execute("UPDATE wakes SET state='released with possible child' WHERE wake=?", (wake,))
        self.audit.append('wake_release', hashlib.sha256(wake.encode()).hexdigest())
        return True

    def release_disabled(self, session, approval_reference):
        if self._lock.closed:
            raise RuntimeError('Lifecycle is closed')
        if not approval_reference or not self.approval_verifier(session, approval_reference):
            raise ValueError('Verified approval required')
        with database.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM wakes WHERE session=? AND state NOT IN ('released', 'released with possible child')", (session,)).fetchone():
                raise ValueError('Wake lease remains held')
            db.execute('DELETE FROM disabled WHERE session=?', (session,))
        self.audit.append('wake_enable', hashlib.sha256(session.encode()).hexdigest())
