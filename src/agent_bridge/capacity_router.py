"""Durable, conservative stage ownership and capacity-aware routing.

This module decides *who may own a stage*. It does not execute work or change
the consultation bridge. A broker may inject a bounded, non-inference harness
probe to refresh stale execution presence. Capacity observations otherwise
remain an explicit input and expire closed.

Two limits on what an observation can be, both added because an adversarial
review found the original table was evidence in name only:

* **Only a trusted writer counts.**  ``trusted`` is set by the code path that
  records the observation, never read from the observation itself, and only a
  trusted row can make a route eligible.  An untrusted row is stored and
  reported, so an operator can see what was claimed, and ignored when routing.
  The column defaults to untrusted, so rows an earlier version accepted from a
  model-facing tool stop counting the moment this version runs.
* **No observation outlasts the work it would authorise.**  A window longer
  than :data:`MAX_FRESHNESS_SECONDS` is refused rather than clamped: an
  observation that claims a year is a configuration statement wearing
  evidence's clothes, and the operator's policy file is where a standing
  statement belongs.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from . import operator_settings
from .orchestration import ceiling_override
from .orchestration.ceiling_override import OVERRIDE_LEAD_SECONDS


ROUTES = frozenset({"claude", "codex", "gemini", "local", "aider"})
MAX_QUEUED_JOB_AGE_SECONDS = 24 * 3600
#: Longest launch a lease is extended for: above the queue's own total limit plus cleanup.
MAX_LAUNCH_SECONDS = 6 * 3600
TERMINAL_STATES = frozenset({"complete", "blocked"})

#: The longest window one capacity observation may claim.  Matched to the
#: routing lease, because nothing else in this system claims validity for
#: longer than that and a capacity claim has no reason to be the exception.
MAX_FRESHNESS_SECONDS = 4 * 3600.0
#: The longest one operator approval can last: a weekly window and a day.
MAX_APPROVAL_SECONDS = 8 * 24 * 3600.0

#: Source recorded when the gate hook notices that the client calling it is,
#: by definition, running.  Named here rather than in ``autodecide`` because
#: :func:`capacity_fingerprint` has to tell that row apart from every other
#: one and must not import the module that writes it.
PRESENCE_SOURCE = "gate-hook:client-present"
#: Source recorded when ``autodecide`` replays the operator's standing
#: declaration.  Named here for the same reason as :data:`PRESENCE_SOURCE`:
#: :func:`upsert_observation` has to recognise it without importing the
#: module that writes it.
DECLARED_SOURCE = "policy:operator-declared"
#: Writers that re-assert availability on every decision.  Neither one looked
#: at quota, so neither may clear a fresh trusted refusal from a writer that
#: did.  Without this, the declaration replay would erase a quota refusal on
#: the very next hook call, because the table keeps one row per route.
REPLAYED_SOURCES = frozenset({PRESENCE_SOURCE, DECLARED_SOURCE})
BROKER_PROBE_SOURCE = "broker-probe:harness-ready"
HARNESS_PROBE_FRESHNESS_SECONDS = 60.0
#: Source recorded by the capacity feed and reported when a suspended ceiling
#: returns at dispatch time before the next feed pass restores the refusal row.
CEILING_FEED_SOURCE = "quota:over-ceiling"
_REFUSAL_CODES = {
    CEILING_FEED_SOURCE: "quota_over_ceiling",
    "usage:over-ceiling": "quota_over_ceiling",
    "quota:exhausted": "quota_exhausted",
    "disabled": "disabled",
}

#: What :func:`capacity_fingerprint` returns when no route is eligible.  A
#: word rather than an empty string, so a receipt shows the state was computed
#: rather than missing.
CAPACITY_NONE = "none"


class RoutingError(ValueError):
    """The requested ownership transition is unsafe or invalid."""


@dataclass(frozen=True)
class CapacityObservation:
    route: str
    observed_at: float
    fresh_until: float
    available: bool
    source: str


def stage_superseded(db: sqlite3.Connection, item_id: str, stage: str) -> bool:
    """Whether a later decision chose another stage and none has taken this one up since."""
    last = db.execute("""SELECT event FROM events WHERE item_id=? AND stage=?
        AND event IN ('superseded','assigned','renewed','rerouted') ORDER BY id DESC LIMIT 1""",
                      (item_id, stage)).fetchone()
    return last is not None and last[0] == "superseded"


class StageRouter:
    """SQLite-backed assignment ledger with one owner per item/stage.

    Expiry requires reconciliation unless the execution queue proves that
    the previous assignment has only terminal jobs and no surviving process.
    """

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time,
                 harness_probe: Callable[[str], bool] | None = None,
                 read_only: bool = False, existing_only: bool = False,
                 override_dir: Path | str | None = None,
                 override_owner_uid: int = 0,
                 override_trust_root: Path | str | None = None):
        self.path = Path(path)
        self.read_only = read_only
        self.existing_only = existing_only
        self.clock = clock
        # Injected only by the broker's composition root, never from a tool.
        self._harness_probe = harness_probe
        # Test-only override hooks; None uses ceiling_override production defaults.
        self._override_dir = None if override_dir is None else Path(override_dir)
        self._override_owner_uid = override_owner_uid
        self._override_trust_root = None if override_trust_root is None else Path(override_trust_root)
        if not read_only and not existing_only:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only or self.existing_only:
            mode = "ro" if self.read_only else "rw"
            target = self.path.resolve().as_uri() + f"?mode={mode}"
            db = sqlite3.connect(target, timeout=5.0, isolation_level=None, uri=True)
        else:
            db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        db.row_factory = sqlite3.Row
        if not self.read_only:
            try:
                drop_exposed_approvals(db)
            except BaseException:
                db.close()
                raise
        return db

    @contextmanager
    def _db(self):
        db = self._connect()
        try:
            yield db
        finally:
            db.close()

    def _init_db(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS harness_probes (
                route TEXT PRIMARY KEY, attempted_at REAL NOT NULL,
                fresh_until REAL NOT NULL, ready INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS capacity (
                route TEXT PRIMARY KEY, observed_at REAL NOT NULL,
                fresh_until REAL NOT NULL, available INTEGER NOT NULL,
                source TEXT NOT NULL,
                trusted INTEGER NOT NULL DEFAULT 0)""")
            # Causes are deliberately opaque to the router.  The capacity
            # feeder owns their schema, while this table makes recording a
            # refusal and its evidence one atomic ledger operation.
            db.execute("""CREATE TABLE IF NOT EXISTS capacity_refusal_causes (
                route TEXT PRIMARY KEY, source TEXT NOT NULL,
                observed_at REAL NOT NULL, causes TEXT NOT NULL,
                hold_until REAL, ended_at REAL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS ceiling_suspensions (
                route TEXT PRIMARY KEY, until REAL NOT NULL,
                causes TEXT NOT NULL, created_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS ceiling_approvals (
                route TEXT PRIMARY KEY, until REAL NOT NULL,
                approved_at REAL NOT NULL, approval_ref TEXT NOT NULL)""")
            # The feeder owns what is in ``windows``, as it does for causes.
            db.execute("""CREATE TABLE IF NOT EXISTS usage_windows (
                route TEXT PRIMARY KEY, windows TEXT NOT NULL)""")
            # An installed ledger predates the column.  Adding it with a
            # default of 0 is the migration and also the fix: every row an
            # earlier version accepted through the model-facing tool becomes
            # untrusted, so upgrading does not inherit a model's claim about
            # who was available.
            if "trusted" not in {row["name"] for row in
                                 db.execute("PRAGMA table_info(capacity)")}:
                db.execute("ALTER TABLE capacity ADD COLUMN "
                           "trusted INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS stages (
                item_id TEXT NOT NULL, stage TEXT NOT NULL, state TEXT NOT NULL,
                allowed_routes TEXT NOT NULL, preferred_routes TEXT NOT NULL,
                owner_id TEXT, owner_route TEXT, lease_until REAL,
                author_owner TEXT, author_route TEXT, is_review INTEGER NOT NULL,
                blocked_reason TEXT, revision INTEGER NOT NULL,
                updated_at REAL NOT NULL, PRIMARY KEY(item_id, stage))""")
            # A lease revision is intentionally not an assignment identity:
            # the current owner may renew a lease without changing who owns
            # the work.  Existing ledgers get assignment zero.  Requests
            # written before this column existed have no assignment field and
            # continue to use their exact revision check below.
            if "assignment" not in {row["name"] for row in
                                    db.execute("PRAGMA table_info(stages)")}:
                db.execute("ALTER TABLE stages ADD COLUMN "
                           "assignment INTEGER NOT NULL DEFAULT 0")
            # Archived rows remain in the ledger.  In particular, generation
            # names must remain occupied even after their work has left the
            # live operational view.
            if "archived_at" not in {row["name"] for row in
                                      db.execute("PRAGMA table_info(stages)")}:
                db.execute("ALTER TABLE stages ADD COLUMN archived_at REAL")
            if "handoff_owner" not in {row["name"] for row in db.execute("PRAGMA table_info(stages)")}:
                db.execute("ALTER TABLE stages ADD COLUMN handoff_owner TEXT")
            if "handoff_assignment" not in {row["name"] for row in db.execute("PRAGMA table_info(stages)")}:
                db.execute("ALTER TABLE stages ADD COLUMN handoff_assignment INTEGER")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL,
                stage TEXT NOT NULL, at REAL NOT NULL, event TEXT NOT NULL,
                actor TEXT, detail TEXT NOT NULL)""")

    @staticmethod
    def _routes(values: Iterable[str]) -> tuple[str, ...]:
        result = tuple(dict.fromkeys(values))
        if not result or any(route not in ROUTES for route in result):
            raise RoutingError("routes_invalid")
        return result

    def observe_capacity(self, observation: CapacityObservation, *,
                         trusted: bool) -> None:
        """Record one observation.  ``trusted`` says whether it may route work.

        ``trusted`` is keyword-only and has no default on purpose.  A trust
        flag with a default is a trust flag somebody forgets, so every writer
        states its own provenance at the call site.  It is never taken from
        the observation, so a caller that can only supply an observation
        cannot make itself trusted by naming a convincing ``source``.
        """
        now = self.clock()
        validate_observation(observation, now)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            upsert_observation(db, observation, trusted=trusted, now=now)
            db.execute("COMMIT")

    def record_refusal(self, observation: CapacityObservation, *, causes: str,
                       hold_until: float | None = None) -> None:
        """Atomically record a trusted refusal, its causes, and any lift hold."""
        if observation.available:
            raise RoutingError("refusal_must_be_unavailable")
        now = self.clock()
        validate_observation(observation, now)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            upsert_observation(db, observation, trusted=True, now=now)
            db.execute("""INSERT INTO capacity_refusal_causes
                (route,source,observed_at,causes,hold_until,ended_at)
                VALUES(?,?,?,?,?,NULL) ON CONFLICT(route) DO UPDATE SET
                source=excluded.source,observed_at=excluded.observed_at,
                causes=excluded.causes,hold_until=excluded.hold_until,ended_at=NULL""",
                       (observation.route, observation.source, observation.observed_at,
                        causes, hold_until))
            db.execute("COMMIT")

    def refusal_causes(self, route: str) -> dict | None:
        """Return the feeder-owned cause record for one valid route, if any."""
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM capacity_refusal_causes WHERE route=?", (route,)).fetchone()
            db.execute("COMMIT")
        return dict(row) if row is not None else None

    def update_refusal_causes(self, route: str, *, source: str, observed_at: float,
                              causes: str) -> bool:
        """Update causes only for the exact still-current trusted refusal."""
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("""UPDATE capacity_refusal_causes SET causes=?
                WHERE route=? AND source=? AND observed_at=? AND EXISTS (
                    SELECT 1 FROM capacity WHERE route=? AND source=? AND observed_at=?
                    AND trusted=1 AND available=0)""",
                                (causes, route, source, observed_at,
                                 route, source, observed_at))
            db.execute("COMMIT")
            return cursor.rowcount == 1

    def end_refusal(self, route: str, *, source: str, observed_at: float,
                    now: float) -> bool:
        """Expire, but never alter, the exact fresh trusted refusal row."""
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("""UPDATE capacity SET fresh_until=?
                WHERE route=? AND source=? AND observed_at=? AND trusted=1
                AND available=0 AND fresh_until>=? AND NOT EXISTS (
                    SELECT 1 FROM capacity_refusal_causes WHERE route=? AND source=?
                    AND observed_at=? AND hold_until>=?)""",
                                (now - 1.0, route, source, observed_at, now,
                                 route, source, observed_at, now))
            if cursor.rowcount == 1:
                db.execute("""UPDATE capacity_refusal_causes SET ended_at=?
                    WHERE route=? AND source=? AND observed_at=?""",
                           (now, route, source, observed_at))
            db.execute("COMMIT")
            return cursor.rowcount == 1

    def suspend_ceiling(self, route: str, *, until: float, causes: str) -> None:
        """Record an over-ceiling window suspended by an operator override.

        Upserts keeping ``max(until)`` and the given ``causes``.
        """
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until):
            raise RoutingError("suspension_until_invalid")
        if not isinstance(causes, str):
            raise RoutingError("suspension_causes_invalid")
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO ceiling_suspensions(route,until,causes,created_at)
                VALUES(?,?,?,?) ON CONFLICT(route) DO UPDATE SET
                until=MAX(ceiling_suspensions.until, excluded.until),
                causes=excluded.causes""",
                       (route, float(until), causes, float(now)))
            db.execute("COMMIT")

    def approve_ceiling(self, route: str, *, until: float, approval_ref: str) -> None:
        """Record the operator's yes to pass the usage limit until ``until``."""
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        now = self.clock()
        if (isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until)
                or not now < until <= now + MAX_APPROVAL_SECONDS):
            raise RoutingError("approval_until_invalid")
        if not isinstance(approval_ref, str) or not approval_ref:
            raise RoutingError("approval_ref_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT until, approved_at, approval_ref FROM ceiling_approvals WHERE route=?",
                             (route,)).fetchone()
            if not _private_database(db) or (old is not None and not _sound_approval(*old, now)):
                db.execute("ROLLBACK")
                raise RoutingError("approval_store_untrusted")
            if old is not None and old[0] > now:
                # Two questions can be open at once. The first answer stands.
                db.execute("ROLLBACK")
                raise RoutingError("approval_exists")
            db.execute("""INSERT INTO ceiling_approvals(route,until,approved_at,approval_ref)
                VALUES(?,?,?,?) ON CONFLICT(route) DO UPDATE SET until=excluded.until,
                approved_at=excluded.approved_at, approval_ref=excluded.approval_ref""",
                       (route, float(until), float(now), approval_ref))
            db.execute("COMMIT")

    def ceiling_approval_end(self, route: str, now: float) -> float | None:
        """When the operator's last yes for ``route`` ends or ended, or None."""
        with self._db() as db:
            return ceiling_approval_ends(db, now).get(route)

    def ceiling_approved_until(self, route: str, now: float) -> float | None:
        """When the operator's live yes for ``route`` ends, or None."""
        end = self.ceiling_approval_end(route, now)
        return end if end is not None and end > now else None

    def usage_windows(self, route: str) -> str | None:
        """The feeder's own record of the windows it last read for ``route``."""
        with self._db() as db:
            row = db.execute("SELECT windows FROM usage_windows WHERE route=?", (route,)).fetchone()
        return row[0] if row is not None else None

    def save_usage_windows(self, route: str, windows: str) -> None:
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            db.execute("INSERT INTO usage_windows(route,windows) VALUES(?,?) "
                       "ON CONFLICT(route) DO UPDATE SET windows=excluded.windows", (route, windows))

    def ceiling_suspension(self, route: str) -> dict | None:
        """Return one route's ceiling suspension row, if any."""
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            try:
                row = db.execute(
                    "SELECT route, until, causes, created_at FROM ceiling_suspensions WHERE route=?",
                    (route,),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return None
                raise
        return dict(row) if row is not None else None

    def clear_ceiling_suspension(self, route: str) -> bool:
        """Remove one route's ceiling suspension row."""
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("DELETE FROM ceiling_suspensions WHERE route=?", (route,))
            db.execute("COMMIT")
            return cursor.rowcount > 0

    def ceiling_suspensions(self) -> list[dict]:
        """Return every ceiling suspension row in route order."""
        with self._db() as db:
            try:
                rows = db.execute(
                    "SELECT route, until, causes, created_at FROM ceiling_suspensions ORDER BY route"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return []
                raise
        return [dict(row) for row in rows]

    def _ceiling_enforced(self, db: sqlite3.Connection, now: float) -> set[str]:
        """Pure-read helper: routes with a live suspension whose override is not honored now.

        Does no filesystem access when no live suspension rows exist.
        """
        live = live_ceiling_suspensions(db, now)
        if not live:
            return set()
        return enforced_ceiling_routes(
            live.values(),
            now,
            override_dir=self._override_dir,
            override_owner_uid=self._override_owner_uid,
            override_trust_root=self._override_trust_root,
        )

    def register(self, item_id: str, stage: str, *, allowed_routes: Iterable[str],
                 preferred_routes: Iterable[str] | None = None,
                 is_review: bool = False, author_owner: str | None = None,
                 author_route: str | None = None) -> dict:
        if not item_id or not stage:
            raise RoutingError("identity_invalid")
        allowed = self._routes(allowed_routes)
        preferred = self._routes(preferred_routes or allowed)
        if any(route not in allowed for route in preferred):
            raise RoutingError("preference_not_allowed")
        if is_review and (not author_owner or author_route not in ROUTES):
            raise RoutingError("review_author_required")
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("""INSERT INTO stages(item_id,stage,state,allowed_routes,
                    preferred_routes,author_owner,author_route,is_review,revision,assignment,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,0,0,?)""",
                           (item_id, stage, "pending", json.dumps(allowed),
                            json.dumps(preferred), author_owner, author_route,
                            int(is_review), now))
            except sqlite3.IntegrityError as exc:
                db.execute("ROLLBACK")
                with self._db() as check:
                    existing = self._row(check, item_id, stage)
                if existing["archived_at"] is not None:
                    raise RoutingError("stage_archived") from exc
                raise RoutingError("stage_exists") from exc
            self._event(db, item_id, stage, "registered", None, {})
            db.execute("COMMIT")
        return self.get(item_id, stage)

    def mark_handoff(self, item_id: str, stage: str, *, owner_id: str,
                     route: str, expected_assignment: int) -> dict:
        """Mark only the exact live assignment made by the gate."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._row(db, item_id, stage)
            result = db.execute("""UPDATE stages SET handoff_owner=?, handoff_assignment=assignment
                WHERE item_id=? AND stage=? AND state='owned' AND owner_id=?
                AND owner_route=? AND assignment=? AND archived_at IS NULL""",
                (owner_id, item_id, stage, owner_id, route, expected_assignment))
            if result.rowcount != 1:
                db.execute("ROLLBACK")
                raise RoutingError("handoff_assignment_mismatch")
            if (existing["handoff_owner"], existing["handoff_assignment"]) != (owner_id, expected_assignment):
                self._event(db, item_id, stage, "handoff_marked", None, {})
            db.execute("COMMIT")
        return self.get(item_id, stage)

    def _event(self, db: sqlite3.Connection, item_id: str, stage: str,
               event: str, actor: str | None, detail: dict, *, at: float | None = None) -> None:
        db.execute("INSERT INTO events(item_id,stage,at,event,actor,detail) VALUES(?,?,?,?,?,?)",
                   (item_id, stage, self.clock() if at is None else at, event, actor,
                    json.dumps(detail, sort_keys=True, separators=(",", ":"))))

    def _row(self, db: sqlite3.Connection, item_id: str, stage: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM stages WHERE item_id=? AND stage=?",
                         (item_id, stage)).fetchone()
        if row is None:
            raise RoutingError("stage_not_found")
        return row

    def _fresh_routes(self, db: sqlite3.Connection, now: float) -> set[str]:
        """Routes a *trusted* writer currently reports as available.

        ``trusted=1`` is part of the WHERE clause rather than a check on the
        way out, so there is no path through this class where an untrusted row
        reaches an assignment decision.  Any route with an enforced ceiling
        suspension (override ended or cleared) is excluded immediately.
        """
        fresh, _ = self._route_availability(db, now)
        return fresh

    def _route_availability(self, db: sqlite3.Connection, now: float) -> tuple[set[str], set[str]]:
        """Use the same ceiling decision for assignment and its explanation."""
        available = {row["route"] for row in db.execute(
            "SELECT route FROM capacity WHERE available=1 AND trusted=1 "
            "AND observed_at<=? AND fresh_until>=?",
            (now + 1, now)).fetchall()}
        enforced = self._ceiling_enforced(db, now)
        return available - enforced, enforced

    @staticmethod
    def _blocked_routes(db: sqlite3.Connection, now: float, preferred: list[str],
                        author: str | None, enforced: set[str],
                        failures: dict[str, str]) -> dict[str, str]:
        """Explain the claim snapshot using fixed codes, never raw probe or feed data."""
        reasons = {}
        for route in preferred:
            row = db.execute("SELECT * FROM capacity WHERE route=?", (route,)).fetchone()
            if route == author:
                reason = "review_independence_required"
            elif route in enforced:
                reason = "quota_over_ceiling"
            elif (row and row["trusted"] and row["observed_at"] <= now + 1
                  and row["fresh_until"] >= now and not row["available"]):
                reason = _REFUSAL_CODES.get(row["source"], "capacity_unavailable")
            elif failures.get(route) == "harness_probe_failed":
                reason = "harness_probe_failed"
            elif not row:
                reason = "capacity_missing"
            elif not row["trusted"]:
                reason = "capacity_untrusted"
            else:
                reason = "capacity_stale"
            reasons[route] = reason
        return reasons

    def retract_capacity(self, route: str, *, source: str) -> bool:
        """Remove this route's row, but only if ``source`` is what wrote it.

        The operator withdrawing a declaration has to take effect at once, for
        the same reason a policy edit does: a control surface that keeps
        working for another quarter of an hour is one the operator cannot
        trust.  Matching on ``source`` is what makes the withdrawal safe: it
        deletes the evidence derived from the declaration and cannot touch a
        different writer's row, so a peer that really has been running keeps
        its own first-hand presence.
        """
        if route not in ROUTES:
            raise RoutingError("route_invalid")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("DELETE FROM capacity WHERE route=? AND source=?",
                                (route, source))
            db.execute("COMMIT")
            return cursor.rowcount > 0

    def capacity_rows(self) -> list[dict]:
        """Every capacity row as a plain mapping, for the fingerprint."""
        with self._db() as db:
            return [dict(row) for row in
                    db.execute("SELECT * FROM capacity ORDER BY route")]

    def capacity_fingerprint(self, now: float | None = None) -> str:
        """Digest of eligible capacity, excluding enforced ceiling suspensions."""
        stamp = float(self.clock()) if now is None else float(now)
        with self._db() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM capacity ORDER BY route")]
            enforced = self._ceiling_enforced(db, stamp)
        return capacity_fingerprint(rows, stamp, enforced=enforced)

    def _refresh_harness_presence(self, routes: Iterable[str]) -> dict[str, str]:
        """Broker-only evidence, with durable success/failure rate limiting.

        Reserve before running outside the transaction: concurrent brokers
        cannot stampede the CLI or hold the stage ledger during a subprocess.
        A trusted refusal (including quota exhaustion) blocks presence and
        readiness observations through fresh_until; after expiry, either may
        establish availability again.  ready is NULL while a reservation's
        probe is still running, so a waiting broker reports pending, not
        failed.
        """
        failures = {}
        if self._harness_probe is None:
            return failures
        for route in dict.fromkeys(routes):
            if route not in {"claude", "codex", "gemini", "aider"}:
                continue
            now = self.clock()
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                if route in self._ceiling_enforced(db, now):
                    db.execute("COMMIT")
                    continue
                row = db.execute("SELECT * FROM capacity WHERE route=?", (route,)).fetchone()
                if (row and row["trusted"]
                        and row["observed_at"] <= now + 1 and row["fresh_until"] >= now):
                    db.execute("COMMIT")
                    continue
                cached = db.execute("SELECT * FROM harness_probes WHERE route=?", (route,)).fetchone()
                if cached and cached["attempted_at"] <= now and cached["fresh_until"] > now:
                    if cached["ready"] is None:
                        failures[route] = "harness_probe_pending"
                    elif not cached["ready"]:
                        failures[route] = "harness_probe_failed"
                    db.execute("COMMIT")
                    continue
                until = now + HARNESS_PROBE_FRESHNESS_SECONDS
                db.execute("""INSERT INTO harness_probes VALUES(?,?,?,NULL)
                    ON CONFLICT(route) DO UPDATE SET attempted_at=excluded.attempted_at,
                    fresh_until=excluded.fresh_until,ready=NULL""", (route, now, until))
                db.execute("COMMIT")
            try:
                ready = self._harness_probe(route) is True
            except Exception:
                # Any probe defect is unknown readiness, never availability.
                ready = False
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE harness_probes SET ready=? WHERE route=? AND attempted_at=?",
                           (int(ready), route, now))
                # Re-read after the subprocess: quota evidence arriving while
                # it ran wins, as does any other fresh trusted observation.
                row = db.execute("SELECT * FROM capacity WHERE route=?", (route,)).fetchone()
                current = self.clock()
                if (ready and current < until
                        and route not in self._ceiling_enforced(db, current)
                        and not (
                            row and row["trusted"]
                            and row["observed_at"] <= current + 1 and row["fresh_until"] >= current)):
                    observation = CapacityObservation(route, now, until, True, BROKER_PROBE_SOURCE)
                    validate_observation(observation, current)
                    db.execute("""INSERT INTO capacity
                        (route,observed_at,fresh_until,available,source,trusted) VALUES(?,?,?,?,?,1)
                        ON CONFLICT(route) DO UPDATE SET observed_at=excluded.observed_at,
                        fresh_until=excluded.fresh_until,available=1,source=excluded.source,trusted=1""",
                               (observation.route, observation.observed_at,
                                observation.fresh_until, 1, observation.source))
                db.execute("COMMIT")
            if not ready:
                failures[route] = "harness_probe_failed"
        return failures

    def require_execution_presence(self, route: str) -> None:
        """Refresh execution presence at broker admission; never renew a stage."""
        if self._harness_probe is None:
            with self._db() as db:
                if route in self._ceiling_enforced(db, self.clock()):
                    raise RoutingError("no_fresh_eligible_route")
            return
        failures = self._refresh_harness_presence([route])
        with self._db() as db:
            if route not in self._fresh_routes(db, self.clock()):
                raise RoutingError(failures.get(route, "no_fresh_eligible_route"))

    def assign(self, item_id: str, stage: str, *, owner_id: str,
               lease_seconds: float, expected_revision: int,
               paid_fallback: bool = False,
               execution_jobs: Callable[[Mapping, float], tuple[bool, list[str]]] | None = None) -> dict:
        if paid_fallback:
            raise RoutingError("paid_fallback_forbidden")
        if not owner_id or lease_seconds <= 0:
            raise RoutingError("assignment_invalid")
        # Check before probing, then check again inside the assignment
        # transaction. Terminal stages remain terminal without any probe.
        snapshot = self.get(item_id, stage)
        failures = {}
        if (snapshot["revision"] == expected_revision and snapshot["archived_at"] is None
                and (snapshot["state"] == "pending"
                     or (execution_jobs is not None and self._needs_reconciliation(snapshot, self.clock())
                         and execution_jobs(snapshot, self.clock())[1]))):
            routes = [route for route in snapshot["preferred_routes"]
                      if not snapshot["is_review"] or route != snapshot["author_route"]]
            failures = self._refresh_harness_presence(routes)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.clock()
            row = self._row(db, item_id, stage)
            if row["archived_at"] is not None:
                db.execute("ROLLBACK")
                raise RoutingError("stage_archived")
            if row["revision"] != expected_revision:
                db.execute("ROLLBACK")
                raise RoutingError("revision_conflict")
            if row["state"] in TERMINAL_STATES:
                db.execute("ROLLBACK")
                raise RoutingError("stage_terminal")
            protected, evidence = False, []
            if execution_jobs is not None and self._needs_reconciliation(row, now):
                protected, evidence = execution_jobs(row, now)
                protected = protected or self._holds_queued_job(db, row, now)
            if evidence:
                db.execute("""UPDATE stages SET state='pending',owner_id=NULL,owner_route=NULL,
                    lease_until=NULL,revision=revision+1,assignment=assignment+1,
                    updated_at=? WHERE item_id=? AND stage=?""", (now, item_id, stage))
                self._event(db, item_id, stage, "reconciled_release", owner_id,
                            {"owner_id": row["owner_id"], "owner_route": row["owner_route"],
                             "execution_job_ids": evidence})
            elif row["state"] == "owned":
                if self._needs_reconciliation(row, now) and not protected:
                    db.execute("""UPDATE stages SET state='reconcile_required',revision=revision+1,
                        assignment=assignment+1,
                        updated_at=? WHERE item_id=? AND stage=?""", (now, item_id, stage))
                    self._event(db, item_id, stage, "lease_expired_reconcile_required",
                                owner_id, {"previous_owner": row["owner_id"]})
                    db.execute("COMMIT")
                    raise RoutingError("liveness_reconciliation_required")
                raise RoutingError("already_owned")
            elif row["state"] == "reconcile_required":
                raise RoutingError("liveness_reconciliation_required")
            fresh, enforced = self._route_availability(db, now)
            allowed = json.loads(row["allowed_routes"])
            preferred = json.loads(row["preferred_routes"])
            eligible = [route for route in preferred if route in allowed and route in fresh]
            if row["is_review"]:
                eligible = [route for route in eligible if route != row["author_route"]]
            if not eligible:
                # Another broker's probe is still running: retry, don't block.
                if any(failures.get(route) == "harness_probe_pending" for route in preferred):
                    db.execute("ROLLBACK")
                    raise RoutingError("harness_probe_pending")
                reason = "no_fresh_eligible_route"
                if any(failures.get(route) == "harness_probe_failed" for route in preferred):
                    reason += ":harness_probe_failed"
                db.execute("""UPDATE stages SET state='blocked',blocked_reason=?,
                    revision=revision+1,assignment=assignment+1,updated_at=? WHERE item_id=? AND stage=?""",
                           (reason, now, item_id, stage))
                detail = self._blocked_routes(db, now, preferred,
                                              row["author_route"] if row["is_review"] else None,
                                              enforced, failures)
                self._event(db, item_id, stage, "blocked", owner_id,
                            {"reason": reason, "blocked_reason_detail": detail})
                db.execute("COMMIT")
                return self.get(item_id, stage)
            route = eligible[0]
            if row["is_review"] and owner_id == row["author_owner"]:
                db.execute("ROLLBACK")
                raise RoutingError("review_independence_required")
            db.execute("""UPDATE stages SET state='owned',owner_id=?,owner_route=?,lease_until=?,
                revision=revision+1,assignment=assignment+1,updated_at=? WHERE item_id=? AND stage=?""",
                       (owner_id, route, now + lease_seconds, now, item_id, stage))
            self._event(db, item_id, stage, "assigned", owner_id, {"route": route})
            db.execute("COMMIT")
        return self.get(item_id, stage)

    def renew(self, item_id: str, stage: str, *, owner_id: str,
              lease_seconds: float, expected_revision: int) -> dict:
        if lease_seconds <= 0:
            raise RoutingError("lease_invalid")
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, item_id, stage)
            if row["archived_at"] is not None:
                db.execute("ROLLBACK")
                raise RoutingError("stage_archived")
            if row["revision"] != expected_revision:
                db.execute("ROLLBACK")
                raise RoutingError("revision_conflict")
            if row["state"] != "owned" or row["owner_id"] != owner_id:
                db.execute("ROLLBACK")
                raise RoutingError("not_owner")
            lease_until = now + lease_seconds
            # A renewal may shorten a lease, but not below a launched job's deadline.
            for launched in db.execute("""SELECT detail FROM events WHERE item_id=? AND stage=?
                    AND event='execution_job_launched' AND at>?""",
                                       (item_id, stage, now - MAX_LAUNCH_SECONDS)):
                detail = json.loads(launched["detail"])
                if detail["assignment"] == row["assignment"]:
                    lease_until = max(lease_until, detail["deadline"])
            db.execute("UPDATE stages SET lease_until=?,revision=revision+1,updated_at=? WHERE item_id=? AND stage=?",
                       (lease_until, now, item_id, stage))
            self._event(db, item_id, stage, "renewed", owner_id, {})
            db.execute("COMMIT")
        return self.get(item_id, stage)

    def reconcile_release(self, item_id: str, stage: str, *, actor: str,
                          expected_revision: int, owner_checked_inactive: bool,
                          liveness_evidence: str) -> dict:
        if not actor or not owner_checked_inactive or not liveness_evidence.strip():
            raise RoutingError("liveness_evidence_required")
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, item_id, stage)
            if row["revision"] != expected_revision:
                db.execute("ROLLBACK")
                raise RoutingError("revision_conflict")
            if row["state"] != "reconcile_required":
                db.execute("ROLLBACK")
                raise RoutingError("reconciliation_not_required")
            previous = {"owner_id": row["owner_id"], "owner_route": row["owner_route"],
                        "liveness_evidence": liveness_evidence}
            db.execute("""UPDATE stages SET state='pending',owner_id=NULL,owner_route=NULL,
                lease_until=NULL,revision=revision+1,assignment=assignment+1,
                updated_at=? WHERE item_id=? AND stage=?""",
                       (now, item_id, stage))
            self._event(db, item_id, stage, "reconciled_release", actor, previous)
            db.execute("COMMIT")
        return self.get(item_id, stage)

    def complete(self, item_id: str, stage: str, *, owner_id: str,
                 expected_revision: int, require_expired: bool = False,
                 keep_queued: bool = False) -> dict:
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, item_id, stage)
            if row["archived_at"] is not None:
                db.execute("ROLLBACK")
                raise RoutingError("stage_archived")
            if row["revision"] != expected_revision:
                db.execute("ROLLBACK")
                raise RoutingError("revision_conflict")
            if row["state"] != "owned" or row["owner_id"] != owner_id:
                db.execute("ROLLBACK")
                raise RoutingError("not_owner")
            if require_expired and row["lease_until"] is not None and row["lease_until"] > now:
                db.execute("ROLLBACK")
                raise RoutingError("lease_unexpired")
            if keep_queued and self._holds_queued_job(db, row, now):
                db.execute("ROLLBACK")
                raise RoutingError("stage_has_queued_job")
            db.execute("""UPDATE stages SET state='complete',lease_until=NULL,
                revision=revision+1,assignment=assignment+1,updated_at=? WHERE item_id=? AND stage=?""",
                       (now, item_id, stage))
            self._event(db, item_id, stage, "completed", owner_id, {})
            db.execute("COMMIT")
        return self.get(item_id, stage)

    def get(self, item_id: str, stage: str) -> dict:
        with self._db() as db:
            row = self._row(db, item_id, stage)
            result = dict(row)
            if row["state"] == "blocked":
                event = db.execute("""SELECT detail FROM events WHERE item_id=? AND stage=?
                    AND event='blocked' ORDER BY id DESC LIMIT 1""", (item_id, stage)).fetchone()
                if event:
                    result["blocked_reason_detail"] = json.loads(event["detail"]).get("blocked_reason_detail", {})
        return self._stage_view(result)

    @staticmethod
    def _stage_view(result: dict) -> dict:
        result["allowed_routes"] = json.loads(result["allowed_routes"])
        result["preferred_routes"] = json.loads(result["preferred_routes"])
        result["is_review"] = bool(result["is_review"])
        return result

    def reconciliation_stages(self) -> list[dict]:
        """Content-free live stages requiring an operator's liveness check."""
        now = self.clock()
        with self._db() as db:
            rows = db.execute("""SELECT item_id,stage,revision,owner_id,owner_route,
                lease_until,updated_at FROM stages
                WHERE state='reconcile_required' AND archived_at IS NULL
                ORDER BY item_id,stage""").fetchall()
        return [{**dict(row), "seconds_since_expiry": max(0.0, now - row["lease_until"])
                 if row["lease_until"] is not None else None} for row in rows]

    def live_item_ids(self) -> list[str]:
        """Item identifiers with at least one live stage, in stable order."""
        with self._db() as db:
            return [row["item_id"] for row in db.execute(
                "SELECT DISTINCT item_id FROM stages WHERE archived_at IS NULL ORDER BY item_id")]

    def archive(self, item_id: str, stage: str | None = None, *, actor: str,
                reason: str, now: float | None = None, apply: bool) -> dict:
        """Plan or archive selected stages without ever deleting their history."""
        if not item_id or (stage is not None and not stage) or not actor:
            raise RoutingError("archive_identity_invalid")
        stamp = self.clock() if now is None else now
        if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or not math.isfinite(stamp):
            raise RoutingError("archive_time_invalid")
        plan: dict[str, list] = {"archived": [], "refused": [], "already": []}
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if stage is None:
                rows = db.execute("SELECT * FROM stages WHERE item_id=? ORDER BY stage", (item_id,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM stages WHERE item_id=? AND stage=?", (item_id, stage)).fetchall()
            if stage is not None and not rows:
                db.execute("ROLLBACK")
                raise RoutingError("stage_not_found")
            for row in rows:
                name = row["stage"]
                if row["archived_at"] is not None:
                    plan["already"].append(name)
                elif row["state"] == "reconcile_required":
                    plan["refused"].append({"stage": name, "state": row["state"],
                                            "why": "liveness_reconciliation_required"})
                elif (row["state"] == "owned" and
                      (row["lease_until"] is None or row["lease_until"] >= stamp)):
                    plan["refused"].append({"stage": name, "state": row["state"],
                                            "why": "lease_unexpired"})
                else:
                    plan["archived"].append(name)
                    if apply:
                        db.execute("UPDATE stages SET archived_at=? WHERE item_id=? AND stage=?",
                                   (stamp, item_id, name))
                        self._event(db, item_id, name, "archived", actor,
                                    {"reason": reason, "prior_state": row["state"]}, at=stamp)
            db.execute("COMMIT")
        return plan

    @staticmethod
    def _needs_reconciliation(row: Mapping, now: float) -> bool:
        return (row["state"] == "reconcile_required"
                or (row["state"] == "owned" and row["lease_until"] is not None
                    and row["lease_until"] < now))

    @staticmethod
    def _holds_queued_job(db: sqlite3.Connection, row: Mapping, now: float) -> bool:
        """Whether a job published on this exact assignment is still queued or running.

        A record that exists but cannot be read counts as a live job: keeping
        the stage costs one more stage, and losing it costs the job.
        """
        for event in db.execute("""SELECT detail FROM events WHERE item_id=? AND stage=?
                AND event='execution_job_queued' AND at>?""",
                                (row["item_id"], row["stage"], now - MAX_QUEUED_JOB_AGE_SECONDS)):
            detail = json.loads(event["detail"])
            if detail["assignment"] != row["assignment"]:
                continue
            try:
                receipt = json.loads(Path(detail["receipt"]).read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return True
            if not isinstance(receipt, dict) or receipt.get("state") in ("queued", "running"):
                return True
        return False

    def supersede(self, item_id: str, stage: str, *, owner_id: str, assignment: int) -> None:
        """Record that a later decision chose another stage over this one.

        The stage stays open so the owner can take it up again, which any later
        assignment, renewal or reroute records.
        """
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, item_id, stage)
            if (row["state"] == "owned" and row["owner_id"] == owner_id
                    and row["assignment"] == assignment and not stage_superseded(db, item_id, stage)):
                self._event(db, item_id, stage, "superseded", owner_id, {"assignment": assignment})
            db.execute("COMMIT")

    def superseded(self, item_id: str, stage: str) -> bool:
        with self._db() as db:
            return stage_superseded(db, item_id, stage)

    def holds_queued_job(self, item_id: str, stage: str) -> bool:
        with self._db() as db:
            return self._holds_queued_job(db, self._row(db, item_id, stage), self.clock())

    @contextmanager
    def execution_admission(self, item_id: object, stage: object, *, receipt: Path, **binding):
        """Serialize final queue publication with assignment and reconciliation."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self._check_execution_binding(db, item_id, stage, **binding)
            if binding.get("assignment") is not None:
                self._event(db, current["item_id"], current["stage"], "execution_job_queued",
                            current["owner_id"], {"assignment": current["assignment"],
                                                  "receipt": str(receipt)})
            yield
            db.execute("COMMIT")

    def require_live_execution_binding(self, item_id: object, stage: object, *,
                                       owner_id: object, route: object, revision: object,
                                       assignment: object | None = None,
                                       launch: tuple[float, int] | None = None) -> dict:
        """Validate a binding and, for numbered launches, extend its lease."""
        with self._db() as db:
            if launch is not None and assignment is not None:
                db.execute("BEGIN IMMEDIATE")
            current = self._check_execution_binding(
                db, item_id, stage, owner_id=owner_id, route=route, revision=revision,
                assignment=assignment, launch=launch)
            if launch is not None and assignment is not None:
                db.execute("COMMIT")
            return self._stage_view(current)

    def _check_execution_binding(self, db: sqlite3.Connection, item_id: object,
                                 stage: object, *, owner_id: object, route: object,
                                 revision: object, assignment: object | None = None,
                                 launch: tuple[float, int] | None = None) -> dict:
        if (not isinstance(item_id, str) or not item_id
                or not isinstance(stage, str) or not stage
                or not isinstance(owner_id, str) or not owner_id
                or route not in ROUTES
                or isinstance(revision, bool) or not isinstance(revision, int)
                or revision < 0
                or (assignment is not None and
                    (isinstance(assignment, bool) or not isinstance(assignment, int)
                     or assignment < 0))):
            raise RoutingError("execution_stage_binding_invalid")
        current = dict(self._row(db, item_id, stage))
        lease_until = current["lease_until"]
        now = self.clock()
        if (current["state"] != "owned" or current["archived_at"] is not None
                or current["owner_id"] != owner_id or current["owner_route"] != route
                or (current["revision"] != revision if assignment is None
                    else current["assignment"] != assignment)
                or not _finite_number(lease_until) or not _finite_number(now)):
            raise RoutingError("execution_stage_binding_invalid")
        if launch is None or assignment is None:
            if lease_until < now:
                raise RoutingError("execution_stage_binding_invalid")
            return current
        submitted_at, duration = launch
        if (not _finite_number(submitted_at) or not 0 <= now - submitted_at < MAX_QUEUED_JOB_AGE_SECONDS
                or type(duration) is not int or not 0 < duration <= MAX_LAUNCH_SECONDS):
            raise RoutingError("execution_stage_binding_invalid")
        deadline = now + duration
        self._event(db, item_id, stage, "execution_job_launched", owner_id,
                    {"assignment": assignment, "deadline": deadline}, at=now)
        if deadline > lease_until:
            # The revision stays put: ownership did not change, and the owner
            # must still be able to complete the stage it dispatched from.
            db.execute("""UPDATE stages SET lease_until=?,updated_at=?
                WHERE item_id=? AND stage=?""", (deadline, now, item_id, stage))
            self._event(db, item_id, stage, "execution_lease_extended", owner_id,
                        {"assignment": assignment, "lease_until": deadline}, at=now)
            current.update(lease_until=deadline, updated_at=now)
        return current

    def report(self) -> dict:
        now = self.clock()
        with self._db() as db:
            states = {row["state"]: row["n"] for row in db.execute(
                "SELECT state,COUNT(*) AS n FROM stages WHERE archived_at IS NULL GROUP BY state")}
            states["archived"] = db.execute(
                "SELECT COUNT(*) FROM stages WHERE archived_at IS NOT NULL").fetchone()[0]
            capacities = {}
            for row in db.execute("SELECT * FROM capacity ORDER BY route"):
                status = "available" if row["available"] and row["fresh_until"] >= now else "unavailable"
                if row["fresh_until"] < now:
                    status = "stale"
                elif not row["trusted"]:
                    # Graded before availability is reported, so a caller that
                    # only looks for "available" never counts it.  Reported
                    # rather than dropped: an operator should be able to see
                    # that something claimed a route was up.
                    status = "untrusted"
                capacities[row["route"]] = {"status": status, "available": row["available"],
                                            "observed_at": row["observed_at"],
                                            "fresh_until": row["fresh_until"], "source": row["source"],
                                            "trusted": bool(row["trusted"])}
            enforced = self._ceiling_enforced(db, now)
            if enforced:
                live = live_ceiling_suspensions(db, now)
                for route in sorted(enforced):
                    existing = capacities.get(route)
                    susp = live.get(route)
                    observed_at = (susp["created_at"] if susp is not None
                                   else (existing["observed_at"] if existing is not None else now))
                    fresh_until = (susp["until"] if susp is not None
                                   else (existing["fresh_until"] if existing is not None else now))
                    capacities[route] = {
                        "status": "unavailable",
                        "available": 0,
                        "observed_at": observed_at,
                        "fresh_until": fresh_until,
                        "source": CEILING_FEED_SOURCE,
                        "trusted": True,
                        "ceiling_override_ended": True,
                    }
                capacities = dict(sorted(capacities.items()))
            blocked = [dict(row) for row in db.execute(
                "SELECT item_id,stage,blocked_reason FROM stages WHERE state='blocked' "
                "AND archived_at IS NULL ORDER BY item_id,stage")]
        return {"states": states, "capacity": capacities, "blocked": blocked}


def _finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def validate_observation(observation: CapacityObservation, now: float) -> None:
    """The rules every capacity writer applies, shared so the gate hook's
    no-create presence write cannot drift from ``observe_capacity``."""
    if observation.route not in ROUTES:
        raise RoutingError("route_invalid")
    if (not observation.source or observation.fresh_until <= observation.observed_at
            or observation.observed_at > now + 1):
        raise RoutingError("capacity_observation_invalid")
    if observation.fresh_until - observation.observed_at > MAX_FRESHNESS_SECONDS:
        raise RoutingError("capacity_freshness_excessive")


def upsert_observation(db: sqlite3.Connection, observation: CapacityObservation, *,
                       trusted: bool, now: float) -> None:
    """Write one validated observation inside the caller's transaction.

    ``now`` is the caller's decision time, the same one it validated with.
    A refusal's protection is judged against it, never against the
    observation's own timestamp, which may run up to a second ahead.
    """
    if observation.source == BROKER_PROBE_SOURCE:
        raise RoutingError("capacity_source_reserved")
    # Presence and declaration never clear a quota/usage refusal while it is
    # still fresh.
    if observation.source in REPLAYED_SOURCES:
        existing = db.execute("SELECT trusted,available,fresh_until FROM capacity WHERE route=?",
                              (observation.route,)).fetchone()
        # The hook's no-create connection uses SQLite's default tuple rows.
        if (existing and existing[0] and not existing[1]
                and existing[2] >= now):
            return
    db.execute("""INSERT INTO capacity(route,observed_at,fresh_until,available,source,trusted)
        VALUES(?,?,?,?,?,?) ON CONFLICT(route) DO UPDATE SET
        observed_at=excluded.observed_at,fresh_until=excluded.fresh_until,
        available=excluded.available,source=excluded.source,
        trusted=excluded.trusted""",
               (observation.route, observation.observed_at,
                observation.fresh_until, int(observation.available),
                observation.source, int(bool(trusted))))


def _database_files(db: sqlite3.Connection) -> tuple[str, list[str]]:
    """The open database's path, and those of its side files that exist."""
    path = next((row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main"), "")
    return path, [name for name in (path + "-wal", path + "-shm") if path and os.path.lexists(name)]


def drop_exposed_approvals(db: sqlite3.Connection) -> None:
    """Forget the approvals if others could have written one into a side file.

    Closing the last connection moves what a side file holds into the database,
    where it can no longer be told apart. Every program that opens the database
    to write calls this first. The read keeps the side files in place meanwhile.
    """
    db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    if not all(map(operator_settings.only_owner_can_change, _database_files(db)[1])):
        try:
            db.execute("DELETE FROM ceiling_approvals")
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise


def _private_database(db: sqlite3.Connection) -> bool:
    """Whether only this account can change the database, its side files and its folder."""
    path, side_files = _database_files(db)
    return bool(path) and all(map(operator_settings.only_owner_can_change,
                                  (path, os.path.dirname(path), *side_files)))


def _sound_approval(until: object, approved_at: object, approval_ref: object, now: float) -> bool:
    """Whether a saved approval is complete, no longer than one may be, and not from the future."""
    return (all(isinstance(value, (int, float)) and math.isfinite(value) for value in (until, approved_at))
            and isinstance(approval_ref, str) and approval_ref != ""
            and approved_at <= now + 60 and 0 < until - approved_at <= MAX_APPROVAL_SECONDS)


def ceiling_approval_ends(db: sqlite3.Connection, now: float) -> dict[str, float]:
    """When each operator approval ends or ended, by route.

    One that is damaged, or kept where others could change it, is ignored. An
    older read-only database has no table, which means no approvals.
    """
    try:
        rows = db.execute("SELECT route, until, approved_at, approval_ref FROM ceiling_approvals").fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {}
        raise
    ends = {str(row[0]): float(row[1]) for row in rows if _sound_approval(row[1], row[2], row[3], now)}
    return ends if ends and _private_database(db) else {}


def live_ceiling_suspensions(db: sqlite3.Connection, now: float) -> dict[str, dict]:
    """Return live ``ceiling_suspensions`` rows (``until > now``) keyed by route.

    Tolerates an older read-only database that predates the table.
    """
    try:
        rows = db.execute(
            "SELECT route, until, causes, created_at FROM ceiling_suspensions WHERE until>?",
            (now,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return {}
        raise
    result: dict[str, dict] = {}
    for row in rows:
        if isinstance(row, sqlite3.Row):
            entry = dict(row)
        else:
            entry = {"route": row[0], "until": row[1], "causes": row[2], "created_at": row[3]}
        result[str(entry["route"])] = entry
    return result


def enforced_ceiling_routes(
    suspensions: Iterable[Mapping],
    now: float,
    *,
    override_dir: Path | str | None = None,
    override_owner_uid: int = 0,
    override_trust_root: Path | str | None = None,
) -> set[str]:
    """Routes with a live suspension whose operator override is not honored now.

    Does no filesystem access when no live suspension rows exist.
    """
    live = [row for row in suspensions if float(row.get("until", 0.0)) > now]
    if not live:
        return set()
    effective_dir = (
        ceiling_override.DEFAULT_OVERRIDE_DIR if override_dir is None else Path(override_dir)
    )
    effective_root = Path("/") if override_trust_root is None else Path(override_trust_root)
    enforced: set[str] = set()
    for row in live:
        route = str(row["route"])
        override = ceiling_override.active_override(
            route,
            now,
            override_dir=effective_dir,
            owner_uid=override_owner_uid,
            trust_root=effective_root,
        )
        if override is None or now >= override["expires_at"] - OVERRIDE_LEAD_SECONDS:
            enforced.add(route)
    return enforced


def capacity_fingerprint(rows: Iterable[Mapping], now: float, *,
                         enforced: Iterable[str] = ()) -> str:
    """A digest of the capacity a routing decision actually depended on.

    Recorded in every automatic receipt for the same reason the policy
    fingerprint is: a decision made when the peer was unavailable should be
    re-made when it becomes available, not whenever the receipt happens to
    expire four hours later.

    **Route names only, no timestamps, and nothing about who is asking.**
    Both halves of that are load-bearing, and the second was learned the hard
    way.

    Names only, because the gate refreshes its own presence row on every hook
    call.  A digest over the rows themselves changes every call, so every call
    re-decides: measured at eight decisions where one was correct.  A set of
    names does not move when a timestamp does, which is the whole fix.

    Nothing about who is asking, because **a receipt is one shared
    per-repository artifact**.  An earlier version subtracted the asking
    client's own presence row, on the reasoning that a client's own presence
    is not news to itself.  That made the digest client-relative, so the two
    clients computed different values from the identical ledger, each found
    the other's receipt overtaken, and each re-decided it to route the work to
    the other.  Both were then permanently denied, each holding an instruction
    to dispatch to the other.  A livelock, not churn, and worse than the
    staleness the digest exists to fix.  Anything compared against a shared
    artifact has to be computed the same way by everyone who compares it.

    Pure, and shared: the gate hook reads the table read-only and
    ``autodecide`` reads it through the router, and both call this, so the
    value stamped in a receipt and the value checked against it cannot drift
    apart through two implementations.
    """
    enforced_set = {str(route) for route in enforced}
    eligible = sorted(
        str(row["route"]) for row in rows
        if row.get("available") and row.get("trusted")
        and float(row.get("observed_at", 0.0)) <= now + 1
        and float(row.get("fresh_until", 0.0)) >= now
        and str(row["route"]) not in enforced_set)
    return ",".join(eligible) if eligible else CAPACITY_NONE
