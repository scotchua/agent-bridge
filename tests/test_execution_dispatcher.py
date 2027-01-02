"""Offline tests for durable cross-provider implementation dispatch."""

import concurrent.futures
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from types import SimpleNamespace
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import platform_support
from agent_bridge.capacity_router import CapacityObservation, RoutingError, StageRouter
from agent_bridge.execution import job_source
from agent_bridge.localq.spool import FakeBackend, LocalQueue, ResourceSnapshot
from agent_bridge import admin, one_yes, operator_settings
from agent_bridge.orchestration import autodecide, autoroute, delegation, execution_queue, gate, mcp
from agent_bridge.orchestration.execution_queue import (
    UNEXPECTED_FAILURE_DETAIL, ExecutionAdmissionError, ExecutionQueue, _atomic_json,
    _harness_summary, _harness_summary_file, outcome_is_success, Harnesses, SubprocessHarnessExecutor,
    gemini_sessions, reserve_nothing,
)
from agent_bridge.orchestration.execution_queue import LAUNCH_RETRY_SECONDS
from agent_bridge.orchestration.server import Server
from git_fixture import commit_all, git_env, head_commit, make_git_repo
from sqlite_teardown import cleanup_temporary_directory


_REAL_IS_WINDOWS = delegation.is_windows


def setUpModule():
    # Dispatch refuses outright on Windows (WindowsDispatchTests). The other
    # tests are about the dispatch rules themselves and run on every runner.
    patcher = mock.patch.object(delegation, "is_windows", return_value=False)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class FakeExecutor:
    """Shaped like SubprocessHarnessExecutor's outcome, semantics included.

    The exit code and the harness's own verdict are separate inputs here
    precisely because they can disagree on a real run: a harness whose
    verification commands failed still exits 0 today.
    """

    def __init__(self, returncode=0, harness_ok=True, harness_status="complete"):
        self.returncode = returncode
        self.harness_ok = harness_ok
        self.harness_status = harness_status
        self.requests = []

    def __call__(self, request, job_dir):
        self.requests.append(request)
        return {"returncode": self.returncode, "stdout_sha256": "a" * 64,
                "stderr_sha256": "b" * 64, "stdout_bytes": 10, "stderr_bytes": 0,
                "harness_ok": self.harness_ok,
                "harness_status": self.harness_status,
                "harness_verdict": "read"}


class Sampler:
    def sample(self):
        return ResourceSnapshot(100.0, "normal", "normal", True, 120.0)


class LocalService:
    def __init__(self, root):
        self.queue = LocalQueue(root, sampler=Sampler(), backend=FakeBackend(), clock=lambda: 100.0)

    def once(self):
        return None


class ExecutionDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        make_git_repo(self.repo)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Synthetic implementation brief", encoding="utf-8")
        self.fake = FakeExecutor()
        self.queue = ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 100.0,
                                    model_reserved=reserve_nothing)
        self.servers = []

    def tearDown(self):
        cleanup_temporary_directory(
            self.temp, stop=(server.stop for server in self.servers),
            worker_names=("orchestration-local-worker",))

    def submit(self, **changes):
        values = {"caller": "codex", "provider": "claude", "repo": str(self.repo),
                  "brief": str(self.brief), "base": "HEAD", "classification": "synthetic",
                  "model": "sonnet", "effort": "medium", "verify_argv": [["pytest", "-q"]],
                  "timeout_seconds": 90, "paid_fallback": False, "item_id": "item-1",
                  "stage": "implement", "owner_id": "owner-1", "stage_revision": 1}
        values.update(changes)
        return self.queue.submit(**values)

    def test_opposite_provider_only_and_no_paid_fallback(self):
        with self.assertRaisesRegex(ExecutionAdmissionError, "provider_not_eligible"):
            self.submit(provider="codex")
        with self.assertRaisesRegex(ExecutionAdmissionError, "paid_fallback_forbidden"):
            self.submit(paid_fallback=True)
        claude_to_codex = self.submit(caller="claude", provider="codex", model="gpt-5.6-terra",
                                      verify_argv=[])
        self.assertEqual(claude_to_codex["provider"], "codex")

    def test_sender_can_cancel_a_waiting_job_and_the_next_one_runs(self):
        stale = self.submit()
        wanted = self.submit(item_id="item-2", idempotency_key="wanted")
        status = self.queue.cancel(stale["job_id"], caller="codex", owner_id="owner-1")
        self.assertEqual((status["state"], status["error"]), ("failed", "cancelled_by_sender"))
        self.assertEqual(self.queue.run_once("worker-1")["job_id"], wanted["job_id"])
        self.assertIsNone(self.queue.run_once("worker-1"))
        self.assertEqual(len(self.fake.requests), 1)
        self.assertTrue((self.queue.root / stale["job_id"] / "request.json").exists())
        with self.assertRaisesRegex(ExecutionAdmissionError, "already_started_or_finished"):
            self.queue.cancel(stale["job_id"], caller="codex", owner_id="owner-1")

    def test_cancel_leaves_other_senders_and_started_jobs_alone(self):
        job = self.submit()
        for caller, owner in (("claude", "owner-1"), ("codex", "owner-2")):
            with self.assertRaisesRegex(ExecutionAdmissionError, "not_your_job"):
                self.queue.cancel(job["job_id"], caller=caller, owner_id=owner)
        self.assertEqual(self.queue.status(job["job_id"])["state"], "queued")
        claim = self.queue.claim_next("worker-1")
        with self.assertRaisesRegex(ExecutionAdmissionError, "already_started_or_finished"):
            self.queue.cancel(job["job_id"], caller="codex", owner_id="owner-1")
        self.assertEqual(self.queue.execute_claim(claim)["state"], "complete")
        with self.assertRaisesRegex(ExecutionAdmissionError, "already_started_or_finished"):
            self.queue.cancel(job["job_id"], caller="codex", owner_id="owner-1")
        self.assertEqual(self.queue.status(job["job_id"])["state"], "complete")

    def test_a_job_sent_without_a_stage_is_cancelled_by_its_id_alone(self):
        none = dict.fromkeys(("item_id", "stage", "owner_id", "stage_revision"))
        job = self.submit(**none)["job_id"]
        owned = self.submit(idempotency_key="owned")["job_id"]
        for wrong in ({"caller": "claude"}, {"caller": "codex", "owner_id": "owner-1"}):
            with self.assertRaisesRegex(ExecutionAdmissionError, "not_your_job"):
                self.queue.cancel(job, **wrong)
        with self.assertRaisesRegex(ExecutionAdmissionError, "not_your_job"):
            self.queue.cancel(owned, caller="codex")
        self.assertEqual(self.queue.cancel(job, caller="codex")["error"], "cancelled_by_sender")
        self.assertEqual(self.queue.status(owned)["state"], "queued")

    def submit_gemini(self):
        with mock.patch("agent_bridge.orchestration.execution_queue.gemini_sessions.check_active_conflict",
                        return_value=None):
            return self.submit(provider="gemini", model="gemini-4-neon-high",
                               effort="high", verify_argv=[])

    def test_gemini_dispatch_checks_existing_queued_jobs(self):
        self.queue = ExecutionQueue(self.root / "gemini-queue", None,
                                    model_reserved=reserve_nothing, state_root=str(self.root),
                                    home=str(self.root))
        self.submit()
        job = self.submit_gemini()
        self.assertEqual(job["state"], "queued")
        with self.assertRaisesRegex(ExecutionAdmissionError, "active_session_conflict") as caught:
            self.submit_gemini()
        self.assertEqual(caught.exception.details["job_id"], job["job_id"])

    def test_gemini_dispatch_skips_symlinked_queue_entry(self):
        platform_support.require_symlinks(self)
        self.queue = ExecutionQueue(self.root / "gemini-queue", None,
                                    model_reserved=reserve_nothing, state_root=str(self.root),
                                    home=str(self.root))
        job = self.submit_gemini()
        entry = self.queue.root / job["job_id"]
        target = self.root / "outside-queue"
        entry.rename(target)
        entry.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.submit_gemini()["state"], "queued")

    def test_deadline_contract_is_bounded_and_covers_every_verification_and_cleanup(self):
        job = self.submit(caller="claude", provider="codex", model="gpt-5.6-terra",
                          verify_argv=[["git", "status"], ["git", "diff"]],
                          timeout_seconds=10, verify_timeout_seconds=20,
                          cleanup_timeout_seconds=30)
        request = json.loads((self.queue.root / job["job_id"] / "request.json").read_text())
        self.assertEqual(request["verify_timeout_seconds"], 20)
        self.assertEqual(request["cleanup_timeout_seconds"], 30)
        # Generation + two verifiers + three possible bounded cleanup attempts
        # (initial generation cleanup, retry, verification cleanup) + fixed
        # setup/integrity allowance.  This is the parent hard deadline.
        self.assertEqual(request["total_timeout_seconds"], 440)
        with self.assertRaisesRegex(ExecutionAdmissionError, "total_timeout_invalid"):
            self.submit(total_timeout_seconds=439, verify_argv=[["git", "status"], ["git", "diff"]],
                        timeout_seconds=10, verify_timeout_seconds=20,
                        cleanup_timeout_seconds=30)

    def test_codex_defaults_are_snapshotted_and_counted_in_the_deadline_and_receipt(self):
        path = self.repo / ".agent-bridge-verification.json"
        checks = [["python3", "-m", "unittest", "discover", "-s", "tests"], ["git", "diff", "--check"]]
        path.write_text(json.dumps({"verify_argv": checks}), encoding="utf-8")
        commit_all(self.repo)
        job = self.submit(caller="claude", provider="codex", model="gpt-5.6-terra", verify_argv=None)
        directory = self.queue.root / job["job_id"]
        request = json.loads((directory / "request.json").read_text())
        self.assertEqual(request["verify_argv"], checks)
        self.assertEqual(request["verification_default"], "repo")
        self.assertEqual(request["total_timeout_seconds"], 90 + 2 * 300 + 3 * 60 + 300)
        self.assertEqual(json.loads((directory / "receipt.json").read_text())["verification_default"], "repo")
        path.write_text("invalid later edit", encoding="utf-8")
        self.queue.run_once("synthetic-worker")
        self.assertEqual(self.fake.requests[0]["verify_argv"], checks)

    def test_codex_without_a_default_records_none_and_explicit_checks_win(self):
        for commands, source in ((None, "none"), ([], "none"), ([["git", "status"]], "explicit")):
            job = self.submit(caller="claude", provider="codex", model="gpt-5.6-terra", verify_argv=commands)
            directory = self.queue.root / job["job_id"]
            self.assertEqual(json.loads((directory / "receipt.json").read_text())["verification_default"], source)
            self.assertEqual(json.loads((directory / "request.json").read_text())["verify_argv"], commands or [])

    def test_repository_timeout_is_in_the_deadline_and_explicit_timeout_wins(self):
        path = self.repo / ".agent-bridge-verification.json"
        path.write_text(json.dumps({"verify_argv": [["git", "status"]], "verify_timeout_seconds": 1800}))
        commit_all(self.repo)
        for overrides, seconds in (({}, 1800), ({"verify_timeout_seconds": 60}, 60)):
            job = self.submit(caller="claude", provider="codex", model="gpt-5.6-terra", verify_argv=None, **overrides)
            request = json.loads((self.queue.root / job["job_id"] / "request.json").read_text())
            self.assertEqual(request["verify_timeout_seconds"], seconds)
            self.assertEqual(request["total_timeout_seconds"], 90 + seconds + 180 + 300)

    def test_codex_invalid_default_refuses_before_admission(self):
        (self.repo / ".agent-bridge-verification.json").write_text('{"verify_argv": [["sh", "-c", "exit 0"]]}')
        commit_all(self.repo)
        with self.assertRaisesRegex(ExecutionAdmissionError, "verification_default_invalid"):
            self.submit(caller="claude", provider="codex", model="gpt-5.6-terra", verify_argv=None)
        self.assertEqual(self.queue.state_report(), {})

    def write_default(self, checks, **extra):
        (self.repo / ".agent-bridge-verification.json").write_text(
            json.dumps({"verify_argv": checks, **extra}), encoding="utf-8")

    def submit_defaulted(self, **changes):
        job = self.submit(**{"caller": "claude", "provider": "codex", "model": "gpt-5.6-terra",
                             "verify_argv": None, **changes})
        return json.loads((self.queue.root / job["job_id"] / "request.json").read_text())

    def test_defaults_come_from_the_base_commit_not_the_checkout(self):
        before = head_commit(self.repo)
        self.write_default([["git", "status"]], verify_timeout_seconds=700)
        base = commit_all(self.repo)
        self.write_default([["git", "diff"]], verify_timeout_seconds=800)
        commit_all(self.repo)
        self.write_default([["pytest", "-q"]], verify_timeout_seconds=900)

        request = self.submit_defaulted(base=before)
        self.assertEqual((request["verify_argv"], request["verification_default"]), ([], "none"))
        self.assertEqual(request["verify_timeout_seconds"], 300)

        request = self.submit_defaulted(base=base)
        self.assertEqual((request["verify_argv"], request["verification_default"]),
                         ([["git", "status"]], "repo"))
        self.assertEqual(request["verify_timeout_seconds"], 700)
        self.assertEqual(request["base"], base)

    @unittest.skipUnless(os.name == "posix", "only POSIX jobs pin a source at admission")
    def test_base_that_moves_during_admission_is_refused(self):
        self.write_default([["git", "status"]])
        commit_all(self.repo)
        before = set(self.queue.root.iterdir())
        real = job_source.prepare_job_source

        def move_then_pin(*args, **kwargs):
            self.write_default([["git", "diff"]])
            commit_all(self.repo)
            return real(*args, **kwargs)

        with mock.patch.object(job_source, "prepare_job_source", side_effect=move_then_pin):
            with self.assertRaisesRegex(ExecutionAdmissionError, "^base_moved_during_admission$"):
                self.submit_defaulted(idempotency_key="moving-base")
        self.assertEqual(self.queue.state_report(), {})
        self.assertEqual(set(self.queue.root.iterdir()), before)
        # The reservation is released, so the same key can be used again.
        self.assertEqual(self.submit_defaulted(idempotency_key="moving-base")["verify_argv"],
                         [["git", "diff"]])

        # Explicit checks do not come from the base, so a move is harmless.
        with mock.patch.object(job_source, "prepare_job_source", side_effect=lambda *a, **k: (
                (self.repo / "later.txt").write_text("later\n"), move_then_pin(*a, **k))[1]):
            self.assertEqual(self.submit_defaulted(verify_argv=[["git", "status"]])
                             ["verification_default"], "explicit")

    def test_unresolvable_base_with_omitted_checks_keeps_its_refusal(self):
        with self.assertRaisesRegex(ExecutionAdmissionError,
                                    "^job_source_refused:base_commit_unresolved$"):
            self.submit_defaulted(base="no-such-branch")
        self.assertEqual(self.queue.state_report(), {})

    def test_legacy_explicit_request_still_deduplicates_after_upgrade(self):
        args = dict(caller="claude", provider="codex", model="gpt-5.6-terra", idempotency_key="legacy-explicit")
        job = self.submit(**args)
        path = self.queue.root / job["job_id"] / "request.json"
        request = json.loads(path.read_text())
        del request["verification_default"]
        path.write_text(json.dumps(request))
        self.assertEqual(self.submit(**args)["job_id"], job["job_id"])

    def test_verification_summary_retains_return_codes_without_model_text(self):
        summary = _harness_summary(json.dumps({"ok": False, "status": "verification_failed", "verification": [
            {"argv": ["git", "diff", "--check"], "returncode": 1, "output": "SECRET MODEL TEXT"}]}).encode())
        self.assertEqual(summary["verification"], [{"argv": ["git", "diff", "--check"], "returncode": 1}])
        self.assertNotIn("SECRET", json.dumps(summary))
        self.assertFalse(outcome_is_success({"returncode": 0, "harness_ok": True,
            "harness_status": "complete", "verification": summary["verification"]}))
        for evidence in ({}, [{"argv": ["sh"], "returncode": 0}], [{"argv": ["git", "status"], "returncode": True}]):
            result = _harness_summary(json.dumps({"ok": True, "status": "complete", "verification": evidence}).encode())
            self.assertFalse(result["harness_ok"])

    def test_atomic_receipt_closes_descriptor_and_preserves_acl_failure(self):
        target = self.root / "queue" / "acl-test.json"
        target.parent.mkdir(exist_ok=True)
        real_close = os.close
        with mock.patch(
            "agent_bridge.orchestration.execution_queue.host_platform.enforce_owner_only_file",
            side_effect=PermissionError("owner-only ACL unavailable"),
        ), mock.patch(
            "agent_bridge.orchestration.execution_queue.os.close",
            wraps=real_close,
        ) as close:
            with self.assertRaisesRegex(PermissionError, "owner-only ACL unavailable"):
                _atomic_json(target, {"state": "test"})
        self.assertTrue(close.called)
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.glob(".pending-*")), [])

    def test_a_client_brief_with_an_identifier_is_refused_at_once_with_its_line(self):
        send = dict(classification="client_derived", client_derived_admitted=True)
        self.queue.client_derived_routes = frozenset({"execution"})
        self.brief.write_text("Build it.\nDate 2026-12-25.\nAccount 1234 5678 9012\n", encoding="utf-8")
        with self.assertRaises(ExecutionAdmissionError) as refused:
            self.submit(**send)
        self.assertRegex(str(refused.exception), r"^brief_has_identifiers: .*\(account on line 3\)")
        self.assertNotRegex(str(refused.exception), r"\d{4}")
        self.assertEqual(self.queue.state_report(), {})
        self.assertEqual(self.submit()["state"], "queued")  # Not client work: unchanged.
        approved = self.submit(**send, exception_id="approved-once")
        self.assertEqual(approved["state"], "queued")  # The harness checks the approval.
        self.brief.write_text("Build it.\nDate 2026-12-25.\n", encoding="utf-8")
        self.assertEqual(self.submit(**send)["state"], "queued")

    def test_classification_and_paths_fail_closed(self):
        with self.assertRaisesRegex(ExecutionAdmissionError, "classification_not_eligible"):
            self.submit(classification="client_derived")
        with self.assertRaisesRegex(ExecutionAdmissionError, "repo_and_brief_must_be_absolute"):
            self.submit(brief="brief.md")
        with self.assertRaisesRegex(ExecutionAdmissionError, "claude_verification_required"):
            self.submit(verify_argv=[])

    def test_a_repo_symlink_is_resolved_once_at_admission_not_followed_later(self):
        # An adversarial review found that submit() stored the caller's raw
        # `repo` argument unresolved. autoroute.Policy.for_repo (the
        # eligibility check upstream in mcp.py) already resolves through
        # os.path.realpath before deciding whether a route may see this
        # repository, so a caller could point `repo` through a symlink, get
        # admitted (and classified) against the approved target the symlink
        # happened to name at that moment, then repoint the symlink to an
        # unapproved repository before the separately-scheduled worker
        # actually ran run_once() -- the harness would then execute against
        # whatever the symlink resolves to *now*, not what was approved at
        # admission. brief already gets an analogous protection (a symlink
        # is refused outright, and its content is rehashed at run_once); a
        # repository is ordinarily reached through a symlink, so refusing it
        # outright would be a needless behavior change -- resolving it once,
        # immediately, is what actually closes the gap.
        platform_support.require_symlinks(self)
        approved = self.repo
        other = self.root / "other-repo"
        other.mkdir()
        (other / ".git").mkdir()
        link = self.root / "link-to-repo"
        link.symlink_to(approved, target_is_directory=True)
        result = self.submit(repo=str(link))
        stored = json.loads((self.queue.root / result["job_id"] / "request.json")
                            .read_text(encoding="utf-8"))
        self.assertEqual(stored["repo"], str(approved.resolve()))
        link.unlink()
        link.symlink_to(other, target_is_directory=True)
        self.queue.run_once("worker-1")
        self.assertEqual(self.fake.requests[0]["repo"], str(approved.resolve()))


    def test_a_command_the_harness_would_refuse_is_refused_at_admission(self):
        # Live jobs d8e5763d, 7a79ae7f and 19869b0e were admitted with commands
        # the harness refuses, ran, and failed as a bare "TaskError".
        with self.assertRaisesRegex(
                ExecutionAdmissionError,
                "verify_argv_rejected: Python verification is limited to "
                "python -m pytest or python -m unittest"):
            self.submit(verify_argv=[["python3", "-c", "print(1)"]])
        with self.assertRaisesRegex(ExecutionAdmissionError,
                                    "verify_argv_rejected: verification executable"):
            self.submit(verify_argv=[["/usr/bin/test", "-e", "x"]])
        with self.assertRaisesRegex(ExecutionAdmissionError, "verify_argv_invalid"):
            self.submit(verify_argv=[["pytest", ""]])
        self.assertEqual(self.queue.state_report(), {})
        unittest_run = [["python3", "-m", "unittest", "discover", "-s", "tests"]]
        job = self.submit(verify_argv=unittest_run)
        request = json.loads((self.root / "queue" / job["job_id"] / "request.json").read_text())
        self.assertEqual(request["verify_argv"], unittest_run)

    def test_claude_plugin_test_is_admitted(self):
        checks = [["claude", "plugin", "test", "x"]]
        job = self.submit(verify_argv=checks)
        request = json.loads((self.root / "queue" / job["job_id"] / "request.json").read_text())
        self.assertEqual(request["verify_argv"], checks)

    def test_a_failed_run_records_the_reason_not_only_the_class(self):
        job = self.submit()
        (self.queue.root / job["job_id"] / "brief.snapshot").write_text("changed", encoding="utf-8")
        self.queue.run_once("worker-1")
        result = self.queue.result(job["job_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"], "ExecutionAdmissionError")
        self.assertEqual(result["error_detail"], "brief_changed_after_admission")

    def test_an_unexpected_exception_records_a_fixed_marker_not_its_text(self):
        """Only admission and OS errors carry text vetted for a receipt.
        Anything else is recorded by class and a fixed marker, so a stray
        message never reaches the durable record."""
        job = self.submit()

        def explode(request, selected):
            raise RuntimeError("token=do-not-record")

        queue = ExecutionQueue(self.root / "queue", explode, clock=lambda: 100.0,
                               model_reserved=reserve_nothing)
        queue.run_once("worker-1")
        result = queue.result(job["job_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"], "RuntimeError")
        self.assertEqual(result["error_detail"], UNEXPECTED_FAILURE_DETAIL)
        self.assertNotIn("do-not-record", json.dumps(result))

    def test_status_reports_safe_distinct_failure_details_without_job_content(self):
        """One status call makes terminal failures actionable, not revealing."""
        cases = (
            ("auth", {"returncode": 1, "harness_ok": False,
                      "harness_status": "failed", "harness_verdict": "read_failure",
                      "error": "TaskError", "error_detail": "provider is not authenticated",
                      "stdout": "Synthetic implementation brief"},
             {"error": "TaskError", "error_detail": "provider is not authenticated",
              "harness_status": "failed", "harness_verdict": "read_failure"}),
            ("unreadable", {"returncode": 1, "harness_ok": False,
                            "harness_status": "aborted",
                            "harness_verdict": "receipt_unparseable",
                            "stdout": "Synthetic implementation brief"},
             {"harness_status": "aborted", "harness_verdict": "receipt_unparseable"}),
            ("verification", {"returncode": 0, "harness_ok": False,
                              "harness_status": "verification_failed",
                              "harness_verdict": "read",
                              "stdout": "Synthetic implementation brief"},
             {"harness_status": "verification_failed", "harness_verdict": "read"}),
            ("no_patch", {"returncode": 3, "harness_ok": False,
                          "harness_status": "no_patch", "harness_verdict": "read",
                          "error": "NoPatchError",
                          "error_detail": "provider reported success but produced no patch"},
             {"error": "NoPatchError",
              "error_detail": "provider reported success but produced no patch",
              "harness_status": "no_patch", "harness_verdict": "read"}),
        )
        details = {}
        for label, outcome, expected in cases:
            self.queue.executor = lambda _request, _directory, outcome=outcome: outcome
            job = self.submit()
            status = self.queue.run_once("worker-1")
            self.assertEqual(status["state"], "failed")
            self.assertEqual({key: status[key] for key in expected}, expected)
            self.assertEqual(status["finished_at"], 100.0)
            self.assertNotIn("stdout", status)
            self.assertNotIn("Synthetic implementation brief", json.dumps(status))
            details[label] = (status.get("error_detail"), status.get("harness_verdict"))

        def timeout(_request, _directory):
            raise ExecutionAdmissionError("execution_harness_timeout")

        self.queue.executor = timeout
        job = self.submit()
        status = self.queue.run_once("worker-1")
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"], "ExecutionAdmissionError")
        self.assertEqual(status["error_detail"], "execution_harness_timeout")
        self.assertEqual(status["finished_at"], 100.0)
        self.assertNotIn("stdout", status)
        details["timeout"] = (status.get("error_detail"), status.get("harness_verdict"))

        self.assertEqual(len(set(details.values())), 5)

    def test_job_is_durable_and_fake_executor_completes_with_nonlanding_receipt(self):
        queued = self.submit(idempotency_key="same-task")
        duplicate = self.submit(idempotency_key="same-task")
        self.assertEqual(queued["job_id"], duplicate["job_id"])
        with self.assertRaisesRegex(ExecutionAdmissionError, "idempotency_conflict"):
            self.submit(idempotency_key="same-task", base="other")
        restarted = ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 101.0,
                                 model_reserved=reserve_nothing)
        self.assertEqual(restarted.status(queued["job_id"])["state"], "queued")
        self.assertEqual(restarted.run_once("worker-1")["state"], "complete")
        result = restarted.result(queued["job_id"])
        self.assertFalse(result["permission_to_apply"])
        self.assertFalse(result["permission_to_commit"])
        self.assertFalse(result["permission_to_push"])
        self.assertFalse(result["permission_to_merge"])
        self.assertNotIn("stdout", result["harness"])

    def test_changed_legacy_brief_fails_without_calling_provider(self):
        job = self.submit()
        directory = self.queue.root / job["job_id"]
        path = directory / "request.json"
        request = json.loads(path.read_text(encoding="utf-8"))
        (directory / request.pop("brief_snapshot")).unlink()
        _atomic_json(path, request)
        self.brief.write_text("changed", encoding="utf-8")
        self.queue.run_once("worker-1")
        self.assertEqual(self.queue.result(job["job_id"])["state"], "failed")
        self.assertEqual(self.fake.requests, [])

    def test_restart_blocks_interrupted_job_instead_of_resending(self):
        job = self.submit()
        directory = self.root / "queue" / job["job_id"]
        receipt = json.loads((directory / "receipt.json").read_text())
        receipt["state"] = "running"
        (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        restarted = ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 102.0,
                                 model_reserved=reserve_nothing)
        self.assertEqual(restarted.status(job["job_id"])["state"], "blocked")
        self.assertIsNone(restarted.run_once("worker-2"))
        self.assertEqual(self.fake.requests, [])

    def test_mcp_tools_bind_caller_and_only_queue_execution(self):
        # execution_dispatch now derives classification from the operator's
        # routing policy rather than a caller-supplied argument (an
        # adversarial review found the old handler trusted the caller's own
        # claim outright), so a policy admitting this repo for both routes
        # is required for the dispatch below to be eligible at all.
        state_root = self.root / "state"
        policy_path = Path(autoroute.policy_path(str(state_root)))
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(json.dumps({
            "version": 1,
            "repos": {str(self.repo): {"classification": "synthetic",
                                       "allowed_routes": ["claude", "codex"]}}}),
            encoding="utf-8")
        router = StageRouter(self.root / "capacity.sqlite3", clock=lambda: 100.0)
        router.observe_capacity(CapacityObservation(
            route="claude", observed_at=100.0, fresh_until=200.0, available=True,
            source="test"), trusted=True)
        registered = router.register("item-1", "implement", allowed_routes=["claude"])
        owned = router.assign("item-1", "implement", owner_id="owner-1", lease_seconds=60,
                              expected_revision=registered["revision"])
        service = LocalService(self.root / "local")
        server = Server("codex", service, router, execution=self.queue, interval=0.01,
                        state_root=str(state_root))
        self.servers.append(server)
        names = {tool["name"] for tool in server.handle({"jsonrpc": "2.0", "id": 1,
                 "method": "tools/list"})["result"]["tools"]}
        self.assertTrue({"execution_dispatch", "execution_status", "execution_result",
                         "execution_cancel"} <= names)
        response = server.tools["execution_dispatch"]["handler"]({
            "provider": "claude", "repo": str(self.repo), "brief": str(self.brief),
            "base": "HEAD", "classification": "synthetic", "model": "sonnet",
            "effort": "medium", "verify_argv": [["pytest", "-q"]], "item_id": "item-1",
            "stage": "implement", "owner_id": "owner-1", "stage_revision": owned["revision"]})
        self.assertTrue(response["ok"])
        self.assertEqual(response["state"], "queued")
        request = json.loads((self.queue.root / response["job_id"] / "request.json").read_text())
        self.assertEqual(request["stage_assignment"], owned["assignment"])
        spoof = server.tools["execution_dispatch"]["handler"]({
            "caller": "claude", "provider": "codex", "repo": str(self.repo),
            "brief": str(self.brief), "base": "HEAD", "classification": "synthetic",
            "model": "gpt-5.6-terra", "effort": "medium", "item_id": "item-1",
            "stage": "implement", "owner_id": "owner-1", "stage_revision": owned["revision"]})
        self.assertFalse(spoof["ok"])

        server.start()
        import time
        time.sleep(0.03)
        server.stop()
        self.assertEqual(self.queue.status(response["job_id"])["state"], "queued")
        self.assertEqual(self.fake.requests, [])
        cancel = server.tools["execution_cancel"]["handler"]
        self.assertEqual(cancel({"job_id": response["job_id"], "owner_id": "someone-else"}),
                         {"ok": False, "error": "execution_cancel_not_your_job"})
        cancelled = cancel({"job_id": response["job_id"], "owner_id": "owner-1"})
        self.assertTrue(cancelled["ok"])
        self.assertEqual(cancelled["error"], "cancelled_by_sender")

    def test_status_only_queue_does_not_reconcile_or_execute(self):
        job = self.submit()
        directory = self.root / "queue" / job["job_id"]
        receipt = json.loads((directory / "receipt.json").read_text())
        receipt["state"] = "running"
        (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        status_only = ExecutionQueue(self.root / "queue", None,
                                     clock=lambda: 102.0,
                                     recover_interrupted=False,
                                     model_reserved=reserve_nothing)
        self.assertEqual(status_only.status(job["job_id"])["state"], "running")
        with self.assertRaisesRegex(ExecutionAdmissionError, "worker_not_configured"):
            status_only.run_once("mcp-process")

    def test_running_status_names_the_active_repository_only_while_running(self):
        job = self.submit()
        directory = self.root / "queue" / job["job_id"]
        receipt = json.loads((directory / "receipt.json").read_text())
        receipt["state"] = "running"
        (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        request = json.loads((directory / "request.json").read_text())
        if "base_commit" not in request:
            # Windows admission does not pin a job source yet; the status
            # projection is the same code on every platform, so pin by hand.
            request["base_commit"] = "0" * 40
            (directory / "request.json").write_text(json.dumps(request), encoding="utf-8")
        pinned = self.queue.status(job["job_id"])
        self.assertEqual(pinned["operator_checkout"], "free_to_change")
        self.assertNotIn("active_repository", pinned)
        request.pop("base_commit")
        (directory / "request.json").write_text(json.dumps(request), encoding="utf-8")
        self.assertEqual(self.queue.status(job["job_id"])["active_repository"],
                         str(self.repo.resolve()))
        receipt["state"] = "failed"
        (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
        self.assertNotIn("active_repository", self.queue.status(job["job_id"]))
        self.assertNotIn("operator_checkout", self.queue.status(job["job_id"]))

    def test_restart_blocks_claimed_but_not_yet_running_job(self):
        job = self.submit()
        directory = self.root / "queue" / job["job_id"]
        (directory / "claim.lock").write_text("", encoding="utf-8")
        restarted = ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 103.0,
                                 model_reserved=reserve_nothing)
        result = restarted.result(job["job_id"])
        self.assertEqual(result["state"], "blocked")
        self.assertEqual(result["error"], "interrupted_requires_reconciliation")
        self.assertEqual(self.fake.requests, [])

    def test_damaged_and_claimed_entries_do_not_block_a_later_job(self):
        """Unreadable and uncertain jobs remain held while healthy work runs."""
        # Seed legacy queue IDs, including a digit run that new IDs reject.
        identifiers = ["1234567890ab4def8abc" + "a" * 11 + str(number) for number in range(1, 4)]
        with mock.patch("agent_bridge.orchestration.execution_queue.random_hex_id",
                        side_effect=identifiers):
            damaged = self.submit()
            claimed = self.submit()
            valid = self.submit()

        damaged_directory = self.root / "queue" / damaged["job_id"]
        claimed_directory = self.root / "queue" / claimed["job_id"]
        # Do not repair or reinterpret the damaged receipt: its original
        # bytes are evidence, and it is never eligible to run.
        (damaged_directory / "receipt.json").write_text(
            "not a receipt: private brief text must not be reported", encoding="utf-8")
        (claimed_directory / "claim.lock").write_bytes(b"")

        # Construction exercises restart recovery; run_once then must scan
        # past both earlier entries and invoke only the valid fake executor.
        restarted = ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 101.0,
                                   model_reserved=reserve_nothing)
        # The real worker annotates dependency holds before it selects work.
        # That scan must isolate the same damaged entry too.
        restarted.hold_dependencies({})
        self.assertEqual(restarted.run_once("worker-1"),
                         {"job_id": valid["job_id"], "state": "complete",
                          "caller": "codex", "provider": "claude",
                          "model_selection": "caller_pinned", "model_requested": "sonnet",
                          "model_resolved": "sonnet", "model": "sonnet", "effort": "medium",
                          "work_profile": {"kind": "production", "difficulty": "routine"},
                          "tier": None, "step_down_reason": None,
                          "classification": "synthetic", "harness_status": "complete",
                          "harness_verdict": "read", "finished_at": 101.0})
        self.assertEqual([request["job_id"] for request in self.fake.requests],
                         [valid["job_id"]])
        self.assertEqual(restarted.result(claimed["job_id"])["state"], "blocked")
        self.assertEqual(restarted.result(claimed["job_id"])["error"],
                         "interrupted_requires_reconciliation")
        self.assertTrue((claimed_directory / "claim.lock").exists())
        self.assertEqual((damaged_directory / "receipt.json").read_text(encoding="utf-8"),
                         "not a receipt: private brief text must not be reported")
        with self.assertRaisesRegex(ExecutionAdmissionError, "execution_receipt_unreadable"):
            restarted.status(damaged["job_id"])
        report = restarted.state_report()
        self.assertEqual(report, {
            "blocked": 1, "complete": 1, "queue_health_receipt_unreadable": 1})
        self.assertNotIn("private brief text", json.dumps(report))

class NoStageTests(unittest.TestCase):
    """Work can be sent with no stage; the other checks still apply."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        make_git_repo(self.repo)
        self.base = head_commit(self.repo)
        self.commit("Claude <noreply@example.test>")
        self.brief = self.root / "brief.md"
        self.brief.write_text("Synthetic brief", encoding="utf-8")
        self.now = [100.0]
        # As in real use, each service is checked before work is accepted.
        self.router = StageRouter(self.root / "capacity.sqlite3", clock=lambda: self.now[0],
                                  harness_probe=lambda route: True)
        self.capacity(True)
        self.policy = Path(autoroute.policy_path(str(self.root / "state")))
        self.policy.parent.mkdir(parents=True)
        self.allow("synthetic")
        self.fake = FakeExecutor()
        self.queue = ExecutionQueue(
            self.root / "queue", self.fake, clock=lambda: self.now[0], model_reserved=reserve_nothing,
            stage_router=self.router, require_stage_binding=True)
        self.tools = mcp.build_tools("claude", self.router, SimpleNamespace(
            backend_id="private_worker", allowed_task_types=frozenset()), None,
            execution=self.queue, state_root=str(self.root / "state"))

    def commit(self, author):
        (self.repo / "change.txt").write_text(author, encoding="utf-8")
        commit_all(self.repo, "Synthetic change\n\nCo-Authored-By: " + author)

    def capacity(self, available):
        for route in ("claude", "codex"):
            self.router.observe_capacity(CapacityObservation(
                route=route, observed_at=self.now[0], fresh_until=self.now[0] + 60, available=available,
                source="fixture"), trusted=True)

    def allow(self, classification):
        self.policy.write_text(json.dumps({"version": 1, "repos": {str(self.repo): {
            "classification": classification, "allowed_routes": ["claude", "codex"]}}}), encoding="utf-8")

    def build(self, **more):
        return self.tools["execution_dispatch"]["handler"]({
            "provider": "codex", "repo": str(self.repo), "brief": str(self.brief), "base": "HEAD",
            "model": "gpt-5", "effort": "medium", "verify_argv": [["pytest", "-q"]], **more})

    def review(self, **more):
        return self.tools["review_dispatch"]["handler"]({
            "provider": "codex", "repo": str(self.repo), "brief": str(self.brief), "base": self.base,
            "head": "HEAD", "model": "gpt-5", "effort": "medium", **more})

    def test_build_and_review_run_with_four_or_five_fields_and_leave_no_stage(self):
        self.assertEqual(self.tools["execution_dispatch"]["inputSchema"]["required"],
                         ["provider", "repo", "brief", "base"])
        self.assertEqual(self.tools["review_dispatch"]["inputSchema"]["required"],
                         ["provider", "repo", "brief", "base", "head"])
        for send in (self.build, self.review):
            job = send()
            self.assertTrue(job["ok"], job)
            self.assertEqual(self.queue.run_once("worker")["state"], "complete")
            self.assertEqual(self.queue.result(job["job_id"])["state"], "complete")
        self.assertEqual([request["kind"] for request in self.fake.requests], ["execution", "review"])
        self.assertEqual(self.router.live_item_ids(), [])

    def claude_review(self, **more):
        local = SimpleNamespace(backend_id="private_worker", allowed_task_types=frozenset())
        tools = mcp.build_tools("codex", self.router, local, None,
                                execution=self.queue, state_root=str(self.root / "state"))
        review = tools["review_dispatch"]
        self.assertIn("claude", review["inputSchema"]["properties"]["provider"]["enum"])
        return review["handler"]({
            "provider": "claude", "repo": str(self.repo), "brief": str(self.brief),
            "base": self.base, "head": "HEAD", "model": "sonnet", "effort": "medium", **more})

    def test_claude_reviews_an_exact_range_without_build_checks(self):
        self.base = head_commit(self.repo)
        self.commit("Codex <noreply@example.test>")
        job = self.claude_review()
        self.assertTrue(job["ok"], job)
        request = json.loads((self.queue.root / job["job_id"] / "request.json").read_text())
        self.assertEqual((request["kind"], request["provider"], request["author_provider"]),
                         ("review", "claude", "codex"))
        self.assertEqual((request["base"], request["head"]), (self.base, head_commit(self.repo)))
        self.assertEqual(request["verify_argv"], [])
        self.assertEqual((request["model"], request["effort"]), ("sonnet", "medium"))

    def test_claude_accepts_named_author_only_when_commit_history_is_readable(self):
        self.base = head_commit(self.repo)
        (self.repo / "change.txt").write_text("No attribution", encoding="utf-8")
        commit_all(self.repo, "Synthetic change")
        self.assertEqual(mcp._trailer_authors(str(self.repo), self.base, head_commit(self.repo)), set())
        with mock.patch.object(mcp, "_trailer_authors", return_value=None):
            self.assertEqual(self.claude_review(author_provider="codex")["error"],
                             "review_dispatch_refused:author_provider_unknown")
        self.assertTrue(self.claude_review(author_provider="codex")["ok"])

    def test_claude_is_refused_as_author_even_with_another_stage_author(self):
        same = {"ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"}
        self.assertEqual(self.claude_review(author_provider="codex"), same)
        with mock.patch.object(self.router, "require_live_execution_binding",
                               return_value={"author_route": "codex", "state": "owned"}):
            self.assertEqual(self.claude_review(item_id="item-1", stage="review", owner_id="owner",
                                               stage_revision=1), same)
        self.assertEqual(self.queue.state_report(), {})

    def test_claude_client_review_is_refused_even_with_execution_opt_in(self):
        self.base = head_commit(self.repo)
        self.commit("Codex <noreply@example.test>")
        self.allow("client_derived")
        self.queue.client_derived_routes = frozenset({"execution"})
        with mock.patch.object(mcp, "_execution_route_classifications", return_value=frozenset({
                "synthetic", "public", "internal_nonclient", "client_derived"})):
            self.assertEqual(self.claude_review(), {
                "ok": False, "error": "review_dispatch_refused:claude_review_classification_not_eligible"})
        with self.assertRaisesRegex(ExecutionAdmissionError, "claude_review_classification_not_eligible"):
            self.queue.submit(caller="codex", provider="claude", repo=str(self.repo), brief=str(self.brief),
                              base=self.base, head=head_commit(self.repo), classification="client_derived",
                              model="sonnet", effort="medium", kind="review", verify_argv=[],
                              author_provider="codex", client_derived_admitted=True)
        self.assertEqual(self.queue.state_report(), {})

    def test_the_other_checks_still_apply(self):
        self.capacity(False)
        for send in (self.build, self.review):
            self.assertEqual(send(), {"ok": False, "error": "no_fresh_eligible_route"})
        self.capacity(True)
        self.allow("client_derived")
        for send in (self.build, self.review):
            self.assertIn("classification_not_eligible_for_route", send()["error"])
        self.assertEqual(self.fake.requests, [])

    def test_part_of_a_stage_is_refused(self):
        self.assertEqual(self.build(item_id="item-1"), {"ok": False, "error": "execution_stage_binding_invalid"})
        self.assertEqual(self.review(stage_revision=0), {"ok": False, "error": "review_stage_binding_invalid"})
        with self.assertRaisesRegex(ExecutionAdmissionError, "item_id_invalid"):
            self.queue.submit(caller="claude", provider="codex", repo=str(self.repo), brief=str(self.brief),
                              base="HEAD", classification="synthetic", model="gpt-5", effort="medium",
                              verify_argv=[["pytest", "-q"]], stage_assignment=1)

    def test_a_reviewer_never_reviews_its_own_work(self):
        same = {"ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"}
        self.assertEqual(self.review(author_provider="codex"), same)
        self.commit("Codex <noreply@example.test>")  # Two authors now.
        self.assertEqual(self.review(), {"ok": False, "error": "review_dispatch_refused:author_provider_unknown"})
        self.assertEqual(self.review(author_provider="claude"), same)
        self.base = head_commit(self.repo)
        self.commit("A Person <person@example.test>")
        self.assertEqual(self.review(), {"ok": False, "error": "review_dispatch_refused:author_provider_unknown"})
        self.assertTrue(self.review(author_provider="claude")["ok"])
        with mock.patch.object(mcp, "_trailer_authors", return_value=None):
            self.assertIn("author_provider_unknown", self.review(author_provider="claude")["error"])

    def test_a_named_author_counts_even_when_the_stage_names_another(self):
        with mock.patch.object(self.router, "require_live_execution_binding", create=True,
                               return_value={"author_route": "claude", "state": "owned"}):
            args = dict(item_id="item-1", stage="review", owner_id="owner", stage_revision=1)
            self.assertEqual(self.review(author_provider="codex", **args), {
                "ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"})

    def test_the_commits_decide_who_wrote_them(self):
        differs = {"ok": False, "error": "review_dispatch_refused:author_provider_differs_from_commits"}
        self.assertEqual(self.review(author_provider="local"), differs)
        self.assertTrue(self.review(author_provider="claude")["ok"])
        same = {"ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"}
        for author in ("\n  Codex <noreply@example.test>", "\n\tCodex\n\t<noreply@example.test>",
                       "Codex <noreply@example.test>\n\n* A later part of a squash merge",
                       "A Person <person@example.test>\n\n    Quoted subject\n    Co-Authored-By: Codex <c@example.test>",
                       "Claude\n  Co-Authored-By:\n    Codex <c@example.test>",
                       "Claude\n> Co-Authored-By:\n>\n> Codex", "Claude Co-Authored-By:\nCodex",
                       "Claude <a@example.test>, authored by\r\n\t**OpenAI Codex**", "Claude and Codex"):
            self.base = head_commit(self.repo)
            self.commit(author)
            with self.subTest(author):
                # Named alone it is the author; next to Claude the caller has to say.
                self.assertEqual(self.review(), same if "Claude" not in author else {
                    "ok": False, "error": "review_dispatch_refused:author_provider_unknown"})
                self.assertEqual(self.review(author_provider="claude"), same)
        # A name that is not the author's leaves the review free to run.
        for author in ("Claude <a@example.test>\n\nCodex reads this file.", "Claude, reviewed by Codex",
                       "Claude (after a Codex report)"):
            self.base = head_commit(self.repo)
            self.commit(author)
            with self.subTest(author):
                self.assertTrue(self.review()["ok"])
        self.base = head_commit(self.repo)
        self.commit("A Person\n\n    Subject\n    Co-Authored-By: Codex\n\nAuthored-By: Claude")
        self.assertEqual(self.review(), {"ok": False, "error": "review_dispatch_refused:author_provider_unknown"})

    def test_git_settings_and_crossed_branches_hide_no_author(self):
        same = {"ok": False, "error": "review_dispatch_refused:author_and_reviewer_same_provider"}

        def git(*args):
            return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test",
                                   "-c", "user.email=test@example.invalid", *args], check=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()

        self.base = head_commit(self.repo)
        self.commit("Codex <noreply@example.test>")
        git("config", "i18n.logOutputEncoding", "UTF-16LE")
        self.assertEqual(self.review(), same)
        git("config", "--unset", "i18n.logOutputEncoding")
        # Two branches that merged each other have two merge bases. The review
        # covers what changed since the one it compares with, so its commits count.
        start = git("rev-parse", "HEAD")
        tree = git("rev-parse", "HEAD^{tree}")

        def made(message, *parents):
            return git("commit-tree", tree, "-m", message, *(part for each in parents for part in ("-p", each)))

        one = made("One\n\nCo-Authored-By: Codex <c@example.test>", start)
        two = made("Two\n\nCo-Authored-By: Codex <c@example.test>", start)
        self.base = made("Left\n\nCo-Authored-By: Claude <c@example.test>", one, two)
        head = made("Right\n\nCo-Authored-By: Claude <c@example.test>", two, one)
        self.assertEqual(self.review(head=head, author_provider="claude"), same)

    def test_a_damaged_record_never_answers_a_new_request(self):
        for name, key, value in (("request.json", "submitted_at", 10 ** 400), ("receipt.json", "provider", "claude")):
            first = self.build()["job_id"]
            path = self.queue.root / first / name
            path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), key: value}), encoding="utf-8")
            with self.subTest(key):
                self.assertNotEqual(self.build()["job_id"], first)
            shutil.rmtree(self.queue.root / first)
            self.now[0] += 1

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_the_same_request_twice_is_one_job_until_it_finishes(self):
        first = self.build()
        self.assertEqual(self.build()["job_id"], first["job_id"])
        self.now[0] += 1
        self.assertNotEqual(self.build(timeout_seconds=901)["job_id"], first["job_id"])
        self.queue.run_once("worker")
        self.assertNotEqual(self.build()["job_id"], first["job_id"])

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_the_same_request_from_two_programs_at_once_is_one_job(self):
        for send in (self.build, self.review):
            with self.subTest(send.__name__):
                real, both = self.queue._live_twin, threading.Barrier(2, timeout=30)
                looked = threading.local()

                def look(same):
                    found = real(same)
                    if not getattr(looked, "once", False):
                        looked.once = True
                        both.wait()  # Neither sees the other on the first look.
                    return found

                with mock.patch.object(self.queue, "_live_twin", side_effect=look), \
                        concurrent.futures.ThreadPoolExecutor(2) as pool:
                    jobs = [job.result(60) for job in [pool.submit(send), pool.submit(send)]]
                self.assertTrue(all(job["ok"] for job in jobs), jobs)
                self.assertEqual(len({job["job_id"] for job in jobs}), 1)
        self.assertEqual(len([path for path in self.queue.root.iterdir() if path.is_dir()
                              and (path / "request.json").is_file()]), 2)

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_a_start_that_moves_while_two_programs_ask_is_still_one_job(self):
        real, moved = job_source.prepare_job_source, threading.Barrier(2, timeout=30)

        def prepare(*args):
            if moved.wait() == 0:
                self.commit("Claude <noreply@example.test> again")
            moved.wait()
            return real(*args)

        with mock.patch.object(job_source, "prepare_job_source", side_effect=prepare), \
                concurrent.futures.ThreadPoolExecutor(2) as pool:
            jobs = [job.result(60) for job in [pool.submit(self.build), pool.submit(self.build)]]
        self.assertEqual(len({job["job_id"] for job in jobs}), 1, jobs)
        request = json.loads((self.queue.root / jobs[0]["job_id"] / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request["base_commit"], head_commit(self.repo))

    def test_without_a_pinned_source_only_a_full_commit_can_match(self):
        with mock.patch.object(execution_queue, "_posix_job_sources_enabled", return_value=False):
            send = {"caller": "claude", "provider": "codex", "repo": str(self.repo), "brief": str(self.brief),
                    "classification": "synthetic", "model": "gpt-5", "effort": "medium",
                    "verify_argv": [["pytest", "-q"]]}
            for base, count in (("HEAD", 2), (self.base, 1)):
                with self.subTest(base):
                    self.assertEqual(len({self.queue.submit(base=base, **send)["job_id"] for _ in range(2)}), count)

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_a_different_automatic_choice_is_still_the_same_request(self):
        jobs = []
        for chosen in ("gpt-5", "gpt-5-other"):
            with mock.patch.object(execution_queue.model_resolver, "auto_model",
                                   return_value=(chosen, "standard", None)), \
                    mock.patch.object(execution_queue.model_resolver, "resolve_for_lane",
                                      return_value=(chosen, SimpleNamespace(action="requested", model=chosen))):
                jobs.append(self.build(model="auto", effort="auto"))
        self.assertTrue(all(job["ok"] for job in jobs), jobs)
        self.assertEqual(jobs[1]["job_id"], jobs[0]["job_id"])
        self.assertNotEqual(self.build(model="gpt-5")["job_id"], jobs[0]["job_id"])

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_a_different_start_or_option_is_another_job(self):
        first = self.build()
        self.assertNotEqual(self.build(target_branch="other")["job_id"], first["job_id"])
        self.assertEqual(self.build()["job_id"], first["job_id"])
        self.commit("Claude <noreply@example.test> again")  # HEAD is now another commit.
        self.assertNotEqual(self.build()["job_id"], first["job_id"])

    def test_leaving_an_option_out_does_not_find_a_job_that_has_it(self):
        with_branch = self.build(target_branch="other")
        self.assertNotEqual(self.build()["job_id"], with_branch["job_id"])

    def test_a_damaged_receipt_does_not_stop_other_requests(self):
        path = self.queue.root / self.build()["job_id"] / "receipt.json"
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "state": ["queued"]}),
                        encoding="utf-8")
        self.assertTrue(self.build(timeout_seconds=901)["ok"])
        path.write_text('{"state": "queued"}', encoding="utf-8")
        again = self.build()
        self.assertTrue(again["ok"], again)
        self.assertNotEqual(again["job_id"], path.parent.name)

    def test_a_request_that_waited_a_day_does_not_start(self):
        job = self.build()
        self.now[0] += 24 * 3600
        status = self.queue.run_once("worker")
        self.assertEqual((status["state"], status["error_detail"]), ("failed", "queued_job_expired"))
        self.assertEqual(self.fake.requests, [])
        self.capacity(True)
        self.assertNotEqual(self.build()["job_id"], job["job_id"])

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_two_gemini_builds_without_a_stage_do_not_block_each_other(self):
        self.queue._resolver_state_root = str(self.root / "state")
        send = {"caller": "claude", "provider": "gemini", "repo": str(self.repo), "brief": str(self.brief),
                "base": "HEAD", "classification": "synthetic", "model": "gemini-4-neon-medium",
                "effort": "medium", "verify_argv": [["pytest", "-q"]]}
        self.policy.write_text(json.dumps({"version": 1, "repos": {str(self.repo): {
            "classification": "synthetic", "allowed_routes": ["gemini"]}}}), encoding="utf-8")
        with mock.patch.object(gemini_sessions, "check_active_conflict", return_value=None):
            jobs = {self.queue.submit(**send, timeout_seconds=seconds)["job_id"] for seconds in (90, 91)}
        self.assertEqual(len(jobs), 2)
        # The same follow-up from two programs: the slower one gets the first one's job.
        follow_up = {**send, "resume_session_id": "11111111-2222-4333-8444-555555555555"}
        known = {"repo": str(self.repo), "classification": "synthetic"}
        with mock.patch.object(gemini_sessions, "check_active_conflict", return_value=None) as check, \
                mock.patch.object(gemini_sessions, "get_session", return_value=known):
            first = self.queue.submit(**follow_up)
            real, looks = self.queue._live_twin, []

            def look(same):
                looks.append(same)
                return None if len(looks) == 1 else real(same)

            for conflict in (None, {"reason": "running"}):
                looks.clear()
                check.return_value = conflict
                with self.subTest(conflict=conflict), mock.patch.object(self.queue, "_live_twin", side_effect=look):
                    self.assertEqual(self.queue.submit(**follow_up)["job_id"], first["job_id"])
            # A different follow-up waits for the first; one that ran elsewhere still refuses.
            with self.assertRaisesRegex(ExecutionAdmissionError, "active_session_conflict"):
                self.queue.submit(**follow_up, timeout_seconds=92)
            check.return_value = None
            self.now[0] += 1
            second = self.queue.submit(**follow_up, timeout_seconds=92)["job_id"]
            self.assertNotEqual(second, first["job_id"])
            # Held by an open conversation, it still ends after a day instead of waiting forever.
            check.return_value = {"reason": "running"}
            self.now[0] += 24 * 3600
            for job_id in jobs:
                shutil.rmtree(self.queue.root / job_id)
            self.queue.run_once("worker")
            status = self.queue.status(first["job_id"])
            self.assertEqual((status["state"], status["error_detail"]), ("failed", "queued_job_expired"))

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_a_waiting_job_that_can_no_longer_start_is_not_the_answer_to_a_new_request(self):
        first = self.build()["job_id"]
        self.assertEqual(self.build()["job_id"], first)
        path = self.queue.root / first / "request.json"
        request = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({name: value for name, value in request.items() if name != "submitted_at"}),
                        encoding="utf-8")
        second = self.build()["job_id"]
        self.assertNotEqual(second, first)
        self.now[0] += 24 * 3600
        self.capacity(True)
        self.assertNotIn(self.build()["job_id"], {first, second})


class StageBindingRecheckTests(unittest.TestCase):
    """The worker, not only dispatch, proves stage ownership at spawn time."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        make_git_repo(self.repo)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Synthetic implementation brief", encoding="utf-8")
        self.now = [100.0]
        self.router = StageRouter(self.root / "capacity.sqlite3",
                                  clock=lambda: self.now[0])
        self.router.observe_capacity(CapacityObservation(
            route="claude", observed_at=100.0, fresh_until=1000.0,
            available=True, source="fixture"), trusted=True)
        self.fake = FakeExecutor()
        self.queue = ExecutionQueue(
            self.root / "queue", self.fake, clock=lambda: self.now[0],
            model_reserved=reserve_nothing, stage_router=self.router,
            require_stage_binding=True)

    def _owned_stage(self, stage, *, owner="owner-1", lease_seconds=20):
        registered = self.router.register("item-1", stage,
                                          allowed_routes=["claude"])
        return self.router.assign("item-1", stage, owner_id=owner,
                                  lease_seconds=lease_seconds,
                                  expected_revision=registered["revision"])

    def _submit(self, binding):
        return self.queue.submit(
            caller="codex", provider="claude", repo=str(self.repo),
            brief=str(self.brief), base="HEAD", classification="synthetic",
            model="sonnet", effort="medium", verify_argv=[["pytest", "-q"]],
            timeout_seconds=90, item_id=binding["item_id"], stage=binding["stage"],
            owner_id=binding["owner_id"], stage_revision=binding["revision"],
            stage_assignment=binding["assignment"])

    def _assert_blocked_before_execution(self, job):
        status = self.queue.run_once("worker-1")
        self.assertEqual(status["state"], "blocked")
        self.assertEqual(status["error"], "ExecutionAdmissionError")
        self.assertEqual(status["error_detail"], "execution_stage_binding_invalid")
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.queue.result(job["job_id"])["state"], "blocked")

    def test_expired_queued_binding_runs_and_extends_its_assignment(self):
        binding = self._owned_stage("waiting", lease_seconds=5)
        job = self._submit(binding)
        self.now[0] += 6
        with self.assertRaisesRegex(RoutingError, "^already_owned$"):
            self.router.assign("item-1", "waiting", owner_id="other",
                               lease_seconds=20, expected_revision=binding["revision"],
                               execution_jobs=self.queue.stage_job_evidence)
        self.assertEqual(self.queue.run_once("worker")["state"], "complete")
        stage = self.router.get("item-1", "waiting")
        request = self.fake.requests[0]
        self.assertEqual(stage["assignment"], binding["assignment"])
        self.assertGreaterEqual(stage["lease_until"], self.now[0] + request["total_timeout_seconds"]
                                + request["cleanup_timeout_seconds"])
        self.assertEqual(self.queue.result(job["job_id"])["state"], "complete")
        # The owner can still finish the stage with the revision it was given.
        self.router.complete("item-1", "waiting", owner_id=binding["owner_id"],
                             expected_revision=binding["revision"])

    def test_numbered_job_at_24_hours_cannot_run_or_protect_claim(self):
        binding = self._owned_stage("too-old", lease_seconds=5)
        job = self._submit(binding)
        self.now[0] += 24 * 3600
        self._assert_blocked_before_execution(job)

        self.now[0] = 300
        binding = self._owned_stage("too-old-to-protect", lease_seconds=5)
        self._submit(binding)
        self.now[0] += 24 * 3600 + 1
        with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
            self.router.assign("item-1", binding["stage"], owner_id="other", lease_seconds=20,
                               expected_revision=binding["revision"],
                               execution_jobs=self.queue.stage_job_evidence)

    def test_changed_assignment_same_owner_refuses_old_job(self):
        binding = self._owned_stage("old-assignment", lease_seconds=5)
        job = self._submit(binding)
        self.now[0] += 6
        with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
            self.router.assign("item-1", binding["stage"], owner_id="other", lease_seconds=20,
                               expected_revision=binding["revision"])
        current = self.router.get("item-1", binding["stage"])
        released = self.router.reconcile_release(
            "item-1", binding["stage"], actor="operator", expected_revision=current["revision"],
            owner_checked_inactive=True, liveness_evidence="fixture")
        replacement = self.router.assign("item-1", binding["stage"], owner_id=binding["owner_id"],
                                         lease_seconds=20, expected_revision=released["revision"])
        self.assertEqual(replacement["owner_route"], binding["owner_route"])
        self._assert_blocked_before_execution(job)

    def test_changed_route_and_archived_stage_refuse_old_job(self):
        binding = self._owned_stage("route-change")
        job = self._submit(binding)
        with self.router._db() as db:
            db.execute("UPDATE stages SET owner_route='codex' WHERE stage='route-change'")
        self._assert_blocked_before_execution(job)
        binding = self._owned_stage("archive", lease_seconds=5)
        job = self._submit(binding)
        self.now[0] += 6
        self.router.archive("item-1", "archive", actor="operator", reason="fixture", apply=True)
        self._assert_blocked_before_execution(job)

    def test_launch_and_claim_race_has_one_winner(self):
        binding = self._owned_stage("race", lease_seconds=5)
        self._submit(binding)
        self.now[0] += 6
        barrier = threading.Barrier(2)

        def launch():
            barrier.wait(timeout=10)
            return self.queue.run_once("worker")["state"]

        def claim():
            barrier.wait(timeout=10)
            try:
                self.router.assign("item-1", "race", owner_id="other", lease_seconds=20,
                                   expected_revision=binding["revision"],
                                   execution_jobs=self.queue.stage_job_evidence)
            except RoutingError as exc:
                return str(exc)
            return "assigned"

        with ThreadPoolExecutor(max_workers=2) as threads:
            launching = threads.submit(launch)
            claiming = threads.submit(claim)
            self.assertEqual(launching.result(timeout=10), "complete")
            self.assertIn(claiming.result(timeout=10), {"already_owned", "revision_conflict"})
        self.assertEqual(len(self.fake.requests), 1)

    def test_terminal_jobs_are_evidence_for_stage_claim_and_uncertain_process_blocks(self):
        for reconcile in (False, True):
            stage_name = f"terminal-{reconcile}"
            self.router.observe_capacity(CapacityObservation(
                "claude", self.now[0], self.now[0] + 120, True, "fixture"), trusted=True)
            binding = self._owned_stage(stage_name, lease_seconds=5)
            job = self._submit(binding)["job_id"]
            self.assertEqual(self.queue.run_once("worker")["state"], "complete")
            self.now[0] += 1100
            self.router.observe_capacity(CapacityObservation(
                "claude", self.now[0], self.now[0] + 120, True, "fixture"), trusted=True)
            if reconcile:
                with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
                    self.router.assign("item-1", stage_name, owner_id="other", lease_seconds=20,
                                       expected_revision=self.router.get("item-1", stage_name)["revision"])
            if reconcile:
                record = self.queue.root / job / "provider.process.json"
                record.write_text("{", encoding="utf-8")
                with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
                    self.router.assign("item-1", stage_name, owner_id="other", lease_seconds=20,
                                       expected_revision=self.router.get("item-1", stage_name)["revision"],
                                       execution_jobs=self.queue.stage_job_evidence)
                record.unlink()
                request = self.queue.root / job / "request.json"
                saved = request.read_bytes()
                request.write_bytes(b"{")
                with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
                    self.router.assign("item-1", stage_name, owner_id="other", lease_seconds=20,
                                       expected_revision=self.router.get("item-1", stage_name)["revision"],
                                       execution_jobs=self.queue.stage_job_evidence)
                request.write_bytes(saved)
            service = LocalService(self.root / "local")
            server = Server("codex", service, self.router, execution=self.queue, interval=0.01)
            result = server.tools["stage_claim"]["handler"]({
                "item_id": "item-1", "stage": stage_name, "owner_id": "other", "lease_seconds": 20,
                "expected_revision": self.router.get("item-1", stage_name)["revision"],
            })
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["owner_id"], "other")
            with self.router._db() as db:
                detail = db.execute(
                    "SELECT detail FROM events WHERE stage=? AND event='reconciled_release'", (stage_name,)
                ).fetchone()["detail"]
            self.assertEqual(json.loads(detail)["execution_job_ids"], [job])

    def test_submission_refuses_already_expired_binding(self):
        binding = self._owned_stage("expired-dispatch", lease_seconds=5)
        self.now[0] += 6
        with self.assertRaisesRegex(ExecutionAdmissionError, "execution_stage_binding_invalid"):
            self._submit(binding)
        self.assertEqual(self.queue.state_report(), {})

    def test_assignment_changes_block_queued_jobs(self):
        completed = self._owned_stage("complete")
        job = self._submit(completed)
        self.router.complete("item-1", "complete", owner_id="owner-1",
                             expected_revision=completed["revision"])
        self._assert_blocked_before_execution(job)

        reassigned = self._owned_stage("reassign", lease_seconds=5)
        job = self._submit(reassigned)
        self.now[0] = 106.0
        with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
            self.router.assign("item-1", "reassign", owner_id="owner-2",
                               lease_seconds=20,
                               expected_revision=reassigned["revision"])
        reconciliation = self.router.get("item-1", "reassign")
        released = self.router.reconcile_release(
            "item-1", "reassign", actor="operator",
            expected_revision=reconciliation["revision"],
            owner_checked_inactive=True, liveness_evidence="fixture")
        self.router.assign("item-1", "reassign", owner_id="owner-2",
                           lease_seconds=20, expected_revision=released["revision"])
        self._assert_blocked_before_execution(job)

        self.now[0] = 200.0
        expires_to_reconcile = self._owned_stage("expires-to-reconcile", lease_seconds=5)
        job = self._submit(expires_to_reconcile)
        self.now[0] = 206.0
        with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
            self.router.assign("item-1", "expires-to-reconcile", owner_id="owner-2",
                               lease_seconds=20,
                               expected_revision=expires_to_reconcile["revision"])
        self._assert_blocked_before_execution(job)

        self.now[0] = 250.0
        released_only = self._owned_stage("released-only", lease_seconds=5)
        job = self._submit(released_only)
        self.now[0] = 256.0
        with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
            self.router.assign("item-1", "released-only", owner_id="owner-2",
                               lease_seconds=20, expected_revision=released_only["revision"])
        reconciliation = self.router.get("item-1", "released-only")
        self.router.reconcile_release(
            "item-1", "released-only", actor="operator",
            expected_revision=reconciliation["revision"],
            owner_checked_inactive=True, liveness_evidence="fixture")
        self._assert_blocked_before_execution(job)

        self.now[0] = 300.0
        same_owner = self._owned_stage("same-owner", lease_seconds=5)
        job = self._submit(same_owner)
        self.now[0] = 306.0
        with self.assertRaisesRegex(RoutingError, "liveness_reconciliation_required"):
            self.router.assign("item-1", "same-owner", owner_id="owner-1",
                               lease_seconds=20, expected_revision=same_owner["revision"])
        reconciliation = self.router.get("item-1", "same-owner")
        released = self.router.reconcile_release(
            "item-1", "same-owner", actor="operator",
            expected_revision=reconciliation["revision"],
            owner_checked_inactive=True, liveness_evidence="fixture")
        self.router.assign("item-1", "same-owner", owner_id="owner-1",
                           lease_seconds=20, expected_revision=released["revision"])
        self._assert_blocked_before_execution(job)

    def test_direct_and_decider_renewals_keep_the_assignment_binding_live(self):
        direct = self._owned_stage("direct-renew")
        direct_job = self._submit(direct)
        self.router.renew("item-1", "direct-renew", owner_id="owner-1",
                          lease_seconds=20, expected_revision=direct["revision"])
        self.assertEqual(self.queue.run_once("worker-1")["state"], "complete")
        self.assertEqual(self.queue.result(direct_job["job_id"])["state"], "complete")

        decider = self._owned_stage("decider-renew")
        decider_job = self._submit(decider)
        autodecide._own_stage(self.router, item_id="item-1", stage="decider-renew",
                              route="claude", owner_id="owner-1", lease_seconds=20)
        self.assertEqual(self.queue.run_once("worker-1")["state"], "complete")
        self.assertEqual(self.queue.result(decider_job["job_id"])["state"], "complete")
        self.assertEqual(len(self.fake.requests), 2)

    def test_preupgrade_queued_request_retains_exact_revision_rule(self):
        binding = self._owned_stage("legacy-request")
        job = self._submit(binding)
        request_path = self.queue.root / job["job_id"] / "request.json"
        request = json.loads(request_path.read_text(encoding="utf-8"))
        del request["stage_assignment"]
        request_path.write_text(json.dumps(request), encoding="utf-8")
        self.router.renew("item-1", "legacy-request", owner_id="owner-1",
                          lease_seconds=20, expected_revision=binding["revision"])
        self._assert_blocked_before_execution(job)

    def test_unreadable_ledger_waits_with_a_fixed_reason(self):
        binding = self._owned_stage("unreadable")
        job = self._submit(binding)
        with mock.patch.object(self.router, "require_live_execution_binding",
                               side_effect=OSError("private ledger text")):
            status = self.queue.run_once("worker-1")
        self.assertEqual(status["state"], "queued")
        self.assertEqual(status["wait_reason"], "dependency_hold")
        self.assertEqual(self.fake.requests, [])
        self.assertNotIn("private ledger text", json.dumps(status))
        self.assertIsNone(self.queue.run_once("worker-1"))
        later = self.queue.clock() + LAUNCH_RETRY_SECONDS
        with mock.patch.object(self.queue, "clock", return_value=later):
            self.assertEqual(self.queue.run_once("worker-1")["state"], "complete")
        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(self.queue.result(job["job_id"])["state"], "complete")


@unittest.skipIf(os.name != "posix", "the subprocess harness executor is POSIX only")
class CoherentDeadlineHarnessTests(unittest.TestCase):
    """A single parent job budget covers generation, verification and cleanup."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        make_git_repo(self.repo)
        self.brief = self.root / "brief.txt"
        self.brief.write_text("complete", encoding="utf-8")
        self.harness = self.root / "fake_harness.py"
        self.harness.write_text(
            "import argparse, json, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "p = argparse.ArgumentParser(); p.add_argument('brief')\n"
            "p.add_argument('--repo'); p.add_argument('--base')\n"
            "p.add_argument('--timeout', type=float); p.add_argument('--verify-timeout', type=float)\n"
            "p.add_argument('--cleanup-timeout', type=float); p.add_argument('--tasks-dir', type=Path)\n"
            "p.add_argument('--verify-json', action='append', default=[])\n"
            "p.add_argument('--classification'); p.add_argument('--model'); p.add_argument('--reasoning-effort')\n"
            "p.add_argument('--exception-id')\n"
            "a, _ = p.parse_known_args(); a.tasks_dir.mkdir(parents=True, exist_ok=True)\n"
            "(a.tasks_dir / 'observed-exception.json').write_text(json.dumps(a.exception_id))\n"
            "(a.tasks_dir / 'observed-deadlines.json').write_text(json.dumps({'generation': a.timeout, 'verification': a.verify_timeout, 'cleanup': a.cleanup_timeout, 'checks': len(a.verify_json)}))\n"
            "time.sleep(a.timeout * 0.8)\n"
            "if Path(a.brief).read_text(encoding='utf-8') == 'chatty':\n"
            "    sys.stdout.write('x' * 8192); sys.stdout.flush(); raise SystemExit(0)\n"
            "if Path(a.brief).read_text(encoding='utf-8') == 'late':\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], shell=False)\n"
            "    try: child.communicate(timeout=a.verify_timeout)\n"
            "    except subprocess.TimeoutExpired:\n"
            "        child.kill(); child.communicate()\n"
            "        print(json.dumps({'ok': False, 'status': 'failed', 'error': 'TaskError', 'error_detail': 'verification command timed out'})); raise SystemExit(1)\n"
            "for _ in a.verify_json: time.sleep(min(a.verify_timeout * 0.25, 0.25))\n"
            "mode = Path(a.brief).read_text(encoding='utf-8')\n"
            "if mode.startswith('patch'):\n"
            "    import hashlib, os\n"
            "    body = b'diff --git a/x b/x\\n'\n"
            "    outside = a.tasks_dir.parent.parent.parent / 'outside.patch'\n"
            "    target = outside if mode == 'patch-outside' else a.tasks_dir / 'changes.patch'\n"
            "    if mode == 'patch-symlink':\n"
            "        outside.write_bytes(body); os.symlink(outside, target)\n"
            "    elif mode == 'patch-fifo':\n"
            "        os.mkfifo(target)\n"
            "    elif mode != 'patch-missing':\n"
            "        target.write_bytes(body)\n"
            "    if mode.endswith('unreadable'):\n"
            "        os.chmod(target, 0)\n"
            "    good = hashlib.sha256(body).hexdigest()\n"
            "    sha = {'badhash': '0' * 64, 'nohash': None, 'shorthash': good[:40], 'upperhash': good.upper(), 'numhash': 7}.get(mode.rsplit('-', 1)[-1], good)\n"
            "    failed = mode.startswith('patch-vfail')\n"
            "    line = {'ok': not failed, 'status': 'verification_failed' if failed else 'complete', 'patch': str(target)}\n"
            "    if sha is not None: line['patch_sha256'] = sha\n"
            "    print(json.dumps(line))\n"
            "    raise SystemExit(0)\n"
            "print(json.dumps({'ok': True, 'status': 'complete'}))\n",
            encoding="utf-8")
        executor = SubprocessHarnessExecutor(Harnesses(
            codex=self.harness, claude=self.harness, python=Path(sys.executable)))
        self.queue = ExecutionQueue(self.root / "queue", executor,
                                    model_reserved=reserve_nothing)

    def _submit(self, **extra):
        return self.queue.submit(
            caller="claude", provider="codex", repo=str(self.repo), brief=str(self.brief),
            base="HEAD", classification="synthetic", model="gpt-5.6-terra", effort="low",
            item_id="item-1", stage="implement", owner_id="owner-1", stage_revision=1,
            verify_argv=extra.pop("verify_argv", [["git", "status"], ["git", "diff"]]), timeout_seconds=1,
            verify_timeout_seconds=1, cleanup_timeout_seconds=1, **extra)

    def _observed_exception(self, queued):
        path = self.queue.root / queued["job_id"] / "harness" / "observed-exception.json"
        return json.loads(path.read_text())

    def test_exception_id_reaches_the_harness_argv(self):
        queued = self._submit(exception_id="exc-1")
        self.queue.run_once("worker-1")
        self.assertEqual(self.queue.result(queued["job_id"])["state"], "complete")
        self.assertEqual(self._observed_exception(queued), "exc-1")

    def test_no_exception_id_passes_no_flag(self):
        queued = self._submit()
        self.queue.run_once("worker-1")
        self.assertIsNone(self._observed_exception(queued))

    def test_a_finished_harness_leaves_no_process_record_to_reap(self):
        queued = self._submit()
        self.queue.run_once("worker-1")
        self.assertEqual(self.queue.result(queued["job_id"])["state"], "complete")
        self.assertFalse((self.queue.root / queued["job_id"] / "harness.process.json").exists())

    def test_defaulted_build_requires_matching_evidence_from_the_harness(self):
        checks = [["git", "diff", "--check"]]
        (self.repo / ".agent-bridge-verification.json").write_text(json.dumps({"verify_argv": checks}))
        commit_all(self.repo)
        queued = self._submit(verify_argv=None)
        self.queue.run_once("offline-worker")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error_detail"], "verification_default_evidence_missing")

        text = self.harness.read_text()
        self.harness.write_text(text.replace("'status': 'complete'", "'status': 'complete', 'verification': [{'argv': json.loads(c), 'returncode': 0} for c in a.verify_json]"))
        queued = self._submit(verify_argv=None)
        self.queue.run_once("offline-worker")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "complete", result)
        self.assertEqual(result["harness"]["verification"], [{"argv": checks[0], "returncode": 0}])

    def test_result_reports_the_patch_the_worker_checked(self):
        """D2: a coordinator reading execution_result sees the patch."""
        self.brief.write_text("patch", encoding="utf-8")
        queued = self._submit()
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "complete", result)
        harness_dir = (self.queue.root / queued["job_id"] / "harness").resolve()
        body = b"diff --git a/x b/x\n"
        self.assertEqual(result["patch"], {
            "path": str(harness_dir / "changes.patch"), "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest()})
        for permission in ("permission_to_apply", "permission_to_commit",
                           "permission_to_merge", "permission_to_push"):
            self.assertIs(result[permission], False)

    def test_a_failed_check_says_which_one_and_where_its_log_is(self):
        text = self.harness.read_text(encoding="utf-8")
        self.harness.write_text(text.replace(
            "time.sleep(a.timeout * 0.8)\n",
            "job = a.tasks_dir / 'job'; job.mkdir(); (job / 'verify-1.stderr').write_text('')\n"
            "(job / 'verify-2.stderr').write_text('No module named x'); (job / 'verify-2.stdout').write_text('')\n"
            "print(json.dumps({'ok': False, 'status': 'verification_failed', 'verification': [\n"
            "    {'argv': json.loads(c), 'returncode': n} for n, c in enumerate(a.verify_json)]})); raise SystemExit(3)\n"),
            encoding="utf-8")
        queued = self._submit(verify_argv=[["git", "diff", "--check"], ["git", "diff", "--check", "a b.py"]])
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual((result["state"], result["error"]), ("failed", "verification_failed"), result)
        self.assertIn("1 of 2 checks failed", result["error_detail"])
        self.assertNotIn("patch was kept", result["error_detail"])
        log = self.queue.root / queued["job_id"] / "harness" / "job" / "verify-2.stderr"
        self.assertEqual(result["failed_checks"], [
            {"command": "git diff --check 'a b.py'", "exit_code": 1, "logs": [str(log)]}])
        platform_support.require_symlinks(self)
        outside = self.root / "another-job.txt"
        outside.write_text("someone else's")
        log.unlink()
        log.symlink_to(outside)
        (log.parent.parent / "linked").symlink_to(self.root, target_is_directory=True)
        (self.root / "verify-2.stdout").write_text("someone else's")
        self.assertEqual(self.queue.result(queued["job_id"])["failed_checks"][0]["logs"], [])
        # Nor when the whole folder leads somewhere else.
        log.unlink()
        log.write_text("moved")
        moved = self.root / "moved"
        log.parent.parent.rename(moved)
        log.parent.parent.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.queue.result(queued["job_id"])["failed_checks"][0]["logs"], [])

    def test_a_job_without_a_patch_reports_none(self):
        queued = self._submit()
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "complete")
        self.assertNotIn("patch", result)
        self.assertNotIn("patch_path", result["harness"])

    def test_a_patch_the_worker_cannot_vouch_for_fails_the_job(self):
        for mode, error in (("patch-outside", "patch_outside_job"),
                            ("patch-symlink", "patch_outside_job"),
                            ("patch-missing", "patch_outside_job"),
                            ("patch-fifo", "patch_outside_job"),
                            ("patch-badhash", "patch_hash_mismatch"),
                            ("patch-nohash", "patch_hash_mismatch"),
                            ("patch-shorthash", "patch_hash_mismatch"),
                            ("patch-upperhash", "patch_hash_mismatch"),
                            ("patch-numhash", "patch_hash_mismatch"),
                            ("patch-unreadable", "patch_unreadable")):
            with self.subTest(mode=mode):
                self.brief.write_text(mode, encoding="utf-8")
                outside = self.root / "outside.patch"
                if outside.exists():
                    outside.unlink()
                queued = self._submit()
                self.queue.run_once("worker-1")
                result = self.queue.result(queued["job_id"])
                self.assertEqual(result["state"], "failed", result)
                self.assertEqual(result["error_detail"], error)
                self.assertNotIn("patch", result)

    def test_a_patch_over_the_cap_fails_the_job(self):
        self.brief.write_text("patch", encoding="utf-8")
        with mock.patch("agent_bridge.orchestration.execution_queue.MAX_PATCH_BYTES", 8):
            queued = self._submit()
            self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "failed", result)
        self.assertEqual(result["error_detail"], "patch_too_large")
        self.assertNotIn("patch", result)

    def test_a_failed_job_keeps_its_own_error_and_still_shows_a_checked_patch(self):
        for mode, reported in (("patch-vfail", True), ("patch-vfail-badhash", False),
                               ("patch-vfail-unreadable", False)):
            with self.subTest(mode=mode):
                self.brief.write_text(mode, encoding="utf-8")
                queued = self._submit()
                self.queue.run_once("worker-1")
                result = self.queue.result(queued["job_id"])
                self.assertEqual(result["state"], "failed", result)
                self.assertEqual(result["harness"]["harness_status"], "verification_failed")
                self.assertEqual("patch" in result, reported)

    def test_malformed_or_review_exception_id_is_refused_at_submit(self):
        for extra in ({"exception_id": "../x"}, {"exception_id": ""},
                      {"exception_id": "exc-1", "kind": "review"}):
            with self.subTest(extra=extra), self.assertRaises(ExecutionAdmissionError) as caught:
                self._submit(**extra)
            self.assertEqual(str(caught.exception), "exception_id_invalid")

    def test_near_generation_limit_then_two_checks_finishes_with_explicit_deadlines(self):
        queued = self._submit()
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "complete")
        observed = self.queue.root / queued["job_id"] / "harness" / "observed-deadlines.json"
        self.assertEqual(json.loads(observed.read_text()),
                         {"generation": 1.0, "verification": 1.0,
                          "cleanup": 1.0, "checks": 2})

    def test_a_request_queued_before_the_deadline_contract_still_runs(self):
        queued = self._submit()
        path = self.queue.root / queued["job_id"] / "request.json"
        request = json.loads(path.read_text())
        for key in ("verify_timeout_seconds", "cleanup_timeout_seconds",
                    "total_timeout_seconds"):
            del request[key]
        path.write_text(json.dumps(request), encoding="utf-8")
        self.queue.run_once("worker-1")
        self.assertEqual(self.queue.result(queued["job_id"])["state"], "complete")
        observed = self.queue.root / queued["job_id"] / "harness" / "observed-deadlines.json"
        self.assertEqual(json.loads(observed.read_text())["verification"], 300.0)

    def test_a_partial_deadline_contract_is_refused(self):
        queued = self._submit()
        path = self.queue.root / queued["job_id"] / "request.json"
        request = json.loads(path.read_text())
        del request["total_timeout_seconds"]
        path.write_text(json.dumps(request), encoding="utf-8")
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error_detail"], "execution_deadline_invalid")

    def test_verification_past_its_own_deadline_is_killed_and_recorded_failed(self):
        self.brief.write_text("late", encoding="utf-8")
        queued = self._submit()
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["harness"]["harness_status"], "failed")
        self.assertEqual(result["harness"]["error_detail"], "verification command timed out")

    def test_chatty_harness_is_file_capped_and_refused(self):
        self.brief.write_text("chatty", encoding="utf-8")
        self.queue.executor = SubprocessHarnessExecutor(Harnesses(
            codex=self.harness, claude=self.harness, python=Path(sys.executable)),
            capture_limit_bytes=1024)
        queued = self._submit()
        self.queue.run_once("worker-1")
        result = self.queue.result(queued["job_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error_detail"], "execution_harness_output_overflow")
        job_dir = self.queue.root / queued["job_id"]
        capture = json.loads((job_dir / "harness.capture.json").read_text())
        self.assertTrue(capture["stdout_overflow"])
        self.assertEqual(capture["stdout_bytes"], 1024)
        stdout_path = job_dir / "harness.stdout"
        self.assertEqual(len(stdout_path.read_bytes()), 1024)
        self.assertEqual(stat.S_IMODE(stdout_path.stat().st_mode), 0o600)
        self.assertEqual(capture["stdout_sha256"], hashlib.sha256(
            stdout_path.read_bytes()).hexdigest())


@unittest.skipUnless(os.name == "posix", "review worker is POSIX only")
class ClaudeReviewExecutorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.job = root / "job"
        self.job.mkdir()
        self.harness = root / "claude_review.py"
        self.harness.touch()
        self.store = root / "claude-store"
        self.executable = root / "claude"
        self.request = {
            "kind": "review", "provider": "claude", "classification": "synthetic",
            "author_provider": "codex", "base": "a" * 40, "head": "b" * 40,
            "brief": str(root / "brief.md"), "repo": str(root), "model": "sonnet",
            "effort": "high", "verify_argv": [], "timeout_seconds": 60,
        }

    def executor(self, store, review=None):
        return SubprocessHarnessExecutor(Harnesses(
            codex=self.harness, claude=self.harness, python=Path(sys.executable),
            claude_review=review, claude_config_dir=store, provider_executable=lambda _: str(self.executable)))

    def test_review_argv_selects_the_dedicated_harness_store_and_slot(self):
        stopped = RuntimeError("stop before spawn")
        claim = SimpleNamespace(receipt={"provider_slot": 1})
        with (
            mock.patch.object(execution_queue.claude_config, "is_ready", return_value=True) as ready,
            mock.patch.object(execution_queue.slot_home, "prepare", return_value=self.store) as prepare,
            mock.patch.object(execution_queue.rulebook_attach, "build", return_value=("", {"attached": False})),
            mock.patch.object(execution_queue, "_make_scratch", return_value=self.job),
        ):
            executor = self.executor(self.store, self.harness)
            with mock.patch.object(executor, "_spawn", side_effect=stopped) as spawn:
                with self.assertRaisesRegex(RuntimeError, "stop before spawn"):
                    executor(self.request, self.job, claim=claim)
        prepare.assert_called_once_with("claude", 1)
        ready.assert_called_with(self.store, home=self.store)
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[:4], [sys.executable, "-P", str(self.harness), "run"])
        self.assertEqual(argv[4:], [
            self.request["brief"], "--repo", self.request["repo"], "--base", self.request["base"], "--head", self.request["head"],
            "--classification", "synthetic", "--author-provider", "codex", "--reviewer-provider", "claude",
            "--model", "sonnet", "--reasoning-effort", "high", "--tasks-dir", str(self.job / "harness"),
            "--dispatch-record", str(self.job / "request.json"), "--timeout", "60", "--claude-bin",
            str(self.executable), "--claude-config-dir", str(self.store),
        ])
        self.assertEqual(spawn.call_args.kwargs["env"][execution_queue.slot_home.SLOT_ENV], "1")

    def test_missing_review_harness_does_not_run_claude_task(self):
        with mock.patch.object(execution_queue.claude_config, "is_ready", return_value=True):
            executor = self.executor(self.store)
            with mock.patch.object(executor, "_spawn") as spawn:
                with self.assertRaisesRegex(ExecutionAdmissionError, "review_harness_unavailable"):
                    executor(self.request, self.job)
            spawn.assert_not_called()

    def test_no_shared_configuration_or_client_work_at_launch(self):
        executor = self.executor(None, self.harness)
        with mock.patch.object(executor, "_spawn") as spawn:
            with self.assertRaisesRegex(ExecutionAdmissionError, "claude_config_dir_unavailable"):
                executor(self.request, self.job)
            with self.assertRaisesRegex(ExecutionAdmissionError, "claude_review_classification_not_eligible"):
                executor({**self.request, "classification": "client_derived"}, self.job)
            with self.assertRaisesRegex(ExecutionAdmissionError, "review_direction_invalid"):
                executor({**self.request, "author_provider": "claude"}, self.job)
            with self.assertRaisesRegex(ExecutionAdmissionError, "review_verify_argv_forbidden"):
                executor({**self.request, "verify_argv": [["git", "status"]]}, self.job)
        spawn.assert_not_called()


class HarnessVerdictTests(unittest.TestCase):
    """A zero exit code is not a verified task."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        cleanup_temporary_directory(
            self.temp, worker_names=("orchestration-local-worker",))

    def _made(self, **extra):
        outcome = {"returncode": 0, "harness_ok": True,
                   "harness_status": "complete"}
        outcome.update(extra)
        return outcome

    def test_a_clean_run_succeeds(self):
        self.assertTrue(outcome_is_success(self._made()))

    def test_a_verification_failure_that_exited_zero_is_not_a_success(self):
        self.assertFalse(outcome_is_success(self._made(
            harness_ok=False, harness_status="verification_failed")))

    def test_a_no_patch_outcome_is_not_a_success(self):
        self.assertFalse(outcome_is_success(self._made(
            returncode=3, harness_ok=False, harness_status="no_patch")))

    def test_a_no_patch_harness_line_is_a_distinct_non_success(self):
        summary = _harness_summary(
            b'{"ok": false, "status": "no_patch", "error": "NoPatchError", '
            b'"error_detail": "provider reported success but produced no patch"}\n')
        self.assertEqual(summary["harness_status"], "no_patch")
        self.assertEqual(summary["harness_verdict"], "read")
        self.assertFalse(summary["harness_ok"])
        self.assertFalse(outcome_is_success({"returncode": 3, **summary}))

    def test_a_harness_that_said_ok_but_did_not_complete_is_not_a_success(self):
        self.assertFalse(outcome_is_success(self._made(
            harness_status="verification_failed")))

    def test_a_nonzero_exit_is_not_a_success_whatever_the_receipt_said(self):
        self.assertFalse(outcome_is_success(self._made(returncode=1)))

    def test_an_outcome_with_no_verdict_at_all_is_not_a_success(self):
        self.assertFalse(outcome_is_success({"returncode": 0}))

    def test_an_unparseable_final_line_is_not_a_success(self):
        summary = _harness_summary(b"not json\n")
        self.assertEqual(summary["harness_verdict"], "receipt_unparseable")
        self.assertFalse(outcome_is_success({"returncode": 0, **summary}))

    def test_no_output_at_all_is_not_a_success(self):
        summary = _harness_summary(b"")
        self.assertEqual(summary["harness_verdict"], "receipt_absent")
        self.assertFalse(outcome_is_success({"returncode": 0, **summary}))

    def test_the_verdict_is_read_from_the_last_line_not_the_first(self):
        stdout = (b'{"ok": true, "status": "complete"}\n'
                  b'{"ok": false, "status": "verification_failed"}\n')
        summary = _harness_summary(stdout)
        self.assertEqual(summary["harness_status"], "verification_failed")
        self.assertFalse(summary["harness_ok"])

    def test_a_final_receipt_larger_than_the_old_diagnostic_tail_is_read_whole(self):
        receipt = json.dumps({"ok": True, "status": "complete",
                              "source_before": "? dirty-file\n" * 6000,
                              "source_after": "? more-dirty-file\n" * 6000}).encode()
        self.assertGreater(len(receipt), 64 * 1024)
        path = self.root / "large-harness.stdout"
        path.write_bytes(b"progress\n" + receipt + b"\n")
        summary = _harness_summary_file(path)
        self.assertEqual(summary["harness_status"], "complete")
        self.assertTrue(summary["harness_ok"])

    def test_a_json_array_is_refused_rather_than_indexed(self):
        self.assertEqual(_harness_summary(b'["complete"]')["harness_verdict"],
                         "receipt_not_an_object")

    def test_a_harness_refusal_line_is_a_failure_with_its_reason(self):
        # Exactly what the live harness printed for job d8e5763d, plus the
        # detail the harness now adds.
        summary = _harness_summary(
            b'{"error": "TaskError", "error_detail": "Python verification is limited '
            b'to python -m pytest or python -m unittest", "ok": false}\n')
        self.assertEqual(summary["harness_status"], "failed")
        self.assertEqual(summary["harness_verdict"], "read_failure")
        self.assertEqual(summary["error"], "TaskError")
        self.assertTrue(summary["error_detail"].startswith("Python verification"))
        self.assertFalse(outcome_is_success({"returncode": 1, **summary}))
        self.assertFalse(outcome_is_success({"returncode": 0, **summary}))

    def test_a_failure_line_without_an_error_is_still_unknown(self):
        self.assertEqual(_harness_summary(b'{"ok": false}')["harness_verdict"],
                         "receipt_status_unknown")
        self.assertEqual(_harness_summary(b'{"ok": true}')["harness_verdict"],
                         "receipt_status_unknown")

    def test_diagnostics_are_bounded_and_printable(self):
        line = json.dumps({"ok": False, "error": "TaskError",
                           "error_detail": "x\x1b[31m" + "y" * 2000}).encode()
        summary = _harness_summary(line)
        self.assertEqual(len(summary["error_detail"]), 512)
        self.assertNotIn("\x1b", summary["error_detail"])
        self.assertEqual(_harness_summary(b'{"ok": false, "error": 7}')["harness_verdict"],
                         "receipt_status_unknown")

    def test_a_status_line_keeps_its_diagnostics(self):
        summary = _harness_summary(
            b'{"ok": false, "status": "failed", "error": "OSError", '
            b'"error_detail": "codex login status: not logged in"}')
        self.assertEqual(summary["harness_verdict"], "read")
        self.assertEqual(summary["error_detail"], "codex login status: not logged in")


class ExecutionDispatchClassificationTests(unittest.TestCase):
    """execution_dispatch (mcp.py) derives classification from the operator's
    routing-policy.json, never from the caller's own argument.

    A confirmed adversarial-review finding: the handler used to forward
    args["classification"] straight to execution.submit(), whose own check
    only validates that the string is a member of a fixed set, not that it
    is the actual classification of the repository being dispatched. A
    caller could declare "synthetic" for a repository the operator actually
    classified internal_nonclient (or one the operator never classified at
    all) and dispatch it to a peer's cloud CLI anyway. The same gap that
    made ``capacity_observe`` a removed tool (mcp.py's own module docstring:
    "an authorized source" meant whatever the model typed) applied here too.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        make_git_repo(self.repo)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Synthetic implementation brief", encoding="utf-8")
        self.fake = FakeExecutor()
        self.queue = ExecutionQueue(self.root / "queue", self.fake, clock=lambda: 100.0,
                                    model_reserved=reserve_nothing)
        self.state_root = self.root / "state"

    def tearDown(self):
        cleanup_temporary_directory(
            self.temp, worker_names=("orchestration-local-worker",))

    def write_policy(self, **document):
        path = Path(autoroute.policy_path(str(self.state_root)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "repos": {}, **document}), encoding="utf-8")

    def dispatch(self, *, caller="claude", provider="codex", classification="synthetic",
                item_id="item-1", owner_id="owner-1", model="sonnet", dispatch_at=100.0):
        now = [100.0]
        router = StageRouter(self.root / "capacity.sqlite3", clock=lambda: now[0])
        router.observe_capacity(CapacityObservation(
            route=provider, observed_at=100.0, fresh_until=200.0, available=True,
            source="test"), trusted=True)
        registered = router.register(item_id, "implement", allowed_routes=[provider])
        owned = router.assign(item_id, "implement", owner_id=owner_id, lease_seconds=60,
                              expected_revision=registered["revision"])
        service = LocalService(self.root / "local")
        server = Server(caller, service, router, execution=self.queue, interval=0.01,
                        state_root=str(self.state_root))
        now[0] = dispatch_at
        return server.tools["execution_dispatch"]["handler"]({
            "provider": provider, "repo": str(self.repo), "brief": str(self.brief),
            "base": "HEAD", "classification": classification, "model": model,
            "effort": "medium", "verify_argv": [["pytest", "-q"]], "item_id": item_id,
            "stage": "implement", "owner_id": owner_id, "stage_revision": owned["revision"]})

    def test_dispatch_reports_wait_and_refuses_an_expired_lease(self):
        self.write_policy(repos={str(self.repo): {
            "classification": "synthetic", "allowed_routes": ["claude", "codex"]}})
        result = self.dispatch()
        self.assertTrue(result["ok"], result)
        self.assertEqual({field: result[field] for field in
                          ("wait_reason", "lane_position", "running_ahead", "queued_ahead", "wait_seconds")},
                         {"wait_reason": "worker_not_running", "lane_position": 1,
                          "running_ahead": 0, "queued_ahead": 0, "wait_seconds": 0})
        self.assertEqual(self.dispatch(item_id="expired", dispatch_at=161),
                         {"ok": False, "error": "execution_stage_binding_invalid"})

    def test_the_callers_classification_claim_is_ignored_not_forwarded(self):
        # The policy says internal_nonclient; the caller claims synthetic.
        # The dispatched job must carry the policy's truth, not the claim.
        self.write_policy(repos={str(self.repo): {
            "classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}})
        result = self.dispatch(classification="synthetic")
        self.assertTrue(result["ok"], result)
        self.queue.run_once("worker-1")
        receipt = self.queue.result(result["job_id"])
        self.assertEqual(receipt["classification"], "internal_nonclient")

    def test_an_unclassified_repository_is_refused_however_the_caller_labels_it(self):
        # No policy entry for this repo at all: the operator never admitted
        # it for any route. The caller's own claim of "synthetic" (a value
        # that would otherwise sail through execution.submit's fixed-set
        # check) must not be enough on its own.
        self.write_policy()
        result = self.dispatch(classification="synthetic")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "execution_dispatch_refused:classification_not_eligible_for_route")

    def test_a_route_the_policy_does_not_admit_is_refused(self):
        self.write_policy(repos={str(self.repo): {
            "classification": "public", "allowed_routes": ["claude"]}})
        result = self.dispatch(provider="codex", classification="public")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "execution_dispatch_refused:classification_not_eligible_for_route")

    def test_a_reserved_model_runs_when_the_request_names_it(self):
        """Reserved means saved for when it is needed, not forbidden."""
        self.write_policy(
            repos={str(self.repo): {"classification": "synthetic",
                                    "allowed_routes": ["claude", "codex"]}},
            reserved_models=["astra", "fable"])
        result = self.dispatch(model="gpt-6-astra")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["model"], result["model_selection"]), ("gpt-6-astra", "caller_pinned"))

    def test_an_unreserved_model_still_dispatches(self):
        self.write_policy(
            repos={str(self.repo): {"classification": "synthetic",
                                    "allowed_routes": ["claude", "codex"]}},
            reserved_models=["astra", "fable"])
        result = self.dispatch(model="gpt-5.6-terra")
        self.assertTrue(result["ok"], result)

    def test_no_reservations_means_no_refusals(self):
        """An existing policy file with no reserved_models keeps behaving
        exactly as it did before the field existed."""
        self.write_policy(repos={str(self.repo): {
            "classification": "synthetic", "allowed_routes": ["claude", "codex"]}})
        self.assertTrue(self.dispatch(model="gpt-6-astra")["ok"])

    def test_route_classifications_is_enforced_live_at_dispatch_too(self):
        # Not just at the earlier routing decision: dispatch re-derives and
        # re-checks against the operator's policy for itself.
        self.write_policy(
            repos={str(self.repo): {"classification": "internal_nonclient",
                                    "allowed_routes": ["claude", "codex"]}},
            route_classifications={"codex": ["public"]})
        result = self.dispatch(provider="codex", classification="internal_nonclient")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "execution_dispatch_refused:classification_not_eligible_for_route")

    def test_an_unreadable_policy_is_refused_cleanly_not_left_to_crash(self):
        # A confirmed adversarial-review finding: autoroute.load_policy
        # raises a plain OSError, not autoroute.PolicyError, when the policy
        # path exists but cannot be opened as a file (chmod 000, or, as
        # here, a directory sitting where the policy file belongs) --
        # autoroute.py's own open() call only catches FileNotFoundError,
        # since an absent file is the retain-everything default, not an
        # error. The handler used to catch only autoroute.PolicyError around
        # this call, so the OSError escaped uncaught; called directly here
        # (bypassing server.py's own blanket except Exception -> internal
        # error), an uncaught OSError would fail this test with a real
        # exception instead of the clean refusal asserted below.
        policy_path = Path(autoroute.policy_path(str(self.state_root)))
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.mkdir()
        result = self.dispatch(classification="synthetic")
        self.assertFalse(result["ok"])
        self.assertTrue(
            result["error"].startswith("execution_dispatch_refused:policy_unreadable:"),
            result["error"])

    def test_no_state_root_refuses_rather_than_trusting_the_caller(self):
        router = StageRouter(self.root / "capacity.sqlite3", clock=lambda: 100.0)
        router.observe_capacity(CapacityObservation(
            route="codex", observed_at=100.0, fresh_until=200.0, available=True,
            source="test"), trusted=True)
        registered = router.register("item-1", "implement", allowed_routes=["codex"])
        owned = router.assign("item-1", "implement", owner_id="owner-1", lease_seconds=60,
                              expected_revision=registered["revision"])
        service = LocalService(self.root / "local")
        server = Server("claude", service, router, execution=self.queue, interval=0.01)
        result = server.tools["execution_dispatch"]["handler"]({
            "provider": "codex", "repo": str(self.repo), "brief": str(self.brief),
            "base": "HEAD", "classification": "synthetic", "model": "sonnet",
            "effort": "medium", "verify_argv": [["pytest", "-q"]], "item_id": "item-1",
            "stage": "implement", "owner_id": "owner-1", "stage_revision": owned["revision"]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "execution_dispatch_unavailable:no_state_root")


class WindowsDispatchTests(unittest.TestCase):
    """Both build requests refuse on Windows before anything is read or queued."""

    def test_dispatch_and_review_refuse_with_one_plain_sentence(self):
        execution = mock.MagicMock()
        router = mock.MagicMock()
        tools = mcp.build_tools("claude", router, mock.MagicMock(), None,
                                execution=execution, state_root="unused")
        for name in ("execution_dispatch", "review_dispatch"):
            with self.subTest(name), \
                 mock.patch.object(delegation, "is_windows", return_value=True):
                self.assertEqual(tools[name]["handler"]({"provider": "codex"}), {
                    "ok": False,
                    "error": "Building isn't available on Windows, but asking another model works."})
        execution.submit.assert_not_called()
        router.require_live_execution_binding.assert_not_called()

    def test_the_platform_check_reads_the_platform(self):
        real = _REAL_IS_WINDOWS
        self.assertTrue(real("win32"))
        self.assertFalse(real("darwin"))
        self.assertFalse(real("linux"))


class ExplicitProjectAccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.state = self.root / "state"
        self.policy_file = Path(autoroute.policy_path(str(self.state)))
        self.policy_file.parent.mkdir(parents=True)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Synthetic implementation brief", encoding="utf-8")
        self.queue = ExecutionQueue(self.root / "queue", None, model_reserved=reserve_nothing,
                                    state_root=str(self.state))
        self.enterContext(mock.patch.object(gemini_sessions, "check_active_conflict", return_value=None))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "USERPROFILE": str(self.root),
            operator_settings.STATE_ENV: str(self.root / "settings")}))

    def git(self, repo, *args):
        return subprocess.run(["git", *args], cwd=repo, check=True, env=git_env(),
                              capture_output=True, text=True).stdout.strip()

    def link(self, repo, target):
        self.git(repo, "worktree", "add", "--quiet", "--detach", str(target))
        return target

    def entry(self, classification="synthetic", routes=("claude", "codex", "gemini")):
        return {"classification": classification, "allowed_routes": list(routes)}

    def folder(self, path=None, **entry):
        return {"path": str(self.projects if path is None else path), **self.entry(**entry)}

    def write_policy(self, **entries):
        self.policy_file.write_text(json.dumps({"version": 1, **entries}), encoding="utf-8")
        return autoroute.load_policy(str(self.state))

    def check_dispatch(self, checkout, *, classification="synthetic", reason=None):
        for provider in ("claude", "codex", "gemini"):
            caller = "codex" if provider == "claude" else "claude"
            current = {"state": "owned", "owner_id": "owner", "owner_route": provider,
                       "revision": 1, "author_route": caller,
                       "item_id": "item", "stage": "implement"}
            router = SimpleNamespace(get=lambda *_: current, require_execution_presence=lambda _: None,
                                     require_live_execution_binding=lambda *_, **__: current,
                                     clock=lambda: 100.0)
            local = SimpleNamespace(allowed_task_types=(), backend_id="fixture")
            tools = mcp.build_tools(caller, router, local, None, execution=self.queue,
                                    state_root=str(self.state))
            kinds = ("execution",) if provider == "claude" else ("execution", "review")
            for kind in kinds:
                with self.subTest(checkout=checkout.name, provider=provider, kind=kind):
                    args = dict(provider=provider, repo=str(checkout), brief=str(self.brief),
                                base="HEAD", model="pro", effort="medium",
                                item_id="item", stage=kind, owner_id="owner", stage_revision=1)
                    if kind == "review":
                        args["head"] = "HEAD"
                    else:
                        args["verify_argv"] = [["git", "diff", "--check"]]
                    response = tools[f"{kind}_dispatch"]["handler"](args)
                    direct = {**args, "caller": caller, "classification": classification,
                              "kind": kind, "check_active_sessions": False}
                    if kind == "review":
                        direct["author_provider"] = caller
                    if reason is None:
                        self.assertTrue(response["ok"], response)
                        queued = self.queue.submit(**direct)
                        self.assertEqual(queued["state"], "queued")
                        request = self.queue.root / response["job_id"] / "request.json"
                        self.assertEqual(json.loads(request.read_bytes())["classification"], classification)
                    else:
                        self.assertEqual(response["error"],
                                         f"{kind}_dispatch_refused:classification_not_eligible_for_route")
                        self.assertEqual(response["reason"], reason)
                        self.assertTrue(response["hint"])
                        self.assertEqual(response["hint"].splitlines(), [response["hint"]])
                        self.assertNotIn(str(self.root), response["hint"])
                        with self.assertRaisesRegex(ExecutionAdmissionError, "^classification_not_eligible$") as error:
                            self.queue.submit(**direct)
                        self.assertEqual(error.exception.project_refusal,
                                         {key: response[key] for key in ("reason", "hint")})

    def test_one_yes_lets_a_new_project_through_and_taking_it_back_stops_queued_work(self):
        repo = make_git_repo(self.projects / "new")
        self.write_policy(repos={})
        self.check_dispatch(repo, classification="internal_nonclient", reason="project_not_listed")
        seen = one_yes.project_request(str(self.state), str(repo))["seen"]
        one_yes.approve_project(str(self.state), str(repo), "own", seen=seen, approval_ref="test")
        self.check_dispatch(repo, classification="internal_nonclient")
        request = json.loads(next(self.queue.root.glob("*/request.json")).read_bytes())
        self.queue._recheck_project_access(request)
        self.assertTrue(one_yes.forget_project(str(self.state), str(repo)))
        with self.assertRaisesRegex(ExecutionAdmissionError, "^project_access_changed$"):
            self.queue._recheck_project_access(request)

    def test_main_entry_grants_explicit_routes_and_leaves_automatic_routing_local_only(self):
        repo = make_git_repo(self.projects / "main")
        linked = self.link(repo, self.root / "linked")
        policy = self.write_policy(repos={str(repo): self.entry(
            routes=("claude", "codex", "gemini", "local"))})
        self.assertEqual(policy.for_explicit_repo(str(linked)).rule, "main_checkout")
        self.check_dispatch(linked)
        self.assertEqual(policy.for_repo(str(linked)).allowed_routes, ("local",))
        signal = autoroute.Signal(client="claude", repo=str(linked))
        decision = autoroute.decide(signal, policy, fresh_routes=frozenset({"codex", "gemini"}),
                                    load=autoroute.Load(0, True))
        self.assertEqual(decision.route, autoroute.RETAIN)

        unlisted = make_git_repo(self.projects / "unlisted")

        def judge(state, checkout, extra):
            root = self.root / state
            policy_path = Path(autoroute.policy_path(str(root)))
            policy_path.parent.mkdir(parents=True)
            policy_path.write_text(json.dumps({"version": 1, "declared_available": ["codex"], "repos": {
                str(repo): self.entry()}, **extra}), encoding="utf-8")
            capacity = str(root / "capacity.sqlite3")
            StageRouter(capacity)
            result = gate.judge(
                "claude", "Edit", {"file_path": str(checkout / "tracked.txt")}, str(checkout),
                state_root=str(root), capacity_db=capacity,
                decide=lambda path, task: autodecide.ensure_decision(
                    client="claude", repo=path, state_root=str(root), capacity_db=capacity,
                    task_type=task, load=autoroute.Load(0, True)))
            return result.permission, result.code

        # Codex is available here, so a checkout that may be handed over is.
        self.assertEqual(judge("main", repo, {})[0], "deny")
        for name, checkout in (("linked", linked), ("unlisted", unlisted)):
            before = judge(name, checkout, {})
            self.assertEqual(before[0], "allow")
            self.assertEqual(judge(f"{name}-folder", checkout, {"repo_roots": [self.folder()]}), before)

    def test_folder_depth_longest_match_boundaries_and_exact_precedence(self):
        shallow = make_git_repo(self.projects / "shallow")
        group = self.projects / "team"
        (group / "nested").mkdir(parents=True)
        deep = make_git_repo(group / "nested" / "deep")
        sibling = make_git_repo(self.root / "projects-old")
        make_git_repo(self.projects)
        policy = self.write_policy(repo_roots=[self.folder(), self.folder(group, classification="public")])
        self.assertEqual(policy.for_explicit_repo(str(deep)).rule, "folder_rule")
        self.check_dispatch(shallow)
        self.check_dispatch(deep, classification="public")
        self.check_dispatch(sibling, reason="project_not_listed")
        self.check_dispatch(self.projects, reason="project_not_listed")
        for routes in (("local",), ()):
            self.write_policy(repo_roots=[self.folder()], repos={str(shallow): self.entry(routes=routes)})
            self.check_dispatch(shallow, reason="route_not_allowed_for_project")

    def test_folder_checks_main_checkout_location(self):
        inside = make_git_repo(self.projects / "inside")
        outside = make_git_repo(self.root / "outside")
        outward = self.link(inside, self.root / "outward")
        inward = self.link(outside, self.projects / "inward")
        self.write_policy(repo_roots=[self.folder()])
        self.check_dispatch(outward)
        self.check_dispatch(inward, reason="project_not_listed")

    def test_symlink_from_folder_to_outside_project_does_not_match(self):
        outside = make_git_repo(self.root / "outside")
        alias = self.projects / "alias"
        try:
            alias.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks unavailable: {exc.winerror if os.name == 'nt' else exc.errno}")
        self.write_policy(repo_roots=[self.folder()])
        self.check_dispatch(alias, reason="project_not_listed")

    def test_forged_and_unregistered_gitfiles_are_refused_at_dispatch(self):
        main = make_git_repo(self.root / "main")
        linked = self.link(main, self.root / "linked")
        self.write_policy(repos={str(main): self.entry()}, repo_roots=[self.folder()])
        for name, marker in (("forged", (linked / ".git").read_text(encoding="utf-8")),
                             ("unregistered", f"gitdir: {main / '.git' / 'worktrees' / 'absent'}\n")):
            checkout = self.projects / name
            checkout.mkdir()
            (checkout / ".git").write_text(marker, encoding="utf-8")
            self.check_dispatch(checkout, reason="project_not_listed")

    def test_client_derived_floor_applies_to_folder_and_exact_worktree(self):
        repo = make_git_repo(self.projects / "main")
        linked = self.link(repo, self.root / "linked")
        reason = "classification_not_allowed_for_route"
        self.write_policy(repo_roots=[self.folder(classification="client_derived")])
        self.check_dispatch(linked, classification="client_derived", reason=reason)
        policy = self.write_policy(
            repos={str(repo): self.entry("client_derived"), str(linked): self.entry()},
            repo_roots=[self.folder()])
        self.assertEqual(policy.for_explicit_repo(str(linked)).entry.classification, "client_derived")
        self.check_dispatch(linked, reason=reason)

    def test_client_derived_folder_covers_a_listed_worktree_of_its_project(self):
        repo = make_git_repo(self.projects / "main")
        linked = self.link(repo, self.root / "linked")
        policy = self.write_policy(repos={str(linked): self.entry()},
                                   repo_roots=[self.folder(classification="client_derived")])
        self.assertEqual(policy.for_explicit_repo(str(linked)).entry.classification, "client_derived")
        self.check_dispatch(linked, reason="classification_not_allowed_for_route")

    def test_a_worktree_is_not_client_work_only_when_its_main_checkout_is_listed_so(self):
        client = make_git_repo(self.projects / "client")
        plain = make_git_repo(self.projects / "plain")
        nested = make_git_repo(client / "nested")
        cases = (
            ("listed the same", plain, {str(plain): self.entry()}, [], "synthetic"),
            ("listed the same, inside a client folder", plain, {str(plain): self.entry()},
             [self.folder(classification="client_derived")], "synthetic"),
            ("listed as stricter", plain, {str(plain): self.entry("internal_nonclient")}, [], "internal_nonclient"),
            ("listed as client work", plain, {str(plain): self.entry("client_derived")}, [], "client_derived"),
            ("listed with no classification", plain, {str(plain): {"allowed_routes": []}}, [], "client_derived"),
            ("not listed", plain, {}, [], "client_derived"),
            ("only a folder rule", plain, {}, [self.folder()], "client_derived"),
            ("not listed, inside a client project", nested, {str(client): self.entry("client_derived")}, [],
             "client_derived"),
        )
        for number, (name, main, repos, roots, wanted) in enumerate(cases):
            linked = self.link(main, self.root / f"linked-{number}")
            policy = self.write_policy(repos={**repos, str(linked): self.entry()}, repo_roots=roots)
            with self.subTest(name):
                self.assertEqual((policy.for_explicit_repo(str(linked)).entry.classification,
                                  policy.for_repo(str(linked)).classification), (wanted, wanted))

    def test_a_worktree_of_a_bare_repository_follows_that_repository(self):
        source = make_git_repo(self.root / "source")
        bare = self.projects / "acme.git"
        self.git(self.root, "clone", "--quiet", "--bare", str(source), str(bare))
        linked = self.link(bare, self.root / "linked")
        client = self.folder(classification="client_derived")
        for repos, roots, wanted in (
                ({}, [client], "client_derived"), ({}, [], "client_derived"),
                ({str(bare): self.entry("client_derived")}, [], "client_derived"),
                ({str(bare): self.entry()}, [], "synthetic")):
            policy = self.write_policy(repos={**repos, str(linked): self.entry()}, repo_roots=roots)
            with self.subTest(repos=len(repos), roots=len(roots), wanted=wanted):
                self.assertEqual((policy.for_explicit_repo(str(linked)).entry.classification,
                                  policy.for_repo(str(linked)).classification), (wanted, wanted))

    def test_a_listed_checkout_whose_project_cannot_be_told_is_client_work(self):
        source = make_git_repo(self.root / "source")
        parent = make_git_repo(self.root / "parent")
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), "sub")
        apart = self.root / "apart"
        self.git(self.root, "clone", "--quiet", "--separate-git-dir", str(self.root / "data"),
                 str(source), str(apart))
        pointed = self.root / "pointed"
        pointed.mkdir()
        (pointed / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        borrowed = make_git_repo(self.root / "borrowed")
        (borrowed / ".git" / "commondir").write_text(str(source / ".git"), encoding="utf-8")
        everything = {str(path): self.entry() for path in (source, parent, parent / "sub")}
        for checkout in (self.link(parent / "sub", self.root / "of-submodule"), apart, pointed, borrowed):
            policy = self.write_policy(repos={**everything, str(checkout): self.entry()})
            with self.subTest(checkout=checkout.name):
                self.assertEqual(policy.for_repo(str(checkout)).classification, "client_derived")
                self.assertEqual(policy.for_explicit_repo(str(checkout)).rule, "none")

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", int)() == 0, "POSIX folder permissions")
    def test_a_listed_worktree_of_an_unreadable_project_is_client_work(self):
        closed = self.root / "closed"
        closed.mkdir()
        main = make_git_repo(closed / "main")
        linked = self.link(main, self.root / "linked")
        policy = self.write_policy(repos={str(main): self.entry(), str(linked): self.entry()})
        self.assertEqual(policy.for_repo(str(linked)).classification, "synthetic")
        self.addCleanup(closed.chmod, 0o700)
        closed.chmod(0)
        self.assertEqual(policy.for_repo(str(linked)).classification, "client_derived")

    def test_a_main_checkout_inside_its_own_worktree_is_still_client_work(self):
        import subprocess
        first = make_git_repo(self.projects / "first")
        linked = self.link(first, self.projects / "linked")
        main = linked / "main"
        first.rename(main)
        subprocess.run(["git", "-C", str(main), "worktree", "repair", str(linked)],
                       check=True, capture_output=True)
        policy = self.write_policy(repos={str(linked): self.entry()},
                                   repo_roots=[self.folder(classification="client_derived")])
        self.assertEqual((policy.for_explicit_repo(str(linked)).entry.classification,
                          policy.for_repo(str(linked)).classification),
                         ("client_derived", "client_derived"))

    def test_folder_rules_never_reach_automatic_routing(self):
        repo = make_git_repo(self.projects / "main")
        policy = self.write_policy(repo_roots=[self.folder()])
        self.assertEqual(policy.for_explicit_repo(str(repo)).rule, "folder_rule")
        self.assertEqual(policy.for_repo(str(repo)), policy.default)
        for listed, route in ((False, autoroute.RETAIN), (True, "codex")):
            policy = self.write_policy(repo_roots=[self.folder()],
                                       repos={str(repo): self.entry(routes=("codex",))} if listed else {})
            decision = autoroute.decide(autoroute.Signal(client="claude", repo=str(repo)), policy,
                                        fresh_routes=frozenset({"codex", "gemini"}),
                                        load=autoroute.Load(0, True))
            self.assertEqual(decision.route, route)

    def test_checkout_inside_a_restricted_one_gains_nothing_from_the_folder(self):
        outer = make_git_repo(self.projects / "outer")
        (outer / "group").mkdir()
        nested = make_git_repo(outer / "group" / "nested")
        deepest = make_git_repo(nested / "deepest")
        inward = self.link(make_git_repo(self.root / "outside"), self.projects / "inward")
        inside_link = make_git_repo(inward / "nested")
        folder = [self.folder()]
        for entry, reason in ((self.entry(routes=()), "route_not_allowed_for_project"),
                              (self.entry("client_derived"), "classification_not_allowed_for_route")):
            self.write_policy(repo_roots=folder, repos={str(outer): entry})
            for checkout in (nested, deepest):
                self.check_dispatch(checkout, reason=reason)
        self.write_policy(repo_roots=folder)
        self.check_dispatch(deepest)
        self.check_dispatch(inside_link, reason="project_not_listed")
        # The operator's own entry for the nested checkout still decides.
        self.write_policy(repo_roots=folder, repos={
            str(outer): self.entry(routes=()), str(nested): self.entry()})
        self.check_dispatch(nested)

    def test_other_letter_case_reaches_the_same_entry(self):
        (self.projects / "Clients").mkdir()
        repo = make_git_repo(self.projects / "Clients" / "Repo")
        other = self.projects / "clients" / "repo"
        if not other.is_dir():
            self.skipTest("this disk tells letter case apart")
        linked = self.link(repo, self.root / "Linked")
        folder = self.folder()
        self.write_policy(repo_roots=[folder])
        self.check_dispatch(other)
        for listed, asked in ((other, repo), (repo, other)):
            self.write_policy(repo_roots=[folder], repos={str(listed): self.entry(routes=())})
            self.check_dispatch(asked, reason="route_not_allowed_for_project")
            self.assertEqual(autoroute.load_policy(str(self.state)).for_repo(str(asked)).classification,
                             "synthetic")
        self.write_policy(repo_roots=[folder, self.folder(self.projects / "clients", routes=())])
        self.check_dispatch(repo, reason="route_not_allowed_for_project")
        self.write_policy(repos={str(other): self.entry("client_derived"),
                                 str(self.root / "linked"): self.entry()})
        self.check_dispatch(linked, reason="classification_not_allowed_for_route")
        with self.assertRaises(autoroute.PolicyError):
            self.write_policy(repo_roots=[folder, self.folder(self.root / "PROJECTS")])

    def test_spelling_that_disk_path_cannot_correct_still_matches(self):
        (self.projects / "Clients").mkdir()
        repo = make_git_repo(self.projects / "Clients" / "Repo")
        other = self.projects / "clients" / "repo"
        if not other.is_dir():
            self.skipTest("this disk tells letter case apart")
        with mock.patch.object(autoroute, "disk_path", os.path.realpath):
            self.write_policy(repo_roots=[self.folder(), self.folder(self.projects / "clients", routes=())])
            self.check_dispatch(repo, reason="route_not_allowed_for_project")
            self.write_policy(repo_roots=[self.folder()], repos={str(other): self.entry(routes=())})
            self.check_dispatch(repo, reason="route_not_allowed_for_project")

    @unittest.skipIf(os.name == "nt", "POSIX folder permissions")
    def test_a_folder_that_cannot_be_opened_still_matches(self):
        closed = self.projects / "Closed"
        closed.mkdir()
        repo = make_git_repo(closed / "Repo")
        self.addCleanup(closed.chmod, 0o700)
        closed.chmod(0o111)
        name = "closed" if (self.projects / "closed").is_dir() else "Closed"
        self.write_policy(repo_roots=[self.folder(), self.folder(self.projects / name, routes=())])
        self.check_dispatch(repo, reason="route_not_allowed_for_project")

    def test_two_entries_for_one_folder_allow_only_what_both_do(self):
        repo = make_git_repo(self.projects / "main")
        alias = self.root / "alias"
        try:
            alias.symlink_to(repo, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        strict, loose = self.entry("client_derived", ("codex",)), self.entry()
        for first, second in ((strict, loose), (loose, strict)):
            policy = self.write_policy(repos={str(repo): first, str(alias): second})
            self.assertEqual(policy.for_explicit_repo(str(repo)).entry,
                             autoroute.RepoPolicy("client_derived", ("codex",)))

    def test_worktree_of_an_ordinary_project_cannot_be_judged_by_itself(self):
        repo = make_git_repo(self.root / "main")
        linked = self.link(repo, self.root / "linked")
        self.write_policy(repos={str(repo): self.entry("client_derived"), str(linked): self.entry()})
        marker = linked / ".git"
        original = marker.read_text(encoding="utf-8")
        for spelling in (original, original.replace("/.git/", "/.GIT/"),
                         original.replace("/worktrees/", "/WORKTREES/")):
            # Git hides this file on Windows, which then refuses to recreate it.
            with marker.open("r+", encoding="utf-8") as handle:
                handle.write(spelling)
            if not os.path.isdir(spelling.partition(":")[2].strip()):
                continue  # this disk tells letter case apart
            self.check_dispatch(linked, reason="classification_not_allowed_for_route")
        with mock.patch.object(autoroute, "_main_worktree", return_value=None):
            self.check_dispatch(linked, reason="project_not_listed")

    def test_worktrees_inside_each_other_end_in_a_refusal(self):
        first, second = self.projects / "a", self.projects / "b"
        mains = [make_git_repo(self.root / name) for name in ("one", "two")]
        for main, outer in zip(mains, (first, second)):
            self.link(main, outer)
        # Each main checkout now moves inside the other one's worktree.
        for main, outer, linked in ((mains[0], second, first), (mains[1], first, second)):
            moved = outer / "main"
            main.rename(moved)
            self.git(moved, "worktree", "repair", str(linked))
        policy = self.write_policy(repo_roots=[self.folder()])
        for checkout in (first, second, first / "main", second / "main"):
            self.assertEqual(policy.for_explicit_repo(str(checkout)).rule, "none")

    @unittest.skipIf(os.name == "nt", "Windows refuses every client permission file")
    def test_client_permission_changed_after_the_worker_started(self):
        repo = make_git_repo(self.projects / "main")
        settings = Path(operator_settings.settings_path())
        settings.parent.mkdir(mode=0o700, exist_ok=True)

        def allow(*routes):
            settings.write_text(json.dumps({"version": 1, "client_derived_routes": list(routes)}), encoding="utf-8")
            settings.chmod(0o600)
        self.write_policy(repo_roots=[self.folder()])
        job_id, ran = self.queue_job(repo, "execution")
        allow("execution")
        self.queue.run_once("worker")
        self.assertEqual(ran, [job_id])  # an ordinary job does not wait for a restart
        self.write_policy(repo_roots=[self.folder(classification="client_derived")])
        for change, state in (("revoked", "failed"), ("half written", "queued"), ("kept", None)):
            allow("execution")
            job_id, ran = self.queue_job(repo, "execution", classification="client_derived")
            if change == "revoked":
                allow()
            elif change == "half written":
                settings.write_text('{"version": 1, "client', encoding="utf-8")
            with self.subTest(change=change):
                self.queue.run_once("worker")
                self.assertEqual(ran, [job_id] if change == "kept" else [])
                if state is not None:  # the stand-in executor returns no patch to accept
                    self.assertEqual(self.receipt(job_id)["state"], state)

    def test_worktree_of_a_client_project_is_client_work_for_local_tools_too(self):
        repo = make_git_repo(self.projects / "main")
        linked = self.link(repo, self.root / "linked")
        own = {str(linked): self.entry("internal_nonclient")}
        for options in ({"repos": {str(repo): self.entry("client_derived"), **own}},
                        {"repos": own, "repo_roots": [self.folder(classification="client_derived")]}):
            policy = self.write_policy(**options)
            for found in (policy.for_repo(str(linked)), policy.for_explicit_repo(str(linked)).entry):
                self.assertEqual(found.classification, "client_derived")
        policy = self.write_policy(repos={str(repo): self.entry("internal_nonclient"), **own})
        self.assertEqual(policy.for_repo(str(linked)).classification, "internal_nonclient")

    def test_two_entries_that_share_no_file_pattern_do_not_get_the_default_ones(self):
        def entry(**fields):
            return autoroute.RepoPolicy("synthetic", ("local",), mechanical_ok=True, **fields)
        one, other = entry(mechanical_globs=("ci/a.log",)), entry(mechanical_globs=("ci/b.log",))
        for pair in ((one, other), (one, entry()), (entry(), one)):
            self.assertFalse(autoroute._stricter(*pair).mechanical_ok)
        self.assertTrue(autoroute._stricter(one, one).mechanical_ok)
        self.assertTrue(autoroute._stricter(entry(), entry()).mechanical_ok)
        split = [entry(extract_globs=("a.txt",), extract_document_separator=mark) for mark in ("---", "===")]
        self.assertEqual(autoroute._stricter(*split).extract_globs, ())

    def test_a_junction_is_a_link_and_a_cloud_folder_is_not(self):
        real = os.lstat(self.root)
        for tag, expected in ((0xA0000003, True), (0xA000000C, True), (0x9000001A, False), (0, False)):
            info = mock.Mock(st_mode=real.st_mode, st_reparse_tag=tag)
            with self.subTest(tag=hex(tag)), mock.patch.object(autoroute.os, "lstat", return_value=info):
                self.assertEqual(autoroute._is_link(self.root), expected)

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_a_junction_to_another_projects_data_is_refused(self):
        outside = make_git_repo(self.root / "outside")
        forged = self.projects / "forged"
        forged.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(forged / ".git"), str(outside / ".git")],
                       check=True, capture_output=True)
        self.write_policy(repo_roots=[self.folder()])
        self.check_dispatch(forged, reason="project_not_listed")

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", int)() == 0, "POSIX folder permissions")
    def test_a_place_that_cannot_be_looked_at_is_not_taken_as_empty(self):
        repo = make_git_repo(self.projects / "main")
        closed = self.root / "closed"
        closed.mkdir()
        linked = self.link(repo, closed / "linked")
        self.addCleanup(closed.chmod, 0o700)
        self.write_policy(repo_roots=[self.folder()])
        job_id, ran = self.queue_job(linked, "execution")
        self.write_policy(repo_roots=[self.folder()], repos={str(linked): self.entry(routes=())})
        closed.chmod(0)
        self.queue.run_once("worker")
        self.assertEqual(ran, [])
        self.assertNotEqual(self.receipt(job_id)["state"], "complete")
        # A policy file that cannot be reached is not a missing policy.
        folder = self.policy_file.parent
        self.addCleanup(folder.chmod, 0o700)
        folder.chmod(0)
        with self.assertRaises(ExecutionAdmissionError):
            self.queue_job(repo, "execution")

    def test_listed_submodule_and_bare_worktree_are_accepted(self):
        source = make_git_repo(self.root / "source")
        parent = make_git_repo(self.projects / "parent")
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), "sub")
        bare = self.root / "bare.git"
        self.git(self.root, "clone", "--quiet", "--bare", str(source), str(bare))
        hub = self.root / "hub"
        hub.mkdir()
        self.git(self.root, "clone", "--quiet", "--bare", str(source), str(hub / ".git"))
        checkouts = [parent / "sub", self.link(bare, self.root / "tree"), self.link(hub, hub / "tree")]
        self.write_policy(repos={str(path): self.entry() for path in (*checkouts, bare, hub)})
        for checkout in checkouts:
            self.check_dispatch(checkout)
        # A folder rule still needs to know which project it covers.
        self.write_policy(repo_roots=[self.folder(self.root / "projects")])
        self.check_dispatch(parent / "sub", reason="project_not_listed")

    def test_listed_folder_pointed_at_another_projects_data_is_refused(self):
        source = make_git_repo(self.root / "source")
        parent = make_git_repo(self.root / "parent")
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(source), "sub")
        bare = self.root / "bare.git"
        self.git(self.root, "clone", "--quiet", "--bare", str(source), str(bare))
        self.link(bare, self.root / "tree")
        for name, target in (("plain", source / ".git"), ("module", parent / ".git" / "modules" / "sub"),
                             ("bare", bare), ("registered", bare / "worktrees" / "tree")):
            checkout = self.projects / name
            checkout.mkdir()
            (checkout / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
            self.write_policy(repos={str(checkout): self.entry()})
            self.check_dispatch(checkout, reason="project_not_listed")

    def queue_job(self, repo, kind, classification="synthetic", **options):
        ran = []

        def executor(request, _directory):
            ran.append(request["job_id"])
            return {"status": "complete", "returncode": 0, "stdout": "", "stderr": ""}

        self.queue = ExecutionQueue(self.root / f"queue-{len(os.listdir(self.root))}", executor,
                                    model_reserved=autoroute.model_reserved_for(str(self.state)),
                                    state_root=str(self.state), **options)
        extra = {"head": "HEAD", "author_provider": "claude"} if kind == "review" else {}
        job = self.queue.submit(caller="claude", provider="gemini", repo=str(repo), brief=str(self.brief),
                                base="HEAD", classification=classification, model="pro", effort="medium",
                                item_id="item", stage="stage", owner_id="owner", stage_revision=1,
                                verify_argv=[] if kind == "review" else [["git", "diff", "--check"]],
                                kind=kind, check_active_sessions=False, **extra)
        self.assertEqual(job["state"], "queued")
        return job["job_id"], ran

    def receipt(self, job_id):
        return json.loads((self.queue.root / job_id / "receipt.json").read_bytes())

    def test_access_is_checked_again_before_a_queued_job_starts(self):
        allowed = {"repo_roots": [self.folder()]}
        for number, (kind, change) in enumerate((kind, change) for kind in ("execution", "review") for change in (
                "route", "classification", "unlisted", "replaced", "nothing")):
            repo = make_git_repo(self.projects / f"repo-{number}")
            client = make_git_repo(self.root / f"client-{number}")
            self.write_policy(**allowed)
            job_id, ran = self.queue_job(repo, kind)
            if change == "route":
                self.write_policy(**allowed, repos={str(repo): self.entry(routes=("codex",))})
            elif change == "classification":
                self.write_policy(**allowed, repos={str(repo): self.entry("internal_nonclient")})
            elif change == "unlisted":
                self.write_policy()
            elif change == "replaced":
                # Same rule, same classification, another project's data.
                self.write_policy(repo_roots=[self.folder(), self.folder(self.root / "clients")])
                moved = self.root / "clients" / f"client-{number}"
                moved.parent.mkdir(exist_ok=True)
                client.rename(moved)
                repo.rename(self.root / f"aside-{number}")
                self.link(moved, repo)
            with self.subTest(kind=kind, change=change):
                self.queue.run_once("worker")
                receipt = self.receipt(job_id)
                if change == "nothing":
                    self.assertEqual(ran, [job_id])
                else:
                    self.assertEqual((ran, receipt["state"], receipt.get("error_detail")),
                                     ([], "failed", "project_access_changed"))

    def test_a_yes_taken_back_stops_its_queued_work_whatever_allows_the_project_now(self):
        for kind, again in ((kind, again) for kind in ("execution", "review") for again in ("", "yes", "rule")):
            self.write_policy()
            repo = make_git_repo(self.projects / f"yes-{kind}-{again}")
            with self.subTest(kind=kind, again=again):
                root = str(self.policy_file.parents[1])

                def approve():
                    seen = one_yes.project_request(root, str(repo))["seen"]
                    one_yes.approve_project(root, str(repo), "own", seen=seen, approval_ref="test")
                approve()
                job_id, ran = self.queue_job(repo, kind, classification="internal_nonclient")
                if again:
                    self.assertTrue(one_yes.forget_project(root, str(repo)))
                if again == "yes":
                    approve()
                elif again == "rule":
                    self.write_policy(repos={str(repo): self.entry("internal_nonclient")})
                self.queue.run_once("worker")
                self.assertEqual(ran, [] if again else [job_id])
                if again:
                    self.assertEqual(self.receipt(job_id)["error_detail"], "project_access_changed")

    def test_a_yes_taken_back_during_the_last_checks_stops_the_launch(self):
        self.write_policy()
        repo = make_git_repo(self.projects / "last-checks")
        root = str(self.policy_file.parents[1])
        seen = one_yes.project_request(root, str(repo))["seen"]
        one_yes.approve_project(root, str(repo), "own", seen=seen, approval_ref="test")
        job_id, ran = self.queue_job(repo, "review", classification="internal_nonclient")
        require = self.queue._require_live_stage_binding

        def waited(request, *, launch):
            require(request, launch=launch)
            one_yes.forget_project(root, str(repo))
        with mock.patch.object(self.queue, "_require_live_stage_binding", side_effect=waited):
            self.queue.run_once("worker")
        self.assertEqual((ran, self.receipt(job_id)["error_detail"]), ([], "project_access_changed"))

    def test_a_yes_taken_back_while_work_is_sent_admits_nothing(self):
        self.write_policy()
        repo = make_git_repo(self.projects / "taken-back")
        root = str(self.policy_file.parents[1])
        seen = one_yes.project_request(root, str(repo))["seen"]
        one_yes.approve_project(root, str(repo), "own", seen=seen, approval_ref="test")
        load, forget = autoroute.load_policy, [True]

        def taken_back(state_root):
            policy = load(state_root)  # Still holds the yes.
            if forget and forget.pop():
                self.assertTrue(one_yes.forget_project(root, str(repo)))
            return policy
        with mock.patch.object(autoroute, "load_policy", side_effect=taken_back), \
                self.assertRaisesRegex(Exception, "project_access_changed"):
            self.queue_job(repo, "review", classification="internal_nonclient")

    def test_job_waits_while_the_policy_cannot_be_read(self):
        repo = make_git_repo(self.projects / "main")
        self.write_policy(repo_roots=[self.folder()])
        now = [100.0]
        job_id, ran = self.queue_job(repo, "execution", clock=lambda: now[0])
        good = self.policy_file.read_bytes()
        self.policy_file.write_bytes(good[:-5])
        self.queue.run_once("worker")
        self.assertEqual((ran, self.receipt(job_id)["state"]), ([], "queued"))
        self.assertEqual(self.receipt(job_id)["launch_wait_reason"], "project_policy_unavailable")
        self.assertEqual(self.queue.status(job_id)["wait_reason"], "dependency_hold")
        self.policy_file.write_bytes(good)
        now[0] += 3600
        self.queue.run_once("worker")
        self.assertEqual(ran, [job_id])

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_pinned_job_survives_its_worktree_being_removed(self):
        repo = make_git_repo(self.projects / "main")
        for allowed in (True, False):
            linked = self.link(repo, self.root / f"linked-{allowed}")
            self.write_policy(repo_roots=[self.folder()])
            job_id, ran = self.queue_job(linked, "execution")
            self.git(repo, "worktree", "remove", "--force", str(linked))
            if not allowed:
                self.write_policy()
            with self.subTest(allowed=allowed):
                self.queue.run_once("worker")
                self.assertEqual(ran, [job_id] if allowed else [])

    @unittest.skipIf(os.name == "nt", "Windows jobs have no pinned source")
    def test_access_is_checked_again_once_the_source_is_packed(self):
        repo = make_git_repo(self.projects / "main")
        self.write_policy(repo_roots=[self.folder()])
        pack = job_source.prepare_job_source

        def packed(*args):
            manifest = pack(*args)
            self.write_policy()
            return manifest

        with (mock.patch.object(job_source, "prepare_job_source", side_effect=packed),
              self.assertRaisesRegex(ExecutionAdmissionError, "^classification_not_eligible$")):
            self.queue_job(repo, "execution")
        self.assertEqual([path for path in self.queue.root.glob("*/request.json")], [])

    def test_per_route_classification_is_enforced_at_both_entry_points(self):
        repo = make_git_repo(self.projects / "main")
        self.write_policy(repo_roots=[self.folder()], route_classifications={
            provider: ["public"] for provider in ("claude", "codex", "gemini")})
        self.check_dispatch(repo, reason="classification_not_allowed_for_route")

    def test_configured_queue_and_mcp_refuse_when_policy_is_absent(self):
        repo = make_git_repo(self.projects / "main")
        self.queue = ExecutionQueue(self.root / "queue", None, model_reserved=reserve_nothing,
                                    state_root=str(self.state),
                                    stage_router=StageRouter(self.state / "capacity.sqlite3"))
        self.check_dispatch(repo, reason="project_not_listed")

    def test_invalid_folder_rules_and_legacy_policy(self):
        valid = self.folder()
        bad_roots = (None, {}, [None], [{**valid, "typo": True}],
                     [{**valid, "path": "relative"}], [{**valid, "path": None}],
                     [{**valid, "path": self.root.anchor}], [{**valid, "path": "~"}],
                     [{**valid, "classification": "unknown"}],
                     [{**valid, "allowed_routes": ["unknown"]}], [{**valid, "allowed_routes": "codex"}],
                     [{key: value for key, value in valid.items() if key != "classification"}],
                     [valid, self.folder(self.projects / "nested" / "..")])
        for roots in bad_roots:
            with self.subTest(roots=roots), self.assertRaises(autoroute.PolicyError):
                self.write_policy(repo_roots=roots)
        self.assertEqual(self.write_policy(repo_roots=[self.folder("~/projects")]).repo_roots,
                         {self.projects: autoroute.RepoPolicy("synthetic", ("claude", "codex", "gemini"))})
        repos = {str(self.projects): self.entry()}
        self.assertEqual(self.write_policy(repos=repos), self.write_policy(repos=repos, repo_roots=[]))

    def test_admin_reports_deciding_rule_and_leaves_policy_intact(self):
        exact = make_git_repo(self.projects / "exact")
        linked = self.link(exact, self.root / "linked")
        folder = make_git_repo(self.projects / "folder")
        unlisted = make_git_repo(self.root / "unlisted")
        self.write_policy(repos={str(exact): self.entry()}, repo_roots=[self.folder()])
        before = self.policy_file.read_bytes()
        config = self.root / "orchestration.json"
        config.write_text(json.dumps({"config_version": "1", "state_root": str(self.state),
                                      **{key: str(self.root / key) for key in (
                                          "local_queue_root", "capacity_db", "worker_executable", "worker_state")}}))
        for repo, rule in ((exact, "exact_entry"), (linked, "main_checkout"),
                           (folder, "folder_rule"), (unlisted, "none")):
            output = io.StringIO()
            with self.subTest(rule=rule), redirect_stdout(output):
                self.assertEqual(admin.main(["--config", str(config), "project-access", str(repo)]), 0)
                expected = self.entry() if rule != "none" else self.entry("unclassified", ())
                self.assertEqual(json.loads(output.getvalue()), {**expected, "rule": rule})
        self.assertEqual(self.policy_file.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
