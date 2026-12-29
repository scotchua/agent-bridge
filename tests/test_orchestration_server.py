"""Additive orchestration MCP integration tests."""

import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_bridge.capacity_router import CapacityObservation, StageRouter
from agent_bridge.localq.spool import FakeBackend, LocalQueue, ResourceSnapshot
from agent_bridge.mcp_server import build_tools as build_consultation_tools
from agent_bridge import revision, schema_validate
from agent_bridge.orchestration import delegation
from agent_bridge.orchestration.config import OrchestrationConfigError, load
from agent_bridge.orchestration.server import Server
from sqlite_teardown import cleanup_temporary_directory


class Sampler:
    def sample(self):
        return ResourceSnapshot(100.0, "normal", "normal", True, 120.0)


class Service:
    def __init__(self, root):
        self.queue = LocalQueue(root, sampler=Sampler(), backend=FakeBackend(), clock=lambda: 100.0)
        self.calls = 0

    def once(self, hold=None):
        self.calls += 1
        return self.queue.run_once("integration-test")


class OrchestrationServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = Service(os.path.join(self.temp.name, "queue"))
        self.router = StageRouter(os.path.join(self.temp.name, "capacity.sqlite3"), clock=lambda: 100.0)

    def tearDown(self):
        cleanup_temporary_directory(
            self.temp, worker_names=("orchestration-local-worker",))

    @staticmethod
    def request(server, name, arguments):
        reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
        return reply["result"]["structuredContent"]

    def test_a_build_asked_for_by_name_on_windows_gets_the_reason(self):
        server = Server("claude", self.service, self.router, interval=0.01)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "review_dispatch"}}
        for windows in (True, False):
            with self.subTest(windows=windows), mock.patch.object(delegation, "is_windows", return_value=windows):
                reply = server.handle(call)
                if windows:
                    self.assertEqual(reply["result"]["structuredContent"],
                                     {"ok": False, "error": delegation.BUILD_UNAVAILABLE_ON_WINDOWS})
                else:
                    self.assertEqual(reply["error"]["message"], "unknown tool")

    def test_both_caller_modes_get_same_tools_and_bound_provenance(self):
        names = None
        for caller in ("claude", "codex"):
            server = Server(caller, self.service, self.router, interval=0.01)
            tools = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            current = {tool["name"] for tool in tools}
            names = current if names is None else names
            self.assertEqual(current, names)
            route_schema = next(tool for tool in tools if tool["name"] == "work_route_local")["inputSchema"]
            self.assertNotIn("caller", route_schema["properties"])
            routed = self.request(server, "work_route_local", {
                "task_type": "summarize", "input": "synthetic line\n" * 80,
                "priority": "interactive", "classification": "synthetic",
                "purpose": "test", "idempotency_key": "request-" + caller,
            })
            self.assertTrue(routed["ok"])
            self.assertEqual(routed["caller"], caller)
        self.assertIn("stage_claim", names)
        self.assertIn("orchestration_status", names)

    def test_initialize_only_recommends_log_triage_when_enabled(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                tasks = {"summarize", "log_triage"} if enabled else {"summarize"}
                self.service.queue.allowed_task_types = frozenset(tasks)
                server = Server("codex", self.service, self.router)
                reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                instructions = reply["result"]["instructions"]
                self.assertEqual("log_triage for test/CI logs" in instructions, enabled)
                self.assertIn("summarize for a short factual summary", instructions)
                description = server.tools["work_route_local"]["description"]
                self.assertEqual("log_triage for test/CI logs" in description, enabled)

    def test_consultation_server_remains_unchanged_and_separate(self):
        self.assertEqual(set(build_consultation_tools("codex")), {
            "claude_start", "claude_continue", "claude_poll", "claude_cancel", "claude_read", "claude_close",
        })
        self.assertEqual(set(build_consultation_tools("claude")), {
            "codex_start", "codex_continue", "codex_poll", "codex_cancel", "codex_read", "codex_close",
        })
        self.assertFalse(set(build_consultation_tools("codex")) & {
            "work_route_local", "stage_claim", "orchestration_status",
        })

    def test_marker_write_failure_does_not_stop_orchestration_server(self):
        with mock.patch.object(revision, "record", side_effect=OSError), \
             mock.patch.object(revision, "capture", return_value="a" * 40):
            server = Server("codex", self.service, self.router, interval=0.01,
                            state_root=self.temp.name)
        self.assertIn("orchestration_status", server.tools)

    def test_caller_provenance_cannot_be_spoofed(self):
        server = Server("codex", self.service, self.router, interval=0.01)
        routed = server.tools["work_route_local"]["handler"]({
            "task_type": "summarize", "input": "synthetic line\n" * 80,
            "priority": "interactive", "classification": "synthetic",
            "purpose": "test", "caller": "claude",
        })
        self.assertTrue(routed["ok"])
        self.assertEqual(routed["caller"], "codex")

    def test_no_tool_lets_the_model_declare_capacity(self):
        """The one input a model must not control is not on the wire.

        ``capacity_observe`` used to be here, and with it an assistant could
        name any route available, from any source, for any length of time,
        which made "a fresh observation from an authorized source" mean
        whatever the model typed. Capacity has three writers now and none is
        a tool: the gate hook, the operator's policy file and the
        operator-run usage feeder, which only records refusals.
        """
        server = Server("codex", self.service, self.router, interval=0.01)
        self.assertNotIn("capacity_observe", server.tools)
        for name, tool in server.tools.items():
            self.assertNotIn(
                "fresh_until", json.dumps(tool["inputSchema"]),
                f"{name} accepts a capacity window from the caller")

    def test_capacity_register_claim_status_and_complete(self):
        server = Server("codex", self.service, self.router, interval=0.01)
        # Written directly, as the gate hook and the policy replay do. There
        # is deliberately no tool for this.
        self.router.observe_capacity(CapacityObservation(
            route="local", observed_at=100.0, fresh_until=200.0, available=True,
            source="synthetic-test-feed"), trusted=True)
        registered = self.request(server, "stage_register", {
            "item_id": "item-1", "stage": "extract",
            "allowed_routes": ["local", "codex"], "preferred_routes": ["local", "codex"],
        })
        claimed = self.request(server, "stage_claim", {
            "item_id": "item-1", "stage": "extract", "owner_id": "worker-1",
            "lease_seconds": 30, "expected_revision": registered["revision"],
        })
        self.assertEqual(claimed["owner_route"], "local")
        status = self.request(server, "stage_status", {"item_id": "item-1", "stage": "extract"})
        self.assertEqual(status["owner_id"], "worker-1")
        completed = self.request(server, "stage_complete", {
            "item_id": "item-1", "stage": "extract", "owner_id": "worker-1",
            "expected_revision": status["revision"],
        })
        self.assertEqual(completed["state"], "complete")

    def test_local_refusal_has_no_cloud_fallback_and_feedback_is_exposed(self):
        server = Server("claude", self.service, self.router, interval=0.01)
        routed = self.request(server, "work_route_local", {
            "task_type": "tax_position", "input": "synthetic line\n" * 80,
            "priority": "interactive", "classification": "synthetic", "purpose": "work",
        })
        self.assertEqual(routed["decision"], "refused")
        self.assertEqual(routed["fallback"], "none")
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertIn("work_feedback", {tool["name"] for tool in listed})

    def test_work_feedback_reason_schema_and_handler(self):
        server = Server("claude", self.service, self.router, interval=0.01)
        tools = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "work_feedback")
        job_id = self.service.queue.submit(
            task_type="summarize", input="synthetic input", params={}, priority="interactive",
            classification="synthetic", caller="claude", purpose="work",
        )["job_id"]
        self.service.once()
        args = {"job_id": job_id, "outcome": "discarded"}
        self.assertEqual(schema_validate.validate(args, schema), [])
        self.assertEqual(schema_validate.validate({**args, "reason": "wrong_fact"}, schema), [])
        for invalid in ({**args, "reason": "unknown"}, {**args, "extra": True}):
            with self.subTest(invalid=invalid):
                self.assertTrue(schema_validate.validate(invalid, schema))
                self.assertFalse(self.request(server, "work_feedback", invalid)["ok"])
                self.assertIsNone(self.service.queue.result(job_id)["feedback"])
        result = self.request(server, "work_feedback", {**args, "reason": "wrong_fact"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["feedback"]["reason"], "wrong_fact")

    def test_transport_starts_worker_and_stops_cleanly(self):
        server = Server("codex", self.service, self.router, interval=0.01)
        output = io.StringIO()
        self.assertEqual(server.serve(io.StringIO('{"jsonrpc":"2.0","id":7,"method":"ping"}\n'), output), 0)
        self.assertEqual(json.loads(output.getvalue())["id"], 7)
        self.assertIsNone(server._thread)
        self.assertGreaterEqual(self.service.calls, 1)

    def test_config_is_strict_and_requires_absolute_paths(self):
        config_path = os.path.join(self.temp.name, "config.json")
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump({"config_version": "1", "state_root": "relative",
                       "local_queue_root": "/tmp/q", "capacity_db": "/tmp/c.sqlite3",
                       "worker_executable": "/tmp/worker", "worker_state": "/tmp/state"}, handle)
        with self.assertRaisesRegex(OrchestrationConfigError, "state_root_must_be_absolute"):
            load(config_path)

        valid = {"config_version": "1", "state_root": self.temp.name,
                 "local_queue_root": os.path.join(self.temp.name, "q"),
                 "capacity_db": os.path.join(self.temp.name, "c.sqlite3"),
                 "worker_executable": os.path.join(self.temp.name, "worker"),
                 "worker_state": os.path.join(self.temp.name, "worker-state")}
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump(valid, handle)
        self.assertEqual(load(config_path).interval_seconds, 5.0)

    def test_a_bom_prefixed_config_is_not_refused(self):
        # A Windows editor or PowerShell's default encoding can prepend a
        # UTF-8 BOM to this hand-edited file.
        config_path = os.path.join(self.temp.name, "config.json")
        valid = {"config_version": "1", "state_root": self.temp.name,
                 "local_queue_root": os.path.join(self.temp.name, "q"),
                 "capacity_db": os.path.join(self.temp.name, "c.sqlite3"),
                 "worker_executable": os.path.join(self.temp.name, "worker"),
                 "worker_state": os.path.join(self.temp.name, "worker-state")}
        with open(config_path, "wb") as handle:
            handle.write(b"\xef\xbb\xbf" + json.dumps(valid).encode())
        self.assertEqual(load(config_path).interval_seconds, 5.0)


if __name__ == "__main__":
    unittest.main()
