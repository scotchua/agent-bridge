import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from agent_bridge.session_messaging.adapters import launch_env
from agent_bridge.session_messaging.broker import IdentityBroker, Process, Provider
from agent_bridge.session_messaging.switches import Switches
from agent_bridge.session_messaging.usage import anthropic, openai


def stream(*events):
    return ''.join('data: ' + json.dumps(event) + '\n\n' for event in events)


class ReviewBatchBTests(unittest.TestCase):
    def test_ambiguous_nearest_provider_refuses(self):
        table = Mock()
        table.get.side_effect = lambda pid: {1: Process(1, 2, 'a', '/ambiguous', ()), 2: Process(2, 0, 'b', '/parent', ())}.get(pid)
        providers = {'a': Provider(lambda p: p in ('/ambiguous', '/parent'), None, None), 'b': Provider(lambda p: p == '/ambiguous', None, None)}
        broker = IdentityBroker(Mock(), providers, process_table=table)
        self.assertIsNone(broker.identity(1))
        broker.registry.lookup_caller.assert_not_called()

    def test_stream_order_and_framing(self):
        start = {'type': 'message_start', 'message': {'usage': {'input_tokens': 1}}}
        delta = {'type': 'message_delta', 'usage': {'output_tokens': 2}}
        stop = {'type': 'message_stop'}
        for events in ((delta, start, stop), (start, delta, stop, delta), (start, start, delta, stop)):
            self.assertIsNone(anthropic(stream(*events), True))
        done = {'type': 'response.completed', 'response': {'usage': {'input_tokens': 1, 'output_tokens': 2}}}
        self.assertIsNone(openai(stream(done, done), True))
        self.assertIsNone(openai(stream(done) + 'data: broken\n\n', True))
        self.assertIsNone(openai(stream(done).rstrip(), True))

    def test_malformed_existing_switches_are_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'switches'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE switches (scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL)')
                db.executemany('INSERT INTO switches VALUES (?, ?)', [('global', 2), ('session:s', 1)])
            switches = Switches(path, Mock())
            self.assertFalse(switches.global_enabled())
            self.assertFalse(switches.is_enabled('s'))
            switches.set_global(False)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT enabled FROM switches WHERE scope='global'").fetchone()[0], 0)

    def test_overrides_are_restricted(self):
        env = launch_env({'CODEX_HOME': '/tmp/test', 'OPENAI_API_KEY': 'secret'}, parent={}, allowed_overrides=('CODEX_HOME',))
        self.assertEqual(env, {'CODEX_HOME': '/tmp/test'})
        self.assertEqual(launch_env({'CODEX_HOME': '/tmp/test'}, parent={}, allowed_overrides=()), {})
