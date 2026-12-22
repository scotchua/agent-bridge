"""What a Claude wake may take from its staged transcript.

Only turns the operator typed carry authority. The wake can open a path only
when such a turn asks for a read and names it. A turn that restricts anything
opens nothing and withdraws every earlier path, because a program cannot tell
which one "not that file" means. The operator can simply name a path again.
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
# Pasted text can hold its own closing marker, so where a paste ends is never
# certain. A turn with any marker in it grants nothing.
_MARKUP = re.compile(r'</?[A-Za-z]')
_OUTPUT = ('<local-command-', '<bash-std', '<task-notification')
_READS = re.compile(r'\b(?:read(?:ing)?|open|review|check|use|summari[sz]e|look|inspect|search|compare|share|'
                    r'quote)\b', re.IGNORECASE)
# "Nothing else is approved" limits an approval without withdrawing it.
_HARMLESS = re.compile(r'\bnothing else\b', re.IGNORECASE)
_RESTRICTS = re.compile(
    r"n['’]t\b|\b(?:(?:do|does|did|ca|wo|is|are|was|should|must|would|could)nt|no|not|none|never|nothing|"
    r'cannot|without|except\w*|exclud\w*|unless|but|only|skip\w*|avoid\w*|ignor\w*|stop\w*|cancel\w*|'
    r'revok\w*|withdr\w*|rescind\w*|undo|interrupt\w*|off[- ]limits|instead|rather|forget|remov\w*|'
    r'anymore|longer|wrong|leave)\b|'
    # As words, not as part of a path such as /private/var or secret.txt.
    r'(?<![\w/.-])(?:private|confidential|secret|sensitive)(?![/-]|[.]?\w)', re.IGNORECASE)
_SEPARATORS = re.compile(r'[\s"\'`]+')


@dataclass(frozen=True)
class ApprovedReads:
    turns: tuple          # operator text that may carry an approval
    paths: tuple          # real paths they open; a directory ends with "/"
    conversation: tuple   # typed and assistant text only; grants nothing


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


def _restricts(text):
    return not text.lstrip().startswith(_OUTPUT) and bool(_RESTRICTS.search(_HARMLESS.sub('', text)))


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
    if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        return None
    # The slash keeps what was approved: the profile and the hook never treat
    # a file that later becomes a folder as an approved folder.
    return resolved + '/' if directory else resolved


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
    turns, grants, conversation, damaged = [], [], [], False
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
            if not isinstance(queued, dict):
                damaged = True
            elif queued.get('type') == 'queued_command':
                parsed = _text(queued.get('prompt'))
                if parsed is None:
                    damaged = True
                    continue
                if _restricts(parsed[0]):
                    grants = []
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
            if _restricts(whole):
                grants = []
            elif verified and _READS.search(whole):
                grants.append(whole)
            text = _EMBEDDED.sub('', whole).strip()
            if text and (not text.startswith('<') or text.startswith('<command-')):
                conversation.append({'role': 'user', 'verified': verified, 'text': text})
                if verified:
                    turns.append(text)
    if damaged:
        # A damaged line may have been a withdrawal, so nothing is approved.
        turns, grants = [], []
        conversation = [{**entry, 'verified': False} if entry['role'] == 'user' else entry
                        for entry in conversation]
    return ApprovedReads(tuple(turns), _paths(grants, os.fspath(project)), tuple(conversation))


def live_transcript(home, cwd, session):
    """Where Claude keeps the session's own record."""
    folder = re.sub(r'[^A-Za-z0-9]', '-', os.fspath(cwd))
    return Path(home) / '.claude' / 'projects' / folder / f'{session}.jsonl'


def export_is_current(home, cwd, session, export, size):
    """An older export could hide a withdrawn approval. The kernel updates the
    live record's change time on every write, even one that keeps its size, so
    the export must have been created after the last one. Only the record's
    metadata is read, never its contents."""
    try:
        live, copy = live_transcript(home, cwd, session).lstat(), os.lstat(export)
    except OSError:
        return False
    return (stat.S_ISREG(live.st_mode) and live.st_uid == os.geteuid() and live.st_size == copy.st_size == size
            and (os.path.samestat(live, copy)
                 or live.st_ctime <= getattr(copy, 'st_birthtime', copy.st_mtime)))
