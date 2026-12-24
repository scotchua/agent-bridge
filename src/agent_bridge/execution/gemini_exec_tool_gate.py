"""agy PreToolUse hook for Gemini implementation & review execution lanes.

Enforces two execution-lane boundaries before any tool runs:
1. Only allowlisted tools are permitted (file inspection/editing + ``finish``
   for implementation, or read-only inspection + ``finish`` for review).
   Shell, web search, URL fetch, browser, subagents, scheduling, and MCP tools
   are always denied.
2. Every path parameter (and every non-content path-like argument/glob) must
   resolve strictly inside the worktree boundary, must not use URI schemes or
   shell/percent expansions, and must never touch ``.git`` (at any depth) or
   protected top-level entries (including ``.agents``, ``.agent-bridge-hooks``,
   and write-protected workspace configs ``.gemini``, ``.mcp.json``, ``.vscode``,
   ``GEMINI.md``), even via case variants or globs on case-insensitive APFS/HFS+.

Standalone stdlib-only script run via ``python -I`` with explicit ``--lane``
and ``--worktree`` CLI flags (never failing open when env vars are scrubbed).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

READ_TOOLS = frozenset({
    "read_file",
    "view_file",
    "grep_search",
    "find_by_name",
    "list_dir",
})
PATH_REQUIRED_TOOLS = frozenset({
    "read_file",
    "view_file",
    "grep_search",
    "find_by_name",
    "list_dir",
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
})
# agy 1.6.1 has no documented native delete tool. Never put speculative
# aliases into agent frontmatter: unknown names prevent executor construction.
# Evidence and the manual startup check: docs/GEMINI-TOOL-REGISTRY.md.
DELETE_TOOLS: frozenset[str] = frozenset()
TREE_TOOLS = frozenset({"grep_search", "find_by_name", "list_dir"})
COMMAND_TOOLS = frozenset({"run_command", "run_shell_command", "exec_command", "local_shell"})
DELETE_GAP = (
    "No native delete tool is documented by installed agy 1.6.1; "
    "delete_file and delete_directory are not registered. Deletion is refused."
)
COMMAND_GAP = (
    "Native agy command tools have no verified connection to the execution lane's "
    "verified OS confinement wrapper. --sandbox alone does not establish "
    "worktree-only writes, credential isolation and denied network access; "
    "command execution is refused."
)

WRITE_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
})
WRITE_TOOLS = WRITE_TOOLS | DELETE_TOOLS
PATH_REQUIRED_TOOLS = PATH_REQUIRED_TOOLS | DELETE_TOOLS
TERMINAL_TOOLS = frozenset({"finish"})

PATH_KEYS = frozenset({
    "Path", "path", "AbsolutePath", "TargetFile", "DirectoryPath",
    "SearchPath", "SearchDirectory", "file_path", "FilePath", "filePath",
    "directory", "Directory", "TargetDirectory", "dir", "uri", "cwd",
    "directory_path", "target_path",
})
GLOB_KEYS = frozenset({"Includes", "Excludes", "includes", "excludes", "include_pattern"})
SAFE_NONPATH_KEYS = frozenset({
    "Content", "content", "CodeContent", "Target", "Replacement",
    "TargetContent", "ReplacementContent", "Instruction", "Description",
    "Summary", "Query", "Pattern", "query", "pattern", "Extensions",
    "MatchPerLine", "CaseInsensitive", "IsRegex", "FixedStrings",
    "Overwrite", "Append", "AllowMultiple", "StartLine", "EndLine",
    "ByteOffset", "Depth", "MaxDepth", "Type", "Edits", "ReplacementChunks",
    "StartChar", "EndChar", "AllowEmpty", "FindAll",
    "recursive", "Recursive", "regex", "case_sensitive",
    "max_results", "respect_git_ignore",
})

FORBIDDEN_TOP_ENTRIES = frozenset({".git", ".agents", ".agent-bridge-hooks"})
FORBIDDEN_WRITE_TOP_ENTRIES = frozenset({
    ".git", ".agents", ".agent-bridge-hooks", ".gemini", ".mcp.json", ".vscode", ".env", "gemini.md",
})
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _deny(reason: str) -> dict[str, str]:
    return {"decision": "deny", "reason": reason}


def _norm(component: str) -> str:
    return unicodedata.normalize("NFC", component).casefold()


def _samefile_forbidden(resolved: str, worktree_real: str, *, is_write: bool) -> str | None:
    entries = FORBIDDEN_WRITE_TOP_ENTRIES if is_write else FORBIDDEN_TOP_ENTRIES
    forbidden_targets = [
        (name, os.path.join(worktree_real, name))
        for name in entries
        if os.path.lexists(os.path.join(worktree_real, name))
    ]
    if not forbidden_targets:
        return None
    cur = resolved
    while True:
        if os.path.lexists(cur):
            for fname, fpath in forbidden_targets:
                try:
                    if os.path.samefile(cur, fpath):
                        return f"forbidden path target: {fname}"
                except OSError:
                    pass
        if cur == worktree_real:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def _check_path(raw_path: str, worktree_real: str, *, is_write: bool = False) -> tuple[str | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        return "invalid path parameter", None
    if raw_path.startswith("~") or "://" in raw_path or _SCHEME_RE.match(raw_path):
        return "URI scheme or home-relative paths are forbidden", None
    if "$" in raw_path or "%" in raw_path:
        return "unexpanded variable or percent-encoded paths are forbidden", None
    candidate = raw_path if os.path.isabs(raw_path) else os.path.join(worktree_real, raw_path)
    try:
        resolved = os.path.realpath(candidate)
    except OSError:
        return "path resolution failed", None
    try:
        if not Path(resolved).is_relative_to(Path(worktree_real)):
            return "path outside execution worktree", None
        rel = os.path.relpath(resolved, worktree_real)
    except ValueError:
        return "path outside execution worktree", None
    if rel != ".":
        parts = [_norm(p) for p in rel.split(os.sep) if p and p != "."]
        if any(p == ".git" for p in parts):
            return "forbidden path component: .git", None
        entries = FORBIDDEN_WRITE_TOP_ENTRIES if is_write else FORBIDDEN_TOP_ENTRIES
        if parts and parts[0] in entries:
            return f"forbidden path component: {parts[0]}", None
    err = _samefile_forbidden(resolved, worktree_real, is_write=is_write)
    if err:
        return err, None
    rel_posix = "." if rel == "." else rel.replace(os.sep, "/")
    return None, rel_posix


def _check_tree(path: str, root: str, *, deleting: bool) -> str | None:
    """Reject recursive operations whose descendants cross the same boundary.

    Never follow directory symlinks while walking. Their resolved targets are
    checked separately, including links to protected entries. Deleting the
    worktree itself would remove the hook and git marker, so is always denied.
    """
    candidate = path if os.path.isabs(path) else os.path.join(root, path)
    if deleting and os.path.realpath(candidate) == root:
        return "deleting the execution worktree root is forbidden"
    if not os.path.isdir(candidate):
        return None
    def walk_error(error: OSError) -> None:
        raise error
    deadline = time.monotonic() + 2.0  # Leave headroom inside the agy hook timeout.
    checked = 0
    try:
        for directory, dirs, files in os.walk(candidate, followlinks=False, onerror=walk_error):
            for name in dirs + files:
                checked += 1
                if checked > 20000 or time.monotonic() > deadline:
                    return "recursive boundary inspection budget exceeded"
                child = os.path.join(directory, name)
                # Ordinary protected entries are not traversal targets for
                # inspection. A recursive delete must not remove them.
                if not deleting and not os.path.islink(child) and _norm(name) in FORBIDDEN_TOP_ENTRIES:
                    if name in dirs:
                        dirs.remove(name)
                    continue
                err, _ = _check_path(child, root, is_write=deleting)
                if err:
                    return err
                # Conservatively refuse directory symlinks even when their
                # target is inside: tool implementations differ in whether
                # they follow them, including through further symlinks.
                if os.path.islink(child) and os.path.isdir(child):
                    return "recursive operation through directory symlink is forbidden"
    except OSError:
        return "cannot inspect recursive operation boundary"
    return None


def _check_glob(raw_glob: str, *, is_exclude: bool = False) -> str | None:
    if not isinstance(raw_glob, str) or "\x00" in raw_glob:
        return "invalid glob parameter"
    if is_exclude:
        return None
    stripped = raw_glob.lstrip()
    if stripped.startswith("/") or stripped.startswith("~") or stripped.startswith("!"):
        return "absolute, negated, or home-relative glob forbidden"
    if "://" in raw_glob or _SCHEME_RE.match(raw_glob) or "$" in raw_glob or "%" in raw_glob:
        return "URI scheme or variable expansion in glob forbidden"
    parts = [_norm(p) for p in raw_glob.replace("\\", "/").split("/") if p]
    if ".." in parts:
        return "parent traversal in glob forbidden"
    for part in parts:
        if part in FORBIDDEN_WRITE_TOP_ENTRIES:
            return f"glob pattern matches forbidden entry: {part}"
        if part.startswith("."):
            for forbidden in FORBIDDEN_WRITE_TOP_ENTRIES:
                if forbidden.startswith(".") and fnmatch.fnmatch(forbidden, part):
                    return f"glob pattern matches forbidden entry: {forbidden}"
        if "gemini" in part and fnmatch.fnmatch("gemini.md", part):
            return "glob pattern matches forbidden entry: gemini.md"
        if part not in ("*", "**") and not part.startswith("*."):
            for forbidden in FORBIDDEN_WRITE_TOP_ENTRIES:
                if fnmatch.fnmatch(forbidden, part):
                    return f"glob pattern matches forbidden entry: {forbidden}"
    return None


def _collect_inputs(params: Any, paths: list[str], errors: list[str]) -> None:
    if not isinstance(params, dict):
        return
    for key, value in params.items():
        if key in GLOB_KEYS:
            is_exclude = key.lower() == "excludes"
            if isinstance(value, str):
                err = _check_glob(value, is_exclude=is_exclude)
                if err:
                    errors.append(err)
            elif isinstance(value, list):
                for item in value:
                    if not isinstance(item, str):
                        errors.append("non-string glob entry forbidden")
                    else:
                        err = _check_glob(item, is_exclude=is_exclude)
                        if err:
                            errors.append(err)
            else:
                errors.append(f"invalid glob value for {key}")
            continue
        if key in PATH_KEYS:
            if isinstance(value, str):
                paths.append(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        paths.append(item)
                    elif isinstance(item, dict):
                        _collect_inputs(item, paths, errors)
                    else:
                        errors.append(f"invalid path entry in {key}")
            elif isinstance(value, dict):
                _collect_inputs(value, paths, errors)
            else:
                errors.append(f"invalid path parameter type for {key}")
            continue
        if key in SAFE_NONPATH_KEYS:
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        _collect_inputs(item, paths, errors)
            elif isinstance(value, dict):
                _collect_inputs(value, paths, errors)
            continue
        if isinstance(value, str):
            paths.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    paths.append(item)
                elif isinstance(item, dict):
                    _collect_inputs(item, paths, errors)
                else:
                    errors.append(f"unsupported list item under {key}")
        elif isinstance(value, dict):
            _collect_inputs(value, paths, errors)


def _decide_with_paths(
    raw: str,
    *,
    worktree: str | None = None,
    readonly: bool | None = None,
    lane: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    root = worktree if worktree is not None else os.environ.get("AGENT_BRIDGE_GEMINI_WORKTREE", "")
    if not root or not os.path.isabs(root):
        return _deny("execution worktree boundary not configured"), []
    try:
        worktree_real = os.path.realpath(root)
    except OSError:
        return _deny("execution worktree resolution failed"), []

    if lane is not None:
        if lane not in ("execution", "review"):
            return _deny(f"unrecognized execution lane: {lane!r}"), []
        is_readonly = lane == "review"
    elif readonly is not None:
        is_readonly = bool(readonly)
    elif os.environ.get("AGENT_BRIDGE_GEMINI_READONLY") in ("0", "1"):
        is_readonly = os.environ.get("AGENT_BRIDGE_GEMINI_READONLY") == "1"
    else:
        return _deny("execution lane not explicitly specified"), []

    allowed = (READ_TOOLS | TERMINAL_TOOLS) if is_readonly else (READ_TOOLS | WRITE_TOOLS | TERMINAL_TOOLS)

    try:
        payload = json.loads(raw)
    except Exception:  # noqa: BLE001
        return _deny("malformed hook payload"), []
    if not isinstance(payload, dict):
        return _deny("malformed hook payload"), []
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return _deny("missing toolCall"), []
    name = call.get("name")
    if isinstance(name, str) and name in COMMAND_TOOLS:
        return _deny(COMMAND_GAP), []
    if not isinstance(name, str) or name not in allowed:
        return _deny(f"tool {name!r} is not permitted in Gemini {'review' if is_readonly else 'execution'} lane"), []
    if name in TERMINAL_TOOLS:
        return {"decision": "allow"}, []

    param_keys = [k for k in ("args", "parameters", "arguments") if k in call and call[k] is not None]
    if len(param_keys) > 1:
        return _deny("ambiguous toolCall parameters and arguments"), []
    params = call[param_keys[0]] if param_keys else {}
    if not isinstance(params, dict):
        return _deny("tool parameters must be an object"), []

    paths: list[str] = []
    errors: list[str] = []
    _collect_inputs(params, paths, errors)
    if errors:
        return _deny(errors[0]), []
    if name in PATH_REQUIRED_TOOLS and not paths:
        return _deny(f"{name} call missing target path"), []
    is_write = name in WRITE_TOOLS
    rel_paths: list[str] = []
    for candidate in paths:
        if name in TREE_TOOLS | DELETE_TOOLS and any(c in candidate for c in "*?[]"):
            return _deny("wildcards in recursive operation target are forbidden"), []
        err, rel_posix = _check_path(candidate, worktree_real, is_write=is_write)
        if err:
            return _deny(err), []
        if name in TREE_TOOLS or name in DELETE_TOOLS:
            err = _check_tree(candidate, worktree_real, deleting=name in DELETE_TOOLS)
            if err:
                return _deny(err), []
        if rel_posix is not None and rel_posix not in rel_paths:
            rel_paths.append(rel_posix)
    return {"decision": "allow"}, sorted(rel_paths)


def decide(
    raw: str,
    *,
    worktree: str | None = None,
    readonly: bool | None = None,
    lane: str | None = None,
) -> dict[str, str]:
    out, _ = _decide_with_paths(raw, worktree=worktree, readonly=readonly, lane=lane)
    return out


def _record_invocation(
    log_path: str | None,
    nonce: str | None,
    tool: Any,
    decision: dict[str, str],
    rel_paths: list[str] | None = None,
    step: Any = None,
    conversation: Any = None,
) -> bool:
    """Whether the decision is on record, or no record was asked for."""
    if not log_path or not nonce:
        return True
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(log_path, flags, 0o600)
        try:
            row: dict[str, Any] = {"nonce": nonce, "tool": tool, "decision": decision.get("decision"),
                                   "step": step, "conversation": conversation}
            if rel_paths and decision.get("decision") == "allow":
                row["rel_paths"] = rel_paths
            line = json.dumps(row, sort_keys=True) + "\n"
            data = line.encode("utf-8")
            return os.write(fd, data) == len(data)
        finally:
            os.close(fd)
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--lane", default=None)
    parser.add_argument("--worktree", default=None)
    parser.add_argument("--nonce", default=None)
    parser.add_argument("--log", default=None)
    try:
        args, unknown = parser.parse_known_args(argv)
    except SystemExit:
        sys.stdout.write(json.dumps(_deny("invalid_hook_args")) + "\n")
        sys.stdout.flush()
        return 0

    try:
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001
        raw = ""

    rel_paths: list[str] = []
    if unknown:
        out = _deny("unexpected hook CLI flags")
    else:
        try:
            out, rel_paths = _decide_with_paths(raw, worktree=args.worktree, lane=args.lane)
        except Exception:  # noqa: BLE001
            out = _deny("internal hook refusal")

    tool_name = step = conversation = None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            step, conversation = parsed.get("stepIdx"), parsed.get("conversationId")
        if isinstance(parsed, dict) and isinstance(parsed.get("toolCall"), dict):
            tool_name = parsed["toolCall"].get("name")
    except Exception:  # noqa: BLE001
        pass
    if not _record_invocation(args.log, args.nonce, tool_name, out, rel_paths=rel_paths,
                              step=step, conversation=conversation):
        out = _deny("the safety check could not record its decision")
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
