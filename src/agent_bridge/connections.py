"""Show which connections (MCP servers) Claude, Codex and Gemini each have.

Looks only. It prints the names of connections and nothing else from an entry,
because an entry can hold a password or a key.
"""
from __future__ import annotations

import json
import os
import sys
import tomllib
from typing import Any

from . import onboard

CANNOT_READ = "can't read"
#: What setup calls the bridge's own connections. Only explained, never used to tell what an entry is.
BRIDGE_NAMES = ("claude-peer", "codex-peer", "local-peer", "agent-bridge", "agent-bridge-orchestration")


def _entries(path: str, key: str, *, may_be_empty: bool = False) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8-sig") as source:
            text = source.read()
    except FileNotFoundError:
        there = path
        while not os.path.lexists(there) and there != os.path.dirname(there):  # A drive can be missing too.
            there = os.path.dirname(there)
        if not os.path.exists(there):
            raise  # A link to something that is gone, not a program that was never set up.
        return {}
    if may_be_empty and not text.strip():
        return {}
    raw = tomllib.loads(text) if path.endswith(".toml") else json.loads(text)
    servers = raw.get(key, {}) if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        raise ValueError("not a list of connections")
    return servers


def _state(entry: Any) -> str:
    off = isinstance(entry, dict) and (entry.get("enabled") is False or entry.get("disabled") is True)
    return "off" if off else "yes"


def found(home: str) -> dict[str, dict[str, str] | None]:
    """Each program's connections by name, "yes" or "off". None when its list can't be read."""
    paths = onboard._paths(home)
    lists = {"Claude": [(paths["claude_json"], "mcpServers"), (paths["desktop_json"], "mcpServers")],
             "Codex": [(paths["codex_toml"], "mcp_servers")],
             "Gemini": [(paths["gemini_json"], "mcpServers")]}
    result: dict[str, dict[str, str] | None] = {}
    for program, files in lists.items():
        names: dict[str, str] | None = {}
        try:
            for path, key in files:
                # Gemini starts out with an empty file.
                for name, entry in _entries(path, key, may_be_empty=program == "Gemini").items():
                    if names.get(name) != "yes":
                        names[name] = _state(entry)
        except (OSError, ValueError, RecursionError):
            names = None
        result[program] = names
    return result


def report(lists: dict[str, dict[str, str] | None]) -> str:
    names = sorted({name for each in lists.values() for name in each or {}}, key=lambda name: (name.lower(), name))
    rows = [["Connection", *lists]]
    for name in names:
        rows.append(["".join(char if char.isprintable() else "?" for char in name),
                     *(CANNOT_READ if each is None else each.get(name, "-") for each in lists.values())])
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    unread = [program for program, each in lists.items() if each is None]
    if not names:
        lines = [] if unread else ["No connections found."]
    if unread:
        lines += [""] * bool(lines) + [f"The list for {' and '.join(unread)} can't be read. Open that program and check its settings."]
    lines += [""]
    if any(name in BRIDGE_NAMES for name in names):
        lines += [f"Agent Bridge names its own {', '.join(BRIDGE_NAMES[:-1])} and {BRIDGE_NAMES[-1]}."]
    lines += ["Gemini here is Antigravity.",
              "Not shown: connections that belong to one project, come with a plugin, were added to",
              "your Claude account on claude.ai, are set by your company, or are in Gemini CLI,",
              "which keeps its own list."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if argv:
        print("usage: setup_bridge.py connections")
        return 0 if argv[0] in {"-h", "--help"} else 2
    lists = found(os.path.expanduser("~"))
    # A name can hold letters this window or file can't show.
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(report(lists).encode(encoding, "replace").decode(encoding))
    return 1 if None in lists.values() else 0
