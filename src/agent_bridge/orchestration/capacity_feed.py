"""Turn local usage snapshots into trusted capacity refusals, and nothing else.

The capacity snapshots written by the operator's usage tooling (one
``<source>.json`` per provider, schema 1) say how much of each usage window is
spent.  This feeder reads them and, when a fresh, well-formed window is at or
over the operator's ceiling, records that route as **unavailable** in the
routing ledger until the window resets.

**Refusals only.**  Every schema-1 snapshot carries
``account_binding: "unverified"``, and an unverified account binding cannot
support automatic routing, so a snapshot is never evidence that a route *is*
available.  It is good evidence that a route is not: usage inside a window
only rises until the window resets, so a window at or over the ceiling stays
there until ``resets_at``.  The feeder therefore never writes
``available=True`` or touches another writer's row.  It may expire its own
fresh refusal early only when a newer valid snapshot shows that every window
which caused it has reset.  A lower number alone never shortens a refusal,
and it never ends a refusal while it covers an earlier writer's refusal.
Anyone able to run it can only narrow capacity or remove this feeder's own
refusal on reset evidence.

**Fail closed.**  A missing, unreadable, malformed, stale or future-dated
snapshot, or one whose window has already reset, writes nothing.  Nothing
written means the ledger keeps whatever it had, and missing or stale capacity
already blocks reassignment.

Snapshots and buckets older than 15 minutes are stale, except that Codex
refusals accept up to 70 minutes because its reader runs at most hourly.

**No default ceiling.**  The ceiling is the operator's number.  The command
refuses to run without one rather than invent it.

The validation follows the snapshot reader's own report check field for
field, and is stricter where a writer of trusted rows must be: a stale
snapshot, or a malformed value in any available bucket, rejects the whole
snapshot instead of only that bucket.  It is re-implemented, not imported,
because this package must not depend on the operator's private tooling.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import runner
from ..capacity_router import (CapacityObservation, MAX_FRESHNESS_SECONDS,
                               RoutingError, StageRouter)
from . import ceiling_override
from .ceiling_override import OVERRIDE_LEAD_SECONDS
from .config import OrchestrationConfigError, load

#: Recorded on every refusal this feeder writes.  Not a replayed source, so
#: presence and declaration cannot clear it while it is fresh.
FEED_SOURCE = "quota:over-ceiling"
#: The snapshot format this feeder understands.  Anything else is unknown.
SNAPSHOT_SCHEMA = 1
#: Default snapshot and bucket age limit; Codex refusals have an override.
MAX_AGE_SECONDS = 15 * 60
#: Codex's reader is rate-limited to one read per hour.
MAX_AGE_SECONDS_BY_ROUTE = {"codex": 70 * 60}
#: Matches the snapshot reader: tolerated clock disagreement.
CLOCK_SKEW_SECONDS = 5 * 60
#: The latest timestamp the snapshot reader accepts (9999-12-31).
MAX_EPOCH = 253402300799
#: Snapshot files are a few hundred bytes; refuse anything absurd.
MAX_SNAPSHOT_BYTES = 64 * 1024
#: Snapshot source -> routing ledger route.  ``local`` has no usage window.
SOURCES = {"codex": "codex", "claude": "claude", "gemini": "gemini"}
_CODEX_LIMIT = re.compile(r"codex|legacy|bucket_[a-f0-9]{16}|bucket_[0-9]+")
#: The only bucket states other than ``available`` the snapshot writer emits.
_UNKNOWN_STATES = {"unknown (absent)", "unknown (partial)"}
#: A reset's replacement window must move materially, not merely jitter.
RESET_ADVANCE_SECONDS = 10 * 60
#: Legacy suspended-refusal file migrated once into ``ceiling_suspensions``.
SUSPENDED_FILE = "ceiling-override-suspended.json"


def _number(value: Any, *, low: float | None = None,
            high: float | None = None) -> int | float | None:
    """A finite JSON number in bounds, never a string or a bool."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:  # A whole number too large to be a float.
        return None
    if (low is not None and value < low) or (high is not None and value > high):
        return None
    return value


def load_snapshot(snapshot_dir: Path, source: str) -> dict | None:
    path = snapshot_dir / f"{source}.json"
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_SNAPSHOT_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def usable_buckets(snapshot: dict | None, source: str, now: float, *,
                   max_age_seconds: float = MAX_AGE_SECONDS) -> tuple[str, list[dict]]:
    """``(reason, buckets)``: the fresh, well-formed, unreset windows only.

    Any shape problem anywhere in the snapshot rejects the whole snapshot,
    including a value in an available bucket that is not a number in bounds,
    and so does a stale snapshot.  A bucket that is only absent, partial,
    stale, future-dated or reset is skipped on its own.

    The feeder supplies its per-route age limit; other readers retain the
    default 15-minute limit.
    """
    schema = snapshot.get("schema") if snapshot else None
    if type(schema) is not int or schema != SNAPSHOT_SCHEMA or snapshot.get("source") != source:
        return "snapshot_unknown", []
    allowed_bindings = {"google_oauth_verified"} if source == "gemini" else {"unverified"}
    if snapshot.get("status") != "available" or snapshot.get("account_binding") not in allowed_bindings:
        return "snapshot_unknown", []
    received = _number(snapshot.get("received_at"), low=0)
    if received is None or received > now + CLOCK_SKEW_SECONDS:
        return "snapshot_clock_anomaly", []
    if now - received > max_age_seconds:
        return "snapshot_stale", []
    buckets = snapshot.get("buckets")
    if not isinstance(buckets, list) or any(not isinstance(b, dict) for b in buckets):
        return "snapshot_malformed", []
    usable: list[dict] = []
    for bucket in buckets:
        if source == "claude" and bucket.get("window") not in {"five_hour", "seven_day"}:
            return "snapshot_malformed", []
        if source == "codex" and (bucket.get("scope") not in {"primary", "secondary"}
                                  or not isinstance(bucket.get("limit"), str)
                                  or not _CODEX_LIMIT.fullmatch(bucket["limit"])):
            return "snapshot_malformed", []
        if bucket.get("status") != "available":
            # A list or dict status is unhashable: checked as a string first
            # so it rejects the snapshot instead of raising.
            if not isinstance(bucket.get("status"), str) or bucket["status"] not in _UNKNOWN_STATES:
                return "snapshot_malformed", []
            continue
        fields = {"used_percent": (0, 100), "freshness_at": (0, None),
                  "resets_at": (0, MAX_EPOCH)}
        if source == "codex":
            fields["window_minutes"] = (1, 525600)
        values = {name: _number(bucket.get(name), low=low, high=high)
                  for name, (low, high) in fields.items()}
        if any(values[name] is None and bucket.get(name) is not None for name in fields):
            # A value present but not a number in bounds is not one to skip
            # quietly: the rest of the snapshot is suspect too.
            return "snapshot_malformed", []
        if any(value is None for value in values.values()):
            continue
        used, fresh, reset = values["used_percent"], values["freshness_at"], values["resets_at"]
        if fresh > now + CLOCK_SKEW_SECONDS or now - fresh > max_age_seconds or reset <= now:
            continue
        if source == "codex":
            window = values["window_minutes"]
            # JSON 300 and 300.0 describe the same bounded numeric window.
            window_text = str(int(window)) if float(window).is_integer() else str(window)
            key = f"codex|{bucket['scope']}|{bucket['limit']}|{window_text}"
        elif source == "gemini":
            scope = str(bucket.get("scope") or "default")
            label = str(bucket.get("window") or bucket.get("limit") or "quota")
            bname = str(bucket.get("name") or "")
            key = f"gemini|{scope}|{label}" + (f"|{bname}" if bname and bname != label else "")
        else:
            key = f"claude|{bucket['window']}"
        usable.append({"key": key, "used_percent": used, "resets_at": float(reset)})
    return ("ok" if usable else "no_usable_window"), usable


def _fresh_refusal(rows: list[dict], route: str, now: float) -> dict | None:
    for row in rows:
        if (row["route"] == route and row["trusted"] and not row["available"]
                and row["fresh_until"] >= now):
            return row
    return None


def _validate_causes(causes: Any) -> list[dict] | None:
    if not isinstance(causes, list) or not causes:
        return None
    result = []
    for cause in causes:
        if not isinstance(cause, dict) or set(cause) != {"key", "resets_at", "used_percent"}:
            return None
        key = cause["key"]
        reset = _number(cause["resets_at"], low=0, high=MAX_EPOCH)
        used = _number(cause["used_percent"], low=0, high=100)
        if not isinstance(key, str) or not key or reset is None or used is None:
            return None
        result.append({"key": key, "resets_at": float(reset), "used_percent": used})
    return result


def _causes(text: str | None) -> list[dict] | None:
    """Read only cause records produced by this feeder's narrow schema."""
    try:
        causes = json.loads(text) if text is not None else None
    except (TypeError, json.JSONDecodeError):
        return None
    return _validate_causes(causes)


def _load_suspended(snapshot_dir: Path) -> dict[str, dict[str, Any]]:
    """Read suspended over-ceiling entries, tolerating missing or corrupt data."""
    path = snapshot_dir / SUSPENDED_FILE
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_SNAPSHOT_BYTES + 1)
    except OSError:
        return {}
    if len(raw) > MAX_SNAPSHOT_BYTES:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    valid_routes = set(SOURCES.values())
    result: dict[str, dict[str, Any]] = {}
    for route, entry in data.items():
        if route not in valid_routes or not isinstance(entry, dict):
            continue
        until = _number(entry.get("until"), low=0, high=MAX_EPOCH)
        causes = _validate_causes(entry.get("causes"))
        if until is None or causes is None:
            continue
        result[route] = {"until": float(until), "causes": causes}
    return result


def _migrate_suspended_file(
    router: StageRouter, snapshot_dir: Path, *, dry_run: bool
) -> dict[str, dict[str, Any]]:
    """One-time migration of the legacy JSON suspended file into the router table.

    In dry-run mode returns valid legacy entries without modifying the router
    or deleting the file.
    """
    legacy_path = snapshot_dir / SUSPENDED_FILE
    if not os.path.lexists(legacy_path):
        return {}
    legacy = _load_suspended(snapshot_dir)
    if dry_run:
        return legacy
    for route, entry in sorted(legacy.items()):
        existing = router.ceiling_suspension(route)
        prior_causes = _causes(existing["causes"]) if existing is not None else None
        merged = _merge_causes(prior_causes or [], entry["causes"])
        router.suspend_ceiling(route, until=entry["until"], causes=merged)
    try:
        legacy_path.unlink()
    except OSError:
        pass
    return {}


def _suspension_for(
    router: StageRouter, route: str, legacy: Mapping[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Read one route's current ceiling suspension, merging any dry-run legacy entry."""
    row = router.ceiling_suspension(route)
    until_candidates: list[float] = []
    cause_groups: list[list[dict]] = []
    if row is not None:
        row_until = _number(row.get("until"), low=0, high=MAX_EPOCH)
        row_causes = _causes(row.get("causes"))
        if row_until is not None and row_causes is not None:
            until_candidates.append(float(row_until))
            cause_groups.append(row_causes)
    if route in legacy:
        until_candidates.append(float(legacy[route]["until"]))
        cause_groups.append(legacy[route]["causes"])
    if not until_candidates:
        return None
    return {
        "until": max(until_candidates),
        "causes": json.loads(_merge_causes(*cause_groups)),
    }


def _merge_causes(*groups: list[dict]) -> str:
    """Combine cause sets by key, retaining the stronger/latest evidence."""
    merged: dict[str, dict] = {}
    for group in groups:
        for cause in group:
            old = merged.get(cause["key"])
            if old is None:
                merged[cause["key"]] = dict(cause)
            elif abs(cause["resets_at"] - old["resets_at"]) >= RESET_ADVANCE_SECONDS:
                # The window started over, so the earlier one says nothing about it.
                merged[cause["key"]] = dict(max(old, cause, key=lambda one: one["resets_at"]))
            else:
                old["resets_at"] = max(old["resets_at"], cause["resets_at"])
                old["used_percent"] = max(old["used_percent"], cause["used_percent"])
    return json.dumps([merged[key] for key in sorted(merged)], sort_keys=True,
                      separators=(",", ":"))


def _has_reset_evidence(causes: list[dict], usable: list[dict], ceiling_percent: float,
                        now: float) -> bool:
    by_key: dict[str, list[dict]] = {}
    for bucket in usable:
        by_key.setdefault(bucket["key"], []).append(bucket)
    if any(len(buckets) != 1 for buckets in by_key.values()):
        # The snapshot does not identify which duplicate describes the
        # window, so none of it is reset evidence.
        return False
    for cause in causes:
        if cause["resets_at"] <= now:
            continue
        matching = by_key.get(cause["key"], [])
        if len(matching) != 1:
            return False
        bucket = matching[0]
        if (bucket["resets_at"] < cause["resets_at"] + RESET_ADVANCE_SECONDS
                or bucket["used_percent"] >= ceiling_percent
                or bucket["used_percent"] >= cause["used_percent"]):
            return False
    return True


def _matching_record(router: StageRouter, route: str, existing: dict) -> tuple[dict | None, list[dict] | None]:
    """Return the exact cause row and parseable causes for a current refusal."""
    record = router.refusal_causes(route)
    if (record is None or record["source"] != existing["source"]
            or record["observed_at"] != existing["observed_at"]):
        return record, None
    return record, _causes(record["causes"])


def last_windows(router: StageRouter, route: str, now: float) -> list[dict]:
    """Each usage window as it was last read, until it resets."""
    try:
        saved = json.loads(router.usage_windows(route) or "[]")
    except (TypeError, ValueError, RecursionError):
        return []
    return [one for one in (saved if isinstance(saved, list) else []) if isinstance(one, dict)
            and _number(one.get("seen_at"), low=0, high=MAX_EPOCH) is not None
            and _validate_causes([_cause(one)]) and one["resets_at"] > now]


def _cause(window: dict) -> dict:
    return {name: window.get(name) for name in ("key", "resets_at", "used_percent")}


def _remember(router: StageRouter, route: str, usable: list[dict], read_at: float, now: float) -> list[dict]:
    """Every window as last read, this reading included."""
    windows = {one["key"]: one for one in last_windows(router, route, now)}
    for bucket in sorted(usable, key=lambda one: one["used_percent"]):
        windows[bucket["key"]] = _cause(bucket) | {"seen_at": read_at}
    return list(windows.values())


def _hold_until(existing: dict | None, record: dict | None,
                causes: list[dict] | None) -> float | None:
    """The earlier refusal this feeder must not supersede by lifting."""
    holds: list[float] = []
    if existing is not None:
        if existing["source"] != FEED_SOURCE or causes is None:
            holds.append(float(existing["fresh_until"]))
        if record is not None and causes is not None:
            prior_hold = _number(record["hold_until"], low=0, high=MAX_EPOCH)
            if prior_hold is not None:
                holds.append(float(prior_hold))
    return max(holds) if holds else None


def _parse_reset_epoch(raw_reset: Any) -> float | None:
    num = _number(raw_reset, low=0, high=MAX_EPOCH)
    if num is not None:
        return float(num)
    if isinstance(raw_reset, str) and raw_reset.strip():
        iso = raw_reset.strip()
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(iso)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        epoch = parsed.timestamp()
        return _number(epoch, low=0, high=MAX_EPOCH)
    return None


def collect_gemini_snapshot(agy_bin: str | Path, snapshot_dir: Path, *, now: float | None = None) -> Path | None:
    """Poll `agy usage --json` with allowlisted env and write `gemini.json`."""
    exe = os.path.expanduser(str(agy_bin))
    if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
        return None
    # Imported here, not at module load: the gate hook imports this module, and
    # gemini_task pulls in claude_task, whose DEFAULT_TASK_ROOT calls Path.home(),
    # which raises on Windows when the hook runs with a scrubbed environment.
    from ..execution import gemini_task
    env = runner.env_with_script_runtime(exe, gemini_task._env())
    account_binding = "unverified"
    account_domain: str | None = None
    try:
        auth_proc = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            [exe, "login", "--status"],
            capture_output=True, text=True, env=env, timeout=15, check=False, shell=False,
        )
        if auth_proc.returncode == 0:
            auth_txt = auth_proc.stdout + "\n" + auth_proc.stderr
            low = auth_txt.lower()
            m = gemini_task._SIGNED_IN_RE.search(auth_txt)
            if m and "(google oauth)" in low and not any(
                bad in low for bad in ("not signed in", "not logged in", "not authenticated", "api key", "vertex")
            ):
                account_binding = "google_oauth_verified"
                account_domain = m.group(1).lower()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            [exe, "usage", "--json"],
            capture_output=True, text=True, env=env, timeout=15, check=False, shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        raw = json.loads(proc.stdout)
    except ValueError:
        return None
    ts = time.time() if now is None else float(now)
    buckets: list[dict[str, Any]] = []
    groups = raw.get("command", {}).get("data", {}).get("groups") if isinstance(raw, dict) else None
    if isinstance(groups, list):
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            grp_name = str(grp.get("name") or "default")
            for item in (grp.get("buckets") or []):
                if not isinstance(item, dict):
                    continue
                used = _number(item.get("used_percent"), low=0, high=100)
                reset = _parse_reset_epoch(item.get("resets_at"))
                if used is not None and reset is not None:
                    bucket_doc: dict[str, Any] = {
                        "scope": grp_name,
                        "window": str(item.get("window") or item.get("name") or grp_name or "quota"),
                        "status": "available",
                        "used_percent": used,
                        "freshness_at": ts,
                        "resets_at": reset,
                    }
                    if item.get("name"):
                        bucket_doc["name"] = str(item["name"])
                    buckets.append(bucket_doc)
    snapshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    out_path = snapshot_dir / "gemini.json"
    doc: dict[str, Any] = {
        "schema": SNAPSHOT_SCHEMA,
        "source": "gemini",
        "status": "available" if buckets else "unavailable",
        "account_binding": account_binding,
        "received_at": ts,
        "buckets": buckets,
    }
    if account_domain:
        doc["account_domain"] = account_domain
    payload = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".gemini.", dir=str(snapshot_dir))
    try:
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            os.close(fd)
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return out_path


def feed(router: StageRouter, snapshot_dir: Path, ceiling_percent: float, *,
         now: float | None = None, dry_run: bool = False,
         route_ceilings: Mapping[str, float] | None = None,
         override_dir: Path | None = None, override_owner_uid: int = 0,
         override_trust_root: Path | None = None) -> list[dict]:
    """One pass over every source.  Returns what was decided for each route."""
    if _number(ceiling_percent, low=0, high=100) is None or ceiling_percent <= 0:
        raise ValueError("ceiling_percent must be a number above 0 and at most 100")
    validated_ceilings: dict[str, float] = {}
    for route_name, limit in (route_ceilings or {}).items():
        if route_name not in SOURCES.values():
            raise ValueError(f"unknown route ceiling {route_name!r}")
        if isinstance(limit, bool):
            raise ValueError(f"ceiling for {route_name!r} must be above 0 and at most 100")
        parsed_limit = _number(limit, low=0, high=100)
        if parsed_limit is None or parsed_limit <= 0:
            raise ValueError(f"ceiling for {route_name!r} must be above 0 and at most 100")
        validated_ceilings[route_name] = float(parsed_limit)
    now = router.clock() if now is None else now
    effective_override_dir = (
        ceiling_override.DEFAULT_OVERRIDE_DIR if override_dir is None else override_dir
    )
    effective_trust_root = Path("/") if override_trust_root is None else override_trust_root
    legacy_suspended = _migrate_suspended_file(router, snapshot_dir, dry_run=dry_run)
    results = []
    for source, route in sorted(SOURCES.items()):
        effective_ceiling = validated_ceilings.get(route, float(ceiling_percent))
        override = ceiling_override.active_override(
            route, now, override_dir=effective_override_dir,
            owner_uid=override_owner_uid, trust_root=effective_trust_root,
        )
        ceiling_returns_at = (
            override["expires_at"] - OVERRIDE_LEAD_SECONDS
            if override is not None else None
        )
        honored = (
            override
            if override is not None and ceiling_returns_at is not None and now < ceiling_returns_at
            else None
        )
        # The operator's yes raises the limit to 100%. Everything below then works
        # as it does for a limit of 100%. Like an override, it ends early enough
        # for this check to stop the route before the end the operator saw.
        approval_end = router.ceiling_approval_end(route, now)
        approved = honored is None and approval_end is not None and now < approval_end - OVERRIDE_LEAD_SECONDS
        if approved:
            effective_ceiling = 100.0
        susp = _suspension_for(router, route, legacy_suspended)
        override_ended: str | None = None
        if honored is None and susp is not None:
            existing = _fresh_refusal(router.capacity_rows(), route, now)
            if susp["until"] > now and existing is None:
                if dry_run:
                    override_ended = "would_restore_after_override"
                else:
                    router.record_refusal(
                        CapacityObservation(
                            route=route, observed_at=now,
                            fresh_until=min(now + MAX_FRESHNESS_SECONDS, susp["until"]),
                            available=False, source=FEED_SOURCE,
                        ),
                        causes=_merge_causes(susp["causes"]),
                    )
                    router.clear_ceiling_suspension(route)
                    override_ended = "restored_after_override"
            elif susp["until"] <= now:
                if not dry_run:
                    router.clear_ceiling_suspension(route)
            else:
                # Keep the suspension while another source's fresh refusal is
                # covering the route, so read-side enforcement covers the moment
                # that refusal ends.
                if (not dry_run and existing is not None
                        and existing["source"] == FEED_SOURCE
                        and existing["fresh_until"] >= min(now + MAX_FRESHNESS_SECONDS, susp["until"])):
                    router.clear_ceiling_suspension(route)
        snapshot_data = load_snapshot(snapshot_dir, source)
        reason, usable = usable_buckets(
            snapshot_data, source, now,
            max_age_seconds=MAX_AGE_SECONDS_BY_ROUTE.get(route, MAX_AGE_SECONDS))
        over = [b for b in usable if b["used_percent"] >= effective_ceiling]
        # The time of the reading, not of this check, which may repeat an old one.
        windows = _remember(router, route, usable, snapshot_data["received_at"] if usable else now, now)
        if not dry_run:
            router.save_usage_windows(route, json.dumps(windows))
        if honored is None and approval_end is not None:
            # A window read before the yes ended, and left out since, still
            # counts as it was last read. Without a yes, nothing changes.
            read = {bucket["key"] for bucket in usable}
            over += [_cause(one) for one in windows if one["key"] not in read and one["seen_at"] < approval_end
                     and one["used_percent"] >= effective_ceiling]
        result: dict[str, Any] = {"route": route, "action": "none", "reason": reason,
                                  "ceiling_percent": effective_ceiling,
                                  "usable_windows": len(usable), "over_ceiling": len(over)}
        if override_ended is not None:
            result["override_ended"] = override_ended
        if not over:
            if reason == "ok":
                result["reason"] = "under_ceiling"
                existing = _fresh_refusal(router.capacity_rows(), route, now)
                if existing is not None and existing["source"] == FEED_SOURCE:
                    record, causes = _matching_record(router, route, existing)
                    # What was over the old limit only needs no newer reading: the
                    # limit changed, not the usage. Codex is read once an hour.
                    lifted = False
                    if approved and causes:
                        causes = [cause for cause in causes if cause["used_percent"] >= effective_ceiling]
                        lifted = not causes
                    held = (_number(record["hold_until"], low=0, high=MAX_EPOCH)
                            if record is not None else None)
                    if causes is None:
                        result["action"] = "kept_existing_refusal"
                        result["reason"] = "no_cause_record"
                    elif held is not None and held >= now:
                        result["action"] = "kept_existing_refusal"
                        result["reason"] = "covers_earlier_refusal"
                    elif not lifted and snapshot_data["received_at"] <= existing["observed_at"]:
                        result["action"] = "kept_existing_refusal"
                        result["reason"] = "evidence_not_newer"
                    elif not _has_reset_evidence(causes, usable, effective_ceiling, now):
                        result["action"] = "kept_existing_refusal"
                        result["reason"] = "no_reset_evidence"
                    elif dry_run:
                        result["action"] = "would_end_refusal"
                        result["reason"] = "reset_observed"
                    elif router.end_refusal(route, source=FEED_SOURCE,
                                            observed_at=existing["observed_at"], now=now):
                        result["action"] = "ended_own_refusal"
                        result["reason"] = "reset_observed"
                    else:
                        result["reason"] = "refusal_changed"
            results.append(result)
            continue
        if honored is not None:
            result.update(
                reason="over_ceiling_operator_override",
                action="warned",
                override_expires_at=honored["expires_at"],
                ceiling_returns_at=ceiling_returns_at,
                max_used_percent=max(b["used_percent"] for b in over),
            )
            existing = _fresh_refusal(router.capacity_rows(), route, now)
            until_candidates = [max(b["resets_at"] for b in over)]
            cause_groups: list[list[dict]] = []
            if susp is not None:
                until_candidates.append(susp["until"])
                cause_groups.append(susp["causes"])
            record = None
            prior_causes = None
            if existing is not None and existing["source"] == FEED_SOURCE:
                until_candidates.append(float(existing["fresh_until"]))
                record, prior_causes = _matching_record(router, route, existing)
                if prior_causes:
                    cause_groups.append(prior_causes)
            cause_groups.append(over)
            merged_causes = _merge_causes(*cause_groups)
            if not dry_run:
                router.suspend_ceiling(
                    route,
                    until=max(until_candidates),
                    causes=merged_causes,
                )
            if existing is not None and existing["source"] == FEED_SOURCE:
                held = (_number(record["hold_until"], low=0, high=MAX_EPOCH)
                        if record is not None else None)
                if held is not None and held >= now:
                    result["action"] = "kept_existing_refusal"
                elif dry_run:
                    result["action"] = "would_end_refusal"
                elif router.end_refusal(route, source=FEED_SOURCE,
                                        observed_at=existing["observed_at"], now=now):
                    result["action"] = "ended_own_refusal"
                else:
                    result["action"] = "kept_existing_refusal"
            results.append(result)
            continue
        # Refused until the last over-ceiling window resets, within the
        # ledger's longest permitted claim.  A later pass extends it.
        fresh_until = min(now + MAX_FRESHNESS_SECONDS, max(b["resets_at"] for b in over))
        result.update(reason="over_ceiling", fresh_until=fresh_until,
                      max_used_percent=max(b["used_percent"] for b in over))
        existing = _fresh_refusal(router.capacity_rows(), route, now)
        if existing is not None and existing["fresh_until"] >= fresh_until:
            # Never shorten a fresh refusal, this feeder's own included: a
            # long window missing from this snapshot has not reset.
            result["action"] = "kept_existing_refusal"
            if not dry_run and existing["source"] == FEED_SOURCE:
                _record, old = _matching_record(router, route, existing)
                if old is not None:
                    router.update_refusal_causes(
                        route, source=FEED_SOURCE, observed_at=existing["observed_at"],
                        causes=_merge_causes(old, over))
        elif dry_run:
            result["action"] = "would_refuse"
        else:
            record = None
            prior_causes = None
            if existing is not None and existing["source"] == FEED_SOURCE:
                record, prior_causes = _matching_record(router, route, existing)
            router.record_refusal(CapacityObservation(
                route=route, observed_at=now, fresh_until=fresh_until,
                available=False, source=FEED_SOURCE),
                causes=_merge_causes(prior_causes or [], over),
                hold_until=_hold_until(existing, record, prior_causes))
            result["action"] = "refused"
        results.append(result)
    return results


def _ceiling(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(number) or not 0 < number <= 100:
        raise argparse.ArgumentTypeError("must be above 0 and at most 100")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record trusted capacity refusals for usage windows at or over a ceiling. "
                    "Never records a route as available.")
    parser.add_argument("--config", required=True, help="Private orchestration config path.")
    parser.add_argument("--snapshot-dir", required=True, type=Path,
                        help="Directory holding codex.json and claude.json usage snapshots.")
    parser.add_argument("--ceiling-percent", required=True, type=_ceiling,
                        help="Refuse a route when any fresh usage window is at or over this "
                             "percent. No default: the operator sets it.")
    parser.add_argument("--route-ceiling", action="append", default=[],
                        help="Per-route ceiling override as ROUTE=PERCENT (repeatable, e.g. gemini=80).")
    parser.add_argument("--collect-gemini", action="store_true",
                        help="Refresh gemini.json from configured gemini_executable usage before feeding.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would be refused without writing.")
    args = parser.parse_args(argv)
    try:
        config = load(args.config)
    except (OSError, OrchestrationConfigError, ValueError) as exc:
        print(f"capacity feed: config unreadable: {type(exc).__name__}", file=sys.stderr)
        return 2
    try:
        route_ceilings: dict[str, float] = {}
        for spec in args.route_ceiling:
            name, sep, raw_val = spec.partition("=")
            if not sep or name not in SOURCES.values():
                raise argparse.ArgumentTypeError(f"invalid --route-ceiling {spec!r}")
            route_ceilings[name] = _ceiling(raw_val)
        if args.collect_gemini and getattr(config, "gemini_executable", None) is not None and not args.dry_run:
            collected = collect_gemini_snapshot(config.gemini_executable, args.snapshot_dir)
            if collected is None:
                print("capacity feed: Gemini usage collection unavailable", file=sys.stderr)
    except (OSError, argparse.ArgumentTypeError, ValueError) as exc:
        print(f"capacity feed failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    try:
        results = feed(StageRouter(config.capacity_db), args.snapshot_dir,
                       args.ceiling_percent, now=time.time(), dry_run=args.dry_run,
                       route_ceilings=route_ceilings or None)
    except (OSError, RoutingError, ValueError) as exc:
        print(f"capacity feed failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"dry_run": args.dry_run, "ceiling_percent": args.ceiling_percent,
                      "routes": results}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
