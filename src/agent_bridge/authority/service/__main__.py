"""macOS daemon: newline-delimited JSON, one request per connection."""
from datetime import datetime, timezone
import errno
import json
import stat
import sys
import os
from pathlib import Path
import selectors
import socket

from . import AuthorityService
from .security import peer_credentials, validate_socket_dir, validate_tree

MAX_REQUEST = 8_000_000


def call(path, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(30)
        connection.connect(path)
        connection.sendall(json.dumps(request).encode() + b"\n")
        with connection.makefile("rb") as reader:
            response = json.loads(reader.readline(MAX_REQUEST + 1))
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]


def serve(root, socket_dir):
    if sys.platform != "darwin":
        raise PermissionError("installed authority daemon requires macOS")
    import pwd
    from ..admin import PreparedChanges
    identity = pwd.getpwnam("agentauthority")
    if os.getuid() != identity.pw_uid or os.getgid() != identity.pw_gid:
        raise PermissionError("daemon must run as agentauthority")
    os.umask(0o077)
    validate_tree(root, identity.pw_uid)
    validate_socket_dir(socket_dir, identity.pw_uid)
    service = AuthorityService(root)
    prepared = PreparedChanges(root)
    selector = selectors.DefaultSelector()
    listeners = []
    try:
        for name in ("authority.sock", "prepare.sock"):
            path = Path(socket_dir) / name
            if path.exists() or path.is_symlink():
                info = path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != identity.pw_uid:
                    raise ValueError("unexpected socket path")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    try:
                        probe.connect(str(path))
                    except OSError as exc:
                        if exc.errno != errno.ECONNREFUSED:
                            raise
                    else:
                        raise ValueError("service is already running")
                path.unlink()
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            # Write permission on a Unix socket means connect, not chmod/replace.
            path.chmod(0o666)
            listener.listen(16)
            listeners.append((listener, path))
            selector.register(listener, selectors.EVENT_READ, name)
        while True:
            for selected, _ in selector.select():
                connection, _ = selected.fileobj.accept()
                with connection:
                    connection.settimeout(10)
                    try:
                        peer = peer_credentials(connection)
                        with service.store._write() as db:
                            db.execute("INSERT INTO request_audit(uid,gid,operation,at) VALUES (?,?,?,?)",
                                       (*peer, selected.data, datetime.now(timezone.utc).isoformat()))
                        with connection.makefile("rb") as reader:
                            raw = reader.readline(MAX_REQUEST + 1)
                        if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                            raise ValueError("invalid request frame")
                        request = json.loads(raw)
                        if selected.data == "authority.sock":
                            result = service.dispatch(request, peer)
                        else:
                            # Registration only; no administrative application handler.
                            result = prepared.register(request, peer)
                        answer = {"result": result}
                    except Exception:
                        answer = {"error": "request_refused"}
                    try:
                        connection.sendall(json.dumps(answer).encode() + b"\n")
                    except OSError:
                        pass
    finally:
        selector.close()
        for listener, path in listeners:
            listener.close()
            path.unlink(missing_ok=True)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="/Library/Application Support/agent-bridge-authority")
    parser.add_argument("--socket-dir", default="/var/run/agent-bridge-authority")
    args = parser.parse_args()
    serve(args.root, args.socket_dir)


if __name__ == "__main__":
    main()
