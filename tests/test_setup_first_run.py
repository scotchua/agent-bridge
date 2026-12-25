"""The first setup command on a computer with neither provider's CLI.

Runs the real command with nothing replaced, so the permission report comes from
the operating system under test. On Windows that report has no mode bits.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge import drift, setup_cmd  # noqa: E402


class FirstRunTests(unittest.TestCase):
    def test_setup_says_what_is_missing_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as home:
            env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("AGENT_BRIDGE_")}
            env.update(HOME=home, USERPROFILE=home, PATH=home,
                       APPDATA=os.path.join(home, "Roaming"),
                       LOCALAPPDATA=os.path.join(home, "Local"),
                       PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1")
            done = subprocess.run([sys.executable, "-B", "-m", "agent_bridge.setup_cmd"],
                                  cwd=ROOT, env=env, capture_output=True, text=True,
                                  encoding="utf-8", timeout=120, stdin=subprocess.DEVNULL)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("state root: ", done.stdout)
        self.assertIn("\ncodex:\n", done.stdout)
        if "codex CLI not found" in done.stdout:  # a developer's Mac may have one
            self.assertEqual("winget install --id OpenAI.Codex --exact" in done.stdout,
                             sys.platform == "win32")


class WingetCodexTests(unittest.TestCase):
    def test_codex_is_found_under_the_name_winget_leaves(self):
        with tempfile.TemporaryDirectory() as local:
            package = Path(local, "Microsoft", "WinGet", "Packages", "OpenAI.Codex_Source_x")
            package.mkdir(parents=True)
            program = package / "codex-aarch64-pc-windows-msvc.exe"
            helpers = ("codex-command-runner.exe", "codex-command-runner-x86_64-pc-windows-msvc.exe")
            for name in (program.name, *helpers):
                (package / name).write_bytes(b"")
                (package / name).chmod(0o755)
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": local}), \
                    mock.patch.object(setup_cmd.shutil, "which", return_value=None), \
                    mock.patch.object(setup_cmd, "EXTRA_LOOKUP", {}):
                self.assertIn(str(program), setup_cmd.find_all("codex"))
                self.assertFalse([path for path in setup_cmd.find_all("codex") if "runner" in path])
                self.assertNotIn(str(program), setup_cmd.find_all("claude"))


class HelpTextTests(unittest.TestCase):
    def test_windows_sign_in_runs_in_powershell_and_clears_the_home(self):
        self.assertEqual(
            setup_cmd.login_help("codex", r"C:\Pat's\codex.exe", r"C:\Pat's\home", True),
            [r"$env:CODEX_HOME = 'C:\Pat''s\home'", r"& 'C:\Pat''s\codex.exe' login",
             "Remove-Item Env:CODEX_HOME"])
        self.assertIn("Pat\u2019\u2019s", setup_cmd.login_help("claude", "C:\\Pat\u2019s\\claude.exe", "", True)[0])
        self.assertEqual(setup_cmd.login_help("claude", r"C:\claude.exe", "unused", True),
                         [r"& 'C:\claude.exe' auth login"])

    def test_mac_and_linux_sign_in_is_one_line(self):
        self.assertEqual(setup_cmd.login_help("codex", "/a b/codex", "/h/codex-home", False),
                         ["CODEX_HOME=/h/codex-home '/a b/codex' login"])
        self.assertEqual(setup_cmd.login_help("gemini", "/bin/agy", "unused", False),
                         ["/bin/agy login"])

    def test_missing_program_gets_a_page_or_a_command(self):
        for peer in ("claude", "codex", "gemini"):
            self.assertIn("https://", setup_cmd.install_help(peer, False)[0])
        self.assertIn("  winget install --id Anthropic.ClaudeCode --exact",
                      setup_cmd.install_help("claude", True))
        self.assertIn("https://", setup_cmd.install_help("gemini", True)[0])


class DoctorTests(unittest.TestCase):
    def test_missing_programs_are_named_and_not_blamed_on_permissions(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.object(drift, "_ollama", return_value={}), \
                mock.patch.object(drift, "_executable", return_value=None):
            needs = " ".join(drift.doctor(home=home, runner=mock.Mock(
                return_value=None))["needs_you"])
        self.assertIn("Claude was not found on this computer.", needs)
        self.assertIn("Codex was not found on this computer.", needs)
        for wrong in ("declined", "no longer lists", "synthetic check failed"):
            self.assertNotIn(wrong, needs)


if __name__ == "__main__":
    unittest.main()
