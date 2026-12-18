"""Provider usage accounting for internal_nonclient data; no network access."""
import hashlib
import json
import sqlite3
from pathlib import Path


def _number(value):
    return type(value) is int and value >= 0


def _usage(data, cache=False):
    if not isinstance(data, dict):
        return None
    i, o = data.get('input_tokens'), data.get('output_tokens')
    extra = [data.get(k, 0) for k in ('cache_creation_input_tokens', 'cache_read_input_tokens')] if cache else []
    if not all(_number(x) for x in [i, o, *extra]):
        return None
    return (i + sum(extra), o)


def _events(body):
    if isinstance(body, bytes):
        body = body.decode('utf-8')
    # SSE records may use CRLF and multiple data lines.
    for record in body.replace('\r\n', '\n').split('\n\n'):
        lines = record.split('\n')
        data = '\n'.join(line[5:].lstrip(' ') for line in lines if line.startswith('data:'))
        if data:
            yield json.loads(data)


def anthropic(body, streamed=False):
    try:
        if not streamed:
            obj = json.loads(body) if isinstance(body, (str, bytes)) else body
            return _usage(obj.get('usage'), True)
        start = delta = None
        stopped = False
        for event in _events(body):
            if event.get('type') == 'message_start':
                start = event['message']['usage']
            elif event.get('type') == 'message_delta':
                delta = event['usage']
            elif event.get('type') == 'message_stop':
                stopped = True
        if (not stopped or not isinstance(start, dict) or not isinstance(delta, dict)
                or ('output_tokens' in start and not _number(start['output_tokens']))):
            return None
        return _usage({**start, 'output_tokens': delta.get('output_tokens')}, True)
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None


def openai(body, streamed=False):
    try:
        if not streamed:
            obj = json.loads(body) if isinstance(body, (str, bytes)) else body
            return _usage(obj.get('usage'))
        for event in _events(body):
            if event.get('type') == 'response.completed':
                return _usage(event['response']['usage'])
        return None
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None


PARSERS = {'claude': anthropic, 'anthropic': anthropic, 'codex': openai, 'openai': openai}


def bound_input(parts, framing_allowance, tokenizer_byte_level):
    if tokenizer_byte_level is not True or not _number(framing_allowance):
        return None
    try:
        parts = tuple(parts)
        if any(not isinstance(part, str) for part in parts):
            return None
        return sum(len(part.encode('utf-8')) for part in parts) + 2 * framing_allowance
    except (TypeError, UnicodeError):
        return None


class UsageLedger:
    def __init__(self, store, cap_tokens=300_000, input_cap=150_000, *, switches=None, audit=None, parsers=None):
        self.path = Path(store)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cap_tokens, self.input_cap = cap_tokens, input_cap
        self.switches, self.audit = switches, audit
        self.parsers = dict(PARSERS)
        self.parsers.update(parsers or {})
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS usage_calls (wake TEXT, provider TEXT, input_tokens INTEGER, output_tokens INTEGER, cost REAL, missing INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS usage_shutoffs (session TEXT PRIMARY KEY, reason TEXT NOT NULL)')

    def record_call(self, wake, provider, usage_or_None, cost=None):
        usage = usage_or_None
        if not isinstance(usage, (tuple, list)) or len(usage) != 2 or not all(_number(x) for x in usage):
            usage = None
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT INTO usage_calls VALUES (?, ?, ?, ?, ?, ?)', (wake, provider, *(usage or (None, None)), cost, int(usage is None)))

    def feed(self, wake, provider, body, *, streamed=False, cost=None):
        parser = self.parsers.get(provider)
        try:
            usage = parser(body, streamed) if parser else None
        except Exception:
            usage = None
        self.record_call(wake, provider, usage, cost)
        return usage

    def total(self, wake):
        with sqlite3.connect(self.path) as db:
            return db.execute('SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM usage_calls WHERE wake=?', (wake,)).fetchone()[0]

    def finish_wake(self, wake, session):
        with sqlite3.connect(self.path) as db:
            missing = db.execute('SELECT 1 FROM usage_calls WHERE wake=? AND missing=1 LIMIT 1', (wake,)).fetchone()
        reason = 'usage_missing' if missing else 'usage_cap' if self.total(wake) > self.cap_tokens else None
        if reason:
            if self.switches is None or self.audit is None:
                raise ValueError('Switches and audit required for shutoff')
            self.switches.set_session(session, False)
            with sqlite3.connect(self.path) as db:
                db.execute('INSERT OR REPLACE INTO usage_shutoffs VALUES (?, ?)', (session, reason))
            self.audit.append('wake_refuse', hashlib.sha256(session.encode()).hexdigest(), reason)
        return reason

    def shutoff_reason(self, session):
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT reason FROM usage_shutoffs WHERE session=?', (session,)).fetchone()
        return row[0] if row else None
