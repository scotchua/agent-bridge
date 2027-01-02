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
from collections.abc import Callable
from pathlib import Path

from . import operator_settings, send_binding, store

VALID_SECONDS = 7 * 24 * 3600
PHRASE = "allow once"
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SIDES = {"base", "head", "brief", "prompt", "diff"}
_REDACTED = "<redacted path>"
_COMPANY = {"codex": "OpenAI", "gemini": "Google"}
# The review check lists at most this many places, so a full list may be partial.
_MAX_LISTED = 20


class ApprovalError(Exception):
    """A fixed message for the operator."""


def _read_receipt(job: Path) -> dict | None:
    """The job's review receipt. A link could lead outside the queue.

    A job that moved to another model has one for each run. Only the last can be refused.
    """
    harness = job / "harness"
    if job.is_symlink() or harness.is_symlink() or not harness.is_dir():
        return None
    found = []
    for folder in harness.iterdir():
        if folder.name.startswith("review-"):
            path = folder / "receipt.json"
            if folder.is_symlink() or path.is_symlink():
                return None
            if path.is_file():
                found.append(json.loads(path.read_text(encoding="utf-8")))
    if len(found) > 1:
        found = [receipt for receipt in found if isinstance(receipt, dict) and receipt.get("status") == "refused"]
    return found[0] if len(found) == 1 and isinstance(found[0], dict) else None


def _valid_place(place) -> bool:
    return (isinstance(place, dict) and isinstance(place.get("path"), str) and place["path"] != ""
            and send_binding.safe_review_path(place["path"]) == place["path"]
            and type(place.get("line")) is int and place["line"] >= 1
            and place.get("side") in _SIDES and isinstance(place.get("class"), str))


def refused_review(queue_root: Path, job_id: str) -> dict:
    """The refused review's receipt, checked field by field."""
    if not _JOB_ID.fullmatch(job_id):
        raise ApprovalError("That is not a job id. It should be 32 letters and numbers.")
    try:
        receipt = _read_receipt(queue_root / job_id)
    except (OSError, ValueError, RecursionError):
        receipt = None
    if receipt is None:
        raise ApprovalError("No single finished review was found for that job.")
    if receipt.get("status") != "refused" or receipt.get("reason") != send_binding.REFUSED_IDENTIFIERS:
        raise ApprovalError("That review was not blocked for containing a possible identifier.")
    digest, classes = receipt.get("review_sha256"), receipt.get("identifier_classes")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ApprovalError("That review cannot be approved. If an older version blocked it, send it again and use "
                            "the new job id. Otherwise it holds text that cannot be read reliably.")
    places = receipt.get("identifier_locations")
    if (receipt.get("reviewer_provider") not in _COMPANY
            or not isinstance(receipt.get("repo"), str)
            or not all(isinstance(receipt.get(key), str) and _COMMIT.fullmatch(receipt[key])
                       for key in ("base", "head"))
            or not isinstance(classes, list) or not classes
            or not all(isinstance(name, str) and name in send_binding.IDENTIFIER_CLASSES for name in classes)
            or not isinstance(places, list) or not all(map(_valid_place, places))
            # Every class being approved must have a place to look at.
            or {place["class"] for place in places} != set(classes)):
        raise ApprovalError("That review's record is incomplete, so it cannot be approved.")
    if len(places) >= _MAX_LISTED:
        raise ApprovalError("That review has too many matches to list them all, so it cannot be approved here.")
    if any(place["path"] == _REDACTED for place in places):
        raise ApprovalError("A match is in a file whose own name may hold an identifier, so it cannot be shown "
                            "or approved here.")
    return receipt


def describe(receipt: dict) -> str:
    """What the operator is approving. Repository text is quoted and escaped."""
    def where(place: dict) -> str:
        line = f"line {place['line']}"
        if place["side"] == "brief":
            return f"the review brief, {line}"
        if place["side"] == "prompt":
            return f"the bridge's own instructions, {line}"
        if place["side"] == "diff":
            return f"the list of changes, {line}"
        return f"file {ascii(place['path'])}, {line}" + (" (old version)" if place["side"] == "base" else "")

    lines = [f"Repository: {ascii(send_binding.safe_review_path(receipt['repo']))}",
             f"Commits: {receipt['base'][:12]} to {receipt['head'][:12]}",
             f"Reviewer: {receipt['reviewer_provider'].capitalize()} ({_COMPANY[receipt['reviewer_provider']]})",
             "Possible identifiers:"]
    lines += [f"  {place['class']}: {where(place)}" for place in receipt["identifier_locations"]]
    return "\n".join(lines)


def seen(receipt: dict, *, home=None, environ=None) -> str:
    """What a card showed: this exact review, and how many yeses it already had."""
    folder = os.path.join(operator_settings.state_home(home, environ), send_binding.EXCEPTIONS_DIR)
    prefix = send_binding.review_exception_prefix(receipt["review_sha256"])
    try:
        given = sum(name.startswith(prefix) and name.endswith(".json") for name in os.listdir(folder))
    except FileNotFoundError:
        given = 0
    except OSError:
        raise ApprovalError("The saved approvals could not be read.") from None
    return f"{receipt['review_sha256']}:{given}"


def grant_shown(receipt: dict, shown: str, *, approval_ref: str, record: Callable[[], None],
                home=None, environ=None) -> str:
    """One yes from a card. Two open cards for the same review can't both count."""
    folder = os.path.join(operator_settings.state_home(home, environ), send_binding.EXCEPTIONS_DIR)
    try:
        with store.file_lock(os.path.join(folder, "card.lock")):
            if seen(receipt, home=home, environ=environ) != shown:
                raise ApprovalError("That review changed or was approved after it was shown. This answer was not used.")
            record()
            return grant(receipt, approval_ref=approval_ref, home=home, environ=environ)
    except OSError:
        raise ApprovalError("The approval could not be saved.") from None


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
        store.secure_mkdir(folder)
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
