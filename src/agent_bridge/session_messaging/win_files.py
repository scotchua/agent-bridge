"""File ownership checks on Windows (internal_nonclient). Changes nothing.

The counterpart of "owned by this account, not writable by others, and reached
through no link". SYSTEM and Administrators count as root does elsewhere.
"""
import contextlib
import ctypes
from ctypes import wintypes
import os

from ..platform import platform
from ..platform.windows import (
    FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, INVALID_HANDLE_VALUE, OPEN_EXISTING,
    _BY_HANDLE_FILE_INFORMATION, kernel32,
)
from ..platform.windows_acl import (
    ACCESS_ALLOWED_ACE_TYPE, ACCESS_DENIED_ACE_TYPE, FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
    INHERIT_ONLY_ACE, SID_ADMINISTRATORS, SID_OWNER_RIGHTS, SID_SYSTEM,
)

GENERIC_READ, LIST_DIRECTORY = 0x80000000, 0x00020001  # the second adds READ_CONTROL
SHARE_KEEP_NAME, SHARE_ALL = 0x3, 0x7
# Any of these lets the holder change the object, its entries or its rules.
CHANGES = (0x2 | 0x4 | 0x10 | 0x40 | 0x100          # data, append, attributes, delete child
           | 0x10000 | 0x40000 | 0x80000             # delete, rules, owner
           | 0x40000000 | 0x10000000)                # generic write, generic all

_read_file = kernel32.ReadFile
_read_file.restype = wintypes.BOOL
_read_file.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                       ctypes.c_void_p]


def only_ours(state, caller, default_owner=None):
    """Whether nobody but this account, SYSTEM and Administrators owns or can
    change the object. Others may read it, as mode 0755 allows elsewhere."""
    trusted = {caller, default_owner, SID_SYSTEM, SID_ADMINISTRATORS} - {None}
    if not caller or state is None or state.owner_sid not in trusted or state.dacl is None:
        return False
    for ace in state.dacl:
        if ace.type == ACCESS_DENIED_ACE_TYPE or ace.flags & INHERIT_ONLY_ACE:
            continue  # what children inherit is judged on each child
        if ace.type != ACCESS_ALLOWED_ACE_TYPE or ace.sid is None:
            return False
        if ace.mask & CHANGES and ace.sid not in trusted | {SID_OWNER_RIGHTS}:
            return False
    return True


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


def read_private(root, folders, name, limit):
    """The bytes of root/folders/name, or None. Every folder is held open, so
    the path cannot lead elsewhere between its check and the read."""
    if not os.path.isabs(root) or any(set(part) & set('\\/:\0') or part in ('', '.', '..') for part in (*folders, name)):
        return None
    with contextlib.ExitStack() as held:
        path = root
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
