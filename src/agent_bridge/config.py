"""Versioned broker configuration.

Executable paths, allowed versions, timeouts, concurrency, retention and the
Claude per-call budget live in exactly one file.  Nothing in the implementation
hard-codes them.
"""

from __future__ import annotations

import json
import math
import os
import re
import uuid
from typing import Any

from . import operator_settings, store
from .errors import BrokerError, ErrorCategory

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_CONFIG_PATH = os.path.join(REPO_ROOT, "config", "broker.json")
SUPPORTED_CONFIG_VERSIONS = ("1",)
CALLER_PEERS = ("claude", "codex", "gemini")
ANSWER_ONLY_PEERS = ("hermes", "grok")
OPTIONAL_PEERS = ("gemini", *ANSWER_ONLY_PEERS)
PEERS = (*CALLER_PEERS, *ANSWER_ONLY_PEERS)
DEFAULT_PEER_TIMEOUT_SECONDS = 900
WORK_KINDS = ("lookup", "production", "visual", "design", "review")
DIFFICULTIES = ("routine", "hard", "named_risk")
TIERS = ("light", "standard", "top")
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,255}")
_DEFAULT_GEMINI_PEER: dict[str, Any] = {
    "executable": None,
    "allowed_versions": [],
    "version_argv": ["--version"],
    "model": None,
    "timeout_seconds": DEFAULT_PEER_TIMEOUT_SECONDS,
    "grace_seconds": 5,
    "reasoning_effort": None,
}
CLIENT_DERIVED_ROUTES = frozenset({"peer", "execution"})

#: Env var used to point the broker at a specific config file.
CONFIG_ENV = "AGENT_BRIDGE_CONFIG"

#: Machine-specific overrides, written by `agent-bridge-setup` and gitignored.
#: Layered on top of the committed defaults so nobody has to edit a tracked
#: file to run this on their own machine.
LOCAL_CONFIG_NAME = "local.json"

REQUIRED_KEYS = ("state_root", "schema_path", "limits", "retention", "peers")


def canonical_uuid(identifier: Any) -> str:
    """Return a caller-visible identifier only when it has UUID's canonical form.

    Job and conversation identifiers become path components.  Keeping this
    check adjacent to the derived-path helpers makes every caller, including
    operator commands, reject traversal and absolute paths before joining them
    to the state root.
    """
    if not isinstance(identifier, str):
        raise BrokerError(ErrorCategory.INPUT_SCHEMA_INVALID)
    try:
        parsed = uuid.UUID(identifier)
    except (AttributeError, TypeError, ValueError) as exc:
        raise BrokerError(ErrorCategory.INPUT_SCHEMA_INVALID) from exc
    if str(parsed) != identifier:
        raise BrokerError(ErrorCategory.INPUT_SCHEMA_INVALID)
    return identifier


class Config:
    def __init__(self, raw: dict[str, Any], path: str):
        self.raw = raw
        self.path = path
        self.repo_root = REPO_ROOT
        version = raw.get("config_version")
        if version not in SUPPORTED_CONFIG_VERSIONS:
            raise ValueError(f"unsupported config_version {version!r}")
        for key in REQUIRED_KEYS:
            if key not in raw:
                raise ValueError(f"config missing required key {key!r}")
        for peer in ("claude", "codex"):
            if peer not in raw["peers"]:
                raise ValueError(f"config missing peers.{peer}")
        for peer in OPTIONAL_PEERS:
            if peer in raw["peers"] and not isinstance(raw["peers"][peer], dict):
                raise ValueError(f"peers.{peer} must be an object")
        # Validate the opt-in at load time. A malformed local overlay must not
        # become permissive merely because a particular process has not yet
        # asked about classifications.
        self.client_derived_routes
        self.rulebook
        if "dispatch_selection" in raw:
            self.dispatch_selection

    @property
    def dispatch_selection(self) -> dict[str, Any]:
        """Validate the complete table after overlay merge, including unused rows."""
        value = self.raw.get("dispatch_selection")
        if "dispatch_selection" not in self.raw:
            # Complete snapshots from before automatic dispatch have no section.
            value = store.read_json(DEFAULT_CONFIG_PATH)["dispatch_selection"]
        required = {"table", "candidates"}
        if not isinstance(value, dict) or not required <= set(value) <= required | {"profile_candidates"}:
            raise ValueError("dispatch_selection requires table and candidates and supports optional profile_candidates")
        table = value["table"]
        keys = {f"{kind}.{level}" for kind in WORK_KINDS for level in DIFFICULTIES}
        if not isinstance(table, dict) or set(table) != keys:
            raise ValueError("dispatch_selection.table must cover exactly the work profiles")
        for key, row in table.items():
            if (not isinstance(row, list) or len(row) != 2
                    or row[0] not in TIERS or row[1] not in self.EFFORT_LEVELS):
                raise ValueError(f"dispatch_selection.table.{key} requires [tier, effort]")
        candidates = value["candidates"]
        if not isinstance(candidates, dict) or set(candidates) != set(CALLER_PEERS):
            raise ValueError("dispatch_selection.candidates requires claude, codex and gemini")
        for provider, tiers in candidates.items():
            if not isinstance(tiers, dict) or set(tiers) != set(TIERS):
                raise ValueError(f"dispatch_selection.candidates.{provider} requires all tiers")
            for tier, names in tiers.items():
                if not isinstance(names, list) or any(
                        not isinstance(name, str) or not MODEL_ID.fullmatch(name)
                        or name.lower() in ("auto", "default") for name in names):
                    raise ValueError(f"dispatch_selection.candidates.{provider}.{tier} requires a list of model IDs or families")
        refinements = value.get("profile_candidates", {})
        if not isinstance(refinements, dict) or set(refinements) - set(CALLER_PEERS):
            raise ValueError("dispatch_selection.profile_candidates requires an object keyed by provider")
        for provider, profiles in refinements.items():
            path = f"dispatch_selection.profile_candidates.{provider}"
            if not isinstance(profiles, dict) or set(profiles) - keys:
                raise ValueError(f"{path} requires an object keyed by work profile")
            for profile, tiers in profiles.items():
                if not isinstance(tiers, dict) or not tiers or set(tiers) - set(TIERS):
                    raise ValueError(f"{path}.{profile} requires an object keyed by tier")
                pattern = r"[a-z0-9]+" if provider == "gemini" else MODEL_ID
                for tier, names in tiers.items():
                    if not isinstance(names, list) or any(
                            not isinstance(name, str) or not re.fullmatch(pattern, name)
                            or name.lower() in ("auto", "default") for name in names):
                        raise ValueError(f"{path}.{profile}.{tier} requires a list of candidate names"
                                         " (Gemini refinements use lowercase family tokens)")
        return value

    @property
    def rulebook(self) -> dict[str, Any]:
        value = self.raw.get("rulebook", {})
        if not isinstance(value, dict) or set(value) - {"path", "brief_files", "max_brief_bytes"}:
            raise ValueError("rulebook must be an object with supported keys")
        if "path" in value and (not isinstance(value["path"], str) or not value["path"].strip()):
            raise ValueError("rulebook.path must be a nonempty string")
        if "brief_files" in value and (not isinstance(value["brief_files"], list) or
                any(not isinstance(name, str) or not name for name in value["brief_files"])):
            raise ValueError("rulebook.brief_files must be a list of nonempty strings")
        cap = value.get("max_brief_bytes", 24000)
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 75:
            raise ValueError("rulebook.max_brief_bytes must be an integer of at least 75")
        return dict(value)

    # ---- scalars -------------------------------------------------------
    @property
    def contract_version(self) -> str:
        return str(self.raw.get("contract_version", "1"))

    @property
    def state_root(self) -> str:
        return os.path.expanduser(self.raw["state_root"])

    @property
    def schema_path(self) -> str:
        candidate = self.raw["schema_path"]
        if not os.path.isabs(candidate):
            candidate = os.path.join(self.repo_root, candidate)
        return candidate

    def limit(self, name: str) -> int:
        try:
            return int(self.raw["limits"][name])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"missing or non-integer limits.{name}") from exc

    def retention_days(self, name: str) -> int:
        return int(self.raw["retention"][name])

    def prompt_budget(self, operation: str) -> int:
        defaults = {"start": 32000, "continue": 16000, "corrective": 12000}
        value = self.raw["limits"].get(f"prompt_{operation}_max_chars", defaults[operation])
        if type(value) is not int or value <= 0:
            raise ValueError(f"prompt budget for {operation} must be a positive integer")
        return max(0, min(value, self.limit("prompt_max_chars") - 1))

    def request_timeout(self, peer: str) -> float:
        value = float(self.peer(peer).get("timeout_seconds", DEFAULT_PEER_TIMEOUT_SECONDS))
        if not math.isfinite(value):
            raise ValueError(f"peers.{peer}.timeout_seconds must be finite")
        return max(0.0, value)

    @property
    def allowed_classifications(self) -> tuple[str, ...]:
        return tuple(self.raw.get("allowed_source_classifications") or ())

    @property
    def client_derived_routes(self) -> frozenset[str]:
        """Operator opt-ins for client-derived data, empty in a fresh clone.

        The operator settings file decides. This config's own key is only the
        legacy fallback, read through the same loader as every other reader. It
        is validated only when it would be used, so a stale malformed key cannot
        override a file that decides, and a malformed key still fails at load
        when nothing else does.
        """
        decided = operator_settings.resolve()
        if decided.source == operator_settings.SOURCE_OPERATOR:
            return decided.routes
        value = self.raw.get("client_derived_routes", [])
        if not isinstance(value, list) or any(not isinstance(route, str)
                                              or route not in CLIENT_DERIVED_ROUTES
                                              for route in value):
            raise ValueError("client_derived_routes must be a list drawn from peer, execution")
        return operator_settings.client_derived_routes(legacy=[value])

    #: Effort levels both CLIs accept. Kept identical so one setting means the
    #: same thing on each side.
    EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

    def peer_reasoning_effort(self, peer: str) -> str | None:
        """Reasoning effort for a peer, or None to use the CLI's own default.

        This is worth setting deliberately. Neither CLI inherits anything here:
        the Codex peer runs with --ignore-user-config, so a personal
        model_reasoning_effort is not read, and the Claude peer is invoked
        without --effort. Left unset, both run at whatever their default is,
        which for a tool whose entire job is adversarial review is a decision
        worth making rather than inheriting by omission.
        """
        value = self.peer(peer).get("reasoning_effort")
        if value is None:
            return None
        if not isinstance(value, str) or value not in self.EFFORT_LEVELS:
            raise ValueError(
                f"peers.{peer}.reasoning_effort must be one of "
                f"{list(self.EFFORT_LEVELS)}, got {value!r}")
        return value

    def peer_max_budget_usd(self, peer: str, caller: str | None = None) -> Any:
        """Per-call spend ceiling for a peer, optionally overridden by caller."""
        spec = self.peer(peer)
        by_caller = spec.get("max_budget_usd_by_caller")
        if by_caller is not None:
            if not isinstance(by_caller, dict):
                raise ValueError(f"peers.{peer}.max_budget_usd_by_caller must be a mapping")
            if caller is not None and caller in by_caller:
                return by_caller[caller]
        return spec.get("max_budget_usd")

    def peer_allowed_classifications(self, peer: str) -> tuple[str, ...]:
        """What a specific peer may receive.

        Defaults to the global list. Overriding it per peer exists because the
        two peers are different companies under different accounts and possibly
        different plans: if one side's terms are weaker than the other's, the
        weaker side should be allowed to receive less. Exposure is per
        direction, not an average of the two.
        """
        override = self.peer(peer).get("allowed_source_classifications")
        if override is None:
            allowed = self.allowed_classifications
        else:
            if not isinstance(override, list) or not all(isinstance(x, str) for x in override):
                raise ValueError(f"peers.{peer}.allowed_source_classifications must be a list of strings")
            allowed = tuple(override)
        if "peer" in self.client_derived_routes:
            return tuple(dict.fromkeys((*allowed, "client_derived")))
        return allowed

    @property
    def refused_classifications(self) -> tuple[str, ...]:
        return tuple(self.raw.get("refused_source_classifications") or ())

    def _local_first(self) -> dict[str, Any]:
        raw = self.raw.get("local_first")
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("local_first must be an object")
        return raw

    def local_first_enabled(self) -> bool:
        """Consultation accountability (design section 2.8), off by default.

        A separate, optional switch from the orchestration read gate's own
        `local_first.enabled` (routing-policy.json): this bridge and the
        orchestration subsystem are different packages with different
        config files, and this flag only says whether a large `*_start`/
        `*_continue` prompt must carry a `local_first` declaration. Turning
        it on is the operator's decision, same as the read gate's.
        """
        value = self._local_first().get("enabled", False)
        if not isinstance(value, bool):
            raise ValueError("local_first.enabled must be a boolean")
        return value

    def local_first_min_bytes(self) -> int:
        """The prompt-size floor above which local_first is required.

        Defaults to 8,000, the same `read_gate_min_bytes` default the
        orchestration read gate uses and for the same reason (design
        section 4): a prompt no larger than the largest possible local
        draft cannot be shortened by digesting it first.
        """
        value = self._local_first().get("read_gate_min_bytes", 8000)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("local_first.read_gate_min_bytes must be a non-negative integer")
        return value

    def local_first_queue_root(self) -> str:
        """Where the orchestration subsystem's local queue lives, so a
        supplied `digest_receipt_id` can be checked against its
        `routing_receipts` table. Empty when local_first is not configured
        to point at one; a receipt then never verifies, so the only way to
        satisfy a live requirement is a typed `bypass` reason.

        Required absolute when set, matching this same conceptual field's
        own existing requirement in orchestration/config.py
        (`local_queue_root_must_be_absolute`): a relative value resolves
        against whatever cwd the checking process happens to have, which
        this project never pins to one value across the MCP server, the
        worker and `agent-bridge-admin`, so it could silently point at a
        different directory in each -- a portability review found the two
        conceptually-identical fields had diverged on exactly this check.
        """
        value = self._local_first().get("local_queue_root", "")
        if not isinstance(value, str):
            raise ValueError("local_first.local_queue_root must be a string")
        if not value:
            return ""
        expanded = os.path.expanduser(value)
        if not os.path.isabs(expanded):
            raise ValueError("local_first.local_queue_root must be an absolute path")
        return expanded

    def local_first_receipt_max_age_seconds(self) -> int:
        """How fresh a `digest_receipt_id` must be to satisfy `local_first`
        (design section 2.8, hardened after adversarial review).

        Existence and `decision == "local"` alone are not enough: nothing
        would otherwise bind a receipt to the call declaring it, so one
        honestly-obtained receipt for some small, unrelated routine text
        would satisfy every future large consultation forever, for any
        peer, regardless of content -- a stronger and more misleading claim
        of assurance than "accountability, not enforcement" concedes, since
        it takes no dishonesty at all, only reuse. Bounding the receipt's
        age closes most of that; broker._consume_receipt_once closes the
        rest (reusing one receipt twice within the window).

        Defaults to 900 seconds, the same value and reasoning
        `digest_grace_seconds` already uses elsewhere in this project (the
        `CLIENT_PRESENCE_SECONDS` definition of "recent").
        """
        value = self._local_first().get("receipt_max_age_seconds", 900)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("local_first.receipt_max_age_seconds must be a non-negative integer")
        return value

    def peer(self, name: str) -> dict[str, Any]:
        if name not in PEERS:
            raise ValueError(f"unknown peer {name!r}")
        if name in OPTIONAL_PEERS and name not in self.raw["peers"]:
            return dict(_DEFAULT_GEMINI_PEER) if name == "gemini" else {}
        return dict(self.raw["peers"][name])

    def peer_enabled(self, peer: str) -> bool:
        """True when a consultation peer is configured to participate."""
        if peer not in PEERS:
            return False
        spec = self.peer(peer)
        if spec.get("enabled") is False:
            return False
        if peer in ANSWER_ONLY_PEERS:
            return spec.get("enabled") is True
        if peer == "gemini":
            exe = spec.get("executable")
            return isinstance(exe, str) and bool(exe.strip())
        return True

    def refuses_caller(self, caller: str) -> str | None:
        """Why this caller may not use the bridge, or None.

        A no to Gemini in setup holds here, whatever Gemini's own list of
        connections says. No setting at all is not a no.
        """
        if caller in ANSWER_ONLY_PEERS:
            return f"{caller.capitalize()} only answers questions."
        if caller == "gemini" and self.peer("gemini").get("enabled") is False:
            return ("agent-bridge: Gemini is turned off in Agent Bridge on this computer. To turn it on, "
                    "run Agent Bridge's setup again and answer yes to Gemini.")
        return None

    #: Environment names that must never be supplied through configuration.
    #: Credentials reach a peer through its own credential store, never through
    #: this file and never through an MCP server definition.
    BANNED_ENV = frozenset({
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH",
    })

    def peer_extra_env(self, name: str) -> dict[str, str]:
        """Declared, non-secret environment additions for a peer invocation."""
        raw = (self.peer(name).get("extra_env") or {})
        if not isinstance(raw, dict):
            raise ValueError(f"peers.{name}.extra_env must be an object")
        env: dict[str, str] = {}
        for key, value in raw.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError(f"peers.{name}.extra_env must map strings to strings")
            if key in self.BANNED_ENV:
                raise ValueError(f"peers.{name}.extra_env must not carry {key}")
            env[key] = value
        return env

    @property
    def poll_interval(self) -> float:
        return float((self.raw.get("worker") or {}).get("poll_interval_seconds", 0.25))

    @property
    def python_executable(self) -> str:
        import sys
        configured = (self.raw.get("worker") or {}).get("python_executable")
        return configured or sys.executable

    # ---- derived paths -------------------------------------------------
    def state(self, *parts: str) -> str:
        return os.path.join(self.state_root, *parts)

    def _state_identifier_path(self, directory: str, identifier: Any,
                               suffix: str = "") -> str:
        """Build an identifier path without following an escaped state component."""
        name = canonical_uuid(identifier) + suffix
        candidate = self.state(directory, name)
        root = os.path.realpath(self.state_root)
        resolved = os.path.realpath(candidate)
        try:
            contained = os.path.commonpath((root, resolved)) == root
        except ValueError:  # Different Windows volumes cannot be contained.
            contained = False
        if not contained:
            raise BrokerError(ErrorCategory.STATE_ROOT_INSECURE)
        return candidate

    @property
    def ledger_path(self) -> str:
        return self.state("ledger", "exchanges.jsonl")

    def job_dir(self, job_id: str) -> str:
        return self._state_identifier_path("jobs", job_id)

    def conversation_path(self, conversation_id: str) -> str:
        return self._state_identifier_path("conversations", conversation_id, ".json")

    def workspace(self, peer: str, conversation_id: str) -> str:
        return self.state("workspaces", peer, conversation_id)

    # ---- contract schema ----------------------------------------------
    def load_schema(self) -> tuple[dict[str, Any], str]:
        """Return (schema, sha256). The broker's copy is the source of truth."""
        path = self.schema_path
        if not os.path.isfile(path):
            raise BrokerError(ErrorCategory.PREFLIGHT_SCHEMA_MISSING)
        with open(path, "rb") as handle:
            blob = handle.read()
        import json
        schema = json.loads(blob.decode("utf-8-sig"))
        from . import schema_validate
        schema_validate.assert_supported(schema)
        return schema, store.sha256_bytes(blob)


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Return defaults with an overlay applied, without mutating either input."""
    return _deep_merge(base, overlay)


def effective_config_sha256(raw: dict[str, Any]) -> str:
    """Hash the canonical file representation used for effective configs."""
    payload = json.dumps(raw, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return store.sha256_bytes(payload.encode("utf-8"))


def _is_complete(raw: Any) -> bool:
    # Overlay fragments deliberately carry no config_version. Once a document
    # declares one, treat it as a full config and let Config reject omissions;
    # silently filling a damaged snapshot or candidate from defaults would
    # change the artifact that was meant to be measured.
    return isinstance(raw, dict) and raw.get("config_version") is not None


def load_effective(path: str) -> Config:
    """Load a complete effective-config artifact without applying an overlay."""
    raw = store.read_json(path)
    if not _is_complete(raw):
        raise ValueError(f"effective config {path!r} is not complete")
    return Config(raw, path)


def build_effective(overlay_path: str | None = None,
                    base_path: str | None = None) -> Config:
    """Build and validate defaults plus one selected machine-local overlay."""
    base = base_path or DEFAULT_CONFIG_PATH
    raw = store.read_json(base)
    if overlay_path:
        overlay = store.read_json(overlay_path)
        if not isinstance(overlay, dict):
            raise ValueError(f"config overlay {overlay_path!r} must be an object")
        raw = _deep_merge(raw, overlay)
    return Config(raw, overlay_path or base)


def local_config_path(folder: str | None = None) -> str:
    return os.path.join(folder or REPO_ROOT, "config", LOCAL_CONFIG_NAME)


def load(path: str | None = None) -> Config:
    """Load one complete config, or build defaults plus a selected overlay.

    Complete explicit configs, including setup candidate artifacts and job
    snapshots, are consumed verbatim. An explicit fragment such as local.json
    is treated as the selected overlay, matching the normal runtime build.
    """
    explicit = path or os.environ.get(CONFIG_ENV)
    if explicit:
        raw = store.read_json(explicit)
        if _is_complete(raw):
            return Config(raw, explicit)
        return build_effective(explicit)
    # Plugin caches are replaceable. Their local overlay is therefore kept in
    # validated user state, never in the shipped package directory. Explicit
    # config and AGENT_BRIDGE_CONFIG still win above this branch.
    from . import packaged
    if packaged.enabled():
        packaged_path = packaged.config_path()
        if os.path.lexists(packaged_path):
            # The overlay pins the Codex executable, so it is trusted only
            # while this exact package (or a known rollback) stays verified.
            verified, message = packaged.verification_status()
            if not verified:
                raise ValueError(message)
            overlay = packaged.read_json(packaged_path)
            if not isinstance(overlay, dict):
                raise ValueError("packaged config must be a JSON object")
            if _is_complete(overlay):
                return Config(overlay, packaged_path)
            return Config(_deep_merge(store.read_json(DEFAULT_CONFIG_PATH), overlay),
                          packaged_path)
        return build_effective()
    local = local_config_path()
    if os.path.isfile(local):
        overlay = store.read_json_or_none(local)
        if isinstance(overlay, dict):
            return Config(_deep_merge(store.read_json(DEFAULT_CONFIG_PATH), overlay),
                          DEFAULT_CONFIG_PATH)
    return build_effective()
