"""Transactional receipt binding and single-use approval records."""

from __future__ import annotations

import json
import os
import sqlite3

from .envelope import BatchEnvelope
from .errors import (
    ApprovalBindingError, ApprovalConsumptionError, BatchConflictError,
)
from .receipts import Receipt, ReceiptVerifier, is_unambiguous_yes
from .store import StagedActionStore, _now


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS approval_batches (
        batch_digest TEXT PRIMARY KEY,
        members_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS approvals (
        receipt_id TEXT PRIMARY KEY,
        bound_digest TEXT NOT NULL,
        bound_kind TEXT NOT NULL CHECK (bound_kind IN ('envelope', 'batch')),
        bound_at TEXT NOT NULL,
        consumed_attempt_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS approval_uses (
        receipt_id TEXT NOT NULL REFERENCES approvals(receipt_id),
        envelope_digest TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        PRIMARY KEY (receipt_id, envelope_digest)
    )""",
)


class ApprovalBinder:
    def __init__(self, path: str | os.PathLike[str]):
        self._store = StagedActionStore(path)
        with self._store._write() as connection:
            for statement in SCHEMA:
                connection.execute(statement)

    @staticmethod
    def _staged(connection: sqlite3.Connection, digest: str) -> bool:
        row = connection.execute(
            "SELECT state FROM staged_actions WHERE envelope_digest=?",
            (digest,)).fetchone()
        return row is not None and row["state"] == "STAGED"

    def record_batch(self, batch_envelope: BatchEnvelope) -> str:
        digest = batch_envelope.digest()
        members_json = batch_envelope.canonical_json()
        with self._store._write() as connection:
            row = connection.execute(
                "SELECT members_json FROM approval_batches WHERE batch_digest=?",
                (digest,)).fetchone()
            if row is not None and row["members_json"] != members_json:
                raise BatchConflictError("batch membership differs")
            if not all(self._staged(connection, member)
                       for member in batch_envelope.members):
                raise BatchConflictError("batch members must be STAGED")
            if row is None:
                connection.execute(
                    "INSERT INTO approval_batches VALUES (?, ?)",
                    (digest, members_json))
        return digest

    def bind(self, receipt: Receipt, verifier: ReceiptVerifier) -> None:
        if not isinstance(receipt, Receipt):
            raise ApprovalBindingError("expected a receipt")
        try:
            verified = verifier.verify_origin(receipt) is True
        except Exception as exc:
            raise ApprovalBindingError("receipt origin verification failed") from exc
        if not verified:
            raise ApprovalBindingError("receipt origin is unverified")
        if (not isinstance(receipt.receipt_id, str) or not receipt.receipt_id
                or not isinstance(receipt.named_digest, str)
                or not is_unambiguous_yes(receipt.typed_text)):
            raise ApprovalBindingError("receipt is not an unambiguous approval")
        with self._store._write() as connection:
            if connection.execute(
                    "SELECT 1 FROM approvals WHERE receipt_id=?",
                    (receipt.receipt_id,)).fetchone() is not None:
                raise ApprovalBindingError("receipt already bound")
            batch = connection.execute(
                "SELECT members_json FROM approval_batches WHERE batch_digest=?",
                (receipt.named_digest,)).fetchone()
            if batch is not None:
                members = json.loads(batch["members_json"])["members"]
                if not all(self._staged(connection, member) for member in members):
                    raise ApprovalBindingError("batch members must be STAGED")
                kind = "batch"
            elif self._staged(connection, receipt.named_digest):
                kind = "envelope"
            else:
                raise ApprovalBindingError("unknown or non-STAGED digest")
            connection.execute(
                "INSERT INTO approvals VALUES (?, ?, ?, ?, NULL)",
                (receipt.receipt_id, receipt.named_digest, kind, _now()))

    def consume(self, receipt_id: str, envelope_digest: str,
                attempt_id: str) -> None:
        if any(not isinstance(value, str) or not value
               for value in (receipt_id, envelope_digest, attempt_id)):
            raise ApprovalConsumptionError("consumption identifiers must be nonempty strings")
        with self._store._write() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE receipt_id=?", (receipt_id,)).fetchone()
            if row is None:
                raise ApprovalConsumptionError("receipt is not bound")
            if row["bound_kind"] == "envelope":
                if row["bound_digest"] != envelope_digest:
                    raise ApprovalConsumptionError("approval is bound to another envelope")
                if row["consumed_attempt_id"] is not None:
                    raise ApprovalConsumptionError("approval already consumed")
                connection.execute(
                    "UPDATE approvals SET consumed_attempt_id=? WHERE receipt_id=?",
                    (attempt_id, receipt_id))
            else:
                batch = connection.execute(
                    "SELECT members_json FROM approval_batches WHERE batch_digest=?",
                    (row["bound_digest"],)).fetchone()
                if (batch is None or envelope_digest not in
                        json.loads(batch["members_json"])["members"]):
                    raise ApprovalConsumptionError("envelope is not a bound batch member")
                if connection.execute(
                        "SELECT 1 FROM approval_uses WHERE receipt_id=? AND envelope_digest=?",
                        (receipt_id, envelope_digest)).fetchone() is not None:
                    raise ApprovalConsumptionError("approval already consumed for envelope")
                connection.execute(
                    "INSERT INTO approval_uses VALUES (?, ?, ?)",
                    (receipt_id, envelope_digest, attempt_id))
