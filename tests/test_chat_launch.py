import contextlib
import json
import os
import sys
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from test_chat_storage import StorageTests
from agent_bridge import config, onboard
from agent_bridge.chat.__main__ import _local_opener, build_app
from agent_bridge.chat.policy import SETTINGS_CHANGED
from unittest.mock import patch


class LaunchTests(StorageTests):
    def test_launcher_sets_private_file_creation_policy_before_database(self):
        from agent_bridge.chat import __main__ as launch
        with patch.object(launch.bridge_store, 'set_umask', wraps=launch.bridge_store.set_umask) as private:
            app = build_app(Path(self.temp.name)/'private-state')
            self.addCleanup(app[0].server_close)
            private.assert_called_once()

    def test_optional_providers_are_not_registered_by_default(self):
        app = build_app(Path(self.temp.name)/'configured')
        self.addCleanup(app[0].server_close)
        self.assertEqual(set(app[2].adapters), {'claude', 'codex'})

    def test_local_first_large_prompt_is_capped_before_provider_dispatch(self):
        app = build_app(Path(self.temp.name)/'local-first')
        self.addCleanup(app[0].server_close)
        adapter = app[2].adapters['claude']
        adapter.cfg.raw['local_first'] = {'enabled': True, 'read_gate_min_bytes': 1}
        with patch.object(adapter, 'status', return_value={'state': 'ready'}), patch('agent_bridge.chat.adapters.broker.start') as start:
            with self.assertRaises(ValueError):
                adapter.start('large enough', 'synthetic')
        start.assert_not_called()

    def test_explicit_hermes_path_registers_optional_adapter(self):
        executable = Path(self.temp.name) / 'hermes.exe'
        executable.write_bytes(b'fixture')
        app = build_app(Path(self.temp.name) / 'hermes-state', hermes_executable=executable)
        self.addCleanup(app[0].server_close)
        self.assertEqual(set(app[2].adapters), {'claude', 'codex', 'hermes'})

    def test_explicit_grok_state_registers_optional_adapter(self):
        app = build_app(Path(self.temp.name)/'grok-state', grok_state_dir=Path(self.temp.name)/'grok')
        self.addCleanup(app[0].server_close)
        self.assertEqual(set(app[2].adapters), {'claude', 'codex', 'grok'})

    def test_ready_grok_is_not_given_a_peer_round_token(self):
        with patch('agent_bridge.chat.__main__.GrokAdapter.status', return_value={'state': 'ready'}):
            server, store, _, _ = build_app(Path(self.temp.name) / 'grok-room', grok_state_dir=Path(self.temp.name) / 'grok-queue')
        self.addCleanup(server.server_close)
        self.assertIn('grok', store.participants)
        self.assertNotIn('grok', server.rounds_token)
        self.assertNotIn('grok', server.peer_rounds.participants)

    def test_grok_queue_cannot_be_inside_room_state(self):
        root = Path(self.temp.name) / 'room'
        with self.assertRaises(ValueError):
            build_app(root, grok_state_dir=root / 'grok')
        with self.assertRaises(ValueError):
            build_app(root, grok_state_dir=root.parent)
    def test_existing_instance_probe_disables_proxy_and_redirects(self):
        with patch('agent_bridge.chat.__main__.urllib.request.build_opener') as build:
            _local_opener()
            handlers = build.call_args.args
            self.assertEqual(handlers[0].proxies, {})
            self.assertIsNone(handlers[1].redirect_request(None, None, 302, '', {}, 'http://proxy.invalid'))

    def test_launch_recovers_without_model_calls(self):
        root = Path(self.temp.name) / 'state with spaces'
        app = build_app(root, allow_client=False)
        self.addCleanup(app[0].server_close)
        store = app[1]
        room = store.rooms()[0]['id']
        store.submit(room, 'r', 'test', ['claude'], 'synthetic')
        app[0].server_close()
        restarted = build_app(root, allow_client=False)
        self.addCleanup(restarted[0].server_close)
        self.assertEqual(restarted[1].snapshot(room)['jobs'][0]['status'], 'failed')
        # The runtime stores the canonical filesystem path. On macOS, a
        # temporary directory can be spelled /var/... while resolve() returns
        # /private/var/..., even though both names identify the same folder.
        self.assertEqual(restarted[1].path.parent, root.resolve())

    def open_room(self, name):
        """A real room on made-up settings, with a way to send it an internal message."""
        home = Path(self.temp.name, name)
        local = home / 'local.json'
        notes = home / '.agent-bridge' / 'onboarding' / onboard.GUIDED_NOTES
        notes.parent.mkdir(parents=True)
        local.write_text('{}')

        def setup_ran_from(folder):
            record = {'folder': folder}
            notes.write_text(json.dumps({**record, 'checksum': onboard.notes_checksum(record)}))
        setup_ran_from('old')
        for patcher in (patch.object(config, 'local_config_path', return_value=str(local)),
                        patch.dict(os.environ, {'HOME': str(home), 'USERPROFILE': str(home)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        server, store, dispatcher, token = build_app(home / 'room')
        self.addCleanup(server.server_close)
        (home / 'room' / 'canary-results.json').write_text('{}')
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        self.addCleanup(serving.join, 5)
        self.addCleanup(server.shutdown)
        room, url = store.rooms()[0]['id'], f'http://127.0.0.1:{server.server_address[1]}'
        adapter = dispatcher.adapters['claude']

        def send(request_id):
            body = {'request_id': request_id, 'text': 'made-up', 'recipients': ['claude'], 'classification': 'internal'}
            request = urllib.request.Request(f'{url}/api/rooms/{room}/messages', json.dumps(body).encode(), method='POST', headers={
                'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'Origin': url})
            with checked():
                try:
                    with _local_opener().open(request, timeout=10) as response:
                        return response.status
                except urllib.error.HTTPError as error:
                    with error:
                        return error.code

        @contextlib.contextmanager
        def checked():
            with patch('agent_bridge.chat.adapters.setup_cmd.validate_promotion'), \
                    patch('agent_bridge.chat.adapters.health.inspect_peer', return_value={'auth': {'state': 'signed_in'}}):
                yield
        return local, setup_ran_from, send, checked, adapter, dispatcher, store, room

    def test_an_open_room_stops_sending_when_settings_change(self):
        for name in ('same folder', 'newer folder', 'file gone', 'notes damaged'):
            with self.subTest(name):
                local, setup_ran_from, send, checked, adapter, dispatcher, store, room = self.open_room(name)
                self.assertEqual(send('waiting'), 200)
                before = local.read_bytes()
                if name == 'same folder':
                    local.write_text('{"allowed_source_classifications": ["public"]}')
                elif name == 'newer folder':
                    setup_ran_from('new')
                elif name == 'file gone':
                    local.unlink()
                else:
                    (local.parent / '.agent-bridge' / 'onboarding' / onboard.GUIDED_NOTES).write_text('{')
                self.assertEqual(send('after'), 400)
                with checked(), patch('agent_bridge.chat.adapters.broker.start') as start:
                    self.assertTrue(dispatcher.run_once())  # The turn that was already waiting.
                    self.assertEqual(adapter.status(), {'state': 'settings_changed', 'detail': SETTINGS_CHANGED})
                    start.assert_not_called()
                self.assertEqual([(job['status'], job['error']) for job in store.snapshot(room)['jobs']],
                                 [('failed', SETTINGS_CHANGED)])
                local.write_bytes(before)
                if name in ('same folder', 'file gone'):  # Nothing is different any more.
                    self.assertEqual(send('put back'), 200)

    def test_a_change_during_the_last_checks_stops_the_send(self):
        local, _, _, checked, adapter, *_ = self.open_room('during the checks')

        def slow_check(*_):
            local.write_text('{"allowed_source_classifications": ["public"]}')
            return {'auth': {'state': 'signed_in'}}
        with checked(), patch('agent_bridge.chat.adapters.health.inspect_peer', side_effect=slow_check), \
                patch('agent_bridge.chat.adapters.broker.start') as start:
            with self.assertRaisesRegex(ValueError, 'Your settings changed'):
                adapter.start('made-up', 'internal')
        start.assert_not_called()

    def test_opening_the_room_again_uses_the_new_settings_once_nothing_is_working(self):
        from agent_bridge.chat import __main__ as launch
        home = Path(self.temp.name, 'again')
        home.mkdir()
        local, state, opened = home / 'local.json', home / 'room', []
        local.write_text('{}')
        for patcher in (patch.object(config, 'local_config_path', return_value=str(local)),
                        patch.dict(os.environ, {'HOME': str(home), 'USERPROFILE': str(home)}),
                        patch.object(launch.webbrowser, 'open', side_effect=opened.append)):
            patcher.start()
            self.addCleanup(patcher.stop)

        def double_click(rooms):
            """Runs the icon's command until it ends, or its room is open."""
            thread = threading.Thread(target=launch.main, args=(['--open', '--state-dir', str(state)],), daemon=True)
            thread.start()
            deadline = time.monotonic() + 30
            while len(opened) < rooms and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(opened), rooms)
            return thread
        first = double_click(1)
        double_click(2).join(10)
        self.assertEqual(opened[1], opened[0])
        local.write_text('{"allowed_source_classifications": ["public"]}')
        store = launch.RoomStore(state / 'chat.sqlite', participants=('claude', 'codex'))
        room = store.rooms()[0]['id']
        with patch.object(launch.RoomStore, 'working', return_value=True):
            double_click(3).join(10)
        self.assertEqual(opened[2], opened[0])  # A reply is still coming, so it stays.
        self.assertTrue(first.is_alive())
        second = double_click(4)
        first.join(10)
        self.assertFalse(first.is_alive())
        self.assertNotEqual(opened[3], opened[0])
        self.assertEqual(launch.RoomStore(state / 'chat.sqlite', participants=('claude', 'codex')).rooms()[0]['id'], room)
        local.unlink()
        runtime = json.loads((state / 'runtime.json').read_text())
        self.assertTrue(launch._closing_for_new_settings(f"http://127.0.0.1:{runtime['port']}", runtime['token']))
        second.join(10)
        self.assertFalse(second.is_alive())
        self.assertFalse((state / 'runtime.json').exists())

    def test_a_room_that_cannot_say_stays_open(self):
        from agent_bridge.chat import __main__ as launch
        with patch.object(launch, '_local_opener') as opener:
            opener.return_value.open.side_effect = urllib.error.URLError('gone')
            self.assertFalse(launch._closing_for_new_settings('http://127.0.0.1:1', 'made-up'))

    def test_entrypoint_help_works_from_other_directory(self):
        script = Path(__file__).resolve().parents[1] / 'start_chat.py'
        result = subprocess.run([sys.executable, str(script), '--help'], cwd=self.temp.name, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--open', result.stdout)
