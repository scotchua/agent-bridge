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

class RoomLimitTests(unittest.TestCase):
    def test_room_limit_reaches_message_store(self):
        from agent_bridge import config
        from agent_bridge.chat.__main__ import build_app
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'broker.json').write_text('{}')
            raw = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())
            raw['state_root'] = str(root / 'bridge')
            raw.pop('local_first', None)
            self.assertEqual(config.Config(raw, 'default').local_first_min_bytes(), 8000)
            raw['local_first'] = {'read_gate_min_bytes': 2048}
            raw['session_messaging'] = {'enabled': True, 'state_dir': str(root / 'messaging')}
            cfg = config.Config(raw, str(root / 'broker.json'))
            server = MagicMock()
            def create(*args, **kwargs):
                server.session_coordinator = kwargs['session_coordinator_factory']()
                return server
            with patch('agent_bridge.chat.__main__.config.load', return_value=cfg) as load, patch('agent_bridge.chat.__main__.create_server', side_effect=create):
                actual, _, _, _ = build_app(root)
                try:
                    self.assertFalse(actual.session_coordinator.messages._screen('x' * 3000, 'internal', {}).accepted)
                    self.assertEqual(load.call_args_list[0].args, (str(root.resolve() / 'broker.json'),))
                finally:
                    actual.server_close()

    def test_delivery_loop_starts_and_stops(self):
        from agent_bridge import config
        from agent_bridge.chat.__main__ import build_app
        from unittest.mock import MagicMock
        import threading
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            raw = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())
            raw['session_messaging'] = {'enabled': True}
            cfg = config.Config(raw, 'default')
            coordinator = MagicMock()
            server = MagicMock()
            server.session_coordinator = coordinator
            delivered = threading.Event()
            with patch('agent_bridge.chat.__main__.config.load', return_value=cfg), \
                 patch('agent_bridge.chat.__main__.create_server', return_value=server), \
                 patch('agent_bridge.session_messaging.launcher.deliver_once', side_effect=lambda *a: delivered.set()) as deliver:
                actual, _, _, _ = build_app(root)
                self.assertTrue(delivered.wait(3))
                actual.server_close()
                count = deliver.call_count
                self.assertFalse(delivered.clear() or delivered.wait(1.2))
                self.assertEqual(deliver.call_count, count)
                coordinator.lifecycle.close.assert_called_once()

    def test_close_cancels_stuck_delivery_before_releasing_lifecycle(self):
        """S1R-33: a delivery blocked in a wake is cancelled and reconciled; close does not hang."""
        from agent_bridge import config
        from agent_bridge.chat.__main__ import build_app
        from unittest.mock import MagicMock
        import threading, time
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            raw = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())
            raw['session_messaging'] = {'enabled': True}
            cfg = config.Config(raw, 'default')
            coordinator = MagicMock()
            coordinator.lifecycle.active_wakes.return_value = ['w1']
            release = threading.Event()
            started = threading.Event()
            order = []
            coordinator.stop.side_effect = lambda wake: order.append(('stop', wake)) or release.set() or True
            coordinator.lifecycle.close.side_effect = lambda: order.append(('close',))
            def blocked(*args):
                started.set()
                release.wait(20)
            server = MagicMock()
            server.session_coordinator = coordinator
            with patch('agent_bridge.chat.__main__.config.load', return_value=cfg), \
                 patch('agent_bridge.chat.__main__.create_server', return_value=server), \
                 patch('agent_bridge.session_messaging.launcher.deliver_once', side_effect=blocked):
                actual, _, _, _ = build_app(root)
                self.assertTrue(started.wait(3))
                begun = time.monotonic()
                actual.server_close()
                self.assertLess(time.monotonic() - begun, 10)
            self.assertEqual(order, [('stop', 'w1'), ('close',)])

    def test_deliver_once_honours_shutdown_and_holds_stopped_targets(self):
        """S1R-33 and S1R-36 at the delivery loop."""
        from agent_bridge.session_messaging.launcher import deliver_once
        from unittest.mock import MagicMock
        import threading
        coordinator = MagicMock()
        coordinator.messages.pending_wakes.return_value = [(1, 'a'), (2, 'stopped'), (3, 'a')]
        coordinator.switches.is_enabled.side_effect = lambda target: target != 'stopped'
        delivered = []
        stop = threading.Event()
        def deliver(mid, target):
            delivered.append(mid)
            stop.set()
        coordinator.deliver.side_effect = deliver
        deliver_once(coordinator, stop)
        self.assertEqual(delivered, [1])
        stop.clear()
        coordinator.deliver.side_effect = lambda mid, target: delivered.append(mid)
        deliver_once(coordinator, stop)
        self.assertEqual(delivered, [1, 1, 3])
        coordinator.messages.hold.assert_called_with(message_id=2)

    def test_cli_refuses_locked_lifecycle(self):
        from agent_bridge.session_messaging import launcher
        from unittest.mock import MagicMock
        from contextlib import redirect_stderr
        from io import StringIO
        with tempfile.TemporaryDirectory() as d:
            cfg = MagicMock()
            cfg.raw = {'session_messaging': {'enabled': True, 'state_dir': d}}
            cfg.local_first_min_bytes.return_value = 8000
            owner = launcher.build_coordinator(cfg.raw['session_messaging'], 8000)
            self.addCleanup(owner.lifecycle.close)
            error = StringIO()
            with patch.object(launcher.config, 'load', return_value=cfg), \
                 patch.object(launcher, '_allowed', return_value=True), \
                 redirect_stderr(error):
                self.assertNotEqual(launcher.main(['session-messaging', 'deliver-once']), 0)
            self.assertIn('already owned', error.getvalue())
            self.assertNotIn('Traceback', error.getvalue())
