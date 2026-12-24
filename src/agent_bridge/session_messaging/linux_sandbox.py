"""A wake's sandbox on Linux, made by bubblewrap (internal_nonclient).

A wake starts from an empty file system and is given only what is named here.
It has its own network, with nothing on it, and its own process numbers: the
kernel keeps every process it starts inside, and ends them all with the first.
"""
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import sysconfig
import threading
import time

BWRAP = '/usr/bin/bwrap'
SYSTEM_DIRS = ('/usr/lib', '/usr/lib64', '/lib', '/lib64')
ISOLATION = ('--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent', '--new-session',
             '--cap-drop', 'ALL')

_wakes = {}  # pid of a started sandbox -> its marker
_lock = threading.Lock()


def _system():
    """The system's own libraries, where its programs expect them."""
    options = []
    for folder in SYSTEM_DIRS:
        if os.path.islink(folder):
            options += ['--symlink', os.readlink(folder), folder]
        elif os.path.isdir(folder):
            options += ['--ro-bind', folder, folder]
    if os.path.isfile('/etc/ld.so.cache'):
        options += ['--ro-bind', '/etc/ld.so.cache', '/etc/ld.so.cache']
    return options


def _python(program):
    """The interpreter and what it loads, which may be outside the system's."""
    # Compiled modules may have a folder of their own, next to the base Python
    # even when this one runs in a virtual environment.
    compiled = os.path.realpath(sysconfig.get_path('platstdlib', vars={'platbase': sys.base_prefix}))
    paths = [program, os.path.realpath(sysconfig.get_path('stdlib')), *([compiled] if os.path.isdir(compiled) else [])]
    library = Path(sysconfig.get_config_var('LIBDIR') or '/') / (sysconfig.get_config_var('INSTSONAME') or '')
    if library.is_file():
        # Looked for next to the real program, or where it was built to be.
        paths += [str(library), os.path.join(os.path.realpath(library.parent), library.name)]
    return [option for path in dict.fromkeys(paths) if not any(path.startswith(folder + '/') for folder in SYSTEM_DIRS)
            for option in ('--ro-bind', path, path)]


def command(argv, *, python, read=(), write=(), cwd):
    """``argv`` in a sandbox that holds the system's libraries, Python, and the
    named files and folders at their own paths."""
    options = [*ISOLATION, *_system(), *_python(python), '--proc', '/proc', '--dev', '/dev']
    for option, paths in (('--ro-bind', read), ('--bind', write)):
        for path in map(os.fspath, paths):
            if not os.path.isabs(path) or os.path.realpath(path) != path:
                raise ValueError('A sandbox path must be a real path')
            options += [option, path, path]
    return (BWRAP, *options, '--remount-ro', '/', '--chdir', os.fspath(cwd), '--', *argv)


def given(argv):
    """Every path a sandbox made by ``command`` was given."""
    options = argv[:argv.index('--')]
    return [options[at + 2] for at, option in enumerate(options) if option in ('--ro-bind', '--bind')]


def problem(run=subprocess.run):
    """Why this computer cannot make such a sandbox, or None."""
    try:
        info = os.stat(BWRAP)
    except OSError:
        return 'bubblewrap is not installed (on Ubuntu or Debian: sudo apt install bubblewrap)'
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        return f"{BWRAP} is not the system's own program"
    try:
        python = os.path.realpath(sys.executable)
        # What the programs in a wake load, some of it compiled.
        done = run(command((python, '-I', '-S', '-c', 'import json, socket, subprocess'), python=python,
                           cwd='/'), capture_output=True, timeout=30, stdin=subprocess.DEVNULL, env={}, cwd='/')
    except (OSError, subprocess.SubprocessError) as exc:
        return f'bubblewrap could not be started ({type(exc).__name__})'
    if done.returncode:
        reason = done.stderr.decode('utf-8', 'replace').strip().splitlines()
        if reason and reason[-1].startswith(('ModuleNotFoundError', 'ImportError')):
            return f'{python} does not work inside a sandbox ({reason[-1][:200]})'
        return 'this system does not let bubblewrap make a sandbox' + (f' ({reason[-1][:200]})' if reason else '')
    return None


def _namespace(pid):
    """The number of the process-number space a process is in, or None."""
    try:
        return int(os.readlink(f'/proc/{pid}/ns/pid').removeprefix('pid:[').removesuffix(']'))
    except (OSError, ValueError):
        return None


def _boot():
    """Names this run of the computer. Process numbers and start times begin
    again with the next one."""
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def _start(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        # An ended process keeps its number until it is collected. One whose
        # main thread alone has ended also reads Z, and still runs.
        return None if fields[0] == 'X' or (fields[0] == 'Z' and fields[17] == '1') else fields[19]
    except (OSError, IndexError):
        return None


def spawn(argv, env, cwd, *, stdin=None, stdout=None, stderr=None):
    """Start a command made by ``command`` and learn which space it is in."""
    reader, writer = os.pipe()
    try:
        try:
            child = subprocess.Popen((argv[0], '--info-fd', str(writer), *argv[1:]), env=env, cwd=cwd, stdin=stdin,
                                     stdout=stdout, stderr=stderr, start_new_session=True, pass_fds=(writer,))
        finally:
            os.close(writer)
        try:
            data, deadline = b'', time.monotonic() + 10
            while select.select([reader], [], [], max(0, deadline - time.monotonic()))[0]:
                chunk = os.read(reader, 4096)
                if not chunk:
                    break
                data += chunk
            first, space = (json.loads(data)[name] for name in ('child-pid', 'pid-namespace'))
            start = _start(first)
            if start is None or _namespace(first) != space:
                raise OSError('the sandbox did not start')
        except BaseException:
            child.kill()  # its sandbox ends with it
            child.wait()
            raise
    finally:
        os.close(reader)
    with _lock:
        _wakes[child.pid] = json.dumps([first, start, space, _boot()])
    return child


def marker(pid):
    """What names the sandbox started as ``pid``, or None."""
    with _lock:
        return _wakes.get(pid)


def is_marker(name):
    """Whether this names a sandbox, not a wake known by its environment."""
    return isinstance(name, str) and name.startswith('[')


def contains(name, pid):
    """Whether the kernel has this process in that sandbox. A space is gone,
    and its number free for another, once its first process has ended."""
    first, start, space, boot = json.loads(name)
    return boot == _boot() and _namespace(pid) == space and _start(first) == start


def outside(name, numbers):
    """This computer's own numbers for processes numbered inside a sandbox."""
    found = {}
    for pid in (int(entry) for entry in os.listdir('/proc') if entry.isdigit()):
        if contains(name, pid):
            try:
                status = Path(f'/proc/{pid}/status').read_text()
            except OSError:
                continue
            found[int(status.split('NSpid:')[1].splitlines()[0].split()[1])] = pid
    return [found[number] for number in numbers if number in found]


def stop(name):
    """End the first process, and with it, by the kernel, all the others."""
    first, start, _, boot = json.loads(name)
    if boot != _boot():
        return  # it ended with that run, and its number may be another's now
    try:
        handle = os.pidfd_open(first)
    except ProcessLookupError:
        return
    try:
        if _start(first) == start:  # the handle cannot come to mean another
            signal.pidfd_send_signal(handle, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        os.close(handle)


def release(pid):
    """Let go of a wake that has ended, and end anything it left running."""
    with _lock:
        name = _wakes.pop(pid, None)
    if name is not None:
        stop(name)
