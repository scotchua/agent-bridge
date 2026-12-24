"""Provider usage accounting for internal_nonclient data; no network access."""
import hashlib
import json
from pathlib import Path

from . import database

INPUT_COUNTS = ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')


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
    body = body.replace('\r\n', '\n')
    if not body.endswith('\n\n'):
        raise ValueError('Incomplete SSE record')
    for record in body[:-2].split('\n\n'):
        lines = record.split('\n')
        if any(not line.startswith(('data:', 'event:', 'id:', 'retry:', ':')) for line in lines):
            raise ValueError('Invalid SSE framing')
        data = '\n'.join(line[5:].lstrip(' ') for line in lines if line.startswith('data:'))
        if not data:
            raise ValueError('Missing SSE data')
        event = json.loads(data)
        if not isinstance(event, dict) or not isinstance(event.get('type'), str):
            raise ValueError('Invalid event')
        yield event


def anthropic(body, streamed=False):
    try:
        if not streamed:
            obj = json.loads(body) if isinstance(body, (str, bytes)) else body
            return _usage(obj.get('usage'), True)
        start = delta = None
        stopped = False
        for event in _events(body):
            kind = event['type']
            if stopped:
                return None
            if kind == 'message_start':
                if start is not None:
                    return None
                start = event['message']['usage']
                if not isinstance(start, dict) or not _number(start.get('input_tokens')) or any(not _number(start.get(k, 0)) for k in ('cache_creation_input_tokens', 'cache_read_input_tokens')):
                    return None
            elif kind == 'message_delta':
                if start is None:
                    return None
                next_delta = event['usage']
                output = next_delta['output_tokens']
                if not _number(output) or (delta is not None and output < delta['output_tokens']):
                    return None
                # These counts are cumulative and may grow after the start.
                for key in INPUT_COUNTS:
                    if next_delta.get(key) is not None:
                        if not _number(next_delta[key]):
                            return None
                        start = {**start, key: max(start.get(key, 0), next_delta[key])}
                delta = next_delta
            elif kind == 'message_stop':
                if start is None or delta is None:
                    return None
                stopped = True
            elif start is None or not (kind == 'ping' or kind in ('content_block_start', 'content_block_delta', 'content_block_stop')):
                return None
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
        # S1R-10/S1R-31: usage counts only for one verified response
        # lifecycle: created -> (in_progress)* -> completed, all with the same
        # response id. Anything else (another response, failed, incomplete,
        # events after the terminal one) is missing usage.
        rid, state, usage = None, None, None
        for event in _events(body):
            kind = event['type']
            resp = event.get('response')
            # S1R-10/S1R-31 round 2: every id the event carries must agree.
            # A present but null id is malformed, not absent.
            if (isinstance(resp, dict) and 'id' in resp and resp['id'] is None) or ('response_id' in event and event['response_id'] is None):
                return None
            ids = {x for x in ((resp.get('id') if isinstance(resp, dict) else None), event.get('response_id')) if x is not None}
            if len(ids) > 1:
                return None
            event_rid = next(iter(ids)) if ids else None
            if state == 'done':
                return None
            if kind == 'response.created':
                if state is not None or not isinstance(event_rid, str) or not event_rid:
                    return None
                rid, state = event_rid, 'open'
                continue
            if state is None:
                return None
            if event_rid is not None and event_rid != rid:
                return None
            if kind == 'response.in_progress':
                if event_rid != rid:
                    return None
            elif kind == 'response.completed':
                if event_rid != rid:
                    return None
                usage, state = _usage(resp.get('usage')), 'done'
            elif kind in ('response.failed', 'response.incomplete', 'error') or (isinstance(resp, dict) and 'usage' in resp):
                return None
        return usage if state == 'done' else None
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None


PARSERS = {'claude': anthropic, 'anthropic': anthropic, 'codex': openai, 'openai': openai}


def cli_event(line):
    event = json.loads(line)
    if not isinstance(event, dict) or not isinstance(event.get('type'), str):
        raise ValueError('Invalid CLI event')
    return event


def _cli_events(body):
    # The CLI stream formats are JSON Lines. The API streamed parsers above
    # consume SSE and have different event boundaries.
    for line in body.decode('utf-8').split('\n'):
        if not line.strip():
            continue
        yield cli_event(line)


def _claude_cli(events):
    usages = {}
    reply = None
    finished = False
    for event in events:
        kind = event['type']
        if finished:
            raise ValueError('Event after Claude result')
        if kind == 'assistant':
            message = event['message']
            call = message['id']
            if not isinstance(call, str) or not call or not isinstance(message['content'], list):
                raise ValueError('Invalid Claude assistant message')
            usage = anthropic(message)
            # Multiple blocks can be emitted as separate envelopes for the
            # same call. A conflicting report leaves its usage unknown.
            usages[call] = usage if usages.get(call, usage) == usage else None
            for block in message['content']:
                if block['type'] == 'text' and not isinstance(block['text'], str):
                    raise ValueError('Invalid Claude text')
        elif kind == 'result':
            if event.get('subtype') != 'success' or event.get('is_error') is not False:
                raise ValueError('Claude wake failed')
            reply = event['result']
            if not isinstance(reply, str):
                raise ValueError('Invalid Claude result')
            finished = True
        elif kind not in ('system', 'user', 'stream_event', 'tool_progress', 'tool_use_summary', 'rate_limit_event'):
            raise ValueError('Unknown Claude event')
    if not finished:
        raise ValueError('Missing Claude result')
    return reply, list(usages.values()) or [None]


def _codex_cli(events):
    state = 'new'
    reply = None
    usages = []
    for event in events:
        kind = event['type']
        if kind == 'thread.started' and state == 'new':
            state = 'ready'
        elif kind == 'turn.started' and state == 'ready':
            state, reply = 'turn', None
        elif kind == 'turn.completed' and state == 'turn':
            usages.append(openai(event))
            state = 'ready'
        elif kind in ('item.started', 'item.updated', 'item.completed') and state == 'turn':
            item = event['item']
            if not isinstance(item['type'], str):
                raise ValueError('Invalid Codex item')
            if kind == 'item.completed' and item['type'] == 'agent_message':
                reply = item['text']
                if not isinstance(reply, str):
                    raise ValueError('Invalid Codex reply')
        else:
            raise ValueError('Unknown or out-of-order Codex event')
    if state != 'ready' or not usages:
        raise ValueError('Incomplete Codex turn')
    return reply, usages


CLI_PARSERS = {'claude': _claude_cli, 'codex': _codex_cli}


def parse_cli_stream(provider, body):
    try:
        reply, usages = CLI_PARSERS[provider](_cli_events(body))
        # The ledger stores and sums signed SQLite integers.
        if sum(sum(usage) for usage in usages if usage is not None) >= 2**63:
            return None, [None]
        return reply or None, usages
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None, [None]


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


def bound_measured_input(prompt, transcript, config):
    """Count the prompt and measured overhead, plus any separate history file."""
    counts = [config.get(key) for key in ('system_prompt_bytes', 'tool_definition_bytes',
                                          'hook_output_bytes')]
    base = bound_input([prompt], config.get('framing_allowance'), config.get('tokenizer_byte_level'))
    if base is None or not all(_number(value) for value in counts):
        return None
    return base + sum(counts) + (transcript.stat().st_size if transcript is not None else 0)


DEFAULT_USAGE_CAP = 300_000
DEFAULT_INPUT_CAP = 150_000


class UsageLedger:
    def __init__(self, store, cap_tokens=DEFAULT_USAGE_CAP, input_cap=DEFAULT_INPUT_CAP, *, switches=None, audit=None, parsers=None):
        self.path = Path(store)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cap_tokens, self.input_cap = cap_tokens, input_cap
        self.switches, self.audit = switches, audit
        self.asked = set()  # wakes that asked for a model call, while they run
        self.parsers = dict(PARSERS)
        self.parsers.update(parsers or {})
        with database.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS usage_calls (wake TEXT, provider TEXT, input_tokens INTEGER, output_tokens INTEGER, cost REAL, missing INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS usage_shutoffs (session TEXT PRIMARY KEY, reason TEXT NOT NULL)')

    def record_call(self, wake, provider, usage_or_None, cost=None):
        usage = usage_or_None
        if not isinstance(usage, (tuple, list)) or len(usage) != 2 or not all(_number(x) for x in usage):
            usage = None
        with database.connect(self.path) as db:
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
        with database.connect(self.path) as db:
            return db.execute('SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM usage_calls WHERE wake=?', (wake,)).fetchone()[0]

    def has_calls(self, wake):
        with database.connect(self.path) as db:
            return db.execute('SELECT 1 FROM usage_calls WHERE wake=? LIMIT 1', (wake,)).fetchone() is not None

    def admits(self, wake):
        """Whether a running wake may make another model call. One call can
        still pass the cap, since its size is known only afterwards."""
        self.asked.add(wake)
        with database.connect(self.path) as db:
            total, missing = db.execute('SELECT COALESCE(SUM(input_tokens + output_tokens), 0), COALESCE(SUM(missing), 0) FROM usage_calls WHERE wake=?', (wake,)).fetchone()
        return not missing and total < self.cap_tokens

    def finish_wake(self, wake, session):
        with database.connect(self.path) as db:
            missing = db.execute('SELECT 1 FROM usage_calls WHERE wake=? AND missing=1 LIMIT 1', (wake,)).fetchone()
        # Reaching the limit is certain, so it is named even if a call that was
        # cut off also left unknown usage. Either one turns the session off.
        reason = 'usage_cap' if self.total(wake) >= self.cap_tokens else 'usage_missing' if missing else None
        if reason:
            if self.switches is None or self.audit is None:
                raise ValueError('Switches and audit required for shutoff')
            self.switches.set_session(session, False)
            with database.connect(self.path) as db:
                db.execute('INSERT OR REPLACE INTO usage_shutoffs VALUES (?, ?)', (session, reason))
            self.audit.append('wake_refuse', hashlib.sha256(session.encode()).hexdigest(), reason)
        return reason

    def shutoff_reason(self, session):
        with database.connect(self.path) as db:
            row = db.execute('SELECT reason FROM usage_shutoffs WHERE session=?', (session,)).fetchone()
        return row[0] if row else None
