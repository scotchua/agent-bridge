"""Opt-in execution boundary. No hooks, receipt binding, or concrete executors."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
from types import SimpleNamespace
from typing import Protocol
import uuid

from .approvals import ApprovalBinder
from .envelope import ActionEnvelope, _canonical, _utc_datetime
from .errors import ActionGateError, PolicyDirtyError
from .evaluator import EvaluationRequest, evaluate_mode_b
from .grant_store import GrantAssociations
from .grants import Grant
from .policy_digest import effective_policy_digest
from .store import StagedActionStore, _now


class ArtifactSource(Protocol):
    def read(self, name: str) -> bytes: ...


class Executor(Protocol):
    def execute(self, envelope: ActionEnvelope, attempt_key: str) -> object: ...


class Reconciler(Protocol):
    def read_back(self, envelope: ActionEnvelope,
                  attempt_key: str) -> tuple[str, object]: ...


@dataclass(frozen=True)
class Outcome:
    outcome: str
    reason: str


@dataclass(frozen=True)
class Authorization:
    attempt_id: str
    attempt_key: str
    mode: str
    approval_receipt_id: str | None
    grant_digest: str | None
    evidence_json: str | None
    cap_count_after: int | None


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS attempt_authorizations (
        attempt_id TEXT PRIMARY KEY, mode TEXT CHECK (mode IN ('A','B')),
        approval_receipt_id TEXT, grant_digest TEXT, evidence_json TEXT,
        cap_count_after INTEGER)""",
    """CREATE TABLE IF NOT EXISTS frozen_targets (
        target TEXT PRIMARY KEY, attempt_id TEXT, frozen_at TEXT, note TEXT)""",
    """CREATE TABLE IF NOT EXISTS incidents (
        id TEXT PRIMARY KEY, attempt_id TEXT, envelope_digest TEXT,
        code TEXT, created_at TEXT, detail TEXT)""",
)


def _refuse(code: str) -> None:
    raise ActionGateError(code)


class ActionGate:
    def __init__(self, db_path: str | os.PathLike[str],
                 policy_dir: str | os.PathLike[str], reserved_patterns=()):
        self._store = StagedActionStore(db_path)
        # Schema initialization only; this boundary never binds receipts.
        ApprovalBinder(db_path)
        GrantAssociations(db_path)
        self.policy_dir = policy_dir
        self.reserved_patterns = tuple(reserved_patterns)
        with self._write() as connection:
            for statement in SCHEMA:
                connection.execute(statement)

    @contextmanager
    def _write(self):
        try:
            with self._store._write() as connection:
                yield connection
        except sqlite3.Error as exc:
            raise ActionGateError("storage_error") from exc

    @staticmethod
    def _approval(connection, receipt_id, digest, use_id):
        row = connection.execute(
            "SELECT * FROM approvals WHERE receipt_id=?", (receipt_id,)).fetchone()
        if row is None:
            _refuse("approval_unavailable")
        if row["bound_kind"] == "envelope":
            if row["bound_digest"] != digest or row["consumed_attempt_id"] is not None:
                _refuse("approval_unavailable")
            connection.execute(
                "UPDATE approvals SET consumed_attempt_id=? WHERE receipt_id=?",
                (use_id, receipt_id))
        else:
            batch = connection.execute(
                "SELECT members_json FROM approval_batches WHERE batch_digest=?",
                (row["bound_digest"],)).fetchone()
            if (batch is None or digest not in json.loads(batch[0])["members"]
                    or connection.execute(
                        "SELECT 1 FROM approval_uses WHERE receipt_id=? AND envelope_digest=?",
                        (receipt_id, digest)).fetchone()):
                _refuse("approval_unavailable")
            connection.execute("INSERT INTO approval_uses VALUES (?, ?, ?)",
                               (receipt_id, digest, use_id))

    @staticmethod
    def _invalidate_approvals(connection, digest):
        # Burn every bound use for this envelope, even if no receipt was supplied.
        # Batch siblings retain their independent step 2 uses.
        for row in connection.execute("SELECT * FROM approvals").fetchall():
            if row["bound_kind"] == "envelope":
                if row["bound_digest"] == digest:
                    connection.execute(
                        "UPDATE approvals SET consumed_attempt_id=COALESCE("
                        "consumed_attempt_id, ?) WHERE receipt_id=?",
                        ("void:" + digest, row["receipt_id"]))
            else:
                batch = connection.execute(
                    "SELECT members_json FROM approval_batches WHERE batch_digest=?",
                    (row["bound_digest"],)).fetchone()
                if batch and digest in json.loads(batch[0])["members"]:
                    connection.execute(
                        "INSERT OR IGNORE INTO approval_uses VALUES (?, ?, ?)",
                        (row["receipt_id"], digest, "void:" + digest))

    def authorize_and_record(self, digest, mode, current_generation, attempt_key,
                             artifacts: ArtifactSource, now: datetime,
                             receipt_id=None, mode_b_request=None, grants=(),
                             spend_reservation=None):
        if mode not in ("A", "B"):
            _refuse("invalid_mode")
        if not isinstance(attempt_key, str) or not attempt_key:
            _refuse("invalid_attempt_key")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            _refuse("invalid_now")
        with self._write() as connection:
            row = connection.execute(
                "SELECT * FROM staged_actions WHERE envelope_digest=?", (digest,)).fetchone()
            if row is None:
                _refuse("action_not_found")
            try:
                envelope = ActionEnvelope(**json.loads(row["envelope_json"]))
                valid_digest = envelope.digest() == digest
            except (ValueError, TypeError, KeyError):
                valid_digest = False
            if not valid_digest:
                _refuse("envelope_digest_mismatch")
            if row["state"] != "STAGED":
                _refuse("invalid_state")
            if _utc_datetime(envelope.expires_at) <= now:
                _refuse("expired_envelope")
            if type(current_generation) is not int or envelope.lease_generation != current_generation:
                _refuse("stale_generation")
            if connection.execute("SELECT 1 FROM frozen_targets WHERE target=?",
                                  (envelope.target,)).fetchone():
                _refuse("target_frozen")
            if connection.execute(
                    "SELECT 1 FROM attempts WHERE envelope_digest=? OR attempt_key=?",
                    (digest, attempt_key)).fetchone():
                _refuse("attempt_exists")
            changed = []
            try:
                if effective_policy_digest(self.policy_dir) != envelope.effective_policy_digest:
                    changed.append("effective_policy_digest")
            except PolicyDirtyError:
                changed.append("effective_policy_digest")
            for field in ("inputs", "artifacts"):
                for name, expected in getattr(envelope, field).items():
                    try:
                        actual = hashlib.sha256(artifacts.read(name)).hexdigest()
                    except Exception:
                        actual = None
                    if actual != expected:
                        changed.append(field)
            if changed:
                connection.execute(
                    "UPDATE staged_actions SET state='VOID', note=? WHERE envelope_digest=?",
                    (",".join(sorted(set(changed))), digest))
                if mode == "A":
                    self._invalidate_approvals(connection, digest)
                return Outcome("RESTAGE", "digest_mismatch")
            # Reserve in the authorization transaction. A later refusal rolls it back.
            if spend_reservation is not None:
                ledger, amount, seconds, ceilings = spend_reservation
                if not ledger.reserve(attempt_key, envelope.job_id, amount, seconds,
                                      ceilings, now, connection):
                    return Outcome("WAITING", "spend_ceiling")
            attempt_id = uuid.uuid4().hex
            grant_digest = evidence_json = cap_count_after = None
            if mode == "A":
                self._approval(connection, receipt_id, digest, attempt_id)
            else:
                if not isinstance(mode_b_request, EvaluationRequest):
                    _refuse("invalid_mode_b_request")
                # Reuse the step 3 snapshot implementation on this exact connection.
                # Its close() releases only the borrowed view, never our transaction.
                associations = object.__new__(GrantAssociations)
                view = SimpleNamespace(execute=connection.execute, close=lambda: None)
                associations._store = SimpleNamespace(_connect=lambda: view)
                snapshots = associations.snapshot(g for g in grants if isinstance(g, Grant))
                counts = dict(connection.execute(
                    "SELECT grant_digest, COUNT(*) FROM attempt_authorizations "
                    "WHERE grant_digest IS NOT NULL GROUP BY grant_digest").fetchall())
                if any("leak_scan_clean" in item.grant.requires for item in snapshots):
                    from .leakscan import scan
                    mode_b_request = replace(mode_b_request, leak_scan=scan(
                        envelope, artifacts, self.policy_dir))
                decision = evaluate_mode_b(
                    envelope, replace(mode_b_request, attempts_used=counts),
                    snapshots, now, self.reserved_patterns)
                if decision.outcome != "AUTHORIZE":
                    if spend_reservation is not None:
                        connection.execute("DELETE FROM spend WHERE attempt_key=? AND charged IS NULL",
                                           (attempt_key,))
                    return Outcome(decision.outcome, decision.reason)
                grant_digest = decision.grant_digest
                evidence_json = _canonical(dict(decision.evidence_digests))
                cap_count_after = counts.get(grant_digest, 0) + 1
            connection.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, 'INTENT', ?, ?, NULL)",
                (attempt_id, digest, attempt_key, mode, current_generation, now.isoformat()))
            authorization = Authorization(attempt_id, attempt_key, mode,
                                          receipt_id if mode == "A" else None,
                                          grant_digest, evidence_json, cap_count_after)
            connection.execute("INSERT INTO attempt_authorizations VALUES (?, ?, ?, ?, ?, ?)",
                               (attempt_id, mode, authorization.approval_receipt_id,
                                grant_digest, evidence_json, cap_count_after))
            return authorization

    @staticmethod
    def _attempt(connection, attempt_key, envelope):
        row = connection.execute("SELECT * FROM attempts WHERE attempt_key=?",
                                 (attempt_key,)).fetchone()
        if row is None:
            _refuse("attempt_not_found")
        if row["envelope_digest"] != envelope.digest():
            _refuse("envelope_digest_mismatch")
        return row

    def run(self, authorization: Authorization, envelope: ActionEnvelope,
            executor: Executor, reconciler: Reconciler):
        with self._write() as connection:
            row = self._attempt(connection, authorization.attempt_key, envelope)
            recorded = connection.execute(
                "SELECT * FROM attempt_authorizations WHERE attempt_id=?",
                (row["attempt_id"],)).fetchone()
            if (recorded is None or Authorization(
                    recorded["attempt_id"], row["attempt_key"], recorded["mode"],
                    recorded["approval_receipt_id"], recorded["grant_digest"],
                    recorded["evidence_json"], recorded["cap_count_after"]) != authorization):
                _refuse("invalid_authorization")
            if row["state"] != "INTENT" or row["result_json"] is not None:
                _refuse("execution_already_started")
            # Durable claim: a crash here can only be resumed by reconciliation.
            connection.execute("UPDATE attempts SET result_json=? WHERE attempt_id=?",
                               (_canonical({"execution_started": True}), row["attempt_id"]))
        try:
            result = executor.execute(envelope, authorization.attempt_key)
        except Exception:
            return self.resume(authorization.attempt_key, envelope, reconciler)
        return self._finish(authorization.attempt_key, envelope, "CONFIRMED", result)

    def resume(self, attempt_key, envelope: ActionEnvelope, reconciler: Reconciler):
        with self._write() as connection:
            row = self._attempt(connection, attempt_key, envelope)
            if row["state"] not in ("INTENT", "UNKNOWN"):
                _refuse("invalid_state")
            # Also prevents a concurrent run from executing a not-yet-started INTENT.
            connection.execute("UPDATE attempts SET result_json=? WHERE attempt_key=?",
                               (_canonical({"reconciliation_started": True}), attempt_key))
        try:
            state, result = reconciler.read_back(envelope, attempt_key)
        except Exception:
            state, result = "UNKNOWN", None
        if state != "CONFIRMED":
            state, result = "UNKNOWN", None
        return self._finish(attempt_key, envelope, state, result)

    def _finish(self, attempt_key, envelope, state, result):
        try:
            encoded = _canonical(result)
        except (TypeError, ValueError):
            state, encoded = "UNKNOWN", "null"
        with self._write() as connection:
            row = self._attempt(connection, attempt_key, envelope)
            if row["state"] == "CONFIRMED":
                return Outcome("CONFIRMED", "execution_confirmed")
            connection.execute("UPDATE attempts SET state=?, result_json=? WHERE attempt_key=?",
                               (state, encoded, attempt_key))
            if state == "CONFIRMED":
                connection.execute(
                    "UPDATE staged_actions SET state='CONSUMED' WHERE envelope_digest=?",
                    (envelope.digest(),))
                connection.execute("DELETE FROM frozen_targets WHERE target=? AND attempt_id=?",
                                   (envelope.target, row["attempt_id"]))
            else:
                connection.execute("INSERT OR IGNORE INTO frozen_targets VALUES (?, ?, ?, ?)",
                                   (envelope.target, row["attempt_id"], _now(), "execution_unknown"))
                connection.execute("INSERT INTO incidents VALUES (?, ?, ?, ?, ?, ?)",
                                   (uuid.uuid4().hex, row["attempt_id"], envelope.digest(),
                                    "execution_unknown", _now(), "read_back_unknown"))
        return Outcome(state, "execution_confirmed" if state == "CONFIRMED" else "execution_unknown")


def git_cas_update_ref(repo, ref, expected_old, new):
    """Atomically compare and swap a Git ref; never force past a moved ref."""
    if any(not isinstance(value, str) or not value or value.startswith("-")
           for value in (ref, expected_old, new)):
        _refuse("git_cas_refused")
    try:
        result = subprocess.run(["git", "-C", os.fspath(repo), "update-ref",
                                 ref, new, expected_old], capture_output=True,
                                timeout=30, shell=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ActionGateError("git_cas_refused") from exc
    if result.returncode:
        _refuse("git_cas_refused")
