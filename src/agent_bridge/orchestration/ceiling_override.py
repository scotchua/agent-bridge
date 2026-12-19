"""Read side of the operator's time-boxed override of the usage ceiling.

The capacity feed refuses a provider once its usage passes the operator's
ceiling (90% on Scott's machine). The operator can turn that refusal into a
warning for a limited time with the root-owned command installed from
``tools/ceiling-override`` (``sudo ".../agent-bridge/bin/ceiling-override" set
codex --hours 2``). This module only reads what that command wrote; it never
writes and never runs as root.

What this protects: agents run as the operator's user without a password, so
they cannot create, change or extend a record that lives in a root-owned
folder, and the privileged command they would need is itself root-owned and
imports nothing from this repository. What it does not protect: the capacity
feed, its snapshots and the router database are the user's files, so a process
running as that user could defeat the ceiling by other means; this guards the
override switch, not the whole capacity system.

A record counts only if every folder from ``/`` down to it is a real folder
owned by root (or, in tests, ``owner_uid``) and not writable by group or
others, the record is a regular file opened without following links, and it
is a well-formed, unexpired record of at most ``MAX_OVERRIDE_HOURS``.
"""
from __future__ import annotations

import json
import math
import os
import stat
from pathlib import Path
from typing import Any

# Keep in step with tools/ceiling-override, which cannot import this module.
DEFAULT_OVERRIDE_DIR = Path("/Library/Application Support/agent-bridge/ceiling-overrides")
MAX_OVERRIDE_HOURS = 24.0
MAX_OVERRIDE_BYTES = 4096
ROUTES = ("codex", "claude", "gemini")
OVERRIDE_SOURCE = "operator:ceiling-override"
#: Return the ceiling this many seconds before the override's stated end.
OVERRIDE_LEAD_SECONDS = 600.0


def _locked(st: os.stat_result, owners: tuple[int, ...]) -> bool:
    return st.st_uid in owners and not (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def _folders_locked(directory: Path, owner_uid: int, trust_root: Path) -> bool:
    """Every folder from ``trust_root`` (``/`` outside tests) down to ``directory``
    is a real folder, owned by root or ``owner_uid``, and not group/other writable."""
    owners = (0,) if owner_uid == 0 else (0, owner_uid)
    if not directory.is_absolute() or not trust_root.is_absolute():
        return False
    try:
        relative = directory.relative_to(trust_root)
    except ValueError:
        return False
    current = trust_root
    for part in ("", *relative.parts):
        current = current / part if part else current
        try:
            st = os.lstat(current)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode) or not _locked(st, owners):
            return False
    return True


def active_override(route: str, now: float, *, override_dir: Path = DEFAULT_OVERRIDE_DIR,
                    owner_uid: int = 0, trust_root: Path = Path("/")) -> dict[str, Any] | None:
    """Return the route's live override, or None. Any doubt reads as no override."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    odir = getattr(os, "O_DIRECTORY", None)
    if route not in ROUTES or nofollow is None or odir is None:
        return None
    directory = Path(override_dir)
    if not _folders_locked(directory, owner_uid, Path(trust_root)):
        return None
    try:
        dfd = os.open(directory, os.O_RDONLY | odir | nofollow)
    except OSError:
        return None
    try:
        dst = os.fstat(dfd)
        if not stat.S_ISDIR(dst.st_mode) or not _locked(dst, (owner_uid,)):
            return None
        fd = os.open(f"{route}.json", os.O_RDONLY | nofollow, dir_fd=dfd)
    except OSError:
        return None
    finally:
        os.close(dfd)
    try:
        fst = os.fstat(fd)
        if (not stat.S_ISREG(fst.st_mode) or not _locked(fst, (owner_uid,))
                or fst.st_size > MAX_OVERRIDE_BYTES):
            return None
        raw = os.read(fd, MAX_OVERRIDE_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_OVERRIDE_BYTES:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("route") != route:
        return None
    set_at, expires_at = record.get("set_at"), record.get("expires_at")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in (set_at, expires_at)):
        return None
    if not (set_at <= now + 60 and expires_at > now and expires_at > set_at
            and expires_at - set_at <= MAX_OVERRIDE_HOURS * 3600):
        return None
    return {"route": route, "set_at": float(set_at), "expires_at": float(expires_at),
            "source": OVERRIDE_SOURCE}
