"""Proving tests for Bridge speed fixes (P-01, P-03, P-05, P-06, P-02 queue half).

Tests cover retained speed improvements and correctness of safety-sensitive paths.
"""
from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import operator_isolation  # noqa: E402,F401

from agent_bridge import (  # noqa: E402
    broker,
    consultation_hold,
    drift,
    operator_settings,
    packaged,
    preflight,
    provenance,
    qualification,
    send_binding as sb,
)
from agent_bridge.errors import BrokerError, ErrorCategory  # noqa: E402
from agent_bridge.execution import claude_task, codex_task, hostenv  # noqa: E402
from agent_bridge.orchestration import execution_queue as eq  # noqa: E402
from git_fixture import git_env, make_git_repo  # noqa: E402
from harness import Sandbox  # noqa: E402

CLEAN_PAYLOAD = "Summarize the synthetic ledger for Example Co: revenue up, costs flat.\n"


class TestSendBindingPerf(unittest.TestCase):
    """P-01: Full-log integrity verification for send-decisions.jsonl."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.state.mkdir(mode=0o700)
        os.chmod(self.state, 0o700)
        patcher = mock.patch.dict(os.environ, {operator_settings.STATE_ENV: str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        settings_path = self.state / operator_settings.FILE_NAME
        settings_path.write_text(
            json.dumps({"version": 1, "client_derived_routes": ["peer", "execution"]}),
            encoding="utf-8",
        )
        os.chmod(settings_path, 0o600)
        self.log = str(Path(self.temp.name) / "send-decisions.jsonl")

    def _bind_and_release(self):
        binding = sb.bind(
            CLEAN_PAYLOAD,
            route="peer",
            provider="codex",
            classification="client_derived",
            log_path=self.log,
        )
        sb.release(
            binding,
            CLEAN_PAYLOAD,
            route="peer",
            provider="codex",
            classification="client_derived",
            log_path=self.log,
        )


    def test_middle_corruption_then_growth_refuses(self):
        for _ in range(8):
            self._bind_and_release()
        with open(self.log, "r+b") as handle:
            handle.seek(os.path.getsize(self.log) // 2)
            handle.write(b"!")
            handle.seek(0, os.SEEK_END)
            handle.write(b"{}\n")
        with self.assertRaises(sb.SendRefused):
            self._bind_and_release()

    def test_tamper_detection_still_refuses_truncated_rewritten_and_corrupt_logs(self):
        for _ in range(3):
            self._bind_and_release()

        # 1. A valid external append is fully verified.
        extra = json.dumps({"event": "bound", "logged_at": time.time(), "body_sha256": "0" * 64}) + "\n"
        with open(self.log, "ab") as handle:
            handle.write(extra.encode("utf-8"))
        with mock.patch.object(sb, "_log_intact", wraps=sb._log_intact) as full_check:
            self._bind_and_release()
        self.assertGreater(full_check.call_count, 0)

        # 2. Cross-process corrupt append must be refused.
        with open(self.log, "ab") as handle:
            handle.write(b'{"broken":\n')
        with self.assertRaises(sb.SendRefused) as caught:
            self._bind_and_release()
        self.assertEqual(caught.exception.reason, sb.REFUSED_LOG)

        # Repair log on a fresh file and warm cache.
        fresh_log = str(Path(self.temp.name) / "fresh.jsonl")
        self.log = fresh_log
        for _ in range(5):
            self._bind_and_release()

        # 3. Truncated mid-record (size shrinks) must be refused.
        raw = Path(self.log).read_bytes()
        Path(self.log).write_bytes(raw[:-10])
        os.chmod(self.log, 0o600)
        with self.assertRaises(sb.SendRefused) as caught:
            self._bind_and_release()
        self.assertEqual(caught.exception.reason, sb.REFUSED_LOG)

        # 4. Rewritten same-size log with damaged content at byte 0 must be refused.
        same_size_log = str(Path(self.temp.name) / "same-size.jsonl")
        self.log = same_size_log
        for _ in range(5):
            self._bind_and_release()
        with open(self.log, "r+b") as handle:
            handle.seek(0)
            handle.write(b"NOT_JSON")
        with self.assertRaises(sb.SendRefused) as caught:
            self._bind_and_release()
        self.assertEqual(caught.exception.reason, sb.REFUSED_LOG)

        # 5. Replaced file (new inode) with damaged JSON must be refused.
        replaced_log = str(Path(self.temp.name) / "replaced.jsonl")
        self.log = replaced_log
        self._bind_and_release()
        tmp_bad = Path(self.temp.name) / "bad.tmp"
        tmp_bad.write_bytes(b"corrupt\n")
        os.chmod(tmp_bad, 0o600)
        os.replace(tmp_bad, self.log)
        with self.assertRaises(sb.SendRefused) as caught:
            self._bind_and_release()
        self.assertEqual(caught.exception.reason, sb.REFUSED_LOG)


class TestConsultationHoldPollPerf(unittest.TestCase):
    """P-03: Held consultation poll() uses TTL cache and skips Ollama probes."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = mock.patch.dict(os.environ, {"HOME": self.home.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.sb = Sandbox(limits={"max_concurrent_jobs": 10})
        self.addCleanup(self.sb.cleanup)
        drift._quick_cache.clear()
        self.addCleanup(drift._quick_cache.clear)




    def test_inventory_reprobes_launcher_and_native_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / "codex"
            launcher.write_text("first")
            native = Path(tmp) / "native"
            native.write_text("one")
            def executable(name, cfg):
                return str(launcher) if name == "codex" else None
            def native_identity(path, run):
                return "file_v1", drift._sha256(str(native))
            with mock.patch.object(drift, "_executable", side_effect=executable), \
                    mock.patch.object(drift, "_version", return_value="v1"), \
                    mock.patch.object(drift, "_codex_native_identity", side_effect=native_identity), \
                    mock.patch.object(drift, "_codex_node", return_value=(False, None)):
                first = consultation_hold._inventory(self.sb.cfg)["executables"]["codex"]
                old = launcher.stat()
                launcher.write_text("other")
                os.utime(launcher, ns=(old.st_atime_ns, old.st_mtime_ns))
                native.write_text("two")
                second = consultation_hold._inventory(self.sb.cfg)["executables"]["codex"]
            self.assertNotEqual(first["sha256"], second["sha256"])
            self.assertNotEqual(first["native_sha256"], second["native_sha256"])


class TestProvenanceCollectPerf(unittest.TestCase):
    """P-05: Per-process caching in provenance.collect() without stale dirty hashes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = make_git_repo(Path(self.temp.name) / "repo")
        (self.repo / "alpha.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "beta.json").write_text('{"k": 1}\n', encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True, env=git_env(), capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "seed"], check=True, env=git_env(), capture_output=True)



    def test_ignored_file_changes_hash(self):
        (self.repo / ".gitignore").write_text("ignored.py\n")
        ignored = self.repo / "ignored.py"
        ignored.write_text("one")
        first = provenance.collect(str(self.repo))
        ignored.write_text("two")
        second = provenance.collect(str(self.repo))
        self.assertNotEqual(first["source_hash_sha256"], second["source_hash_sha256"])


class TestHostenvAndSourceStatePerf(unittest.TestCase):
    """P-06: hostenv.confinement() memoization and single git status in _source_state()."""


    def test_confinement_reprobes_and_classifies_every_call(self):
        with mock.patch.object(hostenv.os.path, "isfile", side_effect=[True, False]):
            hostenv.confinement("internal_nonclient", system="Darwin")
            with self.assertRaises(hostenv.HostCapabilityError):
                hostenv.confinement("internal_nonclient", system="Darwin")
        with mock.patch.object(hostenv, "_userns_usable", side_effect=[True, True, False]):
            hostenv.confinement("synthetic", system="Linux")
            with self.assertRaises(hostenv.HostCapabilityError):
                hostenv.confinement("internal_nonclient", system="Linux")
            with self.assertRaises(hostenv.HostCapabilityError):
                hostenv.confinement("synthetic", system="Linux")

    def test_source_state_runs_git_status_once_per_snapshot_in_both_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp) / "repo")
            (repo / "value.txt").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=git_env(), capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, env=git_env(), capture_output=True)
            (repo / "value.txt").write_text("modified\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")

            for module in (codex_task, claude_task):
                with self.subTest(lane=module.__name__):
                    env = module._env()
                    with mock.patch.object(module, "_git", wraps=module._git) as git_spy:
                        before = module._source_state(repo, env)
                    status_calls = [c for c in git_spy.call_args_list if len(c.args) >= 2 and c.args[1] == "status"]
                    self.assertEqual(len(status_calls), 1)
                    self.assertEqual(before["content"]["files"], 2)

                    # Rewriting a modified file still changes the snapshot.
                    (repo / "value.txt").write_text("modified-2\n", encoding="utf-8")
                    after = module._source_state(repo, env)
                    self.assertNotEqual(before, after)
                    (repo / "value.txt").write_text("modified\n", encoding="utf-8")


class TestExecutionQueuePerf(unittest.TestCase):
    """P-02 (queue half): Skip unchanged receipt rewrites and index idempotency keys."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = make_git_repo(self.root / "repo")
        self.brief = self.root / "brief.md"
        self.brief.write_text("Implement a synthetic ledger check\n", encoding="utf-8")
        self.queue = eq.ExecutionQueue(
            self.root / "queue",
            lambda request, path: {
                "returncode": 0,
                "harness_ok": True,
                "harness_status": "complete",
                "harness_verdict": "read",
            },
            model_reserved=eq.reserve_nothing,
        )

    def _submit(self, **overrides):
        params = {
            "caller": "claude",
            "provider": "codex",
            "repo": str(self.repo),
            "brief": str(self.brief),
            "base": "HEAD",
            "classification": "synthetic",
            "model": "invented-model",
            "effort": "medium",
            "item_id": "item-1",
            "stage": "implement",
            "owner_id": "owner-1",
            "stage_revision": 1,
        }
        params.update(overrides)
        return self.queue.submit(**params)

    @unittest.skipUnless(os.name == "posix", "fork-based competing admissions")
    def test_simultaneous_processes_share_idempotency_lock(self):
        ctx = multiprocessing.get_context("fork")
        ready = ctx.Queue()
        start = ctx.Event()
        results = ctx.Queue()
        def submit_in_process():
            queue = eq.ExecutionQueue(self.queue.root, self.queue.executor,
                                      model_reserved=eq.reserve_nothing)
            ready.put(True)
            start.wait(10)
            try:
                self.queue = queue
                results.put(("ok", self._submit(idempotency_key="shared")["job_id"]))
            except Exception as exc:
                results.put(("error", repr(exc)))
        workers = [ctx.Process(target=submit_in_process) for _ in range(2)]
        for worker in workers:
            worker.start()
        for _ in workers:
            ready.get(timeout=10)
        start.set()
        answers = [results.get(timeout=30) for _ in workers]
        for worker in workers:
            worker.join(30)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(answers[0][0], "ok", answers)
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(len(list(self.queue.root.iterdir())), 1)

    def test_missing_receipt_refuses_retry_after_restart(self):
        atomic = eq._atomic_json
        def crash_before_receipt(path, value):
            if path.name == "receipt.json":
                raise SystemExit("simulated process death")
            return atomic(path, value)
        with mock.patch.object(eq, "_atomic_json", side_effect=crash_before_receipt):
            with self.assertRaises(SystemExit):
                self._submit(idempotency_key="crash")
        directories = list(self.queue.root.iterdir())
        self.assertEqual(len(directories), 1)
        self.assertTrue((directories[0] / "request.json").is_file())
        self.assertFalse((directories[0] / "receipt.json").exists())
        self.queue = eq.ExecutionQueue(self.queue.root, self.queue.executor,
                                       model_reserved=eq.reserve_nothing)
        with self.assertRaisesRegex(eq.ExecutionAdmissionError, "idempotency_incomplete_requires_reconciliation"):
            self._submit(idempotency_key="crash")
        self.assertEqual(len(list(self.queue.root.iterdir())), 1)

    def test_hold_dependencies_skips_receipt_rewrite_when_hold_unchanged(self):
        job = self._submit()
        receipt_path = self.queue.root / job["job_id"] / "receipt.json"
        writes: list[Path] = []
        real_atomic = eq._atomic_json

        def spy_atomic(path: Path, value: dict):
            if path == receipt_path:
                writes.append(path)
            return real_atomic(path, value)

        with mock.patch.object(eq, "_atomic_json", side_effect=spy_atomic):
            # Already unheld -> no rewrite.
            self.queue.hold_dependencies({})
            self.queue.hold_dependencies({}, drift_status={"checked_at": 100.0, "cache_age_seconds": 0.0})
            self.assertEqual(len(writes), 0)

            # Transition to held -> 1 rewrite.
            self.queue.hold_dependencies(
                {"codex": "codex"},
                drift_status={"checked_at": 100.0, "cache_age_seconds": 1.0},
            )
            self.assertEqual(len(writes), 1)

            # Repeated polls on same hold & same checked_at -> 0 rewrites.
            self.queue.hold_dependencies(
                {"codex": "codex"},
                drift_status={"checked_at": 100.0, "cache_age_seconds": 3.0},
            )
            self.queue.hold_dependencies(
                {"codex": "codex"},
                drift_status={"checked_at": 100.0, "cache_age_seconds": 5.0},
            )
            self.assertEqual(len(writes), 1)

            # New drift check (checked_at changed) -> 1 rewrite.
            self.queue.hold_dependencies(
                {"codex": "codex"},
                drift_status={"checked_at": 700.0, "cache_age_seconds": 0.0},
            )
            self.assertEqual(len(writes), 2)

            # Release hold -> 1 rewrite.
            self.queue.hold_dependencies({})
            self.assertEqual(len(writes), 3)

            # Still unheld -> 0 rewrites.
            self.queue.hold_dependencies({})
            self.assertEqual(len(writes), 3)

    def test_idempotent_submit_uses_index_and_handles_legacy_or_corrupt_index(self):
        historical = []
        for idx in range(15):
            historical.append(self._submit(item_id=f"item-{idx}", idempotency_key=f"key-{idx}"))
        # Also include a non-idempotent historical job.
        self._submit(item_id="item-plain")

        request_reads: list[Path] = []
        real_read = eq._read_json

        def spy_read(path: Path):
            if path.name == "request.json":
                request_reads.append(path)
            return real_read(path)

        with mock.patch.object(eq, "_read_json", side_effect=spy_read):
            # First idempotent submit after a non-idempotent job may index that 1 new dir,
            # then subsequent submits must read 0 historical request.json files.
            self._submit(item_id="item-warm", idempotency_key="key-warm")
            request_reads.clear()

            fresh = self._submit(item_id="item-fresh", idempotency_key="key-fresh")
            self.assertEqual(len(request_reads), 0)

            # Duplicate reads only its own 1 request.json.
            dup = self._submit(item_id="item-fresh", idempotency_key="key-fresh")
            self.assertEqual(dup["job_id"], fresh["job_id"])
            self.assertEqual(len(request_reads), 1)

            # Conflict on same key still refuses and reads only that 1 request.json.
            request_reads.clear()
            with self.assertRaisesRegex(eq.ExecutionAdmissionError, "idempotency_conflict"):
                self._submit(item_id="item-different", idempotency_key="key-fresh")
            self.assertEqual(len(request_reads), 1)

        # Backward compatibility: delete index file (legacy queue) and restart queue.
        index_path = getattr(self.queue, "_idempotency_index_path", self.queue.root / "idempotency-index.json")
        if index_path.exists():
            index_path.unlink()
        restarted = eq.ExecutionQueue(
            self.root / "queue",
            self.queue.executor,
            model_reserved=eq.reserve_nothing,
        )
        dup_legacy = restarted.submit(
            caller="claude", provider="codex", repo=str(self.repo), brief=str(self.brief),
            base="HEAD", classification="synthetic", model="invented-model", effort="medium",
            item_id="item-0", stage="implement", owner_id="owner-1", stage_revision=1,
            idempotency_key="key-0",
        )
        self.assertEqual(dup_legacy["job_id"], historical[0]["job_id"])
        self.assertTrue(index_path.is_file())

        # Corrupt index file recovers cleanly without losing idempotency.
        index_path.write_text("{corrupt", encoding="utf-8")
        restarted2 = eq.ExecutionQueue(
            self.root / "queue",
            self.queue.executor,
            model_reserved=eq.reserve_nothing,
        )
        dup_recovered = restarted2.submit(
            caller="claude", provider="codex", repo=str(self.repo), brief=str(self.brief),
            base="HEAD", classification="synthetic", model="invented-model", effort="medium",
            item_id="item-1", stage="implement", owner_id="owner-1", stage_revision=1,
            idempotency_key="key-1",
        )
        self.assertEqual(dup_recovered["job_id"], historical[1]["job_id"])


if __name__ == "__main__":
    unittest.main()
