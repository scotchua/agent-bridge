"""setup and uninstall for session messaging on macOS, Windows and Linux.

Both list every change first. A receipt in the state folder records what was
added, before it is added, so uninstall removes exactly that.
"""
import contextlib
import copy
import gc
import glob
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time

from .. import store
from . import check_result, database, file_lock, install_paths, safe_edit, services
from .profile import check_shared_folders
from .safe_edit import Refused

# Everything the bridge itself keeps in the state folder.
_DATABASES = ('audit.db', 'messages.db', 'registry.db', 'switches.db', 'caps.db', 'lifecycle.db',
              'lifecycle.db.usage', 'tracker.db', 'provenance.db', 'cancel.db')
_DATA_FILES = tuple(name + suffix for name in _DATABASES for suffix in ('', '-wal', '-shm', '-journal'))
_DATA_FILES += ('lifecycle.db.lock',)


def _elevated():
    if sys.platform == 'win32':
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    return os.geteuid() == 0


def _hook_key(hook):
    """A hook's command as one string, with its arguments when it has any."""
    if hook.get('type') != 'command':
        return None
    if isinstance(hook.get('args'), list):
        return json.dumps([hook.get('command'), *hook['args']])
    return hook.get('command')


def _hook(key, platform):
    if platform == 'win32':
        program, *arguments = json.loads(key)
        return {'type': 'command', 'command': program, 'args': arguments, 'timeout': 5}
    return {'type': 'command', 'command': key, 'timeout': 5}


def hook_command(host):
    """Silent and successful even if the program or Python is later removed.
    ``exec`` keeps Claude as the hook's parent, which the broker checks. On
    Windows Claude starts the program itself, with no shell between them."""
    if host.platform == 'win32':
        return json.dumps([host.python, '-P', str(host.starter), 'session-hook', 'start'])
    program, python = shlex.quote(str(host.program)), shlex.quote(host.python)
    return (f'[ -x {program} ] && [ -x {python} ] || exit 0; export AGENT_BRIDGE_PYTHON={python}; '
            f'exec {program} session-hook start 2>/dev/null')


def receipt_path(state_dir):
    return os.path.join(state_dir, services.HOST_DIR, 'install-receipt.json')


def read_receipt(state_dir):
    try:
        value = json.loads(safe_edit.read(receipt_path(state_dir)).data or b'null')
    except (Refused, OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and value.get('version') == 1 else None


def write_receipt(state_dir, receipt):
    store.atomic_write_json(receipt_path(state_dir), receipt)


def switch_on(state_dir):
    """The global switch, read without creating or changing anything."""
    try:
        with database.connect((Path(state_dir).resolve() / 'switches.db').as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute("SELECT enabled FROM switches WHERE scope='global'").fetchone()
    except (OSError, RuntimeError, sqlite3.Error):  # a link that leads to itself is a RuntimeError
        return False
    return bool(row and row[0] == 1)


def windows_programs(host):
    """What the hook and the tasks start there, beside the program itself."""
    return str(host.starter), services.windowless(host.python)


def _preconditions(host):
    linux = host.platform.startswith('linux')
    if host.platform not in ('darwin', 'win32') and not linux:
        raise Refused('Setup supports macOS, Windows and Linux only')
    if _elevated():
        raise Refused('Run setup as yourself, never as root or administrator')
    problem = host.sandbox_problem() if linux else None
    if problem:
        raise Refused(f'Setup needs a sandbox for wakes: {problem}')
    if host.packaged:
        raise Refused('Setup needs a source checkout; a packaged plugin moves when it updates')
    for name in ('AGENT_BRIDGE_CONFIG', 'CLAUDE_CONFIG_DIR'):
        if host.env.get(name):
            raise Refused(f'Unset {name}: the hook and services would not see it')
    for path in (str(host.program), host.python, *(windows_programs(host) if host.platform == 'win32' else ())):
        if not os.path.isabs(path) or any(ord(c) < 32 for c in path):
            raise Refused(f'Unsupported program path: {path!r}')
        if linux and set(path) & set('\'"\\'):
            raise Refused(f'Linux services cannot run a program whose path has a quote or backslash: {path}')
        if not host.durable(path):
            raise Refused(f'{path} is in a temporary folder and will not last')
        if not os.access(path, os.X_OK):
            raise Refused(f'{path} is not an executable program')


def _new_block(host, block, folders):
    new = copy.deepcopy(block)
    new['enabled'] = True
    if not all(isinstance(new.get(name, ''), str) for name in ('state_dir', 'socket')):
        raise Refused('state_dir or socket in the local config is not a path')
    new.setdefault('state_dir', str(host.state_dir(block)))
    new.setdefault('socket', str(host.socket(block)))
    new['claude_installed_paths'] = True
    wakes = new.setdefault('wakes', {})
    claude = wakes.setdefault('claude', {}) if isinstance(wakes, dict) else None
    if not isinstance(claude, dict):
        raise Refused('session_messaging.wakes in the local config is not an object')
    claude.setdefault('enabled', False)  # never turned on here
    newest = install_paths.newest_installer(host.home)
    if newest:  # no other program can run a wake
        claude['executable'] = newest
    existing = claude.get('shared_folders', [])
    if not isinstance(existing, list) or not all(isinstance(f, str) for f in existing):
        raise Refused('shared_folders in the local config is not a list of folders')
    combined = list(existing)
    for folder in folders:
        folder = host.check_folder(folder, new)
        if folder not in combined:
            combined.append(folder)
    try:
        check_shared_folders(combined)
    except ValueError as exc:
        raise Refused(str(exc)) from None
    if combined:
        claude['shared_folders'] = combined
    if host.platform != 'win32' and len(os.fsencode(new['socket'])) > (103 if host.platform == 'darwin' else 107):
        raise Refused(f'The socket path is too long for this system: {new["socket"]}')
    return new


def _hook_lists(document, path):
    hooks = document.get('hooks', {})
    start = hooks.get('SessionStart', []) if isinstance(hooks, dict) else None
    if (not isinstance(start, list) or not all(
            isinstance(group, dict) and isinstance(group.get('hooks'), list)
            and all(isinstance(hook, dict) for hook in group['hooks']) for group in start)):
        raise Refused(f'{path} has a hooks section of an unexpected shape')
    return hooks, start


def has_hook(document, path, command):
    return any(_hook_key(hook) == command
               for group in _hook_lists(document, path)[1] for hook in group['hooks'])


def without_hook(document, path, commands, created=()):
    """A copy with only entries whose command is exactly one of ours removed."""
    document = copy.deepcopy(document)
    hooks, start = _hook_lists(document, path)
    kept = []
    for group in start:
        remaining = [hook for hook in group['hooks']
                     if _hook_key(hook) not in commands]
        if len(remaining) == len(group['hooks']):
            kept.append(group)
        elif remaining or set(group) != {'hooks'}:
            group['hooks'] = remaining
            kept.append(group)
    if len(kept) != len(start) or kept != start:
        hooks['SessionStart'] = kept
        if not kept and 'SessionStart' in created:
            del hooks['SessionStart']
        if not hooks and 'hooks' in created:
            del document['hooks']
    return document


def _with_hook(document, path, command, old, platform):
    created = [name for name, present in (
        ('hooks', 'hooks' in document),
        ('SessionStart', 'SessionStart' in document.get('hooks', {}))) if not present]
    document = without_hook(document, path, old) if old else copy.deepcopy(document)
    _hook_lists(document, path)
    start = document.setdefault('hooks', {}).setdefault('SessionStart', [])
    start.append({'hooks': [_hook(command, platform)]})
    return document, created


def _holds(path, wanted):
    """Whether the file at ``path`` has exactly the content with this digest."""
    if not path or wanted is None:
        return False
    try:
        return safe_edit.digest(safe_edit.read(path).data) == wanted
    except Refused:
        return False


def _free_name(path):
    """A dated backup name nothing has yet."""
    stem = f'{path}.agent-bridge-{time.strftime("%Y%m%d-%H%M%S")}'
    name, number = f'{stem}.bak', 1
    while os.path.lexists(name):
        number += 1
        name = f'{stem}-{number}.bak'
    return name


def _edit_record(prior, snapshot, data, **extra):
    """The receipt entry for one file. ``original`` is the copy from before
    setup and ``backup`` the newest one. The original bytes can be put back only
    while every change since was made by these commands."""
    before = safe_edit.digest(snapshot.data)
    # A write recorded but never made, or a file unchanged since setup wrote it.
    if prior and (before == prior.get('before') or (
            before == prior.get('after')
            and (not prior.get('backup') or _holds(prior['backup'], prior.get('before'))))):
        return {**prior, 'after': safe_edit.digest(data)}
    backup = _free_name(snapshot.path) if snapshot.data is not None else None
    record = {'path': snapshot.path, 'existed': snapshot.data is not None, 'before': before,
              'after': safe_edit.digest(data), 'backup': backup, 'original': backup,
              'restorable': prior is None, **extra}
    if prior:  # what setup first found and added has not changed
        record.update({key: prior[key] for key in ('existed', 'original', 'created', 'previous_block')
                       if key in prior})
    return record


def _back_up(prior, record, snapshot):
    """Copy the file before it is edited, or refuse the edit. The original copy
    is never deleted; of the later ones only the newest is kept."""
    backup = record.get('backup')
    if not backup:
        return
    if os.path.lexists(backup):
        if not _holds(backup, record['before']):
            raise Refused(f'{backup} exists with other content, so {snapshot.path} was not edited')
    else:
        with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as handle:
            handle.write(snapshot.data)
            handle.flush()
            os.fsync(handle.fileno())
    prior = prior or {}
    old = prior.get('backup')
    if old not in (None, backup, record.get('original')) and _holds(old, prior.get('before')):
        os.unlink(old)


def _state(host, block):
    """The bridge's own state handles, defaulting to this host's state folder."""
    from . import launcher
    return launcher._state({**block, 'state_dir': str(host.state_dir(block))})


def audit_folder(audit, folder, added):
    audit.append('folder_change', hashlib.sha256(folder.encode()).hexdigest(), 'on' if added else 'off')


def _still_needed(host, block):
    claude = block['wakes']['claude']
    settings = check_result.with_defaults(claude)
    needed = ['Until "session-messaging check" passes, every wake stays refused. The check also records '
              'the Claude version and input sizes; the delivery service reruns it after an update.',
              'The global switch is off. "session-messaging on" turns it and Claude wakes on; sessions '
              'started before that are not registered.',
              'A session can be woken only if it signed up for messages and works in a folder you allowed. '
              'One that was shut off stays off.',
              f'Wakes use the model {settings["model"]} (change: wakes.claude.model) and may reach only '
              + ', '.join(f'{name}{path}' for name, paths in sorted(settings['egress']['endpoints'].items())
                          for path in sorted(paths))
              + ' (change: wakes.claude.egress).',
              'Another program running under your account can read a wake\'s environment.']
    if not claude.get('shared_folders'):
        needed.append('No shared folder is allowed. Add one: session-messaging allow-folder /full/path')
    if not check_result.program(host.home, claude):
        needed.append('No Claude program from the native installer was found.')
    return needed


def _tool_commands(receipt):
    tools = receipt.get('tools') or {}
    return [*tools.get('commands', ()), *([tools['command']] if tools.get('command') else ())]


def setup(host, folders=(), *, dry_run=False):
    _preconditions(host)
    config = safe_edit.read(host.config_path)
    document = safe_edit.json_object(config)
    block = host.block()
    new = _new_block(host, block, folders)
    state_dir = str(host.state_dir(new))
    receipt = read_receipt(state_dir)
    prior = receipt or {}
    command = hook_command(host)

    settings = safe_edit.read(host.claude_settings)
    if not host.claude_settings.parent.is_dir():
        raise Refused(f'{host.claude_settings.parent} does not exist. Start Claude Code once first.')
    current = safe_edit.json_object(settings)

    changes, lines = {}, []
    if not os.path.isdir(state_dir):
        lines.append(f'Create the private state folder {state_dir} (messages, audit log, switches).')
        changes['state'] = True
    if receipt is None and switch_on(state_dir):
        lines.append('Turn the global switch OFF (it is on now).')
        changes['switch'] = True
    if new != block:
        document = {**document, 'session_messaging': new}
        lines.append(f'Write session_messaging settings to {config.path}:\n'
                     + json.dumps(new, indent=2))
        changes['config'] = safe_edit.json_bytes(document, config.data)
    if not has_hook(current, settings.path, command):
        old = {prior['command']} if prior.get('command') else set()
        updated, created = _with_hook(current, settings.path, command, old, host.platform)
        lines.append(f'Add one SessionStart hook to {settings.path} (other settings stay, '
                     f'a dated backup is kept):\n  command: {command}\n  timeout: 5')
        changes['claude'] = (safe_edit.json_bytes(updated, settings.data), created)
    for kind, label in services.LABELS.items():
        path = services.definition_path(host, kind)
        snapshot = safe_edit.read(path)
        wanted = services.definition(host, kind)
        recorded = prior.get('services', {}).get(kind, {}).get('sha')
        if snapshot.data not in (None, wanted) and safe_edit.digest(snapshot.data) != recorded:
            raise Refused(f'{path} exists and was not written by setup')
        write = snapshot.data != wanted
        state = host.manager.state(label)
        if write or state == 'absent':
            lines.append(f'Install the per-user service {label} ({path}), started now and at sign-in:\n'
                         f'  {host.program} session-messaging {services.ACTIONS[kind]}')
            changes[kind] = (snapshot, wanted, write, state)
        elif state != 'running':
            lines.append(f'Restart the per-user service {label}: it is loaded but not running.')
            changes[kind] = (snapshot, wanted, write, state)

    if host.tools is not None:
        present, wanted = host.tools.current(), host.tools_command
        if present is not None and present not in (wanted, *_tool_commands(prior)):
            raise Refused('Claude already has other tools named session-messaging, which setup did not add')
        if present != wanted and host.tools.program() is not None:
            lines.append('Add the session-messaging tools to Claude Code for every project (with "claude mcp add"):\n  '
                         + ' '.join(map(shlex.quote, wanted)))
            changes['tools'] = present

    if not lines:
        host.say('Nothing to change.')
        return 0
    host.say('Setup will make these changes:')
    for number, line in enumerate(lines, 1):
        host.say(f'{number}. {line}')
    host.say('\nSetup does not turn wakes on. Still needed afterwards:')
    for line in _still_needed(host, new):
        host.say(f'- {line}')
    if dry_run:
        host.say('\nDry run: nothing was changed.')
        return 0
    if not host.confirm('yes'):
        return 1
    safe_edit.unchanged(config)
    safe_edit.unchanged(settings)
    if 'tools' in changes and host.tools.current() != changes['tools']:
        raise Refused('The session-messaging tools in Claude changed after the preview; nothing was changed')

    _, audit, switches = _state(host, new)
    if changes.get('switch'):
        switches.set_global(False)
    receipt = copy.deepcopy(prior) or {'version': 1}
    # Every command ever written, so a part-finished run cannot strand one.
    receipt.update(commands=sorted({*receipt.get('commands', ()), command}), command=command,
                   state_dir=state_dir)
    records = {}
    if 'config' in changes:
        records['config'] = (config, changes['config'], _edit_record(
            prior.get('config'), config, changes['config'],
            previous_block=safe_edit.json_object(config).get('session_messaging')))
    if 'claude' in changes:
        data, created = changes['claude']
        records['claude'] = (settings, data, _edit_record(prior.get('claude'), settings, data,
                                                          created=created))
    for name, (snapshot, data, record) in records.items():
        receipt[name] = record
    receipt.setdefault('services', {})
    for kind, label in services.LABELS.items():
        if kind in changes:
            receipt['services'][kind] = {'label': label, 'path': changes[kind][0].path,
                                         'sha': safe_edit.digest(changes[kind][1])}
    if 'tools' in changes:
        # Every one ever written, as with the hook commands.
        known = [*_tool_commands(prior), host.tools_command]
        receipt['tools'] = {'command': host.tools_command,
                            'commands': [c for i, c in enumerate(known) if c not in known[:i]]}
    write_receipt(state_dir, receipt)  # before the changes, so uninstall can undo a partial run

    try:
        for name, (snapshot, data, record) in records.items():
            _back_up(prior.get(name), record, snapshot)
            safe_edit.write(snapshot, data)
        for folder in new['wakes']['claude'].get('shared_folders', []):
            if folder not in block.get('wakes', {}).get('claude', {}).get('shared_folders', []):
                audit_folder(audit, folder, True)
        for kind, label in services.LABELS.items():
            if kind not in changes:
                continue
            snapshot, data, write, state = changes[kind]
            if state != 'absent':
                host.manager.unload(label)
            if write:
                os.makedirs(os.path.dirname(snapshot.path), exist_ok=True)
                safe_edit.write(snapshot, data, mode=0o644)
            host.manager.load(label, snapshot.path)
        if 'tools' in changes:
            if changes['tools'] is not None:
                host.tools.remove()
            host.tools.add(host.tools_command)
    except (OSError, RuntimeError, subprocess.SubprocessError, Refused) as exc:
        host.say(f'Setup stopped part way: {exc}\nRun "agent-bridge session-messaging uninstall" to undo it.')
        return 1
    host.say('Done. Check it with: agent-bridge session-messaging status')
    return 0


def _plan_file(record, snapshot, merged, what):
    """(line, data or None to delete) for putting one edited file back."""
    if record.get('restorable') and safe_edit.digest(snapshot.data) == record.get('after'):
        if not record.get('existed'):
            return f'Delete {snapshot.path} (setup created it).', None
        backup = safe_edit.read(record['backup']) if record.get('backup') else None
        if backup and safe_edit.digest(backup.data) == record.get('before'):
            return f'Put {snapshot.path} back exactly as it was before setup.', backup.data
    value = merged()
    if value == safe_edit.json_object(snapshot):
        return None
    if value == {} and not record.get('existed', True):
        return f'Delete {snapshot.path} (setup created it and nothing else is in it).', None
    return f'Remove {what} from {snapshot.path}; everything else stays.', safe_edit.json_bytes(value, snapshot.data)


def uninstall(host, *, delete_data=False, dry_run=False):
    if _elevated():
        raise Refused('Run uninstall as yourself, never as root or administrator')
    config = safe_edit.read(host.config_path)
    block = host.block()
    state_dir = str(host.state_dir(block))
    receipt = read_receipt(state_dir)
    if receipt is None and state_dir != str(host.state_dir({})):
        receipt = read_receipt(str(host.state_dir({})))
    prior = receipt or {}
    lines, plan = [], {}

    if switch_on(state_dir):
        lines.append('Turn the global switch off.')
        plan['switch'] = True

    for kind, label in services.LABELS.items():
        path = services.definition_path(host, kind)
        snapshot = safe_edit.read(path)
        recorded = prior.get('services', {}).get(kind)
        ours = snapshot.data is not None and (
            (recorded and safe_edit.digest(snapshot.data) == recorded.get('sha'))
            or snapshot.data == services.definition(host, kind))
        if snapshot.data is not None and not ours:
            host.say(f'Left alone: {path} is not the file setup wrote.')
            continue
        loaded = (ours or recorded) and host.manager.state(label) != 'absent'
        if ours or loaded:
            lines.append(f'Stop and remove the service {label} ({path}).')
            plan[kind] = (snapshot if ours else None, loaded)

    settings = safe_edit.read(host.claude_settings)
    commands = {*prior.get('commands', ()), hook_command(host)}
    record = prior.get('claude') or {}
    if settings.data is not None:
        planned = _plan_file(record, settings, lambda: without_hook(
            safe_edit.json_object(settings), settings.path, commands, record.get('created', ())),
            'our SessionStart hook')
        if planned:
            lines.append(planned[0])
            plan['claude'] = (settings, planned[1])

    if host.tools is not None:
        try:
            present = host.tools.current()
        except Refused as exc:
            present = None
            host.say(f'Left alone: the session-messaging tools in Claude ({exc}).')
        if present is not None and present in (host.tools_command, *_tool_commands(prior)):
            lines.append('Remove the session-messaging tools from Claude Code (with "claude mcp remove").')
            plan['tools'] = present
        elif present is not None:
            host.say('Left alone: the session-messaging tools in Claude are not as setup wrote them.')

    record = prior.get('config')
    if record and config.data is not None:
        def merged():
            document = safe_edit.json_object(config)
            if record.get('previous_block') is None:
                document.pop('session_messaging', None)
            else:
                document['session_messaging'] = record['previous_block']
            return document
        planned = _plan_file(record, config, merged, 'the session_messaging settings setup added')
        if planned:
            lines.append(planned[0])
            plan['config'] = (config, planned[1])

    data_dir = Path(state_dir)
    if delete_data and data_dir.is_dir():
        if sys.platform == 'win32':
            from .win_files import is_ours
            ours = is_ours(data_dir, directory=True)
        else:
            info = os.lstat(data_dir)
            ours = not stat.S_ISLNK(info.st_mode) and info.st_uid == os.geteuid()
        if (not ours
                or data_dir.resolve() in (host.home, *host.home.parents)):
            raise Refused(f'Refusing to delete data in {data_dir}')
        lines.append(f'DELETE all messages, the audit log, registrations and switches in {data_dir}. '
                     'This cannot be undone.')
        plan['data'] = True
    elif data_dir.is_dir() and (lines or receipt):
        host.say(f'Kept: messages and the audit log in {data_dir} (--delete-data removes them).')

    if sys.platform == 'win32' and (data_dir / 'grants').is_dir() and (lines or receipt):
        lines.append('Take back the read rules that wakes were given on your allowed folders and on Claude.')
    if not lines and receipt is None:
        host.say('Nothing to remove.')
        return 0
    if receipt:
        lines.append("Remove setup's receipt and service logs.")
    host.say('Uninstall will make these changes:')
    for number, line in enumerate(lines, 1):
        host.say(f'{number}. {line}')
    if dry_run:
        host.say('\nDry run: nothing was changed.')
        return 0
    if not host.confirm('yes'):
        return 1

    if data_dir.is_dir():
        from . import controls
        # A running wake ends here, not when launchd kills its service. A
        # damaged state folder must not keep the services installed.
        try:
            root, audit, switches = _state(host, block)
            if plan.get('switch'):
                switches.set_global(False)
            controls.stop_queued_and_running(root, audit)
        except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
            host.say(f'The state folder needs repair: {exc}')
            try:
                stopped = controls.force_off(host, block)
            except (Refused, OSError, RuntimeError) as refused:
                stopped = False
                host.say(str(refused))
            if not stopped:
                host.say('Queued messages or running wakes could not be stopped first.')
    for kind, label in services.LABELS.items():
        if kind not in plan:
            continue
        snapshot, loaded = plan[kind]
        if loaded:
            host.manager.unload(label)
        if snapshot is not None:
            safe_edit.remove(snapshot)
    if plan.get('tools'):
        try:
            if host.tools.current() != plan['tools']:
                raise RuntimeError('The tools changed after the preview, so they were left alone')
            host.tools.remove()
        except (OSError, RuntimeError, subprocess.SubprocessError, Refused) as exc:
            host.say(f'{exc}. Remove them with: claude mcp remove --scope user session-messaging')
    for name in ('claude', 'config'):
        if name not in plan:
            continue
        snapshot, data = plan[name]
        if data is None:
            safe_edit.remove(snapshot)
        else:
            safe_edit.write(snapshot, data)
    # A backup goes only when the file now holds the same bytes. Every one that
    # stays is named.
    for name, default in (('claude', host.claude_settings), ('config', host.config_path)):
        record = prior.get(name) or {}
        path = record.get('path') or str(default)
        if record:
            current = safe_edit.digest(safe_edit.read(path).data)
            for backup in (record.get('original'), record.get('backup')):
                if _holds(backup, current):
                    os.unlink(backup)
        for backup in sorted(glob.glob(f'{glob.escape(path)}.agent-bridge-*.bak')):
            host.say(f'Kept the backup {backup}')

    if sys.platform == 'win32':
        # Take back the lasting read rules on allowed folders and programs.
        from .win_sandbox import Grants
        if (data_dir / 'grants').is_dir():
            Grants(data_dir / 'grants').remove()
            with contextlib.suppress(OSError):
                (data_dir / 'grants' / 'lock').unlink(missing_ok=True)
                os.rmdir(data_dir / 'grants')
        with contextlib.suppress(OSError):
            os.rmdir(services.definition_path(host, 'broker').parent)
    socket_path = host.socket(block)
    if os.path.lexists(socket_path) and stat.S_ISSOCK(os.lstat(socket_path).st_mode):
        os.unlink(socket_path)
    if socket_path == host.socket({}) and socket_path.parent.is_dir() and not os.listdir(socket_path.parent):
        os.rmdir(socket_path.parent)
    shutil.rmtree(data_dir / services.HOST_DIR, ignore_errors=True)
    if plan.get('data'):
        # Another worker, such as the room, may still be ending a wake, and
        # reads its stop request from here.
        with _delivery_ended(data_dir) as ended:
            if not ended:
                host.say(f'Kept the data in {data_dir}: another program is still delivering messages. '
                         'Close it, then run this again.')
                return 1
            # Windows cannot delete a file that is open: not the lock while it is
            # held, nor a database whose connection Python has yet to collect.
            gc.collect()
            held = {'lifecycle.db.lock'} if sys.platform == 'win32' else set()
            for name in _DATA_FILES:
                if name not in held:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(data_dir / name)
            shutil.rmtree(data_dir / 'wakes', ignore_errors=True)
        for name in held:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(data_dir / name)
        try:
            os.rmdir(data_dir)
        except OSError:
            host.say(f'Left {data_dir}: it holds files the bridge did not create.')
    host.say('Done.')
    return 0


@contextlib.contextmanager
def _delivery_ended(data_dir, wait=15.0):
    """Own delivery while its files go. False when someone else still does."""
    try:
        fd = os.open(data_dir / 'lifecycle.db.lock', os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        yield True  # nothing was ever delivered
        return
    except OSError:
        yield False
        return
    with os.fdopen(fd, 'r+b') as handle:
        until = time.monotonic() + wait
        while True:
            try:
                file_lock.take(handle)
                break
            except OSError:
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(.1)
        yield True
