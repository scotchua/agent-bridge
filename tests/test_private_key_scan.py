"""The repository holds no private key, and the scanner that says so works."""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import private_key_scan as scan  # noqa: E402


class PrivateKeyScanTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def test_the_working_tree_holds_nothing_key_shaped(self):
        self.assertEqual(scan.scan_tree(ROOT), [])

    def test_the_scanner_finds_a_planted_key_by_content(self):
        marker = "-----BEGIN OPENSSH " + "PRIV" + "ATE " + "KEY-----\n"
        (self.directory / "notes.txt").write_text(marker, encoding="utf-8")
        self.assertEqual(scan.scan_tree(self.directory), ["notes.txt"])
        self.assertEqual(scan.main(["--root", str(self.directory)]), 1)

    def test_the_scanner_finds_a_planted_key_by_name(self):
        for name in ("id_ed25519", "release.pem"):
            (self.directory / name).write_bytes(b"synthetic\n")
        self.assertEqual(sorted(scan.scan_tree(self.directory)), ["id_ed25519", "release.pem"])


if __name__ == "__main__":
    unittest.main()
