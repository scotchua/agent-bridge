"""Delegation-first gate: no implementation write without a routing receipt.

The stage router already decides *where* a stage runs (``stage_register``
then ``stage_claim`` pick the first fresh eligible route). What it could
not do was stop an agent from simply editing files without ever asking.
This module closes that gap for the two clients that expose a tool hook:

* a **routing receipt** is written by the orchestration MCP tool
  ``routing_decide`` only after the caller proves a stage binding (the
  stage is owned, by this owner, at this revision), exactly the proof
  ``execution_dispatch`` demands. The receipt names the repository, the
  stage, the route that owns it and when it stops being valid;
* a **PreToolUse hook** (``bin/agent-bridge-gate-hook``) runs inside
  Claude Code and the Codex CLI before every editing tool and every shell
  command. It allows an edit in a repository only while a fresh receipt
  says the stage is owned by *this* client's route. No receipt, an expired
  one, or a stage owned by the other route is a deny with a reason the
  agent can act on: claim, or dispatch, instead of editing.

What this is and is not. The hook is enforced by the host, not by a
sentence in an instruction file: Claude Code and Codex refuse the tool
call when the hook says deny. It covers Claude Code and the Codex CLI and
nothing else. A Claude Desktop chat, the Codex desktop app and the Codex
web product have no hook surface and cannot be intercepted; a human
editing in a terminal is not intercepted; Claude Code's ``--safe-mode``
or ``disableAllHooks`` and Codex's ``--dangerously-bypass-hook-trust``
switch hooks off; a Codex hook that has not been trusted once in its
``/hooks`` view does not run. The shell-command check is a heuristic over
the command text and is stated as such: it catches the ordinary ways a
shell writes a file and can be evaded by an agent that means to. The
editing tools are the deterministic part.

Two more things the hook does so the receipt means what it says. It
refuses the editing tools on the gate's own state (the receipts, the
ledgers, the orchestration configuration) and on the hook files
themselves (Claude's settings.json, Codex's hooks.json and config.toml),
so an agent cannot write itself a receipt or unhook itself with the same
tools the gate covers; a shell command that the text heuristic already
reads as a write is refused when it names one of those paths. And on every allow it re-reads the
stage router's database (read-only) and requires the stage the receipt
names to be owned, now, by the same owner on the same route with an unexpired lease: a receipt is a pointer to live
ownership, not a token. A forged receipt therefore has to name a stage the
router really assigned to this route, which is the delegation-first flow
itself. Whatever the shell heuristic misses is logged when it is seen and
stated as not covered.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import posixpath
import re
import shlex
import sqlite3
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from .. import python_runtime, store
from ..capacity_router import (CapacityObservation, PRESENCE_SOURCE, RoutingError,
                              capacity_fingerprint, enforced_ceiling_routes,
                              live_ceiling_suspensions, stage_superseded, drop_exposed_approvals, upsert_observation,
                              validate_observation)
from . import (autoroute, claim_reconcile, close_publish, config as orchestration_config,
               delegation, literal_records, localfirst, release_install)

CLIENTS = ("claude", "codex", "gemini")
RECEIPT_DIR = "routing"
AUDIT_LEDGER = "audit.jsonl"
EVENT_LEDGER = "gate-events.jsonl"
RECEIPT_VERSION = 1
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 8 * 3600
MAX_REASON = 500
HOOK_NAME = "agent-bridge-gate-hook"

#: Tools whose call is an edit of named files.
EDIT_TOOLS = {
    "claude": frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"}),
    "codex": frozenset({"apply_patch"}),
    # agy's Antigravity tools use these names in PreToolUse payloads.
    "gemini": frozenset({"write_file", "write_to_file", "edit_file", "replace",
                          "replace_file_content", "multi_replace_file_content"}),
}
#: Tools whose call runs a shell command.
SHELL_TOOLS = {
    "claude": frozenset({"Bash"}),
    # Codex names its shell tool "Bash" in hook input (its hooks documentation);
    # the internal names are kept so an older or differently built host still matches.
    "codex": frozenset({"Bash", "local_shell", "shell", "shell_command", "exec_command"}),
    "gemini": frozenset({"run_shell_command", "run_command"}),
}
PATH_FIELDS = ("file_path", "notebook_path", "path", "Path", "TargetFile", "AbsolutePath",
               "filePath", "FilePath", "target_path")
#: Tools whose call reads a named file whole. Claude Code's ``Read`` is
#: deterministic: the read gate judges every call, the same way ``EDIT_TOOLS``
#: is judged, rather than reading command text. Codex has no equivalent tool;
#: its reads are shell commands and are recognised by ``_shell_whole_file_read``
#: instead, so its entry here is deliberately empty (see ``classify``).
READ_TOOLS = {
    "claude": frozenset({"Read"}),
    "codex": frozenset(),
    "gemini": frozenset({"read_file", "view_file"}),
}
#: The matcher each client's hook entry carries.
MATCHERS = {
    "claude": "Edit|Write|MultiEdit|NotebookEdit|Bash|Read",
    "codex": "apply_patch|Bash|local_shell|shell|shell_command|exec_command",
    "gemini": "write_file|write_to_file|edit_file|replace|replace_file_content|multi_replace_file_content|run_shell_command|run_command|read_file|view_file",
}
#: The matcher each client's *PostToolUse* hook entry carries (Phase 5,
#: design section 2.9). Claude only: Phase 0 (docs/verified-cli-behaviour.md)
#: confirmed ``PostToolUse`` fires for the installed Claude Code CLI, firing
#: after a tool call has already succeeded and unable to undo it, but no
#: Codex CLI was available in that sandbox to confirm whether Codex exposes
#: the event at all -- per the design's own stated fallback ("if Codex lacks
#: the event, build the Claude side and state the Codex column is not
#: countable"), Codex is deliberately absent here rather than installed on
#: an unconfirmed capability. ``codex`` is not a key in this dict at all, not
#: merely an empty one, so a caller that indexes it by client gets a clear
#: ``KeyError`` instead of a silently-empty matcher.
POST_MATCHERS = {
    "claude": "Bash",
}

#: Codex accepts these lines with space in front of them.
_PATCH_FILE = re.compile(
    r"^[^\S\n]*\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^[^\S\n]*\*\*\* Move to: (.+?)\s*$", re.M)

#: Command shapes that write to the working tree or repository. A heuristic,
#: matched against the command text; see the module docstring.
#: One shell word: quoted (spaces allowed) or bare.
_WORD = r"('[^']*'|\"[^\"]*\"|\S+)"
_GIT_START = re.compile(r"(?:^|(?<=[\s;&|('\"]))git(?=\s)")
_GIT_SPACE = re.compile(r"\s+")
_GIT_BARE = re.compile(r"\S+")
_GIT_SHELL_WORD = re.compile(
    r"(?>(?:\\[\s\S]|\$'(?:\\[\s\S]|[^'\\])*'|'[^']*'"
    r"|\"(?:\\[\s\S]|[^\"\\])*\"|[^\s'\"\\]|['\"\\])+)")
_GIT_SHORT = re.compile(r"-[Cc]\s*")
_GIT_LONG = re.compile(r"--[\w-]+")
_GIT_VALUE_NAMES = frozenset({
    "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source",
})
# ``init``, ``clone`` and ``submodule`` are here because creating a
# repository is how the nested-.git routing escape was manufactured: a
# second receipt key inside a repository the caller was routed away from.
# The trailing (\s|$) keeps ``git init-db-not-a-verb`` a read.
_GIT_WRITE_VERB = re.compile(
    r"\s+(commit|apply|am|push|checkout|switch|reset|merge|pull|fetch|rebase|stash|"
    r"cherry-pick|revert|clean|rm|mv|add|restore|init|clone|submodule|branch\s+-[dDmM])(\s|$)")
_GIT_TAG_VERB = re.compile(r"\s+tag(\s+(?P<rest>[^;&|]*))?")
_GIT_WORKTREE_VERB = re.compile(r"\s+worktree(\s|$)")


class _GitScanBudget(Exception):
    """Raised when the bounded Git option scanner exhausts its work budget."""


def _git_word_ends(text: str, at: int, spend: Callable[[int], None]) -> set[int]:
    """Candidate end positions after one shell word starting at ``at``."""
    bare = _GIT_BARE.match(text, at)
    if bare is None:
        return set()
    ends = {bare.end()}
    if text[at] in "'\"":
        close = text.find(text[at], at + 1)
        spend((close if close >= 0 else len(text)) - at)
        if close >= 0:
            ends.add(close + 1)
    word = _GIT_SHELL_WORD.match(text, at)
    ends.add(word.end())
    spend(bare.end() - at + word.end() - at)
    return {end for end in ends if end == len(text) or text[end].isspace()}


def _git_option_ends(text: str, *, anchored: bool = False) -> Iterator[int]:
    """Yield every reachable position after ``git`` and its global options.

    Visits each string offset at most once and enforces a linear work budget
    so adversarial option sequences cannot trigger exponential backtracking.
    """
    left = 200_000 + 40 * len(text)

    def spend(cost: int) -> None:
        nonlocal left
        left -= cost
        if left < 0:
            raise _GitScanBudget

    if anchored:
        match = _GIT_START.match(text) or _GIT_START.match(text, 1)
        pending = [match.end()] if match is not None else []
    else:
        pending = [match.end() for match in _GIT_START.finditer(text)]
    seen = set(pending)
    while pending:
        at = pending.pop()
        yield at
        space = _GIT_SPACE.match(text, at)
        if space is None:
            continue
        spend(space.end() - at + 1)
        at = space.end()
        ends: set[int] = set()
        short, long = _GIT_SHORT.match(text, at), _GIT_LONG.match(text, at)
        if text.startswith(("-p", "-P"), at):
            ends.add(at + 2)
        if short:
            ends |= _git_word_ends(text, short.end(), spend)
        if long:
            ends.add(long.end())
            if text.startswith("=", long.end()):
                ends |= _git_word_ends(text, long.end() + 1, spend)
            elif long.group() in _GIT_VALUE_NAMES:
                value = _GIT_SPACE.match(text, long.end())
                if value:
                    ends |= _git_word_ends(text, value.end(), spend)
        for end in ends:
            if end not in seen and end < len(text) and text[end].isspace():
                seen.add(end)
                pending.append(end)


def _git_writes(command: str, *, anchored: bool = False) -> bool:
    """Whether ``command`` invokes a write-shaped Git subcommand."""
    try:
        return any(_GIT_WRITE_VERB.match(command, pos) is not None
                   for pos in _git_option_ends(command, anchored=anchored))
    except _GitScanBudget:
        return True


def _has_git_worktree(command: str) -> bool:
    """Whether ``command`` contains a ``git ... worktree`` invocation."""
    try:
        return any(_GIT_WORKTREE_VERB.match(command, pos) is not None
                   for pos in _git_option_ends(command))
    except _GitScanBudget:
        return False


class _GitWritePattern:
    """Pattern-like entry so every _WRITE_PATTERNS user also sees git writes."""

    def search(self, text: str) -> bool:
        return _git_writes(text)

    def match(self, text: str) -> bool:
        return _git_writes(text, anchored=True)


_WRITE_PATTERNS = (
    *(re.compile(pattern) for pattern in (
        r"(?<![<>])>{1,2}(?!&)",                 # redirection into a file
        r"(^|[\s;&|('\"])tee(\s|$)",
        r"(^|[\s;&|('\"])sed\s+(-[a-zA-Z]*i|--in-place)",
        r"(^|[\s;&|('\"])(rm|mv|cp|rsync|touch|mkdir|rmdir|chmod|chown|ln|install|truncate|dd|patch|unlink|shred)(\s|$)",
        r"(^|[\s;&|('\"])(pip3?|npm|pnpm|yarn|cargo|go|uv|poetry|brew)\s+(install|add|remove|uninstall|update|upgrade|link)(\s|$)",
        r"(^|[\s;&|('\"])(python3?|node|ruby|perl|php)\s+-c\s",
        r"(^|[\s;&|('\"])(python3?|node|ruby|perl|bash|sh|zsh)\s+-\s*($|<)",
        r"<<-?\s*['\"]?\w+['\"]?",                # here-document
        r"(^|[\s;&|('\"])tar(\s+(-C\s+" + _WORD + r"|--[\w-]+(=" + _WORD + r")?))*\s+(-?[A-Za-z]*[xc][A-Za-z]*|--extract|--create|--get|--update|--append)(\s|$)",
        r"(^|[\s;&|('\"])(unzip|zip|gunzip|gzip|bunzip2|bzip2|xz|unxz)(\s|$)",
        r"(^|[\s;&|('\"])find\s.*(\s-delete(\s|$)|\s-exec\s+(rm|mv|cp|sed\s+-i|chmod|chown|truncate)(\s|$))",
        r"(^|[\s;&|('\"])(gofmt\s+-w|rustfmt|eslint\s+--fix|ruff\s+format|ruff\s+(check\s+)?--fix)(\s|$)",
        # Windows. The heuristic listed only POSIX verbs, so a cmd.exe call
        # writing with a built-in read as a read: `del`, `move` and `ren` are the
        # everyday ones and none of them was here. Case-insensitive, inline, so
        # the POSIX alternations above stay case-sensitive, where `RM` is not
        # `rm`. Found while checking the Windows command quoting.
        r"(^|[\s;&|('\"])(?i:del|erase|move|copy|xcopy|robocopy|ren|rename|rd|md|"
        r"mklink|attrib|icacls|takeown|fsutil)(\s|$)",
        # PowerShell, whose cmdlets are the same verbs spelled differently.
        r"(^|[\s;&|('\"])(?i:Remove-Item|Set-Content|Add-Content|Clear-Content|New-Item|"
        r"Copy-Item|Move-Item|Rename-Item|Out-File|Set-ItemProperty|New-ItemProperty|"
        r"Remove-ItemProperty|Set-Acl|Start-Process)(\s|$)",
    )),
    _GitWritePattern(),
)
#: The bridge's own state-changing launchers, matched by ``shell_writes``
#: against the command as typed and again with every shell quote and
#: backslash removed. The shell drops those before the program sees its
#: arguments, so ``python -m "agent_bridge.orchestration.capacity_feed"``,
#: ``python "-m" ...`` and ``capacity_fee''d`` all reach the same ``main()``
#: as the plain spelling; no boundary set on the raw text can list every
#: quoting, so the quotes are taken away instead. Only these patterns get
#: the second pass: stripping quotes from ``grep "> x"`` would turn a quoted
#: argument into a redirection for the general patterns above. Variable
#: indirection (``m=capacity_feed; python -m ...$m``) stays out of reach of
#: any text match, as the module docstring already says of this heuristic.
_BRIDGE_LAUNCHERS = tuple(re.compile(pattern) for pattern in (
    # The bridge's own state-changing launchers. Their boundary set is widened
    # with a path separator, forward and back, because all three are almost
    # always invoked by their documented ``bin/`` relative path
    # (``./bin/agent-bridge-gate-hook install``), which the boundary set every
    # other pattern here uses does not recognise as a command start: the
    # character right before the name is ``/``, not whitespace or a shell
    # operator. ``agent-bridge-orchestration-verify`` makes real provider
    # calls or, with the local-first read gate, measures this machine's own
    # latency for the calibration record the gate then trusts; blocked
    # outright regardless of subcommand, the same posture the README already
    # asks a human to take toward live verification. ``gate-hook install``
    # and ``onboard apply`` change the gate's own installation and are
    # refused by the protected-path rule the moment they name the
    # orchestration config, which both require as an argument; only their
    # write-shape is added here; ``gate-hook report``/``audit`` are read-only
    # and stay unmatched.
    #
    # Case-insensitive on the launcher name and, where present, the second
    # word, for the same reason the Windows verbs above are: NTFS is
    # case-insensitive and case-preserving, so ``Agent-Bridge-Orchestration-
    # Verify.cmd`` is the same file as the lowercase spelling and the two
    # were not recognised as one until this was checked. Repeating finding
    # 57's already-fixed mistake for a different set of names is exactly the
    # kind of thing an adversarial review exists to catch.
    #
    # The trailing boundary admits a closing quote, bracket or shell operator
    # as well as whitespace, so a quoted path (``"./bin/agent-bridge-capacity-
    # feed" --config x``) or a name run straight into ``;`` is still the
    # launcher. The same boundary closes the two ``-m`` forms below.
    r"(^|[\s;&|('\"/\\])(?i:agent-bridge-orchestration-verify)(?i:\.cmd)?(\s|$|[;&|)'\"])",
    # ``agent-bridge-capacity-feed`` writes trusted capacity refusals into the
    # routing ledger. It can only narrow capacity, but a trusted row is the
    # operator's to write, not an assistant's, so it is blocked outright like
    # the verify launcher above, ``--dry-run`` included.
    r"(^|[\s;&|('\"/\\])(?i:agent-bridge-capacity-feed)(?i:\.cmd)?(\s|$|[;&|)'\"])",
    r"(^|[\s;&|('\"/\\])(?i:agent-bridge-gate-hook)(?i:\.cmd)?\b[^;&|]*\b(?i:install)\b",
    r"(^|[\s;&|('\"/\\])(?i:setup_bridge\.py|agent-bridge-setup)(?i:\.cmd)?\b[^;&|]*\b(?i:onboard\s+apply)\b",
    # Every one of the launcher patterns above matches only the launcher
    # SCRIPT's own filename. Both ``orchestration/delegation_verify.py`` and
    # ``orchestration/gate.py`` are ordinary modules with their own
    # ``if __name__ == "__main__"`` guard, exactly like the launcher scripts
    # that ``exec`` into them (see ``bin/agent-bridge-gate-hook``'s own
    # ``exec "$PY" -P -m agent_bridge.orchestration.gate "$@"``), so
    # ``python3 -m agent_bridge.orchestration.delegation_verify --config ...``
    # reaches the exact same ``main()`` the launcher does while matching
    # none of the three patterns above at all: found live by an adversarial
    # review, which measured it allowed and unlogged (``shell_read_only_
    # heuristic``) for the full live-verification path, which makes real,
    # cost-incurring provider calls, not merely for calibrate. Blocked here
    # by the ``-m`` invocation itself; ``onboard.py`` has no ``__main__``
    # guard, so it has no equivalent ``-m`` form to close (its only
    # subprocess path is ``python3 -c "from agent_bridge import onboard; ..."``,
    # already caught by the ``-c`` pattern above).
    #
    # ``-m`` may share its word with other single-letter flags and may run
    # straight into the module name: ``python -Pm mod`` and ``python -mmod``
    # both run ``mod``.
    r"(?i:(^|[\s;&|('\"])-[a-z]*m\s*agent_bridge\.orchestration\.delegation_verify(\s|$|[;&|)'\"]))",
    r"(?i:(^|[\s;&|('\"])-[a-z]*m\s*agent_bridge\.orchestration\.capacity_feed(\s|$|[;&|)'\"]))",
    r"(?i:(^|[\s;&|('\"])-[a-z]*m\s*agent_bridge\.orchestration\.gate)\b[^;&|]*\b(?i:install)\b",
))
_SHELL_QUOTING = re.compile(r"[\"'\\]")


def _launches_bridge(command: str) -> bool:
    unquoted = _SHELL_QUOTING.sub("", command)
    return any(pattern.search(text) for pattern in _BRIDGE_LAUNCHERS
               for text in (command, unquoted))
#: Formatters that write unless asked only to report.
_FORMATTERS = re.compile(r"(^|[\s;&|('\"])(black|isort|prettier|autopep8)(\s|$)")
_FORMATTER_REPORT_ONLY = re.compile(r"(^|\s)(--check(-only)?|--diff|--dry-run|-l|--list-different)(\s|$)")
#: ``git tag`` writes unless it only lists or inspects.
_GIT_TAG_READ_FLAGS = ("-l", "--list", "-n", "--contains", "--no-contains", "--points-at",
                       "--merged", "--no-merged", "--sort", "--format", "--verify", "-v", "--column")

#: Codex whole-file readers (design section 2.1): invoking one of these
#: reads a file's entire content, the read-gate equivalent of Claude's
#: ``Read`` tool. ``head``, ``tail``, ``sed -n``, ``grep`` and ``rg`` are
#: deliberately absent -- exact or bounded reads, the "exact tools first"
#: the instruction file already asks for, and allowed on purpose. Windows'
#: ``type`` and PowerShell's ``Get-Content`` are the same word other contexts
#: use for something else (a POSIX shell builtin that reports what a name
#: resolves to; a bare ``Get-Content`` invocation without a matching argument);
#: a false match here still only widens what gets a digest offered before a
#: read, never what gets refused outright, and an operand that turns out not
#: to be a regular file falls straight through the fast-path allow below.
#: Matched by resolved program name (``_program_name``, the same
#: Windows-executable-suffix stripping this file already applies to
#: recognize a shell by name) rather than a raw substring: a regex bounded
#: only by whitespace/punctuation never matched an explicitly-suffixed
#: spelling (``cat.exe``, ``type.exe``, ``more.com``), which Git-for-Windows
#: and MSYS2 command captures use routinely, and separately matched a reader
#: name used as a plain argument to an unrelated command (``echo cat``).
_WHOLE_FILE_READER_NAMES = frozenset({"cat", "less", "more", "bat", "type", "get-content"})
#: Test/build runners for Phase 5's inline output measurement (design
#: section 2.9): matched by resolved program name, the identical
#: command-name-position scan ``_WHOLE_FILE_READER_NAMES`` already uses
#: above, not a raw substring search over the whole command text. Only
#: tools that ARE a test or build runner whenever invoked by their own
#: name, regardless of arguments, are here. A general-purpose wrapper --
#: ``npm``, ``yarn``, ``pnpm``, ``make``, ``cargo``, ``go``, ``mvn``,
#: ``gradle``, ``dotnet`` -- is deliberately absent: each one runs many
#: subcommands that are not a test or build (``npm install``, ``go vet``,
#: ``cargo new``, ``make clean``), and a name-only match would mislabel
#: most of what it actually does as test/build output, misinforming the
#: audit rather than narrowing it. That gap is named in ``NOT_COVERED``
#: rather than closed by guessing at subcommands.
_TEST_BUILD_RUNNERS = frozenset({
    "pytest", "tox", "nose2", "rspec", "jest", "mocha", "vitest", "phpunit", "ctest", "rake",
})
#: ``Get-Content -TotalCount N`` / ``-Tail N`` is a bounded read, like
#: ``head``/``tail``; checked over the whole command text rather than scoped
#: to one invocation, the same simplification ``_formatter_writes`` already
#: makes for report-only flags in this file. ``:`` joins the boundary
#: alongside whitespace and ``=`` because PowerShell also colon-binds a
#: flag's value (``-Tail:5``); missing it under-recognized the bounded form
#: rather than over-recognizing it (the read gate still ran, exactly as it
#: does for the same command spelled with a space), so this widens a
#: precision gap, not a bypass.
_BOUNDED_READ_FLAGS = re.compile(r"(^|\s)(?i:-TotalCount|-Tail)(\s|=|:|$)")
#: Operators that separate one shell command from the next: a fresh
#: "command name" position follows each of these (and the start of the
#: whole command), for ``_shell_reader_words``.
_COMMAND_SEPARATORS = frozenset({";", "&", "&&", "||", "|"})
_REDIRECT_OPERATORS = frozenset({"<", ">", ">>"})
#: A leading ``NAME=value`` shell-assignment prefix (``LANG=C cat a.log``)
#: names no program; recognized so it does not consume the command-name
#: position ``_shell_reader_words`` is looking for.
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _shell_reader_words(command: str, names: frozenset[str] = _WHOLE_FILE_READER_NAMES) -> list[str]:
    """Every word, in order, that occupies a command-name position and names
    one of ``names`` (default ``_WHOLE_FILE_READER_NAMES``): the first word
    since the start of the command or the last ``;``/``&``/``&&``/``||``/``|``
    that is not a flag, an environment-assignment prefix, or a redirection
    target (``< a.log cat`` names ``a.log`` first, but ``a.log`` is not the
    command). Shared between ``_shell_whole_file_read`` (does this command
    read a file whole at all), ``_shell_read_paths`` (which resolved path
    is the reader's own name, to exclude it from the files actually read),
    and, with ``names=_TEST_BUILD_RUNNERS``, Phase 5's inline-measurement
    match over a Claude ``Bash`` command -- the same tokenizing this file
    already trusts for a Codex shell command, rather than a second,
    independently-written parser that could drift from it and reintroduce
    the exact redirection/chaining bugs the first one had already found.
    """
    words = _shell_words(command)
    expect_name = True
    previous = ""
    found = []
    for raw in words:
        word = raw.strip("'\"")
        if word in _COMMAND_SEPARATORS:
            expect_name = True
            previous = word
            continue
        is_redirect_target = word[:1] in "<>" or previous in _REDIRECT_OPERATORS
        previous = word
        if is_redirect_target or word.startswith("-") or _ENV_ASSIGNMENT.match(word):
            continue
        if expect_name:
            expect_name = False
            if _program_name(word).lower() in names:
                found.append(word)
    return found


def _shell_whole_file_read(command: str) -> bool:
    """Whether ``command`` reads a named file whole. A heuristic, scoped to
    Codex only (see ``classify``); Claude's Bash tool is not judged by it."""
    return bool(_shell_reader_words(command)) and not _BOUNDED_READ_FLAGS.search(command)


@dataclass(frozen=True)
class Decision:
    permission: str            # "allow" or "deny"
    code: str
    reason: str
    repos: tuple[str, ...] = ()
    receipt: dict[str, Any] | None = None
    logged: bool = True        # False for calls the gate does not judge at all
    #: Extra fields merged into this decision's event-ledger record: a read
    #: gate's ``waiver_reason``, ``bytes_estimate`` and ``job_id``, present
    #: only where the design calls for them. Automatic failures carry a
    #: sanitized ``failure_code``, attempts, elapsed ms and repository count;
    #: routing bindings come from ``receipt``.
    extra: dict[str, Any] = field(default_factory=dict)
    #: Other decisions ``record_event`` must also log as their own ledger
    #: line. A single call can name more than one gated-shape read (two
    #: files in one Claude Read-tool batch is not possible, but Codex's
    #: shell heuristic can match several in one command); only one
    #: ``Decision`` is ever returned as the call's own outcome, and the rest
    #: would otherwise leave a ``digest_intent`` audit row (written per path,
    #: unconditionally) with no matching gate event, breaking the audit's
    #: own adds-up invariant. Populated only by ``judge_read``; every other
    #: constructor leaves it empty.
    also_log: tuple["Decision", ...] = ()

    @property
    def allowed(self) -> bool:
        return self.permission == "allow"


# ---------------------------------------------------------------- receipts


def repo_key(path: str) -> str | None:
    """The repository that contains ``path``: the nearest ancestor holding
    ``.git`` (a directory, or the file a worktree keeps). None outside any
    repository. Symlinks are resolved so two spellings key alike."""
    current = os.path.realpath(os.path.abspath(path))
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _linked_worktree_of(worktree: str, repo: str) -> bool:
    """Verify both directions of Git's linked-worktree administrative links."""
    try:
        marker = os.path.join(worktree, ".git")
        common = os.path.join(repo, ".git")
        if (os.path.islink(marker) or not os.path.isfile(marker)
                or os.path.islink(common) or not os.path.isdir(common)):
            return False
        with open(marker, encoding="utf-8") as f:
            line = f.read().strip()
        if not line.startswith("gitdir: ") or "\n" in line:
            return False
        admin = os.path.realpath(os.path.join(worktree, line[8:]))
        admin_root = os.path.join(os.path.realpath(common), "worktrees")
        if os.path.dirname(admin) != admin_root or not os.path.isdir(admin):
            return False
        with open(os.path.join(admin, "gitdir"), encoding="utf-8") as f:
            back = f.read().strip()
        with open(os.path.join(admin, "commondir"), encoding="utf-8") as f:
            shared = f.read().strip()
        return (bool(back) and bool(shared)
                and os.path.realpath(os.path.join(admin, back)) == os.path.realpath(marker)
                and os.path.realpath(os.path.join(admin, shared)) == os.path.realpath(common))
    except (OSError, ValueError, UnicodeError):
        return False



def _worktree_shared_owner(worktree: str) -> str | None:
    """Find the common repository only after validating both Git links."""
    try:
        marker = os.path.join(worktree, ".git")
        if not stat.S_ISREG(os.lstat(marker).st_mode):
            return None
        fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            line = f.read(4096).decode("utf-8").strip()
        if not line.startswith("gitdir: ") or "\n" in line:
            return None
        admin = os.path.realpath(os.path.join(worktree, line[8:]))
        common = os.path.dirname(os.path.dirname(admin))
        if os.path.basename(common) != ".git":
            return None
        owner = os.path.dirname(common)
        return owner if _linked_worktree_of(worktree, owner) else None
    except (OSError, ValueError, UnicodeError):
        return None


class _GateStateUnavailable(OSError):
    """Unreadable policy or routing state during fail-closed owner lookup."""


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return _same_path(os.path.realpath(a), os.path.realpath(b))


def _read_bounded_regular_file(path: str, limit: int = 4096, *,
                               follow_symlinks: bool = False,
                               truncate: bool = False,
                               errors: str = "strict") -> str | None:
    """Read up to ``limit`` bytes from a regular file without blocking on FIFOs/devices."""
    try:
        target = os.path.realpath(path) if follow_symlinks else path
        if not stat.S_ISREG(os.lstat(target).st_mode):
            return None
        flags = (os.O_RDONLY
                 | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_BINARY", 0))
        fd = os.open(target, flags)
        try:
            handle = os.fdopen(fd, "rb")
        except Exception:
            os.close(fd)
            raise
        with handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(limit if truncate else limit + 1)
        if not truncate and len(data) > limit:
            return None
        return data.decode("utf-8", errors=errors)
    except (OSError, ValueError, UnicodeError):
        return None


def _parse_git_config_value(raw: str) -> str | None:
    """Parse one Git config value: handle double quotes, escapes, and comments."""
    out: list[str] = []
    in_quotes = False
    trailing_ws = 0
    i = 0
    n = len(raw)
    while i < n and raw[i] in " \t":
        i += 1
    while i < n:
        ch = raw[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = raw[i + 1]
            out.append({"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}.get(nxt, nxt))
            trailing_ws = 0
            i += 2
            continue
        if ch == '"':
            in_quotes = not in_quotes
            trailing_ws = 0
            i += 1
            continue
        if not in_quotes and ch in "#;":
            break
        if not in_quotes and ch in " \t":
            out.append(ch)
            trailing_ws += 1
        else:
            out.append(ch)
            trailing_ws = 0
        i += 1
    if in_quotes:
        return None
    if trailing_ws:
        del out[-trailing_ws:]
    result = "".join(out)
    return result if result else None


def _parse_core_worktree(config_path: str) -> str | None:
    """Bounded parser for ``core.worktree`` in a Git config file. Never raises.

    Section and key names are case-insensitive, quoted values are handled,
    and include directives are ignored.
    """
    text = _read_bounded_regular_file(config_path, 65536, follow_symlinks=True,
                                      truncate=True, errors="replace")
    if text is None:
        return None
    lines: list[str] = []
    pending = ""
    for raw_line in text.splitlines():
        line = pending + raw_line
        slashes = len(line) - len(line.rstrip("\\"))
        if slashes % 2 == 1:
            pending = line[:-1]
        else:
            lines.append(line)
            pending = ""
    if pending:
        lines.append(pending)

    in_core = False
    value: str | None = None
    for line in lines:
        stripped = line.lstrip(" \t")
        if not stripped or stripped[0] in "#;":
            continue
        if stripped[0] == "[":
            end = stripped.find("]")
            if end == -1:
                in_core = False
                continue
            in_core = stripped[1:end].strip().casefold() == "core"
            stripped = stripped[end + 1:].lstrip(" \t")
            if not stripped or stripped[0] in "#;":
                continue
        if not in_core:
            continue
        eq = stripped.find("=")
        if eq == -1:
            continue
        if stripped[:eq].strip().casefold() != "worktree":
            continue
        parsed = _parse_git_config_value(stripped[eq + 1:])
        if parsed is not None:
            value = parsed
    return value


def _resolve_git_dir(worktree: str) -> tuple[str | None, bool]:
    """Return ``(resolved_git_dir, is_local_dir)`` for ``worktree``, or ``(None, False)``."""
    try:
        marker = os.path.join(worktree, ".git")
        linfo = os.lstat(marker)
    except (OSError, ValueError, TypeError):
        return None, False
    if stat.S_ISDIR(linfo.st_mode):
        try:
            resolved = os.path.realpath(marker)
            local = _same_path(resolved, os.path.join(os.path.realpath(worktree), ".git"))
            return resolved, local
        except (OSError, ValueError):
            return None, False
    if stat.S_ISLNK(linfo.st_mode):
        try:
            target = os.path.realpath(marker)
            tinfo = os.lstat(target)
        except (OSError, ValueError):
            return None, False
        if stat.S_ISDIR(tinfo.st_mode):
            return target, False
        if not stat.S_ISREG(tinfo.st_mode):
            return None, False
        text = _read_bounded_regular_file(target, 65536, follow_symlinks=False, truncate=True)
    elif stat.S_ISREG(linfo.st_mode):
        text = _read_bounded_regular_file(marker, 65536, follow_symlinks=False, truncate=True)
    else:
        return None, False
    if text is None:
        return None, False
    line = text.rstrip("\r\n")
    if not line.startswith("gitdir:") or "\n" in line or "\r" in line:
        return None, False
    raw_dir = line[len("gitdir:"):].lstrip(" \t")
    if not raw_dir:
        return None, False
    try:
        base = os.path.realpath(worktree)
        candidate = raw_dir if os.path.isabs(raw_dir) else os.path.join(base, raw_dir)
        resolved = os.path.realpath(candidate)
        return (resolved, False) if os.path.isdir(resolved) else (None, False)
    except (OSError, ValueError):
        return None, False


def _resolve_common_dir(git_dir: str) -> str | None:
    """Return the resolved common git directory for ``git_dir``."""
    try:
        real_git_dir = os.path.realpath(git_dir)
        if not os.path.isdir(real_git_dir):
            return None
    except (OSError, ValueError, TypeError):
        return None
    text = _read_bounded_regular_file(os.path.join(real_git_dir, "commondir"),
                                      65536, follow_symlinks=True, truncate=True)
    if text is None:
        return real_git_dir
    raw_common = text.rstrip("\r\n")
    if not raw_common.strip() or "\n" in raw_common or "\r" in raw_common:
        return real_git_dir
    try:
        candidate = raw_common if os.path.isabs(raw_common) else os.path.join(real_git_dir, raw_common)
        resolved = os.path.realpath(candidate)
        return resolved if os.path.isdir(resolved) else real_git_dir
    except (OSError, ValueError):
        return real_git_dir


def _is_git_dir(path: str) -> bool:
    """Whether ``path`` is itself a git directory (HEAD plus objects/ or commondir)."""
    try:
        real = os.path.realpath(path)
        if not os.path.isdir(real):
            return False
        if not stat.S_ISREG(os.stat(os.path.join(real, "HEAD")).st_mode):
            return False
        if os.path.isdir(os.path.join(real, "objects")):
            return True
        return stat.S_ISREG(os.stat(os.path.join(real, "commondir")).st_mode)
    except (OSError, ValueError, TypeError):
        return False


def _known_repos(state_root: str) -> set[str]:
    """Repositories named in routing receipts or the operator's routing policy.

    A missing state root, receipt directory, or policy file means no entries.
    An unreadable or malformed state root, receipt, or policy raises
    ``_GateStateUnavailable`` so the gate fails closed.
    """
    if not isinstance(state_root, str) or not state_root:
        return set()
    try:
        sinfo = os.stat(state_root)
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise _GateStateUnavailable(type(exc).__name__) from exc
    if not stat.S_ISDIR(sinfo.st_mode):
        err = NotADirectoryError(state_root)
        raise _GateStateUnavailable(type(err).__name__) from err

    rdir = receipt_dir(state_root)
    try:
        rinfo = os.stat(rdir)
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise _GateStateUnavailable(type(exc).__name__) from exc
    if not stat.S_ISDIR(rinfo.st_mode):
        err = NotADirectoryError(rdir)
        raise _GateStateUnavailable(type(err).__name__) from err

    repos: set[str] = set()
    try:
        policy = autoroute.load_policy(state_root)
    except (OSError, ValueError) as exc:
        raise _GateStateUnavailable(type(exc).__name__) from exc
    for repo in policy.repos:
        repos.add(os.path.realpath(repo))

    try:
        receipts = list_receipts(state_root)
    except (OSError, ValueError) as exc:
        raise _GateStateUnavailable(type(exc).__name__) from exc
    for entry in receipts:
        if "error" in entry:
            err = ValueError("unreadable routing receipt")
            raise _GateStateUnavailable(type(err).__name__) from err
        repo = entry.get("repo")
        if isinstance(repo, str) and os.path.isabs(repo):
            repos.add(os.path.realpath(repo))
    return repos


class _ChargeOwnerCache:
    """Per-judgment cache of known repositories and resolved owners.

    Created fresh inside ``_judge_write`` and discarded on return so state
    changes between calls are always observed and errors always deny.
    """

    def __init__(self, state_root: str) -> None:
        self.state_root = state_root
        self._known_common: list[tuple[str, str]] | None = None
        self._worktree_owners: dict[str, frozenset[str]] = {}
        self._common_owners: dict[tuple[str, str | None, bool], frozenset[str]] = {}

    def known_common_dirs(self) -> list[tuple[str, str]]:
        if self._known_common is None:
            resolved: list[tuple[str, str]] = []
            for repo in _known_repos(self.state_root):
                cand_git, _ = _resolve_git_dir(repo)
                if not cand_git:
                    continue
                cand_common = _resolve_common_dir(cand_git)
                if cand_common:
                    resolved.append((repo, cand_common))
            self._known_common = resolved
        return self._known_common


def _shares_common_dir(repo: str, common: str) -> bool:
    cand_git, _ = _resolve_git_dir(repo)
    if not cand_git:
        return False
    cand_common = _resolve_common_dir(cand_git)
    if not cand_common:
        return False
    try:
        return os.path.samefile(common, cand_common)
    except (OSError, ValueError):
        return False


def _owners_for_common_dir(common: str, state_root: str, *,
                           exclude: str | None = None,
                           include_enclosing: bool = True,
                           cache: _ChargeOwnerCache | None = None) -> set[str]:
    """Repositories sharing ``common`` as their common git directory."""
    cache_key = (common, exclude, include_enclosing)
    if cache is not None and cache_key in cache._common_owners:
        return set(cache._common_owners[cache_key])
    owners: set[str] = set()
    if include_enclosing:
        try:
            owners.update(_all_enclosing_repos(common))
        except (OSError, ValueError):
            pass
    for config_name in ("config", "config.worktree"):
        core_wt = _parse_core_worktree(os.path.join(common, config_name))
        if core_wt:
            try:
                wt_path = core_wt if os.path.isabs(core_wt) else os.path.join(common, core_wt)
                wt_real = os.path.realpath(wt_path)
                if os.path.isdir(wt_real):
                    owners.update(_all_enclosing_repos(wt_real))
            except (OSError, ValueError):
                pass
    confirmed = any(_shares_common_dir(repo, common) for repo in owners)
    if exclude is not None:
        owners = {repo for repo in owners if not _same_file(repo, exclude)}
    if not confirmed and os.path.basename(common).casefold() != ".git":
        if cache is not None:
            for repo, cand_common in cache.known_common_dirs():
                if exclude is not None and _same_file(repo, exclude):
                    continue
                try:
                    if os.path.samefile(common, cand_common):
                        owners.add(repo)
                except (OSError, ValueError):
                    continue
        else:
            for repo in _known_repos(state_root):
                if exclude is not None and _same_file(repo, exclude):
                    continue
                if _shares_common_dir(repo, common):
                    owners.add(repo)
    if cache is not None:
        cache._common_owners[cache_key] = frozenset(owners)
    return owners


def _charge_owners(worktree: str, state_root: str, *,
                   cache: _ChargeOwnerCache | None = None) -> set[str]:
    """Add-only lookup of repositories other than ``worktree`` sharing its git dir.

    Does not verify Git's back-link: used only to add repositories to charge,
    never to exempt an outer repository or grant a landing/prune exemption.
    Always includes ``_worktree_shared_owner`` when it returns an owner so this
    helper never charges less than the base lookup. Never raises on malformed
    repository input; raises ``_GateStateUnavailable`` only when fallback
    lookup encounters unreadable routing state.
    """
    if cache is not None and worktree in cache._worktree_owners:
        return set(cache._worktree_owners[worktree])
    owners: set[str] = set()
    strict_owner = _worktree_shared_owner(worktree)
    if strict_owner and not _same_file(strict_owner, worktree):
        owners.add(strict_owner)
    git_dir, is_local_dir = _resolve_git_dir(worktree)
    if git_dir:
        common = _resolve_common_dir(git_dir)
        if common:
            own_unshared = is_local_dir and _same_file(common, git_dir)
            owners.update(_owners_for_common_dir(common, state_root, exclude=worktree,
                                                 include_enclosing=not own_unshared,
                                                 cache=cache))
    if cache is not None:
        cache._worktree_owners[worktree] = frozenset(owners)
    return owners


def _all_enclosing_repos(path: str) -> list[str]:
    found: list[str] = []
    current = os.path.realpath(os.path.abspath(path))
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            found.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            return found
        current = parent


def enclosing_repos(path: str) -> list[str]:
    """Judge every enclosing repo except a verified worktree's own parent.

    Independent nested repositories and submodules cannot shadow an outer
    receipt. Only a worktree with matching Git administrative links excludes
    its particular parent; other ancestors remain. Realpath resolution keeps
    writes through links or paths escaping the worktree charged to the outer
    repository. Shared Git writes are charged separately by the judge.
    ``repo_key`` remains unchanged so receipt keys stay stable.
    """
    found = _all_enclosing_repos(path)
    return [repo for i, repo in enumerate(found)
            if not any(_linked_worktree_of(inner, repo) for inner in found[:i])]


# Programs with directly understood operands or read-only behavior. Everything
# else (including shells, interpreters, wrappers and executable paths) is opaque.
_TRANSPARENT_SHELL_PROGRAMS = frozenset({
    "echo", "printf", "ls", "cat", "grep", "egrep", "fgrep", "rg", "head",
    "tail", "wc", "true", "false", "test", "[", "pwd", "type", "which",
    "sha256sum", "shasum", "md5", "md5sum", "cksum", "stat", "file", "date",
    "basename", "dirname", "realpath", "readlink", "cd", "git", "cp", "copy",
    "xcopy", "robocopy", "rm", "mv", "touch", "mkdir", "rmdir", "tee",
    "sed", "ln", "install", "chmod", "chown", "truncate", "dd", "tar",
})


def _literal_directory(word: str, current: str | None) -> str | None:
    if not word or word.startswith("-") or any(c in word for c in "$`*?["):
        return None
    if word.startswith("~"):
        if word != "~" and not word.startswith("~/"):
            return None
        word = os.path.expanduser(word)
    if current is None:
        return os.path.realpath(word) if os.path.isabs(word) else None
    return os.path.realpath(os.path.join(current, word))


def _effective_directories(commands: list, cwd: str) -> list[str | None]:
    """Directory before each command; None means a change could not be resolved."""
    current = os.path.realpath(cwd)
    stack: list[str | None] = []
    result: list[str | None] = []
    for words, _ in commands:
        result.append(current)
        if not words:
            continue
        name = _program_name(words[0]).lower()
        if name in {"cd", "pushd"}:
            args = words[1:]
            if name == "cd" and len(args) == 2 and args[0] in {"--", "-P", "-L"}:
                args = args[1:]
            target = _literal_directory(args[0], current) if len(args) == 1 else None
            if name == "pushd" and target is not None:
                stack.append(current)
            current = target
        elif name == "popd":
            current = stack.pop() if current is not None and len(words) == 1 and stack else None
    return result


def _opaque_shell_command(words: list[str]) -> bool:
    if not words:
        return False
    program = words[0]
    return ("/" in program or "\\" in program
            or _program_name(program).lower() not in _TRANSPARENT_SHELL_PROGRAMS)


def _fallback_directories(command: str, cwd: str) -> set[str]:
    """Add-only candidates for syntax the shell parser cannot represent."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|(){}\n")
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except Exception:
        return set()
    origin = os.path.realpath(cwd)
    current = origin
    result: set[str] = set()
    change = False
    for word in words:
        if word in {"cd", "pushd"}:
            change = True
            continue
        if change and word in {"--", "-P", "-L"}:
            continue
        if not word or word.startswith("-") or all(c in ";&|(){}\n" for c in word):
            change = False
            continue
        candidates = [_literal_directory(word, origin), _literal_directory(word, current)]
        for candidate in candidates:
            if candidate and os.path.isdir(candidate):
                result.add(candidate)
        if change and candidates[1] and os.path.isdir(candidates[1]):
            current = candidates[1]
        change = False
    return result


def _legacy_git_working_directories(commands: list, cwd: str) -> list[str]:
    """Resolve literal cd and Git -C options, including attached -C paths."""
    current = os.path.realpath(cwd)
    result = []
    for words, _ in commands:
        if not words:
            continue
        name = _program_name(words[0]).lower()
        if name == "cd" and len(words) == 2:
            current = os.path.realpath(os.path.join(current, words[1]))
        elif name == "git":
            target = current
            index = 1
            git_dir = False
            work_tree = None
            while index < len(words):
                word = words[index]
                if word == "-C" and index + 1 < len(words):
                    index += 1
                    target = os.path.realpath(os.path.join(target, words[index]))
                elif word.startswith("-C") and len(word) > 2:
                    target = os.path.realpath(os.path.join(target, word[2:]))
                elif word in ("--git-dir", "--work-tree") and index + 1 < len(words):
                    index += 1
                    if word == "--git-dir":
                        git_dir = True
                    else:
                        work_tree = words[index]
                elif word.startswith("--git-dir="):
                    git_dir = True
                elif word.startswith("--work-tree="):
                    work_tree = word.split("=", 1)[1]
                elif word in ("-c", "--namespace", "--config-env", "--attr-source"):
                    index += 1
                elif not word.startswith("-"):
                    break
                index += 1
            if _simple_shell_writes(words) or _simple_shell_writes([words[0], *words[index:]]):
                if git_dir and work_tree is not None:
                    target = os.path.realpath(os.path.join(target, work_tree))
                result.append(target)
    return result



def _git_working_directories(commands: list, cwd: str) -> list[str]:
    """Resolve literal cd and Git -C options, including attached -C paths."""
    result = []
    for (words, _), current in zip(commands, _effective_directories(commands, cwd)):
        if not words:
            continue
        name = _program_name(words[0]).lower()
        if name == "git":
            target = current if current is not None else os.path.realpath(cwd)
            index = 1
            git_dir = False
            work_tree = None
            while index < len(words):
                word = words[index]
                if word == "-C" and index + 1 < len(words):
                    index += 1
                    target = os.path.realpath(os.path.join(target, words[index]))
                elif word.startswith("-C") and len(word) > 2:
                    target = os.path.realpath(os.path.join(target, word[2:]))
                elif word in ("--git-dir", "--work-tree") and index + 1 < len(words):
                    index += 1
                    if word == "--git-dir":
                        git_dir = True
                    else:
                        work_tree = words[index]
                elif word.startswith("--git-dir="):
                    git_dir = True
                elif word.startswith("--work-tree="):
                    work_tree = word.split("=", 1)[1]
                elif word in ("-c", "--namespace", "--config-env", "--attr-source"):
                    index += 1
                elif not word.startswith("-"):
                    break
                index += 1
            if _simple_shell_writes(words) or _simple_shell_writes([words[0], *words[index:]]):
                if git_dir and work_tree is not None:
                    target = os.path.realpath(os.path.join(target, work_tree))
                result.append(target)
    return list(dict.fromkeys([*result, *_legacy_git_working_directories(commands, cwd)]))


def receipt_name(repo: str, retained_by: str | None = None) -> str:
    """The receipt file for ``repo``: the shared one, or a client's own retain.

    ``retained_by`` names the per-client slot described at
    :func:`is_another_clients_retain`. It is a closed client name, never a
    caller-supplied string, so it cannot steer the file name anywhere else.
    """
    stem = hashlib.sha256(os.path.realpath(repo).encode("utf-8")).hexdigest()[:32]
    if retained_by is None:
        return stem + ".json"
    if retained_by not in CLIENTS:
        raise RoutingError("caller_invalid")
    return f"{stem}.retain-{retained_by}.json"


def receipt_dir(state_root: str) -> str:
    return os.path.join(str(state_root), RECEIPT_DIR)


def receipt_path(state_root: str, repo: str, retained_by: str | None = None) -> str:
    return os.path.join(receipt_dir(state_root), receipt_name(repo, retained_by))


#: Where the per-repository decision locks live, beside the receipts. A
#: subdirectory, so ``list_receipts`` (which lists ``*.json`` here) never
#: sees them.
LOCK_DIR = "locks"
#: The whole write judgment -- locks, reads, any decision and the stage
#: check -- must finish inside the hook entry's own 10 s timeout, because a
#: host reads a hook that produced no decision as a non-blocking error and
#: runs the tool (REVIEW-HISTORY item 61): a gate killed for running long
#: fails open. So the judgment has a deadline of its own, measured from when
#: it starts, and denies rather than start more work once it has passed. The
#: margin is for interpreter start-up and the presence write before it.
JUDGMENT_BUDGET_SECONDS = 7.0
#: The longest the judgment waits for the decision locks, shared across all
#: of a call's enclosing repositories and never more than the judgment has
#: left. A holder that keeps them longer produces this gate's fail-closed
#: deny rather than a host timeout.
DECISION_LOCK_TIMEOUT_SECONDS = 3.0
#: The hard bound. ``JUDGMENT_BUDGET_SECONDS`` only decides whether to start
#: more work; a decision already running (SQLite waits, a slow disk) can
#: still overrun it. So the hook process also arms a watchdog that, if no
#: decision has been written by this many seconds after the hook started,
#: writes a deny itself and exits. Below the hook entry's 10 s timeout with
#: room for interpreter start-up, so the host always reads a decision.
HOOK_WATCHDOG_SECONDS = 8.0
#: Allow at most 100 ms for a timeout ledger write before exiting, leaving
#: the watchdog's margin below the host timeout even on a locked ledger.
WATCHDOG_EVENT_TIMEOUT_SECONDS = 0.1
#: Only these automatic failures may get one retry, within the same budget.
TRANSIENT_AUTO_FAILURES = frozenset({sqlite3.OperationalError, "stage_renew_conflict"})
#: May only lower the watchdog (tests use it); a value that would raise it,
#: or one that does not parse, is ignored.
HOOK_WATCHDOG_ENV = "AGENT_BRIDGE_GATE_WATCHDOG_SECONDS"


class _SingleDecision:
    """Write exactly one hook decision to stdout, from whichever of the main
    judgment and the watchdog gets there first."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._written = False

    def emit(self, text: str) -> bool:
        with self._lock:
            if self._written:
                return False
            sys.stdout.write(text)
            sys.stdout.flush()
            self._written = True
            return True


def _watchdog_seconds() -> float:
    try:
        requested = float(os.environ.get(HOOK_WATCHDOG_ENV, ""))
    except ValueError:
        return HOOK_WATCHDOG_SECONDS
    if not math.isfinite(requested) or requested <= 0:
        return HOOK_WATCHDOG_SECONDS
    return min(requested, HOOK_WATCHDOG_SECONDS)


def _arm_watchdog(out: _SingleDecision, event_context: Any = None,
                  unjudged: Any = None) -> threading.Timer:
    decision = Decision(
        "deny", "gate_timeout",
        "delegation-first gate: the routing judgment did not finish in time; it is denied "
        "rather than left to the host's timeout, which would run the tool (retry the call)")
    deny = json.dumps(hook_output(decision), sort_keys=True) + "\n"

    def outcome() -> tuple[Decision, str]:
        found = unjudged() if unjudged is not None else None
        if found is None:
            return decision, deny
        client, fallback = found
        return fallback, json.dumps(client_hook_output(client, fallback), sort_keys=True) + "\n"

    def log_timeout() -> None:
        try:
            state_root, client, tool_name = event_context()
            if state_root:
                record_event(state_root, client, tool_name, result)
        except Exception:  # noqa: BLE001  the timeout deny stands without a ledger
            pass

    result = decision

    def fire() -> None:
        nonlocal result
        result, text = outcome()
        if out.emit(text):
            try:
                writer = threading.Thread(target=log_timeout, daemon=True)
                writer.start()
                writer.join(timeout=WATCHDOG_EVENT_TIMEOUT_SECONDS)
            finally:
                # The decision is on stdout. Exit now so nothing the stuck
                # judgment does later can reach the host; the kernel releases
                # the decision locks with the process.
                os._exit(0)

    timer = threading.Timer(_watchdog_seconds(), fire)
    timer.daemon = True
    timer.start()
    return timer


@contextlib.contextmanager
def decision_lock(state_root: str, repo: str, timeout: float | None = None) -> Iterator[None]:
    """Serialise every write of one repository's routing receipts.

    Held by the gate across resolve, decide and read (see
    ``_judge_write``), and by the ``routing_decide`` tool around its write,
    so no receipt for the repository changes while a decision is being made
    and taken up. Keyed by the repository root, the same key the receipts
    use, so any path inside the repository takes the same lock. A path that
    is not in a repository takes none; ``record_decision`` refuses it anyway.
    Raises ``TimeoutError`` (an ``OSError``) when the lock cannot be had,
    which every caller already treats as fail-closed.
    """
    root = repo_key(repo) if isinstance(repo, str) and os.path.isabs(repo) else None
    if root is None:
        yield
        return
    stem = receipt_name(root)[:-len(".json")]
    path = os.path.join(receipt_dir(state_root), LOCK_DIR, stem + ".lock")
    wait = DECISION_LOCK_TIMEOUT_SECONDS if timeout is None else max(0.0, timeout)
    with store.file_lock(path, timeout=wait):
        yield


def is_another_clients_retain(receipt: dict[str, Any], client: str) -> bool:
    """Whether ``receipt`` is an automatic decision by *another* client to keep
    its own work, which says nothing about who else may work in the repository.

    A retain means "the caller keeps its work", not "this repository belongs
    to the caller". Enforcing the shared receipt as if it were a claim denied
    the second assistant ``routed_elsewhere`` in every repository the policy
    retains -- unclassified, client-derived, or narrowed to a route neither
    assistant can dispatch to -- for up to four hours. The second assistant
    now gets its own retain decision, in its own slot, and the shared receipt
    is left as it was: no rewrite, so the two clients do not take turns
    overwriting one file on every call.

    Deliberately narrow. A routed-away decision still binds everyone (it names
    the route the work is owed to), and a hand-made receipt still binds
    everyone (an operator chose it). Only an automatic, self-owned, retained
    decision by a different caller qualifies.

    On Windows any receipt another assistant made for its own work qualifies.
    Elsewhere the answer to one is to hand that assistant the work; there it
    cannot be handed over, so the receipt would only leave this client stuck.
    """
    if delegation.is_windows() and receipt.get("owner_route") in CLIENTS:
        return receipt["owner_route"] != client
    return (bool(receipt.get("automatic"))
            and receipt.get("decision") == "self"
            and str(receipt.get("code", "")).startswith("retained_")
            and receipt.get("caller") in CLIENTS
            and receipt.get("caller") != client
            and receipt.get("owner_route") == receipt.get("caller"))


def route_decision(caller: str, owner_route: str) -> str:
    if owner_route == caller:
        return "self"
    if owner_route in CLIENTS:
        return "peer"
    return "local"


def handoff_has_no_builder(caller: Any, owner_route: Any) -> bool:
    """Whether this hands work to another assistant on Windows, where none can build.

    Asked in the two places every receipt goes through, ``record_decision`` and
    ``read_receipt``, so no route to a receipt can make or follow such a handoff.
    """
    return delegation.is_windows() and route_decision(caller, owner_route) == "peer"


def record_decision(state_root: str, *, caller: str, stage_record: dict[str, Any],
                    repo: str, reason: str, ttl_seconds: int,
                    clock: Any = time.time, code: str | None = None,
                    considered: dict[str, Any] | None = None,
                    automatic: bool = False,
                    policy_fingerprint: str | None = None,
                    capacity_fingerprint: str | None = None,
                    retained_alongside: bool = False) -> dict[str, Any]:
    """Write the receipt for an owned stage and return it.

    ``retained_alongside`` writes an automatic retain to the caller's own slot
    instead of the shared one, for a caller that arrived while another client's
    automatic retain holds the shared slot (:func:`is_another_clients_retain`).
    Only a retain may go there: a decision that routes work away always
    replaces the shared receipt, because it binds everyone.

    ``stage_record`` is the router's current view of the stage, already
    checked by the caller for ownership at the expected revision; this
    function re-checks the fields it copies so a receipt never describes a
    stage that is not owned. ``repo`` must be an existing absolute
    directory inside a repository (any path inside it keys to the same
    receipt).
    """
    if caller not in CLIENTS:
        raise RoutingError("caller_invalid")
    if not isinstance(repo, str) or not os.path.isabs(repo) or not os.path.isdir(repo):
        raise RoutingError("repo_invalid")
    repo_root = repo_key(repo)
    if repo_root is None:
        raise RoutingError("repo_not_a_repository")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON:
        raise RoutingError("reason_invalid")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) \
            or not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise RoutingError("ttl_invalid")
    if stage_record.get("state") != "owned" or not stage_record.get("owner_id") \
            or stage_record.get("owner_route") not in ("claude", "codex", "gemini", "local"):
        raise RoutingError("execution_stage_binding_invalid")
    if handoff_has_no_builder(caller, stage_record["owner_route"]):
        raise RoutingError(delegation.BUILD_UNAVAILABLE_ON_WINDOWS)
    now = float(clock())
    if not math.isfinite(now):
        raise RoutingError("clock_invalid")
    valid_until = now + ttl_seconds
    lease_until = stage_record.get("lease_until")
    if isinstance(lease_until, (int, float)) and not isinstance(lease_until, bool):
        if not math.isfinite(float(lease_until)):
            raise RoutingError("execution_stage_binding_invalid")
        valid_until = min(valid_until, float(lease_until))
    if valid_until <= now:
        raise RoutingError("stage_lease_expired")
    receipt = {
        "version": RECEIPT_VERSION,
        "repo": repo_root,
        "item_id": stage_record["item_id"],
        "stage": stage_record["stage"],
        "owner_id": stage_record["owner_id"],
        "owner_route": stage_record["owner_route"],
        "stage_revision": stage_record["revision"],
        "decision": route_decision(caller, stage_record["owner_route"]),
        "reason": reason.strip(),
        "caller": caller,
        "decided_at": now,
        "valid_until": valid_until,
    }
    # A receipt written by the automatic policy carries the code it decided
    # under and the inputs it saw, so the decision can be re-derived rather
    # than taken on trust. A receipt written by an agent calling
    # routing_decide carries neither, and the absent ``automatic`` flag is
    # how an audit tells the two apart.
    if automatic:
        receipt["automatic"] = True
    if code is not None:
        receipt["code"] = code
    if considered is not None:
        receipt["considered"] = considered
    if policy_fingerprint is not None:
        receipt["policy_fingerprint"] = policy_fingerprint
    if capacity_fingerprint is not None:
        receipt["capacity_fingerprint"] = capacity_fingerprint
    if retained_alongside:
        if not automatic or receipt["decision"] != "self" \
                or not str(code or "").startswith("retained_"):
            raise RoutingError("retained_alongside_invalid")
        receipt["retained_alongside"] = True
    # The audit line first: a receipt that exists is always accounted for,
    # while an audit line without a receipt is only a decision that failed
    # to take effect.
    store.append_ledger(os.path.join(receipt_dir(state_root), AUDIT_LEDGER),
                        {"event": "routing_decided", **receipt})
    store.atomic_write_json(
        receipt_path(state_root, repo_root, caller if retained_alongside else None), receipt)
    return receipt


def read_receipt(state_root: str, repo: str,
                 retained_by: str | None = None, *, grace: bool = True) -> dict[str, Any] | None:
    """The receipt for ``repo`` or None; ValueError for one that is not a receipt.

    ``retained_by`` reads that client's own retain slot rather than the shared
    receipt. A document there must be exactly what ``record_decision`` puts
    there -- that client's automatic retain -- or it is not a receipt.

    Reads through ``store.read_json_atomic`` rather than an ``os.path.exists``
    check followed by a separate open. ``atomic_write_json`` replaces this
    file with ``os.replace``, which on Windows is not the clean swap it is on
    POSIX: a reader can arrive in the instant there is no file, or be refused
    for a sharing violation while the replace is in flight, and both surface
    as ``OSError`` rather than "no receipt yet". ``read_json_atomic`` retries
    across that window and only raises once a receipt is genuinely absent, at
    which point this function reports that the ordinary way, as ``None``,
    rather than letting an in-flight replace look like a caller-visible crash.
    A corrupt document still fails immediately: only ``OSError`` is retried.

    On Windows a handoff to another assistant reads as no receipt: an earlier
    version may have left one, and nobody there can do the work it names.
    """
    path = receipt_path(state_root, repo, retained_by)
    try:
        # ``grace=False`` is for a reader that holds the repository's
        # decision lock: every writer holds it too, so no replace can be in
        # flight and a missing file is genuinely absent. Skipping the retry
        # window there saves a second per missing receipt, which the hook's
        # time budget needs (see ``JUDGMENT_BUDGET_SECONDS``).
        loaded = store.read_json_atomic(path) if grace else store.read_json(path)
    except FileNotFoundError:
        return None
    # Any other OSError (a permission refusal or I/O error that outlasted the
    # retry window) propagates. Read as "no receipt", it let the automatic
    # decision replace a receipt nobody could read and then allow the call,
    # which is fail-open. The gate turns it into gate_state_unavailable.
    if retained_by is not None and not (
            isinstance(loaded, dict) and loaded.get("retained_alongside") is True
            and loaded.get("automatic") is True and loaded.get("caller") == retained_by
            and loaded.get("owner_route") == retained_by and loaded.get("decision") == "self"
            and str(loaded.get("code", "")).startswith("retained_")):
        raise ValueError("routing receipt is not one this gate wrote")
    if retained_by is None and isinstance(loaded, dict) and "retained_alongside" in loaded:
        # A per-client retain copied into the shared slot would bind the other
        # client again, which is the defect the slot exists to remove.
        raise ValueError("routing receipt is not one this gate wrote")
    valid_until = loaded.get("valid_until") if isinstance(loaded, dict) else None
    if not isinstance(loaded, dict) or loaded.get("version") != RECEIPT_VERSION \
            or not isinstance(valid_until, (int, float)) or isinstance(valid_until, bool) \
            or not math.isfinite(float(valid_until)) \
            or loaded.get("owner_route") not in ("claude", "codex", "gemini", "local") \
            or loaded.get("repo") != os.path.realpath(repo) \
            or not isinstance(loaded.get("item_id"), str) or not isinstance(loaded.get("stage"), str) \
            or not isinstance(loaded.get("owner_id"), str) \
            or not isinstance(loaded.get("stage_revision"), int) or isinstance(loaded.get("stage_revision"), bool):
        raise ValueError("routing receipt is not one this gate wrote")
    if handoff_has_no_builder(loaded.get("caller"), loaded["owner_route"]):
        return None
    return loaded


def _sqlite_uri_path(path: str) -> str:
    """A filesystem path as the path part of a SQLite ``file:`` URI.

    Percent first, and that ordering is the fix: SQLite percent-decodes the
    path, so a directory named ``App%20Data`` was rewritten and the open
    failed with "unable to open database file". Escaping percent after the
    question mark and hash would have mangled this function's own escapes.

    The consequence was fail-closed and unusable: ``stage_binding`` returned
    ``stage_db_unavailable``, which denies every gated call in both clients,
    and ``capacity_digest`` returned None.
    """
    return (os.path.realpath(path).replace("%", "%25")
            .replace("?", "%3F").replace("#", "%23"))


def capacity_digest(capacity_db: str, now: float, *,
                    override_dir: Any = None, override_owner_uid: int = 0,
                    override_trust_root: Any = None) -> str | None:
    """The capacity fingerprint as the hook sees it, or None if unreadable.

    Read-only, like :func:`stage_binding`: the hook never writes the router's
    state. ``None`` on an unreadable table on purpose, and it means "do not
    re-decide over this": an unreadable router is an infrastructure failure
    that ``stage_binding`` turns into a deny, and a decision made without the
    ledger would be worse than the stale one.

    Takes no client, deliberately. See :func:`capacity_router.capacity_fingerprint`
    for the livelock that a client-relative version caused.
    """
    uri = "file:" + _sqlite_uri_path(capacity_db) + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("SELECT * FROM capacity")]
        suspensions = live_ceiling_suspensions(db, now)
    except sqlite3.Error:
        return None
    finally:
        db.close()
    enforced = enforced_ceiling_routes(
        suspensions.values(),
        now,
        override_dir=override_dir,
        override_owner_uid=override_owner_uid,
        override_trust_root=override_trust_root,
    )
    return capacity_fingerprint(rows, now, enforced=enforced)


_STAGE_OWNER_EXPIRED = "stage_owner_expired"


def _receipt_repair_advice(receipt: dict[str, Any], automatic_on: bool) -> str:
    if str(receipt.get("owner_id", "")).strip().casefold().startswith("gate-auto:"):
        return ("Retry automatic routing to replace this stage" if automatic_on else
                "Enable automatic routing to renew or replace this stage")
    return "Claim or renew the stage (stage_renew), then call routing_decide again"


def stage_binding(capacity_db: str, receipt: dict[str, Any], now: float) -> str | None:
    """None when the stage router still shows the receipt's stage owned by
    the receipt's owner on its route with an unexpired lease; otherwise the
    code naming what changed. The revision is not compared: a renewal bumps
    it without changing who owns the stage. The database is opened
    read-only: the hook never writes the router's state. An unreadable
    database is ``stage_db_unavailable`` (a deny, fail closed). An expired
    or non-finite owned row returns the internal ``stage_owner_expired``
    marker: it is not an ownership assertion and therefore cannot keep
    routing work to its old owner."""
    uri = "file:" + _sqlite_uri_path(capacity_db) + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        return "stage_db_unavailable"
    try:
        db.row_factory = sqlite3.Row
        columns = {row["name"] for row in db.execute("PRAGMA table_info(stages)")}
        archived = "archived_at" if "archived_at" in columns else "NULL AS archived_at"
        row = db.execute("SELECT state, owner_id, owner_route, revision, lease_until, " + archived + " FROM stages "
                         "WHERE item_id=? AND stage=?", (receipt["item_id"], receipt["stage"])).fetchone()
        superseded = (row is not None
                      and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
                      and stage_superseded(db, receipt["item_id"], receipt["stage"]))
    except sqlite3.Error:
        return "stage_db_unavailable"
    finally:
        db.close()
    if row is None:
        return "stage_not_found"
    # A stage the work was routed away from stays open for its owner, but no
    # receipt speaks for it until a decision takes it up again.
    if row["state"] != "owned" or row["archived_at"] is not None or superseded:
        return "stage_not_owned"
    if row["owner_id"] != receipt["owner_id"] or row["owner_route"] != receipt["owner_route"]:
        return "stage_reassigned"
    lease = row["lease_until"]
    if not isinstance(lease, (int, float)) or not math.isfinite(float(lease)) or float(lease) <= now:
        return _STAGE_OWNER_EXPIRED
    return None


def _digest_job_state(local_queue_root: str, job_id: str) -> "dict[str, Any] | None":
    """A digest job's own ``status``/``error``, read directly from the local
    queue's database, read-only, the same way :func:`stage_binding` reads the
    stage router's. The hook must never construct ``LocalQueue`` itself:
    that class's constructor creates the queue's directory and tables as a
    side effect, which a call that only judges a ``Read`` must not do.

    None when the database or the job cannot be read; the read gate treats
    that as "not yet confirmed complete" rather than as evidence either way
    (see the read gate's own judgment), the same fail-closed posture
    ``stage_db_unavailable`` already carries for the write gate.
    """
    if not job_id:
        return None
    database = os.path.join(local_queue_root, "localq.sqlite3")
    uri = "file:" + _sqlite_uri_path(database) + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        return None
    try:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT status, error FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    if row is None:
        return None
    return {"status": row["status"], "error": row["error"]}


#: SQLite keeps its journal beside the database; replacing one is replacing the store.
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def protected_paths(state_root: str, config_path: str | None, home: str,
                    capacity_db: str | None = None,
                    local_queue_root: str | None = None) -> tuple[str, ...]:
    """The gate's own state, the stage router's database (with its SQLite
    sidecars), and the files that install or disable the hook. An editing
    tool aimed under any of these is refused whatever repository they are
    in, so a client cannot write itself a receipt, replace the database the
    live check trusts, or unhook itself with a covered tool.

    ``local_queue_root``, when given, adds the local queue's own database
    (``localq.sqlite3``), the automatic intake's routing database
    (``routing.sqlite3``), and the service heartbeat (``runtime-state.json``)
    the read gate's readiness check trusts. Named as specific files, exactly
    as ``capacity_db`` is, not the whole directory: a client that could
    forge or age the heartbeat could force ``local_first``'s readiness check
    to waive on demand and read a gated file without ever digesting it,
    which is the mirror image of the escape a forged capacity row would
    have been for the write gate.
    """
    paths = [state_root]
    if config_path:
        paths.append(config_path)
    if capacity_db:
        paths.append(capacity_db)
        paths.extend(capacity_db + suffix for suffix in _SQLITE_SIDECARS)
    if local_queue_root:
        for name in ("localq.sqlite3", "routing.sqlite3"):
            full = os.path.join(local_queue_root, name)
            paths.append(full)
            paths.extend(full + suffix for suffix in _SQLITE_SIDECARS)
        paths.append(os.path.join(local_queue_root, "runtime-state.json"))
    paths.extend(install_paths(home).values())
    paths.append(python_runtime.record_path(home))
    return tuple(sorted({os.path.realpath(path) for path in paths}))


def _under(path: str, root: str) -> bool:
    r"""Whether ``path`` is ``root`` or inside it.

    Both sides go through ``os.path.normcase``, which is a no-op on POSIX and
    on Windows lowercases and turns ``/`` into ``\``. Windows paths are
    case-insensitive and accept either separator, so without it a protected
    path named in a different case, or with forward slashes, compared unequal
    to the same path and the protected-path rule did not fire. The comparison
    stays exact on POSIX, where ``/etc/Passwd`` really is a different file
    from ``/etc/passwd``.

    Both sides also go through ``os.path.realpath``. Only ``path`` did, and
    that asymmetry was an undocumented precondition on every caller: a root
    that had not been resolved compared unequal to the same directory reached
    through a symlink, or, on Windows, through a short 8.3 name, which is the
    form ``tempfile.gettempdir`` can return. ``protected_paths`` happened to
    resolve its roots, so production was correct by coincidence rather than
    by construction. A predicate this one is the wrong place for a
    precondition nobody states.
    """
    real = os.path.normcase(os.path.realpath(path))
    root = os.path.normcase(os.path.realpath(root))
    return real == root or real.startswith(root.rstrip(os.sep) + os.sep)


#: Commands that act on a directory as a whole, so naming an ancestor of a
#: protected path reaches the protected path.
_TREE_VERBS = re.compile(
    r"(^|[\s;&|('\"])(rm|mv|cp|rsync|rmdir|shred|ln|chmod|chown|dd|truncate|tar|unzip|zip|"
    r"git\s+clean|git\s+worktree|find"
    # The Windows half, for the same reason it was added to the write
    # patterns: naming an ancestor of a protected path reaches the protected
    # path, and `rd /s` does that just as `rm -r` does.
    r"|(?i:del|erase|rd|move|copy|xcopy|robocopy|ren|rename|mklink|attrib|icacls|"
    r"takeown|Remove-Item|Copy-Item|Move-Item|Rename-Item|Set-Acl))(\s|$)")


def _reaches(path: str, root: str, *, through_ancestors: bool) -> bool:
    """Whether a write at ``path`` touches ``root``: the path is the root or
    below it, or (for commands that act on whole trees) the path is a
    directory above the root."""
    if _under(path, root):
        return True
    return through_ancestors and _under(root, os.path.realpath(path))


#: Programs whose command argument is another command to read.
#:
#: The POSIX names were the whole list, and on Windows that left three
#: ordinary spellings unread, each of them a way past the protected-path rule.
#: Reproduced with ntpath in place: ``bash.exe -c "rm -rf C:/Users/me/
#: .agent-bridge"`` was ALLOWED where the identical ``bash -c`` was refused,
#: because the basename still carried ``.exe``; ``powershell -Command "..."``
#: and ``cmd /c "..."`` were allowed because neither the program nor the flag
#: was recognised at all. Claude Code's Bash tool on Windows runs through Git
#: for Windows, so these are the spellings that actually occur there.
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish",
                     "cmd", "powershell", "pwsh"})
#: Extensions Windows appends to an executable, stripped before matching the
#: name above. PATHEXT holds more; these are the ones a shell is spelled with.
_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")
#: ``sh -c`` and the Windows equivalents: ``cmd /c`` and ``/k``, PowerShell's
#: ``-Command`` and ``-EncodedCommand``. Case-insensitive, because Windows
#: flags are. ``-File`` is deliberately absent: it names a script to run, not
#: a command to read, so recursing into it would be reading a path as a
#: command.
_SHELL_COMMAND_FLAGS = re.compile(
    r"^(?:-[a-zA-Z]*c[a-zA-Z]*|[-/](?i:c|k|command|encodedcommand))$")


def _program_name(word: str) -> str:
    """The basename of ``word`` with any Windows executable suffix removed."""
    name = os.path.basename(word)
    lowered = name.lower()
    for suffix in _EXECUTABLE_SUFFIXES:
        if lowered.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _shell_words(command: str) -> list[str]:
    """Split a command the way its shell would, keeping backslashes on
    Windows. Non-POSIX ``shlex`` does not protect a space inside a quote
    that opens mid-word (``--flag='a b'``), so both platforms use the POSIX
    lexer; on Windows the backslash is a path separator, not an escape."""
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""
    try:
        return list(lexer)
    except ValueError:
        return command.split()


def _command_paths(command: str, cwd: str) -> list[str]:
    """Every operand of a shell command, resolved against ``cwd``: absolute
    and relative paths alike (a bare ``build`` is ``cwd/build``), the value
    of ``--flag=path``, the parts of ``a:b``, and the target of ``>out``.
    Quoting is undone where the shell would, so a quoted path with spaces
    stays one path; only the string handed to ``sh -c`` (or another shell's
    ``-c``) is read as a nested command. A flag without a value and the
    shell operators are dropped; a flag's inline value (``--git-dir=path``,
    ``--directory=path``) is kept. Command names resolve under ``cwd`` too, which
    changes nothing for the repository they are in. A best-effort reading,
    used to bind a write to the repositories it names and to refuse writes
    aimed at protected locations."""
    words = _shell_words(command)
    found: list[str] = []
    previous: list[str] = []
    for word in words:
        raw = word
        word = word.strip("'\"")
        nested = (len(previous) >= 2 and _SHELL_COMMAND_FLAGS.match(previous[-1])
                  and _program_name(previous[-2]).lower() in _SHELLS)
        # A shell's own command flag names nothing. ``/c`` looks like a path
        # on Windows and ``-c`` does not look like one anywhere, so only the
        # Windows spelling caused trouble, and it caused plenty: translated as
        # a drive it became ``C:\``, an ancestor of every protected path, so
        # every ``cmd /c`` carrying a tree verb was refused.
        # ``bool(...)`` is load-bearing, and leaving it out cost the command
        # name out of every parsed command. ``A and B`` returns A itself when
        # A is falsy, A here was the empty ``previous`` list, and the very
        # next line appends to that same object: so this name *was*
        # ``previous``, and by the time it was tested it held one word and was
        # truthy. Every command's own program name was skipped, and 88 gate
        # tests and the 559-check suite all passed anyway.
        consumed_flag = bool(previous and _SHELL_COMMAND_FLAGS.match(word)
                             and _program_name(previous[-1]).lower() in _SHELLS)
        previous.append(raw)
        if nested:
            found.extend(_command_paths(word, cwd))
            continue
        if consumed_flag:
            continue
        word = word.lstrip("<>&|;")
        if not word or word in ("&&", "||", "|", ";", "&", ">", ">>", "<"):
            continue
        if word.startswith("-"):
            if "=" not in word:
                continue                                  # a bare flag names nothing
            word = word.split("=", 1)[1]                  # ``--flag=path`` names its value
        candidates = [word]
        if "=" in word:
            candidates.append(word.split("=", 1)[1])
        # ``a:b`` can be two operands on POSIX, so it is split there. Not on
        # Windows, where a colon is only ever a drive specification or an NTFS
        # stream name, and where splitting severed the drive letter out of any
        # path not at the start of the word. Reproduced: the nested command in
        # ``cmd /c "del C:/Users/me/.agent-bridge/routing/x.json"`` produced a
        # candidate with the drive gone, so the protected-path rule missed it.
        if os.name != "nt" and ":" in word and not re.match(r"^[A-Za-z]:[\\/]", word):
            candidates.extend(word.split(":"))
        for part in candidates:
            part = part.strip("'\"")
            if not part:
                continue
            expanded = _windows_drive_path(os.path.expanduser(part))
            # A forward slash always, not ``os.path.join``: this module's
            # documented contract for this function is a POSIX-style path
            # (see the docstring's own examples), and ``os.path.join`` on
            # Windows joins with a backslash instead, which any caller
            # comparing this output directly (rather than through ``_under``,
            # which normalizes separators itself) would read as a different
            # path than the one named.
            #
            # Already-rooted is judged by a leading separator, not
            # ``os.path.isabs``: ``ntpath.isabs("/tmp/x")`` is False on
            # Python 3.11 and True on 3.13 (a stdlib behavior change, not a
            # host difference), so a Windows CI job on one and not the other
            # is proof this must not gate on it. A leading ``/`` or ``\\`` is
            # what every candidate this function ever sees actually looks
            # like when it is already rooted; drive-letter paths take the
            # other branch below since ``os.path.isabs`` does agree on those
            # across versions.
            rooted = os.path.isabs(expanded) or expanded.startswith(("/", "\\"))
            found.append(expanded if rooted else f"{cwd.rstrip('/')}/{expanded}")
    return found


#: ``/c/Users/...`` and ``/cygdrive/c/Users/...``, the two ways a POSIX-style
#: shell on Windows spells a drive.
_MSYS_DRIVE = re.compile(r"^/{1,2}(?:cygdrive/)?([A-Za-z])(?=/)")


def _windows_drive_path(path: str) -> str:
    r"""``/c/Users/me`` as ``C:\Users\me``, on Windows only.

    Claude Code's Bash tool on Windows runs through Git for Windows, so this
    is the spelling that shell produces and accepts. ``ntpath.isabs`` calls
    ``/c/Users/me`` absolute, so the value was kept verbatim and later
    resolved against whatever the current drive happened to be, giving
    ``C:\c\Users\me``: a different directory, so the protected-path rule did
    not fire. Reproduced: ``rm -rf /c/Users/me/.agent-bridge`` was allowed
    where all three Windows spellings of the same directory were refused.

    A translation, not a validation. On POSIX ``/c/Users/me`` really is that
    path and comes back untouched.
    """
    if os.name != "nt":
        return path
    match = _MSYS_DRIVE.match(path)
    if match is None:
        return path
    remainder = path[match.end():]
    return match.group(1).upper() + ":\\" + remainder.lstrip("/").replace("/", "\\")


def list_receipts(state_root: str) -> list[dict[str, Any]]:
    directory = receipt_dir(state_root)
    if not os.path.isdir(directory):
        return []
    out = []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        try:
            loaded = store.read_json(os.path.join(directory, name))
        except (OSError, ValueError):
            out.append({"file": name, "error": "unreadable"})
            continue
        out.append(loaded if isinstance(loaded, dict) else {"file": name, "error": "not an object"})
    return out


# ---------------------------------------------------------------- judgment


def patch_paths(text: str) -> list[str]:
    """Every file an ``apply_patch`` body names."""
    paths = []
    for match in _PATCH_FILE.finditer(text):
        value = match.group(1) or match.group(2)
        if value:
            paths.append(value)
    return paths


def _git_tag_writes(command: str) -> bool:
    try:
        for pos in _git_option_ends(command):
            match = _GIT_TAG_VERB.match(command, pos)
            if match is None:
                continue
            rest = (match.group("rest") or "").strip()
            if not rest:
                continue                       # bare ``git tag`` lists
            words = rest.split()
            if any(word == flag or word.startswith(flag + "=") or (flag == "-n" and word.startswith("-n"))
                   for word in words for flag in _GIT_TAG_READ_FLAGS):
                continue
            return True
    except _GitScanBudget:
        return True
    return False


def _formatter_writes(command: str) -> bool:
    return bool(_FORMATTERS.search(command)) and not _FORMATTER_REPORT_ONLY.search(command)


def _git_worktree_writes(command: str) -> bool:
    """Only listing and a dry run of prune are read-shaped worktree calls."""
    try:
        for pos in _git_option_ends(command):
            match = _GIT_WORKTREE_VERB.match(command, pos)
            if match is None:
                continue
            tail = re.split(r"[;&|<>\r\n]", command[match.end():], maxsplit=1)[0]
            try:
                words = shlex.split(tail, posix=True)
            except ValueError:
                return True
            if not words:
                return True
            if words[0] == "list":
                continue
            if words[0] == "prune" and any(
                    word == "--dry-run" or word.startswith("--dry-run=")
                    or (word.startswith("-") and not word.startswith("--") and "n" in word[1:])
                    for word in words[1:]):
                continue
            return True
    except _GitScanBudget:
        return True
    return False


# Keep operators separate from literal arguments. Unlike splitting raw text,
# this does not turn prose in a JSON string or commit message into commands.
_SHELL_TOKEN = re.compile(
    r'''(?:'[^']*'|"(?:\\.|[^"\\])*"|\\[^\n]|[^\s;&|<>()'"\\])+|[;&|<>()]+|\n''')


#: Options that make a known reader run the program named in their value, as
#: (full name, shortest spelling accepted). Git takes any unambiguous prefix
#: of a long option; rg and bat take none.
_READER_PROGRAM_OPTIONS = {
    "rg": (("--pre", "--pre"), ("--hostname-bin", "--hostname-bin")),
    "bat": (("--pager", "--pager"),),
    "git difftool": (("--extcmd", "--e"),),
    "git ls-remote": (("--upload-pack", "--u"), ("--exec", "--exe")),
    "git fetch-pack": (("--upload-pack", "--u"), ("--exec", "--exe")),
    "git send-pack": (("--receive-pack", "--rec"), ("--exec", "--e")),
    "git archive": (("--exec", "--e"),),
    "git grep": (("--open-files-in-pager", "--op"),),
}
#: Options whose next word is text to search for, not another option.
_READER_TEXT_OPTIONS = {
    "rg": re.compile(r"-(?:(?![ABCEMTdefgjmrt])[A-Za-z0-9.])*[ABCEMTdefgjmrt]"
                     r"|--(regexp|file|i?glob|replace)"),
    "git grep": re.compile(r"-(?:(?![efABCm])[A-Za-z0-9])*[efABCm]"),
    "less": re.compile(r"-(?:(?![DOPTbhjkoptxyz])[A-Za-z])*[OPTopt]|--(pattern|prompt|tag)"),
}
#: less -k, alone or in a flag cluster, but not a k inside another option's
#: value: ``-pcheck`` searches for text.
_LESS_KEY_FILE = re.compile(r"-(?:(?![DOPTbhjkoptxyz])[A-Za-z])*k|--lesskey")
#: The short spelling of a program option, alone or ending a flag cluster.
_READER_PROGRAM_FLAGS = {
    "git grep": re.compile(r"-(?:(?![efABCm])[A-Za-z0-9])*?O(.*)", re.S),
    "git difftool": re.compile(r"-[ygd]*x(.*)", re.S),
}
#: Global git options whose value is the next word, so that the value is not
#: mistaken for the subcommand.
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                "--config-env", "--super-prefix", "--attr-source"})


def _less_program(text: str) -> list[str]:
    """The shell command in a less ``+cmd``, if there is one.

    ``!`` and ``#`` start a shell and ``|m`` pipes to one, but not inside a
    search: ``+/rm|mv`` looks for text.
    """
    found = []
    for line in re.split(r"[\r\n]", text):
        match = re.match(r"[^/?&!#|]*(?:[!#]|\|.)(.*)", line)
        if match:
            found.append(match.group(1).strip())
    return found


def _reader_programs(words: list[str]) -> list[str]:
    """Commands a known reader is being told to run, as shell text.

    ``rg --pre PROG`` and ``git bisect run PROG`` are not reads of PROG, so
    PROG is judged as a command of its own. An empty string means a program
    runs but the command line does not say which one.
    """
    if not words:
        return []
    name, args = _program_name(words[0]).lower(), words[1:]
    if name in {"less", "more"}:
        found = []
        index = 0
        while index < len(args) and args[index] != "--":
            arg = args[index]
            following = args[index + 1] if index + 1 < len(args) else ""
            index += 1
            if arg.startswith("+"):
                found += _less_program(arg.lstrip("+"))
            elif arg.startswith("--cmd"):
                found += _less_program(arg.partition("=")[2] or following)
            elif name == "more" and arg.startswith("-p"):
                # less run as more takes a command here, not a pattern.
                found += _less_program(arg[2:] or following)
            elif _LESS_KEY_FILE.match(arg):
                found.append("")            # key bindings can run anything
            elif name == "less" and _READER_TEXT_OPTIONS["less"].fullmatch(arg):
                index += 1
        return found
    if name == "git":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in _GIT_VALUE_OPTIONS else 1
        if index >= len(args):
            return []
        name, args = "git " + args[index], args[index + 1:]
        if name == "git bisect":
            return [shlex.join(args[1:])] if args[:1] == ["run"] else []
    # These always launch a tool, which configuration may be what names.
    found = [""] if name in {"git difftool", "git mergetool"} else []
    options = _READER_PROGRAM_OPTIONS.get(name, ())
    text_option = _READER_TEXT_OPTIONS.get(name)
    flag = _READER_PROGRAM_FLAGS.get(name)
    index = 0
    while index < len(args) and args[index] != "--":
        arg = args[index]
        following = args[index + 1] if index + 1 < len(args) else ""
        option, equals, value = arg.partition("=")
        short = flag.fullmatch(arg) if flag is not None else None
        if any(full.startswith(option) and option.startswith(least) for full, least in options):
            # git grep's pager is optional, so only ``=`` can supply it.
            found.append(value if equals or name == "git grep" else following)
        elif short is not None:
            found.append(short.group(1) or ("" if name == "git grep" else following))
        elif text_option is not None and text_option.fullmatch(arg):
            index += 1
        index += 1
    return found


def _shell_commands(command: str, *, preserve_quotes: bool = False,
                    separators: list[str] | None = None,
                    keep_reader_programs: bool = False
                    ) -> list[tuple[list[str], list[tuple[str, str]]]] | None:
    """Simple commands and their redirects; None keeps the conservative legacy
    heuristic for syntax we cannot resolve (substitution, eval, here-docs).
    Quoted operators are ordinary arguments. No command is executed here.
    preserve_quotes retains raw arguments for target expansion checks.
    keep_reader_programs returns readers that run a program instead of None,
    for the caller that applies both checks itself.
    """
    commands = []
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    pending = ""
    end = 0
    for match in _SHELL_TOKEN.finditer(command):
        if command[end:match.start()].strip():
            return None
        end = match.end()
        raw = match.group()
        if raw in ("(", ")", "<<", "<<-", "<<<"):
            return None
        # Expansion can contain executable syntax even inside double quotes.
        executable = re.sub(r"'[^']*'", "", raw)
        if "$" in executable or "`" in executable:
            return None
        if raw in _COMMAND_SEPARATORS or raw == "\n":
            if pending:
                return None
            commands.append((words, redirects))
            if separators is not None:
                separators.append(raw)
            words, redirects = [], []
        elif raw in ("<", ">", ">>", "<>", ">|", "&>", "&>>", ">&", "<&"):
            if pending:
                return None
            # A numeric file descriptor immediately before an operator is
            # shell syntax, not a path or program name.
            if words and words[-1].isdigit() and match.start() > 0 \
                    and command[match.start() - 1].isdigit():
                words.pop()
            pending = raw
        elif re.fullmatch(r"[;&|<>()]+", raw):
            return None
        else:
            decoded = _shell_words(raw)
            if len(decoded) != 1:
                return None
            word = decoded[0]
            if pending:
                if pending not in (">&", "<&") or not (word.isdigit() or word == "-"):
                    redirects.append((pending, raw if preserve_quotes else word))
                pending = ""
            else:
                words.append(raw if preserve_quotes else word)
    if command[end:].strip() or pending:
        return None
    commands.append((words, redirects))
    for command_words, _ in commands:
        words = ([_shell_words(word)[0] for word in command_words]
                 if preserve_quotes else command_words)
        if not words:
            continue
        name = _program_name(words[0]).lower()
        if (_ENV_ASSIGNMENT.match(words[0]) or name in {
                "eval", "env", "command", "exec", "sudo", "doas", "xargs",
                "timeout", "nice", "nohup", "source", ".", "call"}
                or (name == "find" and any(word in {"-exec", "-execdir", "-ok", "-okdir"}
                                           for word in words[1:]))
                or (not keep_reader_programs and _reader_programs(words))
                or (name in _SHELLS and not any(_SHELL_COMMAND_FLAGS.match(word)
                                               for word in words[1:]))):
            return None
        # An unknown program may be a command wrapper (for example `time
        # rm ...`). Keep the old scan for it; only known literal readers
        # and directly recognized writers get the precise argument path.
        literal = {"echo", "printf", "grep", "egrep", "fgrep", "rg", "shasum",
                   "sha256sum", "sha512sum", "sha1sum", "md5sum", "md5", "cksum",
                   "git", "ls", "dir", "cat", "less", "more", "bat", "head", "tail",
                   "wc", "pwd", "type", "get-content", "get-childitem", "where",
                   "findstr", "test", "true", "false", "cd"}
        if name not in literal and name not in _SHELLS and not _simple_shell_writes(words):
            return None
    return commands


def _shell_target_expands(raw: str) -> bool:
    """Whether a raw target contains unquoted shell glob/brace expansion.

    Inspect before decoding quotes: a quoted or escaped wildcard is literal.
    We do not expand patterns against today's filesystem, since execution may
    see different entries. The caller must use the conservative operand scan.
    """
    quoted = r'''('[^']*'|"(?:\\.|[^"\\])*")'''
    if os.name != "nt":
        quoted += r"|\\."
    unquoted = re.sub(quoted, "", raw)
    return (any(char in unquoted for char in "*?[")
            or re.search(r"\{[^{}]*(?:,|\.\.)[^{}]*\}", unquoted) is not None)


def _simple_shell_writes(words: list[str]) -> bool:
    if not words:
        return False
    name = _program_name(words[0])
    if name.lower() in _SHELLS:
        for index, word in enumerate(words[1:], 1):
            if _SHELL_COMMAND_FLAGS.match(word) and index + 1 < len(words):
                return shell_writes(" ".join(words[index + 1:]))
    # Only a program at command position can be a write verb. Preserve
    # argument boundaries for git/tar option parsing, and never scan prose
    # for another command name.
    normalized = [name]
    for word in words[1:]:
        if name == "git" and word.startswith(("-C", "-c")) and len(word) > 2:
            normalized.extend((word[:2], word[2:]))
        else:
            normalized.append(word)
    if name == "git":
        index = 1
        while index < len(normalized):
            word = normalized[index]
            if word == "-C":
                index += 2
                continue
            if word in {"--no-pager", "--paginate"}:
                index += 1
                continue
            # Config can replace a subcommand with an alias or select hooks
            # and helpers; an executable override is equally opaque.
            if word == "-c" or word.startswith("--exec"):
                return True
            break
    text = " ".join(word.split("=", 1)[0] + "=" + shlex.quote(word.split("=", 1)[1])
                    if word.startswith("--") and "=" in word else shlex.quote(word)
                    for word in normalized)
    # The specialized scanners search text. Quoted search text in established
    # readers must not become a write verb. Preserve the conservative scan for
    # unrecognized global options and operations.
    git_reader = (name == "git" and index < len(normalized) and normalized[index] in {
        "log", "status", "diff", "show", "grep", "ls-files", "ls-tree", "rev-parse"})
    return (any(pattern.match(text) for pattern in _WRITE_PATTERNS)
            or (name == "git" and not git_reader
                and (_git_worktree_writes(text) or _git_tag_writes(text)))
            or (bool(_FORMATTERS.match(text)) and _formatter_writes(text))
            or (name.lower().startswith(("agent-bridge-", "setup_bridge", "python"))
                and _launches_bridge(text)))


def _shell_write_targets(command: str, cwd: str) -> list[tuple[str, bool]] | None:
    """Resolved mutation targets and whether each can affect a whole tree.

    Copy sources and read-only invocations never contribute targets. Unknown
    writers keep the old conservative operand scan, scoped to that command.
    None means the caller must retain the legacy whole-command check.
    """
    records = literal_records.targets(command)
    if records is not None:
        return [(path, False) for path in records]
    separators: list[str] = []
    commands = _shell_commands(command, preserve_quotes=True, separators=separators)
    if commands is None:
        return None
    targets: list[tuple[str, bool]] = []
    current = cwd
    unresolved = False

    def add(word: str, raw: str, tree: bool = False) -> None:
        nonlocal unresolved
        unresolved |= _shell_target_expands(raw)
        targets.extend((path, tree) for path in _command_paths(shlex.quote(word), current))

    for command_index, (raw_words, redirects) in enumerate(commands):
        words = [_shell_words(raw)[0] for raw in raw_words]
        for operator, target in redirects:
            if operator != "<" and _shell_words(target)[0] != "/dev/null":
                add(_shell_words(target)[0], target)
        if not words:
            continue
        name = _program_name(words[0]).lower()
        if name in _SHELLS:
            for index, word in enumerate(words[1:], 1):
                if _SHELL_COMMAND_FLAGS.match(word) and index + 1 < len(words):
                    nested = _shell_write_targets(" ".join(words[index + 1:]), current)
                    if nested is None:
                        return None
                    targets.extend(nested)
                    break
            continue
        if name == "cd":
            # A pipeline member cannot change the parent shell's directory.
            # Across any other non-&& separator, a later command can run even
            # if this cd failed. Keep the conservative whole-command scan.
            if ((command_index and separators[command_index - 1] == "|")
                    or any(separator != "&&" for separator in separators[command_index:])):
                return None
            if len(words) != 2 or _shell_target_expands(raw_words[1]):
                return None
            resolved = _command_paths(shlex.quote(words[1]), current)
            if len(resolved) != 1:
                return None
            current = resolved[0]
            continue
        if not _simple_shell_writes(words):
            continue
        args = words[1:]
        raw_args = raw_words[1:]
        if name in {"cp", "copy", "xcopy", "robocopy"}:
            # POSIX -t/--target-directory names the destination, including
            # the attached spelling. Other unknown long options fall back
            # rather than guessing which following word is an operand.
            operands = []
            destination = None
            raw_destination = ""
            index = 0
            while index < len(args):
                word = args[index]
                if word == "--target-directory" and index + 1 < len(args):
                    index += 1
                    destination = args[index]
                    raw_destination = raw_args[index]
                elif word.startswith("--target-directory="):
                    destination = word.split("=", 1)[1]
                    raw_destination = raw_args[index]
                elif word == "--":
                    operands.extend(zip(args[index + 1:], raw_args[index + 1:]))
                    break
                elif word.startswith("--") and word not in {
                        "--recursive", "--force", "--archive", "--no-clobber",
                        "--preserve", "--remove-destination", "--verbose"}:
                    return None
                elif word.startswith("-") and not word.startswith("--"):
                    # Only known flag-only short options may precede -t in a
                    # cluster. -t consumes the rest of the word or the next
                    # argument. Unknown/value-taking options (e.g. -S) retain
                    # the base scan instead of guessing at the destination.
                    for offset, option in enumerate(word[1:], 2):
                        if option == "t":
                            destination = word[offset:]
                            raw_destination = raw_args[index]
                            if not destination:
                                index += 1
                                if index >= len(args):
                                    return None
                                destination = args[index]
                                raw_destination = raw_args[index]
                            break
                        if option not in "aRrfinpvHLPTduxsl":
                            return None
                elif not word.startswith("-") and not (
                        name != "cp" and re.fullmatch(r"/[A-Za-z]+", word)):
                    operands.append((word, raw_args[index]))
                index += 1
            if destination is None:
                if len(operands) < 2:
                    return None
                destination, raw_destination = operands[1] if name == "robocopy" else operands[-1]
            add(destination, raw_destination, True)
            continue
        if name in {"echo", "printf"}:
            continue                    # only their redirects write
        if name == "git":
            base = current
            git_dir = work_tree = None
            index = 0
            while index < len(args):
                word = args[index]
                if word == "-C" or (word.startswith("-C") and len(word) > 2):
                    raw = raw_args[index]
                    value = word[2:]
                    if not value:
                        index += 1
                        if index >= len(args):
                            return None
                        value, raw = args[index], raw_args[index]
                    if _shell_target_expands(raw):
                        return None
                    resolved = _command_paths(shlex.quote(value), base)
                    if len(resolved) != 1:
                        return None
                    base = resolved[0]
                elif word in {"--git-dir", "--work-tree"} or word.startswith(
                        ("--git-dir=", "--work-tree=")):
                    option, _, value = word.partition("=")
                    raw = raw_args[index]
                    if not value:
                        if "=" in word:
                            return None
                        index += 1
                        if index >= len(args):
                            return None
                        value, raw = args[index], raw_args[index]
                    if _shell_target_expands(raw):
                        return None
                    if option == "--git-dir":
                        git_dir = value
                    else:
                        work_tree = value
                elif word.startswith("-"):
                    # Config overrides and unrecognized global options may
                    # change where or how git writes.
                    return None
                else:
                    break
                index += 1
            if index >= len(args):
                return None
            subcommand = args[index]
            if subcommand in {"checkout", "switch"}:
                # Branch names/revisions are not file destinations. Explicit
                # path operands (and ambiguous checkout operands) still are.
                operands = args[index + 1:]
                raw_operands = raw_args[index + 1:]
                position = 0
                branch = False
                while position < len(operands):
                    operand = operands[position]
                    if operand in {"-b", "-B", "-c", "-C", "--create", "--force-create"}:
                        position += 2
                        branch = True
                        continue
                    if operand == "--":
                        for value, raw in zip(operands[position + 1:], raw_operands[position + 1:]):
                            resolved = _command_paths(shlex.quote(value), base)
                            if _shell_target_expands(raw):
                                return None
                            targets.extend((path, False) for path in resolved)
                        break
                    if not operand.startswith("-") and subcommand == "checkout" and not branch:
                        if _shell_target_expands(raw_operands[position]):
                            return None
                        targets.extend((path, False) for path in
                                       _command_paths(shlex.quote(operand), base))
                    position += 1
            if any(_shell_target_expands(raw) for raw in raw_args[index + 1:]):
                return None
            # Unless both locations are explicit, git may discover its
            # metadata or worktree from the invocation directory.
            if work_tree is None or git_dir is None:
                targets.append((base, False))
            for value in (git_dir, work_tree):
                if value is not None:
                    resolved = _command_paths(shlex.quote(value), base)
                    if len(resolved) != 1:
                        return None
                    targets.append((resolved[0], False))
            if subcommand in {"init", "clone", "worktree", "submodule"}:
                # These can create or modify a second tree outside the repo.
                targets.extend((path, True) for path in
                               _command_paths(shlex.join(args[index + 1:]), base))
            continue
        if any(_shell_target_expands(raw) for raw in raw_words[1:]):
            return None
        targets.append((current, False))
        tree = bool(_TREE_VERBS.match(" ".join([name, *words[1:]])))
        targets.extend((path, tree) for path in _command_paths(shlex.join(words[1:]), current))
    return None if unresolved else targets


def _git_landing_read(command: str) -> bool:
    """Recognize one literal landing invocation, optionally beside old reads.

    This deliberately accepts no quoting, expansion, config overrides or
    wrappers. Unknown options and shell syntax retain the write heuristic.
    Keep mutation detection in _simple_shell_writes so protected-target checks
    still see writes that routing no longer treats as implementation.
    """
    if re.search(r"[^A-Za-z0-9_./:@=+,\- \t&]", command):
        return False
    parts = command.split("&&")
    if any(not part.strip() or "&" in part for part in parts):
        return False
    landing = 0
    for part in parts:
        words = part.split()
        if any(word == "-c" or word.startswith("--exec") for word in words):
            return False
        if _program_name(words[0]) != words[0] or words[0].lower() in _SHELLS:
            return False
        if words[0] == "cd" and (len(words) != 2 or words[1].startswith("-")):
            return False
        args = words[1:] if words[0] == "git" else []
        if args[:1] == ["-C"]:
            if len(args) < 3 or args[1].startswith("-"):
                return False
            args = args[2:]
        safe = False
        if args[:2] == ["merge", "--ff-only"] and len(args) == 3:
            safe = bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_./-]*",
                                     args[2]))
        elif args[:1] == ["pull"]:
            pull_args = [arg for arg in args[1:] if arg not in {"-q", "--quiet"}]
            safe = (pull_args[:1] == ["--ff-only"] and len(pull_args) <= 3
                    and all(not arg.startswith(("-", "+")) for arg in pull_args[1:])
                    and all(":" not in arg for arg in pull_args[2:]))
        elif args[:1] == ["fetch"]:
            # A destination refspec could overwrite a local branch. Accept
            # only an optional remote and source refs, never a destination.
            fetch_args = [arg for arg in args[1:] if arg not in {
                "-q", "--quiet", "-v", "--verbose", "-p", "--prune",
                "--all", "--tags", "--no-tags"}]
            safe = (all(not arg.startswith(("-", "+")) for arg in fetch_args)
                    and all(":" not in arg for arg in fetch_args[1:]))
        if safe:
            landing += 1
        elif _simple_shell_writes(words) or _shell_commands(part) is None:
            return False
        # Git aliases and global options are not established read commands.
        elif words[0] == "git" and (not args or args[0] not in {
                "status", "diff", "log", "show", "rev-parse", "ls-files", "ls-tree",
                "branch", "tag", "worktree"}):
            return False
    return landing == 1


def shell_writes(command: str) -> bool:
    """Whether ``command`` looks like it writes. A heuristic; see the module docstring."""
    if literal_records.targets(command) is not None or literal_records.is_attempt(command):
        return True
    if _git_landing_read(command):
        return False
    commands = _shell_commands(command, keep_reader_programs=True)
    if commands is not None:
        # Keep redirect envelopes for the reader/device check in _judge_write:
        # a null sink does not make an otherwise opaque command read-only.
        # _shell_write_targets omits the null sink itself as a mutation target.
        if any(any(operator != "<" for operator, _ in redirects)
               or _simple_shell_writes(words) for words, redirects in commands):
            return True
        # A reader told to run a program is as much a write as that program.
        # The scan below then still applies, on top of the checks here and
        # not instead of them: it does not flag ``git -c`` or ``/bin/rm``.
        programs = [program for words, _ in commands for program in _reader_programs(words)]
        if not programs:
            return False
        if any(program and shell_writes(program) for program in programs):
            return True
    return (any(pattern.search(command) for pattern in _WRITE_PATTERNS)
            or _launches_bridge(command) or _git_worktree_writes(command)
            or _git_tag_writes(command) or _formatter_writes(command))


def _command_text(tool_input: Any) -> str:
    if isinstance(tool_input, dict):
        value = tool_input.get("command", tool_input.get("cmd", tool_input.get("Command", tool_input.get("CommandLine"))))
    else:
        value = tool_input
    if isinstance(value, list):
        return shlex.join(str(part) for part in value)
    return value if isinstance(value, str) else ""


def _edit_paths(client: str, tool_input: Any, cwd: str) -> list[str]:
    paths = _named_paths(client, tool_input) or [cwd]
    return [path if os.path.isabs(path) else os.path.join(cwd, path) for path in paths]


def _named_paths(client: str, tool_input: Any) -> list[str]:
    """The paths an edit names, as written. Empty when it names none this knows how to read."""
    paths: list[str] = []
    if isinstance(tool_input, dict):
        for key in PATH_FIELDS:
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                paths.append(value)
        for edits in (tool_input.get("edits"), tool_input.get("Edits")):
            for edit in edits if isinstance(edits, list) else ():
                if isinstance(edit, dict):
                    for key in PATH_FIELDS:
                        value = edit.get(key)
                        if isinstance(value, str) and value:
                            paths.append(value)
        if client == "codex":
            for value in tool_input.values():
                if isinstance(value, str) and "*** Begin Patch" in value:
                    paths.extend(patch_paths(value))
    elif isinstance(tool_input, str) and "*** Begin Patch" in tool_input:
        paths.extend(patch_paths(tool_input))
    return paths


def infer_task_type(paths: list[str]) -> str:
    """What kind of work this call is, from what the call can actually show.

    Always ``"implementation"``. Stated as a function rather than a constant
    because the decision needs a task type and this is where it would be
    refined if a host ever gave the hook more than a tool name and a path.

    It is deliberately not ``"mechanical"``, ever. Mechanical work is what the
    local worker takes, and the local worker processes bounded inline text and
    returns a draft: it does not read files, run commands or edit anything
    (``localq.spool``). So routing a file edit to it would produce an intent
    nothing could satisfy. An earlier version of this function guessed
    "mechanical" when every target looked like a test file, which read well
    and was wrong for exactly that reason.

    The consequence, stated plainly rather than hidden: the gate compels a
    routing decision for implementation work, and automatic *local* routing
    happens at the local worker's own entry point (``work_route_local``,
    whose ``AutomaticIntake`` classifies and submits without anyone asking).
    Mechanical text work an assistant simply does in its own context produces
    no tool call, so no local mechanism can intercept it. That is a limit of
    the hook surface, not something an instruction file fixes.
    """
    return "implementation"


def _shell_read_paths(command: str, cwd: str) -> list[str]:
    """The files a whole-file-read command names, excluding the reader
    program's own name. ``_command_paths`` treats a command's own name as an
    operand too (see its docstring): harmless for the write gate's own
    purpose (a bogus "path" that fails the regular-file check downstream and
    changes nothing), but the read gate's event log and digest intent should
    name only the files actually read.

    A previous version excluded it by list position (dropping
    ``_command_paths()[0]``), on the assumption that word is always first.
    Shell redirection can place it elsewhere: ``< a.log cat`` names
    ``a.log`` before ``cat``, so dropping the first entry silently kept the
    program name and discarded the real read target -- a complete, silent
    read-gate bypass for that ordinary POSIX construction. Chaining
    (``cat a.log; cat b.log``) has the same root cause: only the first
    command's name ever fell at position zero, so every later command in
    the chain left its own name behind as a bogus extra "path". Found by
    resolved VALUE at the command-name position instead
    (``_shell_reader_words``, the same scan ``_shell_whole_file_read`` uses),
    and removed one matching occurrence per name so a file legitimately
    named after a reader (``cat cat``, reading a file called ``cat``) still
    comes back."""
    paths = _command_paths(command, cwd)
    for word in _shell_reader_words(command):
        resolved = _command_paths(word, cwd)
        if resolved and resolved[0] in paths:
            paths.remove(resolved[0])
    return paths


def _read_tool_paths(tool_input: Any, cwd: str) -> list[str]:
    """The file a ``Read``-kind tool call names. ``offset``/``limit``/``pages``
    are recorded by the caller for the event, not read here: the read gate
    judges the file's own on-disk size, never the requested range (design
    section 2.1)."""
    path = None
    if isinstance(tool_input, dict):
        for key in PATH_FIELDS:
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                path = value
                break
    if not isinstance(path, str) or not path:
        return []
    return [path if os.path.isabs(path) else os.path.join(cwd, path)]


CEILING_OVERRIDE_TOOL = "/Library/Application Support/agent-bridge/bin/ceiling-override"
#: Any spelling that names, or a glob that could expand to, the operator tool.
#: macOS file names ignore case, so neither does this.
_CEILING_NAMED = re.compile(r"ceiling-ov", re.I)
#: The one name that contains it and stays readable: the tool's own docs page.
_CEILING_DOCS = re.compile(r"ceiling-override\.md", re.I)


def _ceiling_override_invocation(command: str) -> bool:
    """Whether a shell line could start the operator-only ceiling utility.

    Shell syntax has too many ways to start a program (wrappers, pipes into
    interpreters, substitution, subshells, newlines, reader options such as
    ``rg --pre``) for a parser to judge which mention of the name would run
    it. So any mention is refused, in the raw text or in the shell words with
    quotes and backslashes removed, except the docs page
    ``ceiling-override.md``. Reading and searching the docs stays possible;
    searching for the bare name does not. The guard is against an agent
    lifting its own ceiling by accident or in passing, not against a
    determined one that builds the name at run time.
    """
    if not isinstance(command, str):
        return True
    texts = [command]
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>")
        lexer.whitespace_split = True
        texts.append(" ".join(lexer))
    except ValueError:
        # Unbalanced quotes: also judge the text with every quote and
        # backslash dropped, which is how the shell would join the pieces.
        texts.append(re.sub(r"[\"'\\]", "", command))
    for text in texts:
        if CEILING_OVERRIDE_TOOL.lower() in text.lower():
            return True
        for match in _CEILING_NAMED.finditer(text):
            if not _CEILING_DOCS.match(text, match.start()):
                return True
    return False


_PLAIN_SEARCH = re.compile(r"\s*(?:rg|grep)\s[^\n;|&<>$`()]*\Z")
_APPROVE_COMMAND = re.compile(r"agent-bridge-admin[^\n;|&]*?\sapprove-(?:project|limit|review)\b", re.I)


def _approve_invocation(command: str) -> bool:
    """Whether a shell line runs one of the operator's own approve commands.

    They also refuse to run without a terminal. Like the ceiling check above,
    this stops an agent approving its own request in passing, not one that is
    determined to. Searching for the words is fine.
    """
    if _PLAIN_SEARCH.match(command) and "--pre" not in command:
        return False
    return bool(_APPROVE_COMMAND.search(command)
                or _APPROVE_COMMAND.search(re.sub(r"[\"'\\]", "", command)))


def _only_the_operator_approves() -> Decision:
    return Decision("deny", "operator_only_approval",
                    "agent-bridge: only the operator can approve this. Ask them, and give "
                    "them the command to run in their own terminal")


def classify(client: str, tool_name: str, tool_input: Any, cwd: str) -> tuple[str, list[str]]:
    """``("edit", paths)``, ``("read", paths)`` for a whole-file read,
    ``("shell", targets)`` for a writing command, ``("shell_read",
    [])`` for one that neither writes nor reads a file whole, or
    ``("other", [])``."""
    if tool_name in EDIT_TOOLS[client]:
        return "edit", _edit_paths(client, tool_input, cwd)
    if tool_name in READ_TOOLS[client]:
        return "read", _read_tool_paths(tool_input, cwd)
    if tool_name in SHELL_TOOLS[client]:
        command = _command_text(tool_input)
        if shell_writes(command):
            targets = _shell_write_targets(command, cwd)
            if targets is None:
                return "shell", [cwd, *_command_paths(command, cwd)]
            return "shell", [path for path, _ in targets]
        # The whole-file-read heuristic is Codex-only: Claude has its own
        # deterministic Read tool (matched above), and design section 2.1
        # states the two clients' read gates as separate mechanisms rather
        # than layering the shell heuristic under Claude's Bash tool too.
        if client == "codex" and _shell_whole_file_read(command):
            return "read", _shell_read_paths(command, cwd)
        return "shell_read", []
    return "other", []


#: Stage states that mean an automatic receipt has been overtaken by events
#: rather than that something is wrong. Under automatic routing each of these
#: is a reason to decide again; ``stage_db_unavailable`` is deliberately
#: absent, because a router we cannot read is an infrastructure failure and
#: must stay a deny rather than triggering a decision made without it.
_OVERTAKEN = frozenset({"stage_not_found", "stage_not_owned", "stage_reassigned",
                        _STAGE_OWNER_EXPIRED})


def automatic_receipt_overtaken(receipt: dict[str, Any], now: float,
                                capacity_db: str | None, task_type: str,
                                policy_fingerprint: str | None = None,
                                capacity_fingerprint: str | None = None) -> bool:
    """Whether an automatic receipt should be replaced by a fresh decision.

    Five ways a recorded decision stops describing the call in front of it,
    all of them ordinary rather than exceptional:

    * the operator's routing policy has changed since it was decided, so the
      decision was made under rules that no longer apply;
    * the set of routes with eligible capacity has changed, so a decision
      that retained the work because the peer was unavailable is re-made now
      that it is, and one that routed to a peer is re-made when it goes away;
    * it was decided for a different kind of work (one receipt per
      repository, but a repository holds work of more than one kind);
    * it has expired;
    * the stage it points at is finished, reassigned or its lease lapsed,
      which is what happens after a normal ``stage_complete``.

    Before the stage case was handled, the first completed stage in a
    repository left every later edit denied with ``stage_not_owned`` and an
    instruction to claim a stage by hand, which is the opposite of automatic.
    Before the policy case was handled, classifying a repository took effect
    whenever its receipt happened to expire, up to four hours later, which
    made the operator's own document look inert. Capacity had the same
    four-hour lag for the same reason, and a receipt that says "the peer has
    no fresh capacity observation" is exactly the one that should stop being
    true the moment the peer appears.
    """
    if (policy_fingerprint is not None
            and receipt.get("policy_fingerprint") != policy_fingerprint):
        return True
    if (capacity_fingerprint is not None
            and receipt.get("capacity_fingerprint") != capacity_fingerprint
            and receipt.get("code") != "routed_peer_client_over_ceiling"):
        return True
    if str(receipt.get("stage", "")).split("#")[0] != task_type:
        return True
    valid_until = receipt.get("valid_until")
    if not isinstance(valid_until, (int, float)) or valid_until <= now:
        return True
    if capacity_db is None:
        return False
    return stage_binding(capacity_db, receipt, now) in _OVERTAKEN


def manual_receipt_overtaken(receipt: dict[str, Any], now: float,
                             capacity_db: str | None) -> bool:
    """Whether a hand-made receipt names a stage that no longer exists.

    A manual receipt is deliberately stickier than an automatic one: the
    operator chose that route, so a policy, capacity or task-type change is
    not this gate's cue to overrule them. Only one condition retires it.

    The stage going terminal is that condition, and it has to be, because
    nothing else can clear it. A receipt whose stage is complete, reassigned
    or lapsed cannot be renewed by anyone, and keeping it denies every edit in
    the repository permanently: ``routing_decide`` needs an owned stage,
    ``stage_claim`` needs a route with fresh capacity, and the only writer of
    this client's own freshness is the auto-decide branch that a surviving
    receipt skips. The receipt prevents the write that would replace it.
    Discarding it here is what lets that branch run and the deadlock clear
    itself, which is the same reason the automatic case is handled.
    """
    if capacity_db is None:
        return False
    return stage_binding(capacity_db, receipt, now) in _OVERTAKEN


def receipt_overtaken(receipt: dict[str, Any], now: float,
                      capacity_db: str | None, task_type: str,
                      policy_fingerprint: Callable[[], str | None] | None = None,
                      capacity_fingerprint: Callable[[], str | None] | None = None,
                      ) -> bool:
    """Whether any receipt should be replaced by a fresh decision.

    Dispatches on how the receipt was made, because the two kinds retire for
    different reasons: an automatic one whenever the decision stops describing
    the call, a manual one only when its stage is gone.

    The two fingerprints arrive as zero-argument callables rather than values
    because only the automatic branch reads them, and each costs a real read:
    the operator's policy file, and a scan of the capacity table. Taking them
    as values makes every manual receipt pay for both, which is what the
    guard this replaced avoided for free: ``and`` does not evaluate a call's
    arguments until it reaches the call. Neither read can raise (see their
    own docstrings), so this is cost, not correctness. Deferring restores it.
    """
    if not receipt.get("automatic"):
        return manual_receipt_overtaken(receipt, now, capacity_db)
    return automatic_receipt_overtaken(
        receipt, now, capacity_db, task_type,
        None if policy_fingerprint is None else policy_fingerprint(),
        None if capacity_fingerprint is None else capacity_fingerprint())


# ------------------------------------------------------------- read judgment


def _same_path(a: str, b: str) -> bool:
    """Whether two already-resolved path strings name the same file, the
    same ``os.path.normcase`` treatment ``_under`` applies: a no-op on
    POSIX, and on Windows a case fold plus separator normalization. Without
    it, a digest receipt written for a path spelled in one case (or with the
    other slash direction) compared unequal to the identical file read back
    in another case -- never a bypass (the mismatch reads as "no receipt
    yet", so the strict-side outcome is only ever an extra, needless
    digest), but avoidable churn on Windows, the platform this helps.
    ``normcase`` is keyed on the OS family, not the actual volume, so it
    stays a no-op on macOS's own default case-insensitive volume too, same
    as every other POSIX one; closing that residual would need a real
    filesystem probe this project's other case-insensitivity fixes have not
    reached for either."""
    return os.path.normcase(a) == os.path.normcase(b)


def _judge_read_path(path: str, client: str, *, policy: "autoroute.Policy",
                     state_root: str, local_queue_root: str,
                     worker_executable: str, protected: tuple[str, ...],
                     clock: Any, allowed_pilot_tasks: frozenset[str],
                     disabled_tasks: frozenset[str] | None = None) -> "Decision | None":
    """One file named by a gated-shape read: the design's steps 1 (repository
    membership already checked by the caller; here from step 3 on) through 9.
    None means the fast path allowed it with nothing logged; a ``Decision``
    means it was judged and must be logged, allow or deny.
    """
    real_path = os.path.realpath(path)
    # A protected path can never be a valid work_digest_file target (it
    # refuses one by the same rule), so compelling a digest for one here
    # would be a deny nothing could ever satisfy. Checked before repo_key,
    # not after: state_root itself may sit inside a repository (the write
    # gate's own protected-path tests construct exactly that layout).
    if any(_under(real_path, root) for root in protected) or _under(real_path, state_root):
        return None
    repo_root = repo_key(real_path)
    if repo_root is None:
        return None
    if not policy.local_first.enabled:
        return None
    repo_policy = policy.for_repo(repo_root)
    if not repo_policy.mechanical_ok or repo_policy.classification not in autoroute.LOCAL_CLASSIFICATIONS:
        return None
    if disabled_tasks is None:
        from ..localq import quality
        disabled_tasks = quality.disabled_types(state_root, "private_worker")
    selected = localfirst.file_task_for_path(
        real_path, repo_root, repo_policy, policy.local_first,
        allowed_pilot_tasks=allowed_pilot_tasks, disabled_tasks=disabled_tasks)
    if selected is None:
        return None
    task_type, next_call, globs = selected
    try:
        info = os.stat(real_path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size < policy.local_first.read_gate_min_bytes:
        return None

    # Gated-shape from here on: every branch below is logged.
    size, mtime_ns = info.st_size, info.st_mtime_ns
    now = float(clock())
    if task_type in disabled_tasks:
        return Decision(
            "allow", "local_first_waived",
            f"Local {task_type} jobs are below the quality bar; read allowed uncompelled",
            (repo_root,), logged=True,
            extra={"waiver_reason": f"quality_disabled:{task_type}", "bytes_estimate": size})
    readiness = localfirst.readiness(
        policy=policy, state_root=state_root, local_queue_root=local_queue_root,
        worker_executable=worker_executable, window_bytes=size, clock=clock,
        classification=repo_policy.classification)
    if not readiness.ready:
        return Decision(
            "allow", "local_first_waived",
            f"delegation-first gate: {real_path} is a mechanical artifact but the local lane "
            f"is not ready ({readiness.reason}); read allowed uncompelled",
            (repo_root,), logged=True,
            extra={"waiver_reason": readiness.code, "bytes_estimate": size})

    receipt = localfirst.read_digest_receipt(state_root, real_path)
    matches_current = (receipt is not None and isinstance(receipt.get("path"), str)
                       and _same_path(receipt["path"], real_path)
                       and receipt.get("size") == size and receipt.get("mtime_ns") == mtime_ns)
    if matches_current:
        job_id = str(receipt.get("job_id") or "")
        state = _digest_job_state(local_queue_root, job_id)
        if state is None:
            return Decision(
                "deny", "local_digest_pending",
                f"delegation-first gate: {real_path} was submitted for a local digest "
                f"(job {job_id}) but its outcome could not be confirmed. Call work_result "
                f"with job_id={job_id!r} and retry the read once it completes.",
                (repo_root,), logged=True, extra={"job_id": job_id, "bytes_estimate": size})
        job_status = str(state.get("status") or "")
        if job_status == "complete":
            return Decision(
                "allow", "local_digest_present",
                f"a local digest of {real_path} has already completed (job {job_id})",
                (repo_root,), logged=True, extra={"job_id": job_id, "bytes_estimate": size})
        if job_status in ("failed", "unknown", "cancelled", "expired"):
            return Decision(
                "allow", "local_first_waived",
                f"delegation-first gate: the local digest of {real_path} ended {job_status} "
                f"(job {job_id}); read allowed uncompelled", (repo_root,), logged=True,
                extra={"waiver_reason": f"digest_{job_status}", "job_id": job_id,
                       "bytes_estimate": size})
        error = str(state.get("error") or "")
        if job_status == "queued" and error.startswith("deferred:"):
            deferred_reason = error[len("deferred:"):]
            return Decision(
                "allow", "local_first_waived",
                f"delegation-first gate: the local digest of {real_path} is deferred "
                f"({deferred_reason}); read allowed uncompelled", (repo_root,), logged=True,
                extra={"waiver_reason": f"digest_deferred:{deferred_reason}", "job_id": job_id,
                       "bytes_estimate": size})
        if job_status == "queued" and error.startswith("waiting_on_dependency:"):
            dependency = error[len("waiting_on_dependency:"):]
            return Decision(
                "allow", "local_first_waived",
                f"delegation-first gate: the local digest of {real_path} waits for a check "
                f"({dependency}); read allowed uncompelled", (repo_root,), logged=True,
                extra={"waiver_reason": f"digest_held:{dependency}", "job_id": job_id,
                       "bytes_estimate": size})
        # queued (not deferred or held) or running: the digest is in flight.
        return Decision(
            "deny", "local_digest_pending",
            f"delegation-first gate: {real_path} is being digested (job {job_id}, "
            f"{job_status}). Call work_result with job_id={job_id!r} and retry the read "
            f"once it completes. Exact tools (grep, rg, tail -n) are allowed now.",
            (repo_root,), logged=True, extra={"job_id": job_id, "bytes_estimate": size})

    if (receipt is not None and isinstance(receipt.get("path"), str)
            and _same_path(receipt["path"], real_path)
            and isinstance(receipt.get("created_at"), (int, float))
            and not isinstance(receipt.get("created_at"), bool)
            and now - receipt["created_at"] <= policy.local_first.digest_grace_seconds):
        return Decision(
            "allow", "local_first_waived",
            f"delegation-first gate: {real_path} changed since its last digest, within the "
            f"{policy.local_first.digest_grace_seconds}s grace window; read allowed uncompelled",
            (repo_root,), logged=True,
            extra={"waiver_reason": "recent_digest_changed_file", "bytes_estimate": size})

    matched_glob = next((glob for glob in globs if localfirst.matches_any(real_path, repo_root, (glob,))),
                        globs[0])
    readiness_info = {"ready": readiness.ready,
                      "calibrated_median_s": readiness.considered.get("calibrated_median_s"),
                      "budget_s": readiness.considered.get("budget_s")}
    localfirst.write_digest_intent(
        state_root, path=real_path, repo=repo_root, size=size, mtime_ns=mtime_ns,
        matched_glob=matched_glob, classification=repo_policy.classification, client=client,
        readiness_info=readiness_info, digest_grace_seconds=policy.local_first.digest_grace_seconds,
        clock=clock)
    task_offer = ""
    if (task_type == "summarize" and "log_triage" in allowed_pilot_tasks
            and "log_triage" not in disabled_tasks
            and repo_policy.classification in {"synthetic", "public", "internal_nonclient"}):
        task_offer = (", task_type one of summarize|log_triage (log_triage requires unique leading [ID] records: "
                      "1-6 ASCII letters then 1-4 digits, e.g. [L1], with nonblank text and no second ID per line)")
    return Decision(
        "deny", "local_digest_required",
        f"delegation-first gate: {real_path} is a mechanical artifact ({size:,} bytes, "
        f"matches {matched_glob}) in a repository the operator marked mechanical_ok, and "
        f"the local lane is ready ({readiness.reason}). Call {next_call} with "
        f"path={real_path!r}{task_offer}, then "
        f"work_result on the returned job_id; this read is allowed once the digest completes. "
        f"Exact tools (grep, rg, tail -n) are allowed now.",
        (repo_root,), logged=True, extra={"bytes_estimate": size, "matched_glob": matched_glob,
                                          "task_type": task_type, "next_call": next_call})


def judge_read(client: str, paths: list[str], cwd: str, *, state_root: str,
              local_queue_root: str, worker_executable: str,
              protected: tuple[str, ...] = (), clock: Any = time.time,
              allowed_pilot_tasks: frozenset[str] = frozenset(),
              disabled_tasks: frozenset[str] | None = None) -> Decision:
    """Allow or deny one whole-file read across every path it names.

    Each path is judged independently (design section 2.1); the first that
    denies wins the call, since the tool call as given would otherwise
    surface content from a file that has not cleared the gate. A path the
    fast path allows contributes nothing (``None``); when every path does,
    the whole call is fast-path allowed and unlogged, matching the design's
    "no ledger write" rule for the ordinary case.

    When more than one path is judged (not fast-path-allowed), only one
    ``Decision`` is returned as the call's own outcome, but every one of them
    is logged: the rest ride along on the returned decision's ``also_log``,
    which ``record_event`` also writes a ledger line for. Each judged path
    already left its own ``digest_intent`` audit-ledger row regardless (a
    per-path side effect inside ``_judge_read_path``, written independent of
    which Decision this function returns); before ``also_log`` existed, only
    the first path's outcome ever became a gate event, so a call naming two
    files that both required a digest wrote two intents but only one event,
    and the audit's own adds-up invariant broke the moment the second file's
    intent expired with nothing to count it against.

    An unreadable or malformed routing policy is a deny, the same as an
    edit -- but only once at least one path is inside a repository: outside
    every repository a read is unconditionally allowed (step 1), whatever
    state the policy is in.
    """
    in_repo = [(path, repo_key(os.path.realpath(path))) for path in paths]
    in_repo = [(path, repo) for path, repo in in_repo if repo is not None]
    if not in_repo:
        return Decision("allow", "outside_repository",
                        "no repository holds any target this read names", logged=False)
    started = time.monotonic()
    try:
        policy = autoroute.load_policy(state_root)
    except autoroute.PolicyError as exc:
        repos = tuple(sorted({repo for _, repo in in_repo}))
        return Decision(
            "deny", "gate_auto_decision_failed",
            f"delegation-first gate: the routing policy could not be read "
            f"({type(exc).__name__}); a gated-shape read cannot be judged until it can "
            f"[policy_unreadable]", repos, logged=True,
            extra={"failure_code": type(exc).__name__, "attempts": 1,
                   "elapsed_ms": int((time.monotonic() - started) * 1000),
                   "repo_count": len(repos)})
    decisions = []
    for path, _repo in in_repo:
        outcome = _judge_read_path(
            path, client, policy=policy, state_root=state_root,
            local_queue_root=local_queue_root, worker_executable=worker_executable,
            protected=protected, clock=clock, allowed_pilot_tasks=allowed_pilot_tasks,
            disabled_tasks=disabled_tasks)
        if outcome is not None:
            decisions.append(outcome)
    if not decisions:
        return Decision("allow", "not_gated_shape",
                        "no read target matched the mechanical-artifact shape", logged=False)
    primary_index = next((i for i, decision in enumerate(decisions) if not decision.allowed), 0)
    primary = decisions[primary_index]
    others = tuple(decisions[:primary_index] + decisions[primary_index + 1:])
    return replace(primary, also_log=primary.also_log + others) if others else primary


def _worktree_prune_decision(command: str, cwd: str, config_path: str | None,
                             protected: tuple[str, ...]) -> Decision | None:
    """Allow only an operator-opted-in, plain linked-checkout removal.

    A returned ``None`` means the command has no exemption and must take the
    ordinary write/receipt path. A malformed opt-in is an explicit deny.
    """
    if not _has_git_worktree(command) or "remove" not in command:
        return None
    # This exemption is intentionally narrower than the shell-write heuristic.
    # No shell control, substitution, expansion, glob, or second command may
    # be interpreted as part of the path we check here.
    if any(mark in command for mark in (";", "&&", "||", "|", "`", "$(", ">", "<",
                                        "\n", "\r", "&", "$", "*", "?", "[", "]",
                                        "%", "!", "^")):
        return None
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""
    try:
        words = list(lexer)
    except ValueError:
        return None
    if (len(words) != 6 or words[0] != "git" or words[1] != "-C"
            or words[3:5] != ["worktree", "remove"]
            or not words[2] or not words[5] or words[5].startswith("-")):
        return None
    if not config_path:
        return None
    try:
        raw = store.read_json(config_path)
        if not isinstance(raw, dict):
            raise ValueError("config_shape_invalid")
        roots = orchestration_config.parse_worktree_prune_roots(raw)
        if any(enclosing_repos(str(root)) or not os.access(root, os.R_OK | os.X_OK)
               for root in roots):
            raise ValueError("worktree_prune_root_is_repository_or_unreadable")
    except (OSError, ValueError) as exc:
        return Decision("deny", "worktree_prune_config_invalid",
                        f"delegation-first gate: checkout cleanup configuration is invalid "
                        f"({type(exc).__name__})")
    if not roots:
        return None
    repo_dir = os.path.realpath(words[2] if os.path.isabs(words[2])
                                else os.path.join(cwd, words[2]))
    repo = (repo_key(repo_dir) if os.path.isdir(repo_dir)
            and os.access(repo_dir, os.R_OK | os.X_OK) else None)
    if repo is None:
        return None
    target = os.path.realpath(words[5] if os.path.isabs(words[5])
                              else os.path.join(repo_dir, words[5]))
    if any(_reaches(target, root, through_ancestors=True) for root in protected):
        return Decision("deny", "gate_state_protected",
                        "delegation-first gate: checkout cleanup reaches protected state")
    git_file = os.path.join(target, ".git")
    if (not os.path.isdir(target) or not os.access(target, os.R_OK | os.X_OK)
            or not os.path.isfile(git_file) or not os.access(git_file, os.R_OK)
            or enclosing_repos(os.path.dirname(target))):
        return None
    if not any(target != str(root) and _under(target, str(root)) for root in roots):
        return None
    return Decision("allow", "worktree_prune_root",
                    f"operator-configured checkout cleanup root covers {target}",
                    (repo,))


def _explain_protected(matched: list[tuple[str, str]]) -> str:
    """Name what the protected-path rule matched, so a refused command can be
    corrected instead of guessed at. The decision itself does not change.

    A shell command is judged by every path it names, and a tree verb (``rm
    -r``, ``find``, ``cp -r``) by every parent folder it could descend from, so
    a command can be refused for a path that is only mentioned, or for a
    folder above the protected state. Saying which path matched, and whether
    it sits under the protected root or above it, is what tells the reader
    which of those happened. At most three matches are shown. A parent-folder
    match names only the command's own path: the protected root below it was
    not in the command, and the reason must not be the thing that reveals
    where the state lives."""
    if not matched:
        return ""
    home = os.path.expanduser("~")

    def short(path: str) -> str:
        return "~" + path[len(home):] if home and path.startswith(home + os.sep) else path

    lines: list[str] = []
    for path, root in matched:
        line = (f"{short(path)} is under {short(root)}" if _under(path, root)
                else f"{short(path)} is a parent folder of protected state")
        if line not in lines:
            lines.append(line)
    extra = len(lines) - 3
    shown = "; ".join(lines[:3]) + (f"; and {extra} more" if extra > 0 else "")
    return f". Matched: {shown}"


def _task_claim(root: str, item: str) -> dict:
    """Use no-follow reads where supported; otherwise bound and confine a
    portable read. The ledger independently verifies the owner on both paths,
    so task content alone can never authorize another provider's live stage.
    """
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        return claim_reconcile.read_task_claim(root, item)
    record = os.path.join(root, item, "task.json")
    try:
        if (os.path.islink(os.path.join(root, item)) or os.path.islink(record)
                or not _under(record, root)):
            return {"status": "unreadable"}
        with open(record, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return {"status": "unreadable"}
            data = handle.read(claim_reconcile.MAX_RECORD_BYTES + 1)
        if len(data) > claim_reconcile.MAX_RECORD_BYTES or not _under(record, root):
            return {"status": "unreadable"}
        return claim_reconcile.parse_task_claim(json.loads(data.decode("utf-8")))
    except FileNotFoundError:
        return {"status": "no_record"} if os.path.isdir(root) else {"status": "unreadable"}
    except UnicodeDecodeError:
        return {"status": "unreadable"}
    except json.JSONDecodeError:
        return {"status": "unreadable"}
    except (OSError, ValueError, RecursionError):
        return {"status": "unreadable"}


def _locked_or_busy(exc: sqlite3.OperationalError) -> bool:
    """Whether SQLite says a short retry can help a read-only lookup."""
    detail = str(exc).lower()
    return "locked" in detail or "busy" in detail


def _task_ledger_rows(capacity_db: str) -> list[dict]:
    """Read ownership with a bounded retry for a briefly contended ledger.

    The gate never changes the ledger.  A short retry only avoids turning a
    writer's momentary SQLite lock into a self-inflicted task-folder lockout;
    all other failures retain the normal fail-closed behavior.  At most three
    one-second SQLite waits and 0.15 seconds of backoff are spent here, so
    lock contention costs at most 3.15 seconds inside the hook's ten-second
    judgment budget.
    """
    for attempt in range(3):
        try:
            return claim_reconcile._ledger_rows(capacity_db, timeout=1.0)
        except sqlite3.OperationalError as exc:
            if not _locked_or_busy(exc) or attempt == 2:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError("unreachable")


def _live_owned_task_row(row: dict, now: float) -> bool:
    """Whether a ledger row is a current ownership assertion for this read."""
    lease = row.get("lease_until")
    if row.get("state") != "owned" or isinstance(lease, bool) \
            or not isinstance(lease, (int, float)):
        return False
    try:
        return math.isfinite(float(lease)) and float(lease) > now
    except (OverflowError, ValueError):
        return False


def _task_record_owner_id(client: str, session_id: Any) -> str | None:
    """Recognize the coordinator convention using host-supplied identity only.

    Claude Code and Codex CLI supply top-level hook session_id separately
    from tool_input (https://learn.chatgpt.com/docs/hooks#common-input-fields).
    Do not infer identity from tool arguments, environment, or a client-only
    prefix. No session binding exists for gate-auto:<client>.
    Unknown shapes fail closed; match the full session id, never a prefix.
    Keep the entire owner within the task claim's 100-character token limit.
    """
    if client not in {"claude", "codex"} or not isinstance(session_id, str) \
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,80}", session_id) is None:
        return None
    return f"{client}-coordinator:{session_id}"


def _tasks_root() -> str:
    return os.path.realpath(os.path.expanduser("~/Claude/team-state/tasks"))


_RELEASE_INSTALLER = os.path.realpath(release_install.__file__)


def _release_install_attempt(command: str, stem: str = "release_install",
                             module_name: str = "agent_bridge.orchestration.release_install"
                             ) -> bool:
    """Recognise literal launch positions, never prose inside another command.

    This is a routing aid, not the approval boundary. Opaque interpreters,
    substitutions and renamed copies keep ordinary routing; the installer
    independently requires privileged authorization even through those paths.
    """
    commands: list[list[str]] = [[]]
    redirect = False
    end = 0
    for match in _SHELL_TOKEN.finditer(command):
        if command[end:match.start()].strip():
            return False
        end = match.end()
        raw = match.group()
        if raw in {"<", ">", ">>", "<>", ">|", "&>", "&>>", ">&", "<&"}:
            redirect = True
        elif raw == "\n" or all(char in ";&|()" for char in raw):
            if redirect:
                return False
            commands.append([])
        elif all(char in ";&|()<>" for char in raw):
            return False  # here-docs and other opaque syntax use ordinary routing
        else:
            try:
                words = shlex.split(raw, posix=True)
            except ValueError:
                return False
            if len(words) != 1:
                return False
            if redirect:
                redirect = False
            else:
                commands[-1].append(words[0])
    if command[end:].strip() or redirect:
        return False
    for words in commands:
        # Skip known launch wrappers and environment assignments. Only inspect
        # the executable and Python's script/module slot, not arbitrary args.
        while words:
            if _ENV_ASSIGNMENT.match(words[0]):
                words = words[1:]
                continue
            wrapper = _program_name(words[0]).lower()
            value_options = {
                "env": {"-u", "--unset", "-C", "--chdir"},
                "sudo": {"-u", "--user", "-g", "--group", "-h", "--host",
                         "-p", "--prompt", "-C", "--close-from", "-T", "--command-timeout",
                         "-R", "--chroot", "-D", "--chdir"},
                "nice": {"-n", "--adjustment"},
                "time": {"-f", "--format", "-o", "--output"},
                "timeout": {"-k", "--kill-after", "-s", "--signal"},
                "nohup": set(), "exec": {"-a"}, "command": set(),
            }.get(wrapper)
            if value_options is None:
                break
            words = words[1:]
            while words and words[0].startswith("-"):
                option = words[0]
                words = words[1:]
                if option == "--":
                    break
                if option in value_options:
                    words = words[1:]  # the option's value is not the executable
            if wrapper == "timeout":
                words = words[1:]  # duration precedes the wrapped executable
        if not words:
            continue
        name = _program_name(words[0]).lower()
        if re.fullmatch(re.escape(stem) + r"(?:\.pyc?)?", name):
            return True
        if not re.fullmatch(r"python(?:[0-9.]+)?[tw]?(?:\.exe)?", name):
            continue
        args = words[1:]
        while args and args[0].startswith("-"):
            flag = args.pop(0)
            if flag == "-c" or (flag.startswith("-c") and len(flag) > 2):
                break
            if "m" in flag:
                module = flag.partition("m")[2] or (args[0] if args else "")
                if module == module_name:
                    return True
                break
            if flag in {"-W", "-X"} and args:
                args.pop(0)
        else:
            if args and re.fullmatch(re.escape(stem) + r"(?:\.pyc?)?",
                                     _program_name(args[0]).lower()):
                return True
    return False


def _judge_release_install(client: str, command: str, *, state_root: str,
                           protected: tuple[str, ...], capacity_db: str | None,
                           clock: Any = time.time) -> Decision | None:
    """The one canonical, manifest-bound release install, or None.

    Unrecognised commands keep ordinary shell routing. Recognised literal
    launches need the canonical form. Approval is independently checked by
    the gate and installer against the privileged system authority.
    The canonical form is allowed only when the gate itself loads the
    operator-pinned manifest by digest (the same ``release_install.plan`` the
    installer runs), every path in its write set (payloads, their
    manifest-scoped temporaries, folders it may create, ``task.json`` and its
    temporary) is confined to the named existing task, free of links,
    protected paths and repositories, and the task's live claim and ledger row
    name the manifest's owner and stage on this route. The installer re-checks
    all of it, and takes the task's locks, at run time.
    """
    argv = literal_records.canonical_argv(command)
    parsed = None if argv is None else release_install.parse_command_words(argv)
    if parsed is None:
        if _release_install_attempt(command):
            return Decision("deny", "release_install_unresolved",
                            "delegation-first gate: the release installer runs only in its exact "
                            "canonical form (see docs/RELEASE-INSTALL.md); operator acceptance "
                            "runs outside hooked clients")
        return None

    def refuse(code: str, text: str) -> Decision:
        return Decision("deny", code, f"delegation-first gate: release install refused: {text}")

    if not literal_records._interpreter_path_is_clean(parsed["python"]) \
            or parsed["installer"] != _RELEASE_INSTALLER:
        return refuse("release_install_unresolved",
                      "interpreter or installer is not the gate's own pinned file")
    tasks_root = _tasks_root()
    if (capacity_db is None or parsed["state_root"] != os.path.realpath(state_root)
            or parsed["tasks_root"] != tasks_root
            or parsed["capacity_db"] != os.path.realpath(capacity_db)):
        return refuse("release_install_unresolved",
                      "state root, task root or ledger differs from this gate's own")
    item = parsed["task"]
    now = float(clock())
    try:
        manifest, targets = release_install.plan(
            parsed["state_root"], tasks_root, item, parsed["manifest_sha256"])
    except release_install.InstallError as exc:
        return refuse("release_install_not_approved", f"manifest is not usable ({exc.code})")
    task_dir = os.path.join(tasks_root, item)
    if os.path.islink(task_dir) or not os.path.isdir(task_dir):
        return refuse("release_install_task_missing", f"task {item!r} is not an existing folder")
    matched = [(path, root) for path in targets for root in protected if _under(path, root)]
    if matched:
        return Decision("deny", "gate_state_protected",
                        "delegation-first gate: the target is the gate's own state or a hook file; "
                        "nothing may write them through this client" + _explain_protected(matched),
                        tuple(sorted({root for _, root in matched})))
    if any(os.path.realpath(path) != path or not _under(path, task_dir)
           or _same_path(path, task_dir) for path in targets):
        return refuse("release_install_link", "a target leaves the task or crosses a link")
    repos = tuple(sorted({repo for path in targets for repo in enclosing_repos(path)}))
    if repos:
        return Decision("deny", "release_install_repository",
                        "delegation-first gate: release install refused: a target is inside "
                        "a repository; repositories keep their ordinary receipts", repos)
    ownership = _judge_task_records(client, targets, capacity_db, now)
    if ownership is None or not ownership.allowed:
        return ownership or refuse("task_claim_unavailable", "task ownership is unresolved")
    claim = _task_claim(tasks_root, item).get("claim")
    expected = manifest["claim"]
    if (not claim or not claim["active"] or claim["lease_expires_at"] <= now
            or claim["owner"] != expected["owner"] or claim["stage"] != expected["stage"]):
        return refuse("release_install_claim", f"task {item!r} has no live claim for the "
                      "manifest's owner and stage")
    try:
        rows = _task_ledger_rows(capacity_db)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return refuse("stage_db_unavailable", f"ownership ledger unreadable ({type(exc).__name__})")
    if not any(row["item_id"] == item and row["stage"] == expected["stage"]
               and row["owner_id"] == expected["owner"] and row["owner_route"] == client
               and _live_owned_task_row(row, now) for row in rows):
        return refuse("release_install_claim", f"task {item!r} stage {expected['stage']!r} is not "
                      "live-owned by the manifest's owner on this route")
    return Decision("allow", "release_install",
                    f"operator-approved release {parsed['manifest_sha256'][:12]} for task {item!r}",
                    extra={"task": item, "manifest_sha256": parsed["manifest_sha256"]})


_CLOSE_PUBLISHER = os.path.realpath(close_publish.__file__)


def _judge_close_publish(client: str, command: str, *, protected: tuple[str, ...],
                         capacity_db: str | None, clock: Any = time.time) -> Decision | None:
    """The one canonical nightly close publisher for its one granted task, or None.

    Unrecognised commands keep ordinary routing. A recognised launch needs the
    exact canonical form, the gate's own pinned publisher beside its own
    pinned installer, this gate's task root and ledger, and the root-owned
    standing grant (checked inside ``close_publish.plan``, the same planner
    the publisher runs). Both destinations, ``task.json`` and its one
    temporary, must stay in the task, free of links, protected paths and
    repositories, and the task's live claim, workload revision and ledger
    row must name this route. The publisher re-verifies everything, and all
    evidence, under the task's locks at run time.
    """
    argv = literal_records.canonical_argv(command)
    parsed = None if argv is None else close_publish.parse_command_words(argv)
    if parsed is None:
        if _release_install_attempt(command, "close_publish",
                                    "agent_bridge.orchestration.close_publish"):
            return Decision("deny", "close_publish_unresolved",
                            "delegation-first gate: the close publisher runs only in its exact "
                            "canonical form (see docs/CLOSE-PUBLISH.md)")
        return None

    def refuse(code: str, text: str) -> Decision:
        return Decision("deny", code, f"delegation-first gate: close publish refused: {text}")

    if not literal_records._interpreter_path_is_clean(parsed["python"]) \
            or parsed["publisher"] != _CLOSE_PUBLISHER \
            or os.path.dirname(_CLOSE_PUBLISHER) != os.path.dirname(_RELEASE_INSTALLER):
        return refuse("close_publish_unresolved",
                      "interpreter or publisher is not the gate's own pinned file")
    tasks_root = _tasks_root()
    if capacity_db is None or parsed["tasks_root"] != tasks_root \
            or parsed["capacity_db"] != os.path.realpath(capacity_db):
        return refuse("close_publish_unresolved", "task root or ledger differs from this gate's own")
    item = parsed["task"]
    now = float(clock())
    try:
        targets = close_publish.plan(tasks_root, item, parsed["date"])
    except close_publish.CloseError as exc:
        return refuse("close_publish_not_authorized", f"no usable standing grant ({exc.code})")
    task_dir = os.path.join(tasks_root, item)
    if os.path.islink(task_dir) or not os.path.isdir(task_dir):
        return refuse("close_publish_task_missing", f"task {item!r} is not an existing folder")
    matched = [(path, root) for path in targets for root in protected if _under(path, root)]
    if matched:
        return Decision("deny", "gate_state_protected",
                        "delegation-first gate: the target is the gate's own state or a hook file; "
                        "nothing may write them through this client" + _explain_protected(matched),
                        tuple(sorted({root for _, root in matched})))
    if any(os.path.realpath(path) != path or not _under(path, task_dir)
           or _same_path(path, task_dir) for path in targets):
        return refuse("close_publish_link", "a target leaves the task or crosses a link")
    repos = tuple(sorted({repo for path in targets for repo in enclosing_repos(path)}))
    if repos:
        return Decision("deny", "close_publish_repository",
                        "delegation-first gate: close publish refused: a target is inside "
                        "a repository", repos)
    ownership = _judge_task_records(client, targets, capacity_db, now)
    if ownership is None or not ownership.allowed:
        return ownership or refuse("task_claim_unavailable", "task ownership is unresolved")
    task = _task_claim(tasks_root, item)
    claim = task.get("claim")
    if (not claim or not claim["active"] or claim["lease_expires_at"] <= now
            or task.get("revision") != parsed["revision"]):
        return refuse("close_publish_claim", f"task {item!r} has no live claim at revision "
                      f"{parsed['revision']}")
    try:
        rows = _task_ledger_rows(capacity_db)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return refuse("stage_db_unavailable", f"ownership ledger unreadable ({type(exc).__name__})")
    if not any(row["item_id"] == item and row["stage"] == claim["stage"]
               and row["owner_id"] == claim["owner"] and row["owner_route"] == client
               and _live_owned_task_row(row, now) for row in rows):
        return refuse("close_publish_claim", f"task {item!r} stage {claim['stage']!r} is not "
                      "live-owned by its claim owner on this route")
    code = "close_publish" if parsed["subcommand"] == "publish" else "close_publish_inspect"
    return Decision("allow", code, f"granted nightly close {parsed['date']} for task {item!r}",
                    extra={"task": item, "date": parsed["date"], "revision": parsed["revision"]})


def _judge_task_records(client: str, paths: list[str], capacity_db: str | None,
                        now: float, *, session_id: Any = None) -> Decision | None:
    """Task evidence outside repositories follows existing task ownership.

    Never create an implementation stage or repair a conflicting claim here.
    Repository targets (including repositories inside the task tree) still
    require their ordinary routing receipts. The protected-path check runs
    before this function, including for symlinks resolving out of this tree.
    """
    root = _tasks_root()
    task_paths = [path for path in paths if _under(path, root) and not _same_path(path, root)]
    if not task_paths:
        return None
    items = {os.path.relpath(os.path.realpath(path), root).split(os.sep)[0]
             for path in task_paths}
    writer_owner = _task_record_owner_id(client, session_id)
    stage_owner_write = False
    try:
        if capacity_db is None:
            raise OSError("stage database is not configured")
        rows = _task_ledger_rows(capacity_db)
        for item in sorted(items):
            task = _task_claim(root, item)
            if task["status"] in {"unreadable", "malformed"}:
                problem = task.get("problem", "an unreadable record (link, non-regular file, "
                                               "oversize record, or undecodable JSON)")
                return Decision("deny", "task_claim_unavailable",
                                f"delegation-first gate: task {item!r} record has {problem}; "
                                "replace it with a regular task.json containing a valid workload claim")
            claim = task.get("claim")
            live_owned = [row for row in rows if row["item_id"] == item
                          and _live_owned_task_row(row, now)]
            if claim and claim["active"]:
                # An expired task-record claim no longer asserts ownership.
                # It is still visible to the reconciler, but the read-only
                # gate must not make it a permanent denial.
                if claim["lease_expires_at"] > now and not any(
                        row["stage"] == claim["stage"]
                        and row["owner_id"] == claim["owner"] for row in live_owned):
                    stage_rows = [row for row in rows if row["item_id"] == item
                                  and row["stage"] == claim["stage"]]
                    if not stage_rows:
                        action = (f"call stage_register with item_id={item!r}, "
                                  f"stage={claim['stage']!r}, then stage_claim with "
                                  f"item_id={item!r}, stage={claim['stage']!r}, "
                                  f"expected_revision={task.get('revision', 0)}; if this claim is stale, "
                                  f"run claims.py release for task {item!r}")
                    else:
                        row = stage_rows[0]
                        lease = row.get("lease_until")
                        own_expired = (row.get("state") == "owned"
                                       and row.get("owner_id") == claim["owner"]
                                       and isinstance(lease, (int, float))
                                       and not isinstance(lease, bool)
                                       and math.isfinite(float(lease))
                                       and float(lease) <= now)
                        if own_expired:
                            action = (f"call stage_renew with item_id={item!r}, "
                                      f"stage={claim['stage']!r}; or call stage_claim with "
                                      f"item_id={item!r}, stage={claim['stage']!r}, "
                                      f"expected_revision={row['revision']}")
                        else:
                            action = (f"reconcile task {item!r} with ledger owner "
                                      f"{row['owner_id']!r} on route {row['owner_route']!r}, or run "
                                      f"claims.py release for task {item!r} if this claim is stale")
                    return Decision("deny", "task_claim_conflict",
                                    f"delegation-first gate: task {item!r} stage {claim['stage']!r} "
                                    f"has an unconfirmed live claim; {action}")
            for row in live_owned:
                if row["owner_route"] != client:
                    if writer_owner is not None and row["owner_id"] == writer_owner:
                        stage_owner_write = True
                        continue
                    return Decision("deny", "task_owned_elsewhere",
                                    f"delegation-first gate: task {item!r} stage {row['stage']!r} is "
                                    f"owned by route {row['owner_route']!r} "
                                    f"(owner {row['owner_id']!r}); use the matching owner session, "
                                    "dispatch to that route or "
                                    f"run claims.py release for task {item!r} after confirming it is stale")
    except (OSError, ValueError, sqlite3.Error) as exc:
        item_text = ", ".join(repr(item) for item in sorted(items))
        detail = "not configured" if capacity_db is None else f"unreadable ({type(exc).__name__})"
        return Decision("deny", "stage_db_unavailable",
                        f"delegation-first gate: ownership ledger for task {item_text} is {detail}; "
                        "retry when the ledger is available")
    if len(task_paths) != len(paths) or any(enclosing_repos(path) for path in task_paths):
        return None                     # mixed/code writes also need repo receipts
    if stage_owner_write:
        return Decision("allow", "task_record_write_stage_owner",
                        "task evidence writer is the session-bound owner of every live "
                        "stage routed elsewhere outside repositories")
    return Decision("allow", "task_record_write",
                    "task evidence follows its existing ownership outside repositories")


def _returned_job_worktree(path: str) -> bool:
    """Whether a path is in a codex-bridge task's linked worktree."""
    root = os.path.realpath(os.path.expanduser("~/.codex-bridge/tasks"))
    try:
        relative = os.path.relpath(os.path.realpath(path), root)
    except ValueError:
        return False
    parts = relative.split(os.sep)
    return len(parts) >= 2 and parts[0] not in ("", ".", "..") and parts[1] == "worktree"


def _process_parent(pid: int) -> tuple[str, int]:
    """Read the executable and parent from macOS libproc, never argv."""
    import ctypes
    import ctypes.util

    class BSDInfo(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint32) for name in (
            "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid",
            "rgid", "svuid", "svgid", "rfu_1")] + [
            ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)] + [
            (name, ctypes.c_uint32) for name in
            ("nfiles", "pgid", "pjobc", "e_tdev", "e_tpgid", "nice")] + [
            ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]

    lib = ctypes.CDLL(ctypes.util.find_library("proc"), use_errno=True)
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_pidpath.restype = ctypes.c_int
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                 ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    path = ctypes.create_string_buffer(4096)
    info = BSDInfo()
    if lib.proc_pidpath(pid, path, len(path)) <= 0:
        raise OSError(ctypes.get_errno(), "proc_pidpath")
    if lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) != ctypes.sizeof(info):
        raise OSError(ctypes.get_errno(), "proc_pidinfo")
    return os.fsdecode(path.value), info.ppid


def _app_main(app: str) -> str:
    import plistlib
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as stream:
            executable = plistlib.load(stream).get("CFBundleExecutable")
    except FileNotFoundError:
        executable = None
    if executable is None:
        executable = os.path.basename(app)[:-4]
    if not isinstance(executable, str) or not executable or os.path.basename(executable) != executable:
        raise ValueError("invalid bundle executable")
    return os.path.realpath(os.path.join(app, "Contents", "MacOS", executable))


def _attended(client: str, policy: Any, *, lookup: Any = None) -> str | None:
    """Attest the host and every ancestor through the app's launchd child."""
    if ("AGENT_BRIDGE_UNATTENDED" in os.environ or sys.platform != "darwin"
            or not policy.attended_apps.get(client)):
        return None
    lookup = lookup or _process_parent
    entry = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") if client == "claude" else "codex-desktop"
    if client == "claude" and entry not in ("claude-desktop", "claude-vscode"):
        return None
    try:
        apps = []
        for app in policy.attended_apps[client]:
            if client == "claude" and not (
                app.endswith("/Claude.app") and entry == "claude-desktop" or
                app.endswith("/Visual Studio Code.app") and entry == "claude-vscode"):
                continue
            root = os.path.realpath(app)
            apps.append((root, _app_main(root)))
        pid = os.getpid()
        seen = set()
        launchers = {"/bin/sh", "/bin/bash", "/bin/zsh", "/bin/dash", "/usr/bin/env"}
        host = None
        candidates = apps
        for depth in range(32):
            if pid <= 1 or pid in seen:
                return None
            seen.add(pid)
            path, parent = lookup(pid)
            if (not isinstance(path, str) or not os.path.isabs(path)
                    or any(part in ("", ".", "..") for part in path.split("/")[1:])
                    or not isinstance(parent, int) or parent <= 0):
                return None
            name = os.path.basename(path)
            if depth == 0:
                pid = parent
                continue
            if host is None:
                if path in launchers:
                    pid = parent
                    continue
                if name not in (("claude",) if client == "claude" else ("codex", "codex-code-mode-host")):
                    return None
                host = name
                if client == "codex":
                    candidates = [(root, main) for root, main in candidates if path.startswith(root + "/")]
                    if not candidates:
                        return None
            else:
                candidates = [(root, main) for root, main in candidates if path.startswith(root + "/")]
                if not candidates:
                    return None
                if name in ("claude", "codex", "codex-code-mode-host"):
                    if client != "codex" or host != "codex-code-mode-host" or name != "codex":
                        return None
                    host = "codex"
                elif host == "codex-code-mode-host":
                    return None
                if any(path == main for _, main in candidates):
                    return entry if parent == 1 else None
            pid = parent
    except Exception:  # Process inspection is a fail-closed boundary.
        return None
    return None


def _attended_ceiling_override(client: str, repo: str, task_type: str, state_root: str,
                               capacity_db: str, now: float, local_queue_root: str = "") -> Decision | None:
    """A one-call permission: never write a stage, receipt, or capacity observation."""
    from . import autodecide, capacity_feed
    from ..capacity_router import StageRouter

    if "AGENT_BRIDGE_UNATTENDED" in os.environ or sys.platform != "darwin":
        return None
    try:
        policy = autoroute.load_policy(state_root)
    except (OSError, ValueError):
        return None
    if not policy.attended_apps.get(client) or not os.path.isfile(capacity_db):
        return None
    router = StageRouter(capacity_db, clock=lambda: now, read_only=True)
    report = router.report()
    row = report.get("capacity", {}).get(client, {})
    if (row.get("status") != "unavailable" or row.get("source") != capacity_feed.FEED_SOURCE
            or row.get("observed_at", float("inf")) > now + 1):
        return None
    entry = _attended(client, policy)
    if entry is None:
        return None
    repo_policy = policy.for_repo(repo)
    # An explicit route restriction must not be turned into permission.
    if repo_policy.allowed_routes and client not in repo_policy.allowed_routes:
        return None
    available = set(autodecide.fresh_routes(router, report)) | {client}
    for route, observed in report.get("capacity", {}).items():
        if (route != client and route not in policy.declared_routes
                and observed.get("source") == autodecide.DECLARED_SOURCE):
            available.discard(route)
    for declared in policy.declared_routes:
        if declared == client:
            continue
        existing = report.get("capacity", {}).get(declared, {})
        if not (existing.get("trusted") and not existing.get("available")
                and existing.get("fresh_until", 0) >= now):
            available.add(declared)
    signal = autoroute.Signal(client=client, repo=repo, task_type=task_type)
    selected = autoroute.decide(signal, policy, fresh_routes=frozenset(available),
                                load=autoroute.probe_load(),
                                cpu_idle_ratio=autodecide._measured_cpu_idle_ratio(local_queue_root or None))
    if (selected.route != autoroute.RETAIN
            and not (_returned_job_worktree(repo) and selected.route in autoroute.PEERS_FOR_CLIENT[client])):
        return None
    item = autodecide.item_id_for(repo)
    # Never step over a live assignment, including an existing handoff.
    own_stage = None
    for candidate, stage in autodecide.scan_generations(router, item, task_type):
        if stage is None:
            break
        if (stage.get("archived_at") is None and stage.get("state") == "reconcile_required"):
            return None
        if stage.get("archived_at") is None and stage.get("state") == "owned":
            lease = stage.get("lease_until")
            if not isinstance(lease, (int, float)) or not math.isfinite(lease):
                return None
            if lease > now:
                if (stage.get("owner_route") != client
                        or stage.get("owner_id") != autodecide.owner_id_for(client)):
                    # An earlier decision of this client stays open only for
                    # the job queued on it. That is not a handoff, and it must
                    # not lock the attended session out until the job ends.
                    if (stage.get("owner_id") == autodecide.owner_id_for(client)
                            and stage.get("handoff_assignment") != stage.get("assignment")
                            and router.holds_queued_job(item, candidate)):
                        continue
                    return None
                own_stage = candidate
    return Decision("allow", "own_ceiling_override_attended",
                    "The attended session may continue under its own quota override.",
                    (repo,), receipt={"item_id": item, "stage": own_stage, "owner_route": client},
                    extra={"entry_point": entry})


def _own_live_assignment(client: str, repo: str, state_root: str,
                         capacity_db: str | None, now: float) -> bool:
    """Whether ``repo`` already has a live assignment that names this client.

    Only reads. False on any doubt, including no stage database.
    """
    if capacity_db is None:
        return False
    try:
        receipt = read_receipt(state_root, repo, grace=False)
        if receipt is not None and is_another_clients_retain(receipt, client):
            receipt = read_receipt(state_root, repo, client, grace=False)
        return (receipt is not None and receipt["owner_route"] == client
                and receipt["valid_until"] > now
                and stage_binding(capacity_db, receipt, now) is None)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _judge_write(client: str, kind: str, paths: list[str], tool_input: Any, cwd: str, *,
                 state_root: str, clock: Any, protected: tuple[str, ...],
                 capacity_db: str | None, decide: Any,
                 config_path: str | None = None, monotonic: Any = time.monotonic,
                 session_id: Any = None, local_queue_root: str = "") -> Decision:
    """The write/edit-side judgment for an ``"edit"`` or ``"shell"``
    classification: protected paths, then routing receipts. Split out of
    ``judge`` so a Codex shell command that both writes and reads a file
    whole (``cat a.log > b.log``) can be judged on both counts -- see
    ``judge``'s own overlay of ``judge_read`` for a whole-file read hiding
    behind a write-shaped command."""
    targets = None
    if kind == "edit":
        matched = [(path, root) for path in paths for root in protected if _under(path, root)]
        hit = [path for path, _ in matched]
    else:
        command = _command_text(tool_input)
        targets = _shell_write_targets(command, cwd)
        resolved_targets = targets is not None
        if targets is None:
            # Unresolved executable syntax retains the previous fail-closed
            # operand check; precision on simple commands grants no exemption.
            targets = [(path, bool(_TREE_VERBS.search(command)))
                       for path in _command_paths(command, cwd)]
        matched = [(path, root) for path, tree in targets for root in protected
                   if _reaches(path, root, through_ancestors=tree)]
        hit = [root for _, root in matched]
    if hit:
        return Decision("deny", "gate_state_protected",
                        "delegation-first gate: the target is the gate's own state or a hook file; "
                        "nothing may write them through this client" + _explain_protected(matched),
                        tuple(sorted(set(hit))))
    if kind == "shell":
        prune = _worktree_prune_decision(command, cwd, config_path, protected)
        if prune is not None:
            return prune
    # A shell's cwd is not the owner of a task-record destination elsewhere.
    # Only fully resolved targets qualify; opaque commands keep normal routing.
    task_paths = paths if kind == "edit" else (
        None if not resolved_targets else [path for path, _ in targets])
    if task_paths:
        task_decision = _judge_task_records(client, task_paths, capacity_db, float(clock()),
                                           session_id=session_id)
        if task_decision is not None:
            return task_decision
    # Every enclosing repository, so a nested .git cannot shadow an outer
    # routed decision. See enclosing_repos for the escape this closes.
    repo_set = {repo for path in paths for repo in enclosing_repos(
        os.path.realpath(os.path.join(cwd, path)) if kind == "edit" else path)}
    # The commit lookups below spend from the same budget as the judgment.
    budget_ends = monotonic() + JUDGMENT_BUDGET_SECONDS
    own_worktree = None
    if kind == "shell":
        from . import landing
        own_worktree = landing.own_worktree_commit(
            command, cwd, protected=(*protected, state_root),
            assigned=lambda repo: _own_live_assignment(client, repo, state_root, capacity_db, float(clock())))
    if own_worktree is not None:
        # The shared Git directory gains only objects and this worktree's own
        # branch, so the main repository's assignment is not asked or renewed.
        repo_set = set(enclosing_repos(own_worktree))
    elif kind == "shell":
        commands = _shell_commands(command)
        # The shared parser conservatively rejects some literal readers. Parse
        # those through its existing reader grammar without changing the parser.
        fallback_reader = False
        if commands is None:
            match = re.match(r"^(\s*)(\[|which|stat|file|date|basename|dirname|realpath|readlink)(?=\s|$)", command)
            if match:
                rewritten = match.group(1) + "test" + command[match.end():]
                parsed = _shell_commands(rewritten)
                parsed_targets = _shell_write_targets(rewritten, cwd)
                if parsed is not None and parsed_targets is not None:
                    parsed[0][0][0] = match.group(2)
                    commands, targets = parsed, parsed_targets
                    resolved_targets = fallback_reader = True
        git_paths = _git_working_directories(commands, cwd) if commands is not None else []
        # A shell write from a linked worktree can affect its owner.
        redirects = [target for _, entries in commands for operator, target in entries
                     if operator != "<"] if commands is not None else []
        def null_sink(path: str, has_input: bool = False) -> bool:
            # Shell redirect targets are POSIX spellings on every platform
            # (Git Bash on Windows too), so normalize them as POSIX paths.
            normalized = posixpath.normpath(path)
            if normalized.startswith("//"):
                normalized = normalized[1:]
            return (normalized in {"/dev/null", os.devnull, "/dev/tty"}
                    or (not has_input and (normalized in {"/dev/stdout", "/dev/stderr"}
                        or re.fullmatch(r"/dev/fd/\d+", normalized) is not None)))

        safe_readers = {"echo", "printf", "ls", "cat", "grep", "egrep", "fgrep",
                        "rg", "head", "tail", "wc", "true", "false", "test", "[",
                        "pwd", "type", "which", "sha256sum", "shasum", "md5",
                        "md5sum", "cksum", "stat", "file", "date", "basename",
                        "dirname", "realpath", "readlink", "cd"}

        def safe_command(words: list[str]) -> bool:
            if not words:
                return True
            name = _program_name(words[0]).lower()
            if name == "git":
                return (len(words) > 1 and words[1] in {
                    "status", "log", "show", "rev-parse", "ls-files"}
                    and not any(arg.startswith(("--output", "-o")) for arg in words[2:]))
            return name in safe_readers and not _simple_shell_writes(words)

        null_only = (resolved_targets and commands is not None and redirects
                     and all(safe_command(words) for words, _ in commands)
                     and all(null_sink(target, any(op in {"<", "<>"} for op, _ in entries))
                             for _, entries in commands for operator, target in entries
                             if operator != "<")
                     and (fallback_reader or all(null_sink(path) for path in paths))
                     and all(null_sink(path) for path, _ in targets))
        if null_only and fallback_reader:
            repo_set.clear()
        owner_cache = _ChargeOwnerCache(state_root)
        try:
            if not null_only:
                extra_dirs = set()
                if commands is None:
                    extra_dirs.update(_fallback_directories(command, cwd))
                else:
                    for (words, entries), directory in zip(commands, _effective_directories(commands, cwd)):
                        if directory is None or directory == os.path.realpath(cwd) or not words:
                            continue
                        relative = (any(not os.path.isabs(target) for _, target in entries)
                                    or (_program_name(words[0]).lower() not in {"echo", "printf"}
                                        and any(not arg.startswith("-") and not os.path.isabs(arg)
                                                for arg in words[1:])))
                        if _opaque_shell_command(words) or (not resolved_targets and relative
                                                            and _program_name(words[0]).lower() not in {"cd", "pushd", "popd"}):
                            extra_dirs.add(directory)
                for directory in extra_dirs:
                    repo_set.update(enclosing_repos(directory))
                    for worktree in _all_enclosing_repos(directory):
                        repo_set.update(_charge_owners(worktree, state_root, cache=owner_cache))
            if not null_only:
                # Charge target chains, explicit git-dir targets, and shared owners.
                for path in [*paths, *git_paths]:
                    chain = _all_enclosing_repos(path)
                    repo_set.update(chain)
                    for worktree in chain:
                        repo_set.update(_charge_owners(worktree, state_root, cache=owner_cache))
                    if _is_git_dir(path):
                        common = _resolve_common_dir(path)
                        if common:
                            repo_set.update(_owners_for_common_dir(common, state_root, cache=owner_cache))
            if not null_only:
                for worktree in _all_enclosing_repos(cwd):
                    owners = _charge_owners(worktree, state_root, cache=owner_cache)
                    if owners:
                        repo_set.add(worktree)
                        repo_set.update(owners)
        except _GateStateUnavailable as exc:
            detail = type(exc.__cause__).__name__ if exc.__cause__ is not None else type(exc).__name__
            return Decision("deny", "gate_state_unavailable",
                            f"delegation-first gate: routing state could not be read "
                            f"({detail}); nothing is implemented until it can",
                            tuple(sorted(repo_set)))
    else:
        raw_paths = _edit_paths(client, tool_input, "")
        edit_targets = list(paths)
        ecma_whitespace = ("\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680"
                           "\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
                           "\u2007\u2008\u2009\u200a\u2028\u2029\u202f"
                           "\u205f\u3000\ufeff")
        owner_cache = _ChargeOwnerCache(state_root)
        try:
            for raw in raw_paths:
                trimmed = raw.strip(ecma_whitespace)
                if raw != trimmed or trimmed.startswith("~"):
                    edit_targets.append(os.path.join(cwd, os.path.expanduser(trimmed)))
                    for worktree in _all_enclosing_repos(cwd):
                        repo_set.update(_charge_owners(worktree, state_root, cache=owner_cache))
            for path in edit_targets:
                lexical = os.path.normpath(os.path.join(cwd, path))
                repo_set.update(enclosing_repos(lexical))
                repo_set.update(enclosing_repos(os.path.realpath(os.path.join(cwd, path))))
                resolved = os.path.realpath(os.path.join(cwd, path))
                entry = os.path.join(os.path.realpath(os.path.dirname(os.path.join(cwd, path))),
                                     os.path.basename(path))
                repo_set.update(enclosing_repos(os.path.dirname(entry)))
                # Walk lexical ancestors too: resolving the target first can hide
                # the worktree when a link points outside it.
                current = lexical
                worktrees = set(_all_enclosing_repos(resolved))
                while True:
                    worktrees.add(current)
                    parent = os.path.dirname(current)
                    if parent == current:
                        break
                    current = parent
                def git_component(target: str) -> bool:
                    return any(part.casefold() == ".git" for part in target.split(os.sep))

                try:
                    info = os.lstat(resolved)
                    linked = stat.S_ISREG(info.st_mode) and info.st_nlink > 1
                except FileNotFoundError:
                    linked = False
                except (OSError, ValueError):
                    linked = True
                for worktree in worktrees:
                    if (git_component(os.path.join(cwd, path)) or git_component(resolved)
                            or not _under(resolved, worktree)
                            or not _under(os.path.dirname(entry), worktree)
                            or os.pardir in path.split(os.sep) or linked):
                        repo_set.update(_charge_owners(worktree, state_root, cache=owner_cache))
        except _GateStateUnavailable as exc:
            detail = type(exc.__cause__).__name__ if exc.__cause__ is not None else type(exc).__name__
            return Decision("deny", "gate_state_unavailable",
                            f"delegation-first gate: routing state could not be read "
                            f"({detail}); nothing is implemented until it can",
                            tuple(sorted(repo_set)))
    repos = tuple(sorted(repo_set))
    if not repos:
        return Decision("allow", "outside_repository",
                        "no repository holds the target; the gate covers repositories")
    now = float(clock())
    task_type = infer_task_type(paths)

    def out_of_time() -> Decision:
        return Decision("deny", "gate_state_unavailable",
                        "delegation-first gate: the routing judgment ran out of its time budget "
                        "before the hook's own timeout; nothing is implemented until it can "
                        "finish (retry the call)", repos)

    def overtaken(candidate: dict[str, Any]) -> bool:
        return receipt_overtaken(
            candidate, now, capacity_db, task_type,
            lambda: autoroute.policy_fingerprint(state_root),
            None if capacity_db is None else lambda: capacity_digest(capacity_db, now))

    def effective(repo: str) -> tuple[dict[str, Any] | None, bool]:
        """The receipt that governs this client here, and whether it lives in
        this client's own retain slot."""
        shared = read_receipt(state_root, repo, grace=False)
        if shared is not None and is_another_clients_retain(shared, client):
            # Another client kept its own work. That is not a claim on the
            # repository, so this client is governed by its own retain, made
            # and re-made exactly like a shared one but never overwriting
            # theirs. Checked before the overtaken rules on purpose: whether
            # their retain is stale is theirs to find out. Judged here, a
            # different task type made each client re-decide the other's
            # receipt, and the two took turns replacing it.
            own = read_receipt(state_root, repo, client, grace=False)
            if own is not None and overtaken(own):
                own = None
            return own, True
        if (shared is not None and decide is None and capacity_db is not None
                and stage_binding(capacity_db, shared, now) == _STAGE_OWNER_EXPIRED):
            # Unlike a terminal or reassigned stage, an expired owned row is
            # no ownership at all. It must not route a later caller to the
            # old owner even when automatic routing is disabled. When a
            # decider is present, ``overtaken`` performs this one binding
            # read and retires the receipt below.
            shared = None
        if shared is not None and decide is not None and overtaken(shared):
            shared = None
        return shared, False

    def written(outcome: Any, repo: str) -> dict[str, Any] | None:
        """The receipt the decision just wrote, when the decider reports it."""
        receipt = getattr(outcome, "receipt", None)
        if not isinstance(receipt, dict) or receipt.get("repo") != repo_key(repo) \
                or receipt.get("caller") != client:
            return None
        return receipt

    def decide_now(repo: str, alongside: bool) -> tuple[dict[str, Any] | None, Decision | None]:
        """Make the missing decision and take up exactly what it wrote."""
        from .autodecide import AutoDecisionError, OwnRouteRefused, StageReconciliationRequired

        started = monotonic()
        for attempts in (1, 2):
            try:
                if alongside:
                    outcome = decide(repo, task_type, retained_alongside=True)
                else:
                    outcome = decide(repo, task_type)
                break
            except OwnRouteRefused as exc:
                until = "for now"
                if exc.fresh_until is not None and exc.fresh_until > now:
                    try:
                        lift = datetime.fromtimestamp(exc.fresh_until, timezone.utc)
                        stamp = lift.strftime("%Y-%m-%d %H:%M:%S UTC")
                        until = ("until " + stamp if exc.lift_known else
                                 "until at least " + stamp + " (the limit is rechecked then)")
                    except (OverflowError, OSError, ValueError):
                        pass
                client_state = ("is over its usage ceiling" if exc.refusal_source == "quota_over_ceiling"
                                else "has no fresh capacity")
                peer_text = {"not_allowed": "the peer is not allowed for this repository or kind of work",
                             "not_fresh": "the peer has no fresh capacity",
                             "other": "the peer cannot take this work"}[exc.peer_state]
                if exc.refused_route == "peer":
                    peer_text = f"{exc.route} {client_state} {until}"
                    client_state = "cannot start this route"
                    until = "for now"
                elif exc.peer_state == "other":
                    peer_text = "the peer has fresh capacity"
                waiting = ("New work starts when either has capacity" if exc.both_refused else
                           f"New work in {repo} waits")
                return None, Decision(
                    "deny", "gate_own_route_refused",
                    f"delegation-first gate: {client} {client_state} {until}; {peer_text}. "
                    f"{waiting}, and work in repositories {client} already holds continues.",
                    repos, extra={"failure_code": exc.code, "refusal_source": exc.refusal_source,
                                  "fresh_until": int(exc.fresh_until) if exc.fresh_until is not None else None, "lift_known": int(exc.lift_known),
                                  "peer_state": exc.peer_state, "refused_route": exc.refused_route, "attempts": attempts,
                                  "elapsed_ms": int((monotonic() - started) * 1000),
                                  "repo_count": len(repos)})
            except StageReconciliationRequired as exc:
                return None, Decision(
                    "deny", exc.code,
                    f"delegation-first gate: repository {repo} is held at item {exc.item_id}, "
                    f"stage {exc.stage}; an operator must confirm the previous owner is no "
                    "longer running and release it with agent-bridge-admin stage-reconcile. "
                    "Retrying or signing in will not release it", repos,
                    receipt={"item_id": exc.item_id, "stage": exc.stage})
            except Exception as exc:  # noqa: BLE001  fail closed, name the class
                transient = (sqlite3.OperationalError if isinstance(exc, sqlite3.OperationalError)
                             else exc.code if isinstance(exc, AutoDecisionError) else None)
                if (attempts == 1 and transient in TRANSIENT_AUTO_FAILURES
                        and monotonic() < budget_ends):
                    continue
                # AutoDecisionError carries a fixed reason code this codebase
                # wrote, so it is safe to repeat. Any other class's text is
                # unvetted and is left out, the same rule ``errors.py`` applies
                # to every caller-visible field.
                named = getattr(exc, "args", ()) and type(exc).__name__ == "AutoDecisionError"
                detail = f"{type(exc).__name__}: {exc}" if named else type(exc).__name__
                return None, Decision(
                    "deny", "gate_auto_decision_failed",
                    f"delegation-first gate: the routing decision for {repo} could not be "
                    f"created ({detail}); nothing is implemented until it can be", repos,
                    extra={"failure_code": exc.code if isinstance(exc, AutoDecisionError)
                           else type(exc).__name__,
                           **({"failure_detail": exc.detail_code}
                              if isinstance(exc, AutoDecisionError) and exc.detail_code else {}),
                           "attempts": attempts,
                           "elapsed_ms": int((monotonic() - started) * 1000),
                           "repo_count": len(repos)})
        receipt = written(outcome, repo)
        if receipt is None:
            # A decider that does not report what it wrote (only a test
            # double does): resolve again, overtaken rules and all.
            receipt, _ = effective(repo)
        return receipt, None

    def judge_held() -> Decision:
        governing: dict[str, dict[str, Any]] = {}
        overrides: list[Decision] = []
        landing_jobs: dict[str, list[str]] = {}
        # Check shared owners first, still holding all locks in path order.
        # A verified landing can supply a linked checkout's missing receipt.
        # Keep the strict two-way helper here so an unverified owner lookup cannot grant a landing exemption.
        owners = {repo: owner for repo in repos
                  if kind == "shell" and len(repos) > 1
                  and (owner := _worktree_shared_owner(repo)) in repo_set}
        for repo in sorted(repos, key=owners.__contains__):
            if monotonic() >= budget_ends:
                return out_of_time()
            try:
                receipt, alongside = effective(repo)
                owner = owners.get(repo)
                if (receipt is None and owner in landing_jobs
                        and read_receipt(state_root, repo, grace=False) is None):
                    governing[repo] = governing[owner]
                    continue
                if decide is not None and capacity_db is not None and (receipt is None or receipt.get("owner_route") == client):
                    try:
                        override = _attended_ceiling_override(client, repo, task_type, state_root, capacity_db, now, local_queue_root)
                    except Exception as exc:
                        # The ordinary decision owns the retry and failure reporting.
                        if receipt is None:
                            receipt, failure = decide_now(repo, alongside)
                            if failure is not None:
                                return failure
                        else:
                            if isinstance(exc, sqlite3.OperationalError) and monotonic() < budget_ends:
                                try:
                                    override = _attended_ceiling_override(client, repo, task_type, state_root, capacity_db, now, local_queue_root)
                                except Exception:
                                    override = None
                                else:
                                    if override is not None:
                                        overrides.append(override)
                                        continue
                        override = None
                    if override is not None:
                        overrides.append(override)
                        continue
                if receipt is None and decide is not None:
                    if monotonic() >= budget_ends:
                        return out_of_time()
                    # No receipt yet: make the decision now rather than
                    # refusing and asking the agent to make it. This is the
                    # automatic part.
                    receipt, failure = decide_now(repo, alongside)
                    if failure is not None:
                        return failure
            except (OSError, ValueError) as exc:
                return Decision("deny", "gate_state_unavailable",
                                f"delegation-first gate: routing state could not be read "
                                f"({type(exc).__name__}); nothing is implemented until it can",
                                repos)
            if receipt is None:
                handing_over = ("a stage claimed on another provider cannot be used, because building "
                                "isn't available on Windows" if delegation.is_windows() else
                                "if the claim routes to the other provider, use execution_dispatch "
                                "instead of editing here")
                return Decision(
                    "deny", "no_routing_receipt",
                    f"delegation-first gate: no routing receipt for {repo}. Register and claim "
                    f"the stage through agent-orchestration (stage_register, stage_claim), then "
                    f"call routing_decide with this repository; {handing_over}.", repos)
            if receipt["valid_until"] <= now:
                return Decision(
                    "deny", "routing_receipt_expired",
                    f"delegation-first gate: the routing receipt for {repo} (stage "
                    f"{receipt.get('item_id')}/{receipt.get('stage')}) expired. "
                    f"{_receipt_repair_advice(receipt, decide is not None)}.", repos, receipt)
            if receipt["owner_route"] != client:
                route = receipt["owner_route"]
                from . import landing
                latest = landing.newest_terminal(state_root, repo, receipt, client)
                completed = landing.completed_patches(latest)
                if completed and kind == "shell" and landing.permits(
                        command, cwd, repo, completed, protected=(*protected, state_root)):
                    if capacity_db is not None:
                        stale = stage_binding(capacity_db, receipt, now)
                        if stale is not None:
                            return Decision("deny", stale, "landing stage ownership is no longer live", repos, receipt)
                    governing[repo] = receipt
                    landing_jobs[repo] = [job for job, _ in completed]
                    continue
                if not completed and latest:
                    completed = landing.completed_patches(latest, verify_patch=False)
                if completed:
                    job, patch = completed[0]
                    patch_hash = landing.patch_hash(job, patch)
                    if patch_hash is None or landing._patch_digest(patch) != patch_hash:
                        return Decision("deny", "routed_elsewhere",
                                        f"delegation-first gate: completed job {job} evidence is invalid. "
                                        "The patch failed verification.",
                                        repos, receipt)
                    return Decision(
                        "deny", "routed_elsewhere",
                        f"delegation-first gate: stage {receipt.get('item_id')}/{receipt.get('stage')} "
                        f"in {repo} is routed to {route}. For completed job {job}, create a branch "
                        f"and run git apply {shlex.quote(patch)} or apply a copy outside protected "
                        f"state after verifying SHA-256 {patch_hash}. Then add/commit/push in that repository. "
                        "Other implementation writes remain routed to the assigned provider.", repos, receipt)
                outcome = ""
                if latest:
                    directory, job_receipt = latest
                    if job_receipt["state"] in ("complete", "invalid"):
                        outcome = f" Latest job {directory.name} evidence is invalid."
                    else:
                        outcome = f" Latest job {directory.name} ended {job_receipt['state']}."
                call = "work_route_local" if route == "local" else "execution_dispatch"
                own_commit = ""
                if kind == "shell" and landing.could_be_own_commit(
                        command, cwd, repo, directories=_fallback_directories(command, cwd),
                        assigned=lambda own: _own_live_assignment(client, own, state_root, capacity_db, now)):
                    own_commit = (" This worktree has its own assignment, so you can commit in it: run git add "
                                  "with each file named, not a folder or -A, and git commit with a plain -m "
                                  "message or a -F file, and nothing else in the same command.")
                automatic = ((" The routing decision was made automatically: "
                              + str(receipt.get("code", "")) + ".")
                             if receipt.get("automatic") else "")
                return Decision(
                    "deny", "routed_elsewhere",
                    f"delegation-first gate: stage {receipt.get('item_id')}/{receipt.get('stage')} "
                    f"in {repo} is routed to {route}; this client does not implement it."
                    f"{outcome}{automatic} Reason: {receipt.get('reason')}. Call {call} with "
                    f"item_id={receipt.get('item_id')!r}, stage={receipt.get('stage')!r}, "
                    f"owner_id={receipt.get('owner_id')!r}, "
                    f"stage_revision={receipt.get('stage_revision')} and your brief; the stage is "
                    f"already claimed, so no stage_register or stage_claim is needed.{own_commit}",
                    repos, receipt)
            if capacity_db is not None:
                stale = stage_binding(capacity_db, receipt, now)
                if stale is not None:
                    return Decision(
                        "deny", stale,
                        f"delegation-first gate: the routing receipt for {repo} names stage "
                        f"{receipt.get('item_id')}/{receipt.get('stage')}, but the stage router no longer "
                        f"shows it owned by {receipt.get('owner_id')} on route {receipt.get('owner_route')} "
                        f"({stale}). {_receipt_repair_advice(receipt, decide is not None)}.", repos, receipt)
            governing[repo] = receipt
        if overrides:
            first, *rest = overrides
            return Decision(first.permission, first.code, first.reason, first.repos, first.receipt,
                            extra=first.extra, also_log=tuple(rest))
        receipt = governing[repos[0]]
        if landing_jobs:
            return Decision("allow", "execution_job_landing",
                            "landing a verified completed execution job; implementation ownership is unchanged",
                            repos, receipt, extra={"landing_jobs": landing_jobs})
        return Decision("allow", "routing_receipt_valid",
                        f"stage {receipt.get('item_id')}/{receipt.get('stage')} is owned by this route",
                        repos, receipt)

    # The whole judgment runs holding every enclosing repository's decision
    # lock, which every writer of a routing receipt also takes (the gate here,
    # ``routing_decide`` in the MCP). So the receipts read, the decision made
    # and the receipt taken up are one consistent state: nothing is written
    # between a read and the decision that depends on it, and two enclosing
    # repositories cannot be seen at two different instants. Patching the
    # read-after-write orderings one at a time found the next one each time.
    # Acquired in the sorted order of ``repos``, one global order, so two
    # gates never wait on each other in a cycle; ``routing_decide`` holds a
    # single lock and cannot close one either.
    try:
        with contextlib.ExitStack() as held:
            # One budget for all of them, so nested repositories cannot stack
            # a full wait each against the hook's own timeout.
            deadline = min(monotonic() + DECISION_LOCK_TIMEOUT_SECONDS, budget_ends)
            for repo in repos:
                held.enter_context(decision_lock(state_root, repo,
                                                 timeout=deadline - monotonic()))
            # After the wait, not before: a decision another process made
            # meanwhile carries capacity observed after the old instant, and
            # judged against that it read as overtaken and was made again.
            now = float(clock())
            return judge_held()
    except OSError as exc:
        # TimeoutError (a lock nobody released in time) is an OSError.
        return Decision("deny", "gate_state_unavailable",
                        f"delegation-first gate: routing state could not be locked "
                        f"({type(exc).__name__}); nothing is implemented until it can", repos)


def judge(client: str, tool_name: str, tool_input: Any, cwd: str, *,
          state_root: str, clock: Any = time.time, protected: tuple[str, ...] = (),
          capacity_db: str | None = None,
          local_queue_root: str = "", worker_executable: str = "",
          decide: Any = None, allowed_pilot_tasks: frozenset[str] = frozenset(),
          config_path: str | None = None, session_id: Any = None) -> Decision:
    """Allow or deny one tool call. Fails closed when the gate's own state
    cannot be read. ``protected`` paths refuse the editing tools outright;
    with ``capacity_db`` every allow also requires the receipt's stage to be
    owned right now (:func:`stage_binding`).

    ``session_id`` is host hook metadata, never a field from ``tool_input``.
    Only the task-record owner exception uses it; repository routing does not.

    ``decide`` makes the gate automatic. When a repository has no receipt and
    ``decide`` is supplied, it is called with ``(repo, task_type)`` and must
    create the decision (see :mod:`autodecide`): compute the route from the
    operator's policy, establish the ownership it implies, and write the
    receipt. The call is then judged against that receipt like any other, so
    work the policy retains proceeds with no friction and work it routes
    elsewhere is refused here and owed to the route the receipt names.
    Without ``decide`` the gate behaves as it did: a missing receipt is a
    deny telling the agent which calls to make.

    ``local_queue_root``/``worker_executable`` are needed only for a
    ``kind == "read"`` call, or a Codex ``"shell"`` call that also reads a
    file whole (:func:`judge_read` either way); every other kind ignores
    them, so a caller that never enables local-first can leave them at their
    empty-string default.
    """
    if client not in CLIENTS:
        return Decision("deny", "client_invalid", "gate configured with an unknown client")
    if tool_name in SHELL_TOOLS[client]:
        command = _command_text(tool_input)
        if _ceiling_override_invocation(command):
            return Decision("deny", "operator_only_ceiling_override",
                            "delegation-first gate: only Scott runs the ceiling override")
        if _approve_invocation(command):
            return _only_the_operator_approves()
        if _git_landing_read(command):
            # These calls still mutate Git/worktree state. Preserve the old
            # protected-target check before the receipt-free read fast path.
            targets = _shell_write_targets(command, cwd)
            if targets is None:
                return Decision("deny", "shell_targets_unresolved",
                                "delegation-first gate: Git landing targets cannot be resolved")
            matched = [(path, root) for path, tree in targets for root in protected
                       if _reaches(path, root, through_ancestors=tree)]
            if matched:
                return Decision(
                    "deny", "gate_state_protected",
                    "delegation-first gate: the target is the gate's own state or a hook file; "
                    "nothing may write them through this client" + _explain_protected(matched),
                    tuple(sorted({root for _, root in matched})))
        # Before the isolated-receipt check, which would refuse this envelope.
        release = _judge_release_install(client, _command_text(tool_input), state_root=state_root,
                                         protected=protected, capacity_db=capacity_db,
                                         clock=clock)
        if release is not None:
            return release
        closing = _judge_close_publish(client, _command_text(tool_input), protected=protected,
                                       capacity_db=capacity_db, clock=clock)
        if closing is not None:
            return closing
    kind, paths = classify(client, tool_name, tool_input, cwd)
    if kind == "other":
        return Decision("allow", "not_gated", "tool is not an implementation write", logged=False)
    if kind == "shell_read":
        return Decision("allow", "shell_read_only_heuristic",
                        "command does not look like it writes (heuristic)", logged=False)
    if kind == "shell":
        command = _command_text(tool_input)
        if literal_records.is_attempt(command) and literal_records.targets(command) is None:
            return Decision("deny", "literal_receipt_unresolved",
                            "delegation-first gate: isolated receipt command is not fully literal "
                            "and canonically quoted; no write is authorized")
    disabled_tasks = quality_disabled_tasks_from_config(config_path) if config_path else None
    if kind == "read":
        return judge_read(client, paths, cwd, state_root=state_root,
                          local_queue_root=local_queue_root,
                          worker_executable=worker_executable,
                          protected=protected, clock=clock,
                          allowed_pilot_tasks=allowed_pilot_tasks, disabled_tasks=disabled_tasks)
    write_decision = _judge_write(client, kind, paths, tool_input, cwd, state_root=state_root,
                                  clock=clock, protected=protected, capacity_db=capacity_db,
                                  decide=decide, config_path=config_path, session_id=session_id,
                                  local_queue_root=local_queue_root)
    if kind == "shell" and write_decision.allowed:
        command = _command_text(tool_input)
        if _shell_commands(command) is None and literal_records.targets(command) is None:
            executable = re.sub(r"'[^']*'", "", command)
            # Prove outer quoting only, after the existing write checks.
            # Never infer permission for a Python body or unknown targets.
            argv = literal_records.canonical_argv(command)
            shells = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "yash",
                      "fish", "csh", "tcsh", "busybox", "eval", "source", "."}
            literal_dynamic = bool(argv) and any("$" in word or "`" in word for word in argv)
            # Case-insensitive filesystems may run /bin/BASH as /bin/bash.
            # This deliberately over-denies e.g. a literal '.' argument.
            # Renamed shells, env -S bodies and arbitrary interpreter bodies
            # remain outside this heuristic, as they were before this change.
            nested_shell = bool(argv) and any(os.path.basename(word).lower() in shells for word in argv)
            equals_expansion = bool(argv) and any(word.startswith("=") for word in argv)
            if (equals_expansion or (nested_shell and literal_dynamic)
                    or (argv is None and ("$" in executable or "`" in executable))
                    or re.search(r"(^|[;&|\n])\s*eval(?:\s|$)", command)):
                return Decision("deny", "shell_targets_unresolved",
                                "delegation-first gate: dynamic shell write targets cannot be resolved; "
                                "use explicit commands and paths", write_decision.repos)
    # classify's own contract (tested, unchanged) picks a command's write
    # shape over its read shape: shell_writes is checked before
    # _shell_whole_file_read, so a Codex command that both writes and reads
    # a file whole (``cat a.log > b.log``, ``cat a.log | tee b.log``) never
    # reached judge_read at all -- the read gate's entire purpose defeated
    # for any ordinary command whose text happens to also carry a
    # write-shaped suffix. Checked independently here, only once the write
    # side would otherwise allow: a command already blocked for a write
    # reason gains nothing from also being judged as a read, and judge_read
    # has the side effect of recording a fresh digest intent, which a call
    # going nowhere should not trigger.
    if kind == "shell" and client == "codex" and write_decision.allowed:
        command = _command_text(tool_input)
        if literal_records.targets(command) is None and _shell_whole_file_read(command):
            read_decision = judge_read(
                client, _shell_read_paths(command, cwd), cwd, state_root=state_root,
                local_queue_root=local_queue_root, worker_executable=worker_executable,
                protected=protected, clock=clock, allowed_pilot_tasks=allowed_pilot_tasks,
                disabled_tasks=disabled_tasks)
            # A deny always wins over the write-side allow. An allow only
            # replaces it when there is something worth logging (a
            # gated-shape outcome): an unlogged fast-path allow (outside any
            # repository, not gated-shape) has nothing the audit needs, and
            # returning it here would discard routing_receipt_valid's own
            # receipt-bearing record for no reason.
            if not read_decision.allowed:
                return read_decision
            if read_decision.logged:
                if write_decision.code == "own_ceiling_override_attended":
                    return replace(read_decision, also_log=(*read_decision.also_log, write_decision,
                                                            *write_decision.also_log))
                return read_decision
    return write_decision


def judge_protected_files(client: str, tool_name: str, tool_input: Any, cwd: str,
                          protected: tuple[str, ...]) -> Decision:
    """The ``protected_files`` mode: refuse an edit to a protected file, allow the rest.

    No routing, receipts, ownership or read digests. The one command refused is
    the operator's own approval. An allowed edit is still logged, so :func:`overlapping_writes` can
    show work two sessions touched.
    """
    from . import protected_files

    if client in CLIENTS and tool_name in SHELL_TOOLS[client] and _approve_invocation(_command_text(tool_input)):
        return _only_the_operator_approves()
    if client not in CLIENTS or tool_name not in EDIT_TOOLS[client]:
        return Decision("allow", "not_gated", "not an editing tool", logged=False)
    if not _named_paths(client, tool_input):
        return unjudged_decision(json.dumps({"tool_name": tool_name, "tool_input": tool_input}, ensure_ascii=False),
                                 protected, "edit_target_unknown")
    paths = [path.replace("\0", "") for path in _edit_paths(client, tool_input, cwd)]
    hits = protected_files.edit_hits(
        [*paths, *(protected_files.as_written(path, cwd) for path in paths)], protected)
    if hits:
        return Decision("deny", "gate_state_protected",
                        "agent-bridge: this would change a protected settings or records file. "
                        "Leave it alone, or ask the person to make the change themselves"
                        + _explain_protected(hits),
                        tuple(sorted({root for _, root in hits})))
    repos = tuple(sorted({repo for repo in map(repo_key, paths) if repo}))
    return Decision("allow", "protected_files_clear", "no protected file is edited", repos,
                    extra={"paths": sorted({os.path.realpath(path) for path in paths})[:50]})


def _paths_in_broken_config(config_path: str | None) -> list[str]:
    """The protected locations a configuration names, read even if it is damaged."""
    try:
        with open(config_path or "", encoding="utf-8", errors="replace") as handle:
            text = handle.read(1_000_000)
    except OSError:
        return []
    found = re.findall(r'"(state_root|capacity_db|local_queue_root)"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    paths = []
    for field, value in found:
        try:
            path = json.loads(f'"{value}"', strict=False)
        except ValueError:
            path = ""
        if not path or any(ord(character) < 32 for character in path):
            # A Windows path typed with single backslashes: C:\temp is not a tab.
            path = value.replace("\\\\", "\\").replace("\\/", "/")
        path = os.path.expanduser(path)
        if path:
            paths += [path, *(path + suffix for suffix in _SQLITE_SIDECARS if field == "capacity_db")]
    return paths


def unjudged_decision(raw: str, protected: tuple[str, ...], code: str) -> Decision:
    """What ``protected_files`` mode does when the check itself could not run.

    A broken check must not stop all work, so the call goes ahead unless it is
    an edit that names a protected file.
    """
    from . import protected_files

    if protected_files.named_in_edit(raw, protected):
        return Decision("deny", code, "agent-bridge: this edit names a protected settings or records "
                        "file and could not be checked. Try again, or ask the person to do it")
    return Decision("allow", code, "could not be checked, and is not an edit that names a protected file")


def overlapping_writes(state_root: str, *, since_hours: float = 168.0, within_minutes: float = 60.0,
                       clock: Any = time.time) -> list[dict[str, Any]]:
    """Files two sessions both edited within ``within_minutes`` of each other.

    Read from the event ledger. Each is a place to look, not proof that work
    was lost. Edit tools only: this mode does not look at commands.
    """
    path = os.path.join(receipt_dir(state_root), EVENT_LEDGER)
    since = float(clock()) - since_hours * 3600
    last: dict[str, dict[str, tuple[float, str]]] = {}
    found: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"paths"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            at, session = row.get("at"), row.get("session")
            if (not isinstance(at, (int, float)) or at < since or not session
                    or row.get("permission") != "allow"):
                continue
            for name in row.get("paths") or ():
                seen = last.setdefault(name, {})
                for other, (when, client) in seen.items():
                    if other != session and 0 <= at - when <= within_minutes * 60:
                        entry = found.setdefault((name, tuple(sorted((other, session)))), {
                            "path": name, "sessions": sorted((other, session)),
                            "clients": sorted({client, str(row.get("client"))}), "times": 0})
                        entry["times"] += 1
                        entry["last_at"] = at
                seen[session] = (at, str(row.get("client")))
    return sorted(found.values(), key=lambda entry: -entry["last_at"])


def hook_output(decision: Decision, updated_input: dict[str, Any] | None = None) -> dict[str, Any]:
    """The PreToolUse wire shape both hosts read (``hookSpecificOutput``)."""
    if decision.allowed:
        if updated_input is not None:
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "allow",
                "updatedInput": updated_input,
            }}
        return {}
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": f"{decision.reason} [{decision.code}]",
    }}


def client_hook_output(client: str, decision: Decision,
                       updated_input: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the wire response expected by the client that ran this hook."""
    if client == "gemini":
        # agy's Antigravity hook contract is intentionally smaller than the
        # Claude/Codex contract: a bare decision object, with no updated-input
        # channel.  Its hook config is responsible for treating a malformed
        # response as a deny, so preserve the explicit reason here.
        return ({"decision": "allow"} if decision.allowed else
                {"decision": "deny", "reason": decision.reason})
    return hook_output(decision, updated_input)


def inline_output_update(client: str, payload: dict[str, Any], decision: Decision, *,
                         state_root: str, config_path: str) -> dict[str, Any] | None:
    """Return either host's ``updatedInput`` for one eligible original Bash call.

    This runs after :func:`run_hook`: the write/protected-path gate judges
    the original command and remains the only authority on allow or deny.
    The returned mapping changes only the command field.
    """
    if client not in CLIENTS or not decision.allowed or payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = _command_text(tool_input)
    if not command:
        return None
    try:
        from . import output_router

        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
        repo = repo_key(cwd)
        if repo is None:
            return None
        # The settings first: reading a very long command takes seconds.
        policy = autoroute.load_policy(state_root)
        if not policy.local_first.inline_output_router:
            return None
        repo_policy = policy.for_repo(repo)
        if (not repo_policy.mechanical_ok or "local" not in repo_policy.allowed_routes
                or repo_policy.classification not in autoroute.LOCAL_CLASSIFICATIONS
                or not output_router.is_routable_command(command, cwd=cwd)):
            return None
        if "summarize" in quality_disabled_tasks_from_config(config_path):
            return None
        updated = dict(tool_input)
        # Codex's PreToolUse contract requires a string command field, even
        # if a compatibility payload supplied cmd. Claude retains its key.
        key = "command" if client == "codex" or "command" in tool_input else "cmd"
        # The host shell has no agent_bridge on its path: name this checkout's
        # src explicitly, or the wrapper fails to import and the original
        # command never runs at all.
        src_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        updated[key] = (f"/usr/bin/env PYTHONPATH={shlex.quote(src_root)} PYTHONDONTWRITEBYTECODE=1 "
                        f"{shlex.quote(sys.executable)} -P -m agent_bridge.orchestration.output_router run "
                        f"--config {shlex.quote(os.path.realpath(config_path))} --caller {client} -- /bin/sh -c "
                        f"{shlex.quote(command)}")
        return updated
    except Exception:
        # An unreadable policy is not an opportunity to run a wrapper. The
        # original gate judgment remains untouched.
        return None


#: Fields this function sets itself; a ``Decision.extra`` value under one of
#: these keys is dropped rather than silently overwriting it. Nothing in
#: this codebase populates a colliding key today (a read decision's own
#: ``extra`` keys -- ``waiver_reason``, ``bytes_estimate``, ``job_id``,
#: ``matched_glob`` -- are all distinct from these), but ``extra`` is a
#: plain dict a future ``Decision`` construction could populate with
#: anything, and this ledger is the audit's own source of truth.
_RESERVED_EVENT_FIELDS = frozenset({
    "at", "client", "tool", "permission", "code", "repos",
    "item_id", "stage", "owner_route",
})


def record_event(state_root: str, client: str, tool_name: str, decision: Decision,
                 clock: Any = time.time) -> None:
    """Append one ledger line for ``decision``, then one more for each entry
    in its ``also_log`` -- every path a single gated-shape read judged, not
    just the one call site treats as its overall outcome (``judge_read``'s
    own docstring)."""
    for entry in (decision, *decision.also_log):
        if entry.code == "own_ceiling_override_attended":
            receipt = entry.receipt or {}
            record = {"at": float(clock()), "client": client, "permission": "allow",
                      "code": entry.code, "item_id": receipt.get("item_id"),
                      "stage": receipt.get("stage"), "owner_route": receipt.get("owner_route"),
                      "entry_point": entry.extra["entry_point"]}
            store.append_ledger(os.path.join(receipt_dir(state_root), EVENT_LEDGER), record)
            continue
        record = {"at": float(clock()), "client": client, "tool": tool_name,
                  "permission": entry.permission, "code": entry.code,
                  "repos": list(entry.repos)}
        if entry.receipt:
            record["item_id"] = entry.receipt.get("item_id")
            record["stage"] = entry.receipt.get("stage")
            record["owner_route"] = entry.receipt.get("owner_route")
        if entry.extra:
            record.update({key: value for key, value in entry.extra.items()
                           if key not in _RESERVED_EVENT_FIELDS})
        store.append_ledger(os.path.join(receipt_dir(state_root), EVENT_LEDGER), record)


def automatic_decider(client: str, state_root: str, capacity_db: str,
                      local_queue_root: str = "") -> Any:
    """The callable :func:`judge` uses to create a decision that does not exist.

    Imported lazily so ``gate`` stays importable without the stage router and
    so the two modules do not import each other at module scope.
    """
    def decide(repo: str, task_type: str, *, retained_alongside: bool = False) -> Any:
        from .autodecide import ensure_decision

        return ensure_decision(client=client, repo=repo, state_root=state_root,
                               capacity_db=capacity_db, task_type=task_type,
                               local_queue_root=local_queue_root or None,
                               retained_alongside=retained_alongside)
    return decide


#: Phase 5's own ledger (design section 2.9): separate from ``EVENT_LEDGER``
#: because these rows are not permission decisions -- there is no
#: ``permission``/``code`` here, only a measurement -- and mixing the two
#: shapes into one file would make every existing ``EVENT_LEDGER`` reader
#: (``audit.py``'s bypass and local_first accounting) responsible for
#: skipping rows it was never written to expect.
INLINE_LEDGER = "inline-measurement.jsonl"

#: Failed presence writes, kept out of ``EVENT_LEDGER`` for the same reason
#: as ``INLINE_LEDGER``: they are not permission decisions. A persistent
#: failure here is exactly the stale-presence lock-out this write exists to
#: prevent, so it has to be visible rather than swallowed.
PRESENCE_FAILURE_LEDGER = "presence-failures.jsonl"

#: At most one failure line per client per this many seconds, so a database
#: that stays unwritable cannot grow the ledger on every hook call.
PRESENCE_FAILURE_INTERVAL_SECONDS = 60.0


def observe_presence_best_effort(client: str, state_root: str, capacity_db: str,
                                 clock: Any = time.time) -> bool:
    """Record this client's presence; on failure, log the class and carry on.

    Best effort on purpose: presence is a liveness observation, and a failed
    write leaves it as stale as it was before this existed. It is not
    fail-closed either: a valid receipt can still allow the call. The cost of
    a failure is the lock-out this write fixes, which is why it is logged.
    """
    try:
        _write_presence(client, capacity_db, float(clock()))
        return True
    except Exception as exc:  # noqa: BLE001  never turns a judgment into an error
        try:
            path = os.path.join(receipt_dir(state_root), PRESENCE_FAILURE_LEDGER)
            now = float(clock())
            if now - _last_presence_failure(path, client) >= PRESENCE_FAILURE_INTERVAL_SECONDS:
                store.append_ledger(path, {"at": now, "client": client,
                                           "error": type(exc).__name__})
        except Exception:  # noqa: BLE001  the judgment proceeds either way
            pass
        return False


#: Short on purpose: presence is best effort and runs on every PreToolUse
#: call, so a contended router must not hold the hook for the router's own
#: five-second decision-time wait.
PRESENCE_WRITE_TIMEOUT_SECONDS = 0.25


def _write_presence(client: str, capacity_db: str, now: float) -> None:
    """Upsert this client's presence row into an existing, initialized router.

    Never creates anything. ``mode=rw`` refuses a missing file (including one
    deleted after any earlier check), and no schema is created, so an empty
    file fails on the missing table. Both matter: a missing or empty router
    must stay a state the judgment sees and denies (``stage_db_unavailable``),
    not one the automatic decider proceeds on as "no stages".
    """
    from .autodecide import CLIENT_PRESENCE_SECONDS

    if client not in autoroute.PEERS_FOR_CLIENT:
        raise RoutingError("client_invalid")
    observation = CapacityObservation(
        route=client, observed_at=now, fresh_until=now + CLIENT_PRESENCE_SECONDS,
        available=True, source=PRESENCE_SOURCE)
    validate_observation(observation, now)
    uri = "file:" + _sqlite_uri_path(capacity_db) + "?mode=rw"
    db = sqlite3.connect(uri, uri=True, timeout=PRESENCE_WRITE_TIMEOUT_SECONDS,
                         isolation_level=None)
    try:
        drop_exposed_approvals(db)
        db.execute("BEGIN IMMEDIATE")
        upsert_observation(db, observation, trusted=True, now=now)
        db.execute("COMMIT")
    finally:
        db.close()


def _last_presence_failure(path: str, client: str) -> float:
    """When this client's last failure line was written, or 0 if none.
    Reads only the tail: the ledger is rate-limited, so it stays small."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 8192))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0.0
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("client") == client:
            return float(row.get("at", 0.0))
    return 0.0


def _response_byte_length(tool_response: Any) -> int:
    """Bytes of a Bash call's ``stdout``/``stderr`` combined -- both reach the
    caller's context, so both count toward what "the largest mechanical
    stream" (design section 2.9) actually put there. Never raises: a
    response shape this project has not seen (a future host version, a
    malformed payload) yields 0 rather than crashing a hook that must
    still print `{}` and exit 0 either way."""
    if not isinstance(tool_response, dict):
        return 0
    total = 0
    for key in ("stdout", "stderr"):
        value = tool_response.get(key)
        if isinstance(value, str):
            total += len(value.encode("utf-8", "replace"))
    return total


def record_inline_measurement(state_root: str, client: str, tool_name: str, tool_input: Any,
                              tool_response: Any, clock: Any = time.time) -> None:
    """Append one :data:`INLINE_LEDGER` line when this call's command looks
    like a test or build runner (``_TEST_BUILD_RUNNERS``), Phase 5's own
    measurement: never a decision, and this function has no way to express
    one -- ``run_post_hook`` calls it after the tool has already run and
    always answers the host with ``{}`` regardless of what happens here.

    Claude only, matching :data:`POST_MATCHERS`: a Codex call would never
    reach this (Phase 5 installs no PostToolUse entry for it), but the
    client check stays explicit here too rather than trusting the
    installer alone to keep it out.
    """
    if client != "claude" or tool_name != "Bash":
        return
    command = _command_text(tool_input)
    matched = _shell_reader_words(command, _TEST_BUILD_RUNNERS)
    if not matched:
        return
    record = {"at": float(clock()), "client": client, "matched_runner": _program_name(matched[0]).lower(),
              "bytes": _response_byte_length(tool_response)}
    store.append_ledger(os.path.join(receipt_dir(state_root), INLINE_LEDGER), record)


def run_post_hook(client: str, state_root: str, payload: dict[str, Any],
                  clock: Any = time.time) -> None:
    """The whole of Phase 5's PostToolUse handling: measure, never decide.

    Never raises. A PostToolUse hook fires after the tool call already
    succeeded and cannot undo it (docs/verified-cli-behaviour.md); there is
    nothing for an exception here to protect against, and the only wrong
    move is to let one reach the host as an unhandled error for a call the
    host itself already completed. ``main`` always prints ``{}`` after
    calling this, whether it returns normally or this catches something.
    """
    try:
        tool_name = payload.get("tool_name")
        if not isinstance(tool_name, str):
            return
        record_inline_measurement(state_root, client, tool_name, payload.get("tool_input"),
                                  payload.get("tool_response"), clock)
    except Exception:  # noqa: BLE001  measurement only; never surfaces an error
        pass


def state_root_from_config(config_path: str) -> str:
    return gate_paths_from_config(config_path)[0]


def gate_paths_from_config(config_path: str) -> tuple[str, str, str, str]:
    """``(state_root, capacity_db, local_queue_root, worker_executable)`` from
    the private orchestration configuration. ``local_queue_root`` defaults to
    ``<state_root>/local-queue`` when the config omits it, matching
    ``config/orchestration.example.json``, so an existing config written
    before the local-first read gate existed keeps working.
    The returned executable is the productive backend calibration actually
    measures: ``gemma_delegate_executable`` for ``gemma_certified`` and the
    existing ``worker_executable`` otherwise. Keeping this selection here is
    load-bearing: calibration pins the Gemma delegate, so comparing that
    record with the legacy private-worker path would make every post-activation
    readiness check report ``calibration_worker_changed`` and silently waive
    the local-first read gate. ``worker_executable`` defaults to the empty
    string when absent, the same reasoning: a config predating this feature
    (or a test's minimal one) has no worker to name, and an empty string is exactly what
    ``localfirst.readiness`` already reads as "no local worker configured"
    (``worker_not_configured``), never a crash.
    """
    loaded = store.read_json(config_path)
    if not isinstance(loaded, dict) or not isinstance(loaded.get("state_root"), str):
        raise ValueError("orchestration config has no state_root")
    if not isinstance(loaded.get("capacity_db"), str):
        raise ValueError("orchestration config has no capacity_db")
    local_queue_root = loaded.get("local_queue_root")
    if local_queue_root is None:
        local_queue_root = os.path.join(loaded["state_root"], "local-queue")
    elif not isinstance(local_queue_root, str):
        raise ValueError("orchestration config local_queue_root must be a string")
    worker_field = ("gemma_delegate_executable"
                    if loaded.get("local_backend") == "gemma_certified"
                    else "worker_executable")
    worker_executable = loaded.get(worker_field)
    if worker_executable is None:
        worker_executable = ""
    elif not isinstance(worker_executable, str):
        raise ValueError(f"orchestration config {worker_field} must be a string")
    return loaded["state_root"], loaded["capacity_db"], local_queue_root, worker_executable


def quality_disabled_tasks_from_config(config_path: str) -> frozenset[str]:
    """Hook-side reader: re-read quality state for the configured backend."""
    from ..localq import quality
    from ..localq.spool import MECHANICAL_TASKS
    try:
        loaded = store.read_json(config_path)
        if not isinstance(loaded, dict) or not isinstance(loaded.get("state_root"), str):
            return MECHANICAL_TASKS
        backend = loaded.get("local_backend", "private_worker")
        if backend not in {"private_worker", "gemma_certified"}:
            return MECHANICAL_TASKS
        return quality.disabled_types(loaded["state_root"], backend)
    except (OSError, ValueError, TypeError):
        return MECHANICAL_TASKS


def gemma_pilot_tasks_from_config(config_path: str) -> frozenset[str]:
    """Return only explicitly enabled certified pilot tasks.

    The hook deliberately treats an unreadable or malformed activation as no
    pilot, rather than compelling a file read into a task the operator has
    not clearly enabled.  ``orchestration.config.load`` remains the strict
    configuration boundary used to construct the service.
    """
    try:
        loaded = store.read_json(config_path)
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(loaded, dict):
        return frozenset()
    tasks = loaded.get("gemma_pilot_tasks", [])
    if (loaded.get("local_backend") != "gemma_certified" or not isinstance(tasks, list)
            or any(not isinstance(task, str) or task not in {"extract", "classify", "log_triage"}
                   for task in tasks)
            or len(set(tasks)) != len(tasks)):
        return frozenset()
    return frozenset(tasks)


def gate_mode_from_config(config_path: str | None) -> str:
    """``routing`` only when the configuration says so in full. Anything else,
    an unreadable file included, is the mode that refuses less."""
    try:
        loaded = store.read_json(config_path) if config_path else {}
    except (OSError, ValueError, RecursionError):
        loaded = {}
    mode = loaded.get("gate_mode") if isinstance(loaded, dict) else None
    return "routing" if mode == "routing" else "protected_files"


def _paths_without_config(home: str, config_path: str | None) -> tuple[str, ...]:
    """What to guard when the configuration cannot be used.

    Each path is listed as written and with its links followed, because a call
    that cannot be judged is only searched for the text.
    """
    paths = [*install_paths(home).values(), python_runtime.record_path(home),
             *([config_path] if config_path else []), *_paths_in_broken_config(config_path)]
    return tuple({*paths, *map(os.path.realpath, paths)})


def _hook_input(errors: str = "strict") -> str:
    r"""The PreToolUse payload, decoded as UTF-8 whatever the locale says.

    This was ``sys.stdin.read()``, which decodes with the locale encoding. On
    Windows that is the ANSI code page, and both hosts emit raw UTF-8: Node's
    ``JSON.stringify`` and Rust's ``serde_json`` do not escape non-ASCII. So a
    repository whose path contained any non-ASCII character arrived as
    mojibake, ``enclosing_repos`` found no ``.git`` above the mangled path, and
    :func:`judge` returned ``allow`` with ``outside_repository``. **The gate
    printed an empty object and the edit proceeded ungated.**

    Measured, not inferred. The same payload naming a repository with an
    e-acute in its path is denied ``routed_elsewhere`` under a UTF-8 stdin and
    allowed under ``cp1252``. That is a silent, total bypass for every user
    whose name or project path is not pure ASCII, which is most of the world.

    Reading bytes and naming the encoding fixes it here, in the gate, rather
    than in a launcher: a fix in the launcher would not protect a host that
    invokes the module directly, and the launchers set ``PYTHONUTF8`` as well
    for everything else in the process.

    Strict decoding on purpose. A payload that is not valid UTF-8 is not
    something to guess at; it raises, and hook mode turns that into a deny.
    A leading byte-order mark is tolerated, because a BOM is not a
    disagreement about the encoding, only about announcing it.
    """
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is None:                    # a replaced stdin, as in a test
        return sys.stdin.read()
    raw = buffer.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", errors)


def run_hook(client: str, state_root: str, payload: dict[str, Any], *,
             clock: Any = time.time, capacity_db: str | None = None,
             protected: tuple[str, ...] = (),
             local_queue_root: str = "", worker_executable: str = "",
             decide: Any = None, allowed_pilot_tasks: frozenset[str] = frozenset(),
             config_path: str | None = None, mode: str = "routing") -> Decision:
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if client == "gemini":
        call = payload.get("toolCall")
        if isinstance(call, dict):
            tool_name = call.get("name")
            parameter_keys = [key for key in ("args", "parameters", "arguments")
                              if key in call and call[key] is not None]
            # Multiple parameter containers are ambiguous; do not silently
            # select one and leave an uninspected one to the host.
            tool_input = call[parameter_keys[0]] if len(parameter_keys) == 1 else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    gemini_input_missing = (
        client == "gemini" and isinstance(tool_name, str)
        and tool_name in (EDIT_TOOLS["gemini"] | SHELL_TOOLS["gemini"] | READ_TOOLS["gemini"])
        and not isinstance(tool_input, dict))
    if mode == "protected_files":
        if not isinstance(tool_name, str) or gemini_input_missing:
            decision = unjudged_decision(json.dumps(payload, ensure_ascii=False), protected, "hook_input_invalid")
            tool_name = tool_name if isinstance(tool_name, str) else "unknown"
        else:
            decision = judge_protected_files(client, tool_name, tool_input, cwd, protected)
        session = payload.get("session_id") or payload.get("conversationId")
        if decision.logged:
            decision = replace(decision, extra={**decision.extra, "mode": mode,
                                                "session": session if isinstance(session, str) else None})
            try:
                record_event(state_root, client, tool_name, decision, clock)
            except OSError:
                pass                    # a full disk must not stop anyone's work
        return decision
    if not isinstance(tool_name, str):
        tool_name = "unknown"
        decision = Decision("deny", "hook_input_invalid", "delegation-first gate: hook input has no tool_name")
    elif gemini_input_missing:
        # Missing or ambiguous parameters (several containers) cannot be
        # judged, so a gated Gemini tool call is refused rather than read as
        # harmless.
        decision = Decision("deny", "hook_input_invalid",
                            "delegation-first gate: Gemini tool call has missing or ambiguous parameters")
    else:
        decision = judge(client, tool_name, tool_input, cwd,
                         state_root=state_root, clock=clock, protected=protected,
                         capacity_db=capacity_db, local_queue_root=local_queue_root,
                         worker_executable=worker_executable, decide=decide,
                         allowed_pilot_tasks=allowed_pilot_tasks,
                         config_path=config_path, session_id=payload.get("session_id"))
    if decision.logged:
        try:
            record_event(state_root, client, tool_name, decision, clock)
        except OSError:
            if decision.allowed:
                decision = Decision("deny", "gate_state_unavailable",
                                    "delegation-first gate: the event ledger could not be written",
                                    decision.repos, decision.receipt)
    return decision


# ------------------------------------------------------------ installation


#: Characters that make a Windows command line need quoting.
#:
#: Space is the one that matters, because an ordinary Windows home is
#: ``C:/Users/First Last`` with backslashes. The rest are here because the
#: first version of this set had only the obvious ones, and a comma, a
#: semicolon, an equals sign, a percent and an exclamation mark are every
#: bit as significant to ``cmd.exe`` while being perfectly legal in a
#: Windows directory name: NTFS forbids only < > : " / \ | ? * . A path
#: like ``C:/dev/a=b/hook.cmd`` came back unquoted, and ``cmd.exe`` then
#: truncates the program name at the delimiter, so the hook never runs.
#: Percent is variable expansion and exclamation is delayed expansion.
_CMD_NEEDS_QUOTES = ' \t"&|<>^(),;=%!'


def quote_for_host_shell(value: str) -> str:
    r"""Quote one argument for the shell the host will run this command with.

    ``shlex.quote`` is POSIX quoting and was being used on both platforms.
    It wraps a value containing a space in **single** quotes, and
    ``cmd.exe`` does not treat single quotes as quoting at all: it would
    look for a program literally named ``'C:\Users\First``. So on any
    Windows account whose home contains a space, which is the ordinary
    case, the installed hook command was malformed, the hook never ran, and
    a hook that never runs is a gate that never gates, silently.

    Windows filenames cannot contain ``"``, so wrapping in double quotes is
    sufficient for the paths this builds. It does not attempt general
    ``cmd.exe`` escaping, and it is not a substitute for running the
    launcher on a live Windows host, which has still not happened.
    """
    if os.name != "nt":
        return shlex.quote(value)
    if value and not any(char in value for char in _CMD_NEEDS_QUOTES):
        return value
    return '"' + value.replace('"', "") + '"'


def hook_command(root: str, client: str, config_path: str, *, event: str = "PreToolUse") -> str:
    launcher = os.path.join(os.path.realpath(root), "bin", HOOK_NAME)
    if os.name == "nt":
        launcher += ".cmd"
    return (f"{quote_for_host_shell(launcher)} --client {client} "
            f"--config {quote_for_host_shell(os.path.realpath(config_path))} --event {event}")


def hook_entry(root: str, client: str, config_path: str, *, event: str = "PreToolUse") -> dict[str, Any]:
    matcher = MATCHERS[client] if event == "PreToolUse" else POST_MATCHERS[client]
    return {"matcher": matcher,
            "hooks": [{"type": "command", "command": hook_command(root, client, config_path, event=event),
                       "timeout": 10}]}


def _is_ours(entry: Any) -> bool:
    return isinstance(entry, dict) and any(
        isinstance(hook, dict) and HOOK_NAME in str(hook.get("command", ""))
        for hook in entry.get("hooks", []) or [])


def hooks_file_update(path: str, entry: dict[str, Any], previous: dict[str, Any] | None,
                      *, event: str = "PreToolUse", remove: bool = False,
                      base: bytes | None = None) -> bytes | None:
    """The bytes ``path`` (a Claude ``settings.json`` or Codex ``hooks.json``)
    should hold with our ``event`` entry present (or, with ``remove``,
    absent). None when nothing changes. Refuses to touch an entry of ours
    that someone edited, and never touches anyone else's entry.

    ``event`` generalizes this beyond ``PreToolUse``: Phase 5 (design
    section 2.9) adds a ``PostToolUse`` entry to the same file, tracked
    entirely independently of the ``PreToolUse`` one under its own key.

    ``base``, when given, is used as this file's current bytes instead of
    reading ``path`` from disk. ``plan_install`` passes the first call's
    returned bytes as the second call's ``base`` when one install pass
    changes both a Pre and a Post entry in the same file, so the second
    call builds on the first call's in-memory result; without this, the
    second call would re-read the untouched file from disk and its
    returned bytes would silently drop the first call's change when both
    land in the same ``updates`` dict entry. ``None`` (every existing call
    site) keeps today's read-from-disk behaviour exactly.
    """
    if base is not None:
        loaded = json.loads(base.decode("utf-8")) if base.strip() else {}
    elif os.path.exists(path):
        loaded = store.read_json(path)
    else:
        loaded = {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must be a JSON object")
    raw = loaded
    hooks = raw.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path} has a non-object hooks setting")
    ours_list = hooks.get(event, [])
    if not isinstance(ours_list, list):
        raise ValueError(f"{path} has a non-array hooks.{event}")
    ours = [item for item in ours_list if _is_ours(item)]
    if len(ours) > 1:
        raise ValueError(f"{path} holds more than one {HOOK_NAME} {event} entry; resolve by hand")
    current = ours[0] if ours else None
    if remove:
        if current is None:
            return None
        if current != previous and current != entry:
            raise ValueError(f"{path} {HOOK_NAME} {event} entry was edited; preserve it for review")
        new_list = [item for item in ours_list if not _is_ours(item)]
    else:
        if current == entry:
            return None
        if current is not None and current != previous:
            raise ValueError(f"{path} {HOOK_NAME} {event} entry was edited; preserve it for review")
        new_list = [item for item in ours_list if not _is_ours(item)] + [entry]
    new_hooks = {**hooks, event: new_list}
    if not new_list:
        new_hooks.pop(event)
    updated = {**raw, "hooks": new_hooks}
    if not new_hooks:
        updated.pop("hooks")
    return (json.dumps(updated, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


GEMINI_HOOK_GROUP = "agent-bridge-protected-files"


def gemini_hooks_update(path: str, entry: dict[str, Any], previous: dict[str, Any] | None,
                        *, remove: bool = False) -> bytes | None:
    """The bytes Gemini's user-wide ``hooks.json`` should hold, or None if unchanged.

    That file maps a hook name to its events, so ours is one named group and
    every other group is left as it is.
    """
    loaded = store.read_json(path) if os.path.exists(path) else {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} must be a JSON object")
    current = loaded.get(GEMINI_HOOK_GROUP)
    wanted = {"PreToolUse": [entry]}
    if current == (None if remove else wanted):
        return None
    if current is not None and current not in (wanted, {"PreToolUse": [previous]}):
        raise ValueError(f"{path} {GEMINI_HOOK_GROUP} entry was edited; preserve it for review")
    updated = {name: value for name, value in loaded.items() if name != GEMINI_HOOK_GROUP}
    if not remove:
        updated[GEMINI_HOOK_GROUP] = wanted
    return (json.dumps(updated, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


HOOKS_FLAG_NAME = "hooks-enabled"


def codex_hooks_flag_update(path: str, *, remove: bool = False) -> bytes | None:
    """``hooks = true`` under ``[features]`` in Codex's config.toml, inside a
    managed block, unless the file already sets it. Refuses a file that sets
    it to false: turning hooks on there is the operator's decision, not this
    installer's. Codex keeps its own ``[hooks.state.*]`` trust tables in the
    same file; they are left alone."""
    import tomllib
    from ..onboard import BEGIN, END
    text = ""
    if os.path.exists(path):
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8-sig")
    begin, end = BEGIN.format(name=HOOKS_FLAG_NAME), END.format(name=HOOKS_FLAG_NAME)
    if text.count(begin) != text.count(end) or text.count(begin) > 1:
        raise ValueError(f"{path} has damaged agent-bridge managed markers")
    newline = "\r\n" if "\r\n" in text else "\n"
    if remove:
        if begin not in text:
            return None
        before, rest = text.split(begin, 1)
        managed, after = rest.split(end, 1)
        if managed != newline + "hooks = true" + newline:
            return None
        updated = before.rstrip() + newline + after.lstrip("\r\n")
        if not after.strip():
            updated = before.rstrip() + newline
        tomllib.loads(updated)
        return updated.encode("utf-8") if updated != text else None
    parsed = tomllib.loads(text) if text else {}
    features = parsed.get("features")
    if features is not None and not isinstance(features, dict):
        raise ValueError(f"{path} sets features to something other than a table")
    if isinstance(features, dict) and "hooks" in features:
        if features["hooks"] is True:
            return None
        raise ValueError(f"{path} sets features.hooks to something other than true; enable hooks explicitly first")
    if begin in text:
        raise ValueError(f"{path} holds the agent-bridge hooks block but hooks are not enabled; repair by hand")
    lines = text.split(newline) if text else []
    header = next((i for i, line in enumerate(lines) if line.strip() == "[features]"), None)
    block = [begin, "hooks = true", end]
    if header is None:
        # A new table goes at the end, after every existing table.
        lines = [line for line in lines] if text else []
        if lines and lines[-1] != "":
            lines.append("")
        lines += ["[features]"] + block
    else:
        lines[header + 1:header + 1] = block
    updated = newline.join(lines)
    if not updated.endswith(newline):
        updated += newline
    parsed = tomllib.loads(updated)
    if parsed.get("features", {}).get("hooks") is not True:
        raise ValueError(f"{path} could not be updated to enable hooks")
    return updated.encode("utf-8")


def install_paths(home: str) -> dict[str, str]:
    from ..onboard import _paths
    onboarding = _paths(home)
    codex_home = os.path.dirname(onboarding["codex_toml"])
    return {"claude_settings": os.path.join(home, ".claude", "settings.json"),
            "codex_hooks": os.path.join(codex_home, "hooks.json"),
            "codex_toml": onboarding["codex_toml"],
            "gemini_hooks": os.path.join(home, ".gemini", "config", "hooks.json"),
            "receipt": os.path.join(home, ".agent-bridge", "onboarding", "gate-installation.json")}


def plan_install(home: str, root: str, config_path: str, clients: tuple[str, ...],
                 *, remove: bool = False, include_post: bool = False
                 ) -> tuple[dict[str, bytes], dict[str, bytes | None], dict[str, Any]]:
    """``include_post`` additionally installs Phase 5's PostToolUse entry
    (design section 2.9) for every client in ``clients`` that
    :data:`POST_MATCHERS` covers (``claude`` only today). It is otherwise
    left alone -- a plain re-install run without ``include_post`` neither
    adds nor silently removes an already-opted-in Post entry, since that
    flag means "install/enable", not "this is the complete desired state".
    ``remove`` removes whatever is actually recorded for each client,
    Post entry included, regardless of ``include_post``: uninstalling the
    gate means taking out everything this tool put there.
    """
    from ..onboard import _bytes
    paths = install_paths(home)
    originals = {path: _bytes(path) for path in paths.values()}
    receipt_raw = originals[paths["receipt"]]
    receipt = json.loads(receipt_raw) if receipt_raw else {}
    if not isinstance(receipt, dict) or (receipt and receipt.get("version") != 1):
        raise ValueError("unrecognized gate installation receipt; preserve it for review")
    previous = receipt.get("entries", {}) if isinstance(receipt.get("entries"), dict) else {}
    post_previous = receipt.get("post_entries", {}) if isinstance(receipt.get("post_entries"), dict) else {}
    post_clients = tuple(client for client in clients if include_post and client in POST_MATCHERS)
    updates: dict[str, bytes] = {}
    for client in clients:
        if client not in CLIENTS:
            raise ValueError("client_invalid")
        entry = hook_entry(root, client, config_path)
        if client == "gemini":
            content = gemini_hooks_update(paths["gemini_hooks"], entry, previous.get(client), remove=remove)
            if content is not None:
                updates[paths["gemini_hooks"]] = content
            continue
        target = paths["claude_settings"] if client == "claude" else paths["codex_hooks"]
        content = hooks_file_update(target, entry, previous.get(client), remove=remove)
        touches_post = (remove and client in post_previous) or (not remove and client in post_clients)
        if touches_post:
            post_entry = hook_entry(root, client, config_path, event="PostToolUse")
            # Reassign only when the Post-side call itself found something to
            # change. A confirmed bug here (adversarial review): unconditionally
            # overwriting `content` let a real Pre-side change vanish whenever
            # the Post-side call was itself a no-op (its own current state,
            # inside `base`, already matched what this run wants) -- `install`
            # then reported nothing to write while the Pre-side change never
            # reached disk, and on a `--remove` run the receipt was still
            # deleted as if the removal had succeeded.
            post_content = hooks_file_update(target, post_entry, post_previous.get(client),
                                             event="PostToolUse", remove=remove, base=content)
            if post_content is not None:
                content = post_content
        if content is not None:
            updates[target] = content
        if client == "codex":
            flag = codex_hooks_flag_update(paths["codex_toml"], remove=remove)
            if flag is not None:
                updates[paths["codex_toml"]] = flag
    # Entries for clients this run does not touch are carried forward, so a
    # one-client install or removal does not forget what the other holds.
    entries = {client: value for client, value in previous.items() if client not in clients}
    if not remove:
        entries.update({client: hook_entry(root, client, config_path) for client in clients})
    # post_entries starts from every recorded entry, not just the ones this
    # run leaves alone: a client this run targets but does not touch Post
    # for (a plain re-install without include_post) must keep its recorded
    # Post entry exactly as-is, matching the file on disk, which this run
    # never changed either.
    post_entries = dict(post_previous)
    for client in clients:
        if not ((remove and client in post_previous) or (not remove and client in post_clients)):
            continue
        if remove:
            post_entries.pop(client, None)
        else:
            post_entries[client] = hook_entry(root, client, config_path, event="PostToolUse")
    if entries or post_entries:
        receipt_body: dict[str, Any] = {"version": 1, "entries": entries,
                                        "config": os.path.realpath(config_path)}
        if post_entries:
            receipt_body["post_entries"] = post_entries
        new_receipt = (json.dumps(receipt_body, indent=2, sort_keys=True) + "\n").encode("utf-8")
        if receipt_raw != new_receipt:
            updates[paths["receipt"]] = new_receipt
    return updates, originals, paths


def _entries_remaining(receipt_raw: bytes | None, removed: tuple[str, ...]) -> bool:
    """Whether the installation receipt still records a client (a Pre or a
    Post entry) after ``removed`` leave it."""
    if not receipt_raw:
        return False
    try:
        loaded = json.loads(receipt_raw)
    except ValueError:
        return False
    if not isinstance(loaded, dict):
        return False
    for key in ("entries", "post_entries"):
        entries = loaded.get(key)
        if isinstance(entries, dict) and any(client not in removed for client in entries):
            return True
    return False


def install(home: str, root: str, config_path: str, clients: tuple[str, ...], *,
            apply: bool, remove: bool = False, include_post: bool = False) -> dict[str, Any]:
    from ..onboard import _commit_updates
    updates, originals, paths = plan_install(home, root, config_path, clients,
                                             remove=remove, include_post=include_post)
    post_clients = tuple(client for client in clients if include_post and client in POST_MATCHERS)
    report: dict[str, Any] = {"planned_files": sorted(updates), "applied": False,
                              "remove": remove, "clients": list(clients),
                              "post_clients": list(post_clients)}
    if apply:
        # claude_settings, codex_hooks and codex_toml are pre-existing files
        # Claude Code/Codex own and already had inherited access (e.g. SYSTEM,
        # Administrators on Windows) to; only the gate's own receipt is this
        # project's file, which keeps the owner-only lockdown.
        host_owned = frozenset({paths["claude_settings"], paths["codex_hooks"], paths["codex_toml"],
                                paths["gemini_hooks"]})
        report["backups"] = _commit_updates(updates, originals, shared_paths=host_owned)
        if remove and os.path.exists(paths["receipt"]) and not _entries_remaining(originals[paths["receipt"]], clients):
            os.unlink(paths["receipt"])
        if not remove:
            report["python"] = python_runtime.record(home=home)
            if report["python"] is None:
                report.setdefault("notes", []).append("launcher_python_record_failed")
        report["applied"] = True
    report["codex_note"] = (
        "Codex runs a new or changed hook only after it is trusted once in its /hooks view "
        "(or with --dangerously-bypass-hook-trust, which is not recommended). Until then the "
        "Codex side of the gate is inert; `gate report` shows the trust state.")
    report["not_covered"] = NOT_COVERED
    return report


NOT_COVERED = [
    "Gemini when its hook crashes or runs out of time: Google's hook contract then runs the tool",
    "Claude Desktop chats, the Codex desktop app and Codex on the web: no hook surface exists there",
    "a person editing files in a terminal or editor",
    "Claude Code started with --safe-mode or with disableAllHooks set",
    "Codex started with --dangerously-bypass-hook-trust, or a hook not yet trusted in /hooks",
    "shell commands: they are not checked, so a command can change a protected file. Only with "
    "\"gate_mode\": \"routing\" are they checked, by a text heuristic that misses some writes, including "
    "one that reaches the gate's own state or the hook files without naming their paths",
    "installation on Windows: the gate's own .cmd launcher is written and has never been run. "
    "The gate's logic is exercised on Windows by CI; this launcher is not, and neither is the "
    "hook being invoked by Claude Code or Codex rather than as a subprocess",
    "mechanical text work an assistant performs in its own context: it produces no tool "
    "call, so no local mechanism intercepts it. The local worker's automatic intake "
    "covers work an assistant sends it, not work it never sends",
    "the brief itself: a PreToolUse payload names a tool and some paths, not the task, so "
    "automatic routing compels the dispatch but the brief's words are the assistant's",
    "mechanical text already in the assistant's own context: no Read or shell call names a "
    "file, so the read gate never sees it, the same limit infer_task_type already states "
    "for the write gate",
    "inline test and build output the assistant never captures to a file: the largest "
    "mechanical stream, and nothing here can compel a digest of text that was never read "
    "from disk",
    "files under read_gate_min_bytes, and shell reads through a spelling the whole-file-read "
    "heuristic does not recognise (Codex only; Claude's Read tool is matched by name, not text)",
    "on Codex the read gate is a text heuristic over the shell command, the same strength "
    "limit the write gate's own heuristic states; on Claude it is the Read tool, "
    "deterministic (see read_gate in this report)",
    "inline output measurement (Phase 5) on Codex: Phase 0 found no codex CLI available to "
    "confirm whether Codex exposes a PostToolUse hook at all, so nothing is installed there "
    "and the column stays not countable rather than assumed either way",
    "inline output measurement (Phase 5) for a test or build runner invoked through a "
    "general-purpose wrapper (npm, yarn, pnpm, make, cargo, go, mvn, gradle, dotnet): only a "
    "runner matched by its own program name is counted, the same narrow by-name matching the "
    "read gate's own whole-file-read heuristic already uses, because a wrapper's name alone "
    "does not say whether this particular call was a test, a build, or something else entirely",
    "inline output measurement (Phase 5) if a future Claude Code version's PostToolUse "
    "tool_response for a Bash call ever uses field names other than stdout/stderr: this was "
    "not traced to its exact call site in the installed CLI's bundle (docs/"
    "verified-cli-behaviour.md), only strongly corroborated; _response_byte_length degrades "
    "to 0 for any field it does not find rather than raising, so the practical failure mode "
    "is undercounting, never a crash or a wrong block",
]


# ------------------------------------------------------------------ report


def _codex_hook_key_path(hooks_path: str) -> str:
    """The path string Codex itself uses in a trust-state key, not ours.

    Traced from codex-rs (utils/home-dir/src/lib.rs::find_codex_home and
    hooks/src/engine/discovery.rs's key_source): Codex canonicalizes CODEX_HOME
    (std::fs::canonicalize -- symlinks resolved, Windows on-disk casing) only
    when the CODEX_HOME environment variable is set; the default `~/.codex`
    (dirs::home_dir() + ".codex") gets no resolution at all. Applying
    os.path.realpath() unconditionally, as this function used to, canonicalizes
    a path Codex itself never canonicalizes in the common no-CODEX_HOME-set
    case, so the two sides can name the same file with different strings and
    a real trust decision never shows as recorded."""
    if os.environ.get("CODEX_HOME"):
        return os.path.realpath(hooks_path)
    return os.path.abspath(hooks_path)


def codex_trust_state(codex_toml: str, hooks_path: str) -> str:
    """``recorded``, ``needs_review`` or ``not_installed`` for our Codex entry.

    ``recorded`` means Codex has written a trusted_hash for our entry's
    position in hooks.json. Codex computes and checks that hash itself;
    this report does not recompute it, so ``recorded`` says trust was given
    to some definition at this position, not that it matches the current
    one. Codex shows "review required" again when it does not."""
    return codex_trust(codex_toml, hooks_path)[0]


def codex_trust(codex_toml: str, hooks_path: str) -> tuple[str, str | None]:
    """The state above, and the trusted_hash Codex wrote."""
    import tomllib
    if not os.path.exists(hooks_path):
        return "not_installed", None
    try:
        loaded = store.read_json(hooks_path)
        pre = loaded.get("hooks", {}).get("PreToolUse", [])
    except (OSError, ValueError, AttributeError):
        return "not_installed", None
    index = next((i for i, item in enumerate(pre) if _is_ours(item)), None)
    if index is None:
        return "not_installed", None
    if not os.path.exists(codex_toml):
        return "needs_review", None
    with open(codex_toml, "rb") as handle:
        parsed = tomllib.loads(handle.read().decode("utf-8-sig"))
    state = parsed.get("hooks", {}) if isinstance(parsed.get("hooks"), dict) else {}
    key = f"{_codex_hook_key_path(hooks_path)}:pre_tool_use:{index}:0"
    entry = state.get("state", {}).get(key) if isinstance(state.get("state"), dict) else None
    if isinstance(entry, dict) and entry.get("trusted_hash"):
        return "recorded", str(entry["trusted_hash"])
    return "needs_review", None


def _automatic_routing_state(paths: dict[str, str]) -> dict[str, Any]:
    """Whether each installed client decides automatically or refuses instead.

    Read from the installed hook command, because that is what actually runs;
    a flag recorded anywhere else would describe an intention.
    """
    state: dict[str, Any] = {}
    for client, path in (("claude", paths["claude_settings"]),
                         ("codex", paths["codex_hooks"])):
        if not os.path.exists(path):
            state[client] = "not_installed"
            continue
        try:
            loaded = store.read_json(path)
            pre = loaded.get("hooks", {}).get("PreToolUse", [])
        except (OSError, ValueError, AttributeError):
            state[client] = "unreadable"
            continue
        entry = next((item for item in pre if _is_ours(item)), None)
        if entry is None:
            state[client] = "not_installed"
            continue
        command = " ".join(str(hook.get("command", "")) for hook in entry.get("hooks", [])
                           if isinstance(hook, dict))
        state[client] = "off" if "--no-automatic-routing" in command else "on"
    return state


def _policy_state(state_root: str, mode: str = "routing") -> dict[str, Any]:
    """The operator's routing policy, summarised. Never its repository names."""
    from .autoroute import load_policy, policy_path

    path = policy_path(state_root)
    if not os.path.exists(path):
        return {"path": path, "present": False,
                "consequence": "every repository is retained; nothing is dispatched"}
    try:
        policy = load_policy(state_root)
    except Exception as exc:  # noqa: BLE001  a report never crashes
        return {"path": path, "present": True, "readable": False,
                "error": type(exc).__name__,
                "consequence": "the gate denies every gated call until it can be read" if mode == "routing"
                else "no job is sent to another assistant until it can be read; edits and commands go on"}
    return {"path": path, "present": True, "readable": True,
            "classified_repositories": len(policy.repos),
            "default_allows_dispatch": bool(policy.default.allowed_routes)}


def report(home: str, state_root: str, *, events: int = 20, clock: Any = time.time,
           config_path: str | None = None) -> dict[str, Any]:
    paths = install_paths(home)
    now = float(clock())
    receipts = []
    for item in list_receipts(state_root):
        valid_until = item.get("valid_until")
        status = ("error" if "error" in item else
                  "valid" if isinstance(valid_until, (int, float)) and valid_until > now else "expired")
        receipts.append({**item, "status": status})
    ledger = os.path.join(receipt_dir(state_root), EVENT_LEDGER)
    recent: list[dict[str, Any]] = []
    if os.path.exists(ledger):
        with open(ledger, "rb") as handle:
            lines = handle.read().decode("utf-8", "replace").splitlines()
        for line in lines[-events:]:
            try:
                recent.append(json.loads(line))
            except ValueError:
                recent.append({"error": "unreadable event"})
    installed = {}
    installed_post = {}
    for client, path in (("claude", paths["claude_settings"]), ("codex", paths["codex_hooks"])):
        present = False
        post_present = False
        if os.path.exists(path):
            try:
                loaded = store.read_json(path)
                hooks = loaded.get("hooks", {})
                present = any(_is_ours(item) for item in hooks.get("PreToolUse", []))
                post_present = any(_is_ours(item) for item in hooks.get("PostToolUse", []))
            except (OSError, ValueError, AttributeError):
                present = False
                post_present = False
        installed[client] = present
        installed_post[client] = post_present
    try:
        group = store.read_json(paths["gemini_hooks"]).get(GEMINI_HOOK_GROUP) or {}
        installed["gemini"] = bool(group.get("PreToolUse")) and group.get("enabled") is not False
    except (OSError, ValueError, AttributeError):
        installed["gemini"] = False
    mode = gate_mode_from_config(config_path) if config_path else "routing"
    routing = _automatic_routing_state(paths)
    if mode != "routing":
        routing = {client: "off" if state == "on" else state for client, state in routing.items()}
    return {
        "state_root": state_root,
        "gate_mode": mode,
        "installed": installed,
        "automatic_routing": routing,
        "routing_policy": _policy_state(state_root, mode),
        "codex_trust": codex_trust_state(paths["codex_toml"], paths["codex_hooks"]),
        "receipts": receipts,
        "recent_events": recent,
        "denials_in_window": sum(1 for event in recent if event.get("permission") == "deny"),
        # Claude's read gate is its Read tool, matched by name: deterministic,
        # the same strength its editing tools already have. Codex has no
        # such tool; its read gate is the whole-file-read shell heuristic
        # (design section 2.1), the same strength its write heuristic
        # already is. Static, not read from installation state: it is a
        # fact about the mechanism, not about whether this host has it
        # installed (``installed`` above already answers that).
        "read_gate": {"claude": "deterministic", "codex": "heuristic"},
        # Phase 5 (design section 2.9), the same static-vs-installed split
        # as read_gate above: whether this host has the PostToolUse entry
        # is installed_post, not this. Codex is "not_countable" -- not
        # "heuristic" -- because Phase 0 could not confirm the event
        # exists there at all, unlike the read gate's Codex heuristic,
        # which is a real, if imprecise, mechanism.
        "inline_measurement": {"claude": "counted", "codex": "not_countable"},
        "installed_post": installed_post,
        "not_covered": NOT_COVERED,
    }


# -------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=HOOK_NAME, description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command")
    parser.add_argument("--client", choices=CLIENTS)
    parser.add_argument("--config", help="private orchestration config (state_root is read from it)")
    parser.add_argument("--state-root", help="alternative to --config")
    parser.add_argument("--no-automatic-routing", action="store_true",
                        help="do not create the routing decision; refuse a call that has no "
                             "receipt instead. The pre-automatic behaviour, kept for an "
                             "operator who wants every route claimed explicitly.")
    parser.add_argument("--event", choices=("PreToolUse", "PostToolUse"), default="PreToolUse",
                        help="which hook event this invocation answers. PostToolUse (Phase 5, "
                             "inline output measurement) only measures a matched Bash call's "
                             "response and never denies; absent, as on every hook installed "
                             "before Phase 5 existed, this defaults to PreToolUse.")
    ins = sub.add_parser("install", help="register the PreToolUse hook in Claude Code and/or Codex")
    ins.add_argument("--home"); ins.add_argument("--root", required=True); ins.add_argument("--config", required=True)
    ins.add_argument("--clients", default="claude,codex"); ins.add_argument("--apply", action="store_true")
    ins.add_argument("--remove", action="store_true")
    ins.add_argument("--include-post", action="store_true",
                     help="also register Phase 5's PostToolUse inline-measurement entry for "
                          "every listed client that supports it (claude only; see "
                          "POST_MATCHERS). Off by default, matching this feature's own "
                          "off-by-default design; a plain re-install without this flag leaves "
                          "an already-registered Post entry exactly as it is rather than "
                          "removing it.")
    rep = sub.add_parser("report", help="receipts, recent gate events, installation and trust state")
    rep.add_argument("--home"); rep.add_argument("--config"); rep.add_argument("--state-root")
    rep.add_argument("--events", type=int, default=20)
    aud = sub.add_parser("audit", help="eligible, routed, retained, bypassed, failed, and why")
    aud.add_argument("--home"); aud.add_argument("--config"); aud.add_argument("--state-root")
    aud.add_argument("--since-hours", type=float, default=24.0,
                     help="window to account for; 0 for everything on record")
    aud.add_argument("--json", action="store_true", help="the full record rather than the summary")
    over = sub.add_parser("overlaps", help="files two sessions both edited close together")
    over.add_argument("--config"); over.add_argument("--state-root")
    over.add_argument("--since-hours", type=float, default=168.0)
    over.add_argument("--within-minutes", type=float, default=60.0)
    words = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code in (0, None) or any(word in ("install", "report", "audit", "overlaps", "-h", "--help") for word in words):
            raise
        # Hook mode with unusable arguments: the host must still read a
        # decision -- but argparse itself failed, so there is no parsed
        # args.event to consult. Each option is read from the words
        # themselves (never a substring search over the joined words, which
        # a --config path could spuriously contain). PostToolUse never denies
        # (an adversarial review found this branch printing a
        # PreToolUse-shaped deny regardless of --event, which this fixes).
        given = {}
        for word, following in zip(words, [*words[1:], ""]):
            name, equals, value = word.partition("=")
            given[name] = value if equals else following
        if given.get("--event") == "PostToolUse":
            sys.stdout.write(json.dumps({}) + "\n")
            return 0
        decision = Decision(
            "deny", "gate_error", "delegation-first gate: the hook was started with arguments it "
            "cannot use; nothing is implemented until the installation is repaired")
        config = given.get("--config")
        if (config or not given.get("--state-root")) and gate_mode_from_config(config) == "protected_files":
            decision = unjudged_decision(_hook_input(errors="replace"), _paths_without_config(
                os.path.expanduser("~"), config), "gate_error")
        sys.stdout.write(json.dumps(client_hook_output(given.get("--client", "unknown"), decision, None),
                                    sort_keys=True) + "\n")
        return 0
    home = os.path.expanduser("~")
    if args.command == "install":
        clients = tuple(part.strip() for part in args.clients.split(",") if part.strip())
        result = install(args.home or home, args.root, args.config, clients,
                         apply=args.apply, remove=args.remove, include_post=args.include_post)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if args.command == "report":
        state_root = args.state_root or state_root_from_config(args.config)
        print(json.dumps(report(args.home or home, state_root, events=args.events,
                                config_path=args.config),
                         indent=2, sort_keys=True))
        return 0
    if args.command == "audit":
        from .audit import render, report as audit_report

        state_root = args.state_root or state_root_from_config(args.config)
        document = audit_report(state_root, home=args.home or home,
                                config_path=args.config,
                                since_hours=args.since_hours)
        print(json.dumps(document, indent=2, sort_keys=True) if args.json
              else render(document), end="" if not args.json else "\n")
        return 0
    if args.command == "overlaps":
        state_root = args.state_root or state_root_from_config(args.config)
        print(json.dumps(overlapping_writes(state_root, since_hours=args.since_hours,
                                            within_minutes=args.within_minutes), indent=2))
        return 0
    if args.event == "PostToolUse":
        # Phase 5 (design section 2.9): measurement only, never a decision.
        # A wholly separate branch from Pre's hook mode below rather than a
        # shared path with an early return, because none of Pre's setup
        # (capacity_db, protected_paths, the automatic decider) is a Post
        # concern, and Pre's own except clause below builds a
        # PreToolUse-shaped deny that would be meaningless here. Always
        # prints {} and exits 0: a PostToolUse hook fires after the tool
        # call already succeeded and cannot undo it, so there is nothing
        # an error here should ever turn into for the host to act on.
        try:
            if not args.client:
                raise ValueError("--client is required in hook mode")
            state_root = args.state_root or state_root_from_config(args.config or "")
            payload = json.loads(_hook_input() or "{}")
            if isinstance(payload, dict):
                run_post_hook(args.client, state_root, payload)
        except Exception:  # noqa: BLE001  measurement only; never surfaces an error
            pass
        sys.stdout.write(json.dumps({}) + "\n")
        return 0
    # Hook mode: judge the call described on stdin. Always exit 0; the
    # decision travels in the JSON so the host applies it, and a deny is
    # a deny whatever went wrong on the way to it.
    state_root = None
    updated_input = None
    allowed_pilot_tasks = frozenset()
    out = _SingleDecision()
    payload = {}
    raw = ""
    # ``--state-root`` alone names no configuration, so there is no mode to read.
    mode = "routing" if args.state_root and not args.config else gate_mode_from_config(args.config)
    protected = ()
    if mode == "protected_files":
        protected = _paths_without_config(home, args.config)

    def unjudged(code: str) -> tuple[str, Decision] | None:
        if mode != "protected_files":
            return None
        return args.client or "unknown", unjudged_decision(raw, protected, code)

    watchdog = _arm_watchdog(out, lambda: (
        state_root, args.client or "unknown",
        payload.get("tool_name", "unknown") if isinstance(payload, dict) else "unknown"),
        lambda: unjudged("gate_timeout"))
    try:
        if mode == "protected_files":
            raw = _hook_input(errors="replace")
        if not args.client:
            raise ValueError("--client is required in hook mode")
        if args.state_root:
            state_root = args.state_root
            capacity_db = os.path.join(args.state_root, "capacity.sqlite3")
            local_queue_root = os.path.join(args.state_root, "local-queue")
            worker_executable = ""
        else:
            state_root, capacity_db, local_queue_root, worker_executable = \
                gate_paths_from_config(args.config or "")
            allowed_pilot_tasks = gemma_pilot_tasks_from_config(args.config or "")
        protected = protected_paths(state_root, args.config, home, capacity_db,
                                    local_queue_root)
        payload = json.loads((raw if mode == "protected_files" else _hook_input()) or "{}")
        if not isinstance(payload, dict):
            raise ValueError("hook input is not a JSON object")
        if not args.no_automatic_routing and capacity_db and (
                mode == "routing" or os.path.exists(capacity_db)):
            # Before judging, so a receipt held by the other client is compared
            # against capacity that includes this one. See the helper for why
            # a failure is logged rather than denied.
            observe_presence_best_effort(args.client, state_root, capacity_db)
        decision = run_hook(args.client, state_root, payload, capacity_db=capacity_db,
                            protected=protected, local_queue_root=local_queue_root,
                            worker_executable=worker_executable,
                            allowed_pilot_tasks=allowed_pilot_tasks,
                            config_path=args.config, mode=mode,
                            decide=None if args.no_automatic_routing else
                            automatic_decider(args.client, state_root, capacity_db,
                                              local_queue_root))
        updated_input = inline_output_update(args.client, payload, decision,
                                             state_root=state_root, config_path=args.config or "")
    except Exception as exc:  # noqa: BLE001  fail closed, name only the class
        decision = Decision("deny", "gate_error",
                            f"delegation-first gate: could not judge this call ({type(exc).__name__}); "
                            f"nothing is implemented until the gate can")
        if (fallback := unjudged("gate_error")) is not None:
            decision = replace(fallback[1], extra={"error": type(exc).__name__})
        if state_root:
            try:
                record_event(state_root, args.client or "unknown", "unknown", decision)
            except Exception:  # noqa: BLE001  the deny stands whether or not it could be logged
                pass
    if out.emit(json.dumps(client_hook_output(args.client or "unknown", decision, updated_input),
                     sort_keys=True) + "\n"):
        watchdog.cancel()
        # Let the cancelled timer thread finish before the interpreter shuts
        # down. A daemon thread still alive during finalization is a known
        # source of crashes, and macOS CI runners have shown the gate child
        # exiting on SIGSEGV after a correct decision.
        watchdog.join(timeout=1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
