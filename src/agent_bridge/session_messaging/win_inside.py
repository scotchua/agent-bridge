"""Runs inside a wake's Windows sandbox (internal_nonclient).

The sandbox has no network at all. This program starts Claude and gives it a
local address; whatever Claude sends there leaves only through a private pipe
to the bridge's filter. It holds no secret of its own and decides nothing: a
wake that tampers with it only loses its own way out.

Copied into each wake's folder and run alone, so it uses nothing but the
standard library.
"""
import _winapi
import math
import os
import socket
import subprocess
import sys
import threading
import time

PIPE_VAR, TOKEN_VAR = 'AGENT_BRIDGE_WAKE_PIPE', 'AGENT_BRIDGE_WAKE_TOKEN'
# The other end may learn who we are, never act as us.
IDENTIFY_ONLY = 0x00100000 | 0x00010000
# Read and write, without the right to add an instance of the pipe.
ACCESS = 0x0012019B
BUFFER = 65536
BUSY, NOT_CONNECTED = 231, 233


def milliseconds(seconds):
    return _winapi.INFINITE if seconds is None else max(0, math.ceil(seconds * 1000))


class Pipe:
    """One end of a named pipe, with the few socket calls this package uses."""

    def __init__(self, handle):
        self._handle, self._timeout = handle, None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def settimeout(self, seconds):
        self._timeout = seconds

    def close(self):
        handle, self._handle = self._handle, None
        if handle is not None:
            _winapi.CloseHandle(handle)

    def _finish(self, operation, error):
        if error == _winapi.ERROR_IO_PENDING and _winapi.WaitForMultipleObjects(
                [operation.event], False, milliseconds(self._timeout)) != _winapi.WAIT_OBJECT_0:
            operation.cancel()
            try:
                operation.GetOverlappedResult(True)  # its buffer is in use until then
            except OSError:
                pass
            raise TimeoutError('timed out')
        count, error = operation.GetOverlappedResult(True)
        if error:
            raise OSError(error, 'pipe operation failed')
        return count

    def recv(self, size):
        if self._handle is None:
            raise OSError('connection is closed')
        try:
            operation, error = _winapi.ReadFile(self._handle, size, overlapped=True)
            count = self._finish(operation, error)
        except OSError as exc:
            if getattr(exc, 'winerror', None) in (_winapi.ERROR_BROKEN_PIPE, NOT_CONNECTED):
                return b''
            raise
        return bytes(operation.getbuffer()[:count])

    def sendall(self, data):
        if self._handle is None:
            raise OSError('connection is closed')
        view = memoryview(data)
        while view:
            operation, error = _winapi.WriteFile(self._handle, view[:BUFFER], overlapped=True)
            view = view[self._finish(operation, error):]


def open_pipe(name, timeout, *, access=ACCESS, kind=Pipe):
    """Raises FileNotFoundError when nobody listens."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            handle = _winapi.CreateFile(name, access, 0, 0, _winapi.OPEN_EXISTING,
                                        _winapi.FILE_FLAG_OVERLAPPED | IDENTIFY_ONLY, 0)
            break
        except OSError as exc:
            if exc.winerror != BUSY:
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('timed out')
        try:
            _winapi.WaitNamedPipe(name, max(1, milliseconds(min(remaining, 0.2))))
        except OSError:
            pass  # look again until the deadline
    pipe = kind(handle)
    pipe.settimeout(timeout)
    return pipe


def carry(conn, pipe):
    """Copy both ways until either end closes. The two closes are left to the
    copying threads' own ends, so no handle is used after it is closed."""
    def outward():
        try:
            while data := conn.recv(BUFFER):
                pipe.sendall(data)
        except OSError:
            pass
        ended.set()

    def inward():
        try:
            while data := pipe.recv(BUFFER):
                conn.sendall(data)
        except OSError:
            pass
        ended.set()

    ended = threading.Event()
    pipe.settimeout(None)
    threads = [threading.Thread(target=side, daemon=True) for side in (outward, inward)]
    for thread in threads:
        thread.start()
    ended.wait()
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    threads[0].join()
    # The bridge closes its end once it has answered; a wake that left first
    # has nothing more to read.
    pipe.settimeout(0)
    pipe.close()
    conn.close()


def relay(listener, name):
    while True:
        conn, _ = listener.accept()

        def serve(conn=conn):
            try:
                pipe = open_pipe(name, 10)
            except OSError:
                conn.close()
                return
            carry(conn, pipe)

        threading.Thread(target=serve, daemon=True).start()


def main(command):
    name, token = os.environ.pop(PIPE_VAR), os.environ.pop(TOKEN_VAR)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(16)
    threading.Thread(target=relay, args=(listener, name), daemon=True).start()
    os.environ['ANTHROPIC_BASE_URL'] = f'http://127.0.0.1:{listener.getsockname()[1]}/{token}'
    return subprocess.run(command, stdin=0, stdout=1, stderr=2, shell=False).returncode


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
