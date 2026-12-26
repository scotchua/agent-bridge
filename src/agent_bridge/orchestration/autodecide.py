"""Create the routing decision automatically, before any implementation.

``autoroute`` decides. This module is the part with side effects: it reads the
operator's policy and the stage router, asks ``autoroute`` for a route,
establishes the stage ownership that route implies, and writes the durable
receipt the gate then enforces against.

Why it exists. The delegation gate already refused an edit without a routing
receipt, which is real enforcement, but the receipt could only be created by
an agent choosing to make three MCP calls (``stage_register``,
``stage_claim``, ``routing_decide``) and naming its own ``allowed_routes``. So
the *decision* was optional and agent-steered even though the *edit* was not.
A user still had to say "send this to Claude", and an assistant that wanted
to keep the work asked for its own route and got it.

Called from the PreToolUse hook, this closes that gap: by the time the first
edit in a repository is judged, a decision exists, it was computed from the
operator's policy rather than requested, and it left a receipt naming the
route and the reason. Nothing the agent says reaches it. The hook's own
``--client`` flag is the only provenance, and it is not agent-supplied.

Two honest limits, stated here because they belong next to the mechanism:

* **Capacity for this client is first-hand; capacity for a peer is a
  declaration.** This module records one short-lived capacity observation for
  the asking client's own route, because a client that just made a tool call
  is demonstrably running. It never observes the peer or the local model:
  there is no collector for those, and inventing one would be a guess. What
  it does instead is replay the operator's ``declared_available`` list from
  ``routing-policy.json`` into the same ledger, as a *declaration* rather
  than a measurement, with the same short freshness so that removing a route
  from the file stops routing to it on the next call. The receipt records
  which routes were eligible, the ledger records that each row came from the
  policy file, and neither claims the peer was health-checked.

  What is gone is the third way: an MCP tool called ``capacity_observe``,
  which let the assistant name the route, the availability, the source and a
  freshness window of any length. An adversarial review pointed out that
  "a fresh observation from an authorized source" then meant whatever the
  model typed, including availability for a route it knew nothing about,
  lasting years. The tool is removed, the ledger has a ``trusted`` column
  that only these two writers set, and rows an older version accepted are
  untrusted after the migration and no longer route anything.
* **A brief is not something a tool call contains.** When the decision routes
  work to a peer or a local model, this module writes a durable dispatch
  intent naming the route, the repository and the stage binding, and the gate
  denies the edit. The assistant then makes exactly one call
  (``execution_dispatch`` or ``work_route_local``) carrying the brief, with
  the identifiers the intent already holds. The user is never the messenger
  and the assistant cannot edit instead, but the brief's words are the
  assistant's, because a PreToolUse payload does not contain them.
"""

from __future__ import annotations

import hashlib
import math
import os
import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from .. import store
from ..capacity_router import (CapacityObservation, DECLARED_SOURCE, PRESENCE_SOURCE,
                               RoutingError, StageRouter, MAX_FRESHNESS_SECONDS)
from . import autoroute, delegation, gate, localfirst, capacity_feed

#: How long an automatically claimed stage is leased for. Long enough that an
#: ordinary editing session does not re-decide on every call, short enough
#: that an abandoned session's claim expires without an operator.
DEFAULT_LEASE_SECONDS = 4 * 3600
#: How long the receipt the gate reads stays valid. Bounded by the lease in
#: ``gate.record_decision``, so this is a ceiling rather than a promise.
DEFAULT_TTL_SECONDS = 4 * 3600
#: Freshness of the "this client is running" observation. Deliberately short:
#: it is evidence about right now, not a standing claim.
CLIENT_PRESENCE_SECONDS = 900
#: The source string recorded for that observation, so an audit can tell it
#: apart from an operator-declared one. Defined in ``capacity_router`` because
#: the fingerprint has to recognise the row without importing this module.
CLIENT_PRESENCE_SOURCE = PRESENCE_SOURCE
# DECLARED_SOURCE, imported above, is the source string recorded for a route
# the operator declared available. A different word from "observed" on
# purpose: nothing health-checked it. Defined in ``capacity_router`` so the
# ledger can stop it from clearing a fresh quota refusal.

#: Freshness of a declaration. As short as the presence observation, because
#: it is re-read from the operator's file on every decision: keeping it short
#: is what makes deleting a route from the file take effect at once instead
#: of hours later.
DECLARED_SECONDS = 900

INTENT_DIR = "intents"
INTENT_VERSION = 1


class AutoDecisionError(RuntimeError):
    """The decision could not be created. The gate turns this into a deny."""

    def __init__(self, message: str, *, detail_code: str | None = None):
        super().__init__(message)
        self.detail_code = detail_code if detail_code in AUTO_FAILURE_DETAILS else None

    @property
    def code(self) -> str:
        candidate = str(self).split(":", 1)[0]
        return candidate if candidate in AUTO_FAILURE_CODES else "AutoDecisionError"


STAGE_STATES = frozenset({"owned", "complete", "blocked", "reconcile_required",
                          "pending", "unknown"})
BLOCKED_REASONS = frozenset({"no_fresh_eligible_route",
                             "no_fresh_eligible_route:harness_probe_failed"})
AUTO_FAILURE_DETAILS = frozenset(STAGE_STATES | {"other"}) | frozenset(
    f"{state}:{reason}" for state in STAGE_STATES | {"other"}
    for reason in BLOCKED_REASONS | {"other"})


def stage_failure_detail(record: dict[str, Any]) -> str:
    state = record.get("state")
    state = state if state in STAGE_STATES else "other"
    reason = record.get("blocked_reason")
    if reason is not None:
        reason = reason if reason in BLOCKED_REASONS else "other"
        return f"{state}:{reason}"
    return state


#: Only these fixed prefixes may enter event metadata; details stay out.
AUTO_FAILURE_CODES = frozenset({
    "client_invalid", "repo_not_a_repository", "clock_invalid", "policy_unreadable",
    "router_unavailable", "capacity_record_failed", "stage_register_failed",
    "stage_unreadable", "stage_renew_failed", "stage_terminal", "stage_claim_failed",
    "stage_generations_exhausted", "stage_not_owned_after_claim",
    "stage_owned_by_another_owner", "stage_owned_by_another_route",
    "receipt_write_failed", "intent_write_failed", "stage_reconciliation_required",
    "own_route_refused", "stage_renew_conflict",
})


class OwnRouteRefused(AutoDecisionError):
    def __init__(self, route: str, row: dict[str, Any] | None, *, now: float, peer_state: str = "other", both_refused: bool = False, refused_route: str = "client"):
        super().__init__("own_route_refused")
        self.route = route
        self.refused_route = refused_route if refused_route in {"client", "peer"} else "client"
        self.refusal_source = ("quota_over_ceiling"
                               if row and row.get("source") == capacity_feed.FEED_SOURCE
                               else "other")
        value = row.get("fresh_until") if row else None
        self.fresh_until = (value if isinstance(value, (int, float))
                            and not isinstance(value, bool) and math.isfinite(value) else None)
        observed = row.get("observed_at") if row else None
        self.capped = (self.fresh_until is not None and isinstance(observed, (int, float))
                       and self.fresh_until - observed >= MAX_FRESHNESS_SECONDS - 1)
        self.lift_known = bool(self.fresh_until is not None and self.fresh_until > now and not self.capped)
        self.peer_state = peer_state if peer_state in {"not_allowed", "not_fresh"} else "other"
        self.both_refused = both_refused


class StageReconciliationRequired(AutoDecisionError):
    """An operator must establish liveness before this stage can run again."""

    def __init__(self, item_id: str, stage: str):
        super().__init__("stage_reconciliation_required")
        self.item_id = item_id
        self.stage = stage


@dataclass(frozen=True)
class Outcome:
    """What happened, in terms the gate can act on directly."""

    decision: autoroute.Decision
    #: The receipt written, or None when no decision could be recorded.
    receipt: dict[str, Any] | None
    #: The dispatch intent written, for a route that is not the client's own.
    intent: dict[str, Any] | None = None

    @property
    def retained(self) -> bool:
        return self.decision.route == autoroute.RETAIN


def item_id_for(repo: str) -> str:
    """A stable identity for automatic work in one repository.

    Derived from the repository path so the same repository re-decides the
    same stage rather than accumulating one per tool call.
    """
    digest = hashlib.sha256(os.path.realpath(repo).encode("utf-8")).hexdigest()
    return f"auto-{digest[:16]}"


def owner_id_for(client: str) -> str:
    """Stable across hook invocations, because each tool call is a new process.

    A per-process owner would mean every tool call claimed a new stage and the
    lease would never be renewed, only abandoned.
    """
    return f"gate-auto:{client}"


def fresh_routes(router: StageRouter, report: dict[str, Any] | None = None) -> frozenset[str]:
    """Routes the router holds a fresh, available observation for.

    Read through ``report()`` rather than the table, so the definition of
    fresh stays the router's and is not restated here. ``report`` already
    grades a stale observation as stale, which is never eligible.
    """
    capacity = (router.report() if report is None else report).get("capacity", {})
    now = float(router.clock())
    return frozenset(route for route, value in capacity.items()
                     if (value.get("status") == "available" and value.get("available") == 1
                         and value.get("observed_at", float("inf")) <= now + 1
                         and value.get("fresh_until", float("-inf")) >= now))


def _observe_client_presence(router: StageRouter, client: str) -> None:
    """Record that this client is running. First-hand, short-lived, itself only.

    The hook is executing because the client made a tool call, so this is an
    observation rather than an assumption. It is recorded for the client's own
    route and never for the peer or the local model. Trusted, because the
    writer is this code path reacting to a host event, not a model asserting
    something in a tool call.
    """
    now = float(router.clock())
    router.observe_capacity(CapacityObservation(
        route=client, observed_at=now, fresh_until=now + CLIENT_PRESENCE_SECONDS,
        available=True, source=CLIENT_PRESENCE_SOURCE), trusted=True)


def _observe_declared_routes(router: StageRouter, policy: autoroute.Policy,
                             *, client: str) -> None:
    """Replay the operator's standing declaration into the capacity ledger.

    Trusted, because the operator's policy file is the one input in this
    system a model cannot write: the gate refuses the editing tools on the
    gate's own state, which includes it.

    The client's own route is skipped, because presence already covers it
    first-hand and a declaration must not be able to keep a route eligible
    that the presence observation would not.

    Withdrawal is replayed too, and it has to be. Writing the declaration
    with a short freshness was not enough on its own: a route the operator
    deleted from the file kept the row the last replay wrote and stayed
    eligible until it aged out, so removing a route took up to fifteen
    minutes. A test caught exactly that. The withdrawal names
    ``DECLARED_SOURCE``, so it removes what the declaration put there and
    cannot remove a peer's own first-hand presence.
    """
    now = float(router.clock())
    for route in autoroute.ROUTES:
        if route == client or route in policy.declared_routes:
            continue
        router.retract_capacity(route, source=DECLARED_SOURCE)
    for route in policy.declared_routes:
        if route == client:
            continue
        router.observe_capacity(CapacityObservation(
            route=route, observed_at=now, fresh_until=now + DECLARED_SECONDS,
            available=True, source=DECLARED_SOURCE), trusted=True)


def capacity_fingerprint(router: StageRouter) -> str:
    """The digest of eligible capacity this decision depends on.

    Thin on purpose: the arithmetic lives in ``capacity_router`` so that the
    gate hook, which reads the same table read-only, computes the identical
    value from the identical code. It takes no client for the same reason:
    a receipt is shared, so everyone who compares against it has to compute
    it the same way.
    """
    return router.capacity_fingerprint()


def _own_stage(router: StageRouter, *, item_id: str, stage: str, route: str,
               owner_id: str, lease_seconds: float) -> dict[str, Any]:
    """Make ``route`` the owner of this stage, or say why it cannot be.

    Idempotent across hook invocations: an existing stage this owner already
    holds is renewed rather than re-claimed, and a stage somebody else holds
    is reported as theirs rather than taken.
    """
    try:
        router.register(item_id, stage, allowed_routes=(route,), preferred_routes=(route,))
    except RoutingError as exc:
        if str(exc) != "stage_exists":
            raise AutoDecisionError(f"stage_register_failed:{exc}") from None
    try:
        current = router.get(item_id, stage)
    except RoutingError as exc:
        raise AutoDecisionError(f"stage_unreadable:{exc}") from None

    if current["state"] == "owned":
        if current["owner_id"] == owner_id and current["owner_route"] == route:
            try:
                return router.renew(item_id, stage, owner_id=owner_id,
                                    lease_seconds=lease_seconds,
                                    expected_revision=current["revision"])
            except RoutingError as exc:
                if str(exc) == "revision_conflict":
                    current = router.get(item_id, stage)
                    if (current.get("state") == "owned" and current.get("owner_id") == owner_id
                            and current.get("owner_route") == route):
                        return current
                    state = current.get("state")
                    state = state if state in STAGE_STATES else "other"
                    raise AutoDecisionError(f"stage_renew_conflict:{state}") from None
                raise AutoDecisionError(f"stage_renew_failed:{exc}") from None
        # Somebody else owns it. Not taken, not renewed: reported.
        return current
    if current["state"] in ("complete", "blocked"):
        # Reached only when the caller handed a stage name that is already
        # terminal. ``stage_name`` picks an unused generation before this
        # runs, so this is the concurrent case: another process completed the
        # stage between that choice and this claim. The next call picks the
        # next generation.
        raise AutoDecisionError(f"stage_terminal:{current['state']}")
    try:
        return router.assign(item_id, stage, owner_id=owner_id,
                             lease_seconds=lease_seconds,
                             expected_revision=current["revision"])
    except RoutingError as exc:
        if str(exc) == "liveness_reconciliation_required":
            raise StageReconciliationRequired(item_id, stage) from None
        raise AutoDecisionError(f"stage_claim_failed:{exc}") from None


#: How many completed stages one repository may accumulate before the gate
#: refuses rather than searching forever.
MAX_STAGE_GENERATIONS = 1000


def scan_generations(router: StageRouter, item_id: str, task_type: str):
    """Read each generation once; an absent name ends the scan."""
    for generation in range(1, MAX_STAGE_GENERATIONS + 1):
        candidate = task_type if generation == 1 else f"{task_type}#{generation}"
        try:
            current = router.get(item_id, candidate)
        except RoutingError as exc:
            if str(exc) != "stage_not_found":
                raise AutoDecisionError("stage_unreadable", detail_code="other") from None
            yield candidate, None
            return
        yield candidate, current


def _reroute_stage(router: StageRouter, item_id: str, stage: str, *, owner_id: str,
                   route: str, revision: int, lease_seconds: float,
                   keep_queued: bool = False) -> None:
    """Replace a gate assignment and lease under one revision-fenced transaction."""
    now = float(router.clock())
    with router._db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = router._row(db, item_id, stage)
        if (row["revision"] != revision or row["state"] != "owned"
                or row["owner_id"] != owner_id or row["archived_at"] is not None
                or row["lease_until"] is None or row["lease_until"] <= now
                or route not in router._fresh_routes(db, now)
                or (row["handoff_owner"] == owner_id
                    and row["handoff_assignment"] == row["assignment"])
                or (keep_queued and router._holds_queued_job(db, row, now))):
            raise RoutingError("reroute_conflict")
        db.execute("""UPDATE stages SET owner_route=?, allowed_routes=?, preferred_routes=?,
            lease_until=?, revision=revision+1, assignment=assignment+1,
            handoff_owner=NULL, handoff_assignment=NULL, updated_at=?
            WHERE item_id=? AND stage=?""",
                   (route, json.dumps([route]), json.dumps([route]), now + lease_seconds,
                    now, item_id, stage))
        router._event(db, item_id, stage, "rerouted", owner_id, {"route": route})
        db.execute("COMMIT")


class _HandoffResumed(Exception):
    """A lapsed handoff came back to life during the scan. Decide again."""


def stage_name(router: StageRouter, item_id: str, task_type: str, *,
               route: str | None = None, owner_id: str | None = None,
               generations=None, lease_seconds: float = DEFAULT_LEASE_SECONDS,
               job_routes: frozenset[str] = frozenset()) -> str:
    """The stage this decision should use: the first generation it can own.

    A stage is a unit of work, and work completes. Reusing one name per
    repository meant that the first ``stage_complete`` left the repository
    permanently un-editable, because every later decision tried to claim a
    stage the router had already closed. Generations keep the common case
    (``implementation``) stable while giving the next piece of work its own
    stage, so a completed decision is history rather than a wall.

    ``route`` matters for the same reason, and skipping it was a worse bug.
    The router never reassigns an owned stage, by design. So when a decision
    changed route (the operator classified the repository, and work that had
    been retained now belongs to the peer) the old stage was still owned on
    the old route, ``_own_stage`` returned that record, and the receipt was
    written naming the *old* route while the decision said the new one. The
    gate then allowed the edit. A decision to delegate had silently become a
    decision to retain, which is the one failure this whole mechanism exists
    to prevent. A stage owned on a route this decision did not choose is
    therefore skipped unless this decider owns it and can atomically move
    the assignment to the chosen route. A failed move closes the old stage
    when possible and advances to the next generation.

    Moving or closing a stage changes its assignment, and a job queued on the
    old assignment is then refused at launch. ``job_routes`` names the routes
    the policy still allows: a stage on one of them is left alone while a job
    is queued on it, and the decision uses the next generation.
    """
    for candidate, current in (generations if generations is not None else
                               scan_generations(router, item_id, task_type)):
        if current is None:
            return candidate
        if current.get("archived_at") is not None:
            # Archival removes a stage from live counts, not from history.
            # Treat its name exactly like a completed generation so a later
            # decision can never recreate an old receipt binding.
            continue
        if (current.get("handoff_owner") == owner_id and owner_id is not None
                and current.get("state") == "owned" and current.get("owner_id") == owner_id
                and current.get("assignment") == current.get("handoff_assignment")
                and isinstance(current.get("lease_until"), (int, float))
                and current["lease_until"] <= float(router.clock())):
            try:
                router.complete(item_id, candidate, owner_id=owner_id,
                                expected_revision=current["revision"], require_expired=True,
                                keep_queued=current.get("owner_route") in job_routes)
                continue
            except RoutingError as exc:
                if str(exc) != "lease_unexpired":
                    continue
            # A queued job launched since the scan and extended the lease.
            # Judge the stage as it is now instead of opening a second one.
            current = router.get(item_id, candidate)
            if (route != current.get("owner_route") and current.get("archived_at") is None
                    and current.get("state") == "owned" and current.get("owner_id") == owner_id
                    and current.get("assignment") == current.get("handoff_assignment")):
                raise _HandoffResumed(candidate)
        if current.get("state") == "reconcile_required":
            raise StageReconciliationRequired(item_id, candidate)
        if current.get("state") in ("complete", "blocked"):
            continue                  # terminal: history, try the next one
        if (current.get("state") == "owned" and owner_id is not None
                and current.get("owner_id") != owner_id):
            # Somebody else's stage, whatever route it is on. Adopting it
            # would write a receipt naming an owner this decider cannot
            # renew, so the next generation is used instead.
            continue
        if (route is not None and current.get("state") == "owned"
                and current.get("owner_route") != route):
            if owner_id is not None and current.get("owner_id") == owner_id:
                keep_queued = current.get("owner_route") in job_routes
                try:
                    _reroute_stage(router, item_id, candidate, owner_id=owner_id,
                                   route=route, revision=current["revision"],
                                   lease_seconds=lease_seconds, keep_queued=keep_queued)
                    return candidate
                except (RoutingError, sqlite3.Error):
                    pass
                # Our own earlier decision, superseded. We own it, so we may
                # close it; leaving it owned would hold a lease for hours
                # against a route the policy no longer chooses.
                try:
                    router.complete(item_id, candidate, owner_id=owner_id,
                                    expected_revision=current["revision"], keep_queued=keep_queued)
                except RoutingError:
                    pass              # a race or a queued job; the next generation is still free
            continue
        return candidate              # free, ours, or owned on this very route
    raise AutoDecisionError(f"stage_generations_exhausted:{MAX_STAGE_GENERATIONS}")


def intent_path(state_root: str, repo: str) -> str:
    return os.path.join(gate.receipt_dir(state_root), INTENT_DIR,
                        gate.receipt_name(repo))


def read_intent(state_root: str, repo: str) -> dict[str, Any] | None:
    path = intent_path(state_root, repo)
    if not os.path.exists(path):
        return None
    loaded = store.read_json(path)
    return loaded if isinstance(loaded, dict) else None


def _write_intent(state_root: str, *, receipt: dict[str, Any],
                  decision: autoroute.Decision, clock: Any) -> dict[str, Any]:
    """The durable, visible record that work is owed to another route.

    Written before the gate denies the edit, so the denial is never the only
    trace: an operator reading the audit sees what was routed away, where to,
    and what it is still waiting for.
    """
    intent = {
        "version": INTENT_VERSION,
        "repo": receipt["repo"],
        "route": decision.route,
        "item_id": receipt["item_id"],
        "stage": receipt["stage"],
        "owner_id": receipt["owner_id"],
        "stage_revision": receipt["stage_revision"],
        "code": decision.code,
        "reason": decision.reason,
        "considered": dict(decision.considered),
        "created_at": float(clock()),
        # The one thing the hook cannot supply, named rather than implied.
        "state": "awaiting_brief",
        "next_call": ("execution_dispatch" if decision.route in ("claude", "codex", "gemini")
                      else "work_route_local"),
    }
    store.append_ledger(os.path.join(gate.receipt_dir(state_root), gate.AUDIT_LEDGER),
                        {"event": "dispatch_intent", **intent})
    store.atomic_write_json(intent_path(state_root, receipt["repo"]), intent)
    return intent


#: The intent fields a dispatch must match to retire it. Every one of them,
#: because any subset lets one job answer for another.
INTENT_BINDING = ("route", "item_id", "stage", "owner_id", "stage_revision")


def clear_intent(state_root: str, repo: str, *, clock: Any = time.time,
                 binding: dict[str, Any] | None = None) -> bool:
    """Retire the intent once *the work it names* has actually been dispatched.

    Called by the orchestration MCP when ``execution_dispatch`` accepts a job.
    Returns whether there was a matching one to retire.

    ``binding`` is the route, item, stage, owner and revision the accepted job
    was bound to, and every field must equal the intent's. Keyed on the
    repository alone, this retired whatever intent the repository had: an
    assistant that owned some other stage in the same repository could
    dispatch that, and the intent for the stage it was actually refused would
    be recorded as met. The audit's "routed but never dispatched" column is
    the thing that catches a route nobody honoured, so a cleanup that clears
    more than it dispatched is the one bug that column cannot survive.

    Omitting ``binding`` retires whatever is there, and is for a caller that
    is not answering an intent at all: ``ensure_decision`` retiring one it has
    just superseded. It is not reachable from a tool.
    """
    path = intent_path(state_root, repo)
    if not os.path.exists(path):
        return False
    existing = read_intent(state_root, repo) or {}
    if binding is not None:
        mismatched = [field for field in INTENT_BINDING
                      if existing.get(field) != binding.get(field)]
        if mismatched:
            store.append_ledger(
                os.path.join(gate.receipt_dir(state_root), gate.AUDIT_LEDGER),
                {"event": "dispatch_intent_unmatched", "repo": os.path.realpath(repo),
                 "route": existing.get("route"), "mismatched": mismatched,
                 "at": float(clock())})
            return False
    store.append_ledger(os.path.join(gate.receipt_dir(state_root), gate.AUDIT_LEDGER),
                        {"event": "dispatch_intent_met", "repo": os.path.realpath(repo),
                         "route": existing.get("route"), "at": float(clock())})
    os.unlink(path)
    return True


def retire_superseded_intent(state_root: str, repo: str, *, reason: str,
                             clock: Any = time.time) -> bool:
    """Drop an intent the current decision no longer owes.

    A decision that retains the work leaves nothing owed to another route, so
    an intent written by an earlier decision is not merely stale, it is
    wrong: the audit would keep reporting work as routed away and never
    dispatched when the policy has since decided to keep it. Recorded with
    its reason rather than deleted quietly.
    """
    path = intent_path(state_root, repo)
    if not os.path.exists(path):
        return False
    existing = read_intent(state_root, repo) or {}
    store.append_ledger(os.path.join(gate.receipt_dir(state_root), gate.AUDIT_LEDGER),
                        {"event": "dispatch_intent_superseded",
                         "repo": os.path.realpath(repo), "route": existing.get("route"),
                         "stage": existing.get("stage"), "reason": reason,
                         "at": float(clock())})
    os.unlink(path)
    return True


def _measured_cpu_idle_ratio(local_queue_root: str | None) -> float | None:
    """The local queue's own last-sampled CPU idle fraction, best-effort.

    Reads the same heartbeat ``readiness()`` consults, rather than probing
    again, so the two checks can never disagree about the machine's state.
    A missing, stale or malformed heartbeat simply means no rescue is
    available here -- this is an optional signal that can only help a
    decision along, never one this function fails closed over.
    """
    if not local_queue_root:
        return None
    heartbeat = store.read_json_or_none(localfirst.heartbeat_path(local_queue_root))
    queue_state = heartbeat.get("queue") if isinstance(heartbeat, dict) else None
    resource = queue_state.get("resource") if isinstance(queue_state, dict) else None
    cpu_idle_ratio = resource.get("cpu_idle_ratio") if isinstance(resource, dict) else None
    if isinstance(cpu_idle_ratio, (int, float)) and not isinstance(cpu_idle_ratio, bool):
        return cpu_idle_ratio
    return None


def _close_own_stages(router: StageRouter, generations: list, item_id: str, *,
                      client: str, chosen: str) -> None:
    """Work routed away must not go on under a stage this client still has open."""
    owner = owner_id_for(client)
    for candidate, current in generations:
        if (current is not None and candidate != chosen and current.get("archived_at") is None
                and current.get("state") == "owned" and current.get("owner_id") == owner
                and current.get("owner_route") == client):
            router.supersede(item_id, candidate, owner_id=owner, assignment=current["assignment"])


def ensure_decision(*, client: str, repo: str, state_root: str, capacity_db: str,
                    task_type: str = "implementation", is_review: bool = False,
                    author_route: str | None = None,
                    lease_seconds: float = DEFAULT_LEASE_SECONDS,
                    ttl_seconds: int = DEFAULT_TTL_SECONDS,
                    clock: Any = time.time,
                    load: autoroute.Load | None = None,
                    local_queue_root: str | None = None,
                    retained_alongside: bool = False) -> Outcome:
    """Compute, establish and record the routing decision for one repository.

    Raises :class:`AutoDecisionError` for anything it cannot do, so the gate
    fails closed. It never returns a receipt it did not write and never
    reports a route the router does not actually show as owned.

    ``retained_alongside`` is the gate saying another client's automatic
    retain holds the shared receipt (``gate.is_another_clients_retain``). A
    retain is then recorded in this client's own slot, beside theirs, and
    leaves the dispatch-intent bookkeeping to the shared decision. A decision
    that routes the work away ignores the flag and replaces the shared
    receipt, because a routed-away decision binds both clients.
    """
    if client not in autoroute.PEERS_FOR_CLIENT:
        raise AutoDecisionError("client_invalid")
    repo_root = gate.repo_key(repo)
    if repo_root is None:
        raise AutoDecisionError("repo_not_a_repository")
    # A guard, not a value: every time below comes from the same clock, and a
    # non-finite one would produce a receipt whose validity window means
    # nothing. Refuse before anything is written rather than after.
    now = float(clock())
    if not math.isfinite(now):
        raise AutoDecisionError("clock_invalid")

    try:
        # One read for both the rules and the digest stamped in the receipt.
        # Two reads let an operator's save land between them, producing a
        # receipt whose fingerprint described a policy the decision had not
        # used, and which then looked current for hours.
        policy, policy_digest = autoroute.load_policy_and_fingerprint(state_root)
    except (OSError, ValueError, autoroute.PolicyError) as exc:
        # An unreadable policy is never a permissive one.
        raise AutoDecisionError(f"policy_unreadable:{type(exc).__name__}" +
                                (f":{exc}" if isinstance(exc, autoroute.PolicyError) and str(exc).startswith("attended_apps") else "")) from None

    try:
        router = StageRouter(capacity_db, clock=clock)
    except Exception as exc:  # noqa: BLE001  sqlite and OS errors alike
        raise AutoDecisionError(f"router_unavailable:{type(exc).__name__}") from None

    signal = autoroute.Signal(client=client, repo=repo_root, task_type=task_type,
                              is_review=is_review, author_route=author_route)
    reading = load if load is not None else autoroute.probe_load()
    cpu_idle_ratio = _measured_cpu_idle_ratio(local_queue_root)

    # Capacity is written before the decision reads it, because a retained
    # decision needs its own route to be a fresh eligible one for the router
    # to assign. Two writers and no others: this client's own presence, and
    # the operator's standing declaration. See the module docstring.
    try:
        _observe_client_presence(router, client)
        _observe_declared_routes(router, policy, client=client)
    except Exception as exc:  # noqa: BLE001  RoutingError, sqlite and OS alike
        raise AutoDecisionError(f"capacity_record_failed:{type(exc).__name__}") from None

    capacity_report = router.report()
    available = fresh_routes(router, capacity_report)
    if delegation.is_windows():
        # No peer can build here, so work is never handed to one.
        available -= frozenset(autoroute.PEERS_FOR_CLIENT[client])
    job_routes = autoroute.allowed_job_routes(repo_root, policy)
    # The marker is stamped on the claimed assignment, independent of the shared receipt.
    # Its recorded assignment belongs to the original decider; later assignments
    # cannot inherit the handoff.
    item_id = item_id_for(repo_root)
    previous = gate.read_receipt(state_root, repo_root, grace=False)
    generations = list(scan_generations(router, item_id, task_type))
    for candidate, held in generations:
        if held is None:
            break
        owner = held.get("handoff_owner")
        original = owner.removeprefix("gate-auto:") if isinstance(owner, str) else ""
        # The lease check is defence in depth; dropping it is an equivalent mutant
        # because record_decision also rejects an expired lease.
        if (original not in autoroute.PEERS_FOR_CLIENT or owner != owner_id_for(original)
                or held.get("owner_id") != owner or held.get("assignment") != held.get("handoff_assignment")
                or held.get("owner_route") not in autoroute.PEERS_FOR_CLIENT[original]
                or held.get("state") != "owned" or held.get("archived_at") is not None
                or not isinstance(held.get("lease_until"), (int, float))
                or not math.isfinite(held["lease_until"]) or held["lease_until"] <= now):
            continue
        handoff_signal = autoroute.Signal(client=original, repo=repo_root, task_type=task_type,
                                         is_review=is_review, author_route=author_route)
        if (delegation.is_windows()
                or held.get("owner_route") not in autoroute.eligible_handoff_peers(handoff_signal, policy)):
            continue  # On Windows a handoff an earlier version made has nobody to build it.
        prior = (previous if previous and previous.get("item_id") == item_id
                 and previous.get("stage") == candidate
                 and previous.get("code") == "routed_peer_client_over_ceiling" else {})
        if isinstance(prior.get("owner_route"), str) and prior["owner_route"] != held["owner_route"]:
            continue
        reason = (prior.get("reason") or
                  f"{original} has no fresh capacity on its own route; {held['owner_route']} is allowed and has fresh capacity")
        decision = autoroute.Decision(held["owner_route"], "routed_peer_client_over_ceiling",
                                      reason, autoroute.decide(handoff_signal, policy, fresh_routes=available,
                                          load=reading, cpu_idle_ratio=cpu_idle_ratio).considered)
        try:
            receipt = gate.record_decision(
                state_root, caller=original, stage_record=held, repo=repo_root,
                reason=reason[:gate.MAX_REASON], ttl_seconds=int(ttl_seconds), clock=clock,
                code=decision.code, considered=dict(decision.considered), automatic=True,
                policy_fingerprint=policy_digest, capacity_fingerprint=capacity_fingerprint(router))
        except RoutingError as exc:
            if str(exc) == "stage_lease_expired":
                break
            raise AutoDecisionError(f"receipt_write_failed:{type(exc).__name__}") from None
        except (OSError, ValueError) as exc:
            raise AutoDecisionError(f"receipt_write_failed:{type(exc).__name__}") from None
        # The client may have opened its own stage while this handoff had lapsed.
        _close_own_stages(router, generations, item_id, client=original, chosen=candidate)
        return Outcome(decision=decision, receipt=receipt, intent=read_intent(state_root, repo_root))
    eligible_peers = autoroute.eligible_handoff_peers(signal, policy)
    ranked_peers = autoroute.rank_peers(policy, autoroute.PEERS_FOR_CLIENT[client])
    fresh_eligible = [p for p in eligible_peers if p in available]
    peer = fresh_eligible[0] if fresh_eligible else (eligible_peers[0] if eligible_peers else (ranked_peers[0] if ranked_peers else ""))
    peer_allowed = bool(eligible_peers)
    peer_state = "not_allowed" if not peer_allowed else ("not_fresh" if not fresh_eligible else "other")
    def refused(target: str, report: dict[str, Any]) -> OwnRouteRefused:
        rows = report.get("capacity", {})
        peer_row = rows.get(peer, {})
        return OwnRouteRefused(target, rows.get(target), now=now, peer_state=peer_state,
                               both_refused=(peer_state == "not_fresh" and peer_row.get("status") == "unavailable"),
                               refused_route="client" if target == client else "peer")
    decision = autoroute.decide(signal, policy, fresh_routes=available,
                                load=reading, cpu_idle_ratio=cpu_idle_ratio)
    # Read after the decision, from the same ledger the decision read, so the
    # receipt records the capacity it was actually made under.
    capacity_digest = capacity_fingerprint(router)
    route = client if decision.route == autoroute.RETAIN else decision.route
    item_id = item_id_for(repo_root)
    owner = owner_id_for(client)
    stage = None
    preserve_client = decision.code == "routed_peer_client_over_ceiling"
    if route not in available or preserve_client:
        # Existing work can still renew; inspect generations without registering one.
        held_route = client if preserve_client else route
        for candidate, current in generations:
            if current is None:
                break
            if current.get("archived_at") is not None:
                continue
            if current.get("state") == "reconcile_required":
                raise StageReconciliationRequired(item_id, candidate)
            if (current.get("state") == "owned"
                    and current.get("owner_id") == owner and current.get("owner_route") == held_route
                    and not router.superseded(item_id, candidate)):
                stage = candidate
                break
        if stage is not None and preserve_client:
            route = client
            decision = autoroute.Decision(
                autoroute.RETAIN, "retained_is_the_policy",
                f"{client} already owns this work and may continue renewing it",
                {**decision.considered, "existing_client_stage": True})
        elif stage is None and route not in available:
            if route == client:
                for candidate, current in generations:
                    if current is None:
                        break
                    if (current.get("state") == "owned" and current.get("archived_at") is None
                            and current.get("owner_id") == owner and current.get("owner_route") == peer
                            and isinstance(current.get("lease_until"), (int, float))
                            and current["lease_until"] > now):
                        try:
                            router.complete(item_id, candidate, owner_id=owner,
                                            expected_revision=current["revision"],
                                            keep_queued=peer in job_routes)
                        except RoutingError as exc:
                            if str(exc) == "stage_has_queued_job":
                                continue
                            if str(exc) != "revision_conflict":
                                raise AutoDecisionError("stage_unreadable", detail_code="other") from None
                            try:
                                latest_stage = router.get(item_id, candidate)
                                if (latest_stage.get("state") == "owned"
                                        and latest_stage.get("archived_at") is None
                                        and latest_stage.get("owner_id") == owner
                                        and latest_stage.get("owner_route") == peer
                                        and isinstance(latest_stage.get("lease_until"), (int, float))
                                        and latest_stage["lease_until"] > now):
                                    router.complete(item_id, candidate, owner_id=owner,
                                                    expected_revision=latest_stage["revision"],
                                                    keep_queued=peer in job_routes)
                            except RoutingError as exc:
                                if str(exc) != "stage_has_queued_job":
                                    raise AutoDecisionError("stage_unreadable", detail_code="other") from None
            raise refused(route, capacity_report)
    own_row = capacity_report.get("capacity", {}).get(client, {})
    if (stage is None and route == peer and gate._returned_job_worktree(repo_root)
            and own_row.get("status") == "unavailable"
            and own_row.get("source") == capacity_feed.FEED_SOURCE
            and own_row.get("observed_at", float("inf")) <= now + 1
            and not any(current and current.get("archived_at") is None
                        and current.get("state") == "owned"
                        and current.get("owner_id") == owner
                        and current.get("owner_route") == peer
                        and isinstance(current.get("lease_until"), (int, float))
                        and current["lease_until"] > now for _, current in generations)):
        raise refused(client, capacity_report)
    if stage is None:
        # This must precede stage_name, which may complete a superseded stage.
        latest = router.report()
        if route not in fresh_routes(router, latest):
            raise refused(route, latest)
        try:
            stage = stage_name(router, item_id, task_type, route=route, owner_id=owner,
                               generations=generations, lease_seconds=lease_seconds,
                               job_routes=job_routes)
        except _HandoffResumed:
            return ensure_decision(
                client=client, repo=repo, state_root=state_root, capacity_db=capacity_db,
                task_type=task_type, is_review=is_review, author_route=author_route,
                lease_seconds=lease_seconds, ttl_seconds=ttl_seconds, clock=clock, load=load,
                local_queue_root=local_queue_root, retained_alongside=retained_alongside)

    # A stage kept for a queued job leaves this client's own stage open beside it.
    if route != client:
        _close_own_stages(router, generations, item_id, client=client, chosen=stage)
    record = _own_stage(router, item_id=item_id, stage=stage, route=route,
                        owner_id=owner, lease_seconds=lease_seconds)
    if record.get("state") != "owned":
        raise AutoDecisionError(f"stage_not_owned_after_claim:{record.get('state')}",
                                detail_code=stage_failure_detail(record))
    if record.get("owner_id") != owner:
        # A stage owned on the right route by somebody else is not this
        # decision's to speak for: a receipt naming a foreign owner points at
        # a lease this decider cannot renew, and ``stage_name`` skips such a
        # generation, so reaching here means one was claimed in between.
        raise AutoDecisionError(
            f"stage_owned_by_another_owner:{record.get('owner_id')}")
    if record.get("owner_route") != route:
        # The invariant, checked rather than assumed: a receipt must never
        # name a route the decision did not choose. ``stage_name`` picks a
        # generation this route can own, so reaching here means another
        # process took the stage in between. Fail closed; the gate denies and
        # the next call decides again.
        raise AutoDecisionError(
            f"stage_owned_by_another_route:{record.get('owner_route')}")
    if decision.code == "routed_peer_client_over_ceiling":
        try:
            record = router.mark_handoff(item_id, stage, owner_id=owner, route=route,
                                         expected_assignment=record["assignment"])
        except RoutingError as exc:
            raise AutoDecisionError(f"stage_claim_failed:{exc}") from None
    reason = decision.reason[:gate.MAX_REASON]
    alongside = retained_alongside and decision.route == autoroute.RETAIN
    try:
        receipt = gate.record_decision(
            state_root, caller=client, stage_record=record, repo=repo_root,
            reason=reason, ttl_seconds=int(ttl_seconds), clock=clock,
            code=decision.code, considered=dict(decision.considered),
            automatic=True, policy_fingerprint=policy_digest,
            capacity_fingerprint=capacity_digest, retained_alongside=alongside)
    except (RoutingError, OSError, ValueError) as exc:
        raise AutoDecisionError(f"receipt_write_failed:{type(exc).__name__}") from None

    intent = None
    if alongside:
        # The shared receipt is another client's decision and the repository's
        # one intent file belongs to that bookkeeping; a retain beside it owes
        # nothing and supersedes nothing.
        pass
    elif decision.dispatches and receipt["owner_route"] != client:
        try:
            intent = _write_intent(state_root, receipt=receipt, decision=decision,
                                   clock=clock)
        except OSError as exc:
            raise AutoDecisionError(f"intent_write_failed:{type(exc).__name__}") from None
    else:
        # Nothing is owed to another route now. An intent an earlier decision
        # wrote would otherwise sit in the audit's "routed but never
        # dispatched" column forever, describing a routing the policy has
        # since reversed.
        try:
            retire_superseded_intent(
                state_root, repo_root, clock=clock,
                reason=f"decision is now {decision.code}")
        except OSError:
            # The decision and its receipt stand; a tidy-up that failed is
            # reported by the audit, not a reason to deny the call.
            pass
    return Outcome(decision=decision, receipt=receipt, intent=intent)
