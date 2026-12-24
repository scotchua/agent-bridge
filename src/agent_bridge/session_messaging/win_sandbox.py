"""The outer wake sandbox on Windows (internal_nonclient).

Each wake runs in its own AppContainer: a restricted identity that has no
network and can open only what its rules name, on top of what the account
itself may open. The whole wake lives in a job object that ends every process
in it when the job is stopped, or when the bridge that holds it goes away.

Folders the wake may read are opened to a capability named after the folder.
Only a wake that is started with that capability can use it, so the rule can
stay on the folder and is not rewritten at each wake. Claude's sign-in files
are opened to the one wake's own identity and closed again when it ends.
"""
import contextlib
import ctypes
from ctypes import wintypes
import _winapi
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

from . import account, file_lock
from .spawn import NotStarted
from .win_process import _advapi32, _close, _declare, _free, _kernel32, _sid_text, _wait

P = ctypes.c_void_p
_userenv = ctypes.WinDLL('userenv')

SECURITY_CAPABILITIES, HANDLE_LIST, JOB_LIST = 0x20009, 0x20002, 0x2000D
GROUP_ENABLED = 0x4
UNICODE_ENVIRONMENT, EXTENDED_STARTUP, NO_WINDOW, USE_STD_HANDLES = 0x400, 0x80000, 0x08000000, 0x100
JOB_ACCOUNTING, JOB_PROCESSES, JOB_UI, JOB_LIMITS = 1, 3, 4, 9
DIE_ON_ERROR, KILL_ON_CLOSE, ALL_UI_LIMITS = 0x400, 0x2000, 0xFF
JOB_QUERY, JOB_TERMINATE = 0x4, 0x8
NOT_FOUND, MORE_DATA, WAIT_TIMEOUT = 2, 234, 258
STOP_SECONDS = 10


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [('sid', P), ('attributes', wintypes.DWORD)]


class _SecurityCapabilities(ctypes.Structure):
    _fields_ = [('container', P), ('capabilities', P), ('count', wintypes.DWORD), ('reserved', wintypes.DWORD)]


class _StartupInfo(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('reserved', wintypes.LPWSTR), ('desktop', wintypes.LPWSTR),
                ('title', wintypes.LPWSTR), ('place', wintypes.DWORD * 7), ('flags', wintypes.DWORD),
                ('show', wintypes.WORD), ('reserved_size', wintypes.WORD), ('reserved_data', P),
                ('stdin', wintypes.HANDLE), ('stdout', wintypes.HANDLE), ('stderr', wintypes.HANDLE),
                ('attributes', P)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [('process', wintypes.HANDLE), ('thread', wintypes.HANDLE), ('pid', wintypes.DWORD),
                ('tid', wintypes.DWORD)]


class _JobLimits(ctypes.Structure):
    _fields_ = [('times', ctypes.c_int64 * 2), ('flags', wintypes.DWORD), ('working_set', ctypes.c_size_t * 2),
                ('processes', wintypes.DWORD), ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD),
                ('scheduling', wintypes.DWORD), ('io', ctypes.c_uint64 * 6), ('memory', ctypes.c_size_t * 4)]


class _JobAccounting(ctypes.Structure):
    _fields_ = [('times', ctypes.c_int64 * 4), ('faults', wintypes.DWORD), ('total', wintypes.DWORD),
                ('active', wintypes.DWORD), ('ended', wintypes.DWORD)]


_register = _declare(_userenv.CreateAppContainerProfile, ctypes.c_long, wintypes.LPCWSTR, wintypes.LPCWSTR,
                     wintypes.LPCWSTR, P, wintypes.DWORD, ctypes.POINTER(P))
_unregister = _declare(_userenv.DeleteAppContainerProfile, ctypes.c_long, wintypes.LPCWSTR)
_derive = _declare(_userenv.DeriveAppContainerSidFromAppContainerName, ctypes.c_long, wintypes.LPCWSTR,
                   ctypes.POINTER(P))
_free_sid = _declare(_advapi32.FreeSid, P, P)
_to_sid = _declare(_advapi32.ConvertStringSidToSidW, wintypes.BOOL, wintypes.LPCWSTR, ctypes.POINTER(P))
_start_attributes = _declare(_kernel32.InitializeProcThreadAttributeList, wintypes.BOOL, P, wintypes.DWORD,
                             wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t))
_set_attribute = _declare(_kernel32.UpdateProcThreadAttribute, wintypes.BOOL, P, wintypes.DWORD, ctypes.c_size_t,
                          P, ctypes.c_size_t, P, P)
_end_attributes = _declare(_kernel32.DeleteProcThreadAttributeList, None, P)
_create_process = _declare(_kernel32.CreateProcessW, wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, P, P,
                           wintypes.BOOL, wintypes.DWORD, P, wintypes.LPCWSTR, P,
                           ctypes.POINTER(_ProcessInformation))
_exit_code = _declare(_kernel32.GetExitCodeProcess, wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_create_job = _declare(_kernel32.CreateJobObjectW, wintypes.HANDLE, P, wintypes.LPCWSTR)
_open_job = _declare(_kernel32.OpenJobObjectW, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
_set_job = _declare(_kernel32.SetInformationJobObject, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, P,
                    wintypes.DWORD)
_query_job = _declare(_kernel32.QueryInformationJobObject, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, P,
                      wintypes.DWORD, P)
_end_job = _declare(_kernel32.TerminateJobObject, wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
_windows_folder = _declare(_kernel32.GetSystemWindowsDirectoryW, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)


def _check(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def windows_folder():
    """Asked of the system, never of the environment."""
    text = ctypes.create_unicode_buffer(260)
    _check(_windows_folder(text, len(text)))
    return Path(text.value)


# --- Rules on files and folders ---------------------------------------------

READ_TREE, WRITE_TREE = '(OI)(CI)(RX)', '(OI)(CI)(M)'
READ_FILE, RUN_FILE = '(R)', '(RX)'
SEE_FOLDER = '(S,X,RA,RC)'  # that it exists; not what is in it


def _icacls(path, *arguments):
    done = subprocess.run((str(windows_folder() / 'System32' / 'icacls.exe'), os.fspath(path), *arguments),
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=600,
                          creationflags=subprocess.CREATE_NO_WINDOW, shell=False)
    if done.returncode:
        raise OSError(f'icacls failed ({done.returncode})')
    return done.stdout


def _grant(path, sid, rights):
    _icacls(path, '/grant', f'*{sid}:{rights}', '/q')


def _revoke(path, sid):
    """Claude may be replacing the file just now, so a failure is tried again."""
    for pause in (0.2, 1, None):
        if not os.path.exists(path):
            return
        try:
            _icacls(path, '/remove:g', f'*{sid}', '/q')
            return
        except OSError:
            if pause is None:
                raise
            time.sleep(pause)


def _each(actions):
    """Do all of them, then report the first that failed."""
    failed = None
    for action in actions:
        try:
            action()
        except (OSError, ValueError) as exc:
            failed = failed or exc
    if failed:
        raise failed


def capability(path, rights):
    """The identity a wake must hold to use the rule on this path."""
    key = f'agent-bridge\0{rights}\0{os.path.normcase(os.fspath(path))}'.encode('utf-8')
    digest = hashlib.sha256(key).digest()
    parts = [int.from_bytes(digest[i:i + 4], 'little') for i in range(0, 32, 4)]
    return 'S-1-15-3-1024-' + '-'.join(map(str, parts))


class Grants:
    """The rules this package has added, each recorded so it can be removed."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(exist_ok=True)

    @contextlib.contextmanager
    def _alone(self, patience=120):
        """One at a time: the services and the commands share these records."""
        until = time.monotonic() + patience
        with (self.folder / 'lock').open('a') as handle:
            while True:
                try:
                    file_lock.take(handle)
                    break
                except OSError:
                    if time.monotonic() > until:
                        raise
                    time.sleep(0.1)
            yield

    def _record(self, sid):
        return self.folder / (hashlib.sha256(sid.encode('ascii')).hexdigest() + '.json')

    def lasting(self, path, rights):
        """Open a path to wakes that hold its capability, once."""
        path, sid = os.fspath(path), capability(path, rights)
        record = self._record(sid)
        with self._alone():
            # Written only after every file below has the rule.
            if not record.exists() or sid.encode('ascii') not in _icacls(path):
                pending = record.with_suffix('.pending')
                pending.write_text(json.dumps([path, sid]), encoding='utf-8')
                _grant(path, sid, rights)
                os.replace(pending, record)
        return sid

    def sweep(self):
        """Undo what a wake left behind when the bridge ended without warning."""
        with self._alone():
            self._sweep()

    def _sweep(self):
        for record in self.folder.glob('*.wake'):
            try:
                # Fails while the bridge that runs the wake holds it open.
                os.replace(record, record.with_suffix('.ended'))
            except OSError:
                continue
        _each([lambda record=record: self._finish(record) for record in self.folder.glob('*.ended')])

    @staticmethod
    def _finish(record):
        try:
            paths = json.loads(record.read_text(encoding='utf-8'))
        except ValueError:
            paths = ()  # it ended before it opened any file
        _end_identity(record.stem, paths)
        record.unlink(missing_ok=True)

    def remove(self, below=None):
        """Take back every lasting rule, or only those on one folder and in it."""
        with self._alone():
            records = (*self.folder.glob('*.json'), *self.folder.glob('*.pending'))
            _each([self._sweep, *(lambda record=record: self._take_back(record, below) for record in records)])

    @staticmethod
    def _take_back(record, below):
        path, sid = json.loads(record.read_text(encoding='utf-8'))
        if below is not None:
            folder = os.path.normcase(os.fspath(below))
            if not (os.path.normcase(path) + os.sep).startswith(folder.rstrip(os.sep) + os.sep):
                return
        _revoke(path, sid)
        record.unlink(missing_ok=True)


# --- One wake's identity ------------------------------------------------------

def _sid(name):
    """(pointer, text) of a registered identity; the pointer is the caller's."""
    pointer, text = P(), P()
    if _derive(name, ctypes.byref(pointer)):
        raise OSError('sandbox identity unavailable')
    try:
        _check(_sid_text(pointer, ctypes.byref(text)))
        try:
            return pointer, ctypes.wstring_at(text.value)
        finally:
            _free(text)
    except BaseException:
        _free_sid(pointer)
        raise


def _end_identity(name, paths):
    pointer, sid = _sid(name)
    _free_sid(pointer)

    def unregister():
        if _unregister(name):
            raise OSError('sandbox identity could not be removed')

    _each([*(lambda path=path: _revoke(path, sid) for path in paths), unregister])


class Sandbox:
    """What one wake is. It can open nothing until it is allowed to."""

    def __init__(self, grants, name, signin):
        self.grants, self.capabilities, self._signin = grants, [], signin
        self.pointer, self.sid = _sid(name)

    def close(self):
        pointer, self.pointer = self.pointer, None
        if pointer:
            _free_sid(pointer)

    def open_signin(self):
        """Open Claude's sign-in files to this wake until it ends."""
        for path in self._signin:
            _grant(path, self.sid, READ_FILE)

    def allow(self, path, rights):
        """A lasting rule, for something many wakes read."""
        sid = self.grants.lasting(path, rights)
        if sid not in self.capabilities:
            self.capabilities.append(sid)

    def allow_way(self, path, home):
        """That the folders above it exist, and nothing in them. Claude reads a
        file only when it can see that no folder on the way is a link; it does
        without the ones above the home, which only an administrator can open."""
        path, home = Path(path), Path(home)
        for above in reversed(path.parents):
            if above != Path(path.anchor) and above not in home.parents:
                self.allow(above, SEE_FOLDER)

    def allow_python(self):
        """This interpreter. Windows opens Program Files to every sandbox."""
        base = Path(sys.base_prefix).resolve()
        drive = Path(windows_folder().drive + os.sep)
        if not any(base.is_relative_to(drive / name) for name in ('Program Files', 'Program Files (x86)')):
            self.allow(base, READ_TREE)
        return account.python()

    def own(self, path, rights):
        """A rule on the wake's own folder, which is deleted with the wake."""
        _grant(path, self.sid, rights)


@contextlib.contextmanager
def create(folder, signin=()):
    """A new identity, removed again with every rule that names it."""
    grants, signin = Grants(folder), [os.fspath(path) for path in signin]
    grants.sweep()
    name = 'agent-bridge.' + secrets.token_hex(16)
    record = grants.folder / (name + '.wake')
    with record.open('x', encoding='utf-8') as held:
        json.dump(signin, held)
        held.flush()
        os.fsync(held.fileno())
        pointer = P()
        if _register(name, 'Agent bridge wake', 'Agent bridge wake', None, 0, ctypes.byref(pointer)):
            held.close()
            record.unlink(missing_ok=True)
            raise OSError('sandbox identity unavailable')
        _free_sid(pointer)
        try:
            sandbox = Sandbox(grants, name, signin)
            try:
                yield sandbox
            finally:
                sandbox.close()
        finally:
            _end_identity(name, signin)
    # Once closed, a sweep elsewhere may already have taken it. If the lines
    # above failed, it stays and the next sweep finishes the work.
    record.unlink(missing_ok=True)


def environment(home, temp):
    """What Windows programs need, with nothing taken from the caller."""
    windows = windows_folder()
    system = windows / 'System32'
    return {'SystemRoot': str(windows), 'windir': str(windows), 'SystemDrive': windows.drive,
            'ComSpec': str(system / 'cmd.exe'), 'PATHEXT': '.COM;.EXE;.BAT;.CMD',
            'PATH': f'{system};{windows}', 'OS': 'Windows_NT', 'USERNAME': os.getlogin(),
            'USERPROFILE': str(home), 'HOME': str(home), 'TEMP': str(temp), 'TMP': str(temp),
            # Nothing of the account's own; the wake's folder is all it can write.
            'APPDATA': str(temp), 'LOCALAPPDATA': str(temp)}


# --- Processes ------------------------------------------------------------------

class _Child:
    def __init__(self, process, job, name):
        self.process, self.job, self.name = process, job, name


_children = {}
_lock = threading.Lock()


def _job(name):
    job = _check(_create_job(None, name))
    try:
        limits = _JobLimits(flags=DIE_ON_ERROR | KILL_ON_CLOSE)
        _check(_set_job(job, JOB_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)))
        # No clipboard, no other program's windows, no logging the user off.
        screen = wintypes.DWORD(ALL_UI_LIMITS)
        _check(_set_job(job, JOB_UI, ctypes.byref(screen), ctypes.sizeof(screen)))
    except BaseException:
        _close(job)
        raise
    return job


def spawn(argv, env, cwd, *, sandbox, stdin, stdout, stderr):
    """Start a program inside the sandbox and its job. The three are file
    descriptors; nothing else of ours is passed on."""
    name = 'Local\\agent-bridge-wake-' + secrets.token_hex(16)
    job = _job(name)
    capabilities, buffer = [], None
    try:
        for sid in sandbox.capabilities:
            pointer = P()
            _check(_to_sid(sid, ctypes.byref(pointer)))
            capabilities.append(pointer)
        groups = (_SidAndAttributes * max(1, len(capabilities)))(
            *((pointer.value, GROUP_ENABLED) for pointer in capabilities))
        identity = _SecurityCapabilities(sandbox.pointer.value, ctypes.cast(groups, P).value if capabilities else None,
                                         len(capabilities), 0)
        size = ctypes.c_size_t()
        _start_attributes(None, 3, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        _check(_start_attributes(buffer, 3, 0, ctypes.byref(size)))
        jobs = (wintypes.HANDLE * 1)(job)
        block = ctypes.create_unicode_buffer(''.join(
            f'{key}={value}\0' for key, value in sorted(env.items(), key=lambda item: item[0].upper())) + '\0')
        line = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        started = _ProcessInformation()
        with _lock:  # the three are inheritable only here
            handles = (wintypes.HANDLE * 3)(*map(msvcrt.get_osfhandle, (stdin, stdout, stderr)))
            # Windows refuses a list that names one handle twice.
            passed = (wintypes.HANDLE * len(set(handles)))(*set(handles))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            try:
                for kind, value in ((SECURITY_CAPABILITIES, identity), (HANDLE_LIST, passed), (JOB_LIST, jobs)):
                    _check(_set_attribute(buffer, 0, kind, ctypes.byref(value), ctypes.sizeof(value), None, None))
                info = _StartupInfo(size=ctypes.sizeof(_StartupInfo), flags=USE_STD_HANDLES, stdin=handles[0],
                                    stdout=handles[1], stderr=handles[2],
                                    attributes=ctypes.cast(buffer, P).value)
                _check(_create_process(argv[0], line, None, None, True,
                                       UNICODE_ENVIRONMENT | EXTENDED_STARTUP | NO_WINDOW, block, os.fspath(cwd),
                                       ctypes.byref(info), ctypes.byref(started)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
            _close(started.thread)
            _children[started.pid] = _Child(started.process, job, name)
        return started.pid
    except BaseException:
        _close(job)
        raise
    finally:
        if buffer is not None:
            _end_attributes(buffer)
        for pointer in capabilities:
            _free(pointer)


def job_name(pid):
    child = _children.get(pid)
    return child.name if child is not None else None


def reap(pid, *, block=True):
    """(pid, exit code) once the program has ended, else (0, 0)."""
    child = _children.get(pid)
    if child is None or child.process is None:
        raise ChildProcessError('not a running child')
    if _wait(child.process, 0xFFFFFFFF if block else 0) == WAIT_TIMEOUT:
        return 0, 0
    code = wintypes.DWORD()
    _check(_exit_code(child.process, ctypes.byref(code)))
    handle, child.process = child.process, None
    _close(handle)
    return pid, code.value


def release(pid):
    """End whatever is left of a wake and let go of its job."""
    with _lock:
        child = _children.pop(pid, None)
    if child is None:
        return
    try:
        _end_job(child.job, 1)
        deadline = time.monotonic() + STOP_SECONDS
        while _active(child.job) and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        _close(child.job)
        if child.process is not None:
            _close(child.process)


def _active(job):
    facts = _JobAccounting()
    _check(_query_job(job, JOB_ACCOUNTING, ctypes.byref(facts), ctypes.sizeof(facts), None))
    return facts.active


@contextlib.contextmanager
def _opened(name, access):
    """The job, or None once nothing holds it: Windows has then ended every
    process that was in it."""
    job = _open_job(access, False, name)
    if not job:
        if ctypes.get_last_error() != NOT_FOUND:
            raise ctypes.WinError(ctypes.get_last_error())
        yield None
        return
    try:
        yield job
    finally:
        _close(job)


def members(name):
    """The pids in a wake's job, as Windows lists them."""
    with _opened(name, JOB_QUERY) as job:
        if job is None:
            return frozenset()
        count = 64
        while True:
            class Listing(ctypes.Structure):
                _fields_ = [('assigned', wintypes.DWORD), ('listed', wintypes.DWORD),
                            ('pids', ctypes.c_size_t * count)]
            found = Listing()
            if _query_job(job, JOB_PROCESSES, ctypes.byref(found), ctypes.sizeof(found), None):
                return frozenset(found.pids[:found.listed])
            if ctypes.get_last_error() != MORE_DATA:
                raise ctypes.WinError(ctypes.get_last_error())
            count *= 4


def stop(name):
    with _opened(name, JOB_QUERY | JOB_TERMINATE) as job:
        if job is not None:
            _check(_end_job(job, 1))
            deadline = time.monotonic() + STOP_SECONDS
            while _active(job) and time.monotonic() < deadline:
                time.sleep(0.02)


def run(sandbox, argv, env, cwd, timeout):
    """Run a program in the sandbox to its end; (exit code, output)."""
    with contextlib.ExitStack() as ours, contextlib.ExitStack() as theirs:
        reader, writer = os.pipe()
        ours.callback(os.close, reader)
        theirs.callback(os.close, writer)
        nothing = os.open(os.devnull, os.O_RDWR)
        theirs.callback(os.close, nothing)
        try:
            pid = spawn(argv, env, cwd, sandbox=sandbox, stdin=nothing, stdout=writer, stderr=nothing)
        except OSError as exc:
            raise NotStarted('sandboxed program was not created') from exc
        ours.callback(release, pid)
        theirs.close()
        output, deadline = bytearray(), time.monotonic() + timeout
        while True:
            try:
                chunk = read_available(reader, 65536)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('sandboxed program did not finish') from None
                time.sleep(0.01)
                continue
            if not chunk:
                return reap(pid)[1], bytes(output)
            output += chunk


def read_available(fd, size):
    """os.read on a pipe that raises BlockingIOError instead of waiting."""
    try:
        waiting = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(fd), 0)[0]
    except BrokenPipeError:
        return b''
    if not waiting:
        raise BlockingIOError
    return os.read(fd, min(size, waiting))


class Feed:
    """The writing end of a program's input. Windows has no way to ask a pipe
    how much it would take, so a thread waits in the caller's place."""

    def __init__(self, fd):
        self.fd, self.closed, self._thread = fd, False, None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def write(self, data):
        self._thread = threading.Thread(target=self._send, args=(bytes(data),), daemon=True)
        self._thread.start()
        return len(data)

    def _send(self, data):
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(self.fd, view[:65536]):]
        except OSError:
            pass  # it exited or closed its input
        finally:
            os.close(self.fd)

    def close(self):
        # Once there is a thread, closing is its last step: it may be writing.
        if not self.closed and self._thread is None:
            os.close(self.fd)
        self.closed = True
