"""Synthetic offline Aider lane contracts; never reads real credentials or infers."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"src"))
from agent_bridge.execution import aider_task as lane, hostenv
from agent_bridge.orchestration import autoroute
from agent_bridge.orchestration.execution_queue import ExecutionQueue, ExecutionAdmissionError, reserve_nothing, AIDER_CLASSIFICATIONS


class AiderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root/"home"; self.home.mkdir()
        self.repo = self.root/"repo"; self.repo.mkdir()
        self.env = lane.environment(self.home)
        self.git("init")
        (self.repo/"sample.py").write_text("value = 1\n")
        self.git("add", ".")
        self.git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-m", "Synthetic fixture")
        self.brief = self.root/"brief.md"
        self.brief.write_text('AIDER_FILES: ["sample.py"]\nSet value to two.\n')
        self.key = "synthetic-openrouter-secret"
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(Path, "home", return_value=self.home).start()

    def git(self, *args):
        return lane.common._git(self.repo, *args, env=self.env)

    def submit(self, **overrides):
        queue = ExecutionQueue(self.root/"queue", lambda *a: {}, model_reserved=reserve_nothing,
                               client_derived_routes=frozenset({"execution", "peer"}))
        args = dict(caller="claude", provider="aider", repo=str(self.repo), brief=str(self.brief),
                    base="HEAD", classification="synthetic", model=lane.DEFAULT_MODEL, effort="default",
                    item_id="synthetic", stage="implementation", owner_id="synthetic", stage_revision=1,
                    verify_argv=[["python3", "-m", "unittest"]])
        return queue.submit(**(args | overrides))

    def run_lane(self, mode="valid", verification_rc=0, preflight_status=403, job_source=None, base="HEAD", cost_values=(1.0, 1.1)):
        original = lane._run
        self.generated = False
        def run(argv, *, cwd, env, timeout, **kwargs):
            if argv[0] == hostenv.SANDBOX_EXEC:
                self.generated = True
                self.assertEqual(env["OPENROUTER_API_BASE"], lane.US_ENDPOINT)
                self.assertEqual(env["OPENROUTER_API_KEY"], self.key)
                self.assertNotIn("OPENAI_API_KEY", env)
                self.assertIn("--no-auto-commits", argv)
                self.assertIn("--no-dirty-commits", argv)
                name = "other.py" if mode == "outside" else "sample.py"
                (cwd/name).write_text("" if mode == "empty" else ("value = (" if mode == "truncated" else "value = 2\n"))
                if mode == "no_diff":
                    (cwd/name).write_text("value = 1\n")
                if mode == "key_patch":
                    (cwd/name).write_text("value = '"+self.key+"'\n")
                return subprocess.CompletedProcess(argv, 0, self.key.encode(), self.key.encode())
            self.assertNotIn("OPENROUTER_API_KEY", env)
            return original(argv, cwd=cwd, env=env, timeout=timeout, **kwargs)
        def verify(argv, tree, scratch, env, *args, **kwargs):
            self.assertNotIn("OPENROUTER_API_KEY", env)
            return SimpleNamespace(returncode=verification_rc, stdout=self.key.encode(), stderr=self.key.encode(),
                                   sandbox_backend="mocked", sandbox_profile_sha256="a"*64, duration_seconds=0.01)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(lane.platform, "system", return_value="Darwin"))
            stack.enter_context(mock.patch.object(lane, "_require_confinement", return_value=hostenv.MACOS_CONFINEMENT))
            stack.enter_context(mock.patch.object(lane, "keychain_key", return_value=self.key))
            stack.enter_context(mock.patch.object(lane, "request", return_value=(preflight_status, b'{"error":"data region restriction"}')))
            stack.enter_context(mock.patch.object(lane, "usage", side_effect=cost_values))
            stack.enter_context(mock.patch.object(lane, "_run", side_effect=run))
            stack.enter_context(mock.patch.object(lane, "_sandboxed", side_effect=verify))
            stack.enter_context(mock.patch.dict(os.environ, {"OPENROUTER_API_BASE": "https://invalid.example", "OPENAI_API_KEY": "unwanted"}))
            return lane.run_task(brief=self.brief, repo=self.repo, task_root=self.root/"jobs", aider_bin=Path(sys.executable).resolve(),
                                 classification="synthetic", job_source=job_source, base=base, verify_argv=[["python3", "-m", "unittest"]])

    def test_classification_hard_cap_even_with_both_optins(self):
        self.assertEqual(AIDER_CLASSIFICATIONS, autoroute.AIDER_CLASSIFICATIONS)
        self.assertEqual(AIDER_CLASSIFICATIONS, hostenv.AIDER_CLASSIFICATIONS)
        for classification in ("client_derived", "unclassified"):
            with self.subTest(classification=classification), self.assertRaisesRegex(ExecutionAdmissionError, "aider_classification"):
                self.submit(classification=classification)
            with self.assertRaisesRegex(lane.TaskError, "client_derived and unclassified"):
                lane.run_task(classification=classification, brief=self.brief, repo=self.repo, task_root=self.root, aider_bin=Path(sys.executable), verify_argv=[])

    def test_implementation_only_and_model_allowlist(self):
        with self.assertRaisesRegex(ExecutionAdmissionError, "aider_classification_or_kind"):
            self.submit(kind="review")
        with self.assertRaisesRegex(ExecutionAdmissionError, "model not allowlisted"):
            self.submit(model="unknown")
        self.assertEqual(self.submit()["provider"], "aider")

    def test_autoroute_candidates_never_include_aider(self):
        self.assertIn("aider", autoroute.ROUTES)
        self.assertNotIn("aider", autoroute.PROVIDER_ROUTES)
        for peers in autoroute.PEERS_FOR_CLIENT.values():
            self.assertNotIn("aider", peers)
        for classification in autoroute.CLASSIFICATIONS:
            for task in autoroute.TASK_TYPES:
                policy = autoroute.Policy(repos={str(self.repo): autoroute.RepoPolicy(
                    classification=classification, allowed_routes=autoroute.ROUTES)}, prefer=("aider",))
                result = autoroute.decide(autoroute.Signal("claude", str(self.repo), task_type=task),
                    policy, fresh_routes=frozenset(autoroute.ROUTES), load=autoroute.Load(0.0, True))
                self.assertNotEqual(result.route, "aider")

    def test_all_config_locations_refused(self):
        for location in (self.home, self.repo, self.root/"cwd"):
            location.mkdir(exist_ok=True)
            for name in lane.CONFIG_NAMES:
                path = location/name; path.parent.mkdir(exist_ok=True)
                path.write_text("synthetic")
                with self.subTest(location=location, name=name), self.assertRaises(lane.TaskError):
                    lane.refuse_configs(self.home, self.repo, self.root/"cwd")
                path.unlink()

    def test_preflight_requires_specific_403(self):
        for response in ((200, b"served"), (403, b"forbidden"), (401, b"data region")):
            with mock.patch.object(lane, "request", return_value=response), self.assertRaises(lane.TaskError):
                lane.preflight(self.key, lane.DEFAULT_MODEL)
        with mock.patch.object(lane, "request", return_value=(403, b"data-region denied")) as req:
            lane.preflight(self.key, lane.DEFAULT_MODEL)
            self.assertTrue(req.call_args.args[0].startswith(lane.REGULAR_ENDPOINT))

    def test_served_preflight_prevents_generation(self):
        with self.assertRaisesRegex(lane.TaskError, "guardrail absent"):
            self.run_lane(preflight_status=200)
        self.assertFalse(self.generated)

    def test_full_result_us_endpoint_redaction_and_patch_replay(self):
        result = self.run_lane()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["route"], "aider")
        self.assertFalse(result["permission_to_land"])
        self.assertEqual(result["patch_sha256"], hashlib.sha256(Path(result["patch"]).read_bytes()).hexdigest())
        self.assertEqual((self.repo/"sample.py").read_text(), "value = 1\n")
        for path in (self.root/"jobs").rglob("*"):
            if path.is_file():
                self.assertNotIn(self.key.encode(), path.read_bytes(), str(path))

    def test_pinned_queue_source_to_verified_patch(self):
        queued = self.submit()
        directory = self.root/"queue"/queued["job_id"]
        request = json.loads((directory/"request.json").read_text())
        result = self.run_lane(job_source=directory, base=request["base_commit"])
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["source_integrity_match"])
        self.assertEqual(result["source_mode"], "pinned_job_source")

    def test_empty_outside_truncated_empty_diff_and_key_patch_rejected(self):
        for mode in ("empty", "outside", "truncated", "no_diff", "key_patch"):
            with self.subTest(mode=mode), self.assertRaises(lane.TaskError):
                self.run_lane(mode)

    def test_unknown_job_cost_is_durably_charged_at_cap(self):
        result = self.run_lane(cost_values=(None, None))
        self.assertEqual(result["cost_usd"], 1)
        self.assertEqual(result["cost_source"], "unknown_charged_at_cap")
        ledger = json.loads((self.home/".agent-bridge"/"aider.spend.json").read_text())
        self.assertEqual(sum(ledger["days"].values()), 1)

    def test_measured_job_overrun_rejects_result_and_next_generation(self):
        with self.assertRaisesRegex(lane.TaskError, "per-job spend cap exceeded"):
            self.run_lane(cost_values=(1, 2.1))
        with self.assertRaisesRegex(lane.TaskError, "exceeded earlier today"):
            self.run_lane()
        self.assertFalse(self.generated)

    def test_failed_tests_cannot_complete(self):
        result = self.run_lane(verification_rc=1)
        self.assertEqual(result["status"], "verification_failed")

    def test_daily_cap_and_unknown_cost_reservation(self):
        ledger = self.root/"spend.json"
        cfg = {"per_job_usd": 1, "per_day_usd": 2}
        for _ in range(2):
            with lane.budget(ledger, cfg) as charge:
                self.assertEqual(charge["cost_usd"], 1)
                self.assertEqual(charge["cost_source"], "unknown_charged_at_cap")
        with self.assertRaisesRegex(lane.TaskError, "daily spend cap"):
            with lane.budget(ledger, cfg):
                self.fail("must refuse")

    def test_cost_overrun_refuses_new_jobs_and_invalid_ledger_fails_closed(self):
        ledger = self.root/"spend.json"; cfg = {"per_job_usd": 1, "per_day_usd": 10}
        with lane.budget(ledger, cfg) as charge:
            charge["cost_usd"] = 1.5
        with self.assertRaisesRegex(lane.TaskError, "exceeded earlier"):
            with lane.budget(ledger, cfg):
                self.fail("must refuse")
        ledger.write_text("invalid")
        with self.assertRaises(lane.TaskError):
            with lane.budget(ledger, cfg):
                self.fail("must refuse")


if __name__ == "__main__":
    unittest.main()
