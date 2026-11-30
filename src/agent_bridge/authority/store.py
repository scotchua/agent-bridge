"""Transactional staged-action records, without authorization decisions."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import sqlite3
from typing import Callable, Iterator
import uuid

from .envelope import ActionEnvelope, _canonical, _utc_datetime
from .errors import (
    ActionNotFoundError, AttemptExistsError, AttemptNotFoundError,
    AuthorityError, ExpiredEnvelopeError, InvalidStateError,
    StageConflictError, StaleGenerationError,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS staged_actions (
    envelope_digest TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('STAGED', 'VOID', 'CONSUMED')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    envelope_digest TEXT NOT NULL UNIQUE REFERENCES staged_actions(envelope_digest),
    attempt_key TEXT NOT NULL UNIQUE,
    mode TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('INTENT', 'CONFIRMED', 'UNKNOWN')),
    lease_generation INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    result_json TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StagedActionStore:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = os.fspath(path)
        if self.path in ("", ":memory:"):
            raise AuthorityError("store requires a persistent database path")
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "COMMIT;")
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def stage(self, envelope: ActionEnvelope,
              on_staged: Callable[[str], None]) -> str:
        digest = envelope.digest()
        with self._write() as connection:
            try:
                connection.execute(
                    "INSERT INTO staged_actions VALUES (?, ?, ?, 'STAGED', ?, ?, NULL)",
                    (digest, envelope.job_id, envelope.canonical_json(),
                     _now(), envelope.expires_at))
            except sqlite3.IntegrityError as exc:
                raise StageConflictError("envelope already staged") from exc
            on_staged(envelope.job_id)
        return digest

    def void(self, digest: str, note: str) -> None:
        with self._write() as connection:
            row = self._action(connection, digest)
            if row["state"] != "STAGED":
                raise InvalidStateError("only STAGED actions can be voided")
            connection.execute(
                "UPDATE staged_actions SET state='VOID', note=? WHERE envelope_digest=?",
                (note, digest))

    @staticmethod
    def _action(connection: sqlite3.Connection, digest: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM staged_actions WHERE envelope_digest=?", (digest,)).fetchone()
        if row is None:
            raise ActionNotFoundError("unknown envelope digest")
        return row

    def begin_attempt(self, digest: str, attempt_key: str, mode: str,
                      current_generation: int) -> str:
        if type(current_generation) is not int:
            raise StaleGenerationError("generation must be an integer")
        if not isinstance(attempt_key, str) or not attempt_key:
            raise AuthorityError("attempt_key must be a nonempty string")
        if not isinstance(mode, str) or not mode:
            raise AuthorityError("mode must be a nonempty string")
        with self._write() as connection:
            row = self._action(connection, digest)
            envelope = json.loads(row["envelope_json"])
            if current_generation != envelope["lease_generation"]:
                raise StaleGenerationError("envelope lease generation is stale")
            if row["state"] != "STAGED":
                raise InvalidStateError("action is not STAGED")
            if _utc_datetime(row["expires_at"]) <= datetime.now(timezone.utc):
                raise ExpiredEnvelopeError("envelope has expired")
            attempt_id = uuid.uuid4().hex
            try:
                connection.execute(
                    "INSERT INTO attempts VALUES (?, ?, ?, ?, 'INTENT', ?, ?, NULL)",
                    (attempt_id, digest, attempt_key, mode, current_generation, _now()))
            except sqlite3.IntegrityError as exc:
                raise AttemptExistsError("envelope or attempt_key already attempted") from exc
        return attempt_id

    def mark_attempt(self, attempt_key: str, state: str, result: object) -> None:
        if state not in ("CONFIRMED", "UNKNOWN"):
            raise InvalidStateError("attempt result must be CONFIRMED or UNKNOWN")
        result_json = _canonical(result)
        with self._write() as connection:
            row = connection.execute(
                "SELECT state FROM attempts WHERE attempt_key=?", (attempt_key,)).fetchone()
            if row is None:
                raise AttemptNotFoundError("unknown attempt_key")
            if row["state"] != "INTENT":
                raise InvalidStateError("only INTENT attempts can be marked")
            connection.execute(
                "UPDATE attempts SET state=?, result_json=? WHERE attempt_key=?",
                (state, result_json, attempt_key))
