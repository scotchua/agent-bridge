"""Proving tests for Bridge speed fixes (P-01, P-03, P-05, P-06, P-02 queue half).

Every performance test here is designed to FAIL on unmodified base commit
5f60de7f4aeba08a82a8c5d6a0e2bef65f07e2e9 and PASS after its corresponding fix,
while also asserting that security, isolation, and tamper-detection controls
remain intact.
"""
from __future__ import annotations

import json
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
    """P-01: Incremental tail verification for send-decisions.jsonl."""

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

    def test_routine_appends_do_not_reread_entire_log(self):
        # Seed a non-trivial log (20 records = ~10 KiB).
        for _ in range(10):
            self._bind_and_release()
        log_size = os.path.getsize(self.log)
        self.assertGreater(log_size, 3000)

        real_intact = sb._log_intact
        real_read = os.read
        bytes_read = 0

        def counting_read(fd, n):
            nonlocal bytes_read
            chunk = real_read(fd, n)
            bytes_read += len(chunk)
            return chunk

        with mock.patch.object(sb, "_log_intact", wraps=real_intact) as full_check, \
                mock.patch.object(sb.os, "read", side_effect=counting_read):
            for _ in range(10):
                self._bind_and_release()

        # Routine same-process appends must not invoke full-file _log_intact.
        self.assertEqual(full_check.call_count, 0)
        # Total bytes read across 20 appends must stay small (O(1) anchor checks,
        # far less than 20 * log_size).
        self.assertLess(bytes_read, log_size * 2)
        with open(self.log, encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle]
        self.assertEqual(len(rows), 40)

    def test_tamper_detection_still_refuses_truncated_rewritten_and_corrupt_logs(self):
        for _ in range(3):
            self._bind_and_release()

        # 1. Cross-process valid append is verified incrementally without full rescan.
        extra = json.dumps({"event": "bound", "logged_at": time.time(), "body_sha256": "0" * 64}) + "\n"
        with open(self.log, "ab") as handle:
            handle.write(extra.encode("utf-8"))
        with mock.patch.object(sb, "_log_intact", wraps=sb._log_intact) as full_check:
            self._bind_and_release()
        self.assertEqual(full_check.call_count, 0)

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

    def test_held_poll_uses_ttl_cache_and_skips_ollama_probes(self):
        with mock.patch.object(qualification, "enabled", return_value=True), \
                mock.patch.object(packaged, "enabled", return_value=False), \
                mock.patch.object(consultation_hold, "schedule", return_value={"started": True}), \
                mock.patch.object(preflight, "check_peer", side_effect=BrokerError(ErrorCategory.PREFLIGHT_VERSION_MISMATCH)):
            job = self.sb.consult("claude")
            self.assertTrue(job["status"].startswith("waiting_on_dependency:"))

            with mock.patch.object(drift, "inventory", wraps=drift.inventory) as full_inv, \
                    mock.patch.object(drift, "_ollama", side_effect=AssertionError("ollama probe must be skipped for peer-only holds")) as ollama_probe, \
                    mock.patch.object(drift, "_version", return_value="codex-cli 0.147.0") as ver_probe, \
                    mock.patch.object(drift, "_sha256", wraps=drift._sha256) as sha_probe, \
                    mock.patch.object(drift, "_codex_native_identity", return_value=("file_v1", "a" * 64)):
                for _ in range(5):
                    polled = broker.poll(self.sb.cfg, "claude", {"job_id": job["job_id"]})
                    self.assertTrue(polled["status"].startswith("waiting_on_dependency:"))

        self.assertEqual(full_inv.call_count, 0)
        self.assertEqual(ollama_probe.call_count, 0)
        # Only one initial probe across all 5 polls (at most 2 peers probed once).
        self.assertLessEqual(ver_probe.call_count, 2)
        self.assertLessEqual(sha_probe.call_count, 2)

    def test_held_poll_reuses_warm_quick_check_cache(self):
        home = drift._home()
        resolved = drift.discover_config(None, home=home)
        codex_path = drift._executable("codex", self.sb.cfg)
        claude_path = drift._executable("claude", self.sb.cfg)
        warm_inv = {
            "version": 1,
            "at": time.time(),
            "config_path": resolved,
            "executables": {
                "codex": {"path": codex_path, "version": "codex-cli 0.147.0", "sha256": "c" * 64,
                          "native_kind": "file_v1", "native_sha256": "c" * 64},
                "claude": {"path": claude_path, "version": "2.1.0", "sha256": "d" * 64,
                           "native_kind": "file_v1", "native_sha256": "d" * 64},
            },
        }
        drift._quick_cache[(resolved, home)] = (
            time.monotonic(),
            None,
            {"ok": True, "changed": [], "moved": [], "inventory": warm_inv, "checked_at": time.time()},
        )
        with mock.patch.object(drift, "_version", side_effect=AssertionError("should reuse warm quick_check cache")), \
                mock.patch.object(drift, "_ollama", side_effect=AssertionError("should skip ollama")):
            got = consultation_hold._inventory(self.sb.cfg)
        self.assertEqual(got["executables"]["codex"]["sha256"], "c" * 64)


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

    def test_collect_caches_clean_and_invalidates_on_dirty_same_size_edits_and_commit(self):
        with mock.patch.object(provenance, "source_hash", wraps=provenance.source_hash) as spy:
            first = provenance.collect(str(self.repo))
            for _ in range(4):
                self.assertEqual(provenance.collect(str(self.repo)), first)
            # Clean repo repeated calls must hash the tree only once.
            self.assertEqual(spy.call_count, 1)
            self.assertFalse(first["dirty_tree"])

            # Mutate a tracked file -> dirty transition must invalidate cache.
            (self.repo / "alpha.py").write_text("x = 2\n", encoding="utf-8")
            dirty1 = provenance.collect(str(self.repo))
            self.assertTrue(dirty1["dirty_tree"])
            self.assertNotEqual(dirty1["source_hash_sha256"], first["source_hash_sha256"])
            self.assertEqual(spy.call_count, 2)

            # Unchanged dirty tree hits cache.
            self.assertEqual(provenance.collect(str(self.repo)), dirty1)
            self.assertEqual(spy.call_count, 2)

            # Same-length immediate rewrite while still dirty MUST NOT return stale hash.
            (self.repo / "alpha.py").write_text("x = 3\n", encoding="utf-8")
            dirty2 = provenance.collect(str(self.repo))
            self.assertTrue(dirty2["dirty_tree"])
            self.assertNotEqual(dirty2["source_hash_sha256"], dirty1["source_hash_sha256"])
            self.assertEqual(spy.call_count, 3)

            # Commit -> new HEAD and clean tree -> re-hashes once then caches.
            subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True, env=git_env(), capture_output=True)
            subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "update"], check=True, env=git_env(), capture_output=True)
            clean2 = provenance.collect(str(self.repo))
            self.assertFalse(clean2["dirty_tree"])
            self.assertNotEqual(clean2["git_commit"], first["git_commit"])
            self.assertEqual(clean2["source_hash_sha256"], dirty2["source_hash_sha256"])
            self.assertEqual(spy.call_count, 4)
            self.assertEqual(provenance.collect(str(self.repo)), clean2)
            self.assertEqual(spy.call_count, 4)


class TestHostenvAndSourceStatePerf(unittest.TestCase):
    """P-06: hostenv.confinement() memoization and single git status in _source_state()."""

    def test_confinement_memoizes_backend_probe_and_preserves_refusals(self):
        with mock.patch.object(hostenv, "_userns_usable", return_value=True) as probe:
            for _ in range(4):
                self.assertEqual(
                    hostenv.confinement("synthetic", system="Linux"),
                    hostenv.LINUX_CONFINEMENT,
                )
            for _ in range(2):
                with self.assertRaises(hostenv.HostCapabilityError) as caught:
                    hostenv.confinement("internal_nonclient", system="Linux")
                self.assertEqual(caught.exception.code, "verification_confinement_insufficient")
            self.assertEqual(probe.call_count, 1)

        # A distinct mock/environment must not get a stale cached result.
        with mock.patch.object(hostenv, "_userns_usable", return_value=False) as probe2:
            for _ in range(2):
                with self.assertRaises(hostenv.HostCapabilityError) as caught:
                    hostenv.confinement("synthetic", system="Linux")
                self.assertEqual(caught.exception.code, "verification_confinement_unavailable")
            self.assertEqual(probe2.call_count, 1)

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
