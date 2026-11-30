"""Verified receipt associations, separate from grant payloads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import os
from typing import Iterable

from .approvals import SCHEMA as APPROVAL_SCHEMA
from .envelope import _utc_datetime
from .errors import GrantAssociationError, GrantRevocationError
from .grants import Grant
from .receipts import Receipt, ReceiptVerifier, is_unambiguous_yes
from .store import StagedActionStore, _now


@dataclass(frozen=True)
class GrantAssociation:
    """Read snapshot, not a credential or a way to persist an association."""

    grant: Grant
    issued_at: str
    revoked_at: str | None

    def is_live(self, now: datetime) -> bool:
        return self.revoked_at is None and now < _utc_datetime(self.grant.expires)


class GrantAssociations:
    def __init__(self, path: str | os.PathLike[str]):
        self._store = StagedActionStore(path)
        with self._store._write() as connection:
            for statement in APPROVAL_SCHEMA:
                connection.execute(statement)
            connection.execute("""CREATE TABLE IF NOT EXISTS grant_associations (
                grant_digest TEXT PRIMARY KEY,
                receipt_id TEXT UNIQUE NOT NULL,
                issued_at TEXT NOT NULL,
                revoked_at TEXT
            )""")

    def issue(self, grant: Grant, receipt: Receipt,
              verifier: ReceiptVerifier) -> None:
        if not isinstance(grant, Grant) or not isinstance(receipt, Receipt):
            raise GrantAssociationError("expected grant and receipt")
        try:
            verified = verifier.verify_origin(receipt) is True
        except Exception as exc:
            raise GrantAssociationError("receipt origin verification failed") from exc
        if not verified:
            raise GrantAssociationError("receipt origin is unverified")
        digest = grant.payload_digest()
        if (not isinstance(receipt.receipt_id, str) or not receipt.receipt_id
                or not is_unambiguous_yes(receipt.typed_text)
                or receipt.named_digest != digest):
            raise GrantAssociationError("receipt must approve this grant digest")
        with self._store._write() as connection:
            if connection.execute(
                    "SELECT 1 FROM grant_associations WHERE grant_digest=? OR receipt_id=?",
                    (digest, receipt.receipt_id)).fetchone() is not None:
                raise GrantAssociationError("grant or receipt already associated")
            if connection.execute(
                    "SELECT 1 FROM approvals WHERE receipt_id=?",
                    (receipt.receipt_id,)).fetchone() is not None:
                raise GrantAssociationError("receipt already used for approval")
            connection.execute(
                "INSERT INTO grant_associations VALUES (?, ?, ?, NULL)",
                (digest, receipt.receipt_id, _now()))

    def revoke(self, grant_digest: str, note: str) -> None:
        # The fixed schema records revocation time, not free-form operator text.
        if not isinstance(note, str):
            raise GrantRevocationError("expected revocation note")
        with self._store._write() as connection:
            changed = connection.execute(
                "UPDATE grant_associations SET revoked_at=? "
                "WHERE grant_digest=? AND revoked_at IS NULL",
                (_now(), grant_digest)).rowcount
            if changed != 1:
                raise GrantRevocationError("unknown or already revoked grant")

    def snapshot(self, grants: Iterable[Grant]) -> tuple[GrantAssociation, ...]:
        """Copy persisted associations for pure evaluation at a later boundary.

        Callers must refresh this snapshot before making a new decision; a
        snapshot cannot observe subsequent revocations.
        """
        connection = self._store._connect()
        try:
            rows = {row["grant_digest"]: row for row in connection.execute(
                "SELECT * FROM grant_associations").fetchall()}
        finally:
            connection.close()
        return tuple(GrantAssociation(grant, rows[digest]["issued_at"],
                                      rows[digest]["revoked_at"])
                     for grant in grants
                     if (digest := grant.payload_digest()) in rows)

    def is_live(self, grant: Grant, now: datetime) -> bool:
        return any(item.is_live(now) for item in self.snapshot((grant,)))
