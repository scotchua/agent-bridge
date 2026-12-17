"""Offline regression tests for the multi-peer `gemini` caller."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TESTS_DIR)
if os.path.join(REPO, "src") not in sys.path:
    sys.path.insert(0, os.path.join(REPO, "src"))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from harness import Sandbox  # noqa: E402
from agent_bridge import (  # noqa: E402
    broker,
    claude_token,
    mcp_server,
    reliability_report,
    registry,
    store,
)
from agent_bridge.errors import BrokerError, ErrorCategory  # noqa: E402


EXPECTED_SUFFIXES = ("start", "continue", "poll", "cancel", "read", "close")


class GeminiToolSurfaceTests(unittest.TestCase):
    def test_build_tools_exposes_both_peers_only_for_gemini(self) -> None:
        anti_tools = set(mcp_server.build_tools("gemini"))
        self.assertEqual(
            anti_tools,
            {f"{peer}_{op}" for peer in ("claude", "codex") for op in EXPECTED_SUFFIXES},
        )
        self.assertEqual(
            set(mcp_server.build_tools("codex")),
            {f"claude_{op}" for op in EXPECTED_SUFFIXES},
        )
        self.assertEqual(
            set(mcp_server.build_tools("claude")),
            {f"codex_{op}" for op in EXPECTED_SUFFIXES},
        )

    def test_empty_classification_is_not_replaced(self):
        cfg = mock.Mock()
        cfg.peer_allowed_classifications.return_value = ()
        cfg.prompt_budget.return_value = 100
        tools = mcp_server._build_peer_tools("claude", cfg, caller="gemini")
        self.assertEqual(tools["claude_start"]["inputSchema"]["properties"]["source_classification"]["enum"], [])
        tools = mcp_server._build_peer_tools("claude", caller="gemini")
        self.assertEqual(set(tools["claude_start"]["inputSchema"]["properties"]["source_classification"]["enum"]), {"internal", "synthetic", "public"})

    def test_server_initialize_and_tools_list(self) -> None:
        cfg = mock.Mock()
        cfg.peer_allowed_classifications.return_value = ("internal", "synthetic")
        cfg.prompt_budget.side_effect = {"start": 80, "continue": 40}.get
        server = mcp_server.Server("gemini", cfg)

        init_resp = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIsNotNone(init_resp)
        instructions = init_resp["result"]["instructions"]
        self.assertIn("claude", instructions)
        self.assertIn("codex", instructions)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agent-bridge (gemini caller)")

        list_resp = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertIsNotNone(list_resp)
        tools = list_resp["result"]["tools"]
        self.assertEqual(len(tools), 12)
        self.assertEqual(
            {t["name"] for t in tools},
            {f"{peer}_{op}" for peer in ("claude", "codex") for op in EXPECTED_SUFFIXES},
        )


class GeminiSafetyTests(unittest.TestCase):
    def test_clearance_binds_caller_and_peer(self):
        import redaction_handoff
        sb = Sandbox()
        self.addCleanup(sb.cleanup)
        prep = redaction_handoff.Preparation(sb, "claude")
        prep.clearance["assembly"]["caller"] = "gemini"
        prep.publish()
        broker.validate_handoff(sb.cfg, prep.args, "claude", prep.cid,
                                prep.session_id, resume=False, caller="gemini")
        for caller, peer in (("codex", "claude"), ("gemini", "codex"), ("claude", "codex")):
            with self.subTest(caller=caller, peer=peer), self.assertRaises(BrokerError):
                broker.validate_handoff(sb.cfg, prep.args, peer, prep.cid,
                                        prep.session_id, resume=False, caller=caller)

    def test_client_derived_refused_despite_route_opt_in(self):
        cfg = mock.Mock()
        cfg.raw = {}
        cfg.prompt_budget.return_value = 1000
        cfg.client_derived_routes = {"peer"}
        cfg.refused_classifications = ()
        cfg.peer_allowed_classifications.return_value = ("internal", "client_derived")
        for peer in ("claude", "codex"):
            for classification in ("client-derived", "client_derived"):
                with self.subTest(peer=peer, classification=classification), self.assertRaises(BrokerError) as caught:
                    broker._validate_common(cfg, {"prompt": "question", "source_classification": classification}, broker.START_FIELDS, peer, caller="gemini")
                self.assertEqual(caught.exception.category, ErrorCategory.SOURCE_CLASSIFICATION_REFUSED)
            schema = mcp_server.build_tools("gemini", cfg)[f"{peer}_start"]["inputSchema"]
            self.assertNotIn("client_derived", schema["properties"]["source_classification"]["enum"])
            self.assertNotIn("client-derived", schema["properties"]["source_classification"]["enum"])

    def test_legacy_peer_fallback_is_only_for_single_peer_callers(self):
        self.assertEqual(broker._record_peer({"caller": "codex"}), "claude")
        self.assertEqual(broker._record_peer({"caller": "claude"}), "codex")
        self.assertIsNone(broker._record_peer({"caller": "gemini"}))

    def test_args_cannot_override_peer(self):
        cfg = mock.Mock()
        cfg.raw = {}
        cfg.peer_allowed_classifications.return_value = ("internal",)
        cfg.prompt_budget.return_value = 1000
        server = mcp_server.Server("gemini", cfg)
        result = server.call_tool({"name": "claude_poll", "arguments": {"peer": "codex", "job_id": "x"}})
        self.assertEqual(result["structuredContent"]["error_category"], ErrorCategory.INPUT_UNKNOWN_FIELD.value)


class ResolvePeerTests(unittest.TestCase):
    def test_resolve_peer_rules(self) -> None:
        self.assertEqual(broker.resolve_peer("codex"), "claude")
        self.assertEqual(broker.resolve_peer("claude"), "codex")
        self.assertEqual(broker.resolve_peer("codex", "claude"), "claude")
        self.assertEqual(broker.resolve_peer("claude", "codex"), "codex")
        self.assertEqual(broker.resolve_peer("gemini", "claude"), "claude")
        self.assertEqual(broker.resolve_peer("gemini", "codex"), "codex")

        for bad_args in (
            ("codex", "codex"),
            ("claude", "claude"),
            ("gemini", None),
            ("gemini", "gemini"),
            ("unknown", None),
            ("unknown", "claude"),
        ):
            with self.subTest(bad_args=bad_args), self.assertRaises(BrokerError) as ctx:
                broker.resolve_peer(*bad_args)
            self.assertEqual(ctx.exception.category, ErrorCategory.INPUT_SCHEMA_INVALID)


class GeminiEndToEndSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_reader = claude_token._reader
        claude_token._reader = lambda: None
        self.sb = Sandbox()

    def tearDown(self) -> None:
        claude_token._reader = self._orig_reader
        self.sb.cleanup()

    def _call(self, caller: str, tool_name: str, arguments: dict) -> dict:
        out = self.sb.mcp(caller, [{
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }])
        return out[0]["result"]["structuredContent"]

    def test_both_peers_lifecycle_and_isolation(self) -> None:
        conversations: dict[str, str] = {}
        first_jobs: dict[str, str] = {}

        for peer in ("claude", "codex"):
            started = self._call(
                "gemini",
                f"{peer}_start",
                {"prompt": f"Check {peer} design", "source_classification": "synthetic"},
            )
            self.assertTrue(started["ok"], started)
            self.assertEqual(started["peer"], peer)
            job_id = started["job_id"]
            conv_id = started["conversation_id"]
            first_jobs[peer] = job_id
            conversations[peer] = conv_id

            status = self.sb.wait(job_id)
            self.assertEqual(status["status"], "complete", status)

            polled = self._call("gemini", f"{peer}_poll", {"job_id": job_id})
            self.assertTrue(polled["ok"], polled)
            self.assertEqual(polled["status"], "complete")
            self.assertEqual(polled["peer"], peer)

            read_res = self._call("gemini", f"{peer}_read", {"job_id": job_id})
            self.assertTrue(read_res["ok"], read_res)
            self.assertEqual(read_res["peer"], peer)

            req = store.read_json_atomic(os.path.join(self.sb.cfg.job_dir(job_id), "request.json"))
            st = store.read_json_atomic(os.path.join(self.sb.cfg.job_dir(job_id), "status.json"))
            conv = registry.load_conversation(self.sb.cfg, conv_id)
            self.assertEqual(req["caller"], "gemini")
            self.assertEqual(req["peer"], peer)
            self.assertEqual(st["caller"], "gemini")
            self.assertEqual(st["peer"], peer)
            self.assertEqual(conv["caller"], "gemini")
            self.assertEqual(conv["peer"], peer)

            cont = self._call(
                "gemini",
                f"{peer}_continue",
                {
                    "conversation_id": conv_id,
                    "prompt": f"Follow up on {peer}",
                    "source_classification": "synthetic",
                },
            )
            self.assertTrue(cont["ok"], cont)
            cont_job = cont["job_id"]
            cont_status = self.sb.wait(cont_job)
            self.assertEqual(cont_status["status"], "complete", cont_status)

            cont_read = self._call("gemini", f"{peer}_read", {"job_id": cont_job})
            self.assertTrue(cont_read["ok"], cont_read)
            self.assertEqual(cont_read["conversation_id"], conv_id)

            closed = self._call("gemini", f"{peer}_close", {"conversation_id": conv_id})
            self.assertTrue(closed["ok"], closed)
            self.assertTrue(closed["closed"])

        # Ledger entries record caller="gemini" for both peers.
        ledger = self.sb.ledger()
        self.assertTrue(any(e.get("caller") == "gemini" and e.get("peer") == "claude" for e in ledger))
        self.assertTrue(any(e.get("caller") == "gemini" and e.get("peer") == "codex" for e in ledger))

        # Cross-peer tool isolation for gemini's own jobs/conversations.
        for owner_peer, wrong_peer in (("codex", "claude"), ("claude", "codex")):
            job_id = first_jobs[owner_peer]
            conv_id = conversations[owner_peer]

            for op in ("poll", "read", "cancel"):
                res = self._call("gemini", f"{wrong_peer}_{op}", {"job_id": job_id})
                self.assertFalse(res["ok"])
                self.assertEqual(res["error_category"], ErrorCategory.JOB_NOT_FOUND.value)

            cont_wrong = self._call(
                "gemini",
                f"{wrong_peer}_continue",
                {
                    "conversation_id": conv_id,
                    "prompt": "wrong peer",
                    "source_classification": "synthetic",
                },
            )
            self.assertFalse(cont_wrong["ok"])
            self.assertEqual(cont_wrong["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)

            close_wrong = self._call("gemini", f"{wrong_peer}_close", {"conversation_id": conv_id})
            self.assertFalse(close_wrong["ok"])
            self.assertEqual(close_wrong["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)

        # Cross-caller isolation: codex/claude cannot access gemini's jobs/conversations.
        codex_view = self._call("codex", "claude_poll", {"job_id": first_jobs["claude"]})
        self.assertFalse(codex_view["ok"])
        self.assertEqual(codex_view["error_category"], ErrorCategory.JOB_NOT_FOUND.value)

        claude_view = self._call("claude", "codex_close", {"conversation_id": conversations["codex"]})
        self.assertFalse(claude_view["ok"])
        self.assertEqual(claude_view["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)

        # And gemini cannot access codex/claude's jobs/conversations.
        codex_started = self._call(
            "codex",
            "claude_start",
            {"prompt": "Owned by codex", "source_classification": "synthetic"},
        )
        self.assertTrue(codex_started["ok"], codex_started)
        self.sb.wait(codex_started["job_id"])

        anti_poll = self._call("gemini", "claude_poll", {"job_id": codex_started["job_id"]})
        self.assertFalse(anti_poll["ok"])
        self.assertEqual(anti_poll["error_category"], ErrorCategory.JOB_NOT_FOUND.value)

        anti_close = self._call("gemini", "claude_close", {"conversation_id": codex_started["conversation_id"]})
        self.assertFalse(anti_close["ok"])
        self.assertEqual(anti_close["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)

    def test_setup_bridge_serve_peer_gemini_smoke(self) -> None:
        payload = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        )
        proc = subprocess.run(
            [
                sys.executable,
                os.path.join(REPO, "setup_bridge.py"),
                "serve-peer",
                "--caller",
                "gemini",
                "--config",
                self.sb.config_path,
            ],
            input=payload.encode("utf-8"),
            capture_output=True,
            cwd=REPO,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        responses = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "agent-bridge (gemini caller)")
        tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
        self.assertEqual(len(tool_names), 12)
        self.assertIn("claude_start", tool_names)
        self.assertIn("codex_start", tool_names)


class ReliabilityReportDirectionTests(unittest.TestCase):
    def test_gemini_directions_counted_in_reliability_report(self) -> None:
        now = 1_700_000_100.0
        updated = "2023-11-14T22:14:50Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broker_dir = root / "broker"
            jobs_dir = broker_dir / "jobs"
            for idx, peer in enumerate(("claude", "codex")):
                job_dir = jobs_dir / f"job-{idx}"
                job_dir.mkdir(parents=True)
                (job_dir / "status.json").write_text(
                    json.dumps({
                        "caller": "gemini",
                        "peer": peer,
                        "status": "complete",
                        "updated_at": updated,
                    }),
                    encoding="utf-8",
                )
            cfg = SimpleNamespace(
                execution_queue_root=root / "execution",
                local_queue_root=root / "local",
                capacity_db=root / "capacity.sqlite3",
            )
            with mock.patch.object(
                reliability_report.broker_config, "load",
                return_value=SimpleNamespace(state_root=str(broker_dir)),
            ), mock.patch.object(
                reliability_report, "_orchestration_config",
                return_value=("/private/config", "ok"),
            ), mock.patch.object(
                reliability_report.orchestration_config, "load",
                return_value=cfg,
            ):
                report = reliability_report.build_report(7, now=now)

        self.assertEqual(
            report["consultations"]["by_direction"],
            {"gemini->claude": 1, "gemini->codex": 1},
        )


if __name__ == "__main__":
    unittest.main()
