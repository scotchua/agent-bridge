import gc
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from agent_bridge.session_messaging import database
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.launcher import in_allowed_folder
from agent_bridge.session_messaging.lifecycle import request_cancel, take_cancel_request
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

    @unittest.skipUnless(os.path.isdir('/dev/fd'), 'lists open files')
    def test_a_service_that_keeps_asking_does_not_keep_files_open(self):
        with tempfile.TemporaryDirectory() as d:
            audit = Audit(Path(d) / 'audit')
            switches = Switches(Path(d) / 'db', audit)
            gc.collect()
            gc.disable()  # as in a quiet service, where it hardly ever runs
            self.addCleanup(gc.enable)
            before = len(os.listdir('/dev/fd'))
            for _ in range(20):
                switches.global_enabled()
                switches.is_enabled('s')
                audit.records()
                request_cancel(Path(d) / 'cancel', 's')
                take_cancel_request(Path(d) / 'cancel', 's')
            self.assertEqual(len(os.listdir('/dev/fd')), before)

    def test_no_store_leaves_closing_to_the_garbage_collector(self):
        for path in Path(database.__file__).parent.glob('*.py'):
            self.assertNotIn('with sqlite3.connect(', path.read_text().replace('``with sqlite3', ''), path.name)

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

    def test_off_during_the_folder_rule_counts(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'db'
            switches = Switches(path, Audit(path), approval_verifier=lambda ref: True)
            for off in (lambda: switches.set_global(False), lambda: switches.set_session('s', False)):
                switches.set_global(True, 'approved')
                switches.set_session('s', True, 'approved')
                for ruling in (True, None):
                    switches.folder_rule = lambda session: ruling
                    self.assertTrue(switches.is_enabled('s'))
                switches.folder_rule = lambda session: (off(), True)[1]
                self.assertFalse(switches.is_enabled('s'))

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
            self.assertEqual({name for name in (*sessions, 'unknown') if rule(name) is True}, {'same', 'deep'})
            self.assertEqual({name for name in sessions if rule(name) == 'waiting'}, {'not-opted'})
            self.assertEqual({name for name in (*sessions, 'unknown') if rule(name) is None}, {'codex', 'unknown'})
            self.assertFalse(in_allowed_folder(registry, [])('same'))
