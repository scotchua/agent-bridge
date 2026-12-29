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

    # A Review Desk this person turned on must not change what is counted here.
    @mock.patch("agent_bridge.chat.desk_store.desk_enabled", return_value=False)
    def test_server_initialize_and_tools_list(self, _desk) -> None:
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

    def test_client_derived_follows_route_parity(self):
        cfg = mock.Mock()
        cfg.raw = {}
        cfg.prompt_budget.return_value = 1000
        cfg.refused_classifications = ()
        cfg.peer_allowed_classifications.return_value = ("internal", "client_derived")
        cfg.peer_enabled.return_value = False

        cfg.client_derived_routes = set()
        for caller in ("claude", "codex", "gemini"):
            for peer in ("claude", "codex"):
                if caller == peer:
                    continue
                for classification in ("client-derived", "client_derived"):
                    with self.subTest(routes="off", caller=caller, peer=peer, classification=classification), self.assertRaises(BrokerError) as caught:
                        broker._validate_common(cfg, {"prompt": "question", "source_classification": classification}, broker.START_FIELDS, peer, caller=caller)
                    self.assertEqual(caught.exception.category, ErrorCategory.SOURCE_CLASSIFICATION_REFUSED)

        cfg.client_derived_routes = {"peer"}
        for caller in ("claude", "codex", "gemini"):
            for peer in ("claude", "codex"):
                if caller == peer:
                    continue
                for classification in ("client-derived", "client_derived"):
                    with self.subTest(routes="peer", caller=caller, peer=peer, classification=classification):
                        broker._validate_common(cfg, {"prompt": "question", "source_classification": classification}, broker.START_FIELDS, peer, caller=caller)
                schema = mcp_server.build_tools(caller, cfg)[f"{peer}_start"]["inputSchema"]
                self.assertIn("client_derived", schema["properties"]["source_classification"]["enum"])
                self.assertIn("client-derived", schema["properties"]["source_classification"]["enum"])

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


class ItemDMatrixAndHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_reader = claude_token._reader
        claude_token._reader = lambda: None
        self.sb = Sandbox()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        claude_token._reader = self._orig_reader
        self.sb.cleanup()

    def test_caller_peer_tool_ownership_matrix(self) -> None:
        expected_tools = {
            "codex": {f"claude_{op}" for op in EXPECTED_SUFFIXES},
            "claude": {f"codex_{op}" for op in EXPECTED_SUFFIXES},
            "gemini": {f"{peer}_{op}" for peer in ("claude", "codex") for op in EXPECTED_SUFFIXES},
        }
        for caller, allowed in expected_tools.items():
            server = mcp_server.Server(caller, self.sb.cfg)
            self.assertEqual(set(server.tools), allowed)
            for peer in ("claude", "codex"):
                for op in EXPECTED_SUFFIXES:
                    tool = f"{peer}_{op}"
                    if tool not in allowed:
                        res = server.call_tool({"name": tool, "arguments": {}})
                        self.assertTrue(res["isError"])
                        self.assertEqual(res["structuredContent"]["error_category"],
                                         ErrorCategory.INPUT_SCHEMA_INVALID.value)

        # Ownership across all (caller, peer) combinations.
        owned: list[tuple[str, str, str, str]] = []
        for caller, peer in (("codex", "claude"), ("claude", "codex"), ("gemini", "claude"), ("gemini", "codex")):
            started = broker.start(self.sb.cfg, caller, {"prompt": f"own {caller}->{peer}", "source_classification": "synthetic"}, peer=peer)
            self.sb.wait(started["job_id"])
            owned.append((caller, peer, started["job_id"], started["conversation_id"]))

        for owner_caller, owner_peer, job_id, conv_id in owned:
            for other_caller, allowed in expected_tools.items():
                server = mcp_server.Server(other_caller, self.sb.cfg)
                for peer in ("claude", "codex"):
                    if (other_caller, peer) == (owner_caller, owner_peer):
                        continue
                    if f"{peer}_poll" in allowed:
                        for op in ("poll", "read", "cancel"):
                            r = server.call_tool({"name": f"{peer}_{op}", "arguments": {"job_id": job_id}})
                            self.assertEqual(r["structuredContent"]["error_category"], ErrorCategory.JOB_NOT_FOUND.value)
                        r_cont = server.call_tool({"name": f"{peer}_continue", "arguments": {
                            "conversation_id": conv_id, "prompt": "hijack", "source_classification": "synthetic"}})
                        self.assertEqual(r_cont["structuredContent"]["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)
                        r_close = server.call_tool({"name": f"{peer}_close", "arguments": {"conversation_id": conv_id}})
                        self.assertEqual(r_close["structuredContent"]["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)

    def test_args_cannot_override_peer_all_verbs(self) -> None:
        server = mcp_server.Server("gemini", self.sb.cfg)
        cid = "00000000-0000-4000-8000-000000000001"
        for tool, args in (
            ("claude_start", {"prompt": "hi", "source_classification": "synthetic", "peer": "codex"}),
            ("claude_continue", {"conversation_id": cid, "prompt": "hi", "source_classification": "synthetic", "peer": "codex"}),
            ("claude_poll", {"job_id": cid, "peer": "codex"}),
            ("claude_cancel", {"job_id": cid, "peer": "codex"}),
            ("claude_read", {"job_id": cid, "peer": "codex"}),
            ("claude_close", {"conversation_id": cid, "peer": "codex"}),
        ):
            with self.subTest(tool=tool):
                res = server.call_tool({"name": tool, "arguments": args})
                self.assertEqual(res["structuredContent"]["error_category"], ErrorCategory.INPUT_UNKNOWN_FIELD.value)

    def test_legacy_records_without_peer_authorize_single_peer_only(self) -> None:
        cid = "00000000-0000-4000-8000-000000000777"
        jid = "00000000-0000-4000-8000-000000000888"
        jdir = store.secure_mkdir(self.sb.cfg.job_dir(jid))
        store.atomic_write_json(os.path.join(jdir, "request.json"), {
            "job_id": jid, "conversation_id": cid, "caller": "codex",
            "prompt": "legacy", "source_classification": "synthetic",
        })
        registry.write_status(self.sb.cfg, jid, "queued", conversation_id=cid, caller="codex", attempts=0)
        polled = broker.poll(self.sb.cfg, "codex", {"job_id": jid}, peer="claude")
        self.assertTrue(polled["ok"])
        with self.assertRaises(BrokerError) as caught:
            broker.poll(self.sb.cfg, "gemini", {"job_id": jid}, peer="claude")
        self.assertEqual(caught.exception.category, ErrorCategory.JOB_NOT_FOUND)

    def test_cross_caller_continue_never_reaches_preflight(self) -> None:
        started = broker.start(self.sb.cfg, "codex", {"prompt": "owner codex", "source_classification": "synthetic"})
        self.sb.wait(started["job_id"])
        with mock.patch.object(broker, "validate_handoff") as vh, \
             mock.patch.object(broker, "_request_preflight") as rp:
            with self.assertRaises(BrokerError) as caught:
                broker.continue_(self.sb.cfg, "gemini", {
                    "conversation_id": started["conversation_id"],
                    "prompt": "follow up",
                    "source_classification": "synthetic",
                }, peer="claude")
            self.assertEqual(caught.exception.category, ErrorCategory.CONVERSATION_NOT_FOUND)
            vh.assert_not_called()
            rp.assert_not_called()

    def test_client_info_persisted_and_three_arg_handler_supported(self) -> None:
        server = mcp_server.Server("gemini", self.sb.cfg)
        init_resp = server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "Antigravity", "version": "2.0.1"}},
        })
        self.assertIsNotNone(init_resp)
        start_res = server.call_tool({
            "name": "claude_start",
            "arguments": {"prompt": "check client_info", "source_classification": "synthetic"},
        })
        self.assertTrue(start_res["structuredContent"]["ok"])
        job_id = start_res["structuredContent"]["job_id"]
        self.sb.wait(job_id)
        req = store.read_json_atomic(os.path.join(self.sb.cfg.job_dir(job_id), "request.json"))
        self.assertEqual(req["client_info"], {"name": "Antigravity", "version": "2.0.1"})

        seen = []
        server.tools["claude_start"]["handler"] = lambda cfg, caller, args: (seen.append((caller, args)) or {"ok": True})
        custom = server.call_tool({"name": "claude_start", "arguments": {"prompt": "p", "source_classification": "synthetic"}})
        self.assertTrue(custom["structuredContent"]["ok"])
        self.assertEqual(seen[0][0], "gemini")

    def test_worker_cleared_prompt_refuses_cross_peer_replay(self) -> None:
        import redaction_handoff
        from agent_bridge import worker
        prep = redaction_handoff.Preparation(self.sb, "claude")
        prep.clearance["assembly"]["caller"] = "gemini"
        prep.publish()
        conv_id = prep.cid
        job_id = "00000000-0000-4000-8000-000000000999"
        workspace = store.secure_mkdir(self.sb.cfg.workspace("codex", conv_id))
        registry.create_conversation(self.sb.cfg, {
            "conversation_id": conv_id, "caller": "gemini", "peer": "codex",
            "peer_session_id": None, "workspace": workspace, "turns": 0, "closed": False,
        })
        schema, _ = self.sb.cfg.load_schema()
        schema_file = os.path.join(self.sb.root, "schema.json")
        store.atomic_write_bytes(schema_file, json.dumps(schema, indent=2, sort_keys=True).encode("utf-8"))
        jdir = store.secure_mkdir(self.sb.cfg.job_dir(job_id))
        pinned = broker.validate_handoff(self.sb.cfg, prep.args, "claude", conv_id, prep.session_id, resume=False, caller="gemini")
        req = {
            "job_id": job_id, "conversation_id": conv_id, "caller": "gemini", "peer": "codex",
            "resume": False, "prompt": prep.args["prompt"], "source_classification": prep.args["source_classification"],
            "preparation_dir": prep.args["preparation_dir"], "clearance_sha256": prep.args["clearance_sha256"],
            "redaction_handoff": pinned,
        }
        store.atomic_write_json(os.path.join(jdir, "request.json"), req)
        with self.assertRaises(BrokerError) as caught:
            worker._cleared_prompt(self.sb.cfg, req, pinned, prep.args["prompt"], schema, schema_file, None, False)
        self.assertEqual(caught.exception.category, ErrorCategory.INPUT_SCHEMA_INVALID)

    def test_mcp_disabled_verification_and_depth_guard(self) -> None:
        from agent_bridge import preflight
        from agent_bridge.backends import claude_backend, codex_backend

        for peer in ("claude", "codex"):
            started = broker.start(self.sb.cfg, "gemini", {"prompt": f"mcp check {peer}", "source_classification": "synthetic"}, peer=peer)
            status = self.sb.wait(started["job_id"])
            self.assertEqual(status["status"], "complete", status)
            prov = self.sb.provenance(started["job_id"])
            notes = prov["attempts"][0]["notes"]
            self.assertTrue(notes.get("mcp_disabled_verified"), notes)

        schema, _ = self.sb.cfg.load_schema()
        c_argv = claude_backend.build_argv(self.sb.cfg, schema, "sid-1", False, caller="gemini")
        preflight.assert_peer_mcp_disabled("claude", c_argv, {"AGENT_BRIDGE_DEPTH": "1"})
        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("claude", c_argv, {})
        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("claude", [a for a in c_argv if a != "--strict-mcp-config"], {"AGENT_BRIDGE_DEPTH": "1"})

        codex_home = os.path.expanduser(self.sb.cfg.peer("codex")["codex_home"])
        store.secure_mkdir(codex_home)
        x_argv = codex_backend.build_argv(self.sb.cfg, schema_file="/s", last_message_file="/m", thread_id=None, workspace=self.sb.root)
        preflight.assert_peer_mcp_disabled("codex", x_argv, {"AGENT_BRIDGE_DEPTH": "1", "CODEX_HOME": codex_home}, codex_home=codex_home)
        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("codex", x_argv + ["-c", "mcp_servers.x={}"], {"AGENT_BRIDGE_DEPTH": "1", "CODEX_HOME": codex_home}, codex_home=codex_home)

        env = dict(os.environ, AGENT_BRIDGE_DEPTH="1", PYTHONPATH=os.path.join(REPO, "src"))
        proc = subprocess.run(
            [sys.executable, "-m", "agent_bridge.mcp_server", "--caller", "gemini", "--config", self.sb.config_path],
            capture_output=True, text=True, cwd=REPO, env=env, timeout=20,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("recursive bridge invocation refused", proc.stderr)

    def test_bin_agent_bridge_mcp_and_canaries_support_gemini(self) -> None:
        sys.path.insert(0, os.path.join(REPO, "canaries"))
        import run_canaries
        canary = run_canaries.Canary(self.sb.cfg, "gemini", 30.0, peer="claude")
        self.assertEqual(canary.peer, "claude")
        with self.assertRaises(BrokerError):
            run_canaries.Canary(self.sb.cfg, "gemini", 30.0)
        cfg_dict = run_canaries.timeout_canary_config(self.sb.cfg, "gemini", peer="codex")
        self.assertTrue(cfg_dict["state_root"].endswith(os.path.join("canary-timeout", "gemini-codex")))
        with self.assertRaises(BrokerError):
            run_canaries.timeout_canary_config(self.sb.cfg, "gemini")
        with self.assertRaises(BrokerError):
            run_canaries.reachability_probe(self.sb.cfg, "gemini", 10.0)

        payload = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        )
        proc = subprocess.run(
            [os.path.join(REPO, "bin", "agent-bridge-mcp"), "--caller", "gemini", "--config", self.sb.config_path],
            input=payload.encode("utf-8"), capture_output=True, cwd=REPO, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        responses = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(responses[1]["result"]["tools"]), 12)

    def test_canary_runner_selects_each_gemini_direction(self) -> None:
        # Review CX1: the runner's entry point must reach both Gemini
        # directions, passing the chosen peer to every helper.
        sys.path.insert(0, os.path.join(REPO, "canaries"))
        import run_canaries
        for direction, peer in (("gemini-to-claude", "claude"), ("gemini-to-codex", "codex")):
            seen: list[tuple[str, str, str]] = []

            def probe(cfg, caller, timeout, *, peer=None, _seen=seen):
                _seen.append(("probe", caller, peer))
                return "environment_unavailable"

            def timeout_canary(cfg, caller, *, peer=None, _seen=seen):
                _seen.append(("timeout", caller, peer))
                return {}

            with tempfile.TemporaryDirectory() as out_dir, \
                    mock.patch.object(sys, "argv", ["run_canaries.py", "--direction", direction,
                                                    "--config", self.sb.config_path,
                                                    "--out", os.path.join(out_dir, "r.json")]), \
                    mock.patch.object(run_canaries.setup_cmd, "is_durable", return_value=True), \
                    mock.patch.object(run_canaries, "reachability_probe", side_effect=probe), \
                    mock.patch.object(run_canaries, "timeout_canary", side_effect=timeout_canary), \
                    mock.patch.object(run_canaries, "report", return_value=1):
                run_canaries.main()
            self.assertEqual(seen, [("probe", "gemini", peer), ("timeout", "gemini", peer)])


if __name__ == "__main__":
    unittest.main()
