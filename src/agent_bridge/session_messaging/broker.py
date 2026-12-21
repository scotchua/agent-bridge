"""Disabled-by-default local identity broker. No launcher starts this service."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
import ctypes
import sys
import threading
import inspect

MODES = frozenset(('desktop', 'tui', 'headless', 'resume', 'nested'))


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


def _darwin_bsd_info(lib, pid):
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    info = _DarwinBSDInfo()
    if lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) == ctypes.sizeof(info) and info.prefix[3] == pid:
        return info
    return None


class ProcessTable:
    def executable(self, pid):
        """Inspect the executable alone when scanning for session owners."""
        try:
            if sys.platform.startswith('linux'):
                return os.readlink(Path('/proc') / str(pid) / 'exe')
            if sys.platform == 'darwin':
                lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
                lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
                lib.proc_pidpath.restype = ctypes.c_int
                path = ctypes.create_string_buffer(4096)
                if lib.proc_pidpath(pid, path, len(path)) > 0:
                    return os.fsdecode(path.value)
        except OSError:
            pass
        return None

    def may_be_local(self, pid):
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

    def get(self, pid):
        try:
            if sys.platform.startswith('linux'):
                root = Path('/proc') / str(pid)
                stat = (root / 'stat').read_text().rsplit(')', 1)[1].split()
                return Process(pid, int(stat[1]), stat[19], os.readlink(root / 'exe'), tuple(os.fsdecode(x) for x in (root / 'cmdline').read_bytes().split(b'\0') if x), os.readlink(root / 'cwd'))
            if sys.platform != 'darwin':
                return None
            return self._darwin(pid)
        except (OSError, ValueError, IndexError, OverflowError):
            return None

    def _darwin(self, pid):
        lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lib.proc_pidpath.restype = ctypes.c_int
        lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        lib.sysctl.restype = ctypes.c_int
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
        while end < len(data) and data[end] == 0:
            end += 1
        parts = data[end:].split(b'\0')
        if argc <= 0 or len(parts) <= argc or any(not x for x in parts[:argc]):
            return None
        return Process(pid, info.prefix[4], f'{info.sec}.{info.usec:06d}', os.fsdecode(path.value), tuple(os.fsdecode(x) for x in parts[:argc]), cwd)


class PeerCredentials:
    def pid(self, sock):
        if sys.platform.startswith('linux'):
            return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))[0]
        if sys.platform == 'darwin':
            return struct.unpack('i', sock.getsockopt(0, 2, 4))[0]  # SOL_LOCAL, LOCAL_PEERPID
        raise OSError('peer pid unavailable')

    def uid(self, sock):
        if sys.platform.startswith('linux'):
            return struct.unpack('iII', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('iII')))[1]
        if sys.platform == 'darwin':
            # SOL_LOCAL, LOCAL_PEERCRED: struct xucred {u_int cr_version; uid_t cr_uid; ...}
            return struct.unpack('II', sock.getsockopt(0, 1, 76)[:8])[1]
        raise OSError('peer uid unavailable')


@dataclass(frozen=True)
class Provider:
    matches: object  # callable(executable) -> bool
    store: object  # callable(session_id, record) -> bool; must confirm the session belongs to record's provider process
    classifier: object  # callable(process, ancestor processes) -> iterable of modes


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
        from .providers import non_interactive
        self.non_interactive = non_interactive
        self._cancel_requested = set()
        self._last_lease = False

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
        matches = [name for name, config in self.providers.items() if config.matches(process.executable)]
        return matches[0] if len(matches) == 1 else False if matches else None

    def _refuse(self, reason, session_id=''):
        digest = hashlib.sha256(str(session_id).encode()).hexdigest()
        self.registry.audit.append('registration_refuse', digest, reason)
        return False

    def start_hook(self, hook_pid, session_id):
        from .registry import SessionRecord
        with self.lock:
            chain = list(self._chain(hook_pid))
            if len(chain) < 2 or not (name := self._provider(chain[1])):
                return self._refuse('invalid', session_id)
            index, process = 1, chain[1]
            if not process.cwd or not os.path.isabs(process.cwd) or os.path.normpath(process.cwd) == '/':
                return self._refuse('invalid', session_id)
            old = self.registry.lookup_session_by_pid(process.pid)
            if old and old.provider_start == process.start:
                return self._refuse('suspected_forgery', session_id)
            try:
                classifier = self.providers[name].classifier
                ancestors = tuple(chain[index + 1:])
                if 'is_provider' in inspect.signature(classifier).parameters:
                    modes = set(classifier(process, ancestors, is_provider=lambda p: any(config.matches(p.executable) for config in self.providers.values())))
                else:
                    modes = set(classifier(process, ancestors))
                if len(modes) != 1 or not modes <= MODES:
                    return self._refuse('unverified_launch_mode', session_id)
                mode = next(iter(modes))
                matchers = self.verified.get((name, mode), ())
                if not any(m(process.executable) if callable(m) else m == process.executable for m in matchers):
                    return self._refuse('unverified_launch_mode', session_id)
                record = SessionRecord(name, session_id, process.pid, hook_pid, process.executable, process.cwd, process.start)
                # Security: the store check receives the provider process and
                # must confirm the session belongs to it, not merely exists.
                # A check that cannot take the process fails closed.
                if not self.providers[name].store(session_id, record):
                    return self._refuse('unknown_session', session_id)
            except Exception:
                return self._refuse('invalid', session_id)
            if old:
                self.registry.remove_stale_pid(process.pid, old.provider_start)
            registered = self.registry.register(record, verified_mode=(name, mode))
            # S1R-3: probe the lease for any verified provider process, even
            # when the wake's own session row blocks this registration. A
            # human opening the session cancels the automatic wake.
            self._last_lease = False
            try:
                # S1R-38: a wake's own non-interactive launch never cancels it.
                automated = bool(self.non_interactive(name, process))
            except Exception:
                automated = False
            try:
                leased = not automated and bool(self.wake_lease(session_id))
            except Exception:
                leased = True  # S1R-41: an unreadable lease fails toward the person
            if leased:
                self._cancel_requested.add(session_id)
                self._last_lease = True
                if self.cancel_sink is not None:
                    try:
                        self.cancel_sink(session_id)
                    except Exception:
                        self.registry.audit.append('registration_refuse', hashlib.sha256(session_id.encode()).hexdigest(), 'invalid')
            return registered

    def cancel_requested(self, session_id):
        with self.lock:
            return session_id in self._cancel_requested

    def session_ownership(self, target, enumerate_pids):
        """A closed session requires a verified record and a clean provider scan."""
        provider = self.providers.get(target.provider)
        if (provider is None or self.registry.lookup_session(target.session_id) != target
                or not provider.store(target.session_id, target)):
            return 'unknown'
        for pid in enumerate_pids():
            path = self.processes.executable(pid)
            if path is None:
                if self.processes.may_be_local(pid):
                    return 'unknown'
                continue
            if not provider.matches(path):
                continue
            process = self.processes.get(pid)
            record = self.registry.lookup_session_by_pid(pid)
            if (process is None or process.executable != path or process.pid != pid or record is None
                    or record.provider != target.provider or record.provider_start != process.start
                    or record.launch_path != path or not provider.store(record.session_id, record)):
                return 'unknown'
            if record.session_id == target.session_id:
                return 'open'
        return 'closed'

    def identity(self, caller_pid):
        for process in self._chain(caller_pid):
            name = self._provider(process)
            if name is False:
                return None
            if name:
                record = self.registry.lookup_caller(process.pid)
                if not (record and record.provider == name and record.provider_start == process.start):
                    return None
                # Security: re-confirm the process binding on every use, so a
                # record stored under an older or weaker check is not trusted.
                try:
                    return record if self.providers[name].store(record.session_id, record) else None
                except Exception:
                    return None
        return None

    def dispatch(self, pid, request):
        if not isinstance(request, dict):
            return {'ok': False}
        action = request.get('action')
        if action == 'start_hook':
            session_id = request.get('session_id')
            with self.lock:
                self._last_lease = False
                ok = self.start_hook(pid, session_id)
                response = {'ok': ok}
                # Reported only from this call's verified lease probe.
                if self._last_lease:
                    response['wake_running'] = True
                return response
        record = self.identity(pid)
        if not record:
            return {'ok': False}
        try:
            if action in ('register_session', 'deregister_session', 'send_session_message',
                          'read_session_inbox', 'read_session_thread', 'reply_session_message'):
                from .mcp_tools import tools
                args = request.get('arguments', {})
                if not isinstance(args, dict):
                    return {'ok': False}
                if action == 'register_session' and not self.providers[record.provider].store(record.session_id, record):
                    return {'ok': False}
                spec = tools(self.registry, self.messages, resolver=lambda: record)[action]
                shape = spec['inputSchema']
                if set(args) - shape['properties'].keys() or not set(shape['required']) <= args.keys():
                    return {'ok': False}
                for key, value in args.items():
                    definition = shape['properties'][key]
                    typ = definition.get('type')
                    if typ == 'integer' and type(value) is not int or typ == 'string' and not isinstance(value, str) or typ == 'object' and (not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items())):
                        return {'ok': False}
                if 'limit' in args and not 1 <= args['limit'] <= 50:
                    return {'ok': False}
                if action == 'send_session_message' and args.get('kind') not in ('question', 'request', 'notice'):
                    return {'ok': False}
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

    def serve_forever(self, sock, stop_event, *, connection_timeout=2.0, max_connections=32):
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
