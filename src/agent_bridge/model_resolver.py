"""Pure model replacement decisions and explicit resolver configuration loading.

A candidate is only a proposal: callers must qualify it for their lane before
use. A map pin is the shipped/operator assertion of the successor relationship,
including for IDs whose version cannot be parsed; all other checks still apply.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Collection, Mapping

from . import operator_settings
from .orchestration import autoroute


@dataclass(frozen=True)
class Decision:
    action: str
    model: str | None = None
    reason: str | None = None
    alias: str | None = None
    trail: tuple[str, ...] = ()


# Restrict matching to known ID layouts. In particular, snapshot dates and
# arbitrary numerical tokens are not treated as model versions.
_CODEX_ID = re.compile(r"^(gpt)-(\d+(?:\.\d+)?)(?:-([a-z][a-z0-9]*))?$")
_CLAUDE_ID = re.compile(r"^claude-(opus|sonnet|haiku)-(\d+(?:\.\d+)?)$")


def _version(value: str) -> tuple[int, ...]:
    parts = [int(part) for part in value.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _versioned(model: str) -> tuple[str, tuple[int, ...]] | None:
    match = _CODEX_ID.fullmatch(model)
    if match:
        return (match.group(1) + ("-" + match.group(3) if match.group(3) else ""),
                _version(match.group(2)))
    match = _CLAUDE_ID.fullmatch(model)
    if match:
        return ("claude-" + match.group(1),
                _version(match.group(2)))
    return None


def resolve(provider: str, configured_model: str, effort: str,
            catalog: Mapping[str, Collection[str]],
            reserved_models: Collection[str] = (),
            no_auto_models: Collection[str] = (),
            model_successors: Mapping[str, str | None] | None = None,
            failed_qualification: Collection[str] = (), *,
            mode: str = "default") -> Decision:
    """Resolve against an ID-to-supported-efforts catalog without side effects.

    The first higher version is chosen before eligibility checks: failure of
    any check holds the lane, rather than skipping to a later version. Pins
    must be present in the catalog and are subject to the same safety checks.
    """
    if mode not in {"default", "upgrade"}:
        raise ValueError("invalid resolver mode")
    if mode == "upgrade" and provider == "claude":
        return Decision("keep", model=configured_model, trail=("configured_model",))
    if mode == "default" and (configured_model in catalog or (provider == "claude" and configured_model in
                                        {"opus", "sonnet", "haiku"})):
        return Decision("keep", model=configured_model, trail=("configured_model",))
    if provider == "claude":
        match = re.match(r"^claude-(opus|sonnet|haiku)(?:-|$)", configured_model)
        return Decision("hold", reason="claude_full_id",
                        alias=match.group(1) if match else None)

    successors = model_successors if model_successors is not None else {}
    if configured_model in successors:
        candidate = successors[configured_model]
        if candidate is None:
            return Decision("hold", reason="blocked_by_map", trail=("map_block",))
        trail = ("map_pin",)
        # A pin may supply the relationship for unknown shapes, but it must
        # not contradict family or next-version facts that we can establish.
        current = _versioned(configured_model)
        pinned = _versioned(candidate)
        if current and pinned:
            higher = [parsed[1] for model in catalog
                      if (parsed := _versioned(model)) and parsed[0] == current[0]
                      and parsed[1] > current[1]]
            if (pinned[0] != current[0] or pinned[1] <= current[1]
                    or not higher or pinned[1] != min(higher)):
                return Decision("hold", reason="no_eligible_replacement", trail=trail)
    else:
        current = _versioned(configured_model)
        if current is None:
            return Decision("hold", reason="no_eligible_replacement")
        family, version = current
        matches = []
        for model in catalog:
            parsed = _versioned(model)
            if parsed and parsed[0] == family and parsed[1] > version:
                matches.append((parsed[1], model))
        if not matches:
            return Decision("hold", reason="no_eligible_replacement")
        candidate = min(matches)[1]
        trail = ("same_family", "next_version")

    if (candidate not in catalog
            or autoroute.reserved_model_match(candidate, tuple(token.casefold() for token in reserved_models if token)) is not None
            or candidate.casefold() in {item.casefold() for item in no_auto_models}
            or effort not in catalog[candidate]):
        return Decision("hold", reason="no_eligible_replacement", trail=trail)
    trail += ("not_reserved", "not_excluded", "effort_supported")
    if candidate in failed_qualification:
        return Decision("hold", reason="successor_failed_qualification", trail=trail)
    return Decision("candidate", model=candidate, trail=trail)


def load_resolver_settings(home: str | None = None,
                           environ: Mapping[str, str] | None = None
                           ) -> tuple[frozenset[str], dict[str, str | None]]:
    """Load shipped pins and trusted operator overrides; refuse bad settings.

    The returned pair is (no_auto_models, model_successors). An absent file or
    absent keys means no operator overrides. A refusal raises ValueError so a
    future caller cannot accidentally use empty restrictions on a bad file.
    """
    shipped = json.loads(Path(__file__).with_name("model_successors.json").read_text(encoding="utf-8"))
    if not _valid_map(shipped):
        raise ValueError("invalid shipped model_successors")
    document, reason = operator_settings._read_document(operator_settings.settings_path(home, environ))
    if document is None:
        if reason != operator_settings.REASON_ABSENT:
            raise ValueError("operator settings: " + str(reason))
        document = {}
    if "version" in document and not operator_settings._supported_version(document["version"]):
        raise ValueError("operator settings: bad_version")
    excluded = document.get("no_auto_models", [])
    overrides = document.get("model_successors", {})
    if (not isinstance(excluded, list)
            or any(not isinstance(item, str) or not item for item in excluded)
            or not _valid_map(overrides)):
        raise ValueError("invalid resolver settings")
    return frozenset(excluded), {**shipped, **overrides}


def _valid_map(value: object) -> bool:
    return (isinstance(value, dict)
            and all(isinstance(key, str) and bool(key)
                    and (target is None or isinstance(target, str) and bool(target))
                    for key, target in value.items()))


def resolve_claude_for_lane(requested):
    """Claude aliases and full IDs are passed through to the CLI."""
    return requested, "requested"


def resolve_for_lane(provider: str, requested: str, effort: str, *, catalog, home=None, state_root=None):
    """Return the requested model and a proposal, never an unqualified replacement."""
    if provider == "claude":
        model, action = resolve_claude_for_lane(requested)
        return model, Decision(action, model=model)
    if provider != "codex" or catalog is None:
        return requested, Decision("requested", model=requested)
    try:
        from . import drift, model_activation
        models = drift._resolver_catalog(catalog)
    except Exception:
        models = None
    if models is None or requested in models:
        return requested, Decision("requested", model=requested)
    try:
        excluded, successors = load_resolver_settings(home=home)
        reserved = autoroute.load_policy(str(state_root)).reserved_models if state_root else ()
        failures = model_activation.failed_qualification(str(state_root), lane="consultation", peer="codex", configured_model=requested, effort=effort) if state_root else ()
        decision = resolve(provider, requested, effort, models, reserved, excluded, successors, failures, mode="default")
        return requested, Decision("unavailable", model=decision.model if decision.action == "candidate" else None, reason=decision.reason)
    except Exception:
        return requested, Decision("unavailable")
