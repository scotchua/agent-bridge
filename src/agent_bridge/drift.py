"""Dependency drift checks and the optional per-user doctor schedule.

The fast check only compares metadata with the last successful component
baseline.  It never starts a provider or a local model.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from . import config as bridge_config
from . import answer_peer_check, operator_settings, preflight, python_runtime, revision
from . import store
from .backends import grok_backend
from .errors import BrokerError, ErrorCategory
from .platform import platform as host_platform
from .platform.base import windowless_child_flags

CACHE_SECONDS = 600.0
PROBE_FAILURE_CACHE_SECONDS = 30.0
# Test suites set this opt-out; production services never do.
NO_DESKTOP_ALERTS_ENV = "AGENT_BRIDGE_NO_DESKTOP_ALERTS"
# Synthetic operating notes: the headline fits the delegate's 10% summary
# budget with room for punctuation. Keep the budget regression test in sync.
GEMMA_CHECK_TEXT = (
    "Systems ready. The synthetic queue accepts a small batch of test records. "
    "Each record carries a fixed label for this operating exercise. "
    "The worker reads one pending record at a time. "
    "A temporary folder holds the generated receipt for inspection. "
    "The validator checks the receipt before reporting success. "
    "The next record stays queued until the current check finishes. "
    "A timer records the duration of the synthetic operation. "
    "The report lists the completed checks in their original order. "
    "An empty response causes the operation to fail validation. "
    "The test uses invented operating notes throughout the batch. "
    "The temporary folder is removed after the check finishes."
)
QUICK_CHECK_TIMEOUT = 2
PROBE_RETRY_TIMEOUT = 10
_quick_cache: dict[tuple[str | None, str, frozenset[str] | None], tuple[Any, ...]] = {}

# Keep these beside the compatibility probe.  These are the documented long
# spellings of flags passed by the bridge's launchers.  The launchers often use
# Codex's short aliases (notably ``-m``, ``-s``, and ``-c``), but its help
# advertises the equivalent long forms.
CODEX_FLAGS = (
    "--json", "--model", "--output-last-message", "--output-schema",
    "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
    "--strict-config", "--sandbox", "--config", "--cd",
)
CLAUDE_FLAGS = (
    "--print", "--output-format", "--permission-mode", "--model", "--effort",
    "--setting-sources", "--settings", "--mcp-config", "--strict-mcp-config",
    "--tools", "--system-prompt", "--session-id", "--resume",
    "--no-session-persistence", "--json-schema", "--max-budget-usd",
    "--safe-mode", "--allowedTools",
)
TRACKED_PEERS = ("claude", "codex", "gemini")
OLLAMA_PIN_FIELDS = ("configured_digest", "model_present")
OLLAMA_MODELS_FIELD = "installed_model_digests"


def _home(home: str | None = None) -> str:
    return os.path.abspath(os.path.expanduser(home or os.environ.get("HOME", "~")))


def paths(home: str | None = None) -> dict[str, str]:
    root = os.path.join(_home(home), ".agent-bridge", "drift")
    return {"root": root, "baseline": os.path.join(root, "baseline.json"),
            "audit": os.path.join(root, "audit.jsonl"),
            "attention": os.path.join(root, "attention.json"),
            "alerts": os.path.join(root, "alerts.json"),
            "attention_lock": os.path.join(root, "attention.lock")}


def _config_candidates(home: str) -> list[str]:
    from .orchestration import delegation, gate
    candidates: list[str] = []
    receipt = gate.install_paths(home)["receipt"]
    try:
        installed = store.read_json(receipt)
        named = installed.get("config") if isinstance(installed, dict) else None
        if isinstance(named, str):
            candidates.append(os.path.abspath(os.path.expanduser(named)))
    except (OSError, ValueError):
        pass
    candidates.append(delegation.paths_for(home, bridge_config.REPO_ROOT)["config"])
    return candidates


def discover_config(config_path: str | None = None, *, home: str | None = None) -> str | None:
    """Find the installed orchestration config in the same order as install."""
    if config_path:
        candidate = os.path.abspath(os.path.expanduser(config_path))
        return candidate if os.path.isfile(candidate) else None
    for candidate in _config_candidates(_home(home)):
        if os.path.isfile(candidate):
            return candidate
    return None


def default_config_path(home: str | None = None) -> str | None:
    return discover_config(home=home)


def _sha256(path: str | None) -> str | None:
    if not path:
        return None
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


def _codex_node(path: str | None) -> tuple[bool, str | None]:
    """Find the runtime for an env-node launcher without changing our PATH."""
    if not path:
        return False, None
    try:
        with open(path, "rb") as handle:
            first = handle.readline(4096).decode("utf-8", "replace").strip()
    except OSError:
        return False, None
    if not re.match(r"^#!\s*(?:\S*/)?env\s+node(?:\s|$)", first):
        return False, None
    return True, (shutil.which("node", path=str(Path(path).absolute().parent))
                  or shutil.which("node", path=str(Path(os.path.realpath(path)).parent))
                  or (shutil.which("node", path=os.environ["PATH"]) if os.environ.get("PATH") else None)
                  or shutil.which("node", path="/opt/homebrew/bin")
                  or shutil.which("node", path="/usr/local/bin"))


def _probe_env(path: str, env: dict[str, str] | None = None) -> dict[str, str] | None:
    uses_node, node = _codex_node(path)
    if not uses_node or not node:
        return env
    child = dict(os.environ if env is None else env)
    child["PATH"] = str(Path(node).parent) + os.pathsep + child.get("PATH", "")
    return child


def _parse_version_output(text: str) -> str | None:
    client_version = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not line.startswith("Warning:"):
            return line
        match = re.fullmatch(r"Warning: client version is (\S+)", line)
        if match and client_version is None:
            client_version = match.group(1)
    return f"ollama version is {client_version}" if client_version else None


def _version(path: str | None, runner: Any | None = None) -> str | None:
    if not path:
        return None
    try:
        if runner is not None:
            completed = runner([path, "--version"], cwd=str(Path(path).parent), text="")
        else:
            completed = subprocess.run([path, "--version"], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       timeout=10, check=False, shell=False, env=_probe_env(path),
                                       creationflags=windowless_child_flags())
    except (OSError, subprocess.SubprocessError):
        return None
    if completed is None or completed.returncode != 0:
        return None
    return _parse_version_output(_completed_text(completed))


# Use the launcher's Node runtime for process.arch (including emulation) and
# createRequire for Node's optional-dependency lookup, exports and symlinks.
# This probe never imports or executes the Codex launcher or native binary.
_CODEX_NATIVE_PROBE = r"""
const { createRequire } = require('node:module');
const targets = {
  linux: { x64: 'x86_64-unknown-linux-musl', arm64: 'aarch64-unknown-linux-musl' },
  android: { x64: 'x86_64-unknown-linux-musl', arm64: 'aarch64-unknown-linux-musl' },
  darwin: { x64: 'x86_64-apple-darwin', arm64: 'aarch64-apple-darwin' },
  win32: { x64: 'x86_64-pc-windows-msvc', arm64: 'aarch64-pc-windows-msvc' }
};
const target = targets[process.platform]?.[process.arch];
if (!target) process.exit(1);
const packages = JSON.parse(process.argv[2]);
if (!packages[target]) process.exit(1);
let package_json = null;
try {
  package_json = createRequire(process.argv[1]).resolve(`${packages[target]}/package.json`);
} catch {}
console.log(JSON.stringify({ target, package_json }));
"""


def _is_native_executable(path: str | None) -> bool:
    if not path:
        return False
    try:
        with open(path, "rb") as handle:
            magic = handle.read(4)
        return magic == b"\x7fELF" or magic[:2] == b"MZ" or magic in {
            b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe",
            b"\xbe\xba\xfe\xca"}
    except OSError:
        return False


def _native_tree_signature(root: Path) -> tuple[Any, ...]:
    """Stat every entry without walking links; refuse the digest's bad types.

    Compare snapshots around each fresh hash to refuse observable concurrent
    mutations. Timestamps are never used to reuse a digest: on Windows ctime
    can mean creation time, and mtime can have coarse resolution.
    """
    entries: list[tuple[Any, ...]] = []

    def walk(path: Path, relative: str) -> None:
        info = path.lstat()
        link = None
        if stat.S_ISLNK(info.st_mode):
            link = os.readlink(path)
            resolved = os.path.realpath(path)
            if (os.path.isabs(link) or os.path.commonpath([str(root), resolved]) != str(root)
                    or not os.path.exists(resolved)):
                raise ValueError("native tree link escapes or is dangling")
        elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError("native tree holds an unsupported type")
        entries.append((relative, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                        info.st_dev, info.st_ino, info.st_mode, link))
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as children:
                names = sorted(entry.name for entry in children)
            for name in names:
                walk(path / name, f"{relative}/{name}" if relative else name)

    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("native tree root is not a directory")
    walk(root, "")
    return tuple(entries)


def _native_tree_sha256(root: Path) -> str | None:
    from .execution.codex_promotion import AdmissionRefused, tree_digest
    try:
        root = root.resolve()
        signature = _native_tree_signature(root)
        digest = tree_digest(root)
        if _native_tree_signature(root) != signature:
            return None
        return digest
    except (OSError, ValueError, RuntimeError, AdmissionRefused):
        return None


def _codex_native_tree(executable: Path) -> Path | None:
    """Qualify only the grandparent of a direct binary in a known layout."""
    executable = executable.resolve()
    root = executable.parent.parent
    if (executable.parent.name in ("bin", "codex")
            and executable.name in ("codex", "codex.exe")
            and ((root / "codex-package.json").is_file() or root.parent.name == "vendor")):
        return root
    return None


def _codex_native_identity(path: str | None, runner: Any | None = None) -> tuple[str, str | None]:
    """Fingerprint the npm payload or a direct binary with its proof kind.

    Layouts are read from bin/codex.js, rather than choosing the first vendor
    file on disk. Unknown launcher layouts are deliberately unprovable.
    """
    kind = "vendor_tree_v1"
    if not path:
        return kind, None
    try:
        executable = Path(path)
        if executable.is_symlink():
            executable = executable.resolve()
        if _is_native_executable(str(executable)):
            kind = "file_v1"
            tree = _codex_native_tree(executable)
            if tree is None:
                return kind, _sha256(str(executable))
            return "vendor_tree_v1", _native_tree_sha256(tree)
        root = executable.parent.parent
        package = json.loads((root / "package.json").read_text(encoding="utf-8"))
        if package.get("name") != "@openai/codex" or executable != root / "bin" / "codex.js":
            return kind, None
        source = executable.read_text(encoding="utf-8")
        mapping = re.search(r"const PLATFORM_PACKAGE_BY_TARGET\s*=\s*(\{.*?\});", source, re.S)
        layout = re.search(
            r'path\.join\(\s*vendorRoot,\s*targetTriple,\s*"(bin|codex)",\s*'
            r'process\.platform\s*===\s*"win32"\s*\?\s*"codex.exe"\s*:\s*"codex"', source)
        if (not mapping or not layout or
                'require.resolve(`${platformPackage}/package.json`)' not in source or
                'path.join(path.dirname(packageJsonPath), "vendor")' not in source or
                'path.join(__dirname, "..", "vendor")' not in source):
            return kind, None
        packages = json.loads(re.sub(r",\s*}", "}", mapping.group(1)))
        node = _codex_node(path)[1] or shutil.which("node", path=os.environ.get("PATH", ""))
        if not node:
            return kind, None
        argv = [node, "-e", _CODEX_NATIVE_PROBE, str(executable), json.dumps(packages)]
        if runner is None:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=QUICK_CHECK_TIMEOUT,
                                    check=False, shell=False, creationflags=windowless_child_flags())
        else:
            result = runner(argv, cwd=str(executable.parent), text="")
        if result is None or result.returncode != 0:
            return kind, None
        resolved = json.loads(_completed_text(result))
        target = resolved["target"]
        if target not in packages:
            return kind, None
        package_json = resolved.get("package_json")
        # A resolved optional package wins even if its binary is missing. The
        # launcher only falls back when require.resolve itself throws.
        vendor = Path(package_json).parent / "vendor" if package_json else root / "vendor"
        filename = "codex.exe" if target.endswith("windows-msvc") else "codex"
        tree = (vendor / target).resolve()
        if not (tree / layout.group(1) / filename).is_file():
            return kind, None
        return kind, _native_tree_sha256(tree)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return kind, None


def _codex_native_sha256(path: str | None, runner: Any | None = None) -> str | None:
    return _codex_native_identity(path, runner)[1]


def _bridge() -> Any | None:
    try:
        return bridge_config.load()
    except (OSError, ValueError):
        return None


def _server_revision_status(state_root: str, kind: str, caller: str,
                            *, now: float | None = None) -> tuple[int, int]:
    """Count live and stale fixed-name MCP markers without erasing audit state."""
    pattern = re.compile(rf"^{re.escape(kind)}-{caller}-(\d+)\.json$")
    live = stale = 0
    current_time = time.time() if now is None else now
    try:
        entries = list(os.scandir(state_root))
    except OSError:
        return live, stale
    for entry in entries:
        match = pattern.fullmatch(entry.name)
        try:
            is_file = entry.is_file(follow_symlinks=False)
        except OSError:
            continue
        if match is None or not is_file:
            continue
        pid = int(match.group(1))
        marker = store.read_json_or_none(entry.path)
        lease = marker.get("lease_until") if isinstance(marker, dict) else None
        lease_live = (isinstance(lease, (int, float)) and not isinstance(lease, bool)
                      and math.isfinite(float(lease)) and float(lease) > current_time)
        # A stale marker remains on disk for audit.  In particular, neither a
        # dead process nor an expired/legacy lease may inflate live-session
        # counts in doctor output.
        if (not host_platform.process_alive(pid) or not lease_live
                or revision.read_record(entry.path)["code_stale"]):
            stale += 1
        else:
            live += 1
    return live, stale


def _append_stale_sessions(result: dict[str, Any], state_root: str, kind: str,
                           label: str, caller: str) -> None:
    live, stale = _server_revision_status(state_root, kind, caller)
    result["mcp_sessions"][label] = {"live": live, "stale": stale}
    if stale:
        result["stale_clients"].append(f"{label}: {live} live, {stale} stale sessions")


def runtime_revision_status(config_path: str | None = None, *, home: str | None = None) -> dict[str, Any]:
    """Read long-running process revision markers without contacting clients."""
    result: dict[str, Any] = {"worker": None, "stale_clients": [], "mcp_sessions": {}}
    resolved = discover_config(config_path, home=home)
    if resolved:
        try:
            from .orchestration.config import load as load_orchestration_config
            cfg = load_orchestration_config(resolved)
            if cfg.execution_queue_root is not None:
                path = cfg.execution_queue_root / "execution-worker-status.json"
                if path.is_file():
                    result["worker"] = revision.read_record(str(path))
            for caller, label in (("claude", "orchestration (Claude)"),
                                  ("codex", "orchestration (Codex)")):
                _append_stale_sessions(result, str(cfg.state_root), "orchestration-server",
                                       label, caller)
        except (OSError, ValueError):
            pass
    bridge = _bridge()
    if bridge is not None:
        for caller, label in (("claude", "consultation (Claude)"),
                              ("codex", "consultation (Codex)")):
            _append_stale_sessions(result, bridge.state_root, "consultation-server",
                                   label, caller)
    return result


def _executable(name: str, bridge: Any | None) -> str | None:
    from . import preflight
    if name == "gemini" and bridge is None:
        return None
    value = preflight.resolve_executable(bridge, name)
    return (os.path.join(os.path.realpath(os.path.dirname(value)), os.path.basename(value))
            if name == "codex" and os.path.islink(value) else os.path.realpath(value)) if value and os.path.isfile(value) else None


def _normal_digest(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.lower().removeprefix("sha256:")
    return value if value else None


def _local_ollama_models(endpoint: str) -> Any:
    from http.client import HTTPConnection
    from urllib.parse import urlsplit

    from .local_worker import validate_endpoint

    target = urlsplit(validate_endpoint(endpoint))
    connection = HTTPConnection(target.hostname, target.port, timeout=2)
    try:
        connection.request("GET", "/api/tags")
        response = connection.getresponse()
        if response.status == 200:
            return json.loads(response.read()).get("models")
    finally:
        connection.close()
    return None


def _ollama(raw: dict[str, Any], runner: Any | None = None) -> dict[str, Any]:
    executable = shutil.which("ollama")
    endpoint = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
    endpoint = (endpoint if "://" in endpoint else "http://" + endpoint).rstrip("/")
    client_version = _version(executable, runner)
    answer: dict[str, Any] = {"endpoint": endpoint, "path": executable, "sha256": _sha256(executable),
                              "running": False, "client_version": client_version, "version": client_version,
                              "configured_digest": raw.get("gemma_model_digest"),
                              "model_present": "unknown"}
    try:
        with urllib.request.urlopen(endpoint + "/api/version", timeout=2) as reply:
            version = json.loads(reply.read().decode("utf-8")).get("version")
        if isinstance(version, str):
            answer["version"] = version
            answer["running"] = True
    except Exception:
        pass
    configured = _normal_digest(raw.get("gemma_model_digest"))
    if not configured and not answer["running"]:
        return answer
    try:
        if configured:
            with urllib.request.urlopen(endpoint + "/api/tags", timeout=2) as reply:
                models = json.loads(reply.read().decode("utf-8")).get("models", [])
        else:
            models = _local_ollama_models(endpoint)
        if isinstance(models, list):
            digests = {_normal_digest(item.get("digest")) for item in models if isinstance(item, dict)}
            if configured:
                answer["model_present"] = configured in digests
            else:
                answer[OLLAMA_MODELS_FIELD] = sorted(
                    digest for digest in digests if digest and re.fullmatch(r"[a-f0-9]{64}", digest))
    except Exception:
        pass
    return answer


def _merge_ollama(old: dict[str, Any], current: dict[str, Any], *,
                  model_qualified: bool = False) -> dict[str, Any]:
    merged = dict(current)
    if current.get("configured_digest"):
        if not model_qualified:
            for field in OLLAMA_PIN_FIELDS:
                if field in old:
                    merged[field] = old[field]
                else:
                    merged.pop(field, None)
    elif OLLAMA_MODELS_FIELD in old:
        # A failed tags probe leaves the last observed inventory in place.
        merged.setdefault(OLLAMA_MODELS_FIELD, old[OLLAMA_MODELS_FIELD])
    return merged


def _hook_state(home: str) -> dict[str, Any]:
    from .orchestration import gate
    locations = gate.install_paths(home)
    answer: dict[str, Any] = {}
    for client, name in (("claude", "claude_settings"), ("codex", "codex_hooks")):
        present = launcher_exists = False
        try:
            loaded = store.read_json(locations[name])
            entries = loaded.get("hooks", {}).get("PreToolUse", [])
            ours = [item for item in entries if gate._is_ours(item)] if isinstance(entries, list) else []
            present = bool(ours)
            if ours:
                import shlex
                command = " ".join(str(item.get("command", "")) for item in ours[0].get("hooks", []) if isinstance(item, dict))
                launcher_exists = bool(shlex.split(command)) and os.path.isfile(shlex.split(command)[0])
        except (OSError, ValueError, AttributeError):
            pass
        answer[client] = {"path": locations[name], "present": present, "launcher_exists": launcher_exists}
        if client == "codex" and present:
            answer[client]["definition"] = hashlib.sha256(json.dumps(ours[0], sort_keys=True).encode()).hexdigest()
    try:
        answer["codex"]["trust"], answer["codex"]["trusted_hash"] = gate.codex_trust(
            locations["codex_toml"], locations["codex_hooks"])
    except (OSError, ValueError):
        answer["codex"]["trust"] = "unknown"
    # agy discovers PreToolUse hooks from each workspace's `.agents/hooks.json`;
    # there is no stable per-user hook file to inspect.  Do not search a
    # Gemini credential/config directory to manufacture an answer.
    answer["gemini"] = {"path": None, "present": "unknown", "launcher_exists": "unknown",
                         "config": "workspace .agents/hooks.json", "status": "unknown"}
    return answer


def _absolute_paths(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {name: {"path": os.path.expanduser(value), "exists": os.path.exists(os.path.expanduser(value))}
            for name, value in raw.items() if isinstance(value, str) and os.path.isabs(os.path.expanduser(value))}


def _missing_paths(current: dict[str, Any]) -> list[str]:
    """Configured paths a person has to repair. Without a local model, its three are never made."""
    from .orchestration.delegation import NO_WORKER_SENTINEL
    worker = current["paths"].get("worker_executable", {}).get("path", "")
    unused = ({"worker_executable", "worker_state", "local_queue_root"}
              if os.path.basename(worker) == NO_WORKER_SENTINEL else set())
    return [name for name, state in current["paths"].items() if not state["exists"] and name not in unused]


def _codex_hook_trust(current: dict[str, Any], baseline: dict[str, Any] | None) -> str | None:
    """Codex keeps its earlier approval after the hook changes, though it then asks again."""
    hook, before = current["hooks"].get("codex", {}), (baseline or {}).get("hooks", {}).get("codex", {})
    if (hook.get("trust") == "recorded" and before.get("trust") == "recorded" and before.get("definition")
            and hook.get("definition") != before["definition"]
            and hook.get("trusted_hash") == before.get("trusted_hash")):
        return "needs_review"
    return hook.get("trust")


def _newly_trusted(current: dict[str, Any], baseline: dict[str, Any] | None) -> bool:
    """Setup's baseline comes before the person accepts the Codex hook, and losing that later must be noticed."""
    hook = current["hooks"].get("codex", {})
    return bool(baseline is not None and _codex_hook_trust(current, baseline) == "recorded" and hook.get("present")
                and hook.get("launcher_exists") and baseline.get("hooks", {}).get("codex") != hook)


def _codex_default_model(home: str) -> str | None:
    try:
        import tomllib
        parsed = tomllib.loads(Path(home, ".codex", "config.toml").read_text(encoding="utf-8-sig"))
        return parsed.get("model") if isinstance(parsed, dict) and isinstance(parsed.get("model"), str) else None
    except (OSError, ValueError):
        return None


def inventory(config_path: str | None = None, *, home: str | None = None,
              bridge: Any | None = None, runner: Any | None = None,
              providers: frozenset[str] | None = None) -> dict[str, Any]:
    home = _home(home)
    resolved = discover_config(config_path, home=home)
    raw: dict[str, Any] = {}
    if resolved:
        try:
            candidate = store.read_json(resolved)
            raw = candidate if isinstance(candidate, dict) else {}
        except (OSError, ValueError):
            pass
    bridge = _bridge() if bridge is None else bridge
    executables = {name: {"path": _executable(name, bridge)} for name in TRACKED_PEERS
                   if providers is None or name in providers}
    for name, item in executables.items():
        item.update(version=_version(item["path"], runner), sha256=_sha256(item["path"]))
        if name == "codex":
            item["native_kind"], item["native_sha256"] = _codex_native_identity(item["path"], runner)
            uses_node, node = _codex_node(item["path"])
            if uses_node and not node:
                item["runtime_missing"] = "node"
        else:
            item["native_kind"] = "file_v1"
            item["native_sha256"] = item["sha256"] if _is_native_executable(item["path"]) else None
    gems: dict[str, dict[str, Any]] = {}
    for key, field, pin in (("delegate", "gemma_delegate_executable", "gemma_delegate_sha256"),
                            ("validator", "gemma_receipt_validator_executable", "gemma_receipt_validator_sha256")):
        path = raw.get(field)
        path = os.path.expanduser(path) if isinstance(path, str) else None
        digest = _sha256(path)
        gems[key] = {"path": path, "exists": bool(path and os.path.isfile(path)), "sha256": digest,
                     "configured_sha256": raw.get(pin), "pin_matches": bool(digest and digest == raw.get(pin))}
    default_model = _codex_default_model(home) if "codex" in executables else None
    return {"version": 1, "at": time.time(), "config_path": resolved, "executables": executables,
            "ollama": _ollama(raw, runner) if providers is None else {}, "gemma": gems, "paths": _absolute_paths(raw),
            "hooks": _hook_state(home), "codex_default_model": default_model,
            "consumers": _consumer_pins(home)}


def _stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key != "at"}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def _same_executable(current: Any, baseline: Any) -> bool:
    if not isinstance(current, dict) or not isinstance(baseline, dict):
        return current == baseline
    # Round-0 native hashes covered only one file. Upgrade them like a legacy
    # baseline: unchanged paths may be recorded by doctor, moves need new proof.
    upgrading = ("native_kind" not in baseline and
                 current.get("native_kind") in ("file_v1", "vendor_tree_v1"))
    ignored = {"path", "runtime_missing"}
    if current.get("runtime_missing"):
        ignored.update({"version", "native_kind", "native_sha256"})
    # An unavailable probe is no evidence of a version change. Keep comparing
    # every other field, including the hashes and relocation proof below.
    if current.get("version") is None:
        ignored.add("version")
    if upgrading:
        ignored.update({"native_kind", "native_sha256"})
    elif "native_sha256" not in baseline:
        ignored.add("native_sha256")
    if ({key: value for key, value in current.items() if key not in ignored} !=
            {key: value for key, value in baseline.items() if key not in ignored}):
        return False
    if current.get("path") != baseline.get("path"):
        # Uninstalls and unprovable relocations must still hold. In particular,
        # an older baseline cannot prove the payload at a different path.
        return bool(not upgrading and current.get("path") and baseline.get("path") and
                    current.get("version") and current.get("sha256") and
                    current.get("native_kind") == baseline.get("native_kind") == "vendor_tree_v1" and
                    current.get("native_sha256") and baseline.get("native_sha256"))
    return True


def _moved(current: dict[str, Any], baseline: dict[str, Any] | None) -> list[str]:
    if not baseline:
        return []
    return [name for name in current["executables"]
            if _same_executable(current["executables"].get(name), baseline.get("executables", {}).get(name))
            and current["executables"].get(name, {}).get("path") != baseline.get("executables", {}).get(name, {}).get("path")]


def changes(current: dict[str, Any], baseline: dict[str, Any] | None) -> list[str]:
    if not baseline:
        return []
    answer: list[str] = []
    for name in current["executables"]:
        if name == "gemini":
            if not current["executables"][name].get("path"):
                continue
            # Older baselines recorded agy without sending a question.
            if not baseline.get("gemini_qualified"):
                answer.append(name)
                continue
        if name == "codex" and current["executables"].get(name, {}).get("runtime_missing"):
            continue
        if not _same_executable(current["executables"].get(name), baseline.get("executables", {}).get(name)): answer.append(name)
    old_ollama, new_ollama = baseline.get("ollama") or {}, current.get("ollama") or {}
    model_fields = (*OLLAMA_PIN_FIELDS, OLLAMA_MODELS_FIELD)
    if new_ollama.get("configured_digest") and (
            new_ollama.get("configured_digest") != old_ollama.get("configured_digest") or
            (new_ollama.get("model_present") != "unknown" and
             new_ollama.get("model_present") != old_ollama.get("model_present"))):
        answer.append("gemma_model")
    if not new_ollama.get("configured_digest") and (
            old_ollama.get("configured_digest") or
            (OLLAMA_MODELS_FIELD in new_ollama and
             new_ollama[OLLAMA_MODELS_FIELD] != old_ollama.get(OLLAMA_MODELS_FIELD))):
        answer.append("ollama_models")
    if any(new_ollama.get(k) != old_ollama.get(k) for k in set(new_ollama) | set(old_ollama) if k not in model_fields):
        answer.append("ollama")
    for name in ("delegate", "validator"):
        if current["gemma"].get(name) != baseline.get("gemma", {}).get(name): answer.append("gemma_" + name)
    if current.get("paths") != baseline.get("paths"): answer.append("configured_path")
    if current.get("hooks") != baseline.get("hooks"): answer.append("hooks")
    return answer


def _read_baseline(home: str) -> dict[str, Any] | None:
    try:
        value = store.read_json(paths(home)["baseline"])
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _unavailable_versions(current: dict[str, Any]) -> list[str]:
    return [name for name in ("claude", "codex")
            if current["executables"].get(name, {}).get("path")
            and current["executables"][name].get("version") is None]


def _clear_version_probe_failures(home: str, current: dict[str, Any],
                                  baseline: dict[str, Any] | None) -> None:
    """Retire only old unknown-version identities now proven unchanged."""
    if baseline is None:
        return
    from . import qualification
    for name in ("claude", "codex"):
        entry = current["executables"].get(name, {})
        previous = baseline.get("executables", {}).get(name, {})
        if (entry.get("version") is not None and entry.get("version") == previous.get("version")
                and _same_executable(entry, previous)):
            qualification.clear_version_probe_failure(home, name, current)


def _write_baseline(home: str, value: dict[str, Any]) -> None:
    store.secure_mkdir(paths(home)["root"])
    store.atomic_write_json(paths(home)["baseline"], value)


def _same_qualification_identity(component: str, before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Do not bless an executable which changed while its checks were running."""
    from . import qualification
    try:
        return qualification.identity(component, before) == qualification.identity(component, after)
    except (KeyError, TypeError, ValueError):
        return False


def _qualified_passes_still_live(current: dict[str, Any], passed: set[str], *,
                                 config_path: str | None, home: str, bridge: Any | None,
                                 runner: Any, has_baseline: bool,
                                 live_components: set[str] | None = None) -> tuple[set[str], set[str]]:
    """Re-read only at activation time; this guard is shared by foreground doctor."""
    # The first record is not a requalification of a known identity.  Retain
    # the historical first-baseline behaviour; all later activations get the
    # closing identity read below.
    watched = passed & (set(TRACKED_PEERS) | {"gemma"} if has_baseline else {"gemini"})
    if not watched:
        return passed, set()
    try:
        live = inventory(config_path, home=home, bridge=bridge, runner=runner)
    except Exception:
        # A failed closing read is not evidence to activate a changed binary.
        return passed - watched, watched
    invalid: set[str] = set()
    for name in watched:
        components = (({"gemma_model", "gemma_delegate", "gemma_validator"}
                       if live_components is None else
                       {component for component in live_components
                        if component in {"gemma_model", "gemma_delegate", "gemma_validator"}})
                      if name == "gemma" else {name})
        if not all(_same_qualification_identity(component, current, live) for component in components):
            invalid.add(name)
    return passed - invalid, invalid


def _merge_good_baseline(old: dict[str, Any] | None, current: dict[str, Any], passed: set[str],
                         *, live_components: set[str] | None = None) -> dict[str, Any]:
    """Keep a failed changed component at its last good inventory value."""
    if old is None:
        # There is no previous value to preserve.  Omit failed probes so they
        # compare unequal on the next doctor run instead of becoming trusted.
        merged = json.loads(json.dumps(current))
        for name in TRACKED_PEERS:
            if name not in passed:
                merged["executables"].pop(name, None)
        if "gemini" in passed:
            merged["gemini_qualified"] = True
        if "gemma" not in passed:
            merged["ollama"] = {}
            merged["gemma"] = {}
        return merged
    merged = json.loads(json.dumps(old))
    merged["at"] = current["at"]
    # Hook and configured-path changes have no synthetic proof.  Retain an
    # old value when the new one is still under attention, rather than making
    # a passing CLI silently bless an unrelated configuration change.
    for section in ("paths", "hooks", "config_path"):
        if current[section] == old.get(section):
            merged[section] = current[section]
    if _newly_trusted(current, old):
        merged.setdefault("hooks", {})["codex"] = current["hooks"]["codex"]
    merged["codex_default_model"] = current["codex_default_model"]
    for name in TRACKED_PEERS:
        entry = current["executables"].get(name)
        if entry is None:
            continue
        if name in passed:
            merged.setdefault("executables", {})[name] = entry
            if name == "gemini":
                merged["gemini_qualified"] = True
        elif name != "gemini" and _same_executable(entry, old.get("executables", {}).get(name)):
            merged.setdefault("executables", {})[name] = entry
    allowed = live_components
    merged["ollama"] = _merge_ollama(
        old.get("ollama") or {}, current["ollama"],
        model_qualified="gemma" in passed and (allowed is None or "gemma_model" in allowed))
    for name in ("delegate", "validator"):
        component = "gemma_" + name
        if (("gemma" in passed and (allowed is None or component in allowed))
                or current["gemma"][name] == old.get("gemma", {}).get(name)):
            merged.setdefault("gemma", {})[name] = current["gemma"][name]
    return merged


def _run_with_cause(argv: list[str], *, cwd: str, text: str, timeout: int = 20,
                    env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess | None, str | None]:
    try:
        result = subprocess.run(argv, cwd=cwd, input=text.encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=timeout, check=False, shell=False, env=_probe_env(argv[0], env),
                                creationflags=windowless_child_flags())
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "start_error"
    if result is None:
        return None, "start_error"
    if result.returncode != 0:
        return result, "exit_code"
    return result, None


def _run(argv: list[str], *, cwd: str, text: str, timeout: int = 20, env: dict[str, str] | None = None) -> subprocess.CompletedProcess | None:
    result, _ = _run_with_cause(argv, cwd=cwd, text=text, timeout=timeout, env=env)
    return result


_DEFAULT_RUN = _run


def _quick_run(argv: list[str], *, cwd: str, text: str,
               timeout: int = QUICK_CHECK_TIMEOUT,
               env: dict[str, str] | None = None) -> subprocess.CompletedProcess | None:
    """Run the only CLI probes allowed from an executor loop.

    ``inventory`` asks for versions and Node's native-payload resolution.
    Keep these probes independently bounded so a wedged runtime cannot
    consume an executor interval on a cache miss.
    """
    return _run(argv, cwd=cwd, text=text, timeout=min(timeout, QUICK_CHECK_TIMEOUT), env=env)


_DEFAULT_QUICK_RUN = _quick_run


def _probe_attempt(argv: list[str], *, cwd: str, text: str, timeout: int,
                   first_attempt: bool) -> tuple[subprocess.CompletedProcess | None, str | None]:
    runner: Any | None = None
    if first_attempt and _quick_run is not _DEFAULT_QUICK_RUN:
        runner = _quick_run
    elif _run is not _DEFAULT_RUN:
        runner = _run
    if runner is None:
        return _run_with_cause(argv, cwd=cwd, text=text, timeout=timeout)
    try:
        result = runner(argv, cwd=cwd, text=text, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "start_error"
    if result is None:
        return None, "start_error"
    if result.returncode != 0:
        return result, "exit_code"
    return result, None


def _quick_probe_with_retry(argv: list[str], *, cwd: str) -> tuple[subprocess.CompletedProcess | None, str | None]:
    result, cause = _probe_attempt(argv, cwd=cwd, text="", timeout=QUICK_CHECK_TIMEOUT, first_attempt=True)
    if cause is None:
        return result, None
    return _probe_attempt(argv, cwd=cwd, text="", timeout=PROBE_RETRY_TIMEOUT, first_attempt=False)


def _completed_text(result: subprocess.CompletedProcess | None) -> str:
    return result.stdout.decode("utf-8", "replace") if result else ""


def _help_has_flags(path: str | None, runner: Any = _run) -> dict[str, Any]:
    """Free CLI compatibility check.  A missing executable is actionable."""
    if not path:
        return {"ok": False, "missing": ["executable"]}
    uses_node, node = _codex_node(path)
    if uses_node and not node:
        return {"ok": False, "missing": [], "reason": "codex_runtime_missing: node"}
    codex = runner([path, "exec", "--help"], cwd=str(Path(path).parent), text="")
    resume = runner([path, "exec", "resume", "--help"], cwd=str(Path(path).parent), text="")
    text = _completed_text(codex) + "\n" + _completed_text(resume)
    missing = [flag for flag in CODEX_FLAGS if not re.search(re.escape(flag) + r"\b(?!-)", text)]
    return {"ok": bool(codex and resume and codex.returncode == 0 and resume.returncode == 0 and not missing),
            "missing": missing}


_DEFAULT_HELP_HAS_FLAGS = _help_has_flags


def _claude_help_has_flags(path: str | None, runner: Any = _run) -> dict[str, Any]:
    if not path:
        return {"ok": False, "missing": ["executable"]}
    # This free help probe does not inspect login state. Paid requalification
    # below uses claude_task._env(config_dir), which adds the Keychain-only
    # setup token when it launches Claude.
    result = runner([path, "--help"], cwd=str(Path(path).parent), text="")
    text = _completed_text(result)
    missing = [flag for flag in CLAUDE_FLAGS if not re.search(re.escape(flag) + r"\b(?!-)", text)]
    return {"ok": bool(result and result.returncode == 0 and not missing), "missing": missing}


_DEFAULT_CLAUDE_HELP_HAS_FLAGS = _claude_help_has_flags


def _blocking_reason_from_flags(flags: dict[str, Any]) -> dict[str, str] | None:
    if flags.get("ok"):
        return None
    if str(flags.get("reason", "")).startswith("codex_runtime_missing"):
        return {"reason": "provider_runtime_missing"}
    if flags.get("missing") == ["executable"]:
        return {"reason": "provider_missing"}
    return {"reason": "provider_flags_missing"}


def _quick_codex_help(path: str) -> dict[str, str] | None:
    uses_node, node = _codex_node(path)
    if uses_node and not node:
        return {"reason": "provider_runtime_missing"}
    cwd = str(Path(path).parent)
    codex, codex_cause = _quick_probe_with_retry([path, "exec", "--help"], cwd=cwd)
    if codex_cause is not None:
        return {"reason": "provider_probe_failed", "probe": "exec_help", "cause": codex_cause}
    resume, resume_cause = _quick_probe_with_retry([path, "exec", "resume", "--help"], cwd=cwd)
    if resume_cause is not None:
        return {"reason": "provider_probe_failed", "probe": "resume_help", "cause": resume_cause}
    text = _completed_text(codex) + "\n" + _completed_text(resume)
    missing = [flag for flag in CODEX_FLAGS if not re.search(re.escape(flag) + r"\b(?!-)", text)]
    if missing:
        return {"reason": "provider_flags_missing"}
    return None


def _quick_claude_help(path: str) -> dict[str, str] | None:
    cwd = str(Path(path).parent)
    result, cause = _quick_probe_with_retry([path, "--help"], cwd=cwd)
    if cause is not None:
        return {"reason": "provider_probe_failed", "probe": "help", "cause": cause}
    text = _completed_text(result)
    missing = [flag for flag in CLAUDE_FLAGS if not re.search(re.escape(flag) + r"\b(?!-)", text)]
    if missing:
        return {"reason": "provider_flags_missing"}
    return None


def _has_probe_failure(report: dict[str, Any]) -> bool:
    reasons = report.get("blocking_reasons")
    if not isinstance(reasons, dict):
        return False
    return any(isinstance(item, dict) and item.get("reason") == "provider_probe_failed"
               for item in reasons.values())


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_GEMINI_SLUG_RE = re.compile(r"^gemini-[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?$")
_GEMINI_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")
_GEMINI_DISPLAY_EFFORT_RE = re.compile(r"\s*\((?:low|medium|high|xhigh|max)\)\s*$", re.IGNORECASE)


def _split_gemini_effort(slug: str) -> tuple[str, str | None]:
    low = slug.lower()
    for eff in _GEMINI_EFFORT_SUFFIXES:
        suffix = f"-{eff}"
        if low.endswith(suffix) and len(slug) > len(suffix):
            return slug[:-len(suffix)], eff
    return slug, None


def _gemini_probe_env() -> dict[str, str]:
    from .backends import gemini_backend
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "LANG": "C.UTF-8",
        "AGENT_BRIDGE_UNATTENDED": "1",
        "AGENT_BRIDGE_DEPTH": "1",
    }
    for key in ("USER", "LOGNAME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if os.name == "nt":
        for key in (
            "SYSTEMROOT", "SystemRoot", "COMSPEC", "PATHEXT", "WINDIR",
            "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        ):
            if os.environ.get(key):
                env[key] = os.environ[key]
    for banned in gemini_backend.BANNED_GEMINI_ENV_KEYS:
        env.pop(banned, None)
    return env


def _parse_gemini_models_output(text: str) -> dict[str, Any] | None:
    """Parse `agy models` TSV output into the normalized catalog shape."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text.replace("\r", ""))
    seen: set[str] = set()
    models: list[dict[str, Any]] = []
    family_efforts: dict[str, list[str]] = {}
    family_display: dict[str, str] = {}
    for raw_line in cleaned.splitlines():
        if "\t" not in raw_line:
            continue
        slug_raw, display_raw = raw_line.split("\t", 1)
        slug = slug_raw.strip()
        display_name = display_raw.strip()
        if not slug or slug in seen or not _GEMINI_SLUG_RE.fullmatch(slug):
            continue
        seen.add(slug)
        base, eff = _split_gemini_effort(slug)
        if eff is not None:
            models.append({
                "slug": slug,
                "display_name": display_name,
                "supported_reasoning_levels": [{"effort": eff}, {"effort": "default"}],
            })
            efforts = family_efforts.setdefault(base, [])
            if eff not in efforts:
                efforts.append(eff)
            if base not in family_display:
                family_display[base] = _GEMINI_DISPLAY_EFFORT_RE.sub("", display_name).strip()
        else:
            models.append({
                "slug": slug,
                "display_name": display_name,
                "supported_reasoning_levels": [{"effort": "default"}],
            })
    for base, efforts in family_efforts.items():
        if base in seen:
            continue
        models.append({
            "slug": base,
            "display_name": family_display.get(base, base),
            "supported_reasoning_levels": [{"effort": e} for e in efforts] + [{"effort": "default"}],
            "synthesized_family": True,
        })
    return {"models": models} if models else None


def _gemini_model_catalog(path: str | None, runner: Any = _run) -> dict[str, Any] | None:
    """Return None when `agy models` cannot be read, never infer failure."""
    if not path:
        return None
    result = runner([path, "models"], cwd=str(Path(path).parent), text="", env=_gemini_probe_env())
    if not result or result.returncode:
        return None
    return _parse_gemini_models_output(_completed_text(result))


def _model_catalog(path: str | None, runner: Any = _run) -> dict[str, Any] | None:
    """Return None when the free catalog cannot be read, never infer failure."""
    if not path:
        return None
    result = runner([path, "debug", "models"], cwd=str(Path(path).parent), text="")
    if not result or result.returncode:
        return None
    try:
        value = json.loads(_completed_text(result))
    except ValueError:
        return None
    return value if isinstance(value, dict) and isinstance(value.get("models"), list) else None


def admission_model_catalog(*, runner: Any = _run, clock: Any = time.monotonic):
    """Read the configured consultation CLI's catalog, caching successes briefly."""
    cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
    meta_lock = threading.Lock()
    key_locks: dict[tuple[str, str], threading.Lock] = {}

    def catalog(provider: str) -> dict[str, Any] | None:
        if provider not in {"codex", "gemini"}:
            return None
        bridge = _bridge()
        if bridge is None:
            return None
        try:
            configured = bridge.peer(provider).get("executable")
        except (AttributeError, ValueError):
            return None
        if not isinstance(configured, str) or not configured:
            return None
        path = _executable(provider, bridge)
        if not path:
            return None
        cache_key = (provider, path)
        with meta_lock:
            key_lock = key_locks.setdefault(cache_key, threading.Lock())
        with key_lock:
            now = clock()
            cached = cache.get(cache_key)
            if cached is not None and now - cached[0] < 300:
                return cached[1]
            result = _model_catalog(path, runner) if provider == "codex" else _gemini_model_catalog(path, runner)
            if result is not None:
                cache[cache_key] = (clock(), result)
            else:
                cache.pop(cache_key, None)
            return result

    return catalog


def _resolver_catalog(catalog: dict[str, Any] | None) -> dict[str, list[str]] | None:
    """Translate a readable CLI catalog; preserve unknown as unknown."""
    if catalog is None:
        return None
    result: dict[str, list[str]] = {}
    for item in catalog["models"]:
        if not isinstance(item, dict) or not isinstance(item.get("slug"), str):
            continue
        levels = item.get("supported_reasoning_levels")
        result[item["slug"]] = [level["effort"] for level in levels
                                if isinstance(level, dict) and isinstance(level.get("effort"), str)] if isinstance(levels, list) else []
    return result


_RETIREMENT_MESSAGES = {
    "no_eligible_replacement": "There is no eligible replacement model for the configured Codex model.",
    "blocked_by_map": "There is no eligible replacement model for the configured Codex model.",
    "successor_failed_qualification": "There is no eligible replacement model for the configured Codex model.",
    "consent_missing": "Codex model replacement requires requalification consent.",
    "settings_refused": "Codex model replacement settings could not be trusted.",
    "qualification_refused": "Codex model replacement could not be qualified automatically.",
}


def model_retirement_state(cfg: Any, catalog: dict[str, Any] | None, *, state_root: str,
                           home: str | None = None, config_path: str | None = None) -> dict[str, Any]:
    from . import consultation_hold, model_activation, model_resolver
    from .orchestration import autoroute, config as orchestration_config
    models = _resolver_catalog(catalog)
    if models is None:
        return {"state": "unknown"}
    configured = cfg.peer("codex").get("model")
    effort = cfg.peer_reasoning_effort("codex")
    active, source, _ = model_activation.lookup(state_root, lane="consultation", peer="codex",
                                                 configured_model=configured, effort=effort)
    if not configured or active in models:
        return {"state": "ok"}
    if source == "activated" and configured in models:
        return {"state": "ok"}
    try:
        excluded, successors = model_resolver.load_resolver_settings(home=home)
        failures = model_activation.failed_qualification(state_root, lane="consultation", peer="codex",
                                                          configured_model=configured, effort=effort)
        orchestration_path = discover_config(config_path, home=home)
        reserved = ()
        if orchestration_path:
            orchestration = orchestration_config.load(orchestration_path)
            reserved = autoroute.load_policy(str(orchestration.state_root)).reserved_models
        decision = model_resolver.resolve("codex", active, effort, models, reserved, excluded, successors, failures)
    except (OSError, ValueError, TypeError, RecursionError):
        return {"state": "held", "reason": "settings_refused"}
    if decision.action == "candidate":
        try:
            if not consultation_hold.allowed(cfg, home=home):
                return {"state": "held", "reason": "consent_missing"}
        except (OSError, ValueError):
            return {"state": "held", "reason": "consent_missing"}
        return {"state": "candidate", "model": decision.model}
    if decision.action == "keep":
        return {"state": "ok"}
    return {"state": "held", "reason": decision.reason if decision.reason in _RETIREMENT_MESSAGES else "no_eligible_replacement"}


def without_rejected_model(catalog: dict[str, Any] | None, rejected_model: str) -> dict[str, Any] | None:
    if catalog is None:
        return None
    return {**catalog, "models": [item for item in catalog["models"]
                                  if not isinstance(item, dict) or item.get("slug") != rejected_model]}


def note_job_time_rejection(cfg: Any, rejected_model: str, *, home: str | None = None,
                            config_path: str | None = None) -> dict[str, Any]:
    """Evaluate a service rejection with the same retirement eligibility rules."""
    from . import model_activation, model_retirement
    configured = cfg.peer("codex").get("model")
    effort = cfg.peer_reasoning_effort("codex")
    catalog = without_rejected_model(_model_catalog(_executable("codex", cfg)), rejected_model)
    active, source, error = model_activation.lookup(cfg.state_root, lane="consultation", peer="codex",
                                                    configured_model=configured, effort=effort)
    if not error and source == "activated" and active == rejected_model:
        model_activation.clear(cfg.state_root, lane="consultation", peer="codex")
        _audit(_home(home), action="model_activation_cleared", model=active)
    result = model_retirement_state(cfg, catalog, state_root=cfg.state_root, home=home, config_path=config_path)
    model_retirement.write(cfg.state_root, configured_model=configured, effort=effort, state=result)
    if result["state"] != "candidate" and result["state"] != "ok":
        append_attention(home, _RETIREMENT_MESSAGES.get(result.get("reason"), _RETIREMENT_MESSAGES["no_eligible_replacement"]))
    return result


def model_upgrade_state(cfg: Any, catalog: dict[str, Any] | None, *, home: str | None = None,
                        config_path: str | None = None) -> dict[str, Any]:
    from . import model_activation, model_resolver, operator_settings
    from .orchestration import autoroute, config as orchestration_config
    models = _resolver_catalog(catalog)
    if models is None:
        return {"state": "unknown"}
    configured = cfg.peer("codex").get("model")
    effort = cfg.peer_reasoning_effort("codex")
    current, _, error = model_activation.lookup(cfg.state_root, lane="consultation", peer="codex",
                                                configured_model=configured, effort=effort)
    if error or not current or current not in models:
        return {"state": "unknown"}
    try:
        document, reason = operator_settings._read_document(operator_settings.settings_path(home))
        if document is None and reason != operator_settings.REASON_ABSENT:
            return {"state": "unknown"}
        setting = (document or {}).get("auto_upgrade", True)
        if type(setting) is not bool or not setting:
            return {"state": "unknown"}
        excluded, successors = model_resolver.load_resolver_settings(home=home)
        failures = model_activation.failed_qualification(cfg.state_root, lane="consultation", peer="codex",
                                                          configured_model=configured, effort=effort)
        path = discover_config(config_path, home=home)
        reserved = autoroute.load_policy(str(orchestration_config.load(path).state_root)).reserved_models if path else ()
        decision = model_resolver.resolve("codex", current, effort, models, reserved, excluded,
                                          successors, failures, mode="upgrade")
    except (OSError, ValueError, TypeError, RecursionError):
        return {"state": "unknown"}
    if decision.action == "candidate":
        current_version = model_resolver._versioned(current)
        candidate_version = model_resolver._versioned(decision.model)
        if current_version and candidate_version:
            for failed in failures:
                version = model_resolver._versioned(failed)
                if (version and version[0] == current_version[0]
                        and current_version[1] < version[1] <= candidate_version[1]):
                    return {"state": "ineligible", "reason": "successor_failed_qualification"}
        return {"state": "upgrade_candidate", "model": decision.model}
    return {"state": "ineligible", "reason": decision.reason}


def _record_retirement(cfg: Any, catalog: dict[str, Any] | None, home: str | None,
                       config_path: str | None) -> dict[str, Any]:
    from . import model_activation, model_retirement
    result = model_retirement_state(cfg, catalog, state_root=cfg.state_root, home=home, config_path=config_path)
    try:
        configured = cfg.peer("codex").get("model")
        effort = cfg.peer_reasoning_effort("codex")
        models = _resolver_catalog(catalog)
        active, source, error = model_activation.lookup(cfg.state_root, lane="consultation", peer="codex",
                                                        configured_model=configured, effort=effort)
        if models is not None and not error and source == "activated" and active not in models and configured in models:
            model_activation.clear(cfg.state_root, lane="consultation", peer="codex")
            _audit(_home(home), action="model_activation_cleared", model=active)
        if result["state"] in {"ok", "unknown"}:
            # Keep the flight's proposal until its outcome is checked against
            # the latest catalog and settings, even if those have changed.
            from . import qualification
            pending = model_retirement.upgrade_candidate(cfg.state_root, configured_model=configured, effort=effort)
            flight = qualification.flight(_home(home)) if pending else None
            identity = (flight or {}).get("keys", {}).get("codex_model", {}).get("identity", {})
            if (pending and identity.get("identity", {}).get("candidate_model") == pending
                    and identity.get("identity", {}).get("configured_model") == configured
                    and identity.get("identity", {}).get("effort") == effort):
                result = {"state": "upgrade_candidate", "model": pending}
            elif result["state"] == "ok":
                upgrade = model_upgrade_state(cfg, catalog, home=home, config_path=config_path)
                if upgrade["state"] == "upgrade_candidate":
                    result = upgrade
        model_retirement.write(cfg.state_root, configured_model=cfg.peer("codex").get("model"),
                               effort=cfg.peer_reasoning_effort("codex"), state=result)
        if result["state"] == "held":
            append_attention(home, _RETIREMENT_MESSAGES[result["reason"]])
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return result


def _model_check(path: str | None, *, configured_model: str | None,
                 configured_effort: str | None, default_model: str | None,
                 runner: Any = _run, bridge: Any | None = None, home: str | None = None,
                 config_path: str | None = None) -> dict[str, Any]:
    catalog = _model_catalog(path, runner)
    retirement = _record_retirement(bridge, catalog, home, config_path) if bridge else None
    if configured_model and configured_model != "default":
        # ``default_model`` is read from the user's Codex config.toml, but
        # every bridge Codex call runs with --ignore-user-config and, when a
        # model is pinned, passes --model.  A model a newer Codex install wrote
        # to that shared file therefore never reaches a bridge turn, including
        # doctor's own default probe.  Only the pinned model and its effort
        # can break a job.  ("default" is codex_task's spelling of "no -m".)
        # With no pin the check is kept as a conservative one: an unpinned
        # turn runs the CLI's built-in default, which this file does not name.
        default_model = None
    if catalog is None:
        return {"ok": None, "status": "unknown", "reason": "model catalog unreadable"}
    models = {item.get("slug"): item for item in catalog["models"] if isinstance(item, dict) and isinstance(item.get("slug"), str)}
    missing = [model for model in (configured_model, default_model) if model and model not in models]
    if retirement and retirement["state"] == "held":
        reasons = [_RETIREMENT_MESSAGES[retirement["reason"]]]
        if default_model and default_model not in models and default_model != configured_model:
            reasons.append(f"Codex model {default_model} is not available in this CLI's model catalog.")
        if configured_model in models and configured_effort:
            levels = models[configured_model].get("supported_reasoning_levels", [])
            if configured_effort not in {item.get("effort") for item in levels if isinstance(item, dict)}:
                reasons.append(f"Codex model {configured_model} does not support reasoning effort {configured_effort}.")
        return {"ok": False, "status": "needs_you", "reason": " ".join(reasons)}
    if retirement and configured_model in missing:
        state = retirement["state"]
        if state == "candidate":
            if default_model and default_model not in models:
                return {"ok": False, "status": "needs_you", "reason": f"Codex model {default_model} is not available in this CLI's model catalog."}
            return {"ok": None, "status": "pending", "reason": "Codex model replacement is pending qualification."}
        if state in {"ok", "upgrade_candidate"}:
            missing.remove(configured_model)
    unsupported = False
    if configured_model and configured_effort and configured_model in models:
        levels = models[configured_model].get("supported_reasoning_levels", [])
        supported = {item.get("effort") for item in levels if isinstance(item, dict)}
        unsupported = configured_effort not in supported
    if missing:
        return {"ok": False, "status": "needs_you", "reason": f"Codex model {missing[0]} is not available in this CLI's model catalog."}
    if unsupported:
        return {"ok": False, "status": "needs_you", "reason": f"Codex model {configured_model} does not support reasoning effort {configured_effort}."}
    return {"ok": True, "status": "ok"}


def _version_key(value: str) -> tuple[int, ...]:
    match = re.fullmatch(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?", value.strip())
    return tuple(int(part or 0) for part in match.groups()) if match else (0,)


def _consumer_pins(home: str) -> list[dict[str, str]]:
    """Read, never modify, the live newest firm-tools plugin copies."""
    root = Path(home, ".claude", "plugins", "cache")
    answer: list[dict[str, str]] = []
    try:
        marketplaces = [item for item in root.iterdir() if item.is_dir()]
    except OSError:
        return answer
    for marketplace in marketplaces:
        versions = sorted((item for item in (marketplace / "firm-tools").iterdir() if item.is_dir()), key=lambda item: _version_key(item.name), reverse=True) if (marketplace / "firm-tools").is_dir() else []
        if not versions:
            continue
        source = versions[0] / "skills" / "codex-job-runner" / "bridge.py"
        try:
            match = re.search(r"(?m)^\s*PINNED_CODEX_VERSION\s*=\s*['\"]([^'\"]+)['\"]", source.read_text(encoding="utf-8"))
        except OSError:
            continue
        if match:
            pin = match.group(1)
            promotion = source.parent / "upgrade" / "promotion.py"
            try:
                declared = re.search(
                    r"(?m)^[ \t]*MIN_CODEX_VERSION[ \t]*=[ \t]*"
                    r"\(\s*([0-9]+)\s*,\s*([0-9]+)\s*,\s*([0-9]+)\s*,?\s*\)[ \t]*(?:#.*)?$",
                    promotion.read_text(encoding="utf-8"),
                )
            except (OSError, UnicodeError):
                declared = None
            floor = ".".join(declared.groups()) if declared else pin
            answer.append({"name": "firm-tools codex-job-runner", "version": pin, "floor": floor,
                           "source": "platform/firm-claude-plugins", "path": str(source)})
    return answer


def _cli_check_env(name: str, *, claude_config_dir: str | None = None,
                   codex_home: str | None = None) -> dict[str, str]:
    if name == "claude":
        from .execution import claude_task
        return claude_task._env(Path(claude_config_dir) if claude_config_dir else None)
    from . import claude_token, runner
    from .execution import codex_task
    env = runner.scrubbed_env()
    env.update(claude_token.disable_child_env())
    env["CODEX_HOME"] = os.path.expanduser(codex_home) if codex_home else str(codex_task.DEFAULT_CODEX_HOME)
    return env


def _sign_in_checks(current: dict[str, Any], bridge: Any | None,
                    needs: list[str]) -> dict[str, str]:
    from . import health
    from .errors import BrokerError
    states = {}
    for name, entry in current["executables"].items():
        path = entry.get("path")
        if not path or not os.path.isfile(path) or (bridge and not bridge.peer_enabled(name)):
            continue
        try:
            if name == "gemini":
                if bridge is None:
                    continue
                env = health.peer_env(bridge, name)
            else:
                env = _cli_check_env(name, claude_config_dir=current["paths"].get("claude_config_dir", {}).get("path"),
                                     codex_home=bridge.peer("codex").get("codex_home") if bridge else None)
            state = health.auth_status(name, path, env)["state"]
        except (BrokerError, OSError, ValueError):
            state = "unknown"
        states[name] = state
        if state == "not_signed_in":
            needs.append(f"{name.title()} needs you to sign in again. Run setup to do it.")
    return states


def _gemini_check(entry: dict[str, Any], bridge: Any) -> dict[str, Any]:
    from .backends import gemini_backend
    from .errors import BrokerError, ErrorCategory
    expected = entry["path"]
    word = "DRIFT_DOCTOR_WORD"
    schema = {"type": "object", "properties": {"answer": {"type": "string"}},
              "required": ["answer"], "additionalProperties": False}
    try:
        if not entry.get("sha256") or os.path.realpath(gemini_backend._executable(bridge)) != expected:
            return {"ok": False, "reason": "identity_changed_during_check"}
        with tempfile.TemporaryDirectory(prefix="agent-bridge-doctor-") as directory:
            schema_file = os.path.join(directory, "schema.json")
            store.atomic_write_json(schema_file, schema)
            outcome = gemini_backend.run_consultation(
                bridge, prompt=f'Return exactly {word} as the value of "answer".',
                schema_file=schema_file, conversation_id=None, resume=False,
                workspace=directory, attempt_dir=directory,
            )
    except (BrokerError, OSError, ValueError):
        return {"ok": False, "reason": "synthetic_failed"}
    if outcome.category == ErrorCategory.OK:
        ok = outcome.payload == {"answer": word}
        return {"ok": ok, "reason": None if ok else "synthetic_failed", "receipt_id": "gemini-synthetic"}

    # Decide from diagnostics only when there was no successful answer. Keep
    # raw provider output (which can include account details) out of doctor.
    diagnostics = (outcome.raw_stdout + b"\n" + outcome.raw_stderr).decode("utf-8", "replace")
    diagnostic_failure = outcome.category in {ErrorCategory.PEER_NONZERO_EXIT, ErrorCategory.PEER_OUTPUT_MALFORMED}
    refused = outcome.notes.get("tool_use_refused", {}).get("reason")
    if diagnostic_failure or refused in {"unparseable_record", "record_before_init"}:
        if re.search(r"\b(?:resource[_ ]exhausted|429|(?:usage|rate)[ _-]limits?|quota[ _-](?:exceeded|exhausted))\b",
                     diagnostics, re.I):
            return {"ok": None, "reason": "usage_limit"}
        if re.search(r'\b(?:502|503|504|service[_ ]unavailable|econnrefused|econnreset|enotfound|eai_again|'
                     r'network (?:error|unreachable)|(?:failed|unable) to connect|connection (?:refused|reset|timed out)|'
                     r'could not resolve host|no (?:network|internet) connection|fetch failed)\b'
                     r'|"status"\s*:\s*"unavailable"', diagnostics, re.I):
            return {"ok": None, "reason": "unreachable"}
    if outcome.category == ErrorCategory.PEER_TIMEOUT:
        return {"ok": None, "reason": "unreachable"}
    return {"ok": False, "reason": "synthetic_failed"}


def _check_gemini(bridge: Any | None, current: dict[str, Any], checked: dict[str, Any],
                  needs: list[str], no_alert: list[str]) -> bool:
    entry = current["executables"].get("gemini", {})
    if not bridge or not bridge.peer_enabled("gemini") or not entry.get("path"):
        return False
    if checked["sign_in"].get("gemini") == "not_signed_in":
        return False
    result = checked["gemini"] = _gemini_check(entry, bridge)
    if result["ok"] is None:
        why = "has reached its usage limit" if result["reason"] == "usage_limit" else "could not be reached"
        no_alert.append(f"Gemini {why}. The nightly check will try again.")
    elif not result["ok"]:
        needs.append("Gemini changed but its synthetic check failed; repair it and run setup_bridge.py doctor.")
    return result["ok"] is True


def _answer_peer_state(home: str) -> str:
    return os.path.join(paths(home)["root"], "answer-peers.json")


def _read_answer_peer_state(path: str) -> dict[str, Any]:
    state = store.read_json_or_none(path)
    return ({peer: entry for peer, entry in state.items() if isinstance(entry, dict)}
            if isinstance(state, dict) else {})


def record_answer_peer_setup(home: str, specs: dict[str, Any], tested: dict[str, Any]) -> None:
    """Start watching the version and service that passed setup."""
    path = _answer_peer_state(home)
    try:
        with store.file_lock(path + ".lock", timeout=1):
            state = _read_answer_peer_state(path)
            for peer, spec in specs.items():
                if peer in tested:
                    day = state.get(peer, {}).get("day")
                    state[peer] = {"identity": tested[peer], "day": day, "reason": ErrorCategory.OK.value}
                elif not spec["enabled"]:
                    day = state.pop(peer, {}).get("day")
                    if day:
                        state[peer] = {"day": day}
            store.atomic_write_json(path, state)
    except (OSError, ValueError):
        pass  # The nightly check can learn the starting version on its first run.


def _answer_peer_result(peer: str, category: ErrorCategory, checked: dict[str, Any],
                        needs: list[str], no_alert: list[str]) -> str:
    soft = category in (ErrorCategory.PEER_AUTH_FAILURE, ErrorCategory.PEER_PLAN_USED_UP, ErrorCategory.PEER_USAGE_HELD,
                        ErrorCategory.PEER_TEMPORARILY_LIMITED, ErrorCategory.PEER_TIMEOUT)
    ok = None if soft else category is ErrorCategory.OK
    if ok:
        message = f"{peer.capitalize()} changed and its test question passed."
    else:
        prefix = f"{peer.capitalize()} could not pass its check"
        message = f"{prefix} because {answer_peer_check.problem(peer, category)}."
    checked[peer] = {"ok": ok, "reason": None if ok else category.value}
    (needs if ok is False else no_alert).append(message)
    return message


def _check_answer_peers(home: str, bridge: bridge_config.Config | None, checked: dict[str, Any],
                        needs: list[str], no_alert: list[str]) -> list[str]:
    if not isinstance(bridge, bridge_config.Config):
        return []
    path = _answer_peer_state(home)
    enabled = [peer for peer in bridge_config.ANSWER_ONLY_PEERS if bridge.peer_enabled(peer)]
    if not enabled and not os.path.isfile(path):
        return []
    changed = []
    today = time.strftime("%Y-%m-%d")
    try:
        with store.file_lock(path + ".lock", timeout=1):
            previous = _read_answer_peer_state(path)
            state = {peer: {"day": today} for peer, saved in previous.items()
                     if peer not in enabled and saved.get("day") == today}
            for peer in enabled:
                saved = state[peer] = previous.get(peer, {})
                try:
                    info = preflight.check_peer(bridge, peer, enforce_version=False)
                    version, executable = info["observed_version"], info["executable"]
                    identity = {"version": version}
                    service = None
                    if peer == "hermes":
                        service, _, _ = answer_peer_check.hermes_route(bridge, executable)
                        identity["service"] = service
                        choice = operator_settings.peer_client_choice("hermes", home)
                        routes = operator_settings.client_derived_routes(
                            home, legacy=[bridge.raw.get("client_derived_routes", [])])
                        if ("peer" in routes
                                and isinstance(choice, dict) and choice.get("allow") is True
                                and any(key not in choice or choice[key] != value for key, value in service.items())):
                            message = "Hermes changed services, so client questions are paused until you run setup again."
                            no_alert.append(message)
                            if saved.get("paused_service") != service:
                                _audit(home, peer=peer, message=message)
                            saved = {**saved, "paused_service": service}
                    else:
                        grok_backend.require_plan(bridge, executable)
                except (BrokerError, OSError, ValueError) as exc:
                    category = exc.category if isinstance(exc, BrokerError) else ErrorCategory.PEER_SPAWN_FAILURE
                    message = _answer_peer_result(peer, category, checked, needs, no_alert)
                    if saved.get("message") != message:
                        _audit(home, peer=peer, message=message)
                    state[peer] = {**saved, "message": message}
                    continue

                state[peer] = saved
                if identity == saved.get("identity"):
                    category = ErrorCategory(saved.get("reason", ErrorCategory.OK.value))
                    if category is not ErrorCategory.OK:
                        _answer_peer_result(peer, category, checked, needs, no_alert)
                    continue
                if saved.get("day") == today:
                    continue

                changed.append(peer)
                # Spend the nightly turn before starting the CLI, even if
                # the check is interrupted or another doctor starts.
                state[peer] = {**saved, "day": today}
                store.atomic_write_json(path, {**previous, **state})
                category, _ = answer_peer_check.ask(peer, bridge, expected_service=service, expected_version=version)
                message = _answer_peer_result(peer, category, checked, needs, no_alert)
                state[peer].update(identity=identity, reason=category.value, message=message)
                try:
                    _audit(home, peer=peer, message=message)
                except OSError:
                    pass
            if state != previous:
                store.atomic_write_json(path, state)
    except (OSError, ValueError):
        pass
    return changed


def run_cli_check(name: str, entry: dict[str, Any], *, model: str | None = None,
                  default_model: bool = False, claude_config_dir: str | None = None,
                  codex_home: str | None = None, runner: Any = _run) -> dict[str, Any]:
    path = entry.get("path")
    if not path: return {"ok": False, "reason": "executable_missing"}
    with tempfile.TemporaryDirectory(prefix="agent-bridge-doctor-") as directory:
        if name == "claude":
            from . import contract_matrix, model_resolver
            from .execution import claude_task
            target = Path(directory, "doctor-word.txt")
            # Reuse the generation command and its permission mode exactly.
            resolved, _ = model_resolver.resolve_for_lane("claude", model or "sonnet", "low", catalog=None)
            argv = claude_task._command(Path(path), resolved, "low")
            prompt = f"Create exactly {target.name} in the current directory containing the word DRIFT_DOCTOR_WORD."
            result = runner(argv, cwd=directory, text=prompt, env=_cli_check_env(name, claude_config_dir=claude_config_dir))
            ok = bool(result and result.returncode == 0 and target.is_file() and "DRIFT_DOCTOR_WORD" in target.read_text(encoding="utf-8", errors="replace"))
            matrix = contract_matrix.evaluate("claude_execution", argv, {"stdout": result.stdout if result else b""})
            return {"ok": ok, "reason": "permission_mode_auto_write_declined" if not ok else None, "matrix": matrix,
                    "receipt_id": "claude-synthetic"}
        from . import contract_matrix
        from .execution import codex_task
        workspace = Path(directory)
        argv = codex_task._command(Path(path), None if default_model else model, None,
                                  workspace, workspace / "last-message.txt")
        env = _cli_check_env(name, codex_home=codex_home)
        result = runner(argv, cwd=directory, text="Reply with exactly DRIFT_DOCTOR_WORD.", env=env)
        stdout = result.stdout if result else b""
        matrix = contract_matrix.evaluate("codex_execution", argv, {"stdout": stdout})
        thread, _errors, events = codex_task._parse_events(stdout)
        output = result.stdout.decode("utf-8", "replace") if result else ""
        parser_reason = ("codex_turn_failed" if any(event.get("type") == "turn.failed" for event in events)
                         else "codex_missing_thread_id" if not thread else None)
        ok = bool(result and result.returncode == 0 and "DRIFT_DOCTOR_WORD" in output and not parser_reason)
        rejected = bool(default_model and re.search(r"(?:HTTP.?400|not supported|unsupported model|model .* rejected)", output, re.I))
        reason = "default_model_rejected" if rejected else (parser_reason if result and result.returncode == 0 and parser_reason else "synthetic_failed" if not ok else None)
        return {"ok": ok, "reason": reason, "matrix": matrix,
                "output": output[:2000], "receipt_id": "codex-default" if default_model else "codex-synthetic"}


def run_gemma_check(config_path: str, *, home: str | None = None) -> dict[str, Any]:
    from .orchestration.config import load
    from .localq import gemma_child
    evidence = {}
    try:
        cfg = load(config_path)
        if cfg.local_backend != "gemma_certified": return {"ok": True, "receipt_id": "not-applicable"}
        delegate_hash, validator_hash = _sha256(str(cfg.gemma_delegate_executable)), _sha256(str(cfg.gemma_receipt_validator_executable))
        if not delegate_hash or not validator_hash: return {"ok": False, "reason": "configured_file_missing"}
        # A failed probe can own a quarantined endpoint. Keep its operation receipts.
        try:
            root = store.secure_mkdir(os.path.join(paths(home)["root"], "gemma-probes"))
            receipts = tempfile.mkdtemp(prefix="agent-bridge-drift-", dir=root)
        except OSError as exc:
            return {"ok": False, "reason": "diagnostic_receipt_store_unavailable", "errno": exc.errno}
        evidence["receipt_directory"] = receipts
        result = gemma_child.invoke({"job_id": "drift-synthetic", "task_type": "summarize", "input": GEMMA_CHECK_TEXT, "params": {"instruction": ""}}, delegate=str(cfg.gemma_delegate_executable), python=str(cfg.gemma_python_executable), receipt_root=receipts, receipt_validator=str(cfg.gemma_receipt_validator_executable), model_digest=cfg.gemma_model_digest, delegate_sha256=delegate_hash, validator_sha256=validator_hash, timeout=cfg.gemma_timeout_seconds, thinking=cfg.local_model_thinking)
        return {"ok": True, "receipt_id": result.get("invocation_id"), **evidence}
    except Exception as exc:
        return {"ok": False, "reason": str(exc) or type(exc).__name__, **evidence}


def _audit(home: str, **entry: Any) -> None:
    store.secure_mkdir(paths(home)["root"])
    with open(paths(home)["audit"], "a", encoding="utf-8") as handle:
        os.chmod(paths(home)["audit"], 0o600)
        handle.write(json.dumps({"at": time.time(), **entry}, sort_keys=True) + "\n")


def _log_local_model_change(home: str, baseline: dict[str, Any] | None, current: dict[str, Any]) -> None:
    """Record each local model change once. Logging never affects the work."""
    fields = (*OLLAMA_PIN_FIELDS, OLLAMA_MODELS_FIELD)
    new = {key: (current.get("ollama") or {}).get(key) for key in fields}
    old = {key: ((baseline or {}).get("ollama") or {}).get(key) for key in fields}
    try:
        store.secure_mkdir(paths(home)["root"])
        # Every chat runs this check, so read and append under one lock.
        with store.file_lock(paths(home)["attention_lock"], timeout=2.0):
            last = None
            if os.path.exists(paths(home)["audit"]):
                with open(paths(home)["audit"], encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        try:
                            row = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(row, dict) and row.get("action") == "local_model_changed":
                            last = row
            seen = last.get("model") if last is not None and last.get("previous") == old else None
            if (isinstance(seen, dict) and seen.get("configured_digest") == new["configured_digest"]
                    and seen.get(OLLAMA_MODELS_FIELD) == new[OLLAMA_MODELS_FIELD]):
                # Ollama stopping or starting again is not another change.
                pair = (seen.get("model_present"), new["model_present"])
                if pair[0] == pair[1] or pair[1] == "unknown" or pair == ("unknown", True):
                    return
            _audit(home, action="local_model_changed", model=new, previous=old)
    except Exception:  # noqa: BLE001 - a log must never stop the work
        pass


def _background_off(home: str) -> bool:
    """Whether easy setup left background building off, so its settings and hooks are not missing."""
    from . import onboard
    try:
        answers = onboard.read_notes(os.path.join(home, ".agent-bridge", "onboarding", onboard.GUIDED_NOTES))["answers"]
        return answers["automatic_delegation"]["enabled"] is False
    except (OSError, ValueError, KeyError, TypeError):
        return False


def doctor(config_path: str | None = None, *, home: str | None = None, accept_requalified: bool = False,
           force_checks: bool = False, bridge: Any | None = None, runner: Any = _run,
           live_components: set[str] | None = None) -> dict[str, Any]:
    home = _home(home)
    # Inspect the previous record before refreshing it.  Doctor is a repair
    # path, but hiding the stale record it repaired would defeat its warning.
    launcher_python = python_runtime.doctor(home)
    record_failed = python_runtime.record(home=home) is None
    bridge = _bridge() if bridge is None else bridge
    current = inventory(config_path, home=home, bridge=bridge, runner=runner); baseline = _read_baseline(home)
    runtime = runtime_revision_status(config_path, home=home)
    #: Setup already asked for these, or they pass by themselves. They are shown, but raise no alert.
    no_alert: list[str] = []
    needs: list[str] = []; checked: dict[str, Any] = {}; passed: set[str] = set(); changed = changes(current, baseline)
    if record_failed:
        needs.append("launcher_python_record_failed")
    hooks = current["hooks"]
    # The nightly schedule names the usual settings file, so naming that one is not a choice of its own.
    background_off = (current["config_path"] in (None, discover_config(home=home))
                      and not any(hooks[name]["present"] for name in ("claude", "codex")) and _background_off(home))
    if background_off:  # An earlier yes can leave its settings behind.
        current.update(config_path=None, paths={})
    elif not current["config_path"]:
        needs.append("No installed orchestration config was found; pass --config or install the gate, then run setup_bridge.py doctor.")
    worker_revision = runtime.get("worker")
    if not background_off and isinstance(worker_revision, dict) and worker_revision.get("code_stale"):
        needs.append("Execution worker is running stale code; run setup_bridge.py restart-worker after it is idle.")
    stale_clients = runtime.get("stale_clients", [])
    if stale_clients:
        no_alert.append("Stale client-owned MCP servers: " + ", ".join(stale_clients)
                        + ". Restart those sessions or run /reload-plugins.")
    for name in _missing_paths(current):
        needs.append(f"Configured path {name} is missing; repair the orchestration config and run setup_bridge.py doctor.")
    if not background_off and (not hooks["claude"]["present"] or not hooks["claude"]["launcher_exists"]): needs.append("Claude gate hook is missing or its launcher is absent; reinstall the gate hook, then run setup_bridge.py doctor.")
    if background_off:
        pass
    elif not hooks["codex"]["present"] or not hooks["codex"]["launcher_exists"]: needs.append("Codex gate hook is missing or its launcher is absent; reinstall the gate hook, then run setup_bridge.py doctor.")
    elif _codex_hook_trust(current, baseline) != "recorded":
        before = (baseline or {}).get("hooks", {}).get("codex", {}).get("trust")
        (needs if before == "recorded" else no_alert).append("Codex gate hook is not trusted; open Codex /hooks and trust it, then run setup_bridge.py doctor.")
    needs.extend(no_alert)
    selected_live = None if live_components is None else set(live_components)
    to_check = set(TRACKED_PEERS) if baseline is None or force_checks else set(changed) & set(TRACKED_PEERS)
    if selected_live is not None:
        to_check &= selected_live
    runtime_missing = current["executables"]["codex"].get("runtime_missing")
    if runtime_missing:
        needs.append("codex_runtime_missing: node")
        to_check.discard("codex")
    # Nothing below can pass without the program, so say only that it is missing.
    absent = {name for name in ("claude", "codex")
              if not (current["executables"][name].get("path") or current["executables"][name].get("sha256"))}
    for name in sorted(absent):
        needs.append(f"{name.capitalize()} was not found on this computer. Run setup to see how to install it.")
        checked[name] = {"ok": False, "reason": "executable_missing"}
    to_check -= absent
    peer = (lambda name: bridge.peer(name) if bridge else {})
    codex_spec = peer("codex")
    codex_effort = bridge.peer_reasoning_effort("codex") if bridge else None
    checked["sign_in"] = _sign_in_checks(current, bridge, needs)
    signed_out = {name for name, state in checked["sign_in"].items() if state == "not_signed_in"}
    to_check -= signed_out
    # These cost neither quota nor a model turn and deliberately run on every
    # foreground doctor invocation, including when the binary did not change.
    checked["codex_flags"] = _help_has_flags(current["executables"]["codex"].get("path"), runner)
    checked["claude_flags"] = _claude_help_has_flags(current["executables"]["claude"].get("path"), runner)
    for label, result in (("Codex", checked["codex_flags"]), ("Claude", checked["claude_flags"])):
        for flag in result.get("missing", []) if label.lower() not in absent else []:
            needs.append(f"{label} no longer lists required flag {flag}; update the bridge before using this CLI.")
    checked["codex_models"] = _model_check(current["executables"]["codex"].get("path"),
                                             configured_model=codex_spec.get("model"),
                                             configured_effort=codex_effort,
                                             default_model=current.get("codex_default_model"), runner=runner, bridge=bridge, home=home, config_path=config_path)
    if checked["codex_models"].get("ok") is False:
        needs.append(str(checked["codex_models"]["reason"]))
        # The model catalog gates both Codex turns.
        checked["codex"] = {"ok": False, "reason": "model_check_failed"}
        checked["codex_default"] = {"ok": False, "reason": "model_check_failed"}
    checked["consumer_pins"], version_needs = _codex_version_monitor(current, runner)
    needs.extend(version_needs)
    if "gemini" in to_check and _check_gemini(bridge, current, checked, needs, no_alert):
        passed.add("gemini")
    answer_peers_changed = _check_answer_peers(home, bridge, checked, needs, no_alert) if selected_live is None else []
    to_check.discard("gemini")
    for name in sorted(to_check):
        if name == "codex" and (checked["codex_models"].get("ok") is False or checked["codex_models"].get("status") == "pending"):
            checked[name] = {"ok": None, "reason": "model_check_pending"} if checked["codex_models"].get("status") == "pending" else {"ok": False, "reason": "model_check_failed"}
            continue
        claude_dir = current["paths"].get("claude_config_dir", {}).get("path")
        checked[name] = run_cli_check(name, current["executables"][name], model=peer(name).get("model"), claude_config_dir=claude_dir, codex_home=codex_spec.get("codex_home"), runner=runner)
        if checked[name].get("ok"): passed.add(name)
        elif name == "claude": needs.append("Claude Write was declined in permission mode auto or its synthetic check failed; repair Claude permissions and run setup_bridge.py doctor.")
        else: needs.append("Codex changed but its configured-model synthetic check failed; repair it and run setup_bridge.py doctor.")
    if ("codex" in signed_out or runtime_missing or checked["codex_models"].get("ok") is False
            or checked["codex_models"].get("status") == "pending"):
        pass
    elif ("codex" in selected_live if selected_live is not None else
          (baseline is None or "codex" in changed or force_checks)):
        checked["codex_default"] = run_cli_check("codex", current["executables"]["codex"], default_model=True, codex_home=codex_spec.get("codex_home"), runner=runner)
        if checked["codex_default"].get("reason") == "default_model_rejected":
            model = current.get("codex_default_model") or "(unset)"
            needs.append(f"Your Codex default model {model} is rejected by this Codex version; pick another in Codex settings or update Codex.")
            # The executable is not fully qualified while its ordinary default
            # invocation is rejected, even if the bridge-pinned model worked.
            passed.discard("codex")
    gemma_changed = (bool({"gemma_model", "gemma_delegate", "gemma_validator"} & selected_live)
                     if selected_live is not None else
                     baseline is None or bool({"gemma_model", "gemma_delegate", "gemma_validator"} & set(changed)))
    if gemma_changed and current["config_path"]:
        checked["gemma"] = run_gemma_check(current["config_path"], home=home)
        if checked["gemma"].get("ok"): passed.add("gemma")
        else: needs.append("Gemma changed but its synthetic check failed; repair it and run setup_bridge.py doctor.")
    # Qualify then activate.  A foreground doctor needs the same protection as
    # the automatic child: its successful probe proves the identity it ran,
    # not a replacement which appeared halfway through the probe.
    passed, changed_during_checks = _qualified_passes_still_live(
        current, passed, config_path=config_path, home=home, bridge=bridge, runner=runner,
        has_baseline=baseline is not None, live_components=selected_live)
    if changed_during_checks:
        for name in sorted(changed_during_checks):
            checked[name] = {"ok": False, "reason": "identity_changed_during_check"}
            needs.append(f"{name.capitalize()} changed while doctor was checking it; run setup_bridge.py doctor.")
    metadata_refreshed = baseline is not None and any(
        name not in changed and current["executables"].get(name) != baseline.get("executables", {}).get(name)
        for name in ("claude", "codex"))
    if "ollama_models" in changed:
        _log_local_model_change(home, baseline, current)
    retry_gemini = ("gemini" in checked and "gemini" not in passed and baseline is not None
                    and baseline.get("gemini_qualified") and "gemini" not in changed)
    if (baseline is None or passed or metadata_refreshed or retry_gemini or _newly_trusted(current, baseline)
            or {"ollama", "ollama_models"} & set(changed)) and not _unavailable_versions(current):
        merged = _merge_good_baseline(baseline, current, passed, live_components=selected_live)
        if retry_gemini:
            merged.pop("gemini_qualified", None)
        _write_baseline(home, merged)
    # A foreground doctor is the explicit resolution action.  Do not leave a
    # worker holding otherwise qualified jobs on a ten-minute cached diff.
    _quick_cache.clear()
    _clear_version_probe_failures(home, current, baseline)
    needs.extend(_quality_attention(current.get("config_path")))
    from .rulebook import attach as rulebook_attach
    settings = getattr(bridge, "rulebook", {})
    _, rulebook = rulebook_attach.build(settings if isinstance(settings, dict) else {})
    return {"ok": not needs, "inventory": current, "consumers": current.get("consumers", []), "changed": changed + answer_peers_changed, "moved": _moved(current, baseline), "requalified": sorted(passed), "needs_you": needs, "no_alert": no_alert, "checks": checked,
            "rulebook": {key: rulebook[key] for key in ("rulebook_status", "manifest_version", "scan_result")},
            "launcher_python": launcher_python, "runtime_revisions": runtime,
            "changed_during_checks": sorted(changed_during_checks)}


def _quality_attention(config_path: str | None) -> list[str]:
    if not config_path:
        return []
    from .localq import quality
    from .orchestration.config import load
    try:
        cfg = load(config_path)
        return quality.attention(cfg.state_root, cfg.local_backend)
    except (OSError, ValueError):
        return []


def quick_check(config_path: str | None = None, *, home: str | None = None,
                force_refresh: bool = False,
                providers: set[str] | None = None) -> dict[str, Any]:
    """Return the bounded drift check, optionally bypassing its cache.

    A refresh repeats the quick comparison without calling ``doctor``. Runtime
    identity updates are recorded independently; certified model and CLI
    identities still require their usual checks. A provider scope returns only
    the requested hold evidence and its timing.
    """
    home = _home(home)
    resolved = discover_config(config_path, home=home)
    scope = None if providers is None else frozenset(providers)
    key = (resolved, home, scope)
    baseline_path = paths(home)["baseline"]
    try:
        stat = os.stat(baseline_path)
        baseline_stamp: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        baseline_stamp = None
    if force_refresh:
        for other in list(_quick_cache):
            if other[:2] == key[:2]:
                _quick_cache.pop(other, None)
    cached = _quick_cache.get(key)
    if cached and len(cached) == 3 and not force_refresh and cached[1] == baseline_stamp:
        ttl = PROBE_FAILURE_CACHE_SECONDS if _has_probe_failure(cached[2]) else CACHE_SECONDS
        age = time.monotonic() - cached[0]
        if age < ttl:
            return {**cached[2], "cache_age_seconds": max(0.0, age)}
    # This is called from executor loops.  It is intentionally limited to
    # version probes whose per-process timeout is shorter than one interval.
    inventory_scope = {} if scope is None else {"providers": scope}
    current = inventory(resolved, home=home, runner=_quick_run, **inventory_scope)
    baseline = _read_baseline(home)
    version_failures: dict[str, str] = {}
    for name in ("claude", "codex"):
        entry = current.get("executables", {}).get(name)
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not path or entry.get("version"):
            continue
        if name == "codex" and entry.get("runtime_missing"):
            continue
        completed, cause = _probe_attempt(
            [path, "--version"], cwd=str(Path(path).parent), text="",
            timeout=PROBE_RETRY_TIMEOUT, first_attempt=False)
        if cause is not None:
            version_failures[name] = cause
            continue
        parsed = _parse_version_output(_completed_text(completed))
        if parsed:
            entry["version"] = parsed
        else:
            version_failures[name] = "empty_output"
    # A missing comparison point needs operator attention, but is not evidence
    # of drift.  Holding every provider on a fresh install would make it
    # impossible for the bridge to work until someone happened to run doctor.
    names = changes(current, baseline) if baseline else []
    blocking: list[str] = []
    blocking_reasons: dict[str, dict[str, str]] = {}
    for name in ("claude", "codex"):
        if scope is not None and name not in scope:
            continue
        entry = current.get("executables", {}).get(name, {})
        path = entry.get("path")
        if not path:
            blocking.append(name)
            blocking_reasons[name] = {"reason": "provider_missing"}
            continue
        if name == "codex" and entry.get("runtime_missing"):
            blocking.append(name)
            blocking_reasons[name] = {"reason": "provider_runtime_missing"}
            continue
        if not entry.get("version"):
            blocking.append(name)
            blocking_reasons[name] = {
                "reason": "provider_probe_failed",
                "probe": "version",
                "cause": version_failures.get(name, "empty_output"),
            }
            continue
        if name == "claude":
            reason_info = (_quick_claude_help(path)
                           if _claude_help_has_flags is _DEFAULT_CLAUDE_HELP_HAS_FLAGS
                           else _blocking_reason_from_flags(_claude_help_has_flags(path, _quick_run)))
        else:
            reason_info = (_quick_codex_help(path)
                           if _help_has_flags is _DEFAULT_HELP_HAS_FLAGS
                           else _blocking_reason_from_flags(_help_has_flags(path, _quick_run)))
        if reason_info is not None:
            blocking.append(name)
            blocking_reasons[name] = reason_info
    if scope is not None:
        result = {"blocking_changed": blocking, "blocking_reasons": blocking_reasons,
                  "checked_at": time.time()}
        _quick_cache[key] = (time.monotonic(), baseline_stamp, result)
        return {**result, "cache_age_seconds": 0.0}
    # A version change alone is absorbed by the bridge's own requalification
    # and stays quiet.  Each condition below cannot repair itself, so it
    # carries an attention line and therefore a desktop alert.
    attention = (["Run setup_bridge.py doctor once to record a baseline."]
                 if baseline is None else [])
    if not resolved:
        names.append("orchestration_config")
        attention.append("No installed orchestration config was found; install the gate, then run setup_bridge.py doctor.")
    for name in _missing_paths(current):
        names.append(name)
        attention.append(f"Configured path {name} is missing; repair the orchestration config and run setup_bridge.py doctor.")
    for name in current["executables"]:
        if name in names and not current["executables"][name].get("path"):
            attention.append(f"{name.capitalize()} is no longer installed where the bridge found it; reinstall it, then run setup_bridge.py doctor.")
    for key_name in ("delegate", "validator"):
        state = current["gemma"][key_name]
        if state.get("path") and not state.get("pin_matches"):
            names.append("gemma_" + key_name)
            attention.append(f"Gemma {key_name} no longer matches its pinned checksum; repair it and run setup_bridge.py doctor.")
    try:
        from . import qualification
        _clear_version_probe_failures(home, current, baseline)
        for item in qualification.attention(home, _qualification_components({"changed": names, "inventory": current}), current):
            attention.append(_qualification_attention_line(item, baseline))
    except Exception:
        pass
    bridge = _bridge()
    if bridge and "codex" in current.get("executables", {}):
        spec = bridge.peer("codex")
        model_check = _model_check(current["executables"]["codex"].get("path"),
                                   configured_model=spec.get("model"),
                                   configured_effort=bridge.peer_reasoning_effort("codex"),
                                   default_model=current.get("codex_default_model"), runner=_quick_run,
                                   bridge=bridge, home=home, config_path=resolved)
        from . import model_retirement
        if model_retirement.upgrade_candidate(bridge.state_root, configured_model=spec.get("model"),
                                              effort=bridge.peer_reasoning_effort("codex")):
            try:
                scoped = _model_qualification_inventory(bridge, current)
                requalify_on_detect(resolved, {"changed": ["codex_model"], "inventory": scoped}, home=home, bridge=bridge)
            except (OSError, ValueError, TypeError, KeyError, TimeoutError):
                pass
        if model_check.get("status") == "needs_you":
            attention.append(model_check["reason"])
    # Files first: a changed file holds everything, a changed model does not.
    local_blocking = [name for name in ("gemma_delegate", "gemma_validator", "gemma_model") if name in names]
    if "gemma_model" in names:
        attention.append("Gemma model changed. Local work continues, but client-derived jobs wait until the Gemma check passes.")
        _log_local_model_change(home, baseline, current)
    # Ollama itself never holds local work: neither a runtime update nor the
    # runtime being down (Scott, 2026-12-13). A job sent while Ollama is down
    # fails at the worker with its own error instead of waiting here.
    ollama = current.get("ollama", {})
    updates = []
    if "ollama_models" in names:
        _log_local_model_change(home, baseline, current)
        updates.append("Ollama model inventory changed.")
    if baseline is not None and "ollama" in names:
        if (baseline.get("ollama") or {}).get("path") and not ollama.get("path"):
            attention.append("Ollama is no longer on PATH. Restore it to run local jobs.")
        updates.append("Ollama runtime identity changed; local work can continue if the runtime is available.")
    if baseline is not None and ("ollama_models" in names or (
            "ollama" in names and ollama.get("path") and ollama.get("client_version")
            and ollama.get("running"))):
        updated = {**baseline, "ollama": _merge_ollama(baseline.get("ollama") or {}, ollama)}
        try:
            _write_baseline(home, updated)
        except OSError:
            attention.append("Could not record the Ollama runtime identity in the drift baseline.")
    result = {"ok": not names, "changed": sorted(set(names)), "moved": _moved(current, baseline),
              "blocking_changed": blocking, "blocking_reasons": blocking_reasons,
              "local_blocking_changed": local_blocking, "inventory": current,
              "baseline": "missing" if baseline is None else "recorded",
              "attention": attention, "updates": updates, "checked_at": time.time()}
    # A bounded Node probe can fail transiently. Keep the hold for this check,
    # but let the next loop retry if missing native proof is the only difference
    # for a same-path executable. Moves still require proof and remain cached.
    transient_native = False
    for name in ("claude", "codex"):
        entry = current.get("executables", {}).get(name, {})
        previous = (baseline or {}).get("executables", {}).get(name, {})
        if (name in names and entry.get("path") and entry.get("path") == previous.get("path")
                and entry.get("version") == previous.get("version")
                and entry.get("native_sha256") is None and previous.get("native_sha256")
                and _same_executable({**entry, "native_sha256": previous["native_sha256"]}, previous)):
            transient_native = True
    if transient_native:
        _quick_cache.pop(key, None)
    else:
        _quick_cache[key] = (time.monotonic(), baseline_stamp, result)
    return {**result, "cache_age_seconds": 0.0}


AUTO_REQUALIFY_ENV = "AGENT_BRIDGE_AUTO_REQUALIFY"
NO_AUTO_REQUALIFY_ENV = "AGENT_BRIDGE_NO_AUTO_REQUALIFY"


def _qualification_components(status: dict[str, Any]) -> list[str]:
    names = set(status.get("changed", []))
    if "gemini" in names:
        candidate = status.get("inventory")
        if not isinstance(candidate, dict) or not candidate.get("executables", {}).get("gemini", {}).get("path"):
            names.discard("gemini")
    return [name for name in (*TRACKED_PEERS, "codex_model", "gemma_model", "gemma_delegate", "gemma_validator")
            if name in names]


def _qualification_attention_line(item: dict[str, Any], baseline: dict[str, Any] | None) -> str:
    """Make a durable automatic-requalification failure part of quick status."""
    component = str(item["component"])
    old = "previously recorded"
    new = "new identity"
    identity = item.get("identity", {})
    value = identity.get("identity", {}) if isinstance(identity, dict) else {}
    if component in TRACKED_PEERS:
        new = str(value.get("version") or "unknown version")
        old = str((baseline or {}).get("executables", {}).get(component, {}).get("version") or old)
    elif component == "gemma_model":
        new = str(value.get("configured_digest") or "unknown digest")[:16]
        old = str((baseline or {}).get("ollama", {}).get("configured_digest") or old)[:16]
    else:
        new = str(value.get("sha256") or "unknown checksum")[:16]
        name = component.removeprefix("gemma_")
        old = str((baseline or {}).get("gemma", {}).get(name, {}).get("sha256") or old)[:16]
    if item.get("reason") == "admissions_unreadable":
        return f"Automatic requalification for {component} cannot read consultation admissions. Next step: setup_bridge.py doctor."
    if item.get("reason") == "daily_budget_exhausted":
        return (f"Automatic requalification for {component} changed from {old} to {new}. "
                f"The bridge tried automatic requalification, but today's automatic limit for {component if component in TRACKED_PEERS else 'local'} is used up; it will try again tomorrow. "
                "Next step: setup_bridge.py doctor.")
    return (f"Automatic requalification for {component} changed from {old} to {new} did not pass after its allowed attempts. "
            "It tried the existing doctor checks. Next step: setup_bridge.py doctor.")


def _model_qualification_inventory(bridge: Any, current: dict[str, Any]) -> dict[str, Any]:
    from . import model_retirement
    configured = bridge.peer("codex").get("model")
    effort = bridge.peer_reasoning_effort("codex")
    model = model_retirement.candidate(bridge.state_root, configured_model=configured, effort=effort)
    if not model:
        model = model_retirement.upgrade_candidate(bridge.state_root, configured_model=configured, effort=effort)
    if not model:
        raise ValueError("no candidate to qualify")
    return {**current, "codex_model": {"lane": "consultation", "configured_model": configured,
                                       "effort": effort, "candidate_model": model}}


def requalify_on_detect(config_path: str | None, status: dict[str, Any], *, home: str | None = None,
                        spawner: Any | None = None, bridge: Any | None = None) -> dict[str, Any]:
    """Start one detached existing-doctor run when the operator consented.

    This is intentionally a fail-closed scheduling hint.  The queue has
    already applied its drift hold before this function is called.
    """
    # Test and other foreign-config callers must not be able to spend or
    # rewrite qualification state for this process's installed home.  Keep
    # this switch before even looking at qualification state so test runners
    # can turn the scheduling hint off globally and safely.
    if os.environ.get(NO_AUTO_REQUALIFY_ENV) == "1":
        return {"started": False, "reason": "disabled_by_environment"}
    from . import qualification
    actual_home = _home(home)
    if config_path is not None:
        supplied = discover_config(config_path, home=actual_home)
        installed = discover_config(home=actual_home)
        if (supplied is None or installed is None or
                os.path.realpath(supplied) != os.path.realpath(installed)):
            return {"started": False, "reason": "foreign_config"}
    components = _qualification_components(status)
    if not components:
        return {"started": False, "reason": "no_qualifying_change"}
    if not qualification.enabled(actual_home, schedule_path(actual_home)):
        return {"started": False, "reason": "not_enabled"}
    if "codex_model" in components:
        from . import packaged, requalify_consent
        if packaged.enabled():
            try:
                candidate_bridge = bridge or _bridge()
                if not candidate_bridge or requalify_consent.read(candidate_bridge) != "granted":
                    return {"started": False, "reason": "consent_missing"}
            except (OSError, ValueError):
                return {"started": False, "reason": "consent_missing"}
    inventory_value = status.get("inventory")
    if not isinstance(inventory_value, dict):
        return {"started": False, "reason": "inventory_unavailable"}
    try:
        reservation = qualification.reserve(actual_home, components, inventory_value)
    except Exception:
        return {"started": False, "reason": "state_unavailable"}
    from . import model_retirement
    upgrade = bool(bridge and model_retirement.upgrade_candidate(bridge.state_root, configured_model=bridge.peer("codex").get("model"), effort=bridge.peer_reasoning_effort("codex")))
    for skipped in reservation.get("skipped", []):
        if upgrade and skipped.get("component") == "codex_model":
            continue
        if skipped.get("reason") not in {"attempts_exhausted", "daily_budget_exhausted"}:
            continue
        try:
            item = qualification.report_refusal(actual_home, str(skipped["component"]), inventory_value,
                                                str(skipped["reason"]))
            if item and skipped["component"] == "codex_model" and skipped["reason"] == "attempts_exhausted":
                append_attention(actual_home, _RETIREMENT_MESSAGES["no_eligible_replacement"])
        except Exception:
            pass
    if not reservation.get("started"):
        return reservation
    program = [sys.executable, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "setup_bridge.py")),
               "doctor", "--requalify-only", "--quiet"]
    if config_path:
        program += ["--config", config_path]
    env = {**os.environ, AUTO_REQUALIFY_ENV: "1", "HOME": actual_home}
    try:
        if spawner is None:
            kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                                      "stderr": subprocess.DEVNULL, "close_fds": True, "env": env}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
            else:
                kwargs["start_new_session"] = True
            child = subprocess.Popen(program, shell=False, **kwargs)
        else:
            child = spawner(program, env=env)
        qualification.set_flight_pid(actual_home, int(child.pid))
        return {**reservation, "pid": int(child.pid)}
    except Exception:
        # The attempt was recorded before the spawn as promised.  It did not
        # spend a provider turn, but remains conservatively eligible only
        # through the normal backoff path.
        try:
            finished = qualification.finish(actual_home, set())
            if not upgrade and any(item.get("component") == "codex_model" for item in finished.get("attention", [])):
                append_attention(actual_home, _RETIREMENT_MESSAGES["no_eligible_replacement"])
        except Exception:
            pass
        return {"started": False, "reason": "spawn_failed"}


def _consultation_matrix(component: str, cfg: Any, candidate: dict[str, Any], *,
                         model_override: str | None = None) -> dict[str, Any] | None:
    """Run the real consultation adapter and evaluate that invocation's evidence."""
    from . import contract_matrix
    from .backends import claude_backend, codex_backend
    from .errors import ErrorCategory
    backend = claude_backend if component == "claude" else codex_backend
    expected = candidate.get("executables", {}).get(component, {}).get("path")
    if not expected or os.path.realpath(backend._executable(cfg)) != os.path.realpath(expected):
        return None
    schema = {"type": "object", "properties": {"answer": {"type": "string"}},
              "required": ["answer"], "additionalProperties": False}
    with tempfile.TemporaryDirectory(prefix="agent-bridge-consultation-check-") as directory:
        if component == "claude":
            outcome = backend.run_consultation(cfg, prompt='Return {"answer":"ok"}.', schema=schema,
                                               session_id=str(uuid.uuid4()), resume=False, workspace=directory)
        else:
            schema_file = os.path.join(directory, "schema.json")
            store.atomic_write_json(schema_file, schema)
            outcome = backend.run_consultation(cfg, prompt='Return {"answer":"ok"}.', schema_file=schema_file,
                                               thread_id=None, workspace=directory, attempt_dir=directory,
                                               **({"model_override": model_override} if model_override is not None else {}))
        if outcome.category != ErrorCategory.OK:
            return None
        return contract_matrix.evaluate(f"{component}_consultation", outcome.argv,
                                        {"stdout": outcome.raw_stdout, "last_message": outcome.raw_last_message})


def _decide_upgrade(cfg: Any, inventory_value: dict[str, Any], outcome: dict[str, Any],
                    *, home: str, config_path: str | None = None) -> None:
    from . import config, model_activation, model_retirement, qualification, registry
    with registry.admission_gate(cfg):
        latest = config.load(cfg.path)
        if os.path.realpath(latest.state_root) != os.path.realpath(cfg.state_root):
            return
        cfg = latest
        configured = cfg.peer("codex").get("model")
        effort = cfg.peer_reasoning_effort("codex")
        candidate = model_retirement.upgrade_candidate(cfg.state_root, configured_model=configured, effort=effort)
        if not candidate or outcome.get("candidate_model") != candidate:
            return
        scoped = _model_qualification_inventory(cfg, inventory_value)
        if outcome.get("qualification_key") != qualification.key("codex_model", scoped):
            return
        if outcome.get("passed"):
            path = inventory_value.get("executables", {}).get("codex", {}).get("path")
            state = model_upgrade_state(cfg, _model_catalog(path), home=home, config_path=config_path)
            if state.get("state") == "unknown":
                return
            if state.get("state") == "upgrade_candidate":
                if state.get("model") != candidate:
                    return
                model_activation.activate(cfg.state_root, lane="consultation", peer="codex", configured_model=configured,
                                          effort=effort, active_model=candidate, trigger="upgrade",
                                          qualification_key=outcome["qualification_key"])
                _audit(home, action="model_upgrade_activated", model=candidate, qualification_key=outcome["qualification_key"])
            elif state.get("state") == "ineligible":
                model_activation.record_failure(cfg.state_root, lane="consultation", peer="codex", configured_model=configured,
                                                effort=effort, model=candidate)
                _audit(home, action="model_upgrade_failed", model=candidate)
            else:
                return
        else:
            model_activation.record_failure(cfg.state_root, lane="consultation", peer="codex", configured_model=configured,
                                            effort=effort, model=candidate)
            _audit(home, action="model_upgrade_failed", model=candidate)
        model_retirement.write(cfg.state_root, configured_model=configured, effort=effort, state={"state": "ok"})


def automatic_requalify_child(config_path: str | None = None, *, home: str | None = None) -> dict[str, Any]:
    """Run by the detached child, using exactly the normal doctor checks."""
    from . import consultation_admission, packaged, qualification, requalify_consent
    actual_home = _home(home)
    active = qualification.flight(actual_home)
    if not active:
        return {"ok": False, "needs_you": [], "automatic": "no_flight"}
    selected = set(active.get("components", []))
    report = doctor(config_path, home=actual_home, live_components=selected - {"codex_model"})
    requalified = set(report.get("requalified", []))
    passed = {name for name in selected - {"codex_model"} if name in requalified or
              (name in {"gemma_model", "gemma_delegate", "gemma_validator"} and "gemma" in requalified)}
    candidate = report.get("inventory", {})
    checks = report.get("checks", {})
    signed_out = {name for name, state in checks.get("sign_in", {}).items() if state == "not_signed_in"}
    deferred: set[str] = set()
    if "gemini" in selected:
        expected = active.get("keys", {}).get("gemini", {}).get("identity")
        gemini = candidate.get("executables", {}).get("gemini", {})
        if expected != qualification.identity("gemini", candidate):
            passed.discard("gemini")
            deferred.add("gemini")
        elif ("gemini" in signed_out or not gemini.get("path")
              or checks.get("gemini", {}).get("reason") in {"usage_limit", "unreachable"}):
            deferred.add("gemini")
        elif "gemini" not in checks:
            # A nightly run can finish this same qualification before the
            # detached child picks up its reservation.
            baseline = _read_baseline(actual_home)
            if (baseline and baseline.get("gemini_qualified")
                    and expected == qualification.identity("gemini", baseline)):
                passed.add("gemini")
    matrices: dict[str, dict[str, Any]] = {}
    bridge = _bridge()
    for name in (selected & {"claude", "codex"}) - signed_out:
        if packaged.enabled():
            try:
                if not bridge or requalify_consent.read(bridge) != "granted":
                    continue
            except (OSError, ValueError):
                continue
        outcomes: dict[str, Any] = {}
        execution = report.get("checks", {}).get(name, {}).get("matrix")
        if isinstance(execution, dict):
            outcomes[f"{name}_execution"] = execution
        try:
            reserved = active.get("keys", {}).get(name, {}).get("identity")
            if name in passed and bridge and reserved == qualification.identity(name, candidate):
                consultation = _consultation_matrix(name, bridge, candidate)
                if consultation is not None:
                    outcomes[f"{name}_consultation"] = consultation
        except Exception:
            pass
        matrices[name] = outcomes
        expected = {f"{name}_execution", f"{name}_consultation"}
        if set(outcomes) != expected or any(value.get("admissible") is not True for value in outcomes.values()):
            passed.discard(name)
    upgrade_flight = False
    if "codex_model" in selected and bridge and "codex" not in signed_out:
        try:
            from . import model_retirement
            upgrade_flight = bool(model_retirement.upgrade_candidate(bridge.state_root,
                configured_model=bridge.peer("codex").get("model"), effort=bridge.peer_reasoning_effort("codex")))
            if not packaged.enabled() or requalify_consent.read(bridge) == "granted":
                from . import model_qualification
                scoped = _model_qualification_inventory(bridge, candidate)
                detail = active.get("keys", {}).get("codex_model", {})
                if detail.get("identity") == qualification.identity("codex_model", scoped):
                    scope = scoped["codex_model"]
                    result = _consultation_matrix("codex", bridge, candidate, model_override=scope["candidate_model"])
                    success = isinstance(result, dict) and result.get("admissible") is True
                    model_qualification.write(bridge.state_root, configured_model=scope["configured_model"],
                                              effort=scope["effort"], candidate_model=scope["candidate_model"],
                                              passed=success, qualification_key=detail["key"])
                    if success:
                        passed.add("codex_model")
                    if upgrade_flight:
                        _decide_upgrade(bridge, candidate, {"candidate_model": scope["candidate_model"],
                                        "qualification_key": detail["key"], "passed": success},
                                        home=actual_home, config_path=config_path)
        except Exception:
            pass
    try:
        finished = qualification.finish(actual_home, passed, matrix_outcomes=matrices, deferred=deferred)
        if not upgrade_flight and any(item.get("component") == "codex_model" for item in finished.get("attention", [])):
            append_attention(actual_home, _RETIREMENT_MESSAGES["no_eligible_replacement"])
        for name in passed & (set(matrices) | {"gemini"}):
            if not bridge or not consultation_admission.activate(
                    actual_home, bridge.state_root, name, candidate,
                    lambda: inventory(config_path, home=actual_home, bridge=bridge)):
                passed.discard(name)
        binary_passed = passed - {"codex_model"}
        if binary_passed:
            _audit(actual_home, action="automatic_requalification", components=sorted(binary_passed), result="passed")
            try:
                from .orchestration.config import load as load_orchestration_config
                from .orchestration.execution_worker import _request_drift_refresh
                cfg = load_orchestration_config(config_path or str(report["inventory"].get("config_path")))
                _request_drift_refresh(cfg.execution_queue_root)
            except Exception:
                # The baseline was already atomically recorded. A later
                # bounded quick check still lifts the hold, so never undo it.
                pass
    except Exception:
        pass
    if bridge:
        try:
            from . import consultation_hold
            consultation_hold.refresh(bridge)
        except Exception:
            pass
    return {**report, "automatic": True, "automatic_passed": sorted(passed)}


def scheduled_baseline(config_path: str | None = None, *, home: str | None = None,
                       bridge: Any | None = None, runner: Any = _run,
                       nightly: bool = False) -> dict[str, Any]:
    """Seed the baseline using the free checks.

    A first nightly run also checks sign-in and qualifies Gemini. The setup
    and upgrade callers only seed the baseline.
    """
    home = _home(home)
    baseline = _read_baseline(home)
    if baseline is not None:
        return {"ok": True, "baseline": "recorded", "recorded": False,
                "needs_you": [], "checks": {}}
    bridge = _bridge() if bridge is None else bridge
    current = inventory(config_path, home=home, bridge=bridge, runner=runner)
    peer = (lambda name: bridge.peer(name) if bridge else {})
    checks = {
        "codex_flags": _help_has_flags(current["executables"]["codex"].get("path"), runner),
        "claude_flags": _claude_help_has_flags(current["executables"]["claude"].get("path"), runner),
        "codex_models": _model_check(
            current["executables"]["codex"].get("path"),
            configured_model=peer("codex").get("model"),
            configured_effort=bridge.peer_reasoning_effort("codex") if bridge else None,
            default_model=current.get("codex_default_model"), runner=runner, bridge=bridge, home=home, config_path=config_path),
        "gemma_pins": {
            name: state.get("pin_matches")
            for name, state in current.get("gemma", {}).items()
        },
    }
    needs: list[str] = []
    if not checks["codex_flags"].get("ok"):
        needs.append(checks["codex_flags"].get("reason") or "Codex free flag check failed; repair or update Codex, then run setup_bridge.py doctor.")
    if not checks["claude_flags"].get("ok"):
        needs.append("Claude free flag check failed; repair or update Claude, then run setup_bridge.py doctor.")
    if checks["codex_models"].get("ok") is False:
        needs.append(str(checks["codex_models"].get("reason", "Codex free model catalog check failed.")))
    for name, state in current.get("gemma", {}).items():
        if state.get("path") and not state.get("pin_matches"):
            needs.append(f"Gemma {name} pin does not match; repair the configured pin, then run setup_bridge.py doctor.")
    ready = not needs and not _unavailable_versions(current)
    no_alert: list[str] = []
    passed: set[str] = set()
    if nightly:
        checks["sign_in"] = _sign_in_checks(current, bridge, needs)
        _check_answer_peers(home, bridge, checks, needs, no_alert)
        if _check_gemini(bridge, current, checks, needs, no_alert):
            passed, changed = _qualified_passes_still_live(
                current, {"gemini"}, config_path=config_path, home=home, bridge=bridge,
                runner=runner, has_baseline=False)
            if changed:
                checks["gemini"] = {"ok": False, "reason": "identity_changed_during_check"}
                needs.append("Gemini changed while doctor was checking it; run setup_bridge.py doctor.")
    if ready:
        # The other rows are the free baseline. Only Gemini needs live proof
        # to enter this initial record.
        seeded = _merge_good_baseline(None, current, passed | {"claude", "codex", "gemma"})
        _write_baseline(home, seeded)
        _quick_cache.clear()
    return {"ok": not needs, "baseline": "recorded" if ready else "missing", "recorded": ready,
            "inventory": current, "needs_you": needs, "no_alert": no_alert, "checks": checks,
            "requalified": sorted(passed) if ready else []}


SCHEDULE_LABEL = "com.agent-bridge.drift-doctor"


class ScheduleBusy(OSError):
    """Stopping now could leave Codex half installed."""

    def __init__(self) -> None:
        super().__init__("The nightly check is busy and may be updating Codex, so it was left on. Try again in a few minutes.")


def schedule_path(home: str | None = None) -> str:
    return os.path.join(_home(home), "Library", "LaunchAgents", SCHEDULE_LABEL + ".plist")


def _windows_task_name(sid: str) -> str:
    return f"\\Agent Bridge Nightly Check ({sid})"


def _windows_schedule_user() -> str:
    from .session_messaging import account

    return account.current()


def schedule_location(home: str | None = None) -> str:
    if sys.platform == "win32":
        return _windows_task_name(_windows_schedule_user())
    return schedule_path(home)


def _windows_system_dir() -> Path:
    from .session_messaging.win_sandbox import windows_folder

    return windows_folder() / "System32"


def _windows_system_run(program: Path, *args: str, timeout: int = 10) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([str(_windows_system_dir() / program), *args],
                              stdin=subprocess.DEVNULL, capture_output=True, shell=False,
                              timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"{program.name} did not respond.") from exc


def _windows_powershell(script: str, *, timeout: int = 10) -> subprocess.CompletedProcess:
    program = Path("WindowsPowerShell", "v1.0", "powershell.exe")
    command = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return _windows_system_run(program, "-NoProfile", "-NonInteractive", "-EncodedCommand", command,
                               timeout=timeout)


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _windows_read_task(name: str) -> tuple[bytes | None, bool]:
    # The scheduler API distinguishes a missing task from access denied without
    # relying on localized schtasks output. Transfer XML without a console code page.
    result = _windows_powershell(r"""
$ErrorActionPreference = 'Stop'
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$folder = $service.GetFolder('\')
try {
    $task = $folder.GetTask(""" + _powershell_literal(name) + r""")
} catch {
    if ($_.Exception.GetBaseException().HResult -eq -2147024894) { exit 3 }
    throw
}
[Console]::WriteLine([int]$task.State)
[Console]::Write([Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($task.Xml)))
""")
    if result.returncode == 3:
        return None, False
    if result.returncode == 0:
        state, _, xml = result.stdout.partition(b"\n")
        state = state.strip()
        if state in {b"0", b"1", b"2", b"3", b"4"} and xml.strip():
            try:
                # Task Scheduler's state values 2 and 4 mean queued and running.
                return b"\xff\xfe" + base64.b64decode(xml.strip(), validate=True), state in {b"2", b"4"}
            except binascii.Error:
                pass
    raise OSError("Windows could not read the nightly check task.")


def read_schedule(home: str | None = None) -> bytes | None:
    if sys.platform == "win32":
        return _windows_read_task(schedule_location(home))[0]
    from . import onboard

    return onboard._bytes(schedule_path(home))


_TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_TASK_NS = {"": _TASK_NAMESPACE}
# Task Scheduler may include these defaults when exporting a task again.
_TASK_DEFAULTS = {
    "CalendarTrigger": {"Enabled": "true", "RandomDelay": "PT0S", "ExecutionTimeLimit": "PT72H"},
    "Principal": {"RunLevel": "LeastPrivilege"},
    "Settings": {"AllowHardTerminate": "true", "AllowStartOnDemand": "true",
                 "AllowDemandStart": "true", "MultipleInstancesPolicy": "IgnoreNew",
                 "Enabled": "true", "Hidden": "false", "Priority": "7", "WakeToRun": "false",
                 "RunOnlyIfIdle": "false", "RunOnlyIfNetworkAvailable": "false",
                 "UseUnifiedSchedulingEngine": "false", "DisallowStartOnRemoteAppSession": "false"},
    "IdleSettings": {"Duration": "PT10M", "WaitTimeout": "PT1H",
                     "StopOnIdleEnd": "true", "RestartOnIdle": "false"},
}
_TASK_DESCRIPTION = "Agent Bridge schedule "


def _windows_task(python: str, folder: str, settings: str | None, sid: str) -> ET.Element:
    program = [os.path.join(folder, "setup_bridge.py"), "doctor", "--requalify-only", "--scheduled", "--quiet"]
    if settings is not None:
        program += ["--config", settings]
    arguments = subprocess.list2cmdline(program)
    inputs = json.dumps([python, folder, arguments, sid]).encode("ascii")
    description = _TASK_DESCRIPTION + store.sha256_bytes(inputs) + " " + json.dumps(settings)

    # The default namespace applies to the whole serialized XML document.
    task = ET.Element("Task", {"version": "1.2", "xmlns": _TASK_NAMESPACE})
    info = ET.SubElement(task, "RegistrationInfo")
    ET.SubElement(info, "Description").text = description
    ET.SubElement(info, "URI").text = _windows_task_name(sid)
    trigger = ET.SubElement(ET.SubElement(task, "Triggers"), "CalendarTrigger")
    ET.SubElement(trigger, "StartBoundary").text = "2020-01-01T03:30:00"
    # Windows requires a boundary or indefinite repetition for missed runs.
    ET.SubElement(trigger, "EndBoundary").text = "9999-01-01T00:00:00"
    ET.SubElement(trigger, "Enabled").text = "true"
    ET.SubElement(ET.SubElement(trigger, "ScheduleByDay"), "DaysInterval").text = "1"
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="AgentBridge")
    ET.SubElement(principal, "UserId").text = sid
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
    options = ET.SubElement(task, "Settings")
    for key, value in {
        "MultipleInstancesPolicy": "IgnoreNew", "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false", "StartWhenAvailable": "true",
        "WakeToRun": "false", "ExecutionTimeLimit": "PT1H",
    }.items():
        ET.SubElement(options, key).text = value
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="AgentBridge"), "Exec")
    ET.SubElement(action, "Command").text = python
    ET.SubElement(action, "Arguments").text = arguments
    ET.SubElement(action, "WorkingDirectory").text = folder
    return task


def _task_shape(element: ET.Element) -> tuple:
    """Compare task definitions after XML formatting and default-value changes."""
    name = element.tag.removeprefix("{" + _TASK_NAMESPACE + "}")
    defaults = _TASK_DEFAULTS.get(name, {})
    attrs = dict(element.attrib)
    if name == "Task":
        attrs.pop("version", None)  # Scheduler can upgrade the schema on export.
    children = []
    for child in element:
        shape = _task_shape(child)
        tag, attrs_child, value, descendants = shape
        if not attrs_child and not descendants and (
                (tag in defaults and value == defaults[tag])
                or (name == "Settings" and tag == "IdleSettings" and not value)):
            continue
        children.append(shape)
    return name, sorted(attrs.items()), (element.text or "") if not len(element) else "", sorted(children)


class ScheduleEdited(ValueError):
    def __init__(self) -> None:
        super().__init__("The nightly check schedule was left alone because it was edited.")


def _windows_schedule_settings(content: bytes, sid: str) -> str | None:
    try:
        task = ET.fromstring(content)
        description = task.findtext("RegistrationInfo/Description", "", _TASK_NS)
        python = task.findtext("Actions/Exec/Command", "", _TASK_NS)
        folder = task.findtext("Actions/Exec/WorkingDirectory", "", _TASK_NS)
        if description.startswith(_TASK_DESCRIPTION) and os.path.isabs(python) and os.path.isabs(folder):
            _, _, saved = description[len(_TASK_DESCRIPTION):].partition(" ")
            settings = json.loads(saved)
            if settings is None or (isinstance(settings, str) and os.path.isabs(settings)):
                expected = ET.fromstring(ET.tostring(_windows_task(python, folder, settings, sid)))
                if _task_shape(task) == _task_shape(expected):
                    return settings
    except (ET.ParseError, ValueError) as exc:
        raise ScheduleEdited from exc
    raise ScheduleEdited


def existing_schedule(content: bytes) -> str | None:
    """The settings named by an unedited task, even if its checkout is gone."""
    if sys.platform == "win32":
        return _windows_schedule_settings(content, _windows_schedule_user())
    data = plistlib.loads(content)
    program = data.get("ProgramArguments") if isinstance(data, dict) else None
    if isinstance(program, list) and len(program) in {6, 8} and all(isinstance(arg, str) for arg in program):
        python, script = program[:2]
        check_flag = program[3]
        settings = program[7] if len(program) == 8 else None
        if (os.path.isabs(python) and os.path.isabs(script) and os.path.basename(script) == "setup_bridge.py"
                and check_flag in {"--requalify-only", "--update"}
                and (settings is None or os.path.isabs(settings))
                and any(content == schedule_contents(python, script, settings, check_flag=check_flag, legacy=legacy)
                        for legacy in (False, True))):
            return settings
    raise ValueError("Unrecognized nightly check schedule")


class ScheduleNoPythonw(OSError):
    def __init__(self) -> None:
        super().__init__("The nightly check can't be set up because pythonw.exe is missing.")


def _install_windows_schedule(config_path: str | None, home: str | None) -> str:
    python = Path(sys.executable).absolute().with_name("pythonw.exe")
    if not python.is_file():
        raise ScheduleNoPythonw
    sid = _windows_schedule_user()
    name = _windows_task_name(sid)
    settings = discover_config(config_path, home=home)
    definition = _windows_task(str(python), bridge_config.REPO_ROOT, settings, sid)
    # Close the XML file before schtasks opens it, including on Windows.
    with tempfile.TemporaryDirectory(prefix="agent-bridge-task-") as temp:
        xml = Path(temp) / "nightly.xml"
        ET.ElementTree(definition).write(xml, encoding="utf-16", xml_declaration=True)
        original, busy = _windows_read_task(name)
        if original is not None:
            _windows_schedule_settings(original, sid)
            if busy:
                raise ScheduleBusy
        result = _windows_system_run(Path("schtasks.exe"), "/create", "/tn", name,
                                     "/xml", str(xml), *(["/f"] if original is not None else []))
        if result.returncode != 0:
            raise OSError("Windows could not register the nightly check task.")
    return name


def _remove_windows_schedule() -> bool:
    sid = _windows_schedule_user()
    name = _windows_task_name(sid)
    content, busy = _windows_read_task(name)
    if content is None:
        return False
    _windows_schedule_settings(content, sid)
    if busy:
        raise ScheduleBusy
    if _windows_system_run(Path("schtasks.exe"), "/delete", "/tn", name, "/f").returncode != 0:
        raise OSError("Windows could not remove the nightly check task.")
    return True


def _schedule_launchctl(path: str, *, remove: bool = False) -> dict[str, Any]:
    from .orchestration import delegation
    if sys.platform != "darwin": return {"status": "unsupported_platform"}
    if remove:
        result = delegation.deactivate_launch_agent(path, apply=True, label=SCHEDULE_LABEL, finish=b"--update")
        if result["status"] == "running":
            raise ScheduleBusy
    else:
        result = delegation.activate_launch_agent(path, apply=True, label=SCHEDULE_LABEL)
    expected = {"deactivated", "already_inactive"} if remove else {"activated", "already_active"}
    if result["status"] not in expected:
        raise OSError(f"Nightly check service: {result['status']}")
    return result


def schedule_contents(python: str, script: str, config_path: str | None, *,
                      check_flag: str = "--requalify-only", legacy: bool = False) -> bytes:
    program = [python, script, "doctor", check_flag, "--scheduled", "--quiet"]
    if config_path:
        program += ["--config", config_path]
    content = plistlib.dumps({"Label": SCHEDULE_LABEL, "ProgramArguments": program, "RunAtLoad": True,
                              "StartCalendarInterval": {"Hour": 3, "Minute": 30}, "ProcessType": "Background"})
    if legacy:
        return content
    # Paths and arguments vary even in files that doctor wrote. Cover those
    # fields too, so easy setup can spot hand edits to them.
    marker = f"\n<!-- Agent Bridge schedule {store.sha256_bytes(content)} -->".encode("ascii")
    return content.replace(b"\n<plist", marker + b"\n<plist", 1)


def install_schedule(config_path: str | None = None, *, home: str | None = None) -> str:
    """Install the nightly requalification job."""
    if sys.platform == "win32":
        return _install_windows_schedule(config_path, home)
    from . import onboard

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise PermissionError("doctor schedule refuses to run as root")
    home = _home(home)
    resolved = discover_config(config_path, home=home)
    path = schedule_path(home)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    script = os.path.join(bridge_config.REPO_ROOT, "setup_bridge.py")
    content = schedule_contents(os.path.abspath(sys.executable), script, resolved)
    original = onboard._bytes(path)
    if original == content:
        _schedule_launchctl(path)
        return path
    # One with other settings can still be loaded, even after its file is gone.
    _schedule_launchctl(path, remove=True)
    if onboard._bytes(path) != original:
        raise ValueError("The nightly check schedule changed while setup was running.")
    try:
        store.atomic_write_bytes(path, content, owner_only=True)
        _schedule_launchctl(path)
    except (Exception, KeyboardInterrupt):
        current = onboard._bytes(path)
        if current == content:
            if original is None:
                os.unlink(path)
            else:
                store.atomic_write_bytes(path, original, owner_only=True)
        if original is not None and current in {content, original}:
            try:
                _schedule_launchctl(path)
            except OSError:
                pass
        raise
    return path


def remove_schedule(*, home: str | None = None) -> bool:
    if sys.platform == "win32":
        return _remove_windows_schedule()
    from . import onboard

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise PermissionError("doctor schedule refuses to run as root")
    path = schedule_path(home)
    original = onboard._bytes(path)
    _schedule_launchctl(path, remove=True)
    current = onboard._bytes(path)
    if current is None:
        return False
    if current != original:
        raise ValueError("The nightly check schedule changed while setup was running.")
    os.unlink(path)
    return True


def _codex_prefix(path: str) -> Path | None:
    resolved = Path(path).resolve()
    marker = Path("lib/node_modules/@openai/codex")
    try:
        base = resolved if resolved.is_dir() else resolved.parent
        for candidate in (base, *base.parents):
            if (candidate / marker).is_dir(): return candidate
    except OSError:
        return None
    return None


def _npm_version_for_executable(executable: str | None) -> str | None:
    prefix = _codex_prefix(executable) if executable else None
    if prefix is None:
        return None
    package = store.read_json_or_none(prefix / "lib" / "node_modules" / "@openai" / "codex" / "package.json")
    version = package.get("version") if isinstance(package, dict) else None
    return version if isinstance(version, str) else None


def _consumer_version(value: Any) -> Any:
    # The consumer pins CLI --version output; npm reports the package version.
    return value.strip().removeprefix("codex-cli ").strip() if isinstance(value, str) else value


def _stable_codex_version(value: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value)
    return tuple(map(int, match.groups())) if match else None


def _codex_version_monitor(current: dict[str, Any], runner: Any) -> tuple[dict[str, Any], list[str]]:
    consumers = current.get("consumers", [])
    codex = current["executables"]["codex"]
    executable = codex.get("path")
    reported = codex.get("version") if executable else None
    npm_version = _npm_version_for_executable(executable) if consumers else None
    installed = _consumer_version(reported or npm_version)
    if not installed:
        return {"ok": None, "status": "unknown", "reason": "installed_version_unknown",
                "consumers": consumers}, []
    if not consumers:
        return {"ok": True, "status": "ok", "installed": installed, "consumers": consumers}, []

    needs = []
    copies_disagree = bool(npm_version and npm_version != installed)
    if not copies_disagree and executable and os.path.isfile(executable):
        seen_paths = {os.path.realpath(executable)}
        for directory in os.get_exec_path():
            other = shutil.which("codex", path=directory)
            if not other:
                continue
            resolved = os.path.realpath(other)
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            other_version = _consumer_version(_version(other, runner))
            if other_version and other_version != installed:
                copies_disagree = True
                break
    if copies_disagree:
        needs.append("Installed Codex versions disagree. Check which installation each launcher uses.")

    installed_version = _stable_codex_version(installed)
    for consumer in consumers:
        floor = _consumer_version(consumer.get("floor", consumer["version"]))
        floor_version = _stable_codex_version(floor)
        if installed_version is None or floor_version is None or installed_version < floor_version:
            needs.append(f"{consumer['name']} requires a stable Codex version at or above "
                         f"{floor}. Installed Codex version is {installed}.")
    return {"ok": not needs, "status": "needs_you" if needs else "ok",
            "installed": installed, "consumers": consumers}, needs


# A signature that already raised a desktop alert stays quiet this long, even
# if the state moved away and back in between.  The execution worker and every
# orchestration server run this check every few seconds, so a dependency whose
# probe flickers would otherwise alert on each flip.
ALERT_REPEAT_SECONDS = 24 * 3600


def _desktop_notify(message: str, title: str) -> None:
    if os.environ.get(NO_DESKTOP_ALERTS_ENV) == "1":
        return
    try:
        if sys.platform == "win32":
            _windows_powershell(r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$icon = New-Object System.Windows.Forms.NotifyIcon
try {
    $icon.Icon = [System.Drawing.SystemIcons]::Information
    $icon.Visible = $true
    $icon.ShowBalloonTip(5000, """ + _powershell_literal(title) + ", " + _powershell_literal(message) + r""",
                         [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Seconds 6
} finally {
    $icon.Dispose()
}
""", timeout=15)
            return
        subprocess.run(["osascript", "-e", f'display notification "{message}" with title "{title}"'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False, shell=False)
    except (OSError, subprocess.SubprocessError): pass


def report_attention(home: str | None, report: dict[str, Any]) -> None:
    """Persist drift state when it changes and alert at most once per change
    that needs the person.

    Many processes call this on every loop.  The read, compare, write and the
    alert decision happen under one lock, so two of them cannot both see a new
    signature and both alert.  The state file is rewritten only when the
    signature changes, so its modification time marks a real change and the
    bridge doctor's probe can watch it instead of the desktop alert.
    """
    actual_home = _home(home)
    locations = paths(actual_home)
    attention = report.get("attention", report.get("needs_you", []))
    signature = json.dumps({"changed": sorted(report.get("changed", [])),
                            "needs_you": sorted(attention)}, sort_keys=True)
    try:
        store.secure_mkdir(locations["root"])
        with store.file_lock(locations["attention_lock"], timeout=2.0):
            old = store.read_json_or_none(locations["attention"])
            previous = old.get("signature") if isinstance(old, dict) else None
            if (previous != signature or not isinstance(old, dict)
                    or old.get("ok") is not (not bool(attention))
                    or "drift_detected" not in old):
                store.atomic_write_json(locations["attention"],
                                        {**report, "drift_detected": not report.get("ok", True),
                                         "ok": not bool(attention), "signature": signature,
                                         "signature_since": time.time()})
            # A version change the bridge absorbed on its own is recorded
            # above for the doctor's probe, but only a line that needs the
            # person earns a desktop alert.
            if not attention:
                return
            now = time.time()
            alerts = store.read_json_or_none(locations["alerts"])
            alerts = {key: value for key, value in alerts.items()
                      if isinstance(value, (int, float)) and 0 <= now - value < ALERT_REPEAT_SECONDS
                      } if isinstance(alerts, dict) else {}
            if signature in alerts:
                return
            alerts[signature] = now
            store.atomic_write_json(locations["alerts"], alerts)
    except OSError:
        # An execution worker may be launched in a restricted test or service
        # account, and a lock held past its timeout means another process is
        # already deciding.  The queue-hold decision does not depend on this
        # optional notification state.
        return
    _desktop_notify("Ask Claude or Codex to check Agent Bridge.", "Agent Bridge needs attention")


def append_attention(home: str | None, item: str) -> None:
    """Append one item atomically to the shared drift attention report."""
    locations = paths(home)
    store.secure_mkdir(locations["root"])
    with store.file_lock(locations["attention_lock"], timeout=2.0):
        previous = store.read_json_or_none(locations["attention"])
        report = dict(previous) if isinstance(previous, dict) else {}
        items = report.get("attention", report.get("needs_you", []))
        items = [value for value in items if isinstance(value, str)] if isinstance(items, list) else []
        if item in items:
            return
        items.append(item)
        changed = report.get("changed", [])
        changed = changed if isinstance(changed, list) else []
        report.update(attention=items, changed=changed, ok=False,
                      signature=json.dumps({"changed": sorted(changed), "needs_you": sorted(items)}, sort_keys=True),
                      signature_since=time.time())
        store.atomic_write_json(locations["attention"], report)
        now = time.time()
        alerts = store.read_json_or_none(locations["alerts"])
        alerts = {key: value for key, value in alerts.items()
                  if isinstance(value, (int, float)) and 0 <= now - value < ALERT_REPEAT_SECONDS
                  } if isinstance(alerts, dict) else {}
        notify = report["signature"] not in alerts
        if notify:
            alerts[report["signature"]] = now
            store.atomic_write_json(locations["alerts"], alerts)
    if notify:
        _desktop_notify("Ask Claude or Codex to check Agent Bridge.", "Agent Bridge needs attention")


def _notify_attention(home: str, report: dict[str, Any]) -> None:
    quiet = report.get("no_alert", [])
    needs = [line for line in report.get("needs_you", []) if line not in quiet]
    report_attention(home, {**report, "needs_you": needs, "ok": not needs} if quiet else report)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Old LaunchAgents may still invoke this exact scheduled command.
    if all(flag in argv for flag in ("--update", "--scheduled", "--quiet")):
        argv.remove("--update")
    parser = argparse.ArgumentParser(prog="setup_bridge.py doctor")
    parser.add_argument("--config"); parser.add_argument("--json", action="store_true"); parser.add_argument("--quiet", action="store_true"); parser.add_argument("--accept-requalified", action="store_true"); parser.add_argument("--scheduled", action="store_true")
    parser.add_argument("--requalify-only", action="store_true", help="Requalify changed dependencies and record the baseline.")
    modes = parser.add_mutually_exclusive_group(); modes.add_argument("--install-schedule", action="store_true"); modes.add_argument("--remove-schedule", action="store_true")
    args = parser.parse_args(argv)
    automatic_child = args.requalify_only and os.environ.get(AUTO_REQUALIFY_ENV) == "1"
    try:
        if args.install_schedule: print(install_schedule(args.config)); return 0
        if args.remove_schedule: remove_schedule(); return 0
        if automatic_child:
            report = automatic_requalify_child(args.config)
        elif args.scheduled and _read_baseline(_home()) is None:
            report = scheduled_baseline(args.config, nightly=True)
        else:
            report = doctor(args.config, accept_requalified=args.accept_requalified)
    except (OSError, ValueError, PermissionError) as exc: print(str(exc), file=sys.stderr); return 1
    if not automatic_child and not report["ok"] and args.quiet: _notify_attention(_home(), report)
    if args.json: print(json.dumps(report, sort_keys=True))
    elif not args.quiet:
        for line in dict.fromkeys([*report["needs_you"], *report.get("no_alert", [])]): print(line)
        rulebook = report.get("rulebook", {})
        status = rulebook.get("rulebook_status", "unset")
        if status == "ok":
            print(f"Rulebook: ok (version {rulebook.get('manifest_version')})")
        elif status == "scan_flagged":
            print("Rulebook: flagged (scan_flagged)")
        elif status == "unset":
            print("Rulebook: unset")
        else:
            print(f"Rulebook: broken ({status})")
        runtime = report.get("launcher_python", {})
        issue = runtime.get("recorded_issue") if isinstance(runtime, dict) else None
        if issue:
            print(f"Launcher Python: {issue} ({runtime.get('recorded')}).")
        for name, detail in (runtime.get("launchers", {}) if isinstance(runtime, dict) else {}).items():
            print(f"{name}: {detail.get('interpreter') or 'no supported Python found'} "
                  f"({detail.get('source')})")
        try:
            from . import qualification
            automatic = qualification.status(_home())
            if automatic["keys"] or automatic["today"]:
                print("Automatic requalification:")
                for item in automatic["keys"]:
                    print(f"{item.get('component')}: {item.get('attempts', 0)} attempt(s), {item.get('last_result') or 'not run'}")
                print("Today's automatic budget: " + ", ".join(
                    f"{provider} {count}" for provider, count in sorted(automatic["today"].items())))
        except Exception:
            pass
        if report["ok"] and report.get("changed") == []: print("Dependencies are unchanged.")
    return 0 if report["ok"] else 1
