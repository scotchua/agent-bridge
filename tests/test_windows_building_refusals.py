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
from unittest import mock

import operator_isolation  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.capacity_router import CapacityObservation, StageRouter  # noqa: E402
from agent_bridge.orchestration import (autodecide, autoroute, delegation, delegation_verify,  # noqa: E402
                                        execution_worker)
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
