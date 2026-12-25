import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_bridge import peer_mcp
from agent_bridge.session_messaging import launcher
from agent_bridge.session_messaging.broker import Process
from agent_bridge.session_messaging.mcp_tools import tools


class BoundaryTests(unittest.TestCase):
    def test_handlers_forward_over_socketpair(self):
        for name, spec in tools(forward=lambda n, a: {'ok': True}).items():
            left, right = socket.socketpair()
            received = []
            def server():
                with left:
                    received.append(json.loads(left.recv(65536)))
                    left.sendall(b'{"ok": true}\n')
            thread = threading.Thread(target=server)
            thread.start()
            def forward(action, args):
                with right:
                    right.sendall(json.dumps({'action': action, 'arguments': args}).encode() + b'\n')
                    return json.loads(right.recv(65536))
            self.assertTrue(tools(forward=forward)[name]['handler']({})['ok'])
            thread.join()
            self.assertEqual(received, [{'action': name, 'arguments': {}}])

    def test_a_send_without_an_answer_is_not_called_a_failure(self):
        def late(name, args):
            raise TimeoutError
        for forward in (lambda name, args: None, late):
            specs = tools(forward=forward)
            for name in ('send_session_message', 'reply_session_message'):
                self.assertIn('may or may not', specs[name]['handler']({})['error'])
            self.assertNotIn('may or may not', specs['read_session_inbox']['handler']({}).get('error', ''))

    def test_only_claude_is_sent_to_claudes_own_tool(self):
        opted, asked = {'me', 'open'}, []
        registry = Mock(is_opted_in=lambda session: session in opted)
        registry.lookup_session.return_value = Mock(provider='claude')
        messages = Mock(submit=Mock(return_value=5))
        def send(provider):
            spec = tools(registry, messages, lambda: Mock(provider=provider, session_id='me'),
                         open_now=lambda session: asked.append(session) or 'open')['send_session_message']
            return spec['handler']({'target': 'open', 'body': 'b', 'classification': 'synthetic', 'thread': 't', 'kind': 'question'})
        self.assertIn('SendMessage', send('claude')['error'])
        messages.submit.assert_not_called()
        self.assertIn('is open', send('codex')['delivery'])
        # Whether a session that has not signed up is open is not told.
        opted.discard('open')
        asked.clear()
        messages.submit.side_effect = ValueError('Session not opted in')
        self.assertIn('not signed up', send('claude')['error'])
        self.assertEqual(asked, [])

    def test_the_slow_calls_get_the_longer_limit(self):
        with patch.object(peer_mcp, 'PeerServer') as server, patch('agent_bridge.config.load') as load, \
                patch.object(launcher, 'request') as request, patch.dict(os.environ, {'AGENT_BRIDGE_DEPTH': '0'}):
            load.return_value.raw = {'session_messaging': {'enabled': True, 'socket': '/s'}}
            server.return_value.serve.return_value = 0
            peer_mcp.main(['--caller', 'claude', '--state-dir', '/nowhere'])
            forward = server.call_args.kwargs['session_forward']
            for name, limit in (('register_session', launcher.SIGN_UP_SECONDS), ('send_session_message', launcher.SIGN_UP_SECONDS),
                                ('read_session_inbox', 0.5)):
                forward(name, {})
                self.assertEqual(request.call_args.args[2], limit)

    def test_configured_limit_and_gemini_start(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {'HOME': home}):
            cfg = {'state_dir': home, 'providers': {'gemini': {
                'executable': 'gemini', 'classifier': 'generic', 'headless_tokens': ['--print'],
                'resume_tokens': ['--resume'], 'default_ceiling': 'read',
                'allowed_ceilings': ['read', 'write'], 'route': 'gemini_resume'}},
                'store_checks': {'gemini': lambda session, record: session == 'abc' and record.provider_pid == 2},
                'verified_launch_paths': {'gemini': {'headless': ['/bin/gemini']}}}
            with patch.object(launcher.config, 'load') as load:
                load.return_value.local_first_min_bytes.return_value = 100
                broker = launcher.build_broker(cfg, local_first_min_bytes=100)
            broker.processes.get = lambda pid: {1: Process(1, 2, 'hook', '/hook', ('hook',)), 2: Process(2, 3, 'start', '/bin/gemini', ('gemini', '--print'), '/tmp'), 3: Process(3, 0, 'shell', '/bin/sh', ('sh',))}.get(pid)
            self.assertTrue(broker.start_hook(1, 'abc'))
            self.assertEqual(broker.registry.settings('abc')['ceiling'], 'read')
            self.assertEqual(broker.provider_routes['gemini'], 'gemini_resume')
            for size, expected in ((99, True), (100, False), (101, False)):
                self.assertEqual(broker.messages._screen('x' * size, 'internal', {}).accepted, expected)
            for file in ('audit.db', 'switches.db', 'registry.db', 'messages.db'):
                self.assertEqual(Path(home, file).stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(home).stat().st_mode & 0o777, 0o700)

    def test_mcp_main_does_not_open_session_databases(self):
        from agent_bridge import peer_mcp
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {'HOME': home}), \
             patch('agent_bridge.config.load') as load, \
             patch('agent_bridge.session_messaging.registry.Registry', side_effect=AssertionError('registry opened')), \
             patch('agent_bridge.session_messaging.messages.MessageStore', side_effect=AssertionError('messages opened')), \
             patch.object(peer_mcp.PeerServer, 'serve', return_value=0):
            load.return_value.raw = {'session_messaging': {'enabled': True, 'socket': '/unused'}}
            self.assertEqual(peer_mcp.main(['--caller', 'claude', '--state-dir', home]), 0)
