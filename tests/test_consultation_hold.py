"""Offline coverage of durable consultation holds."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import broker, consultation_hold, drift, packaged, preflight, qualification, registry, store, worker
from agent_bridge.errors import BrokerError, ErrorCategory


class ConsultationHoldTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = mock.patch.dict(os.environ, {"HOME": self.home.name})
        self.env.start(); self.addCleanup(self.env.stop)
        self.sb = Sandbox(limits={"max_concurrent_jobs": 10})
        self.addCleanup(self.sb.cleanup)
        self.candidate = {"executables": {"codex": {"path": self.sb.cfg.peer("codex")["executable"],
                          "version": "codex-cli 0.147.0", "sha256": "a" * 64}}}
        self.inventory = mock.patch.object(consultation_hold, "_inventory", side_effect=lambda cfg: self.candidate)
        self.inventory.start(); self.addCleanup(self.inventory.stop)
        self.scheduler = mock.patch.object(consultation_hold, "schedule", return_value={"started": True})
        self.schedule = self.scheduler.start(); self.addCleanup(self.scheduler.stop)
        self.enable = mock.patch.object(qualification, "enabled", return_value=True)
        self.enable.start(); self.addCleanup(self.enable.stop)
        self.packaged = mock.patch.object(packaged, "enabled", return_value=False)
        self.packaged.start(); self.addCleanup(self.packaged.stop)

    def start_held(self):
        with mock.patch.object(preflight, "check_peer", side_effect=BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH)):
            return self.sb.consult("claude")

    def activate(self):
        ident = qualification.identity("codex", self.candidate)["identity"]
        store.atomic_write_json(os.path.join(self.sb.state, "consultation-admissions.json"), [{
            "peer": "codex", "realpath": ident["path"], "version": ident["version"],
            "sha256": ident["sha256"], "qualification_key": qualification.key("codex", self.candidate)}])

    def test_restart_supersession_order_and_cancel(self):
        first, second, cancelled = [self.start_held() for _ in range(3)]
        self.assertTrue(first["status"].startswith("waiting_on_dependency:"))
        self.assertEqual(broker.cancel(self.sb.cfg, "claude", {"job_id": cancelled["job_id"]})["status"], "cancelled")
        self.activate()  # A is superseded before the next poll.
        self.candidate["executables"]["codex"]["sha256"] = "b" * 64
        cfg = type(self.sb.cfg)(self.sb.cfg.raw, self.sb.cfg.path)
        pending = broker.poll(cfg, "claude", {"job_id": first["job_id"]})
        self.assertTrue(pending["status"].startswith("waiting_on_dependency:"))
        self.activate()
        order = []
        def dispatch(cfg, peer, conversation_id, job_id):
            order.append(job_id)
            registry.write_status(cfg, job_id, "complete")
            return {}
        with mock.patch.object(preflight, "check_peer", return_value={}), mock.patch.object(broker, "_dispatch", side_effect=dispatch):
            result = broker.poll(cfg, "claude", {"job_id": second["job_id"]})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(order, [first["job_id"], second["job_id"]])
        self.assertEqual(registry.read_status(cfg, cancelled["job_id"])["status"], "cancelled")

    def test_two_waiters_share_the_existing_single_flight(self):
        self.scheduler.stop()
        with mock.patch.dict(os.environ, {drift.NO_AUTO_REQUALIFY_ENV: "0"}), \
             mock.patch.object(drift.subprocess, "Popen", return_value=type("Child", (), {"pid": os.getpid()})()) as spawn:
            self.start_held()
            self.start_held()
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(qualification.flight(self.home.name)["components"], ["codex"])
        self.assertEqual(qualification._read_state(self.home.name, qualification.key("codex", self.candidate))["attempts"], 1)

    def test_worker_mismatch_becomes_durable_hold(self):
        job = self.start_held()
        job_id = job["job_id"]
        registry.write_status(self.sb.cfg, job_id, "queued", worker_pid=None)
        with mock.patch.object(worker, "load_config", return_value=self.sb.cfg), \
             mock.patch.object(preflight, "check_peer", side_effect=BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH)):
            self.assertEqual(worker.execute(self.sb.cfg.job_dir(job_id)), 0)
        status = registry.reconcile(self.sb.cfg, job_id)
        self.assertEqual(status["status"], "waiting_on_dependency:codex:consultation")
        self.assertEqual(status["attempts"], 0)
        self.assertIsNone(status["worker_pid"])

    def test_broker_restart_during_launch_returns_job_to_hold(self):
        job = self.start_held()
        job_id = job["job_id"]
        held = registry.read_status(self.sb.cfg, job_id)
        registry.write_status(self.sb.cfg, job_id, "queued", worker_pid=None,
                              resuming_from_hold=True, hold_order=held["hold_order"],
                              hold_remaining=held["hold_remaining"])
        path = os.path.join(self.sb.cfg.job_dir(job_id), "status.json")
        os.utime(path, (1, 1))
        recovered = registry.reconcile(self.sb.cfg, job_id)
        self.assertEqual(recovered["status"], "waiting_on_dependency:codex:consultation")
        with mock.patch.object(worker, "load_config", return_value=self.sb.cfg), \
             mock.patch.object(worker, "_run_peer") as run:
            self.assertEqual(worker.execute(self.sb.cfg.job_dir(job_id)), 1)
        run.assert_not_called()
        self.assertEqual(registry.read_status(self.sb.cfg, job_id)["status"], recovered["status"])

    def test_release_runs_normal_worker_after_restart(self):
        job = self.start_held()
        executable = self.candidate["executables"]["codex"]["path"]
        self.candidate["executables"]["codex"]["sha256"] = store.sha256_file(executable)
        self.activate()
        cfg = type(self.sb.cfg)(self.sb.cfg.raw, self.sb.cfg.path)
        broker.poll(cfg, "claude", {"job_id": job["job_id"]})
        final = self.sb.wait(job["job_id"], timeout=15)
        self.assertEqual(final["status"], "complete", final)
        self.assertTrue(broker.read(cfg, "claude", {"job_id": job["job_id"]})["ok"])

    def test_exhausted_fails_all_waiters_and_one_attention(self):
        jobs = [self.start_held() for _ in range(2)]
        self.schedule.side_effect = lambda cfg, peer, candidate=None: (
            qualification.report_refusal(self.home.name, peer, self.candidate, "daily_budget_exhausted")
            and {"reason": "daily_budget_exhausted"}) or {"reason": "daily_budget_exhausted"}
        broker.poll(self.sb.cfg, "claude", {"job_id": jobs[0]["job_id"]})
        for job in jobs:
            state = registry.read_status(self.sb.cfg, job["job_id"])
            self.assertEqual((state["status"], state["error_category"]), ("failed", ErrorCategory.PREFLIGHT_VERSION_MISMATCH.value))
        self.assertEqual(len(qualification.attention(self.home.name, ["codex"], self.candidate)), 1)

    def test_not_allowed_fails_immediately(self):
        for pack, enabled in [(True, True), (False, False)]:
            with mock.patch.object(packaged, "enabled", return_value=pack), mock.patch.object(qualification, "enabled", return_value=enabled):
                with self.assertRaises(BrokerError) as raised:
                    self.start_held()
                self.assertEqual(raised.exception.category, ErrorCategory.PREFLIGHT_VERSION_MISMATCH)


    def test_launches_are_outside_admission_gate(self):
        from contextlib import contextmanager
        job = self.start_held()
        gate = registry.admission_gate
        locked = []
        @contextmanager
        def probe(cfg):
            with gate(cfg):
                locked.append(True)
                try:
                    yield
                finally:
                    locked.pop()
        def schedule(*args, **kwargs):
            self.assertFalse(locked)
            return {"started": True}
        with mock.patch.object(registry, "admission_gate", probe), mock.patch.object(consultation_hold, "schedule", side_effect=schedule):
            consultation_hold.refresh(self.sb.cfg)
            self.activate()
            def dispatch(*args):
                self.assertFalse(locked)
                registry.write_status(self.sb.cfg, job["job_id"], "complete")
            with mock.patch.object(preflight, "check_peer", return_value={}), mock.patch.object(broker, "_dispatch", side_effect=dispatch):
                consultation_hold.refresh(self.sb.cfg)

    def test_unreadable_admissions_fails_all_and_reports_once(self):
        jobs = [self.start_held() for _ in range(2)]
        with mock.patch("agent_bridge.consultation_admission.records", side_effect=OSError("unreadable")):
            consultation_hold.refresh(self.sb.cfg)
            consultation_hold.refresh(self.sb.cfg)
        for job in jobs:
            status = registry.read_status(self.sb.cfg, job["job_id"])
            self.assertEqual((status["status"], status["error_category"]), ("failed", "preflight_version_mismatch"))
        items = qualification.attention(self.home.name, ["codex"], self.candidate)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["reason"], "admissions_unreadable")

    def test_packaged_consent_and_one_time_notice(self):
        from agent_bridge import requalify_consent, mcp_server
        with mock.patch.object(packaged, "enabled", return_value=True), mock.patch.object(preflight, "check_peer", side_effect=BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH)):
            server = mcp_server.Server("claude", self.sb.cfg)
            args = {"name": "codex_start", "arguments": {"prompt": "test", "source_classification": "internal"}}
            first = server.call_tool(args)["structuredContent"]
            second = server.call_tool(args)["structuredContent"]
            self.assertIn("Run setup once", first["error_hint"])
            self.assertNotIn("Run setup once", second["error_hint"])
            requalify_consent.record(self.sb.cfg, True)
            self.assertTrue(consultation_hold.allowed(self.sb.cfg))
            self.assertTrue(server.call_tool(args)["structuredContent"]["status"].startswith("waiting_on_dependency:"))

    def test_packaged_granted_update_qualifies_and_completes(self):
        from agent_bridge import requalify_consent
        requalify_consent.record(self.sb.cfg, True)
        self.sb.cfg.raw["peers"]["codex"]["allowed_versions"] = ["codex-cli old"]
        store.atomic_write_json(self.sb.config_path, self.sb.cfg.raw)
        self.candidate["executables"]["codex"]["sha256"] = store.sha256_file(self.candidate["executables"]["codex"]["path"])
        contracts = qualification.identity("codex", self.candidate)["contract"]
        outcomes = {lane: {"admissible": True, "unprovable": [], "contract": contract} for lane, contract in contracts.items()}
        report = {"requalified": ["codex"], "inventory": self.candidate, "ok": True, "changed": ["codex"], "needs_you": [],
                  "checks": {"codex": {"matrix": outcomes["codex_execution"]}}}
        with mock.patch.object(packaged, "enabled", return_value=True):
            job = self.start_held()
            self.assertTrue(qualification.reserve(self.home.name, ["codex"], self.candidate)["started"])
            with mock.patch.object(drift, "doctor", return_value=report), mock.patch.object(drift, "_bridge", return_value=self.sb.cfg), \
                 mock.patch.object(drift, "_consultation_matrix", return_value=outcomes["codex_consultation"]) as consultation, \
                 mock.patch.object(drift, "inventory", return_value=self.candidate), \
                 mock.patch("agent_bridge.orchestration.config.load", side_effect=ValueError):
                result = drift.automatic_requalify_child(home=self.home.name)
            self.assertEqual(result["automatic_passed"], ["codex"])
            consultation.assert_called_once()
            broker.poll(self.sb.cfg, "claude", {"job_id": job["job_id"]})
            self.assertEqual(self.sb.wait(job["job_id"], timeout=15)["status"], "complete")
            self.assertEqual(self.sb.cfg.peer("codex")["allowed_versions"], ["codex-cli old"])

    def test_declined_has_no_notice_or_hold(self):
        from agent_bridge import requalify_consent, mcp_server
        requalify_consent.record(self.sb.cfg, False)
        with mock.patch.object(packaged, "enabled", return_value=True), mock.patch.object(preflight, "check_peer", side_effect=BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH)):
            server = mcp_server.Server("claude", self.sb.cfg)
            payload = server.call_tool({"name": "codex_start", "arguments": {"prompt": "test", "source_classification": "internal"}})["structuredContent"]
            self.assertNotIn("Run setup once", payload["error_hint"])
            self.assertFalse(consultation_hold.allowed(self.sb.cfg))


if __name__ == "__main__":
    unittest.main()
