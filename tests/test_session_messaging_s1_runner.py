from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent_bridge.session_messaging import launcher, profile, runner
from agent_bridge.session_messaging.adapters import ClaudeAdapter, CodexAdapter
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.branches import WakeBranchStore
from agent_bridge.session_messaging.egress import ProxyEndpoint
from agent_bridge.session_messaging.registry import SessionRecord
from agent_bridge.session_messaging.spawn import NotStarted
from agent_bridge.session_messaging.tracker import MARKER_VAR
from agent_bridge.session_messaging.usage import parse_cli_stream
from agent_bridge.session_messaging.wake_hooks import install
from mac_wakes import as_mac

ProcessRunner = runner.ProcessRunner


def fixture(provider):
    return (Path(__file__).parent / 'fixtures' / 'session_messaging' / f'{provider}.jsonl').read_bytes()


class FakeChild:
    def __init__(self, stdout=b'', stderr=b''):
        self.stdout, self.stderr = stdout, stderr
        self.done = True
        self.now = 0
        self.launches = []
        self.tool_decision = 'allow'
        self.tree = Mock()
        self.tree.find.return_value = ['synthetic-process']
        self.tree.confirm_none_survive.return_value = True
        self.audit = Mock()
        self.kill = Mock()  # the child pid is made up: never signal it

    def spawn(self, argv, env, cwd, *, stdin, stdout, stderr):
        self.launches.append((argv, env, cwd, b''))
        self.stdin = os.dup(stdin)
        os.set_blocking(self.stdin, False)
        os.write(stdout, self.stdout)
        os.write(stderr, self.stderr)
        return 42

    def read_input(self):
        """Take what the runner has sent so far; None until it closes the pipe."""
        try:
            while chunk := os.read(self.stdin, 65536):
                *launch, received = self.launches[-1]
                self.launches[-1] = (*launch, received + chunk)
        except BlockingIOError:
            return None
        os.close(self.stdin)
        self.stdin = None
        return self.launches[-1][3]

    def reap(self, pid, *, block):
        if self.stdin is not None:
            self.read_input()
        if block and not self.kill.called:
            raise AssertionError('Blocking reap')
        return (pid, 0) if self.done else (0, 0)

    def sleep(self, seconds):
        self.now += seconds

    def runner(self, **kwargs):
        @contextmanager
        def hooks(launch, directory, reports):
            if launch.provider == 'claude' and self.tool_decision:
                for hook in ('delegation_gate', 'approval_receipt'):
                    reports.dispatch(42, os.geteuid(), {'hook': hook, 'call': 'synthetic-tool',
                                                        'tool': 'Read', 'decision': self.tool_decision})
            path = directory / 'hook.sock'
            yield path, install(launch.provider, directory / 'branch', path, launch.shared)

        @contextmanager
        def egress(provider, wake, directory):
            yield ProxyEndpoint(12345, directory / 'public.pem', token='synthetic-token')

        return ProcessRunner(self.tree, spawn=self.spawn, reap=self.reap, clock=lambda: self.now,
                             sleep=self.sleep, kill=self.kill,
                             **{'audit': self.audit, **kwargs, 'egress': egress, 'hooks': hooks,
                                                  'filter_accounts_usage': False})


@unittest.skipUnless(os.name == 'posix', 'wake launch requires POSIX')
class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        (self.home / '.claude').mkdir(mode=0o700)
        (self.home / '.claude.json').touch(mode=0o600)
        self.project = self.root / 'project'
        self.project.mkdir()
        self.executables = {}
        for provider in ('codex', 'claude'):
            executable = self.root / provider
            executable.write_text('synthetic executable')
            executable.chmod(0o700)
            self.executables[provider] = str(executable)
        codex = self.root / 'rollout-2026-01-02T03-04-05-synthetic-session.jsonl'
        codex.touch(mode=0o600)
        codex.write_text('{"synthetic":true}\n')
        self.transcripts = {'codex': {'synthetic-session': str(codex), 'target': str(
            self.root / 'rollout-2026-01-02T03-04-05-target.jsonl')}}
        target = Path(self.transcripts['codex']['target'])
        target.touch(mode=0o600)
        target.write_bytes(codex.read_bytes())
        sandbox = patch.multiple(profile, sys=SimpleNamespace(platform='darwin'),
                                 SANDBOX_EXEC=self.executables['codex'])
        sandbox.start()
        self.addCleanup(sandbox.stop)
        as_mac(self)

    def launch(self, provider, child, prompt='Synthetic prompt'):
        state = self.root / 'state'
        state.mkdir(exist_ok=True)
        branches = WakeBranchStore(state / 'wakes')
        branches.create('synthetic-wake')
        self.addCleanup(branches.delete, 'synthetic-wake')
        process_runner = child.runner(branches=branches, home=self.home, transcripts=self.transcripts,
                                      executables=self.executables, private=getattr(self, 'private', ()))
        if provider == 'codex':
            adapter = CodexAdapter(self.root / 'branch', 'synthetic-model', runner=process_runner)
            ceiling = 'read-only'
        else:
            adapter = ClaudeAdapter(self.root / 'claude-work', runner=process_runner, real_config_verified=True)
            ceiling = 'read'
        session = SessionRecord(provider, 'synthetic-session', 1, 2, self.executables[provider], str(self.project))
        env = {'PATH': str(self.root), 'CLAUDE_CONFIG_DIR': 'ignored', 'CODEX_HOME': 'ignored',
               'CLAUDE_CODE_OAUTH_TOKEN': 'synthetic', 'OPENAI_API_KEY': 'synthetic'}
        with patch.dict(os.environ, env, clear=True):
            handle = adapter.start('synthetic-wake', session, prompt, ceiling)
        self.addCleanup(handle.resources.close)
        return adapter, handle

    def test_start_and_wait_per_provider(self):
        for provider, reply, usages in (('codex', 'Synthetic Codex reply', [(20, 4)]),
                                        ('claude', 'Synthetic Claude reply', [(11, 3), (6, 7)])):
            with self.subTest(provider=provider):
                child = FakeChild(fixture(provider), b'Synthetic diagnostics')
                adapter, handle = self.launch(provider, child)
                self.assertEqual(stat.S_IMODE(handle.directory.stat().st_mode), 0o700)
                child.tree.bind_launch.assert_called_once_with('synthetic-wake', 42)
                # Nothing is sent until the launch is recorded and wait() runs.
                self.assertIsNone(child.read_input())
                self.assertEqual(child.launches[0][3], b'')
                self.assertEqual(adapter.wait(handle, 1), ('reply_posted', reply, usages))
                argv, env, cwd, stdin = child.launches[0]
                self.assertEqual(argv[:2], (profile.SANDBOX_EXEC, '-p'))
                self.assertEqual(argv[3], self.executables[provider])
                self.assertIn('(deny network*)', argv[2])
                self.assertTrue(env.pop(MARKER_VAR))
                self.assertEqual(env['PATH'], str(self.root) if provider == 'codex'
                                 else '/usr/bin:/bin:/usr/sbin:/sbin')
                self.assertEqual(env['HOME'], str(self.home))
                self.assertEqual(env['HTTPS_PROXY'], 'http://wake:synthetic-token@127.0.0.1:12345')
                self.assertEqual(env['TMPDIR'], str(handle.directory.parent / 'tmp'))
                self.assertNotIn('CLAUDE_CONFIG_DIR', env)
                self.assertNotIn('OPENAI_API_KEY', env)
                if provider == 'codex':
                    self.assertEqual(stdin, b'Synthetic prompt')
                    self.assertNotIn('(allow mach-lookup', argv[2])
                    self.assertEqual(env['CODEX_HOME'], str(handle.directory.parent / 'branch'))
                    self.assertEqual(cwd, str(self.project))
                    self.assertEqual(len(list(Path(env['CODEX_HOME']).glob('sessions/*/*/*/*.jsonl'))), 1)
                else:
                    self.assertTrue(stdin.endswith(b'\n\nSynthetic prompt'))
                    self.assertEqual(env['CLAUDE_CODE_DISABLE_ATTACHMENTS'], '1')
                    lines = argv[2].splitlines()
                    deny_reads = next(line for line in lines if line.startswith('(deny file-read* '))
                    config = str(self.home / '.claude.json')
                    self.assertIn(f'(subpath "{config}")', deny_reads)
                    self.assertFalse([line for line in lines if line.startswith('(allow') and config in line])
                    self.assertFalse([line for line in lines if line.startswith('(allow file-read* ')
                                      and f'"{self.project}"' in line])
                    self.assertIn(f'(subpath "{self.home / ".claude"}")', deny_reads)
                    self.assertIn(f'(subpath "{self.home / "Library/Keychains"}")', deny_reads)
                    self.assertNotIn('CODEX_HOME', env)
                    self.assertEqual(cwd, str(handle.directory.parent / 'branch'))
                    self.assertEqual(list(Path(cwd).glob('**/*.jsonl')), [])
                    self.assertIn('--verbose', argv)
                    self.assertEqual(argv[4:6], ('--settings', str(Path(cwd) / 'settings.json')))
                adapter.runner.branches.delete(handle.wake_id)
                self.assertFalse(handle.directory.exists())

    def test_a_wake_never_runs_for_the_desktop_apps_own_folders(self):
        # A folder may have been shared before setup refused these.
        for name in ('Claude-Data', 'Claude', 'Packages', 'Microsoft'):
            with self.subTest(name):
                self.project = self.home / 'AppData' / 'Local' / name / 'work'
                self.project.mkdir(parents=True)
                child = FakeChild(fixture('claude'))
                with self.assertRaisesRegex(ValueError, 'overlaps protected state'):
                    self.launch('claude', child)
                self.assertEqual(child.launches, [])
                WakeBranchStore(self.root / 'state' / 'wakes').delete('synthetic-wake')

    def test_a_wake_never_runs_where_the_bridge_keeps_its_own(self):
        # The checkout may have moved into a folder that was shared before.
        from agent_bridge.session_messaging.profile import private_paths
        own = self.project / 'agent-bridge'
        for name in ('config', 'state', 'socket'):
            with self.subTest(name):
                (own / name).mkdir(parents=True, exist_ok=True)
                places = {key: self.root / 'elsewhere' / key for key in ('repo', 'state', 'socket')}
                places.update({'config': {'repo': own}, 'state': {'state': own / 'state'},
                               'socket': {'socket': own / 'socket' / 'broker.sock'}}[name])
                self.private = private_paths(self.home, **places)
                child = FakeChild(fixture('claude'))
                with self.assertRaisesRegex(ValueError, 'overlaps protected state'):
                    self.launch('claude', child)
                self.assertEqual(child.launches, [])
                WakeBranchStore(self.root / 'state' / 'wakes').delete('synthetic-wake')

    def test_a_private_folder_is_known_by_any_of_its_names(self):
        own = self.project / 'agent-bridge' / 'config'
        own.mkdir(parents=True)
        named = [Path(str(self.project).upper()) / 'agent-bridge' / 'config']
        link = self.root / 'link'
        link.symlink_to(own)
        named.append(link)
        for private in named:
            if not private.exists():
                continue  # this disk tells capitals apart
            with self.subTest(str(private)):
                self.private = (private,)
                child = FakeChild(fixture('claude'))
                with self.assertRaisesRegex(ValueError, 'overlaps protected state'):
                    self.launch('claude', child)
                self.assertEqual(child.launches, [])
                WakeBranchStore(self.root / 'state' / 'wakes').delete('synthetic-wake')

    def test_a_prompt_larger_than_the_pipe_arrives_whole(self):
        child = FakeChild(fixture('codex'))
        adapter, handle = self.launch('codex', child, prompt='x' * 1_000_000)
        child.done = False
        reap = child.reap

        def finish(pid, *, block):
            reap(pid, block=block)
            child.done = child.stdin is None
            return reap(pid, block=block)

        adapter.runner.reap = finish
        self.assertEqual(adapter.wait(handle, 60)[0], 'reply_posted')
        self.assertEqual(len(child.launches[0][3]), 1_000_000)

    def test_unbound_child_is_killed_and_reaped(self):
        child = FakeChild(fixture('codex'))
        child.tree.bind_launch.side_effect = RuntimeError('synthetic bind failure')
        with self.assertRaisesRegex(RuntimeError, 'synthetic bind failure'):
            self.launch('codex', child)
        child.kill.assert_called_once_with(42, signal.SIGKILL)

    def test_abandoned_child_is_killed_and_reaped_without_its_input(self):
        child = FakeChild(fixture('codex'))
        adapter, handle = self.launch('codex', child)
        child.reap = Mock(return_value=(42, 9))
        adapter.runner.reap = child.reap
        child.kill.side_effect = lambda *args: self.assertFalse(handle.stdin.closed)
        adapter.runner.abandon(handle)
        child.kill.assert_called_once_with(42, signal.SIGKILL)
        child.reap.assert_called_once_with(42, block=True)
        self.assertTrue(handle.stdin.closed)
        self.assertEqual(child.read_input() or child.launches[0][3], b'')

    def test_timeout_terminates_and_confirms(self):
        child = FakeChild(fixture('codex'))
        child.done = False
        child.tree.terminate.side_effect = lambda *args: setattr(child, 'done', True)
        adapter, handle = self.launch('codex', child)
        self.assertEqual(adapter.wait(handle, 0.1), ('timed_out', None, [None]))
        child.tree.terminate.assert_called_once_with('synthetic-wake', ['synthetic-process'])
        child.tree.confirm_none_survive.assert_called_once_with('synthetic-wake')
        adapter.runner.branches.delete(handle.wake_id)
        self.assertFalse(handle.directory.exists())

    def test_tool_result_without_reports_stops_before_provider_exits(self):
        child = FakeChild(fixture('claude'))
        child.tool_decision = None
        child.done = False
        adapter, handle = self.launch('claude', child)
        self.assertEqual(adapter.wait(handle, 1), ('reply_failed', None, [None]))
        self.assertEqual(child.now, 0)
        child.tree.terminate.assert_called_once()
        child.tree.confirm_none_survive.assert_called_once()
        self.assertEqual(child.audit.append.call_args.args[::2], ('wake_failure', 'hook_report_missing'))

    def test_denied_read_stops_the_wake_and_records_its_own_outcome(self):
        child = FakeChild(fixture('claude'))
        child.tool_decision = 'deny'
        child.done = False
        child.audit = Audit(self.root / 'audit.db')
        adapter, handle = self.launch('claude', child)
        self.assertEqual(adapter.wait(handle, 1), ('tool_denied', None, [None]))
        self.assertEqual(child.now, 0)
        child.tree.terminate.assert_called_once()
        child.tree.confirm_none_survive.assert_called_once()
        self.assertEqual([(record['event'], record['reason']) for record in child.audit.records()],
                         [('wake_failure', 'tool_denied')])

    def test_a_tool_call_without_a_result_withholds_the_reply(self):
        lines = fixture('claude').splitlines(keepends=True)
        without_result = b''.join(line for line in lines if b'tool_result' not in line)
        without_call = b''.join(line for line in lines if b'synthetic-tool' not in line)
        for stdout, decision, outcome, reason in (
                (without_result, 'deny', 'tool_denied', 'tool_denied'),
                (without_result, 'allow', 'reply_failed', 'hook_report_missing'),
                (without_result, None, 'reply_failed', 'hook_report_missing'),
                (without_call, 'deny', 'tool_denied', 'tool_denied'),
                (without_call, 'allow', 'reply_failed', 'hook_report_missing'),
                (without_call, None, 'reply_posted', None)):
            with self.subTest(call=stdout is without_result, decision=decision):
                child = FakeChild(stdout)
                child.tool_decision = decision
                adapter, handle = self.launch('claude', child)
                self.assertEqual(adapter.wait(handle, 1)[0], outcome)
                if reason is None:
                    child.audit.append.assert_not_called()
                else:
                    self.assertEqual(child.audit.append.call_args.args[::2], ('wake_failure', reason))
                adapter.runner.branches.delete(handle.wake_id)

    def test_failed_proxy_stops_a_running_wake(self):
        child = FakeChild(fixture('codex'))
        child.done = False
        adapter, handle = self.launch('codex', child)
        handle.proxy.failed.set()
        self.assertEqual(adapter.wait(handle, 1), ('reply_failed', None, [None]))
        child.tree.terminate.assert_called_once()
        self.assertEqual(child.audit.append.call_args.args[::2], ('wake_failure', 'safety_unavailable'))

    def test_output_limit_fails_on_either_stream(self):
        for stdout, stderr in ((b'x' * 65, b''), (b'', b'x' * 65)):
            with self.subTest(stream='stdout' if stdout else 'stderr'):
                child = FakeChild(stdout, stderr)
                adapter, handle = self.launch('codex', child)
                with patch.object(runner, 'MAX_OUTPUT_BYTES', 64):
                    self.assertEqual(adapter.wait(handle, 1), ('reply_failed', None, [None]))
                child.tree.terminate.assert_called_once()
                child.tree.confirm_none_survive.assert_called_once()
                adapter.runner.branches.delete(handle.wake_id)

    def test_malformed_or_unknown_stream_discards_reply_and_usage(self):
        for provider, body in (('unknown', fixture('claude')), ('codex', fixture('codex') + b'{bad'),
                               ('claude', fixture('claude').rsplit(b'\n', 2)[0]),
                               ('codex', fixture('codex') + b'{"type":"turn.started"}\n')):
            with self.subTest(provider=provider, body=body):
                self.assertEqual(parse_cli_stream(provider, body), (None, [None]))

    def test_claude_missing_call_is_not_hidden_by_aggregate(self):
        events = [json.loads(line) for line in fixture('claude').splitlines()]
        repeated = events[1]
        del events[3]['message']['usage']
        body = '\n'.join(map(json.dumps, [*events[:2], repeated, *events[2:]])).encode()
        self.assertEqual(parse_cli_stream('claude', body), ('Synthetic Claude reply', [(11, 3), None]))

    def coordinator(self, child, **settings):
        cfg = {'enabled': True, 'state_dir': self.root / 'state',
               'wakes': {'codex': {'enabled': True, 'model': 'synthetic-model',
                                   'provider_version': 'synthetic', 'transcripts': self.transcripts['codex'],
                                   'executable': self.executables['codex']}}, **settings}

        def build_tree(*args, store, **kwargs):
            store.touch(mode=0o600)
            return child.tree

        with patch('agent_bridge.session_messaging.tracker.WakeProcessTree', side_effect=build_tree), \
             patch('agent_bridge.session_messaging.wake_hooks.require_hook_trust'), \
             patch.object(runner, 'ProcessRunner', side_effect=lambda tree, **kwargs: child.runner(
                 **{**kwargs, 'home': self.home})) as runner_factory:
            broker = launcher.build_broker(cfg, 8000)
        self.assertEqual(runner_factory.call_args.kwargs['branches'].root, cfg['state_dir'] / 'wakes')
        coordinator = broker.wake_coordinator
        self.addCleanup(coordinator.lifecycle.close)
        self.assertIsInstance(coordinator.adapter.adapters['codex'], CodexAdapter)
        self.assertIs(coordinator.adapter.runner.tree, child.tree)
        return coordinator

    def enable_synthetic_delivery(self, coordinator):
        env = patch.dict(os.environ, {'PATH': str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        registry = coordinator.registry
        registry.process_info = lambda pid: 'start'
        sender = SessionRecord('claude', 'sender', 1, 2, 'fake', str(self.project), 'start')
        target = SessionRecord('codex', 'target', 3, 4, self.executables['codex'], str(self.project), 'start')
        for record in (sender, target):
            mode = record.provider, 'tui'
            registry.verified_modes[mode] = [record.launch_path]
            self.assertTrue(registry.register(record, verified_mode=mode))
            registry.opt_in(record)
        gate = coordinator.provenance
        fingerprint = gate.fingerprint('codex_resume', 'codex', target.cwd)
        gate.record_negative_test('codex_resume', 'codex', fingerprint, 'a' * 64, cwd=target.cwd)
        coordinator.ownership = lambda record: 'closed'
        coordinator.adapter.input_parts = ('', '', '', '')
        coordinator.input_config = {'codex': {'tokenizer_byte_level': True, 'framing_allowance': 0}}
        coordinator.switches.approval_verifier = lambda reference: reference == 'synthetic-operator'
        coordinator.switches.set_global(True, 'synthetic-operator')
        coordinator.switches.set_session('target', True, 'synthetic-operator')

        def send(thread):
            message = coordinator.messages.submit(sender, 'target', 'Synthetic request', 'internal',
                                                  {'kind': 'message'}, thread=thread, kind='request')
            return coordinator.deliver(message, 'target')
        return send

    def test_launcher_default_off_and_configured_caps(self):
        broker = launcher.build_broker({'enabled': True, 'state_dir': self.root / 'default'}, 8000)
        self.assertIsNone(broker.wake_coordinator)
        self.assertFalse((self.root / 'default' / 'lifecycle.db').exists())
        coordinator = self.coordinator(FakeChild(), usage_cap=25, input_cap=50)
        self.assertEqual((coordinator.ledger.cap_tokens, coordinator.ledger.input_cap), (25, 50))
        self.assertFalse(coordinator.switches.global_enabled())
        self.assertFalse(coordinator.provenance.route_enabled('codex_resume', 'codex', self.root))

    def test_preflight_failures_do_not_spawn_or_hold_a_branch(self):
        child = FakeChild()
        coordinator = self.coordinator(child)
        pump = self.enable_synthetic_delivery(coordinator)
        process_runner = coordinator.adapter.runner
        for index, (owner, name) in enumerate(((process_runner, 'hooks'), (process_runner, 'egress'),
                                                (runner, 'sandbox_command'))):
            with self.subTest(name=name), patch.object(owner, name, side_effect=RuntimeError('unavailable')):
                result = pump(f'thread-{index}')
                self.assertEqual(result.outcome, 'refused')
                self.assertTrue(result.released)
                self.assertTrue(coordinator.lifecycle.branches.verify_gone(result.wake_id))
                self.assertFalse(coordinator.ledger.has_calls(result.wake_id))
        self.assertEqual(child.launches, [])
        self.assertEqual(coordinator.lifecycle.active_wakes(), [])

    def test_missing_usage_disables_wake_until_operator_enables_it(self):
        missing = fixture('codex').splitlines()[:-1] + [b'{"type":"turn.completed"}']
        child = FakeChild(b'\n'.join(missing))
        coordinator = self.coordinator(child)
        self.assertEqual((coordinator.ledger.cap_tokens, coordinator.ledger.input_cap), (300000, 150000))
        send = self.enable_synthetic_delivery(coordinator)
        first = send('first')
        self.assertEqual(first.outcome, 'reply_posted')
        with sqlite3.connect(coordinator.ledger.path) as db:
            self.assertEqual(db.execute('SELECT missing FROM usage_calls WHERE wake=?', (first.wake_id,)).fetchall(), [(1,)])
        self.assertEqual(coordinator.ledger.shutoff_reason('target'), 'usage_missing')
        self.assertFalse(coordinator.switches.is_enabled('target'))
        self.assertEqual(send('second').outcome, 'refused')
        self.assertEqual(len(child.launches), 1)
        with self.assertRaises(ValueError):
            coordinator.switches.set_session('target', True)
        coordinator.switches.set_session('target', True, 'synthetic-operator')
        child.stdout = fixture('codex')
        self.assertEqual(send('third').outcome, 'reply_posted')
        self.assertEqual(len(child.launches), 2)

    def test_reported_usage_over_cap_disables_wake_and_audits(self):
        coordinator = self.coordinator(FakeChild(fixture('codex')), usage_cap=23)
        send = self.enable_synthetic_delivery(coordinator)
        result = send('first')
        self.assertEqual(result.outcome, 'reply_posted')
        self.assertEqual(coordinator.ledger.total(result.wake_id), 24)
        self.assertEqual(coordinator.ledger.shutoff_reason('target'), 'usage_cap')
        self.assertFalse(coordinator.switches.is_enabled('target'))
        self.assertTrue(any(row['reason'] == 'usage_cap' for row in coordinator.audit.records()))
