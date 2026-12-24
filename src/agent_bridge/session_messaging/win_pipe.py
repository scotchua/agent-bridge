"""Local connections on Windows (internal_nonclient).

A named pipe with the few socket calls this package uses. The name is derived
from the configured path; no file exists there, so a crash leaves nothing
stale. Only this account can open the pipe. A sandboxed program cannot, unless
its container is named; no other computer can.
"""
import _winapi
import ctypes
from ctypes import wintypes
import contextlib
import hashlib
import os

from . import account
from .win_inside import ACCESS, BUFFER, Pipe, milliseconds, open_pipe
from .win_process import _advapi32, _declare, _free, _kernel32

P = ctypes.c_void_p
REJECT_REMOTE = 0x8
NO_DATA = 232

_descriptor = _declare(_advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW, wintypes.BOOL,
                       wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(P), P)
_client = _declare(_kernel32.GetNamedPipeClientProcessId, wintypes.BOOL, wintypes.HANDLE,
                   ctypes.POINTER(wintypes.ULONG))
_server = _declare(_kernel32.GetNamedPipeServerProcessId, wintypes.BOOL, wintypes.HANDLE,
                   ctypes.POINTER(wintypes.ULONG))

_disconnect = _declare(_kernel32.DisconnectNamedPipe, wintypes.BOOL, wintypes.HANDLE)


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('descriptor', P), ('inherit', wintypes.BOOL)]


def name_for(path):
    key = os.path.normcase(os.path.abspath(path)) + '\0' + account.current()
    return '\\\\.\\pipe\\agent-bridge-' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:40]


class Connection(Pipe):
    def __init__(self, handle, peer):
        super().__init__(handle)
        self._peer = peer

    def peer_pid(self):
        pid = wintypes.ULONG()
        if self._handle is None or not self._peer(self._handle, ctypes.byref(pid)) or not pid.value:
            raise OSError('peer pid unavailable')
        return pid.value

    def dup(self):
        """As a socket's: what another thread may use to cut the connection
        while this one still has it open."""
        return contextlib.nullcontext(self)

    def shutdown(self, _how=None):
        if self._handle is None or not _disconnect(self._handle):
            raise OSError('connection is closed')


class Listener:
    def __init__(self, path, container=None):
        self.name, self._timeout = name_for(path), None
        self._descriptor, self._handle, self._pending = P(), None, None
        rules = f'D:P(A;;GA;;;{account.current()})'
        if container is not None:
            rules += f'(A;;0x{ACCESS:x};;;{container})S:(ML;;NW;;;LW)'
        if not _descriptor(rules, 1, ctypes.byref(self._descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # Fails when anyone already serves this name.
            self._next(_winapi.FILE_FLAG_FIRST_PIPE_INSTANCE)
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def settimeout(self, seconds):
        self._timeout = seconds

    def _next(self, flags=0):
        rules = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), self._descriptor, False)
        self._handle = _winapi.CreateNamedPipe(
            self.name, _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED | flags, REJECT_REMOTE,
            _winapi.PIPE_UNLIMITED_INSTANCES, BUFFER, BUFFER, 0, ctypes.addressof(rules))

    def accept(self):
        if self._handle is None:
            raise OSError('listener is closed')
        try:
            if self._pending is None:
                self._pending = _winapi.ConnectNamedPipe(self._handle, overlapped=True)
            if _winapi.WaitForMultipleObjects([self._pending.event], False,
                                              milliseconds(self._timeout)) != _winapi.WAIT_OBJECT_0:
                raise TimeoutError('timed out')
            self._pending.GetOverlappedResult(True)
        except TimeoutError:
            raise
        except OSError as exc:
            if getattr(exc, 'winerror', None) != NO_DATA:
                raise
            # That client left before it was accepted: its connection reads as ended.
        handle, self._pending = self._handle, None
        try:
            self._next()  # before the first one can close, so the name stays ours
        except BaseException:
            self._handle = None
            _winapi.CloseHandle(handle)
            raise
        return Connection(handle, _client), None

    def close(self):
        pending, self._pending = self._pending, None
        if pending is not None:
            pending.cancel()
            try:
                pending.GetOverlappedResult(True)
            except OSError:
                pass
        handle, self._handle = self._handle, None
        if handle is not None:
            _winapi.CloseHandle(handle)
        if self._descriptor:
            _free(self._descriptor)
            self._descriptor = P()


def connect(path, timeout):
    """Raises FileNotFoundError when nobody listens."""
    return open_pipe(name_for(path), timeout, access=_winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                     kind=lambda handle: Connection(handle, _server))
