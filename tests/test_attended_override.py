"""The hook's host environment is read afresh, without a durable grant."""
import json
import os
import subprocess
import sqlite3
import sys
import time
import unittest
from unittest import mock

from test_automatic_gate import AutoCase
from agent_bridge.capacity_router import StageRouter
from agent_bridge.orchestration import autoroute, gate
from agent_bridge.orchestration.capacity_feed import FEED_SOURCE
from agent_bridge.execution import claude_task, codex_task


@unittest.skipUnless(sys.platform == "darwin", "the gate recognises an attended app only on a Mac")
class AttendedOverride(AutoCase):
    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_hook(self, client, payload, *args, timeout_is_host_limit=True):
        # The subprocess has a deterministic, injected process table.
        env = {k: v for k, v in os.environ.items()
               if k not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED")}
        for key in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED"):
            if key in os.environ:
                env[key] = os.environ[key]
        env.update(HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"), PYTHONPATH=str(__import__("test_automatic_gate").ROOT / "src"))
        program = """import os, sys
from unittest import mock
from agent_bridge.orchestration import gate
client = sys.argv[1]
app = '/Applications/Claude.app/Contents/MacOS/Claude' if client == 'claude' else '/Applications/ChatGPT.app/Contents/MacOS/ChatGPT'
def lookup(pid):
    if pid == os.getpid(): return ('/usr/bin/python3', 100)
    if pid == 100: return ((app.rsplit('/Contents/', 1)[0] + '/Contents/MacOS/codex') if client == 'codex' else '/some/path/claude', 101)
    if pid == 101: return (app, 1)
    raise ValueError('unknown process')
with mock.patch.object(gate.sys, 'platform', 'darwin'), mock.patch.object(gate, '_process_parent', lookup), mock.patch.object(gate, '_app_main', return_value=app):
    sys.exit(gate.main(sys.argv[2:]))
"""
        result = subprocess.run([sys.executable, '-c', program, client, '--client', client,
                                 '--config', str(self.config), *args], input=json.dumps(payload).encode(),
                                capture_output=True, timeout=120, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def policy(self, **extra):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient",
                          "allowed_routes": ["claude", "codex"]}}, prefer=["claude"], **extra)

    def test_attended_is_stateless_and_does_not_change_capacity(self):
        self.policy()
        self.observe("claude", False, source=FEED_SOURCE)
        self.observe("codex")
        before = StageRouter(str(self.db)).capacity_rows()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, clear=False):
            self.assertAllowed(self.hook("claude", self.repo))
        self.assertEqual(StageRouter(str(self.db)).capacity_rows(), before)
        self.assertEqual(StageRouter(str(self.db)).report()["states"].get("owned", 0), 0)
        events = [json.loads(line) for line in (self.state / "routing" / gate.EVENT_LEDGER).read_text().splitlines()]
        self.assertEqual([x["code"] for x in events], ["own_ceiling_override_attended"])
        self.assertEqual(events[0]["entry_point"], "claude-desktop")
        self.assertEqual(set(events[0]), {"at", "client", "permission", "code", "item_id", "stage", "owner_route", "entry_point"})
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, clear=False):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")

    def test_unattended_values_and_marker(self):
        for value in ("", "sdk-cli", "unknown"):
            with self.subTest(value=value):
                self.tearDown(); self.setUp()
                self.policy(); self.observe("claude", False, source=FEED_SOURCE); self.observe("codex")
                with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": value}, clear=False):
                    self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        self.tearDown(); self.setUp()
        self.policy(); self.observe("claude", False, source=FEED_SOURCE); self.observe("codex")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "AGENT_BRIDGE_UNATTENDED": "1"}):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")

    def test_other_refusal_and_policy_disallow(self):
        self.policy(); self.observe("claude", False, source="operator:refused"); self.observe("codex")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        self.tearDown(); self.setUp()
        self.write_policy({str(self.repo): {"classification": "client_derived", "allowed_routes": ["codex"]}})
        self.observe("claude", False, source=FEED_SOURCE)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertDenied(self.hook("claude", self.repo), "gate_own_route_refused")

    def test_config_validation_and_worker_marker(self):
        for invalid in (["x"] * 17, [1], "claude-desktop", [""]):
            with self.assertRaisesRegex(autoroute.PolicyError, "attended_apps"):
                autoroute.parse_policy({"version": 1, "attended_apps": {"claude": invalid}})
        with self.assertRaisesRegex(autoroute.PolicyError, r"attended_apps.unknown"):
            autoroute.parse_policy({"version": 1, "attended_apps": {"unknown": []}})
        for invalid in ([], {"unknown": []}, {"codex": ["/" + "x" * 1025 + ".app"]},
                        {"claude": ["/tmp/../Bad.app"]}):
            with self.assertRaisesRegex(autoroute.PolicyError, "attended_apps"):
                autoroute.parse_policy({"version": 1, "attended_apps": invalid})
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertEqual(claude_task._env()["AGENT_BRIDGE_UNATTENDED"], "1")
            self.assertEqual(codex_task._env()["AGENT_BRIDGE_UNATTENDED"], "1")

    def test_bad_app_allowlist_names_the_key_in_the_refusal(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient"}},
                          attended_apps={"claude": [1]})
        reason = self.assertDenied(self.hook("claude", self.repo), "gate_auto_decision_failed")
        self.assertIn("attended_apps.claude", reason)

    def test_unknown_app_key_is_named_in_autodecide_refusal(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient"}},
                          attended_apps={"claude": ["/Applications/Claude.app"], "cursor": []})
        reason = self.assertDenied(self.hook("claude", self.repo), "gate_auto_decision_failed")
        self.assertIn("cursor", reason)

    def test_free_checks_skip_capacity_report(self):
        self.policy()
        self.observe("claude", False, source=FEED_SOURCE)
        for platform, apps in (("linux", None), ("darwin", {"claude": []})):
            if apps is not None:
                self.policy(attended_apps=apps)
            with self.subTest(platform=platform), mock.patch.object(gate.sys, "platform", platform), \
                 mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(StageRouter, "report") as report:
                self.assertIsNone(gate._attended_ceiling_override(
                    "claude", str(self.repo), "implementation", str(self.state), str(self.db), time.time()))
                report.assert_not_called()

    def test_held_receipt_uses_successful_override_retry(self):
        self.policy()
        decide = gate.automatic_decider("claude", str(self.state), str(self.db))
        def edit():
            return gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")}, str(self.repo),
                              state_root=str(self.state), capacity_db=str(self.db), decide=decide)
        self.assertEqual(edit().permission, "allow")
        with mock.patch.object(gate.sys, "platform", "darwin"), \
             mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
             mock.patch.object(gate, "_attended_ceiling_override", side_effect=[sqlite3.OperationalError("locked"),
                 gate.Decision("allow", "own_ceiling_override_attended", "attended")]) as override:
            self.assertEqual(edit().code, "own_ceiling_override_attended")
            self.assertEqual(override.call_count, 2)

    def test_codex_allowlist_wiring_and_client_derived(self):
        self.write_policy({str(self.repo): {"classification": "client_derived", "allowed_routes": ["codex"]}})
        self.assertEqual(autoroute.parse_policy({"version": 1}).attended_apps["codex"],
                         ("/Applications/ChatGPT.app",))
        self.observe("codex", False, source=FEED_SOURCE)
        with mock.patch.dict(os.environ, {}):
            self.assertAllowed(self.hook("codex", self.repo))
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_UNATTENDED": "1"}):
            self.assertDenied(self.hook("codex", self.repo), "gate_own_route_refused")

    def test_returned_worktree_commands(self):
        worktree = self.home / ".codex-bridge" / "tasks" / "completed" / "worktree"
        worktree.parent.mkdir(parents=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "base"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-qb", "returned", str(worktree)],
                       check=True, capture_output=True)
        self.assertTrue((worktree / ".git").is_file())
        self.write_policy({str(worktree): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}},
                          prefer=["codex"], declared_available=["codex"])
        self.observe("claude", False, source=FEED_SOURCE)
        self.observe("codex")
        def call(command):
            return self.run_hook("claude", {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(worktree)})
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertAllowed(call("git commit -m result"))
            self.assertAllowed(call("python3 -m unittest"))
            self.assertAllowed(call("git status"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            reason = self.assertDenied(call("git commit -m result"), "gate_own_route_refused")
            self.assertIn("until", reason)
            self.assertAllowed(call("python3 -m unittest"))
            self.assertAllowed(call("git status"))
        self.assertEqual(StageRouter(str(self.db)).report()["states"].get("owned", 0), 0)

    def test_policy_preference_still_routes_peer_and_live_handoff_is_respected(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}},
                          prefer=["codex"], declared_available=["codex"])
        self.observe("claude", False, source=FEED_SOURCE)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")

    def test_missing_entrypoint(self):
        self.policy(); self.observe("claude", False, source=FEED_SOURCE); self.observe("codex")
        env = dict(os.environ); env.pop("CLAUDE_CODE_ENTRYPOINT", None); env.pop("AGENT_BRIDGE_UNATTENDED", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")

    def test_attendance_does_not_take_a_live_handoff_back(self):
        self.policy(); self.observe("claude", False, source=FEED_SOURCE); self.observe("codex")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        receipt = self.receipt_for(self.repo)
        router = StageRouter(str(self.db))
        before = router.get(receipt["item_id"], receipt["stage"])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}):
            self.assertDenied(self.hook("claude", self.repo), "routed_elsewhere")
        self.assertEqual(router.get(receipt["item_id"], receipt["stage"]), before)

    def test_k8_no_database_is_created_by_attended_check(self):
        self.policy()
        with mock.patch.object(gate, "_attended", return_value="claude-desktop"):
            self.assertIsNone(gate._attended_ceiling_override(
                "claude", str(self.repo), "implementation", str(self.state), str(self.db), time.time()))
        self.assertFalse(self.db.exists())

    def test_attestation_runs_only_for_over_ceiling_row(self):
        self.policy()
        self.observe("claude", True)
        with mock.patch.object(gate, "_attended") as attest:
            self.assertIsNone(gate._attended_ceiling_override(
                "claude", str(self.repo), "implementation", str(self.state), str(self.db), time.time()))
        attest.assert_not_called()

    def test_k9_attended_stage_error_uses_normal_retry_and_deny(self):
        self.policy()
        self.observe("claude", False, source=FEED_SOURCE)
        with mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
             mock.patch("agent_bridge.orchestration.autodecide.scan_generations",
                        side_effect=sqlite3.OperationalError("locked")) as scan:
            result = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                                str(self.repo), state_root=str(self.state), capacity_db=str(self.db),
                                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
        self.assertEqual(result.code, "gate_auto_decision_failed")
        self.assertGreaterEqual(scan.call_count, 3)

    def test_d9_held_receipt_override_failure_and_marker(self):
        self.policy()
        decide = gate.automatic_decider("claude", str(self.state), str(self.db))
        def edit():
            return gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                              str(self.repo), state_root=str(self.state), capacity_db=str(self.db), decide=decide)
        self.assertEqual(edit().permission, "allow")
        for marker in (False, True):
            with self.subTest(marker=marker), mock.patch.object(gate.sys, "platform", "darwin"), \
                 mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
                 mock.patch.dict(os.environ, {"AGENT_BRIDGE_UNATTENDED": ""} if marker else {}, clear=True):
                if marker:
                    with mock.patch.object(StageRouter, "report", side_effect=AssertionError("capacity read")) as report:
                        self.assertEqual(edit().code, "routing_receipt_valid")
                        report.assert_not_called()
                else:
                    capacity = StageRouter(str(self.db), read_only=True).report()
                    with mock.patch.object(StageRouter, "report", side_effect=[sqlite3.OperationalError("database is locked"), capacity]) as report:
                        self.assertEqual(edit().code, "routing_receipt_valid")
                        self.assertEqual(report.call_count, 2)
                    with mock.patch.object(gate, "_attended_ceiling_override", side_effect=sqlite3.DatabaseError("corrupt")):
                        self.assertEqual(edit().code, "routing_receipt_valid")

    def test_d9_unreadable_and_old_schema_keep_receipt_codes(self):
        self.policy()
        decide = gate.automatic_decider("claude", str(self.state), str(self.db))
        def edit(clock=time.time):
            return gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")}, str(self.repo),
                              state_root=str(self.state), capacity_db=str(self.db), decide=decide, clock=clock)
        self.assertEqual(edit().permission, "allow")
        from agent_bridge import store
        receipt = self.receipt_for(self.repo)
        store.atomic_write_json(gate.receipt_path(str(self.state), str(self.repo)),
                                {**receipt, "automatic": False})
        original_db = self.db.read_bytes()
        self.db.write_bytes(b"not a sqlite database")
        for marker in (False, True):
            with self.subTest(marker=marker), mock.patch.object(gate.sys, "platform", "darwin"), \
                 mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
                 mock.patch.dict(os.environ, {"AGENT_BRIDGE_UNATTENDED": "1"} if marker else {}, clear=True):
                self.assertEqual(edit().code, "stage_db_unavailable")
                self.assertEqual(edit(clock=lambda: time.time() + 100000).code, "routing_receipt_expired")
        self.db.write_bytes(original_db)
        self.observe("claude", False, source=FEED_SOURCE)
        self.observe("codex")
        with sqlite3.connect(self.db) as db:
            db.execute("ALTER TABLE stages DROP COLUMN archived_at")
        for marker in (False, True):
            with self.subTest(old_schema_marker=marker), mock.patch.object(gate.sys, "platform", "darwin"), \
                 mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
                 mock.patch.dict(os.environ, {"AGENT_BRIDGE_UNATTENDED": "1"} if marker else {}, clear=True):
                original_report = StageRouter.report
                with mock.patch.object(gate, "_attended_ceiling_override", wraps=gate._attended_ceiling_override) as override, \
                     mock.patch.object(StageRouter, "report", autospec=True, side_effect=original_report) as report:
                    self.assertEqual(edit().code, "routing_receipt_valid")
                    self.assertGreaterEqual(override.call_count, 1)
                    if not marker:
                        self.assertGreaterEqual(report.call_count, 1)

    def test_reconciliation_required_blocks_attended_override(self):
        self.policy()
        self.observe("claude", False, source=FEED_SOURCE)
        with mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
             mock.patch("agent_bridge.orchestration.autodecide.scan_generations",
                        return_value=[("implementation", {"archived_at": None, "state": "reconcile_required"})]):
            self.assertIsNone(gate._attended_ceiling_override(
                "claude", str(self.repo), "implementation", str(self.state), str(self.db), time.time()))


class ProcessAttestation(unittest.TestCase):
    claude = "/Users/example/Library/Application Support/Claude/claude-code/v/hash/claude.app/Contents/MacOS/claude"
    claude_app = "/Applications/Claude.app"
    codex_app = "/Applications/ChatGPT.app"
    code_app = "/Applications/Visual Studio Code.app"

    def setUp(self):
        main = lambda app: app + "/Contents/MacOS/" + os.path.basename(app)[:-4]
        patcher = mock.patch.object(gate, "_app_main", side_effect=main)
        patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, paths, client="claude", entry="claude-desktop", apps=None):
        table = {10 + i: (path, 11 + i if i < len(paths) - 1 else 1)
                 for i, path in enumerate(paths)}
        lookup = mock.Mock(side_effect=table.__getitem__)
        with mock.patch.object(gate.sys, "platform", "darwin"), mock.patch.object(gate.os, "getpid", return_value=10), mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": entry}, clear=True):
            result = gate._attended(client, autoroute.parse_policy({"version": 1, **({"attended_apps": apps} if apps is not None else {})}), lookup=lookup)
        self.assertNotIn(mock.call(1), lookup.call_args_list)
        return result

    def test_observed_desktop_chains(self):
        hook = "/usr/bin/python3"
        main = self.claude_app + "/Contents/MacOS/Claude"
        disclaimer = self.claude_app + "/Contents/Helpers/disclaimer"
        self.assertEqual(self.check([hook, "/bin/zsh", self.claude, disclaimer, main]), "claude-desktop")
        codex = self.codex_app + "/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        helper = self.codex_app + "/Contents/Frameworks/Codex Framework.framework/Versions/v/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)"
        main = self.codex_app + "/Contents/MacOS/ChatGPT"
        for chain in ([hook, codex, main], [hook, codex, helper, main],
                      [hook, self.codex_app + "/Contents/Resources/codex-cli/bin/codex-code-mode-host", codex, helper, main]):
            self.assertEqual(self.check(chain, "codex"), "codex-desktop")

    def test_d1_in_bundle_launchers_and_nested_hosts(self):
        hook = "/usr/bin/python3"
        main = self.claude_app + "/Contents/MacOS/Claude"
        disclaimer = self.claude_app + "/Contents/Helpers/disclaimer"
        for tail in ([disclaimer, "/bin/zsh"], [disclaimer, "/bin/zsh", self.claude, disclaimer, main]):
            self.assertIsNone(self.check([hook, self.claude] + tail))
        codex = self.codex_app + "/Contents/MacOS/codex"
        code_host = self.codex_app + "/Contents/MacOS/codex-code-mode-host"
        node = self.codex_app + "/Contents/Resources/cua_node/bin/node"
        self.assertIsNone(self.check([hook, codex, node, "/bin/zsh", self.codex_app + "/Contents/MacOS/ChatGPT"], "codex"))
        for nested in ("/Users/example/.local/share/claude/versions/2.1.332", "/tmp/link", "/tmp/copy"):
            self.assertIsNone(self.check([hook, nested, self.claude, disclaimer, main]))
        for middle in ([], ["/bin/zsh"]):
            self.assertIsNone(self.check([hook, codex] + middle + [code_host, codex, self.codex_app + "/Contents/MacOS/ChatGPT"], "codex"))
        self.assertIsNone(self.check([hook, self.claude]))
        self.assertIsNone(self.check([hook, self.claude, main, "/bin/zsh"]))

    def test_d1_renamed_versioned_host(self):
        self.assertIsNone(self.check(["/usr/bin/python3", "/Users/example/.local/share/claude/versions/2.1.332", self.claude, self.claude_app + "/Contents/MacOS/Claude"]))

    def test_d1_renamed_symlink_host(self):
        self.assertIsNone(self.check(["/usr/bin/python3", "/tmp/link", self.claude, self.claude_app + "/Contents/MacOS/Claude"]))

    def test_d1_renamed_copy_host(self):
        self.assertIsNone(self.check(["/usr/bin/python3", "/tmp/copy", self.claude, self.claude_app + "/Contents/MacOS/Claude"]))

    def test_d1_nested_identical_kernel_hosts_are_rejected(self):
        self.assertIsNone(self.check(["/usr/bin/python3", self.claude, self.claude, self.claude_app + "/Contents/MacOS/Claude"]))

    def test_d1_loop_and_depth_limit(self):
        policy = autoroute.parse_policy({"version": 1})
        lookup = mock.Mock(side_effect=lambda pid: ("/usr/bin/python3", 10) if pid == 10 else ("/bin/zsh", pid + 1))
        with mock.patch.object(gate.sys, "platform", "darwin"), mock.patch.object(gate.os, "getpid", return_value=10), mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, clear=True):
            self.assertIsNone(gate._attended("claude", policy, lookup=lookup))
            lookup.side_effect = lambda pid: ("/bin/zsh", pid + 1)
            self.assertIsNone(gate._attended("claude", policy, lookup=lookup))
        self.assertEqual(lookup.call_count, 33)

    def test_d1_shell_ancestor_is_rejected(self):
        # The fake process's argv[0] can say an app path; lookup exposes only /bin/bash.
        self.assertIsNone(self.check(["/usr/bin/python3", self.claude, "/bin/bash", self.claude_app + "/Contents/MacOS/Claude"]))

    def test_d8_vscode_extension_terminal_and_task(self):
        helper = self.code_app + "/Contents/Frameworks/Code Helper.app/Contents/MacOS/Code Helper"
        main = self.code_app + "/Contents/MacOS/Electron"
        with mock.patch.object(gate, "_app_main", return_value=main):
            self.assertEqual(self.check(["/usr/bin/python3", self.claude, helper, main], entry="claude-vscode", apps={"claude": [self.code_app]}), "claude-vscode")
            for shell in ("/bin/zsh", "/bin/bash"):
                self.assertIsNone(self.check(["/usr/bin/python3", self.claude, shell, helper, main], entry="claude-vscode", apps={"claude": [self.code_app]}))

    def test_d1_r1_stale_kernel_path_is_not_resolved(self):
        stale = "/tmp/stale/Contents/MacOS/Claude"
        with mock.patch.object(gate.os.path, "realpath", side_effect=lambda p: p.replace("/tmp/stale", self.claude_app)):
            self.assertIsNone(self.check(["/usr/bin/python3", self.claude, stale]))

    def test_d1_r2_codex_host_bundle_required(self):
        main = self.codex_app + "/Contents/MacOS/ChatGPT"
        codex = self.codex_app + "/Contents/MacOS/codex"
        host = self.codex_app + "/Contents/Resources/codex-code-mode-host"
        for launcher in ([], ["/bin/sh"]):
            self.assertIsNone(self.check(["/usr/bin/python3"] + launcher + ["/tmp/codex-code-mode-host", codex, main], "codex"))
        self.assertEqual(self.check(["/usr/bin/python3", host, codex, main], "codex"), "codex-desktop")
        self.assertIsNone(self.check(["/usr/bin/python3", codex, codex, main], "codex"))

    def test_d1_r3_vscode_default_and_pairing(self):
        self.assertEqual(autoroute.parse_policy({"version": 1}).attended_apps["claude"], (self.claude_app,))
        main = self.code_app + "/Contents/MacOS/Visual Studio Code"
        chain = ["/usr/bin/python3", self.claude, main]
        self.assertIsNone(self.check(chain, entry="claude-vscode"))
        self.assertEqual(self.check(["/usr/bin/python3", self.claude, self.claude_app + "/Contents/MacOS/Claude"]), "claude-desktop")
        self.assertIsNone(self.check(["/usr/bin/python3", self.claude, self.claude_app + "/Contents/MacOS/Claude"], entry="claude-vscode", apps={"claude": [self.claude_app]}))
        self.assertIsNone(self.check(chain, entry="claude-desktop", apps={"claude": [self.code_app]}))

    def test_exact_launcher_and_worker_are_rejected(self):
        main = self.claude_app + "/Contents/MacOS/Claude"
        for path in ("/tmp/sh", "/tmp/bash", "/opt/bridge-worker"):
            self.assertIsNone(self.check(["/usr/bin/python3", path, self.claude, main]))

    def test_raw_kernel_paths_reject_dot_and_empty_segments(self):
        main = self.codex_app + "/Contents/MacOS/ChatGPT"
        for host in (self.codex_app + "/../evil/codex", self.codex_app + "//codex", self.codex_app + "/./codex"):
            self.assertIsNone(self.check(["/usr/bin/python3", host, main], "codex"))

    def test_worker_above_host_is_rejected(self):
        main = self.claude_app + "/Contents/MacOS/Claude"
        self.assertIsNone(self.check(["/usr/bin/python3", self.claude, "/opt/bridge-worker", main]))

    def test_d1_lookup_errors_after_host_fail_closed(self):
        lookup = mock.Mock(side_effect=[("/usr/bin/python3", 11), (self.claude, 12), OSError("failure")])
        with mock.patch.object(gate.sys, "platform", "darwin"), mock.patch.object(gate.os, "getpid", return_value=10), mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "claude-desktop"}, clear=True):
            self.assertIsNone(gate._attended("claude", autoroute.parse_policy({"version": 1}), lookup=lookup))
        self.assertEqual(lookup.call_count, 3)


class ReturnedWorktreeRegression(AutoCase):
    def test_ovr_d3_owned_stage_and_reads_follow_normal_routing(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient",
                          "allowed_routes": ["claude", "codex"]}}, prefer=["claude"])
        decide = gate.automatic_decider("claude", str(self.state), str(self.db))
        def edit():
            return gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                              str(self.repo), state_root=str(self.state), capacity_db=str(self.db), decide=decide)
        with mock.patch.object(gate, "_returned_job_worktree", side_effect=lambda path: ".codex-bridge/tasks/job/worktree" in path), mock.patch.dict(os.environ, {"AGENT_BRIDGE_UNATTENDED": "1"}):
            self.assertEqual(edit().permission, "allow")
            self.observe("claude", False, source=FEED_SOURCE)
            self.observe("codex")
            self.assertEqual(edit().permission, "allow")
            read = gate.judge("claude", "Bash", {"command": "git status"}, str(self.repo),
                              state_root=str(self.state), capacity_db=str(self.db), decide=decide)
            self.assertEqual(read.permission, "allow")
            self.assertEqual(read.code, "shell_read_only_heuristic")
            unrelated = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                                   str(self.home / ".codex-bridge/tasks/job/worktree"),
                                   state_root=str(self.state), capacity_db=str(self.db), decide=decide)
            self.assertEqual(unrelated.permission, "allow")

    def test_k10_returned_worktree_checks_target_repo(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}},
                          prefer=["codex"], declared_available=["codex"])
        self.observe("claude", False, source=FEED_SOURCE)
        self.observe("codex")
        with mock.patch.object(gate.sys, "platform", "darwin"), \
             mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
             mock.patch.object(gate, "_returned_job_worktree", side_effect=lambda path: path == str(self.repo)) as returned:
            result = gate._attended_ceiling_override("claude", str(self.repo), "implementation", str(self.state), str(self.db), time.time())
        self.assertIsNotNone(result)
        returned.assert_called_once_with(str(self.repo))

    def test_k10_judge_passes_target_repo_not_cwd(self):
        self.write_policy({str(self.repo): {"classification": "internal_nonclient", "allowed_routes": ["claude", "codex"]}},
                          prefer=["codex"], declared_available=["codex"])
        self.observe("claude", False, source=FEED_SOURCE)
        self.observe("codex")
        with mock.patch.object(gate.sys, "platform", "darwin"), \
             mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(gate, "_attended", return_value="claude-desktop"), \
             mock.patch.object(gate, "_returned_job_worktree", side_effect=lambda path: path == os.path.realpath(self.repo)) as returned, \
             mock.patch.object(autoroute, "decide", return_value=__import__("types").SimpleNamespace(route="codex")):
            result = gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")}, str(self.home),
                                state_root=str(self.state), capacity_db=str(self.db),
                                decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
        self.assertEqual(result.code, "own_ceiling_override_attended", repr((result, returned.call_args_list)))
        returned.assert_called_once_with(os.path.realpath(self.repo))

    def test_ovr_d3_state_exceptions_keep_the_original_error_path(self):
        for error in (sqlite3.OperationalError("locked"), RuntimeError("bad state")):
            with self.subTest(error=type(error).__name__), \
                 mock.patch.object(gate, "read_receipt", side_effect=error):
                with self.assertRaises(type(error)):
                    gate.judge("claude", "Edit", {"file_path": str(self.repo / "app.py")},
                               str(self.repo), state_root=str(self.state), capacity_db=str(self.db),
                               decide=gate.automatic_decider("claude", str(self.state), str(self.db)))
