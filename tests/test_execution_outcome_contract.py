"""The one outcome contract the queue holds every executor to.

The defect this file exists for: the queue decided a job was complete from a
zero exit code while an executor reported a different status field, so a
verification failure was recorded as a completed job.
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.orchestration import execution_queue as eq


class OutcomeContractTests(unittest.TestCase):
    """The queue holds every executor to the same shape."""

    def _made(self, **overrides):
        fields = dict(returncode=0, harness_ok=True,
                      harness_status=eq.HARNESS_COMPLETE,
                      harness_verdict="read")
        fields.update(overrides)
        return fields

    def test_a_well_formed_outcome_passes(self):
        eq.validate_outcome(self._made())

    def test_a_missing_field_is_refused(self):
        for key in eq.OUTCOME_REQUIRED_KEYS:
            outcome = self._made()
            del outcome[key]
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                eq.validate_outcome(outcome)
            self.assertEqual(str(caught.exception), "execution_outcome_incomplete")

    def test_a_status_outside_the_vocabulary_is_refused(self):
        for value in ("completed", "done", "", None):
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                eq.validate_outcome(self._made(harness_status=value,
                                                  harness_ok=False))
            self.assertEqual(str(caught.exception),
                             "execution_outcome_harness_status_invalid")

    def test_a_status_and_a_flag_that_disagree_are_refused(self):
        with self.assertRaises(eq.ExecutionAdmissionError) as caught:
            eq.validate_outcome(self._made(harness_ok=False))
        self.assertEqual(str(caught.exception), "execution_outcome_inconsistent")
        with self.assertRaises(eq.ExecutionAdmissionError):
            eq.validate_outcome(self._made(
                harness_status=eq.HARNESS_FAILED, harness_ok=True))

    def test_a_boolean_returncode_is_not_a_returncode(self):
        with self.assertRaises(eq.ExecutionAdmissionError) as caught:
            eq.validate_outcome(self._made(returncode=True))
        self.assertEqual(str(caught.exception),
                         "execution_outcome_returncode_invalid")

    def test_success_needs_the_exit_code_and_the_verdict_to_agree(self):
        self.assertTrue(eq.outcome_is_success(self._made()))
        self.assertFalse(eq.outcome_is_success(self._made(returncode=1)))
        self.assertFalse(eq.outcome_is_success(self._made(
            harness_status=eq.HARNESS_VERIFICATION_FAILED, harness_ok=False)))


if __name__ == "__main__":
    unittest.main()
