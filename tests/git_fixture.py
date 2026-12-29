"""A real one-commit Git repository for tests that admit execution jobs.

On POSIX, execution admission pins each job to a private copy of a resolved
commit, so a directory holding only an empty ``.git`` no longer admits.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


def git_env() -> dict[str, str]:
    """Git with no inherited GIT_* controls, no system or user configuration
    and a fixed identity. GIT_CONFIG_COUNT, GIT_TEMPLATE_DIR and friends from
    the caller's shell could otherwise add hooks or require signing."""
    inherited = {key: value for key, value in os.environ.items()
                 if not key.upper().startswith("GIT_")}
    return {**inherited, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "Queue Test",
            "GIT_AUTHOR_EMAIL": "queue@example.invalid", "GIT_COMMITTER_NAME": "Queue Test",
            "GIT_COMMITTER_EMAIL": "queue@example.invalid"}


def commit_all(repo: Path, message: str = "change") -> str:
    """Commit every change in ``repo`` and return the new commit id."""
    for argv in (("git", "add", "--all"),
                 ("git", "commit", "--quiet", "--no-verify", "--no-gpg-sign", "-m", message)):
        subprocess.run(argv, cwd=repo, check=True, env=git_env(), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, shell=False)
    return head_commit(repo)


def head_commit(repo: Path) -> str:
    return subprocess.run(("git", "rev-parse", "HEAD"), cwd=repo, check=True, env=git_env(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                          text=True).stdout.strip()


def make_git_repo(path: Path) -> Path:
    """Create (or fill an existing empty) ``path`` with one committed file."""
    path.mkdir(exist_ok=True)
    env = git_env()
    (path / "tracked.txt").write_text("base\n", encoding="utf-8")
    # An empty template copies no hooks; the commit skips hooks and signing.
    # Background maintenance could still be writing while a test deletes the folder.
    for argv in (("git", "init", "--quiet", "--template="), ("git", "config", "maintenance.auto", "false"),
                 ("git", "add", "tracked.txt"),
                 ("git", "commit", "--quiet", "--no-verify", "--no-gpg-sign", "-m", "base")):
        subprocess.run(argv, cwd=path, check=True, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, shell=False)
    return path
