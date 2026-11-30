"""Verified receipt binding, fixed batches and atomic approval consumption."""

from __future__ import annotations

from contextlib import closing
from dataclasses import FrozenInstanceError, replace
import multiprocessing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.authority import (  # noqa: E402
    ApprovalBinder, BatchEnvelope, Receipt, StagedActionStore, is_unambiguous_yes)
from agent_bridge.authority.errors import (  # noqa: E402
    ApprovalBindingError, ApprovalConsumptionError, BatchConflictError)
from test_authority_envelope import envelope  # noqa: E402


class Verifier:
    def __init__(self, result=True):
        self.result = result
        self.seen = []

    def verify_origin(self, receipt):
        self.seen.append(receipt)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def race_consume(path, receipt_id, digest, key, ready, start, results):
    try:
        binder = ApprovalBinder(path)
        ready.put(key)
        if not start.wait(30):
            raise RuntimeError("race start timed out")
        binder.consume(receipt_id, digest, key)
        results.put("won")
    except ApprovalConsumptionError:
        results.put("refused")
    except BaseException as exc:
        results.put(f"error: {type(exc).__name__}: {exc}")


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "actions.sqlite3"
        self.store = StagedActionStore(self.path)
        self.binder = ApprovalBinder(self.path)
        self.verifier = Verifier()

    def stage(self, **changes):
        return self.store.stage(envelope(**changes), lambda job_id: None)

    def receipt(self, digest, **changes):
        return replace(Receipt("receipt-1", "yes", "opaque-stamp", digest,
                               "2026-01-01T00:00:00Z"), **changes)

    def snapshot(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return {table: connection.execute(f"SELECT * FROM {table}").fetchall()
                    for table in ("staged_actions", "attempts", "approval_batches",
                                  "approvals", "approval_uses")}

    def refused(self, error, operation, *args):
        before = self.snapshot()
        with self.assertRaises(error) as caught:
            operation(*args)
        self.assertEqual(caught.exception.code, error.code)
        self.assertEqual(self.snapshot(), before)

    def test_receipt_is_frozen(self):
        receipt = self.receipt("a" * 64)
        with self.assertRaises(FrozenInstanceError):
            receipt.origin_stamp = "replacement"

    def test_closed_affirmative_list(self):
        for text in ("yes", "y", "approve", "approved", "go ahead", "do it",
                     "yes do it", "yes go ahead", "yes approve", "Yes.",
                     " approve ", "Go ahead!"):
            with self.subTest(text=text):
                self.assertTrue(is_unambiguous_yes(text))
        for text in ("yes but wait", "no", "yes?", "sure, not yet", "", "sure",
                     "yes no", "yes not", "yes don't", "yes wait", "yes hold",
                     "yes stop", "yes but", "yes except", "?yes", "yes\nno",
                     "yes, do it", None):
            with self.subTest(text=text):
                self.assertFalse(is_unambiguous_yes(text))

    def test_valid_binding_persists_and_receipt_id_cannot_be_reused(self):
        first, second = self.stage(), self.stage(job_id="job-2")
        receipt = self.receipt(first)
        self.binder.bind(receipt, self.verifier)
        self.assertEqual(self.verifier.seen, [receipt])
        row, = self.snapshot()["approvals"]
        self.assertEqual(row[:3], (receipt.receipt_id, first, "envelope"))
        self.assertTrue(row[3])
        self.assertIsNone(row[4])
        reopened = ApprovalBinder(self.path)
        for digest in (first, second):
            self.refused(ApprovalBindingError, reopened.bind,
                         replace(receipt, named_digest=digest), self.verifier)
        reopened.consume(receipt.receipt_id, first, "attempt")
        self.refused(ApprovalBindingError, reopened.bind, receipt, self.verifier)

    def test_origin_false_raising_or_truthy_non_bool_refused(self):
        receipt = self.receipt(self.stage())
        for result in (False, RuntimeError("unavailable"), 1, "true", None):
            with self.subTest(result=result):
                self.refused(ApprovalBindingError, self.binder.bind,
                             receipt, Verifier(result))

    def test_ambiguous_text_refused(self):
        receipt = self.receipt(self.stage())
        for text in ("yes but wait", "no", "yes?", "sure, not yet", ""):
            with self.subTest(text=text):
                self.refused(ApprovalBindingError, self.binder.bind,
                             replace(receipt, typed_text=text), self.verifier)

    def test_affirmative_variants_bind(self):
        digest = self.stage()
        for text in ("Yes.", " approve ", "Go ahead!"):
            self.binder.bind(self.receipt(digest, typed_text=text, receipt_id=text),
                             self.verifier)
        self.assertEqual(len(self.snapshot()["approvals"]), 3)

    def test_non_receipt_and_empty_id_refused(self):
        self.refused(ApprovalBindingError, self.binder.bind, None, self.verifier)
        self.refused(ApprovalBindingError, self.binder.bind,
                     self.receipt(self.stage(), receipt_id=""), self.verifier)

    def test_unknown_void_and_consumed_digests_refused(self):
        void, consumed = self.stage(), self.stage(job_id="consumed")
        self.store.void(void, "withdrawn")
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("UPDATE staged_actions SET state='CONSUMED' "
                               "WHERE envelope_digest=?", (consumed,))
            connection.commit()
        for digest in (void, consumed, "f" * 64):
            with self.subTest(digest=digest):
                self.refused(ApprovalBindingError, self.binder.bind,
                             self.receipt(digest), self.verifier)

    def test_record_and_bind_fixed_batch(self):
        first, second = self.stage(), self.stage(job_id="job-2")
        batch = BatchEnvelope((second, first, first))
        self.assertEqual(self.binder.record_batch(batch), batch.digest())
        before = self.snapshot()
        self.binder.record_batch(BatchEnvelope((first, second, first)))
        self.assertEqual(self.snapshot(), before)
        ApprovalBinder(self.path).bind(self.receipt(batch.digest()), self.verifier)
        row, = self.snapshot()["approvals"]
        self.assertEqual(row[1:3], (batch.digest(), "batch"))
        self.refused(ApprovalBindingError, self.binder.bind,
                     self.receipt(batch.digest()), self.verifier)
        self.refused(ApprovalBindingError, self.binder.bind,
                     self.receipt(first), self.verifier)

    def test_unrecorded_batch_refused(self):
        batch = BatchEnvelope((self.stage(),))
        self.refused(ApprovalBindingError, self.binder.bind,
                     self.receipt(batch.digest()), self.verifier)

    def test_batch_member_must_be_staged_at_record_and_bind(self):
        first, second = self.stage(), self.stage(job_id="job-2")
        batch = BatchEnvelope((first, second))
        self.binder.record_batch(batch)
        self.store.void(second, "withdrawn")
        self.refused(ApprovalBindingError, self.binder.bind,
                     self.receipt(batch.digest()), self.verifier)
        self.refused(BatchConflictError, self.binder.record_batch, batch)
        self.refused(BatchConflictError, self.binder.record_batch,
                     BatchEnvelope((first, "f" * 64)))

    def test_changed_membership_for_stored_digest_refused(self):
        first, second = self.stage(), self.stage(job_id="job-2")
        batch = BatchEnvelope((first,))
        self.binder.record_batch(batch)
        digest = batch.digest()
        with patch.object(BatchEnvelope, "digest", return_value=digest):
            self.refused(BatchConflictError, self.binder.record_batch,
                         BatchEnvelope((first, second)))

    def test_envelope_consume_once_and_only_bound_digest(self):
        first, second = self.stage(), self.stage(job_id="job-2")
        receipt = self.receipt(first)
        self.refused(ApprovalConsumptionError, self.binder.consume,
                     receipt.receipt_id, first, "attempt")
        self.binder.bind(receipt, self.verifier)
        self.refused(ApprovalConsumptionError, self.binder.consume,
                     receipt.receipt_id, second, "attempt")
        self.refused(ApprovalConsumptionError, self.binder.consume,
                     receipt.receipt_id, first, "")
        self.binder.consume(receipt.receipt_id, first, "attempt")
        for key in ("attempt", "retry"):
            self.refused(ApprovalConsumptionError, self.binder.consume,
                         receipt.receipt_id, first, key)
        self.assertEqual(self.snapshot()["approvals"][0][4], "attempt")
        self.assertEqual(self.snapshot()["approval_uses"], [])
        self.assertEqual(self.snapshot()["staged_actions"][0][3], "STAGED")
        self.assertEqual(self.snapshot()["attempts"], [])

    def test_batch_consume_once_per_distinct_member(self):
        first, second, other = (self.stage(job_id=key) for key in ("a", "b", "c"))
        batch = BatchEnvelope((first, first, second))
        self.binder.record_batch(batch)
        receipt = self.receipt(batch.digest())
        self.binder.bind(receipt, self.verifier)
        self.refused(ApprovalConsumptionError, self.binder.consume,
                     receipt.receipt_id, other, "attempt")
        for member in (first, second):
            self.binder.consume(receipt.receipt_id, member, member)
            self.refused(ApprovalConsumptionError, self.binder.consume,
                         receipt.receipt_id, member, "retry")
        self.assertEqual(len(self.snapshot()["approval_uses"]), 2)
        self.assertIsNone(self.snapshot()["approvals"][0][4])

    def test_process_race_exactly_one_winner_repeated(self):
        context = multiprocessing.get_context("spawn")
        for kind in ("envelope", "batch"):
            for round_number in range(6):
                with self.subTest(kind=kind, round=round_number):
                    key = f"{kind}-{round_number}"
                    digest = self.stage(job_id=key)
                    named_digest = digest
                    if kind == "batch":
                        named_digest = self.binder.record_batch(BatchEnvelope((digest,)))
                    self.binder.bind(self.receipt(named_digest, receipt_id=key), self.verifier)
                    ready, results = context.Queue(), context.Queue()
                    start = context.Event()
                    processes = [context.Process(
                        target=race_consume,
                        args=(str(self.path), key, digest, f"{key}-{i}",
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
                        snapshot = self.snapshot()
                        if kind == "batch":
                            uses = [row for row in snapshot["approval_uses"] if row[0] == key]
                            self.assertEqual(len(uses), 1)
                            attempt = uses[0][2]
                        else:
                            row, = [row for row in snapshot["approvals"] if row[0] == key]
                            attempt = row[4]
                        self.assertIn(attempt, [f"{key}-{i}" for i in range(4)])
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
