"""File ownership checks on Windows (internal_nonclient).

The counterpart of "owned by this account, not writable by others, and reached
through no link". SYSTEM and Administrators count as root does elsewhere.
"""
import contextlib
import ctypes
from ctypes import wintypes
import dataclasses
import os

from ..platform import platform
from ..platform.windows import (
    FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, INVALID_HANDLE_VALUE, OPEN_EXISTING,
    _BY_HANDLE_FILE_INFORMATION, kernel32,
)
from ..platform.windows_acl import (
    ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE, FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
    INHERIT_ONLY_ACE, SID_ADMINISTRATORS, SID_OWNER_RIGHTS, SID_SYSTEM, accepted_owners,
    judge_security,
)

GENERIC_READ, LIST_DIRECTORY = 0x80000000, 0x00020001  # the second adds READ_CONTROL
SHARE_KEEP_NAME, SHARE_ALL = 0x3, 0x7
# Any of these lets the holder change the object, its entries or its rules.
CHANGES = (0x2 | 0x4 | 0x10 | 0x40 | 0x100          # data, append, attributes, delete child
           | 0x10000 | 0x40000 | 0x80000             # delete, rules, owner
           | 0x40000000 | 0x10000000)                # generic write, generic all
# Wait, pass through, attributes, rules.
SHOW_ONLY = 0x100000 | 0x20 | 0x80 | 0x20000

_read_file = kernel32.ReadFile
_read_file.restype = wintypes.BOOL
_read_file.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                       ctypes.c_void_p]


def only_ours(state, caller, default_owner=None):
    """Whether nobody but this account, SYSTEM and Administrators owns or can
    change the object. Others may read it, as mode 0755 allows elsewhere."""
    if not caller or state is None or state.dacl is None:
        return False
    trusted = accepted_owners(caller, default_owner) | {SID_SYSTEM, SID_ADMINISTRATORS}
    if state.owner_sid not in trusted:
        return False
    for ace in state.dacl:
        if ace.type == ACCESS_DENIED_ACE_TYPE or ace.flags & INHERIT_ONLY_ACE:
            continue  # what children inherit is judged on each child
        if ace.type != ACCESS_ALLOWED_ACE_TYPE or ace.sid is None:
            return False
        if ace.mask & CHANGES and ace.sid not in trusted | {SID_OWNER_RIGHTS}:
            return False
    return True


def _only_shows(ace):
    """A sandbox may see that this one folder is there, and nothing in it."""
    return (ace.type == ACCESS_ALLOWED_ACE_TYPE and ace.sid is not None and ace.sid.startswith('S-1-15-')
            and not ace.flags and not ace.mask & ~SHOW_ONLY)


def is_private(path, *, inherited=False):
    """Whether only this account can open it. ``inherited`` is for an entry of
    a folder that was itself found private."""
    handle, directory, _ = platform._open_securable(os.fspath(path), write=False)
    if handle is None:
        return False
    try:
        state = platform._read_security(handle, directory)[0]
    finally:
        kernel32.CloseHandle(handle)
    caller = platform._caller_sid()
    if caller is None or state is None or state.dacl is None:
        return False
    state = dataclasses.replace(state, dacl=tuple(a for a in state.dacl if not (directory and _only_shows(a))))
    return not judge_security(state, caller, allow_inherited=inherited,
                              default_owner_sid=platform._default_owner_sid())


@contextlib.contextmanager
def opened(path, *, directory):
    """(handle, information) for a real file or folder of ours, else None. While
    a folder is open it cannot be renamed, deleted or replaced by a link."""
    handle = kernel32.CreateFileW(
        os.fspath(path), LIST_DIRECTORY if directory else GENERIC_READ,
        SHARE_KEEP_NAME if directory else SHARE_ALL, None, OPEN_EXISTING,
        FILE_FLAG_OPEN_REPARSE_POINT | (FILE_FLAG_BACKUP_SEMANTICS if directory else 0), None)
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        yield None
        return
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        good = (kernel32.GetFileInformationByHandle(handle, ctypes.byref(info))
                and not info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
                and bool(info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) is directory
                and only_ours(platform._read_security(handle, directory)[0],
                              platform._caller_sid(), platform._default_owner_sid()))
        yield (handle, info) if good else None
    finally:
        kernel32.CloseHandle(handle)


def is_ours(path, *, directory, links=None):
    with opened(path, directory=directory) as found:
        return found is not None and (links is None or found[1].nNumberOfLinks == links)


def ours_below(path, home):
    """Whether a file, and every folder from it up to the home, is ours."""
    path, home = os.path.normpath(path), os.path.normpath(home)
    if not is_ours(path, directory=False):
        return False
    while path != home:
        above = os.path.dirname(path)
        if above == path or not is_ours(above, directory=True):
            return False
        path = above
    return True


def read_private(root, folders, name, limit):
    """The bytes of root/folders/name, or None. Every folder is held open, so
    the path cannot lead elsewhere between its check and the read."""
    if not os.path.isabs(root) or any(set(part) & set('\\/:\0') or part in ('', '.', '..') for part in (*folders, name)):
        return None
    with contextlib.ExitStack() as held:
        path = os.path.normpath(root)  # a trailing separator would follow a link
        for part in ('', *folders):
            path = os.path.join(path, part) if part else path
            if held.enter_context(opened(path, directory=True)) is None:
                return None
        found = held.enter_context(opened(os.path.join(path, name), directory=False))
        if found is None:
            return None
        handle, info = found
        if info.nNumberOfLinks != 1 or info.nFileSizeHigh or info.nFileSizeLow > limit:
            return None
        data, got = ctypes.create_string_buffer(limit + 1), wintypes.DWORD()
        if not _read_file(handle, data, limit + 1, ctypes.byref(got), None) or got.value > limit:
            return None
        return data.raw[:got.value]


_replace_file = kernel32.ReplaceFileW
_replace_file.restype = wintypes.BOOL
_replace_file.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                          ctypes.c_void_p, ctypes.c_void_p]


def replace(path, new):
    """Put ``new`` in the place of an existing file, which keeps its rules."""
    if not _replace_file(os.fspath(path), os.fspath(new), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def private_folder(path, home):
    """Make an existing folder of ours readable by nobody else, or raise
    ValueError. It must lie inside the account's own profile, with no link on
    the way, and hold nothing another account owns or can reach."""
    home, path = os.path.realpath(home), os.fspath(path)
    if not os.path.isabs(path):
        raise ValueError('session messaging state directory must be absolute')
    try:
        inside = os.path.relpath(path, home).split(os.sep)
    except ValueError:  # another drive
        inside = ['..']
    if inside[0] in ('..', '.'):
        raise ValueError('session messaging state directory must be inside the account profile')
    with contextlib.ExitStack() as held:
        above = home
        for part in inside:
            if held.enter_context(opened(above, directory=True)) is None:
                raise ValueError('session messaging state directory has an untrusted ancestor')
            above = os.path.join(above, part)
        # New entries copy the folder's rules, so it comes first.
        if not is_private(path) and not platform._protect_path(path)[0]:
            raise ValueError('session messaging state directory is not a private directory')
        for entry in os.listdir(path):
            entry = os.path.join(path, entry)
            # A database journal may go between the listing and the look.
            if not is_private(entry, inherited=True) and os.path.lexists(entry):
                raise ValueError('session messaging state directory holds an untrusted entry')
