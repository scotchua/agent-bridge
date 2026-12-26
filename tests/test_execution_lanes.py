"""Offline execution worker scheduling, crash recovery, and launch holds."""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import queue as events
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from agent_bridge import drift, runner, store
from agent_bridge.capacity_router import CapacityObservation, StageRouter
from agent_bridge.execution import gemini_sessions
from agent_bridge.orchestration import autoroute, execution_queue as eq, execution_worker as ew
from git_fixture import git_env, make_git_repo
import platform_support

COMPLETE = {"returncode": 0, "harness_ok": True, "harness_status": "complete",
            "harness_verdict": "read"}
WAIT = 20


class LaneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = make_git_repo(self.root / "repo")
        self.brief = self.root / "brief.md"
        self.brief.write_text("Original brief", encoding="utf-8")
        policy = Path(autoroute.policy_path(str(self.root)))
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({"version": 1, "repos": {str(self.repo): {
            "classification": "synthetic", "allowed_routes": ["claude", "codex", "gemini"]}}}), encoding="utf-8")
        self.sent = events.Queue()
        self.queue = eq.ExecutionQueue(self.root / "execution-queue", self.send,
                                       model_reserved=eq.reserve_nothing, state_root=str(self.root))
        self.cfg = SimpleNamespace(execution_queue_root=self.queue.root)
        self.restart_lock = str(self.queue.root / ".execution-restart.lock")
        self.restart_request = self.queue.root / ".execution-restart-request.json"
        self.submitted_at = 0

    def send(self, request, directory):
        self.sent.put(directory.name)
        return COMPLETE

    def submit(self, provider="codex", **extra):
        self.submitted_at += 1
        kwargs = {"caller": "codex" if provider == "claude" else "claude",
                  "provider": provider, "repo": str(self.repo), "brief": str(self.brief),
                  "base": "HEAD", "classification": "synthetic",
                  "model": {"codex": "gpt-5.4", "claude": "sonnet", "gemini": "gemini-3-pro"}[provider],
                  "effort": "medium", "verify_argv": [["git", "status"]],
                  "item_id": f"item-{self.submitted_at}", "stage": "implement",
                  "owner_id": "owner", "stage_revision": 1, "check_active_sessions": False}
        with mock.patch.object(self.queue, "clock", return_value=self.submitted_at):
            return self.queue.submit(**(kwargs | extra))["job_id"]

    def run_after_retry(self):
        """Run the next job once its launch retry time has passed."""
        later = self.queue.clock() + eq.LAUNCH_RETRY_SECONDS
        with mock.patch.object(self.queue, "clock", return_value=later):
            return self.queue.run_once("worker-test")

    def dispatch(self, *, once=False, single_slot=False, stopping=lambda: False):
        return ew._dispatch(self.queue, "worker-test", self.restart_lock,
                            self.restart_request, "fixture-config", self.cfg, once=once,
                            interval=0.01, stopping=stopping, single_slot=single_slot)

    def start_worker(self, *, single_slot=False, deps=None):
        stop = threading.Event()
        results = events.Queue()
        ready = mock.patch.object(ew, "readiness_holds", return_value={})
        quick = mock.patch.object(drift, "quick_check", side_effect=deps, return_value={})
        attention = mock.patch.object(drift, "report_attention")
        qualify = mock.patch.object(drift, "requalify_on_detect")
        for patch in (ready, quick, attention, qualify):
            patch.start()
            self.addCleanup(patch.stop)

        def run():
            try:
                with ew.WorkerLock(self.queue.root):
                    results.put(self.dispatch(single_slot=single_slot, stopping=stop.is_set))
            except BaseException as exc:
                results.put(exc)

        thread = threading.Thread(target=run)
        self.stop_worker = stop.set
        thread.start()
        self.addCleanup(thread.join, WAIT)
        self.addCleanup(stop.set)
        return thread, results

    def block_jobs(self, *jobs):
        entered = {job: threading.Event() for job in jobs}
        release = {job: threading.Event() for job in jobs}

        def send(request, directory):
            job = directory.name
            self.send(request, directory)
            entered[job].set()
            if not release[job].wait(WAIT):
                raise RuntimeError("test lane did not receive release")
            return COMPLETE

        self.queue.executor = send
        return entered, release

    def join_worker(self, thread, results, expected=0):
        thread.join(WAIT)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results.get(timeout=WAIT), expected)

    def request_restart(self):
        with store.file_lock(self.restart_lock):
            store.atomic_write_json(str(self.restart_request), {"restart": True})

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_three_providers_overlap_and_codex_review_follows_oldest_codex_job(self):
        first = self.submit()
        next_codex = self.submit(kind="review", head="HEAD", author_provider="claude", verify_argv=[])
        claude = self.submit("claude")
        gemini = self.submit("gemini")
        waiting_codex = self.submit()
        entered, release = self.block_jobs(first, next_codex, claude, gemini)
        thread, results = self.start_worker()
        for event in release.values():
            self.addCleanup(event.set)
        for job in (first, claude, gemini):
            self.assertTrue(entered[job].wait(WAIT))
        self.assertEqual(self.queue.lane_status(),
                         {"codex": first, "claude": claude, "gemini": gemini, "aider": "free"})
        self.assertFalse(entered[next_codex].is_set())
        waiting = self.queue.status(next_codex)
        self.assertEqual((waiting["lane_position"], waiting["wait_reason"]), (1, "lane_busy"))
        self.assertEqual(self.queue.status(waiting_codex)["lane_position"], 2)
        release[first].set()
        self.assertTrue(entered[next_codex].wait(WAIT))
        self.assertEqual(self.queue.status(first)["state"], "complete")
        self.assertEqual(self.queue.status(claude)["state"], "running")
        self.request_restart()
        for event in release.values():
            event.set()
        self.join_worker(thread, results)
        self.assertEqual(self.queue.status(waiting_codex)["state"], "queued")

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_two_slots_claim_distinct_oldest_jobs_across_queue_instances(self):
        self.queue.jobs_per_provider = {"codex": 2}
        oldest, second, third = (self.submit() for _ in range(3))
        other = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing,
                                  recover_interrupted=False, jobs_per_provider={"codex": 2})
        start = threading.Barrier(2)
        claimed = events.Queue()

        def take(queue):
            start.wait(WAIT)
            claimed.put(queue.claim_next("worker-test"))

        threads = [threading.Thread(target=take, args=(queue,)) for queue in (self.queue, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(WAIT)
        first_pair = [claimed.get(timeout=WAIT), claimed.get(timeout=WAIT)]
        self.assertEqual({claim.directory.name for claim in first_pair}, {oldest, second})
        self.assertIsNone(self.queue.claim_next("worker-test"))
        self.assertEqual(self.queue.status(third)["running_ahead"], 2)
        self.assertEqual(self.queue.status(third)["queued_ahead"], 0)
        for claim in first_pair:
            self.queue.execute_claim(claim)
        self.assertEqual(self.queue.claim_next("worker-test").directory.name, third)

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_two_same_provider_jobs_run_before_the_third_is_claimed(self):
        self.queue.jobs_per_provider = {"codex": 2}
        first, second, third = (self.submit() for _ in range(3))
        entered, release = self.block_jobs(first, second, third)
        thread, results = self.start_worker()
        for event in release.values():
            self.addCleanup(event.set)
        self.assertTrue(entered[first].wait(WAIT))
        self.assertTrue(entered[second].wait(WAIT))
        self.assertEqual(self.queue.lane_status()["codex"], [first, second])
        self.assertFalse(entered[third].is_set())
        release[first].set()
        self.assertTrue(entered[third].wait(WAIT))
        self.assertEqual(self.queue.status(second)["state"], "running")
        self.request_restart()
        release[second].set()
        release[third].set()
        self.join_worker(thread, results)

    @unittest.skipUnless(os.name == "posix", "POSIX execution stores")
    def test_simultaneous_jobs_share_the_sign_in_and_have_their_own_scratch(self):
        home = self.root / "account"
        store_dir = eq.claude_config.canonical_config_dir(home)
        store_dir.mkdir(mode=0o700, parents=True)
        code = f"import sys\nsys.path.insert(0, {str(SRC)!r})\n" + """
import json, os
from pathlib import Path
from agent_bridge.execution import claude_task, codex_task, gemini_task
from agent_bridge import runner

job = Path(os.environ[runner.EXECUTION_PROCESS_ENV]).parent
provider = json.loads((job / "request.json").read_text())["provider"]
if provider == "claude":
    config = Path(sys.argv[sys.argv.index("--claude-config-dir") + 1])
    env = claude_task._env(claude_task._checked_config_dir(config))
elif provider == "codex":
    env = codex_task._env()
    config = (Path(sys.argv[sys.argv.index("--codex-home") + 1])
              if "--codex-home" in sys.argv else codex_task.DEFAULT_CODEX_HOME)
    assert env["CODEX_HOME"] == str(config)
else:
    env = gemini_task._env(job)
    assert env["HOME"] == gemini_task._env()["HOME"]
output = {key: env[key] for key in ("HOME", "TMPDIR", "TMP", "TEMP", "CODEX_HOME",
                                    "CLAUDE_CONFIG_DIR") if key in env}
output["account"] = str(Path.home())
(job / "cli.json").write_text(json.dumps(output))
print(json.dumps({"ok": True, "status": "complete"}))
"""
        with mock.patch.dict(os.environ, {"HOME": str(home), "AGENT_BRIDGE_DISABLE_CLAUDE_TOKEN": "1"}):
            harness = self.root / "fake_harness.py"
            self.queue.executor = self.fake_harness(code, claude_config_dir=store_dir,
                                                   codex_review=harness, gemini_review=harness)
            scratches = set()
            for provider in ("codex", "claude", "gemini"):
                self.queue.jobs_per_provider = {provider: 3}
                for number in (1, 2, 3):
                    review = number == 2 and provider != "claude"
                    self.submit(provider, **({"kind": "review", "head": "HEAD",
                                              "author_provider": "claude", "verify_argv": []}
                                             if review else {}))
                claims = [self.queue.claim_next("worker") for _ in range(3)]
                self.assertEqual([c.receipt["provider_slot"] for c in claims], [1, 1, 1])
                for claim in reversed(claims):
                    result = self.queue.execute_claim(claim)
                    self.assertEqual(result["state"], "complete", result)
                    env = eq._read_json(claim.directory / "cli.json")
                    self.assertEqual(env["account"], str(home))
                    self.assertEqual(env["HOME"], str(home))
                    for key in ("TMPDIR", "TMP", "TEMP"):
                        scratch = Path(env[key])
                        self.assertEqual(scratch.parent, Path("/tmp").resolve())
                        self.assertEqual(env[key], env["TMPDIR"])
                        self.assertFalse(scratch.exists())
                    scratches.add(env["TMPDIR"])
                    if provider != "gemini":
                        key = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
                        self.assertEqual(env[key], str(home / ".agent-bridge" / f"{provider}-home"))
            self.assertEqual(len(scratches), 9)
            self.assertFalse((home / ".agent-bridge" / "execution-slots").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX execution stores")
    def test_only_an_existing_private_gemini_home_is_used_for_an_old_conversation(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            for provider in ("codex", "claude"):
                self.assertEqual(eq.slot_home.prepare(provider, 1), self.root)
                with self.assertRaisesRegex(ValueError, "execution_slot_invalid"):
                    eq.slot_home.prepare(provider, 2)
            with self.assertRaises(OSError):
                eq.slot_home.prepare("gemini", 2)
            second = eq.slot_home.provider_home("gemini", 2)
            self.assertFalse(second.exists())
            for folder in (*reversed(second.relative_to(self.root).parents[:-1]), second.relative_to(self.root)):
                (self.root / folder).mkdir(mode=0o700)
            self.assertEqual(eq.slot_home.prepare("gemini", 2), second)
            eq.slot_home.provider_home("gemini", 3).symlink_to(second, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "execution_slot_home_unavailable"):
                eq.slot_home.prepare("gemini", 3)

    def finished_conversation(self, *, old_lane=None, session="test-session", recorded=True):
        """A finished Gemini job, as if an earlier version ran it in an extra lane."""
        parent = self.submit("gemini")
        executor, self.queue.executor = self.queue.executor, lambda *_: {**COMPLETE, "gemini_session_id": session}
        claim = self.queue.claim_next("worker")
        self.assertEqual(claim.directory.name, parent)
        if old_lane is not None:
            claim.receipt["provider_slot"] = old_lane
        with (contextlib.nullcontext() if recorded else
              mock.patch.object(gemini_sessions, "record_session", side_effect=OSError)):
            self.queue.execute_claim(claim)
        self.queue.executor = executor
        return parent

    def drop_resume_slot(self, job):
        """Make a job look like one sent by a session older than lanes."""
        for name in ("receipt.json", "request.json"):
            path = self.queue.root / job / name
            record = json.loads(path.read_text(encoding="utf-8"))
            record.pop("resume_slot", None)
            eq._atomic_json(path, record)

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_new_gemini_job_from_an_older_session_uses_the_one_sign_in(self):
        self.queue.jobs_per_provider = {"gemini": 2}
        jobs = [self.submit("gemini") for _ in range(2)]
        for job in jobs:
            self.drop_resume_slot(job)
        claims = [self.queue.claim_next("worker") for _ in jobs]
        self.assertEqual([claim.directory.name for claim in claims], jobs)
        self.assertEqual([claim.receipt["provider_slot"] for claim in claims], [1, 1])

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_gemini_follow_up_from_an_older_session_runs_beside_other_work(self):
        self.queue.jobs_per_provider = {"gemini": 2}
        parent = self.finished_conversation()
        self.submit("gemini")
        self.queue.claim_next("worker")
        child = self.submit("gemini", parent_job_id=parent)
        self.drop_resume_slot(child)
        claim = self.queue.claim_next("worker")
        self.assertEqual(claim.directory.name, child)
        self.assertEqual(claim.receipt["provider_slot"], 1)
        self.assertEqual(self.queue.execute_claim(claim)["state"], "complete")

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_gemini_follow_up_to_an_old_lane_uses_that_lanes_home(self):
        for recorded, by_parent, older_sender in itertools.product((True, False), repeat=3):
            if not recorded and not by_parent:
                continue  # submit refuses an explicit session with no record
            with self.subTest(recorded=recorded, by_parent=by_parent, older_sender=older_sender):
                session = f"session-{recorded}-{by_parent}-{older_sender}"
                parent = self.finished_conversation(old_lane=2, session=session, recorded=recorded)
                child = self.submit("gemini", **({"parent_job_id": parent} if by_parent
                                                 else {"resume_session_id": session}))
                if older_sender:
                    self.drop_resume_slot(child)
                self.assertEqual(self.queue.slots_to_probe({"gemini"}), {"gemini": {1, 2}})
                claim = self.queue.claim_next("worker")
                self.assertEqual(claim.directory.name, child)
                self.assertEqual(claim.receipt["provider_slot"], 2)
                self.assertEqual(self.queue.execute_claim(claim)["state"], "complete")

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_follow_up_claimed_in_the_wrong_slot_does_not_launch(self):
        parent = self.finished_conversation(old_lane=2)
        child = self.submit("gemini", parent_job_id=parent)
        self.drop_resume_slot(child)
        with mock.patch.object(gemini_sessions, "get_session", side_effect=OSError):
            claim = self.queue.claim_next("worker")
        self.assertEqual(claim.receipt["provider_slot"], 1)
        self.queue.executor = mock.Mock()
        self.assertEqual(self.queue.execute_claim(claim)["state"], "failed")
        self.queue.executor.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_follow_up_whose_owner_cannot_be_found_does_not_launch(self):
        parent = self.submit("gemini")
        self.queue.executor = lambda *_: {**COMPLETE, "gemini_session_id": "test-session"}
        self.queue.execute_claim(self.queue.claim_next("worker"))
        for lookup in ({"side_effect": OSError}, {"return_value": {"provider_slot": 9}},
                       {"return_value": {"provider_slot": "2"}}, {"return_value": None}):
            with self.subTest(lookup=lookup):
                self.queue.executor = self.send
                child = self.submit("gemini", parent_job_id=parent)
                self.drop_resume_slot(child)
                if lookup == {"return_value": None}:
                    path = self.queue.root / child / "request.json"
                    request = json.loads(path.read_text(encoding="utf-8"))
                    request.pop("parent_job_id", None)
                    eq._atomic_json(path, request)
                self.queue.executor = mock.Mock()
                with mock.patch.object(gemini_sessions, "get_session", **lookup):
                    claim = self.queue.claim_next("worker")
                    self.assertEqual(claim.directory.name, child)
                    self.assertEqual(self.queue.execute_claim(claim)["state"], "failed")
                self.queue.executor.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_follow_up_to_a_conversation_from_before_lanes_uses_the_first_slot(self):
        parent = self.submit("gemini")
        self.queue.executor = lambda *_: {**COMPLETE, "gemini_session_id": "test-session"}
        self.queue.execute_claim(self.queue.claim_next("worker"))
        self.queue.executor = self.send
        child = self.submit("gemini", parent_job_id=parent)
        self.drop_resume_slot(child)
        with mock.patch.object(gemini_sessions, "get_session", return_value={"session_id": "test-session"}):
            claim = self.queue.claim_next("worker")
            self.assertEqual(claim.receipt["provider_slot"], 1)
            self.assertEqual(self.queue.execute_claim(claim)["state"], "complete")

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_conversation_has_one_job_at_a_time_and_other_work_goes_ahead(self):
        self.queue.jobs_per_provider = {"gemini": 3}
        parent = self.finished_conversation()
        child = self.submit("gemini", parent_job_id=parent)
        explicit = self.submit("gemini", resume_session_id="test-session")
        other = self.submit("gemini")
        first, second = self.queue.claim_next("worker"), self.queue.claim_next("worker")
        self.assertEqual([first.directory.name, second.directory.name], [child, other])
        self.assertIsNone(self.queue.claim_next("worker"))
        self.assertEqual(self.queue.execute_claim(first)["state"], "complete")
        last = self.queue.claim_next("worker")
        self.assertEqual(last.directory.name, explicit)
        self.assertEqual(self.queue.execute_claim(last)["state"], "complete")

    def test_a_second_follow_up_is_queued_not_refused(self):
        parent = self.finished_conversation()
        with mock.patch.object(eq.gemini_sessions, "check_active_conflict", return_value=None):
            for start in (False, True):
                with self.subTest(running=start):
                    first = self.submit("gemini", parent_job_id=parent, item_id=f"first-{start}",
                                        check_active_sessions=True)
                    if start:
                        self.assertEqual(self.queue.claim_next("worker").receipt["state"], "running")
                    second = self.submit("gemini", parent_job_id=parent, item_id=f"second-{start}",
                                         check_active_sessions=True)
                    self.assertNotEqual(second, first)
                    self.assertEqual(self.queue.status(second)["state"], "queued")
            with self.assertRaisesRegex(eq.ExecutionAdmissionError, "active_session_conflict"):
                self.submit("gemini", parent_job_id=parent, item_id="second-True", check_active_sessions=True)

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_follow_ups_wait_for_a_running_job_whose_request_cannot_be_read(self):
        self.queue.jobs_per_provider = {"gemini": 3}
        parent = self.finished_conversation()
        running = self.submit("gemini", parent_job_id=parent)
        self.assertEqual(self.queue.claim_next("worker").directory.name, running)
        waiting = self.submit("gemini", resume_session_id="test-session")
        other = self.submit("gemini")
        (self.queue.root / running / "request.json").write_text("{damaged", encoding="utf-8")
        self.assertEqual(self.queue.claim_next("worker").directory.name, other)
        self.assertIsNone(self.queue.claim_next("worker"))
        self.assertEqual(self.queue.status(waiting)["state"], "queued")

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_follow_up_waits_for_a_process_its_conversation_left_behind(self):
        self.queue.jobs_per_provider = {"gemini": 3}
        parent = self.finished_conversation()
        child = self.submit("gemini", parent_job_id=parent)
        self.assertEqual(self.queue.status(child)["state"], "queued")
        eq._atomic_json(self.queue.root / parent / eq.HARNESS_PROCESS_FILENAME, {"pgid": 42})
        with mock.patch.object(self.queue, "_process_unresolved", return_value=True):
            self.assertIsNone(self.queue.claim_next("worker"))
        with mock.patch.object(self.queue, "_process_unresolved", return_value=False):
            self.assertEqual(self.queue.claim_next("worker").directory.name, child)

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_follow_up_waits_for_a_live_job_whose_receipt_cannot_be_read(self):
        self.queue.jobs_per_provider = {"gemini": 3}
        parent = self.finished_conversation()
        running = self.submit("gemini", parent_job_id=parent)
        self.assertEqual(self.queue.claim_next("worker").directory.name, running)
        waiting = self.submit("gemini", resume_session_id="test-session")
        others = [self.submit("gemini") for _ in range(3)]
        folder = self.queue.root / running
        eq._atomic_json(folder / eq.HARNESS_PROCESS_FILENAME, {"pgid": 42})
        (folder / "receipt.json").write_text("{damaged", encoding="utf-8")
        with mock.patch.object(eq, "_orphan_identity", return_value=(42, "still there")):
            self.assertEqual([self.queue.claim_next("worker").directory.name for _ in range(2)], others[:2])
            self.assertIsNone(self.queue.claim_next("worker"))
        with mock.patch.object(eq, "_orphan_identity", return_value=(42, eq.GROUP_GONE)):
            self.assertEqual(self.queue.claim_next("worker").directory.name, waiting)

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_job_from_before_process_records_holds_only_its_conversation_for_a_day(self):
        self.queue.jobs_per_provider = {"gemini": 1}
        parent = self.finished_conversation()
        old = self.submit("gemini", parent_job_id=parent)
        claim = self.queue.claim_next("worker")
        eq._append_step(claim.directory, eq.STEP_PROVIDER_SPAWNED, "begin", 1, 0)
        self.queue._recover_interrupted()
        self.assertEqual(self.queue.status(old)["state"], "blocked")
        waiting, other = self.submit("gemini", resume_session_id="test-session"), self.submit("gemini")
        claim = self.queue.claim_next("worker")
        self.assertEqual(claim.directory.name, other)
        self.queue.execute_claim(claim)
        self.assertIsNone(self.queue.claim_next("worker"))
        later = self.queue.clock() + eq.MAX_QUEUED_JOB_AGE_SECONDS + 1
        with mock.patch.object(self.queue, "clock", return_value=later):
            self.assertEqual(self.queue.claim_next("worker").directory.name, waiting)

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_follow_ups_keep_their_order_while_the_first_waits_to_retry(self):
        self.queue.jobs_per_provider = {"gemini": 3}
        parent = self.finished_conversation()
        first = self.submit("gemini", parent_job_id=parent)
        second = self.submit("gemini", resume_session_id="test-session")
        other = self.submit("gemini")
        path = self.queue.root / first / "receipt.json"
        now = self.queue.clock()
        eq._atomic_json(path, eq._read_json(path) | {"retry_at": now + 60})
        self.assertEqual(self.queue.claim_next("worker").directory.name, other)
        self.assertIsNone(self.queue.claim_next("worker"))
        with mock.patch.object(self.queue, "clock", return_value=now + 61):
            claim = self.queue.claim_next("worker")
            self.assertEqual(claim.directory.name, first)
            self.queue.execute_claim(claim)
            self.assertEqual(self.queue.claim_next("worker").directory.name, second)

    @unittest.skipUnless(os.name == "posix", "POSIX execution stores")
    def test_one_sign_in_check_covers_every_job_and_an_old_lane_is_checked_by_itself(self):
        self.queue.jobs_per_provider = {"gemini": 3}
        parent = self.finished_conversation(old_lane=2)
        self.queue.executor = self.fake_harness("raise AssertionError('not a live test')")
        old = self.submit("gemini", parent_job_id=parent)
        new = [self.submit("gemini") for _ in range(2)]
        home = self.root / ".agent-bridge" / "execution-slots" / "gemini" / "2"
        for folder in (home.parents[2], home.parents[1], home.parent, home):
            folder.mkdir(mode=0o700, exist_ok=True)
        checked = []

        def auth(_peer, _executable, env):
            checked.append(env["HOME"])
            return {"state": "unknown" if env["HOME"] == str(home) else "signed_in"}

        with (mock.patch.dict(os.environ, {"HOME": str(self.root)}),
              mock.patch.object(ew, "_provider_executable", return_value=sys.executable),
              mock.patch.object(ew.health, "auth_status", side_effect=auth),
              mock.patch.object(drift, "quick_check", return_value={}),
              mock.patch.object(drift, "report_attention"),
              mock.patch.object(drift, "requalify_on_detect")):
            self.assertEqual(ew._check_dependencies("fixture", self.cfg, self.queue, {"gemini"}), {"gemini"})
            self.assertEqual(checked, [str(self.root), str(home)])
            self.assertEqual(self.queue.status(old)["wait_reason"], "dependency_hold")
            self.assertEqual([self.queue.claim_next("worker").directory.name for _ in new], new)
            self.assertIsNone(self.queue.claim_next("worker"))

    def test_full_attention_reports_while_idle_and_ignores_scoped_result(self):
        full = {"attention": ["Codex warning"], "blocking_changed": ["codex"]}
        scoped = {"blocking_changed": ["claude"]}
        claude = self.submit("claude")
        with (mock.patch.object(drift, "quick_check", side_effect=[full, full, scoped]) as probe,
              mock.patch.object(drift, "report_attention") as attention,
              mock.patch.object(drift, "requalify_on_detect") as qualify,
              mock.patch.object(ew, "readiness_holds", return_value={})):
            ew._check_dependencies("fixture", self.cfg, self.queue, set())
            ew._check_dependencies("fixture", self.cfg, self.queue, {"claude"})
        self.assertEqual(probe.call_args_list, [
            mock.call("fixture", force_refresh=False),
            mock.call("fixture", force_refresh=False),
            mock.call("fixture", force_refresh=False, providers={"claude"}),
        ])
        self.assertEqual(attention.call_args_list, [mock.call(None, full), mock.call(None, full)])
        self.assertEqual(qualify.call_args_list, [mock.call("fixture", full), mock.call("fixture", full)])
        self.assertEqual(self.queue.status(claude)["wait_reason"], "dependency_hold")

    def test_bad_request_and_unexpected_exception_fail_only_the_job(self):
        bad_request = self.submit()
        raises = self.submit()
        good = self.submit()
        (self.queue.root / bad_request / "request.json").write_text("{", encoding="utf-8")
        completed = threading.Event()

        def send(request, directory):
            if directory.name == raises:
                raise RuntimeError("private error")
            return self.send(request, directory)

        def execute(claim):
            result = original_execute(claim)
            if claim.directory.name == good:
                completed.set()
            return result

        original_execute = self.queue.execute_claim
        self.queue.executor = send
        self.queue.execute_claim = execute
        thread, results = self.start_worker()
        self.assertTrue(completed.wait(WAIT))
        self.request_restart()
        self.join_worker(thread, results)
        self.assertEqual(self.queue.status(bad_request)["state"], "failed")
        self.assertEqual(self.queue.status(raises)["state"], "failed")
        self.assertNotIn("private error", json.dumps(self.queue.status(raises)))
        self.assertEqual(self.sent.get_nowait(), good)

    def test_worker_stops_when_process_cleanup_or_failure_receipt_is_uncertain(self):
        for unavailable in (False, True):
            with self.subTest(receipt_unavailable=unavailable):
                job = self.submit()

                def broken(claim):
                    claim.external_process_pending = True
                    raise RuntimeError("test failure")

                self.queue.execute_claim = broken
                failure = (mock.patch.object(self.queue, "fail_claim", side_effect=OSError)
                           if unavailable else contextlib.nullcontext())
                with (mock.patch.object(drift, "quick_check", return_value={}),
                      mock.patch.object(ew, "readiness_holds", return_value={}), failure):
                    self.assertEqual(self.dispatch(once=True), 1)
                if not unavailable:
                    self.assertEqual(self.queue.status(job)["attention"], "orphaned_harness_unresolved")
                else:
                    self.assertEqual(self.queue.status(job)["state"], "running")

    def test_replacement_honors_the_drain_left_by_a_dead_worker(self):
        interrupted, waiting = (self.submit() for _ in range(2))
        self.queue.claim_next("old-worker")
        self.request_restart()
        self.assertEqual(self.queue.status(waiting)["wait_reason"], "draining")
        replacement = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing,
                                        state_root=str(self.root))
        self.queue = replacement
        self.assertEqual(self.dispatch(once=True), 0)
        self.assertFalse(self.restart_request.exists())
        self.assertEqual(replacement.status(interrupted)["state"], "queued")
        self.assertEqual(replacement.status(waiting)["state"], "queued")
        self.assertTrue(self.sent.empty())
        with (mock.patch.object(drift, "quick_check", return_value={}),
              mock.patch.object(ew, "readiness_holds", return_value={})):
            self.assertEqual(self.dispatch(once=True), 0)
        self.assertEqual(self.sent.get_nowait(), interrupted)

    def test_wait_status_and_summary_expose_only_aggregate_peer_data(self):
        self.queue.clock = lambda: 4000
        first = self.submit(item_id="private-stage-marker", owner_id="private-owner-marker")
        second = self.submit()
        third = self.submit()
        self.queue.claim_next("worker-test")
        status = self.queue.status(third)
        self.assertEqual((status["lane_position"], status["running_ahead"], status["queued_ahead"]), (2, 1, 1))
        self.assertEqual(status["wait_seconds"], 3997)
        rendered = json.dumps(status)
        for secret in (first, second, "private-stage-marker", "private-owner-marker", str(self.repo), str(self.brief)):
            self.assertNotIn(secret, rendered)
        report = self.queue.wait_report()
        self.assertEqual(report["execution_longest_wait_seconds"]["codex"], 3998)
        self.assertEqual(len(report["execution_attention"]), 1)

    @unittest.skipIf(os.name != "posix", "POSIX process-group recovery")
    def test_worker_start_outlasts_a_status_read(self):
        path = self.queue.root / ".execution-worker.lock"
        path.touch(mode=0o600)
        fd = os.open(path, os.O_RDWR)
        self.addCleanup(os.close, fd)
        status_read = eq.host_platform.lock_exclusive(fd, str(path), 0.0)
        status_read.__enter__()
        timer = threading.Timer(0.1, status_read.__exit__, (None, None, None))
        timer.start()
        self.addCleanup(timer.join)
        with ew.WorkerLock(self.queue.root):
            self.assertEqual(self.queue.worker_state(), "running")

    def test_recycled_pid_and_departed_leader_drop_the_stale_record(self):
        for kind, leader in (("recycled", ("different", "42")), ("departed", ("old", "43"))):
            with self.subTest(kind=kind):
                job = self.submit()
                claim = self.queue.claim_next("old-worker")
                record = claim.directory / eq.HARNESS_PROCESS_FILENAME
                eq._atomic_json(record, {"pgid": 42, "leader_pid": 42, "leader_start": "old",
                                         "worker_pid": 41, "worker_start": "old-worker"})
                with (mock.patch.object(eq.host_platform, "process_group_identity", return_value=leader),
                      mock.patch.object(eq.host_platform, "is_own_process_group", return_value=False),
                      mock.patch.object(eq.host_platform, "process_tree_alive", return_value=False),
                      mock.patch.object(eq.host_platform, "terminate_process_tree") as terminate):
                    self.queue = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing)
                terminate.assert_not_called()
                self.assertEqual(self.queue.status(job)["state"], "blocked")
                self.assertFalse(record.exists())

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_slow_drift_probe_does_not_hold_another_lanes_receipt_lock(self):
        codex = self.submit()
        entered, release = self.block_jobs(codex)
        probe = threading.Event()
        finish_probe = threading.Event()
        completed = threading.Event()
        probes = []
        execute = self.queue.execute_claim

        def execute_and_notify(claim):
            result = execute(claim)
            if claim.directory.name == codex:
                completed.set()
            return result

        def drift_check(*_args, providers=None, **_kwargs):
            if providers is not None:
                probes.append(set(providers))
            if providers == {"claude"}:
                probe.set()
                if not finish_probe.wait(WAIT):
                    raise RuntimeError("test probe did not receive release")
            return {}

        self.queue.execute_claim = execute_and_notify
        thread, results = self.start_worker(deps=drift_check)
        self.addCleanup(finish_probe.set)
        self.addCleanup(release[codex].set)
        self.assertTrue(entered[codex].wait(WAIT))
        self.submit()  # The queued Codex lane remains busy during Claude's probe.
        self.submit("claude")
        self.assertTrue(probe.wait(WAIT))
        release[codex].set()
        self.assertTrue(completed.wait(WAIT))
        self.assertEqual(probes, [{"codex"}, {"claude"}])
        self.request_restart()
        finish_probe.set()
        self.join_worker(thread, results)

    def test_hold_and_claim_serialize_across_queue_instances(self):
        job = self.submit()
        other = eq.ExecutionQueue(self.queue.root, None, model_reserved=eq.reserve_nothing,
                                  recover_interrupted=False)
        recorded_claim = threading.Event()
        continue_claim = threading.Event()
        scanning_hold = threading.Event()
        append_step = eq._append_step

        def pause_claim(*args, **kwargs):
            append_step(*args, **kwargs)
            recorded_claim.set()
            if not continue_claim.wait(WAIT):
                raise RuntimeError("test claim did not receive release")

        def hold():
            scanning_hold.set()
            other.hold_dependencies({"codex": ew.READINESS_UNAVAILABLE})

        with mock.patch.object(eq, "_append_step", side_effect=pause_claim):
            results = events.Queue()
            claim_thread = threading.Thread(
                target=lambda: results.put(self.queue.claim_next("worker-test")))
            hold_thread = threading.Thread(target=hold)
            claim_thread.start()
            try:
                self.assertTrue(recorded_claim.wait(WAIT))
                hold_thread.start()
                self.assertTrue(scanning_hold.wait(WAIT))
            finally:
                continue_claim.set()
                claim_thread.join(WAIT)
                if hold_thread.ident is not None:
                    hold_thread.join(WAIT)
        claim = results.get(timeout=WAIT)
        self.assertEqual(self.queue.status(job)["state"], "running")
        self.assertNotIn("waiting_on_dependency", self.queue.status(job))
        self.assertEqual(self.queue.execute_claim(claim)["state"], "complete")

    def test_claim_waits_for_a_hold_that_already_read_the_receipt(self):
        job = self.submit()
        other = eq.ExecutionQueue(self.queue.root, None, model_reserved=eq.reserve_nothing,
                                  recover_interrupted=False)
        holding, release = threading.Event(), threading.Event()
        write = eq._atomic_json

        def pause_hold(path, payload):
            if threading.current_thread() is hold_thread:
                holding.set()
                if not release.wait(WAIT):
                    raise RuntimeError("test hold did not receive release")
            write(path, payload)

        hold_thread = threading.Thread(
            target=lambda: other.hold_dependencies({"codex": ew.READINESS_UNAVAILABLE}))
        results = events.Queue()
        claim_thread = threading.Thread(
            target=lambda: results.put(self.queue.claim_next("worker-test")))
        with mock.patch.object(eq, "_atomic_json", side_effect=pause_hold):
            hold_thread.start()
            try:
                self.assertTrue(holding.wait(WAIT))
                claim_thread.start()
                claim_thread.join(0.5)
                self.assertTrue(claim_thread.is_alive(), "the claim did not wait for the hold")
            finally:
                release.set()
                hold_thread.join(WAIT)
                if claim_thread.ident is not None:
                    claim_thread.join(WAIT)
        self.assertIsNone(results.get(timeout=WAIT))
        self.assertEqual(self.queue.status(job)["state"], "queued")

    def test_new_jobs_keep_original_brief_after_edit_or_delete(self):
        jobs = [self.submit(), self.submit()]
        self.brief.write_text("Edited brief", encoding="utf-8")
        seen = []

        def send(request, directory):
            brief = Path(request["brief"])
            self.assertEqual(brief.parent, directory)
            platform_support.assert_owner_only(self, brief, 0o600)
            seen.append(brief.read_text(encoding="utf-8"))
            return COMPLETE

        self.queue.executor = send
        self.assertEqual(self.queue.run_once("worker-test")["job_id"], jobs[0])
        self.brief.unlink()
        self.assertEqual(self.queue.run_once("worker-test")["job_id"], jobs[1])
        for job in jobs:
            self.assertEqual(self.queue.result(job)["state"], "complete")
        self.assertEqual(seen, ["Original brief", "Original brief"])

    def test_drain_and_single_slot_leave_waiting_jobs_for_restart(self):
        codex = self.submit()
        claude = self.submit("claude")
        entered, release = self.block_jobs(codex, claude)
        thread, results = self.start_worker(single_slot=True)
        for event in release.values():
            self.addCleanup(event.set)
        self.assertTrue(entered[codex].wait(WAIT))
        self.assertEqual(self.queue.state_report(), {"running": 1, "queued": 1})
        self.request_restart()
        self.assertTrue(thread.is_alive())
        self.assertTrue(self.restart_request.is_file())
        self.assertEqual(self.queue.status(claude)["wait_reason"], "draining")
        release[codex].set()
        self.join_worker(thread, results)
        self.assertFalse(entered[claude].is_set())
        self.assertEqual(self.queue.status(claude)["state"], "queued")

    @unittest.skipIf(os.name != "posix", "POSIX process-group recovery")
    def test_unresolved_orphan_blocks_only_its_job(self):
        old = self.submit()
        waiting = self.submit()
        claim = self.queue.claim_next("old-worker")
        record = claim.directory / eq.HARNESS_PROCESS_FILENAME
        eq._atomic_json(record, {"pgid": 42})
        unresolved = {"identity": "process identity could not be verified",
                      "manual_cleanup_may_be_needed": True}
        with mock.patch.object(eq, "_reap_orphaned_harness", return_value=unresolved):
            recovered = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing)
        self.assertEqual(recovered.lane_status()["codex"], "free")
        self.assertEqual(recovered.status(old)["attention"], "orphaned_harness_unresolved")
        self.assertEqual(recovered.run_once("new-worker")["job_id"], waiting)
        self.assertEqual(recovered.result(waiting)["provider_slot"], 1)
        self.assertIsNone(recovered.run_once("new-worker"))

    def test_once_claims_only_the_oldest_job_across_lanes(self):
        codex = self.submit()
        claude = self.submit("claude")
        with (mock.patch.object(drift, "quick_check", return_value={}),
              mock.patch.object(ew, "readiness_holds", return_value={})):
            self.assertEqual(self.dispatch(once=True), 0)
        self.assertEqual(self.queue.state_report(), {"complete": 1, "queued": 1})
        self.assertEqual(self.queue.status(codex)["state"], "complete")
        self.assertEqual(self.queue.status(claude)["state"], "queued")

    def test_stage_ledger_reopens_after_the_file_is_replaced(self):
        path = self.root / "ledger.sqlite3"
        router = StageRouter(path, clock=lambda: 5.0)
        router.observe_capacity(CapacityObservation("codex", router.clock(), router.clock() + 120,
                                                    True, "fixture"), trusted=True)
        stage = router.register("item-1", "implement", allowed_routes=["codex"],
                                  preferred_routes=["codex"])
        binding = router.assign("item-1", "implement", owner_id="owner", lease_seconds=120,
                                expected_revision=stage["revision"])
        job = self.submit(stage_revision=binding["revision"], stage_assignment=binding["assignment"])
        moved = path.with_suffix(".away")
        path.replace(moved)
        path.write_bytes(b"unreadable ledger")
        self.queue._stage_router = StageRouter(path, existing_only=True, clock=router.clock)
        self.assertEqual(self.queue.run_once("worker-test")["wait_reason"],
                         "dependency_hold")
        self.assertTrue(self.sent.empty())
        moved.replace(path)
        self.assertEqual(self.run_after_retry()["state"], "complete")
        self.assertEqual(self.sent.get_nowait(), job)

    def test_wsl_rechecks_ledger_after_canaries_before_sending_payload(self):
        from agent_bridge.orchestration import windows_wsl_runtime as runtime

        stage_router = mock.MagicMock()
        self.queue._stage_router = stage_router
        job = self.submit()
        directory = self.queue.root / job
        payload = SimpleNamespace(stdin_data="test payload")
        refuse = True

        def runtime_run(request, *, platform_name, ops):
            ops.run_host(["canary"])
            if refuse:
                stage_router.require_live_execution_binding.side_effect = OSError("test ledger unavailable")
            try:
                ops.run_host(["provider"], stdin_data=request.stdin_data)
            except runtime.WindowsWslRuntimeError as exc:
                return runtime.RuntimeResult(status=runtime.STATUS_ABORTED, reason=exc.reason)
            return runtime.RuntimeResult(status=runtime.STATUS_COMPLETED, reason=runtime.REASON_OK)

        def execute(request, selected):
            result = ew._run_wsl_job(payload, platform_name="win32")
            self.assertTrue(result.ok)
            return self.send(request, selected)

        execute.records_provider_spawn = True
        self.queue.executor = execute
        with (mock.patch.object(runtime, "run_job", side_effect=runtime_run),
              mock.patch.object(runtime.HostOps, "run_host") as run_host):
            self.assertEqual(self.queue.run_once("worker-test")["wait_reason"],
                             "dependency_hold")
            self.assertEqual([call.args[0] for call in run_host.call_args_list], [["canary"]])
            self.assertNotIn(eq.STEP_PROVIDER_SPAWNED,
                             {step["step"] for step in eq._read_steps(directory)})

            def check_record(argv, **kwargs):
                if argv == ["provider"]:
                    self.assertIn(eq.STEP_PROVIDER_SPAWNED,
                                  {step["step"] for step in eq._read_steps(directory)})

            refuse = False
            stage_router.require_live_execution_binding.side_effect = None
            run_host.side_effect = check_record
            self.assertEqual(self.run_after_retry()["state"], "complete")
            self.assertEqual(self.sent.get_nowait(), job)

    def test_gemini_retry_is_durable_and_next_job_runs_first(self):
        with mock.patch.object(gemini_sessions, "check_active_conflict", return_value=None):
            job = self.submit("gemini", check_active_sessions=True)
        other = self.submit("gemini")
        now = [100.0]
        self.queue.clock = lambda: now[0]
        with mock.patch.object(gemini_sessions, "check_active_conflict", return_value={"reason": "active"}):
            held = self.queue.run_once("worker-test")
        self.assertEqual(held["wait_reason"], "active_session_conflict")
        self.assertEqual(held["retry_at"], 160)
        self.assertTrue(self.sent.empty())
        recovered = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing,
                                      state_root=str(self.root), clock=lambda: now[0])
        self.assertEqual(recovered.run_once("new-worker")["job_id"], other)
        self.assertIsNone(recovered.run_once("new-worker"))
        now[0] = 160
        with mock.patch.object(gemini_sessions, "check_active_conflict", return_value=None):
            self.assertEqual(recovered.run_once("new-worker")["job_id"], job)
        self.assertEqual([self.sent.get_nowait(), self.sent.get_nowait()], [other, job])

    def test_review_worktrees_are_ignored_and_a_clean_running_gemini_task_counts(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.repo, env=git_env(), check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False)

        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo,
                                       env=git_env(), text=True, shell=False).strip()
        task_root = self.queue.root / "sample" / "harness"
        for i, provider in enumerate(("codex", "claude", "gemini")):
            review = task_root / f"review-{i:032x}"
            review.mkdir(parents=True)
            worktree = review / "worktree"
            git("worktree", "add", "--detach", str(worktree), head)
            (worktree / "untracked").write_text("review scratch", encoding="utf-8")
            if i != 2:
                eq._atomic_json(review / "receipt.json", {"reviewer_provider": provider, "status": "running"})
        for route in ("codex-subscription-cli", "claude-subscription-cli", "aider"):
            job = task_root / route
            job.mkdir()
            worktree = job / "generation-worktree"
            git("worktree", "add", "--detach", str(worktree), head)
            (worktree / "dirty").write_text("private scratch", encoding="utf-8")
            eq._atomic_json(job / "receipt.json", {"route": route, "status": "running"})
        with mock.patch.object(gemini_sessions, "_query_antigravity_ls", return_value=([], {"status": "ok"})):
            self.assertIsNone(gemini_sessions.check_active_conflict(
                self.root, str(self.repo), base=head, brain_root=self.root / "empty"))
            genuine = self.root / "gemini-job"
            genuine.mkdir()
            git("worktree", "add", "--detach", str(genuine / "generation-worktree"), head)
            eq._atomic_json(genuine / "receipt.json",
                            {"route": "gemini-subscription-cli", "status": "running"})
            conflict = gemini_sessions.check_active_conflict(
                self.root, str(self.repo), base=head, brain_root=self.root / "empty")
        self.assertEqual(Path(conflict["worktree"]).resolve(), (genuine / "generation-worktree").resolve())

    def test_gemini_build_submits_while_a_review_runs(self):
        """A running review never blocks a new build, even with guard files and a head ahead of base."""
        def git(*args, cwd=self.repo):
            return subprocess.run(["git", *args], cwd=cwd, env=git_env(), check=True, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False).stdout.strip()

        base = git("rev-parse", "HEAD")
        (self.repo / "reviewed.txt").write_text("reviewed change", encoding="utf-8")
        git("add", "reviewed.txt")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-m", "reviewed")
        head = git("rev-parse", "HEAD")
        git("reset", "--hard", base)

        # The gate uses one item for a repository, so the two share it here.
        review = self.submit("gemini", kind="review", base=base, head=head, item_id="shared",
                             author_provider="claude", verify_argv=[])
        entered, release = self.block_jobs(review)
        thread, results = self.start_worker()
        self.assertTrue(entered[review].wait(WAIT))
        try:
            worktree = self.queue.root / review / "harness" / f"review-{'a' * 32}" / "worktree"
            worktree.parent.mkdir(parents=True)
            git("worktree", "add", "--detach", str(worktree), head)
            (worktree / ".agents").mkdir()
            (worktree / ".agents" / "guard.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(gemini_sessions, "_query_antigravity_ls",
                                   return_value=([], {"status": "ok"})), \
                    mock.patch.object(gemini_sessions, "_scan_brain_root", return_value={}), \
                    mock.patch.object(self.queue, "_gemini_executable", return_value=None):
                build = self.submit("gemini", base=base, item_id="shared", check_active_sessions=True)
                # Stop claims while the mocks hold, so the build never looks for real sessions.
                self.stop_worker()
            self.assertEqual(self.queue.status(review)["state"], "running")
            self.assertEqual(self.queue.status(build)["state"], "queued")
        finally:
            self.queue.executor = self.send
            release[review].set()

    def fake_harness(self, code, **kwargs):
        harness = self.root / "fake_harness.py"
        harness.write_text(code, encoding="utf-8")
        return eq.SubprocessHarnessExecutor(eq.Harnesses(
            codex=harness, claude=harness, python=Path(sys.executable), gemini=harness, **kwargs))

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_stage_reassignment_in_harness_preparation_prevents_spawn(self):
        stage_router = mock.MagicMock()
        self.queue._stage_router = stage_router
        self.queue.executor = self.fake_harness("raise RuntimeError('must not start')\n")
        job = self.submit()
        claim = self.queue.claim_next("worker-test")

        def reassign(*_args):
            stage_router.require_live_execution_binding.side_effect = eq.RoutingError("reassigned")
            return "", {"attached": False}

        with (mock.patch.object(eq.rulebook_attach, "build", side_effect=reassign),
              mock.patch.object(eq.bridge_config, "load", return_value=SimpleNamespace(rulebook=None)),
              mock.patch.object(eq.job_source, "verify_job_source", return_value=[])):
            self.assertEqual(self.queue.execute_claim(claim)["state"], "blocked")
        self.assertFalse((claim.directory / "harness.stdout").exists())
        self.assertFalse((claim.directory / eq.HARNESS_PROCESS_FILENAME).exists())
        self.assertEqual(self.queue.result(job)["error_detail"], "execution_stage_binding_invalid")

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_ledger_becomes_unreadable_after_group_is_recorded(self):
        stage_router = mock.MagicMock()
        self.queue._stage_router = stage_router
        self.queue.executor = self.fake_harness('print(\'{"ok":true,"status":"complete"}\')\n')
        job = self.submit()
        directory = self.queue.root / job
        record = eq._record_harness_process

        def record_and_break_ledger(*args):
            result = record(*args)
            stage_router.require_live_execution_binding.side_effect = OSError("test ledger unavailable")
            return result

        with mock.patch.object(eq, "_record_harness_process", side_effect=record_and_break_ledger):
            result = self.queue.run_once("worker-test")
        self.assertEqual(result["wait_reason"], "dependency_hold")
        self.assertFalse((directory / "harness.stdout").exists())
        self.assertFalse((directory / eq.HARNESS_PROCESS_FILENAME).exists())
        self.assertNotIn(eq.STEP_PROVIDER_SPAWNED,
                         {step["step"] for step in eq._read_steps(directory)})
        self.assertFalse((directory / eq.SCRATCH_FILENAME).exists())
        stage_router.require_live_execution_binding.side_effect = None
        self.assertEqual(self.run_after_retry()["state"], "complete")

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_quiet_helper_left_by_a_tool_is_stopped_and_the_result_is_kept(self):
        helper = self.root / "helper.pid"
        self.queue.executor = self.fake_harness(
            "import json, subprocess, sys\n"
            "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"open({str(helper)!r}, 'w').write(str(helper.pid))\n"
            "print(json.dumps({'ok': True, 'status': 'complete'}))\n")
        job = self.submit()
        self.assertEqual(self.queue.run_once("worker-test")["state"], "complete")
        self.assertFalse(eq.host_platform.process_alive(int(helper.read_text())))
        self.assertFalse((self.queue.root / job / eq.HARNESS_PROCESS_FILENAME).exists())

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_scratch_is_short_enough_for_a_socket_and_is_removed(self):
        used = self.root / "scratch.txt"
        self.queue.executor = self.fake_harness(
            "import os, pathlib, socket\n"
            "scratch = pathlib.Path(os.environ['TMPDIR'])\n"
            "assert scratch.stat().st_mode & 0o777 == 0o700\n"
            "with socket.socket(socket.AF_UNIX) as probe:\n"
            "    probe.bind(str(scratch / ('s' * 40)))\n"
            f"pathlib.Path({str(used)!r}).write_text(str(scratch))\n"
            "print('{\"ok\":true,\"status\":\"complete\"}')\n")
        self.submit()
        self.assertEqual(self.queue.run_once("worker-test")["state"], "complete")
        self.assertFalse(Path(used.read_text()).exists())

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_scratch_cleanup_ignores_a_path_it_did_not_create(self):
        job = self.queue.root / self.submit()
        keep = self.root / "agent-bridge-job-keep"
        keep.mkdir()
        (job / eq.SCRATCH_FILENAME).write_text(json.dumps({"path": str(keep)}), encoding="utf-8")
        eq._clear_scratch(job)
        self.assertTrue(keep.is_dir())

    def test_unreadable_ledger_keeps_the_order_then_steps_aside(self):
        stage_router = mock.MagicMock()
        stage_router.require_live_execution_binding.side_effect = OSError("test ledger unavailable")
        self.queue._stage_router = stage_router
        first, second = self.submit(), self.submit()
        other = self.submit("claude")
        now = self.queue.clock()
        with mock.patch.object(self.queue, "clock", side_effect=lambda: now):
            held = [self.queue.run_once("worker-test") for _ in range(3)]
            # The younger Codex job waits its turn; the other lane does not.
            self.assertEqual([row and row["job_id"] for row in held], [first, other, None])
            self.assertEqual(held[0]["retry_at"], now + eq.LEDGER_RETRY_SECONDS)
            for _ in range(eq.LEDGER_ORDERED_RETRIES):
                now += eq.LEDGER_RETRY_SECONDS
                last = self.queue.run_once("worker-test", allowed_providers={"codex"})
                self.assertEqual(last["job_id"], first)
            # A long outage for one job no longer holds the lane.
            self.assertEqual(last["retry_at"], now + eq.LAUNCH_RETRY_SECONDS)
            stage_router.require_live_execution_binding.side_effect = None
            result = self.queue.run_once("worker-test", allowed_providers={"codex"})
        self.assertEqual((result["job_id"], result["state"]), (second, "complete"))

    def test_short_ledger_outage_runs_the_oldest_job_first(self):
        stage_router = mock.MagicMock()
        stage_router.require_live_execution_binding.side_effect = OSError("test ledger unavailable")
        self.queue._stage_router = stage_router
        first, second = self.submit(), self.submit()
        self.queue.run_once("worker-test")
        stage_router.require_live_execution_binding.side_effect = None
        self.assertIsNone(self.queue.run_once("worker-test"))
        self.assertEqual(self.run_after_retry()["job_id"], first)
        self.assertEqual(self.queue.run_once("worker-test")["job_id"], second)

    def test_zombie_placeholder_is_not_proof_that_a_group_is_gone(self):
        record = {"pgid": 42, "leader_pid": 42, "leader_start": "old",
                  "worker_pid": 41, "worker_start": "old-worker"}
        with (mock.patch.object(eq.host_platform, "process_group_identity", return_value=("-", "42")),
              mock.patch.object(eq.host_platform, "is_own_process_group", return_value=False),
              mock.patch.object(eq.host_platform, "process_tree_alive", return_value=True)):
            verified, reason = eq._orphan_identity(record)
        self.assertFalse(verified)
        self.assertNotEqual(reason, eq.GROUP_GONE)

    def test_finished_harness_never_signals_a_recycled_group(self):
        job = self.queue.root / self.submit()
        eq._atomic_json(job / eq.HARNESS_PROCESS_FILENAME, {"pgid": 42, "leader_pid": 42, "leader_start": "old"})
        process = mock.Mock(pid=42)
        process.poll.return_value = 0
        for start, signalled in (("new", False), ("old", True), ("", True)):
            with self.subTest(start=start):
                alive = [True]
                with (mock.patch.object(eq.host_platform, "process_group_identity", return_value=(start, "42")),
                      mock.patch.object(eq.host_platform, "process_tree_alive", side_effect=lambda _pid: alive[0]),
                      mock.patch.object(eq.host_platform, "terminate_process_tree",
                                        side_effect=lambda *_: alive.__setitem__(0, False) or {}) as terminate):
                    eq._close_harness_group(process, job)
                self.assertEqual(terminate.called, signalled)

    def test_harness_group_without_proof_of_ownership_is_never_signalled(self):
        process = mock.Mock(pid=42)
        process.poll.return_value = 0
        for name, record, identity in (
            ("no record", None, ("new", "42")), ("no record, leader gone", None, ("", "")),
            ("unreadable record", "not json", ("new", "42")),
            ("record without a start time", {"leader_start": ""}, ("new", "42")),
            ("record with a placeholder", {"leader_start": "-"}, ("-", "42")),
            ("zombie in the group", {"leader_start": "old"}, ("-", "42")),
            ("probe failed", {"leader_start": "old"}, None),
        ):
            with self.subTest(name=name):
                job = self.root / name.replace(" ", "-").replace(",", "")
                job.mkdir()
                if isinstance(record, dict):
                    eq._atomic_json(job / eq.HARNESS_PROCESS_FILENAME, record)
                elif record is not None:
                    (job / eq.HARNESS_PROCESS_FILENAME).write_text(record, encoding="utf-8")
                with (mock.patch.object(eq.host_platform, "process_group_identity", return_value=identity),
                      mock.patch.object(eq.host_platform, "process_tree_alive", return_value=True),
                      mock.patch.object(eq, "ORPHAN_REAP_GRACE_SECONDS", 0),
                      mock.patch.object(eq.host_platform, "terminate_process_tree") as terminate):
                    self.assertFalse(eq._close_harness_group(process, job))
                terminate.assert_not_called()

    def test_reaping_the_leader_is_noticed_before_its_group_is_judged(self):
        process = mock.Mock(pid=42)
        alive = [True]
        process.poll.side_effect = lambda: alive.__setitem__(0, False) or 0
        with mock.patch.object(eq.host_platform, "process_tree_alive", side_effect=lambda _pid: alive[0]):
            self.assertEqual(eq._harness_group_state(process, self.root), "gone")

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_scratch_name_already_taken_is_left_alone(self):
        job = self.queue.root / self.submit()
        taken = eq._make_scratch(job)
        self.addCleanup(taken.rmdir)
        (job / eq.SCRATCH_FILENAME).unlink()
        with (mock.patch.object(eq.secrets, "token_hex",
                                return_value=taken.name.removeprefix(eq.SCRATCH_PREFIX)),
              self.assertRaises(FileExistsError)):
            eq._make_scratch(job)
        eq._clear_scratch(job)
        self.assertTrue(taken.is_dir())

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_scratch_replaced_by_a_link_is_not_followed(self):
        job = self.queue.root / self.submit()
        scratch = eq._make_scratch(job)
        target = self.root / "target"
        target.mkdir()
        target.chmod(0o500)
        self.addCleanup(lambda: scratch.is_symlink() and scratch.unlink())

        def swap(path, **kwargs):
            os.rmdir(path)
            os.symlink(target, path)

        with mock.patch.object(eq.shutil, "rmtree", side_effect=swap):
            eq._clear_scratch(job)
        self.assertEqual(target.stat().st_mode & 0o777, 0o500)

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_scratch_with_a_read_only_folder_is_removed(self):
        job = self.queue.root / self.submit()
        scratch = eq._make_scratch(job)
        locked = scratch / "locked"
        locked.mkdir()
        (locked / "file").write_text("x", encoding="utf-8")
        locked.chmod(0o500)
        eq._clear_scratch(job)
        self.assertFalse(scratch.exists())
        self.assertFalse((job / eq.SCRATCH_FILENAME).exists())

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_scratch_is_removed_when_the_launch_fails(self):
        self.queue.executor = self.fake_harness("raise RuntimeError('must not start')\n")
        made = []
        make = eq._make_scratch
        self.submit()
        with (mock.patch.object(eq, "_make_scratch", side_effect=lambda job: made.append(make(job)) or made[-1]),
              mock.patch.object(eq.SubprocessHarnessExecutor, "_spawn", side_effect=OSError("no process"))):
            self.assertEqual(self.queue.run_once("worker-test")["state"], "failed")
        self.assertFalse(made[0].exists())

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_restart_removes_scratch_a_finished_job_left(self):
        job = self.submit()
        self.assertEqual(self.queue.run_once("worker-test")["state"], "complete")
        scratch = eq._make_scratch(self.queue.root / job)
        eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing)
        self.assertFalse(scratch.exists())

    @unittest.skipIf(os.name == "nt", "Windows deliberately has one slot")
    def test_a_signed_out_provider_starts_nothing_and_a_full_one_is_not_checked(self):
        self.queue.jobs_per_provider = {"codex": 2}
        for _ in range(3):
            self.submit()
        self.queue.ready_slots = {"codex": set()}
        self.assertIsNone(self.queue.claim_next("worker"))
        self.assertEqual(self.queue.slots_to_probe({"codex"}), {"codex": {1}})
        self.queue.ready_slots = {"codex": {1}}
        for _ in range(2):
            self.assertIsNotNone(self.queue.claim_next("worker"))
        self.assertIsNone(self.queue.claim_next("worker"))
        self.assertEqual(self.queue.slots_to_probe({"codex"}), {"codex": set()})

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_lane_raises_after_spawn_reaps_it_and_continues(self):
        codex = self.submit()
        waiting = self.submit()
        claude = self.submit("claude")
        gemini = self.submit("gemini")
        config = self.root / "claude-home"
        config.mkdir(mode=0o700)
        with mock.patch.object(eq.claude_config, "is_ready", return_value=True):
            self.queue.executor = self.fake_harness(
                "import time\nprint('started', flush=True)\ntime.sleep(120)\n", claude_config_dir=config)
        overlap = threading.Barrier(3)
        released = threading.Event()
        failure_recorded = threading.Event()
        cleanup = self.queue.fail_claim
        failed_process = []
        waiting_finished = threading.Event()
        original_execute = self.queue.execute_claim

        def capture(process, *, stdout_path, **_kwargs):
            self.assertEqual(process.stdout.readline(), b"started\n")
            if stdout_path.parent.name != waiting:
                overlap.wait(WAIT)
            if stdout_path.parent.name == codex:
                failed_process.append(process)
                raise RuntimeError("capture crashed")
            if not released.wait(WAIT):
                raise RuntimeError("test lane did not receive release")
            process.kill()
            process.wait(WAIT)
            process.stdout.close()
            process.stderr.close()
            stdout_path.write_text('{"ok":true,"status":"complete"}\n', encoding="utf-8")
            stream = SimpleNamespace(sha256="", bytes=0, overflowed=False)
            return SimpleNamespace(stdout=stream, stderr=stream, returncode=0, failure=None)

        def fail_claim(claim):
            unresolved = cleanup(claim)
            failure_recorded.set()
            return unresolved

        def execute(claim):
            result = original_execute(claim)
            if claim.directory.name == waiting:
                waiting_finished.set()
            return result

        self.queue.fail_claim = fail_claim
        self.queue.execute_claim = execute
        with (mock.patch.object(eq, "capture_process", side_effect=capture),
              mock.patch.object(eq.claude_config, "is_ready", return_value=True)):
            thread, results = self.start_worker()
            try:
                self.assertTrue(failure_recorded.wait(WAIT))
                self.assertTrue(thread.is_alive())
                self.assertIsNotNone(failed_process[0].poll())
                receipt = eq._read_json(self.queue.root / codex / "receipt.json")
                self.assertEqual(receipt["error"], "execution_lane_failed")
                self.assertFalse(receipt["orphaned_harness"]["manual_cleanup_may_be_needed"])
            finally:
                released.set()
            self.assertTrue(waiting_finished.wait(WAIT))
            self.request_restart()
            self.join_worker(thread, results)
        self.assertEqual(self.queue.status(waiting)["state"], "complete")
        self.assertEqual(self.queue.status(claude)["state"], "complete")
        self.assertEqual(self.queue.status(gemini)["state"], "complete")
        recovered = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing)
        self.assertTrue(recovered.result(codex)["provider_send_may_have_happened"])

    def test_crashes_between_claim_and_receipt_do_not_repeat_a_possible_send(self):
        class Crash(BaseException):
            pass

        real_step = eq._append_step
        real_json = eq._atomic_json
        for point in ("claim_lock", "claim_step", "running", "stage_rechecked",
                      "spawn_begin", "send", "provider_exited", "receipt", "result_written"):
            with self.subTest(point=point):
                job = self.submit()
                attempts = []

                def append(directory, step, phase, *args):
                    if point == "claim_lock" and step == "claimed":
                        raise Crash
                    real_step(directory, step, phase, *args)
                    if (point, step, phase) in {
                        ("claim_step", "claimed", "commit"), ("stage_rechecked", "stage_rechecked", "commit"),
                        ("spawn_begin", eq.STEP_PROVIDER_SPAWNED, "begin"),
                        ("provider_exited", "provider_exited", "commit"),
                        ("result_written", "result_written", "commit"),
                    }:
                        raise Crash

                def write(path, row):
                    real_json(path, row)
                    if path.name == "receipt.json" and (point, row["state"]) in {
                        ("running", "running"), ("receipt", "complete"),
                    }:
                        raise Crash

                def send(_request, directory):
                    attempts.append(directory.name)
                    if point == "send" and len(attempts) == 1:
                        raise Crash
                    return COMPLETE

                self.queue.executor = send
                with (mock.patch.object(eq, "_append_step", side_effect=append),
                      mock.patch.object(eq, "_atomic_json", side_effect=write),
                      self.assertRaises(Crash)):
                    self.queue.execute_claim(self.queue.claim_next("old-worker"))
                self.queue = eq.ExecutionQueue(self.queue.root, send, model_reserved=eq.reserve_nothing)
                retry = self.queue.run_once("replacement")
                if point in {"claim_step", "running", "stage_rechecked"}:
                    self.assertEqual(retry["state"], "complete")
                else:
                    self.assertIsNone(retry)
                sent = point not in {"claim_lock", "spawn_begin"}
                self.assertEqual(attempts, [job] if sent else [])
                self.assertIsNone(self.queue.run_once("replacement"))

    @unittest.skipIf(os.name != "posix", "POSIX process-group records")
    def test_separate_provider_group_has_a_record_before_spawn_and_until_exit(self):
        job = self.submit()
        directory = self.queue.root / job
        record = directory / runner.EXECUTION_PROCESS_FILENAME
        original_spawn = runner.platform.spawn_isolated

        def spawn(*args, **kwargs):
            self.assertEqual(eq._read_json(record)["phase"], "pre_spawn")
            return original_spawn(*args, **kwargs)

        def verify(line):
            if line.strip() == b"provider running":
                state = eq._read_json(record)
                self.assertEqual(state["phase"], "spawned")
                self.assertEqual(state["worker_pid"], os.getpid())
                self.assertGreater(state["pgid"], 1)
            return None

        with (mock.patch.dict(os.environ, {runner.EXECUTION_PROCESS_ENV: str(record)}),
              mock.patch.object(runner.platform, "process_identity", return_value="fixture"),
              mock.patch.object(runner.platform, "spawn_isolated", side_effect=spawn)):
            result = runner.run([sys.executable, "-c", "print('provider running', flush=True)"],
                                cwd=str(directory), env=dict(os.environ), stdin_data="", timeout=10,
                                grace=1, stdout_cap=1024, stderr_cap=1024, abort_on_stdout_line=verify)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.aborted, result.abort_detail)
        self.assertFalse(record.exists())

    @unittest.skipIf(os.name != "posix", "POSIX process-group records")
    def test_a_provider_that_exits_at_once_leaves_no_record(self):
        """macOS cannot name the group of a finished process, so a quick call must not look unresolved."""
        record = self.root / runner.EXECUTION_PROCESS_FILENAME
        with (mock.patch.dict(os.environ, {runner.EXECUTION_PROCESS_ENV: str(record)}),
              mock.patch.object(runner.platform, "isolated_process_group", return_value=None)):
            for _ in range(2):
                result = runner.run(["/bin/sh", "-c", "exit 0"], cwd=str(self.root), env=dict(os.environ),
                                    stdin_data="", timeout=10, grace=1, stdout_cap=1024, stderr_cap=1024)
                self.assertEqual((result.returncode, result.spawn_failed), (0, False))
                self.assertFalse(record.exists())

    @unittest.skipIf(os.name != "posix", "POSIX process-group recovery")
    def test_killed_worker_recovers_three_claims_without_resending_spawned_jobs(self):
        codex = self.submit()
        claude = self.submit("claude")
        gemini = self.submit("gemini")
        harness = self.root / "fake_harness.py"
        harness.write_text("import time\nprint('sent', flush=True)\ntime.sleep(120)\n",
                           encoding="utf-8")
        worker_code = r"""
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, sys.argv[1])
from agent_bridge.orchestration import execution_queue as eq, execution_worker as ew

root, harness, unspawned = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
cfg = SimpleNamespace(execution_queue_root=root)
block = threading.Event()
# Supply a deterministic process identity in this fixture. The recovery side
# checks it alongside the real process group and the dead worker's identity.
eq.host_platform.process_identity = lambda pid: f"fixture-{pid}"
original_execute = eq.ExecutionQueue.execute_claim

def execute(queue, claim):
    if claim.directory.name == unspawned:
        os.write(1, f"{claim.directory.name} 0\n".encode("ascii"))
        block.wait(120)
    return original_execute(queue, claim)

def capture(process, *, stdout_path, **kwargs):
    if process.stdout.readline() == b"sent\n":
        os.write(1, f"{stdout_path.parent.name} {process.pid}\n".encode("ascii"))
    block.wait(120)

with (ew.WorkerLock(root),
      mock.patch.object(eq.claude_config, "is_ready", return_value=True),
      mock.patch.object(eq.ExecutionQueue, "execute_claim", execute),
      mock.patch.object(eq, "capture_process", side_effect=capture),
      mock.patch.object(ew, "_check_dependencies", side_effect=lambda *a, **kw: a[3])):
    executor = eq.SubprocessHarnessExecutor(eq.Harnesses(
        codex=harness, claude=harness, python=Path(sys.executable), gemini=harness,
        claude_config_dir=root))
    queue = eq.ExecutionQueue(root, executor, model_reserved=eq.reserve_nothing, state_root=str(root.parent))
    ew._dispatch(queue, "fixture", str(root / "restart.lock"), root / "restart.json",
                 "fixture-config", cfg, once=False, interval=0.01,
                 stopping=lambda: False, single_slot=False)
"""
        launched = {}
        try:
            with subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(SRC), str(self.queue.root),
                     str(harness), gemini], stdout=subprocess.PIPE, bufsize=0, shell=False) as worker:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(worker.stdout, selectors.EVENT_READ)
                        for _ in range(3):
                            self.assertTrue(selector.select(WAIT))
                            job, pid = worker.stdout.readline().decode("ascii").split()
                            launched[job] = int(pid)
                    self.assertEqual(set(launched), {codex, claude, gemini})
                    self.assertEqual(launched[gemini], 0)
                    self.assertTrue(all(launched[job] > 1 for job in (codex, claude)))
                    self.assertEqual(self.queue.state_report(), {"running": 3})
                finally:
                    worker.kill()
                    worker.wait(WAIT)

            def identity(pid):
                try:
                    return f"fixture-{pid}", str(os.getpgid(pid))
                except ProcessLookupError:
                    return "", ""

            with (ew.WorkerLock(self.queue.root),
                  mock.patch.object(eq.host_platform, "process_group_identity", side_effect=identity)):
                recovered = eq.ExecutionQueue(self.queue.root, self.send, model_reserved=eq.reserve_nothing,
                                              state_root=str(self.root))
                for job in (codex, claude):
                    result = recovered.result(job)
                    self.assertEqual(result["state"], "blocked")
                    self.assertTrue(result["provider_send_may_have_happened"])
                    self.assertTrue(result["orphaned_harness"]["signalled"])
                self.assertEqual(recovered.run_once("replacement")["job_id"], gemini)
                self.assertIsNone(recovered.run_once("replacement"))
            self.assertEqual(self.sent.get_nowait(), gemini)
            self.assertTrue(self.sent.empty())
        finally:
            for pid in launched.values():
                if pid > 1:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
