"""Which installed Claude programs are accepted, so an update needs no hand edit.

Only two layouts count: the native installer's version folder and the copy the
desktop app keeps in its own bundle. On a Mac the app moves that copy, so one
found elsewhere in the app's own folder counts too, if macOS confirms that
Anthropic signed it. On Windows the app keeps its copy in one folder. All must be owned by this account or root
with no part of the path writable by anyone else. Accepting a path lets a
session register; it never allows a wake, which needs its own evidence.
"""
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import threading
import time

from . import account

_VERSION = re.compile(r'(\d{1,6})\.(\d{1,6})\.(\d{1,6})')
LAUNCHER = ('.local', 'bin', 'claude.exe')
INSTALLER = ('.local', 'share', 'claude', 'versions')
DESKTOP = ('Library', 'Application Support', 'Claude', 'claude-code')
APP_FOLDER = DESKTOP[:-1]
# The app's package name ends in its publisher's id. Windows gives that name to
# no other publisher's package, and the app names this folder after it.
WINDOWS_PACKAGE = 'pzs8sxrjxfjjc'
WINDOWS_DATA = ('AppData', 'Local', 'Claude-Data')
WINDOWS_DESKTOP = (*WINDOWS_DATA, f'claude_{WINDOWS_PACKAGE}', 'claude-code')
_BUNDLE = ('claude.app', 'Contents', 'MacOS', 'claude')
# Claude Code's own identifier, under Anthropic's Developer ID certificate.
_REQUIREMENT = ('identifier "com.anthropic.claude-code" and anchor apple generic'
                ' and certificate 1[field.1.2.840.113635.100.6.2.6] exists'
                ' and certificate leaf[field.1.2.840.113635.100.6.1.13] exists'
                ' and certificate leaf[subject.OU] = Q6L2SF6YDW')
_signed_files = {}
_looks = {}
_asking = threading.Lock()
# Within what the session hook waits for the broker (launcher.SIGN_UP_SECONDS).
SIGNATURE_SECONDS = 3
LOOK_SECONDS = 60  # for the look itself, which outlives the wait


def account_home():
    """The home in the account database, never the one in the environment."""
    return Path(account.home()).resolve()


def _shape(path, home):
    """(kind, version) for a path in an accepted layout, else None."""
    try:
        parts = Path(path).relative_to(home).parts
    except ValueError:
        return None
    if sys.platform == 'win32':
        # Windows runs a copy with a plain name; wakes run the versioned file.
        if parts == LAUNCHER:
            return 'installer', None
        rest = parts[len(WINDOWS_DESKTOP):]
        # <version>/claude.exe, with at most one folder between them.
        if (parts[:len(WINDOWS_DESKTOP)] == WINDOWS_DESKTOP and len(rest) in (2, 3)
                and rest[-1] == 'claude.exe' and _VERSION.fullmatch(rest[0])):
            return 'desktop', rest[0]
        parts = (*parts[:-1], *(part.removesuffix('.exe') for part in parts[-1:]))
    if len(parts) == len(INSTALLER) + 1 and parts[:-1] == INSTALLER and _VERSION.fullmatch(parts[-1]):
        return 'installer', parts[-1]
    rest = parts[len(DESKTOP):]
    # <version>/claude.app/..., with at most one folder between them.
    if (parts[:len(DESKTOP)] == DESKTOP and len(rest) in (len(_BUNDLE) + 1, len(_BUNDLE) + 2)
            and rest[-len(_BUNDLE):] == _BUNDLE and _VERSION.fullmatch(rest[0])):
        return 'desktop', rest[0]
    return None


def is_app_copy(path):
    """Whether a path is named like the Claude program the desktop app keeps."""
    if sys.platform == 'win32':
        parts = tuple(part.lower() for part in Path(path).parts)
        return parts[-1:] == ('claude.exe',) and WINDOWS_DATA[-1].lower() in parts
    return Path(path).parts[-len(_BUNDLE):] == _BUNDLE


def _state(path):
    info = os.lstat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _known_signed(path):
    """Whether this file, unchanged since, was found to be signed. Never slow."""
    try:
        return _signed_files.get(path) == _state(path)
    except OSError:
        return False


def _signed(path):
    """Whether macOS confirms Anthropic signed the bundle this program is in.

    The first look reads the whole program, which can take longer than a session
    can wait. It then goes on without the caller, so the next one is answered at
    once. Only a yes is kept."""
    if _known_signed(path):
        return True
    # Sessions opened together wait for one look instead of each starting one.
    with _asking:
        look = _looks.get(path)
        if look is None or not look.is_alive():
            look = _looks[path] = threading.Thread(target=_ask, args=(path,), daemon=True, name='signature-look')
            look.start()
    look.join(SIGNATURE_SECONDS)
    return _known_signed(path)


def _ask(path):
    try:
        # Taken first: a file changed during the look does not match it.
        state = _state(path)
        done = subprocess.run(['/usr/bin/codesign', '--verify', '--strict', f'-R={_REQUIREMENT}',
                               str(Path(path).parents[2])], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env={}, timeout=LOOK_SECONDS, shell=False)
        if done.returncode == 0:
            _signed_files[path] = state
    except (OSError, subprocess.SubprocessError):
        pass


def _trusted(path, uid):
    try:
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (uid, 0)
                or info.st_mode & 0o022 or not info.st_mode & stat.S_IXUSR):
            return False
        for parent in Path(path).parents:
            above = os.lstat(parent)
            writable = above.st_mode & 0o022
            if (not stat.S_ISDIR(above.st_mode) or above.st_uid not in (uid, 0)
                    or (writable and not (above.st_mode & stat.S_ISVTX and above.st_uid == 0))):
                return False
    except OSError:
        return False
    return True


def accepted(path, home=None, *, uid=None, look=True):
    """(kind, version) when this exact resolved path may be registered.

    With look false a signature nobody has asked about yet counts as none."""
    home = account_home() if home is None else Path(os.path.realpath(home))
    path = os.fspath(path)
    if os.path.realpath(path) != path:
        return None
    shape = _shape(path, home)
    if shape is None:
        moved = (sys.platform == 'darwin' and is_app_copy(path) and home.joinpath(*APP_FOLDER) in Path(path).parents
                 and _trusted(path, os.geteuid() if uid is None else uid) and (_signed if look else _known_signed)(path))
        return ('desktop', None) if moved else None
    if sys.platform == 'win32':
        from .win_files import ours_below
        trusted = ours_below(path, home)
    else:
        trusted = _trusted(path, os.geteuid() if uid is None else uid)
    return shape if trusted else None


def look_ahead(home=None):
    """Ask about the app's copies before a session waits for the answer. Only a
    hint of where they are: one found elsewhere is asked about when it signs up."""
    if sys.platform != 'darwin':
        return
    try:
        folder = (account_home() if home is None else Path(home)).joinpath(*APP_FOLDER)
        for depth in ('*', '*/*'):
            for path in sorted(folder.glob('/'.join((depth, *_BUNDLE)))):
                accepted(str(path), home)
                look = _looks.get(str(path))
                if look is not None:
                    look.join()  # one at a time, to leave room for a session's own
    except OSError:
        pass


def matcher(kind, home=None):
    """A launch-path check for the registry, evaluated at every registration.

    It runs under the broker's lock, so it never waits for macOS: the broker
    asks first, through ``accepted``, before it takes the lock."""
    def match(path):
        found = accepted(path, home, look=False)
        return found is not None and found[0] == kind
    return match


def newest_installer(home):
    """The newest accepted native-installer program, or None."""
    home = Path(os.path.realpath(home))
    try:
        names = os.listdir(home.joinpath(*INSTALLER))
    except OSError:
        return None
    versions = sorted((tuple(map(int, m.groups())), name) for name in names
                      if (m := _VERSION.fullmatch(name.removesuffix('.exe') if sys.platform == 'win32' else name)))
    for _, name in reversed(versions):
        path = str(home.joinpath(*INSTALLER, name))
        if accepted(path, home):
            return path
    return None


def version_of(path, home):
    """The version the folder layout names, or None. Nothing is run."""
    shape = _shape(path, Path(os.path.realpath(home))) if path else None
    return shape[1] if shape else None


def is_installer_layout(path, home):
    shape = _shape(path, Path(os.path.realpath(home)))
    return shape is not None and shape[0] == 'installer'
