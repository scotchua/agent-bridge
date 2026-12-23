"""Careful edits to JSON and plist files this project does not wholly own."""
from dataclasses import dataclass
import hashlib
import json
import os
import stat
import sys
import tempfile


MAX_BYTES = 64 * 1024 * 1024


class Refused(Exception):
    """The file is left as it is; the message says why."""


@dataclass(frozen=True)
class Snapshot:
    path: str
    data: bytes | None  # None: the file does not exist
    mode: int | None = None


def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def read(path, uid=None):
    """The file as it is now. Refuses a link, a non-file or another owner."""
    path = os.fspath(path)
    parent = os.path.dirname(path)
    if sys.platform == 'win32':
        return _read_windows(path, parent)
    uid = os.geteuid() if uid is None else uid
    try:
        above = os.lstat(parent)
    except FileNotFoundError:
        return Snapshot(path, None)
    if not stat.S_ISDIR(above.st_mode) or above.st_uid != uid:
        raise Refused(f'{parent} is not a real folder owned by this account')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return Snapshot(path, None)
    except OSError:
        raise Refused(f'{path} is a symlink or cannot be read') from None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
            raise Refused(f'{path} is not a single regular file owned by this account')
        return Snapshot(path, handle.read(), stat.S_IMODE(info.st_mode))


def _read_windows(path, parent):
    from . import win_files
    if not os.path.lexists(parent):
        return Snapshot(path, None)
    if not win_files.is_ours(parent, directory=True):
        raise Refused(f'{parent} is not a real folder owned by this account')
    if not os.path.lexists(path):
        return Snapshot(path, None)
    data = win_files.read_private(parent, (), os.path.basename(path), MAX_BYTES)
    if data is None:
        raise Refused(f'{path} is not a single regular file owned by this account')
    return Snapshot(path, data)


def unchanged(snapshot):
    if read(snapshot.path).data != snapshot.data:
        raise Refused(f'{snapshot.path} changed after the preview; nothing was written to it')


def write(snapshot, data, *, mode=None):
    """Replace the previewed file through a synced temporary file beside it."""
    directory = os.path.dirname(snapshot.path)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.agent-bridge-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            if sys.platform != 'win32':  # there it takes the folder's rules
                os.fchmod(handle.fileno(), mode if mode is not None else snapshot.mode or 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        unchanged(snapshot)
        if sys.platform == 'win32':
            from . import win_files
            if snapshot.data is None:
                os.rename(temporary, snapshot.path)  # never replaces a file there
            else:
                win_files.replace(snapshot.path, temporary)
        elif snapshot.data is None:
            os.link(temporary, snapshot.path)  # never replaces a newly created file
        else:
            os.replace(temporary, snapshot.path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    _sync(directory)


def remove(snapshot):
    unchanged(snapshot)
    os.unlink(snapshot.path)
    _sync(os.path.dirname(snapshot.path))


def _sync(directory):
    if sys.platform == 'win32':
        return  # a folder cannot be synced there
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _pairs(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate key')
    return value


def _constant(name):
    raise ValueError('non-standard number')


def json_object(snapshot):
    """The file as a JSON object (empty when absent), keeping key order."""
    if snapshot.data is None:
        return {}
    try:
        value = json.loads(snapshot.data.decode('utf-8'), object_pairs_hook=_pairs,
                           parse_constant=_constant)
    except (ValueError, RecursionError):
        raise Refused(f'{snapshot.path} is not valid JSON') from None
    if not isinstance(value, dict):
        raise Refused(f'{snapshot.path} does not hold a JSON object')
    return value


def json_bytes(value, like=None):
    """Serialize in the indent and line ending the file already used."""
    indent = 2
    for line in (like or b'').split(b'\n'):
        lead = line[:len(line) - len(line.lstrip(b' \t'))]
        if lead and line.strip():
            indent = lead.decode('ascii')
            break
    text = json.dumps(value, indent=indent, ensure_ascii=False)
    if like is None or like.endswith(b'\n'):
        text += '\n'
    if like is not None and b'\r\n' in like:
        text = text.replace('\n', '\r\n')
    return text.encode('utf-8')
