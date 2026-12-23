"""Receipt-backed, command-limited landing of completed execution patches."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

MAX_PATCH_BYTES = 64 * 1024 * 1024
_DIGEST_CACHE: OrderedDict[tuple[int, ...], str] = OrderedDict()
_DIGEST_LOCK = threading.Lock()


def _digest_key(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _patch_digest(path: str) -> str | None:
    """Hash a bounded regular file without following a link or waiting on a pipe."""
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_PATCH_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not os.path.samestat(before, info) or info.st_size > MAX_PATCH_BYTES:
                return None
            key = _digest_key(info)
            with _DIGEST_LOCK:
                if key in _DIGEST_CACHE:
                    _DIGEST_CACHE.move_to_end(key)
                    return _DIGEST_CACHE[key]
            digest = hashlib.sha256()
            remaining = info.st_size
            while remaining:
                chunk = handle.read(min(remaining, 65536))
                if not chunk:
                    return None
                remaining -= len(chunk)
                digest.update(chunk)
            if handle.read(1) or key != _digest_key(os.fstat(handle.fileno())):
                return None
            result = digest.hexdigest()
            with _DIGEST_LOCK:
                _DIGEST_CACHE[key] = result
                if len(_DIGEST_CACHE) > 64:
                    _DIGEST_CACHE.popitem(last=False)
            return result
    except (OSError, ValueError):
        return None


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("record is not an object")
    return value


def _passing(rows: Any) -> bool:
    return isinstance(rows, list) and all(
        isinstance(row, dict) and type(row.get("returncode")) is int
        and row["returncode"] == 0 for row in rows)


def _captured_patch(directory: Path, outcome: dict[str, Any]) -> tuple[Path, str]:
    with (directory / "harness.stdout").open("rb") as handle:
        capture = handle.read(MAX_PATCH_BYTES + 1)
    if (len(capture) > MAX_PATCH_BYTES
            or hashlib.sha256(capture).hexdigest() != outcome.get("stdout_sha256")):
        raise ValueError("invalid harness capture")
    harness = json.loads(capture.rstrip().split(b"\n")[-1])
    patch = Path(harness["patch"])
    digest = harness["patch_sha256"]
    if (harness.get("ok") is not True or harness.get("status") != "complete"
            or not _passing(harness.get("verification")) or patch.is_symlink()
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError("invalid patch evidence")
    return patch.resolve(), digest


def _job_directory(job: str, patch: str) -> Path | None:
    return next((p for p in Path(patch).parents
                 if p.name == job and p.parent.name == "execution-queue"), None)


def patch_hash(job: str, patch: str) -> str | None:
    """Bind a landing operand or a refusal message to the captured digest."""
    directory = _job_directory(job, patch)
    if directory is None:
        return None
    try:
        receipt = _json(directory / "receipt.json")
        recorded, digest = _captured_patch(directory, receipt["harness"])
        if receipt["job_id"] == job and recorded == Path(patch).resolve():
            return digest
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        pass
    return None


def _timestamp(*values: Any) -> int | float | None:
    for value in values:
        if type(value) is int or (type(value) is float and math.isfinite(value)):
            return value
    return None


def newest_terminal(state_root: str, repo: str, route: dict[str, Any],
                    client: str) -> tuple[Path, dict[str, Any]] | None:
    """Order matching terminal or damaged receipts before checking patch evidence."""
    from .execution_queue import TERMINAL

    owner = route.get("owner_route")
    if owner not in {"claude", "codex", "gemini"} or client == owner:
        return None
    root = Path(state_root).resolve() / "execution-queue"
    try:
        directories = list(root.iterdir())
    except OSError:
        return None
    newest = None
    damaged = []
    for directory in directories:
        try:
            directory.resolve().relative_to(root)
            request = _json(directory / "request.json")
            if (request.get("job_id") != directory.name
                    or request.get("caller") != client or request.get("provider") != owner
                    or any(request.get(key) != route.get(key) for key in ("item_id", "stage"))
                    or os.path.realpath(request["repo"]) != os.path.realpath(repo)):
                continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            continue

        path = directory / "receipt.json"
        try:
            receipt = _json(path) if stat.S_ISREG(path.lstat().st_mode) else {}
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            receipt = {}

        state = receipt.get("state")
        matches = receipt.get("job_id") == directory.name
        if matches and state in ("queued", "running", "cancelled"):
            continue
        timestamp = _timestamp(receipt.get("finished_at"), receipt.get("submitted_at"))
        submitted = _timestamp(request.get("submitted_at"))
        if not matches or not isinstance(state, str) or state not in TERMINAL or timestamp is None:
            damaged.append((directory, submitted))
            continue
        key = (timestamp, directory.name)
        if newest is None or key > newest[0]:
            newest = key, directory, receipt, submitted

    candidate_submitted = newest[3] if newest is not None else None
    blockers = [(directory, submitted) for directory, submitted in damaged
                if candidate_submitted is None or submitted is None
                or submitted > candidate_submitted]
    if blockers:
        directory, _ = max(blockers, key=lambda item: (
            item[1] if item[1] is not None else math.inf, item[0].name))
        return directory, {"state": "invalid"}
    return (newest[1], newest[2]) if newest is not None else None


def completed_jobs(state_root: str, repo: str, route: dict[str, Any],
                   client: str, *, verify_patch: bool = True) -> list[tuple[str, str]]:
    return completed_patches(newest_terminal(state_root, repo, route, client),
                             verify_patch=verify_patch)


def completed_patches(newest: tuple[Path, dict[str, Any]] | None, *,
                      verify_patch: bool = True) -> list[tuple[str, str]]:
    """A damaged completion must never reinstate an older patch for the same stage."""
    if newest is None or newest[1]["state"] != "complete":
        return []
    directory, receipt = newest
    try:
        outcome = receipt["harness"]
        if (outcome.get("harness_ok") is not True or type(outcome.get("returncode")) is not int
                or outcome["returncode"] != 0
                or not _passing(outcome.get("verification"))):
            return []
        patch, expected = _captured_patch(directory, outcome)
        patch.relative_to((directory / "harness").resolve())
        patch.relative_to(directory.resolve())
        patch.relative_to(directory.parent.resolve())
        if patch.name != "changes.patch":
            return []
        if verify_patch and _patch_digest(str(patch)) != expected:
            return []
        return [(directory.name, str(patch))]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return []


def _remote_refs(repo: str) -> Path:
    admin = Path(repo) / ".git"
    if admin.is_file():
        marker = admin.read_text(encoding="utf-8").strip()
        if not marker.startswith("gitdir: "):
            raise ValueError("invalid gitdir")
        admin = Path(repo) / marker[8:]
    common = admin / "commondir"
    if common.is_file():
        admin = admin / common.read_text(encoding="utf-8").strip()
    return admin / "refs" / "remotes"


def _remote_default(repo: str, remote: str) -> str | None:
    """Read the local symbolic remote HEAD, including shared worktree refs."""
    try:
        head = (_remote_refs(repo) / remote / "HEAD").read_text(encoding="utf-8").strip()
        prefix = f"ref: refs/remotes/{remote}/"
        return head[len(prefix):] if head.startswith(prefix) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_SYSTEM=os.devnull, GIT_OPTIONAL_LOCKS="0")
    return env


def _matches_patch(repo: str, patches: set[str], branch: str | None = None) -> bool:
    """Compare the entire index (commit) or branch delta (push) to a patch.

    Apply to a private index/object store, never the caller's worktree/index.
    A push must name the checked-out single-parent commit. This also prevents
    a valid patch from authorizing an unrelated local branch.
    """
    env = _git_env()

    def git(*args: str, environment: dict[str, str] = env) -> bytes:
        return subprocess.run(["git", "-C", repo, *args], env=environment,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True, timeout=10, shell=False).stdout.strip()

    try:
        head = git("rev-parse", "--verify", "HEAD").decode("ascii")
        baseline = head
        if branch is not None:
            if git("symbolic-ref", "--quiet", "HEAD") != f"refs/heads/{branch}".encode():
                return False
            parents = git("rev-list", "--parents", "-n", "1", head).split()
            if len(parents) != 2:
                return False
            baseline = parents[1].decode("ascii")
            actual = git("rev-parse", f"{head}^{{tree}}")
        objects = git("rev-parse", "--git-path", "objects").decode()
        index = git("rev-parse", "--git-path", "index").decode()
        with tempfile.TemporaryDirectory(prefix="bridge-landing-") as temporary:
            root = Path(temporary)
            (root / "objects").mkdir()
            private = dict(env, GIT_INDEX_FILE=str(root / "index"),
                           GIT_OBJECT_DIRECTORY=str(root / "objects"),
                           GIT_ALTERNATE_OBJECT_DIRECTORIES=os.path.realpath(os.path.join(repo, objects)))
            if branch is None:
                shutil.copyfile(os.path.join(repo, index), root / "index")
                actual = git("write-tree", environment=private)
            for patch in patches:
                git("read-tree", baseline, environment=private)
                try:
                    git("apply", "--cached", "--", patch, environment=private)
                except subprocess.CalledProcessError:
                    continue
                expected = git("write-tree", environment=private)
                if expected == actual and expected != git("rev-parse", f"{baseline}^{{tree}}"):
                    return True
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        pass
    return False


def _excluded_branch(repo: str, branch: str, *, timeout: float = 10) -> bool:
    """Allow an exact local name, but never a differently cased alias."""
    folded = branch.casefold()
    if folded in {"main", "master"}:
        return True
    try:
        result = subprocess.run(
            ["git", "-C", repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/"],
            env=_git_env(), capture_output=True, check=True, timeout=timeout, shell=False)
        return any(name != branch and name.casefold() == folded
                   for name in result.stdout.decode().split("\n"))
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return True


def _inside_git_dir(path: str) -> bool:
    """Bare and separate Git directories need not be named .git."""
    target = Path(path)
    for directory in (target, *target.parents):
        if directory.name.casefold() == ".git":
            return True
        if (directory / "HEAD").is_file() and (
                (directory / "commondir").is_file()
                or ((directory / "objects").is_dir() and (directory / "refs").is_dir())):
            return True
    return False


def _worktree_target(base: str, operands: list[str], protected: tuple[str, ...]) -> str | None:
    """Recognize only worktree add [-b branch] path [start-point]."""
    from . import gate

    if operands[:1] != ["add"]:
        return None
    args = operands[1:]
    branch = None
    if args[:1] == ["-b"] and len(args) >= 3:
        branch, *args = args[1:]
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch)
                or branch.startswith("refs") or branch == "HEAD"):
            return None
    if len(args) not in (1, 2) or any(not arg or arg.startswith("-") for arg in args):
        return None
    if "~" in args[0] or any(arg.startswith("~") or gate._shell_target_expands(arg) for arg in args):
        return None
    target = os.path.realpath(os.path.join(base, args[0]))
    if (_inside_git_dir(target) or any(part.casefold() == ".git" for part in Path(args[0]).parts)
            or any(gate._reaches(target, root, through_ancestors=True) for root in protected)):
        return None
    # Without -b Git can check out an existing branch or infer one from the path.
    if branch is None:
        branch = args[1] if len(args) == 2 else os.path.basename(args[0].rstrip("/"))
        branch = branch.removeprefix("refs/heads/")
    if _excluded_branch(base, branch):
        return None
    try:
        if os.path.exists(target) and (not os.path.isdir(target) or os.listdir(target)):
            return None
        if any(branch.casefold() == (_remote_default(base, head.parent.name) or "").casefold()
               for head in _remote_refs(base).glob("*/HEAD")):
            return None
    except (OSError, ValueError):
        return None
    return target


def permits(command: str, cwd: str, repo: str, jobs: list[tuple[str, str]], *,
            protected: tuple[str, ...] = ()) -> bool:
    # Reuse the gate's literal parser, but permit only && sequencing and no
    # redirects, wrappers, config overrides, aliases or unknown Git options.
    from . import gate

    separators: list[str] = []
    commands = gate._shell_commands(command, separators=separators)
    if (commands is None or any(separator != "&&" for separator in separators)
            or any(token.group() in {">&", "<&"} for token in gate._SHELL_TOKEN.finditer(command))):
        return False
    current = os.path.realpath(cwd)
    repo = os.path.realpath(repo)
    planned: set[str] = set()
    if len(jobs) != 1:
        return False
    job, patch = jobs[0]
    directory = _job_directory(job, patch)
    if directory is not None:
        protected = (*protected, str(directory.parent.parent))
    if any(gate._under(current, root) for root in protected):
        return False
    patch = os.path.realpath(patch)
    patches = {patch}
    writes = 0
    for words, redirects in commands:
        if redirects or not words:
            return False
        if words[0] == "cd" and len(words) == 2 and not words[1].startswith("-"):
            if "~" in words[1] or gate._shell_target_expands(words[1]):
                return False
            current = os.path.realpath(os.path.join(current, words[1]))
            if any(gate._under(current, root) for root in protected):
                return False
            continue
        if words[0] != "git":
            return False
        args = words[1:]
        base = current
        while args[:1] == ["-C"] and len(args) >= 3:
            if "~" in args[1] or gate._shell_target_expands(args[1]):
                return False
            base = os.path.realpath(os.path.join(base, args[1]))
            if any(gate._under(base, root) for root in protected):
                return False
            args = args[2:]
        if not args:
            return False
        verb, *operands = args
        # A preceding successful add in this && chain creates exactly this
        # checkout. Subsequent calls must verify Git's registration on disk.
        if base != repo and (verb not in {"apply", "add", "commit", "push"}
                             or (base not in planned and not gate._linked_worktree_of(base, repo))):
            return False
        if verb != "apply" and any(gate._under(os.path.join(base, arg), root)
                                   for arg in operands if not arg.startswith("-")
                                   for root in protected):
            return False
        if verb == "worktree":
            target = _worktree_target(base, operands, protected)
            if target is None:
                return False
            planned.add(target)
        elif verb == "apply":
            if operands[:1] == ["--check"]:
                operands = operands[1:]
            if operands[:1] == ["--"]:
                operands = operands[1:]
            if (len(operands) != 1 or operands[0].startswith(("-", "~"))
                    or gate._shell_target_expands(operands[0])):
                return False
            operand = os.path.join(base, operands[0])
            resolved = os.path.realpath(operand)
            if resolved != patch and any(gate._under(resolved, root) for root in protected):
                return False
            digest = _patch_digest(operand)
            if digest is None or digest != patch_hash(job, patch):
                return False
        elif verb in {"checkout", "switch"}:
            if (len(operands) not in {2, 3} or operands[0] not in {"-b", "-c", "--create"}
                    or (verb == "checkout" and operands[0] != "-b")
                    or any(arg.startswith("-") for arg in operands[1:])):
                return False
        elif verb == "add":
            if not operands or any(arg.startswith("-") and arg not in {"--", "-A", "--all"} for arg in operands):
                return False
        elif verb == "commit":
            # The former two-argument -m-only grammar rejected the advertised
            # quiet/file-message landing. Bind every accepted form to the index.
            if operands[:1] in (["-q"], ["--quiet"]):
                operands = operands[1:]
            if (len(operands) != 2 or operands[0] not in {"-m", "--message", "-F", "--file"}
                    or writes or not _matches_patch(base, patches)):
                return False
        elif verb == "push":
            if operands[:1] in (["-u"], ["--set-upstream"]):
                operands = operands[1:]
            if len(operands) != 2:
                return False
            remote, branch = operands
            # A literal filesystem/URL destination could write another repo
            # (including protected state). Landing uses configured remotes.
            if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", remote) is None:
                return False
            if (re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch) is None
                    or branch.startswith("refs") or branch == "HEAD"
                    or branch.casefold() == (_remote_default(base, remote) or "").casefold()
                    or _excluded_branch(base, branch)):
                return False
            if writes or not _matches_patch(base, patches, branch):
                return False
        else:
            return False
        writes += 1
    return writes > 0


#: All Git lookups for one command share this, so a slow Git falls back to the
#: normal rule while the gate still has time to judge.
OWN_COMMIT_LOOKUP_SECONDS = 1.0


#: Git settings in the environment that change neither what a commit holds nor where it goes.
_HARMLESS_GIT_SETTINGS = ("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER",
                          "GIT_ASKPASS", "GIT_SSH", "GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS", "GIT_MERGE_AUTOEDIT")


def _redirected() -> bool:
    """Whether the environment holds a Git setting that a commit would run with and that could change it."""
    return any(key.upper().startswith("GIT_") and not key.upper().startswith(_HARMLESS_GIT_SETTINGS)
               for key in os.environ)


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("git", 0)
    return left


def _remotes_with_a_default(remotes: Path, deadline: float) -> Iterable[str]:
    """Every remote that records a default branch. Any error is raised, so none is missed unnoticed.

    os.walk and Path.rglob hide some errors. A link that leads back to itself
    ends in one, or at the deadline.
    """
    folders = [remotes]
    while folders:
        _left(deadline)
        folder = folders.pop()
        try:
            entries = os.scandir(folder)
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                if entry.is_dir():
                    folders.append(folder / entry.name)
                elif entry.name == "HEAD":
                    yield folder.relative_to(remotes).as_posix()


def _own_branch(worktree: str, deadline: float) -> bool:
    """A linked worktree on a local branch of its own, with no merge or rebase under way."""
    head = subprocess.run(["git", "-C", worktree, "symbolic-ref", "--quiet", "HEAD"], env=_git_env(),
                          capture_output=True, check=True, timeout=_left(deadline),
                          shell=False).stdout.decode().strip()
    if not head.startswith("refs/heads/"):
        return False
    branch = head.removeprefix("refs/heads/")
    if _excluded_branch(worktree, branch, timeout=_left(deadline)):
        return False
    if any(branch.casefold() == (_remote_default(worktree, remote) or branch).casefold()
           for remote in _remotes_with_a_default(_remote_refs(worktree), deadline)):
        return False
    marker = (Path(worktree) / ".git").read_text(encoding="utf-8").strip()
    admin = Path(worktree) / marker.removeprefix("gitdir: ")
    return not any(os.path.lexists(admin / name) for name in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"))


def _git_as_user(worktree: str, deadline: float, *args: str) -> str:
    """Ask Git with the user's own settings, because the commit will use them."""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    return subprocess.run(["git", "-C", worktree, "-c", "core.fsmonitor=false", *args],
                          env=dict(env, GIT_OPTIONAL_LOCKS="0"), capture_output=True, check=True,
                          timeout=_left(deadline), shell=False).stdout.decode("utf-8", "surrogateescape")


def _only_files(worktree: str, deadline: float, named: set[str]) -> bool:
    """Whether each name is one file to Git: tracked as a file, or new.

    A name can also stand for a tracked folder that was removed or replaced,
    where adding it stages every file that was in it, or for a removed link to
    another repository.
    """
    paths = {Path(entry).relative_to(worktree).as_posix(): os.path.lexists(entry) for entry in named}
    listed = _git_as_user(worktree, deadline, "ls-files", "--stage", "-z", "--",
                          *(f":(top,literal){path}" for path in paths))
    tracked = set()
    for record in listed.split("\0")[:-1]:
        details, path = record.split("\t", 1)
        if details.startswith("160000 ") or path not in paths or any(
                parent.as_posix() in paths for parent in PurePosixPath(path).parents):
            return False
        tracked.add(path)
    return all(exists or path in tracked for path, exists in paths.items())


def _hooks_outside(worktree: str, deadline: float) -> bool:
    """Git runs hooks on commit, so they must not be files this session can edit."""
    found = _git_as_user(worktree, deadline, "rev-parse", "--git-path", "hooks")
    path = found.removesuffix("\n").removesuffix("\r")
    if not path or "\n" in path:
        return False
    hooks = os.path.realpath(os.path.join(worktree, os.path.expanduser(path)))
    from . import gate
    if gate._under(hooks, worktree):
        return False
    try:
        with os.scandir(hooks) as entries:
            return not any(gate._under(os.path.realpath(entry.path), worktree) for entry in entries)
    except (FileNotFoundError, NotADirectoryError):
        return True  # no hooks to run


def own_worktree_commit(command: str, cwd: str, *, assigned: Callable[[str], bool],
                        protected: tuple[str, ...] = ()) -> str | None:
    """The linked worktree whose own assignment covers this whole command, or None.

    Only literal ``cd``, ``git add`` of named files, ``git commit`` and ``git
    status`` joined by ``&&``, all in one linked worktree, on its own branch.
    Adding a folder can sweep in another repository inside it. The caller then
    judges that worktree alone. None on any doubt, which keeps the normal rule
    that also charges the main repository.
    """
    from . import gate

    if "git" not in command or not ("commit" in command or "add" in command):
        return None
    if _redirected():
        return None
    separators: list[str] = []
    parsed = gate._shell_commands(command.strip(), separators=separators, preserve_quotes=True)
    if (parsed is None or any(separator != "&&" for separator in separators)
            or any(token.group() in {">&", "<&"} for token in gate._SHELL_TOKEN.finditer(command))):
        return None

    def literal(raw: str) -> bool:
        return (not raw.startswith(("~", "=")) and "\\\n" not in raw
                and not gate._shell_target_expands(raw))

    def inside(base: str, path: str) -> bool:
        """One existing or removed file in the worktree, not Git's own files or a nested repository's."""
        if not path or path.startswith((":", "~")) or any(char in path for char in "*?[\\"):
            return False
        if any(part.casefold() == ".git" for part in Path(path).parts):
            return False
        lexical = os.path.normpath(os.path.join(base, path))
        entry = os.path.join(os.path.realpath(os.path.dirname(lexical)), os.path.basename(lexical))
        # The link itself is added, never what it points to.
        if os.path.isdir(entry) and not os.path.islink(entry):
            return False
        folder = os.path.dirname(entry)
        named.add(entry)
        return (gate._all_enclosing_repos(folder)[:1] == [worktree] and not _inside_git_dir(folder)
                and not any(gate._under(entry, root) for root in protected))

    current = os.path.realpath(cwd)
    worktree: str | None = None
    named: set[str] = set()
    writes = 0
    try:
        for raw_words, redirects in parsed:
            if redirects or not raw_words or not all(literal(raw) for raw in raw_words):
                return None
            words = [gate._shell_words(raw)[0] for raw in raw_words]
            if words[0] == "cd":
                # A shell takes ".." from the name it came by, not from where a link led.
                if (len(words) != 2 or words[1].startswith(("-", "~")) or not words[1]
                        or os.pardir in Path(words[1]).parts or os.environ.get("CDPATH")):
                    return None
                current = os.path.realpath(os.path.join(current, words[1]))
                continue
            if words[0] != "git":
                return None
            args, base = words[1:], current
            while args[:1] == ["-C"] and len(args) >= 3:
                if not args[1] or args[1].startswith("~"):
                    return None
                base = os.path.realpath(os.path.join(base, args[1]))
                args = args[2:]
            root = (gate._all_enclosing_repos(base) or [None])[0]
            if root is None or worktree not in (None, root) or not os.path.isdir(base):
                return None
            if worktree is None:
                if gate._worktree_shared_owner(root) is None or not assigned(root):
                    return None
                worktree = root
            if _inside_git_dir(base) or any(gate._under(base, held) for held in protected):
                return None
            verb, operands = args[0] if args else "", args[1:]
            if verb == "status":
                if any(arg not in {"-s", "--short", "-b", "--branch", "-sb", "--porcelain"} for arg in operands):
                    return None
                continue
            if verb == "add":
                options, paths = True, []
                for arg in operands:
                    if options and arg == "--":
                        options = False
                    elif options and arg.startswith("-"):
                        return None
                    else:
                        paths.append(arg)
                if not paths or not all(inside(base, path) for path in paths):
                    return None
            elif verb == "commit":
                messages = 0
                while operands:
                    option, *operands = operands
                    if option in {"--quiet", "--signoff"} or re.fullmatch(r"-[qs]+", option):
                        continue
                    takes_file = option in {"-F", "--file"} or re.fullmatch(r"-[qs]+F", option)
                    if not (takes_file or option in {"-m", "--message"} or re.fullmatch(r"-[qs]+m", option)) or not operands:
                        return None
                    value, *operands = operands
                    if takes_file:
                        source = os.path.realpath(os.path.join(base, value))
                        if value.startswith(("-", "~")) or any(gate._under(source, held) for held in protected):
                            return None
                    messages += 1
                if not messages:
                    return None
            else:
                return None
            writes += 1
        if not writes or worktree is None:
            return None
        deadline = time.monotonic() + OWN_COMMIT_LOOKUP_SECONDS
        if (not _own_branch(worktree, deadline) or not _hooks_outside(worktree, deadline)
                or named and not _only_files(worktree, deadline, named)):
            return None
        return worktree
    except (OSError, ValueError, UnicodeError, IndexError, subprocess.SubprocessError):
        return None


def could_be_own_commit(command: str, cwd: str, owner: str, *, directories: Iterable[str],
                        assigned: Callable[[str], bool]) -> bool:
    """Whether a refused command holds a commit that the worktree's own assignment would cover if run plainly.

    False unless every folder the command names is in that one worktree.
    """
    from . import gate

    if os.name == "nt" and "\\" in command:
        return False  # The caller's folder list drops backslashes, so a folder could be missing from it.
    if not re.search(r"\bgit\b[^\n;&|]*\bcommit\b", command) or (
            _redirected() or re.search(r"--(git-dir|work-tree)|GIT_", command)):
        return False
    deadline = time.monotonic() + OWN_COMMIT_LOOKUP_SECONDS / 2
    try:
        named = set(directories)
        if not named or not command.lstrip().startswith("cd "):
            named.add(os.path.realpath(cwd))
        roots = {(gate._all_enclosing_repos(path) or [""])[0] for path in named}
        root = roots.pop()
        return (not roots and gate._worktree_shared_owner(root) == owner and assigned(root)
                and _own_branch(root, deadline))
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        return False
