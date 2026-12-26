"""The evidence tool must keep up with the gate: these are the checks that broke unnoticed before."""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path

import operator_isolation  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import windows_host_evidence  # noqa: E402


class EvidenceToolTests(unittest.TestCase):
    def test_the_decision_checks_pass_on_this_computer(self):
        names = ("launcher-deny", "launcher-chosen-route", "launcher-strict-posture", "installed-command-runs",
                 "protected-state", "launcher-stdin-is-utf8", "launcher-failure-is-a-deny", "audit-runs")
        with contextlib.redirect_stdout(io.StringIO()):
            record = windows_host_evidence.collect(only=names)
        self.assertEqual({row["id"]: (row["status"], row.get("detail")) for row in record["results"]},
                         dict.fromkeys(names, ("pass", None)))


if __name__ == "__main__":
    unittest.main()
