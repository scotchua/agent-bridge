import copy
import sys
import unittest
from unittest.mock import patch

from test_easy_setup import Computer
from agent_bridge import broker, config, health, preflight
from agent_bridge.chat.adapters import DeskAdapter
from agent_bridge.errors import BrokerError

SIGNED_IN = {'state': 'signed_in'}


class DeskAdapterTests(unittest.TestCase):
    def setUp(self):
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
