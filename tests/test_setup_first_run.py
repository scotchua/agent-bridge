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

ROOT = Path(__file__).resolve().parents[1]


class FirstRunTests(unittest.TestCase):
    def test_setup_says_what_is_missing_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as home:
            env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith("AGENT_BRIDGE_")}
            env.update(HOME=home, USERPROFILE=home, PATH=os.path.dirname(sys.executable),
                       APPDATA=os.path.join(home, "Roaming"),
                       LOCALAPPDATA=os.path.join(home, "Local"),
                       PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1")
            done = subprocess.run([sys.executable, "-B", "-m", "agent_bridge.setup_cmd"],
                                  cwd=ROOT, env=env, capture_output=True, text=True,
                                  encoding="utf-8", timeout=120, stdin=subprocess.DEVNULL)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("state root: ", done.stdout)
        self.assertIn("codex:", done.stdout)


if __name__ == "__main__":
    unittest.main()
