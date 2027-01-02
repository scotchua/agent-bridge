"""The delegation-first gate: receipts, judgment, hook wire, installation."""
from __future__ import annotations

import json
import ntpath
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


def setUpModule():
    global _gate_environment
    clean = {key: value for key, value in os.environ.items()
             if key not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}
    _gate_environment = mock.patch.dict(os.environ, clean, clear=True)
    _gate_environment.start()
    building_host.available()


def tearDownModule():
    _gate_environment.stop()

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.capacity_router import CapacityObservation, RoutingError, StageRouter  # noqa: E402
from agent_bridge.localq.spool import FakeBackend, LocalQueue, ResourceSnapshot  # noqa: E402
from agent_bridge.orchestration import gate  # noqa: E402
from agent_bridge.orchestration.server import Server  # noqa: E402
import building_host  # noqa: E402


class Sampler:
    def sample(self):
        return ResourceSnapshot(100.0, "normal", "normal", True, 120.0)


class Service:
    """The queue the server needs, without a worker process."""

    def __init__(self, root):
        self.queue = LocalQueue(root, sampler=Sampler(), backend=FakeBackend(), clock=lambda: 1000.0)

    def once(self):
        return self.queue.run_once("gate-test")


def owned_stage(**changes):
    record = {"item_id": "item-1", "stage": "implement", "state": "owned",
              "owner_id": "claude-session", "owner_route": "claude", "revision": 1,
              "lease_until": 1000.0 + 3600}
    record.update(changes)
    return record


class GateCase(unittest.TestCase):
    def setUp(self):
        clean = {key: value for key, value in os.environ.items()
                 if key not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}
        environment = mock.patch.dict(os.environ, clean, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        lookup = mock.patch.object(gate, "_process_parent", side_effect=OSError("test process table"))
        lookup.start()
        self.addCleanup(lookup.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.repo = self.base / "repo"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.other = self.base / "other"
        (self.other / ".git").mkdir(parents=True)
        self.clock = lambda: 1000.0

    def receipt(self, **changes):
        return gate.record_decision(str(self.state), caller="claude", stage_record=owned_stage(**changes),
                                    repo=str(self.repo), reason="small fix", ttl_seconds=3600,
                                    clock=self.clock)

    def judge(self, client, tool, tool_input, cwd=None, clock=None):
        return gate.judge(client, tool, tool_input, cwd or str(self.repo),
                          state_root=str(self.state), clock=clock or self.clock)


class RepositoryKeyTests(GateCase):
    def test_the_nearest_git_ancestor_keys_the_receipt(self):
        self.assertEqual(gate.repo_key(str(self.repo / "src" / "a.py")), os.path.realpath(self.repo))
        self.assertEqual(gate.repo_key(str(self.repo)), os.path.realpath(self.repo))
        self.assertIsNone(gate.repo_key(str(self.base / "loose")))
        self.assertEqual(gate.receipt_name(str(self.repo)), gate.receipt_name(str(self.repo / "src")[: -4]))

    def test_a_worktree_git_file_counts(self):
        worktree = self.base / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: /elsewhere", encoding="utf-8")
        self.assertEqual(gate.repo_key(str(worktree / "x")), os.path.realpath(worktree))


class ReceiptTests(GateCase):
    def test_a_receipt_records_the_owned_stage_and_the_route(self):
        receipt = self.receipt()
        self.assertEqual(receipt["repo"], os.path.realpath(self.repo))
        self.assertEqual(receipt["owner_route"], "claude")
        self.assertEqual(receipt["decision"], "self")
        self.assertEqual(receipt["valid_until"], 1000.0 + 3600)
        self.assertEqual(gate.read_receipt(str(self.state), str(self.repo)), receipt)
        self.assertIsNone(gate.read_receipt(str(self.state), str(self.other)))
        ledger = (self.state / "routing" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(ledger[0])["event"], "routing_decided")

    def test_the_receipt_never_outlives_the_lease(self):
        receipt = self.receipt(lease_until=1000.0 + 60)
        self.assertEqual(receipt["valid_until"], 1060.0)
        with self.assertRaisesRegex(RoutingError, "stage_lease_expired"):
            self.receipt(lease_until=999.0)

    def test_peer_and_local_routes_are_named_as_such(self):
        self.assertEqual(self.receipt(owner_route="codex")["decision"], "peer")
        self.assertEqual(self.receipt(owner_route="local")["decision"], "local")

    def test_bad_inputs_are_refused_before_anything_is_written(self):
        for kwargs, code in (
            ({"repo": "relative"}, "repo_invalid"),
            ({"repo": str(self.base)}, "repo_not_a_repository"),
            ({"reason": ""}, "reason_invalid"),
            ({"reason": "x" * 501}, "reason_invalid"),
            ({"ttl_seconds": 5}, "ttl_invalid"),
            ({"ttl_seconds": True}, "ttl_invalid"),
            ({"stage_record": owned_stage(state="pending")}, "execution_stage_binding_invalid"),
            ({"stage_record": owned_stage(owner_route="paid")}, "execution_stage_binding_invalid"),
            ({"caller": "human"}, "caller_invalid"),
        ):
            values = {"caller": "claude", "stage_record": owned_stage(), "repo": str(self.repo),
                      "reason": "r", "ttl_seconds": 600, "clock": self.clock}
            values.update(kwargs)
            with self.assertRaisesRegex(RoutingError, code, msg=str(kwargs)):
                gate.record_decision(str(self.state), **values)
        self.assertFalse((self.state / "routing").exists())

    def test_a_foreign_file_in_the_receipt_slot_is_not_a_receipt(self):
        path = Path(gate.receipt_path(str(self.state), str(self.repo)))
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"version": 1, "valid_until": 1e12, "owner_route": "claude",
                                    "repo": "/somewhere/else"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            gate.read_receipt(str(self.state), str(self.repo))


class ReceiptIntegrityTests(GateCase):
    def test_the_audit_line_is_written_before_the_receipt(self):
        with mock.patch.object(gate.store, "append_ledger", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.receipt()
        self.assertFalse(Path(gate.receipt_path(str(self.state), str(self.repo))).exists())
        self.assertIsNone(gate.read_receipt(str(self.state), str(self.repo)))

    def test_non_finite_times_are_refused_on_both_sides(self):
        with self.assertRaisesRegex(RoutingError, "execution_stage_binding_invalid"):
            self.receipt(lease_until=float("inf"))
        with self.assertRaisesRegex(RoutingError, "clock_invalid"):
            gate.record_decision(str(self.state), caller="claude", stage_record=owned_stage(),
                                 repo=str(self.repo), reason="r", ttl_seconds=600, clock=lambda: float("nan"))
        written = self.receipt()
        path = Path(gate.receipt_path(str(self.state), str(self.repo)))
        path.write_text(json.dumps({**written, "valid_until": float("inf")}), encoding="utf-8")
        with self.assertRaises(ValueError):
            gate.read_receipt(str(self.state), str(self.repo))
        decision = self.judge("claude", "Edit", {"file_path": str(self.repo / "a")})
        self.assertEqual((decision.allowed, decision.code), (False, "gate_state_unavailable"))


class ClassificationTests(GateCase):
    def test_claude_edit_tools_name_their_files(self):
        cwd = os.path.abspath(os.sep + "w")
        kind, paths = gate.classify("claude", "Edit", {"file_path": "src/a.py"}, cwd)
        self.assertEqual((kind, paths), ("edit", [os.path.join(cwd, "src/a.py")]))
        absolute = os.path.abspath(os.sep + "abs" + os.sep + "b.py")
        kind, paths = gate.classify("claude", "MultiEdit", {"edits": [{"file_path": absolute}]}, cwd)
        self.assertEqual(paths, [absolute])
        kind, paths = gate.classify("claude", "NotebookEdit", {"notebook_path": "n.ipynb"}, cwd)
        self.assertEqual(paths, [os.path.join(cwd, "n.ipynb")])
        kind, paths = gate.classify("claude", "Read", {"file_path": "x"}, cwd)
        self.assertEqual((kind, paths), ("other", []))

    def test_codex_apply_patch_names_every_file_in_the_patch(self):
        patch = ("*** Begin Patch\n*** Update File: src/a.py\n@@\n-x\n+y\n"
                 "*** Add File: docs/new.md\n+hello\n*** Delete File: old.txt\n"
                 "*** Update File: m.py\n*** Move to: moved.py\n*** End Patch\n")
        self.assertEqual(gate.patch_paths(patch), ["src/a.py", "docs/new.md", "old.txt", "m.py", "moved.py"])
        cwd = os.path.abspath(os.sep + "w")
        kind, paths = gate.classify("codex", "apply_patch", {"input": patch}, cwd)
        self.assertEqual(kind, "edit")
        self.assertEqual(paths, [os.path.join(cwd, name) for name in
                                 ("src/a.py", "docs/new.md", "old.txt", "m.py", "moved.py")])
        kind, paths = gate.classify("codex", "apply_patch", {"unknown": 1}, cwd)
        self.assertEqual((kind, paths), ("edit", [cwd]))

    def test_shell_commands_are_sorted_by_a_stated_heuristic(self):
        writes = ["echo hi > out.txt", "cat a >> b", "sed -i 's/a/b/' f", "rm -rf build",
                  "git commit -m x", "git apply p.diff", "git push", "python3 - <<'EOF'\nprint(1)\nEOF",
                  "npm install left-pad", "mkdir -p x && touch y", "tee f", "black .", "python -c 'open(\"f\",\"w\")'",
                  ["bash", "-lc", "mv a b"], "ruff format src", "ruff check --fix src", "isort .",
                  "git tag v1.2.0", "git tag -a v1 -m x", "git tag -d v1", "prettier --write ."]
        reads = ["git status", "git diff", "ls -la", "cat file", "grep -rn foo src", "python3 -m pytest -q",
                 "echo 2>&1 | head", "git log --oneline -3", "pytest tests/test_x.py",
                 "ruff check src", "black --check .", "black --diff src/a.py", "isort --check-only .",
                 "git tag", "git tag --list 'v*'", "git tag -l", "git tag -n3", "git tag --contains abc",
                 "prettier --check ."]
        expected = [
            {"/w/out.txt"}, {"/w/b"}, {"/w", "/w/s/a/b/", "/w/f"},
            {"/w", "/w/build"}, {"/w"}, {"/w"}, {"/w"},
            {"/w", "/w/python3", "/w/EOF", "/w/print(1)"},
            {"/w", "/w/install", "/w/left-pad"}, {"/w", "/w/x", "/w/y"},
            {"/w", "/w/f"}, {"/w", "/w/."}, {"/w", '/w/open("f","w")'},
            {"/w", "/w/a", "/w/b"}, {"/w", "/w/format", "/w/src"},
            {"/w", "/w/check", "/w/src"}, {"/w", "/w/."},
            {"/w"}, {"/w"}, {"/w"}, {"/w", "/w/."},
        ]
        for command, targets in zip(writes, expected, strict=True):
            kind, paths = gate.classify("claude", "Bash", {"command": command}, "/w")
            self.assertEqual((kind, set(paths)), ("shell", targets), command)
        for command in reads:
            self.assertEqual(gate.classify("claude", "Bash", {"command": command}, "/w"),
                             ("shell_read", []), command)
        kind, paths = gate.classify("codex", "local_shell", {"command": ["git", "commit", "-m", "x"]}, "/w")
        self.assertEqual((kind, paths[0]), ("shell", "/w"))
        # Codex names its shell tool Bash in hook input, and its patch text may travel in "command".
        kind, paths = gate.classify("codex", "Bash", {"command": "git commit -m x"}, "/w")
        self.assertEqual((kind, paths[0]), ("shell", "/w"))
        self.assertIn("Bash", gate.MATCHERS["codex"])
        kind, paths = gate.classify("codex", "apply_patch",
                                    {"command": "*** Begin Patch\n*** Update File: a.py\n*** End Patch"}, "/w")
        self.assertEqual((kind, paths), ("edit", [os.path.join("/w", "a.py")]))
        for command in ("tar -xzf a.tgz", "tar xf a.tar", "tar -C out -xf a.tar", "tar -czf a.tgz src",
                        "unzip a.zip", "find . -name '*.pyc' -delete", "find src -exec rm {} \\;"):
            self.assertEqual(gate.classify("claude", "Bash", {"command": command}, "/w")[0], "shell", command)
        for command in ("tar -tzf a.tgz", "tar --list -f a.tar", "find . -name '*.py'"):
            self.assertEqual(gate.classify("claude", "Bash", {"command": command}, "/w")[0], "shell_read", command)

    def test_gemini_tools_are_gated_with_the_same_shell_write_rule(self):
        self.assertIn("gemini", gate.CLIENTS)
        self.assertIn("run_shell_command", gate.SHELL_TOOLS["gemini"])
        self.assertIn("write_file", gate.EDIT_TOOLS["gemini"])
        self.assertIn("replace", gate.EDIT_TOOLS["gemini"])
        kind, paths = gate.classify("gemini", "run_shell_command", {"command": "touch made"},
                                    str(self.repo))
        # Paths are compared normalized: on Windows the gate joins a relative
        # target with "/" (repo/made), which names the same file.
        norm = lambda items: [os.path.normpath(p) for p in items]  # noqa: E731
        self.assertEqual((kind, norm(paths)), ("shell", norm([str(self.repo), str(self.repo / "made")])))
        decision = self.judge("gemini", "run_shell_command", {"command": "touch made"})
        self.assertEqual(decision.code, "no_routing_receipt")
        kind, paths = gate.classify("gemini", "write_file", {"Path": "src/a.py"}, str(self.repo))
        self.assertEqual((kind, norm(paths)), ("edit", norm([str(self.repo / "src" / "a.py")])))
        payload_decision = gate.run_hook(
            "gemini", str(self.state),
            {"toolCall": {"name": "run_shell_command", "args": {"command": "touch made"}},
             "cwd": str(self.repo)}, clock=self.clock)
        self.assertEqual(payload_decision.code, "no_routing_receipt")
        self.assertEqual(gate.client_hook_output("gemini", payload_decision)["decision"], "deny")

    def test_gemini_call_with_missing_or_ambiguous_parameters_is_refused(self):
        # GATE-D2: an input the gate cannot judge is never read as harmless.
        for call in ({"name": "run_shell_command"},
                     {"name": "write_file"},
                     {"name": "run_shell_command", "args": {"command": "ls"},
                      "parameters": {"command": "touch made"}}):
            with self.subTest(call=call):
                decision = gate.run_hook("gemini", str(self.state),
                                         {"toolCall": call, "cwd": str(self.repo)}, clock=self.clock)
                self.assertEqual((decision.allowed, decision.code), (False, "hook_input_invalid"))

    def test_cd_with_shell_separators_keeps_possible_write_targets(self):
        cases = {
            "cd /x; rm -rf src": {"/w"},
            "cd /x || rm -rf src": {"/w", "/w/src"},
            "cd /x | rm -rf src": {"/w", "/w/src"},
            "cd /x & rm -rf src": {"/w", "/w/src"},
            "cd /x; echo y > f": {"/w/f"},
            "cd /x | echo y > f": {"/w/f"},
            "cd /x\n echo y > f": {"/w/f"},
            "cd /x && git push; git commit -m y": {"/w"},
            "echo y | cd /x && git push": {"/w"},
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                kind, paths = gate.classify("claude", "Bash", {"command": command}, "/w")
                self.assertEqual(kind, "shell")
                self.assertTrue(expected <= set(paths), paths)
        kind, paths = gate.classify("claude", "Bash",
                                    {"command": "cd /x && rm -rf src"}, "/w")
        self.assertEqual(kind, "shell")
        self.assertTrue({"/x", "/x/src"} <= set(paths))
        self.assertNotIn("/w", paths)
        self.assertEqual(gate.classify("claude", "Bash",
                                      {"command": "cd /x && cd y && git push"}, "/w"),
                         ("shell", ["/x/y"]))

    def test_shell_write_targets_follow_the_invocation(self):
        cases = {
            "git -C /scratch push origin main": ["/scratch"],
            "git -C /a -C b commit -m x": ["/a/b"],
            # Multi-letter roots: on Windows a one-letter root such as /s/ is
            # the MSYS spelling of drive S: and is resolved as one.
            "git --git-dir=/sroot/.git --work-tree=/sroot commit -m x":
                ["/sroot/.git", "/sroot"],
            "cd /scratch && git push": ["/scratch"],
            "git commit -m x": ["/w"],
            "git push": ["/w"],
            "echo x > /other/file": ["/other/file"],
            "echo x > rel.txt": ["/w/rel.txt"],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(gate.classify("claude", "Bash", {"command": command}, "/w"),
                                 ("shell", expected))
        self.assertIn("/w", gate.classify("claude", "Bash",
                                        {"command": "echo x > $TARGET"}, "/w")[1])
        # The existing write heuristic does not classify these spellings as
        # writes; exercise their resolution without changing classification.
        with mock.patch.object(gate, "_simple_shell_writes", return_value=True):
            self.assertEqual(gate._shell_write_targets("git --work-tree /sroot commit", "/w"),
                             [("/w", False), ("/sroot", False)])
            self.assertEqual(gate._shell_write_targets("git --git-dir /sroot/.git commit", "/w"),
                             [("/w", False), ("/sroot/.git", False)])
        self.assertEqual(gate.classify("claude", "Bash",
                                      {"command": "git --work-tree=/sroot commit"}, "/w"),
                         ("shell", ["/w", "/sroot"]))


class CeilingOverrideGateTests(GateCase):
    def test_operator_override_is_refused_for_every_client_and_wrapper(self):
        forms = (
            "ceiling-override status",
            "sudo ceiling-override status",
            "sudo -u root ceiling-override status",
            "env MODE=1 ceiling-override status",
            "env -S 'ceiling-override status'",
            "sh -c 'ceiling-override status'",
            "tool=ceiling-override; $tool status",
            '"/Library/Application Support/agent-bridge/bin/ceiling-override" status',
            # Any wrapper starts it, and a glob can name it (GATE-D1).
            "sudo nohup ceiling-override set codex",
            "nice -n 5 ceiling-override set codex",
            "timeout 5 ceiling-override status",
            "time sudo ceiling-override status",
            "cd /x && ./ceiling-override status",
            "sudo /Library/App*/agent-bridge/bin/ceiling-ov* set codex",
            # Text fed to an interpreter, or hidden in substitution (GATE-D3).
            "echo ceiling-override set codex | sh",
            "printf 'sudo ceiling-override set codex' | bash",
            "echo ceiling-override | xargs sudo",
            "$(echo ceiling-override) set codex",
            "x=`echo ceiling-override`; sudo $x set codex",
            # Gemini review of GATE-D3: newline, process substitution,
            # unlisted wrappers, interpreters, subshells, reader options, case.
            "echo running\nsudo ceiling-override set codex",
            "cat <(sudo ceiling-override set codex)",
            "time bash -c 'sudo ceiling-override set codex'",
            "PYTHONPATH=. python3 -c \"import subprocess; subprocess.run(['sudo', 'ceiling-override'])\"",
            "(sudo ceiling-override set codex)",
            "rg --pre ceiling-override . /dev/null",
            "sudo CEILING-OVERRIDE set codex",
            "sudo ceiling\\-override set codex",
            "sudo ceil''ing-override set codex",
            "sudo 'ceiling-override set codex",
            # The docs exception is per mention, not per command.
            "cat docs/ceiling-override.md && sudo ceiling-override set codex",
        )
        for client in gate.CLIENTS:
            tool = next(iter(gate.SHELL_TOOLS[client]))
            for command in forms:
                with self.subTest(client=client, command=command):
                    decision = self.judge(client, tool, {"command": command})
                    self.assertEqual((decision.allowed, decision.code),
                                     (False, "operator_only_ceiling_override"))
                    self.assertEqual(decision.reason,
                                     "delegation-first gate: only Scott runs the ceiling override")

    def test_an_agent_cannot_run_the_approve_commands(self):
        for command in ("agent-bridge-admin approve-project /x",
                        "bin/agent-bridge-admin --config /c.json approve-limit codex",
                        "script -q /dev/null agent-bridge-admin approve-limit codex",
                        "echo own | '/a b/agent-bridge-admin' approve-project /x",
                        "agent-bridge-admin 'approve-review' 0123",
                        "grep x y; agent-bridge-admin approve-limit codex",
                        "rg x $(agent-bridge-admin approve-limit codex)",
                        "rg --pre 'agent-bridge-admin approve-limit codex' x"):
            for client in gate.CLIENTS:
                with self.subTest(client=client, command=command):
                    decision = self.judge(client, next(iter(gate.SHELL_TOOLS[client])), {"command": command})
                    self.assertEqual((decision.allowed, decision.code), (False, "operator_only_approval"))
                    # The default mode checks no other command.
                    decision = gate.judge_protected_files(
                        client, next(iter(gate.SHELL_TOOLS[client])), {"command": command}, "/", ())
                    self.assertEqual((decision.allowed, decision.code), (False, "operator_only_approval"))
        for command in ("agent-bridge-admin approvals", 'rg -F "agent-bridge-admin approve-project" docs'):
            self.assertTrue(self.judge("claude", "Bash", {"command": command}).allowed, command)
            self.assertTrue(gate.judge_protected_files("claude", "Bash", {"command": command}, "/", ()).allowed)

    def test_reading_the_ceiling_override_documentation_stays_allowed(self):
        for client in gate.CLIENTS:
            tool = next(iter(gate.SHELL_TOOLS[client]))
            for command in ("cat docs/ceiling-override.md",
                            "grep -n override docs/ceiling-override.md",
                            "sed -n 1,40p docs/ceiling-override.md",
                            "python3 -m unittest tests.test_ceiling_override"):
                with self.subTest(client=client, command=command):
                    decision = self.judge(client, tool, {"command": command})
                    self.assertTrue(decision.allowed)


class ShellWordTests(unittest.TestCase):
    def test_a_quote_opening_mid_word_protects_its_spaces(self):
        self.assertEqual(gate._shell_words("git --git-dir='/a b/.git' commit -m x"),
                         ["git", "--git-dir=/a b/.git", "commit", "-m", "x"])
        self.assertEqual(gate._shell_words('cp "x y" \'z w\''), ["cp", "x y", "z w"])

    def test_windows_keeps_backslashes_as_separators(self):
        with mock.patch.object(gate.os, "name", "nt"):
            self.assertEqual(gate._shell_words(r"echo {} > C:\Users\me\a.json"),
                             ["echo", "{}", ">", r"C:\Users\me\a.json"])
            self.assertEqual(gate._shell_words(r"git --git-dir='C:\p q\.git' commit"),
                             ["git", r"--git-dir=C:\p q\.git", "commit"])

    def test_an_unbalanced_quote_falls_back_to_whitespace(self):
        self.assertEqual(gate._shell_words("echo 'oops"), ["echo", "'oops"])


class JudgmentTests(GateCase):
    def test_retired_script_names_use_ordinary_shell_rules(self):
        command = "python3 {} > result.txt"
        ordinary = self.judge("claude", "Bash", {"command": command.format("script.py")})
        for name in ("release_install.py", "close_publish.py"):
            with self.subTest(name=name):
                self.assertEqual(self.judge("claude", "Bash", {"command": command.format(name)}),
                                 ordinary)

    def test_no_receipt_is_a_deny_that_says_how_to_proceed(self):
        decision = self.judge("claude", "Edit", {"file_path": str(self.repo / "src" / "a.py")})
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, "no_routing_receipt")
        self.assertIn("stage_register", decision.reason)
        self.assertIn("routing_decide", decision.reason)
        self.assertEqual(decision.repos, (os.path.realpath(self.repo),))

    def test_a_valid_receipt_for_this_route_allows(self):
        self.receipt()
        decision = self.judge("claude", "Write", {"file_path": str(self.repo / "src" / "new.py")})
        self.assertTrue(decision.allowed, decision)
        self.assertEqual(decision.code, "routing_receipt_valid")
        shell = self.judge("claude", "Bash", {"command": "git commit -m x"})
        self.assertTrue(shell.allowed)

    def test_the_other_route_is_denied_and_told_to_dispatch(self):
        self.receipt(owner_route="codex")
        decision = self.judge("claude", "Edit", {"file_path": str(self.repo / "a")})
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertIn("execution_dispatch", decision.reason)
        peer = self.judge("codex", "apply_patch", {"input": "*** Begin Patch\n*** Update File: a\n*** End Patch"})
        self.assertTrue(peer.allowed, peer)

    def test_an_expired_receipt_denies(self):
        self.receipt(lease_until=1000.0 + 100)
        decision = self.judge("claude", "Edit", {"file_path": str(self.repo / "a")}, clock=lambda: 1101.0)
        self.assertEqual(decision.code, "routing_receipt_expired")
        self.assertIn("stage_renew", decision.reason)

    def test_a_shell_write_aimed_at_another_repository_needs_that_receipt(self):
        self.receipt()          # only self.repo is receipted
        for command in (f"git -C {self.other} commit -m x", f"cd {self.other} && git commit -m x",
                        f"cp a.txt {self.other / 'b.txt'}", f"echo x > {self.other / 'c'}"):
            decision = self.judge("claude", "Bash", {"command": command})
            self.assertEqual(decision.code, "no_routing_receipt", (command, decision))
            self.assertIn(os.path.realpath(self.other), decision.repos)
        inside = self.judge("claude", "Bash", {"command": f"git -C {self.repo} commit -m x"})
        self.assertEqual(inside.code, "routing_receipt_valid")
        # A quoted path with spaces is one path, not a nested command to be split.
        spaced = self.base / "private repo"
        (spaced / ".git").mkdir(parents=True)
        for command in (f"git -C '{spaced}' commit -m x", f'cp a.txt "{spaced}/b.txt"',
                        ["git", "-C", str(spaced), "commit", "-m", "x"]):
            decision = self.judge("claude", "Bash", {"command": command})
            self.assertEqual(decision.code, "no_routing_receipt", (command, decision))
            self.assertIn(os.path.realpath(spaced), decision.repos)
        # A relative operand resolves against the working directory.
        relative = self.judge("claude", "Bash", {"command": "git -C other commit -m x"}, cwd=str(self.base))
        self.assertEqual(relative.code, "no_routing_receipt")
        self.assertIn(os.path.realpath(self.other), relative.repos)
        # The value of an inline option names its repository too.
        for command in (f"git --git-dir={self.other}/.git --work-tree={self.other} commit -m x",
                        f"git --git-dir='{spaced}/.git' commit -m x"):
            decision = self.judge("claude", "Bash", {"command": command})
            self.assertEqual(decision.code, "no_routing_receipt", (command, decision))
            self.assertTrue(decision.repos and set(decision.repos) & {os.path.realpath(self.other), os.path.realpath(spaced)},
                            (command, decision.repos))
        codex = gate.judge("codex", "Bash", {"command": f"git -C {self.other} push"}, str(self.repo),
                           state_root=str(self.state), clock=self.clock)
        self.assertEqual(codex.code, "no_routing_receipt")

    def test_every_repository_touched_needs_its_own_receipt(self):
        self.receipt()
        decision = self.judge("claude", "MultiEdit", {"edits": [
            {"file_path": str(self.repo / "a")}, {"file_path": str(self.other / "b")}]})
        self.assertEqual(decision.code, "no_routing_receipt")
        self.assertIn(os.path.realpath(self.other), decision.reason)

    def test_redirecting_a_read_still_requires_write_ownership(self):
        command = {"command": "cat large.log > out.log"}
        self.assertEqual(self.judge("codex", "Bash", command).code, "no_routing_receipt")
        self.receipt(owner_route="codex")
        self.assertEqual(self.judge("codex", "Bash", command).code, "routing_receipt_valid")

    def test_large_file_reads_are_allowed(self):
        target = self.repo / "large.log"
        target.write_text("large log\n" * 10_000, encoding="utf-8")
        for client, tool, args, code in (
            ("claude", "Read", {"file_path": str(target)}, "not_gated"),
            ("codex", "Bash", {"command": "cat large.log"}, "shell_read_only_heuristic"),
        ):
            with self.subTest(client=client):
                decision = gate.judge(client, tool, args, str(self.repo), state_root=str(self.state))
                self.assertTrue(decision.allowed)
                self.assertFalse(decision.logged)
                self.assertEqual(decision.code, code)

    def test_outside_any_repository_and_reads_are_not_gated(self):
        loose = self.base / "notes.txt"
        decision = self.judge("claude", "Write", {"file_path": str(loose)})
        self.assertEqual((decision.allowed, decision.code), (True, "outside_repository"))
        read = self.judge("claude", "Read", {"file_path": str(self.repo / "a")})
        self.assertEqual((read.allowed, read.logged), (True, False))
        status = self.judge("claude", "Bash", {"command": "git status"})
        self.assertEqual((status.allowed, status.code), (True, "shell_read_only_heuristic"))

    def test_the_gates_own_state_and_hook_files_are_protected_from_covered_tools(self):
        self.receipt()
        home = self.base / "home"
        database = str(self.base / "elsewhere" / "capacity.sqlite3")    # outside the state root
        protected = gate.protected_paths(str(self.state), str(self.base / "cfg.json"), str(home), database)
        forged = gate.receipt_path(str(self.state), str(self.repo))
        settings = os.path.join(str(home), ".claude", "settings.json")
        hooks = os.path.join(str(home), ".codex", "hooks.json")
        record = os.path.join(str(home), ".agent-bridge", "launcher-python")
        for root in (str(self.state), str(self.base / "cfg.json"), settings, hooks, record, database, database + "-wal"):
            self.assertIn(os.path.realpath(root), protected)
        cases = [("claude", "Write", {"file_path": forged}),
                 ("claude", "Edit", {"file_path": settings}),
                 ("claude", "Write", {"file_path": record}),
                 ("claude", "Bash", {"command": f"echo '{{}}' > {forged}"}),
                 ("claude", "Bash", {"command": f"cp {self.base / 'mine.sqlite3'} {database}"}),
                 ("claude", "Write", {"file_path": database + "-wal"}),
                 # The directory above the database, moved or replaced wholesale.
                 ("claude", "Bash", {"command": f"mv {self.base / 'elsewhere'} {self.base / 'gone'}"}),
                 ("claude", "Bash", {"command": f"rm -rf {self.base / 'elsewhere'}"}),
                 ("claude", "Bash", {"command": f"cd {self.base} && rm -rf elsewhere"}),
                 ("claude", "Bash", {"command": f"tar --directory={self.base / 'elsewhere'} -xf a.tar"}),
                 ("claude", "Bash", {"command": f"rsync -a --delete mine/ --link-dest={self.base}/elsewhere/ {self.base}/x/"}),
                 ("claude", "Bash", {"command": f"cp -r {self.base / 'mine'} {self.base}/"}),
                 ("codex", "local_shell", {"command": ["rsync", "-a", "--delete", "mine/", str(self.base) + "/"]}),
                 ("codex", "apply_patch", {"input": f"*** Begin Patch\n*** Add File: {hooks}\n+x\n*** End Patch"}),
                 ("codex", "local_shell", {"command": ["sh", "-c", f"rm -f {hooks}"]})]
        for client, tool, tool_input in cases:
            decision = gate.judge(client, tool, tool_input, str(self.repo), state_root=str(self.state),
                                  clock=self.clock, protected=protected)
            self.assertEqual(decision.code, "gate_state_protected", (tool, decision))
            self.assertFalse(decision.allowed)
        # Reading the state is fine, and the repository itself is still judged by receipt.
        reading = gate.judge("claude", "Bash", {"command": f"cat {forged}"}, str(self.repo),
                             state_root=str(self.state), clock=self.clock, protected=protected)
        self.assertTrue(reading.allowed)
        # The git invocation targets the ancestor outside either repository.
        commit = gate.judge("claude", "Bash", {"command": f"git -C {self.base} commit -m x"}, str(self.repo),
                            state_root=str(self.state), clock=self.clock, protected=protected)
        self.assertEqual(commit.code, "outside_repository")
        normal = gate.judge("claude", "Edit", {"file_path": str(self.repo / "a")}, str(self.repo),
                            state_root=str(self.state), clock=self.clock, protected=protected)
        self.assertEqual(normal.code, "routing_receipt_valid")

    def test_unreadable_gate_state_fails_closed(self):
        path = Path(gate.receipt_path(str(self.state), str(self.repo)))
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        decision = self.judge("claude", "Edit", {"file_path": str(self.repo / "a")})
        self.assertEqual(decision.code, "gate_state_unavailable")
        self.assertFalse(decision.allowed)

    def test_the_wire_shape_is_the_hosts_deny(self):
        deny = gate.hook_output(gate.Decision("deny", "x", "why"))
        self.assertEqual(deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(deny["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(deny["hookSpecificOutput"]["permissionDecisionReason"], "why [x]")
        self.assertEqual(gate.hook_output(gate.Decision("allow", "x", "y")), {})


class StageBindingTests(GateCase):
    """The receipt points at live ownership; the router is asked on every allow."""

    def setUp(self):
        super().setUp()
        self.db = str(self.base / "capacity.sqlite3")
        self.router = StageRouter(self.db, clock=self.clock)
        self.router.observe_capacity(CapacityObservation(
            route="claude", observed_at=1000.0, fresh_until=5000.0, available=True,
            source="test"), trusted=True)
        self.router.register("item-1", "implement", allowed_routes=["claude"])
        self.owned = self.router.assign("item-1", "implement", owner_id="claude-session",
                                        lease_seconds=600, expected_revision=0)
        self.written = gate.record_decision(str(self.state), caller="claude", stage_record=self.owned,
                                            repo=str(self.repo), reason="r", ttl_seconds=600, clock=self.clock)

    def live(self, db=None, clock=None):
        return gate.judge("claude", "Edit", {"file_path": str(self.repo / "a")}, str(self.repo),
                          state_root=str(self.state), clock=clock or self.clock, capacity_db=db or self.db)

    def test_live_ownership_allows_and_survives_a_renewal(self):
        self.assertEqual(self.live().code, "routing_receipt_valid")
        self.router.renew("item-1", "implement", owner_id="claude-session", lease_seconds=600,
                          expected_revision=self.owned["revision"])
        self.assertEqual(self.live().code, "routing_receipt_valid")

    def test_a_completed_stage_no_longer_allows(self):
        self.router.complete("item-1", "implement", owner_id="claude-session",
                             expected_revision=self.owned["revision"])
        decision = self.live()
        self.assertEqual((decision.allowed, decision.code), (False, "stage_not_owned"))
        self.assertIn("routing_decide", decision.reason)

    def test_a_forged_receipt_for_a_stage_the_router_never_assigned_denies(self):
        gate.record_decision(str(self.state), caller="claude", stage_record=owned_stage(item_id="ghost"),
                             repo=str(self.other), reason="forged", ttl_seconds=600, clock=self.clock)
        decision = gate.judge("claude", "Write", {"file_path": str(self.other / "a")}, str(self.other),
                              state_root=str(self.state), clock=self.clock, capacity_db=self.db)
        self.assertEqual((decision.allowed, decision.code), (False, "stage_not_found"))

    def test_another_owner_on_the_row_denies(self):
        self.assertEqual(gate.stage_binding(self.db, {**self.written, "owner_id": "someone"}, 1000.0),
                         "stage_reassigned")
        self.assertEqual(gate.stage_binding(self.db, {**self.written, "owner_route": "codex"}, 1000.0),
                         "stage_reassigned")
        self.assertEqual(gate.stage_binding(self.db, self.written, 1000.0 + 601),
                         gate._STAGE_OWNER_EXPIRED)
        self.assertIsNone(gate.stage_binding(self.db, self.written, 1000.0))

    def test_an_unreadable_router_database_denies(self):
        absent = self.live(db=str(self.base / "absent.sqlite3"))
        self.assertEqual((absent.allowed, absent.code), (False, "stage_db_unavailable"))
        garbage = self.base / "garbage.sqlite3"
        garbage.write_bytes(b"not a database at all, not even close, just bytes\n" * 40)
        broken = self.live(db=str(garbage))
        self.assertEqual((broken.allowed, broken.code), (False, "stage_db_unavailable"))
        self.assertTrue(garbage.exists())     # opened read-only; nothing was created or changed


class HookProcessTests(GateCase):
    """The launcher end to end: stdin in, one JSON line out, exit 0 always."""

    def run_hook(self, client, payload, *args):
        config = self.write_config()
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate",
             "--client", client, "--config", str(config), *args],
            input=json.dumps(payload).encode("utf-8"), capture_output=True, timeout=60,
            env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        return completed

    def write_config(self):
        config = self.base / "orchestration.json"
        config.write_text(json.dumps({"state_root": str(self.state),
                                      "gate_mode": "routing", "capacity_db": str(self.state / "capacity.sqlite3")}), encoding="utf-8")
        return config

    def owned_now(self):
        """A stage the router really owns on the claude route, plus its receipt."""
        router = StageRouter(str(self.state / "capacity.sqlite3"))
        router.observe_capacity(CapacityObservation(route="claude", observed_at=time.time(),
                                                    fresh_until=time.time() + 3600, available=True,
                                                    source="test"), trusted=True)
        router.register("item-1", "implement", allowed_routes=["claude"])
        owned = router.assign("item-1", "implement", owner_id="claude-session", lease_seconds=600,
                              expected_revision=0)
        gate.record_decision(str(self.state), caller="claude", stage_record=owned,
                             repo=str(self.repo), reason="live", ttl_seconds=600, clock=time.time)
        return router, owned

    def test_a_denied_edit_is_reported_on_stdout_and_logged(self):
        # --no-automatic-routing is the pre-automatic posture: no receipt is a
        # deny, full stop. With automatic routing on (the default) this same
        # call creates a decision first, which the AutomaticGate tests cover.
        completed = self.run_hook("claude", {"hook_event_name": "PreToolUse", "tool_name": "Edit",
                                             "tool_input": {"file_path": str(self.repo / "a.py")},
                                             "cwd": str(self.repo)}, "--no-automatic-routing")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        out = json.loads(completed.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        events = (self.state / "routing" / "gate-events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(events[-1])["code"], "no_routing_receipt")

    def test_an_allowed_edit_prints_an_empty_object(self):
        self.owned_now()
        completed = self.run_hook("claude", {"tool_name": "Edit",
                                             "tool_input": {"file_path": str(self.repo / "a.py")},
                                             "cwd": str(self.repo)})
        self.assertEqual(completed.stdout.strip(), b"{}", completed.stderr)

    def test_a_receipt_without_a_live_stage_is_refused_by_the_process(self):
        # The receipt alone, written the way the tool writes it, but the stage router
        # was never told: the file is a pointer to ownership the router does not hold.
        gate.record_decision(str(self.state), caller="claude", stage_record=owned_stage(lease_until=time.time() + 600),
                             repo=str(self.repo), reason="forged", ttl_seconds=600, clock=time.time)
        completed = self.run_hook("claude", {"tool_name": "Edit",
                                             "tool_input": {"file_path": str(self.repo / "a.py")},
                                             "cwd": str(self.repo)})
        out = json.loads(completed.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[stage_db_unavailable]", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_the_installed_launcher_runs_the_same_judgment(self):
        if os.name == "nt":
            self.skipTest("the sh launcher is for POSIX hosts; the .cmd launcher is not exercised here")
        self.owned_now()
        config = self.write_config()
        command = gate.hook_command(str(ROOT), "claude", str(config)) + " --no-automatic-routing"
        # The launcher's supported explicit setting names the interpreter
        # running this test, so the fixture never depends on what PATH or a
        # recorded launcher choice offers inside an isolated verifier.
        env = {**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "AGENT_BRIDGE_PYTHON": sys.executable}
        denied = subprocess.run(command, shell=True, input=json.dumps({
            "tool_name": "Write", "tool_input": {"file_path": str(self.other / "b.py")},
            "cwd": str(self.other)}).encode(), capture_output=True, timeout=60, env=env)
        self.assertEqual(denied.returncode, 0, denied.stderr)
        out = json.loads(denied.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[no_routing_receipt]", out["hookSpecificOutput"]["permissionDecisionReason"])
        allowed = subprocess.run(command, shell=True, input=json.dumps({
            "tool_name": "Write", "tool_input": {"file_path": str(self.repo / "b.py")},
            "cwd": str(self.repo)}).encode(), capture_output=True, timeout=60, env=env)
        self.assertEqual(allowed.stdout.strip(), b"{}", allowed.stderr)

    def test_garbage_input_denies_rather_than_crashing(self):
        config = self.write_config()
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "codex",
             "--config", str(config)], input=b"not json", capture_output=True, timeout=60,
            env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(completed.returncode, 0)
        out = json.loads(completed.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("[gate_error]", reason)
        self.assertIn("(JSONDecodeError)", reason)     # the class, never the traceback
        self.assertNotIn("Traceback", completed.stdout.decode())

    def test_unusable_arguments_still_produce_a_deny(self):
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "nobody",
             "--state-root", str(self.state)],
            input=b"{}", capture_output=True, timeout=60, env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(completed.returncode, 0)
        out = json.loads(completed.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("[gate_error]", out["hookSpecificOutput"]["permissionDecisionReason"])
        usage = subprocess.run([sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "install"],
                               capture_output=True, timeout=60, env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(usage.returncode, 2)         # a person at the terminal still sees usage

    def test_input_without_a_tool_name_is_a_logged_deny(self):
        completed = self.run_hook("claude", {"cwd": str(self.repo)})
        out = json.loads(completed.stdout)
        self.assertIn("[hook_input_invalid]", out["hookSpecificOutput"]["permissionDecisionReason"])
        events = (self.state / "routing" / "gate-events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(events[-1])["code"], "hook_input_invalid")

    def test_an_internal_failure_is_logged_when_the_state_root_is_known(self):
        config = self.write_config()
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "codex",
             "--config", str(config)], input=b"[1, 2]", capture_output=True, timeout=60,
            env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertIn("[gate_error]", json.loads(completed.stdout)["hookSpecificOutput"]["permissionDecisionReason"])
        events = (self.state / "routing" / "gate-events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(events[-1])["code"], "gate_error")

    def test_a_config_without_a_capacity_db_denies(self):
        config = self.base / "orchestration.json"
        config.write_text(json.dumps({"state_root": str(self.state), "gate_mode": "routing"}), encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "claude",
             "--config", str(config)],
            input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(self.repo / "a")}}).encode(),
            capture_output=True, timeout=60, env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_missing_config_does_not_stop_ordinary_work(self):
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "claude",
             "--config", str(self.base / "absent.json")],
            input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(self.repo / "a")}}).encode(),
            capture_output=True, timeout=60, env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(json.loads(completed.stdout), {})


class RoutingDecideToolTests(GateCase):
    def setUp(self):
        super().setUp()
        self.service = Service(str(self.base / "queue"))
        self.router = StageRouter(str(self.base / "capacity.sqlite3"), clock=self.clock)
        for route in ("claude", "codex"):
            self.router.observe_capacity(CapacityObservation(
                route=route, observed_at=1000.0, fresh_until=5000.0, available=True,
                source="test"), trusted=True)

    def call(self, server, name, arguments):
        reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
        return reply["result"]["structuredContent"]

    def test_a_receipt_requires_the_same_binding_as_dispatch(self):
        server = Server("claude", self.service, self.router, interval=0.01, state_root=str(self.state))
        self.router.register("item-1", "implement", allowed_routes=["claude", "codex"])
        refused = self.call(server, "routing_decide", {
            "item_id": "item-1", "stage": "implement", "owner_id": "me", "stage_revision": 0,
            "repo": str(self.repo), "reason": "before claiming"})
        self.assertEqual(refused, {"ok": False, "error": "execution_stage_binding_invalid"})
        owned = self.router.assign("item-1", "implement", owner_id="me", lease_seconds=600, expected_revision=0)
        wrong_owner = self.call(server, "routing_decide", {
            "item_id": "item-1", "stage": "implement", "owner_id": "someone", "stage_revision": owned["revision"],
            "repo": str(self.repo), "reason": "r"})
        self.assertEqual(wrong_owner["error"], "execution_stage_binding_invalid")
        result = self.call(server, "routing_decide", {
            "item_id": "item-1", "stage": "implement", "owner_id": "me", "stage_revision": owned["revision"],
            "repo": str(self.repo), "reason": "small fix"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["receipt"]["owner_route"], owned["owner_route"])
        self.assertEqual(result["receipt"]["caller"], "claude")
        self.assertLessEqual(result["receipt"]["valid_until"], owned["lease_until"])
        edit_tool = {"claude": ("Edit", {"file_path": str(self.repo / "a")}),
                     "codex": ("apply_patch", {"input": "*** Begin Patch\n*** Update File: a\n*** End Patch"})}
        tool, tool_input = edit_tool[owned["owner_route"]]
        decision = gate.judge(owned["owner_route"], tool, tool_input, str(self.repo),
                              state_root=str(self.state), clock=self.clock,
                              capacity_db=str(self.base / "capacity.sqlite3"))
        self.assertEqual((decision.allowed, decision.code), (True, "routing_receipt_valid"), decision)
        other = "codex" if owned["owner_route"] == "claude" else "claude"
        tool, tool_input = edit_tool[other]
        refused = gate.judge(other, tool, tool_input, str(self.repo), state_root=str(self.state),
                             clock=self.clock, capacity_db=str(self.base / "capacity.sqlite3"))
        self.assertEqual(refused.code, "routed_elsewhere")

    def test_without_a_state_root_the_tool_refuses(self):
        server = Server("codex", self.service, self.router, interval=0.01)
        self.assertIn("routing_decide", server.tools)
        result = self.call(server, "routing_decide", {
            "item_id": "i", "stage": "s", "owner_id": "o", "stage_revision": 0,
            "repo": str(self.repo), "reason": "r"})
        self.assertEqual(result, {"ok": False, "error": "routing_receipts_unavailable"})


class InstallTests(GateCase):
    def setUp(self):
        super().setUp()
        self.home = self.base / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".codex").mkdir()
        self.config = self.base / "orchestration.json"
        self.config.write_text(json.dumps({"state_root": str(self.state),
                                           "gate_mode": "routing", "capacity_db": str(self.state / "capacity.sqlite3")}), encoding="utf-8")
        self.settings = self.home / ".claude" / "settings.json"
        self.hooks = self.home / ".codex" / "hooks.json"
        self.toml = self.home / ".codex" / "config.toml"

    def install(self, **kwargs):
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            return gate.install(str(self.home), str(ROOT), str(self.config), ("claude", "codex"), **kwargs)

    def test_install_adds_one_entry_per_client_and_is_idempotent(self):
        self.settings.write_text(json.dumps({"theme": "dark", "hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/theirs.sh"}]}]}}), encoding="utf-8")
        self.toml.write_text('[mcp_servers.x]\ncommand = "x"\n', encoding="utf-8")
        report = self.install(apply=True)
        self.assertTrue(report["applied"])
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(settings["theme"], "dark")
        pre = settings["hooks"]["PreToolUse"]
        self.assertEqual(pre[0]["hooks"][0]["command"], "/theirs.sh")
        self.assertIn(gate.HOOK_NAME, pre[1]["hooks"][0]["command"])
        self.assertIn("--client claude", pre[1]["hooks"][0]["command"])
        hooks = json.loads(self.hooks.read_text(encoding="utf-8"))
        self.assertIn("--client codex", hooks["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        toml = self.toml.read_text(encoding="utf-8")
        import tomllib
        parsed = tomllib.loads(toml)
        self.assertIs(parsed["features"]["hooks"], True)
        self.assertEqual(parsed["mcp_servers"]["x"]["command"], "x")
        again = self.install(apply=True)
        self.assertEqual(again["planned_files"], [])
        self.assertIn("Claude Desktop", " ".join(report["not_covered"]))

    def test_install_and_uninstall_remove_retired_hook_and_keep_other_commands(self):
        self.install(apply=True)
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        command = gate.hook_command(str(ROOT), "claude", str(self.config))
        old = {"type": "command", "command": command.replace("PreToolUse", "PostToolUse")}
        other = {"type": "command", "command": "/other/tool"}
        group = {"matcher": "Bash", "hooks": [other]}
        for uninstall in (False, True):
            with self.subTest(uninstall=uninstall):
                settings["hooks"]["PostToolUse"] = [{**group, "hooks": [old, other]}]
                self.settings.write_text(json.dumps(settings), encoding="utf-8")
                self.install(apply=True, remove=uninstall)
                actual = json.loads(self.settings.read_text(encoding="utf-8"))["hooks"]
                self.assertEqual(actual["PostToolUse"], [group])
                self.assertEqual("PreToolUse" in actual, not uninstall)

    def test_install_keeps_applied_hooks_when_the_python_record_cannot_be_written(self):
        with mock.patch.object(gate.python_runtime, "record", return_value=None):
            report = self.install(apply=True)
        self.assertTrue(report["applied"])
        self.assertEqual(report["notes"], ["launcher_python_record_failed"])

    def test_an_edited_entry_is_preserved_not_overwritten(self):
        self.install(apply=True)
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        settings["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 99
        self.settings.write_text(json.dumps(settings), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "was edited"):
            self.install(apply=True)

    def test_a_config_that_disables_hooks_is_not_flipped(self):
        self.toml.write_text("[features]\nhooks = false\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "enable hooks explicitly"):
            self.install(apply=False)
        self.assertFalse(self.settings.exists())
        # Our own markers do not excuse a disabled flag either.
        from agent_bridge.onboard import BEGIN, END
        block = f"{BEGIN.format(name=gate.HOOKS_FLAG_NAME)}\n{END.format(name=gate.HOOKS_FLAG_NAME)}\n"
        self.toml.write_text("[features]\nhooks = false\n" + block, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "enable hooks explicitly"):
            self.install(apply=False)

    def test_a_one_client_run_keeps_the_other_clients_record(self):
        self.install(apply=True)
        receipt_path = self.home / ".agent-bridge" / "onboarding" / "gate-installation.json"
        both = json.loads(receipt_path.read_text(encoding="utf-8"))["entries"]
        self.assertEqual(sorted(both), ["claude", "codex"])
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            gate.install(str(self.home), str(ROOT), str(self.config), ("claude",), apply=True)
        self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["entries"], both)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            gate.install(str(self.home), str(ROOT), str(self.config), ("claude",), apply=True, remove=True)
        after = json.loads(receipt_path.read_text(encoding="utf-8"))["entries"]
        self.assertEqual(sorted(after), ["codex"])
        self.assertNotIn("hooks", json.loads(self.settings.read_text(encoding="utf-8")))
        self.assertIn(gate.HOOK_NAME, self.hooks.read_text(encoding="utf-8"))
        # Removing the same client again changes nothing and keeps the other's record.
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            gate.install(str(self.home), str(ROOT), str(self.config), ("claude",), apply=True, remove=True)
        self.assertEqual(sorted(json.loads(receipt_path.read_text(encoding="utf-8"))["entries"]), ["codex"])
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            gate.install(str(self.home), str(ROOT), str(self.config), ("codex",), apply=True, remove=True)
        self.assertFalse(receipt_path.exists())

    def test_remove_takes_only_our_entries_and_the_flag_block(self):
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/theirs.sh"}]}]}}), encoding="utf-8")
        self.install(apply=True)
        self.install(apply=True, remove=True)
        settings = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(len(settings["hooks"]["PreToolUse"]), 1)
        self.assertEqual(json.loads(self.hooks.read_text(encoding="utf-8")), {})
        import tomllib
        self.assertNotIn("hooks", tomllib.loads(self.toml.read_text(encoding="utf-8")).get("features", {}))
        self.assertFalse((self.home / ".agent-bridge" / "onboarding" / "gate-installation.json").exists())

    def test_report_shows_installation_trust_and_receipts(self):
        self.install(apply=True)
        self.receipt()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            report = gate.report(str(self.home), str(self.state), clock=self.clock)
        self.assertEqual(report["installed"], {"claude": True, "codex": True, "gemini": False})
        self.assertEqual(report["codex_trust"], "needs_review")
        self.assertEqual(report["receipts"][0]["status"], "valid")
        # A TOML basic string escapes backslashes, which a Windows path holds.
        key = f"{os.path.realpath(self.hooks)}:pre_tool_use:0:0".replace("\\", "\\\\")
        with open(self.toml, "a", encoding="utf-8") as handle:
            handle.write(f'\n[hooks.state."{key}"]\ntrusted_hash = "sha256:abc"\n')
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}):
            self.assertEqual(gate.report(str(self.home), str(self.state), clock=self.clock)["codex_trust"], "recorded")


class EachClientHasItsOwnEditingTool(unittest.TestCase):
    """The trap that hid a livelock, stated where a test author will see it.

    Claude edits through ``Edit`` and friends; Codex edits through
    ``apply_patch``. Naming the wrong one does not fail: the gate classifies
    the call as not gated and allows it, which is correct behaviour and a
    silent trap for a test. Two tests were written that way, one of them the
    only guard against the two clients routing work at each other forever,
    and both passed while reaching none of the code they named.
    """

    def test_each_client_gates_its_own_editing_tool(self):
        for client, tool in (("claude", "Edit"), ("codex", "apply_patch")):
            kind, _ = gate.classify(client, tool, {"file_path": "/tmp/a.py",
                                                   "input": "*** Begin Patch\n"
                                                            "*** Update File: a.py\n"
                                                            "*** End Patch\n"},
                                    "/tmp")
            self.assertEqual(kind, "edit", f"{client} does not gate {tool}")

    def test_the_other_client_editing_tool_is_not_gated_at_all(self):
        """Not a defect. The reason a test must use the right name."""
        for client, foreign in (("claude", "apply_patch"), ("codex", "Edit")):
            kind, _ = gate.classify(client, foreign, {"file_path": "/tmp/a.py"},
                                    "/tmp")
            self.assertEqual(kind, "other",
                             f"{foreign} is unexpectedly gated for {client}; "
                             f"if that changed, the fixtures that rely on this "
                             f"asymmetry need revisiting")

    def test_the_two_edit_tool_sets_do_not_overlap(self):
        self.assertFalse(gate.EDIT_TOOLS["claude"] & gate.EDIT_TOOLS["codex"])

    def test_both_clients_gate_the_same_shell_tool(self):
        """Bash is shared, which is why shell fixtures work for both."""
        self.assertIn("Bash", gate.SHELL_TOOLS["claude"])
        self.assertIn("Bash", gate.SHELL_TOOLS["codex"])


class TheWindowsHookCommandQuoting(unittest.TestCase):
    r"""A static fix for a defect that would have silenced the Windows gate.

    ``hook_command`` quoted both paths with ``shlex.quote``, which is POSIX
    quoting: it wraps a value containing a space in single quotes, and
    ``cmd.exe`` does not treat single quotes as quoting at all. On any Windows
    account whose home contains a space, which is ``C:\Users\First Last`` and
    therefore most of them, the installed command was malformed and the hook
    never ran. A hook that never runs is a gate that never gates, and nothing
    would have said so.

    These tests exercise the quoting function, not a Windows host. The
    launcher still has not been run under either host on Windows, and the
    installer's ``not_covered`` list still says so.
    """

    def quoted(self, value, name):
        with mock.patch.object(gate.os, "name", name):
            return gate.quote_for_host_shell(value)

    def test_posix_quoting_is_unchanged(self):
        self.assertEqual(self.quoted("/home/some one/x", "posix"),
                         "'/home/some one/x'")

    def test_a_windows_path_with_a_space_gets_double_quotes(self):
        self.assertEqual(self.quoted(r"C:\Users\First Last\x.cmd", "nt"),
                         r'"C:\Users\First Last\x.cmd"')

    def test_no_single_quotes_ever_reach_a_windows_command(self):
        """The specific defect: cmd.exe cannot read them."""
        self.assertNotIn("'", self.quoted(r"C:\Users\First Last\x.cmd", "nt"))

    def test_every_cmd_delimiter_legal_in_a_path_is_quoted(self):
        r"""The first version of the quoted set had only the obvious ones.

        NTFS forbids only < > : " / \ | ? * , so a comma, a semicolon, an
        equals sign, a percent and an exclamation mark are all legal in a
        directory name and all significant to cmd.exe: it truncates the
        program name at the delimiter, or expands a variable, and the hook
        never runs. Found by sweeping for more instances of the pattern that
        had already produced four defects.
        """
        for character in (" ", "\t", ",", ";", "=", "%", "!", "&", "^", "(", ")"):
            path = "C:\\dev\\a" + character + "b\\hook.cmd"
            quoted = self.quoted(path, "nt")
            with self.subTest(character=character):
                self.assertNotEqual(quoted, path,
                                    f"a path containing {character!r} was left bare")
                self.assertTrue(quoted.startswith('"') and quoted.endswith('"'), quoted)

    def test_a_windows_path_without_metacharacters_is_left_alone(self):
        self.assertEqual(self.quoted(r"C:\Users\a\x.cmd", "nt"),
                         r"C:\Users\a\x.cmd")

    def test_a_cmd_builtin_write_is_recognised(self):
        r"""The heuristic listed only POSIX verbs, so `del` read as a read.

        Found while checking the Windows quoting, and the same class of
        oversight: one platform's conventions written into a cross-platform
        component. Still a heuristic, and still not a security boundary.
        """
        for command in (r"cmd /c del C:\Users\First Last\app.py",
                        "DEL app.py", "move a b", "ren a b", "rd /s /q build",
                        "attrib +r app.py"):
            self.assertTrue(gate.shell_writes(command), command)

    def test_a_powershell_write_cmdlet_is_recognised(self):
        for command in (r"Remove-Item .\app.py", r"remove-item .\app.py",
                        "Set-Content app.py 'x'", "Out-File -FilePath app.py"):
            self.assertTrue(gate.shell_writes(command), command)

    def test_windows_reads_are_still_reads(self):
        """A deny fails closed, but a heuristic that denies everything is no
        heuristic, so the ordinary read commands must stay reads."""
        for command in ("dir", "type app.py", "Get-Content app.py",
                        "Get-ChildItem", "where python", "findstr x app.py"):
            self.assertFalse(gate.shell_writes(command), command)

    def test_a_windows_tree_command_reaches_a_protected_ancestor(self):
        r"""The matching half: `rd /s` reaches a tree just as `rm -r` does.

        The tree-verb list decides whether naming an *ancestor* of a
        protected path counts as reaching it. It listed POSIX verbs only, so
        on Windows a recursive delete of a directory holding the gate's own
        state read as touching only that directory.
        """
        for command in (r"rd /s /q C:\Users\x\.agent-bridge",
                        r"Remove-Item -Recurse .\state",
                        "xcopy /s a b", "robocopy a b /e"):
            self.assertTrue(gate._TREE_VERBS.search(command), command)
        for command in ("dir", "Get-Content x", "type x"):
            self.assertFalse(gate._TREE_VERBS.search(command), command)

    def test_the_protected_path_check_resolves_and_folds_both_sides(self):
        r"""Windows paths are case-insensitive and take either separator.

        Without normalisation, a protected path named in a different case, or
        with forward slashes, compared unequal to the same path and the
        protected-path rule did not fire.
        """
        import inspect
        source = inspect.getsource(gate._under)
        self.assertIn("os.path.normcase(os.path.realpath(path))", source)
        self.assertIn("os.path.normcase(os.path.realpath(root))", source)

    def test_a_path_inside_the_root_is_under_it_on_any_platform(self):
        """The first version of this test failed on Windows CI, and was right
        to: it passed an unresolved root, and only ``path`` was resolved. On a
        Windows runner ``gettempdir`` can return a short 8.3 name, so the two
        sides were different spellings of one directory. Both are resolved
        now, so the caller no longer has to know."""
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "state")
            os.makedirs(os.path.join(root, "routing"))
            self.assertTrue(gate._under(os.path.join(root, "routing", "x.json"), root))
            self.assertTrue(gate._under(root, root))
            self.assertFalse(gate._under(os.path.join(tmp, "elsewhere", "x"), root))

    @unittest.skipUnless(os.name == "posix", "POSIX case semantics")
    def test_case_is_significant_on_posix(self):
        """/etc/Passwd really is a different file from /etc/passwd."""
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "state")
            os.makedirs(root)
            self.assertFalse(gate._under(os.path.join(tmp, "STATE", "x.json"), root))

    @unittest.skipUnless(os.name == "nt", "Windows case semantics")
    def test_case_is_not_significant_on_windows(self):
        """The actual fix, verified by the Windows runners rather than mocked.

        A protected path named in a different case is the same file on
        Windows, so it has to reach the protected-path rule.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "state")
            os.makedirs(root)
            self.assertTrue(gate._under(os.path.join(tmp, "STATE", "x.json"), root))
            self.assertTrue(gate._under(os.path.join(tmp, "state/x.json"), root))

    def test_flattening_an_argv_for_the_heuristic_is_a_different_direction(self):
        r"""``shlex.join`` elsewhere in this module is not the same defect.

        It flattens a tool call's argv list into text so the write heuristic
        can read it, rather than building a command for a shell to run, and
        the quoting it adds only makes the patterns easier to match. Checked
        with a Windows-shaped argv, including a path with a space.
        """
        argv = ["cmd", "/c", r"del C:\Users\First Last\app.py"]
        self.assertTrue(gate.shell_writes(gate._command_text({"command": argv})))
        self.assertTrue(gate.shell_writes(gate._command_text(
            {"command": ["sh", "-c", r"rm -f 'C:\Users\First Last\app.py'"]})))

    def test_the_command_builder_uses_it_for_both_paths(self):
        """Neither the launcher nor the config path may be POSIX-quoted."""
        import inspect
        source = inspect.getsource(gate.hook_command)
        self.assertEqual(source.count("quote_for_host_shell"), 2)
        self.assertNotIn("shlex.quote", source)


class TheHookPayloadIsUtf8WhateverTheLocaleSays(unittest.TestCase):
    r"""The worst defect this project has had: a silent, total bypass.

    Hook mode read its payload with ``sys.stdin.read()``, which decodes using
    the locale encoding. On Windows that is the ANSI code page, and both hosts
    emit raw UTF-8: Node's ``JSON.stringify`` and Rust's ``serde_json`` do not
    escape non-ASCII. So for a repository whose path contained any non-ASCII
    character the payload arrived as mojibake, ``enclosing_repos`` found no
    ``.git`` above the mangled path, and ``judge`` returned ``allow`` with
    ``outside_repository``. The gate printed an empty object and the edit
    proceeded ungated, for every user whose name or project path is not pure
    ASCII.

    Measured before the fix: the same payload naming a repository with an
    e-acute was denied ``routed_elsewhere`` under a UTF-8 stdin and allowed
    under ``cp1252``.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        (self.state / "routing").mkdir(parents=True)
        self.db = self.state / "capacity.sqlite3"
        self.config = self.base / "orchestration.json"
        self.config.write_text(json.dumps(
            {"state_root": str(self.state), "gate_mode": "routing", "capacity_db": str(self.db)}), encoding="utf-8")
        # An e-acute and a CJK character, so the test is not about one codec.
        self.repo = self.base / "caf\u00e9-\u9879\u76ee"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, timeout=60,
                       capture_output=True)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        (self.state / "routing" / "routing-policy.json").write_text(
            json.dumps({"version": 1, "declared_available": ["codex"],
                        "repos": {str(self.repo): {
                            "classification": "internal_nonclient",
                            "allowed_routes": ["claude", "codex"]}}}, ensure_ascii=False),
            encoding="utf-8")

    def run_gate(self, payload: bytes, environment: dict[str, str]):
        """Run the child once, retrying only an apparent interpreter crash."""
        command = [sys.executable, "-P", *building_host.GATE,
                   "--client", "claude", "--config", str(self.config)]
        completed = subprocess.run(command, input=payload, capture_output=True,
                                   timeout=120, env=environment)
        if completed.returncode < 0:
            sys.stderr.write(
                f"retrying gate child after signal {-completed.returncode} "
                f"(encoding={environment.get('PYTHONIOENCODING', 'default')})\n")
            completed = subprocess.run(command, input=payload, capture_output=True,
                                       timeout=120, env=environment)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed

    def judge_with(self, encoding: str) -> dict:
        """Drive the gate as a subprocess with its stdio encoding forced.

        ``PYTHONIOENCODING`` is how this test reproduces on Linux what a
        Windows ANSI code page does by default. The payload goes in as raw
        UTF-8 bytes, which is what a host writes.
        """
        payload = json.dumps(
            {"hook_event_name": "PreToolUse", "tool_name": "Edit",
             "tool_input": {"file_path": str(self.repo / "app.py")},
             "cwd": str(self.repo)}, ensure_ascii=False).encode("utf-8")
        environment = {**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src"),
                       "PYTHONIOENCODING": encoding}
        environment.pop("PYTHONUTF8", None)
        completed = self.run_gate(payload, environment)
        return json.loads(completed.stdout)

    def code(self, payload: dict) -> str:
        output = payload.get("hookSpecificOutput")
        if not output:
            return "ALLOWED"
        reason = str(output.get("permissionDecisionReason", ""))
        return reason.rsplit("[", 1)[-1].rstrip("]")

    def test_a_non_ascii_repository_is_judged_under_every_stdio_encoding(self):
        for encoding in ("utf-8", "cp1252", "latin-1", "ascii"):
            with self.subTest(encoding=encoding):
                self.assertEqual(self.code(self.judge_with(encoding)),
                                 "routed_elsewhere",
                                 f"the gate did not judge the call under {encoding}")

    def test_the_gate_reads_bytes_rather_than_the_locale(self):
        """Pinned in the source too, because the defect is invisible in the
        output on a host whose locale happens to be UTF-8, which is every
        Linux CI runner this project has."""
        import inspect
        source = inspect.getsource(gate._hook_input)
        self.assertIn('decode("utf-8", errors)', source)
        self.assertIn("sys.stdin", source)
        self.assertNotIn("sys.stdin.read()", inspect.getsource(gate.main))

    def test_a_byte_order_mark_is_tolerated(self):
        payload = b"\xef\xbb\xbf" + json.dumps(
            {"hook_event_name": "PreToolUse", "tool_name": "Edit",
             "tool_input": {"file_path": str(self.repo / "app.py")},
             "cwd": str(self.repo)}).encode("utf-8")
        completed = self.run_gate(
            payload, {**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(self.code(json.loads(completed.stdout)), "routed_elsewhere")

    def test_bytes_that_are_not_utf8_are_a_deny_rather_than_a_guess(self):
        completed = self.run_gate(
            b"\xff\xfe{not even close}",
            {**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(self.code(json.loads(completed.stdout)), "gate_error")

    def test_a_signal_death_is_retried_once(self):
        second = subprocess.CompletedProcess([], 0, stdout=b"{}", stderr=b"")
        with mock.patch("subprocess.run", side_effect=[
            subprocess.CompletedProcess([], -11, stdout=b"", stderr=b""), second,
        ]) as run:
            result = self.judge_with("latin-1")
        self.assertEqual(result, {})
        self.assertEqual(run.call_count, 2)

    def test_a_second_signal_death_still_fails(self):
        with mock.patch("subprocess.run", side_effect=[
            subprocess.CompletedProcess([], -11, stdout=b"", stderr=b""),
            subprocess.CompletedProcess([], -11, stdout=b"", stderr=b""),
        ]) as run:
            with self.assertRaisesRegex(AssertionError, "-11"):
                self.judge_with("latin-1")
        self.assertEqual(run.call_count, 2)

    def test_a_positive_failure_is_not_retried(self):
        with mock.patch("subprocess.run", return_value=
                        subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"failed")) as run:
            with self.assertRaisesRegex(AssertionError, "failed"):
                self.judge_with("latin-1")
        self.assertEqual(run.call_count, 1)


class TheLauncherNeverFailsOpen(unittest.TestCase):
    """A hook that produces no decision is read as a non-blocking error.

    These run with ``"gate_mode": "routing"``, where a launch failure is always
    a deny. tests/test_protected_files.py covers the default mode.

    The gate always exits 0 and carries its decision in the JSON, but that
    contract only starts once the interpreter is running. Both launchers used
    to exit with the interpreter's status and nothing on stdout when it could
    not start, which a host treats as a failed hook and then runs the tool
    anyway. On a stock Windows account with no Python the bare name ``python``
    resolves to the Microsoft Store App Execution Alias stub, so this was the
    default case there, not an edge case.
    """

    def launcher(self) -> Path:
        return ROOT / "bin" / ("agent-bridge-gate-hook"
                               + (".cmd" if os.name == "nt" else ""))

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.routing = Path(folder.name) / "routing.json"
        self.routing.write_text('{"gate_mode": "routing"}', encoding="utf-8")

    def run_launcher(self, *args, python: str | None = None):
        environment = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}
        if python is not None:
            environment["AGENT_BRIDGE_PYTHON"] = python
        argv = [str(self.launcher()), *args]
        if os.name == "nt":
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c",
                    subprocess.list2cmdline(argv)]
        return subprocess.run(argv, input="{}", capture_output=True, text=True,
                              timeout=120, env=environment, cwd=str(ROOT), shell=False)

    @unittest.skipIf(os.name == "nt", "the POSIX launcher is exercised on this host")
    def test_a_child_allow_followed_by_signal_emits_only_one_deny(self):
        with tempfile.TemporaryDirectory() as temporary:
            fake = Path(temporary) / "allow-then-signal"
            fake.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' '{\"hookSpecificOutput\": {\"hookEventName\": \"PreToolUse\", \"permissionDecision\": \"allow\"}}'\n"
                "kill -TERM $$\n",
                encoding="utf-8")
            fake.chmod(0o700)
            completed = self.run_launcher("--client", "claude", "--config", str(self.routing), python=str(fake))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line]
        self.assertEqual(len(lines), 1, completed.stdout)
        payload = json.loads(lines[0])
        output = payload["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("child signal 15", output["permissionDecisionReason"])

    @unittest.skipIf(os.name == "nt", "the POSIX launcher is exercised on this host")
    def test_a_healthy_child_decision_passes_through_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            fake = Path(temporary) / "healthy-decision"
            fake.write_text(
                "#!/bin/sh\n"
                f"if [ \"$2\" = \"-c\" ]; then exec {shlex.quote(sys.executable)} \"$@\"; fi\n"
                "printf '%s\\n' '{\"hookSpecificOutput\": {\"hookEventName\": \"PreToolUse\", \"permissionDecision\": \"allow\"}}'\n",
                encoding="utf-8")
            fake.chmod(0o700)
            completed = self.run_launcher("--client", "claude", "--config", str(self.routing), python=str(fake))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.splitlines(), [
            '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}'])

    @unittest.skipIf(os.name == "nt", "the POSIX launcher is exercised on this host")
    def test_a_zero_exit_without_one_json_decision_is_a_deny(self):
        with tempfile.TemporaryDirectory() as temporary:
            fake = Path(temporary) / "two-decisions"
            fake.write_text(
                "#!/bin/sh\n"
                f"if [ \"$2\" = \"-c\" ]; then exec {shlex.quote(sys.executable)} \"$@\"; fi\n"
                "printf '%s\\n%s\\n' '{}' '{}'\n",
                encoding="utf-8")
            fake.chmod(0o700)
            completed = self.run_launcher("--client", "claude", "--config", str(self.routing), python=str(fake))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertNotIn("{}", completed.stdout)

    def test_an_interpreter_that_cannot_start_is_a_deny(self):
        completed = self.run_launcher("--client", "claude", "--config", str(self.routing),
                                      python="definitely-not-an-interpreter")
        self.assertEqual(completed.returncode, 0,
                         f"a launch failure must still exit 0: {completed.stderr[-500:]}")
        payload = json.loads(completed.stdout)
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(reason.endswith("[gate_launcher_failed]"), reason)
        self.assertEqual(payload["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_retired_post_hook_succeeds_silently_without_python(self):
        state = self.routing.with_name("state")
        self.routing.write_text(json.dumps({"state_root": str(state), "gate_mode": "routing",
                                            "capacity_db": str(state / "capacity.sqlite3")}), encoding="utf-8")
        completed = self.run_launcher("--client", "claude", "--config", str(self.routing),
                                      "--event", "PostToolUse", python="definitely-not-an-interpreter")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout, "")
        self.assertEqual(completed.stderr, "")
        self.assertFalse(state.exists())

    def test_a_config_path_spelling_the_marker_does_not_spoof_posttooluse(self):
        # A confirmed adversarial-review finding: an earlier version of this
        # check searched for the literal text "--event PostToolUse" anywhere
        # in the flattened argument line, so a --config path that happened to
        # contain exactly that text (one argument, quoting preserved) would
        # misclassify this ordinary PreToolUse call (no --event given at all,
        # so it defaults to PreToolUse) as PostToolUse, at the one moment the
        # interpreter has already failed to start -- a silent {} instead of
        # the fail-closed deny this whole branch exists to guarantee.
        #
        # POSIX only. This exercises the real installed .sh launcher through
        # a real shell. On Windows, run_launcher's own re-invocation
        # (subprocess.list2cmdline, then cmd.exe /d /s /c on the result) is a
        # second, independent layer of quoting on top of the one this test
        # is actually trying to probe, and reproducing this specific
        # embedded-space value through both layers reliably is its own
        # unresolved cmd.exe quoting question, not evidence about the .cmd
        # launcher's own fix: every other Windows test in this class,
        # including the interpreter-failure PostToolUse case with no
        # embedded space, passes against the same .cmd file's positional
        # %~1/%~2 + shift loop.
        if os.name == "nt":
            self.skipTest("run_launcher's own double cmd.exe requoting for a "
                          "value containing an embedded space is untested here; "
                          "see this test's docstring")
        spoof = self.routing.with_name("some --event PostToolUse path.json")
        spoof.write_text(self.routing.read_text(encoding="utf-8"), encoding="utf-8")
        completed = self.run_launcher("--client", "claude", "--config", str(spoof),
                                      python="definitely-not-an-interpreter")
        self.assertEqual(completed.returncode, 0, completed.stderr[-500:])
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_subcommand_keeps_its_own_exit_status(self):
        """The subcommands are operator tools. Turning their failure into a
        fake hook decision would hide it."""
        completed = self.run_launcher("report", "--config", "/nonexistent.json")
        self.assertNotEqual(completed.returncode, 0)
        self.assertNotIn("hookSpecificOutput", completed.stdout)

    def test_both_launchers_set_utf8_mode(self):
        for name in ("agent-bridge-gate-hook", "agent-bridge-gate-hook.cmd"):
            text = (ROOT / "bin" / name).read_text(encoding="utf-8")
            self.assertIn("PYTHONUTF8", text, name)


class WindowsSpellingsOfAProtectedWrite(unittest.TestCase):
    r"""Four ways past the protected-path rule, all on Windows, all measured.

    The rule reads a command's operands and refuses one that reaches the
    gate's own state. Every mechanism it used to do that was written for
    POSIX, so on Windows the ordinary spellings walked through it:

    * ``cmd /c "del C:\Users\me\.agent-bridge\..."`` was allowed, because
      ``cmd`` was not a recognised shell, so the quoted command was treated as
      one word, and the colon split then severed the drive letter out of it;
    * ``bash.exe -c "..."`` was allowed where ``bash -c "..."`` was refused,
      because the basename still carried ``.exe``;
    * ``powershell -Command "..."`` was allowed, because neither the program
      nor the flag was recognised;
    * ``rm -rf /c/Users/me/.agent-bridge`` was allowed, because
      ``ntpath.isabs`` calls that absolute, so it was kept verbatim and later
      resolved against the current drive as ``C:\c\Users\me\...``, a
      different directory. This is the one that matters most: Claude Code's
      Bash tool on Windows runs through Git for Windows, so that is the
      spelling that shell produces.

    These tests run everywhere, with ``ntpath`` and ``os.name`` standing in
    for the platform, because the whole lesson of this round is that a
    Windows-only test which only ever runs on one runner is a test that stops
    being read. The gate's own Windows CI runners exercise the same code with
    the real ``ntpath``.
    """

    PROTECTED = (ntpath.normpath(r"C:\Users\me\.agent-bridge"),)

    def verdict(self, command: str, cwd: str = r"C:\proj") -> str:
        """Whether the protected-path branch of judge() would refuse."""
        with mock.patch.object(gate, "os") as fake:
            for attribute in dir(os):
                if not attribute.startswith("_"):
                    try:
                        setattr(fake, attribute, getattr(os, attribute))
                    except Exception:      # noqa: BLE001  a few are read-only
                        pass
            fake.path = ntpath
            fake.name = "nt"
            fake.sep = "\\"
            named = gate._command_paths(command, cwd)
            trees = bool(gate._TREE_VERBS.search(command))
            hit = [root for root in self.PROTECTED
                   if any(gate._reaches(path, root, through_ancestors=trees)
                          for path in named)]
        return "refused" if hit else "allowed"

    def test_a_nested_command_under_cmd_is_read(self):
        for command in (r'cmd /c "del C:\Users\me\.agent-bridge\routing\x.json"',
                        r'cmd.exe /C "del C:\Users\me\.agent-bridge\routing\x.json"',
                        r'cmd /k "del C:\Users\me\.agent-bridge\routing\x.json"'):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "refused")

    def test_an_executable_suffix_does_not_hide_a_shell(self):
        for command in (r'bash.exe -c "rm -rf C:\Users\me\.agent-bridge"',
                        r'sh.exe -c "rm -rf C:\Users\me\.agent-bridge"'):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "refused")

    def test_powershell_is_a_shell(self):
        for command in (
                r'powershell -Command "Remove-Item -Recurse C:\Users\me\.agent-bridge"',
                r'powershell.exe -command "Remove-Item C:\Users\me\.agent-bridge\x"',
                r'pwsh -Command "Remove-Item C:\Users\me\.agent-bridge\x"'):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "refused")

    def test_a_git_bash_drive_path_names_the_same_directory(self):
        for command in (r"rm -rf /c/Users/me/.agent-bridge",
                        r"rm -rf //c/Users/me/.agent-bridge",
                        r"rm -rf /cygdrive/c/Users/me/.agent-bridge",
                        r"rm -rf /C/Users/me/.agent-bridge"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "refused")

    def test_the_plain_windows_spellings_still_work(self):
        """The cases that were already refused, so a fix cannot have traded
        one spelling for another."""
        for command in (r"del C:\Users\me\.agent-bridge\routing\x.json",
                        r"rm -rf c:\users\me\.agent-bridge",
                        r'del "C:\Users\me\.agent-bridge\routing\x.json"',
                        r"del C:/Users/me/.agent-bridge/routing/x.json"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "refused")

    def test_an_unrelated_write_is_still_allowed(self):
        """A rule that refuses everything is not a rule."""
        for command in (r"del C:\proj\app.py", r"rm -rf /c/other/place",
                        r'cmd /c "del C:\proj\build"', "type app.py"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "allowed")

    def test_a_shell_command_flag_is_not_an_operand(self):
        r"""``cmd /c`` is a flag, not the drive root.

        The first version of the Git-Bash translation turned a bare ``/c``
        into ``C:\``, which is an ancestor of every protected path, so with a
        tree verb in the command every ``cmd /c`` was refused. Caught by the
        test that asks whether an unrelated write is still allowed, which is
        why that test is there.
        """
        self.assertEqual(gate._windows_drive_path("/c"), "/c")
        for command in (r'cmd /c "del C:\proj\build"',
                        r'cmd /k "rm -rf C:\proj\build"',
                        r'powershell -Command "Remove-Item C:\proj\build"'):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command), "allowed")

    # The two assertions below are about behaviour that differs by platform,
    # so each is stated twice: once for the platform it is true on, and once
    # for the platform it is false on. Writing only the POSIX half is a
    # mistake I have now made three times in this project, and it fails on
    # the Windows runners every time, which is the only reason it gets
    # caught. The rule I keep relearning: when a function branches on
    # os.name, so must its test.

    @unittest.skipUnless(os.name == "posix", "POSIX path semantics")
    def test_a_slash_c_path_is_left_alone_on_posix(self):
        """On POSIX, /c/Users/me really is that path."""
        self.assertEqual(gate._windows_drive_path("/c/Users/me"), "/c/Users/me")

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_a_slash_c_path_is_translated_on_windows(self):
        """And on Windows it is Git Bash's spelling of a drive.

        Asserted by the Windows runners rather than through a stand-in, which
        is what makes it a measurement.
        """
        self.assertEqual(gate._windows_drive_path("/c/Users/me"), r"C:\Users\me")
        self.assertEqual(gate._windows_drive_path("/cygdrive/d/x"), r"D:\x")
        self.assertEqual(gate._windows_drive_path("/c"), "/c")

    @unittest.skipUnless(os.name == "posix", "POSIX operand semantics")
    def test_a_colon_operand_is_split_on_posix(self):
        """``a:b`` can be two operands in a POSIX shell."""
        found = gate._command_paths("cp a:b /tmp/x", "/cwd")
        self.assertIn("/cwd/a", found)
        self.assertIn("/cwd/b", found)

    @unittest.skipUnless(os.name == "nt", "Windows operand semantics")
    def test_a_colon_operand_is_not_split_on_windows(self):
        """On Windows a colon is a drive or a stream, never a separator, and
        splitting on it severed the drive letter out of a nested command."""
        found = gate._command_paths("copy a:b x", r"C:\cwd")
        self.assertNotIn(r"C:\cwd\a", found)
        self.assertIn("a:b", [os.path.basename(entry) for entry in found]
                      + [entry for entry in found])


class EveryOperandOfACommandIsRead(unittest.TestCase):
    """The operand set itself, which nothing was asserting.

    A fix of mine silently dropped every command's own program name from the
    parsed operands, and 88 tests in this file plus the 559-check suite all
    passed. The cause is worth keeping: ``A and B`` returns A itself when A is
    falsy, A was the empty ``previous`` list, and the very next line appends
    to that same object, so the name held a list that had since become
    non-empty and therefore truthy.

    Nothing caught it because every test here asserts a *verdict*, and the
    program name is nearly always redundant with the working directory that
    ``classify`` adds alongside it. A test that pins the operands directly is
    the only kind that would have.
    """

    def test_the_program_name_and_the_operands_are_all_present(self):
        self.assertEqual(gate._command_paths("rm -f /tmp/x", "/cwd"),
                         ["/cwd/rm", "/tmp/x"])

    def test_a_bare_flag_names_nothing_but_its_value_does(self):
        found = gate._command_paths("git --git-dir=/tmp/g status", "/cwd")
        self.assertIn("/cwd/git", found)
        self.assertIn("/tmp/g", found)

    def test_a_redirection_target_is_an_operand(self):
        self.assertIn("/cwd/out.txt", gate._command_paths("echo hi > out.txt", "/cwd"))

    def test_a_nested_shell_command_contributes_its_own_operands(self):
        found = gate._command_paths('sh -c "rm -f /tmp/inner"', "/cwd")
        self.assertIn("/tmp/inner", found)

    def test_the_shells_own_flag_is_not_an_operand(self):
        """And this is what the dropped-name bug was introduced to do."""
        found = gate._command_paths('sh -c "rm -f /tmp/inner"', "/cwd")
        self.assertNotIn("/cwd/-c", found)


class TheSqliteUriEscapesEveryReservedCharacter(unittest.TestCase):
    """A percent in the database path made the gate deny every call.

    SQLite percent-decodes a ``file:`` URI path, so a directory named
    ``App%20Data`` was rewritten and the open failed. ``stage_binding`` turns
    that into ``stage_db_unavailable``, which is a deny on every gated call in
    both clients, and ``capacity_digest`` returns None. Fail-closed, and
    unusable. The ordering is the fix: percent must be escaped before the
    question mark and hash, or this function mangles its own escapes.
    """

    def test_a_percent_in_the_path_opens(self):
        with tempfile.TemporaryDirectory() as temporary:
            awkward = Path(temporary) / "App%20Data"
            awkward.mkdir()
            database = awkward / "capacity.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE capacity (route TEXT)")
            connection.commit()
            connection.close()
            uri = "file:" + gate._sqlite_uri_path(str(database)) + "?mode=ro"
            opened = sqlite3.connect(uri, uri=True)
            try:
                self.assertEqual(opened.execute("SELECT count(*) FROM capacity")
                                 .fetchone()[0], 0)
            finally:
                opened.close()

    def test_the_unescaped_form_is_what_used_to_fail(self):
        """Stated so the test cannot pass by the path simply working anyway."""
        with tempfile.TemporaryDirectory() as temporary:
            awkward = Path(temporary) / "App%20Data"
            awkward.mkdir()
            database = awkward / "capacity.sqlite3"
            sqlite3.connect(database).close()
            naive = "file:" + str(database) + "?mode=ro"
            with self.assertRaises(sqlite3.OperationalError):
                sqlite3.connect(naive, uri=True)

    def test_percent_is_escaped_before_the_others(self):
        escaped = gate._sqlite_uri_path("/tmp/a%b")
        self.assertIn("%25", escaped)
        self.assertNotIn("%2525", escaped)


class ABomPrefixedCodexTomlIsStillValidToml(unittest.TestCase):
    # A Windows editor or PowerShell's default encoding can prepend a UTF-8
    # BOM to config.toml. tomllib.loads sees the raw bytes only after this
    # module's own decode, so the BOM must already be gone by then.
    def test_codex_hooks_flag_update_reads_a_bom_prefixed_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_bytes(b"\xef\xbb\xbf" + b'[other]\nkey = "value"\n')
            updated = gate.codex_hooks_flag_update(str(path))
            self.assertIsNotNone(updated)
            self.assertIn(b'key = "value"', updated)

    def test_codex_trust_state_reads_a_bom_prefixed_toml(self):
        with tempfile.TemporaryDirectory() as temporary:
            hooks_path = Path(temporary) / "hooks.json"
            ours = {"hooks": [{"command": f"...{gate.HOOK_NAME}..."}]}
            hooks_path.write_text(json.dumps({"hooks": {"PreToolUse": [ours]}}))
            codex_toml = Path(temporary) / "config.toml"
            # No matching trusted_hash entry: BOM-prefixed but otherwise-valid
            # TOML must parse (not raise) and yield "needs_review", never a
            # TOMLDecodeError from the leading BOM.
            codex_toml.write_bytes(b"\xef\xbb\xbf" + b'[hooks]\n')
            self.assertEqual(gate.codex_trust_state(str(codex_toml), str(hooks_path)), "needs_review")


class TheTrustStateKeyMatchesCodexsOwnCodexHomeResolution(unittest.TestCase):
    """codex-rs canonicalizes CODEX_HOME (symlinks, Windows on-disk casing) only
    when the CODEX_HOME environment variable is set (utils/home-dir/src/lib.rs::
    find_codex_home); the default ``~/.codex`` gets no resolution at all before
    it is used to build a trust-state key (hooks/src/engine/discovery.rs). This
    module's own key must track that exact branch, or a real trust decision
    never shows as recorded because the two sides spell the same file two
    different ways.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        real_dir = Path(self.temp.name) / "real"
        real_dir.mkdir()
        self.link_dir = Path(self.temp.name) / "link"
        self.link_dir.symlink_to(real_dir)
        self.hooks_path = self.link_dir / "hooks.json"
        ours = {"hooks": [{"command": f"...{gate.HOOK_NAME}..."}]}
        self.hooks_path.write_text(json.dumps({"hooks": {"PreToolUse": [ours]}}))
        self.codex_toml = self.link_dir / "config.toml"

    def _write_state_for_key(self, key):
        escaped = key.replace("\\", "\\\\").replace('"', '\\"')
        self.codex_toml.write_text(f'[hooks.state."{escaped}"]\ntrusted_hash = "abc"\n')

    def test_with_codex_home_unset_the_key_is_not_resolved_through_the_symlink(self):
        # Codex's default ~/.codex branch applies no canonicalization; the key
        # it writes names the path as configured, symlink and all.
        self._write_state_for_key(f"{self.hooks_path}:pre_tool_use:0:0")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_HOME", None)
            self.assertEqual(gate.codex_trust_state(str(self.codex_toml), str(self.hooks_path)),
                             "recorded")

    def test_with_codex_home_unset_a_realpath_style_key_does_not_match(self):
        # The bug this guards against: unconditionally resolving through the
        # symlink would look for a key Codex never writes in this branch.
        self._write_state_for_key(f"{os.path.realpath(self.hooks_path)}:pre_tool_use:0:0")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_HOME", None)
            self.assertEqual(gate.codex_trust_state(str(self.codex_toml), str(self.hooks_path)),
                             "needs_review")

    def test_with_codex_home_set_the_key_is_resolved_through_the_symlink(self):
        # Codex calls std::fs::canonicalize on an explicit CODEX_HOME.
        self._write_state_for_key(f"{os.path.realpath(self.hooks_path)}:pre_tool_use:0:0")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.link_dir)}):
            self.assertEqual(gate.codex_trust_state(str(self.codex_toml), str(self.hooks_path)),
                             "recorded")

    def test_with_codex_home_set_the_unresolved_symlink_style_key_does_not_match(self):
        self._write_state_for_key(f"{self.hooks_path}:pre_tool_use:0:0")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.link_dir)}):
            self.assertEqual(gate.codex_trust_state(str(self.codex_toml), str(self.hooks_path)),
                             "needs_review")


# ------------------------------------------------------------ path identity


class ReceiptPathCaseFoldingTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX case semantics")
    def test_case_is_significant_on_posix(self):
        self.assertFalse(gate._same_path("/tmp/App.log", "/tmp/app.log"))

    @unittest.skipUnless(os.name == "nt", "Windows case semantics")
    def test_case_is_not_significant_on_windows(self):
        self.assertTrue(gate._same_path(r"C:\repo\App.log", r"C:\repo\app.log"))
        self.assertTrue(gate._same_path("C:/repo/App.log", r"C:\repo\App.log"))


class RecordEventReservedFieldTests(unittest.TestCase):
    """Reserved ledger fields cannot be overwritten by decision metadata."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        (self.state / "routing").mkdir(parents=True)

    def _events(self):
        ledger = os.path.join(gate.receipt_dir(str(self.state)), gate.EVENT_LEDGER)
        with open(ledger, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_a_colliding_extra_key_does_not_overwrite_the_reserved_field(self):
        decision = gate.Decision(
            "deny", "gate_auto_decision_failed", "test", ("repo",), logged=True,
            extra={"code": "hijacked", "at": 999, "client": "hijacked-client",
                  "elapsed_ms": 85})
        gate.record_event(str(self.state), "codex", "Bash", decision, clock=lambda: 12345.0)
        event = self._events()[0]
        self.assertEqual(event["code"], "gate_auto_decision_failed")
        self.assertEqual(event["client"], "codex")
        self.assertEqual(event["at"], 12345.0)
        self.assertEqual(event["elapsed_ms"], 85)


class HookArgumentsTests(GateCase):
    def write_config(self):
        config = self.base / "orchestration.json"
        config.write_text(json.dumps({"state_root": str(self.state), "gate_mode": "routing",
                                      "capacity_db": str(self.state / "capacity.sqlite3")}), encoding="utf-8")
        return config

    def test_no_event_flag_still_defaults_to_pretooluse(self):
        config = self.write_config()
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "claude",
             "--config", str(config)],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest -q"},
                              "cwd": str(self.repo)}).encode(),
            capture_output=True, timeout=60, env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(completed.returncode, 0, completed.stderr)
        out = json.loads(completed.stdout)
        self.assertIsInstance(out, dict)

    def test_an_argparse_failure_without_the_event_flag_still_denies(self):
        # The companion case: the same malformed call with no --event at all
        # (or --event PreToolUse) must keep denying exactly as before.
        completed = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", "nobody",
             "--config", str(self.write_config())],
            input=b"{}", capture_output=True, timeout=60,
            env={**{k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(completed.returncode, 0, completed.stderr)
        out = json.loads(completed.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")


class ProtectedDenialExplainsItself(unittest.TestCase):
    """A gate_state_protected denial names the path that matched and whether
    it is under the protected root or a parent of it, so the five harmless
    commands refused on 2026-10-17 (reads and writes that only mentioned a
    protected folder) could have been corrected on the first try. The
    decision is unchanged; only the reason text grows."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.repo = self.base / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.home = self.base / "home"
        self.home.mkdir()
        self.database = str(self.base / "capacity.sqlite3")
        self.clock = lambda: 1000.0
        self.protected = gate.protected_paths(str(self.state), str(self.base / "cfg.json"),
                                              str(self.home), self.database)

    def judge(self, tool, tool_input):
        return gate.judge("claude", tool, tool_input, str(self.repo), state_root=str(self.state),
                          clock=self.clock, protected=self.protected)

    def test_a_write_under_the_state_names_the_file_and_the_root(self):
        forged = gate.receipt_path(str(self.state), str(self.repo))
        decision = self.judge("Bash", {"command": f"echo x > {forged}"})
        self.assertEqual(decision.code, "gate_state_protected")
        self.assertIn("nothing may write them through this client. Matched: ", decision.reason)
        self.assertIn(os.path.basename(forged) + " is under ", decision.reason)
        self.assertIn(os.sep + "state", decision.reason)

    def test_a_tree_verb_over_a_parent_says_so(self):
        decision = self.judge("Bash", {"command": f"rm -rf {self.base}"})
        self.assertEqual(decision.code, "gate_state_protected")
        self.assertIn(" is a parent folder of protected state", decision.reason)
        # The command named only the parent; the reason must not reveal what lies below it.
        self.assertNotIn(str(self.state), decision.reason)
        self.assertNotIn(self.database, decision.reason)

    def test_an_edit_names_the_file(self):
        settings = os.path.join(str(self.home), ".claude", "settings.json")
        decision = self.judge("Edit", {"file_path": settings})
        self.assertEqual(decision.code, "gate_state_protected")
        self.assertIn("settings.json is under ", decision.reason)

    def test_at_most_three_matches_are_shown(self):
        targets = [os.path.join(str(self.state), f"file{i}.json") for i in range(5)]
        decision = self.judge("Bash", {"command": "touch " + " ".join(targets)})
        self.assertEqual(decision.code, "gate_state_protected")
        self.assertEqual(decision.reason.count(" is under "), 3)
        self.assertIn("; and 2 more", decision.reason)


if __name__ == "__main__":
    unittest.main()
