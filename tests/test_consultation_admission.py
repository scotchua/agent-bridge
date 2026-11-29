"""Offline tests for identity-bound consultation admission."""
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent_bridge import config, consultation_admission, preflight, qualification, store
from agent_bridge.errors import BrokerError


class ConsultationAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = self.temp.name
        self.path = os.path.join(self.home, "codex")
        Path(self.path).write_bytes(b"first")
        os.chmod(self.path, 0o700)
        raw = store.read_json(config.DEFAULT_CONFIG_PATH)
        raw["state_root"] = os.path.join(self.home, "state")
        raw["peers"]["codex"].update(executable=self.path, allowed_versions=["v1"])
        self.cfg = config.Config(raw, config.DEFAULT_CONFIG_PATH)

    def inventory(self):
        return {"executables": {"codex": {"path": self.path, "version": "v1",
                "sha256": hashlib.sha256(Path(self.path).read_bytes()).hexdigest()}}}

    def qualify(self, inv):
        result = qualification.reserve(self.home, ["codex"], inv)
        self.assertTrue(result["started"])
        contracts = qualification.identity("codex", inv)["contract"]
        outcomes = {lane: {"ok": False, "admissible": True, "unprovable": ["example"],
                           "contract": contract} for lane, contract in contracts.items()}
        qualification.finish(self.home, {"codex"}, matrix_outcomes={"codex": outcomes})

    def test_qualified_identity_is_admitted_and_replacement_is_refused(self):
        inv = self.inventory()
        self.qualify(inv)
        self.assertTrue(consultation_admission.activate(self.home, self.cfg.state_root, "codex", inv, self.inventory))
        self.assertEqual(consultation_admission.records(self.cfg.state_root)[0]["unprovable"]["codex_consultation"], ["example"])
        with mock.patch.object(preflight, "observed_version", return_value="v1"):
            preflight.check_peer(self.cfg, "codex")
            Path(self.path).write_bytes(b"second")
            with self.assertRaises(BrokerError):
                preflight.check_peer(self.cfg, "codex")
        self.assertEqual(self.cfg.peer("codex")["allowed_versions"], ["v1"])

    def test_replaced_executable_is_not_activated(self):
        inv = self.inventory()
        self.qualify(inv)
        Path(self.path).write_bytes(b"second")
        self.assertFalse(consultation_admission.activate(self.home, self.cfg.state_root, "codex", inv, self.inventory))
        self.assertEqual(consultation_admission.records(self.cfg.state_root), [])

    def test_missing_matrix_cannot_activate(self):
        inv = self.inventory()
        qualification.reserve(self.home, ["codex"], inv)
        qualification.finish(self.home, {"codex"})
        self.assertFalse(consultation_admission.activate(self.home, self.cfg.state_root, "codex", inv, self.inventory))


if __name__ == "__main__":
    unittest.main()
