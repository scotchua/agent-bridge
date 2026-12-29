"""Offline regressions for orchestration MCP mutation survivors."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import operator_isolation  # noqa: E402,F401

from agent_bridge.capacity_router import StageRouter
from agent_bridge.localq.intake import AutomaticIntake, IntakePolicy
from agent_bridge.localq.spool import AdmissionError, FakeBackend, LocalQueue, QueueCaps, ResourceSnapshot
from agent_bridge.orchestration import autoroute, mcp


class Sampler:
    def sample(self):
        return ResourceSnapshot(100.0, "normal", "normal", True, 120.0)


class MCPMutationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = LocalQueue(self.root / "queue", sampler=Sampler(), backend=FakeBackend(),
                                clock=lambda: 100.0)
        self.router = StageRouter(self.root / "router.sqlite3", clock=lambda: 100.0)
        self.intake = AutomaticIntake(self.queue)

    def tools(self, *, state_root=None, execution=None):
        return mcp.build_tools("codex", self.router, self.queue, self.intake,
                               execution=execution, state_root=state_root)

    def test_automatic_owner_is_reserved_for_claim_and_renew(self):
        tools = self.tools()
        args = {"item_id": "item", "stage": "implementation", "owner_id": "gate-auto:claude", "lease_seconds": 60}
        for name in ("stage_claim", "stage_renew"):
            self.assertEqual(tools[name]["handler"](args), {"ok": False, "error": "owner_reserved"})
        args["owner_id"] = " Gate-Auto:claude"
        for name in ("stage_claim", "stage_renew"):
            self.assertEqual(tools[name]["handler"](args), {"ok": False, "error": "owner_reserved"})
        registered = self.router.register("item", "implementation", allowed_routes=("codex",))
        from agent_bridge.capacity_router import CapacityObservation
        self.router.observe_capacity(CapacityObservation("codex", 100, 160, True, "test"), trusted=True)
        args["owner_id"] = "normal-owner"
        args["expected_revision"] = registered["revision"]
        claimed = tools["stage_claim"]["handler"](args)
        self.assertTrue(claimed["ok"])
        args["expected_revision"] = claimed["revision"]
        self.assertTrue(tools["stage_renew"]["handler"](args)["ok"])

    def test_stage_tools_reject_marker_and_undocumented_arguments(self):
        tools = self.tools()
        args = {"item_id": "item", "stage": "implementation", "allowed_routes": ["codex"],
                "handoff_owner": "gate-auto:claude"}
        self.assertEqual(tools["stage_register"]["handler"](args)["error"], "unknown_argument")
        for name in ("stage_claim", "stage_renew", "stage_complete", "stage_status"):
            self.assertEqual(tools[name]["handler"]({"handoff_owner": "gate-auto:claude"})["error"], "unknown_argument")
        args.pop("handoff_owner")
        args["author_owner"] = " Gate-Auto:claude"
        self.assertTrue(tools["stage_register"]["handler"](args)["ok"])

    def test_claim_paid_fallback_allowlist(self):
        tools = self.tools()
        self.router.register("item", "build", allowed_routes=["codex"])
        from agent_bridge.capacity_router import CapacityObservation
        self.router.observe_capacity(CapacityObservation("codex", 100, 160, True, "test"), trusted=True)
        args = {"item_id": "item", "stage": "build", "owner_id": "worker",
                "lease_seconds": 30, "expected_revision": 0, "paid_fallback": True}
        self.assertEqual(tools["stage_claim"]["handler"](args)["error"], "paid_fallback_forbidden")
        args["paid_fallback"] = False
        self.assertTrue(tools["stage_claim"]["handler"](args)["ok"])

    def test_schema_disallows_unknown_properties(self):
        self.assertIs(mcp._schema({"account": {"type": "string"}}, ["account"])
                      ["additionalProperties"], False)

    def test_commit_rejects_invalid_revision(self):
        self.assertIsNone(mcp._commit(str(self.root), "missing-revision"))

    def test_route_local_rejects_checkpoint_and_idempotency_key_together(self):
        result = self.tools()["work_route_local"]["handler"]({
            "task_type": "summarize", "input": "Invented account entry\n" * 50,
            "priority": "interactive", "classification": "synthetic",
            "checkpoint_id": "checkpoint-1", "idempotency_key": "request-1"})
        self.assertEqual(result, {"ok": False, "error": "checkpoint_idempotency_conflict"})

    def test_digest_file_rejects_symlink_before_policy_lookup(self):
        target = self.root / "invented.log"
        target.write_text("Invented ledger line\n", encoding="utf-8")
        link = self.root / "linked.log"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")
        result = self.tools(state_root=str(self.root / "state"))["work_digest_file"]["handler"](
            {"path": str(link), "task_type": "summarize"})
        self.assertEqual(result, {"ok": False, "error": "digest_path_refused:symlink"})

    def test_certified_file_accepts_exact_input_cap(self):
        repo = self.root / "invented-repo"
        (repo / ".git").mkdir(parents=True)
        target = repo / "records.txt"
        target.write_bytes(b"A" * 100)
        state = self.root / "state"
        policy_path = Path(autoroute.policy_path(str(state)))
        policy_path.parent.mkdir(parents=True)
        policy_path.write_text(json.dumps({"version": 1, "local_first": {"enabled": True},
            "repos": {str(repo): {"classification": "synthetic", "allowed_routes": ["local"],
                                   "mechanical_ok": True, "extract_globs": ["**/*.txt"]}}}),
            encoding="utf-8")
        queue = LocalQueue(self.root / "certified", sampler=Sampler(), backend=FakeBackend(),
                           caps=QueueCaps(max_input_bytes=100), backend_id="gemma_certified",
                           allowed_task_types=frozenset({"summarize", "extract"}))
        intake = AutomaticIntake(queue, policy=IntakePolicy(min_input_chars=1, min_nonblank_lines=1))
        tools = mcp.build_tools("codex", self.router, queue, intake, state_root=str(state))
        with mock.patch.object(intake, "checkpoint", side_effect=AdmissionError("boundary_reached")) as checkpoint:
            result = tools["work_extract_file"]["handler"]({"path": str(target)})
        checkpoint.assert_called_once()
        self.assertEqual(result, {"ok": False, "error": "boundary_reached"})

    def test_work_result_at_character_limit_is_not_truncated(self):
        state = str(self.root / "state")
        payload = {"ready": True, "result": {"output": {"text": "ABCDE"}}}
        with mock.patch.object(self.queue, "result", return_value=payload), \
             mock.patch.object(mcp.localfirst, "digest_job_max_output_chars", return_value=5):
            result = self.tools(state_root=state)["work_result"]["handler"]({"job_id": "job-1"})
        self.assertEqual(result["result"]["output"]["text"], "ABCDE")
        self.assertIs(result["result"]["output"]["output_truncated"], False)

    def test_review_dispatch_refuses_same_author_and_reviewer(self):
        current = {"state": "owned", "owner_id": "owner-1", "owner_route": "codex",
                   "revision": 1, "author_route": "codex"}
        router = SimpleNamespace(get=lambda *args: current,
                                 require_live_execution_binding=lambda *args, **kwargs: current)
        execution = SimpleNamespace(client_derived_routes=frozenset())
        tools = mcp.build_tools("claude", router, self.queue, self.intake, execution=execution,
                                state_root=str(self.root / "state"))
        args = {"item_id": "item-1", "stage": "review", "owner_id": "owner-1",
                "stage_revision": 1, "provider": "codex", "repo": str(self.root),
                "base": "base", "head": "head", "model": "invented-model"}
        with mock.patch.object(mcp, "_commit", return_value="a" * 40), \
             mock.patch.object(mcp.delegation, "is_windows", return_value=False), \
             mock.patch.object(mcp.codex_review, "compute_range", return_value={"diff": b""}):
            result = tools["review_dispatch"]["handler"](args)
        self.assertEqual(result, {"ok": False,
                                  "error": "review_dispatch_refused:author_and_reviewer_same_provider"})

    def test_review_verify_requires_exactly_one_receipt_source(self):
        execution = SimpleNamespace(client_derived_routes=frozenset())
        tools = self.tools(execution=execution)
        result = tools["review_verify"]["handler"]({
            "repo": str(self.root), "base": "base", "head": "head",
            "dispositions": str(self.root / "dispositions.json")})
        self.assertEqual(result, {"ok": False, "error": "provide exactly one receipt or job_id"})


if __name__ == "__main__":
    unittest.main()
