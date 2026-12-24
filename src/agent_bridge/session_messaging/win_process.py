"""Read process facts on Windows (internal_nonclient). Changes nothing.

Every answer is read from the system through a handle to that one process, so
a pid that is reused between two calls gives two different start times.
"""
import contextlib
import ctypes
from ctypes import wintypes
import os
import re

QUERY, VM_READ, SYNCHRONIZE = 0x1000, 0x0010, 0x00100000
_SET_ASIDE = re.compile(r'(?<=\.exe)\.old(?:\.[0-9]+)+\Z', re.IGNORECASE)
ACCESS_DENIED, INVALID_PARAMETER, WAIT_TIMEOUT = 5, 87, 258
BASIC_INFORMATION, COMMAND_LINE_INFORMATION = 0, 60
PROCESS_INFORMATION, PROCESS_ID_INFORMATION = 5, 88
# Offsets in the 64-bit SYSTEM_PROCESS_INFORMATION.
LISTED_THREADS, LISTED_START, LISTED_PID = 4, 32, 80
MAX_LISTING = 1 << 26
SYSTEM = 4  # the pid of the system itself
LENGTH_MISMATCH = (0xC0000004, 0xC0000023, 0x80000005)
MAX_TEXT = 1024 * 1024
# Offsets in the 64-bit PEB and RTL_USER_PROCESS_PARAMETERS. A 32-bit process
# also has a 64-bit PEB, which is the one the system reports here.
PEB_PARAMETERS, PARAMETERS_CWD, PARAMETERS_ENV, PARAMETERS_ENV_SIZE = 0x20, 0x38, 0x80, 0x3F0

P = ctypes.c_void_p
_kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
_ntdll = ctypes.WinDLL('ntdll')
_advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
_shell32 = ctypes.WinDLL('shell32', use_last_error=True)
_ole32 = ctypes.WinDLL('ole32')


def _declare(function, result, *arguments):
    function.restype, function.argtypes = result, list(arguments)
    return function


_FILETIMES = [ctypes.POINTER(wintypes.FILETIME)] * 4
_open = _declare(_kernel32.OpenProcess, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_close = _declare(_kernel32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
_wait = _declare(_kernel32.WaitForSingleObject, wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
_times = _declare(_kernel32.GetProcessTimes, wintypes.BOOL, wintypes.HANDLE, *_FILETIMES)
_image = _declare(_kernel32.QueryFullProcessImageNameW, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
                  wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
_read = _declare(_kernel32.ReadProcessMemory, wintypes.BOOL, wintypes.HANDLE, P, P, ctypes.c_size_t,
                 ctypes.POINTER(ctypes.c_size_t))
_enumerate = _declare(_kernel32.K32EnumProcesses, wintypes.BOOL, P, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_free = _declare(_kernel32.LocalFree, P, P)
_query = _declare(_ntdll.NtQueryInformationProcess, wintypes.ULONG, wintypes.HANDLE, ctypes.c_int, P,
                  wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
_query_system = _declare(_ntdll.NtQuerySystemInformation, wintypes.ULONG, ctypes.c_int, P, wintypes.ULONG,
                        ctypes.POINTER(wintypes.ULONG))
_open_token = _declare(_advapi32.OpenProcessToken, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
                       ctypes.POINTER(wintypes.HANDLE))
_token = _declare(_advapi32.GetTokenInformation, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, P,
                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_sid_text = _declare(_advapi32.ConvertSidToStringSidW, wintypes.BOOL, P, ctypes.POINTER(P))
_split = _declare(_shell32.CommandLineToArgvW, P, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
_known_folder = _declare(_shell32.SHGetKnownFolderPath, ctypes.c_long, P, wintypes.DWORD, wintypes.HANDLE,
                         ctypes.POINTER(P))
_free_folder = _declare(_ole32.CoTaskMemFree, None, P)


class _UnicodeString(ctypes.Structure):
    _fields_ = [('length', wintypes.USHORT), ('capacity', wintypes.USHORT), ('buffer', P)]


class _ProcessIdInformation(ctypes.Structure):
    _fields_ = [('pid', P), ('image', _UnicodeString)]


class _BasicInformation(ctypes.Structure):
    _fields_ = [('exit_status', P), ('peb', P), ('affinity', P), ('priority', P), ('pid', P), ('parent', P)]


@contextlib.contextmanager
def _process(pid, access=QUERY):
    """A handle to a process that is still running, or None."""
    handle = _open(access | SYNCHRONIZE, False, pid) if type(pid) is int and pid > 0 else None
    try:
        # An exited process stays openable while anyone holds a handle to it.
        yield handle if handle and _wait(handle, 0) == WAIT_TIMEOUT else None
    finally:
        if handle:
            _close(handle)


def _start(handle):
    values = [wintypes.FILETIME() for _ in range(4)]
    if not _times(handle, *map(ctypes.byref, values)):
        return None
    return str(values[0].dwHighDateTime << 32 | values[0].dwLowDateTime)


def _started_as(path):
    """The path a program was started from. Claude's update renames the file of
    a program that is still running to <name>.exe.old.<number>.<number>, and the
    system then reports the new name for a session that is still open."""
    return _SET_ASIDE.sub('', path)


def _executable(handle):
    size = wintypes.DWORD(32768)
    text = ctypes.create_unicode_buffer(size.value)
    return _started_as(text.value) if _image(handle, 0, text, ctypes.byref(size)) and text.value else None


def _basic(handle):
    info = _BasicInformation()
    if _query(handle, BASIC_INFORMATION, ctypes.byref(info), ctypes.sizeof(info), None):
        return None
    return info


def _command_line(handle):
    needed = wintypes.ULONG()
    status = _query(handle, COMMAND_LINE_INFORMATION, None, 0, ctypes.byref(needed))
    if status not in LENGTH_MISMATCH or not ctypes.sizeof(_UnicodeString) <= needed.value <= MAX_TEXT:
        return None
    data = ctypes.create_string_buffer(needed.value)
    if _query(handle, COMMAND_LINE_INFORMATION, data, needed.value, ctypes.byref(needed)):
        return None
    text = _UnicodeString.from_buffer(data)
    if not text.buffer or not text.length:
        return None
    return ctypes.wstring_at(text.buffer, text.length // 2)


def split_command_line(line):
    if not line or '\0' in line:
        return None
    count = ctypes.c_int()
    values = _split(line, ctypes.byref(count))
    if not values:
        return None
    try:
        return tuple(ctypes.cast(values, ctypes.POINTER(wintypes.LPWSTR))[:count.value])
    finally:
        _free(values)


def _memory(handle, address, size):
    data, got = ctypes.create_string_buffer(size), ctypes.c_size_t()
    if not address or not _read(handle, address, data, size, ctypes.byref(got)) or got.value != size:
        return None
    return data.raw


def _pointer(handle, address):
    data = _memory(handle, address, 8) if address else None
    return int.from_bytes(data, 'little') if data else None


def _parameters(handle):
    info = _basic(handle)
    return _pointer(handle, info.peb + PEB_PARAMETERS) if info is not None and info.peb else None


def _cwd(handle):
    parameters = _parameters(handle)
    data = _memory(handle, parameters + PARAMETERS_CWD, ctypes.sizeof(_UnicodeString)) if parameters else None
    if data is None:
        return None
    text = _UnicodeString.from_buffer_copy(data)
    raw = _memory(handle, text.buffer, text.length) if text.length and not text.length % 2 else None
    if raw is None:
        return None
    path = raw.decode('utf-16-le')
    # The system keeps a trailing separator; only a drive's root needs it.
    return path if os.path.dirname(path) == path else path.rstrip('\\')


def enumerate_pids():
    count = 1024
    while True:
        pids, used = (wintypes.DWORD * count)(), wintypes.DWORD()
        if not _enumerate(pids, ctypes.sizeof(pids), ctypes.byref(used)):
            raise ctypes.WinError(ctypes.get_last_error())
        got = used.value // ctypes.sizeof(wintypes.DWORD)
        if got < count:
            return [pid for pid in pids[:got] if pid > 0]
        count *= 2


def executable(pid):
    with _process(pid) as handle:
        return _executable(handle) if handle else None


def image_name(pid):
    """The program file of any process, by the system's own device path, even
    one we may not open. '' for a part of the system that has no program file,
    None when it cannot be told."""
    text = ctypes.create_string_buffer(65534)
    info = _ProcessIdInformation(pid, _UnicodeString(0, len(text), ctypes.addressof(text)))
    if _query_system(PROCESS_ID_INFORMATION, ctypes.byref(info), ctypes.sizeof(info), None):
        return None
    return _started_as(text.raw[:info.image.length].decode('utf-16-le', 'surrogatepass'))


def start(pid):
    with _process(pid) as handle:
        return _start(handle) if handle else None


def _listing():
    """The system's list of processes, as bytes."""
    size = 1 << 20
    while True:
        data, needed = ctypes.create_string_buffer(size), wintypes.ULONG()
        status = _query_system(PROCESS_INFORMATION, data, size, ctypes.byref(needed))
        if not status:
            return data.raw[:needed.value]
        if status not in LENGTH_MISMATCH or size >= MAX_LISTING:
            return b''
        size *= 2


def listed_start(pid):
    """When any running process started, even one we may not open, or None."""
    data, entry = _listing(), 0
    while entry + LISTED_PID + 8 <= len(data):
        number = lambda offset, size=8: int.from_bytes(data[entry + offset:entry + offset + size], 'little')
        if number(LISTED_PID) == pid:
            # An ended process that someone holds is listed without threads.
            return str(number(LISTED_START)) if number(LISTED_THREADS, 4) and number(LISTED_START) else None
        step = number(0, 4)
        if not step:
            return None
        entry += step
    return None


def absent(pid):
    """True only when the system says no such process is running. A process we
    may not open exists."""
    handle = _open(QUERY | SYNCHRONIZE, False, pid)
    if not handle:
        return ctypes.get_last_error() == INVALID_PARAMETER
    try:
        return _wait(handle, 0) == 0
    finally:
        _close(handle)


def owner(pid=None):
    """The account a process runs as, or None. Without a pid, our own."""
    with _process(os.getpid() if pid is None else pid) as handle:
        token = wintypes.HANDLE()
        if not handle or not _open_token(handle, 0x0008, ctypes.byref(token)):
            return None
        try:
            data, needed, text = ctypes.create_string_buffer(256), wintypes.DWORD(), P()
            if not _token(token, 1, data, len(data), ctypes.byref(needed)):  # TokenUser
                return None
            if not _sid_text(P.from_buffer(data), ctypes.byref(text)):
                return None
            try:
                return ctypes.wstring_at(text.value)
            finally:
                _free(text)
        finally:
            _close(token)


def facts(pid):
    """(parent pid, start, executable, argv, cwd), or None unless every part
    could be read from one running process. The parent is 0 when the pid it
    named has since gone to a process that started later."""
    with _process(pid, QUERY | VM_READ) as handle:
        if not handle:
            return None
        began, path, info = _start(handle), _executable(handle), _basic(handle)
        argv, cwd = split_command_line(_command_line(handle)), _cwd(handle)
        if not began or not path or info is None or not argv or not cwd:
            return None
        parent = int(info.parent or 0)
    older = start(parent) if parent else None
    return (parent if older is not None and int(older) <= int(began) else 0), began, path, argv, cwd


def environment(pid):
    """A running process's environment, or None."""
    with _process(pid, QUERY | VM_READ) as handle:
        parameters = _parameters(handle) if handle else None
        if not parameters:
            return None
        address = _pointer(handle, parameters + PARAMETERS_ENV)
        size = _pointer(handle, parameters + PARAMETERS_ENV_SIZE)
        data = _memory(handle, address, size) if address and size and size <= MAX_TEXT and not size % 2 else None
    if data is None:
        return None
    result = {}
    for item in data.decode('utf-16-le', 'surrogatepass').split('\0'):
        if not item:
            break
        name, found, value = item[1:].partition('=')  # names may begin with "="
        if found:
            result[item[0] + name] = value
    return result


def account_home():
    """The profile folder of the account in our token, never %USERPROFILE%."""
    profile = (ctypes.c_ubyte * 16).from_buffer_copy(  # FOLDERID_Profile
        bytes.fromhex('8f856c5e220e60479afeea3317b67173'))
    text = P()
    try:
        if _known_folder(profile, 0, None, ctypes.byref(text)) or not text.value:
            raise OSError('account profile folder unavailable')
        return ctypes.wstring_at(text.value)
    finally:
        _free_folder(text)
