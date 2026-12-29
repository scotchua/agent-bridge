"""Offline tests for P2 Gemini as consultation peer (`agy`)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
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
    config,
    consultation_hold,
    health,
    mcp_server,
    operator_settings,
    preflight,
    registry,
    schema_validate,
    send_binding,
    store,
    token_usage,
)
from agent_bridge.backends import gemini_backend  # noqa: E402
from agent_bridge.errors import BrokerError, ErrorCategory  # noqa: E402
from agent_bridge.platform import platform  # noqa: E402

FIXTURE_DIR = Path(TESTS_DIR) / "fixtures" / "gemini_stream"
FIXED_AGENT = "agent-bridge-consult-0123456789abcdef"
EXPECTED_SUFFIXES = ("start", "continue", "poll", "cancel", "read", "close")


class FixtureParsingTests(unittest.TestCase):
    def _read_fixture(self, name: str) -> bytes:
        return (FIXTURE_DIR / name).read_bytes()

    def test_plain_answer_fixture(self) -> None:
        raw = self._read_fixture("plain_answer.jsonl")
        for line in raw.splitlines():
            self.assertIsNone(gemini_backend.detect_tool_call_line(line))
        parsed = gemini_backend._parse_stream_json(raw)
        self.assertEqual(parsed["observed_ids"], ["8a78012f-1460-4f1e-a611-6f9caeb6807e"])
        self.assertEqual(parsed["agy_errors"], [])
        self.assertEqual(parsed["tool_events"], [])
        self.assertEqual(parsed["result"]["status"], "SUCCESS")
        self.assertEqual(parsed["result"]["structured_output"]["contract_version"], "2")
        usage = token_usage.gemini_stream_usage(parsed["events"], parsed["result"])
        self.assertTrue(usage["usage_present"])
        self.assertEqual(usage["usage_source"], "result.usage")
        self.assertEqual(usage["usage"]["input_tokens"], 6644)
        self.assertEqual(usage["usage"]["total_tokens"], 7041)

    def test_continue_turn_fixture(self) -> None:
        raw = self._read_fixture("continue_turn.jsonl")
        for line in raw.splitlines():
            self.assertIsNone(gemini_backend.detect_tool_call_line(line))
        parsed = gemini_backend._parse_stream_json(raw)
        self.assertEqual(parsed["observed_ids"], ["8a78012f-1460-4f1e-a611-6f9caeb6807e"])
        self.assertEqual(parsed["result"]["num_turns"], 2)
        self.assertIn("4", parsed["result"]["structured_output"]["summary"])

    def test_tool_call_fixture_triggers_abort(self) -> None:
        raw = self._read_fixture("tool_call_search_web.jsonl")
        detected = [gemini_backend.detect_tool_call_line(line) for line in raw.splitlines()]
        matches = [d for d in detected if d is not None]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["tool_name"], "search_web")
        parsed = gemini_backend._parse_stream_json(raw)
        self.assertEqual(len(parsed["tool_events"]), 1)

    def test_failure_fixtures(self) -> None:
        empty = gemini_backend._parse_stream_json(self._read_fixture("empty_response.jsonl"))
        self.assertEqual(empty["result"]["response"], "")
        self.assertIsNone(empty["result"].get("structured_output"))

        miss = gemini_backend._parse_stream_json(self._read_fixture("schema_miss.jsonl"))
        self.assertEqual(miss["result"]["status"], "SUCCESS")
        self.assertEqual(miss["result"].get("structured_output"), {"summary": "missing fields"})

        err = gemini_backend._parse_stream_json(self._read_fixture("agy_error.jsonl"))
        self.assertTrue(err["agy_errors"])
        self.assertIn("AGY_ERROR", err["agy_errors"][0])


class ConfigAndDisabledDefaultTests(unittest.TestCase):
    def test_default_repo_config_disables_gemini_peer(self) -> None:
        cfg = config.load(config.DEFAULT_CONFIG_PATH)
        self.assertIn("gemini", config.PEERS)
        self.assertIsNone(cfg.peer("gemini")["executable"])
        self.assertFalse(cfg.peer_enabled("gemini"))
        self.assertIn("GEMINI_API_KEY", config.Config.BANNED_ENV)
        self.assertIn("GOOGLE_API_KEY", config.Config.BANNED_ENV)
        self.assertIn("GOOGLE_GEMINI_BASE_URL", config.Config.BANNED_ENV)
        self.assertIn("AGY_ADC_AUTH", config.Config.BANNED_ENV)

        claude_tools = set(mcp_server.build_tools("claude", cfg))
        codex_tools = set(mcp_server.build_tools("codex", cfg))
        self.assertFalse(any(t.startswith("gemini_") for t in claude_tools))
        self.assertFalse(any(t.startswith("gemini_") for t in codex_tools))
        self.assertEqual(claude_tools, {f"codex_{s}" for s in EXPECTED_SUFFIXES})
        self.assertEqual(codex_tools, {f"claude_{s}" for s in EXPECTED_SUFFIXES})

    def test_gemini_executable_is_never_autodiscovered_from_path(self) -> None:
        cfg = config.load(config.DEFAULT_CONFIG_PATH)
        with mock.patch("shutil.which", return_value="/usr/local/bin/agy"):
            self.assertIsNone(preflight.resolve_executable(cfg, "gemini"))

    def test_direct_start_refuses_when_gemini_disabled(self) -> None:
        sb = Sandbox()
        self.addCleanup(sb.cleanup)
        with self.assertRaises(BrokerError) as ctx:
            broker.start(sb.cfg, "claude", {"prompt": "hi", "source_classification": "internal"}, peer="gemini")
        self.assertEqual(ctx.exception.category, ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)

    def test_banned_gemini_env_rejected_in_config(self) -> None:
        sb = Sandbox(enable_gemini=True)
        self.addCleanup(sb.cleanup)
        for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH"):
            with self.subTest(key=key):
                raw = json.loads(Path(sb.config_path).read_text(encoding="utf-8"))
                raw["peers"]["gemini"]["extra_env"] = {key: "secret"}
                p = os.path.join(sb.root, f"bad-{key}.json")
                Path(p).write_text(json.dumps(raw), encoding="utf-8")
                bad_cfg = config.load(p)
                with self.assertRaises(ValueError):
                    bad_cfg.peer_extra_env("gemini")


class PreflightGeminiTests(unittest.TestCase):
    def _valid_argv(self) -> list[str]:
        return [
            "/path/to/agy",
            "--sandbox",
            "--no-server",
            "--disable-slash-commands",
            "--output-format", "stream-json",
            "--input-format", "stream-json",
            "--json-schema", "/tmp/schema.json",
            "--print-timeout", "300s",
            "--agent", FIXED_AGENT,
        ]

    def test_no_tools_agent_is_required(self) -> None:
        # Review GP2-C1: the no-tools agent must be selected, written, and reported.
        env = {"AGENT_BRIDGE_DEPTH": "1", "HOME": "/tmp/x"}
        argv = self._valid_argv()
        for bad in ("other-agent", "", "agent-bridge-consult", "agent-bridge-consult-XYZ"):
            mutated = [*argv]
            mutated[mutated.index(FIXED_AGENT)] = bad
            with self.subTest(agent=bad), self.assertRaises(BrokerError):
                preflight.assert_peer_mcp_disabled("gemini", mutated, env)
        no_agent = [t for t in argv if t not in ("--agent", FIXED_AGENT)]
        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("gemini", no_agent, env)
        # Review GP2-C1 round 2: a fresh random name per attempt, so nothing can shadow it.
        names = {gemini_backend.new_agent_name() for _ in range(50)}
        self.assertEqual(len(names), 50)
        self.assertTrue(all(gemini_backend.AGENT_NAME_RE.match(n) for n in names))
        name = gemini_backend.new_agent_name()
        with tempfile.TemporaryDirectory() as ws:
            path = gemini_backend.write_agent_definition(ws, name)
            text = Path(path).read_text()
            self.assertIn("tools: [finish]\n", text)
            self.assertIn(f"name: {name}\n", text)
            self.assertTrue(path.endswith(f".agents/agents/{name}.md"))
        with self.assertRaises(BrokerError):
            gemini_backend.agent_definition("agent-bridge-consult")
        good = ('{"event":"init","init":{"agent":"%s"}}' % name).encode()
        self.assertIsNone(gemini_backend.detect_tool_call_line(good, name))
        other = gemini_backend.new_agent_name()
        self.assertIsNotNone(gemini_backend.detect_tool_call_line(good, other))
        for bad_init in (b'{"event":"init","init":{}}', b'{"event":"init","init":{"agent":"x"}}',
                         b'{"event":"init"}', b'{"event":"init","init":{"agent":"agent-bridge-consult"}}'):
            self.assertIsNotNone(gemini_backend.detect_tool_call_line(bad_init), bad_init)

    def test_tool_gate_denies_everything_but_finish(self) -> None:
        # Review GP2-C1 (new approach): the agy PreToolUse gate itself.
        import subprocess
        from agent_bridge.backends import gemini_tool_gate as gate
        allow = {"decision": "allow"}
        for raw, want in (
            ('{"toolCall":{"name":"finish","args":{}}}', allow),
            ('{"toolCall":{"name":"manage_task","args":{"Action":"kill"}}}', None),
            ('{"toolCall":{"name":"run_command"}}', None),
            ('{"toolCall":{"name":"Finish"}}', None),
            ('{"toolCall":{"name":["finish"]}}', None),
            ('{"toolCall":"finish"}', None),
            ('{"name":"finish"}', None),
            ("[]", None), ("", None), ("not json", None), ("null", None),
        ):
            with self.subTest(raw=raw):
                got = gate.decide(raw)
                if want is None:
                    self.assertEqual(got["decision"], "deny")
                    self.assertTrue(got["reason"])
                else:
                    self.assertEqual(got, want)
        # As agy runs it: isolated interpreter, absolute path, one JSON line, exit 0.
        config = gemini_backend.tool_gate_config()
        handler = config["agent-bridge-tool-gate"]["PreToolUse"][0]
        self.assertEqual(handler["matcher"], "*")
        command = handler["hooks"][0]["command"]
        self.assertIn(" -I ", command)
        for raw, decision in (('{"toolCall":{"name":"manage_task"}}', "deny"),
                              ('{"toolCall":{"name":"finish"}}', "allow"),
                              ("\xff garbage", "deny")):
            proc = subprocess.run(["/bin/sh", "-c", command], input=raw, capture_output=True,
                                  text=True, timeout=30, env={})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = proc.stdout.splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["decision"], decision)
        with self.assertRaises(BrokerError):
            gemini_backend.tool_gate_config("python3")  # never a bare name on PATH
        with tempfile.TemporaryDirectory() as tmp:
            not_exec = os.path.join(tmp, "python")
            Path(not_exec).write_text("")
            for bad in (os.path.join(tmp, "missing-python"), not_exec, tmp):
                with self.subTest(interpreter=bad), self.assertRaises(BrokerError):
                    gemini_backend.tool_gate_config(bad)  # review GP2-C10
        with tempfile.TemporaryDirectory() as ws:
            path = gemini_backend.write_tool_gate(ws)
            self.assertTrue(path.endswith(".agents/hooks.json"))
            self.assertEqual(json.loads(Path(path).read_text()), config)

    def test_stream_guard_requires_init_first_and_never_raises(self) -> None:
        # Review GP2-C8 / GP2-C9.
        name = gemini_backend.new_agent_name()
        init = ('{"event":"init","init":{"agent":"%s"}}' % name).encode()
        step = b'{"event":"step_update","step_update":{"step_type":"agent_response"}}'
        result = b'{"event":"result","result":{"status":"SUCCESS"}}'
        g = gemini_backend.StreamGuard(name)
        self.assertIsNotNone(g(step))  # step before init
        g = gemini_backend.StreamGuard(name)
        self.assertIsNotNone(g(result))  # result before init
        g = gemini_backend.StreamGuard(name)
        self.assertIsNone(g(b"AGY_ERROR: early diagnostic"))
        self.assertIsNone(g(init))
        self.assertTrue(g.init_verified)
        self.assertIsNone(g(step))
        self.assertIsNone(g(result))
        self.assertIsNotNone(g(init))  # duplicate init
        for weird in (b'{"event":["init"]}', b'{"event":{"x":1}}', b'{"event":null}', b"\xff\xfe{",
                      b"AGY_ERRORx no colon"):
            with self.subTest(weird=weird):
                self.assertIsNotNone(gemini_backend.StreamGuard(name)(weird))
        # A stream with a valid result but no init never counts as verified.
        parsed = gemini_backend._parse_stream_json(step + b"\n" + result + b"\n", name)
        self.assertFalse(parsed["init_verified"])
        self.assertTrue(parsed["tool_events"])

    def test_prompt_never_in_argv(self) -> None:
        # Review GP2-C4: prompt flags and session-escaping flags are refused.
        env = {"AGENT_BRIDGE_DEPTH": "1", "HOME": "/tmp/x"}
        for extra in (["-p", "hello"], ["--print", "x"], ["--prompt=x"], ["-c"], ["--add-dir", "/"],
                      ["--server"], ["--remote-agent"]):
            with self.subTest(extra=extra), self.assertRaises(BrokerError):
                preflight.assert_peer_mcp_disabled("gemini", [*self._valid_argv(), *extra], env)
        no_input = [t for t in self._valid_argv()]
        idx = no_input.index("--input-format")
        del no_input[idx:idx + 2]
        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("gemini", no_input, env)
        line = gemini_backend.stdin_message("secret question")
        self.assertEqual(json.loads(line)["message"]["content"], "secret question")

    def test_valid_passes_and_mutations_fail_closed(self) -> None:
        env = {"AGENT_BRIDGE_DEPTH": "1", "HOME": "/tmp/x"}
        preflight.assert_peer_mcp_disabled("gemini", self._valid_argv(), env)

        for bad_env in (
            {"HOME": "/tmp/x"},
            {"AGENT_BRIDGE_DEPTH": "0"},
            {**env, "GEMINI_API_KEY": "k"},
            {**env, "GOOGLE_API_KEY": "k"},
            {**env, "GOOGLE_GEMINI_BASE_URL": "https://x"},
            {**env, "AGY_ADC_AUTH": "1"},
        ):
            with self.subTest(bad_env=list(bad_env)), self.assertRaises(BrokerError):
                preflight.assert_peer_mcp_disabled("gemini", self._valid_argv(), bad_env)

        for bad_flag in ("--sandbox", "--no-server", "--disable-slash-commands"):
            argv = [tok for tok in self._valid_argv() if tok != bad_flag]
            with self.subTest(missing=bad_flag), self.assertRaises(BrokerError):
                preflight.assert_peer_mcp_disabled("gemini", argv, env)

        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("gemini", [*self._valid_argv(), "--dangerously-skip-permissions"], env)

        bad_fmt = [*self._valid_argv()]
        bad_fmt[bad_fmt.index("stream-json")] = "json"
        with self.assertRaises(BrokerError):
            preflight.assert_peer_mcp_disabled("gemini", bad_fmt, env)


class PrintTimeoutTests(unittest.TestCase):
    def test_only_the_tools_own_timeout_record_counts(self) -> None:
        hit = b'AGY_ERROR: {"reason":"print_timeout"}'
        self.assertTrue(gemini_backend.print_timed_out(hit))
        self.assertTrue(gemini_backend.print_timed_out(b"[agy] note\r\n" + hit + b"\r\n"))
        for stderr in (b"", b"print timeout after 4m52s", b"AGY_ERROR: print_timeout",
                       b'AGY_ERROR: ["print_timeout"]', b'AGY_ERROR: {"reason":"other"}',
                       b'{"reason":"print_timeout"}', b"AGY_ERROR: {broken", b"\xff\xfe"):
            self.assertFalse(gemini_backend.print_timed_out(stderr), stderr)


class GuardedStreamReadTests(unittest.TestCase):
    """Review GP2-C11 / GP2-C12, through the current platform's reader."""

    def _spawn(self, code: str):
        import subprocess
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)

    def _reap(self, proc) -> None:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=10)

    def test_short_flushed_record_aborts_before_eof(self) -> None:
        # GP2-C11: a short record flushed while stdout stays open must reach the
        # line check promptly, not after a full buffer or EOF.
        import time
        proc = self._spawn(
            "import sys,time; sys.stdout.write('{\"event\":\"tool\"}\\n'); sys.stdout.flush(); time.sleep(30)")
        started = time.monotonic()
        try:
            _, aborted, detail = platform.read_streams_with_line_abort(
                proc, "", 20.0, 1 << 20, 1 << 20, 0.5,
                lambda line: {"reason": "seen"} if b"tool" in line else None)
        finally:
            self._reap(proc)
        self.assertTrue(aborted)
        self.assertEqual(detail, {"reason": "seen"})
        self.assertLess(time.monotonic() - started, 10.0)

    def test_read_fault_in_guarded_run_is_not_eof(self) -> None:
        # GP2-C12: a read error after valid output aborts the guarded run.
        proc = self._spawn(
            "import sys,time; sys.stdout.write('{\"ok\":1}\\n'); sys.stdout.flush(); time.sleep(1)")
        real = proc.stdout
        calls = {"n": 0}

        class Faulty:
            def fileno(self):
                return real.fileno()

            def read(self, n=-1):
                calls["n"] += 1
                if calls["n"] == 1:
                    return os.read(real.fileno(), n if n and n > 0 else 65536)
                raise OSError("simulated read fault")

            read1 = read

            def close(self):
                real.close()

        proc.stdout = Faulty()
        try:
            _, aborted, detail = platform.read_streams_with_line_abort(
                proc, "", 20.0, 1 << 20, 1 << 20, 0.5, lambda line: None)
        finally:
            self._reap(proc)
        self.assertTrue(aborted)
        self.assertEqual(detail["reason"], "stream_read_error")
        self.assertEqual(detail["stream"], "stdout")


class GeminiPeerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_reader = claude_token._reader
        claude_token._reader = lambda: None
        self.sb = Sandbox(enable_gemini=True)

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

    def test_default_peer_survives_enabling_gemini(self) -> None:
        # Review GP2-D1: callers that never name a peer (Agent Room adapters)
        # must keep their original peer once gemini is enabled.
        self.assertTrue(self.sb.cfg.peer_enabled("gemini"))
        self.assertEqual(broker.resolve_peer("claude", cfg=self.sb.cfg), "codex")
        self.assertEqual(broker.resolve_peer("codex", cfg=self.sb.cfg), "claude")
        with self.assertRaises(BrokerError):
            broker.resolve_peer("gemini", cfg=self.sb.cfg)
        self.assertEqual(broker.resolve_peer("claude", "gemini", cfg=self.sb.cfg), "gemini")

    def test_unknown_stream_event_is_treated_as_tool_use(self) -> None:
        # Review GP2-N1: an unverified top-level event fails closed.
        for line in (b'{"event":"subagent_update","conversation_id":"x"}',
                     b'{"event":"timer","conversation_id":"x"}',
                     b'{"conversation_id":"x"}'):
            self.assertIsNotNone(gemini_backend.detect_tool_call_line(line), line)
        for line in (b'{"event":"init","conversation_id":"x","init":{"agent":"agent-bridge-consult-0123456789abcdef"}}',
                     b'{"event":"result","result":{"status":"SUCCESS"}}',
                     b'AGY_ERROR: {"short_error":"x"}', b""):
            self.assertIsNone(gemini_backend.detect_tool_call_line(line), line)
        # Review GP2-C2: unparseable or structurally unknown records fail closed.
        for line in (b"not json", b"[1,2]", b"{broken", b'{"event":"step_update","step_update":"x"}',
                     b'{"event":"step_update","step_update":{"conversation_id":"x"}}'):
            self.assertIsNotNone(gemini_backend.detect_tool_call_line(line), line)

    def test_error_step_without_tool_fields_is_not_tool_use(self) -> None:
        step = {"conversation_id": "x", "step_index": 4, "state": "DONE", "step_type": "error_message"}
        for extra in ({}, {"duration_seconds": 300.1}):
            line = json.dumps({"event": "step_update", "step_update": {**step, **extra}}).encode()
            self.assertIsNone(gemini_backend.detect_tool_call_line(line), line)
        for event in ({"event": "step_update", "step_update": {**step, "tool_name": "search_web"}},
                      {"event": "step_update", "step_update": {**step, "tool_info": None}},
                      {"event": "step_update", "step_update": {**step, "toolCall": {}}},
                      {"event": "step_update", "tool_name": "search_web", "step_update": step},
                      {"event": "step_update", "step_update": {**step, "step_type": "error"}},
                      {"event": "step_update", "step_update": {**step, "step_type": "error_message_tool"}},
                      {"event": "tool_error", "step_update": step}):
            self.assertIsNotNone(gemini_backend.detect_tool_call_line(json.dumps(event).encode()), event)
        # Every other kind of record is held to the same rule.
        for event in ({"event": "step_update", "step_update": {"step_type": "agent_response", "toolCall": None}},
                      {"event": "step_update", "step_update": {"step_type": "thought", "tool_calls": []}},
                      {"event": "step_update", "toolUse": {}, "step_update": {"step_type": "finish"}},
                      {"event": "result", "tool_calls": [], "result": {"status": "SUCCESS"}}):
            self.assertIsNotNone(gemini_backend.detect_tool_call_line(json.dumps(event).encode()), event)
        # It still may not come before the init record that proves the agent.
        guard = gemini_backend.StreamGuard(FIXED_AGENT)
        self.assertEqual(guard(json.dumps({"event": "step_update", "step_update": step}).encode())["reason"],
                         "record_before_init")

    def test_error_step_lets_the_run_finish_and_report(self) -> None:
        cases = [
            ("error_step_recovers", None, 1),
            # One plain retry, the same as any other failed Gemini process.
            ("error_step_agy_error", ErrorCategory.PEER_NONZERO_EXIT, 2),
            ("error_step_silent", ErrorCategory.PEER_NONZERO_EXIT, 2),
            ("error_step_empty", ErrorCategory.PEER_NONZERO_EXIT, 2),
            # Real tool use is still refused at once and never retried.
            ("error_step_then_tool", ErrorCategory.PEER_TOOL_USE_REFUSED, 1),
            ("error_step_tool", ErrorCategory.PEER_TOOL_USE_REFUSED, 1),
        ]
        for mode, category, attempts in cases:
            with self.subTest(mode=mode):
                self.sb.env(FAKE_GEMINI_MODE=mode)
                started = self._call("claude", "gemini_start", {
                    "prompt": f"Test {mode}", "source_classification": "synthetic"})
                status = self.sb.wait(started["job_id"], timeout=30.0)
                self.assertEqual(status["status"], "failed" if category else "complete", status)
                self.assertEqual(status["error_category"], category.value if category else "ok")
                self.assertEqual(status["attempts"], attempts)
                notes = self.sb.provenance(started["job_id"])["attempts"][0]["notes"]
                if category is not ErrorCategory.PEER_TOOL_USE_REFUSED:
                    self.assertEqual(notes["provider_error_steps"], 1)

    def test_executable_never_falls_back_to_path(self) -> None:
        # Review GP2-C3: no configured executable means refusal, not a PATH lookup.
        with mock.patch.object(gemini_backend.preflight, "resolve_executable", return_value=None):
            with self.assertRaises(BrokerError) as ctx:
                gemini_backend._executable(self.sb.cfg)
        self.assertEqual(ctx.exception.category, ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)

    def test_line_abort_never_silently_falls_back(self) -> None:
        # Review GP2-N2: a platform without the live line check refuses to spawn.
        from agent_bridge import runner
        stub = mock.Mock(spec=["read_streams_with_caps"])
        with mock.patch.object(runner, "platform", stub):
            with self.assertRaises(RuntimeError):
                runner.run([sys.executable, "-c", "print(1)"], cwd=self.sb.root, env={},
                           stdin_data="", timeout=5, grace=1, stdout_cap=1000,
                           stderr_cap=1000, abort_on_stdout_line=lambda _l: None)
        stub.assert_not_called()

    def test_mcp_exposes_gemini_to_claude_and_codex_and_end_to_end_works(self) -> None:
        self.assertEqual(
            set(mcp_server.build_tools("claude", self.sb.cfg)),
            {f"{p}_{s}" for p in ("codex", "gemini") for s in EXPECTED_SUFFIXES},
        )
        self.assertEqual(
            set(mcp_server.build_tools("codex", self.sb.cfg)),
            {f"{p}_{s}" for p in ("claude", "gemini") for s in EXPECTED_SUFFIXES},
        )
        log_file = self.sb.marker("agy.jsonl")
        self.sb.env(FAKE_GEMINI_LOG=log_file, FAKE_GEMINI_SESSION_ID="agy-conv-abc123")

        with mock.patch.dict(os.environ, {
            "GEMINI_API_KEY": "should-be-stripped",
            "GOOGLE_API_KEY": "should-be-stripped",
            "GOOGLE_GEMINI_BASE_URL": "https://should-be-stripped",
            "AGY_ADC_AUTH": "should-be-stripped",
        }):
            for caller in ("claude", "codex"):
                with self.subTest(caller=caller):
                    started = self._call(caller, "gemini_start", {
                        "prompt": f"Review from {caller}",
                        "source_classification": "synthetic",
                    })
                    self.assertTrue(started["ok"], started)
                    self.assertEqual(started["peer"], "gemini")
                    status = self.sb.wait(started["job_id"])
                    self.assertEqual(status["status"], "complete", status)
                    read_res = self._call(caller, "gemini_read", {"job_id": started["job_id"]})
                    self.assertTrue(read_res["ok"], read_res)
                    self.assertEqual(read_res["peer"], "gemini")
                    self.assertEqual(read_res["peer_response"]["summary"], "fake gemini answer")

                    prov = self.sb.provenance(started["job_id"])
                    self.assertEqual(prov["caller"], caller)
                    self.assertEqual(prov["peer"], "gemini")
                    self.assertEqual(prov["peer_session_id"], "agy-conv-abc123")
                    self.assertTrue(prov["token_usage"]["usage_present"])
                    self.assertEqual(prov["token_usage"]["usage"]["input_tokens"], 250)
                    self.assertEqual(prov["token_usage"]["usage"]["total_tokens"], 330)

                    cont = self._call(caller, "gemini_continue", {
                        "conversation_id": started["conversation_id"],
                        "prompt": "Second turn",
                        "source_classification": "synthetic",
                    })
                    self.assertTrue(cont["ok"], cont)
                    st2 = self.sb.wait(cont["job_id"])
                    self.assertEqual(st2["status"], "complete", st2)
                    rd2 = self._call(caller, "gemini_read", {"job_id": cont["job_id"]})
                    self.assertEqual(rd2["peer_response"]["summary"], "fake gemini continuation answer")

                    closed = self._call(caller, "gemini_close", {"conversation_id": started["conversation_id"]})
                    self.assertTrue(closed["closed"])

        entries = [json.loads(line) for line in Path(log_file).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 4)
        for idx, entry in enumerate(entries):
            argv = entry["argv"]
            self.assertIn("--sandbox", argv)
            self.assertIn("--no-server", argv)
            self.assertIn("--disable-slash-commands", argv)
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertEqual(entry["agent_bridge_depth"], "1")
            self.assertEqual(entry["banned_env_present"], [])
            self.assertIn("workspace", entry["cwd"])
            # Review GP2-C1 (new approach): every turn, fresh and resumed, runs
            # with the PreToolUse gate that denies tools and allows finish.
            self.assertEqual(entry["tool_gate"], {"present": True, "decisions": {
                "agent-bridge-tool-gate:manage_task": "deny",
                "agent-bridge-tool-gate:finish": "allow",
            }}, entry["tool_gate"])
            if idx % 2 == 1:
                self.assertIn("--conversation", argv)
                self.assertEqual(argv[argv.index("--conversation") + 1], "agy-conv-abc123")

    def test_missing_agy_usage_is_explicitly_absent(self) -> None:
        self.sb.env(FAKE_GEMINI_MODE="missing_usage")
        started = self._call("claude", "gemini_start", {
            "prompt": "No usage fixture",
            "source_classification": "synthetic",
        })
        self.assertTrue(started["ok"], started)
        status = self.sb.wait(started["job_id"])
        self.assertEqual(status["status"], "complete", status)
        usage = self.sb.provenance(started["job_id"])["token_usage"]
        self.assertFalse(usage["usage_present"])
        self.assertIsNone(usage["usage"])
        self.assertEqual(usage["usage_absent_reason"],
                         "agy_result_and_response_step_usage_missing")

    def test_realtime_tool_call_kill_deterministically_refuses_without_orphans(self) -> None:
        for tool_name in ("search_web", "invoke_subagent", "schedule", "send_message"):
            with self.subTest(tool_name=tool_name):
                pid_log = self.sb.marker(f"pids-{tool_name}.log")
                self.sb.env(
                    FAKE_GEMINI_MODE="tool_call",
                    FAKE_GEMINI_TOOL_NAME=tool_name,
                    FAKE_GEMINI_SLEEP="60",
                    FAKE_GEMINI_PID_LOG=pid_log,
                )
                started = self._call("claude", "gemini_start", {
                    "prompt": f"Trigger {tool_name}",
                    "source_classification": "synthetic",
                })
                status = self.sb.wait(started["job_id"], timeout=15.0)
                self.assertEqual(status["status"], "failed", status)
                self.assertEqual(status["error_category"], ErrorCategory.PEER_TOOL_USE_REFUSED.value)
                self.assertEqual(status["attempts"], 1)
                prov = self.sb.provenance(started["job_id"])
                self.assertEqual(prov["attempt_count"], 1)
                self.assertEqual(prov["attempts"][0]["notes"]["tool_use_refused"]["tool_name"], tool_name)
                pids = [int(p) for p in Path(pid_log).read_text(encoding="utf-8").splitlines() if p.strip()]
                self.assertGreaterEqual(len(pids), 1)
                for pid in pids:
                    self.assertFalse(platform.process_alive(pid), f"pid {pid} survived group kill")

    def test_fail_closed_modes_and_timeout_cleanup(self) -> None:
        cases = [
            ("empty", ErrorCategory.PEER_OUTPUT_MALFORMED.value),
            ("schema_miss", ErrorCategory.PEER_OUTPUT_MALFORMED.value),
            ("schema_invalid", ErrorCategory.PEER_OUTPUT_SCHEMA_INVALID.value),
            ("status_error", ErrorCategory.PEER_NONZERO_EXIT.value),
            ("agy_error", ErrorCategory.PEER_NONZERO_EXIT.value),
            ("auth_error", ErrorCategory.PEER_AUTH_FAILURE.value),
            ("nonzero", ErrorCategory.PEER_NONZERO_EXIT.value),
            ("missing_session", ErrorCategory.PEER_SESSION_ID_MISSING.value),
        ]
        for mode, expected_cat in cases:
            with self.subTest(mode=mode):
                self.sb.env(FAKE_GEMINI_MODE=mode)
                started = self._call("codex", "gemini_start", {
                    "prompt": f"Test {mode}",
                    "source_classification": "synthetic",
                })
                status = self.sb.wait(started["job_id"])
                self.assertEqual(status["status"], "failed", status)
                self.assertEqual(status["error_category"], expected_cat)
                if mode == "auth_error":
                    self.assertEqual(status["attempts"], 1)

        # agy's own time limit is a timeout, with or without partial text, and
        # is not sent back to the peer as a badly shaped reply.
        for partial in ("", "Half an answ"):
            with self.subTest(partial=partial):
                self.sb.env(FAKE_GEMINI_MODE="print_timeout", FAKE_GEMINI_PARTIAL=partial)
                started = self._call("codex", "gemini_start", {
                    "prompt": "Test print timeout",
                    "source_classification": "synthetic",
                })
                status = self.sb.wait(started["job_id"])
                self.assertEqual(status["status"], "timed_out", status)
                self.assertEqual(status["error_category"], ErrorCategory.PEER_TIMEOUT.value)
                self.assertEqual(status["attempts"], 1)

        # Session migration on continue must fail closed with peer_session_migrated.
        # The same holds when the reply was also cut off by the time limit.
        for mode in ("migrate_session", "migrate_timeout"):
            with self.subTest(mode=mode):
                self.sb.env(FAKE_GEMINI_MODE="ok", FAKE_GEMINI_SESSION_ID=f"agy-orig-{mode}")
                s1 = self._call("claude", "gemini_start", {"prompt": "t1", "source_classification": "synthetic"})
                self.assertEqual(self.sb.wait(s1["job_id"])["status"], "complete")
                self.sb.env(FAKE_GEMINI_MODE=mode, FAKE_GEMINI_SESSION_ID="")
                s2 = self._call("claude", "gemini_continue", {
                    "conversation_id": s1["conversation_id"],
                    "prompt": "t2",
                    "source_classification": "synthetic",
                })
                st2 = self.sb.wait(s2["job_id"])
                self.assertEqual(st2["status"], "failed")
                self.assertEqual(st2["error_category"], ErrorCategory.PEER_SESSION_MIGRATED.value)

    def test_three_by_three_caller_peer_ownership_isolation(self) -> None:
        self.sb.env(FAKE_GEMINI_MODE="ok")
        jobs: dict[tuple[str, str], dict] = {}
        pairs = [
            ("claude", "codex"), ("claude", "gemini"),
            ("codex", "claude"), ("codex", "gemini"),
            ("gemini", "claude"), ("gemini", "codex"),
        ]
        for caller, peer in pairs:
            started = self._call(caller, f"{peer}_start", {
                "prompt": f"{caller}->{peer}",
                "source_classification": "synthetic",
            })
            st = self.sb.wait(started["job_id"])
            self.assertEqual(st["status"], "complete", st)
            jobs[(caller, peer)] = started

        for caller, peer in pairs:
            own = jobs[(caller, peer)]
            for other_caller, other_peer in pairs:
                if (other_caller, other_peer) == (caller, peer):
                    continue
                other = jobs[(other_caller, other_peer)]
                with self.subTest(actor=(caller, peer), target=(other_caller, other_peer)):
                    for op, arg in (
                        ("poll", {"job_id": other["job_id"]}),
                        ("read", {"job_id": other["job_id"]}),
                        ("cancel", {"job_id": other["job_id"]}),
                    ):
                        res = self._call(caller, f"{peer}_{op}", arg)
                        self.assertFalse(res["ok"])
                        self.assertEqual(res["error_category"], ErrorCategory.JOB_NOT_FOUND.value)
                    res_close = self._call(caller, f"{peer}_close", {"conversation_id": other["conversation_id"]})
                    self.assertFalse(res_close["ok"])
                    self.assertEqual(res_close["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)
                    res_cont = self._call(caller, f"{peer}_continue", {
                        "conversation_id": other["conversation_id"],
                        "prompt": "hijack",
                        "source_classification": "synthetic",
                    })
                    self.assertFalse(res_cont["ok"])
                    self.assertEqual(res_cont["error_category"], ErrorCategory.CONVERSATION_NOT_FOUND.value)
            # Own read succeeds.
            self.assertTrue(self._call(caller, f"{peer}_read", {"job_id": own["job_id"]})["ok"])

        # Self-consultation never exists and resolve_peer refuses it.
        for svc in ("claude", "codex", "gemini"):
            with self.assertRaises(BrokerError) as ctx:
                broker.resolve_peer(svc, svc, cfg=self.sb.cfg)
            self.assertEqual(ctx.exception.category, ErrorCategory.INPUT_SCHEMA_INVALID)

    def test_client_derived_parity_for_gemini_caller_and_peer(self) -> None:
        settings_home = os.environ["HOME"]
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(operator_settings.STATE_ENV, None)
            # Default: refused for gemini as caller AND gemini as peer.
            for caller, peer in (("gemini", "claude"), ("claude", "gemini"), ("codex", "gemini")):
                res = self._call(caller, f"{peer}_start", {
                    "prompt": "clean client design note",
                    "source_classification": "client_derived",
                })
                self.assertFalse(res["ok"])
                self.assertEqual(res["error_category"], ErrorCategory.SOURCE_CLASSIFICATION_REFUSED.value)

            # Opt in "peer" once under the active test HOME: works uniformly for gemini as caller AND peer.
            settings_path = operator_settings.create(["peer"], home=settings_home, environ={})
            self.addCleanup(lambda: os.path.exists(settings_path) and os.unlink(settings_path))
            sb2 = Sandbox(enable_gemini=True)
            self.addCleanup(sb2.cleanup)
            for caller, peer in (("gemini", "claude"), ("claude", "gemini"), ("codex", "gemini")):
                started, status, read_res = sb2.run_to_completion(
                    caller, peer=peer, prompt="clean client design note", classification="client_derived",
                )
                self.assertEqual(status["status"], "complete", status)
                self.assertTrue(read_res["ok"], read_res)

    def test_per_direction_concurrency_and_holds(self) -> None:
        sb2 = Sandbox(
            enable_gemini=True,
            limits={"max_concurrent_jobs": 2, "max_concurrent_jobs_per_direction": 1},
        )
        self.addCleanup(sb2.cleanup)
        sb2.env(FAKE_GEMINI_MODE="hang", FAKE_CLAUDE_MODE="ok")
        # Acquire active slot for claude->gemini and codex->gemini
        j1 = broker.start(sb2.cfg, "claude", {"prompt": "hold1", "source_classification": "synthetic"}, peer="gemini")
        try:
            with self.assertRaises(BrokerError) as ctx1:
                broker.start(sb2.cfg, "claude", {"prompt": "hold2", "source_classification": "synthetic"}, peer="gemini")
            self.assertEqual(ctx1.exception.category, ErrorCategory.CONCURRENCY_LIMIT)

            j2 = broker.start(sb2.cfg, "codex", {"prompt": "hold3", "source_classification": "synthetic"}, peer="gemini")
            try:
                # Global cap (2) now full even for claude->codex
                with self.assertRaises(BrokerError) as ctx2:
                    broker.start(sb2.cfg, "claude", {"prompt": "hold4", "source_classification": "synthetic"}, peer="codex")
                self.assertEqual(ctx2.exception.category, ErrorCategory.CONCURRENCY_LIMIT)
            finally:
                broker.cancel(sb2.cfg, "codex", {"job_id": j2["job_id"]}, peer="gemini")
                st2 = registry.reconcile(sb2.cfg, j2["job_id"])
                if st2.get("worker_pid"):
                    platform.terminate_process_tree(int(st2["worker_pid"]), 1.0)
        finally:
            broker.cancel(sb2.cfg, "claude", {"job_id": j1["job_id"]}, peer="gemini")
            st1 = registry.reconcile(sb2.cfg, j1["job_id"])
            if st1.get("worker_pid"):
                platform.terminate_process_tree(int(st1["worker_pid"]), 1.0)

        # Verify per-direction hold markers & refresh scoping across claude->gemini vs codex->gemini.
        sb3 = Sandbox(enable_gemini=True)
        self.addCleanup(sb3.cleanup)
        for caller in ("claude", "codex"):
            cid = f"00000000-0000-4000-8000-00000000000{1 if caller == 'claude' else 2}"
            jid = f"10000000-0000-4000-8000-00000000000{1 if caller == 'claude' else 2}"
            store.secure_mkdir(sb3.cfg.workspace("gemini", cid))
            registry.create_conversation(sb3.cfg, {
                "conversation_id": cid, "caller": caller, "peer": "gemini",
                "source_classification": "synthetic", "client_derived_seen": False,
                "peer_session_id": None, "workspace": sb3.cfg.workspace("gemini", cid),
                "turns": 0, "closed": False, "active_job_id": jid,
                "created_at": store.utc_now(), "updated_at": store.utc_now(),
            })
            broker._prepare_job(sb3.cfg, caller, "gemini", cid, jid, {
                "prompt": "held question", "source_classification": "synthetic",
            }, resume=False)
            consultation_hold.mark(sb3.cfg, jid, "gemini", caller=caller)
            st = registry.read_status(sb3.cfg, jid)
            self.assertEqual(st["status"], "waiting_on_dependency:gemini:consultation")
            self.assertEqual(st["hold_direction"], f"{caller}->gemini")
        # Refreshing only claude->gemini does not drop codex->gemini's hold.
        consultation_hold.refresh(sb3.cfg, caller="claude", peer="gemini")
        self.assertEqual(
            registry.read_status(sb3.cfg, "10000000-0000-4000-8000-000000000002")["hold_direction"],
            "codex->gemini",
        )

    def test_canary_timeout_stub_for_gemini_directions(self) -> None:
        from canaries import run_canaries
        for caller in ("claude", "codex"):
            with self.subTest(caller=caller):
                res = run_canaries.timeout_canary(self.sb.cfg, caller, peer="gemini")
                self.assertEqual(res["direction"], f"{caller}->gemini")
                self.assertEqual(res["status"], "timed_out")
                self.assertEqual(res["orphans"], 0)
                self.assertEqual(res["cleanup_errors"], [])

    @unittest.skipIf(os.name == "nt", "Windows always names the Python to use")
    def test_canary_timeout_stub_does_not_need_python3_on_the_path(self) -> None:
        # A Mac without developer tools has a python3 that only offers to install them.
        from canaries import run_canaries
        bin_dir = Path(self.sb.root) / "placeholder-bin"
        bin_dir.mkdir()
        (bin_dir / "python3").write_text("#!/bin/sh\nexit 1\n")
        os.chmod(bin_dir / "python3", 0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:/usr/bin:/bin"}):
            res = run_canaries.timeout_canary(self.sb.cfg, "claude", peer="codex")
        self.assertEqual((res["status"], res["orphans"], res["cleanup_errors"]), ("timed_out", 0, []))
        self.assertEqual([name for name in os.listdir(os.path.join(REPO, "canaries"))
                          if name.startswith(".timeout-")], [])

    def test_health_inspect_gemini(self) -> None:
        report = health.inspect_peer(self.sb.cfg, "gemini")
        self.assertEqual(report["preflight"], "ok")
        self.assertEqual(report["auth"]["state"], "signed_in")
        self.sb.env(FAKE_GEMINI_AUTH_STATUS="not_signed_in")
        report2 = health.inspect_peer(self.sb.cfg, "gemini")
        self.assertEqual(report2["auth"]["state"], "not_signed_in")

    def test_build_argv_omits_matching_effort_and_run_detects_model_rejection(self) -> None:
        raw = json.loads(Path(self.sb.config_path).read_text(encoding="utf-8"))
        raw["peers"]["gemini"]["model"] = "gemini-4-neon-high"
        raw["peers"]["gemini"]["reasoning_effort"] = "high"
        cfg_path = os.path.join(self.sb.root, "gemini-effort.json")
        Path(cfg_path).write_text(json.dumps(raw), encoding="utf-8")
        cfg = config.load(cfg_path)
        argv = gemini_backend.build_argv(
            cfg, schema_file="/tmp/s.json", conversation_id=None,
            resume=False, timeout_seconds=60, agent_name=FIXED_AGENT,
        )
        self.assertIn("gemini-4-neon-high", argv)
        self.assertNotIn("--effort", argv)

        from agent_bridge import runner
        fake_res = runner.RunResult(
            argv=argv,
            returncode=1,
            stdout=b"",
            stderr=b'Error: invalid model selection (--model "gemini-4-neon-high" --effort ""): model gemini-4-neon-high is not recognized as a known model or custom model in settings\n',
            duration_seconds=0.1,
            timed_out=False,
            pgid=None,
            group_kill={},
        )
        schema_file = os.path.join(self.sb.root, "schema.json")
        Path(schema_file).write_text('{"type":"object"}', encoding="utf-8")
        attempt_dir = os.path.join(self.sb.root, "attempt-reject")
        os.makedirs(attempt_dir, exist_ok=True)
        with mock.patch.object(gemini_backend.runner, "run", return_value=fake_res):
            outcome = gemini_backend.run_consultation(
                cfg, prompt="hi", schema_file=schema_file, conversation_id=None,
                resume=False, workspace=self.sb.root, attempt_dir=attempt_dir,
            )
        self.assertEqual(outcome.category, ErrorCategory.PEER_MODEL_UNAVAILABLE)
        self.assertEqual(
            outcome.notes.get("model_rejection"),
            {"provider": "gemini", "model": "gemini-4-neon-high", "code": "model_not_found"},
        )

        # Pre-init result JSON / unparseable stdout rejection still classifies as PEER_MODEL_UNAVAILABLE.
        aborted_res = runner.RunResult(
            argv=argv,
            returncode=1,
            stdout=b'Error: invalid model selection (--model "gemini-4-neon-high" --effort ""): model gemini-4-neon-high is not recognized as a known model or custom model in settings\n',
            stderr=b"",
            duration_seconds=0.1,
            timed_out=False,
            pgid=None,
            group_kill={},
            aborted=True,
            abort_detail={"reason": "unparseable_record", "event": "unknown", "tool_name": "unknown"},
        )
        aborted_attempt_dir = os.path.join(self.sb.root, "attempt-reject-aborted")
        os.makedirs(aborted_attempt_dir, exist_ok=True)
        with mock.patch.object(gemini_backend.runner, "run", return_value=aborted_res):
            aborted_outcome = gemini_backend.run_consultation(
                cfg, prompt="hi", schema_file=schema_file, conversation_id=None,
                resume=False, workspace=self.sb.root, attempt_dir=aborted_attempt_dir,
            )
        self.assertEqual(aborted_outcome.category, ErrorCategory.PEER_MODEL_UNAVAILABLE)
        self.assertEqual(
            aborted_outcome.notes.get("model_rejection"),
            {"provider": "gemini", "model": "gemini-4-neon-high", "code": "model_not_found"},
        )

        # Conflicting pinned effort or orchestrator effort fails before spawning agy.
        for bad_model, bad_effort in (("gemini-4-neon-high", "low"), ("gemini-pro-orchestrator-neon", "medium")):
            raw_bad = json.loads(Path(self.sb.config_path).read_text(encoding="utf-8"))
            raw_bad["peers"]["gemini"]["model"] = bad_model
            raw_bad["peers"]["gemini"]["reasoning_effort"] = bad_effort
            bad_cfg_path = os.path.join(self.sb.root, f"bad-{bad_model}.json")
            Path(bad_cfg_path).write_text(json.dumps(raw_bad), encoding="utf-8")
            bad_cfg = config.load(bad_cfg_path)
            with self.assertRaises(ValueError):
                gemini_backend.build_argv(
                    bad_cfg, schema_file=schema_file, conversation_id=None,
                    resume=False, timeout_seconds=60, agent_name=FIXED_AGENT,
                )
            conflict_attempt_dir = os.path.join(self.sb.root, f"attempt-conflict-{bad_model}")
            os.makedirs(conflict_attempt_dir, exist_ok=True)
            with mock.patch.object(gemini_backend.runner, "run", side_effect=AssertionError("must not spawn")):
                conflict_outcome = gemini_backend.run_consultation(
                    bad_cfg, prompt="hi", schema_file=schema_file, conversation_id=None,
                    resume=False, workspace=self.sb.root, attempt_dir=conflict_attempt_dir,
                )
            self.assertEqual(conflict_outcome.category, ErrorCategory.PEER_MODEL_UNAVAILABLE)
            self.assertTrue(conflict_outcome.notes.get("effort_conflict"))
            message = "conflicts with" if bad_effort == "low" else "does not support"
            self.assertEqual(conflict_outcome.notes.get("detail"),
                             f"Gemini model {bad_model!r} {message} effort {bad_effort!r}")
            self.assertNotIn("model_rejection", conflict_outcome.notes)

    def test_unrelated_argv_value_error_propagates(self) -> None:
        error = ValueError("synthetic argv failure")
        with mock.patch.object(gemini_backend, "build_argv", side_effect=error):
            with self.assertRaises(ValueError) as caught:
                gemini_backend.run_consultation(
                    self.sb.cfg, prompt="hi", schema_file=os.path.join(self.sb.root, "schema.json"),
                    conversation_id=None, resume=False, workspace=self.sb.root,
                    attempt_dir=os.path.join(self.sb.root, "attempt-argv-error"),
                )
        self.assertIs(caught.exception, error)


if __name__ == "__main__":
    unittest.main()
