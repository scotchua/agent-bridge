"""Filesystem and peer checks, with injectable ownership only for offline tests."""
from pathlib import Path
import stat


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
    # macOS/BSD kernel credentials, never any UID supplied by the request.
    if not hasattr(connection, "getpeereid"):
        raise SecurityError("getpeereid is required on the installed host")
    return connection.getpeereid()
