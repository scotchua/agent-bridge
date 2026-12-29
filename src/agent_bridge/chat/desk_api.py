"""Review Desk HTTP routes. The room server handles authentication and origin checks."""
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
from threading import Lock
from time import monotonic, time

from . import desk_live
from .desk_rules import choose_lead
from .desk_sources import FolderScanner
from .desk_store import Changed, MY_WORK, SECTIONS, UNSORTED, WORKSPACE_FIELDS, why_not_sent

PREFIX = '/api/desk'
BODY_LIMIT = 262_144
STATIC = Path(__file__).parent / 'static'
ASSETS = {
    '/': ('desk.html', 'text/html'),
    '/desk.js': ('desk.js', 'text/javascript'),
    '/desk-item.js': ('desk-item.js', 'text/javascript'),
    '/desk.css': ('desk.css', 'text/css'),
    '/room': ('index.html', 'text/html'),
    '/peer-rounds': ('peer-rounds.html', 'text/html'),
    '/sessions': ('sessions.html', 'text/html'),
    '/app.js': ('app.js', 'text/javascript'),
}
ITEM_ROUTE = re.compile(r'/items/([1-9][0-9]{0,18})(?:/([a-z-]+))?')
WORKSPACE_ROUTE = re.compile(r'/workspaces/([a-z0-9_]+)(/remove)?')
LINK_ROUTE = re.compile(r'/links/([1-9][0-9]{0,18})/remove')
DECISIONS = {'approve': 'approved', 'not-needed': 'not_needed', 'stop-showing': 'stop_showing'}
RUN_ACTIONS = {'start': 'request', 'review': 'review', 'changes': 'changes', 'try-again': None, 'finish': None}


def asset(path, *, sessions=False):
    if path not in ASSETS or (path == '/sessions' and not sessions):
        return None
    name, mime = ASSETS[path]
    content = (STATIC / name).read_bytes()
    if path in ('/peer-rounds', '/sessions'):
        content = content.replace(b'href="/"', b'href="/room"', 1)
    elif path == '/room':
        content = content.replace(b'</header>', b'<a href="/">Review Desk</a></header>', 1)
    elif path == '/app.js':
        content = content.replace(b"history.replaceState(null, '', '/')",
                                  b"history.replaceState(null, '', location.pathname)", 1)
    return mime, content


def matches(path):
    return path == PREFIX or path.startswith(PREFIX + '/')


def differences(before, after):
    before, after = before.splitlines(keepends=True), after.splitlines(keepends=True)
    result = []
    for op, a, b, c, d in SequenceMatcher(None, before, after).get_opcodes():
        if op == 'equal':
            result.append({'op': 'same', 'text': ''.join(before[a:b])})
        if op in ('delete', 'replace'):
            result.append({'op': 'removed', 'text': ''.join(before[a:b])})
        if op in ('insert', 'replace'):
            result.append({'op': 'added', 'text': ''.join(after[c:d])})
    return result


def _fields(body, required=(), optional=()):
    if not set(required) <= body.keys() or body.keys() - set(required) - set(optional):
        raise ValueError('Check the fields in this request.')


def _text(body, key, default=''):
    value = body.get(key, default)
    if not isinstance(value, str):
        raise ValueError('Use text for the request, draft or changes.')
    value.encode('utf-8')
    return value


class DeskAPI:
    def __init__(self, store, runner, *, home=None, bridge_state=None):
        self.store, self.runner = store, runner
        self.home = Path.home() if home is None else Path(home)
        self.bridge_state = bridge_state
        self.folders = FolderScanner(store, self.home)
        self._status_lock = Lock()
        self._live_lock = Lock()
        self._status_until = 0
        self._status = {}

    def handle(self, method, path, headers, stream):
        try:
            body = {}
            if method == 'POST':
                try:
                    size = int(headers.get('Content-Length', '0'))
                except ValueError:
                    return 400, {'error': 'The request size is invalid.'}
                if not 0 < size <= BODY_LIMIT:
                    return 413, {'error': 'The request is too long or empty.'}
                if headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    return 400, {'error': 'Send this request as JSON.'}
                raw = stream.read(size)
                try:
                    body = json.loads(raw)
                except (ValueError, RecursionError):
                    return 400, {'error': 'Send valid JSON.'}
                if not isinstance(body, dict):
                    return 400, {'error': 'Send a JSON object.'}
            return self.route(method, path[len(PREFIX):], body)
        except Changed as exc:
            return 409, {'error': str(exc)}
        except UnicodeError:
            return 400, {'error': 'Use valid Unicode text.'}
        except ValueError as exc:
            return 400, {'error': str(exc)}
        except Exception:
            return 500, {'error': 'The desk could not complete this action. Try again.'}

    def status(self):
        with self._status_lock:
            if monotonic() >= self._status_until:
                self._status = self.runner.status()
                self._status_until = monotonic() + 60
            return self._status

    def queue(self):
        queue = self.store.queue()
        counts = dict.fromkeys(SECTIONS, 0)
        counts['workspaces'] = {
            workspace['id']: dict.fromkeys(('review', 'working', 'backlog'), 0)
            for workspace in queue['workspaces']
        }
        fields = ('id', 'kind', 'app', 'job', 'title', 'status', 'created', 'rev', 'message',
                  'workspace', 'section', 'later_until')
        items = []
        for item in queue['items']:
            section = item['section']
            counts[section] += 1
            workspace_counts = counts['workspaces'][item['workspace']]
            if section in workspace_counts:
                workspace_counts[section] += 1
            items.append({**{key: item[key] for key in fields},
                          'excerpt': '\n'.join(item['working_text'].splitlines()[:2])})
        return {**queue, 'items': items, 'counts': counts}

    def _choice(self, body):
        choice = body.get('choice')
        if choice is not None and (not isinstance(choice, str) or choice not in self.runner.adapters):
            raise ValueError('Choose an available Review Desk tool.')
        return choice

    def _live(self):
        with self._live_lock:
            if not self.store.settings()['show_sessions']:
                return {'on': False, 'tools': {}, 'rows': []}
            return {'on': True, **desk_live.sessions(self.home, time(), self.bridge_state)}

    def _workspace_action(self, path, body):
        if path == '/workspaces':
            _fields(body, ('name',), WORKSPACE_FIELDS[1:])
            return {'workspace': self.store.add_workspace(**body)}
        if match := WORKSPACE_ROUTE.fullmatch(path):
            workspace, remove = match.groups()
            if remove:
                _fields(body)
                self.store.remove_workspace(workspace)
                return {'removed': True}
            _fields(body, (), WORKSPACE_FIELDS)
            return {'workspace': self.store.update_workspace(workspace, **body)}

    def _source_action(self, path, body):
        if path in ('/sources/toggle', '/sources/move'):
            field = 'enabled' if path.endswith('/toggle') else 'workspace'
            _fields(body, ('app', 'job', field))
            action = self.store.toggle_source if field == 'enabled' else self.store.move_source
            return {'source': action(body['app'], body['job'], body[field])}
        if path == '/folders':
            if body.keys() == {'make'} and body['make'] is True:
                return {'folder': self.folders.add(make=True)}
            _fields(body, ('path',))
            return {'folder': self.folders.add(path=body['path'])}
        if path == '/folders/remove':
            _fields(body, ('path',))
            self.folders.remove(body['path'])
            return {'removed': True}

    def _setup_action(self, path, body):
        if path == '/links':
            _fields(body, ('name', 'url'))
            return {'link': self.store.add_link(**body)}
        if match := LINK_ROUTE.fullmatch(path):
            _fields(body)
            link_id = int(match[1])
            if link_id >= 2**63:
                raise ValueError('Link not found.')
            self.store.remove_link(link_id)
            return {'removed': True}
        if path == '/settings':
            _fields(body, ('show_sessions',))
            return self.store.set_show_sessions(body['show_sessions'])
        if path == '/add':
            _fields(body, ('title', 'text', 'workspace'))
            return {'item': self.store.add_by_hand(**body)}

    def detail(self, item):
        item_id = item['id']
        runs = self.store.runs(item_id)
        latest = runs[0] if runs else None
        steps = self.store.contributions(latest['id']) if latest else []
        step_tools = {step['id']: step['tool'] for step in steps}
        notes = self.store.notes(latest['id']) if latest else []
        versions = {v['id']: v for v in self.store.versions(item_id)}
        base = next((v for v in reversed(list(versions.values()))
                     if v['text'] == item['working_text']), None)
        revised = next((step for step in reversed(steps) if step['role'] == 'revise' and step['result_version']), None)
        revision = None
        if revised:
            revision = differences(versions[revised['version_read']]['text'],
                                   versions[revised['result_version']]['text'])
        pending = versions.get(item['pending_version'])
        return {
            'item': item, 'run': latest, 'not_sent': why_not_sent(item),
            'author': base['author'] if base else 'person',
            'reviewers': list(dict.fromkeys(step['tool'] for step in steps
                                           if step['role'] == 'review' and step['status'] == 'replied'
                                           and not step['message'])),
            'notes': [{**note, 'tool': step_tools[note['contribution']]} for note in notes
                      if note['contribution'] in step_tools],
            'revision': revision,
            'pending_diff': differences(item['working_text'], pending['text']) if pending else None,
            'sent': [{'tool': step['tool'], 'role': step['role'], 'prompt': step['prompt']}
                     for run in reversed(runs) for step in
                     (steps if run == latest else self.store.contributions(run['id'])) if step['job_id']],
        }

    def _run(self, item, rev, action, body):
        options = {'start': ('choice',), 'changes': ('instructions',)}
        _fields(body, ('rev',), ('consent', *options.get(action, ())))
        kind = RUN_ACTIONS[action]
        instructions, choice = _text(body, 'instructions'), self._choice(body)
        if kind == 'changes' and not instructions.strip():
            raise ValueError('Say what you want to change.')
        if kind:
            start = lambda: self.runner.start(item['id'], rev, kind=kind, instructions=instructions, choice=choice)
        else:
            runs = self.store.runs(item['id'])
            if not runs:
                raise ValueError('There is no run to pick up.')
            resume = self.runner.finish if action == 'finish' else self.runner.try_again
            start = lambda: resume(runs[0]['id'], rev)
        return self._start(item, body.get('consent'), start)

    def _start(self, item, consent, start):
        result = start()
        if result['status'] == 'needs_ok':
            tools = [entry['tool'] for entry in result['tools']]
            expected = {'workspace': item['workspace'], 'tools': tools}
            if consent == expected:
                self.store.allow_tools(item['workspace'], tools)
                result = start()
            else:
                result['consent'] = expected
        return {**result, 'item_id': item['id'], 'rev': item['rev']}

    def route(self, method, path, body):
        if method == 'GET':
            if path == '/items':
                return 200, self.queue()
            if path == '/status':
                return 200, {'tools': self.status()}
            if path == '/live':
                return 200, self._live()
            if path == '/sources':
                return 200, self.store.sources()
        if method == 'POST':
            if path in ('/preview', '/items'):
                _fields(body, ('text',), ('choice', 'workspace'))
                text, choice = _text(body, 'text'), self._choice(body)
                workspace = _text(body, 'workspace') if 'workspace' in body else None
                if path == '/preview':
                    target, why = self.store.request_workspace(text, workspace)
                    lead, reason = choose_lead(text, choice=choice)
                    reviewers = [tool for tool in self.runner.adapters if tool != lead]
                    return 200, {'lead': lead, 'reason': reason, 'reviewer': next(iter(reviewers), None),
                                 'reviewers': reviewers, 'prompt': self.runner.preview(text),
                                 'workspace': target['id'], 'workspace_reason': why, 'private': bool(target['private'])}
                item = self.store.create_request(text, workspace=workspace)
                return 200, self._run(item, item['rev'], 'start', {'rev': item['rev'], 'choice': choice})
            if path == '/workspace':
                _fields(body, ('private',))
                self.store.set_workspace_private(MY_WORK, body['private'])
                return 200, {'private': body['private']}
            for action in (self._workspace_action, self._source_action, self._setup_action):
                result = action(path, body)
                if result is not None:
                    return 200, result
        match = ITEM_ROUTE.fullmatch(path)
        if match:
            item_id, action = int(match[1]), match[2]
            if item_id >= 2**63:
                return 404, {'error': 'Item not found.'}
            item = self.store.item(item_id)
            if method == 'GET' and action is None:
                return (404, {'error': 'Item not found.'}) if item['hidden'] else (200, self.detail(item))
            if method == 'POST':
                return self._change(item, action, body)
        return 404, {'error': 'Page not found.'}

    def _change(self, item, action, body):
        item_id = item['id']
        rev = body.get('rev')
        if type(rev) is not int:
            raise ValueError('Send the draft revision you saw.')
        if rev != item['rev']:
            raise Changed('This changed while you were looking.')
        if item['hidden']:
            return 404, {'error': 'Item not found.'}
        if action in RUN_ACTIONS:
            return 200, self._run(item, rev, action, body)
        fields = {'edit': ('text',), 'keep-private': ('private',), 'move': ('workspace',), 'later': ('until',)}
        required = () if action == 'move' and item['workspace'] == UNSORTED else fields.get(action, ())
        optional = ('workspace',) if action == 'move' and not required else ()
        _fields(body, ('rev', *required), optional)
        if action == 'edit':
            result = self.store.edit(item_id, rev, _text(body, 'text'))
        elif action == 'keep-private':
            result = self.store.keep_private(item_id, rev, body['private'])
        elif action == 'move':
            result = self.store.move(item_id, rev, _text(body, 'workspace', MY_WORK))
        elif action == 'later':
            result = self.store.later(item_id, rev, _text(body, 'until'))
        elif action == 'bring-back':
            result = self.store.bring_back(item_id, rev)
        elif action in DECISIONS:
            result = self.store.decide(item_id, rev, DECISIONS[action])
        elif action == 'use-new-version':
            result = self.store.use_new_version(item_id, rev)
        elif action == 'keep-mine':
            result = self.store.keep_mine(item_id, rev)
        else:
            return 404, {'error': 'Action not found.'}
        return 200, {'item': result}
