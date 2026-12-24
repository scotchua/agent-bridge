"""Let the operator allow one refused code review, once.

A client-derived review that seems to hold an identifier is refused. This shows
where each match is, never its value, and on a typed yes writes one exception
for exactly that review and reviewer. ``send_binding`` checks and spends it.

It asks at a terminal so a script cannot approve by accident. That is not a
boundary against a program already running as the same user, which could write
the exception file itself.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import operator_settings, send_binding

VALID_SECONDS = 7 * 24 * 3600
PHRASE = "allow once"
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_COMPANY = {"codex": "OpenAI", "gemini": "Google"}
# The review check lists at most this many places, so a full list may be partial.
_MAX_LISTED = 20


class ApprovalError(Exception):
    """A fixed message for the operator."""


def refused_review(queue_root: Path, job_id: str) -> dict:
    """The refused review's receipt, checked field by field."""
    if not _JOB_ID.fullmatch(job_id):
        raise ApprovalError("That is not a job id. It should be 32 letters and numbers.")
    try:
        paths = sorted((queue_root / job_id / "harness").glob("review-*/receipt.json"),
                       key=lambda path: path.stat().st_mtime)
        receipt = json.loads(paths[-1].read_text(encoding="utf-8")) if paths else None
    except (OSError, ValueError, RecursionError):
        receipt = None
    if not isinstance(receipt, dict):
        raise ApprovalError("No finished review was found for that job.")
    if receipt.get("status") != "refused" or receipt.get("reason") != send_binding.REFUSED_IDENTIFIERS:
        raise ApprovalError("That review was not blocked for containing a possible identifier.")
    digest, classes = receipt.get("review_sha256"), receipt.get("identifier_classes")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ApprovalError("That review was blocked by an older version. Send it again, then approve the new job.")
    places = receipt.get("identifier_locations")
    if (receipt.get("reviewer_provider") not in _COMPANY
            or not isinstance(classes, list) or not classes
            or not all(name in send_binding.IDENTIFIER_CLASSES for name in classes if isinstance(name, str))
            or not all(isinstance(name, str) for name in classes)
            or not isinstance(places, list) or not places
            or not all(isinstance(place, dict) for place in places)):
        raise ApprovalError("That review's record is incomplete, so it cannot be approved.")
    if len(places) >= _MAX_LISTED:
        raise ApprovalError("That review has too many matches to list them all, so it cannot be approved here.")
    return receipt


def describe(receipt: dict) -> str:
    """What the operator is approving. Escaped, because paths come from the repository."""
    def plain(value) -> str:
        return ascii(str(value))[1:-1]

    lines = [f"Repository: {plain(receipt.get('repo'))}",
             f"Commits: {plain(receipt.get('base'))[:12]} to {plain(receipt.get('head'))[:12]}",
             f"Reviewer: {receipt['reviewer_provider'].capitalize()} ({_COMPANY[receipt['reviewer_provider']]})",
             "Possible identifiers:"]
    for place in receipt["identifier_locations"]:
        side = " (old version)" if place.get("side") == "base" else ""
        lines.append(f"  {plain(place.get('class'))}: {plain(place.get('path'))} line {plain(place.get('line'))}{side}")
    return "\n".join(lines)


def grant(receipt: dict, *, approval_ref: str, now: float | None = None, home=None, environ=None) -> str:
    """Write the exception and confirm the send check accepts it."""
    now = time.time() if now is None else now
    digest, provider = receipt["review_sha256"], receipt["reviewer_provider"]
    classes = sorted(set(receipt["identifier_classes"]))
    exception_id = send_binding.new_review_exception_id(digest)
    folder = os.path.join(operator_settings.state_home(home, environ), send_binding.EXCEPTIONS_DIR)
    path = os.path.join(folder, exception_id + ".json")
    document = {"exception_id": exception_id, "approval_ref": approval_ref, "body_sha256": digest,
                "route": "execution", "provider": provider, "classes": classes,
                "expires_at": now + VALID_SECONDS}
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, sort_keys=True)
    except OSError:
        raise ApprovalError("The approval could not be saved.") from None
    try:
        send_binding._load_exception(exception_id, body_sha256=digest, route="execution", provider=provider,
                                     classes=tuple(classes), now=now, home=home, environ=environ)
    except send_binding.SendRefused:
        os.unlink(path)
        raise ApprovalError("The approval could not be saved safely. Check who can write to "
                            "the bridge's settings folder.") from None
    return exception_id
