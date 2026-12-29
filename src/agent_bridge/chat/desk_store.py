"""Review Desk records and transactions shared by the page and MCP writers."""
from contextlib import contextmanager
from datetime import date, datetime, time as midnight
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

from ..store import atomic_write_json, read_json, sha256_text
from .desk_rules import COMPANIES, MY_WORK, UNSORTED, choose_workspace
from .windows_security import prepare_private_directory, verify_private_directory

COLORS = ('blue', 'orange', 'purple', 'green', 'red', 'gray')
SOURCE_APPS = (*COMPANIES, 'folder', 'you')
WORKSPACE_FIELDS = ('name', 'color', 'words', 'private', 'backlog')
SECTIONS = ('later', 'done', 'passed', 'backlog', 'working', 'review')
_NO_REV = object()
_DEFAULT_WORDS = object()
_ITEMS = ('SELECT i.*, w.private AS workspace_private, w.ok_tools, w.name AS workspace_name, '
          'w.backlog AS workspace_backlog, '
          '(SELECT choice FROM decisions WHERE item=i.id ORDER BY id DESC LIMIT 1) AS last_decision '
          'FROM items i JOIN workspaces w ON w.id=i.workspace')

_SCHEMA = (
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


_UPGRADE = (
    "ALTER TABLE workspaces ADD COLUMN color TEXT NOT NULL DEFAULT 'blue'",
    "ALTER TABLE workspaces ADD COLUMN position INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE workspaces ADD COLUMN words TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE workspaces ADD COLUMN backlog INTEGER NOT NULL DEFAULT 0",
    "UPDATE workspaces SET color='gray', position=30 WHERE id='unsorted'",
    "ALTER TABLE sources ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE sources ADD COLUMN last_seen REAL",
    """UPDATE sources SET last_seen=(SELECT max(v.created) FROM versions v JOIN items i ON i.id=v.item
        WHERE v.author='source' AND i.app=sources.app AND i.job=sources.job)""",
    "ALTER TABLE items ADD COLUMN later_until REAL",
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE links (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, url TEXT NOT NULL)",
    "CREATE INDEX item_decisions ON decisions(item, id)",
)


class Changed(ValueError):
    pass


def chat_state_dir():
    return Path.home() / '.agent-bridge' / 'chat'


def verify_in_use(root):
    """Check that the chat folder is private while other processes may be writing to it.

    Files such as a chat rollback journal can vanish during the check. Windows reports
    that as a failed check, so only a failure that lasts is real.
    """
    for wait in (0.05,) * 20 + (None,):
        try:
            return verify_private_directory(root)
        except (FileNotFoundError, ValueError):
            if wait is None:
                raise
            time.sleep(wait)


def desk_enabled(root=None, enabled=None):
    """Read the saved choice, or atomically save a boolean and return it."""
    root = chat_state_dir() if root is None else Path(root)
    path = root / 'desk.json'
    if enabled is not None:
        if type(enabled) is not bool:
            raise ValueError('The desk choice must be true or false.')
        if root.exists():
            verify_in_use(root)
        else:
            prepare_private_directory(root)
        atomic_write_json(str(path), {'enabled': enabled})
        return enabled
    try:
        data = read_json(str(path))
        return isinstance(data, dict) and data.get('enabled') is True
    except (OSError, ValueError):
        return False


def fingerprint(text):
    return sha256_text(text.replace('\r\n', '\n').replace('\r', '\n').rstrip())


def why_not_sent(item):
    """Return the reason an item cannot go to a tool, or an empty string."""
    if item['workspace'] == UNSORTED:
        return 'Nothing in Unsorted is ever sent to a tool. Move this to another workspace first.'
    if item['keep_private']:
        return 'This item is marked Keep private, so it is never sent to a tool.'
    if item['workspace_private']:
        return f'{item["workspace_name"]} is marked private, so nothing here is sent to a tool.'
    return ''


def _one(db, sql, args=()):
    row = db.execute(sql, args).fetchone()
    return dict(row) if row is not None else None


def _rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def _workspaces(db):
    rows = _rows(db, 'SELECT * FROM workspaces ORDER BY position, id')
    for row in rows:
        row['ok_tools'] = json.loads(row['ok_tools'])
        row['words'] = json.loads(row['words'])
    return rows


def _workspace(db, workspace):
    if not isinstance(workspace, str) or not (row := _one(db, 'SELECT * FROM workspaces WHERE id=?', (workspace,))):
        raise ValueError('Workspace not found.')
    row['ok_tools'] = json.loads(row['ok_tools'])
    row['words'] = json.loads(row['words'])
    return row


def _setting(db, key, default=None):
    row = _one(db, 'SELECT value FROM settings WHERE key=?', (key,))
    return json.loads(row['value']) if row else default


def _set_setting(db, key, value):
    db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (key, json.dumps(value)))


def _request_workspace(db, text, explicit):
    if explicit is not None:
        return _workspace(db, explicit), 'because you chose it'
    return choose_workspace(text, _workspaces(db), _setting(db, 'last_workspace'))


def _section(item, now):
    if item['status'] == 'working':
        return 'working'
    if item['status'] == 'handled':
        if item['last_decision'] == 'approved':
            return 'done'
        if item['last_decision'] == 'not_needed':
            return 'passed'
    elif item['later_until'] is not None and item['later_until'] > now:
        return 'later'
    return 'backlog' if item['workspace_backlog'] else 'review'


def _item_fields(item, now):
    item['section'] = _section(item, now)
    item['ok_tools'] = json.loads(item['ok_tools'])
    del item['last_decision'], item['workspace_backlog']
    return item


def _bounded_text(value, label, limit):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.strip():
        raise ValueError(f'Use 1 to {limit:,} characters for {label}.')
    value.encode('utf-8')
    return value


def check_link(link):
    if (not isinstance(link, str) or not 1 <= len(link) <= 2000 or
            any(char.isspace() or ord(char) < 32 or char == '\\' for char in link)):
        raise ValueError('Use an HTTP or HTTPS link.')
    link.encode('utf-8')
    try:
        url = urlsplit(link)
        if url.scheme in ('http', 'https') and url.hostname:
            return link
    except ValueError:
        pass
    raise ValueError('Use an HTTP or HTTPS link.')


def _workspace_fields(fields):
    if fields.keys() - set(WORKSPACE_FIELDS):
        raise ValueError('Check the workspace fields.')
    values = dict(fields)
    if 'name' in values:
        values['name'] = _bounded_text(values['name'], 'the workspace name', 60).strip()
    if 'color' in values and values['color'] not in COLORS:
        raise ValueError('Choose a workspace color.')
    if 'words' in values:
        words = values['words']
        if not isinstance(words, list) or any(not isinstance(word, str) for word in words):
            raise ValueError('Use a list of words or phrases.')
        for word in words:
            word.encode('utf-8')
        values['words'] = json.dumps(words)
    for field in ('private', 'backlog'):
        if field in values and type(values[field]) is not bool:
            raise ValueError('Choose true or false for ' + field + '.')
    return values


def _unique_name(db, name, workspace=None):
    if any(row['id'] != workspace and row['name'].casefold() == name.casefold() for row in _workspaces(db)):
        raise ValueError('A workspace already has that name.')


def _source(db, app, job):
    if app not in SOURCE_APPS or not isinstance(job, str):
        raise ValueError('Source not found.')
    row = _one(db, 'SELECT * FROM sources WHERE app=? AND job=?', (app, job))
    if row is None:
        raise ValueError('Source not found.')
    return row


def _item(db, item_id, rev=_NO_REV, *, while_working=False):
    item = _one(db, _ITEMS + ' WHERE i.id=?', (item_id,))
    if item is None:
        raise ValueError('Item not found.')
    if rev is not _NO_REV:
        if type(rev) is not int or item['rev'] != rev:
            raise Changed('This changed while you were looking.')
        if item['status'] == 'working' and not while_working:
            raise ValueError('Wait until the desk finishes working.')
    return _item_fields(item, time.time())


def _update_item(db, item_id, **fields):
    fields.update(updated=time.time())
    columns = ', '.join(key + '=?' for key in fields)
    db.execute(f'UPDATE items SET {columns}, rev=rev+1 WHERE id=?', (*fields.values(), item_id))
    return _item(db, item_id)


def _version(db, item_id, author, text):
    number = db.execute('SELECT coalesce(max(number), 0)+1 FROM versions WHERE item=?', (item_id,)).fetchone()[0]
    return db.execute('''INSERT INTO versions(item, number, author, text, fingerprint, created)
                         VALUES(?,?,?,?,?,?)''',
                      (item_id, number, author, text, fingerprint(text), time.time())).lastrowid


def _save_working(db, item, *, latest_only=False):
    item_id, text = item['id'], item['working_text']
    if latest_only:
        existing = _one(db, 'SELECT id, text FROM versions WHERE item=? ORDER BY number DESC LIMIT 1', (item_id,))
    else:
        existing = _one(db, 'SELECT id, text FROM versions WHERE item=? AND text=? ORDER BY number DESC LIMIT 1',
                        (item_id, text))
    if existing and existing['text'] == text:
        return existing['id']
    return _version(db, item_id, 'person', text)


def _decision(db, item_id, version, choice):
    db.execute('INSERT INTO decisions(item, version, choice, created) VALUES(?,?,?,?)',
               (item_id, version, choice, time.time()))


class DeskStore:
    def __init__(self, path):
        self.path = Path(path)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self.db(write=True) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1, 2):
                raise ValueError('Unsupported Review Desk database version.')
            if version == 0:
                for statement in _SCHEMA:
                    db.execute(statement)
                for table in ('versions', 'decisions'):
                    for operation in ('UPDATE', 'DELETE'):
                        db.execute(f"""CREATE TRIGGER {table}_{operation} BEFORE {operation} ON {table}
                                       BEGIN SELECT RAISE(ABORT, 'Desk history is append-only.'); END""")
                db.executemany('INSERT INTO workspaces(id,name) VALUES(?,?)',
                               [(MY_WORK, 'My work'), (UNSORTED, 'Unsorted')])
            if version < 2:
                for statement in _UPGRADE:
                    db.execute(statement)
                db.execute('PRAGMA user_version=2')

    @contextmanager
    def db(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        # Keep the journal file: deleting it would race the private folder check on Windows.
        db.execute('PRAGMA journal_mode=PERSIST')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA recursive_triggers=ON')
        try:
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
        finally:
            db.close()

    def item(self, item_id):
        with self.db() as db:
            return _item(db, item_id)

    def items(self):
        with self.db() as db:
            return self._items(db)

    def _items(self, db):
        now = time.time()
        return [_item_fields(row, now) for row in
                _rows(db, _ITEMS + ' WHERE i.hidden=0 ORDER BY i.updated DESC, i.id DESC')]

    def queue(self):
        with self.db() as db:
            return {
                'items': self._items(db), 'workspaces': _workspaces(db),
                'settings': {'show_sessions': _setting(db, 'show_sessions', False)},
                'links': _rows(db, 'SELECT * FROM links ORDER BY id'),
            }

    def workspaces(self):
        with self.db() as db:
            return _workspaces(db)

    def request_workspace(self, text, explicit=None):
        with self.db() as db:
            return _request_workspace(db, text, explicit)

    def set_workspace_private(self, workspace, private):
        self.update_workspace(workspace, private=private)

    def add_workspace(self, *, name, color='blue', words=_DEFAULT_WORDS, private=False, backlog=False):
        values = _workspace_fields(dict(name=name, color=color, words=[] if words is _DEFAULT_WORDS else words,
                                        private=private, backlog=backlog))
        with self.db(write=True) as db:
            _unique_name(db, values['name'])
            count = db.execute('SELECT count(*) FROM workspaces').fetchone()[0]
            if count >= 30:
                raise ValueError('Keep at most 30 workspaces.')
            workspace = uuid4().hex
            db.execute('INSERT INTO workspaces(id,position,name,color,words,private,backlog) VALUES(?,?,?,?,?,?,?)',
                       (workspace, count - 1, *values.values()))
            return _workspace(db, workspace)

    def update_workspace(self, workspace, **fields):
        values = _workspace_fields(fields)
        if workspace == UNSORTED:
            raise ValueError('Unsorted cannot be changed.')
        with self.db(write=True) as db:
            row = _workspace(db, workspace)
            if 'name' in values:
                _unique_name(db, values['name'], workspace)
            if values:
                columns = ', '.join(key + '=?' for key in values)
                db.execute(f'UPDATE workspaces SET {columns} WHERE id=?', (*values.values(), workspace))
                return _workspace(db, workspace)
            return row

    def remove_workspace(self, workspace):
        if workspace in (MY_WORK, UNSORTED):
            raise ValueError('This workspace cannot be removed.')
        with self.db(write=True) as db:
            removed = _workspace(db, workspace)
            if db.execute("SELECT 1 FROM items WHERE workspace=? AND status='working'", (workspace,)).fetchone():
                raise ValueError('Wait until the desk finishes working in this workspace.')
            db.execute('UPDATE items SET workspace=?, updated=?, rev=rev+1 WHERE workspace=?',
                       (UNSORTED, time.time(), workspace))
            db.execute('UPDATE sources SET workspace=? WHERE workspace=?', (UNSORTED, workspace))
            db.execute('DELETE FROM workspaces WHERE id=?', (workspace,))
            db.execute('UPDATE workspaces SET position=position-1 WHERE position>? AND id!=?',
                       (removed['position'], UNSORTED))

    def settings(self):
        with self.db() as db:
            return {'show_sessions': _setting(db, 'show_sessions', False)}

    def set_show_sessions(self, show):
        if type(show) is not bool:
            raise ValueError('Choose whether to show sessions.')
        with self.db(write=True) as db:
            _set_setting(db, 'show_sessions', show)
        return {'show_sessions': show}

    def sources(self):
        with self.db() as db:
            return {'sources': _rows(db, "SELECT * FROM sources WHERE app!='you' ORDER BY last_seen DESC, app, job"),
                    'folders': _setting(db, 'folders', [])}

    def toggle_source(self, app, job, enabled):
        if type(enabled) is not bool:
            raise ValueError('Choose whether to turn on the source.')
        with self.db(write=True) as db:
            row = _source(db, app, job)
            db.execute('UPDATE sources SET enabled=? WHERE app=? AND job=?', (enabled, app, job))
            return {**row, 'enabled': int(enabled)}

    def move_source(self, app, job, workspace):
        with self.db(write=True) as db:
            _workspace(db, workspace)
            row = _source(db, app, job)
            db.execute('UPDATE sources SET workspace=? WHERE app=? AND job=?', (workspace, app, job))
            return {**row, 'workspace': workspace}

    def add_link(self, name, url):
        name = _bounded_text(name, 'the link name', 60).strip()
        url = check_link(url)
        with self.db(write=True) as db:
            if db.execute('SELECT count(*) FROM links').fetchone()[0] >= 20:
                raise ValueError('Keep at most 20 links.')
            link_id = db.execute('INSERT INTO links(name,url) VALUES(?,?)', (name, url)).lastrowid
            return {'id': link_id, 'name': name, 'url': url}

    def remove_link(self, link_id):
        with self.db(write=True) as db:
            if not db.execute('DELETE FROM links WHERE id=?', (link_id,)).rowcount:
                raise ValueError('Link not found.')

    def allow_tools(self, workspace, tools):
        if workspace == UNSORTED:
            raise ValueError('Unsorted cannot be changed.')
        if not set(tools) <= COMPANIES.keys():
            raise ValueError('Unknown Review Desk tool.')
        with self.db(write=True) as db:
            row = _one(db, 'SELECT ok_tools FROM workspaces WHERE id=?', (workspace,))
            if not row:
                raise ValueError('Workspace not found.')
            agreed = sorted(set(json.loads(row['ok_tools'])) | set(tools))
            db.execute('UPDATE workspaces SET ok_tools=? WHERE id=?', (json.dumps(agreed), workspace))

    def create_request(self, request, *, workspace=None):
        if not isinstance(request, str) or not request.strip():
            raise ValueError('Write a request first.')
        with self.db(write=True) as db:
            target, _ = _request_workspace(db, request, workspace)
            workspace = target['id']
            _set_setting(db, 'last_workspace', workspace)
            now = time.time()
            item_id = db.execute('''INSERT INTO items(workspace, kind, title, request, created, updated)
                                   VALUES(?, 'request', ?, ?, ?, ?)''',
                                 (workspace, request.strip().splitlines()[0][:200], request, now, now)).lastrowid
            return _item(db, item_id)

    def add_by_hand(self, title, text, workspace):
        title = _bounded_text(title, 'the title', 200)
        text = _bounded_text(text, 'the draft', 40000)
        return self.receive('you', 'Added by hand', uuid4().hex, title, text, workspace=workspace)

    def receive(self, app, job, source_item_id, title, draft, link=None, *, workspace=UNSORTED):
        if app not in SOURCE_APPS:
            raise ValueError('Unknown Review Desk source.')
        with self.db(write=True) as db:
            if app == 'you':
                _workspace(db, workspace)
            db.execute('INSERT OR IGNORE INTO sources(app,job,workspace) VALUES(?,?,?)', (app, job, UNSORTED))
            source = _source(db, app, job)
            if not source['enabled'] and app != 'you':
                raise ValueError('This source is turned off on the Review Desk.')
            now = time.time()
            row = _one(db, 'SELECT id, hidden, status FROM items WHERE app=? AND job=? AND source_item_id=?',
                       (app, job, source_item_id))
            item_id = row['id'] if row else None
            if row:
                latest = _one(db, """SELECT fingerprint FROM versions WHERE item=? AND author='source'
                                     ORDER BY number DESC LIMIT 1""", (item_id,))
                if row['hidden'] or latest['fingerprint'] == fingerprint(draft):
                    return _item(db, item_id)

            today = now // 86400 * 86400
            count = db.execute("""SELECT count(*) FROM versions v JOIN items i ON i.id=v.item
                                  WHERE v.author='source' AND v.created>=? AND v.created<?
                                    AND i.app=? AND i.job=?""", (today, today + 86400, app, job)).fetchone()[0]
            if count >= 200 and app != 'you':
                raise ValueError('This source has reached its limit of 200 new versions today.')
            db.execute('UPDATE sources SET last_seen=? WHERE app=? AND job=?', (now, app, job))

            if not row:
                item_id = db.execute('''INSERT INTO items(workspace, kind, app, job, source_item_id,
                                                           title, link, working_text, created, updated)
                                        VALUES(?, 'incoming', ?,?,?,?,?,?,?,?)''',
                                     (workspace if app == 'you' else source['workspace'],
                                      app, job, source_item_id, title, link, draft, now, now)).lastrowid
                _version(db, item_id, 'source', draft)
                return _item(db, item_id)

            fields = {'pending_version': _version(db, item_id, 'source', draft)}
            if row['status'] == 'handled':
                decided = _one(db, 'SELECT choice FROM decisions WHERE item=? ORDER BY id DESC LIMIT 1', (item_id,))
                if decided and decided['choice'] in ('approved', 'not_needed'):
                    action = 'approved it' if decided['choice'] == 'approved' else 'marked it not needed'
                    fields.update(status='needs_you', message=f'Changed since you {action}')
            return _update_item(db, item_id, **fields)

    def edit(self, item_id, rev, text):
        if not isinstance(text, str):
            raise ValueError('The draft must be text.')
        with self.db(write=True) as db:
            _item(db, item_id, rev)
            return _update_item(db, item_id, working_text=text)

    def keep_private(self, item_id, rev, private):
        if type(private) is not bool:
            raise ValueError('Choose whether to keep this item private.')
        with self.db(write=True) as db:
            _item(db, item_id, rev, while_working=True)
            return _update_item(db, item_id, keep_private=private)

    def move(self, item_id, rev, workspace):
        with self.db(write=True) as db:
            item = _item(db, item_id, rev)
            _workspace(db, workspace)
            if item['kind'] == 'incoming' and item['app'] != 'you':
                db.execute('UPDATE sources SET workspace=? WHERE app=? AND job=?',
                           (workspace, item['app'], item['job']))
            return _update_item(db, item_id, workspace=workspace)

    def decide(self, item_id, rev, choice):
        if choice not in ('approved', 'not_needed', 'stop_showing'):
            raise ValueError('Unknown decision.')
        with self.db(write=True) as db:
            item = _item(db, item_id, rev, while_working=choice == 'not_needed')
            if choice == 'stop_showing' and item['kind'] != 'incoming':
                raise ValueError('Only incoming items can be hidden.')
            _decision(db, item_id, _save_working(db, item, latest_only=True), choice)
            if item['status'] == 'working':
                db.execute("UPDATE runs SET status='done', message='Marked not needed.' "
                           "WHERE item=? AND status='running'", (item_id,))
                db.execute("""UPDATE contributions SET status='interrupted'
                              WHERE run IN (SELECT id FROM runs WHERE item=? AND status='done')
                                AND status='asking'""", (item_id,))
            return _update_item(db, item_id, status='handled', hidden=choice == 'stop_showing',
                                pending_version=None, later_until=None, message='')

    def later(self, item_id, rev, until):
        try:
            day = date.fromisoformat(until)
            if day.isoformat() != until:
                raise ValueError()
        except (TypeError, ValueError):
            raise ValueError('Choose a date in YYYY-MM-DD format.') from None
        today = date.today()
        try:
            limit = today.replace(year=today.year + 1)
        except ValueError:
            limit = today.replace(year=today.year + 1, day=28)
        if not today < day <= limit:
            raise ValueError('Choose a date after today and within one year.')
        with self.db(write=True) as db:
            item = _item(db, item_id, rev)
            if item['status'] == 'handled':
                raise ValueError('This item is already handled.')
            return _update_item(db, item_id, later_until=datetime.combine(day, midnight()).timestamp())

    def bring_back(self, item_id, rev):
        with self.db(write=True) as db:
            _item(db, item_id, rev)
            return _update_item(db, item_id, later_until=None)

    def use_new_version(self, item_id, rev):
        with self.db(write=True) as db:
            item = _item(db, item_id, rev)
            if item['pending_version'] is None:
                raise ValueError('There is no new version waiting.')
            _save_working(db, item)
            text = _one(db, 'SELECT text FROM versions WHERE id=?', (item['pending_version'],))['text']
            return _update_item(db, item_id, working_text=text, pending_version=None, message='')

    def keep_mine(self, item_id, rev):
        with self.db(write=True) as db:
            _item(db, item_id, rev)
            return _update_item(db, item_id, pending_version=None, message='')

    def versions(self, item_id):
        with self.db() as db:
            return _rows(db, 'SELECT * FROM versions WHERE item=? ORDER BY number', (item_id,))

    def decisions(self, item_id):
        with self.db() as db:
            return _rows(db, 'SELECT * FROM decisions WHERE item=? ORDER BY id', (item_id,))

    def run(self, run_id):
        with self.db() as db:
            return _one(db, 'SELECT * FROM runs WHERE id=?', (run_id,))

    def runs(self, item_id):
        with self.db() as db:
            return _rows(db, 'SELECT * FROM runs WHERE item=? ORDER BY id DESC', (item_id,))

    def contributions(self, run_id):
        with self.db() as db:
            return _rows(db, 'SELECT * FROM contributions WHERE run=? ORDER BY id', (run_id,))

    def weighed_in(self, run_id):
        with self.db() as db:
            return _rows(db, "SELECT * FROM contributions WHERE run=? AND status='replied' ORDER BY id", (run_id,))

    def notes(self, run_id):
        with self.db() as db:
            return _rows(db, 'SELECT * FROM notes WHERE run=? ORDER BY number', (run_id,))
