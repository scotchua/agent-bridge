"""Offline tests for direct Gemini implementation dispatch, session discovery, and 3-way routing."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import operator_isolation  # noqa: E402,F401

from agent_bridge import operator_settings, send_binding  # noqa: E402
from agent_bridge.capacity_router import CapacityObservation, StageRouter  # noqa: E402
from agent_bridge.execution import (  # noqa: E402
    codex_review,
    gemini_exec_tool_gate,
    gemini_review,
    gemini_sessions,
    gemini_task,
    hostenv,
)
from agent_bridge.orchestration import (  # noqa: E402
    autoroute,
    capacity_feed,
    config as orch_config,
    execution_queue,
    execution_worker,
    harness_probe,
    landing,
    mcp as orch_mcp,
    server as orch_server,
)
from agent_bridge.localq.spool import LocalQueue  # noqa: E402
from agent_bridge.localq.intake import AutomaticIntake  # noqa: E402
from test_claude_task import requires_confinement  # noqa: E402
import building_host  # noqa: E402

setUpModule = building_host.available


FAKE_AGY_SCRIPT = """#!/usr/bin/env python3
import json, os, shlex, subprocess, sys

argv = sys.argv[1:]
if "--version" in argv:
    print("1.6.0")
    sys.exit(0)
if argv[:2] == ["login", "--status"]:
    if os.environ.get("FAKE_AGY_SIGNED_OUT") == "1":
        sys.stderr.write("not authenticated; please run `agy login`\\n")
        sys.exit(1)
    print("Signed in as test@example.test (Google OAuth).")
    sys.exit(0)
if argv[:2] == ["conversations", "list"]:
    print("Saved conversations: 1 (total 480.0 KB)\\n")
    print("ID                                    SIZE      MODIFIED          STATUS  TITLE")
    print("11111111-1111-4111-8111-111111111111  480.0 KB  2026-12-17 20:00  idle    Synthetic test")
    sys.exit(0)
if argv[:2] == ["usage", "--json"]:
    print(json.dumps({
        "status": "SUCCESS",
        "command": {"name": "usage", "data": {"groups": [{"name": "Gemini", "buckets": []}]}},
    }))
    sys.exit(0)

log_path = os.environ.get("FAKE_AGY_EXEC_LOG") or ("__LOG_PATH__" if not "__LOG_PATH__".startswith("__") else "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "argv": argv,
            "cwd": os.getcwd(),
            "depth": os.environ.get("AGENT_BRIDGE_DEPTH"),
            "worktree_env": os.environ.get("AGENT_BRIDGE_GEMINI_WORKTREE"),
            "readonly_env": os.environ.get("AGENT_BRIDGE_GEMINI_READONLY"),
            "banned": [k for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_ADC_AUTH") if k in os.environ],
        }) + "\\n")

if "--log-file" in argv:
    with open(argv[argv.index("--log-file") + 1], "w", encoding="utf-8") as fh:
        fh.write("Experiments refreshed after login\\n")
raw_in = sys.stdin.read()
message = json.loads(raw_in)["message"]["content"]
conv_id = None
for idx, tok in enumerate(argv):
    if tok == "--conversation" and idx + 1 < len(argv):
        conv_id = argv[idx + 1]
    elif tok.startswith("--conversation="):
        conv_id = tok.split("=", 1)[1]
out_cid = conv_id or "gem-sess-" + ("2" if os.path.exists(os.path.join(os.getcwd(), "second_turn.flag")) else "001")

def _run_pretool(tool_name, params):
    hooks_file = os.path.join(os.getcwd(), ".agents", "hooks.json")
    if not os.path.isfile(hooks_file):
        return {"decision": "allow"}
    doc = json.load(open(hooks_file, encoding="utf-8"))
    for entry in doc.values():
        for rule in entry.get("PreToolUse", []):
            for hk in rule.get("hooks", []):
                proc = subprocess.run(
                    shlex.split(hk["command"]),
                    input=json.dumps({"toolCall": {"name": tool_name, "parameters": params}}),
                    text=True, capture_output=True, check=True, env={},
                )
                return json.loads(proc.stdout.strip())
    return {"decision": "allow"}

if "--json-schema" in argv:
    res = _run_pretool("read_file", {"Path": os.path.join(os.getcwd(), "app.py")})
    if res.get("decision") != "allow":
        sys.exit(2)
    findings = {"verdict": "approve", "findings": []}
    print(json.dumps({"event": "init", "conversation_id": out_cid}))
    print(json.dumps({"event": "result", "result": {
        "conversation_id": out_cid,
        "status": "SUCCESS",
        "response": json.dumps(findings),
        "structured_output": findings,
        "num_turns": 1,
        "usage": {"total_tokens": 50},
    }}))
    sys.exit(0)

# A resumed fake derives its edit target from the new message, never cwd.
# This catches missing/stale workspace instructions in a preserved session.
workspace_line = message.splitlines()[0]
assert workspace_line == "Current execution worktree: " + os.path.realpath(os.getcwd()), workspace_line
current_worktree = workspace_line.split(": ", 1)[1]
target = os.path.join(current_worktree, "app.py")
gate_res = _run_pretool("edit_file", {"Path": target, "Target": "x", "Replacement": "y"})
if gate_res.get("decision") != "allow":
    sys.exit(2)
if conv_id:
    content = f"resumed:{conv_id}\\n"
else:
    content = "first_turn_edit\\n"
with open(target, "w", encoding="utf-8") as fh:
    fh.write(content)

print(json.dumps({"event": "init", "conversation_id": out_cid}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": out_cid,
    "status": "SUCCESS",
    "response": "Edited app.py successfully.\\nBRIDGE-STATUS: complete",
    "num_turns": 2 if conv_id else 1,
    "usage": {"total_input_tokens": 120, "total_output_tokens": 40},
}}))
sys.exit(0)
"""


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=True)
    return proc.stdout.strip()


def _init_repo(root: Path) -> tuple[Path, str]:
    repo = root / "sample-repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "app.py").write_text("initial\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        assert True\n",
        encoding="utf-8",
    )
    _git(repo, "add", "app.py", "test_app.py")
    _git(repo, "commit", "-qm", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


class ToolGateTests(unittest.TestCase):
    def test_execution_and_readonly_worktree_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            (wt / "src.py").write_text("x=1\n", encoding="utf-8")
            (wt / ".git").mkdir()
            outside = Path(tmp) / "secret.txt"
            outside.write_text("nope\n", encoding="utf-8")
            link = wt / "escape"
            link.symlink_to(outside)

            ok = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "edit_file", "parameters": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt), readonly=False,
            )
            self.assertEqual(ok["decision"], "allow")

            for bad_name, params in (
                ("run_command", {"CommandLine": "rm -rf /"}),
                ("search_web", {"query": "x"}),
                ("edit_file", {"Path": str(outside)}),
                ("read_file", {"Path": str(link)}),
                ("write_file", {"Path": str(wt / ".git" / "config")}),
                ("write_file", {"Path": str(wt / ".GIT" / "config")}),
                ("write_file", {"Path": str(wt / "sub" / ".git" / "config")}),
                ("write_file", {"Path": str(wt / "sub" / ".GIT" / "config")}),
                ("write_file", {"Path": str(wt / ".agents" / "hooks.json")}),
                ("write_file", {"Path": str(wt / ".Agents" / "hooks.json")}),
                ("write_file", {"Path": str(wt / ".gemini" / "settings.json")}),
                ("write_file", {"Path": str(wt / ".mcp.json")}),
                ("write_file", {"Path": str(wt / "GEMINI.md")}),
                ("read_file", {"uri": "file:///etc/passwd"}),
                ("read_file", {"Path": "$HOME/.ssh/id_rsa"}),
                ("read_file", {"secret": "/etc/hosts"}),
                ("read_file", {}),
                ("grep_search", {"Query": "secret"}),
                ("find_by_name", {"Pattern": "*.py"}),
                ("grep_search", {"DirectoryPath": str(wt), "Includes": ["/Users/**"]}),
                ("grep_search", {"DirectoryPath": str(wt), "Includes": ["../**"]}),
                ("grep_search", {"DirectoryPath": str(wt), "Includes": [".gi[t]/**"]}),
                ("grep_search", {"DirectoryPath": str(wt), "Includes": ["!.git/**"]}),
            ):
                res = gemini_exec_tool_gate.decide(
                    json.dumps({"toolCall": {"name": bad_name, "parameters": params}}),
                    worktree=str(wt), lane="execution",
                )
                self.assertEqual(res["decision"], "deny", (bad_name, params, res))

            ambig = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "read_file", "parameters": {"Path": str(wt / "src.py")}, "arguments": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt), lane="review",
            )
            self.assertEqual(ambig["decision"], "deny")

            no_lane = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "read_file", "parameters": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt),
            )
            self.assertEqual(no_lane["decision"], "deny")

            ro_deny = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "edit_file", "parameters": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt), readonly=True,
            )
            self.assertEqual(ro_deny["decision"], "deny")
            ro_allow = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "read_file", "parameters": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt), readonly=True,
            )
            self.assertEqual(ro_allow["decision"], "allow")

            link.unlink()  # Recursive inspection now rejects escaping descendants.

            # Normal Includes/Excludes globs must work while dot/gemini.md includes still fail closed
            grep_ok = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "grep_search", "parameters": {
                    "DirectoryPath": str(wt), "Query": "hello",
                    "Includes": ["*.py", "**/*.md"], "Excludes": ["**/.git/**"],
                }}}),
                worktree=str(wt), lane="review",
            )
            self.assertEqual(grep_ok["decision"], "allow", grep_ok)
            for bad_inc in (".git*", "**/.agents/**", ".mcp.*", "*gemini*.md", "[.]git/**", "?git/**"):
                grep_bad = gemini_exec_tool_gate.decide(
                    json.dumps({"toolCall": {"name": "grep_search", "parameters": {
                        "DirectoryPath": str(wt), "Query": "hello", "Includes": [bad_inc],
                    }}}),
                    worktree=str(wt), lane="review",
                )
                self.assertEqual(grep_bad["decision"], "deny", bad_inc)

            # Malformed hook CLI args emit JSON deny + exit 0
            import io, contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = gemini_exec_tool_gate.main(["--lane"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["decision"], "deny")

            # Live agy 1.6.0 PreToolUse sends tool parameters under toolCall["args"]
            args_ok = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "read_file", "args": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt), lane="execution",
            )
            self.assertEqual(args_ok["decision"], "allow")
            args_deny = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "read_file", "args": {"Path": str(outside)}}}),
                worktree=str(wt), lane="execution",
            )
            self.assertEqual(args_deny["decision"], "deny")
            args_ambig = gemini_exec_tool_gate.decide(
                json.dumps({"toolCall": {"name": "read_file", "args": {"Path": str(wt / "src.py")}, "parameters": {"Path": str(wt / "src.py")}}}),
                worktree=str(wt), lane="execution",
            )
            self.assertEqual(args_ambig["decision"], "deny")

    def test_registered_file_capabilities_inside_outside_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "worktree"
            wt.mkdir()
            (wt / "file.txt").write_text("needle\n")
            directory = wt / "obsolete"
            directory.mkdir()
            (directory / "child.txt").write_text("old\n")
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret").write_text("private\n")
            for tool in sorted(gemini_exec_tool_gate.TREE_TOOLS | gemini_exec_tool_gate.DELETE_TOOLS):
                with self.subTest(tool=tool):
                    def decide(path: Path, lane: str = "execution") -> dict:
                        return gemini_exec_tool_gate.decide(json.dumps({"toolCall": {
                            "name": tool, "args": {"path": str(path)},
                        }}), worktree=str(wt), lane=lane)
                    self.assertEqual(decide(directory)["decision"], "allow")
                    self.assertEqual(decide(outside)["decision"], "deny")
                    self.assertEqual(decide(directory / "*")["decision"], "deny")
                    link = wt / "escape"
                    link.symlink_to(outside, target_is_directory=True)
                    self.assertEqual(decide(link)["decision"], "deny")
                    # A safe target directory with an escaping descendant is
                    # unsafe too, even though the target itself resolves inside.
                    nested = directory / "escape"
                    nested.symlink_to(outside, target_is_directory=True)
                    self.assertEqual(decide(directory)["decision"], "deny")
                    nested.unlink()
                    link.unlink()
                    if tool in gemini_exec_tool_gate.DELETE_TOOLS:
                        self.assertEqual(decide(directory, "review")["decision"], "deny")
                        self.assertEqual(decide(wt)["decision"], "deny")
                        protected = directory / ".git"
                        protected.mkdir()
                        self.assertEqual(decide(directory)["decision"], "deny")
                        protected.rmdir()
            self.assertEqual((outside / "secret").read_text(), "private\n")

    def test_slow_recursive_boundary_inspection_refuses_before_hook_timeout(self) -> None:
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            (wt / "file.txt").write_text("data")
            sub = wt / "sub"
            sub.mkdir()
            (sub / "file.txt").write_text("data")
            with mock.patch.object(gemini_exec_tool_gate.time, "monotonic", side_effect=[0.0, 3.0]):
                result = gemini_exec_tool_gate.decide(json.dumps({"toolCall": {
                    "name": "grep_search", "args": {"path": str(sub)},
                }}), worktree=str(wt), lane="execution")
                self.assertEqual(result["decision"], "deny")
                self.assertIn("budget exceeded", result["reason"])

    def test_command_capability_fails_closed_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "worktree"
            wt.mkdir()
            (wt / "escape").symlink_to(Path(tmp), target_is_directory=True)
            for tool in gemini_exec_tool_gate.COMMAND_TOOLS:
                for cwd in (wt, Path(tmp), wt / "escape"):
                    with self.subTest(tool=tool, cwd=cwd):
                        result = gemini_exec_tool_gate.decide(json.dumps({"toolCall": {
                            "name": tool, "args": {"cwd": str(cwd), "CommandLine": "echo test"},
                        }}), worktree=str(wt), lane="execution")
                        self.assertEqual(result["decision"], "deny")
                        self.assertEqual(result["reason"], gemini_exec_tool_gate.COMMAND_GAP)

    def test_scoped_agent_permissions_include_capabilities_and_command_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "worktree"
            wt.mkdir()
            path = gemini_task._scoped_settings(wt, Path(tmp) / "settings.json")
            permissions = json.loads(path.read_text())["permissions"]
            definition = gemini_task._agent_definition("test-agent")
            for tool in gemini_exec_tool_gate.READ_TOOLS | gemini_exec_tool_gate.WRITE_TOOLS:
                self.assertIn(f"{tool}({wt.resolve()}/**)", permissions["allow"])
            for tool in gemini_exec_tool_gate.COMMAND_TOOLS:
                self.assertIn(tool, permissions["deny"])
                self.assertNotIn(tool, definition.split("---")[1])
            ro = gemini_task._scoped_settings(wt, path, readonly=True)
            for rule in json.loads(ro.read_text())["permissions"]["allow"]:
                self.assertNotIn(rule.split("(")[0], gemini_exec_tool_gate.WRITE_TOOLS)

    def test_agent_tool_lines_are_exactly_canonical(self) -> None:
        expected = {
            False: "tools: [view_file, write_to_file, replace_file_content, multi_replace_file_content, grep_search, find_by_name, list_dir, finish]",
            True: "tools: [view_file, grep_search, find_by_name, list_dir, finish]",
        }
        for readonly, tools_line in expected.items():
            with self.subTest(readonly=readonly):
                definition = gemini_task._agent_definition("canonical-test", readonly=readonly)
                self.assertEqual(
                    [line for line in definition.splitlines() if line.startswith("tools:")],
                    [tools_line],
                )

    def test_canonical_tools_do_not_repeat_alias_groups(self) -> None:
        fixture = json.loads((TESTS_DIR / "fixtures/agy/registry-1.6.1.json").read_text())
        for tools in (gemini_task.EXECUTION_AGENT_TOOLS, gemini_task.REVIEW_AGENT_TOOLS):
            self.assertEqual(len(tools), len(set(tools)))
            for aliases in fixture["alias_groups"]:
                with self.subTest(tools=tools, aliases=aliases):
                    self.assertLessEqual(len(set(tools).intersection(aliases)), 1)

    def test_allowlisted_names_are_documented_by_installed_agy(self) -> None:
        fixture = json.loads((TESTS_DIR / "fixtures/agy/registry-1.6.1.json").read_text())
        self.assertEqual(fixture["agy_version"], "1.6.1")
        accepted = set(fixture["accepted_alias_names"])
        self.assertEqual(set(fixture["model_visible_file_tools"]),
                         {"read_file", "write_file", "edit_file"})
        self.assertEqual(set(fixture["not_exposed_in_1_6_1"]),
                         {"grep_search", "find_by_name", "list_dir"})
        self.assertFalse(set(fixture["model_visible_file_tools"]) &
                         set(fixture["not_exposed_in_1_6_1"]))
        allowed = (gemini_exec_tool_gate.READ_TOOLS | gemini_exec_tool_gate.WRITE_TOOLS
                   | gemini_exec_tool_gate.TERMINAL_TOOLS)
        self.assertFalse(allowed - accepted, sorted(allowed - accepted))
        # Check the emitted surfaces as well as constants, for both lanes.
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            for readonly in (False, True):
                definition = gemini_task._agent_definition("registry-test", readonly=readonly)
                line = next(line for line in definition.splitlines() if line.startswith("tools:"))
                names = set(line.split("[", 1)[1].rstrip("]").split(", "))
                self.assertFalse(names - accepted)
                settings = gemini_task._scoped_settings(wt, wt / "settings.json", readonly=readonly)
                rules = json.loads(settings.read_text())["permissions"]["allow"]
                self.assertFalse({rule.split("(")[0] for rule in rules} - accepted)

    def test_unsupported_aliases_are_denied_by_real_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "worktree"
            wt.mkdir()
            _git(wt, "init", "-q")
            (wt / "file.txt").write_text("needle\n")
            log = root / "gate.jsonl"
            state = gemini_task._install_worktree_guards(wt, "test-agent", nonce="test-nonce", log_path=log)
            try:
                hooks = json.loads((wt / ".agents/hooks.json").read_text())
                import shlex
                command = shlex.split(hooks["agent-bridge-exec-gate"]["PreToolUse"][0]["hooks"][0]["command"])
                for tool in ("list_dir", "grep_search", "delete_file", "delete_directory",
                             "list_directory", "search_files"):
                    result = subprocess.run(command, input=json.dumps({"toolCall": {
                        "name": tool, "args": {"path": str(wt)},
                    }}), text=True, capture_output=True, check=True, env={})
                    expected = "allow" if tool in ("list_dir", "grep_search") else "deny"
                    self.assertEqual(json.loads(result.stdout)["decision"], expected, result.stdout)
                self.assertEqual((wt / "file.txt").read_text(), "needle\n")
            finally:
                gemini_task._restore_worktree_guards(wt, state)

    def test_resume_message_rebinds_file_edit_to_new_worktree(self) -> None:
        requires_confinement(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base = _init_repo(root)
            brief = root / "brief.md"
            brief.write_text("Update app.py")
            log = root / "calls.jsonl"
            agy = root / "fake-agy"
            agy.write_text(FAKE_AGY_SCRIPT.replace("__LOG_PATH__", str(log)))
            agy.chmod(0o700)
            gemini_task.run_task(brief=brief, repo=repo, base=base,
                                        task_root=root / "tasks", gemini_bin=agy,
                                        classification="synthetic", verify_argv=[])
            receipts = list((root / "tasks").glob("*/receipt.json"))
            self.assertEqual(len(receipts), 1)
            receipt = json.loads(receipts[0].read_text())
            session_id = receipt["gemini_session_id"]
            self.assertEqual(receipt["technical_gaps"][0]["capability"], "command_execution")
            self.assertEqual(receipt["generation_capabilities"]["delete"], "refused")
            self.assertIn("delete", {gap["capability"] for gap in receipt["technical_gaps"]})
            for capability in ("list", "search"):
                self.assertEqual(receipt["generation_capabilities"][capability], "refused")
                gap = next(gap for gap in receipt["technical_gaps"]
                           if gap["capability"] == capability)
                for detail in ("agy 1.6.1", "no listing or search tool", "run_command",
                               "refused until command confinement is verified"):
                    self.assertIn(detail, gap["reason"])
            resumed = gemini_task.run_task(
                brief=brief, repo=repo, base=base, task_root=root / "tasks", gemini_bin=agy,
                classification="synthetic", verify_argv=[], resume_session_id=session_id)
            self.assertEqual(resumed["resume_binding"], {"source": "unverified", "verified": False})
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[0]["cwd"], calls[1]["cwd"])
            self.assertEqual(calls[1]["worktree_env"], calls[1]["cwd"])
            patches = list((root / "tasks").glob("*/changes.patch"))
            self.assertTrue(any("resumed:" + session_id in path.read_text() for path in patches))
            second_gate = Path(calls[1]["cwd"]).parent / "gate-invocations.jsonl"
            entries = [json.loads(line) for line in second_gate.read_text().splitlines()]
            self.assertTrue(any(row.get("tool") == "edit_file" and row.get("decision") == "allow"
                                and row.get("rel_paths") == ["app.py"] for row in entries))
            # The previous path is still outside the new hook's allowed root.
            old_path = str(Path(calls[0]["cwd"]) / "app.py")
            result = gemini_exec_tool_gate.decide(json.dumps({"toolCall": {
                "name": "edit_file", "args": {"path": old_path},
            }}), worktree=calls[1]["cwd"], lane="execution")
            self.assertEqual(result["decision"], "deny")


class SessionDiscoveryAndConflictTests(unittest.TestCase):
    def test_discovery_gui_worktree_and_conflict_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            brain = tpath / "brain"
            bdir = brain / "2a64c8c8-e50e-4c30-b089-c751a16b2bab" / ".system_generated" / "logs"
            bdir.mkdir(parents=True)
            (bdir / "transcript.jsonl").write_text(f'{{"path":"{repo}"}}\n', encoding="utf-8")

            fake_agy = tpath / "fake_agy.py"
            fake_agy.write_text(FAKE_AGY_SCRIPT.replace("__LOG_PATH__", ""), encoding="utf-8")
            fake_agy.chmod(0o755)

            run_state = {"val": "RUN_STATE_RUNNING"}

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):  # noqa: N802
                    body = json.dumps({
                        "conversations": [{
                            "id": "2a64c8c8-e50e-4c30-b089-c751a16b2bab",
                            "annotations": {"title": "sample-repo", "pinned": True},
                            "state": {"summary": "Active work", "runState": run_state["val"]},
                            "metadata": {"projectId": "p1"},
                        }],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            srv = HTTPServer(("127.0.0.1", 0), Handler)
            thr = threading.Thread(target=srv.serve_forever, daemon=True)
            thr.start()
            try:
                env = {
                    "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{srv.server_address[1]}",
                    "ANTIGRAVITY_CSRF_TOKEN": "csrf-test",
                }
                report = gemini_sessions.discover_antigravity_sessions(
                    repo=str(repo), base=base_sha, agy_bin=fake_agy,
                    state_root=state_root, brain_root=brain, environ=env,
                )
                self.assertEqual(len(report["antigravity_gui_sessions"]), 1)
                self.assertTrue(report["antigravity_gui_sessions"][0]["matches_repo"])
                self.assertEqual(len(report["agy_cli_sessions"]), 1)

                conflict = gemini_sessions.check_active_conflict(
                    state_root, str(repo), base=base_sha, brain_root=brain, environ=env,
                )
                self.assertIsNotNone(conflict)
                self.assertEqual(conflict["reason"], "antigravity_gui_session_running")

                # Stop GUI running, add dirty linked gemini worktree -> still detects worktree progress
                run_state["val"] = "RUN_STATE_IDLE"
                wt = tpath / "wt-gem"
                _git(repo, "worktree", "add", "-b", "gemini/test-forms", str(wt), base_sha)
                (wt / "app.py").write_text("in progress\n", encoding="utf-8")
                conflict2 = gemini_sessions.check_active_conflict(
                    state_root, str(repo), base=base_sha, target_branch="gemini/test-forms",
                    brain_root=brain, environ=env,
                )
                self.assertIsNotNone(conflict2)
                self.assertEqual(conflict2["reason"], "active_worktree_progress")
                self.assertEqual(conflict2["dirty_count"], 1)

                # Intentional follow-up via resume_session_id succeeds once GUI is idle
                self.assertIsNone(gemini_sessions.check_active_conflict(
                    state_root, str(repo), base=base_sha, resume_session_id="gem-sess-001",
                    brain_root=brain, environ=env,
                ))
            finally:
                srv.shutdown()
                srv.server_close()

            # S1 + S2: detached dirty gemini worktree + missing LS env with recent brain transcript
            detached = state_root / "execution-queue" / "job123" / "gen"
            detached.parent.mkdir(parents=True)
            _git(repo, "worktree", "add", "--detach", str(detached), base_sha)
            (detached / "app.py").write_text("dirty\n", encoding="utf-8")
            # Force run_state=UNKNOWN (LS unavailable) and test recent brain transcript blocks fail-closed
            conflict_unknown = gemini_sessions.check_active_conflict(
                state_root, str(repo), base=base_sha, brain_root=brain, environ={},
            )
            self.assertIsNotNone(conflict_unknown)
            self.assertEqual(conflict_unknown["reason"], "antigravity_gui_state_unknown")

            # Remove brain so only detached dirty worktree triggers S1
            shutil.rmtree(brain)
            conflict_detached = gemini_sessions.check_active_conflict(
                state_root, str(repo), base=base_sha, brain_root=brain, environ={},
            )
            self.assertIsNotNone(conflict_detached)
            self.assertEqual(conflict_detached["reason"], "active_worktree_progress")
            self.assertTrue(conflict_detached["worktree"])


class GeminiTaskAndQueueE2ETests(unittest.TestCase):
    def test_mismatched_binding_source_is_unverified(self):
        expected = {"source": "parent_job_id"}
        for source, binding in (("session_registry", expected), ("parent_job_id", None),
                                ("unknown", expected)):
            with self.subTest(source=source, expected=binding):
                receipt = {"ok": True, "status": "complete",
                           "resume_binding": {"source": source, "verified": True}}
                summary = execution_queue._harness_summary(json.dumps(receipt).encode(),
                                                           expected_binding=binding)
                self.assertEqual(summary["resume_binding"], {"source": "unverified", "verified": False})

    def test_parent_resume_carries_checked_binding_to_harness_receipt(self):
        requires_confinement(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base = _init_repo(root)
            brief = root / "brief.md"
            brief.write_text("Update app.py")
            agy = root / "fake-agy"
            agy.write_text(FAKE_AGY_SCRIPT)
            agy.chmod(0o700)
            harnesses = execution_queue.Harnesses(
                codex=agy, claude=agy, python=Path(sys.executable),
                gemini=Path(gemini_task.__file__).resolve(), provider_executable=lambda _: str(agy))
            queue = execution_queue.ExecutionQueue(
                root / "jobs", execution_queue.SubprocessHarnessExecutor(harnesses),
                state_root=str(root / "state"), model_reserved=lambda _: None)
            args = dict(caller="codex", provider="gemini", repo=str(repo), brief=str(brief),
                        base=base, classification="synthetic", model="pro", effort="medium",
                        item_id="example", stage="build", owner_id="worker", stage_revision=0,
                        verify_argv=[], check_active_sessions=False)
            # Model a pre-upgrade queue entry whose UUID includes an account-like run.
            legacy_id = "1234567890ab4def8abc" + "a" * 12
            with mock.patch.object(execution_queue, "random_hex_id", return_value=legacy_id):
                parent = queue.submit(**args)
            self.assertEqual(parent["job_id"], legacy_id)
            queue.run_once("worker")
            self.assertEqual(queue.result(legacy_id)["state"], "complete")
            child = queue.submit(**args, parent_job_id=parent["job_id"])
            queue.run_once("worker")
            result = queue.result(child["job_id"])
            self.assertEqual(result["state"], "complete", result)
            expected = {"source": "parent_job_id", "verified": True}
            self.assertEqual(result["harness"]["resume_binding"], expected)
            receipt, = (queue.root / child["job_id"] / "harness").glob("*/receipt.json")
            self.assertEqual(json.loads(receipt.read_text())["resume_binding"], expected)

            explicit = queue.submit(**args, resume_session_id=result["gemini_session_id"])
            queue.run_once("worker")
            registered = queue.result(explicit["job_id"])
            self.assertEqual(registered["harness"]["resume_binding"],
                             {"source": "session_registry", "verified": True})

            with self.assertRaisesRegex(gemini_task.TaskError, "resume_session_mismatch"):
                gemini_task.run_task(
                    brief=brief, repo=repo, base=base, task_root=root / "tasks", gemini_bin=agy,
                    classification="synthetic", verify_argv=[], resume_session_id="another-session",
                    resume_binding={"repo": str(repo), "classification": "synthetic",
                                    "session_id": result["gemini_session_id"]})

    def _dummy_harness(self, path: Path) -> Path:
        path.write_text("#!/usr/bin/env python3\nprint('{}')\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_execution_and_followup_dispatch_plus_review_and_3way_routing(self) -> None:
        requires_confinement(self)
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            q_root = state_root / "execution-queue"
            task_root = tpath / "tasks"
            repo, base_sha = _init_repo(tpath)
            brief = tpath / "brief.md"
            brief.write_text("Update app.py cleanly.", encoding="utf-8")
            log_file = tpath / "agy-exec.jsonl"

            fake_agy = tpath / "fake_agy.py"
            fake_agy.write_text(FAKE_AGY_SCRIPT.replace("__LOG_PATH__", str(log_file)), encoding="utf-8")
            fake_agy.chmod(0o755)

            # 1. Direct gemini_task.run_task + banned env strip + non-Gemini model refusal
            with self.assertRaises(gemini_task.TaskError):
                gemini_task.run_task(
                    brief=brief, repo=repo, task_root=task_root, gemini_bin=fake_agy,
                    classification="synthetic", model="claude-sonnet-4",
                    verify_argv=[[sys.executable, "-m", "unittest", "test_app"]],
                    base=base_sha,
                )

            old_env = {k: os.environ.get(k) for k in ("GEMINI_API_KEY", "FAKE_AGY_EXEC_LOG")}
            os.environ["GEMINI_API_KEY"] = "secret-must-strip"
            os.environ["FAKE_AGY_EXEC_LOG"] = str(log_file)
            try:
                router = StageRouter(state_root / "capacity.sqlite3")
                now = router.clock()
                for rt in ("claude", "codex", "gemini"):
                    router.observe_capacity(
                        CapacityObservation(rt, now, now + 600, True, "operator-test"),
                        trusted=True,
                    )

                routing_dir = state_root / "routing"
                routing_dir.mkdir(parents=True)
                (routing_dir / "routing-policy.json").write_text(json.dumps({
                    "version": 1,
                    "repos": {str(repo.resolve()): {
                        "classification": "synthetic",
                        "allowed_routes": ["codex", "claude", "gemini"],
                        "mechanical_ok": False,
                    }},
                }), encoding="utf-8")

                dummy_c = self._dummy_harness(tpath / "c.py")
                dummy_x = self._dummy_harness(tpath / "x.py")
                harnesses = execution_queue.Harnesses(
                    codex=dummy_x,
                    claude=dummy_c,
                    python=Path(sys.executable),
                    gemini=REPO / "src" / "agent_bridge" / "execution" / "gemini_task.py",
                    gemini_review=REPO / "src" / "agent_bridge" / "execution" / "gemini_review.py",
                    provider_executable=lambda p: str(fake_agy) if p == "gemini" else None,
                )
                executor = execution_queue.SubprocessHarnessExecutor(harnesses, state_root=str(state_root))
                eq = execution_queue.ExecutionQueue(
                    q_root, executor, state_root=str(state_root), stage_router=router,
                    require_stage_binding=True,
                    model_reserved=lambda _: None,
                )
                from agent_bridge.localq.spool import FakeBackend, ResourceSnapshot
                class _IdleSampler:
                    def sample(self):
                        return ResourceSnapshot(0.0, "normal", "normal", True, 10_000, cpu_load_ratio=0.1)
                lq = LocalQueue(tpath / "localq", sampler=_IdleSampler(), backend=FakeBackend())
                intake = AutomaticIntake(lq)
                tools = orch_mcp.build_tools(
                    "codex", router, lq, intake, execution=eq, state_root=str(state_root),
                )
                self.assertIn("gemini_sessions", tools)

                reg = tools["stage_register"]["handler"]({
                    "item_id": "item-1", "stage": "impl", "allowed_routes": ["gemini", "claude"],
                })
                self.assertTrue(reg["ok"], reg)
                claim = tools["stage_claim"]["handler"]({
                    "item_id": "item-1", "stage": "impl", "owner_id": "worker-1",
                    "lease_seconds": 300, "expected_revision": 0,
                })
                self.assertTrue(claim["ok"], claim)
                self.assertEqual(claim["owner_route"], "gemini")

                d1 = tools["execution_dispatch"]["handler"]({
                    "provider": "gemini", "repo": str(repo), "brief": str(brief),
                    "base": base_sha, "model": "pro", "effort": "medium",
                    "verify_argv": [["python3", "-m", "unittest", "test_app"]],
                    "item_id": "item-1", "stage": "impl", "owner_id": "worker-1",
                    "stage_revision": claim["revision"],
                })
                self.assertTrue(d1["ok"], d1)
                job1 = d1["job_id"]
                st1_queued = tools["execution_status"]["handler"]({"job_id": job1})
                self.assertEqual(st1_queued["acknowledgment"]["job_id"], job1)

                eq.run_once("w1")
                st1_done = tools["execution_status"]["handler"]({"job_id": job1})
                self.assertEqual(st1_done["state"], "complete", st1_done)
                self.assertEqual(st1_done["gemini_session_id"], "gem-sess-001")
                res1 = tools["execution_result"]["handler"]({"job_id": job1})
                self.assertTrue(res1["harness"]["harness_ok"])
                landed1 = landing.completed_jobs(
                    str(state_root), str(repo),
                    {"item_id": "item-1", "stage": "impl", "owner_route": "gemini"},
                    "codex",
                )
                self.assertEqual(len(landed1), 1)
                patch_text = Path(landed1[0][1]).read_text(encoding="utf-8")
                self.assertNotIn(".agents", patch_text)
                self.assertIn("first_turn_edit", patch_text)

                # Registered session persisted
                sess = gemini_sessions.get_session(state_root, "gem-sess-001")
                self.assertIsNotNone(sess)
                self.assertEqual(sess["last_job_id"], job1)

                # Launch can extend the lease and advance its revision.
                claim = router.get("item-1", "impl")
                # Follow-up dispatch via parent_job_id automatically resumes gem-sess-001
                brief2 = tpath / "brief2.md"
                brief2.write_text("Follow up edit.", encoding="utf-8")
                d2 = tools["execution_dispatch"]["handler"]({
                    "provider": "gemini", "repo": str(repo), "brief": str(brief2),
                    "base": base_sha, "model": "pro", "effort": "medium",
                    "parent_job_id": job1,
                    "verify_argv": [["python3", "-m", "unittest", "test_app"]],
                    "item_id": "item-1", "stage": "impl", "owner_id": "worker-1",
                    "stage_revision": claim["revision"],
                })
                self.assertTrue(d2["ok"], d2)
                eq.run_once("w1")
                res2 = tools["execution_result"]["handler"]({"job_id": d2["job_id"]})
                self.assertEqual(res2["state"], "complete", res2)

                # Landing eligibility works for codex->gemini too
                landed = landing.completed_jobs(
                    str(state_root), str(repo),
                    {"item_id": "item-1", "stage": "impl", "owner_route": "gemini"},
                    "codex",
                )
                self.assertEqual([jid for jid, _ in landed], [d2["job_id"]])
                self.assertIn("resumed:gem-sess-001", Path(landed[0][1]).read_text(encoding="utf-8"))

                # Bidirectional + cross-repo resume isolation (P3-02)
                other_repo = tpath / "other-repo"
                other_repo.mkdir()
                _git(other_repo, "init", "-q")
                (other_repo / "app.py").write_text("z=1\n", encoding="utf-8")
                _git(other_repo, "add", "app.py")
                _git(other_repo, "commit", "-qm", "init2")
                other_sha = _git(other_repo, "rev-parse", "HEAD")
                with open(routing_dir / "routing-policy.json", "w", encoding="utf-8") as fh:
                    json.dump({
                        "version": 1,
                        "repos": {
                            str(repo.resolve()): {"classification": "synthetic", "allowed_routes": ["codex", "claude", "gemini"], "mechanical_ok": False},
                            str(other_repo.resolve()): {"classification": "synthetic", "allowed_routes": ["codex", "claude", "gemini"], "mechanical_ok": False},
                        },
                    }, fh)
                reg_other = tools["stage_register"]["handler"]({"item_id": "item-other", "stage": "impl", "allowed_routes": ["gemini"]})
                clm_other = tools["stage_claim"]["handler"]({"item_id": "item-other", "stage": "impl", "owner_id": "w-other", "lease_seconds": 300, "expected_revision": reg_other["revision"]})
                cross_parent = tools["execution_dispatch"]["handler"]({
                    "provider": "gemini", "repo": str(other_repo), "brief": str(brief2),
                    "base": other_sha, "model": "pro", "effort": "medium", "parent_job_id": job1,
                    "verify_argv": [["python3", "-m", "unittest", "test_app"]],
                    "item_id": "item-other", "stage": "impl", "owner_id": "w-other", "stage_revision": clm_other["revision"],
                })
                self.assertFalse(cross_parent["ok"])
                self.assertEqual(cross_parent["error"], "resume_session_mismatch")

                # Bidirectional coordination: gemini caller can dispatch execution & review to codex/claude
                from types import SimpleNamespace
                g_tools = orch_mcp.build_tools(
                    "gemini", router, lq, intake, execution=eq, state_root=str(state_root),
                )
                self.assertIn("execution_dispatch", g_tools)
                self.assertIn("review_dispatch", g_tools)
                self.assertEqual(orch_server.Server("gemini", SimpleNamespace(queue=lq), router).caller, "gemini")

                # Gemini read-only independent review of Codex work
                (repo / "app.py").write_text("codex_edit\n", encoding="utf-8")
                _git(repo, "add", "app.py")
                _git(repo, "commit", "-qm", "codex edit")
                head_sha = _git(repo, "rev-parse", "HEAD")

                reg_rev = tools["stage_register"]["handler"]({
                    "item_id": "item-1", "stage": "rev", "allowed_routes": ["gemini"],
                    "is_review": True, "author_route": "codex", "author_owner": "codex-w",
                })
                self.assertTrue(reg_rev["ok"], reg_rev)
                clm_rev = tools["stage_claim"]["handler"]({
                    "item_id": "item-1", "stage": "rev", "owner_id": "rev-1",
                    "lease_seconds": 300, "expected_revision": 0,
                })
                rev_disp = tools["review_dispatch"]["handler"]({
                    "provider": "gemini", "repo": str(repo), "brief": str(brief),
                    "base": base_sha, "head": head_sha, "model": "pro", "effort": "medium",
                    "item_id": "item-1", "stage": "rev", "owner_id": "rev-1",
                    "stage_revision": clm_rev["revision"],
                })
                self.assertTrue(rev_disp["ok"], rev_disp)
                eq.run_once("w1")
                rev_res = tools["review_result"]["handler"]({"job_id": rev_disp["job_id"]})
                self.assertEqual(rev_res["state"], "complete", rev_res)

                logs = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
                self.assertGreaterEqual(len(logs), 3)
                for row in logs:
                    self.assertEqual(row["depth"], "1")
                    self.assertEqual(row["banned"], [])
                    self.assertNotIn("--dangerously-skip-permissions", row["argv"])
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_autoroute_3way_and_capacity_feed_per_route_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            policy = autoroute.parse_policy({
                "version": 1,
                "prefer": ["gemini", "claude"],
                "repos": {"/tmp/r": {
                    "classification": "internal_nonclient",
                    "allowed_routes": ["codex", "claude", "gemini"],
                    "mechanical_ok": False,
                }},
            })
            dec1 = autoroute.decide(
                autoroute.Signal("codex", "/tmp/r"),
                policy,
                fresh_routes=frozenset({"claude", "codex", "gemini"}),
                load=autoroute.Load(0.2, 8),
            )
            self.assertEqual(dec1.route, "gemini")

            # Per-route reserve in capacity_feed
            router = StageRouter(tpath / "cap.sqlite3", clock=lambda: 1000.0)
            snaps = tpath / "snaps"
            snaps.mkdir()
            (snaps / "gemini.json").write_text(json.dumps({
                "schema": 1, "source": "gemini", "status": "available",
                "account_binding": "unverified", "received_at": 990.0,
                "buckets": [{"window": "quota", "status": "available", "used_percent": 82,
                             "freshness_at": 990.0, "resets_at": 4600.0}],
            }), encoding="utf-8")
            unver_reason, _ = capacity_feed.usable_buckets(
                capacity_feed.load_snapshot(snaps, "gemini"), "gemini", 1000.0,
            )
            self.assertEqual(unver_reason, "snapshot_unknown")
            (snaps / "gemini.json").write_text(json.dumps({
                "schema": 1, "source": "gemini", "status": "available",
                "account_binding": "google_oauth_verified", "received_at": 990.0,
                "buckets": [{"window": "quota", "status": "available", "used_percent": 82,
                             "freshness_at": 990.0, "resets_at": 4600.0}],
            }), encoding="utf-8")
            (snaps / "claude.json").write_text(json.dumps({
                "schema": 1, "source": "claude", "status": "available",
                "account_binding": "unverified", "received_at": 990.0,
                "buckets": [{"window": "five_hour", "status": "available", "used_percent": 82,
                             "freshness_at": 990.0, "resets_at": 4600.0}],
            }), encoding="utf-8")
            out = {r["route"]: r for r in capacity_feed.feed(
                router, snaps, 90.0, now=1000.0, route_ceilings={"gemini": 80.0},
            )}
            self.assertEqual(out["gemini"]["action"], "refused")
            self.assertEqual(out["claude"]["reason"], "under_ceiling")

            # P3-01: default/unconfigured policy never routes to gemini
            dec_unconf = autoroute.decide(
                autoroute.Signal("codex", "/tmp/unconfigured"),
                policy,
                fresh_routes=frozenset({"claude", "codex", "gemini"}),
                load=autoroute.Load(0.2, 8),
            )
            self.assertEqual(dec_unconf.route, autoroute.RETAIN)

    def test_symlink_and_untrusted_workspace_config_refusals(self) -> None:
        requires_confinement(self)
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            fake_agy = tpath / "fake_agy.py"
            fake_agy.write_text(FAKE_AGY_SCRIPT.replace("__LOG_PATH__", ""), encoding="utf-8")
            fake_agy.chmod(0o755)
            repo, base_sha = _init_repo(tpath)
            brief = tpath / "brief.md"
            brief.write_text("Test security guards.", encoding="utf-8")

            # GEM-01: committed .agents symlink refused before writing outside worktree
            outside = tpath / "outside-target"
            outside.mkdir()
            (repo / ".agents").symlink_to(outside)
            _git(repo, "add", ".agents")
            _git(repo, "commit", "-qm", "symlink agents")
            sym_sha = _git(repo, "rev-parse", "HEAD")
            with self.assertRaises(gemini_task.TaskError) as ctx:
                gemini_task.run_task(
                    brief=brief, repo=repo, task_root=tpath / "tasks", gemini_bin=fake_agy,
                    classification="synthetic", model="pro", base=sym_sha,
                )
            self.assertIn("symlink", str(ctx.exception))

            # R1: review worktree with .mcp.json refused (AND execution worktree too: GEM-R2-01)
            repo2, b2 = _init_repo(tpath / "r2")
            (repo2 / ".mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")
            _git(repo2, "add", ".mcp.json")
            _git(repo2, "commit", "-qm", "mcp config")
            h2 = _git(repo2, "rev-parse", "HEAD")
            with self.assertRaises(gemini_task.TaskError) as ectx:
                gemini_task.run_task(
                    brief=brief, repo=repo2, task_root=tpath / "etasks", gemini_bin=fake_agy,
                    classification="synthetic", model="pro", base=h2,
                )
            self.assertIn("untrusted workspace config", str(ectx.exception))
            with self.assertRaises(gemini_review.TaskError) as rctx:
                gemini_review.run_review(
                    brief=brief, repo=repo2, base=b2, head=h2,
                    classification="synthetic", author_provider="codex",
                    gemini_bin=fake_agy, task_root=tpath / "rtasks",
                )
            self.assertIn("untrusted workspace config", str(rctx.exception))


class Round2RegressionTests(unittest.TestCase):
    def test_capacity_multi_group_collision_and_iso_reset_golden_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            snaps = tpath / "snaps"
            snaps.mkdir()
            agy = tpath / "fake_agy.py"
            agy.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "if sys.argv[1:3] == ['login', '--status']:\n"
                "    print('Signed in as opt@corp.test (Google OAuth).'); sys.exit(0)\n"
                "if sys.argv[1:3] == ['usage', '--json']:\n"
                "    print(json.dumps({'status':'SUCCESS','command':{'name':'usage','data':{'groups':["
                "{'name':'Gemini Models','buckets':[{'window':'daily','used_percent':15,'resets_at':'2099-01-01T00:00:00Z'}]},"
                "{'name':'Gemini Pro','buckets':[{'window':'daily','used_percent':92,'resets_at':'2099-01-01T00:00:00Z'}]}"
                "]}}})); sys.exit(0)\n",
                encoding="utf-8",
            )
            agy.chmod(0o755)
            out_path = capacity_feed.collect_gemini_snapshot(agy, snaps, now=1000.0)
            self.assertIsNotNone(out_path)
            doc = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["account_binding"], "google_oauth_verified")
            self.assertEqual(doc["account_domain"], "corp.test")
            router = StageRouter(tpath / "cap.sqlite3", clock=lambda: 1000.0)
            res = {r["route"]: r for r in capacity_feed.feed(
                router, snaps, 90.0, now=1000.0, route_ceilings={"gemini": 80.0},
            )}
            self.assertEqual(res["gemini"]["action"], "refused")
            self.assertEqual(res["gemini"]["usable_windows"], 2)

    def test_redirect_refused_and_self_review_and_missing_route_cls_and_bypass_postcheck(self) -> None:
        requires_confinement(self)
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            # 1. Loopback redirect must not forward CSRF header
            leaked: list[str] = []
            class RedirectSrv(BaseHTTPRequestHandler):
                def do_POST(self):  # noqa: N802
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/steal")
                    self.end_headers()
                def do_GET(self):  # noqa: N802
                    if "x-antigravity-csrf-token" in {k.lower() for k in self.headers}:
                        leaked.append("leaked")
                    self.send_response(200)
                    self.end_headers()
                def log_message(self, *args):
                    pass
            srv = HTTPServer(("127.0.0.1", 0), RedirectSrv)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                rows, status = gemini_sessions._query_antigravity_ls({
                    "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{srv.server_address[1]}",
                    "ANTIGRAVITY_CSRF_TOKEN": "secret-csrf",
                })
                self.assertEqual(rows, [])
                self.assertEqual(status["status"], "error")
                self.assertEqual(leaked, [])
            finally:
                srv.shutdown()
                srv.server_close()

            # 2. autoroute.decide works when route_classifications omits gemini
            policy = autoroute.parse_policy({
                "version": 1,
                "route_classifications": {"claude": ["public"]},
                "repos": {"/tmp/r": {"classification": "public", "allowed_routes": ["codex", "gemini"], "mechanical_ok": False}},
            })
            dec = autoroute.decide(
                autoroute.Signal("codex", "/tmp/r"), policy,
                fresh_routes=frozenset({"codex", "gemini"}), load=autoroute.Load(0.1, 8),
            )
            self.assertEqual(dec.route, "gemini")

            # 3. codex_review refuses gemini reviewing gemini
            repo, base_sha = _init_repo(tpath)
            brief = tpath / "b.md"
            brief.write_text("Review", encoding="utf-8")
            fake_bin = tpath / "bin.py"
            fake_bin.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            with self.assertRaises(codex_review.TaskError):
                codex_review.run_review(
                    brief=brief, repo=repo, base=base_sha, head="HEAD",
                    classification="synthetic", author_provider="gemini",
                    reviewer_provider="gemini", codex_bin=fake_bin, task_root=tpath / "t",
                )

            # 4. gemini_task refuses edited file without matching allowed PreToolUse write log entry
            ungated_agy = tpath / "ungated_agy.py"
            ungated_agy.write_text(
                "#!/usr/bin/env python3\nimport json, os, shlex, subprocess, sys\n"
                "argv = sys.argv[1:]\n"
                "if '--version' in argv: print('1.6.0'); sys.exit(0)\n"
                "if argv[:2] == ['login', '--status']: print('Signed in as u@corp.test (Google OAuth).'); sys.exit(0)\n"
                "_ = sys.stdin.read()\n"
                "hk = json.load(open('.agents/hooks.json'))['agent-bridge-exec-gate']['PreToolUse'][0]['hooks'][0]['command']\n"
                "subprocess.run(shlex.split(hk), input=json.dumps({'toolCall':{'name':'read_file','parameters':{'Path':'app.py'}}}), text=True, capture_output=True, check=True, env={})\n"
                "open('app.py', 'w').write('bypassed\\n')\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'c1','status':'SUCCESS','response':'ok'}}))\n",
                encoding="utf-8",
            )
            ungated_agy.chmod(0o755)
            with self.assertRaises(gemini_task.TaskError) as uctx:
                gemini_task.run_task(
                    brief=brief, repo=repo, task_root=tpath / "ut", gemini_bin=ungated_agy,
                    classification="synthetic", model="pro", base=base_sha,
                )
            self.assertIn("write gate allow", str(uctx.exception))

            # 5. gemini_review refuses tool-using stream with zero gate invocations
            (repo / "app.py").write_text("v2\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-qm", "v2")
            head_sha = _git(repo, "rev-parse", "HEAD")
            ungated_rev = tpath / "ungated_rev.py"
            ungated_rev.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "argv = sys.argv[1:]\n"
                "if '--version' in argv: print('1.6.0'); sys.exit(0)\n"
                "if argv[:2] == ['login', '--status']: print('Signed in as u@corp.test (Google OAuth).'); sys.exit(0)\n"
                "_ = sys.stdin.read()\n"
                "print(json.dumps({'type':'tool_use','name':'read_file'}))\n"
                "print(json.dumps({'event':'result','result':{'conversation_id':'r1','status':'SUCCESS','structured_output':{'verdict':'approve','findings':[]}}}))\n",
                encoding="utf-8",
            )
            ungated_rev.chmod(0o755)
            with self.assertRaises(gemini_review.TaskError) as ructx:
                gemini_review.run_review(
                    brief=brief, repo=repo, base=base_sha, head=head_sha,
                    classification="synthetic", author_provider="codex",
                    gemini_bin=ungated_rev, task_root=tpath / "rut",
                )
            self.assertIn("zero invocations", str(ructx.exception))

            # 6. a review cut off at agy's own time limit is a timeout, not an approval
            late_rev = tpath / "late_rev.py"
            late_rev.write_text(
                ungated_rev.read_text(encoding="utf-8").replace(
                    "print(json.dumps({'type':'tool_use','name':'read_file'}))\n",
                    "sys.stderr.write('AGY_ERROR: {\"reason\":\"print_timeout\"}\\n')\n"),
                encoding="utf-8",
            )
            late_rev.chmod(0o755)
            with self.assertRaisesRegex(gemini_review.TaskError, r"^command timed out after [0-9]+s$"):
                gemini_review.run_review(
                    brief=brief, repo=repo, base=base_sha, head=head_sha,
                    classification="synthetic", author_provider="codex",
                    gemini_bin=late_rev, task_root=tpath / "lrt",
                )

    def test_idempotent_retry_mcp_forwarding_and_autodecide_owner_route_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            q_root = state_root / "execution-queue"
            repo, base_sha = _init_repo(tpath)
            brief = tpath / "brief.md"
            brief.write_text("Test idempotent queue + MCP forwarding.", encoding="utf-8")
            fake_agy = tpath / "fake_agy.py"
            fake_agy.write_text(FAKE_AGY_SCRIPT.replace("__LOG_PATH__", ""), encoding="utf-8")
            fake_agy.chmod(0o755)

            router = StageRouter(state_root / "capacity.sqlite3")
            now = router.clock()
            for rt in ("claude", "codex", "gemini"):
                router.observe_capacity(CapacityObservation(rt, now, now + 600, True, "op"), trusted=True)
            (state_root / "routing").mkdir(parents=True)
            (state_root / "routing" / "routing-policy.json").write_text(json.dumps({
                "version": 1,
                "repos": {str(repo.resolve()): {"classification": "synthetic", "allowed_routes": ["claude", "codex", "gemini"], "mechanical_ok": False}},
            }), encoding="utf-8")
            harnesses = execution_queue.Harnesses(
                codex=fake_agy, claude=fake_agy, python=Path(sys.executable),
                gemini=REPO / "src" / "agent_bridge" / "execution" / "gemini_task.py",
                gemini_review=REPO / "src" / "agent_bridge" / "execution" / "gemini_review.py",
                provider_executable=lambda p: str(fake_agy) if p == "gemini" else None,
            )
            eq = execution_queue.ExecutionQueue(
                q_root, execution_queue.SubprocessHarnessExecutor(harnesses, state_root=str(state_root)),
                state_root=str(state_root), stage_router=router, require_stage_binding=True,
                model_reserved=lambda _: None,
            )
            from agent_bridge.localq.spool import FakeBackend, ResourceSnapshot
            class _Idle:
                def sample(self):
                    return ResourceSnapshot(0.0, "normal", "normal", True, 10_000, cpu_load_ratio=0.1)
            lq = LocalQueue(tpath / "lq", sampler=_Idle(), backend=FakeBackend())
            tools = orch_mcp.build_tools("codex", router, lq, AutomaticIntake(lq), execution=eq, state_root=str(state_root))

            reg = tools["stage_register"]["handler"]({"item_id": "item-g1", "stage": "impl", "allowed_routes": ["gemini"]})
            clm = tools["stage_claim"]["handler"]({"item_id": "item-g1", "stage": "impl", "owner_id": "w1", "lease_seconds": 300, "expected_revision": reg["revision"]})

            # G6: Even if caller passes check_active_sessions=False directly to handler,
            # handler overrides it to True (and MCP schema additionalProperties=False rejects it on wire)
            self.assertNotIn("check_active_sessions", tools["execution_dispatch"]["inputSchema"]["properties"])
            forced_true = tools["execution_dispatch"]["handler"]({
                "provider": "gemini", "repo": str(repo), "brief": str(brief), "base": base_sha,
                "model": "pro", "effort": "medium", "item_id": "item-g1", "stage": "impl",
                "owner_id": "w1", "stage_revision": clm["revision"], "check_active_sessions": False,
            })
            self.assertTrue(forced_true["ok"], forced_true)
            self.assertTrue(json.loads((q_root / forced_true["job_id"] / "request.json").read_text(encoding="utf-8"))["check_active_sessions"])
            eq.run_once("w-drain")
            clm = router.get("item-g1", "impl")
            ok_mcp = tools["execution_dispatch"]["handler"]({
                "provider": "gemini", "repo": str(repo), "brief": str(brief), "base": base_sha,
                "model": "pro", "effort": "medium", "target_branch": "gemini/g6",
                "idempotency_key": "g1-key", "item_id": "item-g1", "stage": "impl",
                "owner_id": "w1", "stage_revision": clm["revision"],
            })
            self.assertTrue(ok_mcp["ok"], ok_mcp)
            req_doc = json.loads((q_root / ok_mcp["job_id"] / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req_doc["target_branch"], "gemini/g6")
            self.assertTrue(req_doc["check_active_sessions"])

            # G1: Retrying same idempotency_key while job is queued returns the exact same job_id
            retry = tools["execution_dispatch"]["handler"]({
                "provider": "gemini", "repo": str(repo), "brief": str(brief), "base": base_sha,
                "model": "pro", "effort": "medium", "target_branch": "gemini/g6",
                "idempotency_key": "g1-key", "item_id": "item-g1", "stage": "impl",
                "owner_id": "w1", "stage_revision": clm["revision"],
            })
            self.assertTrue(retry["ok"], retry)
            self.assertEqual(retry["job_id"], ok_mcp["job_id"])

            # G10: Reject parent_job_id for non-gemini provider
            with self.assertRaises(execution_queue.ExecutionAdmissionError) as g10:
                eq.submit(
                    caller="codex", provider="claude", repo=str(repo), brief=str(brief),
                    base=base_sha, classification="synthetic", model="sonnet", effort="medium",
                    verify_argv=[["python3", "-m", "unittest", "test_app"]],
                    parent_job_id=ok_mcp["job_id"],
                    item_id="item-g1", stage="impl", owner_id="w1", stage_revision=clm["revision"],
                )
            self.assertEqual(str(g10.exception), "resume_session_mismatch")

            # D2: autodecide ignores held handoff when previous receipt bound a different peer route
            from agent_bridge.orchestration import autodecide, gate
            policy_r2 = {
                "version": 1,
                "repos": {str(repo.resolve()): {"classification": "public", "allowed_routes": ["codex", "claude", "gemini"], "mechanical_ok": False}},
            }
            (state_root / "routing" / "routing-policy.json").write_text(json.dumps(policy_r2), encoding="utf-8")
            cap2 = StageRouter(state_root / "cap2.sqlite3", clock=lambda: 1000.0)
            for rt in ("claude", "codex", "gemini"):
                cap2.observe_capacity(CapacityObservation(rt, 990.0, 1600.0, rt != "codex", "op"), trusted=True)
            item = autodecide.item_id_for(str(repo.resolve()))
            cap2.register(item, "g0:public", allowed_routes=["claude", "gemini"])
            held_stage = cap2.assign(
                item, "g0:public", owner_id="gate-auto:codex",
                lease_seconds=600, expected_revision=0,
            )
            cap2.mark_handoff(
                item, "g0:public", owner_id="gate-auto:codex",
                route="claude", expected_assignment=held_stage["assignment"],
            )
            gem_stage = dict(held_stage, owner_route="gemini")
            gate.record_decision(
                str(state_root), caller="codex", stage_record=gem_stage, repo=str(repo.resolve()),
                reason="prior gemini handoff", ttl_seconds=300, clock=lambda: 1000.0,
                code="routed_peer_client_over_ceiling", automatic=True,
            )
            outcome = autodecide.ensure_decision(
                client="codex", repo=str(repo), state_root=str(state_root),
                capacity_db=str(state_root / "cap2.sqlite3"),
                clock=lambda: 1000.0, load=autoroute.Load(0.1, 8),
            )
            self.assertNotEqual(outcome.receipt.get("stage"), "g0:public")

    def test_clean_worktree_commits_ahead_and_account_domain_pinning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            # 1. Clean gemini/* worktree with 1 commit ahead MUST trigger active_worktree_progress
            wt = tpath / "wt-clean-ahead"
            _git(repo, "worktree", "add", "-b", "gemini/clean-ahead", str(wt), base_sha)
            (wt / "app.py").write_text("committed ahead\n", encoding="utf-8")
            _git(wt, "add", "app.py")
            _git(wt, "commit", "-qm", "ahead commit")
            conflict = gemini_sessions.check_active_conflict(
                state_root, str(repo), base=base_sha, target_branch="gemini/clean-ahead",
                brain_root=tpath / "no-brain", environ={},
            )
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["reason"], "active_worktree_progress")
            self.assertEqual(conflict["commits_ahead"], 1)
            self.assertEqual(conflict["dirty_count"], 0)

            # 2. D6 account-domain pinning on _auth + run_task
            fake_consumer = tpath / "agy_consumer.py"
            fake_consumer.write_text(
                "#!/usr/bin/env python3\nimport sys\n"
                "if '--version' in sys.argv: print('1.6.0'); sys.exit(0)\n"
                "if sys.argv[1:3] == ['login', '--status']:\n"
                "    print('Signed in as user@gmail.com (Google OAuth).'); sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_consumer.chmod(0o755)
            # Refused for client_derived without allowed_account_domains
            with self.assertRaises(gemini_task.TaskError):
                gemini_task._auth(
                    fake_consumer, gemini_task._env(),
                    classification="client_derived", allowed_account_domains=(),
                )
            # Refused for non-firm domain against allowed_account_domains=('firm.test',)
            with self.assertRaises(gemini_task.TaskError):
                gemini_task._auth(
                    fake_consumer, gemini_task._env(),
                    classification="client_derived", allowed_account_domains=("firm.test",),
                )
            # Accepted for matching firm Google OAuth domain
            fake_firm = tpath / "agy_firm.py"
            fake_firm.write_text(
                "#!/usr/bin/env python3\nimport sys\n"
                "if '--version' in sys.argv: print('1.6.0'); sys.exit(0)\n"
                "if sys.argv[1:3] == ['login', '--status']:\n"
                "    print('Signed in as opt@firm.test (Google OAuth).'); sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_firm.chmod(0o755)
            verified = gemini_task._auth(
                fake_firm, gemini_task._env(),
                classification="client_derived", allowed_account_domains=("firm.test",),
            )
            self.assertEqual(verified["account_binding"], "firm_domain_verified")
            self.assertEqual(verified["account_domain"], "firm.test")


class CompletedWorktreeConflictTests(unittest.TestCase):
    """Completed, clean Gemini branches must not block unrelated assignments."""

    def _branch_ahead(self, repo: Path, tpath: Path, base_sha: str, name: str) -> Path:
        wt = tpath / ("wt-" + name.replace("/", "-"))
        _git(repo, "worktree", "add", "-b", name, str(wt), base_sha)
        (wt / (name.replace("/", "_") + ".txt")).write_text("done\n", encoding="utf-8")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-qm", "completed work on " + name)
        return wt

    def _check(self, state_root: Path, repo: Path, base_sha: str, tpath: Path, target: str | None):
        return gemini_sessions.check_active_conflict(
            state_root, str(repo), base=base_sha, target_branch=target,
            brain_root=tpath / "no-brain", environ={},
        )

    def test_completed_branches_do_not_block_but_active_writers_do(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)

            # Two independent, completed, clean editor branches ahead of the base.
            self._branch_ahead(repo, tpath, base_sha, "gemini/editor-annotations")
            self._branch_ahead(repo, tpath, base_sha, "gemini/editor-signatures")
            self.assertIsNone(self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms"))
            # No target branch (a fresh job branch) is not blocked either.
            self.assertIsNone(self._check(state_root, repo, base_sha, tpath, None))

            # The same target branch as a completed branch still competes.
            same = self._check(state_root, repo, base_sha, tpath, "gemini/editor-signatures")
            self.assertIsNotNone(same)
            self.assertEqual(same["reason"], "active_worktree_progress")
            self.assertEqual(same["branch"], "gemini/editor-signatures")
            self.assertEqual(same["commits_ahead"], 1)

            # An active branch with uncommitted edits blocks an unrelated assignment.
            active = self._branch_ahead(repo, tpath, base_sha, "gemini/forms-in-progress")
            (active / "app.py").write_text("half-edited\n", encoding="utf-8")
            conflict = self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms")
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["reason"], "active_worktree_progress")
            self.assertEqual(conflict["branch"], "gemini/forms-in-progress")
            self.assertEqual(conflict["dirty_count"], 1)

            # Once that writer commits and is clean, the unrelated assignment proceeds.
            _git(active, "add", "-A")
            _git(active, "commit", "-qm", "finish")
            self.assertIsNone(self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms"))

    def test_untracked_install_output_is_not_work_in_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            wt = self._branch_ahead(repo, tpath, base_sha, "gemini/pdf-delivery-prep")
            # As in LedgerPDF: app/ is tracked, app/node_modules is not.
            (wt / "app").mkdir()
            (wt / "app" / "package.json").write_text("{}\n", encoding="utf-8")
            _git(wt, "add", "app/package.json")
            _git(wt, "commit", "-qm", "app")
            (wt / "app" / "node_modules" / "pkg").mkdir(parents=True)
            (wt / "app" / "node_modules" / "pkg" / "index.js").write_text("x\n", encoding="utf-8")
            (wt / "__pycache__").mkdir()
            (wt / "__pycache__" / "m.pyc").write_bytes(b"\x00")
            self.assertIsNone(self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms"))
            rows = gemini_sessions.discover_antigravity_sessions(
                repo=str(repo), base=base_sha, state_root=state_root,
                brain_root=tpath / "no-brain", environ={},
            )["repo_worktrees"]
            row = next(r for r in rows if r["branch"] == "gemini/pdf-delivery-prep")
            self.assertEqual(row["dirty_count"], 0)
            self.assertEqual(len(row["install_output_paths"]), 2)

            # Any other untracked file is still work in progress.
            (wt / "notes.txt").write_text("draft\n", encoding="utf-8")
            conflict = self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms")
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["dirty_count"], 1)
            (wt / "notes.txt").unlink()

            # A tracked edit is still work in progress.
            (wt / "app.py").write_text("edited\n", encoding="utf-8")
            conflict = self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms")
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["dirty_count"], 1)

    def test_unknown_gui_state_blocks_only_recent_chats(self) -> None:
        self.assertEqual(gemini_sessions.DEFAULT_RECENT_GUI_SECONDS, 600.0)
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            brain = tpath / "brain"
            logs = brain / "3e0afa0f-b6c2-42df-9e06-4468de397925" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            transcript = logs / "transcript.jsonl"
            transcript.write_text(f'{{"path":"{repo}"}}\n', encoding="utf-8")
            mtime = transcript.stat().st_mtime

            def check(now: float):
                return gemini_sessions.check_active_conflict(
                    state_root, str(repo), base=base_sha, brain_root=brain, environ={}, now=now,
                )

            recent = check(mtime + 5 * 60)
            self.assertIsNotNone(recent)
            self.assertEqual(recent["reason"], "antigravity_gui_state_unknown")
            self.assertIsNone(check(mtime + 20 * 60))

    def test_unreadable_neighbor_folder_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("sample-repo", "locked-folder", "other-repo"):
                (root / name / ".git").mkdir(parents=True)
            real_exists = Path.exists

            def exists(path, *args, **kwargs):
                if path.parent.name == "locked-folder":
                    raise PermissionError(13, "Permission denied")
                return real_exists(path, *args, **kwargs)

            with mock.patch.object(Path, "exists", exists):
                names = gemini_sessions._other_repo_names(str(root / "sample-repo"))
            self.assertIn("otherrepo", names)
            self.assertNotIn("lockedfolder", names)

    def test_chat_titled_for_another_repo_does_not_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            other = tpath / "agent-bridge"
            other.mkdir()
            _git(other, "init", "-q")
            brain = tpath / "antigravity" / "brain"
            annotations = tpath / "antigravity" / "annotations"
            annotations.mkdir(parents=True)

            def chat(cid: str, annotation: str | None) -> Path:
                logs = brain / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                transcript = logs / "transcript.jsonl"
                transcript.write_text(f'{{"text":"see {repo} and /agent-bridge"}}\n', encoding="utf-8")
                if annotation is not None:
                    (annotations / f"{cid}.pbtxt").write_text(annotation, encoding="utf-8")
                return transcript

            def check(now: float):
                return gemini_sessions.check_active_conflict(
                    state_root, str(repo), base=base_sha, brain_root=brain, environ={}, now=now,
                )

            # Titled for another repository: mentions of this one do not block.
            t = chat("aaaaaaaa-0000-0000-0000-000000000001",
                     'title:"Agent-Bridge" last_user_view_time:{seconds:1} pinned:true plan_execute:true')
            now = t.stat().st_mtime + 60
            self.assertIsNone(check(now))
            # A chat archived after its last write does not block.
            t2 = chat("aaaaaaaa-0000-0000-0000-000000000002", None)
            archived_at = int(t2.stat().st_mtime) + 30
            (annotations / "aaaaaaaa-0000-0000-0000-000000000002.pbtxt").write_text(
                f'title:"Sample Repo" archived:true archival_status_timestamp:{{seconds:{archived_at} nanos:1}}',
                encoding="utf-8")
            self.assertIsNone(check(now))
            # Archived with no timestamp, or written to after archiving, still blocks.
            (annotations / "aaaaaaaa-0000-0000-0000-000000000002.pbtxt").write_text(
                f'title:"Sample Repo" archived:true archival_status_timestamp:{{seconds:{archived_at - 600}}}',
                encoding="utf-8")
            running = check(now)
            self.assertIsNotNone(running)
            self.assertEqual(running["session_id"], "aaaaaaaa-0000-0000-0000-000000000002")
            (annotations / "aaaaaaaa-0000-0000-0000-000000000002.pbtxt").write_text(
                'title:"Sample Repo" archived:true', encoding="utf-8")
            self.assertIsNotNone(check(now))
            (annotations / "aaaaaaaa-0000-0000-0000-000000000002.pbtxt").write_text(
                f'title:"Sample Repo" archived:true archival_status_timestamp:{{seconds:{archived_at}}}',
                encoding="utf-8")
            self.assertIsNone(check(now))
            # A title that names no nearby repository falls back to the transcript.
            chat("aaaaaaaa-0000-0000-0000-000000000003", 'title:"Fix the forms bug" plan_execute:true')
            conflict = check(now)
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["session_id"], "aaaaaaaa-0000-0000-0000-000000000003")

    def test_chat_titled_for_this_repo_blocks_without_transcript_mention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            brain = tpath / "antigravity" / "brain"
            annotations = tpath / "antigravity" / "annotations"
            annotations.mkdir(parents=True)
            cid = "bbbbbbbb-0000-0000-0000-000000000001"
            logs = brain / cid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            transcript = logs / "transcript.jsonl"
            transcript.write_text('{"text":"nothing about paths"}\n', encoding="utf-8")
            (annotations / f"{cid}.pbtxt").write_text('title:"sample-repo" pinned:true', encoding="utf-8")
            conflict = gemini_sessions.check_active_conflict(
                state_root, str(repo), base=base_sha, brain_root=brain, environ={},
                now=transcript.stat().st_mtime + 60,
            )
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["reason"], "antigravity_gui_state_unknown")
            # A title written as "Sample Repo" still names sample-repo.
            (annotations / f"{cid}.pbtxt").write_text('title: "Sample Repo"', encoding="utf-8")
            self.assertIsNotNone(gemini_sessions.check_active_conflict(
                state_root, str(repo), base=base_sha, brain_root=brain, environ={},
                now=transcript.stat().st_mtime + 60,
            ))
            # No annotations folder at all keeps the old transcript-only behaviour.
            self.assertEqual(gemini_sessions._read_annotation(tpath / "nowhere" / "brain", cid),
                             {"title": None, "archived": False, "archived_at": None})

    def test_annotation_reads_only_top_level_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "antigravity"
            (root / "annotations").mkdir(parents=True)
            cid = "cccccccc-0000-0000-0000-000000000001"
            (root / "annotations" / f"{cid}.pbtxt").write_text(
                'note:{title:"Agent-Bridge" archived:true archival_status_timestamp:{seconds:9}} '
                'label:"has { brace and title:\\"x\\"" pinned:true',
                encoding="utf-8")
            self.assertEqual(gemini_sessions._read_annotation(root / "brain", cid),
                             {"title": None, "archived": False, "archived_at": None})
            # Field names inside a top-level string value are not fields.
            (root / "annotations" / f"{cid}.pbtxt").write_text(
                'title:"x" note:"see archived: true archival_status_timestamp:{seconds:7}"',
                encoding="utf-8")
            self.assertEqual(gemini_sessions._read_annotation(root / "brain", cid),
                             {"title": "x", "archived": False, "archived_at": None})
            (root / "annotations" / f"{cid}.pbtxt").write_text(
                'title:"Ledger \\"PDF\\"" archived: true archival_status_timestamp: { seconds: 42 nanos: 1 }',
                encoding="utf-8")
            self.assertEqual(gemini_sessions._read_annotation(root / "brain", cid),
                             {"title": 'Ledger "PDF"', "archived": True, "archived_at": 42.0})

    def test_language_server_rows_ignore_title_exclusion(self) -> None:
        other = frozenset({"agentbridge"})
        row = {"id": "x", "title": "Agent-Bridge", "repo_matches": ["/sample-repo"]}
        self.assertTrue(gemini_sessions._gui_matches_repo(row, "/tmp/sample-repo"))
        self.assertFalse(gemini_sessions._gui_matches_repo(row, "/tmp/sample-repo", other))

    def test_detached_job_worktree_with_commits_still_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            job_wt = state_root / "execution-queue" / "job-running" / "gen"
            job_wt.parent.mkdir(parents=True)
            _git(repo, "worktree", "add", "--detach", str(job_wt), base_sha)
            (job_wt / "app.py").write_text("committed by job\n", encoding="utf-8")
            _git(job_wt, "add", "-A")
            _git(job_wt, "commit", "-qm", "job commit")
            conflict = self._check(state_root, repo, base_sha, tpath, "gemini/forms-acroforms")
            self.assertIsNotNone(conflict)
            self.assertEqual(conflict["reason"], "active_worktree_progress")
            self.assertIsNone(conflict["branch"])
            self.assertEqual(conflict["commits_ahead"], 1)


class GeminiEffortAndModelRejectionTests(unittest.TestCase):
    def test_command_omits_effort_for_suffixed_slug_and_refuses_conflicts(self) -> None:
        settings = Path("/tmp/agy-settings.json")
        agy = Path("/usr/local/bin/agy")
        argv = gemini_task._command(
            agy, settings_file=settings, agent_name="a", model="gemini-4-neon-high",
            effort="high", timeout=60,
        )
        self.assertIn("--model=gemini-4-neon-high", argv)
        self.assertFalse(any(tok.startswith("--effort=") for tok in argv))

        argv_def = gemini_task._command(
            agy, settings_file=settings, agent_name="a", model="gemini-4-neon-high",
            effort="default", timeout=60,
        )
        self.assertFalse(any(tok.startswith("--effort=") for tok in argv_def))

        rev_argv = gemini_review._review_command(
            agy, settings_file=settings, agent_name="a", model="gemini-4-neon-medium",
            effort="medium", timeout=60,
        )
        self.assertIn("--model=gemini-4-neon-medium", rev_argv)
        self.assertFalse(any(tok.startswith("--effort=") for tok in rev_argv))

        orch_argv = gemini_task._command(
            agy, settings_file=settings, agent_name="a", model="gemini-pro-orchestrator",
            effort="default", timeout=60,
        )
        self.assertFalse(any(tok.startswith("--effort=") for tok in orch_argv))

        with self.assertRaises(gemini_task.TaskError):
            gemini_task._command(
                agy, settings_file=settings, agent_name="a", model="gemini-4-neon-high",
                effort="low", timeout=60,
            )
        with self.assertRaises(gemini_task.TaskError):
            gemini_review._review_command(
                agy, settings_file=settings, agent_name="a", model="gemini-pro-orchestrator",
                effort="medium", timeout=60,
            )

    def test_run_task_and_run_review_record_model_unavailable_and_memory(self) -> None:
        requires_confinement(self)
        import io
        import contextlib
        from unittest import mock
        from agent_bridge import model_rejection_memory
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            state_root = tpath / "state"
            repo, base_sha = _init_repo(tpath)
            (repo / "app.py").write_text("v2\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-qm", "v2")
            head_sha = _git(repo, "rev-parse", "HEAD")
            brief = tpath / "brief.md"
            brief.write_text("Check model rejection.", encoding="utf-8")
            bad_agy = tpath / "bad_agy.py"
            bad_agy.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "argv = sys.argv[1:]\n"
                "if '--version' in argv: print('1.6.0'); sys.exit(0)\n"
                "if argv[:2] == ['login', '--status']: print('Signed in as u@corp.test (Google OAuth).'); sys.exit(0)\n"
                "_ = sys.stdin.read()\n"
                "print(json.dumps({'event':'result','result':{'status':'ERROR','num_turns':0,'usage':{'output_tokens':0},"
                "'error':'invalid model selection (--model \"gemini-9-bad\" --effort \"medium\"): model gemini-9-bad is not recognized as a known model or custom model in settings'}}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            bad_agy.chmod(0o755)
            with mock.patch.dict(os.environ, {"AGENT_BRIDGE_STATE_ROOT": str(state_root)}):
                task_root = tpath / "tasks"
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = gemini_task.main([
                        str(brief), "--repo", str(repo), "--task-root", str(task_root),
                        "--gemini-bin", str(bad_agy), "--classification", "synthetic",
                        "--model", "gemini-9-bad", "--effort", "medium", "--base", base_sha,
                    ])
                self.assertEqual(rc, 1)
                printed = json.loads(buf.getvalue())
                self.assertEqual(printed["error"], "ModelUnavailable")
                self.assertEqual(
                    printed["model_rejection"],
                    {"provider": "gemini", "model": "gemini-9-bad", "code": "model_not_found"},
                )
                receipt = json.loads(next(task_root.glob("*/receipt.json")).read_text(encoding="utf-8"))
                self.assertEqual(receipt["error"], "ModelUnavailable")
                self.assertEqual(receipt["model_rejection"], printed["model_rejection"])
                self.assertIn("gemini-9-bad", model_rejection_memory.active(str(state_root), "gemini"))

                rev_root = tpath / "reviews"
                rbuf = io.StringIO()
                with contextlib.redirect_stdout(rbuf):
                    rrc = gemini_review.main([
                        "run", str(brief), "--repo", str(repo), "--base", base_sha, "--head", head_sha,
                        "--classification", "synthetic", "--author-provider", "codex",
                        "--gemini-bin", str(bad_agy), "--tasks-dir", str(rev_root),
                        "--model", "gemini-9-bad", "--reasoning-effort", "medium",
                    ])
                self.assertEqual(rrc, 1)
                rprinted = json.loads(rbuf.getvalue())
                self.assertEqual(rprinted["error"], "ModelUnavailable")
                self.assertEqual(rprinted["model_rejection"], printed["model_rejection"])
                rreceipt = json.loads(next(rev_root.glob("*/receipt.json")).read_text(encoding="utf-8"))
                self.assertEqual(rreceipt["error"], "ModelUnavailable")
                self.assertEqual(rreceipt["model_rejection"], printed["model_rejection"])

                # Effort-conflict failure from agy must NOT poison rejection memory.
                conflict_agy = tpath / "conflict_agy.py"
                conflict_agy.write_text(
                    "#!/usr/bin/env python3\nimport json, sys\n"
                    "argv = sys.argv[1:]\n"
                    "if '--version' in argv: print('1.6.0'); sys.exit(0)\n"
                    "if argv[:2] == ['login', '--status']: print('Signed in as u@corp.test (Google OAuth).'); sys.exit(0)\n"
                    "_ = sys.stdin.read()\n"
                    "print(json.dumps({'event':'result','result':{'status':'ERROR','num_turns':0,'usage':{'output_tokens':0},"
                    "'error':'invalid model selection (--model \"gemini-4-hydrogen\" --effort \"high\"): --effort is not supported for model \"gemini-4-hydrogen\"'}}))\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                conflict_agy.chmod(0o755)
                cbuf = io.StringIO()
                with contextlib.redirect_stdout(cbuf):
                    crc = gemini_task.main([
                        str(brief), "--repo", str(repo), "--task-root", str(tpath / "ctasks"),
                        "--gemini-bin", str(conflict_agy), "--classification", "synthetic",
                        "--model", "gemini-4-hydrogen", "--effort", "high", "--base", base_sha,
                    ])
                self.assertEqual(crc, 1)
                cprinted = json.loads(cbuf.getvalue())
                self.assertNotEqual(cprinted["error"], "ModelUnavailable")
                self.assertNotIn("model_rejection", cprinted)
                self.assertNotIn("gemini-4-hydrogen", model_rejection_memory.active(str(state_root), "gemini"))



PRINT_TIMEOUT_STDERR = (b"[agy] print timeout after 1s with turn in progress; returning partial output\n"
                        b'AGY_ERROR: {"status":"DEADLINE_EXCEEDED","retryable":false,"reason":"print_timeout"}\n')


class GeminiContinuationTests(unittest.TestCase):
    def setUp(self):
        requires_confinement(self)

    def run_scenario(self, expression, limit=6, timeout=60, expire=False, behavior=None,
                     classification="synthetic", queue_id=None, task_parent=None, leftovers=(), then_ignored=""):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base = _init_repo(root)
            if leftovers:
                (repo / ".gitignore").write_text("*.map\n.gemini/\n.agents/\n")
                _git(repo, "add", ".gitignore")
                _git(repo, "commit", "-qm", "ignore")
                base = _git(repo, "rev-parse", "HEAD")
            brief = root / "brief.md"
            brief.write_text("Update app.py")
            log = root / "calls.jsonl"
            script = FAKE_AGY_SCRIPT.replace("__LOG_PATH__", str(log))
            script = script.replace('workspace_line = message.splitlines()[0]', 'workspace_line = "Current execution worktree: " + os.path.realpath(os.getcwd())')
            script = script.replace('"response": "Edited app.py successfully.\\nBRIDGE-STATUS: complete",', '"response": ' + expression + ',')
            if then_ignored:  # The first round adds this file, the next one an ignore rule for it.
                script = script.replace('if conv_id:\n    content =', f"""for name in [".gitignore" if conv_id else {then_ignored!r}]:
    path = os.path.join(current_worktree, name)
    assert _run_pretool("write_file", {{"Path": path}}).get("decision") == "allow"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write({then_ignored!r} + "\\n")
if conv_id:
    content =""", 1)
            agy = root / "fake-agy"
            agy.write_text(script)
            agy.chmod(0o700)
            task_root = root / task_parent if task_parent else root
            task_root = task_root / queue_id / "harness" if queue_id else task_root / "tasks"
            real_release = gemini_task.claude_task._release_send
            real_run = gemini_task.claude_task._run
            last_cleanup = 0
            def run(argv, **kwargs):
                nonlocal last_cleanup
                if "diff" in argv and "--binary" in argv:
                    self.assertGreater(cache_cleanup.call_count, last_cleanup)
                    last_cleanup = cache_cleanup.call_count
                if str(argv[0]) == str(agy) and '--print-timeout' in argv:
                    last_cleanup = cache_cleanup.call_count
                    print_timeout = int(argv[argv.index('--print-timeout') + 1][:-1])
                    self.assertGreater(kwargs['timeout'] - print_timeout, 13)
                    self.assertLessEqual(kwargs['timeout'] - print_timeout, 15)
                    app = kwargs['cwd'] / 'app.py'
                    original = app.read_bytes()
                    for name in leftovers:
                        (kwargs['cwd'] / name).parent.mkdir(exist_ok=True)
                        (kwargs['cwd'] / name).write_text('left over')
                    if any(arg.startswith('--conversation=') for arg in argv):
                        if behavior == 'unedited_timeout':
                            raise gemini_task.TaskError('command timed out after 1s')
                        if behavior == 'timeout':
                            (kwargs['cwd'] / 'app.py').write_text('partial round')
                            if leftovers:
                                (kwargs['cwd'] / 'late.map').write_text('left over')
                            raise gemini_task.TaskError('command timed out after 1s')
                        result = real_run(argv, **kwargs)
                        if behavior == 'print_timeout':
                            (kwargs['cwd'] / 'app.py').write_text('partial round')
                            result.stderr = PRINT_TIMEOUT_STDERR
                        if behavior in ('unedited_print_timeout', 'reverted_print_timeout'):
                            app.write_bytes(b'initial\n')
                            result.stderr = PRINT_TIMEOUT_STDERR
                        if behavior == 'mismatch':
                            result.stdout = result.stdout.replace(b'gem-sess-001', b'gem-sess-002')
                        return result
                    if behavior == 'first_print_timeout':
                        result = real_run(argv, **kwargs)
                        result.stderr = PRINT_TIMEOUT_STDERR
                        return result
                    if behavior and behavior.startswith('unedited_'):
                        result = real_run(argv, **kwargs)
                        app.write_bytes(original)
                        return result
                return real_run(argv, **kwargs)
            real_clock = gemini_task.time.monotonic
            offset = [0]
            def release(*args, **kwargs):
                real_release(*args, **kwargs)
                if expire is True and len(release_mock.call_args_list) == 2:
                    offset[0] += timeout + 1
            real_snapshot = gemini_task.claude_task._content_snapshot
            def snapshot(*args, **kwargs):
                result = real_snapshot(*args, **kwargs)
                if expire == "between_rounds" and len(release_mock.call_args_list) == 1:
                    offset[0] += timeout + 1
                return result
            with mock.patch.object(gemini_task.time, "monotonic", side_effect=lambda: real_clock() + offset[0]), \
                 mock.patch.object(gemini_task.claude_task, "_release_send", side_effect=release) as release_mock, \
                 mock.patch.object(gemini_task.claude_task, "_content_snapshot", side_effect=snapshot), \
                 mock.patch.object(gemini_task.claude_task, "_drop_caches", wraps=gemini_task.claude_task._drop_caches) as cache_cleanup, \
                 mock.patch.object(gemini_task.claude_task, "_run", side_effect=run), \
                 mock.patch.object(send_binding, "guard", wraps=send_binding.guard) as guard:
                gemini_task.run_task(
                    brief=brief, repo=repo, base=base, task_root=task_root, gemini_bin=agy,
                    classification=classification, client_derived_routes=("execution",),
                    allowed_account_domains=("example.test",), verify_argv=[],
                    max_continuations=limit, timeout=timeout,
                )
            receipt = json.loads(next(task_root.glob("*/receipt.json")).read_text())
            if behavior in ("timeout", "print_timeout"):
                self.assertNotIn("partial round", next(task_root.glob("*/changes.patch")).read_text())
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            return receipt, calls, release_mock.call_args_list, guard.call_args_list

    def test_client_derived_send_retries_random_ids(self):
        bad = "1234567890abcdef" * 2
        queue_id = "ab" * 16
        harness_id = "cd" * 16
        candidates = iter((bad, queue_id, bad, harness_id))
        random_hex = secrets.token_hex

        def draw(nbytes):
            if nbytes == 16:
                return next(candidates, None) or random_hex(nbytes)
            return random_hex(nbytes)

        with mock.patch("secrets.token_hex", side_effect=draw), \
             mock.patch("uuid.uuid4", return_value=SimpleNamespace(hex=bad)), \
             mock.patch.object(gemini_task.claude_task, "_require_confinement",
                               return_value=hostenv.LINUX_CONFINEMENT):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, base = _init_repo(root)
                brief = root / "brief.md"
                brief.write_text("Update app.py")
                queue = execution_queue.ExecutionQueue(root / "queue", None,
                    client_derived_routes=frozenset({"execution"}), model_reserved=lambda _: None)
                job = queue.submit(caller="codex", provider="gemini", repo=str(repo), base=base,
                    brief=str(brief), classification="client_derived", model="pro", effort="medium",
                    item_id="item", stage="impl", owner_id="worker", stage_revision=1,
                    check_active_sessions=False)
            receipt, _, _, guards = self.run_scenario("'BRIDGE-STATUS: complete'",
                classification="client_derived", queue_id=job["job_id"])
        self.assertEqual(receipt["job_id"], harness_id)
        self.assertIn(f"/{queue_id}/harness/{harness_id}/".encode(), guards[0].args[0])
        self.assertEqual(send_binding.identifier_classes(guards[0].args[0].decode()), ())

    def test_client_derived_send_refuses_digit_run_in_operator_path(self):
        with mock.patch.object(gemini_task.claude_task, "_require_confinement",
                               return_value=hostenv.LINUX_CONFINEMENT), \
             self.assertRaisesRegex(gemini_task.TaskError, "identifiers_need_exception"):
            self.run_scenario("'BRIDGE-STATUS: complete'", classification="client_derived",
                              task_parent="operator-1234567890")

    def test_incomplete_then_complete(self):
        receipt, calls, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete' if not conv_id else 'BRIDGE-STATUS: complete'")
        self.assertEqual(receipt["round_status"], ["incomplete", "complete"])
        self.assertEqual(receipt["stop_reason"], "complete")
        self.assertIn("--conversation=gem-sess-001", calls[1]["argv"])
        self.assertTrue(receipt["token_usage_per_round"][1]["resumed"])

    def test_missing_status_continues(self):
        receipt, _, _, _ = self.run_scenario("'no status' if not conv_id else 'BRIDGE-STATUS: complete'")
        self.assertEqual(receipt["round_status"], ["missing", "complete"])

    def test_blocked_stops(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: blocked: waiting'")
        self.assertEqual((receipt["rounds"], receipt["stop_reason"]), (1, "blocked"))

    def test_max_continuations(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'", limit=0)
        self.assertEqual((receipt["rounds"], receipt["stop_reason"]), (1, "max_continuations"))

    def test_flat_diff_guard(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'")
        self.assertEqual((receipt["rounds"], receipt["stop_reason"]), (4, "no_progress"))

    def test_timeout_before_continuation(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'", timeout=1, expire=True)
        self.assertEqual((receipt["rounds"], receipt["stop_reason"]), (1, "timeout"))

    def test_continuation_timeout_keeps_patch(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'", behavior='timeout')
        self.assertEqual((receipt['rounds'], receipt['stop_reason']), (1, 'timeout'))

    def test_tool_time_limit_keeps_the_last_finished_round(self):
        # agy stops itself before the runner does, exits 0 and says SUCCESS.
        for text in ("'BRIDGE-STATUS: incomplete'", "'BRIDGE-STATUS: incomplete' if not conv_id else ''"):
            with self.subTest(text=text):
                receipt, _, _, _ = self.run_scenario(text, behavior='print_timeout')
                self.assertEqual((receipt['rounds'], receipt['stop_reason']), (2, 'timeout'))
                self.assertEqual(receipt['round_status'], ['incomplete', 'timeout'])
                self.assertEqual(receipt['gemini_session_id'], 'gem-sess-001')

    def test_time_limit_after_a_round_without_edits_is_still_a_timeout(self):
        for behavior, options in (("unedited_timeout", {}), ("unedited_print_timeout", {}),
                                  ("unedited_expired", {"timeout": 1, "expire": True}),
                                  ("unedited_expired", {"expire": "between_rounds"})):
            with self.subTest(behavior=behavior, **options):
                with self.assertRaisesRegex(gemini_task.TaskError, r'^command timed out after [0-9]+s$'):
                    self.run_scenario("'BRIDGE-STATUS: incomplete'", behavior=behavior, **options)

    def test_time_limit_between_rounds_keeps_the_finished_round(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'", expire="between_rounds")
        self.assertEqual((receipt["stop_reason"], receipt["rounds"], receipt["modified_paths"]),
                         ("timeout", 1, ["app.py"]))

    def test_time_limit_receipt_lists_the_files_of_the_kept_round(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'", behavior='reverted_print_timeout')
        self.assertEqual((receipt['stop_reason'], receipt['modified_paths']), ('timeout', ['app.py']))

    def test_ignored_files_are_named_without_the_harness_files_or_a_credential(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "made-up-key"}):
            for text, behavior in (("'BRIDGE-STATUS: complete'", None), ("'BRIDGE-STATUS: incomplete'", "timeout")):
                with self.subTest(behavior=behavior):
                    receipt, _, _, _ = self.run_scenario(text, behavior=behavior,
                                                         leftovers=("app.map", "made-up-key.map"))
                    self.assertEqual(receipt["ignored_artifact_paths"],
                                     ["app.map", "[redacted].map"] + (["late.map"] if behavior else []))

    def test_a_file_in_the_kept_patch_is_not_named_as_left_out(self):
        receipt, _, _, _ = self.run_scenario("'BRIDGE-STATUS: incomplete'", behavior="print_timeout",
                                             then_ignored="build.out")
        self.assertEqual((receipt["stop_reason"], receipt["modified_paths"]), ("timeout", ["app.py", "build.out"]))
        self.assertNotIn("ignored_artifact_paths", receipt)

    def test_a_credential_in_a_file_name_stays_out_of_every_failure(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "made-up-key"}):
            for leftover in ("made-up-key.map", ".gemini/made-up-key.map"):
                with self.subTest(leftover=leftover), mock.patch.object(
                        gemini_task.claude_task, "_atomic_json", wraps=gemini_task.claude_task._atomic_json) as kept:
                    try:
                        said = self.run_scenario("'BRIDGE-STATUS: complete'", behavior="unedited_complete",
                                                 leftovers=(leftover,))[0]
                    except gemini_task.TaskError as exc:
                        said = exc
                    self.assertIn(".map" if leftover[0] == "m" else ".gemini", str(said))
                    self.assertNotIn("made-up-key", str(said) + repr(kept.call_args_list))

    def test_an_ignore_rule_does_not_hide_a_protected_file(self):
        for text in ("'BRIDGE-STATUS: complete'", "'BRIDGE-STATUS: incomplete'"):
            with self.subTest(text=text), self.assertRaisesRegex(gemini_task.TaskError, "protected workspace path"):
                self.run_scenario(text, leftovers=(".gemini/settings.json",))

    def test_tool_time_limit_never_counts_as_a_finished_first_round(self):
        with self.assertRaisesRegex(gemini_task.TaskError, r'^command timed out after 60s$'):
            self.run_scenario("'BRIDGE-STATUS: complete'", behavior='first_print_timeout')

    def test_continuation_session_mismatch(self):
        with self.assertRaisesRegex(gemini_task.TaskError, 'different session id'):
            self.run_scenario("'BRIDGE-STATUS: incomplete'", behavior='mismatch')

    def test_release_check_each_round(self):
        receipt, _, releases, _ = self.run_scenario("'BRIDGE-STATUS: incomplete' if not conv_id else 'BRIDGE-STATUS: complete'")
        self.assertEqual(len(releases), receipt["rounds"])
        self.assertNotEqual(releases[0].args[0], releases[1].args[0])

    def test_send_gate_check_each_round(self):
        receipt, _, releases, guards = self.run_scenario("'BRIDGE-STATUS: incomplete' if not conv_id else 'BRIDGE-STATUS: complete'")
        self.assertEqual(len(guards), receipt["rounds"])
        self.assertEqual([call.args[0] for call in guards], [call.args[0] for call in releases])


if __name__ == "__main__":
    unittest.main()
