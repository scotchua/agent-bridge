"""On Windows, every way to start building refuses first and does nothing else."""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import operator_isolation  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.capacity_router import CapacityObservation, StageRouter  # noqa: E402
from agent_bridge.orchestration import (autodecide, autoroute, delegation, delegation_verify,  # noqa: E402
                                        execution_worker, gate)
from agent_bridge.localq.spool import FakeBackend, LocalQueue, ResourceSnapshot  # noqa: E402
from agent_bridge.orchestration.server import Server  # noqa: E402
from git_fixture import make_git_repo  # noqa: E402

SENTENCE = "Building isn't available on Windows, but asking another model works."


class RefusalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patcher = mock.patch.object(delegation, "is_windows", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_each_script_refuses_before_starting_anything(self):
        task = ["brief.md", "--repo", "r", "--classification", "synthetic"]
        review = ["run", "brief.md", "--repo", "r", "--base", "a", "--classification", "synthetic",
                  "--author-provider", "claude"]
        extra = {"claude_task": ["--model", "m", "--verify-json", "[]"],
                 "aider_task": ["--task-root", "t", "--aider-bin", "a"]}
        for name in ("codex_task", "claude_task", "gemini_task", "aider_task", "codex_review", "gemini_review"):
            module = importlib.import_module("agent_bridge.execution." + name)
            words = review if name.endswith("review") else task + extra.get(name, [])
            run, said = "run_review" if name.endswith("review") else "run_task", io.StringIO()
            with self.subTest(name), mock.patch.object(module, run) as started, \
                    mock.patch.object(module.subprocess, "Popen") as process, contextlib.redirect_stdout(said):
                self.assertEqual(module.main(words), 1)
                self.assertEqual(json.loads(said.getvalue()),
                                 {"ok": False, "error": "TaskError", "error_detail": SENTENCE})
                started.assert_not_called()
                process.assert_not_called()

    def test_checking_a_finished_review_still_works(self):
        from agent_bridge.execution import codex_review
        with mock.patch.object(codex_review, "review_verify", return_value={}) as check, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(codex_review.main(["verify", "--repo", "r", "--base", "a", "--head", "b",
                                                "--receipt", "x", "--dispositions", "d"]), 0)
        check.assert_called_once()

    def test_the_worker_refuses_before_its_lock_and_folder(self):
        with mock.patch.object(execution_worker, "load") as load, \
                mock.patch.object(execution_worker, "WorkerLock") as lock, \
                self.assertRaisesRegex(execution_worker.ExecutionAdmissionError, SENTENCE):
            execution_worker.run("config.json", once=True, interval=1)
        load.assert_not_called()
        lock.assert_not_called()

    def test_the_gate_never_hands_work_to_a_peer(self):
        state, repo = self.root / "state", make_git_repo(self.root / "repo")
        policy = Path(autoroute.policy_path(str(state)))
        policy.parent.mkdir(parents=True)
        os.chmod(state, 0o700)
        policy.write_text(json.dumps({"version": 1, "prefer": ["codex", "claude", "local"], "repos": {
            str(repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}}}),
            encoding="utf-8")
        os.chmod(policy, 0o600)
        database, now = str(state / "capacity.sqlite3"), time.time()
        StageRouter(database).observe_capacity(CapacityObservation(
            route="codex", observed_at=now, fresh_until=now + 3600, available=True, source="test"), trusted=True)
        for windows, route in ((True, "claude"), (False, "codex")):
            with self.subTest(windows=windows), mock.patch.object(delegation, "is_windows", return_value=windows):
                outcome = autodecide.ensure_decision(
                    client="claude", repo=str(repo), state_root=str(state), capacity_db=database)
                self.assertEqual(outcome.receipt["owner_route"], route)
                self.assertEqual(outcome.intent is None, windows)

    def peer_receipt(self, caller, code=None):
        """A receipt an earlier version could have left: Codex owns the stage."""
        state, repo = self.root / "state", make_git_repo(self.root / "repo")
        self.router = StageRouter(str(self.root / "capacity.sqlite3"))
        now = time.time()
        for route in ("claude", "codex"):
            self.router.observe_capacity(CapacityObservation(
                route=route, observed_at=now, fresh_until=now + 3600, available=True, source="test"), trusted=True)
        self.router.register("item", "build", allowed_routes=["codex"])
        self.stage = self.router.assign("item", "build", owner_id="me", lease_seconds=600, expected_revision=0)
        with mock.patch.object(delegation, "is_windows", return_value=False):
            gate.record_decision(str(state), caller=caller, stage_record=self.stage, repo=str(repo),
                                 reason="r", ttl_seconds=600, code=code, automatic=code is not None)
        return str(state), str(repo)

    def edit(self, client, state, repo, decide=None):
        call = {"claude": ("Edit", {"file_path": os.path.join(repo, "a")}),
                "codex": ("apply_patch", {"input": "*** Begin Patch\n*** Update File: a\n*** End Patch"})}[client]
        return gate.judge(client, *call, repo, state_root=state,
                          capacity_db=str(self.root / "capacity.sqlite3"), decide=decide)

    def test_a_handoff_left_by_an_earlier_version_binds_nobody(self):
        for code in (None, "routed_peer_client_over_ceiling", "routed_peer_implementation"):
            with self.subTest(code), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                self.root = Path(folder)
                state, repo = self.peer_receipt("claude", code)
                self.assertIsNone(gate.read_receipt(state, repo))
                refused = self.edit("claude", state, repo)
                self.assertEqual(refused.code, "no_routing_receipt")
                self.assertNotIn("execution_dispatch", refused.reason)
                with mock.patch.object(delegation, "is_windows", return_value=False):
                    self.assertEqual(self.edit("claude", state, repo).code, "routed_elsewhere")

    def test_with_automatic_routing_the_edit_goes_ahead_past_an_old_handoff(self):
        state, repo = self.peer_receipt("claude", "routed_peer_client_over_ceiling")

        def decide(repo, task_type, **options):
            return autodecide.ensure_decision(client="claude", repo=repo, state_root=state, task_type=task_type,
                                              capacity_db=str(self.root / "capacity.sqlite3"), **options)

        self.assertEqual(self.edit("claude", state, repo, decide).permission, "allow")

    def test_another_assistants_own_work_does_not_stop_this_one(self):
        state, repo = self.peer_receipt("codex")
        self.assertEqual(self.edit("codex", state, repo).code, "routing_receipt_valid")
        refused = self.edit("claude", state, repo)
        self.assertEqual(refused.code, "no_routing_receipt")
        self.assertNotIn("execution_dispatch", refused.reason)

    def test_a_handoff_cannot_be_recorded_by_hand(self):
        state, repo = self.peer_receipt("codex")

        def stored():
            return {path: path.read_bytes() for path in Path(state, "routing").glob("*") if path.is_file()}

        before = stored()
        sampler = SimpleNamespace(sample=lambda: ResourceSnapshot(100.0, "normal", "normal", True, 120.0))
        service = SimpleNamespace(queue=LocalQueue(str(self.root / "queue"), sampler=sampler, backend=FakeBackend()))
        server = Server("claude", service, self.router, interval=0.01, state_root=state)
        with mock.patch.object(gate, "decision_lock", side_effect=AssertionError("refuse before the lock")):
            reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "routing_decide", "arguments": {
                    "item_id": "item", "stage": "build", "owner_id": "me", "stage_revision": self.stage["revision"],
                    "repo": repo, "reason": "r"}}})
        self.assertEqual(reply["result"]["structuredContent"], {"ok": False, "error": SENTENCE})
        self.assertTrue(before)
        self.assertEqual(before, stored())

    def test_the_live_check_does_nothing_and_writes_nothing(self):
        out, said = self.root / "evidence.json", io.StringIO()
        with mock.patch.object(delegation_verify.setup_cmd, "is_durable", return_value=True), \
                mock.patch.object(delegation_verify, "run") as run, contextlib.redirect_stderr(said):
            self.assertEqual(delegation_verify.main(
                ["--config", "c", "--callers", "codex,claude", "--out", str(out)]), 1)
        run.assert_not_called()
        self.assertFalse(out.exists())
        self.assertIn(SENTENCE, said.getvalue())


if __name__ == "__main__":
    unittest.main()
