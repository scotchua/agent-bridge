"""Runtime verification of the peer CLIs.

Re-verified on every job, not once at install time.  A version drift fails the
job closed with a deterministic category rather than silently running an
unpinned binary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import tomllib
from typing import Any

from . import store
from .config import ANSWER_ONLY_PEERS, Config
from .errors import BrokerError, ErrorCategory

def _now() -> str:
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


def _record_contamination(record_to: str | None, detail: dict[str, Any]) -> None:
    """Write the specifics for an operator. Never raises, never reaches a caller."""
    if not record_to:
        return
    try:
        from . import store
        store.atomic_write_json(record_to, detail)
    except Exception:  # noqa: BLE001 - diagnostics must not break the refusal
        pass


#: Always checked, regardless of the peer's optional fallback filenames.
CONTAMINANTS = ("agents.md", "agents.override.md", ".rules", ".codexrules")


def _workspace_contaminants(peer: str, codex_home: str | None,
                            codex_profile: str | None) -> set[str]:
    """Use only the job's isolated config, never the operator's ambient home.

    Missing config means Codex's default filenames. Unreadable or invalid
    config (or an unknown home/peer) conservatively includes CLAUDE.md.
    Profile fallback lists replace the top-level list, like Codex config.
    """
    names = set(CONTAMINANTS)
    if peer != "codex" or not codex_home:
        return names | {"claude.md"}
    path = os.path.join(os.path.expanduser(codex_home), "config.toml")
    try:
        try:
            with open(path, "rb") as handle:
                config = tomllib.load(handle)
        except FileNotFoundError:
            # A dangling config symlink is unreadable, not an absent config.
            if os.path.lexists(path):
                return names | {"claude.md"}
            config = {}
        fallbacks = config.get("project_doc_fallback_filenames", [])
        profile = codex_profile if codex_profile is not None else config.get("profile")
        if profile is not None:
            if not isinstance(profile, str):
                raise ValueError("invalid Codex profile")
            selected = config["profiles"][profile]
            if not isinstance(selected, dict):
                raise ValueError("invalid Codex profile table")
            fallbacks = selected.get("project_doc_fallback_filenames", fallbacks)
        if not isinstance(fallbacks, list) or any(
                not isinstance(name, str) or not name for name in fallbacks):
            raise ValueError("invalid project document fallback filenames")
        names.update(name.lower() for name in fallbacks)
    except (OSError, ValueError, TypeError, KeyError):
        names.add("claude.md")
    return names


def observed_version(
    executable: str,
    version_argv: list[str],
    timeout: int = 20,
    extra_env: dict[str, str] | None = None,
    deadline: float | None = None,
    *, child_env: dict[str, str] | None = None, cwd: str | None = None,
) -> str:
    try:
        from . import runner
        env = child_env if child_env is not None else runner.env_with_script_runtime(
            executable, runner.scrubbed_env(extra_env))
        if deadline is not None or child_env is not None:
            proc = runner.run(
                [executable, *version_argv], cwd=cwd or os.path.dirname(executable),
                env=env, stdin_data="",
                timeout=timeout, deadline=deadline, grace=0.1,
                stdout_cap=10000, stderr_cap=10000)
            if proc.timed_out:
                raise BrokerError(ErrorCategory.PEER_TIMEOUT)
            if proc.spawn_failed or proc.cap_exceeded or proc.descendant_held_pipes or proc.returncode != 0:
                raise BrokerError(ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)
            text = (proc.stdout or proc.stderr).decode("utf-8", "replace").strip()
            return text.splitlines()[0].strip() if text else ""
        proc = subprocess.run(
            [executable, *version_argv],
            capture_output=True, timeout=timeout, check=False, shell=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise BrokerError(ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise BrokerError(ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING) from exc
    if proc.returncode != 0:
        raise BrokerError(ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)
    text = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if not text:
        text = (proc.stderr or b"").decode("utf-8", "replace").strip()
    return text.splitlines()[0].strip() if text else ""


#: What each peer's CLI is called on PATH, when the config does not pin a path.
DEFAULT_EXECUTABLE_NAMES = {"claude": "claude", "codex": "codex", "gemini": "agy", **{p: p for p in ANSWER_ONLY_PEERS}}


def discover_executable(peer: str) -> str | None:
    """Find a peer CLI on PATH. Used when the config pins no absolute path.

    Pinning an absolute path is still the safer choice, and `agent-bridge-setup`
    writes one. Discovery exists so the bridge runs on a machine it has never
    seen without anyone editing a tracked file first.
    """
    name = DEFAULT_EXECUTABLE_NAMES.get(peer)
    return shutil.which(name) if name else None


def resolve_executable(cfg: Config | None, peer: str) -> str | None:
    """Prefer a usable configured executable, otherwise discover it on PATH."""
    if cfg is not None and peer == "gemini":
        if not cfg.peer_enabled("gemini"):
            return None
        pinned = cfg.peer("gemini").get("executable")
        if isinstance(pinned, str) and pinned.strip():
            pinned = os.path.expanduser(pinned.strip())
            if os.path.isfile(pinned) and os.access(pinned, os.X_OK):
                return pinned
        return None
    if cfg is not None and peer in ANSWER_ONLY_PEERS and not cfg.peer_enabled(peer):
        return None
    pinned = cfg.peer(peer).get("executable") if cfg is not None else None
    if isinstance(pinned, str) and pinned:
        pinned = os.path.expanduser(pinned)
        if os.path.isfile(pinned) and os.access(pinned, os.X_OK):
            return os.path.abspath(pinned) if peer in ANSWER_ONLY_PEERS else pinned
        if peer in ANSWER_ONLY_PEERS:
            return None
    found = discover_executable(peer)
    return os.path.abspath(found) if found and peer in ANSWER_ONLY_PEERS else found


def _require_known_version(cfg: Config, peer: str, executable: str, version: str,
                           allowed: list[str]) -> None:
    # Once a version has an identity record, its version pin is no longer
    # sufficient evidence for a different executable bearing the same string.
    from . import consultation_admission
    try:
        admitted = [item for item in consultation_admission.records(cfg.state_root)
                    if item.get("peer") == peer and item.get("version") == version]
        matched = False
        if admitted:
            digest = hashlib.sha256()
            with open(executable, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            matched = any(item.get("realpath") == os.path.realpath(executable)
                          and item.get("sha256") == digest.hexdigest()
                          and isinstance(item.get("qualification_key"), str)
                          for item in admitted)
        # Gemini admissions resolve existing version-pin holds. A recorded
        # pass does not add a hash pin to a version the operator already allows.
        if (not matched and ((peer != "gemini" and admitted) or (allowed and version not in allowed))):
            raise BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH)
    except (OSError, ValueError, RecursionError) as exc:
        raise BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH) from exc


def check_peer(cfg: Config, peer: str, *, deadline: float | None = None,
               enforce_version: bool = True) -> dict[str, Any]:
    """Verify the peer executable runs and its version is allowed, unless updates are followed."""
    spec = cfg.peer(peer)
    executable = resolve_executable(cfg, peer) or ""
    if not executable or not os.path.isfile(executable) or not os.access(executable, os.X_OK):
        raise BrokerError(ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)
    if peer in ANSWER_ONLY_PEERS:
        from . import runner
        if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
            if any(char in executable for char in '%!&|^<>"\r\n'):
                raise BrokerError(ErrorCategory.PEER_CLI_UNSUPPORTED)
        with tempfile.TemporaryDirectory(prefix="bridge-version-") as cwd:
            version = observed_version(executable, ["--version"], deadline=deadline, cwd=cwd,
                                       child_env=runner.answer_peer_env(cfg, peer, executable))
    else:
        version = observed_version(
            executable, list(spec.get("version_argv") or ["--version"]),
            extra_env=cfg.peer_extra_env(peer), deadline=deadline,
        )
    allowed = list(spec.get("allowed_versions") or [])
    # Easy setup records the version its live check used, but lets the person's
    # tools update: a new version must never stop the bridge.
    follows = spec.get("follow_updates") is True
    if enforce_version and not follows:
        _require_known_version(cfg, peer, executable, version, allowed)
    return {
        "executable": executable,
        "observed_version": version,
        "realpath": os.path.realpath(executable),
        "allowed_versions": allowed,
        "version_pinned": bool(allowed) and not follows,
    }


def assert_state_root_secure(cfg: Config) -> dict[str, Any]:
    """Confirm the state root actually honours owner-only permissions.

    Every guarantee about state being readable only by you rests on chmod
    working. On some filesystems it does not: notably WSL's DrvFs, which is what
    you get if the state root ends up under /mnt/c. There, chmod appears to
    succeed and the mode does not stick, so the promise would be quietly false
    rather than loudly broken. That is the failure mode this project refuses
    everywhere else, so it refuses here too.

    Returns a small report for diagnostics. Raises if the filesystem cannot
    hold the permissions this tool documents.
    """
    return assert_folder_secure(cfg.state_root)


def assert_folder_secure(folder: str) -> dict[str, Any]:
    """The same check for any folder that will hold private files."""
    from .platform import platform

    root = store.secure_mkdir(folder)
    # Each check has a file of its own. Chats opened together all start here,
    # and with one shared name they replaced and deleted each other's file.
    probe_path = os.path.join(
        root, f".permission-probe-{os.getpid()}-{threading.get_ident()}")
    try:
        store.atomic_write_bytes(probe_path, b"probe\n")
        verified, detail = platform.verify_owner_only_path(root, probe_path)
    finally:
        try:
            os.unlink(probe_path)
        except OSError:
            pass
    report = {
        "state_root": root,
        "honours_permissions": verified,
        **detail,
    }
    report.setdefault(
        "guarantee",
        "Directory mode is exactly 0700 and file mode is exactly 0600.",
    )
    if not report["honours_permissions"]:
        # Attach the evidence to the exception. A closed category is right for
        # the caller; an operator staring at a refused startup needs to know
        # which path failed and what the platform actually observed.
        error = BrokerError(ErrorCategory.STATE_ROOT_INSECURE)
        error.report = report  # type: ignore[attr-defined]
        raise error
    return report


def assert_workspace_clean(workspace: str, stop_at: str | None = None,
                           record_to: str | None = None, *, peer: str = "codex",
                           codex_home: str | None = None,
                           codex_profile: str | None = None) -> None:
    """Refuse if the workspace or ANY ancestor holds peer instruction files.

    Walks all the way to the filesystem root by default.  An earlier version
    stopped at the bridge's own state root, which left a real hole: Codex
    discovers AGENTS.md by walking upward from its working directory, so a file
    at ~/AGENTS.md would have influenced every consultation without tripping
    this check. `--ignore-rules` covers .rules; nothing covers AGENTS.md, so
    this walk has to.

    stop_at is retained for tests that need a bounded walk. Production passes
    None, meaning walk to the root.

    AGENTS.md, AGENTS.override.md, .rules and .codexrules are always checked.
    Codex additionally checks its configured project document fallback names;
    CLAUDE.md is checked for Claude peers and when Codex config is unverifiable.
    """
    contaminants = _workspace_contaminants(peer, codex_home, codex_profile)
    # realpath, not abspath. The peer's working directory is a physical path,
    # so a symlinked state root would otherwise make this walk inspect lexical
    # ancestors while the peer sees different physical ones.
    current = os.path.realpath(workspace)
    boundary = os.path.realpath(stop_at) if stop_at else None
    seen: set[str] = set()
    while True:
        if current in seen:
            break
        seen.add(current)
        try:
            names = {n.lower() for n in os.listdir(current)}
        except OSError as exc:
            # Fail closed. An ancestor that cannot be enumerated may still be
            # searchable, so a peer could open a known AGENTS.md inside it. An
            # unverifiable ancestor is not a clean one.
            _record_contamination(record_to, {
                "reason": "an ancestor directory could not be enumerated",
                "directory": current,
                "workspace": os.path.realpath(workspace),
                "detected_at": _now(),
            })
            raise BrokerError(ErrorCategory.WORKSPACE_UNVERIFIABLE) from exc
        offenders = sorted(names & contaminants)
        if offenders:
            # The caller-visible error stays a closed category with a constant
            # hint. The specifics go to the operator instead: a stray
            # ~/AGENTS.md would otherwise fail every consultation with a message
            # that names nothing, which is a guaranteed confused bug report.
            _record_contamination(record_to, {
                "reason": "instruction files found in an ancestor",
                "directory": current,
                "files": offenders,
                "workspace": os.path.realpath(workspace),
                "detected_at": _now(),
            })
            raise BrokerError(ErrorCategory.WORKSPACE_CONTAMINATED)
        parent = os.path.dirname(current)
        if current == boundary or current == parent:
            break
        current = parent


def assert_workspace_empty(workspace: str) -> None:
    """The consultation workspace must contain nothing at all."""
    try:
        if any(os.scandir(workspace)):
            raise BrokerError(ErrorCategory.WORKSPACE_CONTAMINATED)
    except FileNotFoundError:
        pass


#: Top-level config.toml tables the isolated home may contain and still run.
#: `projects` holds the per-directory trust entries the Codex CLI writes for
#: itself, unprompted, the first time it works in a directory. Nothing else is
#: allowed: an unrecognised table fails the job closed, because this guard
#: cannot reason about a key it has never seen.
PEER_HOME_ALLOWED_CONFIG_TABLES = frozenset({"projects"})


def assert_peer_home_has_no_config(codex_home: str) -> None:
    """Refuse to run if the isolated Codex home's config.toml carries anything
    beyond the trust entries Codex writes for itself.

    `--ignore-user-config` already stops that file from being read, so this is
    belt and braces on the specific recursion vector: `codex mcp add` writes
    the bridge's own registration into $CODEX_HOME/config.toml under
    `[mcp_servers.*]`, and a future operator who ran it against the isolated
    home (rather than the default one) would otherwise create a loop that no
    other control here would catch.

    This used to refuse on the file EXISTING. Measured 2026-08-30: the Codex
    CLI writes `[projects."<dir>"] trust_level = "trusted"` into that file on
    its own, so the guard disabled the whole bridge the first time Codex
    recorded trust for any directory, with no operator action and nothing
    unsafe present. A control that fires on its own tool's routine bookkeeping
    gets removed by whoever it blocks, which is worse than a narrower one.

    So the check is now on CONTENTS, and it still fails closed: unparseable
    refuses, and any table outside the allowlist refuses, `mcp_servers` most
    of all.
    """
    path = os.path.join(os.path.expanduser(codex_home), "config.toml")
    if not os.path.isfile(path):
        return
    try:
        import tomllib
        with open(path, "rb") as handle:
            parsed = tomllib.load(handle)
    except Exception:
        # Cannot prove it is safe, so it is not. Includes a malformed file, a
        # file we lack permission to read, and any parser error.
        raise BrokerError(ErrorCategory.PEER_HOME_CONFIG_PRESENT) from None
    if set(parsed) - PEER_HOME_ALLOWED_CONFIG_TABLES:
        raise BrokerError(ErrorCategory.PEER_HOME_CONFIG_PRESENT)


def _argv_flag_values(argv: list[str], flag: str) -> list[str]:
    """Return every argument value supplied for ``flag`` in ``argv``."""
    values: list[str] = []
    prefix = flag + "="
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == flag and i + 1 < len(argv):
            values.append(argv[i + 1])
            i += 2
            continue
        if token.startswith(prefix):
            values.append(token[len(prefix):])
        i += 1
    return values


def assert_peer_mcp_disabled(
    peer: str,
    argv: list[str],
    env: dict[str, str],
    *,
    codex_home: str | None = None,
) -> None:
    """Verify the peer launch disables MCP servers and sets recursion depth."""
    depth = env.get("AGENT_BRIDGE_DEPTH")
    if not isinstance(depth, str) or not depth.strip() or depth.strip() == "0":
        raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)

    if peer == "claude":
        if "--safe-mode" not in argv or "--strict-mcp-config" not in argv:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        setting_sources = _argv_flag_values(argv, "--setting-sources")
        if not setting_sources or any(val != "" for val in setting_sources):
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        mcp_configs = _argv_flag_values(argv, "--mcp-config")
        if len(mcp_configs) != 1:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        try:
            parsed = json.loads(mcp_configs[0])
        except ValueError as exc:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE) from exc
        if not isinstance(parsed, dict) or parsed.get("mcpServers") != {}:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        return

    if peer == "codex":
        if any(flag not in argv for flag in ("--ignore-user-config", "--ignore-rules", "--strict-config")):
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        for flag in ("-c", "--config"):
            for value in _argv_flag_values(argv, flag):
                if "mcp_servers" in value.lower():
                    raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        if codex_home is not None:
            if env.get("CODEX_HOME") != codex_home:
                raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
            assert_peer_home_has_no_config(codex_home)
        return

    if peer == "gemini":
        if any(flag not in argv for flag in ("--sandbox", "--no-server", "--disable-slash-commands")):
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        if any(
            token == "--dangerously-skip-permissions"
            or token.startswith("--dangerously-skip-permissions=")
            for token in argv
        ):
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        if _argv_flag_values(argv, "--output-format") != ["stream-json"]:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        # Review GP2-C4: the prompt goes on stdin, so argv must carry no prompt
        # flag, and no flag that resumes another session or reaches outside.
        if _argv_flag_values(argv, "--input-format") != ["stream-json"]:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        # Review GP2-C1: the no-tools consultation agent must be selected.
        agents = _argv_flag_values(argv, "--agent")
        if len(agents) != 1 or not re.match(r"^agent-bridge-consult-[0-9a-f]{16}$", agents[0]):
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        forbidden = ("-p", "--print", "--prompt", "-i", "--prompt-interactive", "-c", "--continue",
                     "--remote-agent", "--remote-control", "--hub", "--server", "--add-dir")
        if any(token in forbidden or token.split("=", 1)[0] in forbidden for token in argv[1:]):
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        schemas = _argv_flag_values(argv, "--json-schema")
        if len(schemas) != 1 or not schemas[0]:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        timeouts = _argv_flag_values(argv, "--print-timeout")
        if len(timeouts) != 1 or not timeouts[0]:
            raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        for banned in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH"):
            if banned in env:
                raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)
        return

    raise BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)


def peer_home_inventory(codex_home: str) -> dict[str, Any]:
    """What the isolated Codex home actually contains.

    Codex populates its own home with system skills and a plugin marketplace
    cache regardless of --ignore-user-config, and no feature flag was found at
    0.147.0 to disable either.  Recording the inventory on every job keeps that
    unproven isolation gap visible in the data instead of only in prose.
    """
    home = os.path.expanduser(codex_home)
    def _count(*parts: str) -> int:
        target = os.path.join(home, *parts)
        if not os.path.isdir(target):
            return 0
        try:
            return len([e for e in os.listdir(target) if not e.startswith(".")])
        except OSError:
            return 0
    return {
        "path": home,
        "config_toml_present": os.path.isfile(os.path.join(home, "config.toml")),
        "auth_json_present": os.path.isfile(os.path.join(home, "auth.json")),
        "system_skills": _count("skills", ".system"),
        "user_skills": _count("skills"),
        "plugin_cache_entries": _count(".tmp", "plugins", "plugins"),
    }
