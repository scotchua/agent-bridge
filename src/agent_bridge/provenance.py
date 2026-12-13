"""Implementation provenance.

The existing bridge's gap was representing an uncommitted source file by the
previous Git HEAD.  This records commit, dirty state, AND an independent hash
tree over the actual on-disk implementation, so a dirty run is self-evident
and a clean run is verifiable.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import threading
from typing import Any

_HASHED_SUFFIXES = (".py", ".json", ".sh", ".md", ".toml")
_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "runtime", "node_modules"}
_COLLECT_CACHE_MAX = 64
_MAX_DIRTY_FINGERPRINT_FILES = 64
_MAX_DIRTY_FINGERPRINT_BYTES = 1 << 20
_COLLECT_LOCK = threading.Lock()
_COLLECT_CACHE: dict[tuple[Any, ...], tuple[str, int]] = {}


def _git(repo_root: str, *args: str) -> str | None:
    try:
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        out = subprocess.run(  # noqa: S603 - fixed argv, shell explicitly off
            ["git", *args], cwd=repo_root, capture_output=True,
            timeout=15, check=False, shell=False, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace").strip()


def _git_index_stamp(repo_root: str) -> tuple[int, int, int] | None:
    """Return ``(st_ino, st_mtime_ns, st_size)`` of the repo's Git index, or None."""
    git_entry = os.path.join(repo_root, ".git")
    git_dir = git_entry
    if os.path.isfile(git_entry):
        try:
            first = open(git_entry, encoding="utf-8").readline().strip()
        except OSError:
            return None
        if not first.startswith("gitdir:"):
            return None
        target = first[len("gitdir:"):].strip()
        git_dir = target if os.path.isabs(target) else os.path.join(repo_root, target)
    try:
        st = os.stat(os.path.join(git_dir, "index"))
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _dirty_fingerprint(repo_root: str, porcelain: str) -> str | None:
    """Fingerprint dirty working-tree files so edits while dirty invalidate cache.

    Returns ``""`` for a clean tree, a hex digest when all dirty entries can be
    fingerprinted cheaply and unambiguously, or ``None`` to bypass caching.
    """
    lines = [line for line in porcelain.splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) > _MAX_DIRTY_FINGERPRINT_FILES:
        return None
    digest = hashlib.sha256()
    for line in lines:
        if len(line) >= 4 and line[2] == " ":
            path_part = line[3:]
        elif len(line) >= 3 and line[1] == " ":
            path_part = line[2:]
        else:
            return None
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1]
        # Escaped/quoted paths, leading-space filenames, or collapsed untracked
        # directories fall back to full scan.
        if not path_part or path_part.startswith(('"', " ")) or path_part.endswith("/"):
            return None
        digest.update(line.encode("utf-8", "surrogateescape"))
        digest.update(b"\x00")
        if not path_part.endswith(_HASHED_SUFFIXES):
            continue
        full = os.path.join(repo_root, path_part)
        try:
            st = os.lstat(full)
        except OSError:
            digest.update(b"absent\x00")
            continue
        if stat.S_ISDIR(st.st_mode):
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_DIRTY_FINGERPRINT_BYTES:
            return None
        file_hash = hashlib.sha256()
        try:
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    file_hash.update(chunk)
        except OSError:
            digest.update(b"unreadable\x00")
            continue
        digest.update(file_hash.digest())
        digest.update(b"\x00")
    return digest.hexdigest()


def source_hash(repo_root: str) -> tuple[str, int]:
    """SHA-256 over implementation files in top-down walk order.

    Each directory's files are hashed in sorted name order before files in its
    sorted subdirectories. Directories in _SKIP_DIRS are excluded.

    Independent of Git entirely, so it is meaningful on a dirty tree.
    """
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if not name.endswith(_HASHED_SUFFIXES):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, repo_root)
            digest = hashlib.sha256()
            try:
                with open(full, "rb") as handle:
                    for chunk in iter(lambda: handle.read(65536), b""):
                        digest.update(chunk)
            except OSError:
                continue
            entries.append(f"{rel}\0{digest.hexdigest()}")
    joined = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(joined).hexdigest(), len(entries)


def collect(repo_root: str) -> dict[str, Any]:
    """Full implementation provenance block, recorded on every job."""
    commit = _git(repo_root, "rev-parse", "HEAD")
    porcelain = _git(repo_root, "status", "--porcelain")
    dirty = None if porcelain is None else bool(porcelain.strip())
    cache_key: tuple[Any, ...] | None = None
    if commit is not None and porcelain is not None:
        index_stamp = _git_index_stamp(repo_root)
        if index_stamp is not None:
            dirty_fp = _dirty_fingerprint(repo_root, porcelain)
            if dirty_fp is not None:
                cache_key = (os.path.realpath(repo_root), commit, index_stamp, dirty, dirty_fp)
    cached: tuple[str, int] | None = None
    if cache_key is not None:
        with _COLLECT_LOCK:
            cached = _COLLECT_CACHE.get(cache_key)
    if cached is not None:
        tree_hash, file_count = cached
    else:
        tree_hash, file_count = source_hash(repo_root)
        if cache_key is not None:
            with _COLLECT_LOCK:
                if len(_COLLECT_CACHE) >= _COLLECT_CACHE_MAX and cache_key not in _COLLECT_CACHE:
                    _COLLECT_CACHE.clear()
                _COLLECT_CACHE[cache_key] = (tree_hash, file_count)
    return {
        "repo_root": repo_root,
        "git_commit": commit,
        "git_available": commit is not None,
        "dirty_tree": dirty,
        "dirty_file_count": (
            None if porcelain is None else len([l for l in porcelain.splitlines() if l.strip()])
        ),
        "source_hash_sha256": tree_hash,
        "source_file_count": file_count,
    }
