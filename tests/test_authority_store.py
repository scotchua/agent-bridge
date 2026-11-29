"""Staging rollback, generation fencing and process-level single attempts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import multiprocessing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.authority.errors import (  # noqa: E402
    ActionNotFoundError, AttemptExistsError, AttemptNotFoundError,
    ExpiredEnvelopeError, InvalidStateError, StageConflictError,
    StaleGenerationError)
from agent_bridge.authority.store import StagedActionStore  # noqa: E402
from test_authority_envelope import envelope  # noqa: E402


def race_attempt(path, digest, key, ready, start, results):
    try:
        store = StagedActionStore(path)
        ready.put(key)
        if not start.wait(30):
            raise RuntimeError("race start timed out")
        store.begin_attempt(digest, key, "record", 7)
        results.put("won")
    except AttemptExistsError:
        results.put("refused")
    except BaseException as exc:
        results.put(f"error: {type(exc).__name__}: {exc}")


class StoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "actions.sqlite3"
        self.store = StagedActionStore(self.path)

    def rows(self, table):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(f"SELECT * FROM {table}").fetchall()
        finally:
            connection.close()

    def stage(self, **changes):
        action = envelope(**changes)
        return self.store.stage(action, lambda job_id: None)

    def test_stage_callback_success_and_persistence(self):
        action = envelope()
        called = []

        def callback(job_id):
            called.append(job_id)
            self.assertEqual(self.rows("staged_actions"), [])

        digest = self.store.stage(action, callback)
        self.assertEqual(called, [action.job_id])
        row, = self.rows("staged_actions")
        self.assertEqual(row["envelope_digest"], digest)
        self.assertEqual(row["envelope_json"], action.canonical_json())
        self.assertEqual(row["state"], "STAGED")
        self.assertEqual(row["expires_at"], action.expires_at)
        self.assertIsNone(row["note"])
        connection = sqlite3.connect(self.path)
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            connection.close()
        reopened = StagedActionStore(self.path)
        reopened.begin_attempt(digest, "persisted", "record", 7)

    def test_stage_callback_exception_rolls_back_and_allows_retry(self):
        called = []

        def callback(job_id):
            called.append(job_id)
            raise RuntimeError("lifecycle refused")

        with self.assertRaisesRegex(RuntimeError, "lifecycle refused"):
            self.store.stage(envelope(), callback)
        self.assertEqual(called, ["job-1"])
        self.assertEqual(self.rows("staged_actions"), [])
        self.stage()
        self.assertEqual(len(self.rows("staged_actions")), 1)

    def test_duplicate_stage_does_not_call_callback(self):
        self.stage()
        called = []
        with self.assertRaises(StageConflictError):
            self.store.stage(envelope(), called.append)
        self.assertEqual(called, [])

    def test_stale_generation_refused_without_burning_attempt(self):
        digest = self.stage()
        for generation in (6, 8, "7", True):
            with self.subTest(generation=generation):
                with self.assertRaises(StaleGenerationError):
                    self.store.begin_attempt(digest, "attempt", "record", generation)
        self.assertEqual(self.rows("attempts"), [])
        self.store.begin_attempt(digest, "attempt", "record", 7)

    def test_expired_envelope_refused(self):
        expiry = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        digest = self.stage(expires_at=expiry)
        with self.assertRaises(ExpiredEnvelopeError):
            self.store.begin_attempt(digest, "attempt", "record", 7)
        self.assertEqual(self.rows("attempts"), [])

    def test_void_refused_and_note_persisted(self):
        digest = self.stage()
        self.store.void(digest, "lifecycle changed")
        row, = self.rows("staged_actions")
        self.assertEqual((row["state"], row["note"]), ("VOID", "lifecycle changed"))
        with self.assertRaises(InvalidStateError):
            self.store.begin_attempt(digest, "attempt", "record", 7)
        with self.assertRaises(InvalidStateError):
            self.store.void(digest, "again")

    def test_consumed_refused(self):
        digest = self.stage()
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("UPDATE staged_actions SET state='CONSUMED'")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(InvalidStateError):
            self.store.begin_attempt(digest, "attempt", "record", 7)

    def test_only_one_attempt_even_after_terminal_result(self):
        for state in ("CONFIRMED", "UNKNOWN"):
            with self.subTest(state=state):
                digest = self.stage(job_id=state)
                attempt_id = self.store.begin_attempt(digest, state, "opaque-mode", 7)
                row = self.rows("attempts")[-1]
                self.assertEqual(row["attempt_id"], attempt_id)
                self.assertEqual(row["state"], "INTENT")
                self.assertEqual(row["lease_generation"], 7)
                self.assertEqual(row["mode"], "opaque-mode")
                with self.assertRaises(AttemptExistsError):
                    self.store.begin_attempt(digest, state + "-second", "record", 7)
                self.store.mark_attempt(state, state, {"outcome": state})
                with self.assertRaises(AttemptExistsError):
                    self.store.begin_attempt(digest, state + "-retry", "record", 7)

    def test_attempt_key_unique_across_envelopes(self):
        first = self.stage()
        second = self.stage(job_id="job-2")
        self.store.begin_attempt(first, "same-key", "record", 7)
        with self.assertRaises(AttemptExistsError):
            self.store.begin_attempt(second, "same-key", "record", 7)
        self.store.begin_attempt(second, "other-key", "record", 7)

    def test_mark_terminal_transitions_results_and_unknown_key(self):
        for state in ("CONFIRMED", "UNKNOWN"):
            with self.subTest(state=state):
                digest = self.stage(job_id=state)
                self.store.begin_attempt(digest, state, "record", 7)
                result = {"z": 2, "a": ["recorded"]}
                self.store.mark_attempt(state, state, result)
                row = next(row for row in self.rows("attempts") if row["attempt_key"] == state)
                self.assertEqual(row["state"], state)
                self.assertEqual(json.loads(row["result_json"]), result)
                with self.assertRaises(InvalidStateError):
                    self.store.mark_attempt(state, "UNKNOWN", None)
        with self.assertRaises(AttemptNotFoundError):
            self.store.mark_attempt("missing", "CONFIRMED", {})
        with self.assertRaises(InvalidStateError):
            self.store.mark_attempt("missing", "INTENT", {})

    def test_unknown_actions_refused(self):
        with self.assertRaises(ActionNotFoundError):
            self.store.begin_attempt("missing", "attempt", "record", 7)
        with self.assertRaises(ActionNotFoundError):
            self.store.void("missing", "void")

    def test_process_race_exactly_one_winner_repeated(self):
        context = multiprocessing.get_context("spawn")
        for round_number in range(6):
            with self.subTest(round=round_number):
                digest = self.stage(job_id=f"race-{round_number}")
                ready, results = context.Queue(), context.Queue()
                start = context.Event()
                processes = [context.Process(
                    target=race_attempt,
                    args=(str(self.path), digest, f"race-{round_number}-{i}",
                          ready, start, results)) for i in range(4)]
                try:
                    for process in processes:
                        process.start()
                    for _ in processes:
                        ready.get(timeout=30)
                    start.set()
                    outcomes = [results.get(timeout=30) for _ in processes]
                    self.assertEqual(sorted(outcomes), ["refused"] * 3 + ["won"])
                    for process in processes:
                        process.join(timeout=30)
                        self.assertEqual(process.exitcode, 0)
                    rows = [row for row in self.rows("attempts")
                            if row["envelope_digest"] == digest]
                    self.assertEqual(len(rows), 1)
                finally:
                    start.set()
                    for process in processes:
                        if process.pid is not None:
                            if process.is_alive():
                                process.terminate()
                            process.join(timeout=30)
                    ready.close()
                    results.close()


if __name__ == "__main__":
    unittest.main()
