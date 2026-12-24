"""Which installed Claude programs are accepted, so an update needs no hand edit.

Only these layouts count: the native installer's version folder, and the copies
the desktop app keeps in its own folders. All must be owned by this account or root
with no part of the path writable by anyone else. Accepting a path lets a
session register; it never allows a wake, which needs its own evidence.
"""
import os
from pathlib import Path
import re
import stat
import sys

from . import account

_VERSION = re.compile(r'(\d{1,6})\.(\d{1,6})\.(\d{1,6})')
LAUNCHER = ('.local', 'bin', 'claude.exe')
INSTALLER = ('.local', 'share', 'claude', 'versions')
DESKTOP = ('Library', 'Application Support', 'Claude', 'claude-code')
# The app also runs a copy from a folder named by one letter, not a version.
DESKTOP_FIXED = (*DESKTOP[:-1], 'claude-code-fixed')
_SLOT = re.compile(r'[a-z]')
_BUNDLE = ('claude.app', 'Contents', 'MacOS', 'claude')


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
        parts = (*parts[:-1], *(part.removesuffix('.exe') for part in parts[-1:]))
    if len(parts) == len(INSTALLER) + 1 and parts[:-1] == INSTALLER and _VERSION.fullmatch(parts[-1]):
        return 'installer', parts[-1]
    rest = parts[len(DESKTOP):]
    # <version>/claude.app/..., with at most one folder between them.
    if (parts[:len(DESKTOP)] == DESKTOP and len(rest) in (len(_BUNDLE) + 1, len(_BUNDLE) + 2)
            and rest[-len(_BUNDLE):] == _BUNDLE and _VERSION.fullmatch(rest[0])):
        return 'desktop', rest[0]
    if (parts[:len(DESKTOP_FIXED)] == DESKTOP_FIXED and rest[1:] == _BUNDLE
            and _SLOT.fullmatch(rest[0])):
        return 'desktop', None
    return None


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


def accepted(path, home=None, *, uid=None):
    """(kind, version) when this exact resolved path may be registered."""
    home = account_home() if home is None else Path(os.path.realpath(home))
    path = os.fspath(path)
    if os.path.realpath(path) != path:
        return None
    shape = _shape(path, home)
    if shape is None:
        return None
    if sys.platform == 'win32':
        from .win_files import ours_below
        trusted = ours_below(path, home)
    else:
        trusted = _trusted(path, os.geteuid() if uid is None else uid)
    return shape if trusted else None


def matcher(kind, home=None):
    """A launch-path check for the registry, evaluated at every registration."""
    def match(path):
        found = accepted(path, home)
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
