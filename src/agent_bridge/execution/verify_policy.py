"""The verification policy shared by the bounded provider harnesses.

One definition, imported by the Claude, Codex and Gemini harnesses and the
execution queue's admission check, so that a request the harness would refuse is
refused at submission with the same words, instead of being admitted, run,
and reported as a bare ``TaskError`` twenty seconds later (jobs d8e5763d,
7a79ae7f and 19869b0e in the live queue all failed this way).

The policy is deliberately small: a fixed allowlist of programs named without
a path, Python limited to its two test runners as modules, git limited to
read-only subcommands, Claude limited to plugin tests, and no control characters
anywhere in an argument.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable

from . import job_source, verification_diagnostics


def verification_env() -> dict[str, str]:
    """Build from an allowlist independent of any provider's runtime.

    macOS adds its Xcode shim and cache settings after this step. Windows
    process startup uses the allowlisted system variables and a scratch
    USERPROFILE. Python search paths use the host's path separator.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "AGENT_BRIDGE_UNATTENDED": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONPATH": os.pathsep.join(("src", "tests")),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    # Inherit only these keys, keeping pytest's cache plugin available.
    inherited = ("USER", "LOGNAME")
    if os.name == "nt":
        inherited += ("SYSTEMROOT", "COMSPEC", "PATHEXT")
    env.update({key: os.environ[key] for key in inherited if os.environ.get(key)})
    return env


def sandbox_verification_env(env: dict[str, str], scratch: Path) -> dict[str, str]:
    """Put the subprocess home, temporary files and diagnostics in scratch."""
    result = {
        **env,
        **dict.fromkeys(("HOME", "TMPDIR", "TMP", "TEMP"), str(scratch)),
        verification_diagnostics.JOB_VERIFICATION_MARKER: "1",
        verification_diagnostics.SKIP_RECORD_PATH: str(scratch / verification_diagnostics.SKIP_RECORD_NAME),
    }
    # verification_env() never carries these. Drop them here too, so a caller
    # with a richer environment cannot hand project code a credential store.
    for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_HOME"):
        result.pop(key, None)
    if os.name == "nt":
        # Windows home lookup uses USERPROFILE.
        result["USERPROFILE"] = str(scratch)
    return result


APPLE_PRIVATE_FRAMEWORKS = Path("/Library/Apple/System/Library/PrivateFrameworks")
# The /usr/bin shims check the system-wide license agreement.
XCODE_LICENSE_PLIST = PurePosixPath("/Library/Preferences/com.apple.dt.Xcode.plist")
# Homebrew on Apple silicon. On Intel it lives in /usr/local, which the /usr
# grant already covers.
HOMEBREW = Path("/opt/homebrew")
# The Homebrew packages its Pythons load libraries from, and OpenSSL, whose
# package name carries its version: openssl@3 for Python 3.12, openssl@4 for 3.14.
HOMEBREW_PYTHON_LIBRARIES = ("expat", "libb2", "mpdecimal", "readline", "sqlite", "xz", "zstd")


def homebrew_python_read_roots() -> list[Path]:
    """The folders the running Python needs when Homebrew installed it.

    Only Homebrew's normal layout is accepted, and only that Python's own
    folder and the ``lib`` folders of the packages named above are returned.
    Any other Python under Homebrew is refused rather than given more access.
    """
    prefix = Path(sys.base_prefix).resolve()
    if not prefix.is_relative_to(HOMEBREW):
        return []
    cellar = HOMEBREW / "Cellar"
    if not re.fullmatch(re.escape(str(cellar)) + r"/python@(3\.[0-9]+)/[0-9][0-9A-Za-z._]*"
                        r"/Frameworks/Python\.framework/Versions/\1", str(prefix)):
        raise VerifyPolicyError(MESSAGE_HOMEBREW_PYTHON)
    roots = [prefix]
    openssl = sorted(path.name for path in (HOMEBREW / "opt").glob("openssl@*")
                     if re.fullmatch(r"openssl@[0-9]+", path.name))
    for name in (*HOMEBREW_PYTHON_LIBRARIES, *openssl):
        library = (HOMEBREW / "opt" / name / "lib").resolve()
        if library.is_dir() and library.name == "lib" and library.parent.parent == cellar / name:
            roots.append(library)
    return roots


def _developer_app(path: Path) -> Path | None:
    app = path.parent.parent
    if (app.parent == Path("/Applications") and app.suffix == ".app"
            and path == app / "Contents" / "Developer"):
        return app
    return None


def _developer_directory(path: Path) -> Path | None:
    """Check the path spelling and the target before granting recursive reads."""
    library = Path("/Library/Developer")
    in_app = _developer_app(path) is not None
    if not in_app and library not in path.parents:
        return None
    try:
        resolved = path.resolve(strict=True)
        if resolved.is_dir() and (resolved == path if in_app else library in resolved.parents):
            return resolved
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def macos_developer_dir() -> Path | None:
    """Use the system selection, falling back to installed command line tools."""
    env = os.environ.copy()
    env.pop("DEVELOPER_DIR", None)
    try:
        result = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True,
                                text=True, timeout=5, check=False, shell=False, env=env)
        selected = result.stdout.rstrip("\n")
        if result.returncode == 0 and selected.isprintable():
            directory = _developer_directory(Path(selected))
            if directory is not None:
                return directory
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return _developer_directory(Path("/Library/Developer/CommandLineTools"))


def sandbox_developer_tools(developer: Path, scratch: Path) -> Path | None:
    """Resolve selected developer tools before entering the sandbox."""
    targets = {}
    for tool in ("git", "python3"):
        try:
            result = subprocess.run(["/usr/bin/xcrun", "--find", tool],
                                    env={"PATH": "/usr/bin:/bin", "DEVELOPER_DIR": str(developer)},
                                    cwd="/", capture_output=True, text=True, timeout=5, check=False,
                                    shell=False)
            raw = result.stdout.rstrip("\n")
            if result.returncode or not raw.isprintable() or not Path(raw).is_absolute():
                continue
            target = Path(raw).resolve(strict=True)
            if target.is_relative_to(developer) and target.is_file() and os.access(target, os.X_OK):
                targets[tool] = target
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            continue
    if not targets:
        return None
    bindir = scratch / "bin"
    bindir.mkdir(mode=0o700)
    for tool, target in targets.items():
        (bindir / tool).symlink_to(target)
    # Apple Git locates helpers and templates relative to argv[0], even
    # through a symlink. Mirror just those directories under the new prefix.
    if git := targets.get("git"):
        for relative in ("libexec/git-core", "share/git-core/templates"):
            source = (git.parent.parent / relative).resolve()
            if source.is_relative_to(developer) and source.is_dir():
                link = scratch / relative
                link.parent.mkdir(mode=0o700, parents=True)
                link.symlink_to(source, target_is_directory=True)
    return bindir


def macos_verification_env(env: dict[str, str], scratch: Path, read_roots: list[Path]) -> dict[str, str]:
    """Prepare developer tools and their read grants before entering sandbox-exec."""
    # /System/Library/PrivateFrameworks entries can be symlinks into this directory.
    try:
        frameworks = APPLE_PRIVATE_FRAMEWORKS
        if frameworks.resolve(strict=True) == frameworks and frameworks.is_dir():
            read_roots.append(frameworks)
    except (OSError, RuntimeError, ValueError):
        pass
    # Absolute /usr/bin shims use this database even when they ignore TMPDIR.
    cache = scratch / "xcrun"
    cache.mkdir(mode=0o700)
    result = {**env, "xcrun_db": str(cache.resolve() / "xcrun_db")}
    result.pop("DEVELOPER_DIR", None)
    if developer := macos_developer_dir():
        result["DEVELOPER_DIR"] = str(developer)
        read_roots.append(developer)
        # xcodebuild loads frameworks and plug-ins alongside Contents/Developer.
        if app := _developer_app(developer):
            read_roots.append(app)
        if bindir := sandbox_developer_tools(developer, scratch):
            path = env.get("PATH", os.defpath)
            result["PATH"] = str(bindir.resolve()) + (os.pathsep + path if path else "")
    return result


def git_exec_path(git: Path, repo: Path, env: dict[str, str], *,
                  source_repo: Path | None = None) -> Path | None:
    """Find Git helpers without granting reads over a home or either checkout."""
    clean_env = {key: env[key] for key in ("LANG", "LC_ALL") if key in env}
    clean_env.update(PATH="/usr/bin:/bin", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run([str(git), "--exec-path"], env=clean_env, capture_output=True,
                                text=True, timeout=5, check=False, shell=False, cwd="/")
        raw = result.stdout.rstrip("\n")
        if result.returncode != 0 or not raw.isprintable() or not Path(raw).is_absolute():
            return None
        path = Path(raw).resolve(strict=True)
        if not path.is_dir():
            return None
        # macOS volumes can be case-insensitive even though PosixPath is not.
        key = str(path).casefold()
        if (key in {"/", "/users", "/private", "/volumes", "/home", "/var/root", "/private/var/root"}
                or str(path.parent).casefold() in {"/users", "/home"}):
            return None
        for protected in (repo, source_repo, Path.home(), Path(env["HOME"]) if env.get("HOME") else None):
            if protected is None:
                continue
            boundary = Path(str(protected.resolve()).casefold())
            if boundary.is_relative_to(key) or Path(key).is_relative_to(boundary):
                return None
        if path.name != "git-core":
            developer = macos_developer_dir()
            if developer is None or developer not in path.parents:
                return None
        return path
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


class VerifyPolicyError(ValueError):
    """A verification command the harnesses will not run. Fixed text."""


ALLOWED_VERIFY_PROGRAMS = frozenset(
    {"git", "pytest", "python", "python3", "npm", "pnpm", "yarn", "cargo", "go", "claude"})
PYTHON_PROGRAMS = frozenset({"python", "python3"})
PYTHON_TEST_MODULES = ("pytest", "unittest")
GIT_READ_ONLY = frozenset({"diff", "status"})

MESSAGE_SHAPE = "verification must be JSON argv arrays"
MESSAGE_PROGRAM = "verification executable is not allowlisted"
MESSAGE_PYTHON = "Python verification is limited to python -m pytest or python -m unittest"
MESSAGE_GIT = "git verification is read-only"
MESSAGE_HOMEBREW_PYTHON = (
    "The bridge can't run tests with this copy of Python because of how it was installed. "
    "Install Python from python.org or with \"brew install python\", then set up the bridge again.")
MESSAGE_CONTROL = "control character in verification argv"
MESSAGE_NOT_ON_PATH = "verification program is not on the worker's PATH: {}"
DEFAULT_FILE = ".agent-bridge-verification.json"
DEFAULT_MAX_BYTES = 64 * 1024
DEFAULT_SOURCES = ("repo", "explicit", "none")


def resolve_verification(repo: Path, commands: object, *, commit: str | None,
                         timeout: int | None = None) -> tuple[list[list[str]], str, int]:
    """Resolve omitted/empty checks once, before generation, and validate them.

    Repository defaults have exactly the explicit-command policy; they cannot
    introduce shell execution, Python scripts, arbitrary environment variables,
    or a less confined verifier. A malformed/unreadable file is a refusal.

    The default is read as committed at ``commit``, the job's resolved base,
    never from the working tree: the job's checks must match the job's code.
    A base without the file has no default. ``commit`` may be None only when
    ``commands`` is nonempty, since explicit commands never read the file.
    """
    selected_timeout = 300 if timeout is None else timeout
    if commands is not None:
        checked = check_verify_argv(commands)
        if checked:
            return checked, "explicit", selected_timeout
    if commit is None:
        raise VerifyPolicyError("verification_default_unreadable")
    try:
        raw = job_source.read_committed_file(repo, commit, DEFAULT_FILE,
                                             max_bytes=DEFAULT_MAX_BYTES)
    except job_source.JobSourceError as exc:
        if exc.reason in {"committed_file_not_regular", "committed_file_too_large"}:
            raise VerifyPolicyError("verification_default_invalid") from None
        raise VerifyPolicyError("verification_default_unreadable") from None
    if raw is None:
        return [], "none", selected_timeout
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict)
                or "verify_argv" not in value
                or set(value) - {"verify_argv", "verify_timeout_seconds"}):
            raise ValueError
        checked = check_verify_argv(value["verify_argv"])
        if not checked:
            raise ValueError
        repo_timeout = value.get("verify_timeout_seconds", 300)
        if isinstance(repo_timeout, bool) or not isinstance(repo_timeout, int) or not 1 <= repo_timeout <= 3600:
            raise ValueError
        if timeout is None:
            selected_timeout = repo_timeout
    except (ValueError, UnicodeError):
        raise VerifyPolicyError("verification_default_invalid") from None
    return checked, "repo", selected_timeout


def _bare_name(program: str) -> bool:
    """Whether ``program`` names an executable with no directory on either OS."""
    return (PurePosixPath(program).name == program
            and PureWindowsPath(program).name == program
            and "\\" not in program and "/" not in program)


def check_verify_argv(commands: object) -> list[list[str]]:
    """Return a copy of ``commands`` if every command is permitted, or raise.

    Emptiness is the caller's business: the Claude lane requires at least one
    command and the Codex lane permits none, and both decide that before
    calling here.
    """
    if not isinstance(commands, list):
        raise VerifyPolicyError(MESSAGE_SHAPE)
    for command in commands:
        if (not isinstance(command, list) or not command
                or not all(isinstance(part, str) and part for part in command)):
            raise VerifyPolicyError(MESSAGE_SHAPE)
        program = command[0]
        if not _bare_name(program) or program not in ALLOWED_VERIFY_PROGRAMS:
            raise VerifyPolicyError(MESSAGE_PROGRAM)
        if program == "claude" and command[1:3] != ["plugin", "test"]:
            raise VerifyPolicyError(MESSAGE_PROGRAM)
        if program in PYTHON_PROGRAMS and (
                len(command) < 3 or command[1] != "-m"
                or command[2] not in PYTHON_TEST_MODULES):
            raise VerifyPolicyError(MESSAGE_PYTHON)
        if program == "git" and (len(command) < 2 or command[1] not in GIT_READ_ONLY):
            raise VerifyPolicyError(MESSAGE_GIT)
        if any(any(char in part for char in ("\0", "\n", "\r")) for part in command):
            raise VerifyPolicyError(MESSAGE_CONTROL)
    return [list(command) for command in commands]


def check_runnable(commands: list[list[str]], path: str, *,
                   which: Callable[..., str | None] = shutil.which) -> None:
    """Refuse a job whose verification program is not on this worker's PATH.

    Called by the execution worker before it spends a provider run: live jobs
    c0849b26, beffeccc and 7dcda0b7 generated for 12 to 14 minutes and then
    failed because sandbox-exec could not find `pytest` or `python` on the
    worker's PATH. ``commands`` has already passed ``check_verify_argv``, so
    every program is a bare allowlisted name and safe to name in a reason.

    A lookup only; nothing is executed. Whether an interpreter can import
    pytest is deliberately not probed here: running a PATH-selected program
    outside the verification sandbox, with import rules that differ from the
    sandboxed `python -m pytest` in the worktree, is less safe and less exact
    than letting verification report it. Only absolute PATH entries count, so
    the answer never depends on the worker's current directory. git is
    resolved by the harness from a fixed location and is not checked here.
    """
    absolute = os.pathsep.join(entry for entry in path.split(os.pathsep)
                               if entry and os.path.isabs(entry))
    for command in commands:
        program = command[0]
        if program == "git":
            continue
        # An empty search path is not "nowhere" to which(): it searches the
        # current directory. No absolute entry means nothing can be found.
        if not absolute or not which(program, path=absolute):
            raise VerifyPolicyError(MESSAGE_NOT_ON_PATH.format(program))
