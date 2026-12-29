import copy
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_easy_setup import Computer
else:
    from test_easy_setup import Computer
from agent_bridge import broker, config, easy_setup, health, preflight
from agent_bridge.chat.adapters import DeskAdapter
from agent_bridge.errors import BrokerError

SIGNED_IN = {'state': 'signed_in'}


class DeskAdapterTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ('AGENT_BRIDGE_CONFIG', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME'):
            os.environ.pop(name, None)
        self.computer = Computer(self)
        self.adapter = DeskAdapter('codex')

    def report(self, preflight_state='ok', auth='signed_in'):
        return patch.object(health, 'inspect_peer', return_value={
            'preflight': preflight_state, 'auth': {'state': auth}})

    def state(self):
        return self.adapter.status()['state']

    def with_codex(self, **changes):
        raw = copy.deepcopy(config.load().raw)
        raw['peers']['codex'].update(changes)
        return patch.object(config, 'load', return_value=config.Config(raw, 'made-up'))

    def test_only_the_bridges_own_checks_decide(self):
        self.computer.go()
        with self.report():
            self.assertEqual(self.state(), 'ready')
            with self.with_codex(allowed_source_classifications=['public']):
                self.assertEqual(self.state(), 'not_allowed')
            with self.with_codex(executable=None):
                self.assertEqual(self.state(), 'not_set_up')
        with self.report(auth='not_signed_in'):
            self.assertEqual(self.state(), 'signed_out')
        with self.report('failed'):
            self.assertEqual(self.state(), 'failed')
        with self.report('preflight_version_mismatch'):
            self.assertEqual(self.state(), 'updated')

    def test_a_computer_that_was_never_set_up_is_not_ready(self):
        with self.report():
            self.assertEqual(self.state(), 'not_set_up')

    def test_no_live_check_result_or_saved_version_is_needed(self):
        self.computer.go()
        results = list(Path(self.computer.home, '.agent-bridge', 'canary-results').glob('*.json'))
        self.assertTrue(results)
        for result in results:
            result.unlink()
        with self.report():
            self.assertEqual(self.state(), 'ready')
            with self.with_codex(allowed_versions=[], follow_updates=False):
                self.assertEqual(self.state(), 'ready')

    def test_updating_a_tool_never_stops_the_desk_or_the_bridge(self):
        self.computer.go()
        running = patch.object(preflight, 'resolve_executable', return_value=sys.executable)
        for version in ('1.0', '2.0', '3.0 (another name)'):
            with self.subTest(version=version), running, \
                 patch.object(preflight, 'observed_version', return_value=version), \
                 patch.object(preflight, 'assert_peer_home_has_no_config'), \
                 patch.object(health, 'auth_status', return_value=SIGNED_IN), \
                 patch.object(broker, 'start', return_value={'ok': True, 'job_id': 'job'}) as start:
                for tool in ('claude', 'codex'):
                    self.assertEqual(preflight.check_peer(config.load(), tool)['observed_version'], version)
                    self.assertEqual(DeskAdapter(tool).status()['state'], 'ready')
                    DeskAdapter(tool).ask('Hello')
                self.assertEqual(start.call_count, 2)

    def test_opening_setup_once_frees_a_bridge_set_up_before(self):
        self.computer.go()
        saved = self.computer.settings()
        for tool in ('claude', 'codex'):
            del saved['peers'][tool]['follow_updates']
        Path(self.computer.local).write_text(json.dumps(saved))
        record = easy_setup.load_record(self.computer.home)
        easy_setup.save_record(self.computer.home, {**record, 'settings': [easy_setup.settings_now()]})
        self.computer.version = '2.0'
        with patch.object(preflight, 'resolve_executable', return_value=sys.executable), \
             patch.object(preflight, 'observed_version', return_value='2.0'):
            with self.assertRaises(BrokerError):
                preflight.check_peer(config.load(), 'codex')
            self.assertIn('Done.', self.computer.go())
        with patch.object(preflight, 'resolve_executable', return_value=sys.executable), \
             patch.object(preflight, 'observed_version', return_value='3.0'):
            for tool in ('claude', 'codex'):
                preflight.check_peer(config.load(), tool)

    def test_a_manual_pin_still_holds(self):
        self.computer.go()
        with self.with_codex(follow_updates=False), \
             patch.object(preflight, 'resolve_executable', return_value=sys.executable), \
             patch.object(preflight, 'observed_version', return_value='2.0'), \
             self.assertRaises(BrokerError):
            preflight.check_peer(config.load(), 'codex')

    def test_ask_sends_what_the_bridge_needs(self):
        self.computer.go()
        active = config.load()
        with self.report(), patch.object(broker, 'start', return_value={'ok': True, 'job_id': 'job'}) as start, \
             patch.object(active, 'local_first_enabled', return_value=True), \
             patch.object(active, 'local_first_min_bytes', return_value=4), \
             patch.object(config, 'load', return_value=active):
            self.adapter.ask('\u00e9\u00e9')
        start.assert_called_once_with(active, 'claude', {
            'prompt': '\u00e9\u00e9', 'source_classification': 'internal', 'label': 'review-desk',
            'local_first': {'bypass': 'needs_judgment'},
        })

    def test_gemini_is_explicitly_targeted_and_uses_existing_health_checks(self):
        self.computer.go()
        raw = copy.deepcopy(config.load().raw)
        raw['peers']['gemini'] = {**raw['peers']['codex'], 'enabled': True}
        cfg = config.Config(raw, 'made-up')
        adapter = DeskAdapter('gemini')
        with patch.object(config, 'load', return_value=cfg):
            for preflight_state, auth, expected in (
                ('ok', 'signed_in', 'ready'), ('ok', 'not_signed_in', 'signed_out'),
                ('failed', 'signed_in', 'failed'), ('preflight_version_mismatch', 'signed_in', 'updated'),
            ):
                with self.subTest(state=expected), self.report(preflight_state, auth):
                    self.assertEqual(adapter.status()['state'], expected)
            with self.report(), patch.object(broker, 'start') as start, \
                 patch.object(broker, 'poll') as poll, patch.object(broker, 'read') as read:
                adapter.ask('Write a paragraph')
                adapter.poll('job')
                adapter.read('job')
            self.assertEqual(start.call_args.kwargs, {'peer': 'gemini'})
            for call in (start.call_args, poll.call_args, read.call_args):
                self.assertEqual(call.args[:2], (cfg, 'claude'))
                self.assertEqual(call.kwargs, {'peer': 'gemini'})
            with patch.object(cfg, 'peer_allowed_classifications', return_value=('public',)):
                self.assertEqual(adapter.status()['state'], 'not_allowed')
