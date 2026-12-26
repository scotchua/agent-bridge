"""Windows behaviour that a POSIX-shaped test would never catch.

Two things behave differently enough on Windows to be worth their own file:

  * **Locking.** There is no ``flock``. The lock is a byte range held on an
    OS handle through ``msvcrt.locking``, and what matters is that it is
    exclusive across processes and that the kernel releases it on a crash.
  * **Line endings.** Text written on Windows grows carriage returns. A file
    the bridge edits in place must keep the line endings it found, and a file
    whose bytes are hashed or signed must not be translated at all.

Most of this is pure and runs on every platform, which is the point: a
Windows-only test that runs on one runner is a test that stops being read. The
handful that need the real operating system say so.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.orchestration import windows_privacy as wpriv

ON_WINDOWS = os.name == "nt"

#: A registration the onboarding editor will accept, so the line-ending tests
#: exercise the real editor rather than a stand-in.
COMMAND = {"command": "python3", "args": ["-m", "agent_bridge.mcp"]}


# ---------------------------------------------------------------------------
# Shells
# ---------------------------------------------------------------------------


class NoShellAnywhereTests(unittest.TestCase):
    """The private-file code never builds a command for a shell to parse."""

    MODULES = ("windows_privacy.py",)

    def test_no_module_ever_passes_shell_true(self):
        for name in self.MODULES:
            source = (ROOT / "src" / "agent_bridge" / "orchestration"
                      / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertNotIn("shell=True", source)

    def test_no_module_invokes_a_command_interpreter(self):
        # cmd.exe and powershell.exe re-parse their arguments, which undoes
        # every quoting decision made above them.
        pattern = re.compile(r"\"(?:cmd|powershell|pwsh)\.exe\"")
        for name in self.MODULES:
            source = (ROOT / "src" / "agent_bridge" / "orchestration"
                      / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertIsNone(pattern.search(source))


# ---------------------------------------------------------------------------
# Line endings
# ---------------------------------------------------------------------------


class LineEndingTests(unittest.TestCase):
    """Text the bridge edits keeps its endings; bytes it hashes keep theirs."""

    def test_a_crlf_config_keeps_crlf_when_a_block_is_inserted(self):
        from agent_bridge import onboard

        original = "[a]\r\nkey = 1\r\n"
        updated = onboard._toml_registration_update(
            "config.toml", "agent-bridge", COMMAND, text_override=original)
        text = updated.decode("utf-8")
        self.assertIn("\r\n", text)
        # Not one lone LF anywhere: a mixed-ending file is what makes the
        # next read-modify-write produce a whole-file diff.
        self.assertEqual(text.count("\n"), text.count("\r\n"))

    def test_an_lf_config_does_not_grow_carriage_returns(self):
        from agent_bridge import onboard

        updated = onboard._toml_registration_update(
            "config.toml", "agent-bridge", COMMAND,
            text_override="[a]\nkey = 1\n")
        self.assertNotIn(b"\r", updated)

    def test_removal_also_keeps_the_endings_the_file_had(self):
        from agent_bridge import onboard

        crlf = onboard._toml_registration_update(
            "config.toml", "agent-bridge", COMMAND,
            text_override="[a]\r\nkey = 1\r\n").decode("utf-8")
        removed = onboard._remove_toml_registration(
            "config.toml", "agent-bridge", COMMAND, text_override=crlf)
        self.assertIsNotNone(removed)
        text = removed.decode("utf-8")
        self.assertEqual(text.count("\n"), text.count("\r\n"))

    def test_a_record_is_written_and_read_as_bytes_not_text(self):
        """Opened in binary everywhere, so no newline translation happens.

        On Windows, text mode turns every ``\\n`` into ``\\r\\n`` on the way
        out. A record written in text mode and hashed from its bytes hashes
        differently on Windows than on the machine that verified it.
        """

        for name in ("windows_privacy.py",):
            source = (ROOT / "src" / "agent_bridge" / "orchestration"
                      / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertNotIn('open(path, "w")', source)
                self.assertNotIn(".write_text(", source.replace(
                    "# write_text", ""))

    def test_a_payload_with_crlf_survives_the_privacy_write_unchanged(self):
        directory = Path(tempfile.mkdtemp())
        target = directory / "record.json"
        payload = json.dumps({"a": 1}).encode("utf-8") + b"\r\n"
        wpriv.atomic_private_write(target, payload, secure=lambda fd: None,
                                   root=directory)
        self.assertEqual(target.read_bytes(), payload)

    def test_a_payload_with_lf_is_not_translated_either(self):
        directory = Path(tempfile.mkdtemp())
        target = directory / "record.json"
        payload = b'{"a": 1}\n'
        wpriv.atomic_private_write(target, payload, secure=lambda fd: None,
                                   root=directory)
        self.assertEqual(target.read_bytes(), payload)

# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


_HOLDER = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    from agent_bridge.orchestration import windows_privacy as wpriv
    with wpriv.exclusive_lock(sys.argv[2], root=os.path.dirname(sys.argv[2])):
        sys.stdout.write("held\\n")
        sys.stdout.flush()
        time.sleep(float(sys.argv[3]))
""")


class ExclusiveLockTests(unittest.TestCase):
    """Both platforms have a lock. What matters is that it is one lock."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.lock = self.directory / "runtime.lock"

    def _holder(self, seconds):
        process = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(ROOT / "src"),
             str(self.lock), str(seconds)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.kill)
        # Wait until the child says it actually holds the lock, rather than
        # sleeping and hoping.
        # Text-mode stdout writes the platform line ending, so the child
        # says b"held\r\n" on Windows and b"held\n" elsewhere.
        self.assertEqual(process.stdout.readline().rstrip(b"\r\n"), b"held")
        return process

    def test_a_second_holder_is_refused_while_the_first_holds_it(self):
        self._holder(30)
        with self.assertRaises(wpriv.PrivacyError):
            with wpriv.exclusive_lock(self.lock, timeout=0.5,
                                      root=self.directory):
                self.fail("two processes held one exclusive lock")

    def test_the_lock_is_available_once_the_holder_exits(self):
        holder = self._holder(0.1)
        holder.wait(timeout=30)
        with wpriv.exclusive_lock(self.lock, timeout=5, root=self.directory):
            pass

    def test_a_crashed_holder_leaves_no_stale_lock(self):
        """The whole reason the lock is a handle and not a marker file.

        A process killed without cleanup releases a kernel lock. A process
        killed without cleanup does not delete a lock *file*, and the next run
        then either waits forever or deletes a lock somebody is using.
        """

        holder = self._holder(60)
        holder.kill()
        holder.wait(timeout=30)
        with wpriv.exclusive_lock(self.lock, timeout=10, root=self.directory):
            pass

    def test_the_lock_file_still_exists_afterwards(self):
        # Nothing unlinks it, so there is no window in which two processes
        # each create "the" lock file and each believe they hold it.
        with wpriv.exclusive_lock(self.lock, timeout=5, root=self.directory):
            pass
        self.assertTrue(self.lock.exists())

    def test_the_same_process_can_take_it_again_after_releasing(self):
        for _ in range(3):
            with wpriv.exclusive_lock(self.lock, timeout=5,
                                      root=self.directory):
                pass

    def test_an_unlockable_location_refuses_rather_than_proceeding(self):
        missing = self.directory / "absent" / "runtime.lock"
        with self.assertRaises(wpriv.PrivacyError):
            with wpriv.exclusive_lock(missing, timeout=0.2,
                                      root=self.directory):
                self.fail("locked a path that does not exist")

    @unittest.skipUnless(ON_WINDOWS, "msvcrt is the Windows mechanism")
    def test_windows_uses_the_byte_range_primitive(self):
        import msvcrt

        self.assertTrue(hasattr(msvcrt, "locking"))
        with wpriv.exclusive_lock(self.lock, timeout=5, root=self.directory):
            pass


if __name__ == "__main__":
    unittest.main()
