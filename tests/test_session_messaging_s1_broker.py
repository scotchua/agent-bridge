import tempfile
import unittest
from pathlib import Path
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.registry import Registry
from agent_bridge.session_messaging.broker import IdentityBroker, Process, Provider


class FakeTable:
    def __init__(self):
        self.rows = {1: Process(1, 0, 'a', '/provider', ('provider',)), 2: Process(2, 1, 'b', '/hook', ('hook',)), 3: Process(3, 1, 'c', '/tool', ('tool',))}
    def get(self, pid):
        return self.rows.get(pid)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.table = FakeTable()
        self.audit = Audit(Path(self.tmp.name) / 'audit')
        self.registry = Registry(Path(self.tmp.name) / 'registry', self.audit, process_info=lambda pid: self.table.get(pid).start if self.table.get(pid) else None, providers={'third': ('read', {'read'})})
        self.provider = Provider(lambda p: p == '/provider', lambda s: s in ('one', 'two'), lambda p, ancestors: ('tui',))
        self.broker = IdentityBroker(self.registry, {'third': self.provider}, {('third', 'tui'): ['/provider']}, self.table)

    def test_first_wins_and_body_identity(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.assertFalse(self.broker.start_hook(3, 'two'))
        self.assertEqual(self.audit.records()[-1]['reason'], 'suspected_forgery')
        self.assertEqual(self.broker.dispatch(3, {'action': 'identity', 'session_id': 'two'})['session_id'], 'one')
        self.assertTrue(self.broker.dispatch(3, {'action': 'register', 'session_id': 'two', 'label': 'safe', 'ceiling_request': 'write'})['ok'])
        self.assertEqual(self.registry.settings('one')['ceiling'], 'read')

    def test_reuse_and_no_ancestor(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.table.rows[1] = Process(1, 0, 'new', '/provider', ('provider',))
        self.assertIsNone(self.broker.identity(3))
        self.assertIsNone(self.broker.identity(999))

    def test_nested(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.table.rows[4] = Process(4, 3, 'd', '/provider', ('provider',))
        self.table.rows[5] = Process(5, 4, 'e', '/hook', ('hook',))
        self.assertTrue(self.broker.start_hook(5, 'two'))
        self.assertEqual(self.broker.identity(5).session_id, 'two')

    def test_unverified_unknown_and_ambiguous(self):
        self.broker.verified = {}
        self.assertFalse(self.broker.start_hook(2, 'one'))
        self.broker.verified = {('third', 'tui'): ['/provider']}
        self.assertFalse(self.broker.start_hook(2, 'missing'))
        self.broker.providers['third'] = Provider(self.provider.matches, self.provider.store, lambda p, a: ('tui', 'resume'))
        self.assertFalse(self.broker.start_hook(2, 'one'))
        self.assertEqual(self.audit.records()[-1]['reason'], 'unverified_launch_mode')
        self.broker.providers['third'] = Provider(self.provider.matches, self.provider.store, lambda p, a: ('resume',))
        self.assertFalse(self.broker.start_hook(2, 'one'))
