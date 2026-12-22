"""What a Claude wake may take from its staged transcript.

Only turns the operator typed carry authority. Paths named in those turns are
the most the wake can open. Naming a path is necessary, not sufficient: the
model must still find an approval, and "never read x" also names x.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat

MAX_PATHS = 64
MAX_TOKENS = 20_000
MAX_TOKEN_LENGTH = 1024
# Text the client marks as pasted or injected was not typed by the operator.
_EMBEDDED = re.compile(r'<(pasted_content|system-reminder)\b[^>]*>.*?</\1\s*>', re.DOTALL)
_EMBEDDED_TAG = re.compile(r'</?(?:pasted_content|system-reminder)\b')
_SEPARATORS = re.compile(r'[\s"\'`]+')


@dataclass(frozen=True)
class ApprovedReads:
    turns: tuple          # operator text that may carry an approval
    paths: tuple          # real paths of files and directories they name
    conversation: tuple   # typed and assistant text only; grants nothing


def _human(record):
    source, origin, turn = (record.get(key) for key in ('promptSource', 'origin', 'turnOrigin'))
    if source not in (None, 'typed') or turn not in (None, 'human'):
        return False
    if origin is not None and not (isinstance(origin, dict) and origin.get('kind') == 'human'):
        return False
    return source == 'typed' or origin is not None


def _blocks(content):
    if isinstance(content, str):
        return [content]
    if isinstance(content, list) and all(
            isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str)
            for block in content):
        return [block['text'] for block in content]
    return None


def _records(raw):
    for line in raw.split(b'\n'):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            record = None
        yield record if isinstance(record, dict) else None


def _directory_or_file(token, project):
    """The real path a token names inside the project, or None."""
    directory = token.endswith('/')
    try:
        resolved = os.path.realpath(os.path.join(project, token))
        mode = os.stat(resolved).st_mode
    except (OSError, ValueError):
        return None
    # The project root is never approved, and an ordinary word such as "docs"
    # never opens a folder: a directory needs its trailing slash.
    if not resolved.startswith(project + os.sep) or any(c in resolved for c in '\\"\n\r\x00'):
        return None
    return resolved if (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)) else None


def _paths(turns, project):
    project = os.path.realpath(project)
    found, seen = [], 0
    # Newest first, so a bound only ever drops the oldest names.
    for turn in reversed(turns):
        for token in _SEPARATORS.split(turn):
            token = token.lstrip('([{<@').rstrip('.,;:!?)]}>')
            if not token or len(token) > MAX_TOKEN_LENGTH:
                continue
            seen += 1
            if seen > MAX_TOKENS or len(found) >= MAX_PATHS:
                return tuple(sorted(found))
            path = _directory_or_file(token, project)
            if path is not None and path not in found:
                found.append(path)
    return tuple(sorted(found))


def read(raw, project):
    turns, conversation, damaged = [], [], False
    for record in _records(raw):
        if record is None:
            damaged = True
            continue
        if record.get('isSidechain') or record.get('isMeta') or record.get('isCompactSummary'):
            continue
        kind, message = record.get('type'), record.get('message')
        if kind == 'attachment':
            # A turn typed while the session was busy. It may withdraw an
            # approval, so the wake must see it; it cannot grant one here.
            queued = record.get('attachment')
            if isinstance(queued, dict) and queued.get('type') == 'queued_command':
                for text in _blocks(queued.get('prompt')) or ():
                    conversation.append({'role': 'user', 'verified': False, 'text': _EMBEDDED.sub('', text)})
            continue
        if not isinstance(message, dict) or message.get('role') != kind:
            continue
        content = message.get('content')
        if kind == 'assistant' and isinstance(content, list):
            conversation.extend({'role': 'assistant', 'text': block['text']} for block in content
                                if isinstance(block, dict) and block.get('type') == 'text'
                                and isinstance(block.get('text'), str))
        elif kind == 'user' and not record.get('toolUseResult') and not record.get('sourceToolUseID'):
            blocks = _blocks(content)
            if blocks is None:
                continue  # tool results and images
            text = '\n'.join(block for block in blocks
                             if not block.lstrip().startswith('<') or block.lstrip().startswith('<command-'))
            text = _EMBEDDED.sub('', text).strip()
            verified = (_human(record) and not _EMBEDDED_TAG.search(text)
                        and not text.startswith('<'))
            if text:
                conversation.append({'role': 'user', 'verified': verified, 'text': text})
                if verified:
                    turns.append(text)
    if damaged:
        # A damaged line may have been a withdrawal, so nothing is approved.
        turns = []
        conversation = [{**entry, 'verified': False} if entry['role'] == 'user' else entry
                        for entry in conversation]
    return ApprovedReads(tuple(turns), _paths(turns, os.fspath(project)), tuple(conversation))


def live_transcript(home, cwd, session):
    """Where Claude keeps the session's own record."""
    folder = re.sub(r'[^A-Za-z0-9]', '-', os.fspath(cwd))
    return Path(home) / '.claude' / 'projects' / folder / f'{session}.jsonl'


def export_is_current(home, cwd, session, size):
    """An older export could hide a withdrawn approval. The live record only
    grows, so its size alone (never its contents) shows whether it moved on."""
    try:
        info = live_transcript(home, cwd, session).lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_size == size
