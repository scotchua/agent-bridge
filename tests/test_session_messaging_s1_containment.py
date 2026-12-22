"""What a Claude wake may open and send."""
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from agent_bridge.session_messaging import egress
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.launcher import deliver_once
from agent_bridge.session_messaging.registry import Registry, SessionRecord
from agent_bridge.session_messaging.usage import UsageLedger
from agent_bridge.session_messaging.wake_hook_client import permitted


@unittest.skipUnless(os.name == 'posix', 'wakes require POSIX')
class SharedReadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        (self.project / 'docs').mkdir(parents=True)
        for name in ('sample.txt', 'private.txt', 'docs/a.txt'):
            (self.project / name).write_text('content')
        (self.root / 'outside.txt').write_text('content')

    def test_hook_allows_only_shared_folders(self):
        sample, docs = str(self.project / 'sample.txt'), str(self.project / 'docs')
        # A file that took a shared folder's place opens nothing.
        self.assertFalse(permitted('Read', {'file_path': sample}, str(self.project), [sample]))
        (self.project / 'docs-private').mkdir()
        (self.project / 'docs' / 'escape').symlink_to(self.project / 'private.txt')
        for tool, arguments, expected in (
                ('Read', {'file_path': sample}, False), ('Read', {'file_path': docs + '/a.txt'}, True),
                ('Read', {'file_path': 'docs/a.txt'}, True),
                ('Read', {'file_path': str(self.project / 'private.txt')}, False),
                ('Read', {'file_path': docs + '/escape'}, False), ('Read', {'file_path': docs + '/../private.txt'}, False),
                ('Read', {'file_path': docs + '-private'}, False), ('Read', {'file_path': sample + '.bak'}, False),
                ('Read', {}, False), ('Read', {'file_path': 1}, False), ('Read', None, False),
                ('Grep', {'pattern': 'x', 'path': docs}, True), ('Grep', {'pattern': 'x'}, False),
                ('Grep', {'pattern': '/x|~|../', 'path': docs}, True),
                ('Grep', {'pattern': 'x', 'path': str(self.project)}, False),
                ('Grep', {'pattern': 'x', 'path': None}, False),
                ('Grep', {'pattern': 'x', 'path': docs, 'glob': '../*'}, False),
                ('Glob', {'pattern': '**/*.txt', 'path': docs}, True), ('Glob', {'pattern': '*'}, False),
                ('Glob', {}, False), ('Glob', {'pattern': '/etc/*'}, False), ('Glob', {'pattern': '~/*'}, False),
                ('Glob', {'pattern': 'a/../../*'}, False), ('Glob', {'pattern': '{/etc,x}/*'}, False),
                ('Bash', {'command': 'ls'}, False)):
            with self.subTest(tool=tool, arguments=arguments):
                self.assertIs(permitted(tool, arguments, str(self.project), [docs]), expected)
        self.assertFalse(permitted('Read', {'file_path': docs + '/a.txt'}, None, [docs]))
        for tool, key, base in (('Glob', 'pattern', {}), ('Grep', 'glob', {'pattern': 'x'})):
            for value, expected in (
                    ('*', True), ('**/*.txt', True), ('*.*', True), ('./a.txt', True), ('.env', True),
                    ('a..b/c', True), ('..', False), ('../*', False), ('a/../../*', False),
                    (r'\.\./*', False), (r'\/etc/*', False), (r'\~/*', False), ('[.][.]/*', False),
                    ('.[.]/*', False), ('[/]etc/*', False), ('{..,a}/*', False), ('@(..)/*', False),
                    ('.?/*', False), ('.*/*', False), ('??/*', False), ('a/.?/*', False)):
                with self.subTest(tool=tool, value=value):
                    self.assertIs(permitted(tool, {**base, key: value, 'path': docs}, str(self.project), [docs]),
                                  expected)


@unittest.skipUnless(os.name == 'posix', 'wakes require POSIX')
class ListenerTests(unittest.TestCase):
    HEAD = b'CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: api.anthropic.com:443\r\n'

    @contextmanager
    def listen(self, handle, usage=None):
        self.audit, self.handled = Mock(), []

        def record(inspection, conn, data=b''):
            self.handled.append(data)
            handle(inspection, conn)

        with patch.object(egress.Inspection, 'handle', record):
            with egress._listen(Path('cert'), Mock(), Mock(), Mock(), self.audit, usage or Mock()) as endpoint:
                yield endpoint

    def request(self, endpoint, credential=None):
        with socket.create_connection(('127.0.0.1', endpoint.port), timeout=5) as conn:
            auth = b'' if credential is None else (
                b'Proxy-Authorization: Basic ' + base64.b64encode(credential.encode()) + b'\r\n')
            conn.sendall(self.HEAD + auth + b'\r\n')
            return conn.recv(100)

    def test_only_the_wakes_token_is_served(self):
        with self.listen(lambda _, conn: conn.sendall(b'served')) as endpoint:
            self.assertNotIn(endpoint.token, repr(endpoint))
            for credential in (None, 'wake:', 'wake:wrong', f'other:{endpoint.token}'):
                with self.subTest(credential=credential):
                    self.assertTrue(self.request(endpoint, credential).startswith(b'HTTP/1.1 407'))
            self.assertEqual(self.handled, [])
            self.assertEqual(self.request(endpoint, f'wake:{endpoint.token}'), b'served')
            self.assertFalse(endpoint.failed.is_set())
        self.audit.assert_called_once_with(None, None, None, False, reason='proxy_auth')

    def test_idle_outsiders_cannot_hold_up_the_wake(self):
        with self.listen(lambda _, conn: conn.sendall(b'served')) as endpoint:
            self.audit.side_effect = OSError('synthetic audit failure')
            idle = [socket.create_connection(('127.0.0.1', endpoint.port), timeout=5)
                    for _ in range(egress.MAX_WAITING + 2)]
            try:
                start = time.monotonic()
                self.assertEqual(self.request(endpoint, f'wake:{endpoint.token}'), b'served')
                self.assertLess(time.monotonic() - start, egress.AUTH_TIMEOUT)
                self.assertFalse(endpoint.failed.is_set())
            finally:
                for conn in idle:
                    conn.close()

    def test_a_token_that_has_arrived_is_not_displaced_by_newcomers(self):
        served, refused, sockets = [], [], []

        def pair(data=b''):
            ours, theirs = socket.socketpair()
            sockets.extend((ours, theirs))
            theirs.sendall(data)
            ours.setblocking(False)
            return ours

        listener = Mock()
        admission = egress._Admission((), 'token', Mock(side_effect=lambda *a, **k: refused.append(k)),
                                      lambda conn, data: served.append(conn))
        try:
            wake = pair(self.HEAD + b'Proxy-Authorization: Basic ' + base64.b64encode(b'wake:token') + b'\r\n\r\n')
            for conn in (wake, *(pair() for _ in range(egress.MAX_WAITING - 1))):
                admission.waiting[conn] = (time.monotonic() + 60, bytearray())
            for _ in range(egress.MAX_WAITING * 2):
                listener.accept.return_value = (pair(), None)
                admission._connect(listener)
            self.assertEqual(served, [wake])
            self.assertEqual(refused, [])  # nothing is written while anyone waits
            admission.close()
            self.assertEqual(refused, [{'reason': 'proxy_auth'}])
        finally:
            for conn in sockets:
                conn.close()

    def test_a_stalled_lookup_is_given_up(self):
        release = threading.Event()
        self.addCleanup(release.set)
        with patch.object(egress, 'resolve_upstream', lambda host: release.wait(30)), \
             patch.object(egress, 'TIMEOUT', 0.05), patch.object(egress.socket, 'socket') as connect:
            with self.assertRaisesRegex(egress.Refused, 'lookup timed out'):
                egress._forward('api.anthropic.com', '/v1/messages', b'{}', (), Mock(), Mock(), Mock())
        connect.assert_not_called()

    def test_closing_cuts_a_call_that_does_not_finish(self):
        upstream, peer = socket.socketpair()
        started, ended = threading.Event(), threading.Event()

        def handle(inspection, conn):
            with inspection.forward.keywords['track'](upstream) as check_open:
                check_open(sent=True)
                started.set()
                upstream.recv(1)  # returns only when the connection is cut
                with self.assertRaises(egress.Refused):
                    check_open()
                ended.set()

        with upstream, peer, patch.object(egress, 'CLOSE_GRACE', 0.1):
            self.end_wake_during(handle, started)
            self.assertTrue(ended.is_set())

    def end_wake_during(self, handle, started, usage=None):
        with self.listen(handle, usage) as endpoint, \
                socket.create_connection(('127.0.0.1', endpoint.port), timeout=5) as conn:
            conn.sendall(self.HEAD + b'Proxy-Authorization: Basic '
                         + base64.b64encode(f'wake:{endpoint.token}'.encode()) + b'\r\n\r\n')
            self.assertTrue(started.wait(5))

    def test_a_request_not_fully_written_when_the_wake_ends_is_cut(self):
        upstream, peer = socket.socketpair()
        started, refused = threading.Event(), threading.Event()

        def handle(inspection, conn):
            with inspection.forward.keywords['track'](upstream) as check_open:
                check_open()  # the last check before the write, which then stalls
                started.set()
                upstream.recv(1)  # returns once cut, without the grace period
                with self.assertRaises(OSError):
                    upstream.sendall(b'request')
                with self.assertRaises(egress.Refused):
                    check_open(sent=True)
                refused.set()

        with upstream, peer, patch.object(egress, 'CLOSE_GRACE', 60):
            begun = time.monotonic()
            self.end_wake_during(handle, started)
            self.assertLess(time.monotonic() - begun, 30)
            self.assertTrue(refused.is_set())
            self.assertEqual(peer.recv(10), b'')

    def test_a_request_counts_as_sent_only_once_it_is_written(self):
        steps, tls = [], Mock()
        tls.sendall.side_effect = lambda data: steps.append('write')

        @contextmanager
        def track(connection):
            yield lambda sent=False: steps.append('sent' if sent else 'check')

        context = Mock()
        with patch.object(egress, '_resolve', return_value=(socket.AF_INET, socket.SOCK_STREAM, 0, ('', 0))), \
             patch.object(egress.socket, 'socket') as connect, \
             patch.object(egress.http.client, 'HTTPResponse', side_effect=OSError('synthetic')):
            connect.return_value.__enter__.return_value = Mock()
            connect.return_value.__exit__.return_value = False
            context.wrap_socket.return_value = MagicMock()
            context.wrap_socket.return_value.__enter__.return_value = tls
            context.wrap_socket.return_value.__exit__.return_value = False
            with self.assertRaises(OSError):
                egress._forward('api.anthropic.com', '/v1/messages', b'{}', (), context, Mock(),
                                lambda: steps.append('authorize'), track=track)
        self.assertEqual(steps, ['check', 'authorize', 'check', 'write', 'sent'])

    def test_a_sent_request_gets_the_grace_period_to_finish(self):
        upstream, peer = socket.socketpair()
        started, finished = threading.Event(), []

        def handle(inspection, conn):
            with inspection.forward.keywords['track'](upstream) as check_open:
                check_open(sent=True)
                started.set()
                time.sleep(0.3)
                peer.sendall(b'reply')
                finished.append(upstream.recv(5))

        with upstream, peer, patch.object(egress, 'CLOSE_GRACE', 60):
            self.end_wake_during(handle, started)
        self.assertEqual(finished, [b'reply'])

    def test_usage_that_cannot_be_recorded_while_closing_is_a_failure(self):
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                upstream, peer = socket.socketpair()
                started = threading.Event()
                usage = Mock(side_effect=None if recorded else OSError('synthetic'))

                def handle(inspection, conn):
                    with inspection.forward.keywords['track'](upstream) as check_open:
                        check_open(sent=True)
                        started.set()
                        upstream.recv(1)  # returns only when the connection is cut
                    try:
                        inspection.usage(None, False)
                    except OSError:
                        pass  # as _forward does

                with upstream, peer, patch.object(egress, 'CLOSE_GRACE', 0.1):
                    if recorded:
                        self.end_wake_during(handle, started, usage)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'listener failed'):
                            self.end_wake_during(handle, started, usage)
                usage.assert_called_once_with(None, False)


class DeliveryTests(unittest.TestCase):
    def test_undeliverable_message_is_retried_slowly(self):
        for outcome, longest in (('deferred', 60), ('refused', 900)):
            with self.subTest(outcome=outcome):
                now, attempts = [0], []
                coordinator = SimpleNamespace(
                    messages=Mock(pending_wakes=lambda: [(1, 'target')]), switches=Mock(),
                    deliver=lambda *args: attempts.append(now[0]) or SimpleNamespace(outcome=outcome))
                for now[0] in range(7200):
                    deliver_once(coordinator, clock=lambda: now[0])
                gaps = [b - a for a, b in zip(attempts, attempts[1:])]
                self.assertEqual((gaps[0], max(gaps)), (2, longest))

    def test_usage_limit_stops_further_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = UsageLedger(Path(tmp) / 'usage.db', cap_tokens=10)
            self.assertTrue(ledger.admits('wake'))
            ledger.record_call('wake', 'claude', (0, 0))
            self.assertTrue(ledger.admits('wake'))
            ledger.record_call('wake', 'claude', (8, 2))  # exactly the limit
            self.assertFalse(ledger.admits('wake'))
            ledger.switches, ledger.audit = Mock(), Mock()
            self.assertEqual(ledger.finish_wake('wake', 'session'), 'usage_cap')
            ledger.cap_tokens = 0
            self.assertFalse(ledger.admits('new'))
            ledger.cap_tokens = 10
            ledger.record_call('other', 'claude', None)
            self.assertFalse(ledger.admits('other'))

    def test_resumed_session_replaces_its_ended_process_and_is_opted_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            running, alive = {10: 'a', 20: 'b'}, {10, 20}
            registry = Registry(Path(tmp) / 'registry.db', Audit(Path(tmp) / 'audit.db'), process_info=running.get,
                                pid_absent=lambda pid: pid not in alive)
            mode = ('claude', 'tui')
            registry.verified_modes[mode] = ['claude']
            old, new = (SessionRecord('claude', 'session', pid, pid + 1, 'claude', '/project', running[pid])
                        for pid in (10, 20))
            self.assertTrue(registry.register(old, verified_mode=mode))
            registry.opt_in(old)
            self.assertFalse(registry.register(new, verified_mode=mode))
            self.assertTrue(registry.is_opted_in('session'))
            del running[10]  # still alive, but its details cannot be read
            self.assertFalse(registry.register(new, verified_mode=mode))
            self.assertTrue(registry.is_opted_in('session'))
            alive.remove(10)
            self.assertTrue(registry.register(new, verified_mode=mode))
            self.assertFalse(registry.is_opted_in('session'))
            registry.opt_out(new)


if __name__ == '__main__':
    unittest.main()
