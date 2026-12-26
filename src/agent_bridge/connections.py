"""Show which connections (MCP servers) Claude, Codex and Gemini each have.

Looks only. It prints the names of connections and nothing else from an entry,
because an entry can hold a password or a key.
"""
from __future__ import annotations

import os
import tomllib
from typing import Any

from . import onboard, store

CANNOT_READ = "can't read"
BRIDGE = "Agent Bridge"


def _entries(path: str, key: str) -> dict[str, Any]:
    text = onboard._read_text(path)
    if not text.strip():
        return {}
    raw = tomllib.loads(text) if path.endswith(".toml") else store.read_json(path)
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
                for name, entry in _entries(path, key).items():
                    # The bridge goes by another name in each program.
                    shown = BRIDGE if onboard.looks_like_a_bridge(entry) else name
                    if names.get(shown) != "yes":
                        names[shown] = _state(entry)
        except (OSError, ValueError, RecursionError):
            names = None
        result[program] = names
    return result


def report(lists: dict[str, dict[str, str] | None]) -> str:
    names = sorted({name for each in lists.values() for name in each or {}}, key=lambda name: (name != BRIDGE, name.lower()))
    rows = [["Connection", *lists]]
    for name in names:
        rows.append(["".join(char if char.isprintable() else "?" for char in name),
                     *(CANNOT_READ if each is None else each.get(name, "-") for each in lists.values())])
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]
    if not names:
        lines = ["No connections found."]
    unread = [program for program, each in lists.items() if each is None]
    if unread:
        lines += ["", f"The list for {' and '.join(unread)} can't be read. Open that program and check its settings."]
    lines += ["", "Not shown: connections that belong to one project, come with a plugin,",
              "or were added to your Claude account on claude.ai."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if argv:
        print("usage: setup_bridge.py connections")
        return 0 if argv[0] in {"-h", "--help"} else 2
    lists = found(os.path.expanduser("~"))
    print(report(lists))
    return 1 if None in lists.values() else 0
