import io
import json
import os
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_bridge.session_messaging import launcher


class LauncherTests(unittest.TestCase):
    def test_hook_sends_only_host_session_id_and_event(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile(mode='w+') as stdin:
            stdin.write('{"session_id":"abc", "source":"resume", "provider":"ignored"}')
            stdin.seek(0)
            with patch.dict(os.environ, {'HOME': tmp}), patch.object(launcher, 'settings', return_value={'enabled': True, 'socket': tmp + '/socket'}), patch('sys.stdin', stdin), patch.object(launcher, 'request') as request:
                self.assertEqual(launcher.start_hook(), 0)
                request.assert_called_once_with(tmp + '/socket', {'action': 'start_hook', 'session_id': 'abc', 'event': 'resume'}, launcher.SIGN_UP_SECONDS)

    def test_hook_fails_silently(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile(mode='w+') as stdin:
            stdin.write('bad json')
            stdin.seek(0)
            with patch.dict(os.environ, {'HOME': tmp}), patch.object(launcher, 'settings', return_value={'enabled': True, 'socket': tmp + '/missing'}), patch('sys.stdin', stdin), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(launcher.start_hook(), 0)
                self.assertEqual(out.getvalue(), '')

    def test_hook_config_does_not_write_home(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'HOME': tmp}), patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(launcher.main(['session-messaging', 'hook-config', '--provider', 'claude']), 0)
            self.assertIn('agent-bridge session-hook start', out.getvalue())
            self.assertEqual(os.listdir(tmp), [])
