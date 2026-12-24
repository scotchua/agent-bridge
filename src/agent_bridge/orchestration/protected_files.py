"""The short list of files an assistant may not change, and the check for it.

This answers one question about a tool call: would it write one of the
protected files? Everything else is allowed. It never asks who owns the work.

It reads a shell command the way a person would: split it into its simple
commands, skip the ones that only read, and look at what the others write. A
target it cannot work out is refused only when the command also names a
protected file. Like any text check it can be evaded by an agent that means to.
It stops mistakes, not attacks.
"""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field

from . import gate

#: ``>/dev/null``, ``2>&1`` and their kin write nothing that lasts.
_NULL_SINK = re.compile(r"(?:\d*|&)>{1,2}\|?\s*/dev/(?:null|stderr|stdout|tty)(?=[\s;&|)]|$)|\d*>&(?:\d|-)")
_HEREDOC = re.compile(r"<<(?P<dash>-?)\s*(?P<quote>['\"]?)(?P<word>\w+)(?P=quote)(?P<rest>[^\n]*)\n"
                      r"(?P<body>.*?)(?:(?<=\n)|(?<=^))[ \t]*(?P=word)(?=\n|$)", re.S)
_SUBSTITUTION = re.compile(r"[$<>]\(([^()]*)\)|`([^`]*)`")
_VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_ASSIGNMENT = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.S)
_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!", "{", "}",
                       "done", "fi", "time", "esac"})
#: Programs that run the command that follows them.
_WRAPPERS = frozenset({"sudo", "doas", "env", "command", "exec", "nohup", "nice", "timeout",
                       "gtimeout", "caffeinate", "stdbuf", "xargs"})
_INTERPRETER = re.compile(r"^(?:python[\d.]*|node|deno|bun|ruby|perl|php|osascript)$")
_CODE_FLAG = re.compile(r"^(?:-[A-Za-z]*[ceE]|--eval|-p[ie]+)$")
#: Calls that change files, as they look in a line of program text. Reading is
#: far commoner, so each needs its call syntax, not just the word.
_CODE_WRITES = re.compile(
    r"open\s*\([^)]*,\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+]|\.open\s*\(\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+]|"
    r"(?<!stdout)(?<!stderr)\.write\w*\s*\(|\b(?:unlink|rmdir|rmtree|remove|removedirs|rename|renames|mkdir|"
    r"makedirs|touch|chmod|chown|lchown|truncate|symlink\w*|link|hardlink\w*|copy\w*|move|dump|system|popen|"
    r"run|call|check_call|check_output|exec\w*|spawn\w*|appendFile\w*|writeFile\w*|createWriteStream|"
    r"unlinkSync|rmSync|rm|renameSync|copyFileSync|mkdirSync)\s*\(|\bos\.replace\s*\(|\.replace\s*\([^,()]*\)|"
    r"\b(?:insert\s+(?:or\s+\w+\s+)?into|replace\s+into|delete\s+from|update\s+\w+\s+set|"
    r"(?:drop|alter|create)\s+(?:table|index|view|trigger)|vacuum)\b", re.I)
#: Reading a file yields its contents, not another name for it.
_CODE_READS = re.compile(r"\b(?:open|loads?|read\w*|readFile\w*|getsize|stat|exists|isfile|isdir|len|print)\s*\(")
_CODE_NAME = re.compile(r"^\s*(?:(?:const|let|var|my|for|with)\s+)?[$@]?([A-Za-z_]\w*)\s*(?:=(?!=)|in\b)\s*(.*)$", re.S)
_CODE_FUNCTION = re.compile(r"^([ \t]*)def\s+(\w+)\s*\(.*?(?=^\1\S|\Z)", re.S | re.M)
_CODE_PATH = re.compile(r"['\"]([\w.~][^'\"\s]*[./][^'\"\s]*)['\"]")
_CODE_ARGUMENTS = re.compile(r"\bargv\b|\bARGV\b")
_SQL_WRITES = re.compile(r"\b(?:insert|update|delete|drop|alter|create|replace|vacuum|attach)\b|\.(?:restore|import|clone)",
                         re.I)
_MAX_DEPTH = 6
_MAX_SEGMENTS = 2000


@dataclass
class _Scan:
    """What a command would write: paths it names, and whether some are unknown."""
    protected: tuple[str, ...]
    hits: list[tuple[str, str]] = field(default_factory=list)
    unknown: bool = False
    segments: int = 0
    variables: dict[str, list[str]] = field(default_factory=dict)

    def target(self, path: str, tree: bool = False) -> None:
        self.hits.extend((path, root) for root in self.protected
                         if gate._reaches(path, root, through_ancestors=tree))


def _names_protected(text: str, protected: tuple[str, ...], cwd: str) -> list[tuple[str, str]]:
    """Protected files named literally anywhere in ``text``."""
    home = os.path.expanduser("~")
    spelled = text.replace("${HOME}", home).replace("$HOME", home).replace("~/", home + "/")
    found = [(path, root) for path in gate._command_paths(spelled, cwd) for root in protected
             if gate._under(path, root)]
    # A path inside program text has no shell word of its own.
    return found or [(root, root) for root in protected if root in spelled]


def _expand(word: str, variables: dict[str, list[str]]) -> tuple[list[str], bool]:
    """Every literal value ``word`` may have, and whether any part is unknown."""
    values = [word.replace("${HOME}", os.path.expanduser("~")).replace("$HOME", os.path.expanduser("~"))]
    for _ in range(4):
        following: list[str] = []
        changed = False
        for value in values:
            match = next((m for m in _VARIABLE.finditer(value) if (m[1] or m[2]) in variables), None)
            if match is None:
                following.append(value)
                continue
            changed = True
            following.extend(value[:match.start()] + known + value[match.end():]
                             for known in variables[match[1] or match[2]])
        values = following[:64]
        if not changed:
            break
    return values, any("$" in value or "`" in value for value in values)


def _code_writes(scan: _Scan, code: str, cwd: str, arguments: list[str]) -> None:
    """Record protected files that program text both names and changes.

    Read line by line: a line counts when it makes a changing call and names a
    protected file, directly or through a variable that holds its path.
    """
    if not _CODE_WRITES.search(code):
        return
    home = os.path.expanduser("~")
    code = code.replace("~/", home + "/")
    names: dict[str, str] = {}
    # A relative path can only reach a protected file from in or above it.
    near = any(gate._under(cwd, root) or gate._under(root, cwd) for root in scan.protected)
    given = [root for path in arguments for root in scan.protected if gate._under(path, root)]
    writers = [match[2] for match in _CODE_FUNCTION.finditer(code) if _CODE_WRITES.search(match[0])]
    writer = re.compile(r"\b(?:" + "|".join(map(re.escape, writers)) + r")\s*\(") if writers else None

    def named(text: str) -> str | None:
        for root in scan.protected:
            if root in text or (root.startswith(home + "/") and root[len(home) + 1:] in text):
                return root
        for word in _CODE_PATH.findall(text) if near else ():
            for root in scan.protected:
                if gate._under(os.path.join(cwd, word), root):
                    return root
        if given and _CODE_ARGUMENTS.search(text):
            return given[0]
        return next((root for name, root in names.items()
                     if re.search(rf"(?<![\w.]){re.escape(name)}\b", text)), None)

    lines = [line for line in re.split(r"[\n;]", code) if line.strip()]
    for line in lines * 2:                      # twice, so order does not matter
        assigned = _CODE_NAME.match(line)
        if assigned and "mode=ro" not in line and not _CODE_READS.search(assigned[2]):
            if root := named(assigned[2]):
                names[assigned[1]] = root
    for line in lines:
        if _CODE_WRITES.search(line) or (writer and writer.search(line)):
            if root := named(line):
                scan.hits.append((root, root))


def _reads_only(name: str, words: list[str]) -> bool | None:
    """True or False where the older write test is wrong or silent, else None."""
    args = words[1:]
    if name == "sort":
        return not any(a.startswith(("-o", "--output")) for a in args)
    if name == "uniq":
        return len([a for a in args if not a.startswith("-")]) < 2
    if name in {"sed", "gsed"}:
        return not (any(re.match(r"-[a-zA-Z]*i|--in-place", a) for a in args)
                    or any(re.search(r"(?:^|[/;\s\d}])w\s*\S", a) for a in args if not a.startswith("-")))
    if name == "sqlite3":
        return not any(_SQL_WRITES.search(a) for a in args)
    if name in {"awk", "gawk"}:
        return not any(re.search(r"\bprintf?\b[^;}]*>>?\s*[\"$\w(]|\bsystem\s*\(|\binplace\b", a) for a in args)
    if name == "find":
        return not any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"}
                       for a in args)
    return None


def _known_target(name: str, words: list[str]) -> str | None:
    """The one path written by a program that otherwise reads its operands."""
    args = words[1:]
    if name == "rsync" and not any(a.startswith(("--remove-source", "--log-file")) for a in args):
        operands = [a for a in args if not a.startswith("-")]
        return operands[-1] if len(operands) > 1 else None
    if name in {"tar", "bsdtar"} and args and re.match(r"^-?[a-zA-Z]*c[a-zA-Z]*$", args[0]) \
            and "--remove-files" not in args:
        # Creating an archive writes the archive and reads the rest.
        if args[0].endswith("f") and len(args) > 1:
            return args[1]
        if args[0].lstrip("-").find("f") < 0 and "-f" in args[:-1]:
            return args[args.index("-f") + 1]
    return None


def _judge_segment(scan: _Scan, words: list[str], redirects: list[tuple[str, str]],
                   cwd: str | None, body: str | None, depth: int) -> str | None:
    """Record what one simple command writes. Returns the directory after it."""
    here = cwd or os.path.sep
    for operator, target in redirects:
        if operator.startswith("<") and operator != "<>":
            continue
        values, unknown = _expand(target, scan.variables)
        scan.unknown |= unknown or (cwd is None and not os.path.isabs(os.path.expanduser(values[0])))
        for value in values:
            for path in gate._command_paths(shlex.quote(value), here):
                scan.target(path)
    while words:
        assigned = _ASSIGNMENT.match(words[0])
        if words[0] in _KEYWORDS:
            words = words[1:]
        elif assigned:
            values, _ = _expand(assigned[2], scan.variables)
            scan.variables[assigned[1]] = [os.path.expanduser(value) for value in values]
            words = words[1:]
        else:
            break
    if not words:
        return cwd
    if words[0] == "for" and len(words) > 3 and words[2] == "in":
        scan.variables[words[1]] = [os.path.expanduser(v) for w in words[3:] for v in _expand(w, scan.variables)[0]]
        return cwd
    name = gate._program_name(words[0]).lower()
    if name in {"export", "local", "declare", "readonly"}:
        for word in words[1:]:
            if assigned := _ASSIGNMENT.match(word):
                scan.variables[assigned[1]] = _expand(assigned[2], scan.variables)[0]
        return cwd
    piped = False
    while name in _WRAPPERS and len(words) > 1:
        piped |= name == "xargs"
        rest = words[1:]
        while rest and (rest[0].startswith("-") or _ASSIGNMENT.match(rest[0])
                        or (name in {"timeout", "gtimeout", "nice"} and re.match(r"^\d", rest[0]))):
            rest = rest[1:]
        words = rest
        if not words:
            return cwd
        name = gate._program_name(words[0]).lower()
    expanded = []
    unknown = piped
    for word in words:
        values, unresolved = _expand(word, scan.variables)
        unknown |= unresolved
        expanded.extend(values)
    if name in {"cd", "pushd"}:
        operands = [word for word in expanded[1:] if word not in {"--", "-P", "-L"}]
        return gate._literal_directory(operands[0], cwd) if len(operands) == 1 and not unknown else None
    if name in gate._SHELLS or name == "eval":
        text = (" ".join(expanded[1:]) if name == "eval" else
                next((expanded[i + 1] for i, word in enumerate(expanded[:-1])
                      if i and gate._SHELL_COMMAND_FLAGS.match(word)), body))
        if text is not None:
            _scan_text(scan, text, here, depth + 1)
        return cwd
    if _INTERPRETER.match(name):
        code = [expanded[i + 1] for i, word in enumerate(expanded[:-1]) if i and _CODE_FLAG.match(word)]
        if body is not None:
            code.append(body)
        arguments = gate._command_paths(shlex.join([w for w in expanded[1:] if w not in code]), here)
        for text in code:
            _code_writes(scan, text, here, arguments)
        if any(re.match(r"-[a-z]*i", word) for word in expanded[1:]) and name in {"perl", "ruby"}:
            # Edits the files it is given, in place.
            for path in gate._command_paths(shlex.join(expanded[1:]), here):
                scan.target(path)
        if code:
            return cwd
    if name == "apply_patch":
        for path in gate.patch_paths(body or " ".join(expanded)):
            scan.target(path if os.path.isabs(path) else os.path.join(here, path))
        return cwd
    reads_only = _reads_only(name, expanded)
    if reads_only is None:
        reads_only = not gate._simple_shell_writes(expanded)
    if reads_only:
        return cwd
    scan.unknown |= unknown or cwd is None
    command = shlex.join(expanded)
    if (written := _known_target(name, expanded)) is not None:
        for path in gate._command_paths(shlex.quote(written), here):
            scan.target(path, name == "rsync")
        return cwd
    targets = None if name in {"find", "sort", "sed", "uniq"} else gate._shell_write_targets(command, here)
    if targets is None:
        # The program writes, but which operand it writes is unclear.
        tree = bool(gate._TREE_VERBS.search(command))
        targets = [(path, tree) for path in gate._command_paths(command, here)]
    for path, tree in targets:
        scan.target(path, tree)
    return cwd


def _scan_text(scan: _Scan, text: str, cwd: str, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        scan.unknown = True
        return
    bodies: list[str] = []

    def keep_body(match: re.Match) -> str:
        body = match["body"]
        if not match["quote"]:
            # An unquoted body runs its own substitutions.
            for inner in _SUBSTITUTION.finditer(match["body"]):
                _scan_text(scan, inner[1] or inner[2] or "", cwd, depth + 1)
            for name, value in re.findall(r"(?m)(?:^|[;&]\s*)([A-Za-z_]\w*)=([^\s;&$`]+)", text[:match.start()]):
                # The shell fills in its variables before the program reads this.
                body = re.sub(rf"\$(?:{name}\b|\{{{name}\}})", lambda _: value.strip("'\""), body)
        bodies.append(body)
        return f" <<< {len(bodies) - 1} {match['rest']}"

    text = _HEREDOC.sub(keep_body, text.replace("\\\n", " "))
    for _ in range(_MAX_DEPTH):
        inner = [match[1] or match[2] or "" for match in _SUBSTITUTION.finditer(text)]
        if not inner:
            break
        for command in inner:
            _scan_text(scan, command, cwd, depth + 1)
        text = _SUBSTITUTION.sub("$_", text)
    text = _NULL_SINK.sub(" ", text)
    words: list[str] = []
    redirects: list[tuple[str, str]] = []
    pending = ""
    body: str | None = None
    current: str | None = os.path.realpath(cwd)

    def finish() -> None:
        nonlocal words, redirects, pending, body, current
        if words or redirects:
            scan.segments += 1
            if scan.segments > _MAX_SEGMENTS:
                scan.unknown = True
            else:
                current = _judge_segment(scan, words, redirects, current, body, depth)
        words, redirects, pending, body = [], [], "", None

    end = 0
    comment = False
    for match in gate._SHELL_TOKEN.finditer(text):
        gap = text[end:match.start()]
        end = match.end()
        raw = match.group()
        if gap.strip():
            # An unbalanced quote. What follows cannot be read as commands.
            scan.unknown = True
        if raw == "\n":
            comment = False
            finish()
        elif comment:
            continue
        elif raw.startswith("#") and (gap or not words):
            comment = True
        elif re.fullmatch(r"[;&|<>()]+", raw):
            if raw == "<<<":
                pending = "<<<"
            elif "<" in raw or ">" in raw:
                if words and words[-1].isdigit() and not gap:
                    words.pop()
                pending = raw.strip("();|&") or raw
            else:
                finish()
        else:
            decoded = gate._shell_words(raw)
            if len(decoded) != 1:
                scan.unknown = True
                continue
            if pending == "<<<":
                body = bodies[int(decoded[0])] if decoded[0].isdigit() and int(decoded[0]) < len(bodies) else decoded[0]
            elif pending:
                redirects.append((pending, decoded[0]))
            else:
                words.append(decoded[0])
            pending = ""
    if text[end:].strip():
        scan.unknown = True
    finish()


def shell_hits(command: str, cwd: str, protected: tuple[str, ...]) -> list[tuple[str, str]]:
    """``(path, protected file)`` for each protected file ``command`` would write."""
    scan = _Scan(protected)
    _scan_text(scan, command, cwd)
    if not scan.hits and scan.unknown:
        # Something is written that cannot be worked out. Refuse only if a
        # protected file is named in the same command.
        return _names_protected(command, protected, cwd)
    return scan.hits


def edit_hits(paths: list[str], protected: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(path, root) for path in paths for root in protected if gate._under(path, root)]
