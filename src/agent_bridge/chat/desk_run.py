"""Bounded write, review and revise runs backed by Desk Store records."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

from ..errors import BrokerError, ErrorCategory
from ..registry import TERMINAL_STATUSES
from ..store import sha256_text
from .adapters import DeskAdapter
from .desk_rules import (
    CHOSEN, COMPANIES, TOO_LONG, choose_lead, parse_review, parse_revision, parse_write,
    review_prompt, revise_prompt, write_prompt,
)
from .desk_store import _decision, _item, _one, _save_working, _update_item, _version, why_not_sent

_INTERRUPTED = 'Interrupted. Try again.'
_NO_REPLY = 'The tool did not reply. Check bridge setup and try again.'


class _JobUnconfirmed(Exception):
    pass


class DeskRunner:
    def __init__(self, store, adapters):
        self.store, self.adapters = store, dict(adapters)
        if not self.adapters.keys() <= COMPANIES.keys():
            raise ValueError('Unknown Review Desk tool.')
        self._threads = {}
        self._lock = threading.Lock()
        self._closed = threading.Event()
        with store.db(write=True) as db:
            pending = db.execute("SELECT id, item FROM runs WHERE status='running'").fetchall()
            for run_id, item_id in pending:
                db.execute("UPDATE runs SET status='interrupted', message=? WHERE id=?", (_INTERRUPTED, run_id))
                db.execute("UPDATE contributions SET status='interrupted' WHERE run=? AND status='asking'", (run_id,))
                _update_item(db, item_id, status='needs_you')

    def status(self):
        return {tool: self._readiness(tool) for tool in self.adapters}

    def _readiness(self, tool):
        try:
            return self.adapters[tool].status()
        except Exception:
            return {'state': 'failed', 'detail': 'The bridge could not check this tool.',
                    'next_step': 'Check bridge setup and try again.'}

    def preview(self, item_or_request, *, kind=None, instructions='', run_id=None):
        """Return the next prompt for text, an item row, or a resumable run."""
        if isinstance(item_or_request, str):
            return write_prompt(item_or_request)
        item = item_or_request
        if run_id is not None:
            run = self.store.run(run_id)
            if not run or run['item'] != item['id']:
                raise ValueError('Run not found.')
            draft = self._draft(run)
            kind, instructions = run['kind'], run['instructions']
            if draft is not None:
                if run['phase'] == 'revise':
                    return revise_prompt(item['request'], draft['text'], self.store.notes(run_id), instructions)
                return review_prompt(item['request'], draft['text'], instructions)
            base = self._base(run)
            return write_prompt(item['request'], base['text'] if kind == 'changes' else None, instructions)
        kind = kind or ('review' if item['kind'] == 'incoming' else 'request')
        if kind == 'review':
            return review_prompt(item['request'], item['working_text'], instructions)
        return write_prompt(item['request'], item['working_text'] if kind == 'changes' else None, instructions)

    def _permission(self, item, tools):
        if reason := why_not_sent(item):
            return {'status': 'blocked', 'message': reason}
        if any(tool not in item['ok_tools'] for tool in tools):
            return {'status': 'needs_ok', 'tools': [{'tool': tool, 'company': COMPANIES[tool]} for tool in tools]}
        return None

    def start(self, item_id, rev, *, kind='request', instructions='', usual='claude', choice=None):
        if kind not in ('request', 'review', 'changes') or not isinstance(instructions, str):
            raise ValueError('Unknown kind of run.')
        if usual not in COMPANIES or (choice is not None and choice not in self.adapters):
            raise ValueError('Unknown Review Desk tool.')
        with self.store.db(write=True) as db:
            item = _item(db, item_id, rev)
            if item['hidden'] or (item['status'] == 'handled' and kind != 'changes'):
                raise ValueError('This item is already handled.')
            if ((kind == 'review' and item['kind'] != 'incoming')
                    or (kind == 'request' and item['kind'] != 'request')):
                raise ValueError('This action is unavailable for this item.')
            refusal = self._permission(item, self.adapters)
            if refusal:
                return refusal
            if kind == 'changes' and choice is None:
                # Keep the writer the person picked for this item.
                earlier = _one(db, 'SELECT chosen_lead FROM runs WHERE item=? AND lead_reason=? ORDER BY id DESC LIMIT 1',
                               (item_id, CHOSEN))
                if earlier and earlier['chosen_lead'] in self.adapters:
                    choice = earlier['chosen_lead']
            lead, reason = choose_lead(item['request'] or instructions, usual, choice=choice)
            base = _save_working(db, item) if kind != 'request' or item['working_text'] else None
            if kind == 'changes':
                _decision(db, item_id, base, 'changes_requested')
            run_id = db.execute('''INSERT INTO runs(item, kind, chosen_lead, lead, lead_reason, instructions,
                                                    base_version, phase, status, message, created)
                                   VALUES(?,?,?,?,?,?,?,?,'running','',?)''',
                                (item_id, kind, lead, lead, reason, instructions, base,
                                 'review' if kind == 'review' else 'write', time.time())).lastrowid
            _update_item(db, item_id, status='working', later_until=None)
        return self._launch(run_id)

    def try_again(self, run_id, rev):
        return self._resume(run_id, rev, 'interrupted')

    def finish(self, run_id, rev):
        return self._resume(run_id, rev, 'needs_finish')

    def _resume(self, run_id, rev, status):
        with self.store.db(write=True) as db:
            run = _one(db, 'SELECT * FROM runs WHERE id=?', (run_id,))
            if not run or run['status'] != status:
                raise ValueError('This run cannot be resumed.')
            item = _item(db, run['item'], rev)
            last = _one(db, 'SELECT id FROM runs WHERE item=? ORDER BY id DESC LIMIT 1', (item['id'],))
            if last['id'] != run_id or item['status'] != 'needs_you':
                raise ValueError('This item has moved on from that run.')
            if run['phase'] == 'revise' and run['lead'] not in self.adapters:
                return {'status': 'blocked', 'message': 'The tool that wrote this draft is unavailable.'}
            tools = [run['lead']] if run['phase'] == 'revise' and run['lead'] in self.adapters else self.adapters
            refusal = self._permission(item, tools)
            if refusal:
                return refusal
            db.execute("UPDATE runs SET status='running', message='' WHERE id=?", (run_id,))
            _update_item(db, item['id'], status='working', later_until=None)
        return self._launch(run_id)

    def _launch(self, run_id):
        thread = threading.Thread(target=self._work, args=(run_id,), daemon=True)
        with self._lock:
            self._threads[run_id] = thread
            thread.start()
        return {'status': 'running', 'run_id': run_id}

    def wait(self, run_id, timeout=None):
        with self._lock:
            thread = self._threads.get(run_id)
        if thread:
            thread.join(timeout)
        return self.store.run(run_id)

    def working(self):
        with self.store.db() as db:
            return db.execute("SELECT 1 FROM runs WHERE status='running' LIMIT 1").fetchone() is not None

    def close(self):
        """Stop polling. Persisted jobs can be recovered at the next startup."""
        self._closed.set()

    def _base(self, run):
        with self.store.db() as db:
            return _one(db, 'SELECT * FROM versions WHERE id=?', (run['base_version'],))

    def _draft(self, run):
        if run['kind'] == 'review':
            return self._base(run)
        with self.store.db() as db:
            return _one(db, """SELECT v.* FROM contributions c JOIN versions v ON v.id=c.result_version
                               WHERE c.run=? AND c.role='write'""", (run['id'],))

    def _end(self, run, status, message):
        if self._closed.is_set():
            return
        with self.store.db(write=True) as db:
            if db.execute("UPDATE runs SET status=?, message=? WHERE id=? AND status='running'",
                          (status, message, run['id'])).rowcount:
                _update_item(db, run['item'], status='needs_you')

    def _latest(self, run_id, tool, role):
        with self.store.db() as db:
            return _one(db, '''SELECT * FROM contributions WHERE run=? AND tool=? AND role=?
                               ORDER BY id DESC LIMIT 1''', (run_id, tool, role))

    def _read_job(self, adapter, job_id, prompt_hash):
        try:
            deadline = time.monotonic() + getattr(adapter, 'timeout', 480)
            while not self._closed.is_set():
                poll = adapter.poll(job_id)
                if not poll.get('ok'):
                    if poll.get('error_category') == ErrorCategory.JOB_NOT_FOUND.value:
                        return None
                    break
                if poll.get('status') in TERMINAL_STATUSES:
                    reply = adapter.read(job_id)
                    if (reply.get('ok') and reply.get('job_id') == job_id
                            and (reply.get('provenance') or {}).get('prompt_sha256') == prompt_hash):
                        return reply['peer_response']
                    return None
                if time.monotonic() >= deadline:
                    break
                self._closed.wait(0.1)
        except BrokerError as exc:
            if exc.category == ErrorCategory.JOB_NOT_FOUND:
                return None
        except Exception:
            pass
        raise _JobUnconfirmed()

    def _ask(self, run, tool, role, prompt, base, previous):
        adapter = self.adapters.get(tool)
        if adapter is None or self._closed.is_set():
            return None, None, 'The tool is unavailable.'
        checksum = sha256_text(prompt)
        if previous and previous['status'] == 'interrupted' and previous['job_id']:
            reply = self._read_job(adapter, previous['job_id'], previous['prompt_sha256'])
            if reply is not None:
                return previous['id'], reply, ''
        step = None

        def admit():
            nonlocal step
            # Commit the record and privacy check together before starting the bridge job.
            with self.store.db(write=True) as db:
                item = _item(db, run['item'])
                active = _one(db, 'SELECT status FROM runs WHERE id=?', (run['id'],))
                if active['status'] != 'running' or self._closed.is_set():
                    raise ValueError(_INTERRUPTED)
                if reason := why_not_sent(item):
                    raise ValueError(reason)
                if tool not in item['ok_tools']:
                    raise ValueError('Agree to send to this tool first.')
                step = db.execute('''INSERT INTO contributions(run, tool, role, prompt, prompt_sha256,
                                                                version_read, status, created)
                                     VALUES(?,?,?,?,?,?,'asking',?)''',
                                  (run['id'], tool, role, prompt, checksum, base, time.time())).lastrowid

        try:
            if isinstance(adapter, DeskAdapter):
                result = adapter.ask(prompt, admit=admit)
            else:
                state = self._readiness(tool)
                if state['state'] != 'ready':
                    detail = ' '.join(state[key] for key in ('detail', 'next_step') if state.get(key))
                    return None, None, detail or _NO_REPLY
                admit()
                result = adapter.ask(prompt)
            if result.get('ok') and result.get('job_id'):
                job_id = result['job_id']
                with self.store.db(write=True) as db:
                    db.execute('UPDATE contributions SET job_id=? WHERE id=?', (job_id, step))
                return step, self._read_job(adapter, job_id, checksum), _NO_REPLY
            message = TOO_LONG if result.get('error_category') == 'input_too_large' else _NO_REPLY
        except ValueError as exc:
            message = str(exc)
        except BrokerError as exc:
            message = TOO_LONG if exc.category == ErrorCategory.INPUT_TOO_LARGE else _NO_REPLY
        except _JobUnconfirmed:
            raise
        except Exception:
            message = _NO_REPLY
        return step, None, message

    def _record(self, run, step, tool, *, text=None, base=None, notes=(), answers=(),
                title=None, message='', replied=False, wrote=False):
        if step is None or self._closed.is_set():
            return
        with self.store.db(write=True) as db:
            if _one(db, 'SELECT status FROM runs WHERE id=?', (run['id'],))['status'] != 'running':
                return
            version = None
            if text is not None:
                item = _item(db, run['item'])
                version = _version(db, item['id'], tool, text)
                if item['working_text'] != base:
                    _update_item(db, item['id'], pending_version=version)
                else:
                    fields = {'working_text': text}
                    if title and run['kind'] == 'request':
                        fields['title'] = title[:200]
                    _update_item(db, item['id'], **fields)
                if wrote:
                    db.execute("UPDATE runs SET lead=?, phase='review' WHERE id=?", (tool, run['id']))
            number = db.execute('SELECT coalesce(max(number), 0) FROM notes WHERE run=?', (run['id'],)).fetchone()[0]
            db.executemany('INSERT INTO notes(run, contribution, number, quote, problem, fix) VALUES(?,?,?,?,?,?)',
                           [(run['id'], step, n, *note) for n, note in enumerate(notes, number + 1)])
            db.executemany('UPDATE notes SET used=?, reason=? WHERE id=?', answers)
            db.execute('UPDATE contributions SET status=?, result_version=?, message=? WHERE id=?',
                       ('replied' if replied else 'failed', version, message, step))

    def _write(self, run, request, base):
        lead = run['lead']
        prompt = write_prompt(request, base['text'] if run['kind'] == 'changes' else None, run['instructions'])
        failures = []
        tools = list(dict.fromkeys((lead, *self.adapters)))
        latest = {tool: self._latest(run['id'], tool, 'write') for tool in tools}
        # Pick up a job that already started before asking anyone again.
        tools.sort(key=lambda tool: not (latest[tool] and latest[tool]['status'] == 'interrupted'
                                         and latest[tool]['job_id']))
        for tool in tools:
            previous = latest[tool]
            if previous and previous['status'] in ('failed', 'replied'):
                failures.append(previous['message'])
                if previous['status'] == 'replied':
                    break
                continue
            step, reply, message = self._ask(run, tool, 'write', prompt, base['id'] if base else None, previous)
            if reply is not None:
                if reply['status'] == 'needs_context':
                    message = f'{tool.title()} needs to know something first'
                    if reply.get('questions'):
                        message += '\n' + '\n'.join(reply['questions'])
                elif reply['status'] == 'refusal':
                    message = reply['summary']
                else:
                    try:
                        text, title = parse_write(reply)
                    except ValueError as exc:
                        message = str(exc)
                    else:
                        self._record(run, step, tool, text=text, base=base['text'] if base else '',
                                     title=title, replied=True, wrote=True)
                        return self._draft(run), tool, ''
                self._record(run, step, tool, replied=True, message=message)
                return None, tool, message
            self._record(run, step, tool, message=message)
            failures.append(message)
        return None, lead, next((message for message in failures if message), 'Check bridge setup.')

    def _review(self, run, tool, prompt, draft):
        previous = self._latest(run['id'], tool, 'review')
        if previous and previous['status'] in ('failed', 'replied'):
            return tool, previous['message']
        step, reply, message = self._ask(run, tool, 'review', prompt, draft['id'], previous)
        if reply is not None:
            if reply['status'] == 'answer':
                self._record(run, step, tool, notes=parse_review(reply, draft['text']), replied=True)
                return tool, ''
            message = reply['summary']
        self._record(run, step, tool, message=message, replied=reply is not None)
        return tool, message

    def _run(self, run):
        item = self.store.item(run['item'])
        base, draft = self._base(run), self._draft(run)
        if draft is None:
            draft, lead, message = self._write(run, item['request'], base)
            if draft is None:
                self._end(run, 'failed', message)
                return
        else:
            lead = run['lead']
        original_lead = run['chosen_lead']
        fallback = ''
        if run['kind'] != 'review' and lead != original_lead:
            fallback = f'{lead.title()} wrote the draft when {original_lead.title()} could not. '

        if self._closed.is_set():
            return
        request, instructions = item['request'], run['instructions']
        reviewers = [tool for tool in self.adapters if tool != lead]
        if run['phase'] != 'revise':
            prompt = review_prompt(request, draft['text'], instructions)
            with ThreadPoolExecutor(max_workers=max(1, len(reviewers))) as pool:
                reviews = list(pool.map(lambda tool: self._review(run, tool, prompt, draft), reviewers))
            if self._closed.is_set():
                return
            if not any(not message for _, message in reviews):
                why = ' '.join(f'{tool.title()} could not review. {message}'
                               for tool, message in reviews) or 'No reviewer is available.'
                self._end(run, 'done', fallback + 'Not reviewed. ' + why)
                return
            notes = self.store.notes(run['id'])
            if not notes:
                reviewed = ' and '.join(tool.title() for tool, message in reviews if not message)
                self._end(run, 'done', fallback + f'{reviewed} reviewed it and had no notes.')
                return
            with self.store.db(write=True) as db:
                db.execute("UPDATE runs SET phase='revise' WHERE id=? AND status='running'", (run['id'],))
        else:
            notes = self.store.notes(run['id'])

        previous = self._latest(run['id'], lead, 'revise')
        if previous and previous['result_version'] is not None:
            self._end(run, 'done', fallback + 'Revised after review. These changes have not been reviewed.')
            return
        step, reply, message = self._ask(run, lead, 'revise', revise_prompt(request, draft['text'], notes, instructions),
                                         draft['id'], previous)
        if reply is not None and reply['status'] == 'answer':
            try:
                text, answers = parse_revision(reply, notes)
            except ValueError as exc:
                message = str(exc)
            else:
                self._record(run, step, lead, text=text, base=draft['text'], answers=answers, replied=True)
                self._end(run, 'done', fallback + 'Revised after review. These changes have not been reviewed.')
                return
        elif reply is not None:
            message = reply['summary']
        self._record(run, step, lead, message=message, replied=reply is not None)
        if 'Finish this' not in message:
            message += ' Finish this.'
        self._end(run, 'needs_finish', fallback + message)

    def _work(self, run_id):
        run = self.store.run(run_id)
        try:
            self._run(run)
        except _JobUnconfirmed:
            if not self._closed.is_set():
                with self.store.db(write=True) as db:
                    db.execute("UPDATE contributions SET status='interrupted' WHERE run=? AND status='asking'", (run_id,))
                self._end(run, 'interrupted', _INTERRUPTED)
        except Exception:
            self._end(run, 'failed', 'The desk could not finish this run. Check bridge setup and try again.')
        finally:
            with self._lock:
                if self._threads.get(run_id) is threading.current_thread():
                    del self._threads[run_id]
