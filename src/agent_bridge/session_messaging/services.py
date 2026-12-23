"""The two per-user macOS services and the loops they run."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import plistlib
import socket
import stat
import subprocess
import time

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
