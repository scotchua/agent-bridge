"""Private state, locks and local connections on real Windows."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

SOURCE = str(Path(__file__).resolve().parents[1] / 'src')


@unittest.skipUnless(sys.platform == 'win32', 'uses real Windows files and pipes')
class WindowsFileTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix='ab state ')).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.root = self.folder / 'state'
        self.root.mkdir()

    def trusted(self, path=None):
        from agent_bridge.session_messaging.launcher import trusted_state_dir
        return trusted_state_dir(path or self.root)

    def icacls(self, path, *arguments):
        subprocess.run([r'C:\Windows\System32\icacls.exe', str(path), *arguments], check=True, capture_output=True)

    def test_the_state_folder_becomes_private_and_stays_usable(self):
        from agent_bridge.platform import platform
        self.icacls(self.root, '/grant', '*S-1-1-0:(OI)(CI)R')
        self.assertFalse(platform.observe_owner_only_acl(str(self.root))[0])
        self.assertEqual(self.trusted(), self.root)
        self.assertTrue(platform.observe_owner_only_acl(str(self.root))[0])
        (self.root / 'new.db').write_text('x')
        self.assertEqual(self.trusted(), self.root)
        self.assertEqual((self.root / 'new.db').read_text(), 'x')

    def test_an_entry_others_can_reach_is_refused(self):
        self.trusted()
        entry = self.root / 'audit.db'
        entry.write_text('x')
        self.icacls(entry, '/grant', '*S-1-1-0:R')
        with self.assertRaises(ValueError):
            self.trusted()

    def test_links_and_folders_outside_the_profile_are_refused(self):
        from agent_bridge.session_messaging import account, win_files
        self.trusted()
        subprocess.run([r'C:\Windows\System32\cmd.exe', '/c', 'mklink', '/J', str(self.root / 'j'),
                        str(self.folder)], check=True, capture_output=True)
        with self.assertRaises(ValueError):
            self.trusted()
        with self.assertRaises(ValueError):
            win_files.private_folder(self.root / 'j' / 'state', account.home())
        for path in (r'C:\Windows\Temp', account.home(), 'state'):
            with self.subTest(path), self.assertRaises(ValueError):
                win_files.private_folder(path, account.home())

    def test_an_ancestor_others_can_change_is_refused(self):
        self.icacls(self.folder, '/grant', '*S-1-1-0:(M)')
        with self.assertRaises(ValueError):
            self.trusted()

    def test_a_lock_excludes_other_holders_and_ends_with_the_file(self):
        from agent_bridge.session_messaging import file_lock
        path = self.root / 'x.lock'
        path.write_bytes(b'content')
        with path.open('r+b') as first, path.open('r+b') as second:
            file_lock.take(first)
            self.assertEqual(second.read(), b'content')
            for shared in (False, True):
                with self.assertRaises(OSError):
                    file_lock.take(second, shared=shared)
        with path.open('rb') as first, path.open('rb') as second:
            file_lock.take(first, shared=True)
            file_lock.take(second, shared=True)

    def test_state_opens_and_delivery_has_one_owner(self):
        from agent_bridge.session_messaging import launcher
        from agent_bridge.session_messaging.lifecycle import Lifecycle
        root, audit, switches = launcher._state({'state_dir': str(self.root)})
        self.assertFalse(switches.global_enabled())
        first = Lifecycle(root / 'lifecycle.db', audit, None, None)
        try:
            with self.assertRaisesRegex(RuntimeError, 'already owned'):
                Lifecycle(root / 'lifecycle.db', audit, None, None)
        finally:
            first.close()
        Lifecycle(root / 'lifecycle.db', audit, None, None).close()


CLIENT = """
import json, os, sys
from agent_bridge.session_messaging import win_pipe
with win_pipe.connect(sys.argv[1], 5) as pipe:
    pipe.sendall(b'a' * int(sys.argv[2]) + bytes([10]))
    data = b''
    while chunk := pipe.recv(4096):
        data += chunk
print(json.dumps([len(data), os.getpid()]))
"""


@unittest.skipUnless(sys.platform == 'win32', 'uses real Windows files and pipes')
class WindowsPipeTests(unittest.TestCase):
    def setUp(self):
        from agent_bridge.session_messaging import win_pipe
        self.pipe = win_pipe
        self.path = os.path.join(tempfile.gettempdir(), f'ab-{os.getpid()}-{self.id()}', 'broker.sock')

    def test_both_ends_know_the_other_and_a_reply_survives_the_close(self):
        from agent_bridge.session_messaging import account
        from agent_bridge.session_messaging.broker import PeerCredentials
        with self.pipe.Listener(self.path) as listener:
            listener.settimeout(10)
            for size in (1, 200000):  # the second is larger than the pipe holds
                child = subprocess.Popen([sys.executable, '-c', CLIENT, self.path, str(size)],
                                         env={**os.environ, 'PYTHONPATH': SOURCE}, stdout=subprocess.PIPE)
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(10)
                    data = b''
                    while not data.endswith(b'\n'):
                        data += conn.recv(4096)
                    peer, owner = PeerCredentials().pid(conn), PeerCredentials().uid(conn)
                    conn.sendall(b'b' * 5000)
                got, pid = json.loads(child.communicate(timeout=10)[0])
                self.assertEqual((len(data), got, peer, owner), (size + 1, 5000, pid, account.current()))

    def test_nobody_listening_a_second_listener_and_timeouts(self):
        with self.assertRaises(FileNotFoundError):
            self.pipe.connect(self.path, 0.2)
        with self.pipe.Listener(self.path) as listener:
            with self.assertRaises(OSError):
                self.pipe.Listener(self.path)
            listener.settimeout(0.05)
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    listener.accept()
            with self.pipe.connect(self.path, 1) as client:
                conn, _ = listener.accept()
                with conn:
                    self.assertEqual(client.peer_pid(), os.getpid())
                    conn.settimeout(0.05)
                    with self.assertRaises(TimeoutError):
                        conn.recv(10)
                    with self.assertRaises(TimeoutError):
                        conn.sendall(b'x' * 1000000)
            self.pipe.connect(self.path, 1).close()  # leaves at once
            conn, _ = listener.accept()
            with conn:
                self.assertEqual(conn.recv(10), b'')
            with self.pipe.connect(self.path, 1):
                listener.accept()[0].close()
        with self.assertRaises(FileNotFoundError):
            self.pipe.connect(self.path, 0.2)

    def test_the_broker_serves_many_callers(self):
        from agent_bridge.session_messaging import launcher
        root = Path(tempfile.mkdtemp(prefix='ab broker ')).resolve()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        broker = launcher.build_broker({'state_dir': str(root / 'state'), 'providers': {}}, 1, include_wakes=False)
        address, stop, answers = root / 'run' / 'broker.sock', threading.Event(), []
        with broker.bind(str(address)) as listener:
            thread = threading.Thread(target=broker.serve_forever, args=(listener, stop))
            thread.start()
            try:
                callers = [threading.Thread(target=lambda: answers.append(
                    launcher.request(address, {'action': 'identity'}, 10))) for _ in range(12)]
                for caller in callers:
                    caller.start()
                for caller in callers:
                    caller.join(15)
                self.assertEqual(answers, [{'ok': False}] * 12)
            finally:
                stop.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
