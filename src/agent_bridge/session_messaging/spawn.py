"""Start and reap an isolated wake root (internal_nonclient)."""
import ctypes
import os
import subprocess
import sys
import threading


class NotStarted(RuntimeError):
    """The launch failed before any process existed."""


_linux_children = {}
_linux_children_lock = threading.Lock()


def spawn_wake(argv, env, cwd, *, stdin=None, stdout=None, stderr=None, sandbox=None):
    if sys.platform == 'win32':
        from . import win_sandbox
        return win_sandbox.spawn(argv, env, cwd, sandbox=sandbox, stdin=stdin, stdout=stdout, stderr=stderr)
    if sys.platform.startswith('linux'):
        if sandbox is None:
            child = subprocess.Popen(argv, env=env, cwd=cwd, stdin=stdin, stdout=stdout,
                                     stderr=stderr, start_new_session=True, shell=False)
        else:
            from . import linux_sandbox
            child = linux_sandbox.spawn(argv, env, cwd, stdin=stdin, stdout=stdout, stderr=stderr)
        # Keep Popen alive until reap owns the exit status.
        with _linux_children_lock:
            _linux_children[child.pid] = child
        return child.pid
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
    lib.posix_spawn_file_actions_adddup2.argtypes = [pointer, ctypes.c_int, ctypes.c_int]
    lib.posix_spawn_file_actions_adddup2.restype = ctypes.c_int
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
            for target, source in enumerate((stdin, stdout, stderr)):
                if source is not None:
                    check(lib.posix_spawn_file_actions_adddup2(ctypes.byref(actions), source, target),
                          'posix_spawn_file_actions_adddup2')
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


def release(pid):
    """Let go of a wake that has ended. On Windows and Linux this also ends
    anything it left running; on a Mac the tracker does that."""
    if sys.platform == 'win32':
        from . import win_sandbox
        win_sandbox.release(pid)
    elif sys.platform.startswith('linux'):
        from . import linux_sandbox
        linux_sandbox.release(pid)


def reap(pid, *, block=True):
    if sys.platform == 'win32':
        from . import win_sandbox
        return win_sandbox.reap(pid, block=block)
    with _linux_children_lock:
        child = _linux_children.get(pid)
    if child is None:
        return os.waitpid(pid, 0 if block else os.WNOHANG)
    code = child.wait() if block else child.poll()
    if code is None:
        return 0, 0
    with _linux_children_lock:
        if _linux_children.get(pid) is child:
            del _linux_children[pid]
    return pid, code << 8 if code >= 0 else -code
