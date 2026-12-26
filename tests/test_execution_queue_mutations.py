"""Offline boundary checks for the durable execution queue."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.orchestration import execution_queue as eq
from git_fixture import make_git_repo
import building_host  # noqa: E402

setUpModule = building_host.available


class QueueMutationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = make_git_repo(self.root / "invented-repo")
        self.brief = self.root / "brief.md"
        self.brief.write_text("Implement a synthetic ledger report", encoding="utf-8")
        self.queue = eq.ExecutionQueue(self.root / "queue", lambda request, path: {
            "returncode": 0, "harness_ok": True, "harness_status": "complete",
            "harness_verdict": "read"}, model_reserved=eq.reserve_nothing)

    def submit(self, **changes):
        values = {"caller": "claude", "provider": "codex", "repo": str(self.repo),
                  "brief": str(self.brief), "base": "HEAD", "classification": "synthetic",
                  "model": "invented-model", "effort": "medium", "item_id": "item-1",
                  "stage": "implement", "owner_id": "owner-1", "stage_revision": 1}
        values.update(changes)
        return self.queue.submit(**values)

    def submit_at(self, job_number, submitted_at, **changes):
        with mock.patch.object(eq, "random_hex_id", return_value=f"{job_number:032x}"), \
                mock.patch.object(self.queue, "clock", return_value=submitted_at):
            return self.submit(item_id=f"item-{job_number}", **changes)["job_id"]

    def test_run_once_claims_the_oldest_submission_first(self):
        oldest = self.submit_at(2, 100)
        newest = self.submit_at(1, 200)

        self.assertEqual(self.queue.run_once("worker-1")["job_id"], oldest)
        self.assertEqual(self.queue.run_once("worker-1")["job_id"], newest)

    def test_run_once_breaks_submission_time_ties_by_job_id(self):
        higher = self.submit_at(2, 100)
        lower = self.submit_at(1, 100)

        self.assertEqual(self.queue.run_once("worker-1")["job_id"], lower)
        self.assertEqual(self.queue.run_once("worker-1")["job_id"], higher)

    def test_run_once_claims_malformed_submission_times_after_valid_times(self):
        missing = object()
        malformed = []
        for job_number, value in enumerate((missing, True, "100", float("nan"),
                                            float("inf"), float("-inf")), start=1):
            job_id = self.submit_at(job_number, 100)
            path = self.queue.root / job_id / "receipt.json"
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if value is missing:
                del receipt["submitted_at"]
            else:
                receipt["submitted_at"] = value
            path.write_text(json.dumps(receipt), encoding="utf-8")
            malformed.append(job_id)
        valid = self.submit_at(20, 200)

        for expected in [valid, *malformed]:
            with self.subTest(job_id=expected):
                self.assertEqual(self.queue.run_once("worker-1")["job_id"], expected)

    def test_run_once_skips_an_older_dependency_hold(self):
        held = self.submit_at(2, 100)
        eligible = self.submit_at(1, 200, caller="codex", provider="claude",
                                  verify_argv=[["git", "status"]])
        self.queue.hold_dependencies({"codex": "capacity-pause"})

        self.assertEqual(self.queue.run_once("worker-1")["job_id"], eligible)
        self.assertEqual(self.queue.status(held)["state"], "queued")

    def test_run_once_reconciles_an_older_claim_and_preserves_its_submission_time(self):
        interrupted = self.submit_at(3, 100)
        next_job = self.submit_at(2, 200)
        newest = self.submit_at(1, 300)
        directory = self.queue.root / interrupted
        claim = directory / "claim.lock"
        claim.touch()
        eq._append_step(directory, "claimed", "commit", 150, 0)

        self.assertEqual(self.queue.run_once("worker-1")["job_id"], next_job)
        self.assertFalse(claim.exists())
        receipt = json.loads((directory / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["resume_count"], 1)
        self.assertEqual(receipt["submitted_at"], 100)
        self.assertEqual(self.queue.run_once("worker-1")["job_id"], interrupted)
        self.assertEqual(self.queue.run_once("worker-1")["job_id"], newest)

    def test_read_json_missing_file_has_named_refusal(self):
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "execution_receipt_unreadable"):
            eq._read_json(self.root / "absent.json")

    def test_executor_init_requires_absolute_harness_paths(self):
        relative = Path(os.path.relpath(ROOT / "src/agent_bridge/execution/codex_task.py"))
        self.assertTrue(relative.is_file())
        harnesses = eq.Harnesses(relative,
                                 ROOT / "src/agent_bridge/execution/claude_task.py",
                                 Path(sys.executable))
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "codex_harness_unavailable"):
            eq.SubprocessHarnessExecutor(harnesses)

    @unittest.skipUnless(os.name == "posix", "POSIX executor")
    def test_executor_call_allows_a_normal_claude_job_past_review_gate(self):
        harnesses = eq.Harnesses(
            ROOT / "src/agent_bridge/execution/codex_task.py",
            ROOT / "src/agent_bridge/execution/claude_task.py",
            Path(sys.executable))
        executor = eq.SubprocessHarnessExecutor(harnesses)
        class ReachedVerification(Exception):
            pass
        with mock.patch.object(eq.claude_config, "is_ready", return_value=True), \
                mock.patch.object(eq.verify_policy, "check_runnable",
                                  side_effect=ReachedVerification):
            with self.assertRaises(ReachedVerification):
                executor({"provider": "claude", "kind": "execution", "verify_argv": []},
                         self.root)

    def test_validate_outcome_names_a_non_mapping_result(self):
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "execution_outcome_not_a_mapping"):
            eq.validate_outcome([])

    def test_outcome_is_success_returns_boolean_false(self):
        self.assertIs(eq.outcome_is_success({"returncode": 1}), False)

    def test_require_private_queue_defaults_root_to_the_path(self):
        path = self.root / "queue"
        with mock.patch.object(eq.wpv, "require_private_directory") as check:
            eq.require_private_queue(path)
        self.assertEqual(check.call_args.kwargs["root"], path)

    def test_clean_text_refuses_its_exact_upper_boundary(self):
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "field_invalid"):
            self.queue._clean_text("x" * 257, "field")

    def test_clean_text_refuses_empty_text(self):
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "field_invalid"):
            self.queue._clean_text("", "field")

    def test_refuse_reserved_model_refuses_empty_model(self):
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "model_invalid"):
            self.queue._refuse_reserved_model("")

    def test_submit_uses_the_declared_default_timeout(self):
        job = self.submit()
        request = json.loads((self.queue.root / job["job_id"] / "request.json").read_text())
        self.assertEqual(request["timeout_seconds"], 900)

    def test_directory_rejects_invalid_hex_id_by_name(self):
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "job_id_invalid"):
            self.queue._directory("g" * 32)

    def test_status_formats_the_dependency_reason(self):
        job = self.submit()
        path = self.queue.root / job["job_id"] / "receipt.json"
        receipt = json.loads(path.read_text())
        receipt["waiting_on_dependency"] = "capacity-pause"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        self.assertEqual(self.queue.status(job["job_id"])["waiting_on_dependency"],
                         "waiting_on_dependency:capacity-pause")

    def test_hold_dependencies_annotates_only_matching_queued_jobs(self):
        first = self.submit()
        second = self.submit(item_id="item-2")
        completed = self.queue.run_once("worker-1")
        pending = second if completed["job_id"] == first["job_id"] else first
        self.assertEqual(self.queue.result(completed["job_id"])["state"], "complete")
        self.queue.hold_dependencies({"codex": "capacity-pause"})
        self.assertNotIn("waiting_on_dependency", self.queue.result(completed["job_id"]))
        self.assertEqual(self.queue.status(pending["job_id"])["waiting_on_dependency"],
                         "waiting_on_dependency:capacity-pause")
        self.queue.hold_dependencies({})
        self.assertNotIn("waiting_on_dependency", self.queue.status(pending["job_id"]))

    def test_queued_providers_keeps_a_held_route_visible_for_recovery(self):
        job = self.submit()
        self.queue.hold_dependencies({"codex": "provider_readiness_unavailable"})
        self.assertEqual(self.queue.queued_providers(), {"codex"})
        self.assertEqual(self.queue.status(job["job_id"])["waiting_on_dependency"],
                         "waiting_on_dependency:provider_readiness_unavailable")

    def test_run_once_does_not_claim_a_provider_outside_readiness_set(self):
        codex = self.submit_at(2, 100)
        claude = self.submit_at(1, 200, caller="codex", provider="claude",
                               verify_argv=[["git", "status"]])
        completed = self.queue.run_once("worker-1", allowed_providers={"claude"})
        self.assertEqual(completed["job_id"], claude)
        self.assertEqual(self.queue.status(codex)["state"], "queued")

    def test_drift_hold_status_has_only_fixed_reason_and_timing(self):
        job = self.submit()
        self.queue.hold_dependencies({"codex": "codex"}, drift_status={
            "checked_at": 100.0, "cache_age_seconds": 12.5})
        status = self.queue.status(job["job_id"])
        self.assertEqual(status["drift_checked_at"], 100.0)
        self.assertEqual(status["drift_cache_age_seconds"], 12.5)
        self.assertEqual(status["drift_hold_reason"], "provider_changed:codex")
        self.queue.hold_dependencies({}, drift_status={
            "checked_at": 101.0, "cache_age_seconds": 0.0})
        self.assertNotIn("drift_checked_at", self.queue.status(job["job_id"]))

    def test_drift_hold_reason_probe_and_cause_lifecycle(self):
        job = self.submit()
        job_id = job["job_id"]
        receipt_path = self.queue.root / job_id / "receipt.json"

        self.queue.hold_dependencies({"codex": "codex"}, drift_status={
            "checked_at": 100.0,
            "cache_age_seconds": 5.0,
            "blocking_reasons": {
                "codex": {
                    "reason": "provider_probe_failed",
                    "probe": "exec_help",
                    "cause": "timeout",
                },
            },
        })
        status = self.queue.status(job_id)
        self.assertEqual(status["drift_hold_reason"], "provider_probe_failed:codex")
        self.assertEqual(status["drift_hold_probe"], "exec_help")
        self.assertEqual(status["drift_hold_cause"], "timeout")

        self.queue.hold_dependencies({"codex": "codex"}, drift_status={
            "checked_at": 110.0,
            "cache_age_seconds": 0.0,
            "blocking_reasons": {
                "codex": {"reason": "provider_flags_missing"},
            },
        })
        status = self.queue.status(job_id)
        self.assertEqual(status["drift_hold_reason"], "provider_flags_missing:codex")
        self.assertNotIn("drift_hold_probe", status)
        self.assertNotIn("drift_hold_cause", status)

        self.queue.hold_dependencies({"codex": "codex"}, drift_status={
            "checked_at": 120.0,
            "cache_age_seconds": 0.0,
            "blocking_reasons": {
                "codex": {
                    "reason": "provider_probe_failed",
                    "probe": "unknown_probe",
                    "cause": "timeout",
                },
            },
        })
        status = self.queue.status(job_id)
        self.assertEqual(status["drift_hold_reason"], "provider_probe_failed:codex")
        self.assertNotIn("drift_hold_probe", status)
        self.assertEqual(status["drift_hold_cause"], "timeout")

        self.queue.hold_dependencies({"codex": "codex"}, drift_status={
            "checked_at": 125.0,
            "cache_age_seconds": 0.0,
            "blocking_reasons": {
                "codex": {
                    "reason": "unknown_reason",
                    "probe": "exec_help",
                    "cause": "timeout",
                },
            },
        })
        status = self.queue.status(job_id)
        self.assertEqual(status["drift_hold_reason"], "provider_changed:codex")
        self.assertNotIn("drift_hold_probe", status)
        self.assertNotIn("drift_hold_cause", status)

        self.queue.hold_dependencies({}, drift_status={
            "checked_at": 130.0,
            "cache_age_seconds": 0.0,
        })
        status = self.queue.status(job_id)
        self.assertNotIn("waiting_on_dependency", status)
        self.assertNotIn("drift_hold_reason", status)
        self.assertNotIn("drift_hold_probe", status)
        self.assertNotIn("drift_hold_cause", status)
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        for key in ("drift_hold_reason", "drift_hold_probe", "drift_hold_cause"):
            self.assertNotIn(key, receipt)

        receipt.update(
            waiting_on_dependency="codex",
            drift_checked_at=200.0,
            drift_cache_age_seconds=1.0,
        )
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        legacy = self.queue.status(job_id)
        self.assertEqual(legacy["drift_hold_reason"], "provider_changed:codex")
        self.assertNotIn("drift_hold_probe", legacy)
        self.assertNotIn("drift_hold_cause", legacy)

    def test_identical_content_move_from_quick_check_releases_provider_hold(self):
        from agent_bridge import drift
        first, second = (self.root / prefix / "vendor" / "synthetic-target" / "bin" / "codex"
                         for prefix in ("first", "second"))
        for path in (first, second):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"\x7fELF synthetic native executable")
            (path.parent.parent / "codex-package.json").write_text("{}")
        selected = [first]
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}), \
             mock.patch.object(drift, "_executable", side_effect=lambda name, _: str(selected[0]) if name == "codex" else None), \
             mock.patch.object(drift, "_version", return_value="1.0"), \
             mock.patch.object(drift, "_ollama", return_value={}), \
             mock.patch.object(drift, "_hook_state", return_value={}):
            baseline = drift.inventory(home=str(self.root), bridge=object())
            selected[0] = second
            current = drift.inventory(home=str(self.root), bridge=object())
        drift._quick_cache.clear()
        self.addCleanup(drift._quick_cache.clear)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}), \
             mock.patch.object(drift, "discover_config", return_value=str(self.root / "config.json")):
            report = drift.quick_check(home=str(self.root))
        self.assertTrue(report["ok"])
        self.assertEqual(report["changed"], [])
        self.assertEqual(report["moved"], ["codex"])
        job = self.submit()
        self.queue.hold_dependencies({"codex": "codex"}, drift_status={**report, "changed": ["codex"]})
        self.assertEqual(self.queue.status(job["job_id"])["drift_hold_reason"], "provider_changed:codex")
        self.queue.hold_dependencies({name: name for name in report["changed"]}, drift_status=report)
        status = self.queue.status(job["job_id"])
        self.assertEqual(status["state"], "queued")
        self.assertNotIn("drift_hold_reason", status)
        self.assertNotIn("waiting_on_dependency", status)

    def test_worker_dispatches_advisory_bump_and_holds_missing_flags(self):
        from agent_bridge import drift
        from agent_bridge.orchestration import execution_worker as worker
        job = self.submit()
        cfg = SimpleNamespace(execution_queue_root=self.queue.root)
        status = {"changed": ["codex"], "blocking_changed": ["codex"],
                  "checked_at": 100.0, "cache_age_seconds": 0.0}
        with (mock.patch.object(worker, "load", return_value=cfg),
              mock.patch.object(worker, "WorkerLock", return_value=contextlib.nullcontext()),
              mock.patch.object(worker, "_configured_queue", return_value=self.queue),
              mock.patch.object(worker, "readiness_holds", return_value={}),
              mock.patch.object(worker.signal, "signal"),
              mock.patch.object(drift, "quick_check", side_effect=lambda *a, **kw: dict(status)),
              mock.patch.object(drift, "report_attention"),
              mock.patch.object(drift, "requalify_on_detect") as requalify):
            self.assertEqual(worker.run("config", once=True, interval=1), 0)
            self.assertEqual(self.queue.status(job["job_id"])["state"], "queued")
            self.assertEqual(self.queue.status(job["job_id"])["drift_hold_reason"], "provider_changed:codex")
            status["blocking_changed"] = []
            self.assertEqual(worker.run("config", once=True, interval=1), 0)
            self.assertEqual(self.queue.result(job["job_id"])["state"], "complete")
            self.assertEqual(requalify.call_count, 2)

    def test_result_refuses_queued_job_by_name(self):
        job = self.submit()
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "execution_job_not_terminal"):
            self.queue.result(job["job_id"])

    def test_state_report_counts_two_queued_jobs(self):
        self.submit()
        self.submit(item_id="item-2")
        self.assertEqual(self.queue.state_report(), {"queued": 2})


if __name__ == "__main__":
    unittest.main()
