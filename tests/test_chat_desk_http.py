"""Review Desk API tests, including real loopback requests with fake tools."""
import http.client
from html.parser import HTMLParser
from io import BytesIO
import json
import os
import threading
import unittest
from unittest.mock import patch

if __package__:
    from .test_chat_desk_run import Adapter, answer
else:
    from test_chat_desk_run import Adapter, answer
if __package__:
    from .test_chat_desk_store import DeskTest
else:
    from test_chat_desk_store import DeskTest
from agent_bridge.chat import desk_api
from agent_bridge.chat.__main__ import build_app
from agent_bridge.chat.desk_run import DeskRunner
from agent_bridge.chat.desk_store import desk_enabled
from agent_bridge.chat.dispatch import Dispatcher
from agent_bridge.chat.server import create_server
from agent_bridge.chat.storage import RoomStore


class APITest(DeskTest):
    def setUp(self):
        super().setUp()
        self.adapters = {tool: Adapter() for tool in ('claude', 'codex')}
        self.runner = DeskRunner(self.store, self.adapters)
        self.addCleanup(self.runner.close)
        self.api = desk_api.DeskAPI(self.store, self.runner)

    def call(self, path, body=None):
        raw = json.dumps(body).encode() if body is not None else b''
        return self.api.handle('GET' if body is None else 'POST', '/api/desk' + path,
                               {'Content-Type': 'application/json', 'Content-Length': str(len(raw))},
                               BytesIO(raw))

    def test_list_is_independent_of_readiness_and_status_is_cached(self):
        with patch.object(self.runner, 'status', wraps=self.runner.status) as status:
            with patch.object(desk_api, 'monotonic', side_effect=[10, 10, 69, 70, 70]):
                self.assertEqual(self.call('/items')[1]['items'], [])
                status.assert_not_called()
                self.assertEqual(self.call('/status')[1]['tools']['claude']['state'], 'ready')
                self.adapters['claude'].state = 'signed_out'
                self.assertEqual(self.call('/status')[1]['tools']['claude']['state'], 'ready')
                self.assertEqual(self.call('/status')[1]['tools']['claude']['state'], 'signed_out')
                self.assertEqual(status.call_count, 2)

    def test_preview_lead_and_consent_match_first_sent_prompt(self):
        text = 'Write a script.'
        status, plan = self.call('/preview', {'text': text, 'choice': 'claude'})
        self.assertEqual(status, 200)
        self.assertEqual((plan['lead'], plan['reason'], plan['reviewer']),
                         ('claude', 'because you chose it', 'codex'))
        self.adapters['claude'].answers.append(answer('Example script'))
        self.adapters['codex'].answers.append(answer())
        status, result = self.call('/items', {'text': text, 'choice': 'claude'})
        self.assertEqual(status, 200)
        self.assertEqual(result['status'], 'needs_ok')
        self.assertEqual([entry['company'] for entry in result['tools']], ['Anthropic', 'OpenAI'])
        path = f"/items/{result['item_id']}/start"
        body = {'rev': result['rev'], 'choice': 'claude'}
        self.assertEqual(self.call(path, {**body, 'consent': {'tools': ['claude']}})[1]['status'], 'needs_ok')
        self.assertEqual(self.adapters['claude'].prompts, [])
        _, running = self.call(path, {**body, 'consent': result['consent']})
        self.assertEqual(self.runner.wait(running['run_id'], 30)['status'], 'done')
        self.assertEqual(self.adapters['claude'].prompts, [plan['prompt']])
        detail = self.call(f"/items/{result['item_id']}")[1]
        self.assertEqual(detail['sent'][0], {'tool': 'claude', 'role': 'write', 'prompt': plan['prompt']})
        self.assertEqual(detail['reviewers'], ['codex'])

    def test_stale_rev_and_server_diff(self):
        item = self.receive('Same\nNew line\n')
        self.receive('Same\nLater line\n')
        path = f"/items/{item['id']}"
        status, data = self.call(path + '/edit', {'rev': item['rev'], 'text': 'Another edit'})
        self.assertEqual((status, data), (409, {'error': 'This changed while you were looking.'}))
        self.assertEqual(self.call(path)[1]['pending_diff'], [
            {'op': 'same', 'text': 'Same\n'}, {'op': 'removed', 'text': 'New line\n'},
            {'op': 'added', 'text': 'Later line\n'},
        ])

    def test_workspace_private_blocks_send(self):
        self.assertEqual(self.call('/workspace', {'private': True}), (200, {'private': True}))
        status, result = self.call('/items', {'text': 'Write a small guide.'})
        self.assertEqual((status, result['status']), (200, 'blocked'))
        self.assertEqual(self.store.item(result['item_id'])['request'], 'Write a small guide.')
        self.assertTrue(all(not adapter.prompts for adapter in self.adapters.values()))

    def test_page_is_told_why_an_item_is_not_sent(self):
        item = self.receive('Text')
        path = f"/items/{item['id']}"
        rev = lambda: self.store.item(item['id'])['rev']
        steps = [
            (None, None, 'Unsorted'),
            (path + '/move', {}, ''),
            (path + '/keep-private', {'private': True}, 'Keep private'),
            (path + '/keep-private', {'private': False}, ''),
            ('/workspace', {'private': True}, 'My work is marked private'),
        ]
        for route, body, reason in steps:
            with self.subTest(route=route, body=body):
                if route:
                    body = body if route == '/workspace' else {**body, 'rev': rev()}
                    self.assertEqual(self.call(route, body)[0], 200)
                said = self.call(path)[1]['not_sent']
                self.assertEqual(bool(said), bool(reason))
                self.assertIn(reason, said)
                if reason:
                    result = self.call(path + '/review', {'rev': rev()})[1]
                    self.assertEqual((result['status'], result['message']), ('blocked', said))
        self.assertTrue(all(not adapter.prompts for adapter in self.adapters.values()))

    def test_returned_draft_says_so_in_the_list(self):
        item = self.receive('Text')
        self.call(f"/items/{item['id']}/approve", {'rev': item['rev']})
        self.receive('New text')
        self.assertEqual(self.call('/items')[1]['items'][0]['message'], 'Changed since you approved it')

    def test_invalid_types_do_not_save_or_send(self):
        for path, body in [('/items', {'text': 'Draft', 'choice': []}), ('/items', {'text': '\ud800'}),
                           ('/items', {'text': ''}), ('/workspace', {'private': 1})]:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.call(path, body)[0], 400)
        self.assertEqual(self.store.items(), [])


class DeskPage(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class StaticTest(unittest.TestCase):
    def test_text_rendering_avoids_html_and_code_sinks(self):
        page = desk_api.asset('/')[1].decode('utf-8')
        self.assertIn('target="_blank" rel="noopener noreferrer"', page)
        scripts = []
        for tag, attrs in DeskPage(page).tags:
            self.assertFalse(any(name.startswith('on') for name in attrs))
            if tag == 'script':
                self.assertIn('defer', attrs)
                scripts.append(attrs['src'])
        self.assertEqual(scripts, ['/desk-item.js', '/desk.js'])
        for path in scripts:
            with self.subTest(path=path):
                mime, script = desk_api.asset(path)
                self.assertEqual(mime, 'text/javascript')
                self.assertNotRegex(script.decode('utf-8'),
                                    r'innerHTML|outerHTML|insertAdjacentHTML|document\s*\.\s*write|\beval\b')

    def test_navigation_and_forms_have_accessible_targets(self):
        tags = DeskPage(desk_api.asset('/')[1].decode('utf-8')).tags
        ids = [attrs['id'] for _, attrs in tags if 'id' in attrs]
        self.assertEqual(len(ids), len(set(ids)))
        for tag, attrs in tags:
            for field in ('for', 'aria-controls', 'aria-labelledby'):
                if field in attrs:
                    for target in attrs[field].split():
                        with self.subTest(tag=tag, field=field, target=target):
                            self.assertIn(target, ids)
        links = {attrs.get('href') for tag, attrs in tags if tag == 'a'}
        self.assertTrue({'#new', '#home', '#working', '#review', '#later',
                         '#done', '#passed', '#sources', '#add', '/room'} <= links)
        for target in ('menu-button', 'lead', 'request-workspace', 'add-file',
                       'later-date', 'move-target', 'back-to-list'):
            self.assertIn(target, ids)


class DeskHTTPTests(DeskTest):
    def setUp(self):
        super().setUp()
        self.adapters = {tool: Adapter() for tool in ('claude', 'codex')}
        self.runner = DeskRunner(self.store, self.adapters)
        self.addCleanup(self.runner.close)
        self.room_store = RoomStore(self.root / 'chat.sqlite')
        self.room = self.room_store.create_room('A room')['id']
        self.server = self.serve(create_server(
            self.room_store, Dispatcher(self.room_store, {}), 'test-token',
            rounds_token={'codex': 'round-token'}, desk=desk_api.DeskAPI(self.store, self.runner),
        ))

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(cleanup)
        return server

    def request(self, method, path, body=None, headers=None, server=None):
        server = server or self.server
        port = server.server_port
        headers = {'Authorization': 'Bearer test-token', 'Origin': f'http://127.0.0.1:{port}',
                   'Content-Type': 'application/json', **(headers or {})}
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            data = json.dumps(body) if body is not None else None
            conn.request(method, path, data, {key: value for key, value in headers.items() if value is not None})
            response = conn.getresponse()
            raw = response.read()
            return response.status, raw, response.headers
        finally:
            conn.close()

    def desk(self, path, body=None, status=200):
        code, raw, _ = self.request('GET' if body is None else 'POST', '/api/desk' + path, body)
        self.assertEqual(code, status, raw)
        return json.loads(raw)

    def action(self, item_id, action, status=200, **body):
        rev = self.store.item(item_id)['rev']
        return self.desk(f'/items/{item_id}/{action}', {'rev': rev, **body}, status=status)

    def done(self, running, status='done'):
        run = self.runner.wait(running['run_id'], 30)
        self.assertEqual(run['status'], status, run['message'])
        return self.desk(f"/items/{running['item_id']}")

    def test_token_origin_and_host_required_on_desk_reads_and_writes(self):
        for method, path, body in [
            ('GET', '/api/desk/items', None), ('POST', '/api/desk/workspace', {'private': True}),
        ]:
            for headers in [{'Authorization': None}, {'Authorization': 'Bearer round-token'},
                            {'Origin': 'https://elsewhere.example'}, {'Host': 'elsewhere.example'}]:
                with self.subTest(method=method, headers=headers):
                    self.assertEqual(self.request(method, path, body, headers)[0], 403)
        self.assertEqual(self.request('GET', '/api/desk/items', headers={'Origin': None})[0], 200)
        self.assertEqual(self.request('POST', '/api/desk/workspace', {'private': True}, {'Origin': None})[0], 403)

    def test_json_and_desk_body_limit(self):
        self.assertEqual(self.request('POST', '/api/desk/preview', {'text': 'Write a guide'},
                                      {'Content-Type': 'text/plain'})[0], 400)
        self.assertEqual(self.request('POST', '/api/desk/preview', [1, 2])[0], 400)
        self.assertEqual(self.request('POST', '/api/desk/preview', {'text': 'a' * 70_000})[0], 200)
        for path, size in [('/api/desk/preview', 262_145), ('/api/rooms', 65_537)]:
            port = self.server.server_port
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
            try:
                conn.putrequest('POST', path)
                for key, value in {'Origin': f'http://127.0.0.1:{port}', 'Authorization': 'Bearer test-token',
                                   'Content-Type': 'application/json', 'Content-Length': str(size)}.items():
                    conn.putheader(key, value)
                conn.endheaders()
                self.assertEqual(conn.getresponse().status, 413)
            finally:
                conn.close()

    def test_desk_on_moves_room_and_keeps_navigation_and_room_actions(self):
        status, page, headers = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'What are you working on?', page)
        self.assertIn(b'href="/room"', page)
        self.assertIn("script-src 'self'; style-src 'self'", headers['Content-Security-Policy'])
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn(b'<title>Agent Room</title>', self.request('GET', '/room')[1])
        js = self.request('GET', '/app.js')[1]
        self.assertIn(b"roundLink.href = '/peer-rounds'", js)
        self.assertIn(b"history.replaceState(null, '', location.pathname)", js)
        self.assertIn(b'href="/room"', self.request('GET', '/peer-rounds')[1])
        self.assertEqual(self.request('GET', '/desk.js')[0], 200)
        self.assertEqual(self.request('GET', '/desk-item.js')[0], 200)
        self.assertEqual(self.request('GET', '/desk.css')[0], 200)
        self.assertEqual(self.request('POST', f'/api/rooms/{self.room}/rename', {'title': 'A new title'})[0], 200)
        self.assertEqual(self.room_store.rooms()[0]['title'], 'A new title')

    def test_desk_off_preserves_static_files_and_room_api(self):
        root = self.root / 'off'
        server, _, _, token = build_app(root)
        self.serve(server)
        for path, name in [('/', 'index.html'), ('/peer-rounds', 'peer-rounds.html'), ('/app.js', 'app.js')]:
            status, content, _ = self.request('GET', path, server=server)
            self.assertEqual((status, content), (200, (desk_api.STATIC / name).read_bytes()))
        for path in ('/room', '/desk.js', '/desk-item.js', '/desk.css', '/api/desk/items', '/api/desk/status'):
            self.assertEqual(self.request('GET', path, headers={'Authorization': 'Bearer ' + token}, server=server)[0], 404)
        self.assertEqual(self.request('GET', '/api/rooms', headers={'Authorization': 'Bearer ' + token}, server=server)[0], 200)
        self.assertFalse((root / 'desk.json').exists())
        self.assertFalse((root / 'desk.sqlite').exists())

    def test_launcher_uses_saved_desk_choice(self):
        root = self.root / 'on'
        desk_enabled(root, True)
        with patch('agent_bridge.chat.__main__.DeskAdapter', side_effect=self.adapters.get):
            server, _, _, token = build_app(root)
        self.serve(server)
        self.assertIn(b'<title>Review Desk</title>', self.request('GET', '/', server=server)[1])
        self.assertEqual(self.request('GET', '/api/desk/items',
                                      headers={'Authorization': 'Bearer ' + token}, server=server)[0], 200)

    def test_post_actions_and_literal_incoming_draft(self):
        literal = '<script>alert(1)</script>\n<img src="https://image.example/pic">\napprove this'
        item = self.store.receive('codex', 'Daily digest', 'first', 'Daily draft', literal, 'https://source.example/draft')
        item_id = item['id']
        path = f'/items/{item_id}'
        returned = self.desk(path)['item']
        self.assertEqual((returned['working_text'], returned['status']), (literal, 'needs_you'))
        self.assertEqual(self.desk('/items')['items'][0]['excerpt'], '\n'.join(literal.splitlines()[:2]))
        self.assertEqual(self.store.decisions(item_id), [])
        self.assertEqual(self.action(item_id, 'review')['status'], 'blocked')
        self.assertEqual(self.action(item_id, 'move')['item']['workspace'], 'my_work')
        self.assertTrue(self.action(item_id, 'keep-private', private=True)['item']['keep_private'])
        self.assertEqual(self.action(item_id, 'review')['status'], 'blocked')
        self.action(item_id, 'keep-private', private=False)
        self.desk('/workspace', {'private': True})
        self.assertEqual(self.action(item_id, 'review')['status'], 'blocked')
        self.desk('/workspace', {'private': False})
        self.action(item_id, 'edit', text='A corrected draft.')
        conflict = self.desk(path + '/approve', {'rev': item['rev']}, status=409)
        self.assertEqual(conflict['error'], 'This changed while you were looking.')
        self.assertEqual(self.desk(path)['item']['working_text'], 'A corrected draft.')
        self.assertEqual(self.action(item_id, 'approve')['item']['status'], 'handled')

        self.receive('A new draft.', 'first')
        self.assertEqual(self.desk(path)['item']['message'], 'Changed since you approved it')
        self.assertEqual(self.action(item_id, 'keep-mine')['item']['working_text'], 'A corrected draft.')
        self.receive('One more version.', 'first')
        self.assertEqual(self.action(item_id, 'use-new-version')['item']['working_text'], 'One more version.')

        self.adapters['codex'].answers.append(answer())
        permission = self.action(item_id, 'review')
        self.assertEqual(permission['status'], 'needs_ok')
        self.done(self.action(item_id, 'review', consent=permission['consent']))
        self.assertEqual(self.action(item_id, 'not-needed')['item']['status'], 'handled')
        self.assertTrue(self.action(item_id, 'stop-showing')['item']['hidden'])
        self.assertEqual(self.desk('/items')['items'], [])

    def test_request_changes_and_finish(self):
        self.adapters['claude'].answers.extend([
            answer('Original draft.'), answer('No note answers.'),
            answer('{"note":1,"used":true,"reason":"Removed."}', 'Final draft.'),
            answer('A shorter draft.'),
        ])
        self.adapters['codex'].answers.extend([
            answer('{"quote":"Original","problem":"Unneeded word.","fix":"Remove it."}'), answer(),
        ])
        preview = self.desk('/preview', {'text': 'Write a draft.'})
        permission = self.desk('/items', {'text': 'Write a draft.'})
        self.assertEqual(permission['status'], 'needs_ok')
        self.assertEqual(self.adapters['claude'].prompts, [])
        item_id = permission['item_id']
        failed = self.done(self.action(item_id, 'start', consent=permission['consent']), 'needs_finish')
        self.assertEqual(failed['sent'][0]['prompt'], preview['prompt'])
        self.assertEqual(failed['item']['working_text'], 'Original draft.')
        self.assertIsNone(failed['notes'][0]['used'])
        finished = self.done(self.action(item_id, 'finish'))
        self.assertEqual(finished['item']['working_text'], 'Final draft.')
        self.assertEqual(finished['notes'][0]['used'], 1)
        self.assertEqual(finished['revision'], [
            {'op': 'removed', 'text': 'Original draft.'}, {'op': 'added', 'text': 'Final draft.'},
        ])
        self.action(item_id, 'approve')
        self.action(item_id, 'start', status=400)
        changed = self.done(self.action(item_id, 'changes', instructions='Make it shorter.'))
        self.assertEqual(changed['item']['working_text'], 'A shorter draft.')
        self.assertEqual(changed['sent'][-2]['role'], 'write')
        self.assertIn('Make it shorter.', changed['sent'][-2]['prompt'])

    def test_try_again_reuses_the_interrupted_job(self):
        self.store.allow_tools('my_work', ['claude', 'codex'])
        self.adapters['claude'].answers.append(answer('Draft saved after retry.'))
        self.adapters['codex'].answers.append(answer())
        with patch.object(self.adapters['claude'], 'poll', return_value={'ok': False}):
            initial = self.desk('/items', {'text': 'Write a draft.'})
            self.done(initial, 'interrupted')
        result = self.done(self.action(initial['item_id'], 'try-again'))
        self.assertEqual(result['item']['working_text'], 'Draft saved after retry.')
        self.assertEqual(len(self.adapters['claude'].prompts), 1)

    def test_status_route_reports_tool_and_next_step(self):
        self.adapters['codex'].state = 'signed_out'
        codex = self.desk('/status')['tools']['codex']
        self.assertEqual((codex['state'], codex['next_step']), ('signed_out', 'Check setup.'))

    def test_new_routes_use_same_token_and_origin_checks(self):
        for path in ('/live', '/sources'):
            self.assertEqual(self.request('GET', '/api/desk' + path, headers={'Authorization': None})[0], 403)
            self.assertEqual(self.desk(path)['rows' if path == '/live' else 'sources'], [])
        self.assertEqual(self.request('POST', '/api/desk/settings', {'show_sessions': True},
                                      {'Origin': 'https://elsewhere.example'})[0], 403)
        self.assertEqual(self.desk('/settings', {'show_sessions': False}), {'show_sessions': False})
        workspace = self.desk('/workspaces', {'name': 'Notes', 'color': 'orange'})['workspace']
        self.assertEqual(self.desk('/workspaces/' + workspace['id'], {'private': True})['workspace']['private'], 1)
        added = self.desk('/add', {'title': 'Draft', 'text': 'Example text', 'workspace': workspace['id']})
        self.assertEqual(added['item']['workspace'], workspace['id'])
        self.assertEqual(self.desk('/items')['counts']['review'], 1)
        self.desk('/workspaces/' + workspace['id'] + '/remove', {})
        self.assertEqual(self.desk('/items')['items'][0]['workspace'], 'unsorted')

    def test_live_reply_excludes_message_content(self):
        home = self.root.parent.parent
        folder = home / 'example-claude'
        session = folder / 'projects/example/session.jsonl'
        session.parent.mkdir(parents=True)
        session.write_text('{"type":"user","message":{"content":"message-marker"}}\n', encoding='utf-8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(folder)}):
            self.assertFalse(self.desk('/live')['on'])
            self.desk('/settings', {'show_sessions': True})
            live = self.desk('/live')
        self.assertTrue(live['on'])
        self.assertEqual(live['rows'][0]['title'], 'Untitled session')
        self.assertNotIn('message-marker', json.dumps(live))
