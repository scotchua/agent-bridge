"""Filesystem and peer checks, with injectable ownership only for offline tests."""
from pathlib import Path
import stat
import socket
import struct


class SecurityError(ValueError):
    pass


def validate_tree(root, uid, owner=lambda info: info.st_uid):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise SecurityError("service root must be a regular directory")
    for path in (root, *root.rglob("*")):
        info = path.lstat()
        if (owner(info) != uid or stat.S_IMODE(info.st_mode) & 0o077
                or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise SecurityError("unsafe service storage")
        if path.is_dir() and stat.S_IMODE(info.st_mode) != 0o700:
            raise SecurityError("service directory must have mode 700")
    for name in ("policy", "credentials", "artifacts"):
        if not (root / name).is_dir():
            raise SecurityError("incomplete service storage")


def validate_socket_dir(path, uid):
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != uid
            or stat.S_IMODE(info.st_mode) != 0o755):
        raise SecurityError("unsafe socket directory")
    for parent in path.resolve().parents:
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise SecurityError("unsafe socket ancestor")


def peer_credentials(connection):
    # Darwin struct xucred: u_int version, uid_t uid, short ngroups,
    # alignment padding, gid_t groups[16]. XUCRED_VERSION is zero.
    if not hasattr(socket, "LOCAL_PEERCRED"):
        raise SecurityError("LOCAL_PEERCRED is required on the installed host")
    layout = struct.Struct("@IIh2x16I")
    try:
        raw = connection.getsockopt(getattr(socket, "SOL_LOCAL", 0),
                                    socket.LOCAL_PEERCRED, layout.size)
        version, uid, ngroups, *groups = layout.unpack(raw)
    except (OSError, struct.error) as exc:
        raise SecurityError("cannot read LOCAL_PEERCRED xucred") from exc
    if version != 0 or not 1 <= ngroups <= 16:
        raise SecurityError("unsupported xucred version or group count")
    return uid, groups[0]


def validate_root_path(path, *, executable=False, lookup=None):
    """Refuse links and unsafe ownership/modes along the entire absolute chain."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise SecurityError("unsafe protected path: " + str(path))
    lookup = lookup or Path.lstat
    for candidate in (path, *path.parents):
        try:
            info = lookup(candidate)
        except OSError as exc:
            raise SecurityError("cannot inspect protected path: " + str(candidate)) from exc
        expected = stat.S_ISREG if candidate == path else stat.S_ISDIR
        if (not expected(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022
                or (candidate == path and executable and not info.st_mode & 0o111)):
            raise SecurityError("unsafe protected path: " + str(candidate))
    return path
