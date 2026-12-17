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

    def test_claude_requires_login_copy(self):
        with self.assertRaisesRegex(RuntimeError, 'Claude wakes unavailable'):
            ClaudeAdapter('/tmp/branch').build(self.record('claude'), 'x', 'read')
        launch = ClaudeAdapter('/tmp/branch', login_copy_verified=True).build(self.record('claude'), 'x', 'read')
        self.assertIn('--fork-session', launch.argv)
        self.assertEqual(launch.argv[-2:], ('--', 'x'))
