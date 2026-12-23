"""Pick a stronger model for one consultation that names a risk.

A consultation normally runs on the model configured for that peer. When the
caller names a risk, the bridge uses the same tier table as automatic dispatch
(the ``review.named_risk`` row) to choose a stronger model for that
conversation. Reserved and excluded models are never chosen.
"""
from __future__ import annotations

import copy
from typing import Any

from . import drift, model_rejection_memory, model_resolver
from .orchestration import autoroute, config as orchestration_config

PROFILE = "review.named_risk"
MAX_REASON_CHARS = 200


def valid_reason(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_REASON_CHARS


def _reserved_models() -> tuple[str, ...]:
    """The operator's reservations. An unreadable policy raises."""
    path = drift.discover_config()
    if not path:
        return ()
    return autoroute.load_policy(str(orchestration_config.load(path).state_root)).reserved_models


def _catalog(cfg: Any, peer: str) -> dict[str, Any] | None:
    if peer == "claude":
        return None  # Only its stable aliases are used, so there is nothing to read.
    read = drift._model_catalog if peer == "codex" else drift._gemini_model_catalog
    return read(drift._executable(peer, cfg))


def choose(cfg: Any, peer: str) -> dict[str, str] | None:
    """Return the model and effort to use, or None to keep the configured ones.

    None means the choice could not be made safely, for example because the
    model list or the reservations could not be read. The consultation still
    runs, and the response says it used the configured model.
    """
    try:
        selection = cfg.dispatch_selection
        tier, effort = selection["table"][PROFILE]
        reserved = _reserved_models()
        excluded, _ = model_resolver.load_resolver_settings()
        choice = model_resolver.auto_model(
            peer, tier, effort, selection["candidates"][peer], catalog=_catalog(cfg, peer),
            excluded=excluded | model_rejection_memory.active(cfg.state_root, peer),
            reserved=lambda slug: autoroute.reserved_model_match(slug, reserved),
            floor="standard",
            profile_candidates=selection.get("profile_candidates", {}).get(peer, {}).get(PROFILE))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    if choice is None:
        return None
    model, chosen_tier, _ = choice
    return {"model": model, "effort": effort, "tier": chosen_tier}


def apply(raw: dict[str, Any], peer: str, choice: dict[str, str]) -> dict[str, Any]:
    """A copy of the job's config with this peer on the chosen model."""
    result = copy.deepcopy(raw)
    spec = result["peers"][peer]
    spec["model"], spec["reasoning_effort"] = choice["model"], choice["effort"]
    return result


def note(peer: str, choice: dict[str, str] | None) -> str:
    if choice is None:
        return f"No stronger {peer} model could be chosen, so this used the configured model."
    return f"Named risk: using {choice['model']} at {choice['effort']} effort."
