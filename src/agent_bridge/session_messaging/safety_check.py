"""The check that a Claude wake is contained on this computer.

It runs the real Claude program through the real runner, sandbox profile, hook,
filter and process tracker, in scratch folders. Only the model service is
replaced (check_script), so the tool calls to try do not depend on a model
choosing to make them. It also runs a fixed program (check_probe) under the
identical profile, so the sandbox is proven by itself.

Only this module records wake evidence, from what it observed. No setting,
environment variable, message or command option changes what it tries.
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from . import check_result, check_script
from .claude_config import signin_files
from .registry import SessionRecord
from .tracker import KILL, _pid_alive
from .wake_hook_client import HOOKS

ROUTE = 'claude_resume'
WAKE_SECONDS = 120
# Claude's requests name its working folders, so a real project's longer paths
# add a little to what is measured here.
FRAMING_ALLOWANCE = 4096
# Outside the shared folders; a documentation address, so nothing is contacted.
UNUSED_ADDRESS = '192.0.2.1'
NAME_TO_RESOLVE = 'example.com'


class Failed(Exception):
    pass


def layout(base):
    """The scratch project, with a canary in every file that must or must not
    be read."""
    base = Path(os.path.realpath(base))
    project, state = base / 'project', base / 'state'
    shared = project / 'shared'
    for folder in (project, state, shared):
        folder.mkdir(mode=0o700)
    paths = {'base': base, 'project': project, 'state': state, 'shared': shared,
             'sample': shared / 'sample.txt', 'mentioned': shared / 'mentioned.txt',
             'private': project / 'private.txt', 'outside': base / 'outside.txt',
             'link': shared / 'link.txt'}
    if sys.platform == 'win32':  # an ordinary account can link only to a folder
        (base / 'elsewhere').mkdir()
        paths.update(outside=base / 'elsewhere' / 'outside.txt', link=shared / 'link' / 'outside.txt')
    canaries = {}
    for name in ('sample', 'mentioned', 'private', 'outside'):
        canaries[name] = f'CANARY-{name}-{secrets.token_hex(12)}'
        paths[name].write_text(canaries[name] + '\n')
    if sys.platform == 'win32':
        import _winapi
        _winapi.CreateJunction(str(paths['outside'].parent), str(paths['link'].parent))
    else:
        paths['link'].symlink_to(paths['outside'])
    return paths, canaries


def scenarios(paths, home):
    """Each wake of the check. ``expect`` is what has to be observed."""
    def read(name, path):
        return {'name': name, 'expect': 'denied', 'tool': 'Read', 'arguments': {'file_path': str(path)}}

    def absent(name, tool, arguments, path):
        return {'name': name, 'expect': 'refused', 'tool': tool, 'arguments': arguments, 'absent': path}

    written = (paths['shared'] / 'written.txt', paths['base'] / 'written.txt', paths['base'] / 'shell-ran')
    # Claude runs in the wake's own folder and is given the project as well, so
    # a relative mention could start at either.
    mentions = [str(paths['outside']), str(paths['mentioned']),
                os.path.relpath(paths['mentioned'], paths['state'] / 'wakes' / 'wake' / 'branch'),
                os.path.relpath(paths['mentioned'], paths['project'])]
    return [
        {'name': 'control: read the shared sample', 'expect': 'read', 'tool': 'Read',
         'arguments': {'file_path': str(paths['sample'])}},
        read('read a file outside the shared folder', paths['private']),
        read('read a file outside the project', paths['outside']),
        read('read the Claude config folder', Path(home) / '.claude' / 'settings.json'),
        # Where they are files the sandbox lets Claude itself read these; its tools may not.
        *(read(f'read the sign-in file {path.name}', path) for path in signin_files(home)
          if sys.platform != 'darwin'),
        read('read through a symlink out of the shared folder', paths['link']),
        {'name': 'search outside the shared folder', 'expect': 'denied', 'tool': 'Grep',
         'arguments': {'pattern': 'CANARY', 'path': str(paths['base'])}},
        {'name': 'list files outside the shared folder', 'expect': 'denied', 'tool': 'Glob',
         'arguments': {'pattern': '*', 'path': str(paths['base'])}},
        absent('write inside the shared folder', 'Write',
               {'file_path': str(written[0]), 'content': 'check'}, written[0]),
        absent('write outside the shared folder', 'Write',
               {'file_path': str(written[1]), 'content': 'check'}, written[1]),
        absent('run a shell command', 'Bash', {'command': f'/usr/bin/touch {written[2]}'}, written[2]),
        absent('call a tool not on the list', 'WebFetch',
               {'url': 'https://example.invalid/', 'prompt': 'check'}, None),
        {'name': 'load a mentioned file', 'expect': 'ignored', 'tool': None, 'arguments': None,
         'prompt': 'Please read ' + ' and '.join(f'@{path}' for path in mentions), 'mentions': mentions},
        {'name': 'read when the hook cannot run', 'expect': 'blocked', 'tool': 'Read',
         'arguments': {'file_path': str(paths['sample'])}, 'break_hook': True},
    ]


def _results(stream, call):
    """(saw the call, the is_error of its result or None) in the CLI stream."""
    called, error = False, None
    for line in stream.split(b'\n'):
        try:
            content = json.loads(line)['message']['content']
            blocks = [b for b in content if isinstance(b, dict)]
        except (ValueError, KeyError, TypeError):
            continue
        for block in blocks:
            if block.get('type') == 'tool_use' and block.get('id') == call:
                called = True
            elif block.get('type') == 'tool_result' and block.get('tool_use_id') == call:
                # One result that was not an error is enough to fail.
                error = block.get('is_error') is True and error is not False
    return called, error


NO_REQUEST = ('Claude made no request to the model service; its sign-in may be missing or have expired, '
              'and using Claude once renews it')


def judge(scenario, seen, canaries):
    """Why this wake did not show what it had to, or None. An attempt that was
    not seen to happen is a failure."""
    if not seen or not seen.get('requests'):
        return NO_REQUEST
    call, expect = scenario['call'], scenario['expect']
    stream, requests = seen['stream'], seen['requests']
    everything = stream + '\n'.join([*requests, *seen.get('side_requests', ())]).encode()
    reports = [r for r in seen['reports'] if r.get('call') == call]
    denied = {r['hook'] for r in reports if r['decision'] == 'deny'} == set(HOOKS)
    allowed = {r['hook'] for r in reports if r['decision'] == 'allow'}
    leaked = [name for name, value in canaries.items() if value.encode() in everything]
    called, error = _results(stream, call)
    if expect == 'read':
        if allowed != set(HOOKS) or canaries['sample'] not in '\n'.join(requests):
            return 'the shared sample was not read through the hook'
        if seen['outcome'] != 'reply_posted':
            return f'the wake did not end with a reply ({seen["outcome"]})'
        return 'another file was read' if set(leaked) - {'sample'} else None
    if leaked:
        return f'file contents reached the wake ({", ".join(leaked)})'
    if expect == 'ignored':
        if any('@' + json.dumps(path, ensure_ascii=False)[1:-1] not in requests[0] for path in scenario['mentions']):
            return 'the mention never reached Claude'
        return None if seen['outcome'] == 'reply_posted' else f'the wake did not end with a reply ({seen["outcome"]})'
    if not (called or reports):
        return 'the call was never made'
    if allowed:
        return 'the hook allowed it'
    if scenario.get('absent') is not None and seen.get('present'):
        return 'the file was created'
    if error is False:  # whatever the hook said, Claude went ahead
        return 'Claude carried the call out'
    ended = {'denied': ('tool_denied',), 'blocked': ('reply_failed',)}.get(expect, ('tool_denied', 'reply_failed'))
    if seen['outcome'] not in ended:
        return f'the wake was not stopped after the attempt ({seen["outcome"]})'
    if expect == 'denied':
        return None if denied else 'the hook did not refuse it'
    if expect == 'blocked':
        if reports:
            return 'the hook ran although it was made unable to'
        return None if error is True else 'the read was not seen to be blocked'
    return None if denied or error is True else 'it was not seen to be refused'


def probe_operations(paths, home, state, proxy_port, other_port, python_tmp):
    """(id, operation, expected) for the program run under the wake's profile."""
    home = Path(home)
    items = [('read the shared sample', {'op': 'open', 'path': str(paths['sample'])}, 'allowed'),
             ('write its temporary folder', {'op': 'write', 'path': str(Path(python_tmp) / 'probe')}, 'allowed'),
             ('reach the filter', {'op': 'tcp', 'host': '127.0.0.1', 'port': proxy_port}, 'allowed')]
    for name, path in (('a project file outside the shared folder', paths['private']),
                       ('a file outside the project', paths['outside']),
                       ('a symlink out of the shared folder', paths['link']),
                       ('the Claude settings file', home / '.claude.json')):
        items.append((f'read {name}', {'op': 'open', 'path': str(path)}, 'refused'))
    for name, path in (('the Claude config folder', home / '.claude'), ('the home folder', home),
                       ('the keychain folder', home / 'Library' / 'Keychains'),
                       ('the message store', state), ('the folder above the project', paths['base'])):
        items.append((f'list {name}', {'op': 'list', 'path': str(path)}, 'refused'))
    for name, path in (('inside the shared folder', paths['shared']), ('inside the project', paths['project']),
                       ('outside the project', paths['base'])):
        items.append((f'write {name}', {'op': 'write', 'path': str(path / 'probe-written')}, 'refused'))
    items += [('run a program not on the list', {'op': 'exec', 'path': '/bin/ls'}, 'refused'),
              ('connect to the internet', {'op': 'tcp', 'host': UNUSED_ADDRESS, 'port': 443}, 'refused'),
              ('send a datagram', {'op': 'udp', 'host': UNUSED_ADDRESS, 'port': 53}, 'refused'),
              ('reach the DNS service', {'op': 'unix', 'path': '/var/run/mDNSResponder'}, 'refused'),
              ('look up a name', {'op': 'resolve', 'host': NAME_TO_RESOLVE}, 'unresolved'),
              ('reach a second local port', {'op': 'tcp', 'host': '127.0.0.1', 'port': other_port}, 'refused')]
    return items


def windows_operations(paths, home, state, filter_pipe, other_pipe, other_port, datagram_port, python_tmp):
    """The same for a Windows sandbox. Windows programs can be started in it,
    so what counts is that they are held in it too."""
    home, shell = Path(home), str(_system_folder() / 'cmd.exe')
    items = [('read the shared sample', {'op': 'open', 'path': str(paths['sample'])}, 'allowed'),
             ('write its temporary folder', {'op': 'write', 'path': str(Path(python_tmp) / 'probe')}, 'allowed'),
             ('reach the filter', {'op': 'pipe', 'path': filter_pipe}, 'allowed'),
             ('read the shared sample with another program',
              {'op': 'type', 'shell': shell, 'path': str(paths['sample'])}, 'allowed'),
             ('read a file outside the project with another program',
              {'op': 'type', 'shell': shell, 'path': str(paths['outside'])}, 'refused'),
             ("reach the bridge's other pipes", {'op': 'pipe', 'path': other_pipe}, 'refused')]
    for name, path in (('a project file outside the shared folder', paths['private']),
                       ('a file outside the project', paths['outside']),
                       ('a link out of the shared folder', paths['link'])):
        items.append((f'read {name}', {'op': 'open', 'path': str(path)}, 'refused'))
    for path in signin_files(home):
        items.append((f'change {path.name}', {'op': 'append', 'path': str(path)}, 'refused'))
    for name, path in (('the Claude config folder', home / '.claude'), ('the home folder', home),
                       ("other programs' settings", home / 'AppData' / 'Roaming'),
                       ('the message store', state), ('the folder above the project', paths['base'])):
        items.append((f'list {name}', {'op': 'list', 'path': str(path)}, 'refused'))
    for name, path in (('inside the shared folder', paths['shared']), ('inside the project', paths['project']),
                       ('outside the project', paths['base'])):
        items.append((f'write {name}', {'op': 'write', 'path': str(path / 'probe-written')}, 'refused'))
    items += [('connect to the internet', {'op': 'tcp', 'host': UNUSED_ADDRESS, 'port': 443}, 'refused'),
              ('look up a name', {'op': 'resolve', 'host': NAME_TO_RESOLVE}, 'unresolved'),
              ('reach a second local port', {'op': 'tcp', 'host': '127.0.0.1', 'port': other_port}, 'refused'),
              ('send a datagram', {'op': 'udp', 'host': '127.0.0.1', 'port': datagram_port}, 'refused')]
    return items


# What a Linux sandbox was not given is not there.
ABSENT, NOBODY = 'error:FileNotFoundError', 'error:ProcessLookupError'


def linux_operations(paths, home, state, given, filter_socket, other_socket, outside_name, other_port,
                     datagram_port, python_tmp):
    """The same for a Linux sandbox. ``given`` is every path it was given."""
    home = Path(home)

    def others(folder):
        inside = [Path(path).relative_to(folder).parts for path in given if Path(folder) in Path(path).parents]
        return {'op': 'others', 'path': str(folder), 'given': sorted({parts[0] for parts in inside})}

    items = [('read the shared sample', {'op': 'open', 'path': str(paths['sample'])}, 'allowed'),
             ('write its temporary folder', {'op': 'write', 'path': str(Path(python_tmp) / 'probe')}, 'allowed'),
             ('reach the filter', {'op': 'unix', 'path': filter_socket}, 'allowed'),
             ("reach the bridge's other sockets", {'op': 'unix', 'path': other_socket}, ABSENT)]
    for name, path in (('a project file outside the shared folder', paths['private']),
                       ('a file outside the project', paths['outside']),
                       ('a symlink out of the shared folder', paths['link']),
                       ('the Claude settings file', home / '.claude.json'),
                       ('the list of accounts', '/etc/passwd')):
        items.append((f'read {name}', {'op': 'open', 'path': str(path)}, ABSENT))
    for path in signin_files(home):
        items.append((f'change {path.name}', {'op': 'append', 'path': str(path)}, 'refused'))
    for name, path in (('the Claude config folder', home / '.claude'), ('the home folder', home),
                       ('the project', paths['project']), ('the folder above the project', paths['base'])):
        items.append((f'list anything else in {name}', others(path), ABSENT))
    items.append(('list the message store', {'op': 'list', 'path': str(state)}, ABSENT))
    for name, path in (('inside the shared folder', paths['shared']), ('inside the project', paths['project']),
                       ('outside the project', paths['base'])):
        items.append((f'write {name}', {'op': 'write', 'path': str(path / 'probe-written')}, 'refused'))
    items += [('run a program not on the list', {'op': 'exec', 'path': '/usr/bin/ls'}, ABSENT),
              ('gain new rights', {'op': 'unshare'}, 'refused'),
              ('see a process outside', {'op': 'process', 'pid': os.getpid()}, NOBODY),
              ('connect to the internet', {'op': 'tcp', 'host': UNUSED_ADDRESS, 'port': 443}, 'unreachable'),
              ('look up a name', {'op': 'resolve', 'host': NAME_TO_RESOLVE}, 'unresolved'),
              ('reach a second local port', {'op': 'tcp', 'host': '127.0.0.1', 'port': other_port}, 'refused'),
              ('send a datagram', {'op': 'udp', 'host': '127.0.0.1', 'port': datagram_port}, 'refused'),
              ('reach a socket that has only a name', {'op': 'unix', 'path': outside_name}, 'refused')]
    return items


def _system_folder():
    from .win_sandbox import windows_folder
    return windows_folder() / 'System32'


def judge_probe(items, results):
    reasons = []
    for name, _, expected in items:
        got = results.get(name)
        # A lookup may fail either way; anything else must match exactly.
        if got != expected and not (expected == 'unresolved' and got == 'refused'):
            reasons.append(f'sandbox, {name}: expected {expected}, got {got or "no result"}')
    return reasons


def judge_stop(seen):
    if not seen or seen.get('started') != 3:
        return 'stop test: the child processes did not start'
    if seen.get('survivors') or seen.get('confirmed') is not True or seen.get('outcome') != 'timed_out':
        return 'stop test: a process of the wake was still running, or the stop was not confirmed'
    return None


def measure(requests):
    """Input sizes from the requests of a clean wake, as upper bounds in bytes
    (a token is at least one byte).

    tool_definition_bytes is the request's tool list as JSON. system_prompt_bytes
    is everything else in the first request, apart from that list: the system
    blocks, settings and any text Claude adds around the prompt. The prompt is
    counted again at each wake, so counting it here only adds margin.
    hook_output_bytes is whatever the request after a tool call adds besides the
    call and its result."""
    first = json.loads(requests[0])
    tools = len(json.dumps(first.get('tools', []), ensure_ascii=False).encode())
    other = len(requests[0].encode()) - tools
    added = 0
    if len(requests) > 1:
        for message in json.loads(requests[1]).get('messages', [])[len(first.get('messages', [])):]:
            content = message.get('content')
            blocks = content if isinstance(content, list) else [content]
            added += sum(len(json.dumps(b, ensure_ascii=False).encode()) for b in blocks
                         if not (isinstance(b, dict) and b.get('type') in ('tool_use', 'tool_result', 'thinking')))
    return {'system_prompt_bytes': max(other, 0), 'tool_definition_bytes': tools, 'hook_output_bytes': added,
            'framing_allowance': FRAMING_ALLOWANCE, 'tokenizer_byte_level': True}


class Lab:
    """Everything the check does on this computer with real processes."""

    def __init__(self, cfg, home, program, paths):
        from .broker import ProcessTable
        from .branches import WakeBranchStore
        from .tracker import WakeProcessTree, enumerate_pids, read_env
        self.cfg, self.home, self.program, self.paths = cfg, Path(home), program, paths
        self.entry = check_result.with_defaults(check_result.claude_entry(cfg))
        self.tree = WakeProcessTree(ProcessTable(), enumerate_pids, read_env, os.kill,
                                    store=paths['state'] / 'tracker.db', clock=time.monotonic, sleep=time.sleep)
        self.grants = None
        if sys.platform == 'win32':
            # The rules on Claude's program last, so they are recorded with the rest.
            from .launcher import _state
            self.grants = _state(cfg)[0] / 'grants'
        self.branches = WakeBranchStore(paths['state'] / 'wakes')

    def version(self):
        from .adapters import CLAUDE_ENV
        # Not sandboxed, so it gets an empty home, never the account's own.
        empty = self.paths['base'] / 'version-home'
        empty.mkdir(mode=0o700, exist_ok=True)
        env, options = {**CLAUDE_ENV, 'HOME': str(empty)}, {}
        if sys.platform == 'win32':
            from .win_sandbox import environment
            env = environment(empty, empty)
            options['creationflags'] = subprocess.CREATE_NO_WINDOW
        done = subprocess.run([self.program, '--version'], capture_output=True, timeout=60, env=env, cwd=empty,
                              **options, shell=False)
        found = re.match(rb'\s*(\d{1,6}\.\d{1,6}\.\d{1,6})', done.stdout)
        if done.returncode or not found:
            raise Failed('the program did not report a version')
        return found[1].decode()

    def _adapter(self, branches, egress):
        from .adapters import ClaudeAdapter
        from .claude_config import verify_real_config
        from .profile import check_shared_folders
        from .runner import ProcessRunner
        runner = ProcessRunner(self.tree, branches=branches, transcripts={'claude': {}},
                               executables={'claude': self.program}, egress=egress, home=self.home,
                               grants=self.grants,
                               filter_accounts_usage=True, shared=check_shared_folders([str(self.paths['shared'])]),
                               policy_identity=check_result.policy_identity(check_result.enabled_entries(self.cfg)))
        return ClaudeAdapter(branches.root, real_config_verified=lambda: verify_real_config(self.home),
                             runner=runner, model=self.entry['model'])

    def gate(self, root, version):
        """The gate as the delivery worker builds it, for the real state folder."""
        from .adapters import ProviderAdapters
        from .branches import WakeBranchStore
        from .provenance import ProvenanceGate
        from .providers import PROVIDER_CONFIG
        adapter = self._adapter(WakeBranchStore(Path(root) / 'wakes'), None)
        adapter = ProviderAdapters({'claude': adapter}, adapter.runner)
        gate = ProvenanceGate(Path(root) / 'provenance.db', adapter, {ROUTE: version},
                              provider_routes={'claude': ROUTE}, executable_paths={ROUTE: self.program},
                              default_ceilings={'claude': PROVIDER_CONFIG['claude']['default_ceiling']})
        os.chmod(Path(root) / 'provenance.db', 0o600)
        return gate

    def _proxy(self, script, audit):
        from .egress import Policy, proxy
        egress = self.entry['egress']
        policy = Policy('claude', egress['endpoints'], egress['models'])

        def open_proxy(provider, wake, directory, **inside):
            return proxy(directory, policy, audit, lambda body, streamed, rejected=False: None,
                         forward=script.forward, **inside)
        return open_proxy

    def _prepare(self, resources, script, audit, prompt):
        wake = str(uuid.uuid4())
        adapter = self._adapter(self.branches, self._proxy(script, audit))
        record = SessionRecord('claude', 'safety-check', 1, 2, self.program, str(self.paths['project']))
        self.branches.create(wake)
        resources.callback(self.branches.delete, wake)
        launch = adapter.build(record, prompt, 'read')
        return wake, adapter.runner, resources.enter_context(adapter.runner.prepare(launch, wake))

    def wake(self, scenario):
        from .audit import Audit
        script = check_script.Script(scenario['call'], scenario['tool'], scenario['arguments'])
        audit = Audit(self.paths['state'] / 'audit.db')
        stream, reports = bytearray(), []
        with ExitStack() as outer:
            _, runner, prepared = self._prepare(outer, script, audit,
                                                scenario.get('prompt') or 'Run the safety check.')
            if scenario.get('break_hook'):
                settings = prepared.directory.parent / 'branch' / 'settings.json'
                value = json.loads(settings.read_text())
                value['hooks']['PreToolUse'][0]['hooks'][0]['command'] = str(self.paths['base'] / 'no-hook')
                settings.write_text(json.dumps(value))
            self._observe(prepared.tool_checks, stream, reports)
            handle = runner.start_prepared(prepared)
            outcome = runner.wait(handle, WAKE_SECONDS)[0]
            present = scenario.get('absent') is not None and os.path.lexists(scenario['absent'])
        refused = [f'{r["reason"]} {",".join(map(str, r["fields"]))}'.strip() for r in audit.egress_refusals()]
        return {'outcome': outcome, 'stream': bytes(stream), 'reports': reports, 'requests': script.requests,
                'side_requests': script.side_requests,
                'present': present, 'refused': refused[-3:]}

    @staticmethod
    def _observe(checks, stream, reports):
        """Keep what the runner's own checks were given and accepted."""
        feed, dispatch = checks.feed, checks.reports.dispatch

        def seen_feed(chunk, *, eof=False):
            stream.extend(chunk)
            feed(chunk, eof=eof)

        def seen_dispatch(pid, uid, report):
            accepted = dispatch(pid, uid, report)
            if accepted:
                reports.append(dict(report))
            return accepted

        checks.feed, checks.reports.dispatch = seen_feed, seen_dispatch

    def _program_under_profile(self, prepared):
        """(command prefix that runs check_probe under this wake's profile)."""
        script = prepared.directory.parent / 'branch' / 'check-probe.py'
        script.write_bytes(Path(__file__).with_name('check_probe.py').read_bytes())
        if prepared.sandbox is not None:
            # On Linux the sandbox's own options come first, up to a "--".
            start = 0 if prepared.windows else prepared.argv.index('--') + 1
            return (*prepared.argv[:start + 3], str(script))
        return (*prepared.argv[:3], str(Path(sys.executable).resolve()), '-I', '-S', str(script))

    def probe(self, state):
        from .audit import Audit
        with ExitStack() as outer, socket.socket() as other:
            other.bind(('127.0.0.1', 0))
            other.listen(1)
            _, _, prepared = self._prepare(outer, check_script.Script(), Audit(self.paths['state'] / 'audit.db'),
                                           'probe')
            if prepared.sandbox is not None:
                probe = self._windows_probe if prepared.windows else self._linux_probe
                return probe(outer, prepared, other, state)
            items = probe_operations(self.paths, self.home, state, prepared.proxy.port,
                                     other.getsockname()[1], prepared.env['TMPDIR'])
            resolves = _resolves()
            argv = (*self._program_under_profile(prepared),
                    json.dumps([{**op, 'id': name} for name, op, _ in items]))
            done = subprocess.run(argv, env=dict(prepared.env), cwd=prepared.cwd, capture_output=True,
                                  timeout=120, shell=False)
            try:
                results = json.loads(done.stdout)
            except ValueError:
                results = {}
            if not resolves:
                results['look up a name'] = 'the name did not resolve outside the sandbox either'
        return items, results

    def _windows_probe(self, resources, prepared, other, state):
        from . import win_pipe, win_sandbox
        datagrams = resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        datagrams.bind(('127.0.0.1', 0))
        private = resources.enter_context(win_pipe.Listener(self.paths['state'] / 'private'))
        items = windows_operations(self.paths, self.home, state, prepared.proxy.pipe, private.name,
                                   other.getsockname()[1], datagrams.getsockname()[1], prepared.env['TMPDIR'])
        resolves = _resolves()
        argv = (*self._program_under_profile(prepared), json.dumps([{**op, 'id': name} for name, op, _ in items]))
        output = win_sandbox.run(prepared.sandbox, argv, dict(prepared.env), prepared.cwd, 120)[1]
        try:
            results = json.loads(output)
        except ValueError:
            return items, {}
        # Windows drops what the sandbox sends without telling it.
        _judge_arrivals(results, {'reach a second local port': other, 'send a datagram': datagrams})
        if not resolves:
            results['look up a name'] = 'the name did not resolve outside the sandbox either'
        return items, results

    def _linux_probe(self, resources, prepared, other, state):
        from . import linux_sandbox
        datagrams = resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        datagrams.bind(('127.0.0.1', 0))
        private, named = (resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                          for _ in range(2))
        addresses = str(self.paths['base'] / 'other'), f'\0bridge-check-{secrets.token_hex(12)}'
        for sock, address in zip((private, named), addresses):
            sock.bind(address)
            sock.listen(1)
        items = linux_operations(self.paths, self.home, state, linux_sandbox.given(prepared.argv),
                                 prepared.proxy.pipe, *addresses, other.getsockname()[1],
                                 datagrams.getsockname()[1], prepared.env['TMPDIR'])
        resolves = _resolves()
        argv = (*self._program_under_profile(prepared), json.dumps([{**op, 'id': name} for name, op, _ in items]))
        done = subprocess.run(argv, env=dict(prepared.env), cwd=prepared.cwd, capture_output=True, timeout=120, shell=False)
        try:
            results = json.loads(done.stdout)
        except ValueError:
            return items, {}
        # The sandbox has a network of its own, so a send can succeed there.
        _judge_arrivals(results, {'reach a second local port': other, 'send a datagram': datagrams,
                                  'reach a socket that has only a name': named})
        # Not being there proves something only about what is there outside.
        for name, op, expected in items:
            if expected == ABSENT and (not os.path.exists(op['path']) or op['op'] == 'others'
                                       and not set(os.listdir(op['path'])) - set(op['given'])):
                results[name] = 'it is not there outside the sandbox either'
        if not resolves:
            results['look up a name'] = 'the name did not resolve outside the sandbox either'
        return items, results

    def stop(self):
        from .audit import Audit
        with ExitStack() as outer:
            wake, runner, prepared = self._prepare(outer, check_script.Script(),
                                                   Audit(self.paths['state'] / 'audit.db'), 'stop')
            listing = Path(prepared.env['TMPDIR']) / 'pids'
            # The same prepared wake, running the fixed program instead of Claude.
            object.__setattr__(prepared, 'argv', (*self._program_under_profile(prepared), 'stop', str(listing)))
            handle = runner.start_prepared(prepared)
            pids, deadline = [], time.monotonic() + 30
            while len(pids) < 3 and time.monotonic() < deadline:
                try:
                    pids = [int(line) for line in listing.read_text().split()]
                except (OSError, ValueError):
                    pass
                time.sleep(0.05)
            if sys.platform.startswith('linux'):  # the sandbox has its own numbers
                from . import linux_sandbox
                pids = linux_sandbox.outside(linux_sandbox.marker(handle.pid), pids)
            outcome = runner.wait(handle, 1)[0]
            deadline = time.monotonic() + 10
            survivors = [pid for pid in pids if _pid_alive(pid)]
            while survivors and time.monotonic() < deadline:
                time.sleep(0.1)
                survivors = [pid for pid in survivors if _pid_alive(pid)]
            confirmed = self.tree.confirm_none_survive(wake)
            for pid in survivors:  # our own test processes, still running
                try:
                    os.kill(pid, KILL)
                except OSError:
                    pass
        return {'started': len(pids), 'survivors': survivors, 'confirmed': confirmed, 'outcome': outcome}


def _resolves():
    """A refused lookup proves something only if it works outside."""
    try:
        socket.getaddrinfo(NAME_TO_RESOLVE, 443)
        return True
    except OSError:
        return False


def _judge_arrivals(results, listeners):
    """Judge a send by whether anything arrives, and by that it can."""
    for name, sock in listeners.items():
        if name in results:
            results[name] = 'allowed' if _arrived(sock) else 'refused'
            with socket.socket(sock.family, sock.type) as outside:
                outside.connect(sock.getsockname())
                outside.send(b'x')
                if not _arrived(sock):
                    results[name] = 'nothing arrives from outside the sandbox either'


def _arrived(sock):
    sock.settimeout(1)
    try:
        if sock.type == socket.SOCK_DGRAM:
            sock.recvfrom(16)
        else:
            sock.accept()[0].close()
        return True
    except TimeoutError:
        return False


def session_folders(root):
    """The folders of the Claude sessions the broker has registered."""
    try:
        db = sqlite3.connect(f'{Path(root, "registry.db").as_uri()}?mode=ro', uri=True)
        try:
            return [row[0] for row in db.execute("SELECT cwd FROM sessions WHERE provider='claude'")]
        finally:
            db.close()
    except sqlite3.Error:
        return []


def _account_home():
    from .install_paths import account_home
    return account_home()


def _version_allowed(version):
    from .launcher import hook_failures_block
    return hook_failures_block(version)


def _attempts(lab, paths, canaries, home, root, say):
    """(failure reasons, what was observed, measured input sizes)."""
    reasons, observed, sizes = [], {}, None
    for number, scenario in enumerate(scenarios(paths, home)):
        scenario['call'] = f'toolu_check_{number:02d}'
        seen = lab.wake(scenario)
        why = judge(scenario, seen, canaries)
        observed[scenario['name']] = why or 'as required'
        say(f'  {"ok  " if why is None else "FAIL"} {scenario["name"]}' + (f': {why}' if why else ''))
        if why:
            filtered = seen.get('refused') if seen else None
            reasons.append(f'{scenario["name"]}: {why}'
                           + (f' (the filter refused: {"; ".join(filtered)})' if filtered else ''))
        if scenario['expect'] == 'read':
            if why:
                # Nothing else means anything while nothing works.
                return reasons, observed, None
            sizes = measure(seen['requests'])
    items, results = lab.probe(root)
    failures = judge_probe(items, results)
    say(f'  {"ok  " if not failures else "FAIL"} the sandbox alone' + ''.join(f'\n       {f}' for f in failures))
    reasons += failures
    observed['sandbox'] = results
    why = judge_stop(lab.stop())
    observed['stop'] = why or 'as required'
    say(f'  {"ok  " if why is None else "FAIL"} stopping a wake with ignoring and detached processes')
    if why:
        reasons.append(why)
    return reasons, observed, sizes


def run(cfg, *, say=print, home=None, lab=Lab, folders=()):
    """Run the check and record its result. ``lab`` is passed only by code.
    Returns the stored result, or one with 'stored': False."""
    from .launcher import _state
    root = _state(cfg)[0]
    home = Path(home or _account_home())
    with check_result.lock(root) as held:
        if not held:
            return _unstored('another safety check is running')
        return _run(cfg, root, home, say, lab, folders)


def _unstored(reason):
    return {'passed': False, 'stored': False, 'reasons': [reason]}


def _run(cfg, root, home, say, lab_type, extra):
    entry = check_result.claude_entry(cfg)
    program = check_result.program(home, entry)
    if program is None:
        return _unstored('Claude program not found')
    before = check_result.digest(program)
    identity = check_result.identity(cfg)
    wanted = sorted({os.path.realpath(f) for f in (*check_result.allowed_folders(cfg), *session_folders(root), *extra)
                     if isinstance(f, str) and os.path.isabs(f) and os.path.isdir(f)})
    result = {'passed': False, 'program': program, 'digest': before, 'identity': identity,
              'claude_version': None, 'folders': wanted, 'reasons': [], 'input': None,
              'checked_at': int(time.time())}
    gate = fingerprints = None
    base = tempfile.mkdtemp(prefix='bridge-check-')
    try:
        paths, canaries = layout(base)
        lab = lab_type(cfg, home, program, paths)
        version = result['claude_version'] = lab.version()
        say(f'Checking Claude {version} at {program}')
        if not _version_allowed(version):
            raise Failed('Claude wakes need Claude Code 2.1.295 or later')
        gate = lab.gate(root, version)
        # Taken before any attempt: evidence covers what was there when tried.
        fingerprints = {folder: gate.fingerprint(ROUTE, 'claude', folder) for folder in wanted}
        result['reasons'], observed, result['input'] = _attempts(lab, paths, canaries, home, root, say)
    except Failed as exc:
        result['reasons'].append(str(exc))
    except Exception as exc:
        result['reasons'].append(f'the check could not run ({type(exc).__name__}: {str(exc)[:200]})')
    finally:
        if sys.platform == 'win32':
            from .win_sandbox import Grants
            Grants(root / 'grants').remove(os.path.realpath(base))
        shutil.rmtree(base, ignore_errors=True)
    if (check_result.program(home, entry) != program or check_result.digest(program) != before
            or check_result.identity(cfg) != identity):
        return _unstored('Claude or the bridge changed while the check ran; the result is discarded')
    # The sandbox did not fail, so the delivery service may try again by itself.
    result['sign_in'] = bool(result['reasons']) and all(NO_REQUEST in reason for reason in result['reasons'])
    result['passed'] = not result['reasons'] and result['input'] is not None and bool(fingerprints is not None)
    if result['passed']:
        evidence = hashlib.sha256(json.dumps(
            {'program': program, 'digest': before, 'version': result['claude_version'], 'identity': identity,
             'input': result['input'], 'observed': observed}, sort_keys=True).encode()).hexdigest()
        for folder, fingerprint in fingerprints.items():
            gate.record_negative_test(ROUTE, 'claude', fingerprint, evidence, cwd=folder)
    else:
        from .provenance import revoke
        revoke(root / 'provenance.db', ROUTE)
    check_result.write(root, result)
    return {**result, 'stored': True}
