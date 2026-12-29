"""Read session titles and activity without touching another app's state."""
from datetime import datetime
from functools import lru_cache
import json
import os
from pathlib import Path
import unicodedata

from .. import registry
from ..errors import BrokerError

_TAIL = 400 * 1024
_DAY = 24 * 60 * 60
_QUIET = 20 * 60
_UNTITLED = 'Untitled session'
_STOP_REASONS = ('end_turn', 'stop_sequence', 'max_tokens', 'refusal')
_CODEX_EVENTS = {'task_started': 'working', 'task_complete': 'your_turn', 'turn_aborted': 'your_turn'}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _json(line):
    try:
        return _dict(json.loads(line))
    except (ValueError, RecursionError):
        return {}


def _lines(raw):
    lines = raw.split(b'\n')
    return lines[:-1]


def _tail(stream, size):
    offset = max(0, size - _TAIL)
    # Check the byte before the window so a complete first line is retained.
    stream.seek(max(0, offset - 1))
    if offset and stream.read(1) != b'\n':
        return _lines(stream.read(size - offset))[1:]
    return _lines(stream.read(size - offset))


def _title(value):
    if isinstance(value, str):
        return ''.join(char for char in value if unicodedata.category(char) not in ('Cc', 'Cs'))[:200]
    return ''


def _claude_entrypoint(rows):
    for row in rows:
        if isinstance(entry := row.get('entrypoint'), str):
            return entry.startswith('sdk')
        if row.get('type') in ('user', 'assistant') and not row.get('isSidechain'):
            return False
    return False


def _claude_header(stream, size):
    stream.seek(0)
    remaining = min(size, _TAIL)
    while remaining:
        line = stream.readline(remaining)
        if not line.endswith(b'\n'):
            return
        remaining -= len(line)
        row = _json(line)
        yield row


def _user_interrupted(message):
    content = message.get('content')
    if isinstance(content, list):
        content = next((part.get('text') for part in map(_dict, content) if part.get('type') == 'text'), '')
    return isinstance(content, str) and content.startswith('[Request interrupted by user')


def _claude(stream, size):
    rows = [_json(line) for line in _tail(stream, size)]
    header = list(_claude_header(stream, size)) if size > _TAIL else []
    if _claude_entrypoint(header or rows) or any(isinstance(row.get('entrypoint'), str) and
                                        row['entrypoint'].startswith('sdk') for row in rows):
        return False
    custom = ai = ''
    state = 'working'
    seen = skipped = question = False
    # A long session can have its title only near the start, and one huge line can fill the tail.
    for row in header:
        if row.get('type') == 'custom-title' and isinstance(row.get('customTitle'), str):
            seen, custom = True, _title(row['customTitle'])
        elif row.get('type') == 'ai-title' and isinstance(row.get('aiTitle'), str):
            seen, ai = True, _title(row['aiTitle'])
        elif row.get('type') in ('user', 'assistant') and not row.get('isSidechain'):
            seen |= isinstance(row.get('message'), dict)
    for row in rows:
        if row.get('isSidechain'):
            skipped = True
            continue
        kind = row.get('type')
        if kind == 'custom-title' and isinstance(row.get('customTitle'), str):
            seen, custom = True, _title(row['customTitle'])
        elif kind == 'ai-title' and isinstance(row.get('aiTitle'), str):
            seen, ai = True, _title(row['aiTitle'])
        elif kind in ('user', 'assistant') and isinstance(row.get('message'), dict):
            seen = True
            message = row['message']
            if kind == 'user':
                question = False
                state = 'your_turn' if _user_interrupted(message) else 'working'
            else:
                parts = message.get('content')
                if isinstance(parts, list):
                    question |= any(part.get('type') == 'tool_use' and
                                    part.get('name') in ('AskUserQuestion', 'ExitPlanMode')
                                    for part in map(_dict, parts))
                state = 'your_turn' if question or message.get('stop_reason') in _STOP_REASONS else 'working'
    if seen:
        return custom or ai or _UNTITLED, state
    return False if skipped else None


def _codex(stream, size):
    first = stream.readline(min(size, _TAIL))
    if not first.endswith(b'\n'):
        return None
    row = _json(first)
    meta = _dict(row.get('payload'))
    if row.get('type') != 'session_meta' or not isinstance(meta.get('id'), str):
        return None
    source = meta.get('source')
    if source in ('exec', 'mcp') or isinstance(source, dict):
        return False
    state = 'working'
    for line in reversed(_tail(stream, size)):
        row = _json(line)
        kind = _dict(row.get('payload')).get('type')
        if row.get('type') == 'event_msg' and isinstance(kind, str) and kind in _CODEX_EVENTS:
            state = _CODEX_EVENTS[kind]
            break
    return meta['id'], state


def _index(stream, size):
    names = {}
    for line in _tail(stream, size):
        row = _json(line)
        if isinstance(row.get('id'), str) and isinstance(row.get('thread_name'), str):
            names[row['id']] = _title(row['thread_name'])
    return names


@lru_cache(maxsize=600)
def _parse(parser, path, size, mtime):
    # Only the parser's title or ID and state are retained in the cache.
    with path.open('rb') as stream:
        return parser(stream, size)


def _read(parser, path, stat):
    try:
        return _parse(parser, path, stat.st_size, stat.st_mtime_ns)
    except OSError:
        # Outside the cache, so a file that was locked for a moment is read again next time.
        return None


def _stat(path):
    try:
        if not path.is_symlink() and path.is_file():
            return path.stat()
    except OSError:
        pass
    return None


def _read_sessions(root, tool, now):
    if not root.exists():
        return 'none', []
    pattern = 'projects/*/*.jsonl' if tool == 'claude' else 'sessions/**/rollout-*.jsonl'
    recent = []
    scan_failed = False
    try:
        for path in root.glob(pattern):
            stat = _stat(path)
            # A busy session can write between taking the time and reading its file.
            if stat and now - _DAY <= stat.st_mtime <= now + _DAY:
                recent.append((path, stat))
    except OSError:
        scan_failed = True
    recent.sort(key=lambda entry: entry[1].st_mtime, reverse=True)
    names = {}
    if recent and tool == 'codex':
        index = root / 'session_index.jsonl'
        if stat := _stat(index):
            names = _read(_index, index, stat) or {}
    understood = False
    rows = []
    parser = _claude if tool == 'claude' else _codex
    for path, stat in recent[:200]:
        parsed = _read(parser, path, stat)
        understood |= parsed is not None
        if not parsed:
            continue
        title, state = parsed
        if tool == 'codex':
            title = names.get(title) or _UNTITLED
        if state == 'working' and now - stat.st_mtime >= _QUIET:
            state = 'quiet'
        rows.append({'tool': tool, 'title': title, 'state': state,
                     'last_active': stat.st_mtime, 'kind': 'session'})
    return ('ok' if understood else 'unreadable' if recent or scan_failed else 'none'), rows


def _bridge_rows(cfg, now):
    if cfg is None:
        return
    tools = ('claude', 'codex', 'gemini') if cfg.peer_enabled('gemini') else ('claude', 'codex')
    try:
        markers = list(Path(cfg.state('active')).iterdir())
    except OSError:
        return
    for marker in markers:
        try:
            status = _dict(registry.read_status(cfg, marker.name))
            tool, caller = status.get('peer'), status.get('caller')
            if (status.get('status') != 'running' or status.get('label') == 'review-desk'
                    or tool not in tools or caller not in tools or not registry._job_still_running(cfg, marker.name)):
                continue
            active = datetime.fromisoformat(status['updated_at']).timestamp()
        except (OSError, ValueError, TypeError, KeyError, RecursionError, BrokerError):
            continue
        yield {'tool': tool, 'title': f'Answering a question from {caller.title()}',
               'state': 'quiet' if now - active >= _QUIET else 'working',
               'last_active': active, 'kind': 'bridge'}


def sessions(home, now, bridge_state):
    home = Path(home)
    roots = {'claude': os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude',
             'codex': os.environ.get('CODEX_HOME') or home / '.codex'}
    tools, rows = {}, []
    for tool, root in roots.items():
        try:
            state, found = _read_sessions(Path(root), tool, now)
        except (OSError, ValueError):
            state, found = 'unreadable', []
        tools[tool] = {'state': state}
        rows.extend(found)
    rows.extend(_bridge_rows(bridge_state, now))
    rows.sort(key=lambda row: row['last_active'], reverse=True)
    return {'tools': tools, 'rows': rows}
