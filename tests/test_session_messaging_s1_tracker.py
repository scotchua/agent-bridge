import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from agent_bridge.session_messaging.broker import Process, ProcessTable
from agent_bridge.session_messaging.tracker import (MARKER_VAR, EnvMarkerSource, ResponsibleMarkerSource, WakeProcessTree, enumerate_pids, launch_env, new_marker, read_env)


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'lifecycle.sqlite'
        self.procs = {}
        self.unreadable = set()
        self.envs = {}
        self.signals = []
        self.now = 0
        self.on_sleep = lambda: None
        self.marker = new_marker()
        self.add(10, 1)
        self.tree = self.make_tree()
        self.tree.bind_launch('wake', 10)

    def add(self, pid, ppid, start=None, marked=True):
        self.procs[pid] = Process(pid, ppid, str(start if start is not None else pid), '/bin/test', (), '/')
        self.envs[pid] = {MARKER_VAR: self.marker} if marked else {}

    def get(self, pid):
        return None if pid in self.unreadable else self.procs.get(pid)

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep()

    def send(self, pid, sig):
        self.signals.append((pid, sig))

    def make_tree(self):
        return WakeProcessTree(self, lambda: list(self.procs), self.envs.get, self.send, store=self.path,
                               clock=lambda: self.now, sleep=self.sleep, grace=1, interval=.5, marker_source=EnvMarkerSource(self.envs.get))

    def test_responsibility_error_remains_unconfirmed_after_root_exits(self):
        class Responsibility:
            def __call__(self, pid):
                raise OSError('unavailable')
        from types import SimpleNamespace
        self.tree.marker_source = ResponsibleMarkerSource(self, SimpleNamespace(responsibility_get_pid_responsible_for_pid=Responsibility()))
        self.tree.markers.clear()
        # Use a separate wake to bind a responsibility marker.
        self.tree.bind_launch('responsible', 10)
        self.add(11, 1, marked=False)
        self.assertIn((11, 'responsibility_unknown'), [(p.pid, p.reason) for p in self.tree.find('responsible')])
        del self.procs[10]
        self.assertFalse(self.tree.confirm_none_survive('responsible'))

    def test_unreadable_root_does_not_clear_surviving_child(self):
        """S1R-7 round 3: root enumerated but unreadable, detached child survives root exit."""
        from types import SimpleNamespace
        class Responsibility:
            def __call__(self, pid): return 10
        self.tree.marker_source = ResponsibleMarkerSource(self, SimpleNamespace(responsibility_get_pid_responsible_for_pid=Responsibility()))
        self.tree.markers.clear()
        self.tree.bind_launch('responsible', 10)
        self.add(11, 1, marked=False)
        self.unreadable.add(10)
        self.assertIn((11, 'responsibility_unknown'), [(p.pid, p.reason) for p in self.tree.find('responsible')])
        self.unreadable.discard(10)
        del self.procs[10]
        self.assertFalse(self.tree.confirm_none_survive('responsible'))

    def test_reparented_child(self):
        self.add(11, 10)
        self.tree.find('wake')
        self.add(11, 1)
        self.tree.terminate('wake', [])
        self.assertIn((11, signal.SIGTERM), self.signals)

    def test_child_during_grace(self):
        self.on_sleep = lambda: self.add(11, 10)
        self.tree.terminate('wake', [])
        self.assertIn((11, signal.SIGTERM), self.signals)

    def test_spoof(self):
        self.add(12, 1)
        self.assertEqual([x.reason for x in self.tree.find('wake') if x.pid == 12], ['marker_only'])
        self.tree.terminate('wake', [])
        self.assertFalse(any(pid == 12 for pid, _ in self.signals))
        self.assertFalse(self.tree.confirm_none_survive('wake'))

    def test_pid_reuse(self):
        self.add(10, 1, 'new')
        self.tree.terminate('wake', [])
        self.assertEqual(self.signals, [])
        self.assertFalse(self.tree.confirm_none_survive('wake'))

    def test_kill_after_grace(self):
        self.add(11, 10)
        self.tree.terminate('wake', [])
        self.assertIn((11, signal.SIGTERM), self.signals)
        self.assertIn((11, signal.SIGKILL), self.signals)

    def test_unreadable_bound_survives(self):
        self.unreadable.add(10)
        match = self.tree.find('wake')[0]
        self.assertEqual((match.pid, match.start, match.executable, match.reason),
                         (10, '10', '', 'unreadable_bound'))
        self.assertFalse(self.tree.confirm_none_survive('wake'))
        self.assertEqual(self.signals, [])

    def test_confirmation_outlasts_a_passing_process_but_not_a_survivor(self):
        del self.procs[10]
        self.tree.marker_source.matches = lambda pid, marker: None  # cannot be told apart
        self.add(12, 1, marked=False)
        scans = []

        def exits_after_the_first_look():
            scans.append(1)
            if len(scans) == 1:
                del self.procs[12]
            elif len(scans) == 2:
                self.add(13, 1, marked=False)  # breaks the first clean scan
            elif len(scans) == 3:
                del self.procs[13]

        self.on_sleep = exits_after_the_first_look
        self.assertTrue(self.tree.confirm_none_survive('wake'))
        self.assertEqual(len(scans), 4)
        self.on_sleep = lambda: None
        self.add(14, 1, marked=False)
        self.assertFalse(self.tree.confirm_none_survive('wake'))

    def test_confirmation_requires_two_clean_scans(self):
        del self.procs[10]
        self.on_sleep = lambda: self.add(10, 1)
        self.assertFalse(self.tree.confirm_none_survive('wake'))
        del self.procs[10]
        self.on_sleep = lambda: None
        before = self.now
        self.assertTrue(self.tree.confirm_none_survive('wake'))
        self.assertEqual(self.now - before, self.tree.interval)

    def test_kill_when_readable_after_kill_pass(self):
        self.unreadable.add(10)
        def update():
            if self.now > 1:
                self.unreadable.clear()
        self.on_sleep = update
        self.tree.terminate('wake', [])
        self.assertNotIn((10, signal.SIGTERM), self.signals)
        self.assertIn((10, signal.SIGKILL), self.signals)

    def test_children_of_unreadable_parent_require_later_start(self):
        self.unreadable.add(10)
        self.add(11, 10, 11, marked=False)
        self.add(12, 10, 9, marked=False)
        matches = self.tree.find('wake')
        self.assertIn((11, 'unconfirmed'), [(m.pid, m.reason) for m in matches])
        self.assertIn((12, 'unconfirmed'), [(m.pid, m.reason) for m in matches])
        self.assertNotIn((12, '9'), self.tree.bound['wake'])

    def test_unconfirmed_child_promoted_when_parent_readable(self):
        self.unreadable.add(10)
        self.add(11, 10, marked=False)
        self.assertIn((11, 'unconfirmed'), [(p.pid, p.reason) for p in self.tree.find('wake')])
        self.unreadable.clear()
        self.assertIn((11, 'bound'), [(p.pid, p.reason) for p in self.tree.find('wake')])
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM tracker_unconfirmed WHERE wake='wake' AND pid=11").fetchone())

    def test_marker_only_persists_after_root_exit(self):
        self.add(11, 1, 11)
        self.assertIn((11, 'marker_only'), [(p.pid, p.reason) for p in self.tree.find('wake')])
        del self.procs[10]
        self.envs[11] = {}
        tree = self.make_tree()
        self.assertFalse(tree.confirm_none_survive('wake'))
        self.assertIn((11, 'marker_only'), [(p.pid, p.reason) for p in tree.find('wake')])

    def test_restart(self):
        self.add(11, 10)
        self.tree.find('wake')
        self.add(11, 1)
        tree = self.make_tree()
        tree.load('wake')
        self.assertIn(11, [x.pid for x in tree.find('wake') if x.reason == 'bound'])

    @unittest.skipUnless(sys.platform == 'darwin' or sys.platform.startswith('linux'), 'requires supported OS')
    def test_real_process(self):
        table = ProcessTable()
        marker = new_marker()
        proc = subprocess.Popen(['sh', '-c', 'sleep 30 & sleep 30'],
                                env=launch_env({'PATH': '/usr/bin:/bin'}, marker), start_new_session=True)
        def cleanup():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        self.addCleanup(cleanup)
        time.sleep(.1)
        if (read_env(proc.pid) or {}).get(MARKER_VAR) != marker:
            self.skipTest('host does not expose the child environment')
        known = {proc.pid}
        def scoped_pids():
            # Inspect process metadata globally, but read environments and signal only
            # the launch and descendants observed while their parents are alive.
            processes = {pid: table.get(pid) for pid in enumerate_pids()}
            changed = True
            while changed:
                children = {p.pid for p in processes.values() if p and p.ppid in known}
                changed = not children <= known
                known.update(children)
            return list(known.intersection(processes))
        tree = WakeProcessTree(table, scoped_pids, read_env, os.kill, store=self.path,
                               clock=time.monotonic, sleep=time.sleep, grace=.5, interval=.1)
        tree.bind_launch('real', proc.pid)
        deadline = time.monotonic() + 3
        while len(tree.find('real')) < 3 and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertGreaterEqual(len(tree.find('real')), 3)
        tree.terminate('real', [])
        proc.wait(timeout=3)
        deadline = time.monotonic() + 5
        while not tree.confirm_none_survive('real') and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertTrue(tree.confirm_none_survive('real'))


if __name__ == '__main__':
    unittest.main()
