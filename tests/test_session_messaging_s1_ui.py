from io import BytesIO
from unittest.mock import patch
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from agent_bridge.chat.server import create_server
from agent_bridge.session_messaging.caps import Caps
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.registry import Registry, SessionRecord
from agent_bridge.session_messaging.messages import MessageStore
from agent_bridge.session_messaging.lifecycle import Lifecycle
from agent_bridge.session_messaging.switches import Switches
from agent_bridge.session_messaging.wake import WakeCoordinator


class Resources:
    def find(self, wake): return []
    def terminate(self, wake, found): pass
    def confirm_none_survive(self, wake): return True
    def create(self, wake): pass
    def delete(self, wake): pass
    def verify_gone(self, wake): return True


class UI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = Path(self.tmp.name)
        self.audit = Audit(p / 'audit')
        registry = Registry(p / 'registry', self.audit, ['test'], process_info=lambda pid: 'start')
        registry.verified_modes = {(name, 'tui'): ['/verified', '/v', 'test'] for name in ('claude', 'codex')}
        record = SessionRecord('codex', 'one', 1, 2, 'test', str(p), 'start')
        self.assertTrue(registry.register(record, verified_mode=(record.provider, 'tui')))
        messages = MessageStore(p / 'messages', registry, self.audit)
        with sqlite3.connect(registry.path) as db:
            db.execute('UPDATE sessions SET label=?, opted_in=1', ('<script>bad</script>',))
        with sqlite3.connect(messages.path) as db:
            db.execute('INSERT INTO messages (thread, body, digest) VALUES (?, ?, ?)', ('<img src=x>', 'secret body', 'digest'))
        switches = Switches(p / 'switches', self.audit, approval_verifier=lambda ref: True)
        switches.set_global(True, 'yes')
        switches.set_session('one', True, 'yes')
        lifecycle = Lifecycle(p / 'lifecycle', self.audit, Resources(), Resources())
        self.addCleanup(lifecycle.close)
        self.coordinator = WakeCoordinator(registry, messages, lifecycle, Caps(p / 'caps', self.audit, {'thread': 2, 'session_hour': 100, 'global_day': 100}), switches, None, self.audit)
        self.server = None

    def start(self, enabled=True):
        class FakeServer:
            server_port = 12345
            def __init__(self, address, handler):
                self.handler = handler
        with patch('agent_bridge.chat.server.ThreadingHTTPServer', FakeServer):
            self.server = create_server(None, None, 'token', session_messaging_enabled=enabled, session_coordinator=self.coordinator)
        self.origin = 'http://127.0.0.1:12345'

    def request(self, method, path, headers=None):
        handler = object.__new__(self.server.handler)
        handler.server, handler.command, handler.path = self.server, method, path
        handler.headers = {'Host': '127.0.0.1:12345', 'Authorization': 'Bearer token', 'Origin': self.origin, 'Content-Type': 'application/json', 'Content-Length': '2'}
        handler.headers.update(headers or {})
        handler.rfile = BytesIO(b'{}')
        result = []
        handler.send = lambda status, data, content_type='application/json': result.append((status, data.decode() if isinstance(data, bytes) else json.dumps(data)))
        handler.handle_request()
        return result[0]

    def test_continue_thread(self):
        caps = self.coordinator.caps
        self.assertTrue(caps.check_and_consume('thread1', 'one'))
        self.assertTrue(caps.check_and_consume('thread1', 'one'))
        self.assertFalse(caps.check_and_consume('thread1', 'one'))
        self.start()
        self.assertIn('Continue thread', self.request('GET', '/api/sessions')[1])
        path = '/api/sessions/threads/thread1/continue'
        for headers in ({'Origin': 'https://evil.example'}, {'Authorization': ''}, {'Host': 'evil.example'}):
            self.assertEqual(self.request('POST', path, headers)[0], 403)
        self.assertFalse(caps.check_and_consume('thread1', 'one'))
        self.assertEqual(self.request('POST', path)[0], 200)
        self.assertEqual(self.request('POST', path)[0], 400)
        self.assertTrue(caps.check_and_consume('thread1', 'one'))
        self.assertTrue(caps.check_and_consume('thread1', 'one'))
        self.assertFalse(caps.check_and_consume('thread1', 'one'))
        self.assertEqual(sum(r['event'] == 'thread_continue' for r in self.audit.records()), 1)
        self.assertEqual(self.request('POST', '/api/sessions/threads/bad.id/continue')[0], 400)

    def test_disabled(self):
        self.start(False)
        for path in ('/sessions', '/sessions.js', '/api/sessions', '/api/sessions/stop'):
            self.assertEqual(self.request('GET' if not path.endswith('/stop') else 'POST', path)[0], 404)

    def test_render_and_protections_and_stops(self):
        self.start()
        status, page = self.request('GET', '/api/sessions')
        self.assertEqual(status, 200)
        self.assertIn('&lt;script&gt;bad&lt;/script&gt;', page)
        self.assertIn('&lt;img src=x&gt;', page)
        self.assertNotIn('secret body', page)
        for headers in ({'Origin': 'https://evil.example'}, {'Authorization': ''}, {'Content-Type': 'text/plain'}, {'Host': 'evil.example'}):
            self.assertNotEqual(self.request('POST', '/api/sessions/one/stop', headers)[0], 200)
        self.assertTrue(self.coordinator.switches.is_enabled('one'))
        self.assertEqual(self.request('POST', '/api/sessions/one/stop')[0], 200)
        self.assertFalse(self.coordinator.switches.is_enabled('one'))
        self.assertEqual(self.request('POST', '/api/sessions/stop')[0], 200)
        self.assertEqual(sum(a['event'] == 'switch_change' and a['reason'] == 'off' for a in self.audit.records()), 2)
        for action in ('enable', 'approve', 'release'):
            self.assertEqual(self.request('POST', '/api/sessions/one/' + action)[0], 404)

class EntryPointUI(UI):
    def test_entry_point_opt_in(self):
        from agent_bridge.chat.__main__ import build_app
        from agent_bridge import config
        import copy
        original = config.load()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                root = Path(self.tmp.name) / ('on' if enabled else 'off')
                raw = copy.deepcopy(original.raw)
                raw['session_messaging'] = {'enabled': enabled}
                cfg = config.Config(raw, str(root / 'config.json'))
                class FakeServer:
                    server_port = 12345
                    def __init__(self, address, handler): self.handler = handler
                    def server_close(self): pass
                with patch('agent_bridge.chat.__main__.config.load', return_value=cfg), patch('agent_bridge.session_messaging.launcher.build_coordinator', return_value=self.coordinator) as factory, patch('agent_bridge.chat.server.ThreadingHTTPServer', FakeServer):
                    server, _, _, token = build_app(root)
                self.server = server
                self.origin = 'http://127.0.0.1:12345'
                headers = {'Authorization': 'Bearer ' + token}
                self.assertEqual(self.request('GET', '/sessions', headers)[0], 200 if enabled else 404)
                self.assertEqual(self.request('POST', '/api/sessions/one/stop', headers)[0], 200 if enabled else 404)
                self.assertEqual(self.request('POST', '/api/sessions/stop', headers)[0], 200 if enabled else 404)
                self.assertEqual(factory.called, enabled)
                server.server_close()
