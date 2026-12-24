"""The short list of files an assistant's editing tools may not change.

An editing tool says exactly which file it will change, so that is all this
checks. A shell command does not: there is always another way to write one, and
reading commands both missed changes and refused harmless work. Commands are
not checked. This prevents mistakes, not an agent that means to get around it.
"""
from __future__ import annotations

import os
import re
import sys
import unicodedata

from . import gate

#: A call to a tool that runs a command or reads, as it looks in the hook's input.
_NOT_AN_EDIT = re.compile(r'"(?:tool_name|name)"\s*:\s*"(?:' + "|".join(sorted(
    name for tools in (gate.SHELL_TOOLS, gate.READ_TOOLS) for names in tools.values() for name in names)) + r')"')
#: What a tool may drop from either end of a path. JavaScript also drops the byte-order mark.
_STRAY = re.compile(r"^[\s\ufeff]+|[\s\ufeff]+$")


def one_spelling(text: str) -> str:
    """One form for every spelling the system takes as the same path.

    Windows accepts either separator, and it and macOS any letter case. macOS
    also accepts an accented letter as one character or as two. A Windows path
    in a hook's input has each backslash doubled, once for each layer of JSON.
    """
    if os.name == "nt":
        text = re.sub(r"[\\/]+", "/", text)
    if sys.platform == "darwin":
        text = unicodedata.normalize("NFD", text)
    return text.casefold() if os.name == "nt" or sys.platform == "darwin" else text


def edit_hits(paths: list[str], protected: tuple[str, ...]) -> list[tuple[str, str]]:
    """Each edited path that is a protected file, or is inside a protected folder."""
    roots = [(one_spelling(os.path.realpath(root)).rstrip("/"), root) for root in protected]
    found = []
    for path in paths:
        real = one_spelling(os.path.realpath(path.replace("\0", "")))
        found += [(path, root) for spelled, root in roots if real == spelled or real.startswith(spelled + "/")]
    return found


def as_written(path: str, cwd: str) -> str:
    """An edit tool's path as the tool may read it: ``~`` or a stray space first."""
    base = cwd.rstrip("/\\")
    inside = path.startswith(base) and path[len(base):len(base) + 1] in ("/", "\\")
    tail = _STRAY.sub("", path[len(base):].lstrip("/\\") if inside else path)
    return os.path.join(cwd, os.path.expanduser(tail))


def named_in_edit(raw: str, protected: tuple[str, ...]) -> bool:
    """Whether a call that could not be judged is an edit that names a protected file."""
    if _NOT_AN_EDIT.search(raw):
        return False
    home = os.path.expanduser("~")
    text = one_spelling(raw.replace("\\/", "/").replace("~/", home + "/"))
    return any(re.search(re.escape(one_spelling(root)) + r"(?![\w-]|\.\w)", text) for root in protected)
