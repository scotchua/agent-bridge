"""R11 metadata preflight for the real Claude configuration."""

import os
from pathlib import Path
import stat
import sys


def signin_files(home):
    """What a wake must read where Claude keeps its sign-in in a file: on
    Windows, which also needs its settings, and on Linux."""
    signin = Path(home) / '.claude' / '.credentials.json'
    return (signin, Path(home) / '.claude.json') if sys.platform == 'win32' else (signin,)


def verify_real_config(home, *, uid=None):
    """Check only ownership, mode and entry type. Never open provider files."""
    home = Path(home)
    if not home.is_absolute():
        return False
    if sys.platform == 'win32':
        from .win_files import is_ours
        # The sign-in is a file here, which a wake is allowed to read.
        return (is_ours(home, directory=True) and is_ours(home / '.claude', directory=True)
                and all(is_ours(path, directory=False, links=1) for path in signin_files(home)))
    if uid is None:
        uid = os.geteuid()
    for path, kind in ((home, stat.S_ISDIR), (home / '.claude', stat.S_ISDIR),
                       (home / '.claude.json', stat.S_ISREG),
                       *((path, stat.S_ISREG) for path in signin_files(home) if sys.platform != 'darwin')):
        try:
            info = path.lstat()
        except OSError:
            return False
        if (not kind(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022
                or not info.st_mode & stat.S_IRUSR):
            return False
        if kind is stat.S_ISDIR and not info.st_mode & stat.S_IXUSR:
            return False
        if kind is stat.S_ISREG and (info.st_nlink != 1 or info.st_mode & 0o077):
            return False
    return True
