"""Disabled-by-default local identity broker. No launcher starts this service."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import ctypes
import sys
import threading
import time
import inspect

TOOLS = frozenset(('register_session', 'deregister_session', 'send_session_message',
                   'read_session_inbox', 'read_session_thread', 'reply_session_message'))
MODES = frozenset(('desktop', 'tui', 'headless', 'resume', 'nested'))
# How long an unconfirmed announcement holds its session open.
ANNOUNCEMENT_SECONDS = 30
# A process that is just starting or exiting can be unreadable for a moment.
SCAN_LOOKS, SCAN_PAUSE = 5, 0.05
# A hook waits launcher.SIGN_UP_SECONDS for its answer.
NOTICE_SECONDS = 0.25
OPENED = ('startup', 'resume', 'clear')  # and not 'compact': nobody opened it anew
PASSING = frozenset(('unreadable_executable', 'unreadable_process', 'process_changed'))


def _session_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) is not None


def _no(reason):
    return {'ok': False, 'error': reason}


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    start: str
    executable: str
    argv: tuple[str, ...]
    cwd: str = ''


class _DarwinBSDInfo(ctypes.Structure):
    _fields_ = [('prefix', ctypes.c_uint32 * 12), ('comm', ctypes.c_char * 16),
                ('name', ctypes.c_char * 32), ('tail', ctypes.c_uint32 * 6),
                ('sec', ctypes.c_uint64), ('usec', ctypes.c_uint64)]


def _darwin_bsd_info(lib, pid, find_zombie=0):
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    info = _DarwinBSDInfo()
    if lib.proc_pidinfo(pid, 3, find_zombie, ctypes.byref(info), ctypes.sizeof(info)) == ctypes.sizeof(info) and info.prefix[3] == pid:
        return info
    return None


# 64-bit macOS struct kinfo_proc, whose kp_proc (extern_proc) comes first.
_KINFO_BYTES, _KINFO_STAT, _KINFO_PID = 648, 36, 40


def _darwin_kinfo_stat(lib, pid):
    """p_stat from sysctl KERN_PROC_PID, which answers for any account, or None
    unless the kernel returned exactly this one process."""
    lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    lib.sysctl.restype = ctypes.c_int
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    buf = ctypes.create_string_buffer(2 * _KINFO_BYTES)
    size = ctypes.c_size_t(len(buf))
    if lib.sysctl(mib, 4, buf, ctypes.byref(size), None, 0) or size.value != _KINFO_BYTES:
        return None
    if struct.unpack_from('i', buf.raw, _KINFO_PID)[0] != pid:
        return None
    return buf.raw[_KINFO_STAT]


def _darwin_procargs(lib, pid):
    """(argc, path recorded at exec, argv and environment parts), or None."""
    lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
    lib.sysctl.restype = ctypes.c_int
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t()
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) or size.value < 4 or size.value > 16 * 1024 * 1024:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
        return None
    data = buf.raw[:size.value]
    argc = struct.unpack_from('i', data)[0]
    end = data.index(b'\0', 4) + 1
    exec_path = data[4:end - 1]
    while end < len(data) and data[end] == 0:
        end += 1
    return argc, exec_path, data[end:].split(b'\0')


def computer_run():
    """Names this run of the computer, from start to shutdown, or None where
    it cannot be told. Process numbers begin again with the next one. Windows'
    fast startup goes on with the same system, and so with the same run."""
    try:
        if sys.platform == 'win32':
            from . import win_process
            return win_process.listed_start(win_process.SYSTEM)
        if sys.platform.startswith('linux'):
            return Path('/proc/sys/kernel/random/boot_id').read_text().strip() or None
        if sys.platform == 'darwin':
            lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            lib.sysctlbyname.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
            lib.sysctlbyname.restype = ctypes.c_int
            text = ctypes.create_string_buffer(64)
            if not lib.sysctlbyname(b'kern.bootsessionuuid', text, ctypes.byref(ctypes.c_size_t(len(text))), None, 0):
                return text.value.decode('ascii') or None
    except (OSError, ValueError, AttributeError):
        pass
    return None


class ProcessTable:
    def executable(self, pid):
        """Inspect the executable alone when scanning for session owners."""
        try:
            if sys.platform.startswith('linux'):
                link = os.readlink(Path('/proc') / str(pid) / 'exe')
                # A removed program is a missing path, judged by exec_identity.
                return None if link.endswith(' (deleted)') else link
            if sys.platform == 'darwin':
                lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
                lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
                lib.proc_pidpath.restype = ctypes.c_int
                path = ctypes.create_string_buffer(4096)
                if lib.proc_pidpath(pid, path, len(path)) > 0:
                    return os.fsdecode(path.value)
            if sys.platform == 'win32':
                from . import win_process
                return win_process.executable(pid)
        except OSError:
            pass
        return None

    def start(self, pid):
        """When a process started, or None. Windows tells it for any process."""
        if sys.platform == 'win32':
            from . import win_process
            return win_process.listed_start(pid)
        process = self.get(pid)
        return process.start if process else None

    def may_be_local(self, pid):
        if sys.platform == 'win32':
            from . import win_process
            if win_process.absent(pid):
                return False
            # An account we cannot read may be ours, so None stays True.
            return win_process.owner(pid) in (None, win_process.owner())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Permission alone cannot distinguish another account's process
            # from a same-account process with restricted inspection.
            uid = os.geteuid()
            try:
                if sys.platform == 'darwin':
                    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
                    info = _darwin_bsd_info(lib, pid)
                    return info is None or uid in (info.prefix[5], info.prefix[7], info.prefix[9])
                if sys.platform.startswith('linux'):
                    with (Path('/proc') / str(pid) / 'status').open() as status:
                        for line in status:
                            if line.startswith('Uid:'):
                                return uid in map(int, line.split()[1:])
            except (OSError, ValueError):
                return True
        return True

    def is_zombie(self, pid):
        """True only when the kernel positively reports a zombie, which runs
        nothing and so holds no session. Any doubt is False."""
        try:
            if sys.platform == 'darwin':
                lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
                info = _darwin_bsd_info(lib, pid, find_zombie=1)
                # SZOMB is 5. proc_pidinfo refuses another account's process.
                return (info.prefix[1] if info is not None else _darwin_kinfo_stat(lib, pid)) == 5
            if sys.platform.startswith('linux'):
                fields = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
                # An exited leader also reads Z while its other threads run.
                return fields[0] == 'Z' and fields[17] == '1'
        except (OSError, ValueError, IndexError, OverflowError, AttributeError):
            pass
        return False

    def exec_identity(self, pid):
        """(path recorded at exec, argv[0], short names) of one process whose
        program file may be gone, or None.

        Only for deciding that a process is not a provider. The recorded path
        is not a verified one, so nothing may be registered or launched on it."""
        try:
            if sys.platform == 'darwin':
                lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
                before = _darwin_bsd_info(lib, pid)
                args = None if before is None else _darwin_procargs(lib, pid)
                after = None if args is None else _darwin_bsd_info(lib, pid)
                if after is None or (before.sec, before.usec) != (after.sec, after.usec):
                    return None
                argc, exec_path, parts = args
                if argc <= 0 or not exec_path or not parts or not parts[0]:
                    return None
                names = {info_name for info in (before, after) for info_name in (info.comm, info.name) if info_name}
                return os.fsdecode(exec_path), os.fsdecode(parts[0]), tuple(os.fsdecode(x) for x in sorted(names))
            if sys.platform.startswith('linux'):
                root = Path('/proc') / str(pid)
                start = lambda: (root / 'stat').read_text().rsplit(')', 1)[1].split()[19]
                before = start()
                argv0 = os.fsdecode((root / 'cmdline').read_bytes().split(b'\0')[0])
                try:
                    exec_path = os.readlink(root / 'exe').removesuffix(' (deleted)')
                except PermissionError:
                    # The kernel hides this for a program that changed its
                    # account, as each login's sshd did, and then shows the
                    # files here as another account's. It also does for one
                    # with a privilege this program lacks, as each login's
                    # systemd has. A provider is neither. What it was started
                    # as is then all there is.
                    with (root / 'status').open() as status:
                        facts = dict(line.split(':', 1) for line in status if ':' in line)
                        changed = os.fstat(status.fileno()).st_uid != int(facts['Uid'].split()[1])
                    with open('/proc/self/status') as status:
                        own = next(int(line.split()[1], 16) for line in status if line.startswith('CapPrm:'))
                    if not changed and not int(facts['CapPrm'], 16) & ~own:
                        return None
                    exec_path = argv0
                name = (root / 'comm').read_text().rstrip('\n')
                if start() != before or not exec_path or not argv0:
                    return None
                return exec_path, argv0, (name,)
            if sys.platform == 'win32':
                from . import win_process
                name = win_process.image_name(pid)
                if name is not None:  # the kernel's own processes have no file
                    return name or 'Windows', name or 'Windows', ()
        except (OSError, ValueError, IndexError, OverflowError, AttributeError, struct.error):
            pass
        return None

    def get(self, pid):
        try:
            if sys.platform.startswith('linux'):
                root = Path('/proc') / str(pid)
                stat = (root / 'stat').read_text().rsplit(')', 1)[1].split()
                return Process(pid, int(stat[1]), stat[19], os.readlink(root / 'exe'), tuple(os.fsdecode(x) for x in (root / 'cmdline').read_bytes().split(b'\0') if x), os.readlink(root / 'cwd'))
            if sys.platform == 'win32':
                from . import win_process
                found = win_process.facts(pid)
                return None if found is None else Process(pid, *found)
            if sys.platform != 'darwin':
                return None
            return self._darwin(pid)
        except (OSError, ValueError, IndexError, OverflowError):
            return None

    def _darwin(self, pid):
        lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidpath.restype = ctypes.c_int
        info = _darwin_bsd_info(lib, pid)
        if info is None:
            return None
        path = ctypes.create_string_buffer(4096)
        if lib.proc_pidpath(pid, path, len(path)) <= 0:
            return None
        # vnode_info is 152 bytes; each vnode_info_path has a 1024-byte path.
        vnode = ctypes.create_string_buffer(2352)
        if lib.proc_pidinfo(pid, 9, 0, vnode, len(vnode)) != len(vnode):
            return None
        cwd = os.fsdecode(vnode.raw[152:1176].split(b'\0', 1)[0])
        args = _darwin_procargs(lib, pid)
        if args is None:
            return None
        argc, _, parts = args
        # An empty argument is valid (claude --setting-sources ''), but an
        # empty argv[0] means there was nothing to read.
        if argc <= 0 or len(parts) <= argc or not parts[0]:
            return None
        return Process(pid, info.prefix[4], f'{info.sec}.{info.usec:06d}', os.fsdecode(path.value), tuple(os.fsdecode(x) for x in parts[:argc]), cwd)


class PeerCredentials:
    def pid(self, sock):
        if sys.platform.startswith('linux'):
            return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[0]
        if sys.platform == 'darwin':
            return struct.unpack('i', sock.getsockopt(0, 2, 4))[0]  # SOL_LOCAL, LOCAL_PEERPID
        if sys.platform == 'win32':
            return sock.peer_pid()
        raise OSError('peer pid unavailable')

    def uid(self, sock):
        if sys.platform.startswith('linux'):
            return struct.unpack('iII', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII')))[1]
        if sys.platform == 'darwin':
            # SOL_LOCAL, LOCAL_PEERCRED: struct xucred {u_int cr_version; uid_t cr_uid; ...}
            return struct.unpack('II', sock.getsockopt(0, 1, 76)[:8])[1]
        if sys.platform == 'win32':
            from . import win_process
            return win_process.owner(sock.peer_pid())
        raise OSError('peer uid unavailable')


@dataclass(frozen=True)
class Provider:
    matches: object  # callable(executable) -> bool
    store: object  # callable(session_id, record) -> bool; must confirm the session belongs to record's provider process
    classifier: object  # callable(process, ancestor processes) -> iterable of modes
    # Optional callable(process) -> the session id the provider itself records
    # for that live process, or None when it cannot say.
    session_of: object = None
    # Whether session_of can work here at all. False holds every wake back.
    available: object = lambda: True


@dataclass(frozen=True)
class Asked:
    chain: list  # the processes from the caller to its session's
    session_id: str | None  # by the provider's own record; None when it has none


def bind_permissions_plan(path, socket_group=None):
    # S1R-1 (Scott, 2026-12-19, narrowed scope): S1 runs the broker as the
    # same account as the sessions it serves (macOS). A separate service
    # account needs a privileged identity helper to read another account's
    # process data, so that mode is refused rather than half-working.
    if socket_group is not None:
        raise ValueError('separate-account broker is not supported in S1; remove session_messaging.socket_group')
    path = Path(path)
    return ((path.parent, 0o700), (path, 0o600))


class IdentityBroker:
    def __init__(self, registry, providers, verified_launch_paths=(), process_table=None, peer_credentials=None, wake_lease=None):
        self.registry, self.providers = registry, dict(providers)
        self.registry.verified_modes = dict(verified_launch_paths)
        self.processes = process_table or ProcessTable()
        self.peers = peer_credentials or PeerCredentials()
        self.lock = threading.RLock()
        self.wake_lease = wake_lease or (lambda session_id: False)
        self.cancel_sink = None  # callable(session_id): durable cancel request for the coordinator
        # callable(pid, start) -> True only for a wake the tracker launched.
        self.wake_exempt = lambda pid, start: False
        # (pid or None, fixed reason code) behind the last 'unknown' owner.
        self.last_block = None
        self.clock, self.sleep = time.time, time.sleep
        from .providers import non_interactive
        self.non_interactive = non_interactive
        self._cancel_requested = set()
        self._request = threading.local()  # .wake: set when this request found a running one
        # callable(path): a slow look at a program, taken before the lock.
        self.look_first = None

    @property
    def verified(self):
        return self.registry.verified_modes

    @verified.setter
    def verified(self, value):
        self.registry.verified_modes = value

    def _chain(self, pid):
        seen = set()
        while type(pid) is int and pid > 0 and pid not in seen:
            seen.add(pid)
            process = self.processes.get(pid)
            if process is None or process.pid != pid:
                break
            yield process
            pid = process.ppid

    def _provider(self, process):
        # Linux marks a program that an update removed; the session goes on.
        path = process.executable.removesuffix(' (deleted)')
        matches = [name for name, config in self.providers.items() if config.matches(path)]
        return matches[0] if len(matches) == 1 else False if matches else None

    def _refuse(self, reason, session_id=''):
        digest = hashlib.sha256(str(session_id).encode()).hexdigest()
        self.registry.audit.append('registration_refuse', digest, reason)
        return False

    def start_hook(self, hook_pid, session_id, event=None):
        return self._start(hook_pid, session_id, event=event)[0]

    def _start_in_time(self, hook_pid, session_id, event=None):
        """``_start``, but the person hears of a running wake even when signing
        up has to wait longer than their hook does."""
        wake, answer = threading.Event(), []
        work = threading.Thread(target=lambda: answer.append(self._start(hook_pid, session_id, wake, event)), daemon=True,
                                name='session-start')
        work.start()
        while work.is_alive() and not wake.is_set():
            work.join(0.05)
        work.join(NOTICE_SECONDS)
        return answer[0] if answer else (False, wake.is_set())

    def _start(self, hook_pid, session_id, wake=None, event=None):
        """(registered, whether a wake was running for the session)."""
        # Many sessions may open at once, and a hook that waited too long ends.
        # So who it is, and that its session is open, is noted before the slow
        # look at the program, which happens outside the lock.
        self._request.wake = wake = wake or threading.Event()
        chain, unsure = list(self._chain(hook_pid)), False
        if len(chain) < 2 or not (name := self._provider(chain[1])):
            return self._refuse('invalid', session_id), False
        # A running wake gives way before anything that may wait, the lock too.
        if self.providers[name].session_of is not None and _session_id(session_id):
            self._probe_wake(name, chain[1], session_id)
            # A chat opened again signs up again. Noted here, since it may be
            # closed before it is confirmed, or be back in the same process.
            if event in OPENED and not self._automated(name, chain[1]):
                try:
                    self.registry.opened(name, session_id)
                except Exception:
                    unsure = True
        with self.lock:
            if list(self._chain(hook_pid))[:2] != chain[:2]:
                return self._refuse('invalid', session_id), wake.is_set()
            refused = self._note_start(name, chain[1], hook_pid, session_id, unsure)
        if refused:
            return False, wake.is_set()
        self._look(chain[1].executable)
        registered = self._register_start(name, chain, hook_pid, session_id)
        return registered, wake.is_set()

    def _note_start(self, name, process, hook_pid, session_id, unsure=False):
        """Announce an unconfirmed session and cancel its wake. True if refused.
        ``unsure``: its earlier sign-up may stand, which the note ends too."""
        provider = self.providers[name]
        if provider.session_of is not None:
            # Before any refusal that follows: a person may be opening this
            # session in a way that cannot register, and a wake must still give
            # way. This grants nothing, so an unverified launch counts too.
            try:
                if unsure or self._session_of(provider, process) != session_id:
                    self._announce(name, process, hook_pid, session_id, opened=unsure)
                    if unsure:
                        self._refuse('invalid', session_id)
                        return True
                else:
                    self._probe_wake(name, process, session_id)
            except Exception:
                self._refuse('invalid', session_id)
                return True
        return False

    def _register_start(self, name, chain, hook_pid, session_id):
        from .registry import SessionRecord
        with self.lock:
            index, process = 1, chain[1]
            # The look took time. What is judged and stored is what runs now.
            now = list(self._chain(process.pid))
            if not now or now[0] != process:
                return self._refuse('invalid', session_id)
            chain = [chain[0], *now]
            provider = self.providers[name]
            current = self._session_of(provider, process)
            # /resume keeps the process, and its record still names the old
            # session while the hook runs.
            unconfirmed = provider.session_of is not None and current != session_id
            if not process.cwd or not os.path.isabs(process.cwd) or os.path.normpath(process.cwd) == '/':
                return self._refuse('invalid', session_id)
            old = self.registry.lookup_session_by_pid(process.pid)
            same = old is not None and old.provider_start == process.start
            # The same process under a new id (/clear, /resume) is possible only
            # where the provider records which session a process holds.
            if same and (old.provider != name or provider.session_of is None
                         or (not unconfirmed and old.session_id == session_id)):
                return self._refuse('suspected_forgery', session_id)
            replaces = old if same else None
            try:
                mode = self._verified_mode(name, process, tuple(chain[index + 1:]))
                if mode is None:
                    return self._refuse('unverified_launch_mode', session_id)
                if unconfirmed:
                    return self._refuse('suspected_forgery' if same else 'unknown_session', session_id)
                record = SessionRecord(name, session_id, process.pid, hook_pid, process.executable, process.cwd, process.start)
                # Security: the store check receives the provider process and
                # must confirm the session belongs to it, not merely exists.
                # A check that cannot take the process fails closed.
                if not self.providers[name].store(session_id, record):
                    return self._refuse('unknown_session', session_id)
            except Exception:
                return self._refuse('invalid', session_id)
            if old and replaces is None:
                self.registry.remove_stale_pid(process.pid, old.provider_start)
            registered = self.registry.register(record, verified_mode=(name, mode), replaces=replaces,
                                                moved=self._moved)
            # S1R-3: probe the lease for any verified provider process, even
            # when the wake's own session row blocks this registration. A
            # human opening the session cancels the automatic wake.
            if provider.session_of is None:
                self._probe_wake(name, process, session_id)
            return registered

    def _moved(self, record):
        """True only when what now has the row's number is another program, or
        is the row's own process and holds another session."""
        provider = self.providers.get(record.provider)
        if provider is None:
            return False
        # Many programs of other accounts hide when they started.
        path = self.processes.executable(record.provider_pid)
        if path is None:
            return (not self.processes.may_be_local(record.provider_pid)
                    or self._harmless_without_path(provider, record.provider_pid))
        if not provider.matches(path):
            return True
        process = self.processes.get(record.provider_pid)
        if process is None or process.start != record.provider_start:
            return False
        current = self._session_of(provider, process)
        again = self.processes.get(record.provider_pid)
        return (current is not None and current != record.session_id
                and again is not None and again.start == record.provider_start)

    def _verified_mode(self, name, process, ancestors):
        """The launch mode, only when its path is verified; otherwise None."""
        classifier = self.providers[name].classifier
        while ancestors and self._handed_over(name, ancestors[0]):
            ancestors = ancestors[1:]
        if 'is_provider' in inspect.signature(classifier).parameters:
            modes = set(classifier(process, ancestors, is_provider=lambda p: any(config.matches(p.executable) for config in self.providers.values())))
        else:
            modes = set(classifier(process, ancestors))
        if len(modes) != 1 or not modes <= MODES:
            return None
        mode = next(iter(modes))
        matchers = self.verified.get((name, mode), ())
        if not any(m(process.executable) if callable(m) else m == process.executable for m in matchers):
            return None
        return mode

    def _handed_over(self, name, parent):
        """Whether this parent is what a session left when it restarted itself:
        on Windows the old process stays, holding no session, and waits for the
        new one. A session that starts another still has its own record."""
        provider = self.providers[name]
        return (sys.platform == 'win32' and provider.session_of is not None and self._provider(parent) == name
                and not self.non_interactive(name, parent) and self._session_of(provider, parent) is None)

    def _holds_nothing(self, provider, process, enumerate_pids):
        """Whether a process with no session of its own only serves one that has:
        its helper, run from the same program file under another name, or the
        one that restarted into it. The session itself is judged on its own."""
        if provider.session_of is None:
            return False
        # The whole path: a versioned program is known only by its folders.
        if process.argv and not provider.matches(process.argv[0]):
            parent = self.processes.get(process.ppid)
            return (parent is not None and bool(provider.matches(parent.executable))
                    and self._session_of(provider, parent) is not None)
        if sys.platform != 'win32':  # elsewhere a restart keeps the process
            return False
        children = {}
        for pid in enumerate_pids():
            path = self.processes.executable(pid)
            if path is None or not provider.matches(path):
                continue
            child = self.processes.get(pid)
            if child is not None and child.argv and provider.matches(child.argv[0]):
                children.setdefault(child.ppid, []).append(child)
        # It may have restarted more than once.
        seen, waiting = {process.pid}, [process.pid]
        while waiting:
            for child in children.get(waiting.pop(), ()):
                if child.pid in seen:
                    continue
                if self._session_of(provider, child) is not None:
                    return True
                seen.add(child.pid)
                waiting.append(child.pid)
        return False

    def _automated(self, name, process):
        try:
            return bool(self.non_interactive(name, process))
        except Exception:
            return False

    def _probe_wake(self, name, process, session_id):
        # S1R-38: a wake's own non-interactive launch never cancels it.
        automated = self._automated(name, process)
        try:
            leased = not automated and bool(self.wake_lease(session_id))
        except Exception:
            leased = True  # S1R-41: an unreadable lease fails toward the person
        if leased:
            self._cancel_requested.add(session_id)
            wake = getattr(self._request, 'wake', None)
            if wake is not None:
                wake.set()
            if self.cancel_sink is not None:
                try:
                    self.cancel_sink(session_id)
                except Exception:
                    self.registry.audit.append('registration_refuse', hashlib.sha256(session_id.encode()).hexdigest(), 'invalid')

    def _announce(self, name, process, hook_pid, session_id, opened=False):
        """Note a session the record does not name yet. This grants nothing: it
        holds wakes for that session back and cancels a running one."""
        from .registry import Announcement
        if not _session_id(session_id):
            return
        # Before the note, which may wait for the store: a running wake must give
        # way at once. And after it, for one that started while it was written.
        self._probe_wake(name, process, session_id)
        try:
            self.registry.announce(Announcement(name, session_id, process.pid, hook_pid, process.start, self.clock()),
                                   opened=opened)
        finally:
            # Whoever opened it may have left meanwhile; then a later wake stays.
            now = self.processes.get(process.pid)
            if now is not None and (now.start, now.executable) == (process.start, process.executable):
                self._probe_wake(name, process, session_id)

    def _confirm(self, name, chain, asked=None):
        """Register an announced session once the provider's record names it.
        ``chain`` starts at the provider process. A request changes nothing for
        a session other than the one that asked."""
        provider, process = self.providers[name], chain[0]
        if provider.session_of is None:
            return
        for note in self.registry.announcements(process.pid):
            if (note.provider != name or note.provider_start != process.start
                    or (asked and note.session_id != asked.session_id)
                    or self._session_of(provider, process) != note.session_id):
                continue
            old = self.registry.lookup_session_by_pid(process.pid)
            same = old is not None and old.provider_start == process.start
            if same and old.session_id == note.session_id:
                # It left this session and came back: reopened, so opted out.
                self.registry.reopened(note, old)
                continue
            # Also removes the announcement, in the same transaction.
            self._enter(name, chain, note.session_id, note.hook_pid)

    def _enter(self, name, chain, session_id, caller_pid):
        """Register the session the provider's own record gives this process.
        ``chain`` starts at the provider process."""
        from .registry import SessionRecord
        provider, process = self.providers[name], chain[0]
        old = self.registry.lookup_session_by_pid(process.pid)
        same = old is not None and old.provider_start == process.start
        if same and (old.provider != name or old.session_id == session_id):
            return
        if not process.cwd or not os.path.isabs(process.cwd) or os.path.normpath(process.cwd) == '/':
            return
        mode = self._verified_mode(name, process, tuple(chain[1:]))
        if mode is None:
            return
        record = SessionRecord(name, session_id, process.pid, caller_pid, process.executable, process.cwd, process.start)
        if not provider.store(session_id, record):
            return
        if old and not same:
            self.registry.remove_stale_pid(process.pid, old.provider_start)
        self.registry.register(record, verified_mode=(name, mode), replaces=old if same else None,
                               moved=self._moved)

    def _sign_up_late(self, caller_pid, asked=None):
        """Register a session whose start hook never got through, such as one
        opened before messaging was on or while many opened at once. The same
        checks apply: the provider's record must name this very process."""
        with self.lock:
            chain = list(self._chain(caller_pid))
            if asked and chain[:len(asked.chain)] != asked.chain:
                return None
            for index, process in enumerate(chain):
                name = self._provider(process)
                if name is None:
                    continue
                session_id = self._session_of(self.providers[name], process) if name else None
                if session_id is None or (asked and session_id != asked.session_id):
                    return None
                self._probe_wake(name, process, session_id)
                self._enter(name, chain[index:], session_id, caller_pid)
                return self.identity(caller_pid, asked)
        return None

    def _announced(self, target):
        """'open' or 'unknown' while a fresh announcement names the target,
        else None. Drops announcements that no longer mean anything."""
        result = None
        for note in self.registry.announcements():
            provider = self.providers.get(note.provider)
            if provider is None:
                continue
            fresh = self.clock() - note.announced < ANNOUNCEMENT_SECONDS
            named = note.provider == target.provider and note.session_id == target.session_id
            process = self.processes.get(note.provider_pid)
            if process is None:
                if self.registry.pid_absent(note.provider_pid):
                    self.registry.drop_announcement(note)
                elif fresh and named:
                    result = result or self._blocked(note.provider_pid, 'unreadable_process')
            elif process.start != note.provider_start or not provider.matches(process.executable.removesuffix(' (deleted)')):
                self.registry.drop_announcement(note)
            elif fresh:
                if named:
                    result = 'open'
            elif self._session_of(provider, process) not in (None, note.session_id):
                self.registry.drop_announcement(note)
        return result

    def cancel_requested(self, session_id):
        with self.lock:
            return session_id in self._cancel_requested

    @staticmethod
    def _session_of(provider, process):
        if provider.session_of is None:
            return None
        try:
            session_id = provider.session_of(process)
        except Exception:
            return None
        return session_id if isinstance(session_id, str) and session_id else None

    def _harmless_without_path(self, provider, pid):
        """For a live process with no executable path: True only when it is a
        zombie, or what the kernel recorded at exec is clearly not the provider."""
        try:
            if self.processes.is_zombie(pid) is True:
                return True
        except Exception:
            pass
        try:
            exec_path, argv0, short_names = self.processes.exec_identity(pid)
            if not exec_path:
                return False
            candidates = (exec_path, os.path.basename(exec_path), os.path.basename(argv0), *short_names)
            return not any(provider.matches(name) for name in candidates if name)
        except Exception:
            return False

    def _blocked(self, pid, reason):
        self.last_block = (pid, reason)
        return 'unknown'

    def session_ownership(self, target, enumerate_pids):
        """'open', 'closed' or 'unknown'. One process that cannot be judged
        never hides another that has the target open."""
        state = self._ownership(target, enumerate_pids)
        if state != 'unknown':
            return state
        try:
            return 'open' if self._held_open(target, enumerate_pids) else state
        except Exception:
            return state

    def _ownership(self, target, enumerate_pids):
        """A closed session requires a verified record and a clean provider scan.

        The target's row is not checked live: a closed session has no live
        process, and the row was written only after a live check."""
        self.last_block = None
        provider = self.providers.get(target.provider)
        if provider is None or self.registry.lookup_session(target.session_id) != target:
            return self._blocked(None, 'target_unverified')
        try:
            # Without the provider's own live record there is nothing to tell
            # a closed session from an open one, except a check of the row.
            usable = (provider.available() is True if provider.session_of is not None
                      else provider.store(target.session_id, target))
        except Exception:
            usable = False
        if not usable:
            return self._blocked(None, 'target_unverified')
        try:
            announced = self._announced(target)
        except Exception:
            return self._blocked(None, 'check_failed')
        if announced is not None:
            return announced
        for pid in enumerate_pids():
            # Every look judges the pid afresh, so one that is gone, or that
            # another program now has, is judged as what it is.
            for look in range(SCAN_LOOKS):
                if look:
                    self.sleep(SCAN_PAUSE)
                finding = self._scan(provider, target, pid, enumerate_pids)
                if finding not in PASSING:
                    break
            if finding == 'open':
                return 'open'
            if finding is not None:
                return self._blocked(pid, finding)
        return 'closed'

    def _scan(self, provider, target, pid, enumerate_pids):
        """None when this process does not hold the target, 'open' when it
        does, else the reason that cannot be told."""
        path = self.processes.executable(pid)
        if path is None:
            if self.processes.may_be_local(pid) and not self._harmless_without_path(provider, pid):
                return 'unreadable_executable'
            return None
        if not provider.matches(path):
            return None
        process = self.processes.get(pid)
        if process is None or process.executable != path or process.pid != pid:
            return 'unreadable_process'
        session_id = self._session_of(provider, process)
        if session_id is not None:
            again = self.processes.get(pid)
            if again is None or (again.pid, again.start, again.executable) != (pid, process.start, path):
                return 'process_changed'
            return 'open' if session_id == target.session_id else None
        record = self.registry.lookup_session_by_pid(pid)
        reason = None
        if record is None:
            reason = 'unregistered'
        elif (record.provider != target.provider or record.provider_start != process.start
                or record.launch_path != path):
            reason = 'registration_mismatch'
        else:
            try:
                if not provider.store(record.session_id, record):
                    reason = 'session_unconfirmed'
            except Exception:
                reason = 'check_failed'
        if reason is None:
            return 'open' if record.session_id == target.session_id else None
        if self._holds_nothing(provider, process, enumerate_pids):
            again = self.processes.get(pid)
            if again is not None and (again.start, again.executable) == (process.start, path):
                return None
            return 'process_changed'
        try:
            exempt = self.wake_exempt(pid, process.start) is True
        except Exception:
            exempt = False
        return None if exempt else reason

    def identity(self, caller_pid, asked=None):
        """The caller's row. ``asked`` is who made a request that has taken a
        while: other processes, or another session in the same one, get nothing.
        Without it, that is whoever asks now, before anything that may wait."""
        chain = list(self._chain(caller_pid))
        if asked and chain[:len(asked.chain)] != asked.chain:
            return None
        for index, process in enumerate(chain):
            name = self._provider(process)
            if name is False:
                return None
            if name:
                asked = asked or Asked(chain[:index + 1], self._session_of(self.providers[name], process))
                try:
                    with self.lock:
                        self._confirm(name, chain[index:], asked)
                except Exception:
                    return None  # the note stays, so the next request tries again
                record = self.registry.lookup_caller(process.pid)
                if not (record and record.provider == name and record.provider_start == process.start):
                    return None
                # Security: re-confirm the process binding on every use, so a
                # record stored under an older or weaker check is not trusted.
                # A process whose own record names another session has moved on.
                # With no such record at all, the store check alone decides.
                current = self._session_of(self.providers[name], process)
                if {current, asked.session_id} not in ({None}, {record.session_id}):
                    return None
                try:
                    return record if self.providers[name].store(record.session_id, record) else None
                except Exception:
                    return None
        return None

    def _look(self, path):
        """Whatever may take a while about a program, outside the lock."""
        if self.look_first is None:
            return
        try:
            self.look_first(path)
        except Exception:
            pass  # the checks under the lock then refuse it

    def _up_to_provider(self, caller_pid):
        chain = []
        for process in self._chain(caller_pid):
            chain.append(process)
            if self._provider(process) is not None:
                break
        return chain

    def _look_first(self, caller_pid):
        """The slow look for a caller. Returns who asked, as it was before the
        look, or None for a caller that is gone."""
        chain = self._up_to_provider(caller_pid)
        if not chain:
            return None
        name = self._provider(chain[-1])
        if not name:
            return Asked(chain, None)
        provider = self.providers[name]
        session_id = self._session_of(provider, chain[-1])
        # A person has this session open, so its wake gives way now, before
        # anything that may wait.
        if session_id is not None:
            self._probe_wake(name, chain[-1], session_id)
        self._look(chain[-1].executable)
        return Asked(chain, session_id)

    def _open_now(self, target_session):
        """'open', 'closed' or 'unknown', for telling a sender. Grants nothing."""
        from .tracker import enumerate_pids
        target = self.registry.lookup_session(target_session)
        try:
            if target is None:
                return 'unknown'
            # Its own process first: another one that cannot be judged, such as
            # a running wake, must not hide that it is open.
            if self._holds(self.providers[target.provider], target.provider_pid, target_session):
                return 'open'
            return self.session_ownership(target, enumerate_pids)
        except Exception:
            return 'unknown'

    def _held_open(self, target, enumerate_pids):
        """Whether some process's own record names the target. The ownership
        scan stops at the first process it cannot judge; this one goes on."""
        provider = self.providers[target.provider]
        for pid in enumerate_pids():
            # No path: a program that an update removed, or one that cannot be read.
            path = self.processes.executable(pid)
            if (path is None or provider.matches(path)) and self._holds(provider, pid, target.session_id):
                return True
        return False

    def _holds(self, provider, pid, session_id):
        """Whether this process is the provider's, now, and has the session open."""
        def seen():
            process = self.processes.get(pid)
            return process, process and (process.pid, process.start, process.executable)
        process, facts = seen()
        return (process is not None and process.pid == pid
                and bool(provider.matches(process.executable.removesuffix(' (deleted)')))
                and self._session_of(provider, process) == session_id and seen()[1] == facts)

    def _why_unknown(self, caller_pid):
        """Told to a session that could not sign up: where its Claude was found,
        when that is what was refused."""
        chain = list(self._chain(caller_pid))
        for index, process in enumerate(chain):
            name = self._provider(process)
            if not name:
                if name is False:
                    break
                continue
            if self._verified_mode(name, process, tuple(chain[index + 1:])) is None:
                return ('session messaging did not accept how this session was started, or where its program is: '
                        f'{process.executable}. Run "agent-bridge session-messaging status".')
            if any(note.provider_start == process.start for note in self.registry.announcements(process.pid)):
                return 'the program\'s own record does not confirm this session yet. Try once more.'
            break
        return 'this session is not known to session messaging. Try once more. If that fails too, start it again.'

    def dispatch(self, pid, request):
        if not isinstance(request, dict):
            return {'ok': False}
        action = request.get('action')
        if action == 'start_hook':
            ok, leased = self._start_in_time(pid, request.get('session_id'), request.get('event'))
            # Reported only from this call's verified lease probe.
            return {'ok': ok, 'wake_running': True} if leased else {'ok': ok}
        asked = self._look_first(pid) if action == 'register_session' else None
        if action == 'register_session' and not asked:
            return {'ok': False}  # whoever asked is gone
        record = self.identity(pid, asked) if asked else self.identity(pid)
        if not record and action == 'register_session':
            try:
                record = self._sign_up_late(pid, asked)
            except Exception:
                record = None
        if not record:
            if action in TOOLS and action != 'register_session':
                return _no('this session is not signed up; call register_session first')
            if action != 'register_session':
                return {'ok': False}
            try:
                return {'ok': False, 'error': self._why_unknown(pid)}
            except Exception:
                return {'ok': False}
        try:
            if action in TOOLS:
                from .mcp_tools import tools
                args = request.get('arguments', {})
                if not isinstance(args, dict):
                    return _no('the arguments must be an object')
                # "off" holds what is queued; nothing may be queued after it.
                switches = getattr(self, 'switches', None)
                if (switches is not None and action in ('send_session_message', 'reply_session_message')
                        and not switches.global_enabled()):
                    return _no('session messaging is switched off, so nothing was sent')
                if action == 'register_session' and not self.providers[record.provider].store(record.session_id, record):
                    return _no('the program\'s own record does not confirm this session. Try once more.')
                spec = tools(self.registry, self.messages, resolver=lambda: record, open_now=self._open_now)[action]
                shape = spec['inputSchema']
                if set(args) - shape['properties'].keys():
                    return _no('unknown argument; allowed: ' + ', '.join(shape['properties']))
                if not set(shape['required']) <= args.keys():
                    return _no('missing argument; needed: ' + ', '.join(shape['required']))
                for key, value in args.items():
                    definition = shape['properties'][key]
                    typ = definition.get('type')
                    if typ == 'integer' and type(value) is not int or typ == 'string' and not isinstance(value, str) or typ == 'object' and (not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items())):
                        return _no(f'{key} has the wrong type')
                if 'limit' in args and not 1 <= args['limit'] <= 50:
                    return _no('limit must be from 1 to 50')
                if action == 'send_session_message' and args.get('kind') not in ('question', 'request', 'notice'):
                    return _no('kind must be question, request or notice')
                return spec['handler'](args)
            if action in ('register', 'update'):

                if not self.providers[record.provider].store(record.session_id, record):
                    return {'ok': False}
                self.registry.opt_in(record, request.get('label'), request.get('task_record'), ceiling_request=request.get('ceiling_request'))
            elif action == 'deregister':
                self.registry.opt_out(record)
            elif action == 'identity':
                return {'ok': True, 'provider': record.provider, 'session_id': record.session_id}
            else:
                return {'ok': False}
            return {'ok': True}
        except (ValueError, TypeError):
            return {'ok': False}

    def serve_connection(self, conn):
        try:
            pid = self.peers.pid(conn)
            data = b''
            while b'\n' not in data and len(data) <= 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            if len(data) > 65536 or b'\n' not in data:
                return
            result = self.dispatch(pid, json.loads(data.split(b'\n', 1)[0]))
            conn.sendall(json.dumps(result).encode() + b'\n')
        except (OSError, ValueError, TypeError):
            return

    def bind(self, path, socket_group=None):
        (directory, directory_mode), (path, socket_mode) = bind_permissions_plan(path, socket_group)
        state_dir = Path(self.registry.path).parent.resolve()
        if directory.resolve() == state_dir or directory.resolve() in state_dir.parents:
            raise ValueError('Socket directory must be separate from private state')
        if sys.platform == 'win32':
            from . import win_pipe
            return win_pipe.Listener(path)
        directory.mkdir(mode=directory_mode, parents=True, exist_ok=True)
        if directory.stat().st_uid != os.geteuid():
            raise ValueError('Socket directory is not owned by the broker account')
        os.chmod(directory, directory_mode)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            old_umask = os.umask(0o177)
            try:
                sock.bind(str(path))
            finally:
                os.umask(old_umask)
            os.chmod(path, socket_mode)
            sock.listen()
            return sock
        except BaseException:
            sock.close()
            raise

    def serve_forever(self, sock, stop_event, *, connection_timeout=2.0, max_connections=128):
        if connection_timeout <= 0 or max_connections < 1:
            raise ValueError('Invalid server limits')
        slots = threading.BoundedSemaphore(max_connections)
        threads = set()
        sock.settimeout(0.2)
        def handle(conn):
            try:
                with conn:
                    conn.settimeout(connection_timeout)
                    self.serve_connection(conn)
            finally:
                slots.release()
        try:
            while not stop_event.is_set():
                try:
                    conn, _ = sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if stop_event.is_set():
                        break
                    raise
                if not slots.acquire(blocking=False):
                    conn.close()
                    continue
                threads = {t for t in threads if t.is_alive()}
                thread = threading.Thread(target=handle, args=(conn,), daemon=True)
                threads.add(thread)
                thread.start()
        finally:
            for thread in threads:
                thread.join()
