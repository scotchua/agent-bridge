"""Start and reap an isolated wake root (internal_nonclient)."""
import ctypes
import os
import subprocess
import sys


def spawn_wake(argv, env, cwd):
    if sys.platform.startswith('linux'):
        return subprocess.Popen(argv, env=env, cwd=cwd, start_new_session=True, shell=False).pid
    if sys.platform != 'darwin':
        raise NotImplementedError('wake spawning unavailable on this platform')
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    try:
        disclaim = lib.responsibility_spawnattrs_setdisclaim
        chdir = lib.posix_spawn_file_actions_addchdir_np
    except AttributeError as exc:
        raise RuntimeError('required posix_spawn responsibility or chdir symbol missing') from exc
    pointer = ctypes.POINTER(ctypes.c_void_p)
    lib.posix_spawnattr_init.argtypes = [pointer]
    lib.posix_spawnattr_init.restype = ctypes.c_int
    lib.posix_spawnattr_destroy.argtypes = [pointer]
    lib.posix_spawnattr_destroy.restype = ctypes.c_int
    disclaim.argtypes = [pointer, ctypes.c_int]
    disclaim.restype = ctypes.c_int
    lib.posix_spawn_file_actions_init.argtypes = [pointer]
    lib.posix_spawn_file_actions_init.restype = ctypes.c_int
    lib.posix_spawn_file_actions_destroy.argtypes = [pointer]
    lib.posix_spawn_file_actions_destroy.restype = ctypes.c_int
    chdir.argtypes = [pointer, ctypes.c_char_p]
    chdir.restype = ctypes.c_int
    lib.posix_spawnp.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, pointer, pointer,
                                ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]
    lib.posix_spawnp.restype = ctypes.c_int
    def check(rc, operation):
        if rc:
            raise OSError(rc, operation)
    attr, actions = ctypes.c_void_p(), ctypes.c_void_p()
    check(lib.posix_spawnattr_init(ctypes.byref(attr)), 'posix_spawnattr_init')
    try:
        check(disclaim(ctypes.byref(attr), 1), 'responsibility_spawnattrs_setdisclaim')
        check(lib.posix_spawn_file_actions_init(ctypes.byref(actions)), 'posix_spawn_file_actions_init')
        try:
            if cwd is not None:
                check(chdir(ctypes.byref(actions), os.fsencode(cwd)), 'posix_spawn_file_actions_addchdir_np')
            args = (ctypes.c_char_p * (len(argv) + 1))(*(os.fsencode(a) for a in argv), None)
            entries = [os.fsencode(k) + b'=' + os.fsencode(v) for k, v in env.items()]
            envp = (ctypes.c_char_p * (len(entries) + 1))(*entries, None)
            pid = ctypes.c_int()
            check(lib.posix_spawnp(ctypes.byref(pid), args[0], ctypes.byref(actions), ctypes.byref(attr), args, envp), 'posix_spawnp')
            return pid.value
        finally:
            lib.posix_spawn_file_actions_destroy(ctypes.byref(actions))
    finally:
        lib.posix_spawnattr_destroy(ctypes.byref(attr))


def reap(pid):
    return os.waitpid(pid, 0)
