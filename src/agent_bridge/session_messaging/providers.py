"""Default provider configuration; launch paths remain unverified until measured."""
from pathlib import Path
import os
import re
import sys
from .broker import Provider, ProcessTable
from . import install_paths, session_store
from .session_store import claude_session

SHELLS = frozenset(('sh', 'bash', 'zsh', 'fish', 'dash', 'ksh'))
WINDOWS_SHELLS = frozenset(('cmd.exe', 'powershell.exe', 'pwsh.exe', 'bash.exe'))
_VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')


_WINDOW_FOLDER = re.compile(r'claude_[0-9.]+_[a-z0-9]+__' + install_paths.WINDOWS_PACKAGE)


def app_window(path):
    """Whether this is the Windows desktop app itself. Its program is also named
    claude.exe, but it only starts sessions and never is one. Only Windows can
    put a program in this folder."""
    if sys.platform != 'win32':
        return False
    # A 32-bit program sees another folder under ProgramFiles.
    programs = os.environ.get('ProgramW6432') or os.environ.get('ProgramFiles') or r'C:\Program Files'
    folder = Path(programs) / 'WindowsApps'
    above, parts = (tuple(part.lower() for part in Path(p).parts) for p in (folder, path))
    rest = parts[len(above):]
    return (parts[:len(above)] == above and len(rest) == 3 and rest[1:] == ('app', 'claude.exe')
            and _WINDOW_FOLDER.fullmatch(rest[0]) is not None)


def executable_matches(path, executable):
    """Whether a process's resolved executable path is the configured program.

    The kernel reports the resolved file, not the link. Claude's native
    installer links ``claude`` to ``.../claude/versions/<x.y.z>``, so that
    layout counts as ``claude`` too."""
    if app_window(path):
        return False
    parts = Path(path).parts
    if sys.platform == 'win32':  # names there ignore case
        parts = tuple(part.lower() for part in parts)
        parts = (*parts[:-1], *(part.removesuffix('.exe') for part in parts[-1:]))
    if not parts:
        return False
    return parts[-1] == executable or (executable == 'claude' and parts[-3:-1] == ('claude', 'versions')
                                       and _VERSION.fullmatch(parts[-1]) is not None)


def _classify(process, ancestors, *, provider, headless, resume, is_provider):
    modes = set()
    args = process.argv[1:]
    if any(f'/{provider}.app/' in p.executable.lower() for p in ancestors):
        modes.add('desktop')
    if headless(args):
        modes.add('headless')
    if resume(args):
        modes.add('resume')
    if any(is_provider(p) for p in ancestors):
        modes.add('nested')
    if not modes and ancestors:
        parent = Path(ancestors[0].executable).name
        if parent in SHELLS or (sys.platform == 'win32' and parent.lower() in WINDOWS_SHELLS):
            modes.add('tui')
    return modes


def claude_modes(process, ancestors, *, is_provider=lambda p: False):
    modes = _classify(process, ancestors, provider='claude', headless=lambda a: '-p' in a or '--print' in a, resume=lambda a: '-r' in a or '--resume' in a, is_provider=is_provider)
    if any(app_window(p.executable) for p in ancestors):
        modes = modes - {'tui'} | {'desktop'}
    # Reopening a chat in the app is still the app's session.
    return {'desktop'} if modes == {'desktop', 'resume'} else modes


def codex_modes(process, ancestors, *, is_provider=lambda p: False):
    return _classify(process, ancestors, provider='codex', headless=lambda a: 'exec' in a and not (len(a) >= 2 and a[:2] == ('exec', 'resume')), resume=lambda a: bool(a) and (a[0] == 'resume' or a[:2] == ('exec', 'resume')), is_provider=is_provider)


NON_INTERACTIVE = {
    'claude': lambda args: '-p' in args or '--print' in args,
    # Same test as codex_modes' headless check, so global options before
    # exec (codex -c k=v exec ...) still count (S1R-38 round 2).
    'codex': lambda args: 'exec' in args,
}


def non_interactive(name, process):
    """S1R-38: a non-interactive launch (how wakes run) is automation, never a
    person opening the session, so it must not cancel a wake. Unknown
    providers count as interactive, so a person's start still cancels."""
    check = NON_INTERACTIVE.get(name)
    return bool(check and check(tuple(process.argv[1:])))


def default_providers(stores):
    return {name: Provider(lambda path, name=name: executable_matches(path, name), stores[name], classifier)
            for name, classifier in (('claude', claude_modes), ('codex', codex_modes))}


VERIFIED_LAUNCH_PATHS = {}

# Configuration is deliberately separate from verified paths and store checks.
PROVIDER_CONFIG = {
    'claude': {'executable': 'claude', 'classifier': 'claude', 'default_ceiling': 'read', 'allowed_ceilings': ['read', 'write'], 'route': 'claude_resume'},
    'codex': {'executable': 'codex', 'classifier': 'codex', 'default_ceiling': 'read-only', 'allowed_ceilings': ['read-only', 'workspace-write'], 'route': 'codex_resume'},
}


def claude_store(processes):
    """The built-in Claude check: the record's provider process is still the
    same process, and Claude Code's own record binds it to this session."""
    def store(session_id, record):
        if not isinstance(session_id, str) or not session_id or record is None:
            return False
        def verified(process):
            return (process is not None and process.pid == record.provider_pid
                    and process.start == record.provider_start
                    # Linux marks a program that an update removed.
                    and process.executable.removesuffix(' (deleted)') == record.launch_path)

        process = processes.get(record.provider_pid)
        # Again after its file is read: it may have become another program.
        return (verified(process) and claude_session(process) == session_id
                and verified(processes.get(record.provider_pid)))
    return store


def configured_providers(table, stores, processes=None):
    processes = processes or ProcessTable()
    result = {}
    ceilings = {}
    routes = {}
    for name, entry in table.items():
        executable = entry['executable']
        kind = entry['classifier']
        default, allowed, route = entry['default_ceiling'], entry['allowed_ceilings'], entry['route']
        if (not isinstance(name, str) or not name or not isinstance(executable, str)
                or not executable or Path(executable).name != executable
                or not isinstance(allowed, (list, tuple, set)) or not allowed
                or any(not isinstance(x, str) or not x for x in allowed)
                or default not in allowed or not isinstance(route, str) or not route):
            raise ValueError('Invalid provider configuration')
        if kind == 'generic':
            headless, resume = entry['headless_tokens'], entry['resume_tokens']
            if any(not isinstance(tokens, (list, tuple)) or not tokens or any(not isinstance(t, str) or not t for t in tokens) for tokens in (headless, resume)):
                raise ValueError('Invalid generic classifier tokens')
            def classify(process, ancestors, *, is_provider=lambda p: False, name=name, headless=tuple(headless), resume=tuple(resume)):
                return _classify(process, ancestors, provider=name,
                                 headless=lambda args: any(t in args for t in headless),
                                 resume=lambda args: any(t in args for t in resume), is_provider=is_provider)
        elif kind in ('claude', 'codex'):
            classify = {'claude': claude_modes, 'codex': codex_modes}[kind]
        else:
            raise ValueError('Invalid classifier')
        session_of = None
        if name in stores:
            store = stores[name]
        elif name == 'claude':
            store, session_of = claude_store(processes), claude_session
        else:
            store = lambda sid, record: False
        result[name] = Provider(lambda path, executable=executable: executable_matches(path, executable),
                                store, classify, session_of, lambda: session_store._supported())
        ceilings[name] = (default, set(allowed))
        routes[name] = route
    return result, ceilings, routes
