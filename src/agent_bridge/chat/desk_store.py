"""Review Desk records and transactions shared by the page and MCP writers."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time

from ..store import atomic_write_json, read_json, sha256_text
from .desk_rules import COMPANIES
from .windows_security import prepare_private_directory, verify_private_directory

MY_WORK = 'my_work'
UNSORTED = 'unsorted'
_NO_REV = object()
_ITEMS = ('SELECT i.*, w.private AS workspace_private, w.ok_tools '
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
    """Return why this item can't go to a tool, or ''. The row must include workspace_private."""
    if item['workspace'] == UNSORTED:
        return 'Nothing in Unsorted is ever sent to a tool. Move this to My work first.'
    if item['keep_private']:
        return 'This item is marked Keep private, so it is never sent to a tool.'
    if item['workspace_private']:
        return 'Your work is marked private at the top of the page, so nothing is sent to a tool.'
    return ''


def _one(db, sql, args=()):
    row = db.execute(sql, args).fetchone()
    return dict(row) if row is not None else None


def _rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


def _item(db, item_id, rev=_NO_REV, *, while_working=False):
    item = _one(db, _ITEMS + ' WHERE i.id=?', (item_id,))
    if item is None:
        raise ValueError('Item not found.')
    item['ok_tools'] = json.loads(item['ok_tools'])
    if rev is not _NO_REV:
        if type(rev) is not int or item['rev'] != rev:
            raise Changed('This changed while you were looking.')
        if item['status'] == 'working' and not while_working:
            raise ValueError('Wait until the desk finishes working.')
    return item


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
            if version not in (0, 1):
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
                db.execute('PRAGMA user_version=1')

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
            rows = _rows(db, _ITEMS + ' WHERE i.hidden=0 ORDER BY i.updated DESC, i.id DESC')
            for row in rows:
                row['ok_tools'] = json.loads(row['ok_tools'])
            return rows

    def workspaces(self):
        with self.db() as db:
            rows = _rows(db, 'SELECT * FROM workspaces ORDER BY id')
            for row in rows:
                row['ok_tools'] = json.loads(row['ok_tools'])
            return rows

    def set_workspace_private(self, workspace, private):
        if type(private) is not bool:
            raise ValueError('Choose whether the workspace is private.')
        with self.db(write=True) as db:
            db.execute('UPDATE workspaces SET private=? WHERE id=?', (private, workspace))

    def allow_tools(self, workspace, tools):
        if not set(tools) <= COMPANIES.keys():
            raise ValueError('Unknown Review Desk tool.')
        with self.db(write=True) as db:
            row = _one(db, 'SELECT ok_tools FROM workspaces WHERE id=?', (workspace,))
            if not row:
                raise ValueError('Workspace not found.')
            agreed = sorted(set(json.loads(row['ok_tools'])) | set(tools))
            db.execute('UPDATE workspaces SET ok_tools=? WHERE id=?', (json.dumps(agreed), workspace))

    def create_request(self, request, *, workspace=MY_WORK):
        if not isinstance(request, str) or not request.strip():
            raise ValueError('Write a request first.')
        with self.db(write=True) as db:
            now = time.time()
            item_id = db.execute('''INSERT INTO items(workspace, kind, title, request, created, updated)
                                   VALUES(?, 'request', ?, ?, ?, ?)''',
                                 (workspace, request.strip().splitlines()[0][:200], request, now, now)).lastrowid
            return _item(db, item_id)

    def receive(self, app, job, source_item_id, title, draft, link=None):
        with self.db(write=True) as db:
            row = _one(db, 'SELECT id, hidden, status FROM items WHERE app=? AND job=? AND source_item_id=?',
                       (app, job, source_item_id))
            item_id = row['id'] if row else None
            if row:
                latest = _one(db, """SELECT fingerprint FROM versions WHERE item=? AND author='source'
                                     ORDER BY number DESC LIMIT 1""", (item_id,))
                if row['hidden'] or latest['fingerprint'] == fingerprint(draft):
                    return _item(db, item_id)

            now = time.time()
            today = now // 86400 * 86400
            count = db.execute("""SELECT count(*) FROM versions v JOIN items i ON i.id=v.item
                                  WHERE v.author='source' AND v.created>=? AND v.created<?
                                    AND i.app=? AND i.job=?""", (today, today + 86400, app, job)).fetchone()[0]
            if count >= 200:
                raise ValueError('This source has reached its limit of 200 new versions today.')

            if not row:
                db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?)', (app, job, UNSORTED))
                item_id = db.execute('''INSERT INTO items(workspace, kind, app, job, source_item_id,
                                                           title, link, working_text, created, updated)
                                        VALUES((SELECT workspace FROM sources WHERE app=? AND job=?),
                                               'incoming', ?,?,?,?,?,?,?,?)''',
                                     (app, job, app, job, source_item_id, title, link, draft, now, now)).lastrowid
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
            if item['kind'] == 'incoming':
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
                                pending_version=None, message='')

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
