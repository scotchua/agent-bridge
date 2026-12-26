"""Opt-in launcher helpers for session messaging (internal_nonclient)."""

import argparse
import contextlib
import json
import os
import re
import select
import socket
import sys
import time
import threading
import sqlite3
from pathlib import Path

from .. import config
from . import account


def settings():
    value = config.load().raw.get('session_messaging', {})
    return value if isinstance(value, dict) else {}


def _connected(path, timeout):
    if sys.platform == 'win32':
        from . import win_pipe
        return win_pipe.connect(path, timeout)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(os.fspath(path))
    except BaseException:
        sock.close()
        raise
    return sock


# A sign-up may have to wait for macOS to check a signature. With the half
# second for its input, the hook still ends within its own limit of 5.
SIGN_UP_SECONDS = 4


def request(path, payload, timeout=0.5):
    deadline = time.monotonic() + timeout
    with _connected(path, timeout) as sock:
        # Security: send nothing until the listener is proven to run as this
        # account, so a substituted socket cannot receive message data.
        from .broker import PeerCredentials
        try:
            if PeerCredentials().uid(sock) != account.current():
                return None
        except OSError:
            return None
        sock.sendall(json.dumps(payload).encode('utf-8') + b'\n')
        data = b''
        while b'\n' not in data and len(data) <= 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        if len(data) > 65536 or b'\n' not in data:
            return None
        return json.loads(data.split(b'\n', 1)[0])


def _hook_input(timeout, limit=65536):
    """All of stdin, or None when it is too slow or too long."""
    data, deadline = bytearray(), time.monotonic() + timeout
    if sys.platform == 'win32':  # only a socket can be waited on there
        ended = threading.Event()

        def read():
            with contextlib.suppress(OSError):
                while len(data) <= limit and (chunk := os.read(sys.stdin.fileno(), 4096)):
                    data.extend(chunk)
                ended.set()

        threading.Thread(target=read, daemon=True).start()
        if not ended.wait(timeout):
            return None
    else:
        while len(data) <= limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([sys.stdin], [], [], remaining)[0]:
                return None
            chunk = os.read(sys.stdin.fileno(), 4096)
            if not chunk:
                break
            data += chunk
    return bytes(data) if len(data) <= limit else None


def start_hook():
    try:
        cfg = settings()
        if cfg.get('enabled') is not True or not isinstance(cfg.get('socket'), str):
            return 0
        data = _hook_input(0.5)
        if data is None:
            return 0
        payload = json.loads(data)
        session_id = payload.get('session_id') if isinstance(payload, dict) else None
        if isinstance(session_id, str) and session_id:
            response = request(cfg['socket'], {'action': 'start_hook', 'session_id': session_id, 'event': payload.get('source')},
                               SIGN_UP_SECONDS)
            # S1R-3: tell the person (hook stdout reaches the session) that an
            # automatic wake was running for this session and is being cancelled.
            if isinstance(response, dict) and response.get('wake_running') is True:
                print('agent-bridge: an automatic wake was running for this session; it is being cancelled. '
                      'Wait for it to stop before working here.')
    except Exception:
        pass
    return 0


HOOKS = {
    'codex': {'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'agent-bridge session-hook start', 'timeout': 10}]}]}},
    'claude': {'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': 'agent-bridge session-hook start'}]}]}},
}


def trusted_state_dir(root, resolve=True):
    """Security: refuse state another account could redirect. The directory
    must be a real directory owned by this account, every ancestor must be
    owned by this account or root and not writable by others (unless sticky
    and root-owned, like /tmp), and every existing entry must be a regular
    file or directory owned by this account, never a symlink."""
    import stat as st
    if sys.platform == 'win32':
        from . import win_files
        root = Path(os.path.realpath(root)) if resolve else Path(root)
        win_files.private_folder(root, account.home())
        return root
    uid = os.geteuid()
    # Resolve once and use only the resolved path afterwards, so a symlink in
    # the configured path cannot redirect later opens. Validate the real
    # ancestors, which the resolved path reaches without any symlink.
    # With resolve=False the path is taken as given (an already validated
    # path); the lstat walk below then refuses it if any component has since
    # become a symlink.
    root = Path(os.path.realpath(root)) if resolve else Path(root)
    if not root.is_absolute():
        raise ValueError('session messaging state directory must be absolute')
    # Check every directory entry on the resolved path itself with lstat,
    # from the top down: none may be a symlink (a change since realpath), and
    # every ancestor must be one no other account can modify, so no component
    # can be replaced after this check.
    for ancestor in reversed(root.parents):
        a = os.lstat(ancestor)
        writable = a.st_mode & (st.S_IWGRP | st.S_IWOTH)
        if (st.S_ISLNK(a.st_mode) or not st.S_ISDIR(a.st_mode) or a.st_uid not in (uid, 0)
                or (writable and not (a.st_mode & st.S_ISVTX and a.st_uid == 0))):
            raise ValueError('session messaging state directory has an untrusted ancestor')
    info = os.lstat(root)
    if st.S_ISLNK(info.st_mode) or not st.S_ISDIR(info.st_mode) or info.st_uid != uid:
        raise ValueError('session messaging state directory is not a private directory')
    # Lock the directory before scanning it, so no other account can add or
    # replace an entry after the scan.
    os.chmod(root, 0o700)
    for entry in os.scandir(root):
        e = entry.stat(follow_symlinks=False)
        if entry.is_symlink() or e.st_uid != uid or not (st.S_ISREG(e.st_mode) or st.S_ISDIR(e.st_mode)):
            raise ValueError('session messaging state directory holds an untrusted entry')
    return root


_RESOLVED_STATE = {}


def _state(cfg):
    from .audit import Audit
    from .switches import Switches
    configured = os.fspath(cfg.get('state_dir', Path.home() / '.agent-bridge' / 'session-messaging'))
    # Security: resolve the configured path once per process, so the switch
    # check, the broker and the coordinator always use the same directory even
    # if a symlink in the configured path changes between calls.
    cached = _RESOLVED_STATE.get(configured)
    if cached is None:
        candidate = Path(os.path.realpath(configured))
        home = Path(account.home()).resolve()
        protected = (home / name for name in ('.codex', '.claude', '.claude.json', 'Library/Keychains'))
        configured_path = Path(os.path.abspath(configured))
        if any(location == path or path in location.parents or location in path.parents
               for path in protected for location in (configured_path, candidate)):
            raise ValueError('Session messaging state overlaps provider configuration')
        candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Cache only a path that passed validation; later calls re-check that
        # exact path without following symlinks again.
        root = _RESOLVED_STATE.setdefault(configured, trusted_state_dir(candidate, resolve=False))
    root = trusted_state_dir(_RESOLVED_STATE[configured], resolve=False)
    audit = Audit(root / 'audit.db')
    os.chmod(root / 'audit.db', 0o600)
    switches = Switches(root / 'switches.db', audit)
    os.chmod(root / 'switches.db', 0o600)
    return root, audit, switches


def build_broker(cfg, local_first_min_bytes, *, include_wakes=True):
    from .broker import IdentityBroker, ProcessTable, computer_run
    from .registry import Registry
    root, audit, switches = _state(cfg)
    processes = ProcessTable()
    from .providers import PROVIDER_CONFIG, configured_providers
    from .messages import MessageStore
    table = cfg.get('providers', PROVIDER_CONFIG)
    from .broker import Provider
    if table and all(isinstance(value, Provider) for value in table.values()):
        providers = dict(table)
        ceilings = {name: ('read', {'read'}) for name in table}
        routes = {}
    else:
        table = {name: (PROVIDER_CONFIG[name] if not entry and name in PROVIDER_CONFIG else entry)
                 for name, entry in table.items() if entry or name in PROVIDER_CONFIG}
        providers, ceilings, routes = configured_providers(table, cfg.get('store_checks', {}), processes)
    registry = Registry(root / 'registry.db', audit, providers=ceilings, process_info=processes.start,
                        run=computer_run())
    os.chmod(root / 'registry.db', 0o600)
    verified = cfg.get('verified_launch_paths', {})
    # JSON configuration expresses provider and mode as nested keys.
    verified = {(provider, mode): paths for provider, modes in verified.items()
                for mode, paths in modes.items()}
    from .lifecycle import FAILED_PROBE, cancel_probed_wake, probe_active_wake
    # S1R-3: the hook's warning comes from a fast read-only probe, and the
    # request names the wake that probe saw. The broker calls the lease and
    # then the sink in one thread, so what was probed is handed across there.
    probed = threading.local()
    def lease(session_id):
        seen = time.time()  # before the look: one that starts meanwhile is a later one
        wake = probe_active_wake(root / 'lifecycle.db', session_id)
        probed.found = (session_id, wake, seen)
        return wake is not None
    def write_cancel(session_id):
        probe, probed.found = getattr(probed, 'found', None), None
        wake, seen = probe[1:] if probe and probe[0] == session_id else (FAILED_PROBE, time.time())
        writer = threading.Thread(target=cancel_probed_wake, args=(root / 'cancel.db', session_id, wake, seen),
                                  daemon=True, name='session-cancel-write')
        writer.start()
        writer.join(1)  # normally at once; a busy store must not hold the hook
    # Setup's opt-in: accept the installed Claude versions as they are now, so
    # an update needs no hand edit. This admits registration only; a wake still
    # needs its pinned executable and evidence for it.
    if cfg.get('claude_installed_paths') is True:
        from . import install_paths
        for mode, kind in (('tui', 'installer'), ('resume', 'installer'), ('desktop', 'desktop')):
            verified['claude', mode] = (*verified.get(('claude', mode), ()), install_paths.matcher(kind))
    broker = IdentityBroker(registry, providers, verified, process_table=processes, wake_lease=lease)
    if cfg.get('claude_installed_paths') is True:
        broker.look_first = install_paths.accepted
    broker.cancel_sink = write_cancel
    broker.switches = switches
    broker.provider_routes = routes
    broker.messages = MessageStore(root / 'messages.db', registry, audit, local_first_min_bytes=local_first_min_bytes)
    os.chmod(root / 'messages.db', 0o600)
    broker.wake_coordinator = None
    if include_wakes and cfg.get('enabled') is True:
        wakes = cfg.get('wakes', {})
        if not isinstance(wakes, dict):
            raise ValueError('Invalid wake configuration')
        enabled = {name: entry for name, entry in wakes.items()
                   if isinstance(entry, dict) and entry.get('enabled') is True}
        if 'claude' in enabled:
            # Program, version and input sizes come from the passing safety
            # check. Without one there is no Claude adapter: wakes are refused.
            from . import check_result

            claude = check_result.resolve(root, Path(account.home()), enabled.pop('claude'))
            if claude is not None:
                enabled['claude'] = claude
        if enabled:
            broker.wake_coordinator = _coordinator(broker, root, cfg, enabled)
    return broker


def hook_failures_block(version):
    """Older releases ignore onFailure, so a hook that cannot run would let
    the read through. This checks only the configured label. The live test
    that records evidence compares the label with what the program reports,
    and the evidence is bound to that program's digest."""
    match = re.fullmatch(r'(\d{1,6})\.(\d{1,6})\.(\d{1,6})', version) if isinstance(version, str) else None
    return match is not None and tuple(map(int, match.groups())) >= (2, 1, 295)


def _coordinator(broker, root, cfg, enabled):
    from . import check_result
    from .adapters import ClaudeAdapter, CodexAdapter, ProviderAdapters
    from .branches import WakeBranchStore
    from .broker import computer_run
    from .caps import Caps
    from .claude_config import verify_real_config
    from .egress import Policy, proxy
    from .lifecycle import Lifecycle
    from .profile import check_shared_folders, private_paths
    from .provenance import ProvenanceGate
    from .runner import ProcessRunner
    from .tracker import WakeProcessTree, enumerate_pids, read_env
    from .usage import DEFAULT_INPUT_CAP, DEFAULT_USAGE_CAP, UsageLedger
    from .wake import WakeCoordinator
    from .wake_hooks import require_hook_trust
    audit, switches = broker.registry.audit, broker.switches

    class Unavailable:
        def find(self, wake): raise RuntimeError('process tracking unavailable')

    processes = Unavailable()
    branches = WakeBranchStore(root / 'wakes')
    adapter = provenance = bind = None
    usage_cap = cfg.get('usage_cap', DEFAULT_USAGE_CAP)
    input_cap = cfg.get('input_cap', DEFAULT_INPUT_CAP)
    if any(type(cap) is not int or cap < 0 for cap in (usage_cap, input_cap)):
        raise ValueError('Invalid wake token cap')
    # Preserve tracking for crash recovery even after a provider is switched off.
    if enabled or (root / 'tracker.db').exists():
        tracker_path = root / 'tracker.db'
        processes = WakeProcessTree(broker.processes, enumerate_pids, read_env, os.kill,
                                    store=tracker_path, clock=time.monotonic, sleep=time.sleep)
        os.chmod(tracker_path, 0o600)
        # A wake this tracker launched has no session record of its own, and
        # must not make every other session's owner unknown.
        broker.wake_exempt = processes.launched_by_us
    if enabled:
        home = Path(account.home())
        adapters, routes, versions, executables, transcripts, policies = {}, {}, {}, {}, {}, {}
        for name, entry in enabled.items():
            transcripts[name] = entry.get('transcripts', {})
            if not isinstance(transcripts[name], dict) or any(
                    not isinstance(path, str) or not Path(path).is_absolute()
                    for path in transcripts[name].values()):
                raise ValueError('Wake transcripts must name absolute export paths')
            if name == 'claude' and transcripts[name]:
                raise ValueError('A Claude wake takes no transcript')
            if 'egress' in entry:
                policy = entry['egress']
                if not isinstance(policy, dict) or set(policy) != {'endpoints', 'models'}:
                    raise ValueError('Invalid wake egress configuration')
                policies[name] = Policy(name, policy['endpoints'], policy['models'])
            if 'input' in entry and not isinstance(entry['input'], dict):
                raise ValueError('Invalid wake input measurements')

        def egress(provider, wake, directory, **inside):
            if provider not in policies:
                raise RuntimeError('Wake egress policy unavailable')

            def usage(body, streamed, rejected=False):
                if rejected:
                    ledger.record_call(wake, provider, (0, 0))
                else:
                    ledger.feed(wake, provider, body, streamed=streamed)

            return proxy(directory, policies[provider], audit, usage, admit=lambda: ledger.admits(wake),
                         **inside)

        runner = ProcessRunner(processes, branches=branches, transcripts=transcripts,
                               executables={name: entry.get('executable') for name, entry in enabled.items()},
                               egress=egress, home=home, filter_accounts_usage=True, audit=audit,
                               shared=check_shared_folders(
                                   enabled.get('claude', {}).get('shared_folders', [])),
                               private=private_paths(home, config.REPO_ROOT, root, cfg.get('socket') or root / 'socket'),
                               policy_identity=json.dumps(
                                   {name: entry.get('egress') for name, entry in enabled.items()}, sort_keys=True))
        for name, entry in enabled.items():
            route = broker.provider_routes.get(name)
            if name not in ('claude', 'codex') or route != f'{name}_resume':
                raise ValueError('Unsupported wake provider route')
            routes[name] = route
            versions[route] = entry.get('provider_version')
            executables[route] = entry.get('executable')
            if name == 'codex':
                model = entry.get('model')
                if not isinstance(model, str) or not model.strip():
                    raise ValueError('Codex wakes require an explicit model')
                adapters[name] = CodexAdapter(branches.root, model, runner=runner)
            else:
                if not hook_failures_block(versions[route]):
                    raise ValueError('Claude wakes require Claude Code 2.1.295 or later')
                policy = policies.get(name)
                model = entry.get('model')
                if model is None and policy is not None and len(policy.models) == 1:
                    model = next(iter(policy.models))
                if model is not None and (not isinstance(model, str) or policy is None or model not in policy.models):
                    raise ValueError('Claude wake model must be allowed by the egress policy')
                adapters[name] = ClaudeAdapter(branches.root, real_config_verified=lambda: verify_real_config(home),
                                               runner=runner, model=model)
        adapter = ProviderAdapters(adapters, runner)
        provenance = ProvenanceGate(root / 'provenance.db', adapter, versions, provider_routes=routes,
                                    executable_paths=executables,
                                    default_ceilings={name: broker.registry.providers[name][0] for name in routes})
        os.chmod(root / 'provenance.db', 0o600)

        def bind(wake_id, handle):
            # ProcessRunner has already durably bound the PID before returning.
            if handle.wake_id != wake_id:
                raise ValueError('Wake binding mismatch')

    # From the operator's settings, not ``enabled``: that leaves Claude out until
    # the safety check passes, and a first message must wait for the check.
    entry = check_result.claude_entry(cfg)
    switches.folder_rule = in_allowed_folder(
        broker.registry, entry.get('shared_folders', []) if entry.get('enabled') is True else [])
    lifecycle = Lifecycle(root / 'lifecycle.db', audit, processes, branches, run=computer_run())
    if adapter is not None:
        adapter.runner.spawning = lifecycle.spawning
    try:
        os.chmod(root / 'lifecycle.db', 0o600)
        caps = Caps(root / 'caps.db', audit)
        os.chmod(root / 'caps.db', 0o600)
        usage_path = root / 'lifecycle.db.usage'
        ledger = UsageLedger(usage_path, cap_tokens=usage_cap, input_cap=input_cap, switches=switches, audit=audit)
        os.chmod(usage_path, 0o600)
        coordinator = WakeCoordinator(broker.registry, broker.messages, lifecycle, caps, switches, adapter, audit,
                                      ledger=ledger, provenance=provenance, bind=bind,
                                      input_config={name: entry.get('input', {}) for name, entry in enabled.items()},
                                      ownership=lambda target: broker.session_ownership(target, enumerate_pids),
                                      check_hook_trust=require_hook_trust)
    except BaseException:
        lifecycle.close()
        raise
    coordinator.provider_routes = broker.provider_routes
    coordinator.cancel_path = root / 'cancel.db'
    coordinator.last_block = lambda: broker.last_block
    return coordinator


def build_coordinator(cfg, local_first_min_bytes):
    broker = build_broker(cfg, local_first_min_bytes)
    if broker.wake_coordinator is not None:
        return broker.wake_coordinator
    # The room still needs its switches and message UI with all wakes off.
    return _coordinator(broker, _state(cfg)[0], cfg, {})


def _allowed(cfg):
    if cfg.get('enabled') is not True:
        return False
    return _state(cfg)[2].global_enabled()


# Longest wait before retrying a message whose wake did not start. An open
# session is checked every minute; a refusal, which repeats more work, slows
# to 15 minutes.
RETRY_LIMITS = {'deferred': 60, 'refused': 900}


def in_allowed_folder(registry, folders):
    """The switches' folder rule: a Claude session may be woken only when it opted
    in and works inside a folder the operator allowed. None for any other."""
    from .profile import check_shared_folders
    from .switches import WAITING
    folders = check_shared_folders(folders)

    def rule(session_id):
        record = registry.lookup_session(session_id)
        if record is None or record.provider != 'claude':
            return None
        if not registry.is_opted_in(session_id):
            return WAITING
        cwd = os.path.realpath(record.cwd)
        return any(cwd == folder or cwd.startswith(folder + os.sep) for folder in folders
                   if os.path.isdir(folder) and os.path.realpath(folder) == folder)
    return rule


def deliver_once(coordinator, stop_event=None, clock=time.monotonic):
    # Each attempt writes permanent rows, so an undeliverable message must not
    # be tried on every one-second pass. A restart simply tries again.
    retries = coordinator.__dict__.setdefault('delivery_retries', {})
    pending = coordinator.messages.pending_wakes()
    for message_id in retries.keys() - {message_id for message_id, _ in pending}:
        del retries[message_id]
    for message_id, target in pending:
        # S1R-33: a shutdown stops between messages, never mid-delivery.
        if stop_event is not None and stop_event.is_set():
            return
        # S1R-36: a message for a stopped session is held, not retried later.
        if not coordinator.switches.is_enabled(target):
            if coordinator.stopped_for_good(target):
                coordinator.messages.hold(message_id=message_id)
            continue
        # Waits, untouched, while the safety check does not cover the program.
        # The delivery service sets this; see check_watch.
        hold = coordinator.__dict__.get('hold')
        if hold is not None:
            if hold(target):
                continue
            # A check that ended just now needs a new coordinator first.
            if stop_event is not None and stop_event.is_set():
                return
        due, delay = retries.get(message_id, (0, 1))
        if message_id in retries and clock() < due:
            continue
        result = coordinator.deliver(message_id, target)
        limit = RETRY_LIMITS.get(getattr(result, 'outcome', None))
        if limit is None:
            retries.pop(message_id, None)
        else:
            delay = min(delay * 2, limit)
            retries[message_id] = (clock() + delay, delay)


def serve_broker(broker, cfg, stop_event):
    # S1R-1: any socket_group key, even null, is refused as obsolete.
    group = None
    if 'socket_group' in cfg:
        group = cfg['socket_group'] if cfg['socket_group'] is not None else ''
    with broker.bind(cfg['socket'], group) as sock:
        bound = _file_id(cfg['socket'])
        try:
            broker.serve_forever(sock, stop_event)
        finally:
            # Only the one made here: another broker may listen by now.
            if bound is not None and _file_id(cfg['socket']) == bound:
                with contextlib.suppress(FileNotFoundError):  # uninstall removes it too
                    os.unlink(cfg['socket'])


def _file_id(path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-bridge')
    commands = parser.add_subparsers(dest='command', required=True)
    hook = commands.add_parser('session-hook').add_subparsers(dest='action', required=True)
    hook.add_parser('start')
    messaging = commands.add_parser('session-messaging').add_subparsers(dest='action', required=True)
    messaging.add_parser('deliver-once')
    broker_command = commands.add_parser('session-broker').add_subparsers(dest='action', required=True)
    broker_command.add_parser('serve')
    snippet = messaging.add_parser('hook-config')
    snippet.add_argument('--provider', required=True, choices=tuple(HOOKS))
    setup = messaging.add_parser('setup', help='preview, then set up session messaging')
    setup.add_argument('--folder', action='append', help='a folder woken sessions may share (repeatable)')
    setup.add_argument('--dry-run', action='store_true', help='print the changes and stop')
    uninstall = messaging.add_parser('uninstall', help='remove what setup added')
    uninstall.add_argument('--delete-data', action='store_true', help='also delete messages and the audit log')
    uninstall.add_argument('--dry-run', action='store_true', help='print the changes and stop')
    for name in ('status', 'on', 'off', 'deliver', 'broker-service', 'check'):
        messaging.add_parser(name)
    for name in ('allow-folder', 'remove-folder'):
        messaging.add_parser(name).add_argument('folder')
    args = parser.parse_args(argv)
    if args.command == 'session-hook':
        return start_hook()
    if args.command == 'session-messaging' and args.action not in ('deliver-once', 'hook-config'):
        from . import controls
        return controls.run(args)
    if args.command == 'session-broker' or args.action == 'deliver-once':
        effective_config = config.load()
        cfg = effective_config.raw.get('session_messaging', {})
        if not isinstance(cfg, dict):
            cfg = {}
        if not _allowed(cfg):
            print('session messaging is disabled', file=sys.stderr)
            return 2
        if args.command == 'session-broker':
            # The identity listener and delivery worker use separate lifetimes.
            broker = build_broker(cfg, effective_config.local_first_min_bytes(), include_wakes=False)
            serve_broker(broker, cfg, threading.Event())
        else:
            try:
                coordinator = build_coordinator(cfg, effective_config.local_first_min_bytes())
            except RuntimeError as exc:
                if str(exc) != 'Lifecycle database already owned':
                    raise
                print('session delivery is already owned by the room or another worker', file=sys.stderr)
                return 2
            try:
                deliver_once(coordinator)
            finally:
                coordinator.lifecycle.close()
        return 0
    print(json.dumps(HOOKS[args.provider], indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
