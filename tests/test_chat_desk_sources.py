from datetime import date, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from .test_chat_desk_run import Adapter
else:
    from test_chat_desk_run import Adapter
if __package__:
    from .test_chat_desk_store import DeskTest
else:
    from test_chat_desk_store import DeskTest
from agent_bridge.chat import desk_sources
from agent_bridge.chat.desk_api import DeskAPI
from agent_bridge.chat.desk_run import DeskRunner


class SourceTests(DeskTest):
    def setUp(self):
        super().setUp()
        self.home = self.root.parent.parent
        self.drafts = self.home / 'Drafts'
        self.drafts.mkdir()
        self.folders = desk_sources.FolderScanner(self.store, self.home)
        self.addCleanup(self.folders.close)

    def put(self, name, content=b'Text', age=5):
        path = self.drafts / name
        path.write_bytes(content)
        os.utime(path, (100 - age, 100 - age))
        return path

    def test_folder_rules_and_pending_version(self):
        self.folders.add(path=str(self.drafts))
        valid = self.put('Draft.md')
        for name, text, age in (('Recent.txt', b'Text', 2), ('Invalid.txt', b'\xff', 5),
                                ('Long.txt', b'a' * 40001, 5), ('.Hidden.md', b'Text', 5),
                                ('Other.csv', b'Text', 5)):
            self.put(name, text, age)
        (self.drafts / 'sub').mkdir()
        (self.drafts / 'sub' / 'Nested.txt').write_text('Draft')
        try:
            (self.drafts / 'link.txt').symlink_to(valid)
        except OSError:
            pass
        self.folders.scan(100)
        [item] = self.store.items()
        self.assertEqual((item['app'], item['job'], item['source_item_id'], item['title']),
                         ('folder', str(self.drafts), 'Draft.md', 'Draft'))
        [folder] = self.store.sources()['folders']
        self.assertEqual(folder['last_scan'], 100)
        self.assertTrue(all(isinstance(reason, str) for reason in folder['skipped']))
        self.assertGreaterEqual(sum(folder['skipped'].values()), 5)
        self.put('Draft.md', b'Edited')
        self.folders.scan(100)
        updated = self.store.item(item['id'])
        self.assertIsNotNone(updated['pending_version'])
        self.store.decide(item['id'], updated['rev'], 'stop_showing')
        versions = self.store.versions(item['id'])
        self.put('Draft.md', b'Hidden update')
        self.folders.scan(100)
        self.assertEqual(self.store.items(), [])
        valid.unlink()
        self.folders.scan(100)
        self.assertEqual(self.store.versions(item['id']), versions)
        self.assertEqual([v['text'] for v in versions if v['author'] == 'source'], ['Text', 'Edited'])
        self.folders.remove(str(self.drafts))
        self.assertEqual(self.store.sources()['folders'], [])
        self.assertEqual(self.store.item(item['id'])['id'], item['id'])

    def test_folder_validation_limit_and_missing_retry(self):
        for bad in ('relative', str(self.root), str(self.home / 'missing')):
            self.assertRaises(ValueError, self.folders.add, path=bad)
        child = self.root / 'child'
        child.mkdir()
        self.assertRaises(ValueError, self.folders.add, path=str(child))
        made = self.folders.add(make=True)
        self.assertEqual(Path(made['path']), self.home / 'Review Desk Drafts')
        self.assertTrue(Path(made['path']).is_dir())
        self.folders.add(path=str(self.drafts))
        self.drafts.rmdir()
        self.folders.scan(100)
        [missing] = [row for row in self.store.sources()['folders'] if row['path'] == str(self.drafts)]
        self.assertIn('missing', missing['message'].lower())
        self.drafts.mkdir()
        self.put('Returned.txt')
        self.folders.scan(100)
        self.assertEqual(len(self.store.items()), 1)
        for n in range(8):
            path = self.home / f'Folder {n}'
            path.mkdir()
            self.folders.add(path=str(path))
        overflow = self.home / 'Overflow'
        overflow.mkdir()
        self.assertRaises(ValueError, self.folders.add, path=str(overflow))

    def test_only_200_newest_files_are_scanned_and_disabled_folder_is_skipped(self):
        self.folders.add(path=str(self.drafts))
        self.put('Oldest.txt', age=20)
        for n in range(200):
            self.put(f'Draft {n}.txt')
        self.folders.scan(100)
        self.assertEqual(len(self.store.items()), 200)
        self.assertNotIn('Oldest', {item['title'] for item in self.store.items()})
        self.store.toggle_source('folder', str(self.drafts), False)
        with patch.object(desk_sources, '_scan_folder', side_effect=AssertionError('Disabled folder read')):
            self.folders.scan(120)
        self.assertEqual(self.store.sources()['folders'][0]['last_scan'], 100)

    def test_unchanged_files_are_not_saved_again(self):
        self.folders.add(path=str(self.drafts))
        self.put('Draft.txt')
        self.folders.scan(100)
        with patch.object(self.store, 'receive', side_effect=AssertionError('Unchanged file sent again')):
            self.folders.scan(115)
        self.put('Draft.txt', b'New text', age=4)
        self.folders.scan(130)
        self.assertIsNotNone(self.store.items()[0]['pending_version'])

    def test_receive_toggle_move_and_hand_add(self):
        item = self.receive()
        [source] = self.store.sources()['sources']
        self.assertIsNotNone(source['last_seen'])
        with patch('agent_bridge.chat.desk_store.time.time', return_value=source['last_seen'] + 60):
            self.receive()
        self.assertEqual(self.store.sources()['sources'][0]['last_seen'], source['last_seen'])
        self.store.toggle_source('codex', 'Daily digest', False)
        with self.assertRaisesRegex(ValueError, 'This source is turned off on the Review Desk\\.'):
            self.receive('New text')
        self.store.toggle_source('codex', 'Daily digest', True)
        self.store.move_source('codex', 'Daily digest', 'my_work')
        self.assertEqual(self.receive(item_id='new')['workspace'], 'my_work')
        first = self.store.add_by_hand('Draft', 'Text', 'my_work')
        second = self.store.add_by_hand('Draft', 'Text', 'my_work')
        self.assertNotEqual(first['source_item_id'], second['source_item_id'])
        self.store.move(first['id'], first['rev'], 'unsorted')
        self.assertEqual(self.store.item(second['id'])['workspace'], 'my_work')
        self.assertEqual((first['app'], first['job']), ('you', 'Added by hand'))
        self.assertEqual([entry['app'] for entry in self.store.sources()['sources']], ['codex'])
        self.store.toggle_source('you', 'Added by hand', False)
        self.assertEqual(self.store.add_by_hand('Draft', 'Text', 'my_work')['app'], 'you')
        self.assertEqual(self.store.item(item['id'])['working_text'], 'First draft')


class RouteTests(DeskTest):
    def setUp(self):
        super().setUp()
        self.runner = DeskRunner(self.store, {tool: Adapter() for tool in ('claude', 'codex')})
        self.addCleanup(self.runner.close)
        self.api = DeskAPI(self.store, self.runner)

    def call(self, path, body=None, status=200):
        raw = json.dumps(body).encode() if body is not None else b''
        code, reply = self.api.handle('GET' if body is None else 'POST', '/api/desk' + path,
                                      {'Content-Type': 'application/json', 'Content-Length': len(raw)}, BytesIO(raw))
        self.assertEqual(code, status, reply)
        if status >= 400:
            self.assertIsInstance(reply['error'], str)
        return reply

    def test_sections_order_counts_and_later(self):
        backlog = self.call('/workspaces', {'name': 'Queue', 'backlog': True})['workspace']['id']
        ids = {}
        for section in ('later', 'done', 'passed', 'working', 'review', 'backlog'):
            item = self.store.create_request(section, workspace=backlog if section in ('backlog', 'later') else 'my_work')
            ids[section] = item['id']
            path = f"/items/{item['id']}"
            if section == 'later':
                self.call(path + '/later', {'rev': item['rev'], 'until': (date.today() + timedelta(days=1)).isoformat()})
            elif section in ('done', 'passed'):
                self.call(path + ('/approve' if section == 'done' else '/not-needed'), {'rev': item['rev']})
            elif section == 'working':
                with self.store.db(write=True) as db:
                    db.execute("UPDATE items SET status='working' WHERE id=?", (item['id'],))
                self.call(path + '/later', {'rev': item['rev'],
                                           'until': (date.today() + timedelta(days=1)).isoformat()}, 400)
        queue = self.call('/items')
        self.assertEqual({item['section']: item['id'] for item in queue['items']}, ids)
        self.assertEqual({key: queue['counts'][key] for key in ids}, dict.fromkeys(ids, 1))
        self.assertEqual(queue['counts']['workspaces'][backlog], {'review': 0, 'working': 0, 'backlog': 1})
        self.assertEqual(queue['counts']['workspaces']['my_work'], {'review': 1, 'working': 1, 'backlog': 0})
        later = self.store.item(ids['later'])
        self.call(f"/items/{later['id']}/bring-back", {'rev': later['rev'] - 1}, 409)
        with patch('agent_bridge.chat.desk_store.time.time', return_value=later['later_until']):
            by_id = {item['id']: item for item in self.call('/items')['items']}
            self.assertEqual(by_id[later['id']]['section'], 'backlog')
        self.assertIsNone(self.call(f"/items/{later['id']}/bring-back", {'rev': later['rev']})['item']['later_until'])

    def test_workspace_plan_gemini_off_and_legacy_move(self):
        private = self.call('/workspaces', {'name': 'Notes', 'private': True, 'words': ['journal']})['workspace']
        plan = self.call('/preview', {'text': 'Write a journal'})
        self.assertEqual((plan['workspace'], plan['workspace_reason'], plan['private'], plan['reviewers']),
                         (private['id'], 'because you wrote "journal"', True, ['codex']))
        result = self.call('/items', {'text': 'Write a journal'})
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('Notes', result['message'])
        self.assertEqual(self.call('/preview', {'text': 'Other'})['workspace'], private['id'])
        plan = self.call('/preview', {'text': 'Write a journal', 'workspace': 'my_work'})
        self.assertEqual(plan['workspace'], 'my_work')
        self.assertEqual(set(self.call('/status')['tools']), {'claude', 'codex'})
        self.assertEqual({entry['tool'] for entry in self.call('/items', {'text': 'Write a journal',
                                                                       'workspace': 'my_work'})['tools']},
                         {'claude', 'codex'})
        self.call('/items', {'text': 'Draft', 'choice': 'gemini'}, 400)
        incoming = self.receive()
        item = self.call(f"/items/{incoming['id']}/move", {'rev': incoming['rev']})['item']
        self.assertEqual(item['workspace'], 'my_work')
        item = self.call(f"/items/{item['id']}/move", {'rev': item['rev'], 'workspace': private['id']})['item']
        self.assertEqual(item['workspace'], private['id'])

    def test_live_off_reads_nothing_and_on_hides_message_text(self):
        with patch('agent_bridge.chat.desk_live.sessions', side_effect=AssertionError('Read while off')):
            self.assertEqual(self.call('/live'), {'on': False, 'tools': {}, 'rows': []})
        home = self.root.parent.parent
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(home / 'claude'), 'CODEX_HOME': str(home / 'codex')}):
            session = home / 'claude/projects/example/one.jsonl'
            session.parent.mkdir(parents=True)
            session.write_text('{"type":"user","message":{"content":"hidden-marker"}}\n', encoding='utf-8')
            self.call('/settings', {'show_sessions': True})
            live = self.call('/live')
        self.assertTrue(live['on'])
        self.assertEqual(live['rows'][0]['state'], 'working')
        self.assertNotIn('hidden-marker', json.dumps(live))

    def test_sources_links_add_and_invalid_input(self):
        item = self.receive()
        path = f"/items/{item['id']}"
        bad = {
            '/settings': {'show_sessions': 1},
            '/workspaces': {'name': 'Queue', 'private': 1},
            '/workspaces/my_work': {'color': 'pink'},
            '/workspaces/unsorted/remove': {},
            '/sources/toggle': {'app': 'codex', 'job': 'Daily digest', 'enabled': 1},
            '/sources/move': {'app': 'codex', 'job': 'Daily digest', 'workspace': 'absent'},
            '/folders': {'path': 'relative'},
            '/folders/remove': {'path': 'absent'},
            '/links': {'name': 'Article', 'url': 'file:///somewhere'},
            '/links/99/remove': {},
            '/add': {'title': 'Draft', 'text': '', 'workspace': 'my_work'},
            path + '/move': {'rev': item['rev'], 'workspace': 'absent'},
            path + '/later': {'rev': item['rev'], 'until': 'tomorrow'},
            path + '/bring-back': {'rev': item['rev'], 'until': 'tomorrow'},
            '/preview': {'text': 'Draft', 'workspace': []},
            '/items': {'text': 'Draft', 'workspace': 'absent'},
        }
        for endpoint, body in bad.items():
            with self.subTest(endpoint=endpoint):
                self.call(endpoint, body, 400)
        self.call('/sources/toggle', {'app': 'codex', 'job': 'Daily digest', 'enabled': False})
        self.assertEqual(self.call('/sources')['sources'][0]['enabled'], 0)
        self.call('/sources/move', {'app': 'codex', 'job': 'Daily digest', 'workspace': 'my_work'})
        self.assertEqual(self.call('/sources')['sources'][0]['workspace'], 'my_work')
        folder = self.call('/folders', {'make': True})['folder']
        self.assertEqual(self.call('/sources')['folders'], [folder])
        self.call('/folders/remove', {'path': folder['path']})
        self.assertEqual(self.call('/sources')['folders'], [])
        hand = self.call('/add', {'title': 'Draft', 'text': 'Text', 'workspace': 'my_work'})['item']
        self.assertEqual(hand['workspace'], 'my_work')
        for n in range(20):
            link = self.call('/links', {'name': f'Article {n}', 'url': 'https://example.com'})['link']
        self.assertEqual(len(self.call('/items')['links']), 20)
        self.call('/links', {'name': 'Too many', 'url': 'https://example.com'}, 400)
        self.call(f"/links/{link['id']}/remove", {})
        self.assertEqual(len(self.call('/items')['links']), 19)


class LifecycleTests(DeskTest):
    def test_launcher_gates_gemini_and_owns_the_folder_thread(self):
        from agent_bridge import config
        from agent_bridge.chat import __main__ as launcher
        from agent_bridge.chat.desk_store import desk_enabled

        for enabled, gemini in ((False, False), (True, False), (True, True)):
            with self.subTest(enabled=enabled, gemini=gemini):
                root = self.root / f'{enabled}-{gemini}'
                desk_enabled(root, enabled)
                raw = config.load().raw
                raw['peers']['gemini'] = {'enabled': gemini, 'executable': 'made-up-program'}
                active = config.Config(raw, 'made-up')
                closed = []
                server = SimpleNamespace(server_close=lambda: closed.append(True))
                with patch.object(config, 'load', return_value=active), \
                     patch.object(launcher, 'create_server', return_value=server) as create:
                    returned, _, _, _ = launcher.build_app(root)
                desk = create.call_args.kwargs['desk']
                self.assertIs(returned, server)
                self.addCleanup(server.server_close)
                self.assertEqual((root / 'desk.sqlite').exists(), enabled)
                if enabled:
                    expected = {'claude', 'codex', 'gemini'} if gemini else {'claude', 'codex'}
                    self.assertEqual(set(desk.runner.adapters), expected)
                    self.assertTrue(desk.folders._thread.is_alive())
                else:
                    self.assertIsNone(desk)
                server.server_close()
                self.assertEqual(closed, [True])
                if enabled:
                    self.assertFalse(desk.folders._thread.is_alive())
