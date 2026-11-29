"""Offline consultation model upgrade decisions."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import drift, model_activation, model_retirement, operator_settings, qualification


def catalog(*models):
    return {"models": [{"slug": m, "supported_reasoning_levels": [{"effort": "high"}]} for m in models]}


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = patch.dict(os.environ, {"HOME": self.home.name, drift.NO_AUTO_REQUALIFY_ENV: "0"})
        env.start(); self.addCleanup(env.stop)
        self.sb = Sandbox(**{"codex.model": "gpt-5-terra", "codex.reasoning_effort": "high"})
        self.addCleanup(self.sb.cleanup)
        self.cfg = self.sb.cfg
        self.scope = {"configured_model": "gpt-5-terra", "effort": "high"}
        self.inv = {"executables": {"codex": {"path": "fake", "version": "v1", "sha256": "a" * 64}}}
        self.cat = catalog("gpt-5-terra", "gpt-6-terra", "gpt-7-terra")

    def detect(self, cat=None):
        return drift._record_retirement(self.cfg, cat or self.cat, self.home.name, None)

    def outcome(self, passed):
        scoped = drift._model_qualification_inventory(self.cfg, self.inv)
        return {"candidate_model": "gpt-6-terra", "qualification_key": qualification.key("codex_model", scoped), "passed": passed}

    def test_detection_and_pass(self):
        self.assertEqual(self.detect(), {"state": "upgrade_candidate", "model": "gpt-6-terra"})
        self.assertIsNone(model_retirement.candidate(self.sb.state, **self.scope))
        self.assertFalse(model_retirement.held(self.sb.state, **self.scope))
        outcome = self.outcome(True)
        with patch.object(drift, "_model_catalog", return_value=self.cat), patch.object(drift, "append_attention") as attention:
            drift._decide_upgrade(self.cfg, self.inv, outcome, home=self.home.name)
        attention.assert_not_called()
        row = model_activation._read(self.sb.state)[0]
        self.assertEqual((row["active_model"], row["trigger"], row["qualification_key"]), ("gpt-6-terra", "upgrade", outcome["qualification_key"]))
        self.assertEqual(len(Path(drift.paths(self.home.name)["audit"]).read_text().splitlines()), 1)

    def test_failure_does_not_try_later(self):
        self.detect()
        with patch.object(drift, "append_attention") as attention:
            drift._decide_upgrade(self.cfg, self.inv, self.outcome(False), home=self.home.name)
        attention.assert_not_called()
        self.assertEqual(model_activation._read(self.sb.state), [])
        self.assertEqual(self.detect()["state"], "ok")
        self.assertEqual(self.detect(catalog("gpt-5-terra", "gpt-7-terra"))["state"], "ok")
        self.assertIn("gpt-6-terra", model_activation.failed_qualification(self.sb.state, lane="consultation", peer="codex", **self.scope))

    def test_settings_and_restrictions(self):
        path = Path(operator_settings.settings_path(self.home.name)); path.parent.mkdir(parents=True, exist_ok=True)
        for data in ({"auto_upgrade": False}, {"no_auto_models": ["gpt-6-terra"]}):
            path.write_text(json.dumps(data)); path.chmod(0o600)
            self.assertEqual(self.detect()["state"], "ok")
        path.write_text("{")
        self.assertEqual(self.detect()["state"], "ok")
        path.unlink()
        with patch("agent_bridge.model_resolver.load_resolver_settings", return_value=(frozenset(), {"gpt-5-terra": None})):
            self.assertEqual(self.detect()["state"], "ok")
        self.assertEqual(self.detect(catalog("gpt-5-terra", "gpt-6-sol"))["state"], "ok")
        self.assertEqual(self.detect({"models": [{"slug": "gpt-5-terra"}, {"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "low"}]}]})["state"], "ok")

    def test_clear_missing_activation(self):
        model_activation.activate(self.sb.state, lane="consultation", peer="codex", **self.scope, active_model="gpt-6-terra", trigger="upgrade", qualification_key="key")
        with patch.object(drift, "append_attention") as attention:
            self.detect(catalog("gpt-5-terra"))
        attention.assert_not_called()
        self.assertEqual(model_activation._read(self.sb.state), [])
        self.assertEqual(len(Path(drift.paths(self.home.name)["audit"]).read_text().splitlines()), 1)

    def test_flight_schedules_once_and_child_activates(self):
        from agent_bridge import packaged
        self.detect()
        scoped = drift._model_qualification_inventory(self.cfg, self.inv)
        status = {"changed": ["codex_model"], "inventory": scoped}
        child = type("Child", (), {"pid": os.getpid()})()
        report = {"inventory": self.inv, "requalified": [], "checks": {}}
        with patch.object(qualification, "enabled", return_value=True), patch.object(packaged, "enabled", return_value=False), \
             patch.object(drift, "doctor", return_value=report), patch.object(drift, "_bridge", return_value=self.cfg), \
             patch.object(drift, "_consultation_matrix", return_value={"admissible": True}), \
             patch.object(drift, "_model_catalog", return_value=self.cat), patch.object(drift, "append_attention") as attention:
            spawn = unittest.mock.Mock(return_value=child)
            first = drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg, spawner=spawn)
            second = drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg, spawner=spawn)
            self.assertTrue(first["started"])
            self.assertFalse(second["started"])
            spawn.assert_called_once()
            drift.automatic_requalify_child(home=self.home.name)
        attention.assert_not_called()
        self.assertEqual(model_activation._read(self.sb.state)[0]["active_model"], "gpt-6-terra")

    def test_flight_preserves_candidate_for_changed_catalog(self):
        self.detect()
        scoped = drift._model_qualification_inventory(self.cfg, self.inv)
        qualification.reserve(self.home.name, ["codex_model"], scoped)
        self.assertEqual(self.detect(catalog("gpt-5-terra"))["state"], "upgrade_candidate")
        with patch.object(drift, "_model_catalog", return_value=catalog("gpt-5-terra")):
            drift._decide_upgrade(self.cfg, self.inv, self.outcome(True), home=self.home.name)
        self.assertIn("gpt-6-terra", model_activation.failed_qualification(self.sb.state, lane="consultation", peer="codex", **self.scope))

    def test_refusals_are_silent_and_do_not_record_failure(self):
        from agent_bridge import packaged
        self.detect()
        scoped = drift._model_qualification_inventory(self.cfg, self.inv)
        status = {"changed": ["codex_model"], "inventory": scoped}
        for reason in ("attempts_exhausted", "daily_budget_exhausted", "backoff", "single_flight"):
            with self.subTest(reason=reason), patch.object(qualification, "enabled", return_value=True), \
                 patch.object(packaged, "enabled", return_value=False), \
                 patch.object(qualification, "reserve", return_value={"started": False, "reason": reason,
                    "skipped": [{"component": "codex_model", "reason": reason}]}), \
                 patch.object(qualification, "report_refusal") as refusal, patch.object(drift, "append_attention") as attention:
                self.assertFalse(drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg)["started"])
                refusal.assert_not_called(); attention.assert_not_called()
        self.assertEqual(model_activation.failed_qualification(self.sb.state, lane="consultation", peer="codex", **self.scope), frozenset())

    def test_early_refusals_and_spawn_failure_are_silent(self):
        from agent_bridge import packaged
        self.detect()
        scoped = drift._model_qualification_inventory(self.cfg, self.inv)
        status = {"changed": ["codex_model"], "inventory": scoped}
        with patch.object(drift, "append_attention") as attention:
            with patch.dict(os.environ, {drift.NO_AUTO_REQUALIFY_ENV: "1"}):
                self.assertEqual(drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg)["reason"], "disabled_by_environment")
            with patch.object(drift, "discover_config", side_effect=["/tmp/foreign", "/tmp/installed"]):
                self.assertEqual(drift.requalify_on_detect("foreign", status, home=self.home.name, bridge=self.cfg)["reason"], "foreign_config")
            with patch.object(qualification, "enabled", return_value=False):
                self.assertEqual(drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg)["reason"], "not_enabled")
            with patch.object(qualification, "enabled", return_value=True), patch.object(packaged, "enabled", return_value=True):
                self.assertEqual(drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg)["reason"], "consent_missing")
            with patch.object(qualification, "enabled", return_value=True), patch.object(packaged, "enabled", return_value=False):
                result = drift.requalify_on_detect(None, status, home=self.home.name, bridge=self.cfg,
                                                   spawner=unittest.mock.Mock(side_effect=OSError()))
                self.assertEqual(result["reason"], "spawn_failed")
            attention.assert_not_called()
        self.assertEqual(model_activation.failed_qualification(self.sb.state, lane="consultation", peer="codex", **self.scope), frozenset())

    def test_missing_activated_model_retires_from_current(self):
        model_activation.activate(self.sb.state, lane="consultation", peer="codex", **self.scope,
                                  active_model="gpt-6-terra", trigger="upgrade", qualification_key="key")
        with patch.object(qualification, "enabled", return_value=True), patch("agent_bridge.packaged.enabled", return_value=False):
            state = drift.model_retirement_state(self.cfg, catalog("gpt-7-terra"), state_root=self.sb.state, home=self.home.name)
        self.assertEqual(state, {"state": "candidate", "model": "gpt-7-terra"})

    def test_upgrade_candidate_does_not_hold_job(self):
        from agent_bridge import broker, registry, worker
        self.detect()
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, jid: {"job_id": jid, "conversation_id": cid}):
            job = self.sb.consult("claude")
        with patch.object(worker.preflight, "check_peer", side_effect=RuntimeError("preflight reached")), \
             patch.object(worker, "load_config", return_value=self.cfg):
            worker.execute(self.cfg.job_dir(job["job_id"]))
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "failed")
        self.assertEqual(model_activation.effective_model(self.sb.state, lane="consultation", peer="codex", **self.scope), ("gpt-5-terra", "configured"))

    def test_retirement_of_activated_model_holds_job(self):
        from agent_bridge import broker, consultation_hold, registry, worker
        model_activation.activate(self.sb.state, lane="consultation", peer="codex", **self.scope,
                                  active_model="gpt-6-terra", trigger="upgrade", qualification_key="key")
        model_retirement.write(self.sb.state, **self.scope, state={"state": "candidate", "model": "gpt-7-terra"})
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, jid: {"job_id": jid, "conversation_id": cid}), \
             patch.object(consultation_hold, "schedule_waiter"), patch.object(worker, "load_config", return_value=self.cfg), \
             patch.object(worker, "_run_peer") as run:
            job = self.sb.consult("claude")
            worker.execute(self.cfg.job_dir(job["job_id"]))
        run.assert_not_called()
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "waiting_on_model:codex:consultation")

    def test_unknown_recheck_and_wrong_key_do_nothing(self):
        self.detect(); outcome = self.outcome(True)
        with patch.object(drift, "_model_catalog", return_value=None):
            drift._decide_upgrade(self.cfg, self.inv, outcome, home=self.home.name)
        with patch.object(drift, "_model_catalog", return_value=self.cat):
            drift._decide_upgrade(self.cfg, self.inv, {**outcome, "qualification_key": "wrong"}, home=self.home.name)
        self.assertEqual(model_activation._read(self.sb.state), [])
        self.assertEqual(model_retirement.upgrade_candidate(self.sb.state, **self.scope), "gpt-6-terra")


if __name__ == "__main__":
    unittest.main()
