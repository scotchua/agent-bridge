"""Persistent, ancestry-bound process tracking for a wake (internal_nonclient)."""
import ctypes
import json
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import struct
import sys

MARKER_VAR = 'AGENT_BRIDGE_WAKE_MARKER'
CONFIRM_SCANS = 8
# Windows has one way to end a process, and it cannot be ignored.
KILL = getattr(signal, 'SIGKILL', signal.SIGTERM)


def new_marker():
    return secrets.token_hex(16)


def _pid_alive(pid):
    """True unless the kernel reports the pid gone (unknown counts as alive)."""
    if sys.platform == 'win32':
        from . import win_process
        return not win_process.absent(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True
    return True


def launch_env(base_env, marker):
    return {**base_env, MARKER_VAR: marker}


def enumerate_pids():
    if sys.platform == 'win32':
        from . import win_process
        return win_process.enumerate_pids()
    if sys.platform.startswith('linux'):
        return [int(name) for name in os.listdir('/proc') if name.isdigit()]
    if sys.platform == 'darwin':
        lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.proc_listallpids.restype = ctypes.c_int
        count = lib.proc_listallpids(None, 0)
        if count < 0:
            raise OSError(ctypes.get_errno(), 'proc_listallpids')
        while True:
            buf = (ctypes.c_int * (count + 256))()
            got = lib.proc_listallpids(buf, ctypes.sizeof(buf))
            if got < 0:
                raise OSError(ctypes.get_errno(), 'proc_listallpids')
            if got < len(buf):
                return [pid for pid in buf[:got] if pid > 0]
            count = got * 2
    raise NotImplementedError('process enumeration unavailable')


def read_env(pid):
    if sys.platform == 'win32':
        from . import win_process
        return win_process.environment(pid)
    try:
        if sys.platform.startswith('linux'):
            data = (Path('/proc') / str(pid) / 'environ').read_bytes().split(b'\0')
        elif sys.platform == 'darwin':
            lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
            lib.sysctl.restype = ctypes.c_int
            mib = (ctypes.c_int * 3)(1, 49, pid)
            size = ctypes.c_size_t()
            if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) or not 4 <= size.value <= 16 * 1024 * 1024:
                return None
            buf = ctypes.create_string_buffer(size.value)
            if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
                return None
            raw = buf.raw[:size.value]
            argc = struct.unpack_from('i', raw)[0]
            pos = raw.index(b'\0', 4) + 1
            while pos < len(raw) and raw[pos] == 0:
                pos += 1
            parts = raw[pos:].split(b'\0')
            if argc < 0 or len(parts) <= argc or any(not part for part in parts[:argc]):
                return None
            data = parts[argc:]
        else:
            return None
        return {os.fsdecode(k): os.fsdecode(v) for part in data if b'=' in part for k, v in [part.split(b'=', 1)]}
    except (OSError, ValueError, struct.error, OverflowError):
        return None


class MarkerSource:
    # Whether a match is the system's own answer, not something a process
    # could have copied.
    kernel = False

    def contained(self, marker):
        """Whether the system itself holds this wake's processes together."""
        return False

    def ended(self, marker):
        """Whether all of this wake is known to have ended with an earlier run
        of the computer, whatever now has its processes' numbers."""
        return False

    def marker_for(self, process):
        raise NotImplementedError

    def matches(self, pid, marker):
        raise NotImplementedError


class EnvMarkerSource(MarkerSource):
    def __init__(self, reader=read_env):
        self.reader = reader

    def marker_for(self, process):
        env = self.reader(process.pid)
        return env.get(MARKER_VAR) if env else None

    def matches(self, pid, marker):
        env = self.reader(pid)
        return bool(env and env.get(MARKER_VAR) == marker)


class LinuxMarkerSource(EnvMarkerSource):
    """Linux: a sandboxed wake is the processes in its own process-number
    space, which none can leave. Anything else has only its environment."""

    def contained(self, marker):
        from . import linux_sandbox
        return linux_sandbox.is_marker(marker)

    def ended(self, marker):
        from . import linux_sandbox
        return self.contained(marker) and linux_sandbox.ended(marker)

    def marker_for(self, process):
        from . import linux_sandbox
        return linux_sandbox.marker(process.pid) or super().marker_for(process)

    def matches(self, pid, marker):
        if not self.contained(marker):
            return super().matches(pid, marker)
        from . import linux_sandbox
        return linux_sandbox.contains(marker, pid)

    def stop(self, marker):
        from . import linux_sandbox
        linux_sandbox.stop(marker)


class JobMarkerSource(MarkerSource):
    """Windows: a wake is the processes in its job object. A process cannot
    leave the job, and the job's end is the end of them all."""
    kernel = True

    def contained(self, marker):
        return True

    def marker_for(self, process):
        from . import win_sandbox
        return win_sandbox.job_name(process.pid)

    def matches(self, pid, marker):
        from . import win_sandbox
        return pid in win_sandbox.members(marker)

    def stop(self, marker):
        from . import win_sandbox
        win_sandbox.stop(marker)


class ResponsibleMarkerSource(MarkerSource):
    kernel = True

    def __init__(self, table, library=None, alive=None):
        self.table = table
        self.alive = alive or _pid_alive
        try:
            lib = library if library is not None else ctypes.CDLL('/usr/lib/libSystem.B.dylib')
            self.responsible = lib.responsibility_get_pid_responsible_for_pid
            self.responsible.argtypes = [ctypes.c_int]
            self.responsible.restype = ctypes.c_int
        except (OSError, AttributeError):
            self.responsible = None

    def marker_for(self, process):
        return json.dumps([process.pid, str(process.start)], separators=(',', ':'))

    def matches(self, pid, marker):
        try:
            root, start = json.loads(marker)
            current = self.table.get(root)
            if self.responsible is None:
                return None
            result = self.responsible(pid)
            if result <= 0:
                # No answer. A process that exited mid-scan is not a
                # survivor; one still present stays unknown.
                # S1R-7 round 2: a failed metadata read is not proof of exit;
                # only the kernel saying the pid is gone is.
                return False if self.table.get(pid) is None and not self.alive(pid) else None
            if result != root:
                return False
            if current is not None and current.pid == root and str(current.start) == start:
                return True
            if current is not None and current.pid == root:
                # The root PID now belongs to a different process. That
                # process, and anything started after it, is responsible to
                # the newcomer, not to our wake.
                candidate = self.table.get(pid)
                if pid == root or (candidate is not None and _started_after(candidate.start, current.start)):
                    return False
            # S1R-7: the root is unreadable, gone or reused, so this child's
            # responsibility cannot be confirmed. Unknown counts as surviving.
            return None
        except Exception:
            return None


class MarkerUnavailable(ValueError):
    """No durable marker was ever stored for this wake, so it cannot be scanned."""


@dataclass(frozen=True)
class ProcessMatch:
    pid: int
    start: str
    executable: str
    reason: str


def _started_after(child, parent):
    try:
        child, parent = Decimal(str(child)), Decimal(str(parent))
        return child.is_finite() and parent.is_finite() and child > parent
    except InvalidOperation:
        return False


class WakeProcessTree:
    def __init__(self, table, enumerate_pids, read_env, signal_fn, *, store, clock, sleep, grace=5.0, interval=0.5, marker_source=None):
        if grace < 0 or interval <= 0:
            raise ValueError('invalid timing')
        self.table, self.enumerate_pids, self.read_env, self.signal_fn = table, enumerate_pids, read_env, signal_fn
        self.store, self.clock, self.sleep, self.grace, self.interval = store, clock, sleep, grace, interval
        self.marker_source = marker_source or (
            ResponsibleMarkerSource(table) if sys.platform == 'darwin' else
            JobMarkerSource() if sys.platform == 'win32' else LinuxMarkerSource(read_env))
        self.bound, self.markers = {}, {}
        # (pid, start) -> wake for the roots this instance launched. Kept in
        # memory only: a stored pair is not proof after a restart.
        self.launched = {}
        with closing(sqlite3.connect(self.store)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS tracker_bound (wake TEXT NOT NULL, pid INTEGER NOT NULL, start TEXT NOT NULL, PRIMARY KEY(wake,pid,start))')
            db.execute('CREATE TABLE IF NOT EXISTS tracker_unconfirmed (wake TEXT NOT NULL, pid INTEGER NOT NULL, start TEXT NOT NULL, PRIMARY KEY(wake,pid,start))')
            db.execute('CREATE TABLE IF NOT EXISTS tracker_markers (wake TEXT PRIMARY KEY, marker TEXT NOT NULL)')

    def load(self, wake):
        with closing(sqlite3.connect(self.store)) as db, db:
            self.bound[wake] = set(db.execute('SELECT pid,start FROM tracker_bound WHERE wake=?', (wake,)))
            row = db.execute('SELECT marker FROM tracker_markers WHERE wake=?', (wake,)).fetchone()
        if row:
            self.markers[wake] = row[0]
        else:
            self.markers.pop(wake, None)
        return self.bound[wake]

    def _ensure(self, wake):
        if wake not in self.bound:
            self.load(wake)

    def bind_launch(self, wake, pid):
        self._ensure(wake)
        process = self.table.get(pid)
        if process is None or process.pid != pid:
            raise ValueError('launch process unavailable')
        marker = self.marker_source.marker_for(process)
        if not marker:
            raise ValueError('launch marker unavailable')
        if wake in self.markers and self.markers[wake] != marker:
            raise ValueError('wake marker mismatch')
        with closing(sqlite3.connect(self.store)) as db, db:
            db.execute('INSERT OR REPLACE INTO tracker_markers VALUES (?,?)', (wake, marker))
            db.execute('INSERT OR IGNORE INTO tracker_bound VALUES (?,?,?)', (wake, pid, str(process.start)))
        self.markers[wake] = marker
        self.bound[wake].add((pid, str(process.start)))
        self.launched[pid, str(process.start)] = wake

    def launched_by_us(self, pid, start):
        """True only for a wake root this tracker itself launched."""
        if (pid, str(start)) in self.launched:
            return True
        # In a sandbox the root is a small program that starts Claude.
        return any(self._contained(wake) and self.marker_source.matches(pid, self.markers[wake])
                   for wake in set(self.launched.values()))

    def _contained(self, wake):
        return wake in self.markers and self.marker_source.contained(self.markers[wake])

    def _over(self, pid, wake):
        """Whether what has an unreadable number cannot be a running process of
        this wake: it has exited and runs nothing, or the system lists all of
        the wake's processes and it is not one. Only a Windows job lists the
        process we started too; on Linux that one is outside the sandbox."""
        try:
            return (self.table.is_zombie(pid) is True
                    or (self.marker_source.kernel and self._contained(wake)
                        and self.marker_source.matches(pid, self.markers[wake]) is False))
        except Exception:
            return False

    def scan(self, wake, marker):
        self._ensure(wake)
        if not marker or (wake in self.markers and self.markers[wake] != marker):
            raise ValueError('wake marker missing or mismatched')
        if wake not in self.markers:
            with closing(sqlite3.connect(self.store)) as db, db:
                db.execute('INSERT INTO tracker_markers VALUES (?,?)', (wake, marker))
            self.markers[wake] = marker
        if self.marker_source.ended(marker):
            return []
        processes = {}
        unreadable = set()
        for pid in self.enumerate_pids():
            p = self.table.get(pid)
            if p is None:
                # Windows still lists an ended process that someone holds.
                if sys.platform != 'win32' or _pid_alive(pid):
                    unreadable.add(pid)
            elif p.pid == pid:
                processes[pid] = p
        bound = self.bound[wake]
        with closing(sqlite3.connect(self.store)) as db, db:
            remembered = set(db.execute('SELECT pid,start FROM tracker_unconfirmed WHERE wake=?', (wake,)))
        added = set()
        while True:
            new = {(p.pid, str(p.start)) for p in processes.values()
                   if (p.pid, str(p.start)) not in bound and (
                       (p.ppid in processes and (p.ppid, str(processes[p.ppid].start)) in bound))}
            if not new:
                break
            bound.update(new)
            added.update(new)
        if added:
            with closing(sqlite3.connect(self.store)) as db, db:
                db.executemany('INSERT OR IGNORE INTO tracker_bound VALUES (?,?,?)', [(wake, pid, start) for pid, start in added])
                db.executemany('DELETE FROM tracker_unconfirmed WHERE wake=? AND pid=? AND start=?', [(wake, pid, start) for pid, start in added])
            remembered.difference_update(added)
        result = [ProcessMatch(pid, start, '', 'unreadable_bound')
                  for pid, start in bound if pid in unreadable and not self._over(pid, wake)]
        result.extend(ProcessMatch(pid, start, '', 'marker_only')
                      for pid, start in remembered if pid in unreadable and not self._over(pid, wake))
        for p in processes.values():
            pair = (p.pid, str(p.start))
            if pair in bound:
                result.append(ProcessMatch(p.pid, str(p.start), os.path.basename(p.executable), 'bound'))
            else:
                uncertain_parent = p.ppid in unreadable and any(pid == p.ppid for pid, _ in bound)
                try:
                    matches = self.marker_source.matches(p.pid, marker)
                except Exception:
                    matches = None
                if matches is None and self._over(p.pid, wake):
                    continue  # it exited during this scan
                if pair in remembered or uncertain_parent or matches is not False:
                    reason = 'responsibility_unknown' if matches is None else ('unconfirmed' if uncertain_parent else 'marker_only')
                    result.append(ProcessMatch(p.pid, str(p.start), os.path.basename(p.executable), reason))
                    with closing(sqlite3.connect(self.store)) as db, db:
                        db.execute('INSERT OR IGNORE INTO tracker_unconfirmed VALUES (?,?,?)', (wake, *pair))
        if isinstance(self.marker_source, ResponsibleMarkerSource) and self.marker_source.responsible is None:
            result.append(ProcessMatch(0, '', '', 'responsibility_unknown'))
        return result

    def find(self, wake):
        self._ensure(wake)
        if wake not in self.markers:
            raise MarkerUnavailable('wake marker unavailable')
        return self.scan(wake, self.markers[wake])

    def proves_descendant(self, wake, pid, root_pid):
        """Resolve a live parent chain to the wake's durable launch pair."""
        if type(pid) is not int or type(root_pid) is not int or pid <= 0 or pid == root_pid:
            return False
        if self._contained(wake):
            # A parent may already have left; the system still names the child.
            return self.marker_source.matches(pid, self.markers[wake])
        bound = self.bound.get(wake, ())
        if not bound:
            return False
        chain = []
        seen = set()
        while pid > 0 and pid not in seen and len(chain) < 128:
            process = self.table.get(pid)
            if process is None or process.pid != pid:
                return False
            if chain and not _started_after(chain[-1].start, process.start):
                return False
            chain.append(process)
            if pid == root_pid:
                # Require the original pair and recheck the chain to reject
                # exited, reused or reparented processes during this lookup.
                return ((pid, str(process.start)) in bound
                        and all((current := self.table.get(entry.pid)) is not None
                                and (current.pid, current.ppid, str(current.start)) ==
                                (entry.pid, entry.ppid, str(entry.start)) for entry in chain))
            seen.add(pid)
            pid = process.ppid
        return False

    def _signal(self, match, sig):
        current = self.table.get(match.pid)
        if current is not None and str(current.start) == match.start and current.pid == match.pid:
            try:
                self.signal_fn(match.pid, sig)
            except ProcessLookupError:
                pass

    def _ours(self, wake, found, owned):
        """The matches to signal: bound to the launch, or named by the kernel
        as this launch's responsibility while the launch was still there. A
        process that detached before any scan is only found the second way. A
        copied environment marker is never enough."""
        kernel = self.marker_source.kernel or self._contained(wake)
        ours = []
        for match in found:
            pair = (match.pid, match.start)
            if (match.reason == 'bound' or pair in owned
                    or (kernel and match.reason == 'marker_only'
                        and self.marker_source.matches(match.pid, self.markers[wake]) is True)):
                owned.add(pair)
                ours.append(match)
        return ours

    def terminate(self, wake, found):
        if self._contained(wake):
            self.marker_source.stop(self.markers[wake])
            # A job is empty a moment before its last process is gone. On Linux
            # our own ended child stays listed until the runner collects it.
            deadline = self.clock() + self.grace
            while any(not self.table.is_zombie(match.pid) for match in self.find(wake)):
                if self.clock() >= deadline:
                    break
                self.sleep(self.interval)
            else:
                return
        sent, owned = set(), set()
        deadline = self.clock() + self.grace
        while True:
            for match in self._ours(wake, self.find(wake), owned):
                pair = (match.pid, match.start)
                if pair not in sent:
                    self._signal(match, signal.SIGTERM)
                    sent.add(pair)
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(self.interval, remaining))
        deadline = self.clock() + self.grace
        while True:
            for match in self._ours(wake, self.find(wake), owned):
                self._signal(match, KILL)
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(self.interval, remaining))

    def confirm_none_survive(self, wake):
        # Every scan covers the whole machine, and an unrelated process that is
        # just starting or exiting can read as unknown. Look again rather than
        # hold the session for it. Only two clean scans in a row count.
        clean = 0
        for attempt in range(CONFIRM_SCANS):
            if attempt:
                self.sleep(self.interval)
            clean = 0 if self.find(wake) else clean + 1
            if clean == 2:
                # Nothing of this wake is alive, so its root cannot be either.
                for pair, owner in list(self.launched.items()):
                    if owner == wake:
                        self.launched.pop(pair, None)
                return True
        return False
