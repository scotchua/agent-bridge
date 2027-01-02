"""The guided setup, offline.

Programs, sign-ins and the live check are stand-ins. Staging, the evidence
check and the final step are the real ones, in a throwaway home.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.errors import BrokerError, ErrorCategory  # noqa: E402
from agent_bridge import (broker, config, drift, easy_setup, health, mcp_server, onboard, operator_settings, packaged,  # noqa: E402
                          preflight, python_runtime, restart_worker, send_binding, setup_cmd, store)
from agent_bridge.backends import claude_backend, gemini_backend  # noqa: E402
from agent_bridge.execution import claude_config, claude_task, codex_task, verify_policy  # noqa: E402
from agent_bridge.orchestration import delegation, delegation_verify, execution_worker, gate  # noqa: E402
from agent_bridge.orchestration import server as orchestration_server  # noqa: E402

QUESTION = "Do you also want to use Google's Gemini?"
BACKGROUND_QUESTION = "Do you also want Claude and Codex to do work for each other in the background?"
USES_PLAN = setup_cmd.uses_plan
SCHEDULE_LAUNCHCTL = drift._schedule_launchctl


def evidence(candidate, profile=setup_cmd.SHORT_CANARY_PROFILE):
    """What a complete passing live check writes."""
    peers = ("claude", "codex", "gemini") if candidate.peer_enabled("gemini") else ("claude", "codex")
    directions = [f"{source}->{target}" for source in peers for target in peers if source != target]
    rows, timeouts = [], []
    singles, conversations = setup_cmd.CANARY_REPEATS[profile]
    for direction in directions:
        good = {"direction": direction, "status": "complete", "contract_valid": True}
        rows += [{**good, "kind": f"one-turn {index}"} for index in range(1, singles + 1)]
        for n in range(1, conversations + 1):
            rows += [{**good, "kind": f"3-turn {n} t{turn}", "peer_session_id": f"{direction}{n}",
                      "session_id_as_intended": True} for turn in (1, 2, 3)]
        rows.append({**good, "kind": "schema-pressure", "acceptable": True})
        timeouts.append({"direction": direction, "status": "timed_out", "orphans": 0})
    counts = setup_cmd.canary_minimums(profile, len(directions))
    versions = {peer: candidate.peer(peer)["allowed_versions"] for peer in peers}
    return {"verdict": "PASS", "verification_profile": profile,
            "effective_config_sha256": config.effective_config_sha256(candidate.raw),
            "configured_versions": versions, "observed_versions": versions,
            "controls_requested": counts, "controls_executed": counts, "rows": rows, "timeouts": timeouts,
            "counts": {}}
REPO = config.REPO_ROOT


class Computer:
    """A made-up computer: what is installed, signed in, and what was run."""

    def __init__(self, test, *, programs=("claude", "codex"), signed=("claude", "codex"), windows=False):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.home = os.path.join(folder.name, "home")
        self.local = os.path.join(folder.name, "local.json")
        os.makedirs(self.home)
        self.programs, self.signed, self.paid = set(programs), set(signed), set()
        self.version, self.installs, self.check_passes, self.durable = "1.0", True, True, True
        self.plan_works = True
        self.ran, self.asked = [], []
        # The Gemini question is answered and recorded apart, so other replies keep their order.
        self.gemini_reply, self.gemini_asked = "", []
        self.background_reply, self.background_asked = "", []
        self.daily_reply, self.daily_asked = "n", []
        env = {"HOME": self.home, "USERPROFILE": self.home, "APPDATA": os.path.join(self.home, "roaming"),
               "OPENAI_API_KEY": "made-up", "ANTHROPIC_API_KEY": "made-up",
               **{name: "made-up" for name in gemini_backend.BANNED_GEMINI_ENV_KEYS}}
        for patch in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(easy_setup.shutil, "which", return_value="winget" if windows else None),
            mock.patch.object(easy_setup, "sys", mock.Mock(platform="win32" if windows else "linux",
                                                          executable=sys.executable)),
            mock.patch.object(setup_cmd, "find_all",
                              side_effect=lambda peer: ["/programs/" + peer] if peer in self.programs else []),
            mock.patch.object(setup_cmd, "is_durable", side_effect=lambda path: self.durable),
            mock.patch.object(setup_cmd, "version_of", side_effect=lambda path: self.version),
            mock.patch.object(setup_cmd, "claude_signed_in", side_effect=lambda *_: "claude" in self.signed),
            mock.patch.object(setup_cmd, "codex_signed_in", side_effect=lambda path, home: "codex" in self.signed),
            mock.patch.object(setup_cmd, "gemini_signed_in",
                              side_effect=lambda path, cfg: "gemini" in self.signed),
            mock.patch.object(setup_cmd, "uses_plan", side_effect=lambda peer, *_: peer not in self.paid),
            mock.patch.object(config, "local_config_path", return_value=self.local),
            mock.patch.object(drift, "_schedule_launchctl"),
            mock.patch.object(drift, "scheduled_baseline"),
        ):
            patch.start()
            test.addCleanup(patch.stop)
        for name in ("CODEX_HOME", "CODEX_JOB_RUNNER_STATE", "AGENT_BRIDGE_CONFIG", easy_setup.RESTARTED):
            os.environ.pop(name, None)

    def run(self, command, **kwargs):
        self.ran.append((command, kwargs))
        if "install" in command and self.installs:
            self.programs.add("claude" if "Anthropic.ClaudeCode" in command else "codex")
        if "login" in command:
            peer = "claude" if "auth" in command else os.path.basename(command[0])
            self.signed.add(peer)
            self.paid.discard(peer) if self.plan_works else None
        if "--out" in command and not self.check_passes:  # The real check starts by replacing the last result.
            store.atomic_write_json(command[command.index("--out") + 1], {"verdict": "INCOMPLETE"})
        if "--out" in command and self.check_passes:
            candidate = config.load_effective(command[command.index("--config") + 1])
            assert command[5:8] == ["--direction", "both", "--short"] and len(command) == 10, command
            assert command[1] == "-I", command  # Nothing left in PYTHONPATH can load.
            store.atomic_write_json(command[command.index("--out") + 1], evidence(candidate))
        return mock.Mock(returncode=0)

    def go(self, *replies):
        waiting = list(replies)
        self.ran.clear(), self.asked.clear()

        self.gemini_asked.clear()
        self.background_asked.clear()
        self.daily_asked.clear()

        def ask(question):
            if question.startswith(QUESTION):
                self.gemini_asked.append(question)
                return self.gemini_reply
            if question.startswith(BACKGROUND_QUESTION):
                self.background_asked.append(question)
                return self.background_reply
            if question.startswith("Check every night"):
                self.daily_asked.append(question)
                return self.daily_reply
            self.asked.append(question)
            return waiting.pop(0) if waiting else ""

        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.code = easy_setup.setup(self.home, ask, self.run)
        return shown.getvalue()

    def kinds(self):
        return ["install" if "install" in command else "login" if "login" in command
                else "check" if "--out" in command else "restart" for command, _ in self.ran]

    def codex_settings(self):
        path = onboard._paths(self.home)["codex_toml"]
        return tomllib.loads(Path(path).read_text(encoding="utf-8")) if os.path.exists(path) else {}

    def gemini_file(self):
        return Path(self.home, ".gemini", "config", "mcp_config.json")

    def gemini_servers(self):
        return json.loads(self.gemini_file().read_text(encoding="utf-8"))["mcpServers"]

    def settings(self):
        return json.loads(Path(self.local).read_text())

    def files(self):
        return {str(path.relative_to(self.home)): path.read_bytes()
                for path in Path(self.home).rglob("*") if path.is_file()}


@contextlib.contextmanager
def newer_copy(pc):
    """A download in a folder of its own, with no settings yet."""
    with tempfile.TemporaryDirectory() as other:
        other = os.path.realpath(other)
        Path(other, "setup_bridge.py").write_text("")
        first, settings = config.REPO_ROOT, os.path.join(other, "local.json")
        with mock.patch.object(config, "REPO_ROOT", other), mock.patch.object(
                config, "local_config_path",
                side_effect=lambda folder=None: pc.local if folder == first else settings):
            yield other


class BackgroundOffTheMacTests(unittest.TestCase):
    def test_background_work_is_never_asked_about(self):
        for system in ("linux", "win32"):
            with self.subTest(system=system):
                pc = Computer(self)
                easy_setup.sys.platform = system
                pc.background_reply = "y"
                pc.go()
                self.assertEqual(pc.background_asked, [])
                paths = onboard._paths(pc.home)
                for key in ("delegation_config", "launch_agent"):
                    self.assertFalse(os.path.lexists(paths[key]))


@unittest.skipIf(os.name == "nt", "background work is only on the Mac")
class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.pc = pc = Computer(self, signed=())
        self.claude_home = claude_config.canonical_config_path(pc.home)
        self.codex_home = Path(pc.home, ".agent-bridge", "codex-home")
        self.claude_login = self.token = self.active = False
        self.load_works = True
        self.reloading = False
        self.tools = Path("/Library/Developer/CommandLineTools")
        self.failed_directions = set()
        self.events, self.consultation_homes = [], []
        self.card, self.card_error = [], None
        self.claude_version = "2.1.333 (Claude Code)"
        self.card_list = [{"name": "agent-bridge-approvals", "source": "directory", "path": os.path.join(config.REPO_ROOT, "approval-card")}]
        self.paths = onboard._paths(pc.home)
        pc.background_reply = "y"
        easy_setup.sys.platform = "darwin"
        self.clock = 0.0
        for patch in (
            mock.patch.object(easy_setup, "time", SimpleNamespace(
                **{**vars(time), "monotonic": lambda: self.clock, "sleep": self.sleep})),
            mock.patch.object(onboard, "sys", mock.Mock(wraps=sys, platform="darwin", executable=sys.executable)),
            mock.patch.object(delegation, "sys", mock.Mock(wraps=sys, platform="darwin", executable=sys.executable)),
            mock.patch.object(delegation, "os", SimpleNamespace(**{**vars(os), "getuid": lambda: 1000})),
            mock.patch.object(delegation, "_launchctl", side_effect=self.launchctl),
            mock.patch.object(delegation_verify, "run", side_effect=self.verify),
            mock.patch.object(verify_policy, "macos_developer_dir", side_effect=lambda: self.tools),
            mock.patch.object(codex_task, "DEFAULT_CODEX_HOME", self.codex_home),
            mock.patch.object(setup_cmd, "uses_plan", USES_PLAN),
            mock.patch.object(setup_cmd, "claude_signed_in",
                              side_effect=lambda _, active: self.token or (
                                  self.claude_login if active.peer_extra_env("claude").get("CLAUDE_CONFIG_DIR")
                                  else "claude" in self.pc.signed)),
            mock.patch.object(health, "auth_status", side_effect=self.auth_status),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.real_run = pc.run
        pc.run = self.run_program

    def auth_status(self, peer, executable, env):
        self.assertFalse({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} & set(env))
        if peer == "claude":
            if self.token:
                return {"state": "signed_in", "apiProvider": "firstParty", "authMethod": "oauth_token",
                        "credential_source": "setup_token"}
            home = env.get("CLAUDE_CONFIG_DIR")
            self.assertIn(home, (None, self.claude_home))
            signed = self.claude_login if home else peer in self.pc.signed
            return {"state": "signed_in" if signed else "not_signed_in", "apiProvider": "firstParty",
                    "authMethod": "claude.ai", "subscriptionType": "pro",
                    "credential_source": "login"}
        self.assertEqual(Path(env["CODEX_HOME"]), self.codex_home)
        return {"authMethod": "chatgpt"} if peer in self.pc.signed else {}

    def run_program(self, command, **kwargs):
        if command[1:2] == ["plugin"]:
            self.assertNotIn("CLAUDE_CONFIG_DIR", kwargs["env"])  # The person's own app, not the bridge's sign-in.
            self.card.append(command[2:])
            if self.card_error:
                raise self.card_error
            return mock.Mock(returncode=0, stdout=json.dumps(self.card_list) if "list" in command else "")
        if command[1:] == ["--version"] and command[0].endswith("/claude"):
            return mock.Mock(returncode=0, stdout=self.claude_version)
        if "login" in command and command[0].endswith("/claude"):
            env = kwargs["env"]
            self.assertFalse({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} & set(env))
            if env.get("CLAUDE_CONFIG_DIR") == self.claude_home:
                self.pc.ran.append((command, kwargs))
                self.claude_login = True
                return mock.Mock(returncode=0)
            self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        if "--out" in command:
            self.events.append("questions")
            cfg = config.load_effective(command[command.index("--config") + 1])
            self.consultation_homes.append(health.peer_env(cfg, "claude").get("CLAUDE_CONFIG_DIR"))
        return self.real_run(command, **kwargs)

    def verify(self, path, *, callers, peer_config):
        self.events.append("jobs")
        cfg = delegation_verify.load_orchestration_config(path)
        executor, error = delegation_verify.select_executor(cfg, peer_config=peer_config)
        self.assertEqual(error, "")
        self.assertEqual(executor.harnesses.claude_config_dir, Path(self.claude_home))
        self.assertEqual(executor.harnesses.codex_home, self.codex_home)
        self.assertEqual(health.peer_env(peer_config, "claude")["CLAUDE_CONFIG_DIR"], self.claude_home)
        good = {"attempted": True, "reason": None, "state": "complete", "returncode": 0,
                "harness_ok": True, "harness_status": "complete", "harness_verdict": None,
                "source_classification": "synthetic", "worktree_removed": True,
                **{f"permission_to_{word}": False for word in ("apply", "commit", "push", "merge")}}
        return {"verification_profile": delegation.VERIFICATION_PROFILE, "created_at": store.utc_now(),
                "effective_config_sha256": delegation.config_sha256(store.read_json(path)),
                "directions": {direction: delegation_verify._empty_row("test_job_unavailable")
                               if direction in self.failed_directions else good
                               for direction in delegation.required_directions_for(callers)},
                "local_model": {"status": "not_configured"},
                **dict.fromkeys(delegation.REQUIRED_SAFETY_FLAGS, True)}

    def launchctl(self, args):
        if args[0] == "bootstrap":
            self.events.append("start")
            # The service looks for this at once, and would alert without it.
            drift.scheduled_baseline.assert_called_with(self.paths["delegation_config"], home=self.pc.home)
            settings = json.loads(Path(self.paths["delegation_config"]).read_text())
            self.assertTrue(Path(settings["capacity_db"]).is_file())
            self.loaded = Path(self.paths["launch_agent"]).read_bytes()
            self.assertTrue(Path(self.pc.local).is_file())
            self.assertTrue(Path(self.paths["delegation_config"]).is_file())
            self.assertTrue(Path(gate.install_paths(self.pc.home)["receipt"]).is_file())
            self.active = self.load_works
        if args[0] == "bootout":
            self.events.append("stop")
            self.assertTrue(self.restart_request.is_file() or not self.reloading)  # It takes no more jobs by now.
            self.active = False
        return mock.Mock(returncode=113 if args[0] == "print" and not self.active else 0)

    @property
    def restart_request(self):
        queue = delegation.paths_for(self.pc.home, config.REPO_ROOT)["execution_queue_root"]
        return Path(queue, ".execution-restart-request.json")

    def sleep(self, seconds):
        self.clock += seconds

    def assert_not_installed(self):
        self.assertFalse(self.active)
        self.assertFalse(Path(self.paths["delegation_config"]).exists())
        self.assertFalse(Path(self.paths["launch_agent"]).exists())
        self.assertNotIn("agent-bridge-orchestration", self.pc.codex_settings().get("mcp_servers", {}))

    def test_the_approval_card_comes_and_goes_with_background_building(self):
        card = os.path.join(config.REPO_ROOT, "approval-card")
        name, look = "agent-bridge-approvals", ["marketplace", "list", "--json"]
        listed = json.loads(Path(card, ".claude-plugin", "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual((listed["name"], listed["plugins"][0]["name"]), (name, name))
        self.pc.background_reply = "n"
        self.pc.go()
        self.assertEqual(self.card, [])
        self.pc.background_reply = "y"
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere"}):
            self.pc.go()
        self.assertEqual(self.card, [look, ["marketplace", "add", card], ["install", f"{name}@{name}"]])
        self.pc.background_reply = "n"
        for error, steps in ((subprocess.TimeoutExpired("claude", 1), [look]), (None, [look, ["marketplace", "remove", name]]),
                             (None, [])):  # A removal that failed is tried again, and only until it works.
            self.card.clear()
            self.card_error = error
            self.assertIn("Done.", self.pc.go())
            self.assertEqual(self.card, steps)

    def test_uninstalling_the_bridge_removes_the_card_too(self):
        self.pc.background_reply = "y"
        self.pc.go()
        name, look = "agent-bridge-approvals", ["marketplace", "list", "--json"]
        answers, this = easy_setup.load_record(self.pc.home)["answers"], "Claude's agent-bridge-approvals add-on"

        def remove(**kwargs):
            self.card.clear()
            with mock.patch.object(onboard.subprocess, "run", self.run_program), \
                 mock.patch.object(onboard, "_same_directory", side_effect=lambda one, two: mine):
                return onboard.uninstall(answers, config.REPO_ROOT, home=self.pc.home, **kwargs)
        mine = False  # Another account's home: Claude here can't answer for it.
        other = remove(apply_changes=True, delegation_only=True)
        self.assertNotIn(this, other["would_change"])
        self.assertTrue(any(name in line and "account that owns it" in line for line in other["preserved_conflicts"]))
        self.assertEqual(self.card, [])
        mine = True
        self.assertIn(this, remove()["would_change"])
        self.assertEqual(self.card, [])
        self.card_error = subprocess.TimeoutExpired("claude", 1)
        failed = remove(apply_changes=True, delegation_only=True)
        self.assertNotIn(this, failed["would_change"])
        self.assertTrue(any(os.path.join(config.REPO_ROOT, "approval-card") in line for line in failed["preserved_conflicts"]))
        self.card_error = None
        with mock.patch.object(easy_setup, "save_record", side_effect=PermissionError):
            stuck = remove(apply_changes=True, delegation_only=True)
        self.assertIn(this, stuck["would_change"])
        self.assertTrue(any("setup's notes" in line for line in stuck["preserved_conflicts"]))
        self.assertIn(this, remove(apply_changes=True, delegation_only=True)["would_change"])
        self.assertEqual(self.card, [look, ["marketplace", "remove", name]])
        self.assertNotIn(this, remove(apply_changes=True)["would_change"])

    def test_a_card_left_in_an_earlier_folder_is_still_known_after_a_move(self):
        self.pc.go()
        notes = easy_setup.load_record(self.pc.home)
        self.assertEqual(notes["approval_card"], [config.REPO_ROOT])
        easy_setup.save_record(self.pc.home, {**notes, "approval_card": ["/earlier"]})
        self.card_error = subprocess.TimeoutExpired("claude", 1)
        self.pc.go()
        self.assertEqual(easy_setup.load_record(self.pc.home)["approval_card"], sorted(["/earlier", config.REPO_ROOT]))

    def test_someone_elses_list_with_the_same_name_is_kept(self):
        name, look = "agent-bridge-approvals", ["marketplace", "list", "--json"]
        for listed in ([{"name": name, "source": "github", "repo": "team/tools"}],
                       [{"name": name, "source": "directory", "path": "/team/approval-card"}],
                       [{"name": "other", "source": "directory", "path": "/x/approval-card"}], []):
            with self.subTest(listed=listed):
                self.card_list = []
                self.pc.background_reply = "y"
                self.pc.go()
                self.card.clear()
                self.card_list = listed
                self.pc.background_reply = "n"
                self.assertIn("Done.", self.pc.go())
                self.assertEqual(self.card, [look])

    def test_a_name_someone_else_already_uses_is_not_taken(self):
        for listed in ({"source": "github", "repo": "team/tools"}, {"source": "directory", "path": "/team/approval-card"}):
            with self.subTest(listed=listed):
                self.card.clear()
                self.card_list = [{"name": "agent-bridge-approvals", **listed}]
                self.assertIn("Claude couldn't add the card", self.pc.go())
                self.assertEqual(self.card, [["marketplace", "list", "--json"]])

    def test_only_the_card_setup_added_is_removed_and_a_failure_is_told(self):
        name = "agent-bridge-approvals"
        self.card_list = [{"name": name, "source": "directory", "path": "/earlier/approval-card"}]
        with mock.patch.object(easy_setup, "installed", return_value=["/bin/claude"]):
            for folder, steps in ((None, 1), (["/other"], 1), (["/other", "/earlier"], 2)):
                with self.subTest(folder=folder):
                    self.card.clear()
                    self.assertTrue(easy_setup.approval_card(False, self.run_program, folder))
                    self.assertEqual(len(self.card), steps)
            for listed in ({"a": 1}, None):  # Not understood, so nothing is known to be gone.
                self.card_list = listed
                self.assertFalse(easy_setup.approval_card(False, self.run_program, ["/earlier"]))

            def stuck(command, **kwargs):
                if "remove" in command:
                    raise subprocess.TimeoutExpired("claude", 1)
                return mock.Mock(stdout=json.dumps([{"name": name, "source": "directory", "path": "/earlier/approval-card"}]))
            with contextlib.redirect_stdout(io.StringIO()) as shown:
                self.assertFalse(easy_setup.approval_card(False, stuck, ["/earlier"]))
            self.assertIn("Run setup again to remove it", shown.getvalue())

    def test_setup_finishes_without_the_approval_card(self):
        for error in (subprocess.CalledProcessError(1, "claude"), subprocess.TimeoutExpired("claude", 1), OSError()):
            self.card_error = error
            shown = self.pc.go()
            self.assertIn("Claude couldn't add the card", shown)
            self.assertIn("Done.", shown)
            self.assertTrue(self.active)

    def test_a_claude_too_old_for_the_card_is_told_to_update(self):
        for version in ("2.1.332 (Claude Code)", "1.9.999 (Claude Code)", "unknown", ""):
            with self.subTest(version=version):
                self.claude_version = version
                self.assertIn("Update Claude and run setup again", self.pc.go())
                self.assertEqual(self.card, [])

    def test_first_yes_uses_one_sign_in_per_service_and_checks_before_loading(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/elsewhere",
                                          "CLAUDE_SECURESTORAGE_CONFIG_DIR": "/elsewhere"}):
            shown = self.pc.go()
        self.assertEqual(self.pc.kinds(), ["login", "login", "check"])
        self.assertEqual(self.events, ["questions", "jobs", "start"])
        self.assertEqual(self.consultation_homes, [self.claude_home])
        self.assertTrue(self.active)
        self.assertIn("Done.", shown)
        self.assertIn("accept the Agent Bridge hook", shown)
        words = shown.replace(REPO, "").lower()
        self.assertFalse(any(word in words for word in ("delegation", "orchestration", "worker", "launchagent")))
        self.assertEqual(len(self.pc.background_asked), 1)
        questions = [q for q in self.pc.asked if "live check" in q]
        self.assertEqual(len(questions), 1)
        self.assertIn("12 short made-up questions and 2 small made-up test jobs", questions[0])

        cfg = config.load(self.pc.local)
        with mock.patch.object(claude_backend.runner, "run", side_effect=RuntimeError("child captured")) as child:
            with self.assertRaisesRegex(RuntimeError, "child captured"):
                claude_backend.run_consultation(cfg, prompt="test", schema={}, session_id="test",
                                                resume=False, workspace=self.pc.home)
        self.assertEqual(child.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], self.claude_home)

    def test_a_mac_without_developer_tools_is_told_before_any_sign_in(self):
        self.tools = None
        with mock.patch.object(easy_setup.time, "sleep"), \
                self.assertRaisesRegex(easy_setup.Stop, "Click Install in Apple's window"):
            self.pc.go("y")
        self.assertEqual([command[0] for command, _ in self.pc.ran], ["/usr/bin/xcode-select", "/usr/bin/open"])
        self.assertEqual(self.pc.signed, set())
        self.assert_not_installed()
        self.tools = Path("/Library/Developer/CommandLineTools")
        self.pc.background_reply = ""  # The earlier yes is remembered.
        self.pc.go()
        self.assertTrue(self.active)

    def test_no_to_developer_tools_finishes_without_background_work(self):
        self.tools = None
        shown = self.pc.go("n")
        self.assertIn("Background work stays off.", shown)
        self.assertEqual(self.pc.kinds(), ["login", "login", "check"])
        self.assertEqual(self.events, ["questions"])
        self.assertIn("Done.", shown)
        self.assert_not_installed()
        self.pc.background_reply = ""  # And isn't asked about the tools again.
        self.pc.go()
        self.assertFalse(any("developer tools" in question for question in self.pc.asked))

    def test_the_ordinary_claude_sign_in_does_not_count_for_building(self):
        self.pc.signed.add("claude")
        self.pc.go()
        self.assertEqual(self.pc.kinds(), ["login", "login", "check"])
        self.assertTrue(self.claude_login)
        self.assertIn("claude", self.pc.signed)

    def test_claude_token_needs_no_browser_sign_in(self):
        self.token = True
        self.pc.go()
        self.assertEqual(self.pc.kinds(), ["login", "check"])
        self.assertFalse(self.claude_login)
        self.assertTrue(self.active)
        cfg = delegation_verify.load_orchestration_config(self.paths["delegation_config"])
        with mock.patch.object(execution_worker, "_provider_executable", return_value="/programs/claude"):
            self.assertTrue(execution_worker._claude_ready(cfg))
        result = mock.Mock(returncode=0, stdout=json.dumps({
            "loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}).encode())
        with mock.patch.object(claude_task, "_run", return_value=result):
            self.assertEqual(claude_task._auth(Path("/programs/claude"),
                                               {"CLAUDE_CODE_OAUTH_TOKEN": "stand-in"})["auth_method"], "oauth_token")
            with self.assertRaises(claude_task.TaskError):
                claude_task._auth(Path("/programs/claude"), {})

    def test_enter_means_no_on_a_first_mac_setup(self):
        self.pc.background_reply = ""
        self.assertIn("Done.", self.pc.go())
        self.assertIn("[y/N]", self.pc.background_asked[0])
        self.assertEqual(self.consultation_homes, [None])
        self.assert_not_installed()

    def test_failed_questions_do_not_send_jobs_or_install(self):
        self.pc.check_passes = False
        with self.assertRaisesRegex(easy_setup.Stop, "The live check did not pass"):
            self.pc.go()
        self.assertEqual(self.events, ["questions"])
        self.assert_not_installed()

    def test_failed_jobs_can_stop_setup(self):
        self.failed_directions.update(delegation.DIRECTIONS)
        with self.assertRaisesRegex(easy_setup.Stop, "Run it again to retry"):
            self.pc.go("", "", "", "", "", "n")
        self.assertIn("Claude and Codex", self.pc.asked[-1])
        self.assert_not_installed()

    def test_failed_jobs_can_finish_with_ordinary_consultations(self):
        self.pc.signed.add("claude")
        self.failed_directions.update(delegation.DIRECTIONS)
        shown = self.pc.go("", "", "", "", "", "y")
        self.assertIn("Done.", shown)
        self.assertEqual(self.events, ["questions", "jobs", "questions"])
        self.assertEqual(self.consultation_homes, [self.claude_home, None])
        self.assertIn("claude-peer", self.pc.codex_settings()["mcp_servers"])
        self.assert_not_installed()

    def test_one_passing_job_is_insufficient(self):
        self.failed_directions.add("codex->claude")
        with self.assertRaises(easy_setup.Stop):
            self.pc.go()
        self.assertIn("test for Claude didn't pass", self.pc.asked[-1])
        self.assert_not_installed()

    def test_setup_again_loads_the_service_again_so_an_update_takes_effect(self):
        self.pc.go()
        self.assertNotIn("stop", self.events)
        self.pc.background_reply = ""
        self.events.clear()
        before = self.loaded
        with mock.patch.dict(os.environ, {"USER": "renamed"}):  # Any change to the service's own settings.
            shown = self.pc.go()
        self.assertNotEqual(self.loaded, before)
        self.assertIn("Done.", shown)
        self.assertEqual([event for event in self.events if event in {"stop", "start"}], ["stop", "start"])
        self.assertEqual(self.loaded, Path(self.paths["launch_agent"]).read_bytes())
        self.assertTrue(self.active)
        for running in (1, None):
            self.events.clear()
            with mock.patch.object(easy_setup.restart_worker, "_running_jobs", return_value=running):
                shown = self.pc.go()
            self.assertIn("Run setup again when that job has finished.", shown)
            self.assertIn("Done.", shown)
            self.assertNotIn("stop", self.events)

    def test_a_service_that_cannot_be_unloaded_keeps_running(self):
        self.pc.go()
        self.pc.background_reply = ""
        real = self.launchctl
        for slow_status in (False, True):
            tried = []

            def refused(args):
                if args[0] == "bootout":
                    tried.append(args)
                    return mock.Mock(returncode=5, stderr=b"")
                if slow_status and len(tried) == 1:  # The first look after the refusal tells nothing.
                    tried.append(args)
                    raise subprocess.TimeoutExpired(["launchctl"], 20)
                return real(args)
            with self.subTest(slow_status=slow_status), \
                    mock.patch.object(delegation, "_launchctl", side_effect=refused):
                shown = self.pc.go()
                self.assertIn("Restart this Mac to finish the update.", shown)
                self.assertIn("Done.", shown)
                self.assertEqual(self.events.count("start"), 1)
                self.assertTrue(self.restart_request.is_file())  # The service takes no job, and starts again.

    def test_a_slow_command_that_worked_is_not_called_a_failure(self):
        for slow in ("first bootstrap", "bootout", "bootstrap"):
            def launchctl(args):
                result = self.launchctl(args)
                if args[0] == slow.split()[-1]:
                    raise subprocess.TimeoutExpired(["launchctl"], 20)
                return result
            self.events.clear()
            with self.subTest(slow=slow), mock.patch.object(delegation, "_launchctl", side_effect=launchctl):
                shown = self.pc.go()
                self.assertIn("Done.", shown)
                self.assertNotIn("Restart this Mac", shown)
                self.assertEqual([event for event in self.events if event in {"stop", "start"}],
                                 ["stop", "start"] if self.reloading else ["start"])
                self.assertTrue(self.active)
                self.assertFalse(self.restart_request.exists())
            self.pc.background_reply = ""
            self.reloading = True

    def test_a_failed_first_check_does_not_stop_setup(self):
        drift.scheduled_baseline.side_effect = TypeError
        self.assertIn("Done.", self.pc.go())
        self.assertTrue(self.active)

    def test_loading_requires_a_read_back(self):
        self.load_works = False
        with self.assertRaisesRegex(easy_setup.Stop, "service couldn't start"):
            self.pc.go()
        self.assertTrue(Path(self.paths["launch_agent"]).exists())
        self.assertFalse(self.active)
        self.load_works = True
        self.pc.background_reply = ""
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(set(self.events[2:]), {"start"})

    def test_repeat_reuses_the_pass(self):
        self.pc.go()
        self.pc.background_reply = ""
        self.assertIn("The live check already passed", self.pc.go())
        self.assertIn("[Y/n]", self.pc.background_asked[0])
        self.assertEqual(self.pc.ran, [])
        self.assertEqual(self.events, ["questions", "jobs", "start", "stop", "start"])
        self.assertTrue(self.active)

    def test_building_uses_an_existing_custom_codex_sign_in(self):
        self.pc.signed.update(("claude", "codex"))
        self.pc.background_reply = "n"
        self.pc.go()
        self.codex_home = Path(self.pc.home, "existing-codex-home")
        self.codex_home.mkdir(mode=0o700)
        credential = self.codex_home / "auth.json"
        credential.write_text("stand-in credential")
        settings = self.pc.settings()
        settings["peers"]["codex"]["codex_home"] = str(self.codex_home)
        store.atomic_write_json(self.pc.local, settings)
        record = easy_setup.load_record(self.pc.home)
        easy_setup.save_record(self.pc.home, {**record, "settings": [easy_setup.settings_now()]})

        self.pc.background_reply = "y"
        self.pc.go()
        cfg = delegation_verify.load_orchestration_config(self.paths["delegation_config"])
        self.assertEqual(execution_worker.select_executor(cfg).harnesses.codex_home, self.codex_home)
        self.assertEqual(self.pc.kinds(), ["login", "check"])
        self.assertEqual(credential.read_text(), "stand-in credential")

    def test_a_later_no_stops_building_and_keeps_consultations(self):
        self.pc.signed.add("claude")
        self.pc.go()
        self.pc.background_reply = "n"
        shown = self.pc.go()
        self.assertEqual(self.events, ["questions", "jobs", "start", "stop", "questions"])
        self.assertFalse(self.active)
        self.assertFalse(Path(self.paths["launch_agent"]).exists())
        self.assertFalse(Path(gate.install_paths(self.pc.home)["receipt"]).exists())
        self.assertEqual(set(self.pc.codex_settings()["mcp_servers"]), {"claude-peer"})
        self.assertIsNone(health.peer_env(config.load(self.pc.local), "claude").get("CLAUDE_CONFIG_DIR"))
        self.assertTrue(self.claude_login)
        self.assertNotIn("accept the Agent Bridge hook", shown)

    def test_a_no_waits_while_the_service_closes(self):
        """launchd answers, or even refuses, before a service it is closing has gone."""
        for answer in (0, 36):
            self.pc.signed.add("claude")
            self.pc.background_reply = "y"
            self.pc.go()
            closing = []

            def launchctl(args):
                if args[0] == "bootout":
                    self.launchctl(args)
                    closing.append(self.clock + 20)
                    return mock.Mock(returncode=answer, stderr=b"")
                if args[0] == "print" and closing and self.clock < closing[0]:
                    return mock.Mock(returncode=0)
                return self.launchctl(args)
            self.pc.background_reply = "n"
            with self.subTest(answer=answer), mock.patch.object(delegation, "_launchctl", side_effect=launchctl):
                self.assertIn("Done.", self.pc.go())
                self.assertFalse(Path(self.paths["launch_agent"]).exists())

    def test_a_service_that_never_closes_is_not_called_off(self):
        self.pc.go()
        self.pc.background_reply = "n"
        for unclear in (None, -15, 125):  # A status check that is cut off or refused says nothing about the service.
            refused = []

            def launchctl(args):
                if args[0] == "bootout":
                    refused.append(args)
                    return mock.Mock(returncode=5, stderr=b"")
                if unclear and len(refused) == 1:
                    refused.append(args)
                    return mock.Mock(returncode=unclear)
                return self.launchctl(args)
            with self.subTest(unclear=unclear), mock.patch.object(delegation, "_launchctl", side_effect=launchctl), \
                    self.assertRaisesRegex(easy_setup.Stop, "couldn't stop"):
                self.pc.go()
            self.assertTrue(Path(self.paths["launch_agent"]).exists())

    def test_a_closed_window_before_and_after_apply_can_continue(self):
        apply = onboard.apply
        for after in (False, True):
            with self.subTest(after=after):
                def closed(*args, **kwargs):
                    if after:
                        apply(*args, **kwargs)
                    raise KeyboardInterrupt

                with mock.patch.object(onboard, "apply", closed), self.assertRaises(KeyboardInterrupt):
                    self.pc.go()
                self.assertFalse(self.active)
                self.assertEqual(Path(self.paths["launch_agent"]).exists(), after)
                self.pc.background_reply = ""
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.events, ["questions", "jobs", "start"])

    def test_a_guided_install_with_building_on_cannot_move(self):
        self.pc.go()
        with newer_copy(self.pc), self.assertRaisesRegex(easy_setup.Stop, "can't move background building yet"):
            self.pc.go()

    def test_a_closed_window_turning_building_off_can_finish_with_ordinary_claude(self):
        self.pc.signed.add("claude")
        self.pc.go()
        self.pc.background_reply = "n"
        with mock.patch.object(onboard, "apply", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pc.go()
        self.assertFalse(self.active)
        self.pc.background_reply = ""
        self.assertIn("Done.", self.pc.go())
        self.assertIsNone(health.peer_env(config.load(self.pc.local), "claude").get("CLAUDE_CONFIG_DIR"))

    def test_no_waits_for_a_running_job(self):
        self.pc.go()
        before = self.pc.files()
        self.pc.background_reply = "n"
        for running, words in ((1, "still running"), (None, "couldn't tell")):
            with mock.patch.object(restart_worker, "_running_jobs", return_value=running), \
                    self.assertRaisesRegex(easy_setup.Stop, words):
                self.pc.go()
            self.assertTrue(self.active)
            self.assertNotIn("stop", self.events)
        after = self.pc.files()
        changed = {name for name in before | after if before.get(name) != after.get(name)}
        self.assertEqual({os.path.basename(name) for name in changed},
                         {"guided-setup.json", "guided-setup.json.copy"})  # Only the answer.
        self.pc.background_reply = ""
        self.assertIn("Done.", self.pc.go())
        self.assertFalse(self.active)

    def test_turning_off_preserves_entries_that_were_edited(self):
        self.pc.signed.add("claude")
        self.pc.go()
        settings = store.read_json(self.paths["claude_json"])
        entry = settings["mcpServers"]["agent-bridge-orchestration"]
        entry["env"] = {"EXAMPLE": "edited"}
        store.atomic_write_json(self.paths["claude_json"], settings)
        with open(self.paths["launch_agent"], "ab") as service:
            service.write(b"\n<!-- edited -->\n")
        self.pc.background_reply = "n"
        self.assertIn("Done.", self.pc.go())
        self.assertFalse(self.active)
        self.assertTrue(Path(self.paths["launch_agent"]).exists())
        remaining = store.read_json(self.paths["claude_json"])["mcpServers"]
        self.assertEqual(remaining["agent-bridge-orchestration"], entry)
        self.assertIn("codex-peer", remaining)
        self.assertNotIn("agent-bridge-orchestration", self.pc.codex_settings()["mcp_servers"])


class OptionalSetupTests(unittest.TestCase):
    def mac(self):
        pc = Computer(self)
        easy_setup.sys.platform = "darwin"
        patch = mock.patch.object(onboard, "sys", mock.Mock(wraps=sys, platform="darwin", executable=sys.executable))
        patch.start()
        self.addCleanup(patch.stop)
        return pc

    def test_only_a_mac_gets_the_offer(self):
        for windows in (False, True):
            pc = Computer(self, windows=windows)
            pc.go()
            self.assertEqual(pc.daily_asked, [])
            drift._schedule_launchctl.assert_not_called()

    def test_daily_check_defaults_on_then_uses_the_current_choice(self):
        pc = self.mac()
        pc.daily_reply = ""
        pc.go()
        path = Path(drift.schedule_path(pc.home))
        data = plistlib.loads(path.read_bytes())
        self.assertIn("[Y/n]", pc.daily_asked[0])
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 3, "Minute": 30})
        self.assertIn("--requalify-only", data["ProgramArguments"])
        pc.daily_reply = "n"
        pc.go()
        self.assertIn("[Y/n]", pc.daily_asked[0])
        self.assertFalse(path.exists())
        pc.daily_reply = ""
        pc.go()
        self.assertIn("[y/N]", pc.daily_asked[0])
        self.assertFalse(path.exists())

    def test_the_nightly_check_never_asks_for_background_work_that_is_off(self):
        pc = self.mac()
        pc.daily_reply = "y"
        pc.go()
        asked = "orchestration|gate hook|Configured path"

        def needs():
            with mock.patch.object(drift, "_run", return_value=subprocess.CompletedProcess([], 1, b"", b"")), \
                    mock.patch.object(drift, "_model_check", return_value={"ok": True}), \
                    mock.patch.object(drift, "run_cli_check", return_value={"ok": True}):
                program = plistlib.loads(Path(drift.schedule_path(pc.home)).read_bytes())["ProgramArguments"]
                named = program[program.index("--config") + 1] if "--config" in program else None
                return " ".join(drift.doctor(named, home=pc.home)["needs_you"])

        self.assertNotRegex(needs(), asked)
        # An earlier yes leaves its settings file behind.
        path = gate.install_paths(pc.home)["claude_settings"]
        config_path = Path(pc.home, ".agent-bridge", "orchestration", "orchestration.json")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"state_root": str(Path(pc.home, "gone"))}))
        self.assertNotRegex(needs(), asked)
        pc.go()  # The schedule names that file from now on.
        self.assertIn(b"--config", Path(drift.schedule_path(pc.home)).read_bytes())
        self.assertNotRegex(needs(), asked)
        old_worker = mock.patch.object(drift, "runtime_revision_status", return_value={"worker": {"code_stale": True}})
        with old_worker:
            self.assertNotIn("stale code", needs())
        notes = easy_setup.load_record(pc.home)
        notes["answers"]["automatic_delegation"] = {**notes["answers"].get("automatic_delegation", {}), "enabled": True}
        easy_setup.save_record(pc.home, notes)
        self.assertRegex(needs(), "Claude gate hook is missing")
        self.assertRegex(needs(), "Codex gate hook is missing")
        with old_worker:
            self.assertIn("stale code", needs())
        self.assertFalse(os.path.exists(path))

    def test_the_answer_decides_when_settings_turn_automatic_checks_off(self):
        pc = self.mac()
        pc.daily_reply = "y"
        pc.go()
        path = Path(drift.schedule_path(pc.home))
        original = path.read_bytes()
        store.atomic_write_json(str(Path(pc.home, ".agent-bridge", "drift", "settings.json")), {"auto_requalify": False})
        pc.go()
        self.assertEqual(path.read_bytes(), original)
        pc.daily_reply = ""
        pc.go()
        self.assertIn("[y/N]", pc.daily_asked[0])
        self.assertFalse(path.exists())
        pc.daily_reply = "y"
        pc.go()
        self.assertEqual(path.read_bytes(), original)

    def test_a_kept_schedule_keeps_the_settings_file_it_names(self):
        pc = self.mac()
        path = Path(drift.schedule_path(pc.home))
        path.parent.mkdir(parents=True)
        own = Path(pc.home, "my-settings.json")
        own.write_text("{}")
        old_script = str(Path(pc.home, "gone", "setup_bridge.py"))
        path.write_bytes(drift.schedule_contents(sys.executable, old_script, str(own), update=False))
        pc.daily_reply = ""
        pc.go()
        program = plistlib.loads(path.read_bytes())["ProgramArguments"]
        self.assertEqual(program[program.index("--config") + 1], str(own))
        self.assertNotIn(old_script, program)
        before = path.read_bytes()
        own.unlink()
        drift._schedule_launchctl.reset_mock()
        with newer_copy(pc):
            shown = pc.go()
        self.assertIn(f"its settings file can't be found: {own}", shown)
        self.assertIn("Done.", shown)
        self.assertNotIn("the earlier folder is no longer needed", shown)
        self.assertEqual(path.read_bytes(), before)
        drift._schedule_launchctl.assert_not_called()
        for pc.daily_reply in ("n", "y"):  # What the message says to do.
            pc.go()
        self.assertNotIn(str(own), plistlib.loads(path.read_bytes())["ProgramArguments"])

    def test_daily_check_uses_its_own_launchctl_service(self):
        pc = self.mac()
        target = f"gui/1000/{drift.SCHEDULE_LABEL}"
        launchctl = mock.Mock(side_effect=[SimpleNamespace(returncode=code, stdout=b"") for code in (0, 0, 1, 0, 0, 0)])
        commands = SimpleNamespace(**{**vars(os), "getuid": lambda: 1000})
        with mock.patch.object(drift, "_schedule_launchctl", SCHEDULE_LAUNCHCTL), \
                mock.patch.object(drift, "sys", mock.Mock(wraps=sys, platform="darwin", executable=sys.executable)), \
                mock.patch.object(delegation, "sys", mock.Mock(wraps=sys, platform="darwin")), \
                mock.patch.object(delegation, "os", commands), mock.patch.object(delegation, "_launchctl", launchctl):
            pc.daily_reply = "y"
            pc.go()
            pc.daily_reply = "n"
            pc.go()
        # One left over from before is unloaded first, so an old choice to install updates can't live on.
        self.assertEqual(launchctl.call_args_list, [mock.call(["print", target]), mock.call(["bootout", target]),
                         mock.call(["print", target]),
                         mock.call(["bootstrap", target.rsplit("/", 1)[0], drift.schedule_path(pc.home)]),
                         mock.call(["print", target]), mock.call(["bootout", target])])

    def test_a_nightly_check_that_is_updating_codex_is_left_to_finish(self):
        pc = self.mac()
        path = Path(drift.schedule_path(pc.home))
        path.parent.mkdir(parents=True)
        printed = b"x = {\n\tstate = running\n\n\targuments = {\n\t\tdoctor\n\t\t%s\n\t}\n\tpid = 123\n}\n"
        commands = SimpleNamespace(**{**vars(os), "getuid": lambda: 1000})
        loaded = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=printed % b"--update"))
        busy = str(drift.ScheduleBusy())
        with mock.patch.object(drift, "_schedule_launchctl", SCHEDULE_LAUNCHCTL), \
                mock.patch.object(drift, "sys", mock.Mock(wraps=sys, platform="darwin", executable=sys.executable)), \
                mock.patch.object(delegation, "sys", mock.Mock(wraps=sys, platform="darwin")), \
                mock.patch.object(delegation, "os", commands), mock.patch.object(delegation, "_launchctl", loaded):
            old = drift.schedule_contents(sys.executable, str(Path(pc.home, "old", "setup_bridge.py")), None, update=True)
            path.write_bytes(old)
            for pc.daily_reply in ("y", "n"):
                shown = pc.go()
                self.assertIn(busy, shown)
                self.assertIn("Done.", shown)
            answers = easy_setup.load_record(pc.home)["answers"]
            report = onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)
            self.assertIn(busy, report["preserved_conflicts"])
            self.assertEqual(path.read_bytes(), old)
            self.assertNotIn("bootout", [call.args[0][0] for call in loaded.call_args_list])
            loaded.return_value.stdout = printed % b"--requalify-only"  # Nothing is being installed, so it can stop.
            drift.remove_schedule(home=pc.home)
            self.assertFalse(path.exists())
            self.assertEqual(loaded.call_args.args[0][0], "bootout")

    def test_daily_check_moves_old_schedule_and_keeps_its_update_choice(self):
        for update, reply in ((False, "y"), (True, "y"), (True, "n")):
            with self.subTest(update=update, reply=reply):
                pc = self.mac()
                pc.go()
                path = Path(drift.schedule_path(pc.home))
                old_script = os.path.join(config.REPO_ROOT, "setup_bridge.py")
                old_python = str(Path(pc.home, "gone Python"))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(drift.schedule_contents(old_python, old_script, None, update=update, legacy=True))
                drift._schedule_launchctl.reset_mock()
                pc.daily_reply = reply
                with newer_copy(pc) as root:
                    pc.go()
                    expected = [mock.call(str(path), remove=True)]
                    if reply == "y":
                        expected.append(mock.call(str(path)))
                        args = plistlib.loads(path.read_bytes())["ProgramArguments"]
                        self.assertEqual(args[:2], [onboard._portable_python(), os.path.join(root, "setup_bridge.py")])
                        self.assertEqual(args[3], "--update" if update else "--requalify-only")
                    else:
                        self.assertFalse(path.exists())
                self.assertEqual(drift._schedule_launchctl.call_args_list, expected)

    def test_daily_check_leaves_an_edited_schedule_and_defaults_to_no_after_an_opt_out(self):
        pc = self.mac()
        path = Path(drift.schedule_path(pc.home))
        path.parent.mkdir(parents=True)
        edited = drift.schedule_contents(sys.executable, os.path.join(config.REPO_ROOT, "setup_bridge.py"),
                                        None, update=False).replace(b"--requalify-only", b"--update")
        path.write_bytes(edited)
        for pc.daily_reply in ("y", "n"):
            self.assertIn("schedule was left alone", pc.go())
            self.assertEqual(path.read_bytes(), edited)
        path.unlink()
        settings = Path(pc.home, ".agent-bridge", "drift", "settings.json")
        store.atomic_write_json(str(settings), {"auto_requalify": False})
        original = settings.read_bytes()
        pc.daily_reply = ""
        pc.go()
        self.assertIn("[y/N]", pc.daily_asked[0])
        self.assertFalse(path.exists())
        self.assertEqual(settings.read_bytes(), original)
        drift._schedule_launchctl.assert_called_once_with(str(path), remove=True)

    def test_a_failed_nightly_check_leaves_setup_done(self):
        pc = self.mac()
        pc.daily_reply = "y"
        drift._schedule_launchctl.side_effect = OSError("made-up launch failure")
        shown = pc.go()
        self.assertIn("couldn't change the nightly check", shown)
        self.assertIn("Done.", shown)
        self.assertEqual(pc.code, 0)
        self.assertFalse(Path(drift.schedule_path(pc.home)).exists())
        self.assertIn("claude-peer", pc.codex_settings()["mcp_servers"])

    def test_failed_schedule_move_restores_old_file(self):
        pc = self.mac()
        pc.daily_reply = "y"
        pc.go()
        path = Path(drift.schedule_path(pc.home))
        original = path.read_bytes()
        drift._schedule_launchctl.side_effect = [None, OSError("made-up launch failure"), None]
        with newer_copy(pc):
            shown = pc.go()
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("Setup couldn't change the nightly check.", shown)
        self.assertIn("Done.", shown)
        self.assertNotIn("the earlier folder is no longer needed", shown)

    def move_with_a_schedule_naming(self, settings):
        pc = self.mac()
        pc.daily_reply = "y"
        pc.go()
        path = Path(drift.schedule_path(pc.home))
        path.write_bytes(drift.schedule_contents(sys.executable, os.path.join(config.REPO_ROOT, "setup_bridge.py"),
                                                settings, update=False))
        with newer_copy(pc):
            shown = pc.go()
        self.assertIn(settings.encode(), path.read_bytes())
        return shown

    def test_the_earlier_folder_stays_while_the_nightly_check_uses_a_file_in_it(self):
        shown = self.move_with_a_schedule_naming(os.path.join(config.REPO_ROOT, "README.md"))
        self.assertIn("Keep the earlier folder too.", shown)
        self.assertNotIn("the earlier folder is no longer needed", shown)

    def test_a_loaded_nightly_check_without_its_file_is_turned_off(self):
        pc = self.mac()
        pc.go()
        answers = easy_setup.load_record(pc.home)["answers"]
        path = drift.schedule_path(pc.home)
        turned_off = [mock.call(path, remove=True)]
        self.assertFalse(os.path.exists(path))
        self.assertEqual(drift._schedule_launchctl.call_args_list, turned_off)
        drift._schedule_launchctl.reset_mock()
        onboard.uninstall(answers, config.REPO_ROOT, home=pc.home)
        drift._schedule_launchctl.assert_not_called()
        self.assertNotIn(path, onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)["would_change"])
        self.assertEqual(drift._schedule_launchctl.call_args_list, turned_off)

    def test_uninstall_turns_off_the_nightly_check_and_leaves_an_edited_one(self):
        pc = self.mac()
        pc.daily_reply = "y"
        pc.go()
        path = Path(drift.schedule_path(pc.home))
        ours = path.read_bytes()
        answers = easy_setup.load_record(pc.home)["answers"]

        def remove(**kwargs):
            return onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, **kwargs)
        drift._schedule_launchctl.reset_mock()
        self.assertIn(str(path), remove()["would_change"])
        self.assertNotIn(str(path), remove(delegation_only=True)["would_change"])
        path.write_bytes(ours.replace(b"--requalify-only", b"--update"))
        self.assertIn(f"{path}: the nightly check was edited or is unrecognized",
                      remove(apply_changes=True)["preserved_conflicts"])
        self.assertTrue(path.exists())
        drift._schedule_launchctl.assert_not_called()
        path.write_bytes(ours)
        self.assertIn(str(path), remove(apply_changes=True)["would_change"])
        self.assertFalse(path.exists())
        drift._schedule_launchctl.assert_called_once_with(str(path), remove=True)

    def test_the_earlier_folder_stays_for_a_settings_file_the_new_schedule_finds(self):
        found = os.path.join(config.REPO_ROOT, "README.md")
        with mock.patch.object(drift, "_config_candidates", return_value=[found]):
            pc = self.mac()
            pc.daily_reply = "y"
            pc.go()
            path = Path(drift.schedule_path(pc.home))
            path.write_bytes(drift.schedule_contents(sys.executable, os.path.join(config.REPO_ROOT, "setup_bridge.py"),
                                                    None, update=False))
            with newer_copy(pc):
                shown = pc.go()
        self.assertIn("Keep the earlier folder too.", shown)
        self.assertNotIn("the earlier folder is no longer needed", shown)

    def test_a_file_is_inside_a_folder_by_any_spelling_or_link(self):
        with tempfile.TemporaryDirectory() as root:
            old, elsewhere = Path(root, "Old"), Path(root, "elsewhere.json")
            old.mkdir()
            elsewhere.write_text("{}")
            (old / "settings.json").write_text("{}")
            (old / "link.json").symlink_to(elsewhere)
            Path(root, "alias").symlink_to(old)
            paths = [old / "settings.json", old / "link.json", Path(root, "alias", "settings.json")]
            if Path(root, "OLD").exists():
                paths.append(Path(root, "OLD", "settings.json"))
            for path in paths:
                self.assertTrue(easy_setup.is_inside(str(path), str(old)), path)
            self.assertFalse(easy_setup.is_inside(str(elsewhere), str(old)))
            self.assertFalse(easy_setup.is_inside(str(elsewhere), str(Path(root, "gone"))))

    def test_the_earlier_folder_can_go_when_the_nightly_check_uses_a_file_elsewhere(self):
        with tempfile.NamedTemporaryFile(suffix=".json") as own:
            shown = self.move_with_a_schedule_naming(own.name)
        self.assertNotIn("Keep the earlier folder too.", shown)
        self.assertIn("the earlier folder is no longer needed", shown)


class FirstRunTests(unittest.TestCase):
    def test_new_windows_pc_goes_from_nothing_to_on_by_pressing_enter(self):
        pc = Computer(self, programs=(), signed=(), windows=True)
        shown = pc.go()
        self.assertEqual(pc.kinds(), ["install", "install", "login", "login", "check"])
        self.assertIn("Done.", shown)
        self.assertNotIn("{", shown)
        self.assertIn("claude-peer", pc.codex_settings()["mcp_servers"])
        self.assertIn("codex-peer", json.loads(Path(pc.home, ".claude.json").read_text())["mcpServers"])
        settings = json.loads(Path(pc.local).read_text())
        self.assertEqual(settings["allowed_source_classifications"], ["internal", "public", "synthetic"])
        self.assertEqual(python_runtime.recorded(pc.home), os.path.abspath(sys.executable))

    def test_client_work_and_automatic_work_stay_off(self):
        pc = Computer(self)
        pc.go()
        answers = easy_setup.load_record(pc.home)["answers"]
        self.assertEqual(answers["client_derived_routes"], [])
        self.assertFalse(answers["automatic_delegation"]["enabled"])
        routes = json.loads(Path(operator_settings.settings_path(pc.home, {})).read_text())
        self.assertEqual(routes["client_derived_routes"], [])

    def test_a_yes_to_client_data_lets_a_client_question_through_and_nothing_more(self):
        pc = Computer(self)
        pc.go("y", "y")
        self.assertIn("It goes to Anthropic and OpenAI through your own accounts", pc.asked[1])
        self.assertIn("[y/N]", pc.asked[1])
        self.assertEqual(operator_settings.client_derived_routes(pc.home, {}), {"peer"})
        settings = config.load(pc.local)
        question = {"prompt": "Made-up client question", "source_classification": "client_derived"}
        broker._validate_common(settings, question, broker.START_FIELDS, "codex")
        for refused in ({**question, "research": True}, {**question, "source_classification": "secret"},
                        {**question, "source_classification": "confidential"}):
            with self.assertRaises(BrokerError):
                broker._validate_common(settings, refused, broker.START_FIELDS, "codex")
        store.secure_mkdir(settings.state_root)
        send = dict(route="peer", provider="codex", classification="client_derived",
                    log_path=settings.state("send-decisions.jsonl"))
        for _ in range(3):  # Each send also proves the log so far is whole.
            send_binding.guard(question["prompt"], **send)
        with self.assertRaises(send_binding.SendRefused) as refused:
            send_binding.guard("Reach test.person@example.invalid", **send)
        self.assertEqual(refused.exception.reason, send_binding.REFUSED_IDENTIFIERS)
        send_binding.guard(question["prompt"], **send)
        with self.assertRaises(send_binding.SendRefused):
            send_binding.guard(question["prompt"], **{**send, "route": "execution"})

    def test_a_setting_that_was_there_first_keeps_background_work_and_a_no_holds_at_once(self):
        for replies, routes in ((("y", ""), ["execution"]), (("y", "y"), ["execution", "peer"])):
            pc = Computer(self)
            path = operator_settings.settings_path(pc.home, {})
            store.atomic_write_json(path, {"version": 1, "client_derived_routes": ["peer", "execution"]})
            with mock.patch.object(easy_setup, "live_check", side_effect=easy_setup.Stop("stopped")):
                with self.assertRaises(easy_setup.Stop):
                    pc.go(*replies)
            self.assertEqual(sorted(operator_settings.client_derived_routes(pc.home, {})), routes)
            pc.go()  # Goes on from the answers given before.
            self.assertEqual(sorted(operator_settings.client_derived_routes(pc.home, {})), routes)

    def test_a_no_holds_at_once_over_an_older_setup_that_allowed_it(self):
        for theirs in (None, {"allow_client_derived": True}):
            pc = Computer(self)
            path = operator_settings.settings_path(pc.home, {})
            if theirs:
                store.atomic_write_json(path, theirs)
            with mock.patch.object(easy_setup, "live_check", side_effect=easy_setup.Stop("stopped")):
                with self.assertRaises(easy_setup.Stop):
                    pc.go("y", "")
            found = operator_settings.resolve(pc.home, {}, legacy=[["peer"]])
            self.assertEqual((found.routes, found.source), (frozenset(), operator_settings.SOURCE_OPERATOR))
            self.assertEqual(store.read_json(path).get("allow_client_derived"), theirs and True)

    def test_a_yes_from_an_unfinished_run_never_wins_over_a_newer_no(self):
        pc = Computer(self)
        path = operator_settings.settings_path(pc.home, {})

        def says_no(*args, **kwargs):
            store.atomic_write_json(path, {"version": 1, "client_derived_routes": []})

        with mock.patch.object(easy_setup, "live_check", says_no):
            with self.assertRaisesRegex(easy_setup.Stop, "changed while setup was running"):
                pc.go("y", "y")
        self.assertIn("Done.", pc.go())
        self.assertNotIn("last time", "".join(pc.asked))
        self.assertIn("[y/N]", "".join(question for question in pc.asked if "client data too" in question))
        self.assertEqual(operator_settings.client_derived_routes(pc.home, {}), frozenset())

    def test_after_an_unfinished_run_enter_keeps_what_the_file_says_now(self):
        for answer, first, later, left in (("n", None, ["peer"], ["peer"]), ("y", ["peer"], None, []),
                                           ("y", None, None, [])):
            pc = Computer(self)
            path = operator_settings.settings_path(pc.home, {})
            if first is not None:
                store.atomic_write_json(path, {"version": 1, "client_derived_routes": first})
            with mock.patch.object(easy_setup, "live_check", side_effect=easy_setup.Stop("stopped")):
                with self.assertRaises(easy_setup.Stop):
                    pc.go("y", answer)
            if later is not None:
                store.atomic_write_json(path, {"version": 1, "client_derived_routes": later})
            elif os.path.exists(path):
                os.unlink(path)
            pc.asked.clear()
            self.assertIn("Done.", pc.go("y"))
            self.assertNotIn("last time", "".join(pc.asked))
            self.assertEqual(sorted(operator_settings.client_derived_routes(pc.home, {})), left)

    def test_a_refusal_says_how_to_turn_client_data_on(self):
        pc = Computer(self)
        pc.go()
        with self.assertRaises(BrokerError) as refused:
            broker._validate_common(config.load(pc.local), {
                "prompt": "Made-up", "source_classification": "client_derived"}, broker.START_FIELDS, "codex")
        words = broker.error_response(refused.exception.category)["error_hint"]
        for part in ("open Agent Bridge setup again", "Do not relabel it", "theirs to give"):
            self.assertIn(part, words)

    @unittest.skipUnless(os.name == "nt", "access lists")
    def test_a_windows_setting_others_can_change_is_not_trusted(self):
        pc = Computer(self)
        pc.go("y", "y")
        path = operator_settings.settings_path(pc.home, {})
        subprocess.run(["icacls", path, "/grant", "*S-1-1-0:(M)"], check=True, capture_output=True)
        found = operator_settings.resolve(pc.home, {})
        self.assertEqual((found.routes, found.reason), (frozenset(), "untrusted"))
        for answer in ("y", "n"):
            with self.assertRaisesRegex(ValueError, "left it alone"):
                pc.go("n", "y", answer)

    @unittest.skipUnless(os.name == "nt", "access lists")
    def test_a_windows_setting_that_vanishes_while_read_is_a_doubt(self):
        pc = Computer(self)
        pc.go()
        with mock.patch("builtins.open", side_effect=FileNotFoundError):
            found = operator_settings.resolve(pc.home, {}, legacy=[["peer"]])
        self.assertEqual((found.routes, found.reason), (frozenset(), "unreadable"))

    @unittest.skipUnless(os.name == "nt", "access lists")
    def test_a_windows_log_reached_through_a_link_is_refused(self):
        pc = Computer(self)
        pc.go("y", "y")
        log = config.load(pc.local).state("send-decisions.jsonl")
        store.atomic_write_bytes(log + ".elsewhere", b"")
        try:
            os.symlink(log + ".elsewhere", log)
        except OSError:
            self.skipTest("this account can't make links")
        with self.assertRaises(send_binding.SendRefused) as refused:
            send_binding.guard("Made-up", route="peer", provider="codex", classification="client_derived", log_path=log)
        self.assertEqual(refused.exception.reason, send_binding.REFUSED_LOG)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_a_linked_windows_settings_folder_is_not_trusted_even_when_empty(self):
        pc = Computer(self)
        empty = os.path.join(pc.home, "elsewhere")
        os.mkdir(empty)
        folder = os.path.dirname(operator_settings.settings_path(pc.home, {}))
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", folder, empty], check=True, capture_output=True)
        found = operator_settings.resolve(pc.home, {}, legacy=[["peer"]])
        self.assertEqual((found.routes, found.fail_closed), (frozenset(), True))

    def test_no_to_sharing_keeps_only_public_and_made_up_material(self):
        pc = Computer(self)
        pc.go("n", "y")
        self.assertEqual(json.loads(Path(pc.local).read_text())["allowed_source_classifications"],
                         ["public", "synthetic"])

    def test_sign_in_uses_the_bridge_home_and_no_paid_key(self):
        pc = Computer(self, signed=())
        elsewhere = {"CLAUDE_CONFIG_DIR": "/other", "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_ACCESS_KEY_ID": "made-up",
                     "AWS_SECRET_ACCESS_KEY": "made-up", "ANTHROPIC_BASE_URL": "https://example.invalid"}
        with mock.patch.dict(os.environ, elsewhere):
            pc.go()
        self.assertEqual(pc.ran[0][0][1:], ["auth", "login", "--claudeai"])
        claude, codex = (kwargs["env"] for command, kwargs in pc.ran if "login" in command)
        self.assertEqual(Path(codex["CODEX_HOME"]).name, "codex-home")
        self.assertNotIn("CODEX_HOME", claude)
        for env in (claude, codex):
            self.assertFalse({*elsewhere, "OPENAI_API_KEY", "ANTHROPIC_API_KEY"} & set(env))
            self.assertEqual(env["HOME"], pc.home)

    @unittest.skipIf(os.name == "nt", "Windows starts these programs another way")
    def test_sign_in_finds_node_next_to_a_program_that_needs_it(self):
        which, version_of = easy_setup.shutil.which, setup_cmd.version_of
        pc = Computer(self, signed=())
        folder = Path(pc.home, "node versions", "bin")
        folder.mkdir(parents=True)
        for name in ("node", "claude", "codex"):
            (folder / name).write_text("#!/bin/sh\necho 1.0\n" if name == "node" else "#!/usr/bin/env node\n")
            (folder / name).chmod(0o755)
        with mock.patch.object(setup_cmd, "find_all", side_effect=lambda peer: [str(folder / peer)] if peer != "gemini" else []), \
                mock.patch.object(easy_setup.shutil, "which", which), \
                mock.patch.object(setup_cmd, "version_of", version_of), \
                mock.patch.dict(os.environ, {"PATH": "/nothing/here"}):
            pc.go()
        for command, kwargs in pc.ran[:2]:
            self.assertEqual(kwargs["env"]["PATH"], f"{folder}{os.pathsep}/nothing/here", command)

    def test_a_sign_in_that_may_charge_for_each_question_is_replaced_or_stops(self):
        for peer in ("claude", "codex"):
            pc = Computer(self)
            pc.paid.add(peer)
            pc.go()
            self.assertEqual(pc.kinds(), ["login", "check"])
            self.assertIn("could cost extra", pc.asked[0])
            pc = Computer(self)
            pc.paid.add(peer)
            pc.plan_works = False
            with self.assertRaisesRegex(easy_setup.Stop, "with a plan yet"):
                pc.go()
            self.assertEqual(pc.kinds(), ["login"])

    def test_every_no_stops_there(self):
        cases = (({"programs": (), "windows": True}, ["n"], "Nothing was installed"),
                 ({"signed": ()}, ["n"], "not signed in"),
                 ({}, ["y", "n", "n"], "not finished yet"))
        for start, replies, message in cases:
            with self.subTest(message):
                pc = Computer(self, **start)
                with self.assertRaisesRegex(easy_setup.Stop, message):
                    pc.go(*replies)
                self.assertEqual(pc.ran, [])
                self.assertFalse(os.path.exists(pc.local))

    def test_mac_gives_the_pages_instead_of_installing(self):
        pc = Computer(self, programs=())
        with self.assertRaisesRegex(easy_setup.Stop, "https://"):
            pc.go()
        self.assertEqual(pc.ran, [])

    def test_the_question_counts_what_the_check_will_ask(self):
        for services, questions, words in ((("claude", "codex"), "12 short", "plans and takes a few"),
                                           (("claude", "codex", "gemini"), "36 short", "your Gemini sign-in")):
            asked = []
            with mock.patch.object(config, "load_effective"), \
                    mock.patch.object(setup_cmd, "_configured_versions", return_value=dict.fromkeys(services)), \
                    mock.patch.object(setup_cmd, "validate_promotion", side_effect=ValueError), \
                    mock.patch.object(store, "read_json"), self.assertRaises(easy_setup.Stop):
                easy_setup.live_check("c", "r", False, lambda text: asked.append(text) or "n", None)
            self.assertIn(questions, asked[0])
            self.assertIn(words, asked[0])

    def test_failed_install_stops_before_sign_in(self):
        pc = Computer(self, programs=(), windows=True)
        pc.installs = False
        with self.assertRaisesRegex(easy_setup.Stop, "did not install"):
            pc.go()
        self.assertEqual(pc.kinds(), ["install"])

    def test_failed_live_check_leaves_it_off_and_can_be_tried_again(self):
        pc = Computer(self)
        pc.check_passes = False
        with self.assertRaisesRegex(easy_setup.Stop, "not finished yet"):
            pc.go()
        self.assertEqual(pc.codex_settings(), {})
        pc.check_passes = True
        self.assertIn("Done.", pc.go())

    def test_a_folder_others_can_read_stops_before_any_sign_in(self):
        for name in ("state", "codex-home"):
            pc = Computer(self, signed=())

            def check(folder):
                if (Path(folder).name == "codex-home") == (name == "codex-home"):
                    raise BrokerError(ErrorCategory.STATE_ROOT_INSECURE)

            with mock.patch.object(preflight, "assert_folder_secure", side_effect=check), \
                    self.assertRaisesRegex(easy_setup.Stop, "setup stopped"):
                pc.go()
            self.assertEqual(pc.ran, [])

    def test_privacy_choices_are_saved_before_anything_can_start_the_bridge(self):
        pc = Computer(self)
        written, real = [], store.atomic_write_bytes

        def cut_off(path, *args, **kwargs):
            if path in (onboard._paths(pc.home)["codex_toml"], onboard._paths(pc.home)["claude_json"]):
                raise KeyboardInterrupt
            written.append(path)
            return real(path, *args, **kwargs)

        with mock.patch.object(store, "atomic_write_bytes", cut_off), self.assertRaises(KeyboardInterrupt):
            pc.go("n", "y")
        self.assertIn(pc.local, written)
        self.assertFalse(os.path.exists(pc.local), "Ctrl-C puts everything back")
        with mock.patch.object(store, "atomic_write_bytes", cut_off), \
                mock.patch.object(onboard.os, "unlink"), self.assertRaises(KeyboardInterrupt):
            pc.go("y", "y")  # A closed window puts nothing back.
        self.assertEqual(json.loads(Path(pc.local).read_text())["allowed_source_classifications"],
                         ["public", "synthetic"])
        self.assertIn("Done.", pc.go())
        self.assertIn("claude-peer", pc.codex_settings()["mcp_servers"])

    def test_stopping_right_after_a_file_is_replaced_still_undoes_it(self):
        for name in ("codex_toml", "claude_json"):
            pc = Computer(self)
            target, real = onboard._paths(pc.home)[name], store.atomic_write_bytes

            def cut_off(path, *args, **kwargs):
                real(path, *args, **kwargs)
                if path == target:
                    raise KeyboardInterrupt

            with self.subTest(name), mock.patch.object(store, "atomic_write_bytes", cut_off):
                with self.assertRaises(KeyboardInterrupt):
                    pc.go("n", "y")
                self.assertFalse(os.path.exists(target))
                self.assertFalse(os.path.exists(pc.local))

    def test_a_connection_that_cannot_be_undone_keeps_its_privacy_choices(self):
        for failure in (OSError("full"), KeyboardInterrupt()):
            pc = Computer(self)
            paths, real = onboard._paths(pc.home), store.atomic_write_bytes

            def fail(path, *args, **kwargs):
                if path == paths["claude_json"]:
                    with open(paths["codex_toml"], "ab") as other_program:
                        other_program.write(b"# its own note\n")
                    raise failure
                return real(path, *args, **kwargs)

            with self.subTest(type(failure).__name__):
                with mock.patch.object(store, "atomic_write_bytes", fail), self.assertRaises(type(failure)):
                    pc.go("n", "y")
                self.assertIn("claude-peer", pc.codex_settings()["mcp_servers"])
                self.assertEqual(json.loads(Path(pc.local).read_text())["allowed_source_classifications"],
                                 ["public", "synthetic"])
                self.assertIn("Done.", pc.go())

    def test_another_window_cannot_swap_the_settings_during_the_last_step(self):
        pc = Computer(self)
        real, candidate = setup_cmd.validate_promotion, Path(pc.home, ".agent-bridge", "candidates", "guided.json")

        def swapped(checked, results, **kwargs):
            real(checked, results, **kwargs)
            other = json.loads(candidate.read_text())
            other["allowed_source_classifications"] = ["internal", "public", "synthetic"]
            candidate.write_text(json.dumps(other))

        original = onboard.apply

        def apply(*args, **kwargs):
            with mock.patch.object(setup_cmd, "validate_promotion", swapped):
                original(*args, **kwargs)

        with mock.patch.object(onboard, "apply", apply):
            pc.go("n", "y")
        self.assertEqual(json.loads(Path(pc.local).read_text())["allowed_source_classifications"],
                         ["public", "synthetic"])

    def test_a_second_window_stops_while_the_first_is_open(self):
        pc = Computer(self)
        with easy_setup.only_window(pc.home), self.assertRaisesRegex(easy_setup.Stop, "Another .* window"):
            pc.go()
        self.assertEqual((pc.ran, pc.asked), ([], []))
        self.assertIn("Done.", pc.go())

    def test_an_empty_entry_with_the_same_name_is_left_alone(self):
        pc = Computer(self)
        entry = Path(pc.home, ".claude.json")
        entry.write_text('{"mcpServers": {"codex-peer": null}}')
        with self.assertRaises((easy_setup.Stop, ValueError)):
            pc.go()
        self.assertEqual(entry.read_text(), '{"mcpServers": {"codex-peer": null}}')

    def test_a_stale_result_of_the_wrong_kind_only_means_checking_again(self):
        pc = Computer(self)
        real = store.read_json

        def stale(path):
            return None if "canary-results" in path and not pc.ran else real(path)

        with mock.patch.object(store, "read_json", side_effect=stale):
            self.assertIn("Done.", pc.go())
        self.assertEqual(pc.kinds(), ["check"])

    def test_a_temporary_folder_is_refused(self):
        pc = Computer(self)
        pc.durable = False
        with self.assertRaisesRegex(easy_setup.Stop, "temporary place"):
            pc.go()

    def test_a_problem_at_the_last_step_is_found_before_the_live_check(self):
        pc = Computer(self)
        override = Path(pc.home, ".codex", "AGENTS.override.md")
        override.parent.mkdir()
        override.write_text("mine")
        with self.assertRaisesRegex(ValueError, "AGENTS.override.md"):
            pc.go()
        self.assertEqual(pc.ran, [])


class SecondRunTests(unittest.TestCase):
    def setUp(self):
        self.pc = Computer(self)
        self.pc.go()

    def refused(self, message):
        before = self.pc.files()
        with self.assertRaisesRegex(easy_setup.Stop, message):
            self.pc.go()
        self.assertEqual((self.pc.ran, self.pc.asked), ([], []))
        self.assertEqual(self.pc.files(), before)

    def test_the_manual_route_still_needs_the_full_live_check(self):
        folder = os.path.join(self.pc.home, ".agent-bridge")
        candidate = os.path.join(folder, "candidates", "guided.json")
        results = str(next(Path(folder, "canary-results").glob("guided-*.json")))
        with self.assertRaisesRegex(ValueError, "verification profile"):
            onboard.apply(easy_setup.load_record(self.pc.home)["answers"], candidate, results,
                          config.REPO_ROOT, home=self.pc.home)
        with self.assertRaisesRegex(ValueError, "verification profile"):
            setup_cmd.promote_candidate(candidate, results, destination=self.pc.local)

    def test_same_again_does_not_pay_again(self):
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.pc.ran, [])
        self.assertEqual(len(self.pc.asked), 1)

    def allowed(self):
        return json.loads(Path(self.pc.local).read_text())["allowed_source_classifications"]

    def test_changing_the_privacy_choice_asks_the_whole_question_again(self):
        self.pc.go("n", "n")
        self.assertEqual(self.allowed(), ["public", "synthetic"])
        self.pc.go("n", "n")  # Someone who means "no sharing" keeps no sharing.
        self.assertEqual(self.allowed(), ["public", "synthetic"])
        self.assertIn("two companies", self.pc.asked[1])
        self.pc.go("n", "y")
        self.assertEqual(self.allowed(), ["internal", "public", "synthetic"])

    def test_a_new_copy_in_the_same_folder_gets_its_settings_back(self):
        self.pc.go("n", "n")
        os.unlink(self.pc.local)
        self.pc.version = "2.0"
        with self.assertRaisesRegex(easy_setup.Stop, "not finished yet"):
            self.pc.go("y", "n")
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.allowed(), ["public", "synthetic"])

    def test_a_window_closed_during_the_last_step_can_be_continued(self):
        real = onboard.apply
        for done_first in (True, False):
            self.pc.version += "1"

            def closed(*args, **kwargs):
                if done_first:
                    real(*args, **kwargs)
                raise KeyboardInterrupt

            with mock.patch.object(onboard, "apply", closed), self.assertRaises(KeyboardInterrupt):
                self.pc.go()
            self.assertIn("Done.", self.pc.go())

    def test_a_failed_last_step_keeps_the_earlier_notes(self):
        before = easy_setup.load_record(self.pc.home)
        self.pc.version = "2.0"
        with mock.patch.object(onboard, "apply", side_effect=ValueError("no")), self.assertRaises(ValueError):
            self.pc.go()
        self.assertEqual(easy_setup.load_record(self.pc.home), before)

    def test_damaged_notes_are_read_from_their_copy(self):
        notes = Path(easy_setup.record_path(self.pc.home))
        notes.write_text('{"answers')
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.pc.ran, [])
        self.assertIsInstance(json.loads(notes.read_text()), dict)
        notes.write_text("{}")
        self.assertIn("Done.", self.pc.go())
        self.assertIn("answers", json.loads(notes.read_text()))
        real = store.read_json

        def locked(path):
            if path == str(notes):
                raise PermissionError(path)
            return real(path)

        with mock.patch.object(store, "read_json", locked):
            self.assertIn("answers", easy_setup.load_record(self.pc.home))
        good = json.loads(notes.read_text())
        for damaged in ({"answers": {}}, {**good, "answers": {}}, {**good, "settings": []},
                        {k: v for k, v in good.items() if k != "settings"},
                        {k: v for k, v in good.items() if k != "checksum"}, {**good, "checksum": None}):
            with self.subTest(damaged):
                notes.write_text(json.dumps(damaged))
                self.assertIn("Done.", self.pc.go())
                self.assertEqual(self.pc.ran, [])
                self.assertEqual(json.loads(notes.read_text()), good)
        notes.write_text("[]")
        Path(str(notes) + ".copy").write_text("")
        self.refused("Restore this file from a backup")

    def test_trying_other_settings_keeps_the_first_pass(self):
        self.pc.check_passes = False
        with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
            self.pc.go("n", "n", "y")
        self.assertEqual(self.pc.kinds(), ["check"])
        self.assertIn("Done.", self.pc.go("y"))
        self.assertEqual(self.pc.ran, [])

    def test_it_can_be_removed_with_its_own_notes(self):
        answers = onboard.load_answers(easy_setup.record_path(self.pc.home))
        report = onboard.uninstall(answers, config.REPO_ROOT, home=self.pc.home, apply_changes=True)
        self.assertFalse(report.get("conflicts"), report)
        self.assertNotIn("claude-peer", self.pc.codex_settings().get("mcp_servers", {}))

    def remove(self, *more):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = onboard.main(["uninstall", "--home", self.pc.home, *more])
        return code, out.getvalue(), err.getvalue()

    def test_removing_it_needs_no_file_name(self):
        code, said, _ = self.remove()
        self.assertEqual((code, json.loads(said)["applied"]), (0, False))
        self.assertIn("claude-peer", self.pc.codex_settings()["mcp_servers"])
        Path(easy_setup.record_path(self.pc.home)).unlink()  # The second copy is enough.
        code, said, _ = self.remove("--apply")
        self.assertEqual((code, json.loads(said)["applied"]), (0, True))
        self.assertNotIn("claude-peer", self.pc.codex_settings().get("mcp_servers", {}))

    def test_removing_it_never_guesses_which_setup(self):
        manual = Path(onboard.default_answers_path(self.pc.home))
        manual.write_text("{}")
        code, _, said = self.remove("--apply")
        self.assertEqual(code, 1)
        self.assertIn("set up in two ways", said)
        self.assertIn("claude-peer", self.pc.codex_settings()["mcp_servers"])
        manual.unlink()
        for path in (easy_setup.record_path(self.pc.home), easy_setup.record_path(self.pc.home) + ".copy"):
            Path(path).unlink()
        code, _, said = self.remove("--apply")
        self.assertEqual(code, 1)
        self.assertIn("nothing was changed", said)

    def test_every_command_reads_the_undamaged_copy_of_the_notes(self):
        notes = easy_setup.record_path(self.pc.home)
        good = store.read_json(notes)
        targets = {**good["answers"]["targets"], "claude_desktop": not good["answers"]["targets"]["claude_desktop"]}
        store.atomic_write_json(notes, {**good, "answers": {**good["answers"], "targets": targets}})
        self.assertEqual(onboard.load_answers(notes)["targets"], good["answers"]["targets"])
        Path(notes).unlink()
        self.assertEqual(onboard.load_answers(notes)["targets"], good["answers"]["targets"])
        Path(notes + ".copy").write_text("{}")
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            self.assertEqual(onboard.main(["uninstall", "--answers", notes, "--home", self.pc.home, "--apply"]), 1)
        self.assertIn("Restore this file from a backup", said.getvalue())
        self.assertIn("claude-peer", self.pc.codex_settings()["mcp_servers"])

    def test_after_an_update_a_no_or_a_failure_does_not_say_it_is_off(self):
        before = Path(self.pc.local).read_bytes()
        self.pc.version, self.pc.check_passes = "2.0", False
        for replies in (("y", "n"), ("y", "y")):
            with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
                self.pc.go(*replies)
        self.assertEqual(Path(self.pc.local).read_bytes(), before)
        self.pc.check_passes = True
        self.assertIn("Done.", self.pc.go())

    def newer_copy(self):
        return newer_copy(self.pc)

    def folders(self):
        servers = [self.pc.codex_settings()["mcp_servers"], json.loads(self.app_lists()[1].read_text())["mcpServers"]]
        return {os.path.dirname(entry["args"][0]) for entries in servers for entry in entries.values()}

    def test_a_newer_copy_in_another_folder_takes_over_after_one_question(self):
        first = config.REPO_ROOT
        self.assertEqual(self.folders(), {first})
        with self.newer_copy() as other:
            before = self.pc.files()
            with self.assertRaisesRegex(easy_setup.Stop, "Nothing was changed"):
                self.pc.go("n")
            self.assertIn(first, self.pc.asked[0])
            self.assertIn(other, self.pc.asked[0])
            self.assertEqual(self.pc.files(), before)
            shown = self.pc.go()
            self.assertIn("Done.", shown)
            self.assertIn(f"the earlier folder is no longer needed: {first}", shown)
            self.assertEqual(self.pc.kinds(), [])  # Same programs and settings, so no second live check.
            self.assertEqual(self.folders(), {other})
            self.assertEqual(easy_setup.load_record(self.pc.home)["folder"], other)
            self.pc.go()
            self.assertFalse([question for question in self.pc.asked if "another folder" in question])

    def test_a_guided_move_keeps_explicit_settings_even_when_they_match_defaults(self):
        before = self.pc.settings()
        before["peers"]["claude"]["model"] = config.load().peer("claude")["model"]
        before["peers"]["codex"]["timeout_seconds"] = 73
        store.atomic_write_json(self.pc.local, before)
        record = easy_setup.load_record(self.pc.home)
        easy_setup.save_record(self.pc.home, {**record, "settings": [easy_setup.settings_now()]})
        with self.newer_copy():
            self.assertIn("Done.", self.pc.go())
            moved = store.read_json(config.local_config_path())
            self.assertEqual(moved["peers"]["claude"]["model"], before["peers"]["claude"]["model"])
            self.assertEqual(moved["peers"]["codex"]["timeout_seconds"], 73)

    def test_the_apps_are_told_how_to_remove_the_bridge(self):
        shared = Path(onboard._paths(self.pc.home)["shared"])
        self.assertIn(f"in this folder: {REPO}. When the user asks to remove it", shared.read_text(encoding="utf-8"))
        with self.newer_copy() as other:
            self.pc.go()
            self.assertIn(f"in this folder: {other}.", shared.read_text(encoding="utf-8"))

    def test_a_window_closed_while_changing_folders_can_be_continued(self):
        with self.newer_copy() as other:
            with mock.patch.object(onboard, "apply", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                self.pc.go()
            self.assertEqual(self.folders(), {REPO})
            self.assertIn("Done.", self.pc.go())
            self.assertEqual(self.folders(), {other})

    def test_a_newer_copy_that_fails_its_check_leaves_the_first_one_on(self):
        self.pc.version, self.pc.check_passes = "2.0", False
        with self.newer_copy():
            with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
                self.pc.go()
            self.assertEqual(self.folders(), {REPO})
        self.pc.version, self.pc.check_passes = "1.0", True
        self.assertIn("Done.", self.pc.go())

    def test_settings_saved_during_the_live_check_are_kept(self):
        self.pc.version = "2.0"
        real = easy_setup.live_check

        def check(*args):
            real(*args)
            Path(config.local_config_path()).write_text('{"mine": 1}')

        with self.newer_copy(), mock.patch.object(easy_setup, "live_check", check):
            with self.assertRaisesRegex(easy_setup.Stop, "changed while setup was running"):
                self.pc.go()
            self.assertEqual(Path(config.local_config_path()).read_text(), '{"mine": 1}')
            self.assertEqual(self.folders(), {REPO})

    def test_a_newer_copy_after_removing_the_first_one(self):
        self.assertEqual(self.remove("--apply")[0], 0)
        with self.newer_copy() as other:
            self.assertIn("Done.", self.pc.go())
            self.assertEqual(self.folders(), {other})

    def test_a_newer_copy_does_not_drop_settings_changed_by_hand(self):
        Path(self.pc.local).write_text("{}")
        with self.newer_copy():
            self.refused("settings have changed")

    def test_a_copy_takes_the_place_of_a_folder_that_is_gone(self):
        gone = os.path.join(os.path.realpath(self.pc.home), "gone")
        record = easy_setup.load_record(self.pc.home)
        easy_setup.save_record(self.pc.home, {**record, "folder": gone})
        for path in self.app_lists():
            path.write_text(path.read_text(encoding="utf-8").replace(
                json.dumps(os.path.join(REPO, "setup_bridge.py")), json.dumps(os.path.join(gone, "setup_bridge.py"))),
                encoding="utf-8")
        self.assertEqual(self.folders(), {gone})
        Path(self.pc.local).unlink()
        self.assertIn("This copy takes its place", self.pc.go())
        self.assertFalse([question for question in self.pc.asked if "another folder" in question])
        self.assertEqual(self.folders(), {REPO})

    def test_settings_changed_by_hand_are_left_alone(self):
        Path(self.pc.local).write_text("{}")
        self.refused("settings have changed")

    def test_another_python_hands_over_to_the_first_one(self):
        with tempfile.NamedTemporaryFile() as first:
            record = easy_setup.load_record(self.pc.home)
            easy_setup.save_record(self.pc.home, {**record, "python": first.name})
            self.pc.go()
            self.assertEqual(self.pc.kinds(), ["restart"])
            self.assertEqual(self.pc.ran[0][0][0], first.name)
            with mock.patch.dict(os.environ, {easy_setup.RESTARTED: self.pc.ran[0][1]["env"][easy_setup.RESTARTED]}):
                self.pc.go()
            self.assertNotIn("restart", self.pc.kinds())
        python, now = first.name, os.path.abspath(sys.executable)
        for closed in (False, True):  # That Python was removed. The apps still name it.
            with self.subTest(closed=closed):
                easy_setup.save_record(self.pc.home, {**record, "python": python})
                self.name_python(now, python)
                if closed:
                    with mock.patch.object(onboard, "apply", side_effect=KeyboardInterrupt), \
                            self.assertRaises(KeyboardInterrupt):
                        self.pc.go()
                self.assertIn("Done.", self.pc.go())
                self.assertEqual(self.pc.ran, [])
                self.assertEqual(self.pythons(), {now})
                self.assertEqual(easy_setup.load_record(self.pc.home), record)
        # Nothing someone added to our part of Codex's settings is ever deleted.
        path = self.app_lists()[0]
        added = path.read_text(encoding="utf-8").replace(
            '[mcp_servers."claude-peer"]', '# mine\n[mcp_servers."claude-peer"]')
        path.write_text(added, encoding="utf-8")
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(path.read_text(encoding="utf-8"), added)
        easy_setup.save_record(self.pc.home, {**record, "python": python})
        self.name_python(now, python)
        with self.assertRaisesRegex(ValueError, "was edited"):
            self.pc.go()
        self.assertIn("# mine", path.read_text(encoding="utf-8"))
        path.write_text(added.replace("# mine\n", ""), encoding="utf-8")
        self.app_lists()[1].write_text(self.app_lists()[1].read_text().replace(json.dumps(python), json.dumps(now)))
        # An entry that differs in any other way is still someone's own.
        easy_setup.save_record(self.pc.home, {**record, "python": python})
        self.name_python(now, python + "-mine")
        with self.assertRaises(ValueError):
            self.pc.go()
        self.assertEqual(self.pythons(), {python + "-mine"})

    def test_a_client_setting_changed_during_the_live_check_stands_and_setup_never_says_done(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        off, on = (json.dumps({"version": 1, "client_derived_routes": routes}) for routes in ([], ["peer"]))
        for first, replies, later in ((on, (), off), (off, (), on), (off, ("n", "y", "n"), on),
                                      (on, ("n", "y", "n"), on)):
            path.write_text(first)
            with mock.patch.object(easy_setup, "live_check", lambda *args, **kwargs: path.write_text(later)):
                with self.assertRaisesRegex(easy_setup.Stop, "changed while setup was running"):
                    self.pc.go(*replies)
            self.assertEqual(path.read_text(), later)
            path.write_text(first)
            real = onboard.apply

            def late(*args, **kwargs):
                path.write_text(later)
                real(*args, **kwargs)

            with mock.patch.object(onboard, "apply", late), self.assertRaisesRegex(ValueError, "changed while"):
                self.pc.go(*replies)
            self.assertEqual(path.read_text(), later)
        self.assertIn("Done.", self.pc.go())

    def test_done_is_never_said_over_a_different_answer_however_late_it_changed(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        off, on = (json.dumps({"version": 1, "client_derived_routes": routes}) for routes in ([], ["peer"]))
        # While the other changes are planned, while they are written, and after them.
        for place, name in ((onboard.setup_cmd, "candidate_overlay"), (onboard, "_commit_updates"), (onboard, "apply")):
            for first, answer, later in ((off, "n", on), (on, "y", off)):
                real = getattr(place, name)

                def changed(*args, **kwargs):
                    result = real(*args, **kwargs)
                    path.write_text(later)
                    return result

                path.write_text(first)
                with mock.patch.object(place, name, changed):
                    with self.assertRaisesRegex((easy_setup.Stop, ValueError), "changed while setup was running"):
                        self.pc.go("n", "y", answer)
                self.assertEqual(path.read_text(), later)
                self.assertIn("Done.", self.pc.go("n", "y", answer))

    @unittest.skipIf(os.name == "nt", "permission bits")
    def test_a_settings_file_opened_to_others_during_the_save_is_not_replaced(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        path.write_text(json.dumps({"version": 1, "client_derived_routes": []}))
        before = path.read_text()
        real = onboard._backup

        def opened(name, read):
            os.chmod(path, 0o666)
            return real(name, read)

        with mock.patch.object(onboard, "_backup", opened):
            with self.assertRaisesRegex(ValueError, "left it alone"):
                self.pc.go("n", "y", "y")
        self.assertEqual((path.read_text(), stat.S_IMODE(path.stat().st_mode)), (before, 0o666))

    @unittest.skipIf(os.name == "nt", "permission bits")
    def test_a_folder_opened_to_others_stops_setup_before_it_is_made_private_again(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        path.write_text(json.dumps({"version": 1, "client_derived_routes": []}))
        before = path.read_text()
        for place, name in ((easy_setup, "choices"), (onboard, "_host_owned_paths")):
            real = getattr(place, name)

            def opened(*args, **kwargs):
                result = real(*args, **kwargs)
                os.chmod(path.parent, 0o777)
                return result

            with mock.patch.object(place, name, opened):
                with self.assertRaisesRegex(ValueError, "left it alone"):
                    self.pc.go("n", "y", "y")
            self.assertEqual((path.read_text(), stat.S_IMODE(path.parent.stat().st_mode)), (before, 0o777))
            os.chmod(path.parent, 0o700)

    @unittest.skipIf(os.name == "nt", "permission bits")
    def test_undoing_leaves_a_settings_file_opened_to_others_alone(self):
        real = store.atomic_write_bytes
        for first in (None, []):
            pc = Computer(self)
            path = Path(operator_settings.settings_path(pc.home, {}))
            if first is not None:
                store.atomic_write_json(str(path), {"version": 1, "client_derived_routes": first})

            def fails(name, data, **kwargs):
                if name == onboard._paths(pc.home)["claude_json"]:
                    os.chmod(path, 0o666)
                    raise OSError("stopped")
                real(name, data, **kwargs)

            with mock.patch.object(store, "atomic_write_bytes", fails), \
                    contextlib.redirect_stderr(io.StringIO()) as said:
                with self.assertRaisesRegex(OSError, "stopped"):
                    pc.go("y", "y")
            self.assertIn(str(path), said.getvalue())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o666)
            self.assertEqual(json.loads(path.read_text())["client_derived_routes"], ["peer"])

    def test_a_no_that_is_gone_from_the_file_at_the_end_is_never_done(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        real = onboard.apply
        for left in (None, {"allow_client_derived": True}):
            def lost(*args, **kwargs):
                real(*args, **kwargs)
                path.unlink()
                if left is not None:
                    path.write_text(json.dumps(left))

            with mock.patch.object(onboard, "apply", lost):
                with self.assertRaisesRegex(easy_setup.Stop, "changed while setup was running"):
                    self.pc.go("n", "y", "n")

    def test_a_file_that_stops_being_usable_at_the_end_is_never_taken_for_a_no(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        real = onboard.apply

        def damaged(*args, **kwargs):
            real(*args, **kwargs)
            path.write_text("{")

        with mock.patch.object(onboard, "apply", damaged):
            with self.assertRaisesRegex(easy_setup.Stop, "changed while setup was running"):
                self.pc.go("n", "y", "n")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes")
    def test_a_pipe_in_place_of_any_file_never_hangs_setup(self):
        path = operator_settings.settings_path(self.pc.home, {})
        real = onboard._backup

        def swapped(name, read):
            if not stat.S_ISFIFO(os.lstat(path).st_mode):
                os.unlink(path)
                os.mkfifo(path, 0o600)
            return real(name, onboard._bytes)

        with mock.patch.object(onboard, "_backup", swapped):
            with self.assertRaisesRegex(ValueError, "not an ordinary file"):
                self.pc.go("n", "y", "y")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes")
    def test_a_settings_file_swapped_for_a_pipe_never_hangs_setup(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        for step in ("sign_in", "choices", "live_check"):
            real = getattr(easy_setup, step)

            def swapped(*args, **kwargs):
                result = real(*args, **kwargs)
                path.unlink()
                os.mkfifo(path, 0o600)
                return result

            with mock.patch.object(easy_setup, step, swapped):
                with self.assertRaisesRegex(ValueError, "left it alone"):
                    self.pc.go("n", "y", "y")
            path.unlink()
            self.assertIn("Done.", self.pc.go("n", "y", "n"))

    def app_lists(self):
        paths = onboard._paths(self.pc.home)
        return [Path(paths[key]) for key in ("codex_toml", "claude_json")]

    def name_python(self, old, new):
        for path in self.app_lists():
            text = path.read_text(encoding="utf-8")
            self.assertIn(json.dumps(old), text)
            path.write_text(text.replace(json.dumps(old), json.dumps(new)), encoding="utf-8")

    def pythons(self):
        servers = [self.pc.codex_settings()["mcp_servers"], json.loads(self.app_lists()[1].read_text())["mcpServers"]]
        return {entry["command"] for entries in servers for entry in entries.values()}

    def client_routes(self):
        return sorted(operator_settings.client_derived_routes(self.pc.home, {}))

    def test_client_work_the_person_allowed_later_stays_allowed(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        for routes in (["peer"], ["execution", "peer"], []):
            for replies in ((), ("n", "y")):  # Kept, or asked again and answered by pressing Enter.
                path.write_text(json.dumps({"version": 1, "client_derived_routes": routes}))
                with self.subTest(routes=routes, replies=replies):
                    self.assertIn("Done.", self.pc.go(*replies))
                    self.assertEqual(self.client_routes(), routes)

    def test_the_answer_about_client_data_can_be_changed_later(self):
        self.pc.go()
        self.assertIn("own work, but not client data", self.pc.asked[0])
        self.pc.go("n", "y", "y")
        self.assertEqual((self.client_routes(), self.pc.ran), (["peer"], []))
        shared = Path(onboard._paths(self.pc.home)["shared"])
        self.assertIn("accepted for consultations only", shared.read_text())
        self.pc.go()
        self.assertIn("own work, and client data", self.pc.asked[0])
        self.assertEqual(self.client_routes(), ["peer"])
        self.assertIn("Client data is off now.", self.pc.go("n", "y", "n"))
        self.assertEqual(self.client_routes(), [])
        self.assertIn("Never route client-derived", shared.read_text())

    def test_a_no_leaves_the_setting_for_background_work_alone(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        for replies in (("n", "y", "n"), ("n", "n")):  # No to client data, and no to sharing any own work.
            path.write_text(json.dumps({"version": 1, "client_derived_routes": ["execution", "peer"]}))
            self.pc.go(*replies)
            self.assertEqual(self.client_routes(), ["execution"])

    def test_a_no_to_client_data_holds_at_once_and_a_yes_waits_for_the_live_check(self):
        self.pc.go("n", "y", "y")
        self.pc.version, self.pc.check_passes = "2.0", False
        with mock.patch.object(easy_setup, "live_check", side_effect=easy_setup.Stop("stopped")):
            with self.assertRaises(easy_setup.Stop):
                self.pc.go("n", "y", "n")
            self.assertEqual(self.client_routes(), [])
            with self.assertRaises(easy_setup.Stop):
                self.pc.go("n", "y", "y")
            self.assertEqual(self.client_routes(), [])

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_settings_file_that_cannot_be_used_stops_setup_before_the_question(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        mine = json.dumps({"version": 1, "client_derived_routes": ["execution", "peer"]})

        def shared():
            path.write_text(mine)
            path.chmod(0o620)

        def linked():
            path.with_name("elsewhere").write_text(mine)
            path.symlink_to("elsewhere")

        for spoil in (shared, linked, lambda: path.symlink_to("missing"), lambda: path.write_text("{")):
            path.unlink()
            spoil()
            found = (path.is_symlink(), path.exists() and path.read_text())
            for answer in ("y", "n", ""):
                with self.assertRaisesRegex(ValueError, "left it alone"):
                    self.pc.go("n", "y", answer)
                self.assertFalse([question for question in self.pc.asked if "client data" in question])
            self.assertEqual((path.is_symlink(), path.exists() and path.read_text()), found)

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_no_never_finishes_when_the_file_stops_being_usable(self):
        self.pc.go("n", "y", "y")
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        mine = json.dumps({"version": 1, "client_derived_routes": ["peer"], "note": "made-up"})
        path.write_text(mine)
        real_lock, real_answer = store.file_lock, easy_setup.client_data_answer

        def waiting(lock, *args, **kwargs):
            if lock.endswith("install.lock"):
                path.chmod(0o620)
            return real_lock(lock, *args, **kwargs)

        def asked(*args):
            path.chmod(0o620)
            return real_answer(*args)

        for patch in (mock.patch.object(store, "file_lock", waiting),
                      mock.patch.object(easy_setup, "client_data_answer", asked)):
            path.chmod(0o600)
            with patch, self.assertRaisesRegex(ValueError, "left it alone"):
                self.pc.go("n", "y", "n")
            self.assertEqual(path.read_text(), mine)

    def test_a_no_does_not_replace_a_change_made_while_it_waited(self):
        self.pc.go("n", "y", "y")
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        theirs = json.dumps({"version": 1, "client_derived_routes": ["execution", "peer"]})
        real = store.file_lock

        def late(lock, *args, **kwargs):
            if lock.endswith("install.lock"):
                path.write_text(theirs)
            return real(lock, *args, **kwargs)

        with mock.patch.object(store, "file_lock", late), self.assertRaisesRegex(easy_setup.Stop, "left it as it is"):
            self.pc.go("n", "y", "n")
        self.assertEqual(path.read_text(), theirs)

    def test_other_things_in_the_settings_file_are_kept(self):
        path = operator_settings.settings_path(self.pc.home, {})
        mine = {"version": 1, "client_derived_routes": ["execution"], "note": "made-up"}
        store.atomic_write_json(path, mine)
        self.pc.go("n", "y", "y")
        self.assertEqual(store.read_json(path), {**mine, "client_derived_routes": ["execution", "peer"]})
        self.pc.go("n", "y", "n")
        self.assertEqual(store.read_json(path), mine)

    @unittest.skipIf(os.name == "nt", "mode bits")
    def test_a_setting_that_stopped_being_trusted_meanwhile_is_not_replaced(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        mine = path.read_bytes()
        real = onboard.apply

        def late(*args, **kwargs):
            path.chmod(0o620)
            real(*args, **kwargs)

        with mock.patch.object(onboard, "apply", late), self.assertRaisesRegex(ValueError, "left it alone"):
            self.pc.go("n", "y", "y")
        self.assertEqual((path.read_bytes(), path.stat().st_mode & 0o777), (mine, 0o620))

    def test_a_setting_changed_meanwhile_is_not_replaced_by_the_answer(self):
        path = Path(operator_settings.settings_path(self.pc.home, {}))
        mine = json.dumps({"version": 1, "client_derived_routes": ["execution"]})
        with mock.patch.object(easy_setup, "live_check", lambda *args, **kwargs: path.write_text(mine)):
            with self.assertRaisesRegex(easy_setup.Stop, "changed while setup was running"):
                self.pc.go("n", "y", "y")
        self.assertEqual(path.read_text(), mine)
        real = onboard.apply

        def late(*args, **kwargs):  # As when setup had to wait for another installer.
            path.write_text(theirs)
            real(*args, **kwargs)

        theirs = json.dumps({"version": 1, "client_derived_routes": []})
        with mock.patch.object(onboard, "apply", late), self.assertRaisesRegex(ValueError, "changed while"):
            self.pc.go("n", "y", "y")
        self.assertEqual(path.read_text(), theirs)


def with_gemini(test, **kwargs):
    if os.name == "nt" and not kwargs.get("windows"):
        test.skipTest("Gemini isn't offered there")
    everyone = ("claude", "codex", "gemini")
    return Computer(test, **{"programs": everyone, "signed": everyone, **kwargs})


class GeminiTests(unittest.TestCase):
    def test_chosen_by_pressing_enter_when_installed_and_all_three_get_equal_access(self):
        pc = with_gemini(self)
        shown = pc.go()
        self.assertIn("[Y/n]", pc.gemini_asked[0])
        self.assertIn("36 short made-up questions", pc.asked[-1])
        self.assertIn("Claude and Codex plans and your Gemini sign-in", pc.asked[-1])
        for words in ("three companies, Anthropic, OpenAI and Google", "seen by all three"):
            self.assertIn(words, pc.asked[0])
        self.assertIn("Quit and reopen Claude, Codex and Gemini", shown)
        self.assertIn("Ask Gemini what it thinks", shown)
        peers = pc.settings()["peers"]
        self.assertEqual(peers["gemini"]["executable"], "/programs/gemini")
        self.assertEqual(peers["gemini"]["allowed_versions"], ["1.0"])
        self.assertEqual(len({tuple(peers[name]["allowed_source_classifications"]) for name in peers}), 1)
        entry = pc.gemini_servers()["agent-bridge"]
        self.assertEqual(entry["args"][-3:], ["serve-peer", "--caller", "gemini"])
        shared = Path(onboard._paths(pc.home)["shared"]).read_text()
        self.assertIn("Claude, Codex and Gemini are peers", shared)
        self.assertFalse(Path(pc.home, ".gemini", "GEMINI.md").exists())
        routes = json.loads(Path(operator_settings.settings_path(pc.home, {})).read_text())
        self.assertEqual(routes["client_derived_routes"], [])
        pc.go()
        self.assertEqual(pc.ran, [])

    def test_the_narrow_privacy_choice_covers_gemini_too(self):
        pc = with_gemini(self)
        pc.go("n", "y")
        self.assertEqual(pc.settings()["peers"]["gemini"]["allowed_source_classifications"],
                         ["public", "synthetic"])

    def test_a_no_while_changing_folders_holds_in_the_first_one_too(self):
        pc = with_gemini(self)
        pc.go()
        pc.version, pc.check_passes, pc.gemini_reply = "2.0", False, "n"
        with newer_copy(pc):
            with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
                pc.go()
            self.assertIsNotNone(config.load(pc.local).refuses_caller("gemini"))
            pc.check_passes, pc.gemini_reply = True, ""  # Enter keeps the no.
            self.assertIn("Done.", pc.go())
            self.assertIn("[y/N]", pc.gemini_asked[-1])
            self.assertFalse(config.load(config.local_config_path()).peer_enabled("gemini"))

    def test_a_no_to_gemini_holds_when_the_client_data_file_is_damaged(self):
        pc = with_gemini(self)
        pc.go()
        Path(operator_settings.settings_path(pc.home, {})).write_text("{")
        pc.gemini_reply = "n"
        with self.assertRaisesRegex(ValueError, "left it alone"):
            pc.go()
        self.assertFalse(config.load(pc.local).peer_enabled("gemini"))

    def test_a_no_keeps_settings_saved_meanwhile(self):
        pc = with_gemini(self)
        pc.go()
        pc.gemini_reply = "n"
        real, saved = easy_setup.onboard.settings_bytes, []

        def saved_meanwhile(overlay):
            if not saved:
                saved.append(json.loads(Path(pc.local).read_text()))
                saved[0]["peers"]["codex"]["timeout_seconds"] = 321
                Path(pc.local).write_text(json.dumps(saved[0]))
            return real(overlay)

        with mock.patch.object(easy_setup.onboard, "settings_bytes", saved_meanwhile):
            self.assertIn("Done.", pc.go())
        self.assertEqual(pc.settings()["peers"]["codex"]["timeout_seconds"], 321)
        self.assertFalse(config.load(pc.local).peer_enabled("gemini"))
        self.assertIn("Done.", pc.go())

    def test_not_chosen_leaves_gemini_alone(self):
        pc = Computer(self)
        with mock.patch.object(onboard, "_gemini_list", side_effect=AssertionError("nobody asked for Gemini")):
            shown = pc.go()
            self.assertIn("Done.", pc.go())
        self.assertIn("[y/N]", pc.gemini_asked[0])
        self.assertNotIn("Gemini", shown + "".join(pc.asked))
        self.assertEqual(pc.settings()["peers"]["gemini"], {"enabled": False})
        self.assertFalse(pc.gemini_file().parent.exists())
        self.assertNotIn("Gemini", Path(onboard._paths(pc.home)["shared"]).read_text())

    def test_sign_in_runs_without_paid_variables(self):
        pc = with_gemini(self, signed=("claude", "codex"))
        cloud = dict.fromkeys(("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GENAI_USE_VERTEXAI",
                               "GOOGLE_CLOUD_PROJECT", "CLOUDSDK_CONFIG"), "made-up")
        with mock.patch.dict(os.environ, cloud):
            pc.go()
        (command, kwargs), = [row for row in pc.ran if row[0][-1] == "login"]
        self.assertEqual(command, ["/programs/gemini", "login"])
        self.assertFalse({*cloud, *gemini_backend.BANNED_GEMINI_ENV_KEYS} & set(kwargs["env"]))
        self.assertNotIn("plan", pc.asked[0])

    def test_wanted_but_missing_gives_the_page(self):
        pc = Computer(self)
        pc.gemini_reply = "y"
        with self.assertRaisesRegex(easy_setup.Stop, "Gemini must be installed.*\n.*antigravity.google"):
            pc.go()
        self.assertEqual(pc.ran, [])

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_added_later_asks_the_privacy_question_again_and_turns_off_again(self):
        pc = Computer(self)
        pc.go()
        before = pc.settings()
        pc.programs.add("gemini")
        pc.signed.add("gemini")
        pc.go()  # The earlier no is kept.
        self.assertIn("[y/N]", pc.gemini_asked[0])
        self.assertEqual((pc.ran, pc.settings()), ([], before))
        other = {"command": "x", "args": []}
        store.atomic_write_json(str(pc.gemini_file()), {"theme": 1, "mcpServers": {"other": other}})
        pc.go("n", "y", "y")  # Client data for Claude and Codex says nothing about Google.
        self.assertEqual(operator_settings.client_derived_routes(pc.home, {}), {"peer"})
        pc.gemini_reply = "y"
        pc.go()
        self.assertIn("[y/N]", pc.asked[1])
        self.assertIn("seen by all three", pc.asked[0])
        self.assertEqual(operator_settings.client_derived_routes(pc.home, {}), frozenset())
        self.assertEqual(sorted(pc.gemini_servers()), ["agent-bridge", "other"])
        pc.gemini_reply = ""
        pc.go()  # The yes is kept.
        self.assertIn("[Y/n]", pc.gemini_asked[0])
        self.assertEqual(pc.ran, [])
        pc.gemini_reply = "n"
        self.assertIn("If Gemini is open, quit it too.", pc.go())
        self.assertEqual(pc.settings(), before)
        self.assertEqual(json.loads(pc.gemini_file().read_text()), {"theme": 1, "mcpServers": {"other": other}})

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_a_no_holds_at_once_even_when_setup_stops_or_an_app_is_open(self):
        def call(server, tool):
            return server.call_tool({"name": tool, "arguments": {}})["structuredContent"].get("error_category")

        pc = with_gemini(self)
        pc.go()
        # The apps start it without a path. One given a path must hold as well.
        servers = {caller: mcp_server.Server(caller, config.load(pc.local)) for caller in ("claude", "codex", "gemini")}
        with_path = mcp_server.Server("claude", config.load(pc.local), pc.local)
        asks = [("claude", "gemini_start"), ("codex", "gemini_continue"), ("gemini", "codex_start"),
                ("gemini", "claude_read")]
        for caller, tool in asks:
            self.assertNotEqual(call(servers[caller], tool), "peer_turned_off")
        yes, others = pc.settings(), pc.settings()["peers"]
        # The settings changed, so the live check is needed again, and it fails.
        pc.gemini_reply, pc.check_passes = "n", False
        for results in Path(pc.home, ".agent-bridge", "canary-results").glob("*.json"):
            results.unlink()
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(config, "load", side_effect=(
                lambda path=None, real=config.load: real(path or pc.local))):
            with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
                pc.go()
            self.assertEqual(pc.settings(), {**yes, "peers": {**others, "gemini": {"enabled": False}}})
            for caller, tool in asks:
                self.assertEqual(call(servers[caller], tool), "peer_turned_off")
            for caller, tool in (("claude", "gemini_read"), ("claude", "codex_start"), ("codex", "gemini_cancel")):
                self.assertNotEqual(call(servers[caller], tool), "peer_turned_off")
            good = Path(pc.local).read_bytes()
            Path(pc.local).write_text("{")
            for caller, tool in asks:
                self.assertEqual(call(servers[caller], tool), "peer_turned_off")
            self.assertEqual(call(with_path, "gemini_start"), "peer_turned_off")
            Path(pc.local).write_bytes(good)
            self.assertEqual(call(with_path, "gemini_start"), "peer_turned_off")
            # Finishing later still takes our entry out of Gemini's list.
            pc.check_passes = True
            self.assertIn("Done.", pc.go())
            self.assertNotIn("agent-bridge", pc.gemini_servers())

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_a_window_closed_while_gemini_is_turned_off_can_be_continued(self):
        pc = with_gemini(self)
        pc.go()
        pc.gemini_reply = "n"
        real = store.atomic_write_bytes
        for done_first in (False, True):
            def closed(path, content):
                if done_first:
                    real(path, content)
                raise KeyboardInterrupt

            with mock.patch.object(easy_setup.store, "atomic_write_bytes", closed), \
                    self.assertRaises(KeyboardInterrupt):
                pc.go()
        self.assertIn("Done.", pc.go())
        self.assertEqual(pc.settings()["peers"]["gemini"], {"enabled": False})

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_geminis_entry_follows_a_replaced_python(self):
        for reply in ("", "n"):
            with self.subTest(reply=reply):
                pc = with_gemini(self)
                pc.go()
                ours = pc.gemini_servers()["agent-bridge"]
                easy_setup.save_record(pc.home, {**easy_setup.load_record(pc.home), "python": "/gone/python3"})
                paths = onboard._paths(pc.home)
                for key in ("codex_toml", "claude_json", "gemini_json"):
                    path = Path(paths[key])
                    path.write_text(path.read_text().replace(json.dumps(ours["command"]), '"/gone/python3"'))
                pc.gemini_reply = reply
                self.assertIn("Done.", pc.go())
                self.assertEqual(pc.gemini_servers(), {} if reply else {"agent-bridge": ours})

    def test_someone_elses_entry_matters_only_with_gemini(self):
        for entry in ({"command": "x"}, None):
            pc = with_gemini(self)
            store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"agent-bridge": entry}})
            before = pc.gemini_file().read_bytes()
            with self.assertRaisesRegex(easy_setup.Stop, "different connection named agent-bridge"):
                pc.go()
            self.assertEqual((pc.ran, pc.asked), ([], []))
            self.assertFalse(os.path.exists(pc.local))
            pc.gemini_reply = "n"
            self.assertIn("Done.", pc.go())
            self.assertEqual(pc.gemini_file().read_bytes(), before)

    def test_someone_elses_entry_found_on_a_later_run_is_never_replaced(self):
        pc = Computer(self)
        pc.go()
        store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"agent-bridge": {"command": "x"}}})
        pc.programs.add("gemini")
        pc.signed.add("gemini")
        pc.gemini_reply = "y"
        before = pc.gemini_file().read_bytes(), Path(pc.local).read_bytes()
        with self.assertRaisesRegex(easy_setup.Stop, "different connection named agent-bridge"):
            pc.go()
        self.assertEqual(pc.ran, [])
        self.assertEqual((pc.gemini_file().read_bytes(), Path(pc.local).read_bytes()), before)

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_after_a_no_the_bridge_turns_gemini_away_whatever_its_list_says(self):
        def moved(file):
            real = file.with_name("synced.json")
            file.rename(real)
            file.symlink_to(real)

        def rewritten(file):
            servers = json.loads(file.read_text())["mcpServers"]
            file.write_text(json.dumps({"mcpServers": {"mine": {**servers["agent-bridge"], "env": {}}}}))

        for change in (moved, rewritten):
            pc = with_gemini(self)
            pc.go()
            self.assertIsNone(config.load(pc.local).refuses_caller("gemini"))
            change(pc.gemini_file())
            before = pc.gemini_file().read_bytes()
            pc.gemini_reply = "n"
            self.assertIn("Done.", pc.go())
            self.assertEqual(pc.gemini_file().read_bytes(), before)
            for server, options in ((mcp_server, ["--config", pc.local]),
                                    (orchestration_server, ["--config", "/not/read"])):
                said, real = io.StringIO(), config.load
                with self.subTest(server=server.__name__), contextlib.redirect_stderr(said), \
                        mock.patch.object(config, "load", lambda *args: real(*(args or (pc.local,)))):
                    self.assertEqual(server.main(["--caller", "gemini", *options]), 2)
                self.assertIn("Gemini is turned off in Agent Bridge", said.getvalue())
            for caller in ("claude", "codex"):
                self.assertIsNone(config.load(pc.local).refuses_caller(caller))
            pc.gemini_file().unlink()
            pc.gemini_reply = "y"
            pc.go()
            self.assertIsNone(config.load(pc.local).refuses_caller("gemini"))

    def test_settings_that_say_nothing_about_gemini_do_not_turn_it_away(self):
        for gemini in (None, {}, {"executable": "/programs/agy"}):
            raw = config.load(config.DEFAULT_CONFIG_PATH).raw
            raw["peers"].pop("gemini", None)
            if gemini is not None:
                raw["peers"]["gemini"] = gemini
            self.assertIsNone(config.Config(raw, "x").refuses_caller("gemini"))

    def test_older_answers_that_do_not_mention_gemini_never_keep_it_on(self):
        pc = with_gemini(self)
        pc.go()
        chosen = easy_setup.load_record(pc.home)["answers"]
        older = {key: value for key, value in chosen.items() if key != "gemini"}
        candidate = os.path.join(pc.home, "candidate.json")
        real = config.load
        with mock.patch.object(config, "load", lambda *args: real(*(args or (pc.local,)))):
            with self.assertRaisesRegex(ValueError, "do not mention it"):
                onboard.stage(older, candidate, home=pc.home)
            onboard.stage(chosen, candidate, home=pc.home)
            plan = Path(candidate + ".onboarding-plan.json")
            pins = json.loads(plan.read_text())["pins"]
            pins.pop("gemini")
            plan.write_text(json.dumps({**json.loads(plan.read_text()), "pins": pins,
                                        "answers_sha256": onboard._sha(older)}))
            with self.assertRaisesRegex(ValueError, "Gemini setting no longer matches"):
                onboard.check_apply(older, candidate, "/r", config.REPO_ROOT, home=pc.home)

    def test_the_settings_must_match_the_answer_about_gemini(self):
        real = config.load

        def switched_off(*args):
            active = real(*args)
            active.raw["peers"]["gemini"]["enabled"] = False
            return active

        pc = with_gemini(self)
        with mock.patch.object(config, "load", switched_off):
            pc.go()
        self.assertIn("36 short", pc.asked[-1])
        candidate = Path(pc.home, ".agent-bridge", "candidates", "guided.json")
        raw = json.loads(candidate.read_text())
        self.assertIs(raw["peers"]["gemini"]["enabled"], True)
        raw["peers"]["gemini"]["enabled"] = False
        candidate.write_text(json.dumps(raw))
        plan = Path(str(candidate) + ".onboarding-plan.json")
        plan.write_text(json.dumps({**json.loads(plan.read_text()),
                                    "effective_config_sha256": config.effective_config_sha256(raw)}))
        with self.assertRaisesRegex(ValueError, "Gemini setting no longer matches"):
            onboard.check_apply(easy_setup.load_record(pc.home)["answers"], str(candidate), "/r",
                                config.REPO_ROOT, home=pc.home)

    def test_an_empty_list_file_is_filled_in(self):
        pc = with_gemini(self)
        pc.gemini_file().parent.mkdir(parents=True)
        pc.gemini_file().write_text("")
        pc.go()
        self.assertEqual(list(pc.gemini_servers()), ["agent-bridge"])

    def test_removing_takes_out_only_our_entry(self):
        pc = with_gemini(self)
        store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"other": {"command": "x"}}})
        pc.go()
        answers = onboard.load_answers(easy_setup.record_path(pc.home))
        planned = onboard.plan(answers, config.REPO_ROOT)["registrations"]
        self.assertIn(("Gemini", "agent-bridge"), [(row["target"], row["name"]) for row in planned])
        report = onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)
        self.assertFalse(report["preserved_conflicts"], report)
        self.assertEqual(list(pc.gemini_servers()), ["other"])

    def test_an_entry_the_person_added_is_never_taken_out(self):
        pc = with_gemini(self)
        mine = {"mcpServers": {"agent-bridge": onboard._command("gemini", config.REPO_ROOT)}}
        store.atomic_write_json(str(pc.gemini_file()), mine)
        for _ in range(2):  # A second run does not make it ours.
            pc.go()
        answers = onboard.load_answers(easy_setup.record_path(pc.home))
        report = onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)
        self.assertEqual(report["preserved_conflicts"], [
            f"{pc.gemini_file()}: agent-bridge mentions Agent Bridge or its folder; "
            "remove it if it starts Agent Bridge"])
        pc.go()
        pc.gemini_reply = "n"
        pc.go()
        self.assertEqual(json.loads(pc.gemini_file().read_text()), mine)
        self.assertIsNotNone(config.load(pc.local).refuses_caller("gemini"))

    def test_after_removing_an_entry_added_by_hand_is_the_persons_own(self):
        pc = with_gemini(self)
        pc.go()
        entry = pc.gemini_servers()["agent-bridge"]
        answers = onboard.load_answers(easy_setup.record_path(pc.home))
        for expected in ([], ["agent-bridge"]):
            onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)
            self.assertEqual(list(pc.gemini_servers()), expected)
            store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"agent-bridge": entry}})

    def test_a_no_is_saved_when_geminis_folder_is_read_only(self):
        pc = with_gemini(self)
        pc.go()
        before, real = pc.gemini_file().read_bytes(), store.atomic_write_bytes

        def write(path, *args, **kwargs):
            if os.path.dirname(path) == str(pc.gemini_file().parent):
                raise PermissionError(path)
            return real(path, *args, **kwargs)

        patch = mock.patch.object(store, "atomic_write_bytes", write)
        patch.start()
        self.addCleanup(patch.stop)
        pc.gemini_reply = "n"
        self.assertIn("Done.", pc.go())
        self.assertIsNotNone(config.load(pc.local).refuses_caller("gemini"))
        self.assertEqual(pc.gemini_file().read_bytes(), before)
        pc.gemini_reply = "y"  # Nothing to write there, so a yes works too.
        self.assertIn("Done.", pc.go())
        self.assertIsNone(config.load(pc.local).refuses_caller("gemini"))

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_a_linked_list_with_our_entry_can_be_turned_on_again(self):
        pc = with_gemini(self)
        pc.go()
        real = pc.gemini_file().with_name("synced.json")
        pc.gemini_file().rename(real)
        pc.gemini_file().symlink_to(real)
        for reply in "ny":
            pc.gemini_reply = reply
            self.assertIn("Done.", pc.go())
        self.assertIsNone(config.load(pc.local).refuses_caller("gemini"))
        self.assertTrue(pc.gemini_file().is_symlink())

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_settings_staged_before_a_no_do_not_undo_it(self):
        pc = Computer(self)
        real = config.load
        candidate = os.path.join(pc.home, "candidate.json")
        pc.go()
        with mock.patch.object(config, "load", lambda *args: real(*(args or (pc.local,)))):
            older = {key: value for key, value in easy_setup.load_record(pc.home)["answers"].items()
                     if key != "gemini"}
            settings = pc.settings()
            Path(pc.local).write_text(json.dumps({**settings, "peers": {
                key: value for key, value in settings["peers"].items() if key != "gemini"}}))
            onboard.stage(older, candidate, home=pc.home)
            onboard.check_apply(older, candidate, "/r", config.REPO_ROOT, home=pc.home)
            Path(pc.local).write_text(json.dumps(settings))
            with self.assertRaisesRegex(ValueError, "turned off after"):
                onboard.check_apply(older, candidate, "/r", config.REPO_ROOT, home=pc.home)
            onboard.stage(older, candidate, home=pc.home)
            onboard.check_apply(older, candidate, "/r", config.REPO_ROOT, home=pc.home)
            self.assertIsNotNone(config.load_effective(candidate).refuses_caller("gemini"))

    def test_the_guided_notes_work_as_answers_however_the_name_is_typed(self):
        pc = Computer(self)
        pc.go()
        path = Path(easy_setup.record_path(pc.home))
        answers = onboard.load_answers(str(path))
        typed = path.with_name(path.name.upper())
        for copy in ("", ".copy"):
            Path(str(typed) + copy).write_bytes(Path(str(path) + copy).read_bytes())
        self.assertEqual(onboard.load_answers(str(typed)), answers)
        with mock.patch.object(onboard, "apply") as applied, contextlib.redirect_stdout(io.StringIO()):
            onboard.main(["apply", "--answers", str(path), "--candidate", "/c", "--results", "/r"])
        self.assertEqual(applied.call_args.args[0], answers)

    def test_removing_names_every_entry_that_mentions_the_folder(self):
        pc = with_gemini(self)
        pc.go()
        entry, root = pc.gemini_servers()["agent-bridge"], config.REPO_ROOT
        answers = onboard.load_answers(easy_setup.record_path(pc.home))
        without = {key: value for key, value in answers.items() if key != "gemini"}
        for mine in (entry, {"command": "sh", "args": ["-c", f"exec '{root}/bin/agent-bridge-mcp' --caller gemini"]},
                     {"command": "sh", "args": ["-c", f"cd {root} && python3 setup_bridge.py serve-peer"]},
                     {"command": "python3", "args": ["-m", "mine"], "env": {"PYTHONPATH": f"/x:{root}/src"}},
                     {"command": "./run", "cwd": root}, {"command": "agent-bridge-mcp"}):
            store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {
                "mine": mine, "other": {"command": "x", "args": [root + "-other/docs"]}}})
            for chosen in (without, answers):
                with self.subTest(mine):
                    report = onboard.uninstall(chosen, root, home=pc.home, apply_changes=True)
                    self.assertEqual(report["preserved_conflicts"], [
                        f"{pc.gemini_file()}: mine mentions Agent Bridge or its folder; "
                        "remove it if it starts Agent Bridge"])
            self.assertEqual(sorted(pc.gemini_servers()), ["mine", "other"])

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_removing_names_an_entry_that_comes_back_once(self):
        for extra in ({}, {"env": {}}):
            pc = with_gemini(self)
            pc.go()
            answers = onboard.load_answers(easy_setup.record_path(pc.home))
            back = json.dumps({"mcpServers": {"agent-bridge": {**pc.gemini_servers()["agent-bridge"], **extra}}})
            real = onboard._commit_updates

            def commit(*args, **kwargs):
                done = real(*args, **kwargs)
                pc.gemini_file().write_text(back)
                return done

            with self.subTest(extra), mock.patch.object(onboard, "_commit_updates", commit):
                report = onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)
                self.assertEqual(len(report["preserved_conflicts"]), 1, report)
                self.assertIn("agent-bridge mentions Agent Bridge", report["preserved_conflicts"][0])
            pc.gemini_file().write_text(json.dumps({"mcpServers": {"agent-bridge": {"command": "agent-bridge-mcp"}}}))
            report = onboard.uninstall(answers, config.REPO_ROOT, home=pc.home, apply_changes=True)
            self.assertEqual(sum("mcp_config.json" in line for line in report["preserved_conflicts"]), 1, report)

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_answers_staged_before_gemini_was_turned_on_are_refused(self):
        pc = Computer(self)
        pc.go()
        chosen = easy_setup.load_record(pc.home)["answers"]
        older = {key: value for key, value in chosen.items() if key != "gemini"}
        candidate, real = os.path.join(pc.home, "candidate.json"), config.load
        with mock.patch.object(config, "load", lambda *args: real(*(args or (pc.local,)))):
            onboard.stage(older, candidate, home=pc.home)
            onboard.check_apply(older, candidate, "/r", config.REPO_ROOT, home=pc.home)
            pc.programs.add("gemini")
            pc.signed.add("gemini")
            pc.gemini_reply = "y"
            pc.go()
            before = pc.files()
            with self.assertRaisesRegex(ValueError, "do not mention it"):
                onboard.check_apply(older, candidate, "/r", config.REPO_ROOT, home=pc.home)
            self.assertEqual(pc.files(), before)

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_the_manual_report_always_says_to_quit_gemini_after_a_no(self):
        pc = with_gemini(self)
        pc.go()
        pc.gemini_file().write_text('{"mcpServers": {}}')  # Taken out by hand first.
        printed, real = io.StringIO(), onboard.apply

        def apply(*args, **kwargs):
            with contextlib.redirect_stdout(printed):
                return real(*args, **kwargs)

        pc.gemini_reply = "n"
        with mock.patch.object(onboard, "apply", apply):
            pc.go()
        self.assertIn("If Gemini is open, quit it.", json.loads(printed.getvalue())["gemini_note"])

    def test_windows_is_not_asked(self):
        pc = with_gemini(self, windows=True)
        shown = pc.go()
        self.assertEqual(pc.gemini_asked, [])
        self.assertIn("Gemini isn't part of the Windows setup yet.", shown)
        self.assertNotIn("gemini", json.dumps(pc.settings()))
        self.assertFalse(pc.gemini_file().exists())
        # A yes from before does not come back, and the manual route refuses it too.
        record = easy_setup.load_record(pc.home)
        chosen = {**record["answers"], "gemini": {"enabled": True}}
        self.assertEqual(easy_setup.choices(pc.home, {"answers": chosen}, None, lambda _: "")["gemini"],
                         {"enabled": False})
        with mock.patch.object(onboard.os, "name", "nt"), self.assertRaisesRegex(ValueError, "Windows setup yet"):
            onboard.refuse_gemini_on_windows(chosen)


class ManualUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.pc = Computer(self)
        self.old = tempfile.TemporaryDirectory()
        self.addCleanup(self.old.cleanup)
        self.root = os.path.realpath(self.old.name)
        Path(self.root, "setup_bridge.py").write_bytes((ROOT / "setup_bridge.py").read_bytes())
        self.local = Path(self.root, "config", "local.json")
        self.answers = Path(onboard.default_answers_path(self.pc.home))
        self.paths = {key: Path(path) for key, path in onboard._paths(self.pc.home).items()}
        patch = mock.patch.object(config, "local_config_path", side_effect=lambda folder=None: str(
            self.local if (folder or config.REPO_ROOT) == self.root else self.pc.local))
        patch.start()
        self.addCleanup(patch.stop)

    def install(self, *, settings=None, python=None, **choices):
        raw = {"version": 1, "directions": "both",
               "targets": {"codex": True, "claude_code": True, "claude_desktop": True},
               "privacy": {"mode": "baseline"}, "local_ollama": {"enabled": False}, **choices}
        self.paths["desktop_json"].parent.mkdir(parents=True)
        store.atomic_write_json(str(self.answers), raw)
        if settings:
            store.atomic_write_json(str(self.local), settings)
        answers = onboard.load_answers(str(self.answers))
        candidate = os.path.join(self.pc.home, "manual-candidate.json")
        results = os.path.join(self.pc.home, "manual-results.json")
        with mock.patch.object(config, "REPO_ROOT", self.root), mock.patch.object(
                onboard, "_portable_python", return_value=python or os.path.abspath(sys.executable)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.ExitStack() as stack:
            extra = {}
            if answers["automatic_delegation"]["enabled"]:
                stack.enter_context(mock.patch.object(onboard, "delegation_platform_blocker", return_value=None))
                stack.enter_context(mock.patch.object(onboard.delegation, "validate_evidence",
                                                      return_value={"overall": "ready"}))
                stack.enter_context(mock.patch.object(onboard, "_install_gate", return_value={}))
                extra["delegation_results"] = results
            onboard.stage(answers, candidate, self.root, home=self.pc.home)
            store.atomic_write_json(results, evidence(config.load_effective(candidate),
                                                      setup_cmd.CANARY_VERIFICATION_PROFILE))
            onboard.apply(answers, candidate, results, self.root, home=self.pc.home, **extra)

    def registration(self, key="codex_toml", name="claude-peer"):
        servers = (self.pc.codex_settings()["mcp_servers"] if key == "codex_toml" else
                   store.read_json(str(self.paths[key]))["mcpServers"])
        return servers[name]

    def refused(self, message, *replies):
        before, settings = self.pc.files(), self.local.read_bytes()
        with self.assertRaisesRegex(easy_setup.Stop, message):
            self.pc.go(*replies)
        self.assertEqual(self.pc.files(), before)
        self.assertEqual(self.local.read_bytes(), settings)
        self.assertEqual(self.pc.ran, [])

    def test_moves_a_manual_install_and_keeps_its_settings(self):
        codex_home = os.path.join(self.pc.home, "other-codex")
        self.install(settings={"no_auto_models": ["test-model"],
                               "peers": {"codex": {"codex_home": codex_home, "timeout_seconds": 73},
                                         "claude": {"model": "opus"}}},
                     client_derived_routes=["peer", "execution"])
        old = self.local.read_bytes()
        self.pc.version = "2.0"
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.pc.asked[0], f"Agent Bridge is already set up on this computer, from {self.root}. "
                                          "Upgrade it and keep its settings? [Y/n] ")
        for key, name, caller in (("codex_toml", "claude-peer", "codex"),
                                  ("claude_json", "codex-peer", "claude"),
                                  ("desktop_json", "codex-peer", "claude")):
            self.assertEqual(self.registration(key, name), onboard._command(caller, REPO))
        self.assertEqual(self.local.read_bytes(), old)
        local = self.pc.settings()
        self.assertEqual(local["no_auto_models"], ["test-model"])
        self.assertEqual(local["peers"]["claude"]["model"], "opus")
        self.assertEqual(local["peers"]["codex"]["codex_home"], codex_home)
        self.assertEqual(local["peers"]["codex"]["timeout_seconds"], 73)
        self.assertEqual(local["peers"]["codex"]["allowed_versions"], ["2.0"])
        self.assertEqual(operator_settings.client_derived_routes(self.pc.home), {"peer", "execution"})
        self.assertEqual(onboard.saved_choices(self.pc.home), easy_setup.record_path(self.pc.home))

    def test_same_folder_keeps_the_local_model_and_custom_privacy(self):
        self.pc.programs.add("gemini")
        local = {"enabled": True, "model": "test-model", "endpoint": "http://127.0.0.1:11434",
                 "allow_internal": False}
        privacy = {"mode": "custom", "peers": {"claude": ["synthetic"], "codex": ["public", "synthetic"]}}
        self.install(local_ollama=local, privacy=privacy)
        original = self.registration("claude_json", "local-peer")
        with mock.patch.object(config, "REPO_ROOT", self.root):
            self.assertIn("Done.", self.pc.go())
        kept = easy_setup.load_record(self.pc.home)["answers"]
        self.assertEqual((kept["local_ollama"], kept["privacy"]), (local, privacy))
        self.assertEqual(self.registration("claude_json", "local-peer"), original)
        self.assertEqual(store.read_json(str(self.local))["peers"]["claude"]["allowed_source_classifications"],
                         ["synthetic"])

    def test_a_gone_folder(self):
        self.install()
        self.old.cleanup()
        self.assertIn("settings file is missing", self.pc.go())
        self.assertEqual(self.registration(), onboard._command("codex", REPO))

    def test_a_gone_python(self):
        self.install(python=os.path.join(self.pc.home, "gone", "python"))
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.pc.kinds(), ["check"])
        self.assertEqual(self.registration(), onboard._command("codex", REPO))

    def test_no_leaves_everything_as_it_was(self):
        self.install()
        self.refused("Nothing was changed", "n")
        self.assertEqual(len(self.pc.asked), 1)

    def test_delegation_uses_the_existing_upgrade_guide(self):
        self.install(automatic_delegation={"enabled": True})
        self.refused("can't move background building yet.*Upgrading from an earlier version")
        self.assertEqual(self.pc.asked, [])

    def test_entries_must_agree_on_the_folder_and_python(self):
        self.install()
        path = self.paths["desktop_json"]
        before = path.read_text(encoding="utf-8")
        for key in ("command", "args"):
            raw = json.loads(before)
            entry = raw["mcpServers"]["codex-peer"]
            if key == "command":
                entry[key] = os.path.join(self.pc.home, "different-python")
            else:
                entry[key][0] = os.path.join(self.pc.home, "different-folder", "setup_bridge.py")
            store.atomic_write_json(str(path), raw)
            self.refused("codex-peer entry in .*claude_desktop_config.json")
            self.assertEqual(self.pc.asked, [])

    def test_an_edited_managed_block_is_left_alone(self):
        self.install()
        path = self.paths["codex_toml"]
        before = path.read_text(encoding="utf-8")
        path.write_text(before.replace('[mcp_servers."claude-peer"]', '# kept\n[mcp_servers."claude-peer"]'),
                        encoding="utf-8")
        self.refused("claude-peer entry in .*config.toml")
        self.assertEqual(self.pc.asked, [])
        path.write_text("[broken", encoding="utf-8")
        self.refused("can't read the server list in .*config.toml")
        self.assertEqual(self.pc.asked, [])

    def test_missing_or_mismatched_answers_are_left_alone(self):
        self.install()
        raw = store.read_json(str(self.answers))
        self.answers.unlink()
        self.refused("claude-peer entry in .*config.toml.*restore the original answers file")
        raw["targets"]["claude_desktop"] = False
        store.atomic_write_json(str(self.answers), raw)
        self.refused("codex-peer entry in .*claude_desktop_config.json")
        self.assertEqual(self.pc.asked, [])

    def test_failed_live_check_leaves_earlier_registrations_byte_for_byte(self):
        self.install()
        paths = [self.paths[key] for key in ("codex_toml", "claude_json", "desktop_json", "shared", "receipt")]
        paths.append(self.local)
        before = [path.read_bytes() for path in paths]
        self.pc.check_passes = False
        with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
            self.pc.go()
        self.assertEqual(before, [path.read_bytes() for path in paths])
        self.assertFalse(os.path.exists(self.pc.local))
        self.pc.check_passes = True
        self.assertIn("Done.", self.pc.go())
        self.assertFalse(any("Upgrade it" in question for question in self.pc.asked))

    def test_a_window_closed_just_before_apply_keeps_the_source_for_retry(self):
        self.install(settings={"no_auto_models": ["test-model"]})
        with mock.patch.object(onboard, "apply", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pc.go()
        self.assertEqual(self.registration()["args"][0], os.path.join(self.root, "setup_bridge.py"))
        self.assertIn("Done.", self.pc.go())
        self.assertFalse(any("Upgrade it" in question for question in self.pc.asked))
        self.assertEqual(self.pc.kinds(), [])
        self.assertEqual(self.pc.settings()["no_auto_models"], ["test-model"])

    def test_a_no_to_client_data_leaves_no_older_yes_behind(self):
        self.install(settings={"client_derived_routes": ["peer"]})
        answer = Path(operator_settings.settings_path(self.pc.home))
        answer.unlink(missing_ok=True)
        self.assertIn("Done.", self.pc.go("y", "n", "y", "n", "y"))
        self.assertEqual(operator_settings.client_derived_routes(self.pc.home), frozenset())
        self.assertNotIn("client_derived_routes", self.pc.settings())

    def closed_just_before_apply(self, **choices):
        self.install(**choices)
        with mock.patch.object(onboard, "apply", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.pc.go()

    def test_a_window_closed_just_before_apply_can_go_on_in_the_earlier_folder(self):
        self.closed_just_before_apply(settings={"no_auto_models": ["test-model"]})
        with mock.patch.object(config, "REPO_ROOT", self.root):
            shown = self.pc.go()
        self.assertIn("Done.", shown)
        self.assertNotIn("no longer needed", shown)
        self.assertEqual(self.registration()["args"][0], os.path.join(self.root, "setup_bridge.py"))
        self.assertEqual(store.read_json(str(self.local))["no_auto_models"], ["test-model"])

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_a_closed_window_then_a_no_to_gemini_never_locks_setup(self):
        self.pc.programs.add("gemini")
        self.pc.signed.add("gemini")
        self.closed_just_before_apply(gemini={"enabled": True})
        self.pc.gemini_reply, self.pc.check_passes = "n", False
        with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
            self.pc.go()
        self.pc.check_passes = True
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.pc.gemini_servers(), {})

    def test_an_unfinished_answer_the_file_disagrees_with_is_asked_again(self):
        self.install()
        self.old.cleanup()
        self.pc.check_passes = False
        with self.assertRaises(easy_setup.Stop):
            self.pc.go()
        store.atomic_write_json(operator_settings.settings_path(self.pc.home),
                                {"version": 1, "client_derived_routes": ["peer"]})
        self.pc.check_passes = True
        self.assertIn("Done.", self.pc.go())
        self.assertFalse(any("Keep that choice?" in question for question in self.pc.asked))

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_keeps_enabled_gemini(self):
        self.pc.programs.add("gemini")
        self.pc.signed.add("gemini")
        self.install(gemini={"enabled": True})
        self.assertIn("Done.", self.pc.go())
        self.assertTrue(self.pc.gemini_asked[0].endswith("[Y/n] "))
        self.assertEqual(self.pc.gemini_servers()["agent-bridge"], onboard._command("gemini", REPO))
        self.assertTrue(self.pc.settings()["peers"]["gemini"]["enabled"])

    @unittest.skipIf(os.name == "nt", "Gemini isn't offered there")
    def test_a_no_turns_gemini_off_early_and_saves_its_other_preferences(self):
        self.pc.programs.add("gemini")
        self.pc.signed.add("gemini")
        self.install(gemini={"enabled": True}, settings={"peers": {"gemini": {"timeout_seconds": 73}}})
        self.pc.gemini_reply, self.pc.check_passes = "n", False
        before = self.pc.gemini_file().read_bytes()
        with self.assertRaisesRegex(easy_setup.Stop, "earlier setup is still on"):
            self.pc.go()
        disabled = {"enabled": False, "timeout_seconds": 73}
        self.assertEqual(store.read_json(str(self.local))["peers"]["gemini"], disabled)
        self.assertEqual(self.pc.gemini_file().read_bytes(), before)
        self.pc.check_passes = True
        self.assertIn("Done.", self.pc.go())
        self.assertEqual(self.pc.settings()["peers"]["gemini"], disabled)
        self.assertEqual(self.pc.gemini_servers(), {})


class OtherSetupTests(unittest.TestCase):
    def check(self, prepare):
        pc = Computer(self)
        prepare(pc)
        before = pc.files()
        with self.assertRaisesRegex(easy_setup.Stop, "set up another way"):
            pc.go()
        self.assertEqual((pc.ran, pc.asked), ([], []))
        self.assertEqual(pc.files(), before)

    def test_a_bridge_connection_in_gemini(self):
        gemini = ["--caller", "gemini"]
        for entry in ({"command": "py", "args": ["/x/setup_bridge.py", "serve-peer", *gemini]},
                      {"command": "/x/bin/agent-bridge-mcp", "args": gemini},
                      {"command": "sh", "args": ["-c", "exec '/x y/bin/agent-bridge-mcp' --caller gemini"]},
                      {"command": "C:\\x\\bin\\agent-bridge-mcp.cmd", "args": gemini},
                      {"command": "/x/bin/agent-bridge-orchestration"},
                      {"command": "python3", "args": ["-P", "-m", "agent_bridge.mcp_server", *gemini]}):
            with self.subTest(entry):
                pc = with_gemini(self)
                store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"mine": entry}})
                with self.assertRaisesRegex(easy_setup.Stop, "different connection named mine"):
                    pc.go()
                self.assertEqual((pc.ran, pc.asked, os.path.exists(pc.local)), ([], [], False))
                pc.gemini_reply = "n"  # Of no concern to someone who doesn't use Gemini.
                self.assertIn("Done.", pc.go())

    def test_a_direct_connection_in_codex(self):
        def prepare(pc):
            path = Path(onboard._paths(pc.home)["codex_toml"])
            path.parent.mkdir(parents=True)
            path.write_text('[mcp_servers.mine]\ncommand = "/x/bin/agent-bridge-mcp"\nargs = ["--caller", "codex"]\n')

        self.check(prepare)

    def test_an_unrelated_connection_does_not_stop_setup(self):
        pc = Computer(self)
        store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {
            "files": {"command": "npx", "args": ["files-server", "/x/agent-bridge", "/x/agent-bridge/docs"]}}})
        self.assertIn("Done.", pc.go())
        folder = os.path.join(pc.home, "agent-bridge-mcp")  # A folder, whatever its name.
        os.mkdir(folder)
        self.assertFalse(onboard.looks_like_a_bridge({"command": "npx", "args": ["files-server", folder]}))

    def test_settings_made_by_hand(self):
        self.check(lambda pc: Path(pc.local).write_text("{}"))

    def test_settings_kept_in_another_file(self):
        self.check(lambda pc: os.environ.update(AGENT_BRIDGE_CONFIG="/other/config.json"))

    def test_manual_answers_with_client_work_on_are_never_reused(self):
        def prepare(pc):
            store.atomic_write_json(onboard.default_answers_path(pc.home),
                                    {"version": 1, "client_derived_routes": ["peer", "execution"]})
            Path(pc.local).write_text("{}")
        self.check(prepare)

    def test_the_claude_plugin(self):
        self.check(lambda pc: store.atomic_write_json(packaged.config_path(pc.home), {}))

    def test_a_connection_in_claude(self):
        self.check(lambda pc: Path(pc.home, ".claude.json").write_text('{"mcpServers": {"codex-peer": {}}}'))

    def test_a_connection_in_codex_even_with_a_byte_order_mark(self):
        def prepare(pc):
            Path(pc.home, ".codex").mkdir()
            Path(pc.home, ".codex", "config.toml").write_text(
                '[mcp_servers.claude-peer]\ncommand = "x"\n', encoding="utf-8-sig")
        self.check(prepare)


class PlanTests(unittest.TestCase):
    def test_only_a_reported_plan_counts(self):
        known = {"state": "signed_in", "apiProvider": "firstParty"}
        token = {**known, "authMethod": "oauth_token", "credential_source": "setup_token"}
        for peer, status, plan in (
                ("claude", {**known, "authMethod": "claude.ai", "subscriptionType": "pro"}, True),
                ("claude", token, True), ("claude", {}, False),
                ("claude", {**known, "authMethod": "claude.ai"}, False),
                ("claude", {**known, "authMethod": "api_key"}, False),
                ("claude", {**token, "authMethod": "api_key"}, False),
                ("claude", {**token, "credential_source": "login"}, False),
                ("claude", {**token, "apiProvider": "bedrock"}, False),
                ("claude", {**token, "state": "unknown"}, False),
                ("claude", {"state": "signed_in", "credential_source": "setup_token"}, False),
                ("codex", {"authMethod": "chatgpt"}, True), ("codex", {"authMethod": "api_key"}, False),
                ("codex", {}, False)):
            with mock.patch("agent_bridge.health.auth_status", return_value=status):
                self.assertEqual(setup_cmd.uses_plan(peer, "/x", "/h"), plan, (peer, status))


class DoubleClickTests(unittest.TestCase):
    def setUp(self):
        self.windows = (ROOT / "Set up Agent Bridge.cmd").read_bytes()

    def test_windows_file_uses_windows_line_endings(self):
        self.assertEqual(self.windows.count(b"\n"), self.windows.count(b"\r\n"))

    def test_windows_file_turns_off_automatic_python_installs_before_looking(self):
        off = self.windows.index(b'set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"')
        self.assertLess(off, self.windows.index(b"call :find"))

    @unittest.skipUnless(os.name == "nt", "runs the Windows file")
    def test_only_yes_installs_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "a & b (1)")
            folder.mkdir()
            (folder / "start.cmd").write_bytes(self.windows)
            (folder / "setup_bridge.py").write_text("")
            Path(tmp, "winget.cmd").write_text("@echo ASKED-WINGET\r\n")
            env = {**os.environ, "LOCALAPPDATA": tmp,
                   "PATH": tmp + ";" + os.path.join(os.environ["SystemRoot"], "System32")}
            for reply, installs in (("", False), ("n", False), ("nope", False), ("q", False), ("y", True),
                                    ("YES", True)):
                done = subprocess.run(["cmd", "/c", "start.cmd"], cwd=folder, env=env, input=reply + "\r\n\r\n",
                                      capture_output=True, text=True, timeout=60, check=False)
                self.assertIn("needs Python", done.stdout)
                self.assertEqual("ASKED-WINGET" in done.stdout, installs, (reply, done.stdout, done.stderr))

    @unittest.skipUnless(os.name == "nt", "runs the Windows file")
    def test_neither_an_answer_nor_the_current_folder_can_start_a_program(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, planted = Path(tmp, "bridge"), Path(tmp, "planted")
            folder.mkdir(), planted.mkdir()
            (folder / "start.cmd").write_bytes(self.windows)
            (folder / "setup_bridge.py").write_text("")
            Path(tmp, "winget.cmd").write_text("@echo ASKED-WINGET\r\n")
            for name in ("py", "python", "winget"):
                (planted / (name + ".cmd")).write_text("@echo ran>ran.txt\r\n")
            env = {**os.environ, "LOCALAPPDATA": tmp,
                   "PATH": tmp + ";" + os.path.join(os.environ["SystemRoot"], "System32")}
            for reply in ('n" & echo ran>ran.txt & rem "', 'x"=="x" echo ran>ran.txt & rem ', "%OS%", "!OS!", "y"):
                done = subprocess.run(["cmd", "/c", str(folder / "start.cmd")], cwd=planted, env=env,
                                      input=reply + "\r\n\r\n", capture_output=True, text=True, timeout=60,
                                      check=False)
                self.assertFalse((planted / "ran.txt").exists(), (reply, done.stdout, done.stderr))
                self.assertEqual("ASKED-WINGET" in done.stdout, reply == "y", (reply, done.stdout, done.stderr))

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_mac_file_can_be_opened(self):
        self.assertTrue(os.access(ROOT / "Set up Agent Bridge.command", os.X_OK))


if __name__ == "__main__":
    unittest.main()
