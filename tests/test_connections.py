"""The connections list: names only, from throwaway homes."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import setup_bridge  # noqa: E402
from agent_bridge import connections, onboard  # noqa: E402
from platform_support import require_symlinks  # noqa: E402

BRIDGE = {"command": "python3", "args": [str(ROOT / "setup_bridge.py"), "serve-peer", "--caller", "codex"]}


class ConnectionsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = temp.name
        self.paths = onboard._paths(self.home)

    def write(self, key, content):
        path = Path(self.paths[key])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

    def fill(self):
        self.write("claude_json", {"mcpServers": {"books": {"command": "x", "env": {"KEY": "hidden-1"}},
                                                  "codex-peer": BRIDGE}, "projects": {"/p": {"mcpServers": {"one": {}}}}})
        self.write("desktop_json", {"mcpServers": {"notes": {"command": "y"}}})
        self.write("codex_toml", '[mcp_servers.books]\ncommand = "x"\nargs = ["--key", "hidden-2"]\nenabled = false\n'
                                 '[mcp_servers.claude-peer]\ncommand = "python3"\n'
                                 f'args = {json.dumps(BRIDGE["args"])}\n')
        self.write("gemini_json", {"mcpServers": {"notes": {"url": "https://example.invalid/hidden-3", "disabled": True}}})

    def test_each_program_with_its_own_names(self):
        self.fill()
        self.assertEqual(connections.found(self.home), {
            "Claude": {"books": "yes", "codex-peer": "yes", "notes": "yes"},
            "Codex": {"books": "off", "claude-peer": "yes"}, "Gemini": {"notes": "off"}})
        text = connections.report(connections.found(self.home))
        self.assertEqual([line.split() for line in text.splitlines()[:5]], [
            ["Connection", "Claude", "Codex", "Gemini"], ["books", "yes", "off", "-"],
            ["claude-peer", "-", "yes", "-"], ["codex-peer", "yes", "-", "-"], ["notes", "yes", "-", "off"]])
        self.assertIn("Agent Bridge names its own claude-peer, codex-peer,", text)
        self.assertNotIn("hidden", text)

    def test_a_connection_on_in_either_claude_list_is_on(self):
        self.write("claude_json", {"mcpServers": {"notes": {"command": "x"}}})
        self.write("desktop_json", {"mcpServers": {"notes": {"command": "x", "disabled": True}}})
        self.assertEqual(connections.found(self.home)["Claude"], {"notes": "yes"})

    def test_a_list_that_cannot_be_read_is_not_shown_as_empty(self):
        self.fill()
        for key, program, broken in (("codex_toml", "Codex", 'x = "hidden-4'), ("gemini_json", "Gemini", "{hidden-5"),
                                     ("claude_json", "Claude", {"mcpServers": ["hidden-6"]})):
            with self.subTest(program):
                before = Path(self.paths[key]).read_text(encoding="utf-8")
                self.write(key, broken)
                lists = connections.found(self.home)
                self.assertIsNone(lists[program])
                text = connections.report(lists)
                self.assertIn("can't read", text)
                self.assertIn(f"The list for {program} can't be read.", text)
                self.assertNotIn("hidden", text)
                self.write(key, before)

    def test_a_list_that_is_there_but_cannot_be_opened_is_not_shown_as_empty(self):
        self.fill()
        real = open

        def refused(path, *args, **kwargs):
            if path == self.paths["codex_toml"]:
                raise PermissionError(13, "refused", path)
            return real(path, *args, **kwargs)

        with mock.patch.object(connections, "open", refused, create=True):
            self.assertIsNone(connections.found(self.home)["Codex"])

    def test_an_empty_file_is_a_list_only_for_gemini(self):
        for key in ("desktop_json", "gemini_json", "codex_toml"):
            self.write(key, " \n")
        self.assertEqual(connections.found(self.home), {"Claude": None, "Codex": {}, "Gemini": {}})
        text = connections.report(connections.found(self.home))
        self.assertTrue(text.startswith("The list for Claude can't be read."), text)
        self.assertNotIn("No connections found", text)

    def test_an_odd_entry_is_shown_by_name(self):
        self.write("gemini_json", {"mcpServers": {"odd": {"args": ["setup_bridge.py", {}, []]}, "none": None}})
        self.assertEqual(connections.found(self.home)["Gemini"], {"odd": "yes", "none": "yes"})

    def test_every_name_is_its_own_row_whatever_it_starts(self):
        """Nothing is renamed or merged, and no path in an entry is looked up."""
        share = r"\\\\server\\share\\agent-bridge-mcp"
        self.write("claude_json", {"mcpServers": {
            "Agent Bridge": {"command": "x"}, "agent bridge": BRIDGE,
            "files": {"command": "file-server", "args": ["/nonexistent/agent-bridge-mcp", share], "disabled": True}}})
        with mock.patch.object(os.path, "isdir", side_effect=AssertionError("looked up a path")):
            self.assertEqual(connections.found(self.home)["Claude"],
                             {"Agent Bridge": "yes", "agent bridge": "yes", "files": "off"})

    def test_a_link_to_something_gone_is_not_an_empty_list(self):
        require_symlinks(self)
        link = Path(self.paths["codex_toml"])
        for broken in (link, link.parent):
            with self.subTest(broken.name):
                broken.parent.mkdir(parents=True, exist_ok=True)
                broken.symlink_to(Path(self.home, "moved-away"))
                self.assertIsNone(connections.found(self.home)["Codex"])
                broken.unlink()
                if broken is link:
                    link.parent.rmdir()
        self.assertEqual(connections.found(self.home)["Codex"], {})

    def test_a_missing_drive_ends_the_look(self):
        # No folder on the way up exists, not even the drive itself.
        with mock.patch.object(connections.os.path, "lexists", return_value=False), \
                mock.patch.object(connections.os.path, "exists", return_value=False):
            with self.assertRaises(FileNotFoundError):
                connections._entries(self.paths["codex_toml"], "mcp_servers")

    def test_a_name_the_output_cannot_show_does_not_stop_it(self):
        self.write("gemini_json", {"mcpServers": {"\u5de5\u5177": {}, "notes": {}}})
        raw = io.BytesIO()
        narrow = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)
        with mock.patch.object(connections.os.path, "expanduser", return_value=self.home), \
                contextlib.redirect_stdout(narrow):
            self.assertEqual(connections.main([]), 0)
        self.assertIn(b"??", raw.getvalue())
        self.assertIn(b"notes", raw.getvalue())

    def test_it_leaves_no_files_beside_the_program(self):
        cache = Path(self.home, "cache")
        environment = {**os.environ, "PYTHONPYCACHEPREFIX": str(cache), "HOME": self.home, "USERPROFILE": self.home}
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
        for words in ([], ["--help"]):
            subprocess.run([sys.executable, str(ROOT / "setup_bridge.py"), "connections", *words],
                           env=environment, check=True, capture_output=True, timeout=120)
        # Python itself may keep copies of its own library; none may come from this program.
        self.assertEqual([path for path in cache.rglob("*.pyc")
                          if "agent_bridge" in path.parts or path.name.startswith("setup_bridge.")], [])

    def test_nothing_installed_and_odd_names(self):
        self.assertTrue(connections.report(connections.found(self.home)).startswith("No connections found."))
        self.write("gemini_json", {"mcpServers": {"a\x1b[31mb": {}}})
        self.assertNotIn("\x1b", connections.report(connections.found(self.home)))

    def test_the_command_changes_nothing(self):
        self.fill()
        files = {path: path.read_bytes() for path in Path(self.home).rglob("*") if path.is_file()}
        said = io.StringIO()
        with mock.patch.object(connections.os.path, "expanduser", return_value=self.home), \
                contextlib.redirect_stdout(said):
            self.assertEqual(setup_bridge.main(["connections"]), 0)
            self.assertEqual(setup_bridge.main(["connections", "--help"]), 0)
            self.assertEqual(setup_bridge.main(["connections", "extra"]), 2)
        self.assertIn("books", said.getvalue())
        self.assertEqual({path: path.read_bytes() for path in Path(self.home).rglob("*") if path.is_file()}, files)


if __name__ == "__main__":
    unittest.main()
