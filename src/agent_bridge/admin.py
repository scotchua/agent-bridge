"""Operator CLI: status, retention cleanup, and a ledger digest.

Retention is explicit and opt-in.  Nothing is deleted unless `cleanup` is run,
and `cleanup` without --apply only reports what it would remove.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import claude_token, drift, operator_settings, registry, store
from .broker import error_response
from .capacity_router import RoutingError, StageRouter
from .config import Config, load as load_config
from .errors import BrokerError
from .orchestration import autoroute, config as orchestration_config
from .orchestration.task_closure import task_record_state


def _inside(root: str, candidate: str) -> bool:
    """True only if candidate resolves to something strictly under root.

    Guards the one destructive command in this project. A workspace path is
    read back from a conversation JSON file, which is mutable state rather than
    trusted input, so a corrupted or tampered record must not be able to steer
    a recursive delete outside the bridge's own state tree.
    """
    root_real = os.path.realpath(root)
    target_real = os.path.realpath(candidate)
    if target_real == root_real:
        return False
    return target_real.startswith(root_real + os.sep)


def _has_symlink_component(root: str, target: str) -> bool:
    """True if any component of target below root is a symlink right now.

    Walks upward comparing realpath at each step rather than testing a string
    prefix. A prefix test is wrong here because the root and the target can be
    spelled differently for the same directory: on macOS /var is a symlink to
    /private/var, so a realpath'd root never prefixes a /var-spelled target and
    the walk silently inspected nothing.

    The target itself is never realpath'd. Resolving it would follow the exact
    symlink this function exists to detect.
    """
    root_real = os.path.realpath(root)
    cursor = os.path.abspath(target)
    guard = 0
    while guard < 256:
        guard += 1
        try:
            if os.path.islink(cursor):
                return True
        except OSError:
            return True
        try:
            if os.path.realpath(cursor) == root_real:
                return False
        except OSError:
            return True
        parent = os.path.dirname(cursor)
        if parent == cursor:
            # Walked past the root without ever matching it. Treat an
            # unrelatable path as suspect rather than safe.
            return True
        cursor = parent
    return True


def _age_days(path: str, fallback: str | None = None) -> float:
    """Age in days, falling back to another path when the first is missing.

    A job directory with no status.json otherwise reported an age of zero
    forever, so it looked perpetually new and retention never reached it.
    """
    for candidate in (path, fallback):
        if not candidate:
            continue
        try:
            return (dt.datetime.now().timestamp() - os.path.getmtime(candidate)) / 86400.0
        except OSError:
            continue
    return 0.0


def _hold_age_seconds(record: dict[str, Any], path: str, now: float) -> float:
    """Age of an indeterminate hold, with file age for legacy records."""
    raw = record.get("indeterminate_at")
    if raw:
        try:
            stamp = dt.datetime.fromisoformat(str(raw))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
            return max(0.0, now - stamp.timestamp())
        except (TypeError, ValueError):
            pass
    try:
        return max(0.0, now - os.path.getmtime(path))
    except OSError:
        return 0.0


def cmd_status(cfg: Config, _: argparse.Namespace) -> int:
    jobs_root = cfg.state("jobs")
    counts: dict[str, int] = {}
    jobs = 0
    if os.path.isdir(jobs_root):
        for entry in os.scandir(jobs_root):
            if not entry.is_dir():
                continue
            jobs += 1
            status = store.read_json_or_none(os.path.join(entry.path, "status.json")) or {}
            key = str(status.get("status", "unknown"))
            counts[key] = counts.get(key, 0) + 1
    conversations_root = cfg.state("conversations")
    conversations = open_conversations = 0
    if os.path.isdir(conversations_root):
        for entry in os.scandir(conversations_root):
            if entry.name.endswith(".json"):
                conversations += 1
                record = store.read_json_or_none(entry.path) or {}
                if not record.get("closed"):
                    open_conversations += 1
    ledger_lines = 0
    if os.path.isfile(cfg.ledger_path):
        with open(cfg.ledger_path, encoding="utf-8") as handle:
            ledger_lines = sum(1 for line in handle if line.strip())
    indeterminate: list[dict[str, Any]] = []
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    if os.path.isdir(conversations_root):
        for entry in os.scandir(conversations_root):
            if entry.name.endswith(".json"):
                rec = store.read_json_or_none(entry.path) or {}
                if rec.get("indeterminate"):
                    age_seconds = _hold_age_seconds(rec, entry.path, now)
                    indeterminate.append({
                        "conversation_id": str(rec.get("conversation_id")),
                        "indeterminate_at": rec.get("indeterminate_at"),
                        "age_seconds": round(age_seconds, 1),
                        "age_days": round(age_seconds / 86400.0, 1),
                    })
    contamination = store.read_json_or_none(cfg.state("last-contamination.json"))
    if contamination:
        print("WARNING: a consultation was refused because instruction files "
              "were found near the isolated workspace.")
        print(f"  {contamination.get('reason')}")
        print(f"  directory: {contamination.get('directory')}")
        if contamination.get("files"):
            print(f"  files: {', '.join(contamination['files'])}")
        print(f"  detected: {contamination.get('detected_at')}")
        print("  Move or rename those files, then retry. This record is "
              "overwritten by the next occurrence.")
        print()

    if indeterminate:
        # Deliberately loud. A hold has no timeout by design, so a dormant one
        # would otherwise sit unnoticed until somebody happened to retry it.
        print(f"WARNING: {len(indeterminate)} conversation(s) HELD as "
              f"indeterminate and awaiting operator resolution.")
        for hold in indeterminate:
            print(f"  agent-bridge-admin resolve {hold['conversation_id']} "
                  f"(held for {hold['age_days']}d)")
        print()
    indeterminate_ids = [hold["conversation_id"] for hold in indeterminate]
    # Keep status machine-readable. The field is an attention line, and the
    # helper suppresses repeat login/token reminders for the same local day.
    attention = claude_token.attention_once_today()
    print(json.dumps({
        "state_root": cfg.state_root,
        "config": cfg.path,
        "contract_version": cfg.contract_version,
        "session_validation": "not_checked",
        "approval_granted": False,
        "contract_schema_sha256": cfg.load_schema()[1],
        "jobs_total": jobs,
        "jobs_by_status": counts,
        "jobs_active_now": registry.count_active(cfg),
        "conversations_total": conversations,
        "conversations_open": open_conversations,
        "conversations_indeterminate": len(indeterminate),
        "last_contamination": contamination,
        "indeterminate_conversation_ids": indeterminate_ids,
        "indeterminate_holds": indeterminate,
        "ledger_records": ledger_lines,
        "retention_days": cfg.raw["retention"],
        "claude_token_attention": attention,
    }, indent=2, sort_keys=True))
    return 0


def cmd_claude_token(_: Config, args: argparse.Namespace) -> int:
    if args.claude_token_command == "mark-set":
        try:
            stamp = claude_token.mark_set(args.minted_on)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Claude setup-token mint date recorded: {stamp}")
        return 0
    if args.claude_token_command == "clear-date":
        claude_token.clear_date()
        print("Claude setup-token mint date cleared.")
        return 0
    stamp = claude_token.set_on()
    remaining = claude_token.days_left()
    print(json.dumps({"source": claude_token.source(), "set_on": stamp,
                      "days_left": remaining}, sort_keys=True))
    return 0


def cmd_cleanup(cfg: Config, args: argparse.Namespace) -> int:
    """Remove job and conversation payloads past their retention window."""
    job_days = cfg.retention_days("job_retention_days")
    conv_days = cfg.retention_days("conversation_retention_days")
    removals: list[dict[str, Any]] = []

    jobs_root = cfg.state("jobs")
    if os.path.isdir(jobs_root):
        for entry in sorted(os.scandir(jobs_root), key=lambda e: e.name):
            if not entry.is_dir():
                continue
            status = store.read_json_or_none(os.path.join(entry.path, "status.json")) or {}
            if status.get("status") not in registry.TERMINAL_STATUSES:
                # A non-terminal job is collectable only once it is provably not
                # running. Skipping these outright let a job whose worker never
                # started linger forever, immune to cleanup.
                if registry._job_still_running(cfg, entry.name):
                    continue
            age = _age_days(os.path.join(entry.path, "status.json"), entry.path)
            if age >= job_days:
                removals.append({"kind": "job", "path": entry.path, "age_days": round(age, 1)})

    conversations_root = cfg.state("conversations")
    if os.path.isdir(conversations_root):
        for entry in sorted(os.scandir(conversations_root), key=lambda e: e.name):
            if not entry.name.endswith(".json"):
                continue
            age = _age_days(entry.path)
            if age >= conv_days:
                record = store.read_json_or_none(entry.path) or {}
                removals.append({"kind": "conversation", "path": entry.path,
                                 "age_days": round(age, 1)})
                workspace = record.get("workspace")
                if workspace and os.path.isdir(workspace):
                    if _inside(cfg.state_root, str(workspace)):
                        removals.append({"kind": "workspace", "path": workspace,
                                         "age_days": round(age, 1)})
                    else:
                        print(f"REFUSING to remove workspace outside the state "
                              f"root: {workspace}")

    for item in removals:
        print(("REMOVE " if args.apply else "would remove ") + f"{item['kind']}: {item['path']} "
              f"({item['age_days']}d)")
        if args.apply:
            # Belt and braces: re-check containment immediately before deleting,
            # so nothing between the scan and here can widen the blast radius.
            if not _inside(cfg.state_root, item["path"]):
                print(f"REFUSING to delete outside the state root: {item['path']}")
                continue
            # Delete the RESOLVED path, and refuse if any component is a
            # symlink at this instant. shutil.rmtree on this platform reports
            # avoids_symlink_attacks, so once it starts it walks with
            # fd-relative calls; the exposure is only the top-level resolution,
            # which is what these two checks cover. A concurrent local actor
            # with write access inside the state root could still lose us a
            # race here; that is narrowed, not eliminated.
            # Symlink detection MUST run on the unresolved path. Resolving
            # first destroys the very evidence being looked for: an in-state
            # symlink such as workspaces/trap -> jobs/valuable passes
            # containment, resolves to a legitimate path with no symlink
            # components, and the delete lands on the target instead.
            original = item["path"]
            if _has_symlink_component(cfg.state_root, original):
                print(f"REFUSING, symlink in path: {original}")
                continue
            if not _inside(cfg.state_root, original):
                print(f"REFUSING, outside the state root: {original}")
                continue
            if os.path.islink(original):
                print(f"REFUSING, path is a symlink: {original}")
                continue
            target = original
            if os.path.isdir(target):
                shutil.rmtree(target, ignore_errors=True)
            elif os.path.isfile(target):
                try:
                    os.unlink(target)
                except OSError:
                    pass

    print(json.dumps({
        "candidates": len(removals),
        "applied": bool(args.apply),
        "note": ("The append-only ledger is never truncated by this command; "
                 "it is the audit record."),
    }, indent=2))
    return 0


def cmd_ledger(cfg: Config, args: argparse.Namespace) -> int:
    if not os.path.isfile(cfg.ledger_path):
        print("[]")
        return 0
    rows: list[dict[str, Any]] = []
    with open(cfg.ledger_path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rows.append(json.loads(line))
    rows = rows[-args.tail :]
    if args.full:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    for row in rows:
        print(json.dumps({
            key: row.get(key) for key in (
                "job_id", "caller", "peer", "status", "error_category",
                "source_classification", "attempt_count", "finished_at")
        }, sort_keys=True))
    return 0


# The fields below exist because a reviewer saw peer_observed_model and
# peer_cost_usd go missing from otherwise-successful Claude calls, on three
# calls, with no pattern that fresh-vs-resume explained. The bridge cannot fix
# that: it is the CLI's own envelope. What it can do is record whether the CLI
# reported them, so a null is attributable, and then let normal use accumulate
# enough exchanges to say something the original n=3 could not.
#
# This command is the "then look" half. Without it the accumulation plan
# depends on somebody remembering, which is not a plan.

def _reporting_rows(cfg: Config) -> list[dict[str, Any]]:
    if not os.path.isfile(cfg.ledger_path):
        return []
    rows: list[dict[str, Any]] = []
    with open(cfg.ledger_path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    # One unreadable line must not hide every readable one.
                    continue
    return rows


def cmd_reporting(cfg: Config, args: argparse.Namespace) -> int:
    """How often a peer's CLI reports its model and cost, by version."""
    rows = _reporting_rows(cfg)
    peer = args.peer
    caller = getattr(args, "caller", None)
    of_peer = [r for r in rows if r.get("peer") == peer]
    if caller is not None:
        legacy_caller = {"claude": "codex", "codex": "claude"}.get(peer)
        of_peer = [r for r in of_peer if r.get("caller", legacy_caller) == caller]
    # Three distinct populations, and conflating them is the easy mistake:
    # records written before the instrumentation existed have no key at all,
    # records from a backend that does not report these carry an explicit
    # null, and only the rest can answer the question.
    pre = [r for r in of_peer if "peer_model_reported" not in r]
    unsupported = [r for r in of_peer
                   if "peer_model_reported" in r and r["peer_model_reported"] is None]
    sample = [r for r in of_peer if isinstance(r.get("peer_model_reported"), bool)]

    print(f"ledger records            {len(rows)}")
    print(f"  peer={peer}             {len(of_peer)}")
    if caller is not None:
        print(f"  caller={caller}")
    print(f"  before instrumentation  {len(pre)}   (cannot contribute)")
    if unsupported:
        print(f"  backend reports neither {len(unsupported)}")
    print(f"  usable sample           {len(sample)}")
    if not sample:
        print(f"\nNothing to report yet. Every {peer} exchange from here on counts.")
        return 0

    def rate(subset: list[dict[str, Any]], key: str) -> str:
        if not subset:
            return "-"
        absent = sum(1 for r in subset if r.get(key) is False)
        return f"{absent}/{len(subset)}"

    print("\nabsent = the CLI did not report it. Not a bridge failure.")
    print(f"\n{'version':<28} {'resume':<7} {'n':>4} {'model absent':>13} {'cost absent':>12}")
    groups: dict[tuple[str, bool], list[dict[str, Any]]] = {}
    for row in sample:
        key = (str(row.get("peer_observed_version")), bool(row.get("resume")))
        groups.setdefault(key, []).append(row)
    for (version, resumed), subset in sorted(groups.items()):
        print(f"{version:<28} {str(resumed):<7} {len(subset):>4} "
              f"{rate(subset, 'peer_model_reported'):>13} "
              f"{rate(subset, 'peer_cost_reported'):>12}")

    model_absent = sum(1 for r in sample if r.get("peer_model_reported") is False)
    cost_absent = sum(1 for r in sample if r.get("peer_cost_reported") is False)
    print(f"\n{'total':<28} {'':<7} {len(sample):>4} "
          f"{f'{model_absent}/{len(sample)}':>13} {f'{cost_absent}/{len(sample)}':>12}")

    # A rate computed from a handful of calls is a number, not a finding, and
    # printing it without saying so is how n=3 becomes a characterisation.
    if len(sample) < args.min_sample:
        print(f"\nSample is {len(sample)}, below --min-sample {args.min_sample}. "
              "Report the counts, not a rate.")
    elif model_absent or cost_absent:
        print(f"\n{model_absent + cost_absent} absence(s) across {len(sample)} "
              "exchanges. This is the CLI's behaviour, not the bridge's, so the "
              "next step is an upstream report carrying the table above, broken "
              "down by version.")
    else:
        print(f"\nNo absences in {len(sample)} exchanges at or above the "
              "threshold. Nothing to report upstream from this machine.")
    return 0


def cmd_local_first(cfg: Config, args: argparse.Namespace) -> int:
    """Consultation accountability (design section 2.8, optional Phase 4).

    Counts, by peer, how a large consultation prompt carried a local_first
    declaration when the operator configured it as required. This is
    accountability, not enforcement: the assistant can type
    needs_judgment for any reason at all, and this report cannot tell a
    considered bypass from an impatient one. What it does is turn a leak
    that left no record into one that does.
    """
    rows = _reporting_rows(cfg)
    caller = getattr(args, "caller", None) or {"claude": "codex", "codex": "claude"}[args.peer]
    of_peer = [r for r in rows if r.get("peer") == args.peer
               and r.get("caller", {"claude": "codex", "codex": "claude"}.get(args.peer)) == caller]
    pre = [r for r in of_peer if "local_first" not in r]
    not_required = [r for r in of_peer if "local_first" in r and r.get("local_first") is None]
    declared = [r for r in of_peer if "local_first" in r and r.get("local_first") is not None]

    print(f"ledger records                 {len(rows)}")
    print(f"  peer={args.peer}                    {len(of_peer)}")
    print(f"  caller={caller}")
    print(f"  before this phase existed    {len(pre)}   (no local_first key at all)")
    print(f"  not required for the call    {len(not_required)}")
    print(f"  carried a declaration        {len(declared)}")
    if not declared:
        print("\nNothing declared yet in this window: either local-first "
              "accountability is not configured, or no prompt to this peer "
              "has reached the size threshold.")
        return 0

    by_reason: dict[str, int] = {}
    malformed = 0
    for row in declared:
        field = row.get("local_first")
        if isinstance(field, dict) and isinstance(field.get("digest_receipt_id"), str):
            key = "digest_receipt_id"
        elif isinstance(field, dict) and isinstance(field.get("bypass"), str):
            key = field["bypass"]
        else:
            malformed += 1
            continue
        by_reason[key] = by_reason.get(key, 0) + 1

    print(f"\n{'reason':<20} {'n':>6}")
    for reason, count in sorted(by_reason.items()):
        print(f"{reason:<20} {count:>6}")
    if malformed:
        print(f"{'malformed':<20} {malformed:>6}   (recorded but not one of the "
              "closed shapes; worth investigating, not counted above)")
    return 0


def cmd_resolve(cfg: Config, args: argparse.Namespace) -> int:
    """Clear an indeterminate conversation after checking the peer side."""
    record = store.read_json_or_none(cfg.conversation_path(args.conversation_id))
    if not record:
        print(f"no such conversation: {args.conversation_id}")
        return 1
    if not record.get("indeterminate"):
        print("conversation is not marked indeterminate; nothing to do")
        return 0
    print(json.dumps({k: record.get(k) for k in (
        "conversation_id", "peer", "turns", "peer_session_id",
        "indeterminate_reason", "indeterminate_job_id", "indeterminate_at",
        "indeterminate_reaped")}, indent=2, sort_keys=True))
    # Fail closed against the ATTEMPT baseline, not against the reap report.
    # If reaping or its write failed, indeterminate_reaped can be absent or
    # short, and treating that as "nothing to worry about" would let resolve
    # wave through an unknown cleanup state.
    attempts_seen = record.get("indeterminate_attempts") or []
    reaped = record.get("indeterminate_reaped")
    unresolved = []
    if reaped is None:
        unresolved = [{"attempt": a.get("attempt"), "pgid": a.get("pgid"),
                       "identity": "no reaping outcome was ever recorded"}
                      for a in attempts_seen] or [
            {"attempt": "unknown", "pgid": None,
             "identity": "no reaping outcome was ever recorded"}]
    else:
        accounted = {str(r.get("attempt")) for r in reaped}
        unresolved = [r for r in reaped if r.get("manual_cleanup_may_be_needed")]
        for item in attempts_seen:
            if str(item.get("attempt")) not in accounted:
                unresolved.append({
                    "attempt": item.get("attempt"), "pgid": item.get("pgid"),
                    "identity": "attempt has no recorded reaping outcome"})
    if unresolved:
        print("\nWARNING: a peer process group could not be verified and was "
              "therefore NOT terminated. It may still be running and still "
              "driving this peer session:")
        for item in unresolved:
            print(f"  attempt {item.get('attempt')} pgid {item.get('pgid')}: "
                  f"{item.get('identity')}")
        print("Check and clean that up before resolving. Resolving while it is "
              "alive deliberately permits two drivers on one session.")
    if not args.apply:
        print("\nDry run. Check whether the peer completed that turn, then "
              "re-run with --apply to allow this conversation to continue.")
        return 0
    if unresolved and not args.acknowledge_live_process:
        print("\nREFUSING: an unverifiable peer process may still be alive. "
              "Re-run with --acknowledge-live-process once you have confirmed "
              "it is gone.")
        return 2
    registry.resolve_indeterminate(cfg, args.conversation_id)
    store.append_ledger(cfg.ledger_path, {
        "record_type": "conversation_resolved",
        "conversation_id": args.conversation_id,
        "resolved_at": store.utc_now(),
    })
    print("resolved; the conversation may continue")
    return 0


def cmd_indeterminate(cfg: Config, _: argparse.Namespace) -> int:
    """List conversations held as indeterminate."""
    root = cfg.state("conversations")
    held = []
    if os.path.isdir(root):
        for entry in sorted(os.scandir(root), key=lambda e: e.name):
            if not entry.name.endswith(".json"):
                continue
            record = store.read_json_or_none(entry.path) or {}
            if record.get("indeterminate"):
                held.append({k: record.get(k) for k in (
                    "conversation_id", "peer", "turns",
                    "indeterminate_reason", "indeterminate_at")})
    print(json.dumps(held, indent=2, sort_keys=True))
    return 0


def _archive_router(*, read_only: bool = False) -> StageRouter:
    """Open the configured orchestration ledger, not a guessed state path."""
    path = drift.discover_config()
    if path is None:
        raise RoutingError("orchestration_config_not_found")
    return StageRouter(orchestration_config.load(path).capacity_db, read_only=read_only)


def cmd_project_access(args: argparse.Namespace) -> int:
    path = drift.discover_config(args.config)
    if path is None:
        print(json.dumps({"error": "orchestration_config_not_found"}))
        return 2
    try:
        config = orchestration_config.load(path)
        policy = autoroute.load_policy(str(config.state_root))
        access = policy.for_explicit_repo(os.path.expanduser(args.path))
    except (OSError, ValueError, RuntimeError):
        print(json.dumps({"error": "project_access_policy_unreadable"}))
        return 2
    print(json.dumps({"classification": access.entry.classification,
                      "allowed_routes": access.entry.allowed_routes,
                      "rule": access.rule}))
    return 0


def cmd_stage_reconcile(_: Config, args: argparse.Namespace) -> int:
    """List expired owners or plan one explicitly checked release."""
    selectors = (args.item, args.stage, args.expected_revision, args.owner_inactive, args.evidence)
    selected = args.apply or any(value is not None and value is not False for value in selectors)
    try:
        if selected and (args.item is None or args.stage is None
                         or args.expected_revision is None or not args.owner_inactive
                         or args.evidence is None):
            raise RoutingError("selector_incomplete")
        if selected and not args.evidence.strip():
            raise RoutingError("liveness_evidence_required")
        router = _archive_router(read_only=True)
        if not selected:
            result = router.reconciliation_stages()
        else:
            row = router.get(args.item, args.stage)
            if row["archived_at"] is not None:
                raise RoutingError("stage_archived")
            if row["revision"] != args.expected_revision:
                raise RoutingError("revision_conflict")
            if row["state"] != "reconcile_required":
                raise RoutingError("reconciliation_not_required")
            if args.apply:
                row = _archive_router().reconcile_release(
                    args.item, args.stage, actor="operator",
                    expected_revision=args.expected_revision, owner_checked_inactive=True,
                    liveness_evidence=args.evidence)
            result = {key: row[key] for key in (
                "item_id", "stage", "revision", "owner_id", "owner_route",
                "lease_until", "updated_at", "state")}
            result["seconds_since_expiry"] = (max(0.0, router.clock() - row["lease_until"])
                                               if row["lease_until"] is not None else None)
            result["applied"] = bool(args.apply)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_archive(_: Config, args: argparse.Namespace) -> int:
    """Archive explicitly named stages or stages for closed task records."""
    try:
        router = _archive_router()
    except (OSError, ValueError, RoutingError) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 2

    item_ids = list(args.item or [])
    skipped_not_closed: list[str] = []
    skipped_without_record: list[str] = []
    if args.closed_tasks:
        for item_id in router.live_item_ids():
            state = task_record_state(args.closed_tasks, item_id)
            if state == "closed":
                item_ids.append(item_id)
            elif state == "no_record":
                skipped_without_record.append(item_id)
            else:
                skipped_not_closed.append(item_id)

    plans: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for item_id in item_ids:
        try:
            plans[item_id] = router.archive(
                item_id, args.stage, actor="operator", reason=args.reason,
                apply=bool(args.apply))
        except RoutingError as exc:
            errors[item_id] = str(exc)
    result = {
        "applied": bool(args.apply), "items": plans, "errors": errors,
        "skipped_not_closed": skipped_not_closed,
        "skipped_without_record": skipped_without_record,
        "skipped": {"not_closed": len(skipped_not_closed),
                    "without_record": len(skipped_without_record)},
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 2 if errors else 0


def _legacy_values(raw: Any) -> tuple[frozenset[str], str | None]:
    """A legacy ``client_derived_routes`` value as a set, or empty plus a note."""
    if raw is None:
        return frozenset(), None
    routes = operator_settings.parse_routes(raw)
    if routes is None:
        return frozenset(), "malformed, counted as empty"
    return routes, None


def _read_raw(path: str) -> tuple[dict | None, str | None]:
    """(document, failure). Both None means the file is absent.

    Only ENOENT counts as absent. A file that is present but unreadable, not
    JSON or not an object comes back with a failure note, never as absent.
    """
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8-sig")
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeDecodeError):
        return None, "unreadable, counted as empty"
    try:
        document = json.loads(text)
    except ValueError:
        return None, "bad JSON, counted as empty"
    if not isinstance(document, dict):
        return None, "not an object, counted as empty"
    return document, None


def legacy_sources(cfg: Config) -> dict[str, dict[str, Any]]:
    """The legacy values now in force, one entry per file that is present.

    A file that is absent holds no opinion and is left out of the
    intersection. A present file that cannot be read or parsed, or that has no
    key or a malformed key, counts as empty, so it can only narrow the result.
    An orchestration config that cannot say where its routing policy lives
    marks the entry ``blocks``: the policy might exist and disagree, so
    migration must not guess.
    """
    sources: dict[str, dict[str, Any]] = {}
    routes, note = _legacy_values(cfg.raw.get("client_derived_routes"))
    sources["broker_config"] = {"path": cfg.path, "routes": routes, "note": note}
    orchestration_path = drift.discover_config()
    if not orchestration_path:
        return sources
    orchestration_raw, failure = _read_raw(orchestration_path)
    if orchestration_raw is None:
        if failure is not None:
            sources["orchestration_config"] = {
                "path": orchestration_path, "routes": frozenset(), "note": failure,
                "blocks": "orchestration_config_unreadable"}
        return sources
    routes, note = _legacy_values(orchestration_raw.get("client_derived_routes"))
    sources["orchestration_config"] = {"path": orchestration_path, "routes": routes, "note": note}
    state_root = orchestration_raw.get("state_root")
    if not (isinstance(state_root, str) and os.path.isabs(state_root)):
        sources["orchestration_config"]["blocks"] = "routing_policy_location_unknown"
        return sources
    policy_file = autoroute.policy_path(state_root)
    policy_raw, failure = _read_raw(policy_file)
    if policy_raw is not None:
        routes, note = _legacy_values(policy_raw.get("client_derived_routes"))
        sources["routing_policy"] = {"path": policy_file, "routes": routes, "note": note}
    elif failure is not None:
        sources["routing_policy"] = {"path": policy_file, "routes": frozenset(), "note": failure}
    return sources


def plan_migration(sources: dict[str, dict[str, Any]], home: str | None = None,
                   environ: dict[str, str] | None = None) -> dict[str, Any]:
    """What migrate would write, and whether it may. Reads only."""
    current = operator_settings.resolve(home, environ)
    intersection = (frozenset.intersection(*(entry["routes"] for entry in sources.values()))
                    if sources else frozenset())
    preserved = operator_settings.existing_allow_client_derived(home, environ)
    plan: dict[str, Any] = {
        "path": current.path,
        "legacy": {name: {"path": entry["path"], "routes": sorted(entry["routes"]),
                          **({"note": entry["note"]} if entry["note"] else {})}
                   for name, entry in sources.items()},
        "routes": sorted(intersection),
        "preserved_allow_client_derived": preserved,
        "current": {"source": current.source, "reason": current.reason,
                    "routes": sorted(current.routes)},
    }
    # Migration creates the file, or upgrades the runner's own file (no
    # routes key, nothing but allow_client_derived and version) in place,
    # keeping its allow_client_derived value. One that already decides, or
    # is present but untrusted, malformed or holding other keys, is the
    # operator's to fix by hand.
    blockers = [entry["blocks"] for entry in sources.values() if entry.get("blocks")]
    expected = None
    if current.reason == operator_settings.REASON_NO_ROUTES_KEY:
        expected = operator_settings.read_text(home, environ)
    if current.source == operator_settings.SOURCE_OPERATOR:
        plan["writable"] = False
        plan["blocked_by"] = ("already_migrated" if not current.fail_closed
                              else f"existing_file_{current.reason}")
    elif (current.reason != operator_settings.REASON_ABSENT
          and not operator_settings.upgradable(expected)):
        plan["writable"] = False
        plan["blocked_by"] = "existing_file_needs_manual_merge"
    elif blockers:
        plan["writable"] = False
        plan["blocked_by"] = blockers[0]
    else:
        plan["writable"] = True
    plan["action"] = "upgrade" if expected is not None and plan["writable"] else "create"
    # The exact text the plan was made from; not printed.
    plan["_expected"] = expected
    return plan


def cmd_operator_settings(cfg: Config, args: argparse.Namespace,
                          home: str | None = None,
                          environ: dict[str, str] | None = None) -> int:
    """Exit 2 whenever the plan is blocked, dry run included."""
    plan = plan_migration(legacy_sources(cfg), home, environ)
    expected = plan.pop("_expected")
    plan["mode"] = "write" if args.write else "dry-run"
    plan["written"] = False
    if args.write and plan["writable"]:
        # Created without replacing: a file that appeared at any point since
        # the plan was made is someone else's, and is left exactly as it is.
        # An upgrade replaces only while the file still holds the planned text.
        try:
            if plan["action"] == "upgrade":
                operator_settings.upgrade(plan["routes"], expected, home, environ)
            else:
                operator_settings.create(plan["routes"], home, environ)
        except FileExistsError:
            plan["writable"] = False
            plan["blocked_by"] = "changed_during_migration"
        else:
            plan["written"] = True
    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0 if plan["writable"] else 2


def _review_queue(args: argparse.Namespace) -> Path | None:
    if args.queue_dir is not None:
        return args.queue_dir
    config_path = drift.discover_config(args.config)
    raw, _ = _read_raw(config_path) if config_path else (None, None)
    root = raw.get("execution_queue_root") if raw else None
    return Path(root) if isinstance(root, str) and os.path.isabs(root) else None


def cmd_approve_review(args: argparse.Namespace) -> int:
    from . import review_approval

    try:
        queue = _review_queue(args)
        if queue is None:
            raise review_approval.ApprovalError("No review queue is set up on this computer.")
        receipt = review_approval.refused_review(queue, args.job_id)
        print(review_approval.describe(receipt))
        if not sys.stdin.isatty():
            raise review_approval.ApprovalError("Run this yourself in a terminal to approve it.")
        print("\nLook at each line first. Approving sends this exact review once, within 7 days.")
        try:
            answer = input(f"Type {review_approval.PHRASE} to approve: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() != review_approval.PHRASE:
            print("Not approved. Nothing changed.")
            return 1
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        review_approval.grant(receipt, approval_ref=f"operator-terminal:{args.job_id}:{stamp}")
    except (review_approval.ApprovalError, OSError, ValueError) as exc:
        print(exc if isinstance(exc, review_approval.ApprovalError) else "The review could not be read.")
        return 2
    print("Approved once. Send the same review again, with the same brief and commits.")
    return 0


def _ask_at_terminal(question: str) -> str:
    from .one_yes import ApprovalError

    if not sys.stdin.isatty():
        raise ApprovalError("Run this yourself in a terminal to approve it.")
    try:
        return input(question).strip().lower()
    except EOFError:
        return ""


def cmd_one_yes(args: argparse.Namespace) -> int:
    """Approve one project or usage limit, or list and take back project approvals."""
    from . import one_yes

    try:
        path = drift.discover_config(args.config)
        if path is None:
            raise one_yes.ApprovalError("The bridge is not set up on this computer.")
        config = orchestration_config.load(path)
        root, database = str(config.state_root), str(config.capacity_db)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if args.command == "approvals":
            if args.forget is not None:
                done = one_yes.forget_project(root, os.path.abspath(os.path.expanduser(args.forget)))
                print("Taken back." if done else "That project has no approval to take back.")
                return 0 if done else 1
            projects = autoroute.approved_projects(root)
            words = {label: answer for answer, label in one_yes.PROJECT_ANSWERS.items()}
            for project, entry in sorted(projects.items()):
                print(f"{words[entry['classification']]}: {ascii(project)}")
            if not projects:
                print("No projects have been approved this way.")
            return 0
        if args.command == "approve-project":
            folder = os.path.abspath(os.path.expanduser(args.folder))
            request = one_yes.project_request(root, folder)
            print(f"Project: {ascii(request['project'])}\nYour yes lets Claude, Codex and Gemini work on it.")
            answer = _ask_at_terminal("Type own if it is your own work, client if it has client files: ")
            if answer in one_yes.PROJECT_ANSWERS:
                one_yes.approve_project(root, folder, answer, seen=request["seen"],
                                        approval_ref=f"operator-terminal:{stamp}")
                print("Approved. Send the work again.")
                return 0
        else:
            request = one_yes.limit_request(database, args.service, snapshot_dir=args.snapshot_dir)
            until = dt.datetime.fromtimestamp(request["until"]).strftime("%A %B %d, %H:%M")
            print(f"{one_yes.SERVICES[args.service]} has used {request['used_percent']:g}% and stopped at your "
                  f"limit.\nYour yes lets it keep going until {until}. It never buys extra usage.")
            if _ask_at_terminal("Type yes to approve: ") == "yes":
                one_yes.approve_limit(root, database, args.service, seen=request["seen"],
                                      snapshot_dir=args.snapshot_dir, approval_ref=f"operator-terminal:{stamp}")
                print("Approved. It counts from the next usage check.")
                return 0
        print("Not approved. Nothing changed.")
        return 1
    except (one_yes.ApprovalError, OSError, ValueError) as exc:
        print(exc if isinstance(exc, one_yes.ApprovalError) else "The bridge's settings could not be read.")
        return 2


def cmd_review_check_replay(args: argparse.Namespace) -> int:
    from .review_replay import replay

    try:
        queue = _review_queue(args)
        if queue is None:
            print(json.dumps({"error": "queue_not_configured"}))
            return 2
        report = replay(queue)
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"error": "queue_unreadable"}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    store.set_umask()
    parser = argparse.ArgumentParser(prog="agent-bridge-admin")
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show broker state.")
    access = sub.add_parser("project-access", help="Show the routing policy entry for an explicit checkout.")
    access.add_argument("path")
    replay = sub.add_parser("review-check-replay",
                            help="Measure the identifier check on stored client-derived reviews.")
    replay.add_argument("--queue-dir", type=Path,
                        help="Execution queue folder. Defaults to the configured execution queue.")
    approve = sub.add_parser("approve-review",
                             help="Allow one review that was blocked for a possible identifier, once.")
    approve.add_argument("job_id", help="The blocked review's job id.")
    approve.add_argument("--queue-dir", type=Path,
                         help="Execution queue folder. Defaults to the configured execution queue.")
    project = sub.add_parser("approve-project", help="Allow one project the bridge has no rule for.")
    project.add_argument("folder", help="The project's folder.")
    limit = sub.add_parser("approve-limit", help="Let one service go past your usage limit until its usage resets.")
    limit.add_argument("service", choices=("claude", "codex", "gemini"))
    limit.add_argument("--snapshot-dir", help="The usage check's snapshot folder, so the yes lasts the whole week.")
    approvals = sub.add_parser("approvals", help="List the projects you approved one at a time.")
    approvals.add_argument("--forget", metavar="FOLDER", help="Take back the approval for this project.")
    token = sub.add_parser("claude-token", help="Show or maintain the non-secret Claude token date record.")
    token_sub = token.add_subparsers(dest="claude_token_command", required=True)
    token_sub.add_parser("status", help="Show credential source and token mint date.")
    mark = token_sub.add_parser("mark-set", help="Record the setup-token mint date after Keychain storage.")
    mark.add_argument("--minted-on", default=None, help="YYYY-MM-DD; defaults to today.")
    token_sub.add_parser("clear-date", help="Remove only the local mint-date record.")
    health = sub.add_parser("health", help="Check pinned CLI and local login visibility; no login changes.")
    health.add_argument("--peer", choices=("claude", "codex", "gemini"))
    health.add_argument("--json", action="store_true")
    cleanup = sub.add_parser("cleanup", help="Apply retention. Dry run unless --apply.")
    cleanup.add_argument("--apply", action="store_true", help="Actually delete.")
    ledger = sub.add_parser("ledger", help="Show recent ledger records.")
    ledger.add_argument("--tail", type=int, default=20)
    ledger.add_argument("--full", action="store_true")
    reporting = sub.add_parser(
        "reporting", help="How often a peer's CLI reported its model and cost.")
    reporting.add_argument("--peer", default="claude", choices=("claude", "codex", "gemini"))
    reporting.add_argument("--caller", default=None, choices=("claude", "codex", "gemini"))
    reporting.add_argument("--min-sample", type=int, default=30,
                           help="Below this, print counts rather than a rate.")
    local_first = sub.add_parser(
        "local-first", help="Consultation accountability: local_first declarations by peer and reason.")
    local_first.add_argument("--peer", default="claude", choices=("claude", "codex", "gemini"))
    local_first.add_argument("--caller", choices=("claude", "codex", "gemini"))
    sub.add_parser("indeterminate", help="List conversations held as indeterminate.")
    resolve = sub.add_parser("resolve", help="Clear an indeterminate conversation.")
    resolve.add_argument("conversation_id")
    resolve.add_argument("--apply", action="store_true")
    resolve.add_argument("--acknowledge-live-process", action="store_true",
                         help="Required when an unverifiable peer process may "
                              "still be alive.")
    archive = sub.add_parser("archive", help="Archive finished stage history. Dry run unless --apply.")
    archive_group = archive.add_mutually_exclusive_group(required=True)
    archive_group.add_argument("--item", action="append",
                               help="Item to archive; repeat for more items.")
    archive_group.add_argument("--closed-tasks", help="Task root whose closed records select live items.")
    archive.add_argument("--stage", help="Archive only this stage for each --item.")
    archive.add_argument("--reason", default="operator_archive", help="Reason recorded in the event ledger.")
    archive.add_argument("--apply", action="store_true", help="Actually archive the planned stages.")
    reconcile = sub.add_parser(
        "stage-reconcile", help="List expired stage owners or plan one release. Dry run unless --apply.")
    reconcile.add_argument("--item", help="Item whose stage will be released.")
    reconcile.add_argument("--stage", help="Stage to release.")
    reconcile.add_argument("--expected-revision", type=int)
    reconcile.add_argument("--owner-inactive", action="store_true",
                           help="Confirm the previous owner is no longer running.")
    reconcile.add_argument("--evidence", help="How the owner's inactivity was checked.")
    reconcile.add_argument("--apply", action="store_true", help="Actually release the planned stage.")
    settings = sub.add_parser(
        "operator-settings", help="The one file that decides client-derived cloud routes.")
    settings_sub = settings.add_subparsers(dest="settings_command", required=True)
    migrate = settings_sub.add_parser(
        "migrate", help="Fold the legacy client_derived_routes keys into the operator "
                        "settings file as their intersection. Dry run unless --write.")
    mode = migrate.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the plan only (the default).")
    mode.add_argument("--write", action="store_true", help="Write the file, mode 0600.")
    args = parser.parse_args(argv)
    if args.command == "review-check-replay":
        return cmd_review_check_replay(args)
    if args.command in ("approve-project", "approve-limit", "approvals"):
        return cmd_one_yes(args)
    if args.command == "approve-review":
        return cmd_approve_review(args)
    if args.command == "archive" and args.stage and not args.item:
        parser.error("--stage applies only to --item")
    if args.command == "project-access":
        return cmd_project_access(args)
    try:
        cfg = load_config(args.config)
        from .health import cmd_health
        return {"health": cmd_health, "status": cmd_status, "cleanup": cmd_cleanup, "ledger": cmd_ledger,
                "reporting": cmd_reporting, "local-first": cmd_local_first,
                "indeterminate": cmd_indeterminate, "resolve": cmd_resolve,
                "archive": cmd_archive, "stage-reconcile": cmd_stage_reconcile,
                "claude-token": cmd_claude_token,
                "operator-settings": cmd_operator_settings}[
            args.command](cfg, args)
    except BrokerError as exc:
        print(json.dumps(error_response(exc.category), sort_keys=True))
        return 2


if __name__ == "__main__":
    sys.exit(main())
