"""Fail-closed diff scanning; operator deny terms never ship with code."""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from types import MappingProxyType

from .envelope import _canonical

# Deliberately generic. Names and client identifiers come exclusively from policy.
PATTERNS = (
    r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[^\s/\\]+",
    r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",
    r"(?i)\b[\w-]+\.(?:local|internal|lan)\b",
    # Known DNS suffixes avoid treating os.path.exists as a hostname.
    # Scan literals, comments and identifiers alike; a .py suffix is no exemption.
    r"\b(?:[A-Za-z0-9][A-Za-z0-9-]*\.){2,}(?i:com|org|net|edu|gov|io|dev|app|co|uk|invalid)\b",
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
    r"(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,}[0-9a-fA-F]{0,4}(?![\w:])",
    r"\b\d{9,}\b",
)


def artifact_binding(envelope):
    return hashlib.sha256(_canonical(dict(envelope.artifacts)).encode()).hexdigest()


@dataclass(frozen=True)
class ScanEvidence:
    envelope_digest: str
    artifacts: object
    clean: bool
    reason: str

    def __post_init__(self):
        object.__setattr__(self, "artifacts", MappingProxyType(dict(self.artifacts)))

    def matches(self, envelope):
        return (self.clean is True and self.envelope_digest == envelope.digest()
                and dict(self.artifacts) == dict(envelope.artifacts)
                and bool(envelope.artifacts))


def scan(envelope, source, policy_dir):
    """Scan every bound artifact, not caller-selected paths or claimed results."""
    reason = "scanner_error"
    try:
        terms = (Path(policy_dir) / "deny-terms.txt").read_text(encoding="utf-8").splitlines()
        terms = [term.strip().casefold() for term in terms
                 if term.strip() and not term.lstrip().startswith("#")]
        if not terms:
            return ScanEvidence(envelope.digest(), envelope.artifacts, False, "missing_term_list")
        if not envelope.artifacts:
            return ScanEvidence(envelope.digest(), {}, False, "missing_diff")
        for name, digest in envelope.artifacts.items():
            content = source.read(name)
            if hashlib.sha256(content).hexdigest() != digest:
                return ScanEvidence(envelope.digest(), envelope.artifacts, False, "artifact_mismatch")
            text = content.decode("utf-8")
            if any(term in text.casefold() for term in terms) or any(
                    re.search(pattern, text) for pattern in PATTERNS):
                return ScanEvidence(envelope.digest(), envelope.artifacts, False, "leak_detected")
        return ScanEvidence(envelope.digest(), envelope.artifacts, True, "clean")
    except FileNotFoundError:
        reason = "missing_term_list"
    except Exception:
        pass
    return ScanEvidence(envelope.digest(), envelope.artifacts, False, reason)
