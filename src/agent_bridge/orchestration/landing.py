"""Receipt-backed, command-limited landing of completed execution patches."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("record is not an object")
    return value


def _passing(rows: Any) -> bool:
    return isinstance(rows, list) and all(
        isinstance(row, dict) and type(row.get("returncode")) is int
        and row["returncode"] == 0 for row in rows)


def completed_jobs(state_root: str, repo: str, route: dict[str, Any],
                   client: str, *, verify_patch: bool = True) -> list[tuple[str, str]]:
    """Trust only the queue's durable identity, outcome and captured receipt.

    No command or patch content can declare completion. Symlinks escaping
    the private queue/harness are never a source of landing authority.
    """
    owner = route.get("owner_route")
    if owner not in {"claude", "codex", "gemini"} or client == owner:
        return []
    root = Path(state_root).resolve() / "execution-queue"
    found = []
    try:
        directories = sorted(root.iterdir())
    except OSError:
        return []
    for directory in directories:
        try:
            directory.resolve().relative_to(root)
            request = _json(directory / "request.json")
            receipt = _json(directory / "receipt.json")
            if (request.get("job_id") != directory.name or receipt.get("job_id") != directory.name
                    or request.get("caller") != client or request.get("provider") != owner
                    or any(request.get(key) != route.get(key) for key in
                           ("item_id", "stage"))
                    or os.path.realpath(request["repo"]) != os.path.realpath(repo)
                    or receipt.get("state") != "complete"):
                continue
            outcome = receipt["harness"]
            if (outcome.get("harness_ok") is not True or outcome.get("returncode") != 0
                    or not _passing(outcome.get("verification"))):
                continue
            capture_path = directory / "harness.stdout"
            if capture_path.stat().st_size > 64 * 1024 * 1024:
                continue
            capture = capture_path.read_bytes()
            if hashlib.sha256(capture).hexdigest() != outcome.get("stdout_sha256"):
                continue
            harness = json.loads(capture.rstrip().split(b"\n")[-1])
            if (harness.get("ok") is not True or harness.get("status") != "complete"
                    or not _passing(harness.get("verification"))):
                continue
            patch = Path(harness["patch"]).resolve()
            patch.relative_to((directory / "harness").resolve())
            patch.relative_to(directory.resolve())
            patch.relative_to(root.resolve())
            if patch.name != "changes.patch":
                continue
            if verify_patch:
                with patch.open("rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
                if digest != harness.get("patch_sha256"):
                    continue
            found.append((directory.name, str(patch)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            continue
    return found


def _remote_default(repo: str, remote: str) -> str | None:
    """Read the local symbolic remote HEAD, including shared worktree refs."""
    try:
        admin = Path(repo) / ".git"
        if admin.is_file():
            marker = admin.read_text(encoding="utf-8").strip()
            if not marker.startswith("gitdir: "):
                return None
            admin = Path(repo) / marker[8:]
        common = admin / "commondir"
        if common.is_file():
            admin = admin / common.read_text(encoding="utf-8").strip()
        head = (admin / "refs" / "remotes" / remote / "HEAD").read_text(encoding="utf-8").strip()
        prefix = f"ref: refs/remotes/{remote}/"
        return head[len(prefix):] if head.startswith(prefix) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _matches_patch(repo: str, patches: set[str], branch: str | None = None) -> bool:
    """Compare the entire index (commit) or branch delta (push) to a patch.

    Apply to a private index/object store, never the caller's worktree/index.
    A push must name the checked-out single-parent commit. This also prevents
    a valid patch from authorizing an unrelated local branch.
    """
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_SYSTEM=os.devnull, GIT_OPTIONAL_LOCKS="0")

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


def permits(command: str, cwd: str, repo: str, jobs: list[tuple[str, str]]) -> bool:
    # Reuse the gate's literal parser, but permit only && sequencing and no
    # redirects, wrappers, config overrides, aliases or unknown Git options.
    from . import gate

    separators: list[str] = []
    commands = gate._shell_commands(command, separators=separators)
    if commands is None or any(separator != "&&" for separator in separators):
        return False
    current = os.path.realpath(cwd)
    patches = {patch for _, patch in jobs}
    writes = 0
    for words, redirects in commands:
        if redirects or not words:
            return False
        if words[0] == "cd" and len(words) == 2 and not words[1].startswith("-"):
            current = os.path.realpath(os.path.join(current, words[1]))
            continue
        if words[0] != "git":
            return False
        args = words[1:]
        base = current
        while args[:1] == ["-C"] and len(args) >= 3:
            base = os.path.realpath(os.path.join(base, args[1]))
            args = args[2:]
        if base != os.path.realpath(repo) or not args:
            return False
        verb, *operands = args
        if verb == "apply":
            operands = [arg for arg in operands if arg != "--check"]
            if operands[:1] == ["--"]:
                operands = operands[1:]
            if (len(operands) != 1 or operands[0].startswith("-")
                    or os.path.realpath(os.path.join(base, operands[0])) not in patches):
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
                    or branch.startswith("refs")
                    or branch in {"HEAD", "main", "master", _remote_default(base, remote)}):
                return False
            if writes or not _matches_patch(base, patches, branch):
                return False
        else:
            return False
        writes += 1
    return writes > 0
