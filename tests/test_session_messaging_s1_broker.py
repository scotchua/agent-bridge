import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from agent_bridge.session_messaging import broker as broker_module
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.registry import Announcement, Registry, SessionRecord
from agent_bridge.session_messaging.broker import IdentityBroker, Process, ProcessTable, Provider


def unix_bind_works():
    import socket
    with tempfile.TemporaryDirectory() as d:
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(Path(d) / 'probe'))
        except OSError:
            return False
    return True


class FakeTable:
    def __init__(self):
        self.rows = {1: Process(1, 0, 'a', '/provider', ('provider',), '/work'), 2: Process(2, 1, 'b', '/hook', ('hook',), '/work'), 3: Process(3, 1, 'c', '/tool', ('tool',), '/work')}
    def get(self, pid):
        return self.rows.get(pid)
    def executable(self, pid):
        return self.rows[pid].executable if pid in self.rows else None
    def may_be_local(self, pid):
        return pid not in self.others
    def is_zombie(self, pid):
        return False
    def exec_identity(self, pid):
        return None
    others = ()


class EarlierProcessTests(unittest.TestCase):
    """A session's old process number, once something else has it."""

    def test_a_real_program_of_another_account_is_not_the_session(self):
        from agent_bridge.session_messaging.tracker import enumerate_pids
        table = ProcessTable()
        others = [pid for pid in enumerate_pids() if table.get(pid) is None
                  and (table.executable(pid) or not table.may_be_local(pid))]
        broker = IdentityBroker(SimpleNamespace(), {'claude': Provider(lambda p: p.endswith('/claude'), None, None)}, {}, table)
        for pid in others[:40]:
            self.assertTrue(broker._moved(SessionRecord('claude', 'one', pid, 2, '/claude', '/work', '5')), pid)

    def test_this_run_of_the_computer_has_one_name(self):
        name = broker_module.computer_run()
        self.assertEqual(name, broker_module.computer_run())
        if sys.platform == 'darwin' or sys.platform.startswith('linux'):
            self.assertRegex(name, '^[0-9A-Fa-f-]{36}$')
        if sys.platform == 'win32':
            self.assertRegex(name, '^[1-9][0-9]+$')


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.table = FakeTable()
        self.audit = Audit(Path(self.tmp.name) / 'audit')
        self.registry = Registry(Path(self.tmp.name) / 'registry', self.audit, process_info=lambda pid: self.table.get(pid).start if self.table.get(pid) else None, providers={'third': ('read', {'read'})})
        self.provider = Provider(lambda p: p == '/provider', lambda s, record: s in ('one', 'two'), lambda p, ancestors: ('tui',))
        self.broker = IdentityBroker(self.registry, {'third': self.provider}, {('third', 'tui'): ['/provider']}, self.table)

    def test_start_hook_wake_lease(self):
        self.broker.wake_lease = lambda session: session == 'one'
        response = self.broker.dispatch(2, {'action': 'start_hook', 'session_id': 'one'})
        self.assertEqual(response, {'ok': True, 'wake_running': True})
        self.assertEqual(self.broker.identity(2).session_id, 'one')
        self.assertTrue(self.broker.cancel_requested('one'))

    def test_lease_probe_runs_when_session_row_blocks_registration(self):
        """S1R-3: the wake's own session row blocks a human's registration; the lease still cancels."""
        self.assertTrue(self.broker.start_hook(2, 'one'))
        sunk = []
        self.broker.cancel_sink = sunk.append
        self.broker.wake_lease = lambda session: session == 'one'
        self.table.rows[4] = Process(4, 0, 'd', '/provider', ('provider',), '/work')
        self.table.rows[5] = Process(5, 4, 'e', '/hook', ('hook',), '/work')
        response = self.broker.dispatch(5, {'action': 'start_hook', 'session_id': 'one'})
        self.assertFalse(response['ok'])
        self.assertTrue(response['wake_running'])
        self.assertEqual(sunk, ['one'])
        # An unverified caller learns nothing about leases.
        self.table.rows[6] = Process(6, 0, 'f', '/tool', ('tool',), '/work')
        self.table.rows[7] = Process(7, 6, 'g', '/hook', ('hook',), '/work')
        self.assertEqual(self.broker.dispatch(7, {'action': 'start_hook', 'session_id': 'one'}), {'ok': False})

    def reopened(self):
        """Session one signs up, then is opened again as another process."""
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.registry.opt_in(self.registry.lookup_session('one'))
        self.registry.pid_absent = lambda pid: False
        self.table.rows[4] = Process(4, 0, 'd', '/provider', ('provider',), '/work')
        self.table.rows[5] = Process(5, 4, 'e', '/hook', ('hook',), '/work')
        return self.table.rows.pop(1)

    def test_a_session_opened_again_replaces_a_row_whose_number_was_taken(self):
        first = self.reopened()
        # Nothing at all can be told about it: it may be the session.
        self.assertFalse(self.broker.start_hook(5, 'one'))
        self.assertTrue(self.registry.is_opted_in('one'))
        # Another program with its number, even with its start.
        self.table.rows[1] = Process(1, 0, first.start, '/editor', ('editor',), '/work')
        self.assertTrue(self.broker.start_hook(5, 'one'))
        self.assertEqual(self.registry.lookup_session('one').provider_pid, 4)
        self.assertFalse(self.registry.is_opted_in('one'))

    def test_another_accounts_program_with_the_number_is_not_the_session(self):
        self.reopened()
        self.table.others = (1,)
        self.assertTrue(self.broker.start_hook(5, 'one'))

    def test_the_first_run_ever_stored_is_not_a_restart(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.registry.announce(Announcement('third', 'two', 1, 2, 'a', 5.0))
        with sqlite3.connect(self.registry.path) as db:
            self.assertEqual(db.execute('SELECT * FROM registry_meta').fetchall(), [])
        updated = Registry(self.registry.path, self.audit, process_info=self.registry.process_info,
                           providers=self.registry.providers, run='first')
        self.assertIsNotNone(updated.lookup_caller(1))
        self.assertEqual(len(updated.announcements()), 1)

    def test_a_row_of_an_unnamed_run_is_not_an_earlier_runs(self):
        open_registry = lambda run: Registry(self.registry.path, self.audit, process_info=self.registry.process_info,
                                             providers=self.registry.providers, run=run)
        open_registry('first')
        open_registry(None)
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.registry.announce(Announcement('third', 'two', 1, 2, 'a', 5.0))
        later = open_registry('second')
        self.assertIsNotNone(later.lookup_caller(1))
        self.assertEqual(len(later.announcements()), 1)

    def test_after_a_restart_no_row_is_a_live_process(self):
        path, info = self.registry.path, self.registry.process_info
        open_registry = lambda run: Registry(path, self.audit, process_info=info, providers=self.registry.providers, run=run)
        open_registry('first')
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.registry.opt_in(self.registry.lookup_session('one'))
        self.registry.announce(Announcement('third', 'two', 1, 2, 'a', 5.0))
        same = open_registry('first')
        self.assertIsNotNone(same.lookup_caller(1))
        self.assertEqual(len(same.announcements()), 1)
        for run in ('second', 'third'):
            later = open_registry(run)
            row = later.lookup_session('one')
            self.assertEqual(row.provider_start, 'earlier run a')
            self.assertIsNone(later.lookup_caller(1))
            self.assertTrue(later.is_opted_in('one'))  # a closed session can still be woken
            self.assertTrue(later._ended(1, row.provider_start))
            self.assertEqual(later.announcements(), [])
        # The same number and start are now a new process, and it signs up anew.
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.assertFalse(self.registry.is_opted_in('one'))
        self.assertIsNotNone(self.registry.lookup_caller(1))

    def test_wake_own_noninteractive_start_does_not_cancel(self):
        """S1R-38: the wake's own headless resume firing SessionStart cannot cancel itself."""
        from agent_bridge.session_messaging.providers import non_interactive
        sunk = []
        self.broker.cancel_sink = sunk.append
        self.broker.wake_lease = lambda session: True
        self.broker.non_interactive = lambda name, process: 'exec' in process.argv
        self.table.rows[1] = Process(1, 0, 'a', '/provider', ('provider', 'exec', 'resume'), '/work')
        self.assertNotIn('wake_running', self.broker.dispatch(2, {'action': 'start_hook', 'session_id': 'one'}))
        self.assertEqual(sunk, [])
        p = lambda *argv: Process(9, 0, 's', '/x', argv, '/work')
        self.assertTrue(non_interactive('codex', p('codex', 'exec', 'resume', 'id')))
        self.assertTrue(non_interactive('codex', p('codex', '-c', 'setting=value', 'exec')))
        self.assertFalse(non_interactive('codex', p('codex', 'resume', 'id')))
        self.assertTrue(non_interactive('claude', p('claude', '-p', '--resume', 'id')))
        self.assertFalse(non_interactive('claude', p('claude', '--resume', 'id')))
        self.assertFalse(non_interactive('unknown', p('x', 'exec')))

    def test_build_broker_wires_real_lease_and_cancel_store(self):
        from agent_bridge.session_messaging.launcher import build_broker
        from agent_bridge.session_messaging.lifecycle import Lifecycle, take_cancel_request
        from types import SimpleNamespace
        root = Path(self.tmp.name) / 'state'
        broker = build_broker({'state_dir': str(root)}, local_first_min_bytes=2048)
        self.assertFalse(broker.wake_lease('one'))
        ok = SimpleNamespace(create=lambda wake: None)
        lifecycle = Lifecycle(root / 'lifecycle.db', self.audit, ok, ok)
        self.addCleanup(lifecycle.close)
        self.assertTrue(lifecycle.acquire('one', 'w'))
        self.assertTrue(broker.wake_lease('one'))
        self.assertFalse(broker.wake_lease('two'))
        broker.cancel_sink('one')  # written off the hook's reply path
        import threading, time
        for t in threading.enumerate():
            if t.name == 'session-cancel-write':
                t.join(5)
        self.assertTrue(take_cancel_request(root / 'cancel.db', 'one', 'w', 0))
        self.assertFalse(take_cancel_request(root / 'cancel.db', 'one'))

    def test_delayed_cancel_write_names_the_wake_the_hook_saw(self):
        """S1R-3 r9: a delayed write never retargets a successor wake."""
        import sqlite3, threading
        from agent_bridge.session_messaging.launcher import build_broker
        from agent_bridge.session_messaging.lifecycle import Lifecycle, take_cancel_request
        from types import SimpleNamespace
        root = Path(self.tmp.name) / 'state'
        broker = build_broker({'state_dir': str(root)}, local_first_min_bytes=2048)
        ok = SimpleNamespace(create=lambda wake: None)
        lifecycle = Lifecycle(root / 'lifecycle.db', self.audit, ok, ok)
        self.addCleanup(lifecycle.close)
        self.assertTrue(lifecycle.acquire('one', 'a'))
        self.assertTrue(broker.wake_lease('one'))  # the hook is told about wake a
        with sqlite3.connect(root / 'lifecycle.db') as db:  # a releases before the writer runs
            db.execute("UPDATE wakes SET state='released' WHERE wake='a'")
        self.assertTrue(lifecycle.acquire('one', 'b'))
        broker.cancel_sink('one')
        for t in threading.enumerate():
            if t.name == 'session-cancel-write':
                t.join(5)
        self.assertFalse(take_cancel_request(root / 'cancel.db', 'one', 'b', 0))
        self.assertTrue(take_cancel_request(root / 'cancel.db', 'one', 'a', 0))

    def test_stopped_wake_never_purges_a_successors_request(self):
        """S1R-3 r9: a wake's watcher or reply check leaves a later wake's row."""
        from agent_bridge.session_messaging.lifecycle import request_cancel, take_cancel_request
        path = Path(self.tmp.name) / 'cancel.db'
        request_cancel(path, 'one', clock=lambda: 10, wake='b')
        self.assertFalse(take_cancel_request(path, 'one', 'a', created=5))
        self.assertTrue(take_cancel_request(path, 'one', 'b', created=8))
        # A backward clock step: b's row predates a's created time and survives.
        request_cancel(path, 'one', clock=lambda: 91, wake='b')
        self.assertFalse(take_cancel_request(path, 'one', 'a', created=100))
        self.assertTrue(take_cancel_request(path, 'one', 'b', created=90))
        # Any clock gap at all: a's drain never removes b's row.
        request_cancel(path, 'one', clock=lambda: 0, wake='b')
        self.assertFalse(take_cancel_request(path, 'one', 'a', created=10 ** 9))
        self.assertTrue(take_cancel_request(path, 'one', 'b', created=0))

    def test_negative_probe_keeps_no_cache_entry(self):
        from agent_bridge.session_messaging.launcher import build_broker
        broker = build_broker({'state_dir': str(Path(self.tmp.name) / 'state')}, local_first_min_bytes=2048)
        for n in range(50):
            self.assertFalse(broker.wake_lease('s%d' % n))
        cells = [c.cell_contents for c in broker.wake_lease.__closure__ if isinstance(c.cell_contents, threading.local)]
        self.assertEqual([vars(cell).keys() for cell in cells], [{'found'}])  # only ever the last one

    def test_hook_client_surfaces_wake_running(self):
        """S1R-3: the hook prints a notice the session shows when a wake was running."""
        import io, os, sys
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from agent_bridge.session_messaging import launcher
        for response, expected in (({'ok': False, 'wake_running': True}, True), ({'ok': True}, False)):
            sent = []
            read_fd, write_fd = os.pipe()
            os.write(write_fd, b'{"session_id": "one", "source": "resume"}'); os.close(write_fd)
            stdin = os.fdopen(read_fd)
            out = io.StringIO()
            with patch.object(launcher, 'settings', return_value={'enabled': True, 'socket': '/nowhere'}), \
                 patch.object(launcher, 'request', lambda path, asked, wait: (sent.append(asked), response)[1]), \
                 patch.object(sys, 'stdin', stdin), redirect_stdout(out):
                self.assertEqual(launcher.start_hook(), 0)
            self.assertEqual(sent, [{'action': 'start_hook', 'session_id': 'one', 'event': 'resume'}])
            stdin.close()
            self.assertEqual('automatic wake was running' in out.getvalue(), expected)

    def test_start_hook_without_wake_lease(self):
        self.broker.wake_lease = lambda session: False
        response = self.broker.dispatch(2, {'action': 'start_hook', 'session_id': 'one'})
        self.assertTrue(response['ok'])
        self.assertFalse(response.get('wake_running', False))
        self.assertEqual(self.broker.identity(2).session_id, 'one')
        self.assertFalse(self.broker.cancel_requested('one'))

    def test_boolean_message_id_refused_at_boundary(self):
        from unittest.mock import MagicMock
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.broker.messages = MagicMock()
        self.assertEqual(self.broker.dispatch(3, {'action': 'read_session_thread',
                         'arguments': {'thread': 'thread1', 'message_id': True}}),
                         {'ok': False, 'error': 'message_id has the wrong type'})
        self.broker.messages.thread.assert_not_called()

    def test_first_wins_and_body_identity(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.assertFalse(self.broker.start_hook(3, 'two'))
        self.assertEqual(self.audit.records()[-1]['reason'], 'suspected_forgery')
        self.assertEqual(self.broker.dispatch(3, {'action': 'identity', 'session_id': 'two'})['session_id'], 'one')
        self.assertTrue(self.broker.dispatch(3, {'action': 'register', 'session_id': 'two', 'label': 'safe', 'ceiling_request': 'write'})['ok'])
        self.assertEqual(self.registry.settings('one')['ceiling'], 'read')

    def test_reuse_and_no_ancestor(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.table.rows[1] = Process(1, 0, 'new', '/provider', ('provider',), '/work')
        self.assertIsNone(self.broker.identity(3))
        self.assertIsNone(self.broker.identity(999))

    def test_a_refused_sign_up_says_why(self):
        sign_up = lambda: self.broker.dispatch(3, {'action': 'register_session'})
        self.assertIn('start it again', sign_up()['error'])
        self.broker.verified = {}
        self.assertIn('/provider', sign_up()['error'])
        self.assertIs(sign_up()['ok'], False)
        self.assertIn('call register_session', self.broker.dispatch(3, {'action': 'read_session_inbox'})['error'])
        self.assertEqual(self.broker.dispatch(3, {'action': 'identity'}), {'ok': False})

    def test_a_slow_look_is_taken_before_the_lock(self):
        looks = []
        def look(path):
            free = []
            def try_lock():
                free.append(self.broker.lock.acquire(timeout=1))
                if free[0]:
                    self.broker.lock.release()
            thread = threading.Thread(target=try_lock)
            thread.start()
            thread.join()
            looks.append((path, free))
        self.broker.look_first = look
        for action in ('register_session', 'identity', 'start_hook'):
            self.broker.dispatch(2, {'action': action, 'session_id': 'one'})
        self.assertEqual(looks, [('/provider', [True])] * 2)

    def test_nested(self):
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.table.rows[4] = Process(4, 3, 'd', '/provider', ('provider',), '/work')
        self.table.rows[5] = Process(5, 4, 'e', '/hook', ('hook',), '/work')
        self.assertTrue(self.broker.start_hook(5, 'two'))
        self.assertEqual(self.broker.identity(5).session_id, 'two')

    def test_unverified_unknown_and_ambiguous(self):
        self.broker.verified = {}
        self.assertFalse(self.broker.start_hook(2, 'one'))
        self.broker.verified = {('third', 'tui'): ['/provider']}
        self.assertFalse(self.broker.start_hook(2, 'missing'))
        self.broker.providers['third'] = Provider(self.provider.matches, self.provider.store, lambda p, a: ('tui', 'resume'))
        self.assertFalse(self.broker.start_hook(2, 'one'))
        self.assertEqual(self.audit.records()[-1]['reason'], 'unverified_launch_mode')
        self.broker.providers['third'] = Provider(self.provider.matches, self.provider.store, lambda p, a: ('resume',))
        self.assertFalse(self.broker.start_hook(2, 'one'))

class AdditionalBrokerTests(BrokerTests):
    def test_direct_parent_required(self):
        self.table.rows[4] = Process(4, 3, 'd', '/hook', ('hook',), '/work')
        self.assertFalse(self.broker.start_hook(4, 'one'))
        self.assertEqual(self.audit.records()[-1]['reason'], 'invalid')

    def test_cwd_validation(self):
        for cwd in ('', '/', '/tmp/..', 'relative'):
            with self.subTest(cwd=cwd):
                self.table.rows[1] = Process(1, 0, 'a', '/provider', ('provider',), cwd)
                self.assertFalse(self.broker.start_hook(2, 'one'))
        self.table.rows[1] = Process(1, 0, 'a', '/provider', ('provider',), '/work')
        self.assertTrue(self.broker.start_hook(2, 'one'))
        self.assertEqual(self.broker.identity(2).cwd, '/work')

    def test_verified_reference(self):
        self.broker.verified = {('third', 'tui'): ['/provider']}
        self.assertIs(self.broker.verified, self.registry.verified_modes)
        self.assertTrue(self.broker.start_hook(2, 'one'))

    @unittest.skipUnless(unix_bind_works(), "Unix socket binding unavailable")
    def test_socket_server(self):
        import socket, threading, json, os, stat
        path = Path(self.tmp.name) / 'sockdir' / 'broker.sock'
        try:
            sock = self.broker.bind(path)
        except PermissionError:
            self.skipTest('Unix sockets prohibited by sandbox')
        self.addCleanup(sock.close)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)
        stop = threading.Event()
        thread = threading.Thread(target=self.broker.serve_forever, args=(sock, stop), kwargs={'connection_timeout': .1, 'max_connections': 1})
        thread.start()
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
            client.sendall(b'{"action":"identity"}\n')
            self.assertEqual(json.loads(client.recv(1024)), {'ok': False})
        stop.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())


class PlatformAndClassifierTests(unittest.TestCase):
    def test_current_process(self):
        import sys, os
        from agent_bridge.session_messaging.broker import ProcessTable
        if sys.platform != 'darwin' and not sys.platform.startswith('linux'):
            self.skipTest('unsupported platform')
        proc = ProcessTable().get(os.getpid())
        self.assertIsNotNone(proc)
        self.assertEqual(proc.ppid, os.getppid())
        self.assertEqual(proc.cwd, os.getcwd())
        self.assertTrue(proc.executable and proc.argv and proc.start)

    def test_classifiers(self):
        from agent_bridge.session_messaging.providers import claude_modes, codex_modes, default_providers, VERIFIED_LAUNCH_PATHS
        shell = Process(2, 0, 's', '/bin/zsh', ('zsh',), '/work')
        other = Process(3, 0, 's', '/bin/codex', ('codex',), '/work')
        for classifier, name, cases in ((claude_modes, 'claude', [(('-p',), {'headless'}), (('--resume',), {'resume'}), (('-p', '-r'), {'headless', 'resume'})]), (codex_modes, 'codex', [(('exec',), {'headless'}), (('resume',), {'resume'}), (('exec', 'resume'), {'resume'})])):
            for args, expected in cases + [((), {'tui'})]:
                p = Process(1, 2, 's', '/bin/' + name, (name, *args), '/work')
                self.assertEqual(classifier(p, (shell,)), expected)
            p = Process(1, 2, 's', '/bin/' + name, (name,), '/work')
            self.assertEqual(classifier(p, (other,), is_provider=lambda p: p.executable == '/bin/codex'), {'nested'})
            desktop = Process(4, 0, 's', '/Applications/' + name.title() + '.app/Contents/MacOS/app', (), '/work')
            self.assertEqual(classifier(p, (desktop,)), {'desktop'})
        self.assertFalse(VERIFIED_LAUNCH_PATHS)
        self.assertEqual(set(default_providers({'claude': lambda s, record: True, 'codex': lambda s, record: True})), {'claude', 'codex'})

    def test_broker_detects_configured_third_provider_ancestor(self):
        from agent_bridge.session_messaging.providers import claude_modes
        with tempfile.TemporaryDirectory() as d:
            table = FakeTable()
            table.rows[1] = Process(1, 4, 'a', '/claude', ('claude',), '/work')
            table.rows[4] = Process(4, 0, 'd', '/third', ('third',), '/work')
            registry = Registry(Path(d) / 'db', Audit(Path(d) / 'audit'))
            providers = {'claude': Provider(lambda p: p == '/claude', lambda s, record: True, claude_modes),
                         'third': Provider(lambda p: p == '/third', lambda s, record: True, lambda p, a: {'tui'})}
            broker = IdentityBroker(registry, providers, {('claude', 'nested'): ['/claude']}, table)
            self.assertTrue(broker.start_hook(2, 'one'))

class ServerUnitTests(unittest.TestCase):
    def test_bind_uses_restrictive_umask(self):
        import os
        from unittest.mock import patch, MagicMock
        with tempfile.TemporaryDirectory() as d:
            broker = IdentityBroker(MagicMock(), {})
            sock = MagicMock()
            observed = []
            def bind(path):
                current = os.umask(0o177)
                os.umask(current)
                observed.append(current)
            sock.bind.side_effect = bind
            with patch('agent_bridge.session_messaging.broker.socket.socket', return_value=sock), patch('agent_bridge.session_messaging.broker.os.chmod') as chmod:
                broker.bind(Path(d) / 'dir' / 'socket')
            self.assertEqual(observed, [0o177])
            self.assertEqual(chmod.call_args.args[1], 0o600)
            self.assertEqual(chmod.call_args_list[0].args[1], 0o700)

    def test_serve_loop_stops_and_dispatches(self):
        import threading, socket
        from unittest.mock import MagicMock
        stop = threading.Event()
        conn = MagicMock()
        sock = MagicMock()
        def accept():
            if not sock.accept.call_count > 1:
                return conn, None
            stop.set()
            raise socket.timeout()
        sock.accept.side_effect = accept
        broker = IdentityBroker(MagicMock(), {})
        broker.serve_connection = MagicMock()
        broker.serve_forever(sock, stop, connection_timeout=.1, max_connections=1)
        broker.serve_connection.assert_called_once_with(conn)
        conn.settimeout.assert_called_once_with(.1)

class PermissionPlanTests(unittest.TestCase):
    def test_plan_and_private_state(self):
        import os, stat
        from agent_bridge.session_messaging.broker import bind_permissions_plan
        from agent_bridge.session_messaging.launcher import build_broker
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'socket-dir' / 'broker.sock'
            self.assertEqual(bind_permissions_plan(path), ((path.parent, 0o700), (path, 0o600)))
            # S1R-1 narrowed: a separate-account group is refused, not half-supported.
            with self.assertRaisesRegex(ValueError, 'separate-account broker is not supported'):
                bind_permissions_plan(path, os.getgid())
            root = Path(d) / 'state'
            build_broker({'state_dir': str(root)}, local_first_min_bytes=2048)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            for name in ('audit.db', 'switches.db', 'registry.db', 'messages.db'):
                self.assertEqual(stat.S_IMODE((root / name).stat().st_mode), 0o600)

    def test_serve_refuses_separate_account_group(self):
        from unittest.mock import patch, MagicMock
        from agent_bridge.session_messaging import launcher
        with tempfile.TemporaryDirectory() as d:
            config = MagicMock()
            config.raw = {'session_messaging': {'enabled': True, 'socket': str(Path(d) / 'sock' / 'broker'), 'socket_group': 'staff'}}
            config.local_first_min_bytes.return_value = 2048
            with patch.object(launcher.config, 'load', return_value=config), patch.object(launcher, '_allowed', return_value=True), patch.object(launcher, 'build_broker', return_value=IdentityBroker(MagicMock(), {})):
                with self.assertRaisesRegex(ValueError, 'separate-account broker is not supported'):
                    launcher.main(['session-broker', 'serve'])

    def test_broker_imports_without_grp(self):
        """S1R-35: the broker module must import where grp does not exist."""
        import os, subprocess, sys
        code = "import sys; sys.modules['grp'] = None; import agent_bridge.session_messaging.broker"
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p)}
        result = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
