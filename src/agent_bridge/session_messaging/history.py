"""What a Claude wake is told about its session, taken from the staged transcript.

Nothing here opens a file. A wake reads only the folders the operator lists in
the configuration; see profile.shared_folders.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat

# Text the client marks as pasted or injected was not typed by the operator.
_EMBEDDED = re.compile(r'<(pasted_content|system-reminder)\b[^>]*>.*?</\1\s*>', re.DOTALL)
# Pasted text can hold its own closing marker, so where a paste ends is never
# certain. A turn with any marker in it carries no authority.
_MARKUP = re.compile(r'</?[A-Za-z]')


@dataclass(frozen=True)
class History:
    turns: tuple          # text the operator typed; the only part with authority
    conversation: tuple   # typed and assistant text only


def _human(record):
    source, origin, turn = (record.get(key) for key in ('promptSource', 'origin', 'turnOrigin'))
    if source not in (None, 'typed') or turn not in (None, 'human'):
        return False
    if origin is not None and not (isinstance(origin, dict) and origin.get('kind') == 'human'):
        return False
    return source == 'typed' or origin is not None


def _text(content):
    """The text of a turn and whether it held anything else; None if malformed."""
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list) or not all(
            isinstance(block, dict) and isinstance(block.get('type'), str) for block in content):
        return None
    texts = [block.get('text') for block in content if block['type'] == 'text']
    if not all(isinstance(text, str) for text in texts):
        return None
    return '\n'.join(texts), len(texts) != len(content)


def _unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError('Duplicate JSON key')
    return record


def _records(raw):
    for line in raw.split(b'\n'):
        if not line.strip():
            continue
        try:
            record = json.loads(line, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            record = None
        yield record if isinstance(record, dict) and isinstance(record.get('type', ''), str) else None


def read(raw):
    turns, conversation, damaged = [], [], False
    for record in _records(raw):
        if record is None:
            damaged = True
            continue
        if record.get('isSidechain') or record.get('isMeta') or record.get('isCompactSummary'):
            continue
        kind, message = record.get('type'), record.get('message')
        if kind == 'attachment':
            # A turn typed while the session was busy. It may narrow an
            # instruction, so the wake must see it, but it carries none here.
            queued = record.get('attachment')
            if not isinstance(queued, dict) or not isinstance(queued.get('type'), str):
                damaged = True
            elif queued['type'] == 'queued_command':
                parsed = _text(queued.get('prompt'))
                if parsed is None:
                    damaged = True
                    continue
                conversation.append({'role': 'user', 'verified': False, 'text': _EMBEDDED.sub('', parsed[0])})
            continue
        if kind not in ('assistant', 'user'):
            continue
        if not isinstance(message, dict) or message.get('role') != kind:
            damaged = True
            continue
        content = message.get('content')
        if kind == 'assistant' and isinstance(content, list):
            conversation.extend({'role': 'assistant', 'text': block['text']} for block in content
                                if isinstance(block, dict) and block.get('type') == 'text'
                                and isinstance(block.get('text'), str))
        elif kind == 'user' and not record.get('toolUseResult') and not record.get('sourceToolUseID'):
            parsed = _text(content)
            if parsed is None:
                damaged = True
                continue
            # Judged on the whole turn, before anything is taken out of it.
            whole, mixed = parsed
            verified = _human(record) and not mixed and not _MARKUP.search(whole)
            text = _EMBEDDED.sub('', whole).strip()
            if text and (not text.startswith('<') or text.startswith('<command-')):
                conversation.append({'role': 'user', 'verified': verified, 'text': text})
                if verified:
                    turns.append(text)
    if damaged:
        # A damaged line may have been a withdrawal, so no turn has authority.
        turns = []
        conversation = [{**entry, 'verified': False} if entry['role'] == 'user' else entry
                        for entry in conversation]
    return History(tuple(turns), tuple(conversation))


def live_transcript(home, cwd, session):
    """Where Claude keeps the session's own record."""
    folder = re.sub(r'[^A-Za-z0-9]', '-', os.fspath(cwd))
    return Path(home) / '.claude' / 'projects' / folder / f'{session}.jsonl'


def export_is_current(home, cwd, session, export, size):
    """Refuse an export made before the session's last write. Only the
    record's metadata is read, never its contents, so this cannot show that
    the bytes match: it guards against a stale export, not a wrong one. No
    file access depends on it."""
    try:
        live, copy = live_transcript(home, cwd, session).lstat(), os.lstat(export)
    except OSError:
        return False
    return (stat.S_ISREG(live.st_mode) and live.st_uid == os.geteuid() and live.st_size == copy.st_size == size
            and (os.path.samestat(live, copy)
                 or live.st_ctime <= getattr(copy, 'st_birthtime', copy.st_mtime)))
