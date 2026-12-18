import tempfile
import unittest
from pathlib import Path
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.registry import Registry, SessionRecord


class RegistryTests(unittest.TestCase):
    def test_session_id_safe_pattern(self):
        with tempfile.TemporaryDirectory() as d:
            r = Registry(Path(d)/'db', Audit(Path(d)/'audit'), ['/verified'])
            r.verified_modes = {(name, 'tui'): ['/verified', '/v', 'test'] for name in ('claude', 'codex')}
            for session_id in ('', '../escape', 'a/b', 'hello world', 'é', 'a\n', 'x' * 129):
                with self.subTest(session_id=session_id):
                    self.assertFalse(r.register(SessionRecord('codex', session_id, 10, 11, '/verified', '/work', 'start'), verified_mode=('codex', 'tui')))
            for pid, session_id in enumerate(('a', 'AZaz09_-', 'x' * 128), 20):
                with self.subTest(session_id=session_id):
                    self.assertTrue(r.register(SessionRecord('codex', session_id, pid, 11, '/verified', '/work', 'start'), verified_mode=('codex', 'tui')))

    def test_registration_and_settings(self):
        with tempfile.TemporaryDirectory() as d:
            a = Audit(Path(d)/'audit')
            r = Registry(Path(d)/'db', a)
            r.verified_modes = {(name, 'tui'): ['/verified', '/v', 'test'] for name in ('claude', 'codex')}
            record = SessionRecord('codex', 'one', 10, 11, '/verified', '/work', 'start')
            self.assertFalse(r.register(record))
            self.assertEqual(a.records()[-1]['reason'], 'unverified_launch_mode')
            r = Registry(Path(d)/'db', a, ['/verified'], process_info=lambda pid: 'start', approval_verifier=lambda ref: ref == 'approval')
            r.verified_modes = {(name, 'tui'): ['/verified', '/v', 'test'] for name in ('claude', 'codex')}
            self.assertTrue(r.register(record, verified_mode=(record.provider, 'tui')))
            self.assertFalse(r.register(record, verified_mode=(record.provider, 'tui')))
            self.assertFalse(r.register(SessionRecord('claude', 'two', 10, 12, '/verified', '/work', 'start'), verified_mode=('claude', 'tui')))
            self.assertEqual(r.lookup_caller(10), record)
            r.process_info = lambda pid: 'reused'
            self.assertIsNone(r.lookup_caller(10))
            r.process_info = lambda pid: 'start'
            r.approval_verifier = lambda ref: False
            with self.assertRaises(ValueError):
                r.operator_settings('one', approval_reference='forged', ceiling='workspace-write')
            r.approval_verifier = lambda ref: ref == 'approval'
            self.assertIsNone(r.lookup_caller(11))
            self.assertFalse(r.settings('one')['act'])
            with self.assertRaises(ValueError):
                r.operator_settings('one', approval_reference='', ceiling='workspace-write')
            r.operator_settings('one', approval_reference='approval', ceiling='workspace-write', act=True)
            self.assertTrue(r.settings('one')['act'])
