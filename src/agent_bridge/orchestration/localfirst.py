"""Path matching, queue heartbeat location and certified file job records."""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any, Callable

from .. import store

AUDIT_LEDGER = "audit.jsonl"

ROUTING_DIR = "routing"

def routing_dir(state_root: str) -> str:
    return os.path.join(str(state_root), ROUTING_DIR)


def heartbeat_path(local_queue_root: str) -> str:
    return os.path.join(str(local_queue_root), "runtime-state.json")


# --------------------------------------------------------------------- globs


class GlobError(ValueError):
    """An operator-supplied glob pattern cannot be compiled."""


def compile_glob(pattern: str) -> "re.Pattern[str]":
    """Compile one operator-supplied glob into an anchored regex.

    Matched against a POSIX-style path relative to the repository root.
    ``**`` crosses directory boundaries, including zero of them; ``*`` and
    ``?`` do not cross a ``/``.

    Deliberately not ``pathlib.PurePath.match``/``full_match``: their
    ``**`` handling differs between Python 3.11 and 3.13 (this project's
    own CI matrix runs both, see ``.github/workflows/tests.yml``), so a
    pattern that matched on one would not reliably match the same way on
    the other. A direct regex translation gives an identical answer on
    every interpreter this project supports.
    """
    if not isinstance(pattern, str) or not pattern or "\x00" in pattern:
        raise GlobError(f"glob pattern {pattern!r} is invalid")
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        char = pattern[i]
        if char == "*" and pattern[i:i + 2] == "**":
            j = i + 2
            if j < n and pattern[j] == "/":
                out.append(r"(?:.*/)?")
                j += 1
            else:
                out.append(r".*")
            i = j
            continue
        if char == "*":
            out.append(r"[^/]*")
            i += 1
            continue
        if char == "?":
            out.append(r"[^/]")
            i += 1
            continue
        if char == "/":
            out.append("/")
            i += 1
            continue
        out.append(re.escape(char))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def relative_posix_path(path: str, repo_root: str) -> str:
    """``path`` relative to ``repo_root``, forward slashes on every host.

    Raises ``ValueError`` exactly when ``os.path.relpath`` does: on Windows,
    ``ntpath.relpath`` refuses a pair of paths on different drives (``path
    is on mount 'D:', start on mount 'C:'``), which a symlink or junction
    pointing at a second drive makes an ordinary occurrence, not an edge
    case. This function does not swallow that here, because it is a thin
    wrapper over ``os.path.relpath`` and callers other than ``matches_any``
    may want to see it; ``matches_any`` is what promises "never matches" and
    is where that promise is kept.
    """
    relative = os.path.relpath(path, repo_root)
    if os.sep != "/":
        relative = relative.replace(os.sep, "/")
    if os.altsep:
        relative = relative.replace(os.altsep, "/")
    return relative


def matches_any(path: str, repo_root: str, globs: "tuple[str, ...] | list[str]") -> bool:
    """Whether ``path`` (inside ``repo_root``) matches any of ``globs``.

    A path that resolves outside ``repo_root`` (a symlink target, most
    plausibly) never matches: these globs are the operator's statement about
    *this repository's* artifacts, and a pattern must not reach outside it
    by following a link the operator never named. On Windows that includes a
    link whose target lives on a different drive letter, which
    ``os.path.relpath`` cannot even express as a relative path and raises
    ``ValueError`` for rather than returning one starting with ``..``; that
    is exactly the same fact (the target is outside this repository) by a
    different signal, and is treated identically.
    """
    if not globs:
        return False
    try:
        relative = relative_posix_path(path, repo_root)
    except ValueError:
        return False
    if relative == ".." or relative.startswith("../") or relative.startswith("..\\"):
        return False
    return any(compile_glob(glob).match(relative) for glob in globs)


# --------------------------------------------------------- digest identity


def digest_key(path: str) -> str:
    """A stable identity for a file: content-independent, keyed on its real
    path, exactly the same construction ``gate.receipt_name`` uses for a
    repository. Two spellings of one file (a relative path, a symlink
    already resolved) share one identity."""
    return hashlib.sha256(os.path.realpath(path).encode("utf-8")).hexdigest()[:32]


DIGEST_INTENT_DIR = "digest-intents"
DIGEST_RECEIPT_DIR = "digests"


def digest_intent_path(state_root: str, path: str) -> str:
    return os.path.join(routing_dir(state_root), DIGEST_INTENT_DIR, digest_key(path) + ".json")


def digest_receipt_path(state_root: str, path: str) -> str:
    return os.path.join(routing_dir(state_root), DIGEST_RECEIPT_DIR, digest_key(path) + ".json")


def read_digest_intent(state_root: str, path: str) -> "dict[str, Any] | None":
    loaded = store.read_json_or_none(digest_intent_path(state_root, path))
    return loaded if isinstance(loaded, dict) else None


#: Only a matching certified file job may retire a legacy intent.
DIGEST_INTENT_BINDING = ("path", "size", "mtime_ns")


def retire_digest_intent(state_root: str, path: str, *, binding: "dict[str, Any]",
                         clock: Callable[[], float] = time.time) -> bool:
    """Retire a legacy intent when a certified file job matches its binding."""
    real_path = os.path.realpath(path)
    intent_file = digest_intent_path(state_root, real_path)
    if not os.path.exists(intent_file):
        return False
    existing = read_digest_intent(state_root, real_path) or {}
    mismatched = [field_name for field_name in DIGEST_INTENT_BINDING
                 if existing.get(field_name) != binding.get(field_name)]
    ledger = os.path.join(routing_dir(state_root), AUDIT_LEDGER)
    if mismatched:
        store.append_ledger(ledger, {
            "event": "digest_intent_unmatched", "path": real_path,
            "mismatched": mismatched, "at": float(clock())})
        return False
    store.append_ledger(ledger, {"event": "digest_intent_met", "path": real_path,
                                 "at": float(clock())})
    os.unlink(intent_file)
    return True


# ------------------------------------------------------------ digest receipt


DIGEST_RECEIPT_VERSION = 1


def write_digest_receipt(state_root: str, *, path: str, repo: str, size: int, mtime_ns: int,
                         offset: int, window_bytes: int, window_sha256: str,
                         decode_replacements: int, task_type: str, classification: str,
                         caller: str, job_id: str, intake_receipt_id: str,
                         clock: Callable[[], float] = time.time) -> "dict[str, Any]":
    """Record the input identity for a certified file job."""
    real_path = os.path.realpath(path)
    receipt = {
        "version": DIGEST_RECEIPT_VERSION,
        "path": real_path,
        "repo": os.path.realpath(repo),
        "size": size,
        "mtime_ns": mtime_ns,
        "offset": offset,
        "window_bytes": window_bytes,
        "window_sha256": window_sha256,
        "decode_replacements": decode_replacements,
        "task_type": task_type,
        "classification": classification,
        "caller": caller,
        "job_id": job_id,
        "intake_receipt_id": intake_receipt_id,
        "created_at": float(clock()),
    }
    store.append_ledger(os.path.join(routing_dir(state_root), AUDIT_LEDGER),
                        {"event": "digest_submitted", **receipt})
    store.atomic_write_json(digest_receipt_path(state_root, real_path), receipt)
    return receipt


# --------------------------------------------------------------- job index


# Retain the on-disk index for result limits on certified file jobs.
DIGEST_JOB_INDEX_DIR = "digest-jobs"


def digest_job_index_path(state_root: str, job_id: str) -> str:
    return os.path.join(routing_dir(state_root), DIGEST_JOB_INDEX_DIR, f"{job_id}.json")


def record_digest_job(state_root: str, job_id: str, *, max_output_chars: int) -> None:
    if not job_id:
        return
    store.atomic_write_json(digest_job_index_path(state_root, job_id),
                            {"max_output_chars": max_output_chars})


def digest_job_max_output_chars(state_root: str, job_id: str) -> "int | None":
    if not job_id:
        return None
    loaded = store.read_json_or_none(digest_job_index_path(state_root, job_id))
    if not isinstance(loaded, dict):
        return None
    value = loaded.get("max_output_chars")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None
