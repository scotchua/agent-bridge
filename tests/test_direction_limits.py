"""Direction-scoped admission accounting."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_bridge import registry


class DirectionConcurrencyTests(unittest.TestCase):
    def test_counts_direction_and_legacy_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('legacy', 'gemini_claude', 'gemini_codex'):
                (root / name).touch()
            class Config:
                def state(self, name):
                    return str(root)
            statuses = {
                'legacy': {'peer': 'claude'},
                'gemini_claude': {'caller': 'gemini', 'peer': 'claude'},
                'gemini_codex': {'caller': 'gemini', 'peer': 'codex'},
            }
            with patch.object(registry, '_job_still_running', return_value=True), patch.object(
                registry, 'read_status', side_effect=lambda cfg, job: statuses[job]
            ):
                cfg = Config()
                self.assertEqual(registry.count_active(cfg), 3)
                for caller, peer in (('codex', 'claude'), ('gemini', 'claude'), ('gemini', 'codex')):
                    self.assertEqual(registry.count_active(cfg, caller=caller, peer=peer), 1)
                self.assertEqual(registry.count_active(cfg, caller='claude', peer='codex'), 0)

class DirectionReportingTests(unittest.TestCase):
    def test_local_first_report_separates_callers_and_legacy(self):
        import argparse
        import contextlib
        import io
        from agent_bridge import admin
        rows = [
            {'peer': 'claude', 'local_first': {'bypass': 'needs_judgment'}},
            {'caller': 'gemini', 'peer': 'claude', 'local_first': {'digest_receipt_id': 'id'}},
            {'caller': 'gemini', 'peer': 'codex', 'local_first': {'bypass': 'local_unavailable'}},
        ]
        with patch.object(admin, '_reporting_rows', return_value=rows):
            for caller, peer, expected, excluded in (
                ('codex', 'claude', 'needs_judgment', 'digest_receipt_id'),
                ('gemini', 'claude', 'digest_receipt_id', 'needs_judgment'),
                ('gemini', 'codex', 'local_unavailable', 'digest_receipt_id'),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    admin.cmd_local_first(None, argparse.Namespace(caller=caller, peer=peer))
                self.assertIn(expected, out.getvalue())
                self.assertNotIn(excluded, out.getvalue())


class DirectionHoldsAndSpendTests(unittest.TestCase):
    def setUp(self) -> None:
        from agent_bridge import claude_token
        self._orig_reader = claude_token._reader
        claude_token._reader = lambda: None
        from harness import Sandbox
        self.sb = Sandbox(limits={"max_concurrent_jobs": 3, "max_concurrent_jobs_per_direction": 1})
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        from agent_bridge import claude_token
        claude_token._reader = self._orig_reader
        self.sb.cleanup()

    def test_cross_direction_concurrency_through_broker_start(self) -> None:
        from agent_bridge import broker, registry
        from agent_bridge.errors import BrokerError, ErrorCategory
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, jid: {"ok": True, "job_id": jid, "conversation_id": cid, "peer": peer}):
            j_codex = broker.start(self.sb.cfg, "codex", {"prompt": "one", "source_classification": "synthetic"})
            with self.assertRaises(BrokerError) as caught:
                broker.start(self.sb.cfg, "codex", {"prompt": "two", "source_classification": "synthetic"})
            self.assertEqual(caught.exception.category, ErrorCategory.CONCURRENCY_LIMIT)

            j_gem_claude = broker.start(self.sb.cfg, "gemini", {"prompt": "three", "source_classification": "synthetic"}, peer="claude")
            j_gem_codex = broker.start(self.sb.cfg, "gemini", {"prompt": "four", "source_classification": "synthetic"}, peer="codex")
            self.assertTrue(j_codex["ok"] and j_gem_claude["ok"] and j_gem_codex["ok"])
            with self.assertRaises(BrokerError) as caught2:
                broker.start(self.sb.cfg, "gemini", {"prompt": "five", "source_classification": "synthetic"}, peer="claude")
            self.assertEqual(caught2.exception.category, ErrorCategory.CONCURRENCY_LIMIT)
            self.assertEqual(registry.count_active(self.sb.cfg), 3)

    def test_global_concurrency_cap_still_spans_every_direction(self) -> None:
        from agent_bridge import broker, registry
        from agent_bridge.errors import BrokerError, ErrorCategory
        self.sb.cfg.raw["limits"]["max_concurrent_jobs"] = 2
        self.sb.cfg.raw["limits"].pop("max_concurrent_jobs_per_direction", None)
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, jid: {"ok": True, "job_id": jid, "conversation_id": cid, "peer": peer}):
            broker.start(self.sb.cfg, "codex", {"prompt": "one", "source_classification": "synthetic"})
            broker.start(self.sb.cfg, "gemini", {"prompt": "two", "source_classification": "synthetic"}, peer="codex")
            for caller, peer in (("claude", None), ("gemini", "claude"), ("codex", None)):
                with self.assertRaises(BrokerError) as caught:
                    broker.start(self.sb.cfg, caller, {"prompt": "three", "source_classification": "synthetic"}, peer=peer)
                self.assertEqual(caught.exception.category, ErrorCategory.CONCURRENCY_LIMIT)
            self.assertEqual(registry.count_active(self.sb.cfg), 2)

    def test_cross_direction_consultation_hold_refresh_and_legacy(self) -> None:
        from agent_bridge import broker, consultation_hold, registry, store
        with patch.object(consultation_hold, "allowed", return_value=True), \
             patch.object(consultation_hold, "schedule_waiter"):
            self.sb.env(FAKE_CLAUDE_VERSION="2.9.9 (Claude Code)")
            gem_hold = broker.start(self.sb.cfg, "gemini", {"prompt": "held gem", "source_classification": "synthetic"}, peer="claude")
            codex_hold = broker.start(self.sb.cfg, "codex", {"prompt": "held codex", "source_classification": "synthetic"})
            self.assertEqual(gem_hold["status"], "waiting_on_dependency:claude:consultation")
            self.assertEqual(codex_hold["status"], "waiting_on_dependency:claude:consultation")

            # Add a legacy held status lacking caller to verify legacy fallback reads as codex->claude.
            legacy_job = "00000000-0000-4000-8000-000000000123"
            legacy_cid = "00000000-0000-4000-8000-000000000456"
            legacy_dir = store.secure_mkdir(self.sb.cfg.job_dir(legacy_job))
            store.atomic_write_json(str(Path(legacy_dir) / "request.json"), {
                "job_id": legacy_job, "conversation_id": legacy_cid, "peer": "claude",
                "prompt": "legacy", "source_classification": "synthetic", "submission_order": 99,
            })
            registry.write_status(self.sb.cfg, legacy_job, "waiting_on_dependency:claude:consultation",
                                  conversation_id=legacy_cid, peer="claude", hold_order=99)

            self.sb.env(FAKE_CLAUDE_VERSION="2.1.229 (Claude Code)")
            with patch.object(consultation_hold, "_inventory", return_value={}), \
                 patch.object(consultation_hold, "consultation_admission") as adm, \
                 patch.object(consultation_hold, "_admitted", return_value=True), \
                 patch.object(broker, "_dispatch") as dispatch:
                adm.records.return_value = []
                consultation_hold.refresh(self.sb.cfg, caller="gemini", peer="claude")
                dispatched_jobs = [call.args[3] for call in dispatch.call_args_list]
                self.assertEqual(dispatched_jobs, [gem_hold["job_id"]])
                self.assertEqual(registry.read_status(self.sb.cfg, codex_hold["job_id"])["status"],
                                 "waiting_on_dependency:claude:consultation")
                self.assertEqual(registry.read_status(self.sb.cfg, legacy_job)["status"],
                                 "waiting_on_dependency:claude:consultation")

                consultation_hold.refresh(self.sb.cfg, caller="codex", peer="claude")
                dispatched_jobs_2 = [call.args[3] for call in dispatch.call_args_list[1:]]
                self.assertEqual(set(dispatched_jobs_2), {codex_hold["job_id"], legacy_job})

    def test_cross_direction_spend_budget_and_reporting(self) -> None:
        import argparse
        import contextlib
        import io
        from agent_bridge import admin, broker, store
        from agent_bridge.backends import claude_backend
        self.sb.cfg.raw["peers"]["claude"]["max_budget_usd"] = 0.5
        self.sb.cfg.raw["peers"]["claude"]["max_budget_usd_by_caller"] = {"gemini": 0.25}
        store.atomic_write_json(self.sb.config_path, self.sb.cfg.raw)

        gem_argv = claude_backend.build_argv(self.sb.cfg, {}, "sid-1", False, caller="gemini")
        codex_argv = claude_backend.build_argv(self.sb.cfg, {}, "sid-2", False, caller="codex")
        self.assertEqual(gem_argv[gem_argv.index("--max-budget-usd") + 1], "0.25")
        self.assertEqual(codex_argv[codex_argv.index("--max-budget-usd") + 1], "0.5")

        started_g = broker.start(self.sb.cfg, "gemini", {"prompt": "budget gem", "source_classification": "synthetic"}, peer="claude")
        self.sb.wait(started_g["job_id"])
        prov_g = self.sb.provenance(started_g["job_id"])
        self.assertEqual(prov_g["direction"], "gemini->claude")
        self.assertEqual(prov_g["peer_max_budget_usd"], 0.25)

        started_c = broker.start(self.sb.cfg, "codex", {"prompt": "budget codex", "source_classification": "synthetic"})
        self.sb.wait(started_c["job_id"])
        prov_c = self.sb.provenance(started_c["job_id"])
        self.assertEqual(prov_c["direction"], "codex->claude")
        self.assertEqual(prov_c["peer_max_budget_usd"], 0.5)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            admin.cmd_reporting(self.sb.cfg, argparse.Namespace(peer="claude", caller="gemini", min_sample=30))
        self.assertIn("peer=claude             1", out.getvalue())
        self.assertIn("caller=gemini", out.getvalue())

        # Legacy reporting row without caller counts under codex->claude, not gemini->claude.
        rows = [
            {"peer": "claude", "peer_model_reported": True, "peer_cost_reported": True, "peer_observed_version": "2.1.229", "resume": False},
            {"caller": "gemini", "peer": "claude", "peer_model_reported": True, "peer_cost_reported": True, "peer_observed_version": "2.1.229", "resume": False},
        ]
        with patch.object(admin, "_reporting_rows", return_value=rows):
            out_legacy = io.StringIO()
            with contextlib.redirect_stdout(out_legacy):
                admin.cmd_reporting(self.sb.cfg, argparse.Namespace(peer="claude", caller="codex", min_sample=30))
            self.assertIn("peer=claude             1", out_legacy.getvalue())


if __name__ == '__main__':
    unittest.main()
