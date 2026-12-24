"""on, off, allow-folder, remove-folder and the dispatch for operator commands.

Widening needs a person at a terminal. That stops accidents and agent
mistakes, not a hostile program running under the same account.
"""
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import threading

from . import database, installer, safe_edit, services
from .messages import MessageStore
from .profile import check_shared_folders
from .safe_edit import Refused

_TERMINAL = 'operator-terminal'


def _configured(host):
    block = host.block()
    if block.get('enabled') is not True:
        raise Refused('Session messaging is not set up. Run "agent-bridge session-messaging setup" first.')
    return block


def on(host):
    snapshot = safe_edit.read(host.config_path)
    block = _configured(host)
    wakes = block.get('wakes', {})
    claude = wakes.get('claude', {}) if isinstance(wakes, dict) else None
    if not isinstance(claude, dict):
        raise Refused('session_messaging.wakes in the local config is not an object')
    host.say('This turns the global switch from off to on, and sets wakes.claude.enabled to true in '
             f'{snapshot.path}:\n'
             '- the broker starts registering new sessions (one that is already open can sign up with register_session);\n'
             '- the delivery service starts, and owns delivery while the switch is on;\n'
             '- a session can be woken once it signs up for messages, if it works in a folder you allowed; '
             'one that was shut off stays off, and its queued messages are held;\n'
             '- a Claude wake is refused until the safety check passes (the delivery service runs it '
             'before the first one, or run "session-messaging check");\n'
             '- another program running under your account can read a wake\'s environment.')
    if not host.confirm('turn on'):
        return 1
    _, _, switches = installer._state(host, block)
    if claude.get('enabled') is not True:
        _write_claude(host, snapshot, enabled=True)
    switches.approval_verifier = lambda reference: reference == _TERMINAL
    switches.set_global(True, _TERMINAL)
    host.say('The global switch is on.')
    return 0


def check(host):
    """Records evidence only from what it observes, so it needs no prompt."""
    from . import safety_check
    result = safety_check.run(_configured(host), say=host.say)
    if result['passed']:
        host.say(f'The safety check passed for Claude {result["claude_version"]}. It covers: '
                 f'{", ".join(result["folders"]) or "no folder yet (none is allowed or registered)"}')
        return 0
    host.say('The safety check did NOT pass. Claude wakes are refused.')
    for reason in result['reasons']:
        host.say(f'- {reason}')
    return 1


def off(host):
    """Always works, without a prompt."""
    try:
        block = host.block()
    except (Refused, OSError):
        try:
            if not host.config_path.is_file():  # a pipe would block here
                raise ValueError('not a file')
            block = json.loads(host.config_path.read_bytes())['session_messaging']
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            block = {}
            host.say('The settings could not be read; using the default state folder.')
    if not isinstance(block, dict):
        block = {}
    try:
        root, audit, switches = installer._state(host, block)
        switches.set_global(False)
    except (OSError, ValueError, sqlite3.Error) as exc:
        # The services refuse this folder too, but a wake may be running.
        stopped = force_off(host, block)
        host.say(f'The global switch is off, but the state folder needs repair: {exc}')
    else:
        host.say(f'The global switch is off ({root}).')
        stopped = _stopped(root, audit)
    if not stopped:
        host.say('Queued messages or running wakes could NOT be stopped; the switch is off.')
        return 1
    return 0


def force_off(host, block):
    """Turn the switch off, hold messages and cancel wakes in a state folder
    that failed its checks. Refused when the switch could not be changed;
    otherwise whether messages and wakes were stopped."""
    # The services use the real folder too, whatever links lead to it.
    root = Path(os.path.realpath(host.state_dir(block)))
    try:
        _switch_off_only(root / 'switches.db')
    finally:
        stopped = _stopped(root, None)
    return stopped


def _stopped(root, audit):
    try:
        for name in ('messages.db', 'lifecycle.db', 'cancel.db'):
            _ours(root / name)
        stop_queued_and_running(root, audit)
    except (Refused, OSError, sqlite3.Error, ValueError):
        return False
    return True


def _ours(path):
    """Whether our own plain file is there. Refused when something else is."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if sys.platform == 'win32':
        from .win_files import is_ours
        ours = is_ours(path, directory=False)
    else:
        ours = info.st_uid == os.geteuid()
    if not stat.S_ISREG(info.st_mode) or not ours:
        raise Refused(f'{path} is not a file of this account')
    return True


def _switch_off_only(path):
    """Change the one row in our own database file, and create nothing."""
    if not _ours(path):
        return  # no database: never switched on
    try:
        with database.connect(path.absolute().as_uri() + '?mode=rw', uri=True) as db:
            db.execute("UPDATE switches SET enabled=0 WHERE scope='global'")
    except sqlite3.Error as exc:
        raise Refused(f'the switch could NOT be changed: {path} is damaged or cannot be written ({exc})') from None


def stop_queued_and_running(root, audit):
    """A stop holds queued messages and cancels running wakes."""
    try:
        if (root / 'messages.db').exists():
            MessageStore(root / 'messages.db', None, audit).hold()
    finally:
        _cancel_running(root)


def _cancel_running(root):
    if (root / 'lifecycle.db').exists():
        from .lifecycle import request_cancel
        with database.connect((root / 'lifecycle.db').as_uri() + '?mode=ro', uri=True) as db:
            active = db.execute("SELECT session, wake FROM wakes WHERE state NOT IN "
                                "('released', 'released with possible child')").fetchall()
        for session, wake in active:
            request_cancel(root / 'cancel.db', session, wake=wake)


def _folders(block):
    wakes = block.get('wakes', {})
    claude = wakes.get('claude', {}) if isinstance(wakes, dict) else None
    folders = claude.get('shared_folders', []) if isinstance(claude, dict) else None
    if not isinstance(folders, list):
        raise Refused('wakes.claude.shared_folders in the local config is not a list')
    return folders


def _write_claude(host, snapshot, **change):
    """Change only these Claude wake settings, and keep uninstall's record current."""
    document = safe_edit.json_object(snapshot)
    block = document['session_messaging']
    block.setdefault('wakes', {}).setdefault('claude', {'enabled': False}).update(change)
    data = safe_edit.json_bytes(document, snapshot.data)
    state_dir = str(host.state_dir(block))
    receipt = installer.read_receipt(state_dir)
    safe_edit.write(snapshot, data)
    record = (receipt or {}).get('config')
    if record and record.get('after') == safe_edit.digest(snapshot.data):
        record['after'] = safe_edit.digest(data)
        installer.write_receipt(state_dir, receipt)


def allow_folder(host, folder):
    snapshot = safe_edit.read(host.config_path)
    block = _configured(host)
    folder = host.check_folder(folder, block)
    folders = _folders(block)
    if folder in folders:
        host.say(f'{folder} is already allowed. Nothing to change.')
        return 0
    host.say(f'This lets a woken Claude read everything in this folder and repeat it to the sender:\n'
             f'  {folder}\nIt is added to wakes.claude.shared_folders in {snapshot.path}.')
    try:
        check_shared_folders([*folders, folder])
    except ValueError as exc:
        raise Refused(str(exc)) from None
    if not host.confirm(f'allow {folder}'):
        return 1
    _, audit, _ = installer._state(host, block)
    _write_claude(host, snapshot, shared_folders=[*folders, folder])
    installer.audit_folder(audit, folder, True)
    host.say('Allowed.')
    return 0


def remove_folder(host, folder):
    """Narrows what can be shared, so it needs no prompt."""
    snapshot = safe_edit.read(host.config_path)
    block = host.block()
    folders = _folders(block)
    names = {folder, os.path.normpath(folder), os.path.realpath(folder)}
    kept = [entry for entry in folders if entry not in names]
    if len(kept) == len(folders):
        host.say(f'{folder} is not in the allowed list. Nothing to change.')
        return 1
    _, audit, _ = installer._state(host, block)
    _write_claude(host, snapshot, shared_folders=kept)
    installer.audit_folder(audit, folder, False)
    if sys.platform == 'win32':
        from .win_sandbox import Grants
        for entry in set(folders) - set(kept):
            Grants(host.state_dir(block) / 'grants').remove(entry)
    host.say('Removed.')
    return 0


def _service(host, name):
    from . import launcher
    from .. import config

    def load():
        effective = config.load()
        cfg = effective.raw.get('session_messaging', {})
        return cfg if isinstance(cfg, dict) else {}, effective.local_first_min_bytes()

    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    cfg = load()[0]
    if cfg.get('enabled') is not True:
        host.say('session messaging is disabled')
        return 0
    log = services.service_log(launcher._state(cfg)[0], name)

    def say(text):
        log.info(text)
        host.say(text)

    run = services.run_broker if name == 'broker' else services.run_delivery
    try:
        return run(stop, load, say)
    except Exception as exc:
        # The type only: a message could carry session content.
        log.info('stopped by %s', type(exc).__name__)
        raise


def run(args, host=None):
    from .host import real_host
    host = host or real_host()
    action = args.action
    try:
        if action == 'setup':
            return installer.setup(host, args.folder or (), dry_run=args.dry_run)
        if action == 'uninstall':
            return installer.uninstall(host, delete_data=args.delete_data, dry_run=args.dry_run)
        if action == 'status':
            from .status import status
            return status(host)
        if action == 'on':
            return on(host)
        if action == 'check':
            return check(host)
        if action == 'off':
            return off(host)
        if action == 'allow-folder':
            return allow_folder(host, args.folder)
        if action == 'remove-folder':
            return remove_folder(host, args.folder)
        return _service(host, 'broker' if action == 'broker-service' else 'delivery')
    except Refused as exc:
        host.say(f'Refused: {exc}')
        return 2
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if action in ('broker-service', 'deliver'):
            raise  # a crash, so the service manager restarts after its delay
        host.say(f'Stopped: {exc}\nSome changes may already have been made; run status, then run this again.')
        return 2
