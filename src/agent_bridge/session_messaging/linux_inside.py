"""Runs inside a wake's Linux sandbox (internal_nonclient).

The sandbox has a network of its own with nothing on it. This program starts
Claude and gives it a local address; whatever Claude sends there leaves only
through a private socket to the bridge's filter. It holds no secret of its own
and decides nothing: a wake that tampers with it only loses its own way out.

Copied into each wake's folder and run alone, so it uses nothing but the
standard library.
"""
import os
import socket
import subprocess
import sys
import threading

SOCKET_VAR, TOKEN_VAR = 'AGENT_BRIDGE_WAKE_SOCKET', 'AGENT_BRIDGE_WAKE_TOKEN'
BUFFER = 65536


def copy(source, target):
    try:
        while data := source.recv(BUFFER):
            target.sendall(data)
    except OSError:
        pass
    # Either end closing ends both ways.
    for end in (source, target):
        try:
            end.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def carry(conn, path):
    with conn, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as out:
        try:
            out.settimeout(10)
            out.connect(path)
            out.settimeout(None)
        except OSError:
            return
        back = threading.Thread(target=copy, args=(out, conn), daemon=True)
        back.start()
        copy(conn, out)
        back.join()


def relay(listener, path):
    while True:
        conn, _ = listener.accept()
        threading.Thread(target=carry, args=(conn, path), daemon=True).start()


def main(command):
    path, token = os.environ.pop(SOCKET_VAR), os.environ.pop(TOKEN_VAR)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(16)
    threading.Thread(target=relay, args=(listener, path), daemon=True).start()
    os.environ['ANTHROPIC_BASE_URL'] = f'http://127.0.0.1:{listener.getsockname()[1]}/{token}'
    return subprocess.run(command, stdin=0, stdout=1, stderr=2, shell=False).returncode


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
