"""Offline tests for the execution step ledger and safe resume after interruption."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_bridge.orchestration.execution_queue import (
    HARNESS_PROCESS_FILENAME, MAX_RESUMES, ExecutionQueue, _append_step, _read_steps,
    reserve_nothing,
)
from agent_bridge.platform import platform as platform_host
from git_fixture import make_git_repo
from sqlite_teardown import cleanup_temporary_directory
from test_execution_dispatcher import FakeExecutor


class LedgerFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        make_git_repo(self.repo)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Synthetic implementation brief", encoding="utf-8")
        self.fake = FakeExecutor()
        self.queue = self.open_queue()

    def tearDown(self):
        cleanup_temporary_directory(self.temp)

    def open_queue(self, recover=True):
        return ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 100.0,
                              recover_interrupted=recover, model_reserved=reserve_nothing)

    def submit(self):
        return self.queue.submit(
            caller="codex", provider="claude", repo=str(self.repo), brief=str(self.brief),
            base="HEAD", classification="synthetic", model="sonnet", effort="medium",
            verify_argv=[["pytest", "-q"]], timeout_seconds=90, paid_fallback=False,
            item_id="item-1", stage="implement", owner_id="owner-1", stage_revision=1)

    def directory(self, job):
        return self.root / "queue" / job["job_id"]

    def receipt(self, job):
        return json.loads((self.directory(job) / "receipt.json").read_text())

    def interrupt(self, job, *steps):
        """Leave the job as a dead worker would: running, claimed, with steps."""
        directory = self.directory(job)
        receipt = self.receipt(job)
        attempt = receipt.get("resume_count", 0)
        (directory / "claim.lock").write_bytes(b"")
        receipt.update(state="running", worker_id="dead-worker", started_at=99.0)
        (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        for step, phase in steps:
            _append_step(directory, step, phase, 99.0, attempt)


class StepLedgerTests(LedgerFixture, unittest.TestCase):
    def test_completed_job_records_every_step_in_order(self):
        job = self.submit()
        self.queue.run_once("worker-1")
        records = _read_steps(self.directory(job))
        # The fake executor does not mark its own spawn, so the queue does.
        self.assertEqual([(r["step"], r["phase"]) for r in records], [
            ("claimed", "commit"), ("stage_rechecked", "commit"),
            ("provider_spawned", "begin"), ("provider_exited", "commit"),
            ("result_written", "commit")])
        self.assertEqual(len({r["step_id"] for r in records}), len(records))

    def test_append_is_idempotent_by_step_id(self):
        job = self.submit()
        directory = self.directory(job)
        for _ in range(3):
            _append_step(directory, "claimed", "commit", 1.0, 0)
        _append_step(directory, "claimed", "begin", 1.0, 0)
        _append_step(directory, "claimed", "commit", 1.0, 1)
        records = _read_steps(directory)
        self.assertEqual([(r["phase"]) for r in records], ["commit", "begin", "commit"])
        self.assertEqual(len({r["step_id"] for r in records}), 2)

    def test_interrupted_before_spawn_requeues_and_then_succeeds(self):
        job = self.submit()
        self.interrupt(job, ("claimed", "commit"), ("stage_rechecked", "commit"))
        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "queued")
        self.assertEqual(receipt["resume_count"], 1)
        self.assertEqual(receipt["resume_reason"], "resumed_after_interruption")
        self.assertFalse((self.directory(job) / "claim.lock").exists())
        result = self.queue.run_once("worker-2")
        self.assertEqual(result["state"], "complete")
        self.assertEqual(len(self.fake.requests), 1)

    def test_interrupted_after_spawn_stays_blocked_with_last_step(self):
        job = self.submit()
        self.interrupt(job, ("claimed", "commit"), ("stage_rechecked", "commit"),
                       ("provider_spawned", "begin"))
        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "blocked")
        self.assertEqual(receipt["error"], "interrupted_requires_reconciliation")
        self.assertEqual(receipt["last_step"], "provider_spawned")
        self.assertIs(receipt["provider_send_may_have_happened"], True)
        self.assertNotIn("resume_count", receipt)
        self.assertIsNone(self.queue.run_once("worker-2"))
        self.assertEqual(self.fake.requests, [])

    def test_requeue_is_capped(self):
        job = self.submit()
        for expected in range(1, MAX_RESUMES + 1):
            self.interrupt(job, ("claimed", "commit"))
            self.queue = self.open_queue()
            self.assertEqual(self.receipt(job)["state"], "queued")
            self.assertEqual(self.receipt(job)["resume_count"], expected)
        self.interrupt(job, ("claimed", "commit"))
        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "blocked")
        self.assertEqual(receipt["error"], "interrupted_requires_reconciliation")
        self.assertEqual(receipt["resume_count"], MAX_RESUMES)
        self.assertNotIn("provider_send_may_have_happened", receipt)
        self.assertEqual(self.fake.requests, [])

    def test_negative_resume_count_is_held_not_requeued(self):
        job = self.submit()
        self.interrupt(job, ("claimed", "commit"))
        receipt = self.receipt(job)
        receipt["resume_count"] = -5
        (self.directory(job) / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "blocked")
        self.assertEqual(receipt["error"], "interrupted_requires_reconciliation")
        self.assertEqual(self.fake.requests, [])

    def test_job_without_a_ledger_is_blocked_exactly_as_before(self):
        job = self.submit()
        self.interrupt(job)
        self.assertFalse((self.directory(job) / "steps.jsonl").exists())
        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "blocked")
        self.assertEqual(receipt["error"], "interrupted_requires_reconciliation")
        for key in ("last_step", "resume_count", "provider_send_may_have_happened"):
            self.assertNotIn(key, receipt)
        self.assertTrue((self.directory(job) / "claim.lock").exists())

    def test_claimed_but_not_running_with_ledger_requeues(self):
        job = self.submit()
        directory = self.directory(job)
        (directory / "claim.lock").write_bytes(b"")
        _append_step(directory, "claimed", "commit", 99.0, 0)
        self.queue = self.open_queue()
        self.assertEqual(self.receipt(job)["state"], "queued")
        self.assertEqual(self.queue.run_once("worker-2")["state"], "complete")

    def test_torn_final_line_is_ignored(self):
        job = self.submit()
        directory = self.directory(job)
        _append_step(directory, "claimed", "commit", 1.0, 0)
        with open(directory / "steps.jsonl", "ab") as handle:
            handle.write(b'{"step_id":"x","step":"provid')
        self.assertEqual([r["step"] for r in _read_steps(directory)], ["claimed"])


_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))

# A stand-in worker: it starts a harness in its own session, records it the
# way the real executor does, says so, then blocks as if reading its output.
_WORKER = (
    "import subprocess, sys, time\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from pathlib import Path\n"
    "from agent_bridge.orchestration.execution_queue import _record_harness_process\n"
    "h = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
    "                     stdout=subprocess.PIPE, start_new_session=True)\n"
    "_record_harness_process(Path(sys.argv[2]), h.pid)\n"
    "print(h.pid, flush=True)\n"
    "time.sleep(120)\n"
)


@unittest.skipIf(os.name != "posix", "the subprocess harness executor is POSIX only")
class OrphanedHarnessTests(LedgerFixture, unittest.TestCase):
    """D8: a harness left running by a killed worker is stopped on recovery."""

    def spawned(self, job):
        self.interrupt(job, ("claimed", "commit"), ("stage_rechecked", "commit"),
                       ("provider_spawned", "begin"))

    def group_alive(self, pgid):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        return True

    def own_sleeper(self):
        """A harness-like process group this test owns and cleans up."""
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                   start_new_session=True)
        self.addCleanup(self._kill_group, process)
        return process

    @staticmethod
    def _kill_group(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    @staticmethod
    def dead_pid():
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def test_harness_of_a_killed_worker_is_stopped_and_the_job_held(self):
        job = self.submit()
        self.spawned(job)
        worker = subprocess.Popen([sys.executable, "-c", _WORKER, _SRC, str(self.directory(job))],
                                  stdout=subprocess.PIPE)
        harness_pid = int(worker.stdout.readline())
        self.addCleanup(lambda: self.group_alive(harness_pid) and os.killpg(harness_pid, signal.SIGKILL))
        os.kill(worker.pid, signal.SIGKILL)
        worker.wait()
        worker.stdout.close()
        self.assertTrue(self.group_alive(harness_pid), "harness should outlive its worker")

        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "blocked")
        self.assertEqual(receipt["error"], "interrupted_requires_reconciliation")
        self.assertIs(receipt["provider_send_may_have_happened"], True)
        reaped = receipt["orphaned_harness"]
        self.assertIs(reaped["signalled"], True, reaped)
        self.assertEqual(reaped["identity"], "identity verified")
        self.assertEqual(reaped["pgid"], harness_pid)
        deadline = time.monotonic() + 10
        while self.group_alive(harness_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(self.group_alive(harness_pid))
        self.assertFalse((self.directory(job) / HARNESS_PROCESS_FILENAME).exists())
        self.assertIsNone(self.queue.run_once("worker-2"))

    def write_record(self, job, **record):
        (self.directory(job) / HARNESS_PROCESS_FILENAME).write_text(
            json.dumps(record), encoding="utf-8")

    def test_a_recycled_pid_is_never_signalled(self):
        job = self.submit()
        self.spawned(job)
        stranger = self.own_sleeper()
        self.write_record(job, leader_pid=stranger.pid, pgid=stranger.pid,
                          leader_start="Mon Jan  1 00:00:00 2001", worker_pid=self.dead_pid())
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertIs(reaped["signalled"], False)
        self.assertEqual(reaped["identity"], "group is gone")
        self.assertNotIn("manual_cleanup_may_be_needed", reaped)
        self.assertFalse((self.directory(job) / HARNESS_PROCESS_FILENAME).exists())
        self.assertIsNone(stranger.poll())
        self.assertEqual(self.receipt(job)["state"], "blocked")

    def test_a_harness_whose_worker_is_still_running_is_left_alone(self):
        job = self.submit()
        self.spawned(job)
        harness, worker = self.own_sleeper(), self.own_sleeper()
        self.write_record(job, leader_pid=harness.pid, pgid=harness.pid,
                          leader_start=platform_host.process_identity(harness.pid),
                          worker_pid=worker.pid)
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertIs(reaped["signalled"], False)
        self.assertEqual(reaped["identity"], "the worker that started it is still running")
        self.assertIsNone(harness.poll())

    def test_a_harness_already_gone_clears_its_record_quietly(self):
        job = self.submit()
        self.spawned(job)
        gone = self.dead_pid()
        self.write_record(job, leader_pid=gone, pgid=gone, leader_start="x",
                          worker_pid=self.dead_pid())
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertEqual(reaped, {"pgid": gone, "identity": "group is gone",
                                  "signalled": False})
        self.assertFalse((self.directory(job) / HARNESS_PROCESS_FILENAME).exists())

    def test_a_group_whose_leader_exited_but_members_live_is_reported_not_signalled(self):
        job = self.submit()
        self.spawned(job)
        # The leader starts a child in its own new group, prints, and exits.
        leader = subprocess.Popen(
            [sys.executable, "-c",
             "import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
             "'import time; time.sleep(120)']); print('ok', flush=True)"],
            start_new_session=True, stdout=subprocess.PIPE)
        leader.stdout.readline()
        leader.wait()
        leader.stdout.close()
        self.addCleanup(lambda: self.group_alive(leader.pid) and os.killpg(leader.pid, signal.SIGKILL))
        self.assertTrue(self.group_alive(leader.pid))
        self.write_record(job, leader_pid=leader.pid, pgid=leader.pid, leader_start="x",
                          worker_pid=self.dead_pid())
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertIs(reaped["signalled"], False)
        self.assertEqual(reaped["identity"],
                         "recorded group still has live members")
        self.assertIs(reaped["manual_cleanup_may_be_needed"], True)
        self.assertTrue(self.group_alive(leader.pid))
        self.assertTrue((self.directory(job) / HARNESS_PROCESS_FILENAME).exists())

    def test_a_recycled_worker_pid_does_not_block_the_reap(self):
        job = self.submit()
        self.spawned(job)
        harness, stranger = self.own_sleeper(), self.own_sleeper()
        self.write_record(job, leader_pid=harness.pid, pgid=harness.pid,
                          leader_start=platform_host.process_identity(harness.pid),
                          worker_pid=stranger.pid, worker_start="Mon Jan  1 00:00:00 2001")
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertIs(reaped["signalled"], True, reaped)
        self.assertEqual(harness.wait(timeout=10), -signal.SIGTERM)
        self.assertIsNone(stranger.poll())

    def test_a_failed_worker_probe_blocks_the_reap(self):
        job = self.submit()
        self.spawned(job)
        harness = self.own_sleeper()
        self.write_record(job, leader_pid=harness.pid, pgid=harness.pid,
                          leader_start=platform_host.process_identity(harness.pid),
                          worker_pid=self.dead_pid(), worker_start="x")
        real = platform_host.process_group_identity
        worker = json.loads((self.directory(job) / HARNESS_PROCESS_FILENAME).read_text())["worker_pid"]
        with mock.patch.object(platform_host, "process_group_identity",
                               side_effect=lambda pid: None if pid == worker else real(pid)):
            self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertEqual(reaped["identity"], "worker identity could not be verified")
        self.assertIs(reaped["signalled"], False)
        self.assertIs(reaped["manual_cleanup_may_be_needed"], True)
        self.assertIsNone(harness.poll())
        self.assertTrue((self.directory(job) / HARNESS_PROCESS_FILENAME).exists())

    def test_this_workers_own_pid_with_its_own_start_time_blocks_the_reap(self):
        job = self.submit()
        self.spawned(job)
        harness = self.own_sleeper()
        self.write_record(job, leader_pid=harness.pid, pgid=harness.pid,
                          leader_start=platform_host.process_identity(harness.pid),
                          worker_pid=os.getpid(),
                          worker_start=platform_host.process_identity(os.getpid()))
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertEqual(reaped["identity"], "the worker that started it is still running")
        self.assertIsNone(harness.poll())

    def test_a_record_without_a_worker_is_not_signalled(self):
        job = self.submit()
        self.spawned(job)
        harness = self.own_sleeper()
        self.write_record(job, leader_pid=harness.pid, pgid=harness.pid,
                          leader_start=platform_host.process_identity(harness.pid))
        self.queue = self.open_queue()
        reaped = self.receipt(job)["orphaned_harness"]
        self.assertEqual(reaped["identity"], "no worker recorded")
        self.assertIs(reaped["manual_cleanup_may_be_needed"], True)
        self.assertIsNone(harness.poll())

    def test_no_record_changes_nothing_about_the_hold(self):
        job = self.submit()
        self.spawned(job)
        self.queue = self.open_queue()
        receipt = self.receipt(job)
        self.assertEqual(receipt["state"], "blocked")
        self.assertNotIn("orphaned_harness", receipt)


if __name__ == "__main__":
    unittest.main()
