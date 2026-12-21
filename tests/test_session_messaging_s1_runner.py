import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_bridge.session_messaging import launcher, runner
from agent_bridge.session_messaging.adapters import ClaudeAdapter, CodexAdapter
from agent_bridge.session_messaging.registry import SessionRecord
from agent_bridge.session_messaging.tracker import MARKER_VAR
from agent_bridge.session_messaging.usage import parse_cli_stream
from test_session_messaging_s1_lifecycle import Branches


def fixture(provider):
    return (Path(__file__).parent / 'fixtures' / 'session_messaging' / f'{provider}.jsonl').read_bytes()


class FakeChild:
    def __init__(self, stdout=b'', stderr=b''):
        self.stdout, self.stderr = stdout, stderr
        self.done = True
        self.now = 0
        self.launches = []
        self.tree = Mock()
        self.tree.find.return_value = ['synthetic-process']
        self.tree.confirm_none_survive.return_value = True

    def spawn(self, argv, env, cwd, *, stdin, stdout, stderr):
        self.launches.append((argv, env, cwd, os.read(stdin, 4096)))
        os.write(stdout, self.stdout)
        os.write(stderr, self.stderr)
        return 42

    def reap(self, pid, *, block):
        if block:
            raise AssertionError('Blocking reap')
        return (pid, 0) if self.done else (0, 0)

    def sleep(self, seconds):
        self.now += seconds

    def runner(self, root):
        return runner.ProcessRunner(self.tree, spawn=self.spawn, reap=self.reap,
                                    clock=lambda: self.now, sleep=self.sleep, wake_root=root)


@unittest.skipUnless(os.name == 'posix', 'wake launch requires POSIX')
class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def launch(self, provider, child):
        process_runner = child.runner(self.root / 'wakes')
        if provider == 'codex':
            adapter = CodexAdapter(self.root / 'branch', 'synthetic-model', runner=process_runner)
            ceiling = 'read-only'
        else:
            adapter = ClaudeAdapter(self.root / 'claude-work', runner=process_runner, real_config_verified=True)
            ceiling = 'read'
        session = SessionRecord(provider, 'synthetic-session', 1, 2, provider, str(self.root / 'project'))
        env = {'PATH': str(self.root), 'CLAUDE_CONFIG_DIR': 'ignored', 'CODEX_HOME': 'ignored',
               'CLAUDE_CODE_OAUTH_TOKEN': 'synthetic', 'OPENAI_API_KEY': 'synthetic'}
        with patch.dict(os.environ, env, clear=True):
            handle = adapter.start('synthetic-wake', session, 'Synthetic prompt', ceiling)
        return adapter, handle

    def test_start_and_wait_per_provider(self):
        for provider, reply, usages in (('codex', 'Synthetic Codex reply', [(20, 4)]),
                                        ('claude', 'Synthetic Claude reply', [(11, 3), (6, 7)])):
            with self.subTest(provider=provider):
                child = FakeChild(fixture(provider), b'Synthetic diagnostics')
                adapter, handle = self.launch(provider, child)
                self.assertEqual(stat.S_IMODE(handle.directory.stat().st_mode), 0o700)
                child.tree.bind_launch.assert_called_once_with('synthetic-wake', 42)
                argv, env, cwd, stdin = child.launches[0]
                self.assertEqual(argv[0], provider)
                self.assertEqual(stdin, b'Synthetic prompt' if provider == 'codex' else b'')
                self.assertEqual((handle.directory / 'stdin').read_bytes(), stdin)
                self.assertTrue(env.pop(MARKER_VAR))
                expected_env = {'PATH': str(self.root)}
                if provider == 'codex':
                    expected_env['CODEX_HOME'] = str(self.root / 'branch')
                else:
                    self.assertIn('--verbose', argv)
                self.assertEqual(env, expected_env)
                self.assertEqual(adapter.wait(handle, 1), ('reply_posted', reply, usages))
                self.assertFalse(handle.directory.exists())

    def test_timeout_terminates_and_confirms(self):
        child = FakeChild(fixture('codex'))
        child.done = False
        child.tree.terminate.side_effect = lambda *args: setattr(child, 'done', True)
        adapter, handle = self.launch('codex', child)
        self.assertEqual(adapter.wait(handle, 0.1), ('timed_out', None, [None]))
        child.tree.terminate.assert_called_once_with('synthetic-wake', ['synthetic-process'])
        child.tree.confirm_none_survive.assert_called_once_with('synthetic-wake')
        self.assertFalse(handle.directory.exists())

    def test_output_limit_fails_on_either_stream(self):
        for stdout, stderr in ((b'x' * 65, b''), (b'', b'x' * 65)):
            with self.subTest(stream='stdout' if stdout else 'stderr'):
                child = FakeChild(stdout, stderr)
                adapter, handle = self.launch('codex', child)
                with patch.object(runner, 'MAX_OUTPUT_BYTES', 64):
                    self.assertEqual(adapter.wait(handle, 1), ('reply_failed', None, [None]))
                child.tree.terminate.assert_called_once()
                child.tree.confirm_none_survive.assert_called_once()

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
        executable = self.root / 'codex'
        executable.write_text('synthetic executable')
        executable.chmod(0o700)
        cfg = {'enabled': True, 'state_dir': self.root / 'state',
               'wakes': {'codex': {'enabled': True, 'model': 'synthetic-model',
                                   'codex_home': str(self.root / 'branch'), 'provider_version': 'synthetic',
                                   'executable': str(executable)}}, **settings}
        process_runner = child.runner(cfg['state_dir'] / 'wakes')

        def build_tree(*args, store, **kwargs):
            store.touch(mode=0o600)
            return child.tree

        with patch('agent_bridge.session_messaging.tracker.WakeProcessTree', side_effect=build_tree), \
             patch.object(runner, 'ProcessRunner', return_value=process_runner) as runner_factory:
            broker = launcher.build_broker(cfg, 8000)
        # The launcher resolves the state dir (macOS temp dirs sit behind /var).
        runner_factory.assert_called_once_with(child.tree, wake_root=Path(os.path.realpath(cfg['state_dir'])) / 'wakes')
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
        sender = SessionRecord('claude', 'sender', 1, 2, 'fake', str(self.root), 'start')
        target = SessionRecord('codex', 'target', 3, 4, 'fake', str(self.root), 'start')
        for record in (sender, target):
            mode = record.provider, 'tui'
            registry.verified_modes[mode] = ['fake']
            self.assertTrue(registry.register(record, verified_mode=mode))
            registry.opt_in(record)
        gate = coordinator.provenance
        fingerprint = gate.fingerprint('codex_resume', 'codex', target.cwd)
        gate.record_negative_test('codex_resume', 'codex', fingerprint, 'a' * 64, cwd=target.cwd)
        coordinator.ownership = lambda record: 'closed'
        coordinator.lifecycle.branches = Branches([])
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
