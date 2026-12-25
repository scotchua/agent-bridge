"""The guided setup, offline: every program, sign-in and live call is a stand-in."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge import config, easy_setup, onboard, setup_cmd, store  # noqa: E402


class Computer:
    """A made-up computer: what is installed, signed in, and what was run."""

    def __init__(self, test, *, programs=(), signed=(), windows=False, check_passes=True, installs=True):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.home = os.path.join(folder.name, "home")
        self.local = os.path.join(folder.name, "local.json")
        self.answers = onboard.default_answers_path(self.home)
        os.makedirs(self.home)
        self.programs, self.signed = set(programs), set(signed)
        self.installs, self.check_passes, self.passed = installs, check_passes, False
        self.ran, self.asked, self.applied = [], [], []
        raw = store.read_json(config.DEFAULT_CONFIG_PATH)
        raw["peers"]["codex"]["codex_home"] = os.path.join(self.home, "bridge-codex")
        active = config.Config(raw, config.DEFAULT_CONFIG_PATH)

        def check(candidate, results):
            if not self.passed:
                raise ValueError("not passed")

        for patch in (
            mock.patch.dict(os.environ, {"OPENAI_API_KEY": "made-up", "CODEX_HOME": ""}),
            mock.patch.object(easy_setup.sys, "platform", "win32" if windows else "linux"),
            mock.patch.object(easy_setup.shutil, "which", return_value="winget"),
            mock.patch.object(setup_cmd, "find_all",
                              side_effect=lambda peer: ["/programs/" + peer] if peer in self.programs else []),
            mock.patch.object(setup_cmd, "is_durable", return_value=True),
            mock.patch.object(setup_cmd, "claude_signed_in", side_effect=lambda path: "claude" in self.signed),
            mock.patch.object(setup_cmd, "codex_signed_in", side_effect=lambda path, home: "codex" in self.signed),
            mock.patch.object(setup_cmd, "validate_promotion", side_effect=check),
            mock.patch.object(config, "local_config_path", return_value=self.local),
            mock.patch.object(config, "load", return_value=active),
            mock.patch.object(config, "load_effective", return_value=active),
            mock.patch.object(store, "read_json", side_effect=self.read),
            mock.patch.object(onboard, "stage"),
            mock.patch.object(onboard, "apply", side_effect=lambda answers, *a, **k: self.applied.append(answers)),
        ):
            patch.start()
            test.addCleanup(patch.stop)

    _read = staticmethod(store.read_json)

    def read(self, path):
        return {} if "canary-results" in str(path) else self._read(path)

    def run(self, command, **kwargs):
        self.ran.append((command, kwargs))
        if "install" in command and self.installs:
            self.programs.add("claude" if "Anthropic.ClaudeCode" in command else "codex")
        if command[-1] == "login":
            self.signed.add("claude" if "auth" in command else "codex")
        if any("run_canaries" in str(part) for part in command):
            self.passed = self.check_passes

    def go(self, *replies):
        waiting = list(replies)

        def ask(question):
            self.asked.append(question)
            return waiting.pop(0) if waiting else ""

        with contextlib.redirect_stdout(io.StringIO()) as shown:
            easy_setup.setup(self.home, ask, self.run)
        return shown.getvalue()

    def kinds(self):
        return ["install" if "install" in command else "login" if command[-1] == "login" else "check"
                for command, _ in self.ran]


class EasySetupTests(unittest.TestCase):
    def test_new_windows_pc_goes_from_nothing_to_done_by_pressing_enter(self):
        pc = Computer(self, windows=True)
        shown = pc.go()
        self.assertEqual(pc.kinds(), ["install", "install", "login", "login", "check"])
        self.assertEqual(len(pc.applied), 1)
        self.assertIn("Done.", shown)
        choice = pc.applied[0]
        self.assertEqual(choice["client_derived_routes"], [])
        self.assertFalse(choice["automatic_delegation"]["enabled"])

    def test_codex_signs_in_to_its_own_home_without_a_paid_key(self):
        pc = Computer(self, programs=("claude", "codex"))
        pc.go()
        claude, codex = (kwargs["env"] for command, kwargs in pc.ran if command[-1] == "login")
        self.assertTrue(codex["CODEX_HOME"].endswith("bridge-codex"))
        self.assertFalse(claude.get("CODEX_HOME"))
        for env in (claude, codex):
            self.assertNotIn("OPENAI_API_KEY", env)

    def test_no_installs_nothing(self):
        pc = Computer(self, windows=True)
        with self.assertRaisesRegex(easy_setup.Stop, "Nothing was installed"):
            pc.go("n")
        self.assertEqual(pc.ran, [])

    def test_mac_gives_the_pages_instead_of_installing(self):
        pc = Computer(self)
        with self.assertRaisesRegex(easy_setup.Stop, "https://"):
            pc.go()
        self.assertEqual(pc.ran, [])

    def test_failed_install_stops_before_sign_in(self):
        pc = Computer(self, windows=True, installs=False)
        with self.assertRaisesRegex(easy_setup.Stop, "did not install"):
            pc.go()
        self.assertEqual(pc.kinds(), ["install"])

    def test_no_to_sharing_keeps_only_public_and_made_up_material(self):
        pc = Computer(self, programs=("claude", "codex"), signed=("claude", "codex"))
        pc.go("n", "y")
        self.assertEqual(pc.applied[0]["privacy"]["mode"], "strict")

    def test_no_to_the_live_check_spends_nothing_and_leaves_it_off(self):
        pc = Computer(self, programs=("claude", "codex"), signed=("claude", "codex"))
        with self.assertRaisesRegex(easy_setup.Stop, "not on yet"):
            pc.go("y", "n")
        self.assertEqual((pc.ran, pc.applied), ([], []))

    def test_failed_live_check_leaves_it_off(self):
        pc = Computer(self, programs=("claude", "codex"), signed=("claude", "codex"), check_passes=False)
        with self.assertRaisesRegex(easy_setup.Stop, "did not pass"):
            pc.go()
        self.assertEqual(pc.applied, [])

    def test_second_run_asks_nothing_and_does_not_pay_again(self):
        pc = Computer(self, programs=("claude", "codex"), signed=("claude", "codex"))
        pc.go()
        pc.ran.clear(), pc.asked.clear()
        pc.go()
        self.assertEqual((pc.ran, pc.asked), ([], []))
        self.assertEqual(len(pc.applied), 2)

    def test_a_setup_made_by_hand_is_left_alone(self):
        pc = Computer(self, programs=("claude", "codex"), signed=("claude", "codex"))
        Path(pc.local).write_text("{}")
        with self.assertRaisesRegex(easy_setup.Stop, "already set up"):
            pc.go()
        self.assertEqual((pc.ran, pc.asked, pc.applied), ([], [], []))

    def test_a_connection_added_by_hand_to_codex_is_left_alone(self):
        pc = Computer(self, programs=("claude", "codex"), signed=("claude", "codex"))
        with mock.patch.object(onboard, "_paths", return_value={"codex_toml": pc.local + ".toml"}):
            Path(pc.local + ".toml").write_text('[mcp_servers.claude-peer]\ncommand = "x"\n')
            with self.assertRaisesRegex(easy_setup.Stop, "already set up"):
                pc.go()
        self.assertEqual(pc.ran, [])


class DoubleClickTests(unittest.TestCase):
    def test_windows_file_uses_windows_line_endings(self):
        raw = (ROOT / "Set up Agent Bridge.cmd").read_bytes()
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_mac_file_can_be_opened(self):
        self.assertTrue(os.access(ROOT / "Set up Agent Bridge.command", os.X_OK))


if __name__ == "__main__":
    unittest.main()
