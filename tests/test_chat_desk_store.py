from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from agent_bridge.chat.desk_store import Changed, DeskStore, desk_enabled, verify_in_use
from agent_bridge.chat.windows_security import prepare_private_directory
from agent_bridge import mcp_server


class DeskTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, {'HOME': folder.name, 'USERPROFILE': folder.name})
        home.start()
        self.addCleanup(home.stop)
        for name in ('AGENT_BRIDGE_CONFIG', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME'):
            os.environ.pop(name, None)
        self.root = Path(folder.name).resolve() / '.agent-bridge' / 'chat'
        prepare_private_directory(self.root)
        self.path = self.root / 'desk.sqlite'
        self.store = DeskStore(self.path)

    def receive(self, draft='First draft', item_id='sample'):
        return self.store.receive('codex', 'Daily digest', item_id, 'Draft', draft, None)


class IncomingTests(DeskTest):
    def test_new_delivery(self):
        item = self.receive()
        self.assertEqual((item['workspace'], item['status'], item['working_text']),
                         ('unsorted', 'needs_you', 'First draft'))
        [version] = self.store.versions(item['id'])
        self.assertEqual((version['author'], version['text']), ('source', 'First draft'))

    def test_same_source_fingerprint_changes_nothing(self):
        item = self.receive('First\r\nSecond\rThird \n')
        self.assertEqual(self.receive('First\nSecond\nThird'), item)
        self.assertEqual(len(self.store.versions(item['id'])), 1)

    def test_open_delivery_preserves_edit_and_later_source_version(self):
        item = self.receive()
        self.store.edit(item['id'], item['rev'], 'My edit')
        updated = self.receive('Second draft')
        self.assertEqual(updated['working_text'], 'My edit')
        self.assertEqual(updated['pending_version'], self.store.versions(item['id'])[-1]['id'])
        used = self.store.use_new_version(updated['id'], updated['rev'])
        self.assertEqual(used['working_text'], 'Second draft')
        self.assertIsNone(used['pending_version'])
        self.assertEqual(self.store.versions(item['id'])[-1]['text'], 'My edit')
        self.assertEqual(self.store.versions(item['id'])[-1]['author'], 'person')
        updated = self.receive('Third draft')
        kept = self.store.keep_mine(updated['id'], updated['rev'])
        self.assertEqual(kept['working_text'], 'Second draft')
        self.assertIsNone(kept['pending_version'])
        self.assertFalse(self.store.decisions(item['id']))

    def test_handled_deliveries_reopen_only_for_different_text(self):
        for choice, message in [('approved', 'Changed since you approved it'),
                                ('not_needed', 'Changed since you marked it not needed')]:
            with self.subTest(choice=choice):
                item = self.receive(item_id=choice)
                handled = self.store.decide(item['id'], item['rev'], choice)
                self.assertEqual(handled['status'], 'handled')
                self.assertEqual(self.receive(item_id=choice), handled)
                reopened = self.receive('Changed draft', item_id=choice)
                self.assertEqual(reopened['status'], 'needs_you')
                self.assertEqual(reopened['message'], message)
                self.assertEqual(reopened['working_text'], 'First draft')
                self.assertIsNotNone(reopened['pending_version'])

    def test_hidden_delivery_changes_nothing(self):
        item = self.receive()
        hidden = self.store.decide(item['id'], item['rev'], 'stop_showing')
        self.assertEqual(self.receive('Another draft'), hidden)
        self.assertTrue(hidden['hidden'])
        self.assertFalse(self.store.items())
        self.assertEqual(len(self.store.versions(item['id'])), 1)

    def test_using_new_version_does_not_resave_an_already_saved_draft(self):
        item = self.receive()
        updated = self.receive('Second draft')
        self.store.use_new_version(updated['id'], updated['rev'])
        self.assertEqual(len(self.store.versions(item['id'])), 2)

    def test_working_delivery_preserves_the_run(self):
        item = self.receive()
        self.store.move(item['id'], item['rev'], 'my_work')
        with self.store.db(write=True) as db:
            db.execute("UPDATE items SET status='working' WHERE id=?", (item['id'],))
        updated = self.receive('New draft')
        self.assertEqual((updated['status'], updated['working_text']), ('working', 'First draft'))
        self.assertIsNotNone(updated['pending_version'])
        with self.assertRaises(ValueError):
            self.store.edit(updated['id'], updated['rev'], 'Edit')
        with self.assertRaises(ValueError):
            self.store.decide(updated['id'], updated['rev'], 'approved')
        self.assertEqual(self.store.decide(updated['id'], updated['rev'], 'not_needed')['status'],
                         'handled')

    def test_two_writers_store_one_item(self):
        def deliver(_):
            return DeskStore(self.path).receive('codex', 'Inbox', 'same', 'Draft', 'Text', None)
        with ThreadPoolExecutor(max_workers=2) as threads:
            ids = {item['id'] for item in threads.map(deliver, range(10))}
        self.assertEqual(len(ids), 1)
        self.assertEqual(len(self.store.versions(ids.pop())), 1)

    def test_many_processes_can_add_drafts_while_the_chat_database_is_in_use(self):
        desk_enabled(self.root, True)
        script = '''
import sys
from agent_bridge import mcp_server
for number in range(12):
    for item in ("same", sys.argv[1] + str(number)):
        reply = mcp_server._add_to_desk("codex", {"title": "Draft", "draft": "Text", "job": "Inbox", "item_id": item})
        if reply != {"ok": True, "received": True}:
            sys.exit(str(reply))
'''
        source = str(Path(__file__).resolve().parents[1] / 'src')
        env = {**os.environ, 'PYTHONPATH': source}
        workers = [subprocess.Popen([sys.executable, '-c', script, name], env=env, stderr=subprocess.PIPE, text=True)
                   for name in 'abc']
        # The chat database deletes its journal after every write, as Agent Room does.
        chat = sqlite3.connect(self.root / 'chat.sqlite', timeout=10)
        self.addCleanup(chat.close)
        os.chmod(self.root / 'chat.sqlite', 0o600)
        chat.execute('CREATE TABLE messages(text)')
        while any(worker.poll() is None for worker in workers):
            with chat:
                chat.execute("INSERT INTO messages VALUES('hello')")
        for worker in workers:
            self.assertEqual(worker.communicate()[1], '')
            self.assertEqual(worker.returncode, 0)
        items = self.store.items()
        self.assertEqual(len(items), 37)
        [same] = [item for item in items if item['source_item_id'] == 'same']
        self.assertEqual(len(self.store.versions(same['id'])), 1)

    def test_private_folder_check_retries_but_still_refuses(self):
        check = 'agent_bridge.chat.desk_store.verify_private_directory'
        with patch('agent_bridge.chat.desk_store.time.sleep'):
            for error in (ValueError('unsafe'), FileNotFoundError()):
                with patch(check, side_effect=[error, error, None]):
                    verify_in_use(self.root)
                with patch(check, side_effect=error), self.assertRaises(type(error)):
                    verify_in_use(self.root)

    def test_move_routes_future_items(self):
        item = self.receive()
        moved = self.store.move(item['id'], item['rev'], 'my_work')
        self.assertEqual(moved['workspace'], 'my_work')
        self.assertEqual(self.receive(item_id='next')['workspace'], 'my_work')

    def test_daily_limit_counts_only_new_source_versions(self):
        day = datetime(2025, 1, 2, tzinfo=timezone.utc).timestamp()
        with patch('agent_bridge.chat.desk_store.time.time', return_value=day) as clock:
            original = self.receive()
            for number in range(199):
                self.receive(f'Draft {number}', str(number))
            self.assertEqual(self.receive(), original)
            with self.assertRaisesRegex(ValueError, '200'):
                self.receive('One too many')
            clock.return_value += 86400
            self.assertIsNotNone(self.receive('New day')['pending_version'])

    def test_stale_revision_and_decisions_survive_reopen(self):
        item = self.receive()
        edited = self.store.edit(item['id'], item['rev'], 'Exact text')
        with self.assertRaisesRegex(Changed, 'This changed while you were looking.'):
            self.store.decide(item['id'], item['rev'], 'approved')
        self.store.decide(item['id'], edited['rev'], 'approved')
        reopened = DeskStore(self.path)
        [decision] = reopened.decisions(item['id'])
        version = reopened.versions(item['id'])[-1]
        self.assertEqual((decision['choice'], decision['version']), ('approved', version['id']))
        self.assertEqual((version['text'], version['author']), ('Exact text', 'person'))
        for table in ('decisions', 'versions'):
            for operation in (f'UPDATE {table} SET id=id', f'DELETE FROM {table}'):
                with self.subTest(operation=operation), self.assertRaises(sqlite3.IntegrityError):
                    with reopened.db(write=True) as db:
                        db.execute(operation)

    def test_unknown_database_version_refused(self):
        with self.store.db(write=True) as db:
            db.execute('PRAGMA user_version=3')
        with self.assertRaises(ValueError):
            DeskStore(self.path)


class IncomingDoorTests(DeskTest):
    def test_tool_visibility_and_uniform_reply(self):
        servers = {caller: mcp_server.Server(caller, None) for caller in ('claude', 'codex', 'gemini')}

        def listed(server):
            response = server.handle({'id': 1, 'method': 'tools/list'})
            return {tool['name']: tool for tool in response['result']['tools']}

        def call(server, args):
            return server.call_tool({'name': 'add_to_desk', 'arguments': args})['structuredContent']

        self.assertFalse(desk_enabled(self.root))
        self.assertFalse((self.root / 'desk.json').exists())
        before = {caller: listed(server) for caller, server in servers.items()}
        for caller, specs in before.items():
            self.assertEqual(set(specs), set(mcp_server.build_tools(caller)))
            self.assertNotIn('add_to_desk', specs)
        self.assertTrue(desk_enabled(self.root, True))
        for server in servers.values():
            self.assertIn('add_to_desk', listed(server))
        with patch.object(servers['gemini'], '_gemini_is_off', return_value=True):
            self.assertEqual(call(servers['gemini'], {})['error_category'], 'peer_turned_off')
        server = servers['claude']
        args = {'title': 'Draft', 'draft': 'Some text', 'job': 'Digest', 'item_id': 'stable'}
        for extra, value in [('app', 'codex'), ('workspace', 'my_work'), ('link', 'file:///draft'),
                             ('title', ''), ('draft', 'x' * 40001)]:
            self.assertFalse(call(server, {**args, extra: value})['ok'])
        self.assertIn('your own stable ID', str(call(server, {k: v for k, v in args.items() if k != 'item_id'})))
        self.assertEqual(self.store.items(), [])
        expected = {'ok': True, 'received': True}
        self.assertEqual(call(server, args), expected)
        self.assertEqual(call(server, args), expected)
        [item] = self.store.items()
        self.assertEqual(item['app'], 'claude')
        hidden = self.store.decide(item['id'], item['rev'], 'stop_showing')
        self.assertEqual(call(server, {**args, 'draft': 'New text'}), expected)
        self.assertEqual(self.store.item(item['id']), hidden)
        self.assertFalse(desk_enabled(self.root, False))
        self.assertEqual(listed(server), before['claude'])
        self.assertFalse(call(server, args)['ok'])


    def test_delivery_from_all_callers_and_disabled_source_reply(self):
        desk_enabled(self.root, True)
        args = {'title': 'Draft', 'draft': 'Example text', 'job': 'Notes', 'item_id': 'one'}
        for caller in ('claude', 'codex', 'gemini'):
            with self.subTest(caller=caller):
                server = mcp_server.Server(caller, None)
                call = {'name': 'add_to_desk', 'arguments': args}
                self.assertEqual(server.call_tool(call)['structuredContent'], {'ok': True, 'received': True})
                self.store.toggle_source(caller, 'Notes', False)
                self.assertEqual(server.call_tool(call)['structuredContent'],
                                 {'ok': False, 'error_hint': 'This source is turned off on the Review Desk.'})
        self.assertEqual({item['app'] for item in self.store.items()}, {'claude', 'codex', 'gemini'})


_V1_SCHEMA = (
    """CREATE TABLE workspaces (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, private INTEGER NOT NULL DEFAULT 0,
        ok_tools TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE sources (
        app TEXT NOT NULL, job TEXT NOT NULL, workspace TEXT NOT NULL REFERENCES workspaces(id),
        PRIMARY KEY(app, job))""",
    """CREATE TABLE items (
        id INTEGER PRIMARY KEY, workspace TEXT NOT NULL REFERENCES workspaces(id),
        kind TEXT NOT NULL, app TEXT, job TEXT, source_item_id TEXT, title TEXT NOT NULL,
        request TEXT NOT NULL DEFAULT '', link TEXT, working_text TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'needs_you', keep_private INTEGER NOT NULL DEFAULT 0,
        hidden INTEGER NOT NULL DEFAULT 0, pending_version INTEGER REFERENCES versions(id),
        rev INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL,
        message TEXT NOT NULL DEFAULT '', UNIQUE(app, job, source_item_id),
        FOREIGN KEY(app, job) REFERENCES sources(app, job))""",
    """CREATE TABLE versions (
        id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES items(id),
        number INTEGER NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL,
        fingerprint TEXT NOT NULL, created REAL NOT NULL, UNIQUE(item, number))""",
    """CREATE INDEX source_versions_by_date ON versions(created, item) WHERE author='source'""",
    """CREATE TABLE runs (
        id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES items(id),
        kind TEXT NOT NULL, chosen_lead TEXT NOT NULL, lead TEXT NOT NULL, lead_reason TEXT NOT NULL,
        instructions TEXT NOT NULL,
        base_version INTEGER REFERENCES versions(id), phase TEXT NOT NULL, status TEXT NOT NULL,
        message TEXT NOT NULL,
        created REAL NOT NULL)""",
    """CREATE INDEX item_runs ON runs(item, id)""",
    """CREATE TABLE contributions (
        id INTEGER PRIMARY KEY, run INTEGER NOT NULL REFERENCES runs(id), tool TEXT NOT NULL,
        role TEXT NOT NULL, prompt TEXT NOT NULL, prompt_sha256 TEXT NOT NULL,
        version_read INTEGER REFERENCES versions(id), job_id TEXT, status TEXT NOT NULL,
        result_version INTEGER REFERENCES versions(id), message TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL)""",
    """CREATE INDEX run_contributions ON contributions(run, id)""",
    """CREATE TABLE notes (
        id INTEGER PRIMARY KEY, run INTEGER NOT NULL REFERENCES runs(id),
        contribution INTEGER NOT NULL REFERENCES contributions(id),
        number INTEGER NOT NULL, quote TEXT NOT NULL, problem TEXT NOT NULL, fix TEXT NOT NULL,
        used INTEGER, reason TEXT, UNIQUE(run, number))""",
    """CREATE TABLE decisions (
        id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES items(id),
        version INTEGER NOT NULL REFERENCES versions(id), choice TEXT NOT NULL, created REAL NOT NULL)""",
)


class WorkspaceTests(DeskTest):
    def test_v1_upgrade_is_serial_and_preserves_records(self):
        path = self.root / 'old.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            for statement in _V1_SCHEMA:
                db.execute(statement)
            for table in ('versions', 'decisions'):
                for operation in ('UPDATE', 'DELETE'):
                    db.execute(f"""CREATE TRIGGER {table}_{operation} BEFORE {operation} ON {table}
                                   BEGIN SELECT RAISE(ABORT, 'Desk history is append-only.'); END""")
            db.execute("INSERT INTO workspaces VALUES('my_work', 'My work', 1, '[\"codex\"]')")
            db.execute("INSERT INTO workspaces VALUES('unsorted', 'Unsorted', 0, '[]')")
            db.execute("INSERT INTO sources VALUES('codex', 'Digest', 'my_work')")
            db.execute("""INSERT INTO items(id, workspace, kind, app, job, source_item_id, title, created, updated)
                          VALUES(1,'my_work','incoming','codex','Digest','one','Draft',1,1)""")
            db.execute("INSERT INTO versions VALUES(1,1,1,'source','Draft','hash',1)")
            db.execute("INSERT INTO decisions VALUES(1,1,1,'approved',1)")
            db.execute("INSERT INTO runs VALUES(1,1,'review','codex','codex','','',1,'review','done','',1)")
            db.execute("INSERT INTO contributions VALUES(1,1,'codex','review','Draft','hash',1,NULL,'replied',NULL,'',1)")
            db.execute("INSERT INTO notes VALUES(1,1,1,1,'Draft','Problem','Fix',1,'Used')")
            db.execute('PRAGMA user_version=1')
            tables = ('items', 'versions', 'decisions', 'runs', 'contributions', 'notes')
            old = {table: db.execute(f'SELECT * FROM {table}').fetchall() for table in tables}
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE settings (collision TEXT)')
        with self.assertRaises(sqlite3.OperationalError):
            DeskStore(path)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT * FROM workspaces WHERE id=?', ('my_work',)).fetchone(),
                             ('my_work', 'My work', 1, '["codex"]'))
            db.execute('DROP TABLE settings')

        code = 'import sys; from agent_bridge.chat.desk_store import DeskStore; DeskStore(sys.argv[1])'
        env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
        with subprocess.Popen([sys.executable, '-c', code, str(path)], env=env) as first:
            with subprocess.Popen([sys.executable, '-c', code, str(path)], env=env) as second:
                self.assertEqual([first.wait(20), second.wait(20)], [0, 0])
        upgraded = DeskStore(path)
        with upgraded.db() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 2)
            for table, rows in old.items():
                with self.subTest(table=table):
                    self.assertEqual([tuple(row)[:len(rows[0])] for row in db.execute(f'SELECT * FROM {table}')],
                                     rows)
            self.assertEqual(tuple(db.execute('SELECT enabled,last_seen FROM sources').fetchone()), (1, None))
            self.assertIsNone(db.execute('SELECT later_until FROM items').fetchone()[0])
            for table in ('settings', 'links'):
                self.assertEqual(db.execute(f'SELECT * FROM {table}').fetchall(), [])
        main, unsorted = upgraded.workspaces()
        self.assertEqual((main['color'], main['words'], main['backlog'], main['ok_tools']), ('blue', [], 0, ['codex']))
        self.assertEqual(unsorted['color'], 'gray')
        self.assertLess(main['position'], unsorted['position'])

    def test_workspace_limits_removal_and_delivery(self):
        workspace = self.store.add_workspace(name='Writing', color='green', words=['notes'], private=True)
        target = workspace['id']
        self.assertRaises(ValueError, self.store.add_workspace, name='writing')
        self.assertRaises(ValueError, self.store.update_workspace, 'unsorted', name='Other')
        self.assertRaises(ValueError, self.store.remove_workspace, 'my_work')
        self.assertEqual(self.store.update_workspace('my_work', name='Home notes')['name'], 'Home notes')
        item = self.receive()
        self.store.move(item['id'], item['rev'], target)
        self.assertEqual(self.receive(item_id='other')['workspace'], target)
        with self.store.db(write=True) as db:
            db.execute("UPDATE items SET status='working' WHERE id=?", (item['id'],))
        self.assertRaises(ValueError, self.store.remove_workspace, target)
        with self.store.db(write=True) as db:
            db.execute("UPDATE items SET status='needs_you' WHERE id=?", (item['id'],))
        self.store.remove_workspace(target)
        self.assertEqual(self.store.item(item['id'])['workspace'], 'unsorted')
        self.assertEqual(len(self.store.versions(item['id'])), 1)
        self.assertEqual(self.receive(item_id='future')['workspace'], 'unsorted')
        for n in range(28):
            self.store.add_workspace(name=f'Project {n}')
        self.assertRaises(ValueError, self.store.add_workspace, name='Overflow')
        self.assertEqual(self.store.workspaces()[-1]['id'], 'unsorted')

    def test_later_is_local_and_pending_does_not_bring_back(self):
        from datetime import date, timedelta
        item = self.receive()
        tomorrow = date.today() + timedelta(days=1)
        for until in ('bad', date.today().isoformat(), (date.today() + timedelta(days=367)).isoformat()):
            self.assertRaises(ValueError, self.store.later, item['id'], item['rev'], until)
        later = self.store.later(item['id'], item['rev'], tomorrow.isoformat())
        self.assertEqual(datetime.fromtimestamp(later['later_until']), datetime.combine(tomorrow, datetime.min.time()))
        pending = self.receive('Second draft')
        self.assertEqual(pending['later_until'], later['later_until'])
        self.assertIsNotNone(pending['pending_version'])
        self.assertRaises(Changed, self.store.bring_back, item['id'], later['rev'])
        back = self.store.bring_back(item['id'], pending['rev'])
        self.assertIsNone(back['later_until'])
        again = self.store.later(item['id'], back['rev'], tomorrow.isoformat())
        self.assertIsNone(self.store.decide(item['id'], again['rev'], 'not_needed')['later_until'])
