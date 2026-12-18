import unittest
from agent_bridge.session_messaging.screen import screen


class ScreenExamples(unittest.TestCase):
    def test_realistic_messages(self):
        examples = ['Please inspect src/agent_bridge/chat/storage.py for the transaction.',
                    'Review: this lock may be released before the worker exits.',
                    'Fix message expiry and preserve audit metadata']
        results = [screen(x, 'internal', {}).accepted for x in examples]
        for example, accepted in zip(examples, results):
            with self.subTest(example=example):
                self.assertTrue(accepted)

class EntropyRegressionTests(unittest.TestCase):
    def test_paths_and_tokens(self):
        from agent_bridge.session_messaging.secrets import contains_secret
        for value in ('src/agent_bridge/session_messaging/registry',
                      'claude-codex-messaging-2026-12/task',
                      'src/agent_bridge/session_messaging/registry/longer/path/to/file.py'):
            self.assertFalse(contains_secret(value), value)
        for value in ('Z1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0',
                      '0123456789abcdef'*4, 'AKIAIOSFODNN7EXAMPLE'):
            self.assertTrue(contains_secret(value), value)
