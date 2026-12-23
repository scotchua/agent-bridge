"""Read Claude Code's own record of which session a live process holds.

A running Claude Code keeps ``<account home>/.claude/sessions/<pid>.json``.
macOS, Windows and Linux only: the start time comparison relies on the form
Claude records there, so elsewhere ``claude_session`` returns None (fail closed).
"""
import calendar
import json
import os
import re
import stat
import sys

from . import account

MAX_RECORD_BYTES = 64 * 1024

_DAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
# An explicit table: strptime reads names in the current locale.
_MONTHS = {name: number for number, name in enumerate(
    ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'), 1)}
_PROC_START = re.compile(r'([A-Z][a-z]{2}) ([A-Z][a-z]{2}) {1,2}([0-9]{1,2}) '
                         r'([0-9]{2}):([0-9]{2}):([0-9]{2}) ([0-9]{4})')
_KERNEL_START = re.compile(r'([0-9]{1,12})\.[0-9]{6}')
_FILETIME = re.compile(r'[1-9][0-9]{16,18}')
_TICKS = re.compile(r'[1-9][0-9]{0,18}')
_SESSION_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')


def _supported():
    return sys.platform in ('darwin', 'win32') or sys.platform.startswith('linux')


def _account_home():
    """The home in the account database, never the one in the environment."""
    return account.home()


def _utc_seconds(text):
    """Epoch seconds for a UTC C-locale ctime string, or None."""
    match = _PROC_START.fullmatch(text) if isinstance(text, str) else None
    if match is None:
        return None
    weekday, month_name, *numbers = match.groups()
    month = _MONTHS.get(month_name)
    day, hour, minute, second, year = map(int, numbers)
    if (month is None or year < 1970 or not 1 <= day <= calendar.monthrange(year, month)[1]
            or hour > 23 or minute > 59 or second > 59
            or _DAYS[calendar.weekday(year, month, day)] != weekday):
        return None
    return calendar.timegm((year, month, day, hour, minute, second))


def _private(info, kind):
    return kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022


def _read_record(home, pid):
    """The record's bytes, reached without following any link, or None."""
    if sys.platform == 'win32':
        from . import win_files
        return win_files.read_private(home, ('.claude', 'sessions'), f'{pid}.json', MAX_RECORD_BYTES)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    descriptors = []
    if not os.path.isabs(home):
        return None
    try:
        descriptors.append(os.open(home, flags | os.O_DIRECTORY))
        if not _private(os.fstat(descriptors[-1]), stat.S_ISDIR):
            return None
        for name in ('.claude', 'sessions'):
            descriptors.append(os.open(name, flags | os.O_DIRECTORY, dir_fd=descriptors[-1]))
            if not _private(os.fstat(descriptors[-1]), stat.S_ISDIR):
                return None
        descriptors.append(os.open(f'{pid}.json', flags, dir_fd=descriptors[-1]))
        info = os.fstat(descriptors[-1])
        if not _private(info, stat.S_ISREG) or info.st_nlink != 1 or info.st_size > MAX_RECORD_BYTES:
            return None
        data = b''
        while len(data) <= MAX_RECORD_BYTES:
            chunk = os.read(descriptors[-1], MAX_RECORD_BYTES + 1 - len(data))
            if not chunk:
                return data
            data += chunk
        return None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def _same_start(recorded, start):
    """Whether Claude's record names this process's start, to the precision of
    the platform's record: a second on macOS, the exact value elsewhere."""
    if sys.platform.startswith('linux'):  # clock ticks since the computer started
        return isinstance(recorded, str) and _TICKS.fullmatch(recorded) is not None and recorded == start
    if sys.platform == 'win32':
        return isinstance(recorded, str) and _FILETIME.fullmatch(recorded) is not None and recorded == start
    kernel = _KERNEL_START.fullmatch(start)
    return kernel is not None and _utc_seconds(recorded) == int(kernel.group(1))


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate key')
    return value


def _reject(constant):
    raise ValueError('non-standard constant')


def claude_session(process, *, home=None):
    """The session id Claude Code's record binds to exactly this process, or
    None. Never raises and never logs record content. ``home`` is for tests."""
    try:
        if not _supported():
            return None
        pid = process.pid
        if type(pid) is not int or pid <= 0 or not isinstance(process.start, str):
            return None
        data = _read_record(_account_home() if home is None else home, pid)
        if data is None:
            return None
        record = json.loads(data.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_reject)
        if not isinstance(record, dict) or type(record.get('pid')) is not int or record['pid'] != pid:
            return None
        session_id = record.get('sessionId')
        if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
            return None
        if not _same_start(record.get('procStart'), process.start):
            return None
        return session_id
    except Exception:
        return None
