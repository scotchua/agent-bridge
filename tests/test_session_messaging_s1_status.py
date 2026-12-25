"""status says what works, item by item, and never prints private content."""
import json
import os
import socket
import sqlite3
import threading
import unittest

from agent_bridge.session_messaging import controls, installer, services, status
from test_session_messaging_s1_setup import HostCase

ITEMS = ('settings', 'hook', 'broker service', 'delivery service', 'socket owner', 'global switch',
         'allowed folders', 'registered sessions', 'input measurements', 'safety check')


class StatusTests(HostCase):
    def run_status(self):
        host = self.host()
        code = status.status(host)
        lines = dict(line.split(': ', 1) for line in host.stdout.getvalue().splitlines() if ': ' in line)
        return code, lines, host.stdout.getvalue()

    def working(self, name):
        return self.run_status()[1][name].startswith('working')

    def ready(self):
        """Everything a wake needs that 1B-1 can provide."""
        self.setup_done([str(self.project)])
        controls.on(self.host(answer='turn on'))
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        path = self.block()['socket']
        os.makedirs(os.path.dirname(path), exist_ok=True)
        server.bind(path)
        server.listen(32)
        with sqlite3.connect(self.state() / 'registry.db') as db:
            db.execute('CREATE TABLE sessions (session_id TEXT, cwd TEXT, opted_in INTEGER)')
            db.execute("INSERT INTO sessions VALUES ('secret-session-id', 'x', 1)")

    def test_before_setup(self):
        code, lines, _ = self.run_status()
        self.assertEqual(code, 1)
        for name in ITEMS:
            self.assertTrue(lines[name].startswith('NOT working'), name)
        self.assertFalse(self.state().exists())

    def test_wakes_are_plainly_refused_after_setup(self):
        self.ready()
        code, lines, out = self.run_status()
        self.assertEqual(code, 1)
        for name in ITEMS[:-2]:
            self.assertTrue(lines[name].startswith('working'), (name, lines[name]))
        self.assertIn('not measured yet', lines['input measurements'])
        self.assertIn('not checked yet', lines['safety check'])
        self.assertIn('2.1.300', lines['safety check'])
        self.assertIn('1 registered', lines['registered sessions'])
        self.assertIn('none recorded', lines['last blocked wake'])
        self.assertNotIn('secret-session-id', out)

    def test_only_sessions_that_could_be_woken_need_the_check(self):
        root = self.root / 'state-of-folders'
        root.mkdir()
        with sqlite3.connect(root / 'registry.db') as db:
            db.execute('CREATE TABLE sessions (provider TEXT, cwd TEXT, opted_in INTEGER)')
            db.executemany('INSERT INTO sessions VALUES (?,?,?)', [
                ('claude', str(self.project / 'in'), 1), ('claude', str(self.project / 'not-signed-up'), 0),
                ('claude', str(self.root / 'elsewhere'), 1), ('claude', str(self.project) + '-beside', 1)])
        db.close()
        self.assertEqual(status._session_folders(str(root), [str(self.project)]),
                         [os.path.realpath(self.project / 'in')])

    def test_an_app_folder_that_cannot_sign_up_is_named(self):
        self.assertNotIn('desktop app', self.run_status()[1])
        self.app_copies.return_value = ['/moved/claude.app/Contents/MacOS/claude']
        line = self.run_status()[1]['desktop app']
        self.assertTrue(line.startswith('NOT working'))
        self.assertIn('/moved/claude.app', line)

    def test_each_broken_item(self):
        self.ready()
        self.settings.write_text('{}')
        self.assertFalse(self.working('hook'))
        self.manager.loaded[services.LABELS['broker']] = 'loaded'
        self.assertFalse(self.working('broker service'))
        services.plist_path(self.home, 'delivery').write_text('changed')
        self.assertFalse(self.working('delivery service'))
        os.unlink(self.block()['socket'])
        self.assertFalse(self.working('socket owner'))
        controls.off(self.host())
        self.assertFalse(self.working('global switch'))
        self.project.rmdir()
        self.assertFalse(self.working('allowed folders'))
        with sqlite3.connect(self.state() / 'registry.db') as db:
            db.execute('DELETE FROM sessions')
        self.assertFalse(self.working('registered sessions'))
        (self.repo / 'config' / 'local.json').write_text('{')
        self.assertIn('not valid JSON', self.run_status()[1]['settings'])

    def test_delivery_waiting_for_the_room_is_not_working(self):
        self.ready()
        cfg, stop = self.block(), threading.Event()

        def build(*args):
            stop.set()
            raise RuntimeError('Lifecycle database already owned')

        services.run_delivery(stop, lambda: (cfg, 1), lambda text: None, build=build)
        line = self.run_status()[1]['delivery service']
        self.assertTrue(line.startswith('NOT working'), line)
        self.assertIn('owns delivery', line)

    def test_last_blocked_wake_is_a_reason_without_ids(self):
        self.setup_done()

        class Coordinator:
            ownership = staticmethod(lambda target: 'unknown')
            last_block = staticmethod(lambda: (4321, 'unregistered'))

        coordinator = Coordinator()
        services.record_blocks(coordinator, str(self.state()), clock=lambda: 0)
        self.assertEqual(coordinator.ownership(None), 'unknown')
        saved = json.loads(open(services.last_block_path(str(self.state()))).read())
        self.assertEqual(saved, {'at': 0, 'reason': 'unregistered'})
        _, lines, out = self.run_status()
        self.assertTrue(lines['last blocked wake'].startswith('unregistered at '))
        self.assertNotIn('4321', out)


if __name__ == '__main__':
    unittest.main()
