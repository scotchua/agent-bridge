"""Offline decisions for jobs waiting on a Codex model qualification."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import broker, consultation_hold, drift, model_activation, model_qualification, model_retirement, qualification, registry, store, worker


class ModelHoldDecisionTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = patch.dict(os.environ, {"HOME": self.home.name, drift.NO_DESKTOP_ALERTS_ENV: "1"})
        env.start(); self.addCleanup(env.stop)
        self.sb = Sandbox(**{"codex.model": "gpt-5-terra", "codex.reasoning_effort": "high"})
        self.addCleanup(self.sb.cleanup)
        self.cfg = self.sb.cfg
        self.inv = {"executables": {"codex": {"path": self.cfg.peer("codex")["executable"], "version": "test", "sha256": "a" * 64}}}
        for target, value in [("agent_bridge.consultation_hold._inventory", self.inv),
                              ("agent_bridge.qualification.enabled", True),
                              ("agent_bridge.packaged.enabled", False)]:
            item = patch(target, return_value=value); item.start(); self.addCleanup(item.stop)
        model_retirement.write(self.sb.state, configured_model="gpt-5-terra", effort="high", state={"state": "candidate", "model": "gpt-6-terra"})

    def hold(self):
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, jid: {"job_id": jid, "conversation_id": cid}), patch.object(consultation_hold, "schedule", return_value={"started": True}), patch.object(worker, "load_config", return_value=self.cfg):
            job = self.sb.consult("claude")
            worker.execute(self.cfg.job_dir(job["job_id"]))
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "waiting_on_model:codex:consultation")
        return job

    def outcome(self, passed):
        scoped = drift._model_qualification_inventory(self.cfg, self.inv)
        key = qualification.key("codex_model", scoped)
        model_qualification.write(self.sb.state, configured_model="gpt-5-terra", effort="high", candidate_model="gpt-6-terra", passed=passed, qualification_key=key)
        return key

    def test_pass_releases_in_order(self):
        jobs = [self.hold(), self.hold()]
        key = self.outcome(True)
        catalog = {"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", return_value=catalog), patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        self.assertEqual([call.args[3] for call in dispatch.call_args_list], [job["job_id"] for job in jobs])
        record = model_activation._read(self.sb.state)[0]
        self.assertEqual((record["active_model"], record["qualification_key"]), ("gpt-6-terra", key))
        self.assertEqual([registry.read_status(self.cfg, j["job_id"])["status"] for j in jobs], ["queued", "queued"])

    def test_failed_and_ineligible_fail_closed(self):
        for passed in (False, True):
            with self.subTest(passed=passed):
                job = self.hold(); self.outcome(passed)
                with patch.object(drift, "_model_catalog", return_value={"models": []}), patch.object(broker, "_dispatch") as dispatch:
                    consultation_hold.refresh(self.cfg)
                status = registry.read_status(self.cfg, job["job_id"])
                self.assertEqual((status["status"], status["error_category"], status["attempts"]), ("failed", "peer_model_unavailable", 0))
                dispatch.assert_not_called()
                self.assertIsNone(registry.load_conversation(self.cfg, job["conversation_id"])["active_job_id"])
                self.assertTrue(model_retirement.held(self.sb.state, configured_model="gpt-5-terra", effort="high"))
                for name in ("model-qualification-outcome.json", "model-qualification-failures.json"):
                    Path(self.sb.state, name).unlink(missing_ok=True)
                model_retirement.write(self.sb.state, configured_model="gpt-5-terra", effort="high", state={"state": "candidate", "model": "gpt-6-terra"})

    def test_refusal_and_single_flight(self):
        job = self.hold()
        with patch.object(consultation_hold, "schedule", return_value={"started": False, "reason": "single_flight"}):
            consultation_hold.refresh(self.cfg)
        self.assertTrue(registry.is_held(registry.read_status(self.cfg, job["job_id"])["status"]))
        with patch.object(consultation_hold, "schedule", return_value={"started": False, "reason": "spawn_failed"}):
            consultation_hold.refresh(self.cfg)
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["error_category"], "peer_model_unavailable")

    def test_changed_effort_requeues(self):
        job = self.hold(); self.outcome(True)
        self.cfg.raw["peers"]["codex"]["reasoning_effort"] = "low"
        store.atomic_write_json(self.sb.config_path, self.cfg.raw)
        with patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "queued")
        dispatch.assert_called_once()
        self.assertEqual(model_activation._read(self.sb.state), [])

    def test_each_refusal_fails_with_one_fixed_attention(self):
        reasons = ("disabled_by_environment", "foreign_config", "not_enabled", "consent_missing",
                   "attempts_exhausted", "daily_budget_exhausted", "backoff", "spawn_failed",
                   "inventory_unavailable", "state_unavailable")
        for reason in reasons:
            with self.subTest(reason=reason):
                job = self.hold()
                with patch.object(consultation_hold, "schedule", return_value={"started": False, "reason": reason}), \
                     patch.object(drift, "append_attention") as attention, patch.object(broker, "_dispatch") as dispatch:
                    consultation_hold.refresh(self.cfg)
                self.assertEqual(registry.read_status(self.cfg, job["job_id"])["error_category"], "peer_model_unavailable")
                message = "no_eligible_replacement" if reason == "attempts_exhausted" else "qualification_refused"
                attention.assert_called_once_with(self.home.name, drift._RETIREMENT_MESSAGES[message])
                dispatch.assert_not_called()

    def test_passed_candidate_rechecked_against_exclusion(self):
        job = self.hold(); self.outcome(True)
        catalog = {"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", return_value=catalog), \
             patch("agent_bridge.model_resolver.load_resolver_settings", return_value=(frozenset({"gpt-6-terra"}), {})), \
             patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["error_category"], "peer_model_unavailable")
        self.assertEqual(model_activation._read(self.sb.state), [])
        dispatch.assert_not_called()

    def test_passed_candidate_rechecked_against_reserved_tokens(self):
        from types import SimpleNamespace
        job = self.hold(); self.outcome(True)
        catalog = {"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", return_value=catalog), \
             patch.object(drift, "discover_config", return_value="synthetic"), \
             patch("agent_bridge.orchestration.config.load", return_value=SimpleNamespace(state_root=self.sb.state)), \
             patch("agent_bridge.orchestration.autoroute.load_policy", return_value=SimpleNamespace(reserved_models=("terra",))), \
             patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["error_category"], "peer_model_unavailable")
        self.assertEqual(model_activation._read(self.sb.state), [])
        dispatch.assert_not_called()

    def test_changed_candidate_requeues_without_activation(self):
        job = self.hold(); self.outcome(True)
        model_retirement.write(self.sb.state, configured_model="gpt-5-terra", effort="high",
                               state={"state": "candidate", "model": "gpt-7-terra"})
        with patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "queued")
        self.assertEqual(model_activation._read(self.sb.state), [])
        dispatch.assert_called_once()

    def test_disappeared_candidate_cannot_run_retired_model(self):
        job = self.hold()
        model_retirement.write(self.sb.state, configured_model="gpt-5-terra", effort="high", state={"state": "unknown"})
        with patch.object(broker, "_dispatch"):
            consultation_hold.refresh(self.cfg)
        with patch.object(worker, "load_config", return_value=self.cfg), patch.object(worker, "_run_peer") as run:
            worker.execute(self.cfg.job_dir(job["job_id"]))
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["error_category"], "peer_model_unavailable")
        run.assert_not_called()

    def test_unreadable_catalog_retries_then_activates(self):
        job = self.hold(); self.outcome(True)
        before = model_retirement.candidate(self.sb.state, configured_model="gpt-5-terra", effort="high")
        catalog = {"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", side_effect=[None, catalog]), \
             patch.object(drift, "append_attention") as attention, patch.object(broker, "_dispatch") as dispatch, \
             patch.object(model_activation, "record_failure") as failure:
            consultation_hold.refresh(self.cfg)
            self.assertTrue(registry.is_held(registry.read_status(self.cfg, job["job_id"])["status"]))
            self.assertEqual(model_retirement.candidate(self.sb.state, configured_model="gpt-5-terra", effort="high"), before)
            attention.assert_not_called(); failure.assert_not_called(); dispatch.assert_not_called()
            consultation_hold.refresh(self.cfg)
            dispatch.assert_called_once(); failure.assert_not_called()
        self.assertEqual(model_activation._read(self.sb.state)[0]["active_model"], "gpt-6-terra")

    def test_recheck_ok_and_different_candidate_requeue(self):
        for state in ({"state": "ok"}, {"state": "candidate", "model": "gpt-7-terra"}):
            with self.subTest(state=state):
                job = self.hold(); self.outcome(True)
                with patch.object(drift, "_model_catalog", return_value={"models": []}), \
                     patch.object(drift, "model_retirement_state", return_value=state), \
                     patch.object(model_activation, "record_failure") as failure, patch.object(broker, "_dispatch") as dispatch:
                    consultation_hold.refresh(self.cfg)
                failure.assert_not_called(); dispatch.assert_called_once()
                self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "queued")
                self.assertEqual(model_activation._read(self.sb.state), [])
                model_retirement.write(self.sb.state, configured_model="gpt-5-terra", effort="high", state={"state": "candidate", "model": "gpt-6-terra"})

    def test_recheck_refusals_preserve_candidate(self):
        for reason in ("consent_missing", "settings_refused"):
            with self.subTest(reason=reason):
                job = self.hold(); self.outcome(True)
                with patch.object(drift, "_model_catalog", return_value={"models": []}), \
                     patch.object(drift, "model_retirement_state", return_value={"state": "held", "reason": reason}), \
                     patch.object(drift, "append_attention") as attention, patch.object(model_activation, "record_failure") as failure:
                    consultation_hold.refresh(self.cfg)
                self.assertEqual(registry.read_status(self.cfg, job["job_id"])["error_category"], "peer_model_unavailable")
                attention.assert_called_once_with(self.home.name, drift._RETIREMENT_MESSAGES[reason]); failure.assert_not_called()
                self.assertEqual(model_retirement.candidate(self.sb.state, configured_model="gpt-5-terra", effort="high"), "gpt-6-terra")

    def test_expired_unknown_and_single_flight(self):
        for passed in (True, False):
            with self.subTest(passed=passed):
                job = self.hold()
                if passed:
                    self.outcome(True)
                else:
                    Path(self.sb.state, "model-qualification-outcome.json").unlink(missing_ok=True)
                status = registry.read_status(self.cfg, job["job_id"])
                registry.write_status(self.cfg, job["job_id"], status["status"], hold_started_at=0, hold_remaining=1,
                                      hold_order=status["hold_order"], hold_model_scope=status["hold_model_scope"])
                with patch.object(drift, "_model_catalog", return_value=None), \
                     patch.object(consultation_hold, "schedule", return_value={"started": False, "reason": "single_flight"}), \
                     patch.object(drift, "append_attention") as attention, patch.object(model_activation, "record_failure") as failure:
                    consultation_hold.refresh(self.cfg)
                status = registry.read_status(self.cfg, job["job_id"])
                self.assertEqual((status["status"], status["error_category"], status["attempts"]), ("failed", "peer_model_unavailable", 0))
                self.assertIsNone(registry.load_conversation(self.cfg, job["conversation_id"])["active_job_id"])
                attention.assert_called_once_with(self.home.name, drift._RETIREMENT_MESSAGES["qualification_refused"]); failure.assert_not_called()

    def test_reconcile_restores_model_hold_metadata(self):
        job = self.hold(); self.outcome(True)
        with patch.object(drift, "_model_catalog", return_value={"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}), patch.object(broker, "_dispatch"):
            consultation_hold.refresh(self.cfg)
        queued = registry.read_status(self.cfg, job["job_id"])
        with patch.object(registry, "claim_grace", return_value=0), patch.object(registry, "pid_alive", return_value=False):
            restored = registry.reconcile(self.cfg, job["job_id"])
        self.assertEqual(restored["status"], "waiting_on_model:codex:consultation")
        self.assertEqual(restored["hold_model_scope"], queued["hold_model_scope"])
        self.assertEqual(restored["hold_started_at"], queued["hold_started_at"])

    def test_activated_jobs_dispatch_candidate_argv(self):
        job = self.hold(); self.outcome(True)
        catalog = {"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", return_value=catalog), patch.object(broker, "_dispatch"):
            consultation_hold.refresh(self.cfg)
        with patch.object(worker, "load_config", return_value=self.cfg):
            worker.execute(self.cfg.job_dir(job["job_id"]))
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "complete")
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, jid: {"job_id": jid, "conversation_id": cid}):
            later = self.sb.consult("claude")
        with patch.object(worker, "load_config", return_value=self.cfg):
            worker.execute(self.cfg.job_dir(later["job_id"]))
        self.assertEqual(registry.read_status(self.cfg, later["job_id"])["status"], "complete")
        for item in (job, later):
            argv = store.read_json(os.path.join(self.cfg.job_dir(item["job_id"]), "attempts", "1", "argv.json"))
            self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-terra")

    def test_configured_model_returned_runs_configured_model(self):
        job = self.hold(); self.outcome(True)
        catalog = {"models": [{"slug": "gpt-5-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", return_value=catalog), \
             patch.object(model_activation, "record_failure") as failure, patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        failure.assert_not_called(); dispatch.assert_called_once()
        with patch.object(worker, "load_config", return_value=self.cfg):
            worker.execute(self.cfg.job_dir(job["job_id"]))
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "complete")
        argv = store.read_json(os.path.join(self.cfg.job_dir(job["job_id"]), "attempts", "1", "argv.json"))
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-5-terra")

    def test_catalog_selects_different_candidate(self):
        job = self.hold(); self.outcome(True)
        catalog = {"models": [{"slug": "gpt-7-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with patch.object(drift, "_model_catalog", return_value=catalog), \
             patch.object(model_activation, "record_failure") as failure, patch.object(broker, "_dispatch") as dispatch:
            consultation_hold.refresh(self.cfg)
        failure.assert_not_called(); dispatch.assert_called_once()
        self.assertEqual(registry.read_status(self.cfg, job["job_id"])["status"], "queued")
        self.assertEqual(model_retirement.candidate(self.sb.state, configured_model="gpt-5-terra", effort="high"), "gpt-7-terra")
