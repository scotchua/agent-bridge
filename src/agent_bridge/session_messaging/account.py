"""The account this process runs as (internal_nonclient)."""
import os
import sys


def current():
    """The numeric user id, or the account SID on Windows."""
    if sys.platform != 'win32':
        return os.geteuid()
    from . import win_process
    sid = win_process.owner()
    if not sid:
        raise OSError('own account unavailable')
    return sid


def home():
    """The home in the account database, never the one in the environment."""
    if sys.platform == 'win32':
        from . import win_process
        return win_process.account_home()
    import pwd
    return pwd.getpwuid(os.geteuid()).pw_dir


def name():
    """The account's short name, from the account database."""
    import pwd
    return pwd.getpwuid(os.geteuid()).pw_name


def python():
    """The Python program a wake and its hook run on, whichever one runs this.
    On Windows the services run on the windowless one: Claude started from it
    would open a window of its own. The program itself, never a link to it:
    a sandbox may not be able to follow one."""
    if sys.platform != 'win32':
        return os.path.realpath(sys.executable)
    folder, program = os.path.split(os.path.realpath(sys._base_executable))
    return os.path.join(folder, 'python.exe' if program.lower() == 'pythonw.exe' else program)
