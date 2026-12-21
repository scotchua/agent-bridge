from contextlib import nullcontext
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


@unittest.skipUnless(hasattr(os, 'geteuid') and hasattr(socket, 'AF_UNIX'), 'session messaging is macOS and Linux only')
class SecurityPassTests(unittest.TestCase):
    def test_store_check_without_the_process_fails_closed(self):
        from agent_bridge.session_messaging.broker import Provider
        provider = Provider(lambda p: True, lambda session: True, lambda p, a: {'tui'})
        with self.assertRaises(TypeError):
            provider.store('abc', SimpleNamespace(provider_pid=1))

    def test_metadata_keys_are_screened(self):
        from agent_bridge.session_messaging.screen import screen
        key = 'Z1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0'
        result = screen('hello', 'internal', {key: 'x'})
        self.assertFalse(result.accepted)

    def test_state_dir_refuses_symlinks(self):
        from agent_bridge.session_messaging.launcher import trusted_state_dir
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / 'real'; real.mkdir(mode=0o700)
            link = Path(d) / 'link'; link.symlink_to(real)
            os.chmod(d, 0o700)
            # A symlinked path is resolved once; only the real path is used.
            self.assertEqual(trusted_state_dir(link), Path(os.path.realpath(real)))
            (real / 'registry.db').symlink_to(Path(d) / 'elsewhere')
            with self.assertRaises(ValueError):
                trusted_state_dir(real)
            (real / 'registry.db').unlink()
            os.chmod(d, 0o700)
            trusted_state_dir(real)

    def test_state_dir_refuses_a_writable_ancestor(self):
        from agent_bridge.session_messaging.launcher import trusted_state_dir
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o777)
            state = Path(d) / 's'; state.mkdir(mode=0o700)
            with self.assertRaises(ValueError):
                trusted_state_dir(state)
            # A symlink through a private directory to a state dir under a
            # writable directory is judged by the real ancestors.
            private = Path(d) / 'p'; private.mkdir(mode=0o700)
            (private / 'link').symlink_to(state)
            with self.assertRaises(ValueError):
                trusted_state_dir(private / 'link')
            os.chmod(d, 0o700)

    def test_state_dir_is_locked_before_its_entries_are_checked(self):
        from agent_bridge.session_messaging.launcher import trusted_state_dir
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o700)
            state = Path(d) / 's'; state.mkdir(mode=0o777)
            os.chmod(state, 0o777)
            modes = []
            real_scandir = os.scandir
            def scandir(path):
                modes.append(os.stat(path).st_mode & 0o777)
                return real_scandir(path)
            with patch('agent_bridge.session_messaging.launcher.os.scandir', side_effect=scandir):
                trusted_state_dir(state)
            self.assertEqual(modes, [0o700])  # already locked when the scan starts

    def test_state_is_resolved_once_per_process(self):
        from agent_bridge.session_messaging import launcher
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o700)
            a = Path(d) / 'a'; b = Path(d) / 'b'
            a.mkdir(mode=0o700); b.mkdir(mode=0o700)
            link = Path(d) / 'link'; link.symlink_to(a)
            cfg = {'state_dir': str(link)}
            first = launcher._state(cfg)[0]
            link.unlink(); link.symlink_to(b)
            self.assertEqual(launcher._state(cfg)[0], first)
            # The cached path is re-checked without following symlinks: if a
            # component of it becomes a symlink, startup refuses.
            moved = Path(d) / 'moved'; a.rename(moved); a.symlink_to(moved)
            with self.assertRaises(ValueError):
                launcher._state(cfg)
            launcher._RESOLVED_STATE.pop(str(link), None)

    def test_symlink_ancestor_on_resolved_path_is_refused(self):
        from agent_bridge.session_messaging.launcher import trusted_state_dir
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o700)
            real = Path(d) / 'real'; (real / 's').mkdir(parents=True, mode=0o700)
            link = Path(d) / 'link'; link.symlink_to(real)
            with patch('agent_bridge.session_messaging.launcher.os.path.realpath', return_value=str(link / 's')):
                with self.assertRaises(ValueError):
                    trusted_state_dir(link / 's')

    def test_stored_identity_is_rechecked_on_use(self):
        from agent_bridge.session_messaging.broker import IdentityBroker, Provider
        record = SimpleNamespace(provider='p', provider_start='1', session_id='abc')
        allowed = []
        provider = Provider(lambda path: path == '/p', lambda sid, rec: bool(allowed), lambda p, a: {'tui'})
        registry = SimpleNamespace(lookup_caller=lambda pid: record, verified_modes={})
        broker = IdentityBroker(registry, {'p': provider})
        process = SimpleNamespace(pid=5, ppid=1, start='1', executable='/p')
        broker._chain = lambda pid: iter([process])
        broker._provider = lambda proc: 'p'
        self.assertIsNone(broker.identity(5))
        allowed.append(True)
        self.assertIs(broker.identity(5), record)

    def test_client_sends_nothing_to_another_account(self):
        from agent_bridge.session_messaging import launcher
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 's')
            with patch('agent_bridge.session_messaging.broker.PeerCredentials.uid', return_value=os.geteuid() + 1):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                    try:
                        server.bind(path)
                    except PermissionError:
                        # Restricted offline hosts may allow Unix socketpairs
                        # but refuse named binds. Keep the real byte check.
                        client, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                        with client, peer:
                            connected = SimpleNamespace(connect=lambda _: None, settimeout=client.settimeout,
                                                        sendall=client.sendall, recv=client.recv)
                            sockets = SimpleNamespace(AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM,
                                                      socket=lambda *_: nullcontext(connected))
                            with patch.object(launcher, 'socket', sockets):
                                self.assertIsNone(launcher.request(path, {'secret': 'body'}))
                            client.shutdown(socket.SHUT_WR)
                            self.assertEqual(peer.recv(100), b'')
                        return
                    server.listen()
                    self.assertIsNone(launcher.request(path, {'secret': 'body'}))
                    conn, _ = server.accept()
                    with conn:
                        conn.settimeout(0.5)
                        self.assertEqual(conn.recv(100), b'')

    def test_peer_uid_reads_this_account(self):
        from agent_bridge.session_messaging.broker import PeerCredentials
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            self.assertEqual(PeerCredentials().uid(a), os.geteuid())


if __name__ == '__main__':
    unittest.main()
