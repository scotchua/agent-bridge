"""Offline retirement decisions and persisted hold behavior."""
import os
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import broker, drift, model_activation, model_retirement, registry, store, worker


def catalog(*models):
    return {"models": [{"slug": name, "supported_reasoning_levels": [{"effort": "high"}]} for name in models]}


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(**{"codex.model": "gpt-5-terra", "codex.reasoning_effort": "high"})
        self.addCleanup(self.sb.cleanup)
        self.cfg = self.sb.cfg
        enabled = patch("agent_bridge.qualification.enabled", return_value=True)
        enabled.start()
        self.addCleanup(enabled.stop)

    def state(self, value):
        return drift.model_retirement_state(self.cfg, value, state_root=self.sb.state, home=self.sb.root)

    def test_states_and_consent(self):
        self.assertEqual(self.state(None)["state"], "unknown")
        self.assertEqual(self.state(catalog("gpt-5-terra"))["state"], "ok")
        with patch("agent_bridge.packaged.enabled", return_value=True):
            self.assertEqual(self.state(catalog("gpt-6-terra")), {"state": "held", "reason": "consent_missing"})
            from agent_bridge import requalify_consent
            requalify_consent.record(self.cfg, True)
            self.assertEqual(self.state(catalog("gpt-6-terra")), {"state": "candidate", "model": "gpt-6-terra"})
        model_activation.record_failure(self.sb.state, lane="consultation", peer="codex", configured_model="gpt-5-terra", effort="high", model="gpt-6-terra")
        self.assertEqual(self.state(catalog("gpt-6-terra"))["reason"], "successor_failed_qualification")
        self.assertEqual(self.state(catalog("gpt-6-sol"))["reason"], "no_eligible_replacement")
        with patch("agent_bridge.model_resolver.load_resolver_settings", side_effect=ValueError):
            self.assertEqual(self.state(catalog("gpt-6-terra"))["reason"], "settings_refused")

    def test_model_check_and_resolver_restrictions(self):
        from types import SimpleNamespace
        def check(value):
            with patch.object(drift, "_model_catalog", return_value=value):
                return drift._model_check("fake", configured_model="gpt-5-terra", configured_effort="high",
                                          default_model=None, bridge=self.cfg, home=self.sb.root)
        self.assertEqual(check(catalog("gpt-5-terra"))["status"], "ok")
        self.assertEqual(check(None)["status"], "unknown")
        self.assertEqual(check(catalog("gpt-6-terra"))["status"], "pending")
        with patch("agent_bridge.packaged.enabled", return_value=True):
            self.assertEqual(check(catalog("gpt-6-terra"))["status"], "needs_you")
        with patch("agent_bridge.model_resolver.load_resolver_settings", return_value=(frozenset({"gpt-6-terra"}), {})):
            self.assertEqual(self.state(catalog("gpt-6-terra"))["reason"], "no_eligible_replacement")
        with patch("agent_bridge.model_resolver.load_resolver_settings", return_value=(frozenset(), {"gpt-5-terra": None})):
            self.assertEqual(self.state(catalog("gpt-6-terra"))["reason"], "blocked_by_map")
        with patch.object(drift, "discover_config", return_value="synthetic"), \
             patch("agent_bridge.orchestration.config.load", return_value=SimpleNamespace(state_root=self.sb.state)), \
             patch("agent_bridge.orchestration.autoroute.load_policy", return_value=SimpleNamespace(reserved_models=("TERRA",))):
            self.assertEqual(self.state(catalog("gpt-6-terra"))["reason"], "no_eligible_replacement")
        self.assertEqual(self.state({"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "low"}]}]})["reason"], "no_eligible_replacement")
        model_activation.activate(self.sb.state, lane="consultation", peer="codex", configured_model="gpt-5-terra", effort="high", active_model="gpt-6-terra", trigger="retirement", qualification_key="test")
        self.assertEqual(self.state(catalog("gpt-6-terra"))["state"], "ok")
        self.assertEqual(check(catalog("gpt-6-terra"))["status"], "ok")

    def test_persisted_hold_fails_before_attempt_and_is_scoped(self):
        state = drift._record_retirement(self.cfg, catalog("gpt-6-sol"), self.sb.root, None)
        self.assertEqual(state["state"], "held")
        self.assertTrue(model_retirement.held(self.sb.state, configured_model="gpt-5-terra", effort="high"))
        self.assertFalse(model_retirement.held(self.sb.state, configured_model="gpt-5-terra", effort="low"))
        self.assertFalse(model_retirement.held(self.sb.state, configured_model="other", effort="high"))
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, job: {"job_id": job, "conversation_id": cid}):
            started = self.sb.consult("claude")
        with patch.object(worker, "_run_peer") as run:
            worker.execute(self.cfg.job_dir(started["job_id"]))
        run.assert_not_called()
        status = registry.read_status(self.cfg, started["job_id"])
        self.assertEqual((status["error_category"], status["attempts"]), ("peer_model_unavailable", 0))
        self.assertEqual(len(store.read_json(drift.paths(self.sb.root)["attention"])["attention"]), 1)
        drift._record_retirement(self.cfg, None, self.sb.root, None)
        self.assertFalse(model_retirement.held(self.sb.state, configured_model="gpt-5-terra", effort="high"))

    def test_candidate_is_trusted_and_scoped(self):
        drift._record_retirement(self.cfg, catalog("gpt-6-terra"), self.sb.root, None)
        args = dict(configured_model="gpt-5-terra", effort="high")
        self.assertEqual(model_retirement.candidate(self.sb.state, **args), "gpt-6-terra")
        self.assertIsNone(model_retirement.candidate(self.sb.state, **(args | {"effort": "low"})))
        self.assertIsNone(model_retirement.candidate(self.sb.state, **(args | {"configured_model": "other"})))
        path = Path(self.sb.state, "model-retirement.json")
        if os.name != "nt":
            path.chmod(0o666)
            self.assertIsNone(model_retirement.candidate(self.sb.state, **args))

    def test_disabled_qualification_holds_even_with_consent(self):
        with patch("agent_bridge.qualification.enabled", return_value=False):
            self.assertEqual(self.state(catalog("gpt-6-terra")),
                             {"state": "held", "reason": "consent_missing"})

    def test_held_does_not_report_cli_default_when_pinned(self):
        # The CLI default comes from the user's config.toml, which every
        # bridge Codex call ignores (--ignore-user-config), so it is not a
        # reason to hold anything while a model is pinned.
        with patch.object(drift, "_model_catalog", return_value=catalog("gpt-6-sol")):
            result = drift._model_check("fake", configured_model="gpt-5-terra", configured_effort="high",
                                        default_model="missing-default", bridge=self.cfg, home=self.sb.root)
        self.assertIn("no eligible replacement", result["reason"].lower())
        self.assertNotIn("missing-default", result["reason"])

    def test_held_reports_unsupported_effort(self):
        value = {"models": [{"slug": "gpt-5-terra", "supported_reasoning_levels": [{"effort": "low"}]}]}
        with patch.object(drift, "_model_catalog", return_value=value), \
             patch.object(drift, "_record_retirement", return_value={"state": "held", "reason": "settings_refused"}):
            result = drift._model_check("fake", configured_model="gpt-5-terra", configured_effort="high",
                                        default_model="missing-default", bridge=self.cfg, home=self.sb.root)
        self.assertNotIn("missing-default", result["reason"])
        self.assertIn("does not support reasoning effort high", result["reason"])

    def test_attention_is_confined_to_supplied_home(self):
        with tempfile.TemporaryDirectory() as other:
            with patch.dict(os.environ, {"HOME": other}):
                drift.append_attention(self.sb.root, "test item")
                drift.append_attention(self.sb.root, "test item")
            self.assertEqual(store.read_json(drift.paths(self.sb.root)["attention"])["attention"], ["test item"])
            self.assertFalse(Path(other, ".agent-bridge").exists())


if __name__ == "__main__":
    unittest.main()
