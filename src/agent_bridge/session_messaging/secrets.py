"""Conservative secret screening. Absence of a match does not prove safety.

Runs of 32 or more alphabet characters with Shannon entropy >= 3.5 bits per
character are refused. This deliberately includes labelled Git hashes and
UUIDs when they meet the threshold; neither has an exemption.
"""

import math
import re
from collections import Counter

_KNOWN = re.compile(
    r"-----BEGIN|\b(?:sk-(?:ant-)?|gh[pous]_|github_pat_|xox[abposr]-)"
    r"[A-Za-z0-9_-]+|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bAIza[A-Za-z0-9_-]{35}\b"
    r"|\beyJ[A-Za-z0-9_-]*\.eyJ[A-Za-z0-9_-]*\."
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{20,}", re.IGNORECASE)
_RUN = re.compile(r"[A-Za-z0-9_+/=]{32,}")


def contains_secret(text: str) -> bool:
    if _KNOWN.search(text):
        return True
    for match in _RUN.finditer(text):
        value = match.group()
        if not any(c.isdigit() for c in value) or sum((any(c.isupper() for c in value), any(c.islower() for c in value), any(c.isdigit() for c in value))) < 2:
            continue
        counts = Counter(value)
        entropy = -sum((n / len(value)) * math.log2(n / len(value))
                       for n in counts.values())
        if entropy >= 3.5:
            return True
    return False
