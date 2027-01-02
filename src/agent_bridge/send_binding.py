"""Binds each client-derived cloud send to its exact bytes before it leaves.

Every client-derived payload bound for a cloud provider, on the "peer"
(consultation) route or the "execution" route, passes through here
immediately before the process that carries it to the provider starts. The
same rules apply whichever teammate (Claude or Codex) is on the other end.

    binding = bind(body, route="peer", provider="codex",
                   classification="client_derived", log_path=...)
    release(binding, body, route="peer", provider="codex")
    ...hand exactly ``body`` to the provider...

``bind`` builds an immutable record of the outbound body: its SHA-256 and
length, the route and provider, the classification, the identifier classes
found in it, the operator settings revision, any identifier exception that
covers it, and an expiry. It refuses when:

* the operator settings do not enable this route for client-derived content;
* the body holds an SSN, EIN, account or card number, email address or
  phone number, unless the operator granted an exception for this exact payload.

A clean payload on an enabled route binds automatically (D1). The decision is
logged with the hash, length, route and identifier CLASSES, never the content
or any identifier value. Raw previews are not persisted.

``bind`` also issues a single-use capability: an HMAC over the whole record
under a key that lives only in this process. ``release`` checks the
capability, the expiry, the exact body hash, the destination and the current
settings revision, then spends the capability. A second release, a changed
byte, a different destination or a settings change in between all refuse.

Identifier exceptions (D3) cover one payload only. Each is a JSON file the operator
writes under ``<state home>/identifier-exceptions/<id>.json``:

    {"exception_id": "...", "approval_ref": "...", "body_sha256": "...",
     "route": "peer", "provider": "codex", "classes": ["email"],
     "expires_at": 1790000000}

It must be trusted the same way as the operator settings file, must name this
exact body hash and destination, must cover every class found, and is spent
on first use. Nothing in this module writes one.

A code review draws a new random delimiter on every run, so its bytes never
repeat. Its exception names ``review_digest`` instead: the same hash for the
same brief, commits and reviewer, and a different one for any other change.
``agent-bridge-admin approve-review`` writes it, the review lane finds it by
that hash, and ``release`` spends it, so a run that stops before sending does
not use it up.

Detection cannot prove a payload is clean. It errs toward finding too much:
a nine-digit run counts as a possible SSN. Other classifications (public,
synthetic, internal) are outside this gate and pass unchanged; their own
refusals live in the broker and the execution lanes.
"""

from __future__ import annotations

import ast
import contextlib
import datetime
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from typing import Callable, Mapping

from . import operator_settings, store
from .config import ANSWER_ONLY_PEERS, CALLER_PEERS
from .platform import platform

SCHEMA_VERSION = 1
DEFAULT_TTL_SECONDS = 300
CLIENT_DERIVED = frozenset({"client_derived", "client-derived"})

PROVIDERS = frozenset(CALLER_PEERS)
PEER_PROVIDERS = PROVIDERS.union(ANSWER_ONLY_PEERS)
EXCEPTIONS_DIR = "identifier-exceptions"

# Fixed refusal reasons, safe to log.
REFUSED_ROUTE_DISABLED = "route_not_enabled"
REFUSED_SETTINGS = "settings_fail_closed"
REFUSED_IDENTIFIERS = "identifiers_need_exception"
REFUSED_EXCEPTION = "exception_invalid"
REFUSED_DESTINATION = "destination_invalid"
REFUSED_CAPABILITY = "capability_invalid"
REFUSED_REPLAY = "capability_spent"
REFUSED_EXPIRED = "binding_expired"
REFUSED_BODY = "body_changed"
REFUSED_POLICY = "policy_changed"
REFUSED_LOG = "log_untrusted"
REFUSED_REVIEW_CHECK = "review_check_failed"
REFUSAL_REASONS = frozenset({
    REFUSED_ROUTE_DISABLED, REFUSED_SETTINGS, REFUSED_IDENTIFIERS, REFUSED_EXCEPTION,
    REFUSED_DESTINATION, REFUSED_CAPABILITY, REFUSED_REPLAY, REFUSED_EXPIRED,
    REFUSED_BODY, REFUSED_POLICY, REFUSED_LOG, REFUSED_REVIEW_CHECK,
})


class SendRefused(Exception):
    """The send must not happen. ``reason`` is one of the fixed strings above."""

    def __init__(self, reason: str, classes: tuple[str, ...] = ()):
        super().__init__(reason)
        self.reason = reason
        self.classes = classes
        self.locations: list[dict] = []
        self.review_sha256: str | None = None


# ------------------------------------------------------------------ detection
_SEP = r"[ .-]?"
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    # Any separator, or none: 123-45-6789, 123 45 6789, 123.45.6789, 123456789.
    ("ssn", re.compile(r"(?<!\d)\d{3}" + _SEP + r"\d{2}" + _SEP + r"\d{4}(?!\d)")),
    ("ein", re.compile(r"(?<!\d)\d{2}" + _SEP + r"\d{7}(?!\d)")),
    ("phone", re.compile(
        r"(?<![\w-])(?:\+\d{1,3}" + _SEP + r")?(?:\(\d{3}\)\s?|\d{3}" + _SEP + r")\d{3}"
        + _SEP + r"\d{4}(?![\w-])"
        r"|(?<![\w-])\+\d(?:" + _SEP + r"\d){6,13}(?![\w-])")),
    ("account", re.compile(r"(?<!\d)(?:\d[ -]?){7,18}\d(?!\d)")),
)

# A real calendar date (2026-10-27) is not an account number unless a label
# near it says it is: "Account number: 2026-10-27" still fails closed (F9).
_ISO_DATE = re.compile(r"(19|20)\d\d-(\d\d)-(\d\d)")
# Whole words only, so "postcard" or "accounting" alone do not block a date.
# CamelCase is split first ("CardNumber" reads as "Card Number"), and run-on
# compounds such as "accountno" are listed outright.
_ACCOUNT_LABEL = re.compile(
    r"(?i)\b(?:acc(?:oun)?t?s?|accts?|cards?|pan|routing|iban|numbers?|nbr|num|no)\b"
    r"|\b(?:acc(?:oun)?t?|acct|card|iban|routing)(?:no|nbr|num|number)s?\b"
    r"|(?<!\w)a[/.]c\b|#")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")


def _labelled(window: str) -> bool:
    return _ACCOUNT_LABEL.search(_CAMEL.sub(" ", window)) is not None
_LABEL_WINDOW = 40


def _is_plain_date(text: str, match: re.Match[str]) -> bool:
    if not _ISO_DATE.fullmatch(match.group()):
        return False
    try:
        datetime.date.fromisoformat(match.group())
    except ValueError:
        return False
    return not _labelled(text[max(0, match.start() - _LABEL_WINDOW):match.start()])


def _found(name: str, pattern: re.Pattern[str], text: str) -> bool:
    if name != "account":
        return pattern.search(text) is not None
    return any(not _is_plain_date(text, m) for m in pattern.finditer(text))


def identifier_classes(text: str) -> tuple[str, ...]:
    """The identifier classes found in ``text``, sorted. Never the values."""
    return tuple(sorted(name for name, pattern in _PATTERNS if _found(name, pattern, text)))


def identifier_note(text: str, limit: int = 5) -> str:
    """Which classes ``text`` holds and on which lines, without the values."""
    notes = []
    for name, pattern in _PATTERNS:
        if not _found(name, pattern, text):
            continue
        lines = sorted({len(re.findall(r"\r\n|\r|\n", text[:match.start()])) + 1 for match in pattern.finditer(text)
                        if name != "account" or not _is_plain_date(text, match)})
        shown = ", ".join(map(str, lines[:limit])) + (" and more" if len(lines) > limit else "")
        notes.append(f"{name} on line {shown}" if len(lines) == 1 else f"{name} on lines {shown}")
    return "; ".join(sorted(notes))


# Review scans the decoded user turn and locates the diff using its outer
# framing. NUL masks preserve offsets and cannot bridge identifier patterns.
_REVIEW_TOKEN = re.compile(
    r"(?<![^\W_])(?:[a-fA-F0-9]{128}|[a-fA-F0-9]{96}|[a-fA-F0-9]{64}"
    r"|[a-fA-F0-9]{56}|[a-fA-F0-9]{40}|[a-fA-F0-9]{32}"
    r"|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})(?![^\W_])"
)
_DIFF_END = re.compile(r"\n</(UNTRUSTED_DIFF_[a-f0-9]{32})>\n\Z")
_FILE_HEADER = re.compile(r'diff --git (?:"a/.+"|a/.+) (?:"b/.+"|b/.+)')
_INDEX = re.compile(r"index ([a-f0-9]{4,64})\.\.([a-f0-9]{4,64})(?: [0-7]{6})?")
_HUNK = re.compile(r"@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@.*")
# The usual account pattern stops at nineteen digits.
_REVIEW_PATTERNS = (*_PATTERNS, ("account", re.compile(r"\d{20,}")))
IDENTIFIER_CLASSES = frozenset(name for name, _ in _PATTERNS)
_REVIEW_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2} (?:[01][0-9]|2[0-3]):[0-5][0-9]"
    r"(?::[0-5][0-9])?(?:[.,][0-9]+)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?"
    r"(?![\w:+-]|[.,]\d)"
)
# Joined names are split into words first, so "bank_acct", "GLAccount" and
# "account1" are labels too. A few run-on compounds have no visible join.
_JOINED = re.compile(
    r"_+|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])")
_RUN_ON_LABEL = re.compile(r"(?i)account(?!ing|ab|ed)|acct|(?:credit|debit)card")


def _review_labelled(window: str) -> bool:
    return _labelled(_JOINED.sub(" ", window)) or _RUN_ON_LABEL.search(window) is not None


def _is_review_timestamp(text: str, match: re.Match[str], side_windows: list[str]) -> bool:
    """``side_windows`` is the text before the match on each side of the diff holding it.

    Outside a hunk there are no sides, and the text itself is read.
    """
    start = match.start()
    timestamp = _REVIEW_TIMESTAMP.match(text, start)
    if timestamp is None or match.end() > timestamp.end():
        return False
    try:
        datetime.date.fromisoformat(text[start:start + 10])
    except ValueError:
        return False
    windows = side_windows or [text[max(0, start - _LABEL_WINDOW):start]]
    return not any(map(_review_labelled, windows))


# Runs of digits in code that cannot be an account number. Each shape is matched
# whole, so a longer run that only contains one of these is still refused.
_COLOR = re.compile(
    r"(?<![\w-])rgba?\((?:25[0-5]|2[0-4]\d|1?\d?\d)(?: (?:25[0-5]|2[0-4]\d|1?\d?\d)){2}"
    r"(?: / (?:0|1|[01]?\.\d{1,3}|\d{1,3}%))?\)")
_SMALL = r"(?:0|[1-9]\d{0,2})"
_UNLABELLED_SHAPES = (
    # A percentage with a long fraction: 1.005000000001%
    re.compile(r"(?<![\w.,-])\d{1,3}\.\d{1,15}%"),
    # PDF drawing: a painted rectangle, or a placed image. An image's name is
    # free text, so only the numbers before it count.
    re.compile(rf"(?<![\w.-])(?<!\d[ -]){_SMALL}(?: {_SMALL}){{3}} re (?:f\*?|F|S|s|B\*?|b\*?|W\*? n|n)(?![\w*])"),
    re.compile(rf"(?<![\w.-])(?<!\d[ -])({_SMALL}(?: {_SMALL}){{5}}) cm /\w{{1,64}} Do(?!\w)"),
)
# Every shape above starts and ends within this many characters of its digits, so
# a long line is not read again for each number in it.
_SHAPE_REACH = 128
# The .test ending is reserved (RFC 6761), so no real mailbox can use it.
_TEST_ADDRESS = re.compile(r"(?i)[a-z0-9._-]{1,64}@(?:[a-z0-9-]+\.)+test")


def _is_harmless_number(line: str, start: int, end: int, label_windows: list[str]) -> bool:
    """Whether the digits at ``start:end`` of ``line`` are wholly inside one of the shapes above.

    ``label_windows`` is the text before the digits, on each side of a diff.
    """
    def inside(pattern: re.Pattern[str]) -> bool:
        near = pattern.finditer(line, max(0, start - _SHAPE_REACH), end + _SHAPE_REACH)
        return any(m.start(m.lastindex or 0) <= start and end <= m.end(m.lastindex or 0) for m in near)

    return inside(_COLOR) or (any(map(inside, _UNLABELLED_SHAPES))
                              and not any(map(_review_labelled, label_windows)))


def _is_test_address(text: str, match: re.Match[str]) -> bool:
    # An address can carry a real one: jane=example.com@example.test, or
    # "jane@example.test"@example.com, whose real part has no name of its own.
    return (_TEST_ADDRESS.fullmatch(match.group()) is not None
            and text[max(0, match.start() - 1):match.start()] not in ("=", "!", "/")
            and re.match(r"[\w-]|\.\w|\S?@", text[match.end():match.end() + 2]) is None)


def safe_review_path(path: str) -> str:
    """Keep identifiers in a filename out of refusal diagnostics."""
    try:
        if not any(_found(name, pattern, path) for name, pattern in _REVIEW_PATTERNS):
            return path
    except Exception:
        pass
    return "<redacted path>"


def _diff_path(value: str) -> str:
    # Git terminates unquoted paths containing spaces with a tab.
    value = value.removesuffix("\t")
    if value.startswith('"'):
        value = ast.literal_eval("b" + value).decode("utf-8", "replace")
    return value[2:] if value.startswith(("a/", "b/")) else value


def _review_diff_lines(diff: str):
    header = False
    old_path = new_path = None
    old = new = old_left = new_left = 0
    for number, line in enumerate(diff.split("\n"), 1):
        if old_left or new_left:
            marker, line = line[:1], line[1:]
            if marker == "\\" and line == " No newline at end of file":
                yield marker + line, "<diff>", number, "note"
                continue
            if marker not in ("-", "+", " "):
                raise ValueError("invalid review hunk")
            if marker == "-":
                yield line, old_path or "<diff>", old, "base"
            else:
                yield line, new_path or "<diff>", new, "head" if marker == "+" else "context"
            if marker != "+":
                old += 1
                old_left -= 1
            if marker != "-":
                new += 1
                new_left -= 1
            if min(old_left, new_left) < 0:
                raise ValueError("invalid review hunk length")
            continue
        if line.startswith("diff --git "):
            header = _FILE_HEADER.fullmatch(line) is not None
            old_path = new_path = None
        elif header and line.startswith("--- "):
            old_path = _diff_path(line[4:])
        elif header and line.startswith("+++ "):
            new_path = _diff_path(line[4:])
        elif header and old_path is None and new_path is None and (index := _INDEX.fullmatch(line)):
            masked_ids = "\0" * len(index[1]) + ".." + "\0" * len(index[2])
            line = line[:index.start(1)] + masked_ids + line[index.end(2):]
        elif hunk := _HUNK.fullmatch(line):
            old, old_left, new, new_left = (int(part or "1") for part in hunk.groups())
            header = False
        elif line == "GIT binary patch":
            raise ValueError("binary review payload")
        yield line, "<diff>", number, "diff"
    if old_left or new_left:
        raise ValueError("truncated review hunk")


def _brief_marker(delimiter: str) -> str:
    return f"<{delimiter}>. Only the coordinator chose it.\n\n<TRUSTED_BRIEF>\n"


def _review_frame(text: str) -> tuple[str, str, str, str, str]:
    """The delimiter, prompt, brief, the marker line after it, and the diff."""
    end = _DIFF_END.search(text)
    if end is None:
        raise ValueError("review delimiter missing")
    delimiter = end[1]
    brief_open = _brief_marker(delimiter)
    diff_open = f"\n</TRUSTED_BRIEF>\n\n<{delimiter}>\n"
    prompt, brief_marker, rest = text[:end.start()].partition(brief_open)
    brief, diff_marker, diff = rest.partition(diff_open)
    if not brief_marker or not diff_marker or diff_open in diff:
        raise ValueError("invalid review framing")
    return delimiter, prompt, brief, diff_marker, diff


def _review_lines(text: str):
    delimiter, prompt, brief, diff_marker, diff = _review_frame(text)
    brief_marker = _brief_marker(delimiter)
    for chunk, path, side in ((prompt + brief_marker[:-1], "<prompt>", "prompt"),
                              (brief, "<brief>", "brief"),
                              (diff_marker[1:-1], "<prompt>", "prompt")):
        for number, line in enumerate(chunk.split("\n"), 1):
            yield line, path, number, side
    yield from _review_diff_lines(diff)
    yield f"</{delimiter}>", "<prompt>", 1, "prompt"


# Context lines are on both sides and are reported at their new line number.
_REPORTED_SIDE = {"context": "head", "note": "diff"}
# The running texts a hunk line belongs to: its side's, and both sides as shown.
_LINE_TAILS = {"base": ("base", "both"), "head": ("head", "both"), "context": ("base", "head", "both")}


def _review_text(data: bytes, provider: str) -> str:
    text = data.decode("utf-8", "replace")
    if provider == "gemini":
        turn = json.loads(text)
        prompt = turn["message"]["content"]
        expected = {"event": "user", "message": {"role": "user", "content": prompt}}
        if not isinstance(prompt, str) or data != (json.dumps(expected) + "\n").encode("utf-8"):
            raise ValueError("invalid review turn")
        text = prompt
    return text


def review_digest(data: bytes, provider: str) -> str:
    """A hash of everything this review sends except its random delimiter.

    Only the framing may hold the delimiter, so the three parts around it are
    the whole review. ValueError means this review cannot be approved: text that
    did not decode cleanly may hide a value nobody was shown.
    """
    text = _review_text(data, provider)
    if "\ufffd" in text:
        raise ValueError("ambiguous review encoding")
    delimiter, prompt, brief, _, diff = _review_frame(text)
    parts = (prompt, brief, diff)
    if any(delimiter in part for part in parts):
        raise ValueError("review delimiter repeated")
    hashes = b"".join(hashlib.sha256(part.encode("utf-8")).digest() for part in parts)
    return hashlib.sha256(b"review\0" + provider.encode("ascii") + b"\0" + hashes).hexdigest()


def _review_identifiers(
    data: bytes, provider: str, *, on_match: Callable[[str, str, str, int, int], None] | None = None,
) -> tuple[tuple[str, ...], list[dict]]:
    text = _review_text(data, provider)
    classes = set()
    lines, origins, starts, before = [], [], [], []
    # The end of each running text so far in this hunk. In the diff itself, lines
    # from the other side can separate a label from its value.
    tails = {"base": "", "head": "", "both": ""}
    offset = 0
    for line, path, number, side in _review_lines(text):
        starts.append(offset)
        origins.append((path, number, _REPORTED_SIDE.get(side, side)))
        sides = _LINE_TAILS.get(side, ())
        before.append([tails[name] for name in sides])
        for name in sides:
            tails[name] = (tails[name] + line[-_LABEL_WINDOW:] + "\n")[-_LABEL_WINDOW:]
        if not sides and side != "note":
            # A hunk header can end with the line its text sits under.
            heading = line.split("@@", 2)[2] if side == "diff" and _HUNK.fullmatch(line) else ""
            tails = dict.fromkeys(tails, heading[-_LABEL_WINDOW:] + "\n" if heading else "")
        lines.append(line)
        offset += len(line) + 1
    unmasked = "\n".join(lines)
    scan = _REVIEW_TOKEN.sub(
        lambda m: "\0" * len(m[0]) if any(c in "abcdefABCDEF" for c in m[0]) else m[0],
        unmasked,
    )
    locations = []
    seen = set()
    for name, pattern in _REVIEW_PATTERNS:
        # A digest can be a constituent of an address, where it must not
        # hide the surrounding address.
        for match in pattern.finditer(unmasked if name == "email" else scan):
            line_index = bisect_right(starts, match.start()) - 1
            if name == "account":
                prefix = unmasked[max(starts[line_index], match.start() - _LABEL_WINDOW):match.start()]
                side_windows = [(tail + prefix)[-_LABEL_WINDOW:] for tail in before[line_index]]
                if _is_plain_date(scan, match) or _is_review_timestamp(unmasked, match, side_windows):
                    continue
                line_start = starts[line_index]
                label_windows = side_windows or [unmasked[max(0, match.start() - _LABEL_WINDOW):match.start()]]
                if _is_harmless_number(lines[line_index], match.start() - line_start,
                                       match.end() - line_start, label_windows):
                    continue
            elif name == "email" and _is_test_address(unmasked, match):
                continue
            classes.add(name)
            if on_match is None and len(locations) >= 20:
                continue
            path, number, side = origins[line_index]
            if on_match is not None:
                on_match(name, path, unmasked, match.start(), match.end())
            if len(locations) < 20:
                key = (path, number, side, name)
                if key not in seen:
                    seen.add(key)
                    locations.append({"path": safe_review_path(path), "line": number,
                                      "side": side, "class": name})
    if not classes:
        if provider == "codex":
            # Codex's stdin adapter requires strict UTF-8.
            data.decode("utf-8")
        elif "\ufffd" in text:
            # Gemini transports replacement characters. A damaged value can
            # straddle one, so the absence of a match cannot clear this turn.
            raise ValueError("ambiguous review encoding")
    return tuple(sorted(classes)), locations


# -------------------------------------------------------------------- binding
@dataclass(frozen=True)
class Binding:
    schema_version: int
    record_id: str
    body_sha256: str
    body_length: int
    route: str
    provider: str
    classification: str
    identifier_classes: tuple[str, ...]
    policy_revision: str
    exception_id: str | None
    approval_ref: str | None
    created_at: float
    expires_at: float
    capability: str = field(repr=False, compare=False)

    def record(self) -> dict:
        """The signed record: everything except the capability."""
        value = asdict(self)
        value.pop("capability")
        value["identifier_classes"] = list(self.identifier_classes)
        return value

    def log_entry(self) -> dict:
        """The record as logged: the approval reference only as a hash."""
        value = self.record()
        ref = value.pop("approval_ref")
        value["approval_ref_sha256"] = (hashlib.sha256(ref.encode("utf-8")).hexdigest()
                                        if ref else None)
        return value


_KEY = secrets.token_bytes(32)
_SPENT: set[str] = set()
# Bindings whose exception release() spends, at the send itself.
_SPEND_AT_RELEASE: set[str] = set()
_LOCK = threading.Lock()


def _digest(body: str | bytes) -> tuple[bytes, str]:
    data = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    return data, hashlib.sha256(data).hexdigest()


def _sign(record: Mapping) -> str:
    message = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(_KEY, message, hashlib.sha256).hexdigest()


def _policy(home, environ, legacy) -> tuple[frozenset[str], str, bool]:
    """Enabled routes, the settings revision, and whether the read failed closed.

    The revision covers the file's exact text and the routes it resolved to,
    so a change to either (including the legacy values the caller holds when
    the file is absent) refuses a release bound under the old policy.
    """
    setting = operator_settings.resolve(home, environ, legacy=legacy)
    text = operator_settings.read_text(home, environ)
    material = json.dumps([text, sorted(setting.routes), setting.source])
    revision = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return setting.routes, revision, setting.fail_closed


def _check_destination(route: str, provider: str) -> None:
    if (route not in operator_settings.ROUTES
            or provider not in (PEER_PROVIDERS if route == "peer" else PROVIDERS)):
        raise SendRefused(REFUSED_DESTINATION)


def _owned(st: os.stat_result, mask: int) -> bool:
    getuid = getattr(os, "getuid", None)
    return (getuid is None or st.st_uid == getuid()) and not st.st_mode & mask


_UNSEALED_LOG_KEYS = frozenset({
    "event", "logged_at", "reason", "body_sha256", "body_length", "route",
    "provider", "classification", "identifier_classes", "schema_version",
    "record_id", "policy_revision", "exception_id", "approval_ref",
    "approval_ref_sha256", "created_at", "expires_at",
})
_SEALED_LINE = re.compile(rb'(\{.+), "log_sha256": "([0-9a-f]{64})"\}\Z')


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate key")
        obj[key] = value
    return obj


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _log_intact(fd: int, size: int):
    """Verify the send log and return its running SHA-256, or None if damaged.

    Every line must be one UTF-8 JSON object with unique keys. Sealed lines end
    with ``log_sha256``, the SHA-256 over all prior bytes of the log plus the
    line up to that field. Unsealed lines from older bridge versions (using
    only known pre-seal field names, or ``{}``) are still accepted and folded
    into the running hash so the next sealed record covers them.

    Limits: the hash is not keyed, so it does not stop a process running as the
    same user that rewrites the log and recomputes the hashes. Emptying or
    deleting the log, or cutting whole records off the end, is not detected.
    Everything after the last remaining sealed record is also unprotected (the
    cost of accepting lines from older versions): stripping the seal from the
    last record and editing it, replacing it with ``{}``, or appending a forged
    unsealed line are all accepted without recomputing a hash, and the next
    append seals the altered history.
    """
    if size < 0:
        return None
    running = hashlib.sha256()
    if size == 0:
        return running
    os.lseek(fd, 0, os.SEEK_SET)
    chunks, remaining = [], size
    while remaining:
        chunk = os.read(fd, min(remaining, 1 << 16))
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    raw = b"".join(chunks)
    if not raw.endswith(b"\n"):
        return None
    for line in raw[:-1].split(b"\n"):
        try:
            obj = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        if not isinstance(obj, dict):
            return None
        sealed = _SEALED_LINE.fullmatch(line)
        if sealed is not None:
            check = running.copy()
            check.update(sealed.group(1))
            if not hmac.compare_digest(check.hexdigest().encode("ascii"), sealed.group(2)):
                return None
        elif not obj.keys() <= _UNSEALED_LOG_KEYS:
            return None
        running.update(line)
        running.update(b"\n")
    return running


def _log(log_path: str | None, event: str, entry: Mapping) -> None:
    """Append one decision. A log that cannot be trusted refuses the send."""
    if not log_path:
        return
    if "log_sha256" in entry:
        raise SendRefused(REFUSED_LOG)
    try:
        prefix = json.dumps({"event": event, "logged_at": time.time(), **entry},
                            sort_keys=True, allow_nan=False)[:-1].encode("utf-8")
    except ValueError:
        raise SendRefused(REFUSED_LOG) from None
    try:
        parent = os.stat(os.path.dirname(os.path.abspath(log_path)))
        fd = os.open(log_path, os.O_RDWR | os.O_CREAT | os.O_APPEND
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    except OSError:
        raise SendRefused(REFUSED_LOG) from None
    windows = os.name == "nt"
    try:
        st = os.fstat(fd)
        # Windows has no mode bits, so there the access list is read instead.
        private = (operator_settings.owner_only_on_windows(log_path, fd) if windows
                   else _owned(st, 0o077) and _owned(parent, 0o022))
        if not stat.S_ISREG(st.st_mode) or not stat.S_ISDIR(parent.st_mode) or not private:
            raise SendRefused(REFUSED_LOG)
        # One writer at a time, and only onto an intact log (F11): a fragment
        # left by a failed append is cut back, and a damaged or edited record
        # refuses every later send until the original bytes are restored or the
        # log is moved aside. Each new line ends with an unkeyed running
        # SHA-256 over prior bytes and the line so far; see _log_intact for the
        # limits of this check.
        # A Windows lock writes a byte into an empty file, so it gets its own.
        with (store.file_lock(log_path + ".lock") if windows
              else platform.lock_exclusive(fd, log_path, 10.0)):
            start = os.fstat(fd).st_size
            if start:
                running = _log_intact(fd, start)
                if running is None:
                    raise SendRefused(REFUSED_LOG)
            else:
                running = hashlib.sha256()
            running.update(prefix)
            line = prefix + f', "log_sha256": "{running.hexdigest()}"}}\n'.encode("ascii")
            data = memoryview(line)
            try:
                while data:
                    written = os.write(fd, data)
                    if written <= 0:
                        raise SendRefused(REFUSED_LOG)
                    data = data[written:]
            except BaseException:
                with contextlib.suppress(OSError):
                    os.ftruncate(fd, start)
                raise
    except OSError:
        raise SendRefused(REFUSED_LOG) from None
    finally:
        os.close(fd)


EXCEPTION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def valid_exception_id(value) -> bool:
    """True for an id the exception store can name; callers check at intake."""
    return isinstance(value, str) and EXCEPTION_ID.fullmatch(value) is not None


def _exception_path(exception_id: str, home, environ) -> str:
    if not valid_exception_id(exception_id):
        raise SendRefused(REFUSED_EXCEPTION)
    return os.path.join(operator_settings.state_home(home, environ), EXCEPTIONS_DIR,
                        exception_id + ".json")


def _load_exception(exception_id: str, *, body_sha256: str, route: str, provider: str,
                    classes: tuple[str, ...], now: float, home, environ) -> dict:
    try:
        text = operator_settings._read_trusted(_exception_path(exception_id, home, environ))
    except operator_settings._Refused:
        text = None
    try:
        document = json.loads(text) if text else None
    except ValueError:
        document = None
    if (not isinstance(document, dict)
            or document.get("exception_id") != exception_id
            or not isinstance(document.get("approval_ref"), str) or not document["approval_ref"]
            or document.get("body_sha256") != body_sha256
            or document.get("route") != route
            or document.get("provider") != provider
            or not isinstance(document.get("classes"), list)
            or not all(isinstance(name, str) for name in document["classes"])
            or not set(classes) <= set(document["classes"])
            or type(document.get("expires_at")) not in (int, float)
            or not math.isfinite(document["expires_at"])
            or document["expires_at"] <= now):
        raise SendRefused(REFUSED_EXCEPTION, classes)
    return document


_REVIEW_EXCEPTION = re.compile(r"review-[0-9a-f]{40}-[0-9a-f]{12}")


def review_exception_prefix(review_sha256: str) -> str:
    return f"review-{review_sha256[:40]}-"


def new_review_exception_id(review_sha256: str) -> str:
    return review_exception_prefix(review_sha256) + secrets.token_hex(6)


def _find_review_exception(review_sha256: str, *, route: str, provider: str,
                           classes: tuple[str, ...], now: float, home, environ):
    """The first unspent exception for exactly this review, or None."""
    folder = os.path.join(operator_settings.state_home(home, environ), EXCEPTIONS_DIR)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    for name in names:
        exception_id, extension = os.path.splitext(name)
        if (extension != ".json" or not _REVIEW_EXCEPTION.fullmatch(exception_id)
                or not exception_id.startswith(review_exception_prefix(review_sha256))
                or os.path.lexists(os.path.join(folder, "spent", exception_id))):
            continue
        with contextlib.suppress(SendRefused):
            return exception_id, _load_exception(
                exception_id, body_sha256=review_sha256, route=route, provider=provider,
                classes=classes, now=now, home=home, environ=environ)
    return None


def _spend_exception(exception_id: str, classes: tuple[str, ...], home, environ) -> None:
    """Spend an exception for good: a marker file that survives this process."""
    folder = os.path.join(operator_settings.state_home(home, environ), EXCEPTIONS_DIR, "spent")
    try:
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or not _owned(st, 0o022):
            raise SendRefused(REFUSED_EXCEPTION, classes)
        fd = os.open(os.path.join(folder, exception_id),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600)
        os.close(fd)
    except OSError:
        raise SendRefused(REFUSED_EXCEPTION, classes) from None


def bind(body: str | bytes, *, route: str, provider: str, classification: str,
         exception_id: str | None = None, log_path: str | None = None,
         ttl_seconds: float = DEFAULT_TTL_SECONDS, now: float | None = None,
         home=None, environ: Mapping[str, str] | None = None,
         legacy=None, content: str | None = None) -> Binding | None:
    """Bind a client-derived cloud send, or refuse it. None outside this gate."""
    if classification.strip().lower() not in CLIENT_DERIVED:
        return None
    _check_destination(route, provider)
    now = time.time() if now is None else now
    data, body_sha256 = _digest(body)
    base = {"body_sha256": body_sha256, "body_length": len(data),
            "route": route, "provider": provider}
    try:
        if (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float))
                or not math.isfinite(ttl_seconds) or ttl_seconds <= 0
                or not math.isfinite(now)):
            raise SendRefused(REFUSED_EXPIRED)
        routes, revision, fail_closed = _policy(home, environ, legacy)
        if fail_closed:
            raise SendRefused(REFUSED_SETTINGS)
        if route not in routes:
            raise SendRefused(REFUSED_ROUTE_DISABLED)
        locations = []
        if content == "review":
            try:
                if route != "execution" or provider not in {"codex", "gemini"}:
                    raise ValueError("unsupported review destination")
                classes, locations = _review_identifiers(data, provider)
            except Exception:
                raise SendRefused(REFUSED_REVIEW_CHECK) from None
        else:
            classes = identifier_classes(data.decode("utf-8", errors="replace"))
        exception = None
        spend_now = True
        if classes and content == "review" and exception_id is None:
            try:
                review_sha256 = review_digest(data, provider)
            except ValueError:
                review_sha256 = found = None
            else:
                found = _find_review_exception(review_sha256, route=route, provider=provider,
                                               classes=classes, now=now, home=home, environ=environ)
            if found is None:
                refusal = SendRefused(REFUSED_IDENTIFIERS, classes)
                refusal.locations = locations
                refusal.review_sha256 = review_sha256
                raise refusal
            exception_id, exception = found
            spend_now = False  # release() spends it, at the send itself.
        elif classes:
            if exception_id is None:
                raise SendRefused(REFUSED_IDENTIFIERS, classes)
            exception = _load_exception(exception_id, body_sha256=body_sha256, route=route,
                                        provider=provider, classes=classes, now=now,
                                        home=home, environ=environ)
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_id": secrets.token_hex(16),
            "body_sha256": body_sha256,
            "body_length": len(data),
            "route": route,
            "provider": provider,
            "classification": "client_derived",
            "identifier_classes": classes,
            "policy_revision": revision,
            "exception_id": exception_id if exception else None,
            "approval_ref": exception["approval_ref"] if exception else None,
            "created_at": now,
            # Never outlive the exception that allowed it.
            "expires_at": (min(now + ttl_seconds, exception["expires_at"]) if exception
                           else now + ttl_seconds),
        }
        if exception is not None and spend_now:
            # D3: one payload only. Spend the exception before anything is sent,
            # durably, so a restart or another process cannot spend it again.
            _spend_exception(exception_id, classes, home, environ)
        binding = Binding(**record, capability=_sign({**record,
                                                      "identifier_classes": list(classes)}))
        if exception is not None and not spend_now:
            with _LOCK:
                _SPEND_AT_RELEASE.add(binding.record_id)
    except SendRefused as exc:
        _log(log_path, "refused", {**base, "reason": exc.reason,
                                    "identifier_classes": list(exc.classes)})
        raise
    _log(log_path, "bound", binding.log_entry())
    return binding


def _spend(token: str, reason: str, classes: tuple[str, ...] = ()) -> None:
    with _LOCK:
        if token in _SPENT:
            raise SendRefused(reason, classes)
        _SPENT.add(token)


def release(binding: Binding | None, body: str | bytes, *, route: str, provider: str,
            classification: str, log_path: str | None = None, now: float | None = None,
            home=None, environ: Mapping[str, str] | None = None,
         legacy=None) -> None:
    """Check and spend the capability immediately before ``body`` is sent."""
    client_derived = classification.strip().lower() in CLIENT_DERIVED
    if binding is None and not client_derived:
        return
    data, body_sha256 = _digest(body)
    base = {"body_sha256": body_sha256, "route": route, "provider": provider}
    try:
        # A binding offered under another classification is a relabel, not a pass.
        if not client_derived or not isinstance(binding, Binding):
            raise SendRefused(REFUSED_CAPABILITY)
        record = binding.record()
        if not hmac.compare_digest(binding.capability, _sign(record)):
            raise SendRefused(REFUSED_CAPABILITY)
        now = time.time() if now is None else now
        if (not math.isfinite(now) or not math.isfinite(binding.expires_at)
                or now >= binding.expires_at):
            raise SendRefused(REFUSED_EXPIRED)
        if binding.route != route or binding.provider != provider:
            raise SendRefused(REFUSED_DESTINATION)
        if binding.body_sha256 != body_sha256 or binding.body_length != len(data):
            raise SendRefused(REFUSED_BODY)
        routes, revision, fail_closed = _policy(home, environ, legacy)
        if fail_closed or route not in routes or revision != binding.policy_revision:
            raise SendRefused(REFUSED_POLICY)
        _spend("record:" + binding.record_id, REFUSED_REPLAY)
        if binding.record_id in _SPEND_AT_RELEASE:
            _spend_exception(binding.exception_id, binding.identifier_classes, home, environ)
    except SendRefused as exc:
        _log(log_path, "release_refused", {**base, "reason": exc.reason,
                                            "record_id": getattr(binding, "record_id", None)})
        raise
    _log(log_path, "released", {**base, "record_id": binding.record_id})


def guard(body: str | bytes, *, route: str, provider: str, classification: str,
          exception_id: str | None = None, log_path: str | None = None,
          home=None, environ: Mapping[str, str] | None = None,
          legacy=None, content: str | None = None) -> None:
    """Bind and release in one step, for callers that send right after."""
    binding = bind(body, route=route, provider=provider, classification=classification,
                   exception_id=exception_id, log_path=log_path, home=home, environ=environ,
                   legacy=legacy, content=content)
    release(binding, body, route=route, provider=provider, classification=classification,
            log_path=log_path, home=home, environ=environ, legacy=legacy)
