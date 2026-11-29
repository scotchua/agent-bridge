"""Packaged consent setup, using only temporary private state."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import drift, packaged_setup, qualification, requalify_consent, store


class ConsentTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.sb = Sandbox()
        self.addCleanup(self.sb.cleanup)

    def test_prompt_default_and_only_once(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch("builtins.input", return_value="") as ask:
            packaged_setup.ask_requalification(self.sb.cfg, self.home.name)
            packaged_setup.ask_requalification(self.sb.cfg, self.home.name)
        ask.assert_called_once()
        self.assertEqual(requalify_consent.read(self.sb.cfg), "granted")
        self.assertTrue(qualification.enabled(self.home.name, drift.schedule_path(self.home.name)))
        self.assertEqual(os.stat(self.sb.cfg.state("requalify-consent.json")).st_mode & 0o777, 0o600)

    def test_decline_and_noninteractive(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=False), mock.patch("builtins.input") as ask:
            packaged_setup.ask_requalification(self.sb.cfg, self.home.name)
        ask.assert_not_called()
        self.assertIsNone(requalify_consent.read(self.sb.cfg))
        with mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch("builtins.input", return_value="n"):
            packaged_setup.ask_requalification(self.sb.cfg, self.home.name)
        self.assertEqual(requalify_consent.read(self.sb.cfg), "declined")
        self.assertFalse(qualification.enabled(self.home.name, drift.schedule_path(self.home.name)))

    def test_eof_leaves_consent_and_setting_absent(self):
        with mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch("builtins.input", side_effect=EOFError):
            packaged_setup.ask_requalification(self.sb.cfg, self.home.name)
        self.assertIsNone(requalify_consent.read(self.sb.cfg))
        self.assertFalse(os.path.exists(os.path.join(drift.paths(self.home.name)["root"], "settings.json")))

    def test_existing_disabled_setting_is_respected(self):
        settings = os.path.join(drift.paths(self.home.name)["root"], "settings.json")
        store.atomic_write_json(settings, {"auto_requalify": False})
        with mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch("builtins.input", return_value="yes"):
            packaged_setup.ask_requalification(self.sb.cfg, self.home.name)
        self.assertFalse(qualification.enabled(self.home.name, drift.schedule_path(self.home.name)))


if __name__ == "__main__":
    unittest.main()
