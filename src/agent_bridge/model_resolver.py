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
from typing import Callable, Collection, Mapping

from . import config, operator_settings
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


_GEMINI_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")
_GEMINI_PRO_FAMILIES = ("neon", "carbon")
_GEMINI_FLASH_FAMILIES = ("helium", "hydrogen")
_GEMINI_FAMILY_TOKENS = _GEMINI_PRO_FAMILIES + _GEMINI_FLASH_FAMILIES


def _split_gemini_effort(slug: str) -> tuple[str, str | None]:
    low = slug.lower()
    for eff in _GEMINI_EFFORT_SUFFIXES:
        suffix = f"-{eff}"
        if low.endswith(suffix) and len(slug) > len(suffix):
            return slug[:-len(suffix)], eff
    return slug, None


def _gemini_tokens(slug: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", slug.lower()))


def dispatch_effort(provider: str, model: str, profile_effort: str) -> str:
    """A caller's model pin can itself specify the effort."""
    if provider == "aider":
        return "default"
    if provider == "gemini":
        _, suffix = _split_gemini_effort(model)
        if suffix:
            return suffix
        if "orchestrator" in _gemini_tokens(model):
            return "default"
    return profile_effort


def _dispatch_matches(provider: str, candidate: str, slug: str, *, refined: bool = False) -> bool:
    """Exact IDs, or explicit family tokens in catalog order."""
    if candidate == slug:
        return True
    if provider == "codex":
        # The successor resolver only parses single-suffix families.
        if candidate == "gpt-codex-mini":
            return bool(re.fullmatch(r"gpt-\d+(?:\.\d+)?-codex-mini", slug))
        parsed = _versioned(slug)
        return parsed is not None and candidate == parsed[0]
    if provider != "gemini":
        return False
    base, _ = _split_gemini_effort(slug)
    tokens = _gemini_tokens(base)
    if refined:
        return candidate in tokens
    if candidate == "flash":
        return bool(tokens & {"flash", *_GEMINI_FLASH_FAMILIES})
    if candidate == "pro":
        return bool(tokens & {"pro", *_GEMINI_PRO_FAMILIES})
    return candidate == base or candidate in tokens


def auto_model(provider: str, tier: str, effort: str, candidates: Mapping[str, list[str]],
               *, catalog: dict | None, excluded: Collection[str],
               reserved: Callable[[str], str | None],
               floor: str = "light",
               profile_candidates: Mapping[str, list[str]] | None = None
               ) -> tuple[str, str, str | None] | None:
    """Select a concrete subscription model. Never follow a successor suggestion.

    A reserved model is saved for when it is needed, not forbidden. The usual tier
    comes first, without reserved models. When it has nothing available, a stronger
    tier is used, reserved or not, then a weaker one down to ``floor``, and last a
    reserved model in any of those.
    """
    from . import drift

    if provider == "claude" and catalog is None:
        # Claude has no catalog probe. Only its stable CLI aliases pass through.
        models = dict.fromkeys(("haiku", "sonnet", "opus"), config.Config.EFFORT_LEVELS)
    elif isinstance(catalog, dict) and isinstance(catalog.get("models"), list):
        models = drift._resolver_catalog(catalog) or {}
        for row in catalog["models"]:
            if isinstance(row, dict) and row.get("synthesized_family") and isinstance(row.get("slug"), str):
                models.pop(row["slug"], None)
    else:
        return None

    blocked = {name.casefold() for name in excluded}
    eligible = []
    for slug, levels in models.items():
        if (not config.MODEL_ID.fullmatch(slug) or slug.lower() in ("auto", "default")
                or slug.casefold() in blocked):
            continue
        if provider == "gemini":
            base, suffix = _split_gemini_effort(slug)
            if (not slug.startswith("gemini-") or "orchestrator" in _gemini_tokens(slug)
                    or base.casefold() in blocked):
                continue
            if suffix:
                if effort not in (suffix, "default"):
                    continue
            elif effort not in levels or set(levels) == {"default"}:
                continue
        elif effort not in levels and not (provider == "claude" and not levels
                                           and effort in config.Config.EFFORT_LEVELS):
            continue
        eligible.append(slug)

    refined = profile_candidates is not None
    tiers = profile_candidates if refined else candidates
    missed = []
    missed_candidates = []
    lowest = config.TIERS.index(floor)
    usual = max(config.TIERS.index(tier), lowest)
    here = config.TIERS[lowest:usual + 1][::-1]
    for current, spare in ((here[0], True), *((name, False) for name in config.TIERS[usual + 1:]),
                           *((name, True) for name in here[1:]), *((name, False) for name in here)):
        # A row that names no stronger tier still goes up to the general one.
        general = current not in tiers and config.TIERS.index(current) >= max(usual, config.TIERS.index(tier) + 1)
        for candidate in (candidates if general else tiers).get(current, ()):
            if candidate.casefold() not in blocked:
                for slug in eligible:
                    if (_dispatch_matches(provider, candidate, slug, refined=refined and not general)
                            and not (spare and reserved(slug))):
                        reasons = []
                        if missed:
                            reasons.append(f"no eligible model in {', '.join(missed)}")
                        if missed_candidates:
                            reasons.append(f"no eligible model for {', '.join(missed_candidates)}")
                        return slug, current, ". ".join(reasons) or None
            if refined and candidate not in missed_candidates:
                missed_candidates.append(candidate)
        if current not in missed:
            missed.append(current)
    return None


def _resolve_gemini_for_lane(requested: str, effort: str, *, catalog, home=None, state_root=None):
    req_raw = requested.strip()
    req = req_raw.lower()
    eff = (effort or "default").strip().lower()
    if req == "default" or catalog is None:
        return requested, Decision("requested", model=requested)
    try:
        from . import drift
        models = drift._resolver_catalog(catalog)
    except Exception:
        models = None
    if not models:
        return requested, Decision("requested", model=requested)

    synthesized: set[str] = set()
    rows = catalog.get("models") if isinstance(catalog, Mapping) else None
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, Mapping) and row.get("synthesized_family") is True and isinstance(row.get("slug"), str):
                synthesized.add(row["slug"].lower())

    try:
        excluded, successors = load_resolver_settings(home=home)
        reserved = autoroute.load_policy(str(state_root)).reserved_models if state_root else ()
    except Exception:
        return requested, Decision("unavailable")

    models_by_cf = {slug.lower(): slug for slug in models}
    reserved_tokens = tuple(t.casefold() for t in reserved if t)
    excluded_cf = {item.casefold() for item in excluded}

    def _eligible(slug: str, wanted_eff: str) -> bool:
        return (
            slug in models
            and autoroute.reserved_model_match(slug, reserved_tokens) is None
            and slug.casefold() not in excluded_cf
            and (not models[slug] or wanted_eff in models[slug])
        )

    def _order_candidates(candidates: list[str]) -> list[str]:
        def _rank(slug: str) -> tuple[int, int]:
            _, slug_eff = _split_gemini_effort(slug)
            is_synth = 1 if slug.lower() in synthesized else 0
            if eff == "default":
                eff_rank = 0 if slug_eff == "medium" else (1 if slug_eff is not None else 2)
            else:
                eff_rank = 0 if slug_eff == eff else (1 if slug_eff is not None else 2)
            return (is_synth, eff_rank)

        return sorted(candidates, key=_rank)

    def _first_eligible(candidates: list[str]) -> str | None:
        for cand in _order_candidates(candidates):
            if _eligible(cand, eff):
                return cand
        return None

    matched_slug = models_by_cf.get(req)
    if matched_slug is not None:
        if not models[matched_slug] or eff in models[matched_slug]:
            return requested, Decision("requested", model=requested)
        base, slug_eff = _split_gemini_effort(matched_slug)
        if slug_eff is not None:
            same_effort = f"{base}-{eff}"
            if _eligible(same_effort, eff):
                return requested, Decision("unavailable", model=same_effort, reason="effort_mismatch")
            if _eligible(base, eff):
                return requested, Decision("unavailable", model=base, reason="effort_mismatch")
            return requested, Decision("unavailable", model=None, reason="effort_mismatch")
        return requested, Decision("unavailable", model=None, reason="effort_not_supported")

    pin_key = req_raw if req_raw in successors else (req if req in successors else None)
    if pin_key is not None:
        target = successors[pin_key]
        if target is None:
            return requested, Decision("unavailable", model=None, reason="blocked_by_map")
        if _eligible(target, eff):
            return requested, Decision("unavailable", model=target, reason="model_not_in_catalog")
        return requested, Decision("unavailable", model=None, reason="no_eligible_replacement")

    ordered_slugs = list(models.keys())
    tokens = _gemini_tokens(req)
    suggestion: str | None = None

    if "orchestrator" in tokens:
        orch = [s for s in ordered_slugs if "orchestrator" in _gemini_tokens(s)]
        if "neon" in tokens:
            preferred = [s for s in orch if "neon" in _gemini_tokens(s)] + orch
        else:
            preferred = [s for s in orch if s == "gemini-pro-orchestrator"] + orch
        suggestion = _first_eligible(preferred)
    else:
        matched_family = next((fam for fam in _GEMINI_FAMILY_TOKENS if fam in tokens), None)
        if matched_family is not None:
            fam_slugs = [s for s in ordered_slugs if matched_family in _gemini_tokens(s)]
            suggestion = _first_eligible(fam_slugs)
        elif "flash" in tokens or "lite" in tokens:
            for fam in reversed(_GEMINI_FLASH_FAMILIES):
                fam_slugs = [s for s in ordered_slugs if fam in _gemini_tokens(s)]
                suggestion = _first_eligible(fam_slugs)
                if suggestion is not None:
                    break
        elif "pro" in tokens:
            pro_slugs = [
                s for s in ordered_slugs
                if not (_gemini_tokens(s) & {*_GEMINI_FLASH_FAMILIES, "orchestrator"})
            ]
            suggestion = _first_eligible(pro_slugs)
        elif "auto" in tokens or "gemini" in tokens:
            non_orch = [s for s in ordered_slugs if "orchestrator" not in _gemini_tokens(s)]
            suggestion = _first_eligible(non_orch)

    return requested, Decision("unavailable", model=suggestion, reason="model_not_in_catalog")


def resolve_for_lane(provider: str, requested: str, effort: str, *, catalog, home=None, state_root=None):
    """Return the requested model and a proposal, never an unqualified replacement."""
    if provider == "claude":
        model, action = resolve_claude_for_lane(requested)
        return model, Decision(action, model=model)
    if provider == "gemini":
        return _resolve_gemini_for_lane(requested, effort, catalog=catalog, home=home, state_root=state_root)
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
