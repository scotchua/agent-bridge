"""R11 metadata preflight for the real Claude configuration."""

import os
from pathlib import Path
import stat


def verify_real_config(home, *, uid=None):
    """Check only ownership, mode and entry type. Never open provider files."""
    if uid is None:
        uid = os.geteuid()
    home = Path(home)
    if not home.is_absolute():
        return False
    for path, kind in ((home, stat.S_ISDIR), (home / '.claude', stat.S_ISDIR),
                       (home / '.claude.json', stat.S_ISREG)):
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
