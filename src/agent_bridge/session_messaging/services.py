"""The two per-user services and the loops they run: launchd agents on a Mac,
sign-in tasks on Windows, systemd user services on Linux."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import plistlib
import socket
import stat
import subprocess
import sys
import threading
import time
from xml.sax.saxutils import escape

from .. import store
from . import check_watch

LABELS = {'broker': 'com.agent-bridge.session-broker', 'delivery': 'com.agent-bridge.session-delivery'}
ACTIONS = {'broker': 'broker-service', 'delivery': 'deliver'}
# Receipt, logs and the last blocked reason live here, outside the top level of
# the state folder, whose entries the broker scans.
HOST_DIR = 'host'
LOG_BYTES, LOG_COPIES = 2 * 1024 * 1024, 3


def plist_path(home, kind):
    return Path(home) / 'Library' / 'LaunchAgents' / f'{LABELS[kind]}.plist'


def plist_bytes(kind, program, python):
    return plistlib.dumps({
        'Label': LABELS[kind],
        'ProgramArguments': [str(program), 'session-messaging', ACTIONS[kind]],
        'RunAtLoad': True,  # and so at every sign-in
        'KeepAlive': {'SuccessfulExit': False},  # restart after a crash only
        'ThrottleInterval': 30,
        'ExitTimeOut': 30,
        'ProcessType': 'Background',
        'Umask': 0o077,
        'EnvironmentVariables': {'AGENT_BRIDGE_PYTHON': str(python)},
        # launchd never trims its own files; the service writes a capped log.
        'StandardOutPath': '/dev/null',
        'StandardErrorPath': '/dev/null',
    })


def definition_path(host, kind):
    """Where the service is described. On Windows this is our copy of what the
    task was registered from."""
    if host.platform == 'win32':
        return host.home / '.agent-bridge' / 'session-services' / f'{LABELS[kind]}.xml'
    if host.platform.startswith('linux'):
        return host.home / '.config' / 'systemd' / 'user' / f'{LABELS[kind]}.service'
    return plist_path(host.home, kind)


def definition(host, kind):
    if host.platform == 'win32':
        return task_bytes(kind, host.starter, host.python)
    if host.platform.startswith('linux'):
        return unit_bytes(kind, host.program, host.python)
    return plist_bytes(kind, host.program, host.python)


def _quoted(text):
    """One word of a unit file's command or environment line."""
    return '"' + str(text).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def unit_bytes(kind, program, python):
    # The colon keeps systemd from reading a dollar sign as a variable.
    command = _quoted(program)
    return f'''[Unit]
Description=agent-bridge session messaging ({kind})
StartLimitIntervalSec=0

[Service]
ExecStart=:{command} session-messaging {ACTIONS[kind]}
Environment={_quoted(f'AGENT_BRIDGE_PYTHON={python}')}
Restart=on-failure
RestartSec=30
TimeoutStopSec=30
UMask=0077
Nice=5
StandardOutput=null
StandardError=null

[Install]
WantedBy=default.target
'''.encode('utf-8')


def windowless(python):
    return str(Path(python).with_name('pythonw.exe'))


def task_bytes(kind, starter, python):
    from . import account
    user = escape(account.current())
    arguments = subprocess.list2cmdline(['-P', str(starter), 'session-messaging', ACTIONS[kind]])
    # The windowless Python. A task that fails is not run again by itself, so a
    # second trigger starts it each minute unless it is running.
    program = windowless(python)
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger><UserId>{user}</UserId></LogonTrigger>
    <TimeTrigger>
      <Repetition><Interval>PT1M</Interval></Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(program))}</Command>
      <Arguments>{escape(arguments)}</Arguments>
    </Exec>
  </Actions>
</Task>
'''.encode('utf-16')


class TaskManager:
    """The same for tasks of the signed-in Windows account."""

    def __init__(self, run=subprocess.run, sleep=time.sleep):
        self.run, self.sleep = run, sleep

    def _call(self, program, *args):
        from .win_sandbox import windows_folder
        return self.run([str(windows_folder() / 'System32' / program), *args], capture_output=True, timeout=60,
                        stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)

    def state(self, label):
        """'running', 'loaded' or 'absent'. The number is the same in every
        language Windows speaks."""
        done = self._call('WindowsPowerShell\\v1.0\\powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                          "$ErrorActionPreference='Stop'; $t = Get-ScheduledTask -TaskPath '\\' | "
                          f"Where-Object TaskName -eq '{label}'; if ($t) {{ [int]$t.State }} else {{ 'absent' }}")
        answer = done.stdout.strip()
        if done.returncode or not answer:
            raise RuntimeError('Windows could not list its tasks')
        return 'absent' if answer == b'absent' else 'running' if answer == b'4' else 'loaded'

    def load(self, label, path):
        if (self._call('schtasks.exe', '/create', '/tn', f'\\{label}', '/xml', str(path), '/f').returncode
                or self._call('schtasks.exe', '/run', '/tn', f'\\{label}').returncode):
            raise RuntimeError(f'Windows could not start the task {label}')

    def unload(self, label):
        # Disabled first, or its trigger could start it again before it goes.
        for action in (('/change', '/disable'), ('/end',)):
            self._call('schtasks.exe', action[0], '/tn', f'\\{label}', *action[1:])
        for attempt in range(20):
            if self.state(label) != 'running':
                break
            self.sleep(1)
        self._call('schtasks.exe', '/delete', '/tn', f'\\{label}', '/f')
        if self.state(label) != 'absent':
            raise RuntimeError(f'Windows could not remove the task {label}')


class LaunchctlManager:
    """Services in the signed-in user's own session, never a system domain."""

    def __init__(self, uid, run=subprocess.run, sleep=time.sleep):
        if uid == 0:
            self.domain = None
        else:
            self.domain = f'gui/{uid}'
        self.run, self.sleep = run, sleep

    def _call(self, *args):
        if self.domain is None:
            raise RuntimeError('Services are never installed for root')
        return self.run(['/bin/launchctl', *args], capture_output=True, timeout=60)

    def state(self, label):
        """'running', 'loaded' or 'absent'."""
        done = self._call('print', f'{self.domain}/{label}')
        if done.returncode:
            return 'absent'
        return 'running' if b'state = running' in done.stdout else 'loaded'

    def load(self, label, path):
        # A just-removed service can still be leaving, so try again briefly.
        for attempt in range(5):
            if not self._call('bootstrap', self.domain, str(path)).returncode:
                return
            self.sleep(1)
        raise RuntimeError(f'launchctl could not load {label}')

    def unload(self, label):
        self._call('bootout', f'{self.domain}/{label}')
        for attempt in range(40):
            if self.state(label) == 'absent':
                return
            self.sleep(1)
        raise RuntimeError(f'launchctl could not unload {label}')


class SystemdManager:
    """The same for the signed-in Linux account's own services."""

    def __init__(self, uid, run=subprocess.run, sleep=time.sleep, env=None):
        self.run, self.sleep = run, sleep
        self.env = dict(os.environ if env is None else env)
        self.env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{uid}')

    def _call(self, *args):
        try:
            return self.run(['/usr/bin/systemctl', '--user', '--no-pager', *args], capture_output=True, timeout=90,
                            stdin=subprocess.DEVNULL, env=self.env)
        except FileNotFoundError:
            raise RuntimeError('This Linux has no systemd, which runs the services') from None

    def state(self, label):
        """'running', 'loaded' or 'absent'. A unit file alone is not loaded."""
        done = self._call('show', f'{label}.service', '-p', 'ActiveState', '-p', 'UnitFileState')
        facts = dict(line.split('=', 1) for line in done.stdout.decode('utf-8', 'replace').splitlines() if '=' in line)
        if done.returncode or 'ActiveState' not in facts:
            raise RuntimeError("Linux could not list this account's services (sign in on it directly, not with su)")
        if facts['ActiveState'] not in ('inactive', 'failed', 'activating'):
            return 'running'
        # Waiting to be started again after a crash is not running.
        return 'loaded' if facts.get('UnitFileState') == 'enabled' else 'absent'

    def load(self, label, path):
        if (self._call('daemon-reload').returncode or self._call('enable', f'{label}.service').returncode
                or self._call('restart', f'{label}.service').returncode):
            raise RuntimeError(f'systemd could not start {label}')

    def unload(self, label):
        self._call('disable', '--now', f'{label}.service')
        self._call('reset-failed', f'{label}.service')
        for attempt in range(40):
            if self.state(label) == 'absent':
                return
            self.sleep(1)
        raise RuntimeError(f'systemd could not remove {label}')


def service_log(state_dir, name):
    directory = store.secure_mkdir(os.path.join(state_dir, HOST_DIR))
    path = os.path.join(directory, f'{name}.log')
    handler = RotatingFileHandler(path, maxBytes=LOG_BYTES, backupCount=LOG_COPIES)
    os.chmod(path, 0o600)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    log = logging.getLogger(f'agent_bridge.session.{name}')
    log.handlers[:] = [handler]
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


class _Until:
    """A stop signal that also fires when the settings or the switch change."""

    def __init__(self, stop, changed):
        self.stop, self.changed = stop, changed

    def is_set(self):
        return self.stop.is_set() or self.changed()


def _at_most_every(seconds, check, clock=time.monotonic):
    """``check``, run again only once its last answer is this old."""
    answer, due = False, clock() + seconds

    def cached():
        nonlocal answer, due
        if clock() >= due:
            answer, due = check(), clock() + seconds
        return answer
    return cached


def last_block_path(state_dir):
    return os.path.join(state_dir, HOST_DIR, 'last-block.json')


def record_blocks(coordinator, state_dir, clock=time.time):
    """Keep the latest fixed reason code a wake was blocked for. No ids."""
    inner = coordinator.ownership

    def ownership(target):
        result = inner(target)
        blocked = coordinator.last_block() if result == 'unknown' else None
        if blocked:
            store.atomic_write_json(last_block_path(state_dir), {'reason': blocked[1], 'at': int(clock())})
        return result

    coordinator.ownership = ownership


def read_last_block(state_dir):
    try:
        with open(last_block_path(state_dir), 'rb') as handle:
            value = json.loads(handle.read(4096))
        return value['reason'], int(value['at'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def clear_stale_socket(path):
    """False when a broker is already listening. A socket file left by a crash
    is removed, or the new broker could never bind."""
    if sys.platform == 'win32':
        from . import win_pipe
        try:
            win_pipe.connect(path, 2).close()
        except FileNotFoundError:
            return True
        except OSError:
            pass
        return False
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError('The broker socket path holds something else')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        try:
            probe.connect(os.fspath(path))
        except FileNotFoundError:
            return True
        except ConnectionRefusedError:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            return True
        except OSError:
            return False  # something may be there, only slow; look again later
    return False


RETRY_SECONDS = 30.0


def _state_path(state_dir, name):
    return os.path.join(state_dir, HOST_DIR, f'{name}-state.json')


def _set_state(state_dir, name, state):
    store.atomic_write_json(_state_path(state_dir, name), {'state': state})


def read_state(state_dir, name):
    """What the service last said it was doing, or None."""
    try:
        with open(_state_path(state_dir, name), 'rb') as handle:
            return json.loads(handle.read(4096))['state']
    except (OSError, ValueError, KeyError, TypeError):
        return None


def run_broker(stop, load, say, *, poll=5.0):
    """Serve registrations while the global switch is on. ``load`` returns the
    current (settings, local_first_min_bytes). While another broker holds the
    socket, wait for it instead of exiting, which launchd would not restart."""
    from . import launcher
    last = None
    while not stop.is_set():
        cfg, minimum = load()
        if cfg.get('enabled') is not True:
            say('session messaging is disabled')
            return 0
        allowed = launcher._allowed(cfg)
        state_dir = launcher._state(cfg)[0]
        if not allowed:
            if last != 'idle':
                if last is not None:
                    say('switched off; not listening')
                last = 'idle'
                _set_state(state_dir, 'broker', last)
            stop.wait(poll)
            continue
        if not clear_stale_socket(cfg['socket']):
            if last != 'waiting':
                last = 'waiting'
                _set_state(state_dir, 'broker', last)
                say('another broker holds the socket; waiting for it')
            stop.wait(RETRY_SECONDS)
            continue
        broker = launcher.build_broker(cfg, minimum, include_wakes=False)
        last = 'listening'
        _set_state(state_dir, 'broker', last)
        say('broker listening')
        if cfg.get('claude_installed_paths') is True:
            from . import install_paths
            threading.Thread(target=install_paths.look_ahead, daemon=True, name='look-ahead').start()
        # Asked about five times a second, so the files are read less often.
        launcher.serve_broker(broker, cfg, _Until(stop, _at_most_every(
            1.0, lambda: load()[0] != cfg or not broker.switches.global_enabled())))
    return 0


def run_delivery(stop, load, say, *, poll=1.0, build=None, watch=None):
    """Deliver while the switch is on, stopping only between messages. While the
    room or another worker owns delivery, wait for it to let go; an exit would
    leave delivery dead until the next sign-in."""
    from . import launcher
    build = build or launcher.build_coordinator
    watch = watch or check_watch.Watch(say)
    last = None  # one log line per change of state, not one per retry
    while not stop.is_set():
        cfg, minimum = load()
        if cfg.get('enabled') is not True:
            say('session messaging is disabled')
            return 0
        allowed = launcher._allowed(cfg)
        state_dir = launcher._state(cfg)[0]
        if not allowed:
            if last != 'idle':
                last = 'idle'
                _set_state(state_dir, 'delivery', last)
            stop.wait(poll)  # own nothing while off, so the room still can
            continue
        # A coordinator is built from the stored check, so a new one replaces it.
        checked = watch.version(cfg)
        try:
            coordinator = build(cfg, minimum)
        except RuntimeError as exc:
            if str(exc) != 'Lifecycle database already owned':
                raise
            if last != 'waiting':
                last = 'waiting'
                _set_state(state_dir, 'delivery', last)
                say('delivery is owned by the room or another worker; waiting for it')
            stop.wait(RETRY_SECONDS)
            continue
        try:
            record_blocks(coordinator, state_dir)
            until = _Until(stop, lambda: load()[0] != cfg or watch.version(cfg) != checked
                           or not coordinator.switches.global_enabled())
            coordinator.hold = lambda target: watch.holds(cfg, coordinator.registry, target)
            if last != 'delivering':
                last = 'delivering'
                _set_state(state_dir, 'delivery', last)
                say('delivering')
            while not until.is_set():
                launcher.deliver_once(coordinator, until)
                stop.wait(poll)
        finally:
            coordinator.lifecycle.close()
    return 0
