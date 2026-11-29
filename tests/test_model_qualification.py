"""Offline candidate holding and qualification tests."""
import os
from concurrent.futures import ThreadPoolExecutor
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import (broker, consultation_hold, drift, model_activation, model_qualification,
                          model_retirement, packaged, qualification, registry, store, worker)


class CandidateQualificationTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = patch.dict(os.environ, {"HOME": self.home.name, drift.NO_AUTO_REQUALIFY_ENV: "0"})
        env.start(); self.addCleanup(env.stop)
        self.sb = Sandbox(**{"codex.model": "gpt-5-terra", "codex.reasoning_effort": "high", "limits": {"max_concurrent_jobs": 10}})
        self.addCleanup(self.sb.cleanup)
        self.scope = dict(configured_model="gpt-5-terra", effort="high")
        model_retirement.write(self.sb.state, **self.scope, state={"state": "candidate", "model": "gpt-6-terra"})
        self.inventory = {"executables": {"codex": {"path": self.sb.cfg.peer("codex")["executable"], "version": "v1", "sha256": "a" * 64}}}
        self.settings = patch.object(qualification, "enabled", return_value=True)
        self.settings.start(); self.addCleanup(self.settings.stop)
        prov = patch.object(worker.provenance, "collect", return_value={})
        prov.start(); self.addCleanup(prov.stop)
        self.pkg = patch.object(packaged, "enabled", return_value=False)
        self.pkg.start(); self.addCleanup(self.pkg.stop)
        inv = patch.object(consultation_hold, "_inventory", return_value=self.inventory)
        inv.start(); self.addCleanup(inv.stop)

    def job(self):
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, job: {"job_id": job, "conversation_id": cid}):
            return self.sb.consult("claude")

    def test_two_jobs_share_flight_and_remain_held(self):
        jobs = [self.job(), self.job()]
        with patch.object(worker, "_run_peer") as run, patch.object(drift.subprocess, "Popen", return_value=type("Child", (), {"pid": os.getpid()})()) as spawn:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda job: worker.execute(self.sb.cfg.job_dir(job["job_id"])), jobs))
            self.assertEqual(results, [0, 0])
        run.assert_not_called()
        self.assertEqual(spawn.call_count, 1)
        rows = [registry.reconcile(self.sb.cfg, job["job_id"]) for job in jobs]
        self.assertEqual([r["status"] for r in rows], ["waiting_on_model:codex:consultation"] * 2)
        self.assertLess(rows[0]["hold_order"], rows[1]["hold_order"])
        for row in rows:
            self.assertEqual(row["attempts"], 0)
            self.assertIsNone(row["worker_pid"])
            self.assertGreater(row["hold_remaining"], 0)
        consultation_hold.refresh(self.sb.cfg)
        self.assertEqual(registry.reconcile(self.sb.cfg, jobs[0]["job_id"])["status"], rows[0]["status"])
        self.assertIsNone(model_qualification.lookup(self.sb.state, **self.scope))

    def scoped_inventory(self):
        return drift._model_qualification_inventory(self.sb.cfg, self.inventory)

    def test_child_records_matrix_outcome_and_preserves_binary_state(self):
        for result, expected in [({"admissible": True}, True), (None, False), ({"admissible": False}, False)]:
            for binary_exists in (False, True):
                with self.subTest(result=result, binary_exists=binary_exists), tempfile.TemporaryDirectory() as home:
                    binary_key = qualification.key("codex", self.inventory)
                    binary_path = Path(qualification._state_path(home, binary_key))
                    if binary_exists:
                        binary_path.parent.mkdir(parents=True)
                        binary_path.write_bytes(b'{"sentinel": "unchanged"}\n')
                    before = binary_path.read_bytes() if binary_exists else None
                    scoped = self.scoped_inventory()
                    candidate_key = qualification.key("codex_model", scoped)
                    self.assertNotEqual(candidate_key, binary_key)
                    reservation = qualification.reserve(home, ["codex_model"], scoped)
                    self.assertTrue(reservation["started"])
                    self.assertEqual(reservation["provider_usage"], {"codex": 1})
                    report = {"inventory": self.inventory, "requalified": [], "checks": {}}
                    with patch.object(drift, "doctor", return_value=report) as doctor, patch.object(drift, "_bridge", return_value=self.sb.cfg), patch.object(drift, "_consultation_matrix", return_value=result) as matrix:
                        drift.automatic_requalify_child(home=home)
                    doctor.assert_called_once_with(None, home=home, live_components=set())
                    matrix.assert_called_once_with("codex", self.sb.cfg, self.inventory, model_override="gpt-6-terra")
                    row = model_qualification.lookup(self.sb.state, **self.scope)
                    self.assertEqual((row["passed"], row["qualification_key"]), (expected, candidate_key))
                    state = store.read_json(qualification._state_path(home, candidate_key))
                    self.assertEqual((state["attempts"], state["last_result"]), (1, "passed" if expected else "failed"))
                    self.assertEqual("next_eligible_at" in state, not expected)
                    if not expected:
                        self.assertGreater(state["next_eligible_at"], state["last_result_at"])
                    self.assertEqual(binary_path.read_bytes() if binary_path.exists() else None, before)
                    self.assertEqual(qualification.status(home)["today"], {"codex": 1})
                    self.assertIsNone(model_qualification.lookup(self.sb.state, configured_model="other", effort="high"))
                    self.assertIsNone(model_qualification.lookup(self.sb.state, configured_model="gpt-5-terra", effort="low"))
        if os.name != "nt":
            Path(self.sb.state, "model-qualification-outcome.json").chmod(0o666)
            self.assertIsNone(model_qualification.lookup(self.sb.state, **self.scope))

    def test_candidate_exhaustion_reports_model_attention(self):
        settings = Path(self.home.name, ".agent-bridge", "drift", "settings.json")
        settings.parent.mkdir(parents=True, exist_ok=True)
        store.atomic_write_json(str(settings), {"auto_requalify_max_attempts": 1})
        scoped = self.scoped_inventory()
        reservation = qualification.reserve(self.home.name, ["codex_model"], scoped)
        report = {"inventory": self.inventory, "requalified": [], "checks": {}}
        with patch.object(drift, "doctor", return_value=report), patch.object(drift, "_bridge", return_value=self.sb.cfg), patch.object(drift, "_consultation_matrix", return_value=None), patch.object(drift, "_desktop_notify"):
            drift.automatic_requalify_child(home=self.home.name)
            state = store.read_json(qualification._state_path(self.home.name, reservation["keys"]["codex_model"]["key"]))
            self.assertEqual(state["last_result"], "failed")
            with patch.object(drift.subprocess, "Popen") as spawn:
                refused = drift.requalify_on_detect(None, {"changed": ["codex_model"], "inventory": scoped}, home=self.home.name)
            spawn.assert_not_called()
        self.assertEqual(refused["reason"], "attempts_exhausted")
        self.assertEqual(store.read_json(qualification._state_path(self.home.name, reservation["keys"]["codex_model"]["key"]))["last_result"], "failed")
        attention = store.read_json(drift.paths(self.home.name)["attention"])["attention"]
        self.assertEqual(attention, [drift._RETIREMENT_MESSAGES["no_eligible_replacement"]])
        self.assertFalse(Path(qualification._state_path(self.home.name, qualification.key("codex", self.inventory))).exists())

    def test_candidate_key_covers_all_model_scope_and_binary_fields(self):
        scoped = self.scoped_inventory()
        original = qualification.key("codex_model", scoped)
        for field, value in (("configured_model", "other"), ("effort", "low"), ("candidate_model", "other")):
            changed = {**scoped, "codex_model": {**scoped["codex_model"], field: value}}
            self.assertNotEqual(original, qualification.key("codex_model", changed))
        for field, value in (("path", "/other"), ("version", "v2"), ("sha256", "b" * 64)):
            changed = {**scoped, "executables": {"codex": {**self.inventory["executables"]["codex"], field: value}}}
            self.assertNotEqual(original, qualification.key("codex_model", changed))
        self.assertEqual(qualification.provider("codex_model"), "codex")

    def test_changed_identity_skips_candidate_matrix(self):
        scoped = self.scoped_inventory()
        qualification.reserve(self.home.name, ["codex_model"], scoped)
        changed = {"executables": {"codex": {**self.inventory["executables"]["codex"], "sha256": "b" * 64}}}
        report = {"inventory": changed, "requalified": [], "checks": {}}
        with patch.object(drift, "doctor", return_value=report), patch.object(drift, "_bridge", return_value=self.sb.cfg), patch.object(drift, "_consultation_matrix") as matrix:
            drift.automatic_requalify_child(home=self.home.name)
        matrix.assert_not_called()
        self.assertIsNone(model_qualification.lookup(self.sb.state, **self.scope))

    def test_refusals_do_not_spawn_or_write(self):
        status = {"changed": ["codex_model"], "inventory": self.scoped_inventory()}
        for refusal in ("env", "foreign", "disabled", "budget", "attempts"):
            with self.subTest(refusal=refusal), tempfile.TemporaryDirectory() as home:
                settings = Path(home, ".agent-bridge", "drift")
                settings.mkdir(parents=True)
                if refusal in {"budget", "attempts"}:
                    store.atomic_write_json(str(settings / "settings.json"), {"auto_requalify_daily_budget" if refusal == "budget" else "auto_requalify_max_attempts": 0})
                with patch.dict(os.environ, {drift.NO_AUTO_REQUALIFY_ENV: "1" if refusal == "env" else "0"}), patch.object(qualification, "enabled", return_value=refusal != "disabled"), patch.object(drift, "discover_config", side_effect=lambda path=None, **kw: path), patch.object(drift.subprocess, "Popen") as spawn:
                    result = drift.requalify_on_detect("foreign" if refusal == "foreign" else None, status, home=home)
                self.assertFalse(result["started"])
                spawn.assert_not_called()
                self.assertIsNone(model_qualification.lookup(self.sb.state, **self.scope))
        job = self.job()
        with patch.object(packaged, "enabled", return_value=True), patch.object(drift.subprocess, "Popen") as spawn:
            worker.execute(self.sb.cfg.job_dir(job["job_id"]))
        spawn.assert_not_called()
        self.assertIsNone(model_qualification.lookup(self.sb.state, **self.scope))

    def test_packaged_child_without_consent_skips_matrix(self):
        qualification.reserve(self.home.name, ["codex_model"], self.scoped_inventory())
        report = {"inventory": self.inventory, "requalified": [], "checks": {}}
        with patch.object(packaged, "enabled", return_value=True), patch.object(drift, "doctor", return_value=report), \
             patch.object(drift, "_bridge", return_value=self.sb.cfg), patch.object(drift, "_consultation_matrix") as matrix:
            drift.automatic_requalify_child(home=self.home.name)
        matrix.assert_not_called()
        self.assertIsNone(model_qualification.lookup(self.sb.state, **self.scope))

    def test_activation_bypasses_candidate_hold(self):
        model_activation.activate(self.sb.state, lane="consultation", peer="codex", **self.scope,
                                  active_model="gpt-6-terra", trigger="retirement", qualification_key="key")
        job = self.job()
        with patch.object(worker.preflight, "check_peer", side_effect=RuntimeError("preflight reached")):
            worker.execute(self.sb.cfg.job_dir(job["job_id"]))
        self.assertEqual(registry.read_status(self.sb.cfg, job["job_id"])["status"], "failed")


if __name__ == "__main__":
    unittest.main()
