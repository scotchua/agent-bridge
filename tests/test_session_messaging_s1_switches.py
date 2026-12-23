import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.launcher import in_allowed_folder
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

    def test_an_unset_session_follows_the_rule_and_a_shut_off_one_stays_off(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'db'
            switches = Switches(path, Audit(path), approval_verifier=lambda ref: True)
            switches.folder_rule = {'inside': True, 'outside': False}.get
            self.assertFalse(switches.is_enabled('inside'))  # the global switch is off
            switches.set_global(True, 'approved')
            self.assertTrue(switches.is_enabled('inside'))
            self.assertFalse(switches.is_enabled('outside'))
            switches.set_session('outside', True, 'approved')  # the folder list still holds
            self.assertFalse(switches.is_enabled('outside'))
            self.assertFalse(switches.is_enabled('other'))
            switches.set_session('other', True, 'approved')
            self.assertTrue(switches.is_enabled('other'))
            switches.set_session('inside', False)
            self.assertFalse(switches.is_enabled('inside'))
            switches.set_global(False)
            switches.set_global(True, 'approved')
            self.assertFalse(switches.is_enabled('inside'))

    def test_only_an_opted_in_claude_session_inside_an_allowed_folder(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            for name in ('allowed/deep', 'allowed-not', 'project/docs'):
                (root / name).mkdir(parents=True)
            (root / 'link').symlink_to(root / 'allowed-not')
            (root / 'allowed' / 'out').symlink_to(root / 'allowed-not')
            sessions = {name: SimpleNamespace(provider=provider, cwd=str(root / cwd)) for name, provider, cwd in (
                ('same', 'claude', 'allowed'), ('deep', 'claude', 'allowed/deep'), ('beside', 'claude', 'allowed-not'),
                ('above', 'claude', 'project'), ('linked-out', 'claude', 'allowed/out'), ('codex', 'codex', 'allowed'),
                ('not-opted', 'claude', 'allowed'))}
            registry = SimpleNamespace(lookup_session=sessions.get, is_opted_in=lambda name: name != 'not-opted')
            rule = in_allowed_folder(registry, [str(root / 'allowed'), str(root / 'project/docs'), str(root / 'gone')])
            self.assertEqual({name for name in (*sessions, 'unknown') if rule(name)}, {'same', 'deep'})
            self.assertEqual({name for name in (*sessions, 'unknown') if rule(name) is None}, {'codex', 'unknown'})
            self.assertFalse(in_allowed_folder(registry, [])('same'))
