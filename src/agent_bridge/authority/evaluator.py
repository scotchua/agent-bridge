"""Pure Mode B evaluation of caller-supplied association snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from types import MappingProxyType
from typing import Iterable, Mapping

from .envelope import ActionEnvelope
from .grant_store import GrantAssociation
from .reserved import is_reserved


@dataclass(frozen=True)
class EvaluationRequest:
    classified_effects: frozenset[str]
    changed_paths: tuple[str, ...]
    dependency_changed: bool
    evidence: Mapping[str, str]
    attempts_used: Mapping[str, int]
    leak_scan: object = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "classified_effects", frozenset(self.classified_effects))
        object.__setattr__(self, "changed_paths", tuple(self.changed_paths))
        for name in ("evidence", "attempts_used"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))


@dataclass(frozen=True)
class Decision:
    outcome: str
    reason: str
    grant_digest: str | None = None
    evidence_digests: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if self.evidence_digests is not None:
            object.__setattr__(self, "evidence_digests",
                               MappingProxyType(dict(self.evidence_digests)))


def evaluate_mode_b(envelope: ActionEnvelope, request: EvaluationRequest,
                    grants: Iterable[GrantAssociation], now: datetime,
                    reserved_patterns: Iterable[str]) -> Decision:
    patterns = tuple(reserved_patterns)
    # Validate every path even when an earlier path is reserved.
    reserved = [is_reserved(path, patterns) for path in request.changed_paths]
    if any(reserved):
        return Decision("STAGE", "reserved_path")
    if request.dependency_changed:
        return Decision("STAGE", "dependency_change")
    selected = sorted(
        (item.grant for item in grants if item.is_live(now)
         and item.grant.action == envelope.action_type
         and item.grant.resource == envelope.target),
        key=lambda grant: grant.payload_digest())
    if not selected:
        return Decision("STAGE", "no_live_grant")
    if any(request.classified_effects.intersection(grant.forbidden_effects)
           for grant in selected):
        return Decision("STAGE", "forbidden_effect")
    envelope_digests = set(envelope.inputs.values()) | set(envelope.artifacts.values())
    first_failure = None
    for grant in selected:
        used_evidence = {}
        reason = None
        if not request.classified_effects.issubset(grant.allowed_effects):
            reason = "effect_not_allowed"
        else:
            for name in grant.requires:
                if name == "leak_scan_clean":
                    from .leakscan import ScanEvidence, artifact_binding
                    proof = request.leak_scan
                    if not isinstance(proof, ScanEvidence) or not proof.matches(envelope):
                        return Decision("STAGE", "leak_scan_missing_or_failed")
                    used_evidence[name] = artifact_binding(envelope)
                    continue
                digest = request.evidence.get(name)
                if digest is None:
                    reason = "missing_evidence"
                elif (not isinstance(digest, str)
                      or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None):
                    reason = "invalid_evidence"
                elif digest not in envelope_digests:
                    reason = "evidence_not_in_envelope"
                if reason:
                    break
                used_evidence[name] = digest
            if reason is None:
                attempts = request.attempts_used.get(grant.payload_digest(), 0)
                if type(attempts) is not int or attempts < 0:
                    reason = "invalid_attempts_used"
                elif attempts >= grant.caps["max_attempts"]:
                    reason = "attempt_cap_reached"
        if reason is None:
            return Decision("AUTHORIZE", "grant_authorized", grant.payload_digest(),
                            used_evidence)
        if first_failure is None:
            first_failure = Decision(
                "STAGE" if grant.on_missing_evidence == "stage" else "REFUSE", reason)
    return first_failure
