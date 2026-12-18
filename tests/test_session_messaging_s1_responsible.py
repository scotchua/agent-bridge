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
        table.get = lambda pid: SimpleNamespace(pid=42, start='new')
        self.assertFalse(source.matches(43, marker))
        self.assertFalse(ResponsibleMarkerSource(table, SimpleNamespace()).matches(43, marker))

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
    def test_spawn_and_track_real(self):
        table = ProcessTable()
        env = launch_env({'PATH': '/usr/bin:/bin'}, new_marker())
        script = 'sleep 30 & ( sleep 30 & ) ; ( python3 -c "import os,time; os.setsid(); time.sleep(30)" & ) ; sleep 30'
        pid = spawn_wake(['/bin/sh', '-c', script], env, '/')
        known = {}
        with tempfile.TemporaryDirectory() as d:
            tree = WakeProcessTree(table, enumerate_pids, read_env, os.kill, store=Path(d)/'db',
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
                    if len(matches) >= 5 and any('python' in m.executable.lower() for m in matches): break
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
                    if reason == 'marker_only' and current and str(current.start) == start:
                        try: os.kill(child_pid, signal.SIGKILL)
                        except ProcessLookupError: pass
                try: os.kill(pid, signal.SIGKILL)
                except ProcessLookupError: pass
                reap(pid)
            deadline = time.monotonic() + 10
            while not tree.confirm_none_survive('w') and time.monotonic() < deadline: time.sleep(.1)
            self.assertTrue(tree.confirm_none_survive('w'))
