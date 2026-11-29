"""Hash policy files only when the policy tree is clean and regular."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess

from .errors import PolicyDirtyError


def _check_git(path: Path) -> bool:
    environment = {**os.environ, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"}
    result = subprocess.run(["git", "-C", str(path), "rev-parse",
                             "--is-inside-work-tree"],
                            capture_output=True, timeout=30, env=environment,
                            shell=False)
    if result.returncode:
        if b"not a git repository" in result.stderr:
            return False
        raise PolicyDirtyError("cannot inspect policy work tree")
    if result.stdout.strip() != b"true":
        raise PolicyDirtyError("policy directory is not a work tree")
    result = subprocess.run(["git", "-C", str(path), "status", "--porcelain=v1",
                             "--untracked-files=all", "--ignored",
                             "--ignore-submodules=none"],
                            capture_output=True, timeout=30, env=environment,
                            shell=False)
    if result.returncode or result.stdout:
        raise PolicyDirtyError("policy work tree is dirty or unreadable")
    return True


def effective_policy_digest(policy_dir: str | os.PathLike[str]) -> str:
    """Hash length-framed UTF-8 paths and bytes, excluding root git metadata."""
    path = Path(policy_dir)
    try:
        if path.is_symlink() or not path.is_dir():
            raise PolicyDirtyError("policy root must be a regular directory")
        in_git = _check_git(path)
        files = []

        def visit(directory: Path) -> None:
            for child in directory.iterdir():
                mode = child.lstat().st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise PolicyDirtyError("policy contains a symlink or special file")
                if in_git and directory == path and child.name == ".git":
                    continue
                if stat.S_ISDIR(mode):
                    visit(child)
                else:
                    files.append(child)

        visit(path)
        digest = hashlib.sha256()
        for child in sorted(files, key=lambda item: item.relative_to(path).as_posix()):
            name = child.relative_to(path).as_posix().encode("utf-8")
            content = child.read_bytes()
            digest.update(len(name).to_bytes(8, "big"))
            digest.update(name)
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
        _check_git(path)
        return digest.hexdigest()
    except (OSError, subprocess.SubprocessError) as exc:
        raise PolicyDirtyError("cannot read policy tree") from exc
