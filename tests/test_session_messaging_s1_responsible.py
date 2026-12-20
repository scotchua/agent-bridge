import os
import signal
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from agent_bridge.session_messaging.broker import ProcessTable
from agent_bridge.session_messaging.tracker import (ResponsibleMarkerSource, ProcessMatch, WakeProcessTree,
    enumerate_pids, read_env, launch_env, new_marker)
from agent_bridge.session_messaging.spawn import spawn_wake, reap
from agent_bridge.session_messaging.lifecycle import Lifecycle
from agent_bridge.session_messaging.audit import Audit


class Function:
    def __call__(self, pid): return 42


class Tests(unittest.TestCase):
    def test_responsibility_reuse_and_missing(self):
        table = SimpleNamespace(get=lambda pid: SimpleNamespace(pid=42, start='old'))
        source = ResponsibleMarkerSource(table, SimpleNamespace(responsibility_get_pid_responsible_for_pid=Function()))
        marker = source.marker_for(table.get(42))
        self.assertTrue(source.matches(43, marker))
        # S1R-7: root PID reused by a newer process. An older child stays
        # unknown; the newcomer itself and its later children are strangers.
        rows = {42: SimpleNamespace(pid=42, start='5'), 43: SimpleNamespace(pid=43, start='3'), 44: SimpleNamespace(pid=44, start='6')}
        table.get = rows.get
        self.assertIsNone(source.matches(43, marker))
        self.assertFalse(source.matches(42, marker))
        self.assertFalse(source.matches(44, marker))
        table.get = lambda pid: None
        self.assertIsNone(source.matches(43, marker))
        class Other:
            def __call__(self, pid): return 7
        self.assertFalse(ResponsibleMarkerSource(table, SimpleNamespace(responsibility_get_pid_responsible_for_pid=Other())).matches(43, marker))
        self.assertIsNone(ResponsibleMarkerSource(table, SimpleNamespace()).matches(43, marker))

    def test_unreadable_live_child_is_not_treated_as_exited(self):
        """S1R-7 round 2: no responsibility answer and no metadata read is only
        'exited' when the kernel says the pid is gone."""
        class NoAnswer:
            def __call__(self, pid): return -1
        table = SimpleNamespace(get=lambda pid: None)
        lib = SimpleNamespace(responsibility_get_pid_responsible_for_pid=NoAnswer())
        marker = '[42,"old"]'
        self.assertIsNone(ResponsibleMarkerSource(table, lib, alive=lambda pid: True).matches(43, marker))
        self.assertFalse(ResponsibleMarkerSource(table, lib, alive=lambda pid: False).matches(43, marker))
        from agent_bridge.session_messaging.tracker import _pid_alive
        import os
        self.assertTrue(_pid_alive(os.getpid()))

    def test_release_held_when_bind_failed_before_any_marker(self):
        """S1R-23: the real tracker has no marker; verified approval releases it, usage recorded first."""
        from agent_bridge.session_messaging.tracker import EnvMarkerSource
        with tempfile.TemporaryDirectory() as d:
            tree = WakeProcessTree(SimpleNamespace(get=lambda pid: None), lambda: [], lambda pid: None, lambda pid, sig: None,
                                   store=Path(d)/'tracker', clock=time.monotonic, sleep=lambda s: None,
                                   marker_source=EnvMarkerSource(lambda pid: None))
            branches = SimpleNamespace(create=lambda wake: None, delete=lambda wake: None, verify_gone=lambda wake: True)
            order = []
            lifecycle = Lifecycle(Path(d)/'db', Audit(Path(d)/'audit'), tree, branches,
                                  approval_verifier=lambda wake, ref: ref == 'ok')
            self.addCleanup(lifecycle.close)
            lifecycle.accounting_recover = lambda wake, session, provider: order.append(('usage_missing', wake, provider))
            self.assertTrue(lifecycle.acquire('s', 'w'))
            lifecycle.running('w')
            self.assertTrue(lifecycle.launching('w', 'codex'))
            self.assertFalse(lifecycle.hold_unconfirmed('w'))
            with self.assertRaisesRegex(ValueError, 'marker unavailable'):
                tree.find('w')
            with self.assertRaises(ValueError): lifecycle.release_held('w', 'bad')
            self.assertTrue(lifecycle.release_held('w', 'ok'))
            self.assertEqual(order, [('usage_missing', 'w', 'codex')])
            with sqlite3.connect(Path(d)/'db') as db:
                self.assertEqual(db.execute("select state from wakes where wake='w'").fetchone()[0], 'released with possible child')
                self.assertIn('unverifiable', db.execute("select processes from held_releases where wake='w'").fetchone()[0])

    def _no_marker_lifecycle(self, d):
        from agent_bridge.session_messaging.tracker import EnvMarkerSource
        tree = WakeProcessTree(SimpleNamespace(get=lambda pid: None), lambda: [], lambda pid: None, lambda pid, sig: None,
                               store=Path(d)/'tracker', clock=time.monotonic, sleep=lambda s: None,
                               marker_source=EnvMarkerSource(lambda pid: None))
        branches = SimpleNamespace(create=lambda wake: None, delete=lambda wake: None, verify_gone=lambda wake: True)
        lifecycle = Lifecycle(Path(d)/'db', Audit(Path(d)/'audit'), tree, branches)
        self.addCleanup(lifecycle.close)
        lifecycle.accounting_recover = lambda wake, session, provider: None
        return lifecycle

    def test_prelaunch_deferral_with_real_tracker_releases(self):
        """S1R-37: a wake that never launched has no marker and nothing to scan."""
        with tempfile.TemporaryDirectory() as d:
            lifecycle = self._no_marker_lifecycle(d)
            self.assertTrue(lifecycle.acquire('s', 'w'))
            self.assertTrue(lifecycle.finish('w'))
            self.assertTrue(lifecycle.acquire('s', 'w2'))
            lifecycle.running('w2')
            self.assertTrue(lifecycle.finish('w2', 'cancelled'))
            self.assertTrue(lifecycle.acquire('s', 'w3'))
            # A wake that reached launching without a marker stays held.
            lifecycle.running('w3')
            self.assertTrue(lifecycle.launching('w3', 'codex'))
            self.assertFalse(lifecycle.finish('w3'))
            self.assertFalse(lifecycle.acquire('s', 'w4'))

    def test_release_held_accepts_unattributable_children_only(self):
        """S1R-39: responsibility_unknown survivors do not deadlock a verified release."""
        for reasons, ok in ((('marker_only', 'responsibility_unknown'), True), (('responsibility_unknown', 'bound'), False)):
            with tempfile.TemporaryDirectory() as d:
                found = [ProcessMatch(4 + i, '1', 'sleep', r) for i, r in enumerate(reasons)]
                processes = SimpleNamespace(find=lambda wake: found, terminate=lambda wake, f: None, confirm_none_survive=lambda wake: False)
                branches = SimpleNamespace(create=lambda wake: None, delete=lambda wake: None, verify_gone=lambda wake: True)
                lifecycle = Lifecycle(Path(d)/'db', Audit(Path(d)/'audit'), processes, branches, approval_verifier=lambda wake, ref: ref == 'ok')
                self.addCleanup(lifecycle.close)
                self.assertTrue(lifecycle.acquire('s', 'w'))
                self.assertFalse(lifecycle.finish('w'))
                if ok:
                    self.assertTrue(lifecycle.release_held('w', 'ok'))
                else:
                    with self.assertRaisesRegex(ValueError, 'Bound processes remain'):
                        lifecycle.release_held('w', 'ok')

    def test_release_held_launching_wake_over_unknown_responsibility(self):
        """S1R-39 round 2: a wake left in launching releases over responsibility_unknown only."""
        for reason, ok in (('responsibility_unknown', True), ('marker_only', False)):
            with tempfile.TemporaryDirectory() as d:
                found = [ProcessMatch(4, '1', 'sleep', reason)]
                processes = SimpleNamespace(find=lambda wake: found, terminate=lambda wake, f: None, confirm_none_survive=lambda wake: False)
                branches = SimpleNamespace(create=lambda wake: None, delete=lambda wake: None, verify_gone=lambda wake: True)
                lifecycle = Lifecycle(Path(d)/'db', Audit(Path(d)/'audit'), processes, branches, approval_verifier=lambda wake, ref: ref == 'ok')
                self.addCleanup(lifecycle.close)
                lifecycle.accounting_recover = lambda wake, session, provider: None
                self.assertTrue(lifecycle.acquire('s', 'w'))
                lifecycle.running('w')
                self.assertTrue(lifecycle.launching('w', 'codex'))
                if ok:
                    self.assertTrue(lifecycle.release_held('w', 'ok'))
                else:
                    with self.assertRaisesRegex(ValueError, 'Bound processes remain'):
                        lifecycle.release_held('w', 'ok')

    def test_cancel_store_is_private(self):
        """S1R-41."""
        import stat
        from agent_bridge.session_messaging.lifecycle import request_cancel
        with tempfile.TemporaryDirectory() as d:
            request_cancel(Path(d)/'cancel.db', 's')
            self.assertEqual(stat.S_IMODE((Path(d)/'cancel.db').stat().st_mode), 0o600)

    def test_spawn_missing_symbol(self):
        with patch('agent_bridge.session_messaging.spawn.sys.platform', 'darwin'), patch('agent_bridge.session_messaging.spawn.ctypes.CDLL', return_value=SimpleNamespace()):
            with self.assertRaisesRegex(RuntimeError, 'symbol missing'):
                spawn_wake(['/bin/sh'], {}, '/')

    def test_release(self):
        with tempfile.TemporaryDirectory() as d:
            processes = SimpleNamespace(find=lambda wake: [ProcessMatch(4, '1', 'sleep', 'marker_only')], terminate=lambda wake, found: None, confirm_none_survive=lambda wake: False)
            branches = SimpleNamespace(create=lambda wake: None, delete=lambda wake: None, verify_gone=lambda wake: True)
            calls = []
            lifecycle = Lifecycle(Path(d)/'db', Audit(Path(d)/'audit'), processes, branches,
                                  approval_verifier=lambda wake, ref: calls.append((wake, ref)) or ref == 'ok')
            self.addCleanup(lifecycle.close)
            self.assertTrue(lifecycle.acquire('s', 'w'))
            self.assertFalse(lifecycle.finish('w'))
            with self.assertRaises(ValueError): lifecycle.release_held('w', 'bad')
            self.assertEqual(lifecycle.active_wakes(), ['w'])
            self.assertTrue(lifecycle.release_held('w', 'ok'))
            self.assertEqual(calls, [('w', 'bad'), ('w', 'ok')])
            with sqlite3.connect(Path(d)/'db') as db:
                self.assertEqual(db.execute('select state from wakes').fetchone()[0], 'released with possible child')
                receipt, children, when = db.execute('select receipt, processes, released from held_releases').fetchone()
                self.assertEqual(receipt, 'ok'); self.assertIn('sleep', children); self.assertTrue(when)
            self.assertEqual(lifecycle.active_wakes(), [])

    @unittest.skipUnless(sys.platform == 'darwin' or sys.platform.startswith('linux'), 'requires macOS or Linux')
    @unittest.skipUnless(os.environ.get('AGENT_BRIDGE_LIVE_PROCESS_TEST') == '1',
                         'live process test: reads the arguments of processes started while it runs, and the environment of new shell and python processes; opt in with AGENT_BRIDGE_LIVE_PROCESS_TEST=1')
    def test_spawn_and_track_real(self):
        table = ProcessTable()
        env = launch_env({'PATH': '/usr/bin:/bin'}, new_marker())
        script = 'sleep 30 & ( sleep 30 & ) ; ( python3 -c "import os,time; os.setsid(); time.sleep(30)" & ) ; sleep 30'
        # Security: the test inspects only processes that did not exist before
        # it started and that run the shells, sleep or python it launches, so
        # it never reads an unrelated process's environment or arguments.
        before = set(enumerate_pids())
        ours = ('sh', 'bash', 'dash', 'zsh', 'sleep', 'python', 'python3')
        def own_pids():
            found = []
            for candidate in enumerate_pids():
                if candidate in before:
                    continue
                info = table.get(candidate)
                name = os.path.basename(info.executable).lower() if info and info.executable else ''
                if name in ours or name.startswith('python'):
                    found.append(candidate)
            return found
        pid = spawn_wake(['/bin/sh', '-c', script], env, '/')
        known = {}
        proven = set()  # (pid, start) the marker source confirmed while the root lived
        with tempfile.TemporaryDirectory() as d:
            tree = WakeProcessTree(table, own_pids, read_env, os.kill, store=Path(d)/'db',
                                   clock=time.monotonic, sleep=time.sleep, grace=.2, interval=.05)
            terminated = False
            try:
                ready = time.monotonic() + 2
                seen = table.get(pid)
                while seen is None and time.monotonic() < ready:
                    time.sleep(.05)
                    seen = table.get(pid)
                if seen is None or (sys.platform.startswith('linux') and read_env(pid) is None):
                    self.skipTest('sandbox blocks process inspection')
                # /bin/sh re-execs into bash right after launch; process details
                # are briefly unreadable during exec, so retry the bind.
                bound = False
                while not bound and time.monotonic() < ready + 2:
                    try:
                        tree.bind_launch('w', pid)
                        bound = True
                    except ValueError:
                        time.sleep(.05)
                if not bound:
                    self.skipTest('sandbox blocks reliable process inspection')
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    matches = tree.find('w')
                    known.update({(m.pid, m.start): m.reason for m in matches})
                    for m in matches:
                        if m.reason == 'marker_only' and tree.marker_source.matches(m.pid, tree.markers['w']) is True:
                            proven.add((m.pid, m.start))
                    # While /bin/sh re-execs, the root can read inconsistently;
                    # S1R-7 then reports detached children as unknown (safe).
                    # Wait for a settled scan before asserting marker_only.
                    if (len(matches) >= 5 and any('python' in m.executable.lower() for m in matches)
                            and any(m.reason == 'marker_only' for m in matches)): break
                    time.sleep(.05)
                self.assertGreaterEqual(len(matches), 5)
                self.assertTrue(any('python' in m.executable.lower() for m in matches))
                self.assertTrue(any(m.reason == 'marker_only' for m in matches))
                tree.terminate('w', matches)
                terminated = True
            finally:
                if 'w' in tree.markers and not terminated:
                    tree.terminate('w', [])
                for (child_pid, start), reason in known.items():
                    current = table.get(child_pid)
                    # Kill only what the marker source positively confirmed as
                    # this launch's (same pid and start time), never a process
                    # known only by a remembered or unknown label.
                    if (child_pid, start) in proven and current and str(current.start) == start:
                        try: os.kill(child_pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                try: os.kill(pid, signal.SIGKILL)
                except ProcessLookupError: pass
                reap(pid)
            deadline = time.monotonic() + 10
            while not tree.confirm_none_survive('w') and time.monotonic() < deadline: time.sleep(.1)
            survivors = [(m.pid, m.reason) for m in tree.find('w')]  # no arguments in logs
            self.assertTrue(tree.confirm_none_survive('w'), survivors)
