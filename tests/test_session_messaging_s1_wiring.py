import contextlib
import io
import json
import socket
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_bridge.session_messaging import launcher
from agent_bridge.session_messaging.adapters import ClaudeAdapter, CodexAdapter
from agent_bridge.session_messaging.broker import Provider
from agent_bridge.session_messaging.registry import SessionRecord
from agent_bridge.peer_mcp import broker_resolver


class WiringTests(unittest.TestCase):
    def test_snippet_and_refusals(self):
        with tempfile.TemporaryDirectory() as home, patch.dict('os.environ', {'HOME': home}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(launcher.main(['session-messaging', 'hook-config', '--provider', 'codex']), 0)
            self.assertIn('SessionStart', output.getvalue())
            self.assertEqual(list(Path(home).iterdir()), [])
            for cfg in ({'enabled': False}, {'enabled': True, 'state_dir': home}):
                with patch.object(launcher, 'settings', return_value=cfg), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(launcher.main(['session-broker', 'serve']), 2)
                    self.assertEqual(launcher.main(['session-messaging', 'deliver-once']), 2)

    def test_broker_and_resolver(self):
        with tempfile.TemporaryDirectory() as home:
            provider = Provider(lambda path: True, lambda sid, record: True, lambda p, a: {'tui'})
            broker = launcher.build_broker({'state_dir': home, 'providers': {'example': provider}}, 8000)
            self.assertIs(broker.providers['example'], provider)
            self.assertEqual(broker.verified, {})
            resolver = broker_resolver(str(Path(home) / 'missing'), broker.registry)
            self.assertIsNone(resolver())
            from agent_bridge.session_messaging.mcp_tools import tools
            self.assertFalse(tools(broker.registry, None, resolver)['register_session']['handler']({})['ok'])
            left, right = socket.socketpair()
            with left, right, patch.object(broker.peers, 'pid', return_value=42), patch.object(broker, 'identity', return_value=None) as seen:
                thread = threading.Thread(target=broker.serve_connection, args=(left,))
                thread.start()
                right.sendall(b'{"action":"identity","pid":999}\n')
                self.assertFalse(json.loads(right.recv(1024))['ok'])
                thread.join()
                seen.assert_called_once_with(42)
            with patch.object(broker, 'identity', return_value=None) as identity:
                self.assertEqual(broker.dispatch(42, {'action': 'identity', 'pid': 999}), {'ok': False})
                identity.assert_called_once_with(42)

    def test_config_names_map_to_fail_closed_providers(self):
        with tempfile.TemporaryDirectory() as home:
            broker = launcher.build_broker({'state_dir': home, 'providers': {'claude': {}, 'codex': {}, 'unknown': {}}}, 8000)
            self.assertEqual(set(broker.providers), {'claude', 'codex'})
            self.assertFalse(broker.providers['claude'].store('any-session', None))

    def test_adapter_contract(self):
        runner = lambda launch, timeout: ('reply_posted', 'hello')
        for provider, adapter, ceiling in [('codex', CodexAdapter('/tmp/fake', 'model', runner=runner), 'read-only'), ('claude', ClaudeAdapter('/tmp/fake', real_config_verified=True, runner=runner), 'read')]:
            record = SessionRecord(provider, 'abc', 1, 2, '/fake', '/tmp')
            self.assertEqual(adapter.run('id', record, 'prompt', ceiling), ('reply_posted', 'hello', [None]))
