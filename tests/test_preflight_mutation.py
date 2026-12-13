"""Offline checks for preflight decisions and diagnostic evidence."""
from __future__ import annotations

import os
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_bridge import preflight
from agent_bridge.errors import BrokerError, ErrorCategory


class ClockAndContaminationTests(unittest.TestCase):
    def test_now_records_millisecond_precision(self) -> None:
        with mock.patch("datetime.datetime") as clock:
            clock.now.return_value.isoformat.return_value = "2031-04-05T10:11:12.123+00:00"
            self.assertEqual(preflight._now(), "2031-04-05T10:11:12.123+00:00")
        clock.now.return_value.isoformat.assert_called_once_with(timespec="milliseconds")

    def test_record_contamination_writes_only_when_requested(self) -> None:
        detail = {"reason": "invented instruction"}
        with mock.patch.object(preflight.store, "atomic_write_json") as write:
            preflight._record_contamination(None, detail)
            write.assert_not_called()
            preflight._record_contamination("/invented/report.json", detail)
            write.assert_called_once_with("/invented/report.json", detail)


class ObservedVersionTests(unittest.TestCase):
    def test_deadline_uses_bounded_runner_and_first_output_line(self) -> None:
        proc = SimpleNamespace(timed_out=False, spawn_failed=False, cap_exceeded=False,
                               descendant_held_pipes=False, returncode=0, stdout=b"peer 3.2\nextra\n", stderr=b"")
        with (mock.patch("agent_bridge.runner.run", return_value=proc) as run,
              mock.patch.object(preflight.subprocess, "run", side_effect=AssertionError("wrong lane"))):
            self.assertEqual(preflight.observed_version("/invented/peer", ["--version"],
                                                       deadline=42.0), "peer 3.2")
        self.assertEqual(run.call_args.kwargs["deadline"], 42.0)
        self.assertEqual(run.call_args.kwargs["timeout"], 20)

    def test_deadline_refuses_timeout_and_each_runner_failure(self) -> None:
        for flag, category in (("timed_out", ErrorCategory.PEER_TIMEOUT),
                               ("spawn_failed", ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING),
                               ("cap_exceeded", ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING),
                               ("descendant_held_pipes", ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)):
            with self.subTest(flag=flag):
                proc = SimpleNamespace(timed_out=False, spawn_failed=False, cap_exceeded=False,
                                       descendant_held_pipes=False, returncode=0, stdout=b"peer 3.2", stderr=b"")
                setattr(proc, flag, True)
                with mock.patch("agent_bridge.runner.run", return_value=proc):
                    with self.assertRaises(BrokerError) as raised:
                        preflight.observed_version("/invented/peer", ["--version"], deadline=42.0)
                self.assertEqual(raised.exception.category, category)


class DiscoverExecutableTests(unittest.TestCase):
    def test_known_peer_uses_path_lookup(self) -> None:
        with mock.patch.object(preflight.shutil, "which", return_value="/invented/bin/claude") as which:
            self.assertEqual(preflight.discover_executable("claude"), "/invented/bin/claude")
            self.assertIsNone(preflight.discover_executable("unknown"))
        which.assert_called_once_with("claude")


class CheckPeerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state_root = tempfile.TemporaryDirectory()
        self.addCleanup(self.state_root.cleanup)

    def config(self, executable: str, allowed: list[str] | None = None) -> SimpleNamespace:
        return SimpleNamespace(peer=lambda peer: {"executable": executable,
                                                  "allowed_versions": allowed or []},
                               state_root=self.state_root.name,
                               peer_extra_env=lambda peer: {})

    def test_missing_executable_is_refused_before_version_probe(self) -> None:
        with (mock.patch.object(preflight.os.path, "isfile", return_value=False),
              mock.patch.object(preflight.os, "access", return_value=False),
              mock.patch.object(preflight, "observed_version", return_value="peer 3.2") as version):
            with self.assertRaises(BrokerError) as raised:
                preflight.check_peer(self.config("/invented/missing"), "claude")
        self.assertEqual(raised.exception.category, ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)
        version.assert_not_called()

    def test_allowed_version_report_is_pinned(self) -> None:
        with (mock.patch.object(preflight.os.path, "isfile", return_value=True),
              mock.patch.object(preflight.os, "access", return_value=True),
              mock.patch.object(preflight, "observed_version", return_value="peer 3.2")):
            report = preflight.check_peer(self.config("/invented/peer", ["peer 3.2"]), "claude")
        self.assertTrue(report["version_pinned"])
        self.assertEqual(report["allowed_versions"], ["peer 3.2"])


class WorkspaceCleanTests(unittest.TestCase):
    def test_clean_workspace_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            workspace = os.path.join(root, "work")
            os.mkdir(workspace)
            preflight.assert_workspace_clean(workspace, stop_at=root)

    def test_instruction_in_workspace_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "AGENTS.md"), "w", encoding="utf-8") as handle:
                handle.write("invented instruction\n")
            with self.assertRaises(BrokerError) as raised:
                preflight.assert_workspace_clean(root, stop_at=root)
        self.assertEqual(raised.exception.category, ErrorCategory.WORKSPACE_CONTAMINATED)

    def test_stop_at_limits_ancestor_walk(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            boundary = os.path.join(root, "boundary")
            workspace = os.path.join(boundary, "work")
            os.makedirs(workspace)
            with open(os.path.join(root, "AGENTS.md"), "w", encoding="utf-8") as handle:
                handle.write("invented instruction\n")
            preflight.assert_workspace_clean(workspace, stop_at=boundary)

    def test_boundary_directory_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            workspace = os.path.join(root, "work")
            os.mkdir(workspace)
            with open(os.path.join(root, "AGENTS.md"), "w", encoding="utf-8") as handle:
                handle.write("invented instruction\n")
            with self.assertRaises(BrokerError) as raised:
                preflight.assert_workspace_clean(workspace, stop_at=root)
        self.assertEqual(raised.exception.category, ErrorCategory.WORKSPACE_CONTAMINATED)


class PeerWorkspaceCleanTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "jobs" / "work"
        self.workspace.mkdir(parents=True)
        self.home = self.root / "isolated-codex"
        self.home.mkdir()
        self.config = self.home / "config.toml"
        self.record = self.root / "contamination.json"
        (self.root / "CLAUDE.md").write_text("synthetic instruction\n", encoding="utf-8")

    def check(self, **kwargs) -> None:
        preflight.assert_workspace_clean(
            str(self.workspace), stop_at=str(self.root), codex_home=str(self.home),
            record_to=str(self.record), **kwargs)

    def assert_contaminated(self, filename: str = "claude.md", **kwargs) -> None:
        with self.assertRaises(BrokerError) as raised:
            self.check(**kwargs)
        self.assertEqual(raised.exception.category, ErrorCategory.WORKSPACE_CONTAMINATED)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(record["files"], [filename])
        self.assertEqual(record["directory"], os.path.realpath(self.root))
        self.assertEqual(record["workspace"], os.path.realpath(self.workspace))

    def test_codex_ignores_ancestor_claude_without_fallback_config(self) -> None:
        for content in (None, "", '[projects.example]\ntrust_level = "trusted"\n'):
            with self.subTest(content=content):
                if content is not None:
                    self.config.write_text(content, encoding="utf-8")
                self.check(peer="codex")
        self.assertFalse(self.record.exists())

    def test_codex_always_refuses_standard_instruction_names(self) -> None:
        for filename in ("AGENTS.md", "AGENTS.override.md", ".rules", ".codexrules"):
            with self.subTest(filename=filename):
                path = self.root / filename
                path.write_text("synthetic instruction\n", encoding="utf-8")
                self.assert_contaminated(filename.lower(), peer="codex")
                path.unlink()

    def test_codex_refuses_configured_claude_fallback(self) -> None:
        self.config.write_text('project_doc_fallback_filenames = ["CLAUDE.md"]\n', encoding="utf-8")
        self.assert_contaminated(peer="codex")

    def test_codex_refuses_other_configured_fallback(self) -> None:
        self.config.write_text('project_doc_fallback_filenames = ["Team-Instructions.md"]\n', encoding="utf-8")
        (self.root / "Team-Instructions.md").write_text("synthetic\n", encoding="utf-8")
        self.assert_contaminated("team-instructions.md", peer="codex")

    def test_config_selected_profile_overrides_top_level_fallbacks(self) -> None:
        self.config.write_text('profile = "job"\n'
                               'project_doc_fallback_filenames = ["CLAUDE.md"]\n'
                               '[profiles.job]\nproject_doc_fallback_filenames = []\n', encoding="utf-8")
        self.check(peer="codex")
        self.config.write_text('profile = "job"\n[profiles.job]\n'
                               'project_doc_fallback_filenames = ["CLAUDE.md"]\n', encoding="utf-8")
        self.assert_contaminated(peer="codex")

    def test_explicit_profile_uses_fallback_and_inherits_top_level(self) -> None:
        self.config.write_text('project_doc_fallback_filenames = ["CLAUDE.md"]\n'
                               '[profiles.job]\nmodel = "synthetic"\n', encoding="utf-8")
        self.assert_contaminated(peer="codex", codex_profile="job")
        self.config.write_text('[profiles.job]\nproject_doc_fallback_filenames = ["CLAUDE.md"]\n', encoding="utf-8")
        self.assert_contaminated(peer="codex", codex_profile="job")

    def test_unselected_profile_does_not_add_fallback(self) -> None:
        self.config.write_text('[profiles.other]\nproject_doc_fallback_filenames = ["CLAUDE.md"]\n', encoding="utf-8")
        self.check(peer="codex")

    def test_unreadable_config_fails_closed(self) -> None:
        real_open = open

        def unreadable(path, *args, **kwargs):
            if os.fspath(path) == str(self.config):
                raise PermissionError("synthetic unreadable config")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=unreadable):
            self.assert_contaminated(peer="codex")

    def test_invalid_config_fails_closed(self) -> None:
        for content in ('broken = [', 'project_doc_fallback_filenames = "CLAUDE.md"',
                        'project_doc_fallback_filenames = [7]', 'profile = "missing"',
                        'profile = 7', 'profile = "job"\nprofiles = 7'):
            with self.subTest(content=content):
                self.config.write_text(content, encoding="utf-8")
                self.assert_contaminated(peer="codex")

    def test_claude_peer_always_refuses_claude_instructions(self) -> None:
        self.config.write_text('project_doc_fallback_filenames = []\n', encoding="utf-8")
        self.assert_contaminated(peer="claude")

    def test_ambient_codex_home_is_not_used(self) -> None:
        ambient = self.root / "ambient"
        ambient.mkdir()
        (ambient / "config.toml").write_text('project_doc_fallback_filenames = ["CLAUDE.md"]\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(ambient)}):
            self.check(peer="codex")

    def test_unreadable_ancestor_still_refuses_and_records(self) -> None:
        real_listdir = os.listdir
        blocked = os.path.realpath(self.workspace.parent)

        def unreadable(path):
            if path == blocked:
                raise PermissionError("synthetic unreadable ancestor")
            return real_listdir(path)

        with mock.patch.object(preflight.os, "listdir", side_effect=unreadable):
            with self.assertRaises(BrokerError) as raised:
                self.check(peer="codex")
        self.assertEqual(raised.exception.category, ErrorCategory.WORKSPACE_UNVERIFIABLE)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["directory"], blocked)


class WorkspaceEmptyTests(unittest.TestCase):
    def test_empty_workspace_is_accepted_and_nonempty_refused(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            preflight.assert_workspace_empty(workspace)
            with open(os.path.join(workspace, "invented.txt"), "w", encoding="utf-8") as handle:
                handle.write("sample\n")
            with self.assertRaises(BrokerError) as raised:
                preflight.assert_workspace_empty(workspace)
        self.assertEqual(raised.exception.category, ErrorCategory.WORKSPACE_CONTAMINATED)


class PeerHomeInventoryTests(unittest.TestCase):
    def test_inventory_counts_visible_entries_and_reports_auth_presence(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            system = os.path.join(home, "skills", ".system")
            os.makedirs(system)
            for name in ("visible", ".hidden"):
                os.mkdir(os.path.join(system, name))
            with open(os.path.join(home, "auth.json"), "w", encoding="utf-8") as handle:
                handle.write('{"invented": true}\n')
            report = preflight.peer_home_inventory(home)
        self.assertEqual(report["system_skills"], 1)
        self.assertEqual(report["user_skills"], 0)
        self.assertTrue(report["auth_json_present"])


if __name__ == "__main__":
    unittest.main()
