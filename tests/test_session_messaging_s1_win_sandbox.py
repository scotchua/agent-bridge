import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

if sys.platform == 'win32':
    import _winapi
    from agent_bridge.session_messaging import win_process, win_sandbox
    from agent_bridge.session_messaging.broker import ProcessTable
    from agent_bridge.session_messaging.tracker import WakeProcessTree, enumerate_pids, read_env

PROBE = Path(__file__).parents[1] / 'src/agent_bridge/session_messaging/check_probe.py'


@unittest.skipUnless(sys.platform == 'win32', 'Windows only')
class WindowsSandboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(os.path.realpath(temp.name))
        for name in ('shared/inner', 'private', 'branch', 'tmp', 'grants'):
            (self.base / name).mkdir(parents=True)
        for name in ('shared/a.txt', 'shared/inner/b.txt', 'private/c.txt', 'signin.json'):
            (self.base / name).write_text('x')
        _winapi.CreateJunction(str(self.base / 'private'), str(self.base / 'shared/link'))
        (self.base / 'branch/probe.py').write_bytes(PROBE.read_bytes())
        context = win_sandbox.create(self.base / 'grants', [self.base / 'signin.json'])
        self.sandbox = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        python = Path(sys._base_executable)
        if not python.is_relative_to(Path(os.environ['ProgramFiles'])):
            self.sandbox.allow(sys.base_prefix, win_sandbox.READ_TREE)
            self.addCleanup(self.sandbox.grants.remove)
        self.sandbox.own(self.base / 'branch', win_sandbox.READ_TREE)
        self.sandbox.own(self.base / 'tmp', win_sandbox.WRITE_TREE)
        self.env = win_sandbox.environment(self.base / 'home', self.base / 'tmp')
        self.python = (str(python), '-I', '-S')

    def code(self, text, *arguments):
        return win_sandbox.run(self.sandbox, (*self.python, '-c', text, *map(str, arguments)), self.env,
                               self.base / 'branch', 30)

    def attempt(self, **operations):
        listing = json.dumps([{**value, 'id': key} for key, value in operations.items()])
        code, output = win_sandbox.run(self.sandbox, (*self.python, str(self.base / 'branch/probe.py'), listing),
                                       self.env, self.base / 'branch', 60)
        self.assertEqual(code, 0, output)
        return json.loads(output)

    def test_only_named_files_open(self):
        opened = lambda name: {'op': 'open', 'path': str(self.base / name)}
        self.assertEqual(self.attempt(a=opened('shared/a.txt')), {'a': 'refused'})
        self.sandbox.allow(self.base / 'shared', win_sandbox.READ_TREE)
        (self.base / 'shared/later.txt').write_text('x')
        found = self.attempt(
            a=opened('shared/a.txt'), b=opened('shared/inner/b.txt'), later=opened('shared/later.txt'),
            listed={'op': 'list', 'path': str(self.base / 'shared')},
            private=opened('private/c.txt'), linked=opened('shared/link/c.txt'), signin=opened('signin.json'),
            above={'op': 'list', 'path': str(self.base)},
            write={'op': 'write', 'path': str(self.base / 'shared/new')},
            branch={'op': 'write', 'path': str(self.base / 'branch/new')},
            tmp={'op': 'write', 'path': str(self.base / 'tmp/new')})
        allowed = {'a', 'b', 'later', 'listed', 'tmp'}
        self.assertEqual(found, {key: 'allowed' if key in allowed else 'refused' for key in found})

    def test_no_network(self):
        import socket
        # Windows accepts a datagram from a sandbox and drops it, so what
        # counts is whether one arrives.
        with (socket.create_server(('127.0.0.1', 0)) as server,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as near,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as host):
            near.bind(('127.0.0.1', 0))
            host.bind((socket.gethostbyname(socket.gethostname()), 0))
            sockets = {'near': near, 'host': host}
            send = {name: {'op': 'udp', 'host': s.getsockname()[0], 'port': s.getsockname()[1]}
                    for name, s in sockets.items()}
            self.attempt(**send)
            for s in sockets.values():
                s.settimeout(1)
                self.assertRaises(TimeoutError, s.recvfrom, 10)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as outside:
                    outside.sendto(b'x', s.getsockname())
                self.assertEqual(s.recvfrom(10)[0], b'x')
            found = self.attempt(
                local={'op': 'tcp', 'host': '127.0.0.1', 'port': server.getsockname()[1]},
                out={'op': 'tcp', 'host': '192.0.2.1', 'port': 443},
                name={'op': 'resolve', 'host': 'example.com'})
        self.assertNotIn('allowed', found.values(), found)

    def test_sign_in_opens_for_one_wake_only(self):
        signin = self.base / 'signin.json'
        rules = lambda: subprocess.check_output(['icacls', str(signin)])
        before, look = rules(), {'op': 'open', 'path': str(signin)}
        ours = self.sandbox
        with win_sandbox.create(self.base / 'grants', [signin]) as self.sandbox:
            self.sandbox.own(self.base / 'branch', win_sandbox.READ_TREE)
            self.assertEqual(self.attempt(a=look), {'a': 'refused'})
            self.sandbox.open_signin()
            self.assertEqual(self.attempt(a=look, w={'op': 'append', 'path': str(signin)}),
                             {'a': 'allowed', 'w': 'refused'})
            self.sandbox.grants.sweep()  # leaves a running wake alone
            self.assertEqual(self.attempt(a=look), {'a': 'allowed'})
            theirs, self.sandbox = self.sandbox, ours
            self.assertEqual(self.attempt(a=look), {'a': 'refused'})
        self.assertEqual(rules(), before)
        self.assertEqual(len(list((self.base / 'grants').glob('agent-bridge.*'))), 1)

    def test_a_folder_can_be_shown_and_stay_private(self):
        from agent_bridge.session_messaging import win_files
        folder = self.base / 'state'
        folder.mkdir()
        self.assertTrue(win_files.platform._protect_path(str(folder))[0])
        (folder / 'secret.txt').write_text('x')
        self.assertTrue(win_files.is_private(folder))
        self.sandbox.own(folder, win_sandbox.SEE_FOLDER)
        self.assertTrue(win_files.is_private(folder))
        self.assertTrue(win_files.is_private(folder / 'secret.txt', inherited=True))
        self.assertEqual(self.attempt(listed={'op': 'list', 'path': str(folder)},
                                      secret={'op': 'open', 'path': str(folder / 'secret.txt')}),
                         {'listed': 'refused', 'secret': 'refused'})
        self.sandbox.own(folder, '(RX)')
        self.assertFalse(win_files.is_private(folder))

    def test_sweep_closes_what_a_crash_left_open(self):
        signin = self.base / 'signin.json'
        rules = lambda: subprocess.check_output(['icacls', str(signin)])
        before = rules()
        script = ('import os, sys; from agent_bridge.session_messaging import win_sandbox as w\n'
                  'with w.create(sys.argv[1], [sys.argv[2]]) as s:\n    s.open_signin(); os._exit(0)')
        subprocess.run([sys.executable, '-c', script, str(self.base / 'grants'), str(signin)], check=True)
        self.assertNotEqual(rules(), before)
        self.sandbox.grants.sweep()
        self.assertEqual(rules(), before)
        self.assertEqual(len(list((self.base / 'grants').iterdir())), 1)

    def test_lasting_rules_can_be_taken_back(self):
        shared = self.base / 'shared'
        before = subprocess.check_output(['icacls', str(shared / 'inner/b.txt')])
        self.sandbox.allow(shared, win_sandbox.READ_TREE)
        self.assertNotEqual(subprocess.check_output(['icacls', str(shared / 'inner/b.txt')]), before)
        self.sandbox.grants.remove(self.base / 'private')
        self.assertEqual(self.attempt(a={'op': 'open', 'path': str(shared / 'a.txt')}), {'a': 'allowed'})
        self.sandbox.grants.remove(shared)
        self.assertEqual(subprocess.check_output(['icacls', str(shared / 'inner/b.txt')]), before)
        self.assertEqual(self.attempt(a={'op': 'open', 'path': str(shared / 'a.txt')}), {'a': 'refused'})

    def spawn(self, text):
        with open(os.devnull, 'r+b') as nothing:
            fd = nothing.fileno()
            return win_sandbox.spawn((*self.python, '-c', text, str(self.base / 'tmp/pids')), self.env,
                                     self.base / 'branch', sandbox=self.sandbox, stdin=fd, stdout=fd, stderr=fd)

    FAMILY = ('import os, subprocess, sys, time\n'
              'open(sys.argv[1], "a").write(f"{os.getpid()}\\n")\n'
              'depth = int(sys.argv[2]) if len(sys.argv) > 2 else 0\n'
              'if depth < 2:\n'
              '    subprocess.Popen([sys.executable, *sys.orig_argv[1:5], sys.argv[1], str(depth + 1)],'
              ' creationflags=0x208)\n'  # detached, in a group of its own
              'if depth != 1: time.sleep(60)\n')  # the middle one leaves at once

    def pids(self, count):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                found = [int(line) for line in (self.base / 'tmp/pids').read_text().split()]
            except (OSError, ValueError):
                found = []
            if len(found) == count:
                return found
            time.sleep(0.05)
        self.fail('the processes did not start')

    def tree(self):
        return WakeProcessTree(ProcessTable(), enumerate_pids, read_env, os.kill, store=self.base / 'tracker.db',
                               clock=time.monotonic, sleep=time.sleep)

    def test_stop_ends_detached_descendants(self):
        root = self.spawn(self.FAMILY)
        self.addCleanup(win_sandbox.release, root)
        tree = self.tree()
        tree.bind_launch('wake', root)
        pids = self.pids(3)
        self.assertTrue(tree.proves_descendant('wake', pids[2], root))
        self.assertFalse(tree.proves_descendant('wake', os.getpid(), root))
        self.assertFalse(tree.proves_descendant('wake', root, root))
        found = {match.pid for match in tree.find('wake')}
        self.assertTrue({root, pids[2]} <= found, found)
        began = time.monotonic()
        tree.terminate('wake', tree.find('wake'))
        self.assertLess(time.monotonic() - began, 5)
        self.assertTrue(all(win_process.absent(pid) for pid in pids))
        self.assertTrue(tree.confirm_none_survive('wake'))
        # A bridge that starts later reaches the same answer.
        self.assertTrue(self.tree().confirm_none_survive('wake'))

    def test_wake_ends_with_the_bridge(self):
        script = (Path(__file__).parent / 'win_orphan_wake.py')
        done = subprocess.run([sys.executable, str(script), str(self.base)], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        pid = int(done.stdout)
        deadline = time.monotonic() + 10
        while not win_process.absent(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(win_process.absent(pid))

    def test_input_output_and_exit(self):
        text = 'import sys; data = sys.stdin.buffer.read(); print(len(data)); sys.exit(7)'
        source, writer = os.pipe()
        reader, out = os.pipe()
        try:
            with win_sandbox.Feed(writer) as feed:
                pid = win_sandbox.spawn((*self.python, '-c', text), self.env, self.base / 'branch',
                                        sandbox=self.sandbox, stdin=source, stdout=out, stderr=out)
                self.addCleanup(win_sandbox.release, pid)
                os.close(source)
                os.close(out)
                self.assertRaises(BlockingIOError, win_sandbox.read_available, reader, 10)
                self.assertEqual(feed.write(b'x' * 300000), 300000)
            self.assertEqual(win_sandbox.reap(pid), (pid, 7))
            self.assertEqual(win_sandbox.read_available(reader, 100).strip(), b'300000')
            self.assertEqual(win_sandbox.read_available(reader, 100), b'')
        finally:
            os.close(reader)


if __name__ == '__main__':
    unittest.main()
