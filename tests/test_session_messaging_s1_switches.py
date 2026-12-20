import tempfile
import unittest
from pathlib import Path
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.switches import Switches


class SwitchTests(unittest.TestCase):
    def test_approval_persistence_and_audit(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'db'
            audit = Audit(path)
            switches = Switches(path, audit, approval_verifier=lambda ref: ref == 'approved')
            self.assertFalse(switches.is_enabled('s'))
            with self.assertRaises(ValueError): switches.set_global(True, 'bad')
            with self.assertRaises(ValueError): switches.set_session('s', True)
            switches.set_session('s', True, 'approved')
            self.assertFalse(switches.is_enabled('s'))
            switches.set_global(True, 'approved')
            self.assertTrue(Switches(path, audit).is_enabled('s'))
            switches.set_session('s', False)
            self.assertFalse(switches.is_enabled('s'))
            switches.set_global(False)
            self.assertEqual([r['reason'] for r in audit.records()], ['on', 'on', 'off', 'off'])
            with self.assertRaises(ValueError): Switches(path, audit).set_global(True, 'approved')
