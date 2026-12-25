"""One plain line for each thing a wake needs. Reads only; changes nothing.

Never prints message text, session ids, command lines or credentials.
"""
import os
from pathlib import Path
import socket
import stat
import sys
import time

from . import account, check_result, database, install_paths, installer, safe_edit, services
from .broker import PeerCredentials, ProcessTable
from .claude_config import verify_real_config
from .profile import SANDBOX_EXEC


def _settings(host, block, error):
    if error:
        return False, error
    if not block:
        return False, 'not set up; run setup'
    if block.get('enabled') is not True:
        return False, 'enabled is not true'
    if not all(isinstance(block.get(key), str) for key in ('socket', 'state_dir')):
        return False, 'socket or state_dir is missing'
    return True, 'enabled'


def _hook(host):
    document = safe_edit.json_object(safe_edit.read(host.claude_settings))
    if not installer.has_hook(document, host.claude_settings, installer.hook_command(host)):
        return False, 'the SessionStart hook is missing or points elsewhere; run setup'
    started = (host.program, host.python, *(installer.windows_programs(host) if host.platform == 'win32' else ()))
    if not all(os.access(path, os.X_OK) for path in started):
        return False, 'a program the hook or the services run is missing'
    return True, 'installed'


def _tools(host):
    present = host.tools.current()
    if present != host.tools_command and host.tools.program() is None:
        return False, 'no Claude from the native installer was found, so setup could not add them'
    if present is None:
        return False, 'Claude does not have the messaging tools; run setup'
    if present != host.tools_command:
        return False, 'the tools in Claude point elsewhere; run setup'
    return True, 'installed'


def _service(host, kind):
    path = services.definition_path(host, kind)
    data = safe_edit.read(path).data
    if data is None:
        return False, 'not installed; run setup'
    if data != services.definition(host, kind):
        return False, 'its definition differs from what setup writes'
    state = host.manager.state(services.LABELS[kind])
    if state == 'running':
        if services.read_state(host.state_dir(host.block()), kind) == 'waiting':
            holder = ('the room or another worker owns delivery' if kind == 'delivery'
                      else 'another broker holds the socket')
            return False, f'running and waiting: {holder}; it takes over when that ends'
        return True, 'running'
    if state == 'absent':
        return False, 'installed but not loaded; run setup'
    return False, 'loaded but not running; run setup to restart it'


def _socket(host, block, switch):
    path = host.socket(block)
    if sys.platform == 'win32':
        from . import win_pipe
        try:
            with win_pipe.connect(path, 1) as pipe:
                ours = PeerCredentials().uid(pipe) == account.current()
        except FileNotFoundError:
            return False, ('nobody is listening' if switch else
                           'nobody is listening; the broker waits until the global switch is on')
        except OSError:
            return False, 'the broker does not answer'
        return ours, 'this account is listening' if ours else 'another account is listening'
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, ('nobody is listening' if switch else
                       'nobody is listening; the broker waits until the global switch is on')
    if not stat.S_ISSOCK(info.st_mode):
        return False, 'the socket path is not a socket'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        try:
            sock.connect(os.fspath(path))
        except OSError:
            return False, 'nobody is listening (a stale socket file is there)'
        if PeerCredentials().uid(sock) != os.geteuid():
            return False, 'another account is listening'
    return True, 'this account is listening'


def _folders(host, block):
    wakes = block.get('wakes', {})
    claude = wakes.get('claude', {}) if isinstance(wakes, dict) else {}
    folders = claude.get('shared_folders', []) if isinstance(claude, dict) else []
    if not folders:
        return False, 'none allowed; use allow-folder'
    for folder in folders:
        host.check_folder(folder, block)
    return True, ', '.join(folders)


def _app_copies():
    """The programs this account's desktop app is running Claude from."""
    if sys.platform not in ('darwin', 'win32'):
        return []
    from .tracker import enumerate_pids
    table = ProcessTable()
    # Only this account's processes can be read in full.
    found = {pid for pid in enumerate_pids() if install_paths.is_app_copy(table.executable(pid) or '')}
    return sorted({process.executable for pid in found if (process := table.get(pid)) is not None})


def _unknown_apps(host):
    """Where the app runs Claude from that a session could not sign up from."""
    return [path for path in _app_copies() if install_paths.accepted(path, host.home) is None]


def _sessions(state_dir):
    path = Path(state_dir).resolve() / 'registry.db'
    if not path.exists():
        return False, '0 registered'
    with database.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        total, opted = db.execute('SELECT COUNT(*), COALESCE(SUM(opted_in), 0) FROM sessions').fetchone()
    return total > 0, f'{total} registered, {opted} opted in'


def _measurements(host, block):
    result = check_result.read(host.state_dir(block))
    if not result or not result['passed'] or not result.get('input'):
        return False, 'not measured yet; the safety check measures them'
    sizes = result['input']
    return True, (f'measured by the safety check: system {sizes.get("system_prompt_bytes")}, tools '
                  f'{sizes.get("tool_definition_bytes")}, hook {sizes.get("hook_output_bytes")} bytes')


def _cause(host, block):
    """Why a Claude wake would be refused for want of the safety check, or None."""
    root = str(host.state_dir(block))
    if host.platform.startswith('linux'):
        problem = host.sandbox_problem()
        if problem:
            return f'no sandbox for a wake is available: {problem}'
    elif host.platform != 'win32' and (host.platform != 'darwin' or not os.path.isfile(SANDBOX_EXEC)):
        return 'no sandbox for a wake is available on this computer'
    if check_result.running(root):
        return 'the check is running now; Claude wakes are held'
    cause = check_result.cause(root, host.home, block)
    if cause:
        return cause
    if not verify_real_config(host.home):
        if host.platform == 'darwin':
            return 'the Claude settings folder or ~/.claude.json is missing or not as expected'
        return ('the Claude settings folder, ~/.claude.json or the sign-in file ~/.claude/.credentials.json is '
                'missing or not as expected; sign in to Claude first')
    result = check_result.read(root)
    allowed = check_result.allowed_folders(block)
    folders = {*allowed, *_session_folders(root, allowed)}
    uncovered = [f for f in folders if os.path.isdir(f) and not check_result.covered(result, f)]
    if uncovered:
        return (f'passed for Claude {result["claude_version"]}, but not yet for {len(uncovered)} folder(s); '
                'run "session-messaging check"')
    return None


def _session_folders(state_dir, allowed):
    """The folders of the sessions that could be woken: signed up, and inside an
    allowed folder. The others are never woken, so need no check."""
    path = Path(os.path.realpath(state_dir)) / 'registry.db'
    if not path.exists():
        return []
    with database.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        found = {os.path.realpath(row[0]) for row in
                 db.execute("SELECT cwd FROM sessions WHERE provider='claude' AND opted_in=1")}
    roots = [os.path.realpath(folder) for folder in allowed]
    return [cwd for cwd in found if any(cwd == root or cwd.startswith(root + os.sep) for root in roots)]


def _safety_check(host, block):
    cause = _cause(host, block)
    checked = (check_result.read(host.state_dir(block)) or {}).get('claude_version')
    installed = check_result.installed_version(host.home, block)
    versions = f'Passed version: {checked if cause is None else "none"}; installed: {installed or "none found"}'
    if cause:
        return False, f'{cause}. {versions}'
    if check_result.claude_entry(block).get('enabled') is not True:
        return False, f'passed, but Claude wakes are off; "session-messaging on" turns them on. {versions}'
    return True, versions


def status(host):
    error = None
    try:
        block = host.block()
    except (safe_edit.Refused, OSError) as exc:
        block, error = {}, str(exc)
    state_dir = host.state_dir(block)
    switch = installer.switch_on(state_dir)
    checks = (
        ('settings', lambda: _settings(host, block, error)),
        ('hook', lambda: _hook(host)),
        *([('messaging tools', lambda: _tools(host))] if host.tools is not None else []),
        ('broker service', lambda: _service(host, 'broker')),
        ('delivery service', lambda: _service(host, 'delivery')),
        ('socket owner', lambda: _socket(host, block, switch)),
        ('global switch', lambda: (switch, 'on' if switch else 'off')),
        ('allowed folders', lambda: _folders(host, block)),
        ('registered sessions', lambda: _sessions(state_dir)),
        ('input measurements', lambda: _measurements(host, block)),
        ('safety check', lambda: _safety_check(host, block)),
    )
    ready = True
    for name, check in checks:
        try:
            working, reason = check()
        except safe_edit.Refused as exc:
            working, reason = False, str(exc)
        except Exception as exc:
            working, reason = False, f'could not be checked ({type(exc).__name__})'
        ready = ready and working
        host.say(f'{name}: {"working" if working else "NOT working"} - {reason}')
    try:
        for path in _unknown_apps(host):
            ready = False
            host.say(f'desktop app: NOT working - sessions cannot sign up from {path}')
    except Exception as exc:
        ready = False
        host.say(f'desktop app: NOT working - could not be checked ({type(exc).__name__})')
    blocked = services.read_last_block(state_dir)
    why = None
    if blocked is not None and blocked[0] in ('provenance_unverified', 'safety_unavailable'):
        try:
            why = _cause(host, block)
        except Exception:
            why = None
    host.say('last blocked wake: none recorded' if blocked is None else
             f'last blocked wake: {blocked[0]} at '
             f'{time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(blocked[1]))}'
             + (f' (now: {why})' if why else ''))
    host.say('Wakes: ready.' if ready else 'Wakes: NOT ready.')
    return 0 if ready else 1
