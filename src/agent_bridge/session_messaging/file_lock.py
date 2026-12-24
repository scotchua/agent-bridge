"""Whole-file locks that end when the file closes (internal_nonclient)."""
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _Overlapped(ctypes.Structure):
        _fields_ = [('internal', ctypes.c_size_t), ('internal_high', ctypes.c_size_t),
                    ('offset', wintypes.DWORD), ('offset_high', wintypes.DWORD), ('event', wintypes.HANDLE)]

    _lock = ctypes.WinDLL('kernel32', use_last_error=True).LockFileEx
    _lock.restype = wintypes.BOOL
    _lock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                      ctypes.POINTER(_Overlapped)]


def take(handle, *, shared=False):
    """Lock an open file now, or raise OSError because another holder has it."""
    if fcntl is not None:
        fcntl.flock(handle.fileno(), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        return
    # A Windows lock also blocks reads of the bytes it covers, so it covers one
    # far past any content.
    where = _Overlapped(offset_high=0x40000000)
    if not _lock(msvcrt.get_osfhandle(handle.fileno()), 1 | (0 if shared else 2), 0, 1, 0, ctypes.byref(where)):
        raise ctypes.WinError(ctypes.get_last_error())
