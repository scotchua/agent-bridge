import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from agent_bridge.session_messaging.broker import Process, ProcessTable
from agent_bridge.session_messaging.tracker import (MARKER_VAR, EnvMarkerSource, WakeProcessTree, enumerate_pids, launch_env, new_marker, read_env)


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'lifecycle.sqlite'
        self.procs = {}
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
        return self.procs.get(pid)

    def sleep(self, seconds):
        self.now += seconds
        self.on_sleep()

    def send(self, pid, sig):
        self.signals.append((pid, sig))

    def make_tree(self):
        return WakeProcessTree(self, lambda: list(self.procs), self.envs.get, self.send, store=self.path,
                               clock=lambda: self.now, sleep=self.sleep, grace=1, interval=.5, marker_source=EnvMarkerSource(self.envs.get))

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
            return list(known)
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
