import unittest
from agent_bridge.session_messaging.adapters import CodexAdapter, ClaudeAdapter
from agent_bridge.session_messaging.registry import SessionRecord


class AdaptersTest(unittest.TestCase):
    def record(self, provider):
        return SessionRecord(provider, 'abc', 1, 2, 'fake', '/tmp/session')

    def test_codex_build_only(self):
        adapter = CodexAdapter('/tmp/branch', 'model')
        launch = adapter.build(self.record('codex'), 'hello', 'read-only')
        self.assertEqual(launch.cwd, '/tmp/session')
        self.assertIn('sandbox_mode="danger-full-access"', launch.argv)
        self.assertEqual(launch.stdin, 'hello')
        with self.assertRaises(RuntimeError):
            adapter.run('id', self.record('codex'), 'hello', 'read-only')

    def test_claude_requires_real_config_verified(self):
        with self.assertRaisesRegex(RuntimeError, 'real config unverified'):
            ClaudeAdapter('/tmp/wake').build(self.record('claude'), 'x', 'read')
        adapter = ClaudeAdapter('/tmp/wake', real_config_verified=True)
        launch = adapter.build(self.record('claude'), 'x', 'read')
        self.assertEqual(launch.argv[:2], ('claude', '-p'))
        self.assertFalse({'--resume', '--continue', '--session-id', '--fork-session', 'abc'}.intersection(launch.argv))
        self.assertEqual(launch.stdin, 'x')
        # Real config: no config-dir override, no copied login.
        self.assertNotIn('CLAUDE_CONFIG_DIR', launch.env)
        # Runs from the wake-owned dir; original tree only via --add-dir.
        self.assertEqual(launch.cwd, '/tmp/wake')
        i = launch.argv.index('--add-dir')
        self.assertEqual(launch.argv[i + 1], '/tmp/session')
        with self.assertRaisesRegex(RuntimeError, 'launch not verified'):
            adapter.run('id', self.record('claude'), 'x', 'read')

    def test_claude_credential_read_deny_list(self):
        from agent_bridge.session_messaging.adapters import CLAUDE_CREDENTIAL_READ_DENY
        self.assertIn('~/.claude/.credentials.json', CLAUDE_CREDENTIAL_READ_DENY)
