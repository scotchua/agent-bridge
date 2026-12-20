import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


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
            with self.assertRaises(ValueError):
                trusted_state_dir(link)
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
            os.chmod(d, 0o700)

    def test_client_sends_nothing_to_another_account(self):
        from agent_bridge.session_messaging import launcher
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 's')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path); server.listen()
            got = []
            def accept():
                conn, _ = server.accept()
                conn.settimeout(0.5)
                try:
                    got.append(conn.recv(100))
                except OSError:
                    got.append(b'')
                conn.close()
            t = threading.Thread(target=accept, daemon=True); t.start()
            with patch('agent_bridge.session_messaging.broker.PeerCredentials.uid', return_value=os.geteuid() + 1):
                self.assertIsNone(launcher.request(path, {'secret': 'body'}))
            t.join(2); server.close()
            self.assertEqual(got, [b''])

    def test_peer_uid_reads_this_account(self):
        from agent_bridge.session_messaging.broker import PeerCredentials
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with a, b:
            self.assertEqual(PeerCredentials().uid(a), os.geteuid())


if __name__ == '__main__':
    unittest.main()
