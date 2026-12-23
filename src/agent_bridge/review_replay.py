"""Rebuild and scan durable review requests locally, emitting only aggregates."""

from __future__ import annotations

import hashlib
import json
import os
import re
import string
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from . import send_binding
from .backends import gemini_backend
from .execution import codex_review, codex_task

_HEX = frozenset(string.hexdigits)
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
# Extensions are free-form filenames. Keep common formats and bucket the rest.
_SUFFIXES = frozenset((
    ".c", ".cc", ".cpp", ".cs", ".css", ".csv", ".go", ".h", ".hpp", ".html",
    ".ini", ".java", ".js", ".json", ".jsonl", ".jsx", ".md", ".patch", ".php",
    ".py", ".rb", ".rs", ".rst", ".sh", ".sql", ".toml", ".ts", ".tsx", ".txt",
    ".xml", ".yaml", ".yml",
))


class _CannotRebuild(Exception):
    pass


def _object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise OSError
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError
    return value


def _historic_range(job: Path, request: dict) -> tuple[str | None, str | None, dict[str, str]]:
    try:
        queue_receipt = job / "receipt.json"
        queue = _object(queue_receipt) if os.path.lexists(queue_receipt) else {}
        if queue.get("rulebook", {}).get("offered") is True:
            raise _CannotRebuild("rulebook_snapshot_unavailable")
        harness = job / "harness"
        # A link here would hide a receipt or lead outside the queue.
        if harness.is_symlink():
            raise OSError
        receipts = []
        for folder in harness.iterdir() if harness.exists() else ():
            if folder.name.startswith("review-"):
                if folder.is_symlink():
                    raise OSError
                if os.path.lexists(folder / "receipt.json"):
                    receipts.append(folder / "receipt.json")
        if len(receipts) > 1:
            raise _CannotRebuild("review_receipt_ambiguous")
        if receipts:
            review = _object(receipts[0])
            if review.get("rulebook", {}).get("attached") is True:
                raise _CannotRebuild("rulebook_snapshot_unavailable")
            commits = {key: review[key] for key in ("base", "head", "merge_base")}
            if not all(isinstance(commit, str) and _COMMIT.fullmatch(commit) for commit in commits.values()):
                raise ValueError
            return commits["base"], commits["head"], commits
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise _CannotRebuild("review_receipt_unreadable") from None
    return request.get("base_commit", request.get("base")), request.get("head"), {}


def _payload(job: Path, request: dict, provider: str) -> tuple[bytes, Path]:
    try:
        repo = Path(request["repo"])
        brief = Path(request["brief"])
        if not repo.is_absolute() or not brief.is_absolute():
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise _CannotRebuild("review_request_invalid") from None
    try:
        if brief.is_symlink() or not brief.is_file():
            raise OSError
        with brief.open("rb") as handle:
            raw = handle.read(codex_task.MAX_BRIEF_BYTES + 1)
        if not raw or len(raw) > codex_task.MAX_BRIEF_BYTES:
            raise ValueError
        brief_text = raw.decode("utf-8-sig")
    except (OSError, ValueError):
        raise _CannotRebuild("brief_unreadable") from None
    if hashlib.sha256(raw).hexdigest() != request.get("brief_sha256"):
        raise _CannotRebuild("brief_digest_mismatch")

    base, head, recorded = _historic_range(job, request)
    if not all(isinstance(ref, str) and ref for ref in (base, head)):
        raise _CannotRebuild("review_request_invalid")
    env = {**codex_task._env(), "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    try:
        if repo.is_symlink() or (repo / ".git").is_symlink() or not (repo / ".git").exists():
            raise OSError
        review = codex_review._resolve_commits(repo, base, head, env)
        if recorded and recorded != review:
            raise ValueError
        diff, omitted = codex_review._text_diff(repo, review, env)
    except (codex_task.TaskError, OSError, ValueError):
        raise _CannotRebuild("review_range_unavailable") from None
    prompt = codex_review.build_prompt(brief_text, {**review, "diff": diff},
                                       client_derived=True, binary_omitted=bool(omitted))
    if provider == "gemini":
        prompt = gemini_backend.stdin_message(prompt.decode("utf-8", "replace")).encode("utf-8")
    return prompt, brief


def _masked_char(char: str) -> str:
    if char.isdigit():
        return "9"
    if char in _HEX:
        return "h"
    if char.isalpha():
        return "a"
    if char.isnumeric():
        return "9"
    if char in string.punctuation or unicodedata.category(char).startswith("P"):
        return char
    return " " if char.isspace() else "?"


def _shape(text: str, start: int, end: int) -> str:
    if text[start:end].isalnum():
        left, right = start, end
        while left > 0 and text[left - 1].isalnum():
            left -= 1
        while right < len(text) and text[right].isalnum():
            right += 1
        if (left, right) != (start, end):
            all_hex = all(char in _HEX for char in text[left:right])
            return f"token length={right - left} all_hex={str(all_hex).lower()}"
    before = text[max(0, start - 4):start].rsplit("\n", 1)[-1]
    after = text[end:end + 4].split("\n", 1)[0]
    return "".join(_masked_char(char) for char in before + text[start:end] + after)


def _suffix(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return suffix if suffix in _SUFFIXES else "<other>" if suffix else ""


def replay(queue: Path) -> dict:
    totals = dict(reviews=0, rebuilt=0, passed=0, refused=0, unreadable_requests=0)
    skipped: Counter[str] = Counter()
    scan_errors: Counter[str] = Counter()
    counts: Counter[tuple[str, str, str]] = Counter()
    reviews: Counter[tuple[str, str, str]] = Counter()
    class_reviews: Counter[str] = Counter()
    if queue.is_symlink():
        raise OSError
    for job in queue.iterdir():
        request_path = job / "request.json"
        if job.is_symlink() or not job.is_dir():
            continue
        try:
            if not request_path.exists() and not request_path.is_symlink():
                continue
            request = _object(request_path)
        except (OSError, ValueError, RecursionError):
            totals["unreadable_requests"] += 1
            continue
        if request.get("kind") != "review" or request.get("classification") not in (
                "client_derived", "client-derived"):
            continue
        totals["reviews"] += 1
        provider = request.get("provider")
        if provider not in ("codex", "gemini"):
            skipped["review_provider_unsupported"] += 1
            continue
        try:
            payload, brief = _payload(job, request, provider)
        except _CannotRebuild as exc:
            skipped[str(exc)] += 1
            continue
        except Exception:
            skipped["review_rebuild_failed"] += 1
            continue
        totals["rebuilt"] += 1
        hits: Counter[tuple[str, str, str]] = Counter()

        def record(name: str, path: str, text: str, start: int, end: int) -> None:
            suffix = _suffix(brief.name if path == "<brief>" else path)
            hits[name, suffix, _shape(text, start, end)] += 1

        try:
            classes, _ = send_binding._review_identifiers(payload, provider, on_match=record)
        except Exception:
            totals["refused"] += 1
            scan_errors[send_binding.REFUSED_REVIEW_CHECK] += 1
            continue
        totals["refused" if classes else "passed"] += 1
        class_reviews.update(classes)
        counts.update(hits)
        reviews.update(hits.keys())
    shapes = defaultdict(list)
    class_counts: Counter[str] = Counter()
    for (name, suffix, shape), count in sorted(counts.items()):
        shapes[name].append({"suffix": suffix, "shape": shape, "matches": count,
                             "reviews": reviews[name, suffix, shape]})
        class_counts[name] += count
    return {"totals": totals, "skipped": dict(skipped), "scan_errors": dict(scan_errors),
            "classes": {name: {"matches": class_counts[name], "reviews": class_reviews[name],
                               "shapes": shapes[name]}
                        for name in sorted(send_binding.IDENTIFIER_CLASSES)}}
