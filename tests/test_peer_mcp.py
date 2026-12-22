import io
import json
import unittest
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from test_peer_rounds import RoundTests
from agent_bridge.peer_mcp import PeerServer


class EntryPointTests(unittest.TestCase):
    entry_point = Path(__file__).resolve().parents[1] / 'peer_bridge.py'

    def invoke(self, depth, caller, *, action=None, requests=(), enabled=False):
        with tempfile.TemporaryDirectory() as home:
            config_path = Path(home) / 'config.json'
            config_path.write_text(json.dumps({
                'session_messaging': {'enabled': enabled, 'socket': str(Path(home) / 'broker.sock')},
            }), encoding='utf-8')
            env = dict(os.environ, HOME=home, USERPROFILE=home, AGENT_BRIDGE_CONFIG=str(config_path))
            env.pop('AGENT_BRIDGE_DEPTH', None)
            if depth is not None:
                env['AGENT_BRIDGE_DEPTH'] = depth
            command = [sys.executable]
            if depth not in (None, '0'):
                env['PYTHONPATH'] = str(self.entry_point.parent / 'src')
                # Run the real bootstrap with tripwires that also catch access
                # attempts whose exceptions the server would otherwise swallow.
                command.extend(['-c', """
import runpy
import sys
from pathlib import Path
from unittest.mock import patch
from agent_bridge import config, peer_mcp
from agent_bridge.session_messaging import launcher

with (patch.object(config, 'load', side_effect=AssertionError) as load,
      patch.object(peer_mcp, 'RoomClient', side_effect=AssertionError) as room,
      patch.object(Path, 'read_text', side_effect=AssertionError) as read,
      patch.object(launcher, 'request', side_effect=AssertionError) as request,
      patch('socket.socket', side_effect=AssertionError) as socket):
    sys.argv.pop(0)
    try:
        runpy.run_path(sys.argv[0], run_name='__main__')
    finally:
        for access in (load, room, read, request, socket):
            access.assert_not_called()
"""])
            command.extend([str(self.entry_point), '--caller', caller])
            if action is not None:
                command.append(action)
            incoming = ''.join(json.dumps(dict(request, jsonrpc='2.0', id=i)) + '\n'
                               for i, request in enumerate(requests, 1))
            return subprocess.run(command, input=incoming, capture_output=True,
                                  encoding='utf-8', env=env, timeout=10)

    def test_depth_zero_keeps_tool_lists(self):
        peer_tools = {'peers_prepare', 'peers_read', 'peers_status'}
        messaging_tools = {'register_session', 'deregister_session', 'send_session_message',
                           'read_session_inbox', 'read_session_thread', 'reply_session_message'}
        for depth in (None, '0'):
            for caller in ('claude', 'codex'):
                for enabled in (False, True):
                    with self.subTest(depth=depth, caller=caller, enabled=enabled):
                        result = self.invoke(depth, caller, enabled=enabled, requests=[
                            {'method': 'initialize'}, {'method': 'tools/list'},
                        ])
                        self.assertEqual(result.returncode, 0, result.stderr)
                        init, listing = map(json.loads, result.stdout.splitlines())
                        self.assertEqual(init['result']['protocolVersion'], '2025-06-18')
                        names = {tool['name'] for tool in listing['result']['tools']}
                        self.assertEqual(names, peer_tools | messaging_tools if enabled else peer_tools)

    def test_depth_zero_refuses_gemini_caller(self):
        result = self.invoke('0', 'gemini', enabled=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertIn('Unknown caller', result.stderr)

    def test_nested_stdio_initializes_and_refuses_calls_before_and_after_listing(self):
        for depth in ('1', '', 'invalid'):
            for caller in ('claude', 'codex', 'gemini'):
                with self.subTest(depth=depth, caller=caller):
                    result = self.invoke(depth, caller, enabled=True, requests=[
                        {'method': 'initialize'},
                        {'method': 'tools/call', 'params': {'name': 'peers_status'}},
                        {'method': 'tools/list'},
                        {'method': 'tools/call', 'params': {'name': 'read_session_inbox'}},
                        {'method': 'tools/call', 'params': {'name': 'unknown'}},
                    ])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    init, first, listing, second, unknown = map(json.loads, result.stdout.splitlines())
                    self.assertEqual(init['result']['protocolVersion'], '2025-06-18')
                    self.assertEqual(listing['result']['tools'], [])
                    for response in (first, second, unknown):
                        self.assertTrue(response['result']['isError'])
                        self.assertIn('AGENT_BRIDGE_DEPTH', response['result']['structuredContent']['error'])

    def test_nested_cli_actions_refuse_before_dispatch(self):
        for depth in ('1', '', 'invalid'):
            for action in ('prepare', 'read', 'status'):
                with self.subTest(depth=depth, action=action):
                    result = self.invoke(depth, 'codex', action=action)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(result.stdout, '')
                    self.assertIn('AGENT_BRIDGE_DEPTH', result.stderr)


class LocalClient:
    def __init__(self, rounds, caller): self.rounds, self.caller = rounds, caller
    def prepare(self, args): return self.rounds.prepare(self.caller, args)
    def read(self, args): return self.rounds.read(self.caller, args['round_id'])
    def status(self, args): return {'ok': True}


class MCPTests(RoundTests):
    def test_two_callers_use_same_transport_and_only_safe_tools(self):
        for caller in ('codex', 'claude'):
            server = PeerServer(caller, LocalClient(self.rounds, caller))
            response = server.handle({'id': 1, 'method': 'initialize'})
            self.assertIn('human', response['result']['instructions'])
            tools = server.handle({'id': 2, 'method': 'tools/list'})['result']['tools']
            self.assertEqual({t['name'] for t in tools}, {'peers_prepare', 'peers_read', 'peers_status'})
            prep = next(t for t in tools if t['name'] == 'peers_prepare')
            self.assertNotIn(caller, prep['inputSchema']['properties']['targets']['items']['enum'])
            self.assertTrue(server.call_tool({'name': 'approve', 'arguments': {}})['isError'])
    def test_reply_returns_to_initiating_mcp_and_cannot_send_again(self):
        server = PeerServer('codex', LocalClient(self.rounds, 'codex'))
        result = server.call_tool({'name': 'peers_prepare', 'arguments': self.args})
        self.assertFalse(result['isError'])
        rid = result['structuredContent']['round_id']
        self.rounds.approve(rid)
        self.rounds.run_once()
        result = server.call_tool({'name': 'peers_read', 'arguments': {'round_id': rid}})
        self.assertIn('ask all other agents!', result['structuredContent']['replies']['claude']['text'])
        self.assertFalse(self.rounds.run_once())
        for args in [[], {'round_id': rid, 'approve': True}]:
            self.assertTrue(server.call_tool({'name': 'peers_read', 'arguments': args})['isError'])
    def test_transport_still_handles_invalid_frames(self):
        server = PeerServer('claude', LocalClient(self.rounds, 'claude'))
        out = io.StringIO()
        server.serve(io.StringIO('not json\n'+json.dumps({'id': 2, 'method': 'ping'})+'\n'), out)
        messages = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(messages[0]['error']['code'], -32700)
        self.assertEqual(messages[1]['id'], 2)

    def test_stdio_reply_is_utf8_even_on_legacy_windows_encoding(self):
        code = "from agent_bridge import peer_mcp as m; m.RoomClient.status=lambda self,args: {'ok':True,'text':'\\u03bb\\U0001f331'}; m.main(['--caller','codex','status'])"
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'), PYTHONIOENCODING='cp1252')
        request = json.dumps({'id': 1, 'method': 'tools/call', 'params': {'name': 'peers_status'}})+'\n'
        result = subprocess.run([sys.executable, '-c', code], input=request.encode(), capture_output=True, env=env, shell=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.decode('utf-8'))['text'], '\u03bb\U0001f331')


if __name__ == '__main__': unittest.main()
