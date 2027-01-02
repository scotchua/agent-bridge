"""Expose the reviewed branch checks to unittest without changing their assertions."""
from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness
import peer_budget_checks
from agent_bridge import broker, registry, worker
from agent_bridge.backends.base import PeerOutcome
from agent_bridge.errors import BrokerError, ErrorCategory


class ReplayOverlapTests(unittest.TestCase):
    def test_large_consultation_still_requires_local_first(self):
        for caller in ("codex", "claude"):
            with self.subTest(caller=caller):
                sb = harness.Sandbox()
                self.addCleanup(sb.cleanup)
                sb.cfg.raw["local_first"].update(enabled=True, read_gate_min_bytes=1)
                with mock.patch.object(broker.preflight, "check_peer") as preflight:
                    with self.assertRaises(BrokerError) as refused:
                        sb.consult(caller)
                self.assertEqual(refused.exception.category, ErrorCategory.LOCAL_FIRST_REQUIRED)
                preflight.assert_not_called()

    def test_local_first_receipt_can_only_be_used_once(self):
        for caller in ("codex", "claude"):
            with self.subTest(caller=caller):
                sb = harness.Sandbox()
                self.addCleanup(sb.cleanup)
                queue = Path(sb.root) / "local-queue"
                queue.mkdir()
                with sqlite3.connect(queue / "routing.sqlite3") as db:
                    db.execute("CREATE TABLE routing_receipts "
                               "(receipt_id TEXT, decision TEXT, created_at REAL)")
                    db.execute("INSERT INTO routing_receipts VALUES (?, ?, ?)",
                               ("synthetic-receipt", "local", time.time()))
                sb.cfg.raw["local_first"].update(
                    enabled=True, read_gate_min_bytes=1, local_queue_root=str(queue))
                declaration = {"digest_receipt_id": "synthetic-receipt"}
                with mock.patch.object(broker, "_spawn_worker", return_value=os.getpid()), \
                     mock.patch.object(worker.preflight, "check_peer", return_value={}), \
                     mock.patch.object(worker, "_run_peer", return_value=PeerOutcome(
                         ErrorCategory.OK, payload=harness.SYNTHETIC_ANSWER.copy(),
                         peer_session_id="synthetic-session")) as send:
                    admitted = sb.consult(caller, local_first=declaration)
                    self.assertEqual(worker.execute(sb.cfg.job_dir(admitted["job_id"])), 0)
                    self.assertEqual(registry.read_status(sb.cfg, admitted["job_id"])["status"],
                                     "complete")
                    with self.assertRaises(BrokerError) as refused:
                        broker.continue_(sb.cfg, caller, {
                            "conversation_id": admitted["conversation_id"],
                            "prompt": "Synthetic follow-up", "source_classification": "synthetic",
                            "local_first": declaration,
                        })
                self.assertEqual(refused.exception.category, ErrorCategory.LOCAL_FIRST_REQUIRED)
                send.assert_called_once()

    def test_native_structured_exhaustion_keeps_diagnostic_and_adds_receipt(self):
        sb = harness.Sandbox()
        try:
            sb.env(FAKE_CLAUDE_MODE="structured_output_exhausted")
            started, status, response = sb.run_to_completion("codex")
            self.assertEqual(status["error_category"], "peer_output_schema_invalid")
            self.assertEqual(response["error_category"], "peer_structured_output_exhausted")
            self.assertFalse(response["retryable_by_caller"])
            receipt = response["receipt"]
            self.assertEqual(receipt["outcome"], "structured_output_exhausted")
            self.assertEqual(receipt["next_action"], "decompose")
            self.assertEqual(receipt["attempt_count"], 1)
            self.assertEqual(broker.poll(sb.cfg, "codex", {"job_id": started["job_id"]})[
                "receipt"], receipt)
        finally:
            sb.cleanup()


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite([tests])
    for name, function in vars(peer_budget_checks).items():
        if not name.startswith("test_"):
            continue

        def run(function=function):
            before = len(harness.FAILED)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                function()
            if len(harness.FAILED) != before:
                raise AssertionError(output.getvalue())

        suite.addTest(unittest.FunctionTestCase(run, description=name))
    return suite
