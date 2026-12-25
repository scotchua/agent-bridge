"""The guided setup, offline.

Programs, sign-ins and the live check are stand-ins. Staging, the evidence
check and the final step are the real ones, in a throwaway home.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge import (config, easy_setup, onboard, operator_settings, packaged,  # noqa: E402
                          python_runtime, setup_cmd, store)
from agent_bridge.backends import gemini_backend  # noqa: E402

QUESTION = "Do you also want to use Google's Gemini?"


def evidence(candidate):
    """What a complete passing live check writes."""
    peers = ("claude", "codex", "gemini") if candidate.peer_enabled("gemini") else ("claude", "codex")
    directions = [f"{source}->{target}" for source in peers for target in peers if source != target]
    rows, timeouts = [], []
    for direction in directions:
        good = {"direction": direction, "status": "complete", "contract_valid": True}
        rows += [{**good, "kind": "one-turn 1"}]
        for n in range(1, 2):
            rows += [{**good, "kind": f"3-turn {n} t{turn}", "peer_session_id": f"{direction}{n}",
                      "session_id_as_intended": True} for turn in (1, 2, 3)]
        rows.append({**good, "kind": "schema-pressure", "acceptable": True})
        timeouts.append({"direction": direction, "status": "timed_out", "orphans": 0})
    counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, len(directions))
    versions = {peer: candidate.peer(peer)["allowed_versions"] for peer in peers}
    return {"verdict": "PASS", "verification_profile": setup_cmd.SHORT_CANARY_PROFILE,
            "effective_config_sha256": config.effective_config_sha256(candidate.raw),
            "configured_versions": versions, "observed_versions": versions,
            "controls_requested": counts, "controls_executed": counts, "rows": rows, "timeouts": timeouts,
            "counts": {}}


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
            mock.patch.object(setup_cmd, "claude_signed_in", side_effect=lambda path: "claude" in self.signed),
            mock.patch.object(setup_cmd, "codex_signed_in", side_effect=lambda path, home: "codex" in self.signed),
            mock.patch.object(setup_cmd, "gemini_signed_in",
                              side_effect=lambda path, cfg: "gemini" in self.signed),
            mock.patch.object(setup_cmd, "uses_plan", side_effect=lambda peer, *_: peer not in self.paid),
            mock.patch.object(config, "local_config_path", return_value=self.local),
        ):
            patch.start()
            test.addCleanup(patch.stop)
        for name in ("CODEX_HOME", "CODEX_JOB_RUNNER_STATE", easy_setup.RESTARTED):
            os.environ.pop(name, None)

    def run(self, command, **kwargs):
        self.ran.append((command, kwargs))
        if "install" in command and self.installs:
            self.programs.add("claude" if "Anthropic.ClaudeCode" in command else "codex")
        if command[-1] == "login":
            peer = "claude" if "auth" in command else os.path.basename(command[0])
            self.signed.add(peer)
            self.paid.discard(peer) if self.plan_works else None
        if "--out" in command and self.check_passes:
            candidate = config.load_effective(command[command.index("--config") + 1])
            assert command[4:7] == ["--direction", "both", "--short"] and len(command) == 9, command
            store.atomic_write_json(command[command.index("--out") + 1], evidence(candidate))
        return mock.Mock(returncode=0)

    def go(self, *replies):
        waiting = list(replies)
        self.ran.clear(), self.asked.clear()

        self.gemini_asked.clear()

        def ask(question):
            if question.startswith(QUESTION):
                self.gemini_asked.append(question)
                return self.gemini_reply
            self.asked.append(question)
            return waiting.pop(0) if waiting else ""

        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.code = easy_setup.setup(self.home, ask, self.run)
        return shown.getvalue()

    def kinds(self):
        return ["install" if "install" in command else "login" if command[-1] == "login"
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

    def test_no_to_sharing_keeps_only_public_and_made_up_material(self):
        pc = Computer(self)
        pc.go("n", "y")
        self.assertEqual(json.loads(Path(pc.local).read_text())["allowed_source_classifications"],
                         ["public", "synthetic"])

    def test_sign_in_uses_the_bridge_home_and_no_paid_key(self):
        pc = Computer(self, signed=())
        pc.go()
        claude, codex = (kwargs["env"] for command, kwargs in pc.ran if command[-1] == "login")
        self.assertEqual(Path(codex["CODEX_HOME"]).name, "codex-home")
        self.assertNotIn("CODEX_HOME", claude)
        for env in (claude, codex):
            self.assertFalse(easy_setup.PAID_KEYS & set(env))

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
                 ({}, ["y", "n"], "not finished yet"))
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
        candidate = os.path.join(folder, "candidates", "effective.json")
        results = os.path.join(folder, "canary-results", "latest.json")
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

    def test_cut_off_notes_say_which_file_to_delete(self):
        Path(easy_setup.record_path(self.pc.home)).write_text('{"answers')
        self.refused("Delete this file")

    def test_it_can_be_removed_with_its_own_notes(self):
        answers = onboard.load_answers(easy_setup.record_path(self.pc.home))
        report = onboard.uninstall(answers, config.REPO_ROOT, home=self.pc.home, apply_changes=True)
        self.assertFalse(report.get("conflicts"), report)
        self.assertNotIn("claude-peer", self.pc.codex_settings().get("mcp_servers", {}))

    def test_after_an_update_a_no_or_a_failure_does_not_say_it_is_off(self):
        before = Path(self.pc.local).read_bytes()
        self.pc.version, self.pc.check_passes = "2.0", False
        for replies in (("y", "n"), ("y", "y")):
            with self.assertRaisesRegex(easy_setup.Stop, "earlier setup was not changed"):
                self.pc.go(*replies)
        self.assertEqual(Path(self.pc.local).read_bytes(), before)
        self.pc.check_passes = True
        self.assertIn("Done.", self.pc.go())

    def test_a_newer_copy_in_another_folder_points_to_the_first_one(self):
        with tempfile.TemporaryDirectory() as other, mock.patch.object(config, "REPO_ROOT", other):
            self.refused("already set up from another folder")

    def test_a_moved_folder_says_where_to_put_it_back(self):
        record = easy_setup.load_record(self.pc.home)
        store.atomic_write_json(easy_setup.record_path(self.pc.home), {**record, "folder": "/gone/agent-bridge"})
        self.refused("Put it, or a new copy, here")

    def test_settings_changed_by_hand_are_left_alone(self):
        Path(self.pc.local).write_text("{}")
        self.refused("settings have changed")

    def test_another_python_hands_over_to_the_first_one(self):
        with tempfile.NamedTemporaryFile() as first:
            record = easy_setup.load_record(self.pc.home)
            store.atomic_write_json(easy_setup.record_path(self.pc.home), {**record, "python": first.name})
            self.pc.go()
            self.assertEqual(self.pc.kinds(), ["restart"])
            self.assertEqual(self.pc.ran[0][0][0], first.name)
            with mock.patch.dict(os.environ, {easy_setup.RESTARTED: self.pc.ran[0][1]["env"][easy_setup.RESTARTED]}):
                self.pc.go()
            self.assertNotIn("restart", self.pc.kinds())
            store.atomic_write_json(easy_setup.record_path(self.pc.home), {**record, "python": first.name})
        self.refused("is gone")


def with_gemini(test, **kwargs):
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

    def test_not_chosen_changes_nothing(self):
        pc = Computer(self)
        shown = pc.go()
        self.assertIn("[y/N]", pc.gemini_asked[0])
        self.assertIn("12 short made-up questions", pc.asked[-1])
        self.assertNotIn("Gemini", shown + "".join(pc.asked))
        self.assertNotIn("gemini", json.dumps(pc.settings()))
        self.assertFalse(pc.gemini_file().parent.exists())
        self.assertNotIn("Gemini", Path(onboard._paths(pc.home)["shared"]).read_text())

    def test_sign_in_runs_without_paid_variables(self):
        pc = with_gemini(self, signed=("claude", "codex"))
        pc.go()
        (command, kwargs), = [row for row in pc.ran if row[0][-1] == "login"]
        self.assertEqual(command, ["/programs/gemini", "login"])
        self.assertFalse(easy_setup.PAID_KEYS & set(kwargs["env"]))
        self.assertTrue(set(gemini_backend.BANNED_GEMINI_ENV_KEYS) <= easy_setup.PAID_KEYS)
        self.assertNotIn("plan", pc.asked[0])

    def test_wanted_but_missing_gives_the_page(self):
        pc = Computer(self)
        pc.gemini_reply = "y"
        with self.assertRaisesRegex(easy_setup.Stop, "Gemini must be installed.*\n.*antigravity.google"):
            pc.go()
        self.assertEqual(pc.ran, [])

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
        pc.gemini_reply = "y"
        pc.go()
        self.assertIn("seen by all three", pc.asked[0])
        self.assertEqual(sorted(pc.gemini_servers()), ["agent-bridge", "other"])
        pc.gemini_reply = ""
        pc.go()  # The yes is kept.
        self.assertIn("[Y/n]", pc.gemini_asked[0])
        self.assertEqual(pc.ran, [])
        pc.gemini_reply = "n"
        pc.go()
        self.assertEqual(pc.settings(), before)
        self.assertEqual(json.loads(pc.gemini_file().read_text()), {"theme": 1, "mcpServers": {"other": other}})

    def test_someone_elses_entry_is_refused_before_anything_is_written(self):
        pc = with_gemini(self)
        store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"agent-bridge": {"command": "x"}}})
        before = pc.files()
        with self.assertRaisesRegex(easy_setup.Stop, "set up another way"):
            pc.go()
        self.assertEqual((pc.ran, pc.asked, pc.files()), ([], [], before))

    def test_someone_elses_entry_found_on_a_later_run_is_never_replaced(self):
        pc = Computer(self)
        pc.go()
        store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"agent-bridge": {"command": "x"}}})
        pc.programs.add("gemini")
        pc.signed.add("gemini")
        pc.gemini_reply = "y"
        before = pc.gemini_file().read_bytes(), Path(pc.local).read_bytes()
        with self.assertRaisesRegex(ValueError, "mcpServers.agent-bridge; refusing"):
            pc.go()
        self.assertNotIn("check", pc.kinds())
        self.assertEqual((pc.gemini_file().read_bytes(), Path(pc.local).read_bytes()), before)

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

    def test_windows_is_not_asked(self):
        pc = with_gemini(self, windows=True)
        shown = pc.go()
        self.assertEqual(pc.gemini_asked, [])
        self.assertIn("Gemini isn't part of the Windows setup yet.", shown)
        self.assertNotIn("gemini", json.dumps(pc.settings()))
        self.assertFalse(pc.gemini_file().exists())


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
        entry = {"command": "py", "args": ["/x/setup_bridge.py", "serve-peer", "--caller", "gemini"]}
        self.check(lambda pc: store.atomic_write_json(str(pc.gemini_file()), {"mcpServers": {"mine": entry}}))

    def test_settings_made_by_hand(self):
        self.check(lambda pc: Path(pc.local).write_text("{}"))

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
        for peer, status, plan in (
                ("claude", {"authMethod": "claude.ai", "subscriptionType": "pro"}, True),
                ("claude", {"credential_source": "setup_token"}, True),
                ("claude", {"authMethod": "claude.ai"}, False), ("claude", {}, False),
                ("claude", {"authMethod": "api_key"}, False),
                ("claude", {"authMethod": "none", "apiProvider": "bedrock"}, False),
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

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_mac_file_can_be_opened(self):
        self.assertTrue(os.access(ROOT / "Set up Agent Bridge.command", os.X_OK))


if __name__ == "__main__":
    unittest.main()
