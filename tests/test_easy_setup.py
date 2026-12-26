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

from agent_bridge.errors import BrokerError, ErrorCategory  # noqa: E402
from agent_bridge import (config, easy_setup, onboard, operator_settings, packaged, preflight,  # noqa: E402
                          python_runtime, setup_cmd, store)

DIRECTIONS = ("claude->codex", "codex->claude")


def evidence(candidate):
    """What a complete passing live check writes."""
    rows, timeouts = [], []
    for direction in DIRECTIONS:
        good = {"direction": direction, "status": "complete", "contract_valid": True}
        rows += [{**good, "kind": "one-turn 1"}]
        for n in range(1, 2):
            rows += [{**good, "kind": f"3-turn {n} t{turn}", "peer_session_id": f"{direction}{n}",
                      "session_id_as_intended": True} for turn in (1, 2, 3)]
        rows.append({**good, "kind": "schema-pressure", "acceptable": True})
        timeouts.append({"direction": direction, "status": "timed_out", "orphans": 0})
    counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, len(DIRECTIONS))
    versions = {peer: candidate.peer(peer)["allowed_versions"] for peer in ("claude", "codex")}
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
        env = {"HOME": self.home, "USERPROFILE": self.home, "APPDATA": os.path.join(self.home, "roaming"),
               "OPENAI_API_KEY": "made-up", "ANTHROPIC_API_KEY": "made-up"}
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
            mock.patch.object(setup_cmd, "uses_plan", side_effect=lambda peer, *_: peer not in self.paid),
            mock.patch.object(config, "local_config_path", return_value=self.local),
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
            peer = "claude" if "auth" in command else "codex"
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

        def ask(question):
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
                    self.assertRaisesRegex(easy_setup.Stop, "nothing was signed in"):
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
        with self.assertRaisesRegex(easy_setup.Stop, "earlier setup was not changed"):
            self.pc.go("n", "n", "y")
        self.assertEqual(self.pc.kinds(), ["check"])
        self.assertIn("Done.", self.pc.go("y"))
        self.assertEqual(self.pc.ran, [])

    def test_it_can_be_removed_with_its_own_notes(self):
        answers = onboard.load_answers(easy_setup.record_path(self.pc.home))
        report = onboard.uninstall(answers, config.REPO_ROOT, home=self.pc.home, apply_changes=True)
        self.assertFalse(report.get("conflicts"), report)
        self.assertNotIn("claude-peer", self.pc.codex_settings().get("mcp_servers", {}))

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
        easy_setup.save_record(self.pc.home, {**record, "folder": "/gone/agent-bridge"})
        self.refused("Put it, or a new copy, here")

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
            easy_setup.save_record(self.pc.home, {**record, "python": first.name})
        self.refused("is gone")


class OtherSetupTests(unittest.TestCase):
    def check(self, prepare):
        pc = Computer(self)
        prepare(pc)
        before = pc.files()
        with self.assertRaisesRegex(easy_setup.Stop, "set up another way"):
            pc.go()
        self.assertEqual((pc.ran, pc.asked), ([], []))
        self.assertEqual(pc.files(), before)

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
        token = {**known, "credential_source": "setup_token"}
        for peer, status, plan in (
                ("claude", {**known, "authMethod": "claude.ai", "subscriptionType": "pro"}, True),
                ("claude", token, True), ("claude", {}, False),
                ("claude", {**known, "authMethod": "claude.ai"}, False),
                ("claude", {**known, "authMethod": "api_key"}, False),
                ("claude", {**token, "authMethod": "api_key"}, False),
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
