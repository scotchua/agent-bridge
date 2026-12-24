"""The short list of files an assistant may not change, and the check for it.

One rule for a shell command: if it names a protected file and is not plainly
just reading it, refuse it. Everything else goes ahead. The check never asks
who owns the work.

So it has to know what reading looks like, not every way of writing. Where it
cannot tell, a command that names a protected file is refused and any other
command is allowed. A command that reaches a protected file without naming it,
such as a script that opens one itself, is not stopped. It prevents mistakes,
not an agent that means to get around it.
"""
from __future__ import annotations

import fnmatch
import functools
import os
import re
import sys
from dataclasses import dataclass

from . import gate

#: Stands for text the shell only works out when it runs.
UNKNOWN = "\ue000"
_MAX_DEPTH = 25

#: Programs that do not change the files they are given.
_READERS = frozenset("""
    : [ [[ agy alias b2sum base64 basename brew cargo case cat cd claude cksum cmp codex column comm cut date
    declare df diff dirname do done du echo egrep env esac exit export false fgrep fi file fmt fold for gemini gh
    gitleaks grep head hexdump hostname id jobs jq kill less local ls lsof make md5 md5sum more nl npm npx od
    ollama open paste pgrep pip pip3 popd printf ps pushd pwd pytest read readlink readonly realpath return rev rg
    ruff select seq set sha1sum sha256sum shasum shift sleep ssh stat strings sw_vers tac tail test tmux tr trap
    tree true type typeset umask uname unset until uv wait wc whence which while xxd zcat""".split())
#: Programs that run the command that follows them.
_WRAPPERS = frozenset("""builtin caffeinate command doas env exec gtimeout nice nohup stdbuf sudo time timeout
    xargs""".split())
_GIT_READS = frozenset("blame branch cat-file diff grep log ls-files ls-tree remote rev-list rev-parse show status".split())
_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{", "}", "done", "fi", "esac"})
_DECLARE = frozenset({"export", "local", "declare", "readonly", "typeset"})
_COPIERS = frozenset({"cp", "ln", "install", "ditto", "rsync", "scp"})
#: These act on everything below a folder they are given.
_TREE = frozenset({"rm", "rmdir", "mv", "trash", "chmod", "chown", "chgrp", "chflags"})
_KNOWN = _READERS | _COPIERS | _TREE | gate._SHELLS | frozenset(
    "awk dd find gawk git gsed perl python python3 node ruby sed sort sqlite3 tar tee touch truncate uniq unlink".split())
_INTERPRETER = re.compile(r"^(?:python[\d.]*|node|deno|bun|ruby|perl|php|osascript)$")
_CODE_FLAG = re.compile(r"^(?:-[A-Za-z]*[ceE]|--eval|-p[ie]+)$")
_SQL_WRITES = re.compile(
    r"\b(?:insert\s+(?:or\s+\w+\s+)?into|replace\s+into|delete\s+from|update\s+\S+\s+set|vacuum|attach|reindex|"
    r"(?:drop|alter|create)\s+(?:\w+\s+)?(?:table|index|view|trigger)|pragma\s+[\w.]+\s*=)", re.I)
_SQL_COMMANDS = re.compile(r"(?:^|[\s'\"])\.(?:read|import|restore|open|load|system|shell)\b")
_SQL_OUTPUT = re.compile(r"\.(?:backup|save|output|once|clone)\s+(?:-\S+\s+|main\s+)*['\"]?([^'\"\s]+)")
#: Calls that change files, as they look in program text.
_CODE_WRITES = re.compile(
    r"[,(]\s*(?:mode\s*=\s*)?['\"](?:[wax][b+]{0,2}|b[wax]\+?|wt\+?|r\+b?|rb\+)['\"]\s*[,)]|\bopen\b[^;\n]{0,200}['\"]\s*\+?>|"
    r"(?<!stdout)(?<!stderr)\.write\w*\s*\(|\bfile_put_contents\s*\(|"
    r"\bcopy(?:2|file|fileobj|mode|stat|tree|File|FileSync)?\s*\(\s*[^)\s]|(?<!\.)\bexec\s*\(|\bexec(?:Sync|File\w*)\s*\(|"
    r"\b(?:unlink\w*|rmdir\w*|rmtree|rmSync|rm|remove|removedirs|rename\w*|mkdir\w*|makedirs|touch|l?chmod|l?chown|"
    r"truncate\w*|symlink\w*|link|hardlink\w*|move|dump|system|popen|Popen|run|call|check_call|check_output|spawn\w*|"
    r"appendFile\w*|createWriteStream)\s*\(|\bos\.replace\s*\(|"
    r"\.replace\s*\((?!\s*\w+\s*=)(?:[^(),]|\([^()]{0,200}\)){1,200}\)", re.A)
#: A file opened only for reading, and program text that takes a path from outside.
_CODE_READS = re.compile(
    r"\b(?:open|(Path))\s*\(\s*(?:(?:os\.path\.)?expanduser\s*\(\s*)?[rbf]{0,2}(?:'[^'\n]*'|\"[^\"\n]*\")\s*\)?\s*"
    r"(?:,\s*(?:(?:mode\s*=\s*)?['\"]rb?t?['\"]|(?:encoding|errors)\s*=\s*['\"][\w-]+['\"])\s*){0,3}\)"
    r"(?:\.expanduser\(\))?(?:\.(?:read\w*|exists|stat|is_file|is_dir|iterdir|r?glob)\b|(?(1)(?!)|(?=\s*(?:[),:\n]|as\b|$))))")
_CODE_OUTSIDE = re.compile(r"\b(?:argv|ARGV|environ|getenv|ENV|stdin|input)\b")
_CODE_STRING = re.compile(r"['\"]([^'\"\n]{1,300})['\"]")
_AWK_WRITES = re.compile(r">>?\s*\"([^\"]+)\"|\bprintf?\b[^;}\n()>]*>\s*[$\w(]|\bsystem\s*\(|\binplace\b|\|\s*\"")
_SED_WRITES = re.compile(r"(?:^|[/;\s\d}$gp])w\s*([^\s;}]+)")
#: Signs that program text works out the home folder for itself.
_HOME_SIGN = re.compile(r"~|\bhome|HOME|USERPROFILE|expanduser", re.I)
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)\+?=(.*)$", re.S)
_PLAIN = re.compile(r"[^\s'\"\\$`;&|<>()#]+")
_REDIRECT = re.compile(r"[<>]&[ \t]*(?:\d+|-)|<<<|<<-?|<>|>>|>\||>&|<|>")
_DELIMITER = re.compile(r"[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([^\s;&|<>()]+))")
_NAME = re.compile(r"\{(\w+)\}|([A-Za-z_]\w*)")


# --- Reading a command -------------------------------------------------------

@dataclass
class _Command:
    words: list[str]
    #: Where it runs, or None when that cannot be told.
    cwd: str | None
    #: Files its output is sent to.
    outputs: list[str]
    #: The text it is fed: empty for none, None when that cannot be told.
    fed: str | None


class _Shell:
    """Splits shell text into its simple commands, in one pass."""

    def __init__(self, text: str, cwd: str | None, depth: int = 0):
        self.text, self.cwd, self.depth = text, cwd, depth
        self.commands: list[_Command] = []
        self.variables: dict[str, str] = {}
        self.fed: str | None = ""
        self.after_bodies: int | None = None    # where the line after the here-documents starts
        self.unreadable = False

    def inner(self, text: str) -> _Shell:
        shell = _Shell(text, self.cwd, self.depth + 1)
        shell.commands, shell.variables = self.commands, self.variables
        return shell

    def nested(self, start: int) -> int:
        """Read commands up to the closing bracket. They keep their own folder."""
        kept = self.cwd, self.fed
        self.depth += 1
        end = self.read(start, ")") if self.depth <= _MAX_DEPTH else self.give_up()
        self.depth -= 1
        self.cwd, self.fed = kept
        return end

    def give_up(self) -> int:
        self.unreadable = True
        return len(self.text)

    def dollar(self, at: int) -> tuple[str, int]:
        text = self.text
        if text.startswith("$((", at):
            end = text.find("))", at)
            return UNKNOWN, end + 2 if end >= 0 else self.give_up()
        if text.startswith("$(", at):
            made = text.startswith("$(mktemp", at)
            end = self.nested(at + 2)
            return ("/tmp/new-from-mktemp" if made else UNKNOWN), end
        found = _NAME.match(text, at + 1)
        if found:
            name = found[1] or found[2]
            known = {"HOME": os.path.expanduser("~"), "PWD": self.cwd or UNKNOWN}
            return self.variables.get(name, known.get(name, UNKNOWN)), found.end()
        if text.startswith("${", at):
            end = text.find("}", at)
            return UNKNOWN, end + 1 if end >= 0 else self.give_up()
        if at + 1 < len(text) and text[at + 1] in "@*#?$!-0123456789":
            return UNKNOWN, at + 2
        return ("", at + 1) if text.startswith("$'", at) else ("$", at + 1)

    def backtick(self, at: int) -> tuple[str, int]:
        end = at + 1
        while end < len(self.text) and self.text[end] != "`":
            end += 2 if self.text[end] == "\\" else 1
        if end >= len(self.text) or self.depth >= _MAX_DEPTH:
            return UNKNOWN, self.give_up()
        shell = self.inner(self.text[at + 1:end].replace("\\`", "`"))
        shell.read()
        self.unreadable |= shell.unreadable
        return UNKNOWN, end + 1

    def quoted(self, at: int, end: str = "") -> tuple[str, int]:
        """Text in double quotes, or a whole here-document when ``end`` is empty."""
        parts: list[str] = []
        special = re.compile(r"[\\$`" + end + "]")
        while True:
            found = special.search(self.text, at)
            if found is None:
                parts.append(self.text[at:])
                return "".join(parts), self.give_up() if end else len(self.text)
            parts.append(self.text[at:found.start()])
            at = found.start()
            if found[0] == end:
                return "".join(parts), at + 1
            if found[0] == "\\":
                following = self.text[at + 1:at + 2]
                parts.append("" if following == "\n" else following if following and following in "\\$`\"" else
                             "\\" + following)
                at += 2
            else:
                value, at = self.dollar(at) if found[0] == "$" else self.backtick(at)
                parts.append(value)

    def here_document(self, at: int) -> tuple[str, int]:
        found = _DELIMITER.match(self.text, at)
        if found is None:
            return "", at
        word = next(part for part in (found[1], found[2], found[4]) if part is not None)
        start = self.after_bodies
        if start is None:
            line = self.text.find("\n", found.end())
            start = line + 1 if line >= 0 else len(self.text)
        close = re.compile(r"^[ \t]*" + re.escape(word) + r"[ \t]*(?:\n|\Z)", re.M).search(self.text, start)
        body = self.text[start:close.start() if close else len(self.text)]
        self.after_bodies = close.end() if close else len(self.text)
        if found[4] is not None and not found[3] and self.depth < _MAX_DEPTH:
            shell = self.inner(body)            # the shell fills in an unquoted one
            body, _ = shell.quoted(0)
            self.unreadable |= shell.unreadable
        return body, found.end()

    def read(self, at: int = 0, until: str = "") -> int:
        text, size = self.text, len(self.text)
        words: list[str] = []
        outputs: list[str] = []
        parts: list[str] | None = None
        pending = ""
        body: str | None = ""
        fed_here = False

        def add(value: str) -> None:
            nonlocal parts
            parts = parts if parts is not None else []
            parts.append(value)

        def end_word() -> None:
            nonlocal parts, pending, body, fed_here
            if parts is None:
                return
            word, parts = "".join(parts), None
            if pending == "<<<":
                body, fed_here = word, True
            elif pending == "<":
                body, fed_here = None, True
            elif pending:
                outputs.append(word)
            else:
                words.append(word)
            pending = ""

        def end_command(piped: bool = False) -> None:
            nonlocal words, outputs, body, fed_here, pending
            end_word()
            sent: str | None = None
            if words or outputs:
                sent = self.finish(words, outputs, body if fed_here else self.fed)
            self.fed = sent if piped else ""
            words, outputs, body, fed_here, pending = [], [], "", False, ""

        while at < size:
            char = text[at]
            if char in " \t\r":
                end_word()
                at += 1
            elif char == "\n":
                end_command()
                at, self.after_bodies = self.after_bodies or at + 1, None
            elif char == "#" and parts is None:
                line = text.find("\n", at)
                at = line if line >= 0 else size
            elif char == "\\":
                following = text[at + 1:at + 2]
                if following != "\n":
                    plain = os.name == "nt" and (following.isalnum() or following in "._-")
                    add("\\" + following if plain else following)
                at += 2
            elif char == "'":
                end = text.find("'", at + 1)
                add(text[at + 1:end if end >= 0 else size])
                at = end + 1 if end >= 0 else self.give_up()
            elif char == '"':
                value, at = self.quoted(at + 1, '"')
                add(value)
            elif char in "$`":
                value, at = self.dollar(at) if char == "$" else self.backtick(at)
                add(value)
            elif text.startswith(("<(", ">("), at):
                at = self.nested(at + 2)
                add(UNKNOWN)
            elif char in "<>":
                if parts is not None and "".join(parts).isdigit():
                    parts = None                # a stream number, not a word
                end_word()
                sign = _REDIRECT.match(text, at)
                at = sign.end()
                if sign[0] in {"<<", "<<-"}:
                    body, at = self.here_document(at)
                    fed_here = True
                elif sign[0][-1] not in "-0123456789" or sign[0] == "<<-":
                    pending = "<" if sign[0] == "<" else sign[0]
            elif text.startswith("&>", at):
                end_word()
                pending = ">"
                at += 3 if text.startswith("&>>", at) else 2
            elif char in ";&|":
                end = at + 1
                while end < size and text[end] in ";&|" and not text.startswith("&>", end):
                    end += 1
                end_command(text[at:end] in {"|", "|&"})
                at = end
            elif char == "(":
                if text.startswith("((", at) and parts is None and not words:
                    end = text.find("))", at)
                    at = end + 2 if end >= 0 else self.give_up()
                    continue
                at = self.nested(at + 1)
                if parts is not None:
                    add(UNKNOWN)                # a list, or the name of a function
            elif char == ")":
                if until:
                    end_command()
                    return at + 1
                parts, words = None, []         # a pattern in a case statement
                at += 1
            else:
                found = _PLAIN.match(text, at)
                add(found[0] if found else char)
                at = found.end() if found else at + 1
        end_command()
        if until:
            self.unreadable = True
        return size

    def finish(self, words: list[str], outputs: list[str], fed: str | None) -> str | None:
        """Keep one simple command. Returns the text it prints, when that is known."""
        while words:
            assigned = _ASSIGNMENT.match(words[0])
            if assigned:
                self.variables[assigned[1]] = assigned[2]
            elif words[0] not in _KEYWORDS:
                break
            words = words[1:]
        self.commands.append(_Command(words, self.cwd, outputs, fed))
        name = words[0] if words else ""
        if name in _DECLARE:
            for word in words[1:]:
                if assigned := _ASSIGNMENT.match(word):
                    self.variables[assigned[1]] = assigned[2]
        elif name in {"for", "select", "read"}:
            for word in words[1:2] if name != "read" else words[1:]:
                self.variables[word] = UNKNOWN
        elif name in {"cd", "pushd", "popd"}:
            to = [word for word in words[1:] if word == "-" or not word.startswith("-")]
            if name == "popd" or len(to) > 1 or (to and (UNKNOWN in to[0] or to[0] == "-")):
                self.cwd = None
            else:
                folder = os.path.expanduser(to[0] if to else "~")
                self.cwd = (os.path.normpath(os.path.join(self.cwd or os.sep, folder))
                            if self.cwd or os.path.isabs(folder) else None)
        elif name in {"echo", "printf"} and not outputs:
            printed = " ".join(words[1:])
            return None if UNKNOWN in printed else printed
        return None


# --- Which protected file a path or a text names -----------------------------

def one_spelling(text: str) -> str:
    """Windows accepts either separator and any letter case. Make them one."""
    return text.replace("\\\\", "/").replace("\\", "/").casefold() if os.name == "nt" else text


@functools.lru_cache(maxsize=256)
def _spellings(root: str, home: str) -> tuple[re.Pattern, re.Pattern | None]:
    """How ``root`` looks written out, and built from the home folder in parts."""
    end = r"(?![\w-]|\.\w)"
    whole = re.compile(re.escape(root) + end)
    if not root.startswith(home + "/"):
        return whole, None
    parts = map(re.escape, root[len(home) + 1:].split("/"))
    return whole, re.compile(r"(?:^|['\"\s(=}~])[\\/]?" + r"[\\/'\",\s+]+".join(parts) + end)


def mentioned(text: str, protected: tuple[str, ...], context: str = "") -> list[str]:
    """Protected files that ``text`` names, however the path is written.

    ``context`` is the program ``text`` came from, which may find the home
    folder in another part.
    """
    home = os.path.expanduser("~")
    spelled = one_spelling(text.replace("${HOME}", home).replace("$HOME", home).replace("~/", home + "/"))
    own_home = bool(_HOME_SIGN.search(context or text))
    found = []
    for root in protected:
        whole, parts = _spellings(one_spelling(root), one_spelling(home))
        if whole.search(spelled) or (own_home and parts and parts.search(spelled)):
            found.append(root)
    return found


def _braces(word: str) -> list[str]:
    """``a{b,c}`` as ``ab`` and ``ac``. Past 64 results the rest is left as a wildcard."""
    done: list[str] = []
    waiting = [word]
    while waiting:
        value = waiting.pop()
        found = re.search(r"\{([^{}]*,[^{}]*)\}", value)
        if found is None:
            done.append(value)
        elif len(done) + len(waiting) > 64:
            done.append(value[:found.start()] + "*" + value[found.end():])
        else:
            waiting.extend(value[:found.start()] + part + value[found.end():] for part in found[1].split(","))
    return done


class _Places:
    """The protected files, and the questions asked about them."""

    def __init__(self, protected: tuple[str, ...]):
        self.home = os.path.expanduser("~")
        self.roots = {self.real(root): root for root in protected}
        self.folders = {os.path.dirname(real): root for real, root in self.roots.items()}
        own = self.real(self.home).rstrip("/") + "/."
        for real, root in self.roots.items():
            if real.startswith(own):
                self.folders.setdefault(own + real[len(own):].split("/")[0], root)

    @staticmethod
    def real(path: str) -> str:
        path = os.path.realpath(path).replace("\\", "/") if os.name == "nt" else os.path.realpath(path)
        return path.casefold() if os.name == "nt" or sys.platform == "darwin" else path

    def full(self, word: str, cwd: str | None) -> list[str]:
        """The paths ``word`` may stand for: itself, or an option's value."""
        values = [] if word.startswith("-") else [word]
        if "=" in word:
            values.append(word.partition("=")[2])
        if re.match(r"-\w.", word):
            values.append(word[2:])
        found = []
        for value in values:
            for path in _braces(value):
                path = self.home + path[1:] if path == "~" or path.startswith(("~/", "~\\")) else path
                if path and not path.startswith(UNKNOWN) and (cwd or os.path.isabs(path)):
                    found.append(os.path.join(cwd or os.sep, path))
        return found

    def match(self, path: str, tree: bool) -> str | None:
        """The protected file that ``path`` is, is inside or, for ``tree``, holds."""
        if not re.search(r"[*?\[" + UNKNOWN + "]", path):
            real = self.real(path)
            for root in self.roots:
                if real == root or real.startswith(root + "/") or (tree and root.startswith(real.rstrip("/") + "/")):
                    return self.roots[root]
            return None
        parts = os.path.normpath(path).replace("\\", "/").split("/")
        first = next((n for n, part in enumerate(parts) if re.search(r"[*?\[" + UNKNOWN + "]", part)), len(parts))
        start = self.real("/".join(parts[:first]) or "/").rstrip("/").split("/")
        wanted = start + [part.replace(UNKNOWN, "*").casefold() for part in parts[first:]]
        for root in self.roots:
            names = root.split("/")
            if (tree or len(wanted) >= len(names)) and all(
                    fnmatch.fnmatchcase(name.casefold(), part) for name, part in zip(names, wanted)):
                return self.roots[root]
        return None

    def named(self, word: str, cwd: str | None, tree: bool = False) -> str | None:
        return next((root for path in self.full(word, cwd) if (root := self.match(path, tree))), None)

    def beside(self, word: str, cwd: str | None) -> str | None:
        """The protected file in the folder ``word`` names."""
        return next((self.folders[real] for path in self.full(word, cwd)
                     if (real := self.real(path)) in self.folders), None)


# --- The rule ----------------------------------------------------------------

class _Judge:
    def __init__(self, text: str, cwd: str, protected: tuple[str, ...], depth: int = 0):
        self.places, self.protected = _Places(protected), protected
        self.text, self.depth = text, depth
        self.shell = _Shell(text, cwd, depth)
        self.shell.read()
        self.unsure = self.shell.unreadable

    def verdict(self) -> str | None:
        """The protected file the command may change, if any."""
        for command in self.shell.commands:
            if root := self.changed(command):
                return root
        return self.anywhere() if self.unsure else None

    def anywhere(self) -> str | None:
        """A protected file, or the folder it is in, named anywhere in the command."""
        if found := mentioned(self.text, self.protected):
            return found[0]
        for command in self.shell.commands:
            if command.cwd and (root := self.places.beside(".", command.cwd) or self.places.named(".", command.cwd)):
                return root
            for word in [*command.words, *command.outputs][:5000]:
                if root := self.places.named(word, command.cwd) or self.places.beside(word, command.cwd):
                    return root
        return None

    def any_named(self, words: list[str], cwd: str | None, tree: bool = False) -> str | None:
        """The first protected file among ``words``. Notes a word that cannot be read."""
        self.unsure |= any(word.startswith(UNKNOWN) or (cwd is None and not word.startswith("-")) for word in words)
        return next((root for word in words if (root := self.places.named(word, cwd, tree))), None)

    def inside(self, text: str, cwd: str | None) -> str | None:
        """Judge shell text that a command runs."""
        if self.depth > 5:
            self.unsure = True
            return None
        judge = _Judge(text, cwd or os.sep, self.protected, self.depth + 1)
        found = judge.verdict()
        self.unsure |= judge.unsure or cwd is None
        return found

    def changed(self, command: _Command) -> str | None:
        cwd, words, fed = command.cwd, command.words, command.fed
        outputs = [word for word in command.outputs if not word.startswith("/dev/")]
        if root := self.any_named(outputs, cwd):
            return root
        if not words:
            return None
        name = gate._program_name(words[0]).lower()
        while name in _WRAPPERS and len(words) > 1:
            self.piped = name == "xargs"
            rest = [word for word in words[1:] if not word.startswith("-") and not _ASSIGNMENT.match(word)
                    and not re.fullmatch(r"[\d.]+[smhd]?|\{\}", word)]
            if not rest:
                return None
            # An option's value may come first, so look for a program by name.
            program = next((word for word in rest if gate._program_name(word).lower() in _KNOWN | _WRAPPERS
                            or _INTERPRETER.match(gate._program_name(word).lower())), rest[0])
            before = words[1:words.index(program)]
            words = words[words.index(program):]
            if program_folder := next((word for word in before if self.places.beside(word, cwd)
                                       or self.places.named(word, cwd)), None):
                cwd = (self.places.full(program_folder, cwd) or [cwd])[-1]
            if name == "xargs":
                words = [*words, UNKNOWN]
            name = gate._program_name(words[0]).lower()
        args = words[1:]
        operands = [word for word in args if not word.startswith("-") or word == "-"]
        if name in gate._SHELLS or name in {"eval", "source", "."}:
            return self.runs_shell(name, args, operands, fed, cwd)
        if _INTERPRETER.match(name):
            return self.runs_code(name, args, operands, fed, cwd)
        special = getattr(self, "_" + {"gawk": "awk", "gsed": "sed", "bsdtar": "tar"}.get(name, name), None)
        if special is not None:
            return special(args, operands, fed, cwd)
        if name == "apply_patch":
            return self.any_named(gate.patch_paths(fed or " ".join(args)), cwd)
        if name in _READERS or "/" in words[0] or "\\" in words[0] or name.startswith("agent-bridge"):
            return None                         # a script may do anything; see the module's note
        if name in _COPIERS:
            return self.copies(name, args, operands, cwd)
        # It changes files, or is not known to only read.
        folders = [cwd, *(path for word in args[:200] if self.places.named(word, cwd, True)
                          for path in self.places.full(word, cwd))] if name not in _TREE else [cwd]
        for folder in folders[:20]:
            if root := self.any_named(args, folder, name in _TREE):
                return root
        return self.lands_in(operands, cwd) if name == "mv" else None

    def runs_shell(self, name: str, args: list[str], operands: list[str], fed: str | None,
                   cwd: str | None) -> str | None:
        if name in {"source", "."}:
            return None
        text = " ".join(args) if name == "eval" else next(
            (args[n + 1] for n, word in enumerate(args[:-1]) if gate._SHELL_COMMAND_FLAGS.match(word)), None)
        if text is None:
            if [word for word in operands if word != "-"]:
                return None                     # it runs a script
            text = fed
        if text is None:
            self.unsure = True
            return None
        self.unsure |= UNKNOWN in text
        return self.inside(text, cwd)

    def runs_code(self, name: str, args: list[str], operands: list[str], fed: str | None,
                  cwd: str | None) -> str | None:
        if name in {"perl", "ruby"} and any(re.match(r"-[a-z]*i", word) for word in args):
            return self.any_named(args, cwd)    # edits the files it is given
        code = [args[n + 1] for n, word in enumerate(args[:-1])
                if _CODE_FLAG.match(word) or (name == "php" and word == "-r")]
        if not code:
            if "-m" in args or [word for word in operands if word != "-"]:
                return None                     # it runs a script
            if fed is None:
                self.unsure = True
                return None
            code = [fed]
        for text in code:
            if not _CODE_WRITES.search(text) and not _SQL_WRITES.search(text):
                continue
            # It changes something. What it only opens for reading is not that.
            left = _CODE_READS.sub("", text)
            if found := mentioned(left, self.protected, text):
                return found[0]
            for value in _CODE_STRING.findall(left)[:2000]:
                if root := self.places.named(value, cwd):
                    return root
            self.unsure |= UNKNOWN in text or cwd is None or bool(_CODE_OUTSIDE.search(text))
        return None

    def lands_in(self, operands: list[str], cwd: str | None) -> str | None:
        """A copy or move into a folder writes a file with the source's name."""
        for source in operands[:-1]:
            base = os.path.basename(source.rstrip("/")) if not source.endswith(("/", "/.")) else "*"
            for folder in self.places.full(operands[-1], cwd):
                if root := self.places.match(os.path.join(folder, "*" if base in {"", "."} else base), False):
                    return root
        return None

    def copies(self, name: str, args: list[str], operands: list[str], cwd: str | None) -> str | None:
        for n, word in enumerate(args):
            if word in {"-t", "--target-directory"} and n + 1 < len(args):
                operands = [other for other in operands if other != args[n + 1]] + [args[n + 1]]
            elif word.startswith("--target-directory="):
                operands = [*operands, word.partition("=")[2]]
        if any(word.startswith("--remove-source") for word in args):
            return self.any_named(args, cwd)
        logs = [word for word in args if word.startswith("--log-file")]
        clears = any(word.startswith("--del") for word in args)
        return self.any_named([*operands[-1:], *logs], cwd, clears) or self.lands_in(operands, cwd)

    # One method for each program that reads or writes depending on its options.

    def _git(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        while args and args[0].startswith("-"):
            if args[0] in {"-C", "-c", "--git-dir", "--work-tree"} and len(args) > 1:
                if args[0] == "-C":
                    cwd = (self.places.full(args[1], cwd) or [None])[0]
                args = args[1:]
            elif args[0].startswith("-C"):
                cwd = (self.places.full(args[0][2:], cwd) or [None])[0]
            args = args[1:]
        if args and args[0] not in _GIT_READS and (root := self.any_named(["."], cwd)):
            return root                         # a repository inside a protected folder
        if not args or args[0] not in {"rm", "mv", "restore", "clean", "checkout", "init", "clone", "worktree"}:
            return None
        named = [word for word in args[1:] if not word.startswith("-")]
        if args[0] == "checkout":
            named = args[args.index("--") + 1:] if "--" in args else []
        return self.any_named(named or (["."] if args[0] == "clean" else []), cwd, True)

    def _find(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        first = next((n for n, word in enumerate(args) if word.startswith("-") and len(word) > 2), len(args))
        places = [word for word in args[:first] if not word.startswith("-")] or ["."]
        changes = "-delete" in args
        for n, word in enumerate(args[:-1]):
            if word in {"-exec", "-execdir", "-ok", "-okdir"}:
                changes |= gate._program_name(args[n + 1]).lower() not in _READERS
            elif word in {"-fprint", "-fprintf", "-fls"} and (root := self.any_named([args[n + 1]], cwd)):
                return root
        return self.any_named(places, cwd, True) if changes else None

    def _sed(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        if any(re.match(r"-[a-zA-Z]*i|--in-place", word) for word in args):
            return self.any_named(operands, cwd)
        scripts = [re.sub(r"^(?:-n?e|--expression=)", "", word) for word in args]
        return self.any_named([path for text in scripts for path in _SED_WRITES.findall(text)], cwd)

    def _awk(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        writes = [found for word in args for found in _AWK_WRITES.finditer(word)]
        self.unsure |= any(not found[1] for found in writes)
        return self.any_named([found[1] for found in writes if found[1]], cwd)

    def _sort(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        files = [args[n + 1] for n, word in enumerate(args[:-1]) if word in {"-o", "--output"}]
        return self.any_named(files + [word for word in args if re.match(r"-o.|--output=", word)], cwd)

    def _uniq(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        return self.any_named(operands[1:], cwd)

    def _patch(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        # The file after -i is only read. It changes files in the folder after -d.
        kept = [word for n, word in enumerate(args) if not n or args[n - 1] not in {"-i", "--input"}]
        into = [word for n, word in enumerate(args) if n and args[n - 1] in {"-d", "--directory"}]
        return self.any_named([*kept, *(into or ["."])], cwd)

    def _plutil(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        return None if {"-p", "-lint", "-extract"} & set(args) else self.any_named(args, cwd)

    def _dd(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        return self.any_named([word for word in args if not word.startswith("if=")], cwd)

    def _sqlite3(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        text = " ".join(args)
        if root := self.any_named(_SQL_OUTPUT.findall(text + " " + (fed or "")), cwd):
            return root
        if "-readonly" in args or "mode=ro" in text:
            return None
        files = [word for word in args if not re.search(r"\s", word) or self.places.named(word, cwd)]
        whole = text + "\n" + (fed or "")
        if ("-init" in args or (fed is None and len(operands) < 2) or _SQL_WRITES.search(whole)
                or _SQL_COMMANDS.search(whole)):
            return self.any_named(files, cwd)
        return None

    def _tar(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        mode = "".join(word.lstrip("-") for word in args[:1]) if args and not args[0].startswith("--") else ""
        if "--list" in args or "t" in mode:
            return None
        if "--remove-files" in args:
            return self.any_named(args, cwd)
        if "--create" in args or "c" in mode:
            archive = [args[n + 1] for n, word in enumerate(args[:-1])
                       if word == "--file" or (not n and "f" in mode) or re.fullmatch(r"-\w*f", word)]
            return self.any_named(archive[:1] + [word for word in args if word.startswith("--file=")], cwd)
        return self.unpacks(args, cwd)

    def _zip(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        moves = any(re.match(r"-[a-zA-Z]*m|--move", word) for word in args)
        return self.any_named(args if moves else operands[:1], cwd, moves)

    def _unzip(self, args: list[str], operands: list[str], fed: str | None, cwd: str | None) -> str | None:
        return None if {"-l", "-t", "-p", "-Z"} & set(args) else self.unpacks(args, cwd)

    def unpacks(self, args: list[str], cwd: str | None) -> str | None:
        """An archive may hold any name, so its folder is what counts."""
        into = [args[n + 1] for n, word in enumerate(args[:-1]) if word in {"-C", "-d", "--directory"}]
        into += [word for word in args if word.startswith("--directory=")]
        for folder in into or ["."]:
            if root := self.any_named([folder], cwd) or self.places.beside(folder, cwd):
                return root
        return None


def shell_hits(command: str, cwd: str, protected: tuple[str, ...]) -> list[tuple[str, str]]:
    """The protected file ``command`` names and does not plainly just read."""
    root = _Judge(command.replace("\0", ""), cwd, protected).verdict()
    return [(root, root)] if root else []


def edit_hits(paths: list[str], protected: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(path, root) for path in paths for root in protected
            if gate._under(path.replace("\0", ""), root)]


def as_written(path: str, cwd: str) -> str:
    """An edit tool's path as the tool may read it: ``~`` or a stray space first."""
    tail = path[len(cwd):].lstrip("/\\").strip() if path.startswith(cwd) else path.strip()
    return os.path.join(cwd, os.path.expanduser(tail))
