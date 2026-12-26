"""The real Claude session check, against a temporary home and real files."""
import contextlib
import ctypes
import dataclasses
import itertools
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_bridge.session_messaging import broker as broker_module
from agent_bridge.session_messaging import launcher, registry, runner, session_store
from agent_bridge.session_messaging.broker import Process, ProcessTable, Provider
from agent_bridge.session_messaging.providers import (PROVIDER_CONFIG, claude_store, configured_providers,
                                                      default_providers)
from agent_bridge.session_messaging.registry import SessionRecord
from mac_wakes import as_mac_store

INSTALLED = '/opt/share/claude/versions/2.1.348'

ACCOUNT_HOME = session_store._account_home
SECONDS = 1798000000  # 2026-12-23 04:26:40 UTC
START = f'{SECONDS}.123456'


def ctime(seconds):
    return time.asctime(time.gmtime(seconds))


def process(pid=50, start=START, executable='/bin/claude'):
    return Process(pid, 1, start, executable, (executable,), '/work')


class TemporaryHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.sessions = self.home / '.claude' / 'sessions'
        self.sessions.mkdir(parents=True)
        for path in (self.home, self.home / '.claude', self.sessions):
            path.chmod(0o700)
        for name, value in (('_supported', True), ('_account_home', str(self.home))):
            patcher = patch.object(session_store, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        as_mac_store(self)

    def path(self, pid=50):
        return self.sessions / f'{pid}.json'

    def write(self, pid=50, sid='one', *, raw=None, **fields):
        data = {'pid': pid, 'sessionId': sid, 'procStart': ctime(SECONDS), **fields}
        path = self.path(pid)
        path.write_bytes(json.dumps(data).encode() if raw is None else raw)
        path.chmod(0o644)
        return path


@unittest.skipUnless(hasattr(os, 'geteuid'), 'POSIX ownership checks')
class SessionStoreTests(TemporaryHome):
    def read(self, value=None):
        return session_store.claude_session(value or process(), home=self.home)

    def test_valid_record(self):
        self.write()
        self.assertEqual(self.read(), 'one')

    def test_record_fields(self):
        for name, fields in (
                ('wrong pid', {'pid': 51}), ('text pid', {'pid': '50'}), ('float pid', {'pid': 50.0}),
                ('wrong start', {'procStart': ctime(SECONDS - 3600)}),
                ('one second late', {'procStart': ctime(SECONDS + 1)}),
                ('one second early', {'procStart': ctime(SECONDS - 1)}),
                ('other locale', {'procStart': 'Mi Dez 23 04:26:40 2026'}),
                ('wrong weekday', {'procStart': 'Mon Dec 23 04:26:40 2026'}),
                ('number start', {'procStart': SECONDS}),
                ('path id', {'sessionId': '../one'}), ('long id', {'sessionId': 'a' * 129}),
                ('number id', {'sessionId': 7})):
            with self.subTest(name):
                self.path().unlink(missing_ok=True)
                path = self.write()
                data = {**json.loads(path.read_bytes()), **fields}
                path.write_text(json.dumps(data))
                self.assertIsNone(self.read())

    def test_bool_pid(self):
        self.write(1, raw=json.dumps({'pid': True, 'sessionId': 'one', 'procStart': ctime(SECONDS)}).encode())
        self.assertIsNone(self.read(process(pid=1)))

    def test_space_padded_day(self):
        self.write(procStart=ctime(SECONDS - 20 * 86400))
        self.assertIn('  ', ctime(SECONDS - 20 * 86400))
        self.assertEqual(self.read(process(start=f'{SECONDS - 20 * 86400}.000000')), 'one')

    def test_bad_process_start(self):
        self.write()
        for start in ('', str(SECONDS), 'abc', f'{SECONDS}.1'):
            with self.subTest(start):
                self.assertIsNone(self.read(process(start=start)))

    def test_missing_oversized_truncated_and_undecodable(self):
        self.assertIsNone(self.read())
        good = self.write().read_bytes()
        for name, raw in (('oversized', good + b' ' * session_store.MAX_RECORD_BYTES),
                          ('truncated', good[:-4]), ('not an object', b'[1]'), ('empty', b''),
                          ('invalid utf-8', good[:-1] + b',"x":"\xff"}'),
                          ('duplicate key', good[:-1] + b',"sessionId":"two"}'),
                          ('deeply nested', b'[' * 60000)):
            with self.subTest(name):
                self.write(raw=raw)
                self.assertIsNone(self.read())

    def test_symlinked_file(self):
        real = self.write().rename(self.root / 'elsewhere.json')
        self.path().symlink_to(real)
        self.assertIsNone(self.read())

    def test_symlinked_folders(self):
        for folder in (self.sessions, self.home / '.claude'):
            with self.subTest(folder.name):
                self.write()
                moved = folder.rename(self.root / f'moved-{folder.name}')
                folder.symlink_to(moved)
                self.assertIsNone(self.read())
                folder.unlink()
                moved.rename(folder)
                self.assertEqual(self.read(), 'one')

    def test_hard_link(self):
        os.link(self.write(), self.root / 'second-name')
        self.assertIsNone(self.read())

    def test_fifo_does_not_hang(self):
        os.mkfifo(self.path(), 0o600)
        self.assertIsNone(self.read())

    def test_writable_by_others(self):
        self.write()
        for path, mode, good in ((self.path(), 0o664, 0o644), (self.path(), 0o646, 0o644),
                                 (self.sessions, 0o720, 0o700), (self.home / '.claude', 0o702, 0o700),
                                 (self.home, 0o770, 0o700)):
            with self.subTest(path=path.name, mode=oct(mode)):
                path.chmod(mode)
                self.assertIsNone(self.read())
                path.chmod(good)
                self.assertEqual(self.read(), 'one')

    def test_owned_by_another_account(self):
        self.write()
        with patch.object(session_store.os, 'geteuid', return_value=os.geteuid() + 1):
            self.assertIsNone(self.read())

    def test_other_platforms_fail_closed(self):
        self.write()
        with patch.object(session_store, '_supported', return_value=False):
            self.assertIsNone(self.read())

    def test_environment_is_ignored(self):
        other = self.root / 'other'
        (other / '.claude' / 'sessions').mkdir(parents=True)
        for path in (other, other / '.claude', other / '.claude' / 'sessions'):
            path.chmod(0o700)
        (other / '.claude' / 'sessions' / '50.json').write_text(json.dumps(
            {'pid': 50, 'sessionId': 'forged', 'procStart': ctime(SECONDS)}))
        (other / '.claude' / 'sessions' / '50.json').chmod(0o644)
        self.assertEqual(session_store.claude_session(process(), home=other), 'forged')
        self.write()
        # The real lookup, not the class-wide stand-in.
        account = SimpleNamespace(pw_dir=str(self.home))
        with patch.dict(os.environ, {'HOME': str(other), 'CLAUDE_CONFIG_DIR': str(other / '.claude')}), \
             patch.object(session_store, '_account_home', ACCOUNT_HOME), \
             patch('pwd.getpwuid', return_value=account):
            self.assertEqual(session_store.claude_session(process()), 'one')

    def test_relative_home_is_refused(self):
        self.write()
        self.assertIsNone(session_store.claude_session(process(), home=os.path.relpath(self.home)))

    def test_stale_record_with_reused_pid(self):
        self.write()  # left behind by a killed process
        later = process(start=f'{SECONDS + 60}.000001')
        self.assertIsNone(self.read(later))
        table = {50: later}
        store = claude_store(table)
        self.assertFalse(store('one', SessionRecord('claude', 'one', 50, 51, '/bin/claude', '/work', START)))
        self.assertFalse(store('one', SessionRecord('claude', 'one', 50, 51, '/bin/claude', '/work', later.start)))

    def test_another_program_in_the_same_process_is_not_the_verified_one(self):
        self.write()
        table = {50: process()}
        store, record = claude_store(table), SessionRecord('claude', 'one', 50, 51, '/bin/claude', '/work', START)
        self.assertTrue(store('one', record))
        table[50] = dataclasses.replace(process(), executable='/bin/claude (deleted)')  # Linux, after an update
        self.assertTrue(store('one', record))
        table[50] = dataclasses.replace(process(), executable='/tmp/claude')
        self.assertFalse(store('one', record))

    def test_a_program_that_changes_during_the_check_is_refused(self):
        self.write()
        seen = iter((process(), dataclasses.replace(process(), executable='/tmp/other')))
        store = claude_store(SimpleNamespace(get=lambda pid: next(seen)))
        self.assertFalse(store('one', SessionRecord('claude', 'one', 50, 51, '/bin/claude', '/work', START)))

    def test_no_session_id_never_matches(self):
        store = claude_store({50: process()})
        record = SessionRecord('claude', 'one', 50, 51, '/bin/claude', '/work', START)
        self.assertFalse(store(None, record))
        self.assertFalse(store('', record))

    def test_only_claude_gets_the_builtin_check(self):
        self.write()
        providers, _, _ = configured_providers(PROVIDER_CONFIG, {}, {50: process()})
        record = SessionRecord('codex', 'one', 50, 51, '/bin/claude', '/work', START)
        self.assertFalse(providers['codex'].store('one', record))
        self.assertIsNone(providers['codex'].session_of)
        self.assertTrue(providers['claude'].store('one', record))
        injected, _, _ = configured_providers(PROVIDER_CONFIG, {'claude': lambda sid, rec: False}, {50: process()})
        self.assertIsNone(injected['claude'].session_of)
        self.assertFalse(injected['claude'].store('one', record))

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS kernel start times')
    def test_real_process(self):
        child = subprocess.Popen(['/bin/sleep', '60'])
        try:
            table = ProcessTable()
            live = table.get(child.pid)
            self.assertIsNotNone(live)
            self.write(child.pid, procStart=ctime(int(live.start.split('.')[0])))
            store = claude_store(table)
            record = SessionRecord('claude', 'one', child.pid, 1, live.executable, '/work', live.start)
            self.assertEqual(self.read(live), 'one')
            self.assertTrue(store('one', record))
        finally:
            child.kill()
            child.wait()
        self.assertFalse(store('one', record))


@unittest.skipUnless(hasattr(os, 'geteuid'), 'POSIX ownership checks')
class BuiltBrokerTests(TemporaryHome):
    """Through build_broker with no injected store checks."""

    def setUp(self):
        super().setUp()
        self.cfg = {'state_dir': str(self.root / 'state'),
                    'verified_launch_paths': {'claude': {'tui': ['/bin/claude']}}}
        self.broker = launcher.build_broker(self.cfg, 8000)
        self.host = {1: Process(1, 0, '1', '/bin/sh', ('sh',), '/work')}
        processes = self.broker.processes
        processes.get = self.host.get
        processes.executable = lambda pid: self.host[pid].executable if pid in self.host else None
        processes.may_be_local = lambda pid: pid in self.host
        # Never ask the real kernel about the fake pids.
        processes.is_zombie = lambda pid: False
        processes.exec_identity = lambda pid: None

    def claude(self, pid, sid=None):
        self.host[pid] = process(pid)
        self.host[pid + 1] = Process(pid + 1, pid, '3', '/bin/sh', ('sh',), '/work')
        if sid is not None:
            self.write(pid, sid)

    def hook(self, pid, sid):
        return self.broker.start_hook(pid + 1, sid)

    def register_closed_target(self):
        self.claude(10, 'target')
        self.assertTrue(self.hook(10, 'target'))
        target = self.broker.registry.lookup_session('target')
        del self.host[10], self.host[11]
        self.path(10).unlink()
        return target

    def ownership(self, target):
        return self.broker.session_ownership(target, lambda: list(self.host))

    def test_registration(self):
        self.claude(10, 'target')
        self.assertTrue(self.hook(10, 'target'))
        self.assertEqual(self.broker.identity(11).session_id, 'target')

    def test_a_session_whose_hook_was_missed_signs_up_later(self):
        self.claude(10, 'target')
        sign_up = lambda pid=11: self.broker.dispatch(pid, {'action': 'register_session'})
        self.assertIn('call register_session', self.broker.dispatch(11, {'action': 'read_session_inbox'})['error'])
        self.assertIsNone(self.broker.registry.lookup_session('target'))
        cancelled = []
        self.broker.wake_lease, self.broker.cancel_sink = lambda session: True, cancelled.append
        self.assertEqual(sign_up(), {'ok': True, 'session_id': 'target'})
        self.assertEqual(set(cancelled), {'target'})  # a person's open session ends its wake
        self.assertTrue(self.broker.registry.is_opted_in('target'))
        # Cleared without a hook: the row follows the program's own record.
        self.write(10, 'after')
        self.assertEqual(sign_up()['session_id'], 'after')
        self.assertIsNone(self.broker.registry.lookup_session('target'))

    def test_a_late_sign_up_passes_the_same_checks(self):
        refused = lambda: self.assertFalse(self.broker.dispatch(11, {'action': 'register_session'})['ok'])
        self.claude(10)
        refused()  # no record of its own
        self.write(10, 'target')
        for change in ({'argv': ('claude', '-p')}, {'cwd': '/'}, {'executable': '/other/claude'}, {'start': '9.000000'}):
            with self.subTest(change=change):
                self.host[10] = dataclasses.replace(process(10), **change)
                refused()
        self.assertIsNone(self.broker.registry.lookup_session('target'))

    def test_a_hook_that_ends_during_the_slow_look_still_registers(self):
        self.claude(10, 'target')
        self.broker.look_first = lambda path: self.host.pop(11)
        self.assertTrue(self.hook(10, 'target'))
        self.assertEqual(self.broker.registry.lookup_session('target').provider_pid, 10)

    def test_a_program_that_changes_during_the_slow_look_does_not(self):
        self.claude(10, 'target')
        self.broker.look_first = lambda path: self.host.update({10: dataclasses.replace(process(10), start='9.000000')})
        self.assertFalse(self.hook(10, 'target'))
        for change in ({'executable': '/other/claude'}, {'cwd': '/elsewhere'}, {'argv': ('claude', '-p')}):
            with self.subTest(change=change):
                self.claude(10, 'target')
                self.broker.look_first = lambda path: self.host.update({10: dataclasses.replace(process(10), **change)})
                self.assertFalse(self.hook(10, 'target'))
                self.assertIsNone(self.broker.registry.lookup_session('target'))

    def test_a_late_sign_up_is_for_who_asked_before_the_slow_look(self):
        def reused():  # both numbers now belong to another open session
            self.host[10] = dataclasses.replace(process(10), start=f'{SECONDS + 60}.000001')
            self.write(10, 'other', procStart=ctime(SECONDS + 60))
        for name, change in (('session replaced', reused),
                             ('caller replaced', lambda: self.host.update({11: dataclasses.replace(self.host[11], start='9')})),
                             ('caller gone', lambda: self.host.pop(11)),
                             ('folder changed', lambda: self.host.update({10: dataclasses.replace(self.host[10], cwd='/elsewhere')}))):
            with self.subTest(name):
                self.claude(10, 'target')
                self.broker.look_first = lambda path: change()
                answer = self.broker.dispatch(11, {'action': 'register_session'})
                self.assertFalse(answer['ok'])
                self.assertIn('Try once more', answer['error'])
                for session in ('target', 'other'):
                    self.assertIsNone(self.broker.registry.lookup_session(session))

    def test_a_late_sign_up_is_never_for_who_has_the_number_next(self):
        """The caller's number passes to another session right after each step."""
        for step in ('_look_first', 'identity', '_sign_up_late'):
            with self.subTest(step):
                self.broker.registry.remove_stale_pid(10, START)
                self.claude(10, 'target')
                self.claude(20, 'other')
                original = getattr(self.broker, step)

                def then_reused(*args, **kwargs):
                    if step == '_sign_up_late':
                        self.host[11] = dataclasses.replace(self.host[11], ppid=20, start='9')
                    result = original(*args, **kwargs)
                    self.host[11] = dataclasses.replace(self.host[11], ppid=20, start='9')
                    return result
                with patch.object(self.broker, step, then_reused):
                    self.assertFalse(self.broker.dispatch(11, {'action': 'register_session'}).get('session_id') == 'other')
                self.assertIsNone(self.broker.registry.lookup_session('other'))

    def test_a_late_sign_up_is_never_for_the_chat_switched_to(self):
        """The same Claude moves on to another chat before or after each step."""
        request = {'action': 'register_session', 'arguments': {'label': 'first'}}
        for hooked in (False, True):
            for step in ('lock', '_look', '_look_first', 'identity', '_sign_up_late'):
                with self.subTest(step, hooked=hooked):
                    with contextlib.closing(sqlite3.connect(self.broker.registry.path)) as db, db:
                        db.execute('DELETE FROM sessions')
                    self.claude(10, 'target')
                    broker, moved = self.broker, []

                    def move():
                        if not moved:
                            moved.append(1)
                            self.write(10, 'other')
                            if hooked:
                                self.assertTrue(broker.start_hook(11, 'other'))

                    class Waits:
                        def __enter__(_):
                            broker.lock = lock
                            move()
                            return lock.__enter__()

                        def __exit__(_, *args):
                            return lock.__exit__(*args)
                    lock = broker.lock
                    if step == 'lock':
                        broker.lock = Waits()
                        answer = broker.dispatch(11, request)
                    else:
                        original = getattr(broker, step)

                        def then_moves(*args, **kwargs):
                            result = original(*args, **kwargs)
                            move()
                            return result
                        with patch.object(broker, step, then_moves):
                            answer = broker.dispatch(11, request)
                    self.assertTrue(moved)
                    self.assertNotEqual(answer.get('session_id'), 'other')
                    self.assertFalse(broker.registry.is_opted_in('other'))

    def test_a_session_that_closed_meanwhile_cancels_nothing(self):
        self.claude(10, 'target')
        cancelled, broker = [], self.broker
        broker.wake_lease, broker.cancel_sink = lambda session: True, cancelled.append
        lock = broker.lock

        class Waits:  # Claude ends while the request waits; its file stays
            def __enter__(_):
                if self.host.pop(10, None):
                    cancelled.clear()  # what was asked for while it was open
                return lock.__enter__()

            def __exit__(_, *args):
                return lock.__exit__(*args)
        broker.lock = Waits()
        self.assertFalse(broker.dispatch(11, {'action': 'register_session'})['ok'])
        self.assertEqual(cancelled, [])

    def test_a_wake_gives_way_while_another_session_holds_the_lock(self):
        for request in ({'action': 'start_hook', 'session_id': 'target'}, {'action': 'register_session'}):
            with self.subTest(request['action']):
                self.claude(10, 'target')
                gave_way = threading.Event()
                self.broker.wake_lease = lambda session: True
                self.broker.cancel_sink = lambda session: gave_way.set()
                asks = threading.Thread(target=self.broker.dispatch, args=(11, request))
                with self.broker.lock:
                    asks.start()
                    self.assertTrue(gave_way.wait(5))
                asks.join()

    def test_the_person_hears_of_the_wake_although_signing_up_waits(self):
        self.claude(10, 'target')
        self.broker.wake_lease = lambda session: True
        self.broker.cancel_sink = lambda session: None
        answers, held = [], threading.Event()
        ask = threading.Thread(target=lambda: (answers.append(
            self.broker.dispatch(11, {'action': 'start_hook', 'session_id': 'target'})), held.set()))
        with self.broker.lock:
            ask.start()
            self.assertTrue(held.wait(2))  # long before the hook gives up
        ask.join()
        for thread in threading.enumerate():  # it goes on after the answer
            if thread.name == 'session-start':
                thread.join()
        self.assertEqual(answers, [{'ok': False, 'wake_running': True}])

    def test_a_wake_found_late_is_still_told_in_time(self):
        self.claude(10, 'target')
        self.broker.cancel_sink = lambda session: None
        slow, held, answers = threading.Event(), threading.Event(), []
        self.broker.wake_lease = lambda session: slow.wait(5)
        ask = threading.Thread(target=lambda: (answers.append(
            self.broker.dispatch(11, {'action': 'start_hook', 'session_id': 'target'})), held.set()))
        with patch.object(broker_module, 'NOTICE_SECONDS', 0.1), self.broker.lock:
            ask.start()
            self.assertFalse(held.wait(0.3))
            slow.set()
            self.assertTrue(held.wait(2))
        ask.join()
        for thread in threading.enumerate():
            if thread.name == 'session-start':
                thread.join()
        self.assertEqual(answers, [{'ok': False, 'wake_running': True}])

    def test_signing_out_during_a_read_stops_it(self):
        self.claude(10, 'mine')
        self.claude(20, 'sender')
        ask = lambda pid, action, **args: self.broker.dispatch(pid, {'action': action, 'arguments': args})
        for pid in (11, 21):
            self.assertTrue(ask(pid, 'register_session')['ok'])
        self.broker.switches = None  # not off
        mine, messages = self.broker.registry.lookup_session('mine'), self.broker.messages
        with patch.object(self.broker, '_open_now', lambda session: 'closed'):
            sent = ask(21, 'send_session_message', target='mine', body='hello', classification='internal',
                       thread='t', kind='notice')['message_id']
        for step, action, args in (('inbox', 'read_session_inbox', {}), ('thread', 'read_session_thread', {'thread': 't'}),
                                   ('thread', 'read_session_thread', {'thread': 't', 'message_id': sent}),
                                   ('_screen', 'read_session_thread', {'thread': 't', 'message_id': sent})):
            with self.subTest(step=step, args=args):
                self.broker.registry.opt_in(mine)
                real = getattr(messages, step)

                def out(*given, **named):
                    self.broker.registry.opt_out(mine)
                    return real(*given, **named)
                with patch.object(messages, step, out):
                    answer = ask(11, action, **args)
                self.assertFalse(answer['ok'])
                self.assertIn('register_session', answer['error'])
        self.broker.registry.opt_in(mine)

        def refuse(*given):
            self.broker.registry.opt_out(mine)
            return SimpleNamespace(accepted=False, digest='', reason='secret')
        with patch.object(messages, '_screen', refuse):
            self.assertFalse(ask(11, 'read_session_thread', thread='t', message_id=sent)['ok'])
        self.broker.registry.opt_in(mine)
        self.assertEqual([row['id'] for row in ask(11, 'read_session_inbox')['messages']], [sent])  # still unread

    def test_a_chat_that_is_signed_out_reads_nothing(self):
        self.claude(10, 'mine')
        self.claude(20, 'sender')
        ask = lambda pid, action, **args: self.broker.dispatch(pid, {'action': action, 'arguments': args})
        for pid in (11, 21):
            self.assertTrue(ask(pid, 'register_session')['ok'])
        target = self.broker.registry.lookup_session('mine')
        self.broker.switches = None  # not off
        with patch.object(self.broker, '_open_now', lambda session: 'closed'):
            sent = ask(21, 'send_session_message', target='mine', body='hello', classification='internal',
                       thread='t', kind='notice')
        self.assertTrue(ask(11, 'read_session_inbox')['messages'])
        self.broker.registry.opt_out(target)
        self.assertFalse(ask(11, 'read_session_inbox')['ok'])
        self.assertFalse(ask(11, 'read_session_thread', thread='t', message_id=sent['message_id'])['ok'])
        self.assertTrue(ask(11, 'register_session')['ok'])
        self.assertIn('hello', ask(11, 'read_session_thread', thread='t', message_id=sent['message_id'])['message'])

    def test_the_cancel_is_written_before_the_hook_is_answered(self):
        broker, state = self.broker, Path(self.cfg['state_dir'])
        self.claude(10, 'target')
        with patch('agent_bridge.session_messaging.lifecycle.probe_active_wake', return_value='wake-1'):
            broker = launcher.build_broker(self.cfg, 8000)
            broker.processes.get = self.host.get
            self.assertTrue(broker.dispatch(11, {'action': 'start_hook', 'session_id': 'target'})['wake_running'])
        with contextlib.closing(sqlite3.connect(state / 'cancel.db')) as db:
            self.assertEqual(set(db.execute('SELECT session, wake FROM cancel_requests_v2')), {('target', 'wake-1')})

    def test_a_request_is_only_for_the_chat_that_asked(self):
        self.claude(10, 'target')
        self.assertTrue(self.broker.dispatch(11, {'action': 'register_session'})['ok'])
        lock, broker = self.broker.lock, self.broker

        class Waits:  # the same Claude moves on to another chat meanwhile
            def __enter__(_):
                broker.lock = lock
                self.write(10, 'other')
                broker.start_hook(11, 'other')
                return lock.__enter__()

            def __exit__(_, *args):
                return lock.__exit__(*args)
        broker.lock = Waits()
        self.assertFalse(broker.dispatch(11, {'action': 'read_session_inbox', 'arguments': {}})['ok'])
        self.assertEqual(broker.registry.lookup_session_by_pid(10).session_id, 'other')

    def test_a_chat_whose_program_an_update_removed_still_ends_a_wake(self):
        self.claude(10, 'target')
        self.host[10] = dataclasses.replace(self.host[10], executable='/bin/claude (deleted)')
        cancelled = []
        self.broker.wake_lease, self.broker.cancel_sink = lambda session: True, cancelled.append
        self.assertEqual(self.broker.dispatch(11, {'action': 'start_hook', 'session_id': 'target'}),
                         {'ok': False, 'wake_running': True})  # not verified, so not signed up
        self.assertEqual(set(cancelled), {'target'})

    def test_a_program_that_changed_does_not_read_as_an_open_chat(self):
        self.claude(10, 'mine')
        self.assertTrue(self.broker.start_hook(11, 'mine'))
        self.assertEqual(self.broker._open_now('mine'), 'open')
        self.host[10] = dataclasses.replace(self.host[10], executable='/bin/zsh')
        with patch('agent_bridge.session_messaging.tracker.enumerate_pids', lambda: []):
            self.assertNotEqual(self.broker._open_now('mine'), 'open')
        target = self.register_closed_target()
        self.claude(30, 'target')
        self.assertTrue(self.broker._held_open(target, lambda: [30]))
        self.host[30] = dataclasses.replace(process(30), executable='/bin/zsh')
        self.broker.processes.executable = lambda pid: '/bin/claude'  # read just before
        self.assertFalse(self.broker._held_open(target, lambda: [30]))

    def test_a_late_sign_up_ends_the_wake_before_the_slow_look(self):
        self.claude(10, 'target')
        cancelled, seen = [], []
        self.broker.wake_lease, self.broker.cancel_sink = lambda session: True, cancelled.append
        self.broker.look_first = lambda path: seen.extend(cancelled)
        self.assertTrue(self.broker.dispatch(11, {'action': 'register_session'})['ok'])
        self.assertEqual(seen, ['target'])

    def test_a_hook_does_not_report_another_sessions_wake(self):
        self.claude(10, 'mine')
        self.claude(20, 'other')
        self.broker.wake_lease = lambda session: session == 'other'

        def look(path):
            # Its hook has noted its wake, and is still looking itself.
            hook = threading.Thread(target=self.broker._start, args=(21, 'other'))
            self.broker.look_first = None
            hook.start()
            hook.join()
            del self.host[10]
        self.broker.look_first = look
        self.assertEqual(self.broker.dispatch(11, {'action': 'start_hook', 'session_id': 'mine'}), {'ok': False})

    def test_a_process_nobody_knows_does_not_hide_an_open_chat(self):
        target = self.register_closed_target()
        self.claude(5)  # judged first, and holds no session of its own
        self.claude(30)
        order = lambda: sorted(self.host)
        with patch('agent_bridge.session_messaging.tracker.enumerate_pids', order):
            self.assertEqual(self.broker._open_now('target'), 'unknown')
            self.write(30, 'target')  # reopened, and its hook is not here yet
            self.assertEqual(self.broker._ownership(target, order), 'unknown')
            self.assertEqual(self.broker.session_ownership(target, order), 'open')
            self.assertEqual(self.broker._open_now('target'), 'open')
            # Also when an update removed its program, which Linux reports so.
            self.host[30] = dataclasses.replace(self.host[30], executable='/bin/claude (deleted)')
            paths = self.broker.processes.executable
            self.broker.processes.executable = lambda pid: None if pid == 30 else paths(pid)
            self.assertEqual(self.broker._open_now('target'), 'open')

    def test_a_resume_is_announced_before_the_slow_look(self):
        seen = []
        self.claude(10, 'before')
        self.broker.look_first = lambda path: seen.extend(n.session_id for n in self.broker.registry.announcements())
        self.assertFalse(self.hook(10, 'target'))
        self.assertEqual(seen, ['target'])

    def test_an_open_chat_is_not_sent_to_by_claude(self):
        target = self.register_closed_target()
        with contextlib.closing(sqlite3.connect(self.broker.registry.path)) as db, db:
            db.execute("UPDATE sessions SET opted_in=1 WHERE session_id='target'")
        self.broker.switches = None  # as if turned on
        self.claude(20, 'sender')
        self.broker.dispatch(21, {'action': 'register_session'})
        send = lambda kind='question': self.broker.dispatch(21, {'action': 'send_session_message', 'arguments': {
            'target': 'target', 'body': 'hello', 'classification': 'synthetic', 'thread': 'x', 'kind': kind}})
        with patch('agent_bridge.session_messaging.tracker.enumerate_pids', lambda: list(self.host)):
            self.assertIn('closed', send()['delivery'])
            self.claude(30, 'target')
            answer = send()
            self.assertFalse(answer['ok'])
            self.assertIn('SendMessage', answer['error'])
            del self.host[30], self.host[31]
            with patch.object(self.broker, 'session_ownership', return_value='unknown'):
                self.assertIn('could not be told', send()['delivery'])
        self.assertEqual(len(self.broker.messages.pending_wakes()), 2)
        now = time.time()
        self.broker.messages.clock = lambda: now + 86401
        page = self.broker.dispatch(21, {'action': 'read_session_inbox'})
        self.assertEqual([row['target'] for row in page['not_delivered']], [target.session_id] * 2)
        self.claude(50, 'third')
        self.broker.dispatch(51, {'action': 'register_session'})
        self.assertNotIn('not_delivered', self.broker.dispatch(51, {'action': 'read_session_inbox'}))
        self.broker.messages.clock = lambda: now + 4 * 86400
        self.assertNotIn('not_delivered', self.broker.dispatch(21, {'action': 'read_session_inbox'}))

    def test_a_claude_inside_another_does_not_sign_up_as_it(self):
        self.claude(10, 'target')
        self.host[12] = dataclasses.replace(process(12), ppid=11)  # no record of its own
        self.host[13] = Process(13, 12, '3', '/bin/sh', ('sh',), '/work')
        self.assertFalse(self.broker.dispatch(13, {'action': 'register_session'})['ok'])
        self.assertIsNone(self.broker.registry.lookup_session('target'))

    def test_a_running_wake_does_not_hide_an_open_chat(self):
        self.broker.switches = None  # as if turned on
        for pid, name in ((20, 'sender'), (30, 'target')):
            self.claude(pid, name)
            self.assertTrue(self.broker.dispatch(pid + 1, {'action': 'register_session'})['ok'])
        self.host[40] = dataclasses.replace(process(40), argv=('claude', '-p'))  # a wake has no record
        with patch('agent_bridge.session_messaging.tracker.enumerate_pids', lambda: sorted(self.host, reverse=True)):
            answer = self.broker.dispatch(21, {'action': 'send_session_message', 'arguments': {
                'target': 'target', 'body': 'hello', 'classification': 'synthetic', 'thread': 'x', 'kind': 'question'}})
        self.assertIn('SendMessage', answer.get('error', ''))
        self.assertEqual(self.broker.messages.pending_wakes(), [])

    @patch('agent_bridge.session_messaging.tracker.enumerate_pids', lambda: [])
    def test_a_refused_message_says_why(self):
        self.register_closed_target()
        with contextlib.closing(sqlite3.connect(self.broker.registry.path)) as db, db:
            db.execute("UPDATE sessions SET opted_in=1 WHERE session_id='target'")
        self.broker.switches = None  # as if turned on
        self.claude(20, 'sender')
        self.broker.dispatch(21, {'action': 'register_session'})
        base = {'target': 'nobody', 'body': 'hello', 'classification': 'synthetic', 'thread': 'x', 'kind': 'question'}
        for change, reason in (({}, 'not signed up'), ({'kind': 'chat'}, 'kind must be'), ({'extra': '1'}, 'unknown argument'),
                               ({'target': 'target', 'thread': 'a b'}, 'thread takes only'), ({'body': 5}, 'body has the wrong type')):
            with self.subTest(change=change):
                answer = self.broker.dispatch(21, {'action': 'send_session_message', 'arguments': {**base, **change}})
                self.assertIn(reason, answer['error'])

    def test_registration_needs_a_matching_record(self):
        self.claude(10)
        self.assertFalse(self.hook(10, 'target'))
        self.write(10, 'other')
        self.assertFalse(self.hook(10, 'target'))
        self.assertIsNone(self.broker.registry.lookup_session('target'))

    def test_closed_beside_another_recorded_claude(self):
        target = self.register_closed_target()
        self.claude(20, 'other')
        self.assertEqual(self.ownership(target), 'closed')
        self.assertIsNone(self.broker.last_block)

    def restarted(self, sid, parent_sid=None, argv=('claude',)):
        """Pid 20 restarted itself into its child 30, as Claude does on Windows."""
        self.claude(20, parent_sid)
        self.claude(30, sid)
        self.host[20] = Process(20, 1, START, '/bin/claude', argv, '/work')
        self.host[30] = Process(30, 20, START, '/bin/claude', ('claude',), '/work')

    def test_a_session_that_restarted_itself_registers_on_windows_only(self):
        self.restarted('target')
        self.assertFalse(self.hook(30, 'target'))
        with patch.object(broker_module, 'sys', SimpleNamespace(platform='win32')):
            self.assertTrue(self.hook(30, 'target'))

    def test_a_session_started_by_another_is_still_nested(self):
        for parent_sid, argv in (('other', ('claude',)), (None, ('claude', '-p'))):
            with self.subTest(argv=argv), patch.object(broker_module, 'sys', SimpleNamespace(platform='win32')):
                self.path(20).unlink(missing_ok=True)
                self.restarted('target', parent_sid, argv)
                self.assertFalse(self.hook(30, 'target'))

    def test_what_a_restarted_session_left_does_not_block_on_windows(self):
        target = self.register_closed_target()
        self.restarted('other')
        self.assertEqual(self.ownership(target), 'unknown')  # a restart keeps the process here
        with patch.object(broker_module, 'sys', SimpleNamespace(platform='win32')):
            self.assertEqual(self.ownership(target), 'closed')
            self.write(30, 'target')
            self.assertEqual(self.ownership(target), 'open')
            self.path(30).unlink()  # neither can say what it holds
            self.assertEqual(self.ownership(target), 'unknown')

    def test_a_session_that_restarted_twice_into_a_versioned_program(self):
        target = self.register_closed_target()
        self.restarted(None)
        self.claude(40, 'other')
        versioned = '/home/me/.local/share/claude/versions/2.1.300'
        self.host[40] = Process(40, 30, START, versioned, (versioned,), '/work')
        with patch.object(broker_module, 'sys', SimpleNamespace(platform='win32')):
            self.assertEqual(self.ownership(target), 'closed')

    def test_a_versioned_program_being_opened_is_no_helper(self):
        target = self.register_closed_target()
        self.claude(20, 'other')
        versioned = '/home/me/.local/share/claude/versions/2.1.300'
        for platform in ('darwin', 'linux', 'win32'):
            for argv0, expected in ((versioned, 'unknown'), ('claude', 'unknown'), ('rg', 'closed')):
                self.host[30] = Process(30, 20, START, versioned, (argv0, '--resume', 'target'), '/work')
                with self.subTest(platform=platform, argv0=argv0), \
                        patch.object(broker_module, 'sys', SimpleNamespace(platform=platform)):
                    self.assertEqual(self.ownership(target), expected)

    def test_a_helper_of_a_recorded_session_does_not_block(self):
        target = self.register_closed_target()
        self.claude(20, 'other')
        self.host[30] = Process(30, 20, START, '/bin/claude', ('rg', '--server'), '/work')
        self.assertEqual(self.ownership(target), 'closed')
        self.write(20, 'target')
        self.assertEqual(self.ownership(target), 'open')
        self.path(20).unlink()
        self.assertEqual(self.ownership(target), 'unknown')
        self.write(20, 'other')
        self.host[30] = Process(30, 1, START, '/bin/claude', ('rg', '--server'), '/work')
        self.assertEqual(self.ownership(target), 'unknown')

    def test_open_when_a_record_names_the_target(self):
        target = self.register_closed_target()
        self.claude(20, 'target')
        self.assertEqual(self.ownership(target), 'open')

    def test_unknown_without_a_valid_record(self):
        target = self.register_closed_target()
        self.claude(20)
        self.assertEqual(self.ownership(target), 'unknown')
        self.assertEqual(self.broker.last_block, (20, 'unregistered'))
        self.write(20, 'other', procStart=ctime(SECONDS + 1))
        self.assertEqual(self.ownership(target), 'unknown')
        self.write(20, 'other')
        self.assertEqual(self.ownership(target), 'closed')
        self.assertIsNone(self.broker.last_block)

    def test_stale_registration_without_a_record_blocks(self):
        target = self.register_closed_target()
        self.claude(20, 'other')
        self.assertTrue(self.hook(20, 'other'))
        self.path(20).unlink()
        self.assertEqual(self.ownership(target), 'unknown')
        self.assertEqual(self.broker.last_block, (20, 'session_unconfirmed'))

    def test_changed_target_row_is_unknown(self):
        target = self.register_closed_target()
        changed = SessionRecord(**{**target.__dict__, 'cwd': '/elsewhere'})
        self.assertEqual(self.ownership(changed), 'unknown')
        self.assertEqual(self.broker.last_block, (None, 'target_unverified'))

    def test_process_replaced_during_the_read(self):
        target = self.register_closed_target()
        self.claude(20, 'other')
        for change in ({'start': f'{SECONDS}.999999'}, {'executable': '/bin/other'}):
            with self.subTest(change=change):
                self.claude(20, 'other')
                later = Process(**{**self.host[20].__dict__, **change})
                reads = itertools.cycle((self.host[20], later))
                with patch.object(self.broker.processes, 'get', lambda pid: next(reads) if pid == 20 else self.host.get(pid)), \
                     patch.object(session_store, '_read_record', return_value=self.path(20).read_bytes()):
                    self.assertEqual(self.broker.session_ownership(target, lambda: [20]), 'unknown')
                self.assertEqual(self.broker.last_block, (20, 'process_changed'))

    def test_wake_exemption_needs_pid_and_start(self):
        target = self.register_closed_target()
        self.claude(20)
        self.broker.wake_exempt = lambda pid, start: (pid, start) == (20, 'another start')
        self.assertEqual(self.ownership(target), 'unknown')
        self.broker.wake_exempt = lambda pid, start: (pid, start) == (20, START)
        self.assertEqual(self.ownership(target), 'closed')
        # A record naming the target still wins over the exemption.
        self.write(20, 'target')
        self.assertEqual(self.ownership(target), 'open')

    def test_installer_path_registers_and_reads_open(self):
        self.broker.verified = {('claude', 'tui'): [INSTALLED]}
        self.claude(10, 'target')
        self.host[10] = process(10, executable=INSTALLED)
        self.assertTrue(self.hook(10, 'target'))
        target = self.broker.registry.lookup_session('target')
        self.assertEqual(target.launch_path, INSTALLED)
        self.assertEqual(self.ownership(target), 'open')

    def test_a_process_caught_exiting_is_looked_at_again(self):
        target = self.register_closed_target()
        processes, looks = self.broker.processes, []
        processes.executable = lambda pid: None
        processes.may_be_local = lambda pid: len(looks) < 2  # then it is gone
        self.broker.sleep = looks.append
        self.assertEqual(self.broker.session_ownership(target, lambda: [30]), 'closed')
        self.assertEqual(len(looks), 2)
        # One that stays unreadable still blocks, after a bounded wait.
        looks.clear()
        processes.may_be_local = lambda pid: True
        self.assertEqual(self.broker.session_ownership(target, lambda: [30]), 'unknown')
        self.assertEqual(len(looks), broker_module.SCAN_LOOKS - 1)
        # A pid that turns out to be Claude holding the target is open.
        looks.clear()
        self.claude(30, 'target')
        processes.executable = lambda pid: '/bin/claude' if looks else None
        self.assertEqual(self.broker.session_ownership(target, lambda: [30]), 'open')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS process arguments')
    def test_real_empty_argument_is_read(self):
        args = [sys.executable, '-c', 'import time; time.sleep(60)', '', 'last']
        child = subprocess.Popen(args)
        try:
            table, deadline = ProcessTable(), time.monotonic() + 30
            # Python may hand over to another program file once.
            while time.monotonic() < deadline:
                found = table.get(child.pid)
                if found is not None and found.argv[-2:] == ('', 'last'):
                    break
                time.sleep(0.05)
            self.assertEqual(found.argv[-2:], ('', 'last'))
        finally:
            child.kill()
            child.wait()

    def scan_without_path(self, target):
        """Ownership when pid 30 is alive and has no executable path."""
        self.broker.processes.executable = lambda pid: None
        self.broker.processes.may_be_local = lambda pid: True
        return self.broker.session_ownership(target, lambda: [30])

    def test_process_without_a_path(self):
        target = self.register_closed_target()
        processes = self.broker.processes
        other = ('/Apps/Helper.app/Helper', 'Helper', ('Helper',))
        cases = (
            ('another program', False, other, 'closed'),
            ('zombie', True, None, 'closed'),
            ('nothing readable', False, None, 'unknown'),
            ('no exec path', False, ('', 'Helper', ('Helper',)), 'unknown'),
            ('zombie answer not positive', None, None, 'unknown'),
            ('deleted claude by exec path', False, ('/bin/claude', 'x', ('x',)), 'unknown'),
            ('deleted installed claude', False, (INSTALLED, 'x', ('2.1.348',)), 'unknown'),
            ('deleted claude by argv0', False, ('/opt/alias', '/usr/bin/claude', ('x',)), 'unknown'),
            ('deleted claude by short name', False, ('/opt/alias', 'x', ('claude',)), 'unknown'),
        )
        for name, zombie, identity, expected in cases:
            with self.subTest(name):
                processes.is_zombie = lambda pid: zombie
                processes.exec_identity = lambda pid: identity
                self.assertEqual(self.scan_without_path(target), expected)
                self.assertEqual(self.broker.last_block,
                                 None if expected == 'closed' else (30, 'unreadable_executable'))

        def fail(pid):
            raise OSError('unavailable')
        processes.is_zombie = processes.exec_identity = fail
        self.assertEqual(self.scan_without_path(target), 'unknown')

    def real_scan(self, table, pid):
        target = self.register_closed_target()
        self.broker.processes = table
        return self.broker.session_ownership(target, lambda: [pid])

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS zombie state')
    def test_real_zombie(self):
        table = ProcessTable()
        child = subprocess.Popen(['/bin/sleep', '60'])
        try:
            self.assertFalse(table.is_zombie(child.pid))
            child.kill()
            # Not reaped until the finally block, so it stays a zombie.
            deadline = time.monotonic() + 30
            while not table.is_zombie(child.pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(table.is_zombie(child.pid))
            self.assertIsNone(table.executable(child.pid))
            self.assertTrue(table.may_be_local(child.pid))
            self.assertEqual(self.real_scan(table, child.pid), 'closed')
        finally:
            child.kill()
            child.wait()
        self.assertFalse(table.is_zombie(child.pid))

    def deleted_child(self, name):
        """A running child, named ``name``, whose program file is then removed."""
        table = ProcessTable()
        # A plain system program, re-signed ad hoc so the copy may run, then
        # other programs that might run from a new location.
        candidates = [('/bin/sleep', ['60']), (shutil.which('node'), ['-e', 'setTimeout(() => {}, 60000)']),
                      (str(Path(sys.executable).resolve()), ['-c', 'import time; time.sleep(60)'])]
        for number, (source, args) in enumerate(candidates):
            if source is None or not Path(source).is_file():
                continue
            folder = self.root / f'program-{number}'
            folder.mkdir()
            program = folder / name
            shutil.copy(source, program)
            program.chmod(0o700)
            if source == '/bin/sleep' and Path('/usr/bin/codesign').is_file():
                subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(program)],
                               capture_output=True, timeout=60)
            try:
                child = subprocess.Popen([str(program), *args], stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
            except OSError:
                continue

            def stop(child=child):
                child.kill()
                child.wait()
            self.addCleanup(stop)
            time.sleep(1)
            # A launcher stub would hand over to another file: not this test.
            path = table.executable(child.pid) if child.poll() is None else None
            if path is not None and os.path.samefile(path, program):
                program.unlink()
                return table, child
        self.skipTest('macOS refused to run a copied program')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS exec path')
    def test_real_deleted_program(self):
        table, child = self.deleted_child('helper')
        self.assertIsNone(table.executable(child.pid))
        self.assertFalse(table.is_zombie(child.pid))
        self.assertEqual(Path(table.exec_identity(child.pid)[0]).name, 'helper')
        self.assertEqual(self.real_scan(table, child.pid), 'closed')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS exec path')
    def test_real_deleted_claude_still_blocks(self):
        table, child = self.deleted_child('claude')
        self.assertIsNone(table.executable(child.pid))
        self.assertEqual(self.real_scan(table, child.pid), 'unknown')
        self.assertEqual(self.broker.last_block, (child.pid, 'unreadable_executable'))

    def test_coordinator_wires_the_tracker(self):
        root = Path(self.broker.registry.path).parent
        self.assertFalse(self.broker.wake_exempt(20, START))
        (root / 'tracker.db').touch(mode=0o600)
        coordinator = launcher._coordinator(self.broker, root, self.cfg, {})
        self.addCleanup(coordinator.lifecycle.close)
        tree = coordinator.lifecycle.processes
        self.assertEqual(self.broker.wake_exempt, tree.launched_by_us)
        self.assertFalse(self.broker.wake_exempt(20, START))
        self.claude(20)
        tree.marker_source.marker_for = lambda value: 'marker'
        tree.table = self.broker.processes
        tree.bind_launch('wake', 20)
        self.assertTrue(self.broker.wake_exempt(20, START))
        self.assertFalse(self.broker.wake_exempt(20, f'{SECONDS}.000000'))
        tree.sleep = lambda seconds: None
        # A survivor keeps the entry; a confirmed empty tree drops it.
        with patch.object(tree, 'find', return_value=['survivor']):
            self.assertFalse(tree.confirm_none_survive('wake'))
        self.assertTrue(self.broker.wake_exempt(20, START))
        with patch.object(tree, 'find', return_value=[]):
            self.assertTrue(tree.confirm_none_survive('another wake'))
            self.assertTrue(self.broker.wake_exempt(20, START))
            self.assertTrue(tree.confirm_none_survive('wake'))
        self.assertFalse(self.broker.wake_exempt(20, START))
        self.assertEqual(tree.launched, {})

    def test_clear_replaces_the_row_opted_out(self):
        self.claude(10, 'before')
        self.assertTrue(self.hook(10, 'before'))
        self.broker.registry.opt_in(self.broker.identity(11), 'safe')
        self.write(10, 'after')
        self.assertTrue(self.hook(10, 'after'))
        self.assertIsNone(self.broker.registry.lookup_session('before'))
        self.assertEqual(self.broker.identity(11).session_id, 'after')
        self.assertFalse(self.broker.registry.is_opted_in('after'))

    def test_second_id_without_a_record_is_refused(self):
        self.claude(10, 'before')
        self.assertTrue(self.hook(10, 'before'))
        old = self.broker.registry.lookup_session('before')
        for sid in ('after', None, 'before'):
            with self.subTest(sid=sid):
                self.assertFalse(self.hook(10, sid))
                self.assertEqual(self.broker.registry.audit.records()[-1]['reason'], 'suspected_forgery')
                self.assertEqual(self.broker.registry.lookup_session('before'), old)
        self.path(10).unlink()
        self.assertFalse(self.hook(10, 'after'))
        self.assertEqual(self.broker.registry.lookup_session('before'), old)

    def test_failed_replacement_keeps_the_old_row(self):
        self.claude(10, 'before')
        self.assertTrue(self.hook(10, 'before'))
        self.claude(20, 'taken')
        self.assertTrue(self.hook(20, 'taken'))
        self.write(10, 'taken')
        self.assertFalse(self.hook(10, 'taken'))
        self.assertEqual(self.broker.registry.lookup_session('before').provider_pid, 10)
        self.assertEqual(self.broker.registry.lookup_session('taken').provider_pid, 20)


@unittest.skipUnless(hasattr(os, 'geteuid'), 'POSIX ownership checks')
class ResumeAnnouncementTests(TemporaryHome):
    """/resume: the hook runs while the record still holds the old id."""

    claude = BuiltBrokerTests.claude
    hook = BuiltBrokerTests.hook
    register_closed_target = BuiltBrokerTests.register_closed_target

    def setUp(self):
        super().setUp()
        self.cfg = {'state_dir': str(self.root / 'state'),
                    'verified_launch_paths': {'claude': {'tui': ['/bin/claude'], 'headless': ['/bin/claude']}}}
        self.host = {1: Process(1, 0, '1', '/bin/sh', ('sh',), '/work')}
        self.broker = self.second_broker()
        self.now = 1000.0
        self.sunk = []
        self.broker.clock = lambda: self.now
        self.broker.cancel_sink = self.sunk.append
        self.broker.wake_lease = lambda session: True
        self.worker = self.second_broker()
        self.target = self.register_closed_target()
        self.claude(20, 'before')
        self.assertTrue(self.hook(20, 'before'))
        self.broker.registry.opt_in(self.broker.identity(21), 'safe')
        self.sunk.clear()

    def second_broker(self):
        """Another broker process's view of the same state folder."""
        broker = launcher.build_broker(self.cfg, 8000)
        processes = broker.processes
        processes.get = self.host.get
        processes.executable = lambda pid: self.host[pid].executable if pid in self.host else None
        processes.may_be_local = lambda pid: pid in self.host
        processes.is_zombie = lambda pid: False
        processes.exec_identity = lambda pid: None
        broker.registry.pid_absent = lambda pid: pid not in self.host
        broker.clock = lambda: getattr(self, 'now', 1000.0)
        return broker

    def ownership(self, broker=None, pids=None):
        broker = broker or self.worker
        return broker.session_ownership(self.target, lambda: list(self.host) if pids is None else pids)

    def resume(self):
        response = self.broker.dispatch(21, {'action': 'start_hook', 'session_id': 'target'})
        self.assertEqual(self.broker.registry.audit.records()[-1]['reason'], 'suspected_forgery')
        return response

    def test_announces_cancels_and_reads_open_elsewhere_then_confirms(self):
        self.assertEqual(self.ownership(), 'closed')
        self.assertEqual(self.resume(), {'ok': False, 'wake_running': True})
        self.assertEqual(set(self.sunk), {'target'})
        self.assertEqual(self.ownership(), 'open')
        self.assertEqual(self.broker.registry.lookup_session('before').provider_pid, 20)
        self.write(20, 'target')
        self.assertEqual(self.broker.identity(21).session_id, 'target')
        self.assertIsNone(self.broker.registry.lookup_session('before'))
        self.assertFalse(self.broker.registry.is_opted_in('target'))
        self.assertEqual(self.broker.registry.announcements(), [])

    def test_a_late_sign_up_keeps_the_note_that_another_session_is_opening(self):
        sign_up = lambda: self.broker.dispatch(21, {'action': 'register_session'})
        for order in ('before', 'during'):
            with self.subTest(order=order):
                self.broker.look_first = None
                self.claude(20, 'before')
                with contextlib.closing(sqlite3.connect(self.broker.registry.path)) as db, db:
                    db.execute('DELETE FROM sessions WHERE provider_pid=20')  # its start hook was missed
                    db.execute('DELETE FROM announcements')
                switch = lambda path=None: self.assertFalse(self.hook(20, 'target'))
                if order == 'before':
                    switch()
                else:
                    def look(path):
                        self.broker.look_first = None
                        switch()
                    self.broker.look_first = look
                self.assertEqual(sign_up()['session_id'], 'before')
                self.assertEqual(self.ownership(), 'open')
        self.write(20, 'target')
        self.assertEqual(self.broker.identity(21).session_id, 'target')
        self.assertEqual(self.broker.registry.announcements(), [])

    def test_the_wake_gives_way_before_the_note_is_written(self):
        announce, seen = self.broker.registry.announce, []

        def slow(note, **named):
            seen.extend(self.sunk)
            return announce(note, **named)
        with patch.object(self.broker.registry, 'announce', slow):
            self.resume()
        self.assertEqual(set(seen), {'target'})

    def test_a_wake_that_starts_while_the_note_is_written_gives_way(self):
        announce, running = self.broker.registry.announce, []
        self.broker.wake_lease = lambda session: bool(running)
        with patch.object(self.broker.registry, 'announce', lambda note, **named: (running.append(1), announce(note, **named))):
            self.assertEqual(self.resume(), {'ok': False, 'wake_running': True})
        self.assertEqual(self.sunk, ['target'])

    def test_a_wake_that_follows_another_while_the_note_is_written_gives_way(self):
        announce, running, stopped = self.broker.registry.announce, ['first'], []
        self.broker.wake_lease = lambda session: bool(running)
        self.broker.cancel_sink = lambda session: stopped.append(running[0])
        with patch.object(self.broker.registry, 'announce', lambda note, **named: (running.__setitem__(0, 'second'), announce(note, **named))):
            self.assertEqual(self.resume(), {'ok': False, 'wake_running': True})
        self.assertEqual((set(stopped), stopped[-1]), ({'first', 'second'}, 'second'))

    def test_a_later_wake_stays_when_whoever_opened_the_chat_has_left(self):
        announce = self.broker.registry.announce
        for name, leave in (('ended', lambda: self.host.pop(20)),
                            ('another program', lambda: self.host.update({20: dataclasses.replace(self.host[20], executable='/bin/zsh')}))):
            with self.subTest(name):
                self.claude(20, 'before')
                running, stopped = ['first'], []
                self.broker.wake_lease = lambda session: bool(running)
                self.broker.cancel_sink = lambda session: stopped.append(running[0])

                def slow(note, **named):
                    running[0] = 'second'
                    leave()
                    return announce(note, **named)
                with patch.object(self.broker.registry, 'announce', slow):
                    self.assertFalse(self.hook(20, 'target'))
                self.assertNotIn('second', stopped)
                self.assertIn('first', stopped)

    def test_a_note_ends_when_another_program_runs_in_its_process(self):
        self.resume()
        self.assertEqual(self.ownership(), 'open')
        self.host[20] = dataclasses.replace(self.host[20], executable='/bin/zsh')
        self.ownership()
        self.assertEqual(self.broker.registry.announcements(), [])

    def test_a_refused_sign_up_leaves_the_registered_chat_alone(self):
        def look(path):
            self.broker.look_first = None
            self.resume()
            self.write(20, 'target')
        self.broker.look_first = look
        self.assertFalse(self.broker.dispatch(21, {'action': 'register_session'})['ok'])
        self.assertTrue(self.broker.registry.is_opted_in('before'))
        # The chat now open is confirmed by its own next request.
        self.assertEqual(self.broker.identity(21).session_id, 'target')

    def test_repeated_hook_confirms(self):
        self.resume()
        self.write(20, 'target')
        self.assertTrue(self.hook(20, 'target'))
        self.assertEqual(self.broker.registry.lookup_session('target').provider_pid, 20)
        self.assertEqual(self.broker.registry.announcements(), [])

    def test_resume_back_to_the_registered_id_is_announced(self):
        self.write(20, 'elsewhere')  # switched away without reaching the broker
        self.assertFalse(self.hook(20, 'before'))
        self.assertEqual(set(self.sunk), {'before'})
        self.assertEqual([note.session_id for note in self.broker.registry.announcements()], ['before'])
        self.write(20, 'before')
        self.assertTrue(self.broker.registry.is_opted_in('before'))
        self.assertEqual(self.broker.identity(21).session_id, 'before')
        self.assertEqual(self.broker.registry.announcements(), [])
        self.assertFalse(self.broker.registry.is_opted_in('before'))  # reopened

    def open_again(self, pid, session, event='resume'):
        return self.broker.dispatch(pid, {'action': 'start_hook', 'session_id': session, 'event': event})

    def test_opening_a_chat_ends_its_sign_up_even_if_it_closes_at_once(self):
        registry = self.broker.registry
        registry.opt_in(registry.lookup_session('before'))
        self.host.pop(20), self.host.pop(21)
        self.claude(30)  # its record does not name the chat yet
        self.open_again(31, 'before')
        self.host.pop(30), self.host.pop(31)
        self.assertFalse(registry.is_opted_in('before'))

    def test_opening_a_chat_the_record_already_names_ends_its_sign_up(self):
        registry = self.broker.registry
        for event, stays in (('compact', True), (None, True), (['resume'], True), ('resume', False)):
            with self.subTest(event=event):
                registry.opt_in(registry.lookup_session('before'))
                self.open_again(21, 'before', event)
                self.assertEqual(registry.is_opted_in('before'), stays)
        registry.opt_in(registry.lookup_session('before'))
        self.broker.non_interactive = lambda name, process: True
        self.open_again(21, 'before')
        self.assertTrue(registry.is_opted_in('before'))  # a wake's own launch

    def test_a_sign_up_that_could_not_be_ended_is_not_used(self):
        registry, failing = self.broker.registry, sqlite3.OperationalError('busy')
        with patch.object(registry, 'opened', side_effect=failing):
            self.assertFalse(self.open_again(21, 'before')['ok'])
        self.assertFalse(registry.is_opted_in('before'))  # so closing it now keeps nothing
        registry.opt_in(registry.lookup_session('before'))
        with patch.object(registry, 'reopened', side_effect=failing):
            self.assertIsNone(self.broker.identity(21))
        self.assertEqual(self.broker.identity(21).session_id, 'before')
        self.assertFalse(registry.is_opted_in('before'))

    def test_new_process_resuming_is_announced(self):
        self.claude(30)
        self.assertFalse(self.hook(30, 'target'))
        self.assertEqual(self.broker.registry.audit.records()[-1]['reason'], 'unknown_session')
        self.assertEqual(self.ownership(), 'open')
        self.assertIsNone(self.broker.identity(31))
        self.write(30, 'target')
        self.assertEqual(self.broker.identity(31).session_id, 'target')

    def test_expiry(self):
        self.resume()
        self.now += 29
        self.assertEqual(self.ownership(), 'open')
        self.now += 1
        # Expired, and the record still names another session: dropped.
        self.assertEqual(self.ownership(), 'closed')
        self.assertEqual(self.broker.registry.announcements(), [])

    def test_expired_announcement_the_record_confirms_is_kept(self):
        self.resume()
        self.write(20, 'target')
        self.now += 31
        self.assertEqual(self.ownership(), 'open')  # by the record itself
        self.assertEqual(len(self.broker.registry.announcements()), 1)
        self.assertEqual(self.broker.identity(21).session_id, 'target')

    def test_dead_process(self):
        self.resume()
        del self.host[20], self.host[21]
        self.assertEqual(self.ownership(), 'closed')
        self.assertEqual(self.broker.registry.announcements(), [])

    def test_reused_pid(self):
        self.resume()
        self.host[20] = process(20, start=f'{SECONDS + 60}.000001')
        self.write(20, 'other', procStart=ctime(SECONDS + 60))
        self.assertEqual(self.ownership(), 'closed')
        self.assertEqual(self.broker.registry.announcements(), [])
        self.assertIsNone(self.broker.identity(21))

    def test_forged_announcement_grants_nothing(self):
        self.resume()
        for action in ('identity', 'register', 'deregister'):
            response = self.broker.dispatch(21, {'action': action})
            self.assertNotEqual(response.get('session_id'), 'target', action)
        self.assertEqual(self.broker.identity(21).session_id, 'before')
        self.assertEqual(self.broker.registry.lookup_session('target'), self.target)
        self.claude(30)
        self.assertFalse(self.hook(30, 'target'))
        for action in ('identity', 'read_session_inbox', 'register_session'):
            response = self.broker.dispatch(31, {'action': action})
            self.assertNotIn('target', response.pop('error', ''))
            self.assertEqual(response, {'ok': False}, action)

    def test_unusable_id_is_not_announced(self):
        for sid in (None, '../x', 'a' * 129, 7):
            with self.subTest(sid=sid):
                self.assertFalse(self.hook(20, sid))
        self.assertEqual(self.broker.registry.announcements(), [])
        self.assertEqual(self.sunk, [])

    def test_a_launch_that_cannot_register_still_stops_the_wake(self):
        resumed = Process(30, 1, START, '/bin/claude', ('claude', '--resume', 'target'), '/work')
        elsewhere = Process(30, 1, START, '/opt/other/claude', ('claude',), '/work')
        at_root = Process(30, 1, START, '/bin/claude', ('claude',), '/')
        for name, value in (('resume', resumed), ('unverified path', elsewhere), ('root folder', at_root)):
            for record in ('before', 'target'):
                with self.subTest(name, record=record):
                    self.sunk.clear()
                    self.host[30] = value
                    self.host[31] = Process(31, 30, '3', '/bin/sh', ('sh',), '/work')
                    self.write(30, record)
                    response = self.broker.dispatch(31, {'action': 'start_hook', 'session_id': 'target'})
                    self.assertEqual(response, {'ok': False, 'wake_running': True})
                    self.assertEqual(set(self.sunk), {'target'})
                    self.assertEqual(self.ownership(), 'open')
                    self.assertIsNone(self.broker.identity(31))

    def test_switching_back_after_the_record_caught_up_stops_the_wake(self):
        self.write(20, 'elsewhere')  # a wake for 'before' may start now
        self.write(20, 'before')
        self.assertFalse(self.hook(20, 'before'))
        self.assertEqual(set(self.sunk), {'before'})

    def test_session_left_by_a_live_process_can_be_resumed_elsewhere(self):
        self.claude(30, 'before')
        self.assertFalse(self.hook(30, 'before'))  # pid 20 still holds it
        self.assertEqual(self.broker.registry.lookup_session('before').provider_pid, 20)
        self.write(20, 'elsewhere')
        self.assertTrue(self.hook(30, 'before'))
        self.assertEqual(self.broker.registry.lookup_session('before').provider_pid, 30)
        self.assertFalse(self.broker.registry.is_opted_in('before'))

    def test_closed_needs_a_usable_live_record(self):
        self.assertEqual(self.ownership(), 'closed')
        with patch.object(session_store, '_supported', return_value=False):
            self.assertEqual(self.ownership(pids=[]), 'unknown')
        configured = self.worker.providers['claude']
        self.worker.providers['claude'] = Provider(configured.matches, lambda sid, record: False, configured.classifier)
        self.assertEqual(self.ownership(pids=[]), 'unknown')
        self.assertEqual(self.worker.last_block, (None, 'target_unverified'))

    def test_only_this_process_can_be_replaced(self):
        mine = self.broker.registry.lookup_session('before')
        record = SessionRecord('claude', 'new', 30, 31, '/bin/claude', '/work', START)
        self.assertFalse(self.broker.registry.register(record, verified_mode=('claude', 'tui'), replaces=mine))
        self.assertEqual(self.broker.registry.lookup_session('before'), mine)

    def test_non_interactive_does_not_cancel(self):
        self.host[30] = Process(30, 1, START, '/bin/claude', ('claude', '-p', 'x'), '/work')
        self.host[31] = Process(31, 30, '3', '/bin/sh', ('sh',), '/work')
        self.assertNotIn('wake_running', self.broker.dispatch(31, {'action': 'start_hook', 'session_id': 'target'}))
        self.assertEqual(self.sunk, [])
        self.assertEqual(len(self.broker.registry.announcements()), 1)

    def test_one_per_process_and_only_ended_ones_are_dropped(self):
        self.resume()
        self.hook(20, 'later')
        self.assertEqual([note.session_id for note in self.broker.registry.announcements()], ['later'])

        def pids():
            return sorted(note.provider_pid for note in self.broker.registry.announcements())
        with patch.object(registry, 'ANNOUNCEMENT_CAP', 2):
            for pid in (30, 40):
                self.now -= 5  # the clock steps back: the newest looks oldest
                self.claude(pid)
                self.hook(pid, 'target')
            self.assertEqual(pids(), [20, 30, 40])
            del self.host[30], self.host[31]
            self.claude(50)
            self.hook(50, 'target')
            self.assertEqual(pids(), [20, 40, 50])

    def test_identity_refused_when_the_record_names_another_session(self):
        self.assertEqual(self.broker.identity(21).session_id, 'before')
        self.write(20, 'elsewhere')
        self.assertIsNone(self.broker.identity(21))
        # Also when the store check is not the record itself.
        configured = self.broker.providers['claude']
        self.broker.providers['claude'] = Provider(configured.matches, lambda sid, record: True,
                                                   configured.classifier, configured.session_of)
        self.assertIsNone(self.broker.identity(21))
        self.path(20).unlink()
        self.assertEqual(self.broker.identity(21).session_id, 'before')


class KinfoTests(unittest.TestCase):
    """The sysctl view of a process, used where proc_pidinfo is refused."""

    def fake(self, pid=50, stat=5, size=648, result=0):
        def sysctl(mib, length, buf, size_pointer, new, new_length):
            struct.pack_into('B', buf, 36, stat)
            struct.pack_into('i', buf, 40, pid)
            size_pointer._obj.value = size
            return result
        return SimpleNamespace(sysctl=sysctl)

    def test_only_exactly_this_process_is_accepted(self):
        self.assertEqual(broker_module._darwin_kinfo_stat(self.fake(), 50), 5)
        for change in ({'pid': 51}, {'size': 0}, {'size': 647}, {'size': 649}, {'size': 1296}, {'result': -1}):
            with self.subTest(change=change):
                self.assertIsNone(broker_module._darwin_kinfo_stat(self.fake(**change), 50))

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS kinfo_proc')
    def test_real_live_and_zombie_child_through_sysctl_alone(self):
        lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
        table = ProcessTable()
        child = subprocess.Popen(['/bin/sleep', '60'])
        try:
            with patch.object(broker_module, '_darwin_bsd_info', return_value=None):
                # A value at all means size and pid matched at these offsets.
                live = broker_module._darwin_kinfo_stat(lib, child.pid)
                self.assertIn(live, (1, 2, 3, 4))
                self.assertFalse(table.is_zombie(child.pid))
                child.kill()
                deadline = time.monotonic() + 30
                while not table.is_zombie(child.pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(table.is_zombie(child.pid))
        finally:
            child.kill()
            child.wait()
        self.assertIsNone(broker_module._darwin_kinfo_stat(lib, child.pid))
        self.assertFalse(table.is_zombie(child.pid))


class ExecutableMatchTests(unittest.TestCase):
    def test_claude_paths(self):
        configured, _, _ = configured_providers(PROVIDER_CONFIG, {}, {})
        default = default_providers({'claude': None, 'codex': None})
        for providers in (configured, default):
            claude, codex = providers['claude'].matches, providers['codex'].matches
            for path in ('/bin/claude', INSTALLED):
                self.assertTrue(claude(path), path)
            for path in ('/opt/share/versions/2.1.348', '/opt/other/versions/2.1.348',
                         '/opt/share/claude/versions/foo', '/opt/share/claude/versions/2.1',
                         '/opt/share/claude/versions/2.1.348/other', '/opt/share/claude/2.1.348'):
                self.assertFalse(claude(path), path)
            self.assertTrue(codex('/bin/codex'))
            self.assertFalse(codex('/opt/share/codex/versions/1.2.3'))
            self.assertFalse(codex(INSTALLED))

    def test_layout_applies_only_to_the_claude_program(self):
        table = {'claude': {**PROVIDER_CONFIG['claude'], 'executable': 'other'}}
        providers, _, _ = configured_providers(table, {}, {})
        self.assertFalse(providers['claude'].matches(INSTALLED))


class ProvenanceIdentityTests(unittest.TestCase):
    def test_session_check_files_change_the_identity(self):
        source = Path(runner.__file__).parent
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / 'session_messaging'
            shutil.copytree(source, copy, ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy(source.parent / 'schema_validate.py', tmp)
            value = runner.ProcessRunner(None, branches=None, transcripts={}, executables={}, egress=None, home=tmp)
            with patch.object(runner, '__file__', str(copy / 'runner.py')):
                for name in ('session_store.py', 'providers.py', 'registry.py'):
                    with self.subTest(name):
                        before = value.provenance_identity()
                        with (copy / name).open('ab') as changed:
                            changed.write(b'# changed\n')
                        self.assertNotEqual(value.provenance_identity(), before)


if __name__ == '__main__':
    unittest.main()
