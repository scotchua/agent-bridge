"""Antigravity / Gemini session discovery, durable registry, and conflict guards."""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from .. import store

REGISTRY_FILE = "gemini-sessions.json"
REGISTRY_LOCK = "gemini-sessions.lock"
MAX_REGISTRY_BYTES = 2 * 1024 * 1024
MAX_BRAIN_DIRS = 500
# When the Antigravity GUI run state cannot be read, a repo-matching chat whose
# transcript changed this recently is treated as possibly active (Scott,
# 2026-12-18: shortened from one hour to 10 minutes).
DEFAULT_RECENT_GUI_SECONDS = 600.0

# Untracked dependency and cache folders are install output, not edits in
# progress, so they never make a Gemini worktree count as dirty. Tracked
# changes and any other untracked path still do.
_INSTALL_OUTPUT_DIRS = frozenset({
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox", ".nox", ".next", ".turbo", ".parcel-cache", ".gradle",
})


def _is_install_output(status_line: str) -> bool:
    if not status_line.startswith("?? "):
        return False
    # Keep spaces that belong to the name; porcelain always separates with "/".
    path = status_line[3:].rstrip("\r\n")
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1]
    parts = [part for part in path.split("/") if part]
    return any(part in _INSTALL_OUTPUT_DIRS for part in parts)


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

BANNED_GEMINI_ENV = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GEMINI_BASE_URL",
    "AGY_ADC_AUTH",
)


def _registry_path(state_root: str | Path) -> Path:
    return Path(state_root) / REGISTRY_FILE


def _registry_lock(state_root: str | Path) -> str:
    return str(Path(state_root) / REGISTRY_LOCK)


def _quarantine_corrupt(path: Path) -> None:
    try:
        corrupt = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
        os.replace(path, corrupt)
    except OSError:
        pass


def _load_registry_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "sessions": {}}
    try:
        size = path.stat().st_size
    except OSError:
        return {"version": 1, "sessions": {}}
    if size > MAX_REGISTRY_BYTES:
        _quarantine_corrupt(path)
        return {"version": 1, "sessions": {}}
    data = store.read_json_or_none(str(path))
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        # Preserve corrupt evidence before letting a fresh write replace it.
        _quarantine_corrupt(path)
        return {"version": 1, "sessions": {}}
    return {"version": 1, "sessions": dict(data["sessions"])}


def record_session(state_root: str | Path, session_id: str, **fields: Any) -> dict[str, Any]:
    """Persist or update one durable resumable Gemini execution session record."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")
    root = Path(state_root)
    store.secure_mkdir(str(root))
    path = _registry_path(root)
    with store.file_lock(_registry_lock(root)):
        reg = _load_registry_unlocked(path)
        existing = dict(reg["sessions"].get(session_id) or {})
        cleaned = {k: v for k, v in fields.items() if v is not None}
        if isinstance(cleaned.get("repo"), str) and os.path.exists(cleaned["repo"]):
            cleaned["repo"] = os.path.realpath(cleaned["repo"])
        merged = {
            **existing,
            **cleaned,
            "session_id": session_id,
            "kind": existing.get("kind") or cleaned.get("kind") or "agy_cli",
            "updated_at": store.utc_now(),
        }
        if "created_at" not in merged:
            merged["created_at"] = merged["updated_at"]
        reg["sessions"][session_id] = merged
        store.atomic_write_json(str(path), reg)
        return dict(merged)


def get_session(state_root: str | Path | None, session_id: str) -> dict[str, Any] | None:
    if not state_root or not isinstance(session_id, str) or not session_id:
        return None
    path = _registry_path(state_root)
    if not path.is_file():
        return None
    with store.file_lock(_registry_lock(state_root)):
        reg = _load_registry_unlocked(path)
        entry = reg["sessions"].get(session_id)
        return dict(entry) if isinstance(entry, dict) else None


def list_registered_sessions(
    state_root: str | Path | None,
    *,
    repo: str | None = None,
    item_id: str | None = None,
) -> list[dict[str, Any]]:
    if not state_root:
        return []
    path = _registry_path(state_root)
    if not path.is_file():
        return []
    with store.file_lock(_registry_lock(state_root)):
        reg = _load_registry_unlocked(path)
    repo_real = os.path.realpath(repo) if repo and os.path.exists(repo) else repo
    rows = []
    for entry in reg["sessions"].values():
        if not isinstance(entry, dict):
            continue
        if repo_real:
            stored = entry.get("repo")
            stored_real = os.path.realpath(stored) if isinstance(stored, str) and os.path.exists(stored) else stored
            if stored_real != repo_real:
                continue
        if item_id and entry.get("item_id") != item_id:
            continue
        rows.append(dict(entry))
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def _is_loopback_address(address: str) -> bool:
    if not address or "://" in address or "/" in address or "@" in address or "?" in address:
        return False
    host, sep, port_str = address.rpartition(":")
    if not sep or not port_str.isdigit():
        return False
    port = int(port_str)
    if not (1 <= port <= 65535):
        return False
    return host.lower() in LOOPBACK_HOSTS


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D401
        raise urllib.error.HTTPError(newurl, code, "redirects disabled on loopback LS check", headers, fp)


def _query_antigravity_ls(environ: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    address = environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not address or not token:
        return [], {"status": "unavailable", "reason": "missing_ls_env"}
    if not _is_loopback_address(address):
        return [], {"status": "error", "reason": "non_loopback_ls_address"}
    url = f"http://{address}/product.v1.ConversationService/ListConversations"
    req = urllib.request.Request(
        url,
        data=json.dumps({"pageSize": 50, "includeArchived": False}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=3.0) as resp:  # noqa: S310 - loopback local LS only
            raw_bytes = resp.read(1024 * 1024 + 1)
            if len(raw_bytes) > 1024 * 1024:
                return [], {"status": "error", "reason": "ls_response_truncated"}
            body = json.loads(raw_bytes.decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
        return [], {"status": "error", "reason": type(exc).__name__}
    raw = body.get("conversations") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        return [], {"status": "error", "reason": "malformed_ls_payload"}
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        annotations = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
        state = item.get("state") if isinstance(item.get("state"), dict) else {}
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        out.append({
            "id": item["id"],
            "title": annotations.get("title"),
            "pinned": bool(annotations.get("pinned", False)),
            "summary": state.get("summary"),
            "run_state": state.get("runState"),
            "update_time": state.get("updateTime"),
            "project_id": meta.get("projectId"),
            "source": "antigravity_conversation_service",
        })
    return out, {"status": "ok", "reason": "ok"}


def _bounded_transcript_text(transcript: Path) -> str:
    try:
        size = transcript.stat().st_size
    except OSError:
        return ""
    if size <= 0:
        return ""
    try:
        with transcript.open("rb") as handle:
            head = handle.read(32768)
            tail = b""
            if size > 32768:
                handle.seek(max(0, size - 32768))
                tail = handle.read(32768)
        return (head + b"\n" + tail).decode("utf-8", "replace")
    except OSError:
        return ""


_ANNOTATION_TITLE = re.compile(r'(?:^|\s)title:\s*"((?:[^"\\]|\\.)*)"')
_ANNOTATION_ARCHIVED = re.compile(r"(?:^|\s)archived:\s*true(?![A-Za-z0-9_])")
_ANNOTATION_ARCHIVED_AT = re.compile(r"(?:^|\s)archival_status_timestamp:\s*\{\s*seconds:\s*(\d+)")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
MAX_ANNOTATION_BYTES = 8192
MAX_REPO_NAME_DIRS = 2000


def _depth_at(raw: str, pos: int) -> int:
    """Brace depth at ``pos``, ignoring braces inside quoted strings."""
    depth = 0
    i = 0
    while i < pos:
        ch = raw[i]
        if ch == '"':
            i += 1
            while i < pos and raw[i] != '"':
                i += 2 if raw[i] == "\\" else 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        i += 1
    return depth


def _top_level_text(raw: str) -> str:
    """The text-proto with every nested ``{...}`` message blanked out.

    Quoted strings are kept whole (braces inside them do not count), so a
    ``title`` or ``archived`` field inside a submessage is never read as the
    chat's own.
    """
    out: list[str] = []
    depth = 0
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == '"':
            j = i + 1
            while j < len(raw) and raw[j] != '"':
                j += 2 if raw[j] == "\\" else 1
            if depth == 0:
                out.append(raw[i:j + 1])
            i = j + 1
            continue
        if ch == "{":
            depth += 1
            out.append(" ")
        elif ch == "}":
            depth = max(0, depth - 1)
            out.append(" ")
        elif depth == 0:
            out.append(ch)
        i += 1
    return "".join(out)


def _read_annotation(brain_root: Path, cid: str) -> dict[str, Any]:
    """Title and archived flag Antigravity keeps beside the brain folder.

    The operator names chats (for example "LedgerPDF" or "Agent-Bridge"), so a
    title is better evidence of which repository a chat works on than words in
    its transcript. Missing or unreadable annotations give no evidence.
    """
    path = brain_root.parent / "annotations" / f"{cid}.pbtxt"
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_ANNOTATION_BYTES).decode("utf-8", "replace")
    except OSError:
        return {"title": None, "archived": False, "archived_at": None}
    top = _top_level_text(raw)
    match = _ANNOTATION_TITLE.search(top)
    title = None
    if match:
        title = re.sub(r"\\(.)", r"\1", match.group(1)).strip() or None
    # The same text with every string's contents blanked (same length), so
    # words inside a quoted value are never read as fields.
    bare = _QUOTED.sub(lambda m: '"' + " " * (len(m.group(0)) - 2) + '"', raw)
    # archival_status_timestamp is itself a nested message, so read its
    # seconds from the text, but only where the field name is top level.
    archived_at = None
    for at_match in _ANNOTATION_ARCHIVED_AT.finditer(bare):
        if _depth_at(bare, at_match.start()) == 0:
            archived_at = float(at_match.group(1))
            break
    archived = bool(_ANNOTATION_ARCHIVED.search(_top_level_text(bare)))
    return {"title": title, "archived": archived, "archived_at": archived_at}


def _norm_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", urllib.parse.unquote(value).lower())


def _has_git_entry(path: Path) -> bool:
    """True if ``path`` holds a .git entry; an unreadable folder counts as no."""
    try:
        return (path / ".git").exists()
    except OSError:
        return False


def _other_repo_names(repo_real: str) -> frozenset[str]:
    """Normalized names of git repositories near ``repo_real``, excluding it.

    Looks at the repository's siblings and at the grandparent's children and
    grandchildren (for example ~/Claude/agent-bridge and ~/Claude/apps/ledgerpdf),
    bounded, so a chat titled for another repository can be told apart.
    """
    target = Path(repo_real)
    target_norm = _norm_name(target.name)
    names: set[str] = set()
    seen = 0
    level_one = [target.parent, target.parent.parent]
    candidates: list[Path] = []
    for root in level_one:
        try:
            children = [c for c in root.iterdir() if c.is_dir()]
        except OSError:
            continue
        candidates.extend(children)
        if root == target.parent.parent:  # e.g. ~/Claude/apps/<repo> under ~/Claude
            for child in children:
                if _has_git_entry(child):
                    continue
                try:
                    candidates.extend(c for c in child.iterdir() if c.is_dir())
                except OSError:
                    continue
                if len(candidates) > MAX_REPO_NAME_DIRS:
                    break
    for cand in candidates:
        seen += 1
        if seen > MAX_REPO_NAME_DIRS:
            break
        if _has_git_entry(cand):
            norm = _norm_name(cand.name)
            if len(norm) >= 4 and norm != target_norm:
                names.add(norm)
    return frozenset(names)


def _scan_brain_root(brain_root: Path, repo_needles: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    hints: dict[str, dict[str, Any]] = {}
    if not brain_root.is_dir():
        return hints
    try:
        entries = [p for p in brain_root.iterdir() if p.is_dir()]
    except OSError:
        return hints
    def _mtime_key(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0
    entries.sort(key=_mtime_key, reverse=True)
    for child in entries[:MAX_BRAIN_DIRS]:
        transcript = child / ".system_generated" / "logs" / "transcript.jsonl"
        if not transcript.is_file():
            continue
        try:
            st = transcript.stat()
        except OSError:
            continue
        raw_text = _bounded_transcript_text(transcript)
        text_lower = (raw_text + "\n" + urllib.parse.unquote(raw_text)).lower() if repo_needles else ""
        matched = [needle for needle in repo_needles if needle in text_lower]
        annotation = _read_annotation(brain_root, child.name)
        hints[child.name] = {
            "id": child.name,
            "transcript_mtime": st.st_mtime,
            "transcript_bytes": st.st_size,
            "repo_matches": matched,
            "title": annotation["title"],
            # Archived counts only if nothing was written after archiving: a
            # chat archived while still running keeps blocking.
            "archived": bool(annotation["archived"] and annotation["archived_at"] is not None
                             and st.st_mtime <= annotation["archived_at"] + 5),
        }
    return hints


def _git_output(repo: Path, *args: str) -> tuple[int, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    try:
        proc = subprocess.run(  # noqa: S603 - fixed git args, shell=False
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
            capture_output=True, text=True, env=env, timeout=5, check=False, shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, proc.stdout


def _under_root(path_real: str, root: Path) -> bool:
    try:
        root_real = os.path.realpath(root)
    except OSError:
        return False
    return path_real == root_real or path_real.startswith(root_real.rstrip(os.sep) + os.sep)


def _inspect_repo_worktrees(
    repo: str | None,
    branch: str | None,
    base: str | None,
    *,
    state_root: str | Path | None = None,
    task_roots: tuple[Path, ...] = (),
    exclude_paths: tuple[Path, ...] = (),
) -> list[dict[str, Any]]:
    if not repo:
        return []
    repo_path = Path(repo)
    if not repo_path.is_dir() or not (repo_path / ".git").exists():
        return []
    rc, raw = _git_output(repo_path, "worktree", "list", "--porcelain")
    if rc != 0 or not raw.strip():
        return []

    main_real = os.path.realpath(repo_path)
    roots: list[Path] = list(task_roots)
    if state_root:
        roots.append(Path(state_root) / "execution-queue")
    roots.append(Path.home() / ".agent-bridge" / "gemini-tasks")
    blocks = [blk.strip() for blk in raw.strip().split("\n\n") if blk.strip()]
    rows: list[dict[str, Any]] = []
    for blk in blocks:
        wt_path: str | None = None
        head: str | None = None
        wt_branch: str | None = None
        for line in blk.splitlines():
            if line.startswith("worktree "):
                wt_path = line[len("worktree "):].strip()
            elif line.startswith("HEAD "):
                head = line[len("HEAD "):].strip()
            elif line.startswith("branch refs/heads/"):
                wt_branch = line[len("branch refs/heads/"):].strip()
        if not wt_path:
            continue
        wt_real = os.path.realpath(wt_path)
        wt_dir = Path(wt_path)
        is_primary = wt_real == main_real
        # Review harnesses use this exact worktree layout. It also identifies
        # a worktree left behind before the review finished writing evidence.
        if (not is_primary and wt_dir.name == "worktree"
                and re.fullmatch(r"review-[0-9a-f]{32}", wt_dir.parent.name)):
            continue
        detached_under_job_root = wt_branch is None and any(_under_root(wt_real, root) for root in roots)
        job_receipt = None
        if wt_dir.name in {"generation-worktree", "verification-worktree"} or detached_under_job_root:
            job_receipt = store.read_json_or_none(str(wt_dir.parent / "receipt.json"))
        is_gemini_job = (isinstance(job_receipt, dict)
                         and job_receipt.get("route") == "gemini-subscription-cli")
        if (wt_branch is None and isinstance(job_receipt, dict)
                and job_receipt.get("route") in ("codex-subscription-cli", "claude-subscription-cli",
                                                 "codex", "claude", "aider")):
            continue
        if any(_under_root(wt_real, ex) for ex in exclude_paths):
            continue
        is_detached_gemini = (
            not is_primary
            and wt_branch is None
            and (is_gemini_job or detached_under_job_root)
        )
        is_relevant = (
            (wt_branch is not None and wt_branch.startswith("gemini/"))
            or (branch is not None and wt_branch == branch)
            or is_detached_gemini
        )
        if not is_relevant:
            continue
        dirty_paths: list[str] = []
        install_output: list[str] = []
        dirty_unknown = False
        if wt_dir.is_dir():
            rc_st, st_out = _git_output(wt_dir, "status", "--porcelain")
            if rc_st != 0:
                dirty_unknown = True
            elif st_out.strip():
                status_lines = [ln for ln in st_out.splitlines() if ln.strip()]
                install_output = [ln for ln in status_lines if _is_install_output(ln)]
                dirty_paths = [ln for ln in status_lines if not _is_install_output(ln)]
        commits_ahead: int | None = None
        if base and not str(base).startswith("-") and head and wt_dir.is_dir():
            rc_rev, rev_out = _git_output(wt_dir, "rev-list", "--count", "--end-of-options", f"{base}..HEAD")
            if rc_rev == 0 and rev_out.strip().isdigit():
                commits_ahead = int(rev_out.strip())
        rows.append({
            "path": wt_path,
            "is_primary": is_primary,
            "detached_gemini_worktree": is_detached_gemini,
            "gemini_job_running": is_gemini_job and job_receipt.get("status") == "running",
            "branch": wt_branch,
            "head": head,
            "commits_ahead": commits_ahead,
            "dirty_count": len(dirty_paths),
            "dirty_unknown": dirty_unknown,
            "dirty_paths": dirty_paths[:20],
            "install_output_paths": install_output[:20],
        })
    return rows


_AGY_ROW_RE = re.compile(
    r"^([0-9a-f-]{8,})\s+(\S+\s+\S+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s+(.*)$"
)


def _list_agy_conversations(agy_bin: str | Path | None) -> list[dict[str, Any]]:
    if not agy_bin:
        return []
    exe = os.path.expanduser(str(agy_bin))
    if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
        return []
    env = {k: v for k, v in os.environ.items() if k not in BANNED_GEMINI_ENV}
    env["AGENT_BRIDGE_DEPTH"] = "1"
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            [exe, "conversations", "list", "--limit", "50", "--sort", "age"],
            capture_output=True, text=True, env=env, timeout=5, check=False, shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        m = _AGY_ROW_RE.match(line.strip())
        if m:
            rows.append({
                "id": m.group(1),
                "size": m.group(2),
                "modified": m.group(3),
                "status": m.group(4),
                "title": m.group(5).strip(),
            })
    return rows


def _gui_matches_repo(session: Mapping[str, Any], repo: str | None,
                      other_repo_names: frozenset[str] = frozenset()) -> bool:
    if not repo:
        return False
    repo_real = os.path.realpath(repo) if os.path.exists(repo) else repo
    repo_name = os.path.basename(repo_real).lower()
    if not repo_name:
        return False
    name_pat = re.compile(rf"(?<![a-z0-9]){re.escape(repo_name)}(?![a-z0-9])") if len(repo_name) >= 4 else None
    title = session.get("title")
    if isinstance(title, str) and title.strip():
        low = urllib.parse.unquote(title).lower()
        if (repo_real.lower() in low or (name_pat is not None and name_pat.search(low))
                or _norm_name(title) == _norm_name(repo_name)):
            return True
        if _norm_name(title) in other_repo_names:
            # Titled for another repository: words about this one in its
            # transcript do not make it a writer here.
            return False
    matches = session.get("repo_matches")
    if isinstance(matches, list) and bool(matches):
        return True
    for key in ("title", "summary"):
        val = session.get(key)
        if not isinstance(val, str):
            continue
        low = urllib.parse.unquote(val).lower()
        if repo_real.lower() in low:
            return True
        if name_pat is not None and name_pat.search(low):
            return True
    return False


def discover_antigravity_sessions(
    repo: str | None = None,
    branch: str | None = None,
    base: str | None = None,
    *,
    item_id: str | None = None,
    agy_bin: str | Path | None = None,
    state_root: str | Path | None = None,
    brain_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    exclude_worktrees: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Read-only discovery of Antigravity GUI sessions, CLI sessions, and worktrees."""
    env = os.environ if environ is None else environ
    b_root = Path(brain_root) if brain_root is not None else (Path.home() / ".gemini" / "antigravity" / "brain")
    needles: tuple[str, ...] = ()
    if repo:
        repo_real = os.path.realpath(repo) if os.path.exists(repo) else repo
        needles = tuple(dict.fromkeys([repo_real.lower(), f"/{os.path.basename(repo_real).lower()}"]))
    brain_hints = _scan_brain_root(b_root, needles)
    other_names: frozenset[str] = frozenset()
    if repo and any(h["title"] for h in brain_hints.values()):
        other_names = _other_repo_names(os.path.realpath(repo) if os.path.exists(repo) else repo)

    gui_sessions, gui_status = _query_antigravity_ls(env)
    seen_ids = {row["id"] for row in gui_sessions}
    for row in gui_sessions:
        hint = brain_hints.get(row["id"])
        if hint:
            row["transcript_mtime"] = hint["transcript_mtime"]
            row["transcript_bytes"] = hint["transcript_bytes"]
            row["repo_matches"] = hint["repo_matches"]
        # The language server is authoritative: the annotation-title rule
        # only judges chats found by the transcript scan.
        row["matches_repo"] = _gui_matches_repo(row, repo)

    for cid, hint in sorted(brain_hints.items()):
        if cid in seen_ids:
            continue
        if hint["archived"]:
            # An archived chat cannot be working on anything.
            continue
        row = {
            "id": cid,
            "title": hint["title"],
            "pinned": False,
            "summary": None,
            "run_state": "RUN_STATE_UNKNOWN",
            "update_time": None,
            "project_id": None,
            "transcript_mtime": hint["transcript_mtime"],
            "transcript_bytes": hint["transcript_bytes"],
            "repo_matches": hint["repo_matches"],
            "source": "brain_transcript_scan",
        }
        row["matches_repo"] = _gui_matches_repo(row, repo, other_names)
        if row["matches_repo"] or (not repo and not hint["archived"]):
            gui_sessions.append(row)

    return {
        "antigravity_gui_sessions": gui_sessions,
        "gui_discovery": gui_status,
        "agy_cli_sessions": _list_agy_conversations(agy_bin),
        "registered_sessions": list_registered_sessions(state_root, repo=repo, item_id=item_id),
        "repo_worktrees": _inspect_repo_worktrees(
            repo, branch, base, state_root=state_root, exclude_paths=exclude_worktrees,
        ),
        "limitations": {
            "gui_direct_prompt_injection": "unavailable_via_documented_api",
            "supported_dispatch_mode": "agy_cli_resumable_worktree",
        },
    }


def check_active_conflict(
    state_root: str | Path | None,
    repo: str,
    *,
    base: str | None = None,
    target_branch: str | None = None,
    item_id: str | None = None,
    resume_session_id: str | None = None,
    agy_bin: str | Path | None = None,
    brain_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    recent_gui_seconds: float = DEFAULT_RECENT_GUI_SECONDS,
    now: float | None = None,
    exclude_worktrees: tuple[Path, ...] = (),
    exclude_job_id: str | None = None,
) -> dict[str, Any] | None:
    """Detect active Antigravity GUI sessions or in-progress Gemini worktrees."""
    env = os.environ if environ is None else environ
    self_cid = env.get("ANTIGRAVITY_CONVERSATION_ID")
    current_time = time.time() if now is None else float(now)
    report = discover_antigravity_sessions(
        repo=repo,
        branch=target_branch,
        base=base,
        item_id=item_id,
        agy_bin=agy_bin,
        state_root=state_root,
        brain_root=brain_root,
        environ=env,
        exclude_worktrees=exclude_worktrees,
    )

    gui_status = report["gui_discovery"]["status"]
    for session in report["antigravity_gui_sessions"]:
        if session.get("id") == self_cid:
            continue
        if not session.get("matches_repo"):
            continue
        if session.get("run_state") == "RUN_STATE_RUNNING":
            return {
                "reason": "antigravity_gui_session_running",
                "session_id": session["id"],
                "title": session.get("title"),
                "run_state": session.get("run_state"),
                "repo": os.path.realpath(repo) if os.path.exists(repo) else repo,
            }
        mtime = session.get("transcript_mtime")
        if (gui_status != "ok"
                and session.get("run_state") == "RUN_STATE_UNKNOWN"
                and isinstance(mtime, (int, float))
                and (current_time - mtime) <= recent_gui_seconds):
            return {
                "reason": "antigravity_gui_state_unknown",
                "session_id": session["id"],
                "run_state": session.get("run_state"),
                "gui_discovery": report["gui_discovery"],
                "repo": os.path.realpath(repo) if os.path.exists(repo) else repo,
            }

    if resume_session_id:
        return None

    running_cli_ids = {
        str(row.get("id"))
        for row in report.get("agy_cli_sessions", [])
        if isinstance(row, Mapping) and str(row.get("status") or "").lower() == "running" and row.get("id")
    }
    for reg in report.get("registered_sessions", []):
        if not isinstance(reg, Mapping):
            continue
        last_job = reg.get("last_job_id")
        if exclude_job_id and last_job == exclude_job_id:
            continue
        kind = reg.get("last_job_kind")
        if kind is None and state_root and isinstance(last_job, str) and re.fullmatch(r"[0-9a-f]{32}", last_job):
            request = store.read_json_or_none(str(Path(state_root) / "execution-queue" / last_job / "request.json"))
            if isinstance(request, dict):
                kind = request.get("kind")
        if kind == "review":
            continue
        last_status = str(reg.get("last_status") or reg.get("state") or "").lower()
        sid = reg.get("session_id")
        if last_status in {"queued", "running"} or (isinstance(sid, str) and sid in running_cli_ids):
            return {
                "reason": "registered_session_active",
                "session_id": sid,
                "last_job_id": reg.get("last_job_id"),
                "item_id": reg.get("item_id"),
                "status": last_status or "running",
                "repo": os.path.realpath(repo) if os.path.exists(repo) else repo,
            }

    for wt in report["repo_worktrees"]:
        if wt["is_primary"]:
            continue
        # Uncommitted (or unreadable) work anywhere in a Gemini worktree means a
        # writer may be mid-edit, so it always blocks.
        in_progress = wt.get("gemini_job_running") or wt["dirty_unknown"] or wt["dirty_count"] > 0
        # Committed work blocks only where the new job would compete with it:
        # the same target branch, or a detached bridge job worktree (whose
        # job may still be running). A clean, named branch that is ahead of
        # the base but is not the target is completed, independent work and
        # must not block an unrelated assignment.
        ahead = wt["commits_ahead"] is not None and wt["commits_ahead"] > 0
        competes = (
            wt.get("detached_gemini_worktree")
            or (target_branch is not None and wt["branch"] == target_branch)
        )
        if in_progress or (ahead and competes):
            return {
                "reason": "active_worktree_progress",
                "worktree": wt["path"],
                "branch": wt["branch"],
                "head": wt["head"],
                "commits_ahead": wt["commits_ahead"],
                "dirty_count": wt["dirty_count"],
                "dirty_unknown": wt["dirty_unknown"],
                "dirty_paths": wt["dirty_paths"][:10],
            }
    return None
