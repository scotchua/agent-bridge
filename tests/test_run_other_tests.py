"""Every test file runs somewhere: named in tests.yml, or by run_other_tests.py."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import run_other_tests  # noqa: E402


class OtherTestsTests(unittest.TestCase):
    def test_only_files_the_workflow_does_not_run_are_left(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "tests").mkdir()
            (root / ".github" / "workflows").mkdir(parents=True)
            for name in ("test_suite.py", "test_named.py", "test_group_a.py", "test_group_b.py", "test_new.py",
                         "test_off.py", "helper.py"):
                (root / "tests" / name).write_text("", encoding="utf-8")
            (root / ".github" / "workflows" / "tests.yml").write_text(
                'run: python3 tests/test_suite.py\nrun: python3 -m unittest discover -s tests -p "test_named.py"\n'
                'run: python3 -m unittest discover -v -s tests -p "test_group_*.py"\n'
                '# python3 -m unittest discover -s tests -p "test_off.py"\n'
                'run: true  # python3 -m unittest discover -s tests -p "test_off.py"\n', encoding="utf-8")
            self.assertEqual(run_other_tests.other_files(root), ["test_new.py", "test_off.py"])

    def test_the_parts_cover_every_file_once(self):
        names = run_other_tests.other_files()
        self.assertGreater(len(names), 20)
        parts = [run_other_tests.part_of(names, f"{number}/3") for number in (1, 2, 3)]
        self.assertEqual(sorted(sum(parts, [])), names)
        with self.assertRaises(ValueError):
            run_other_tests.part_of(names, "4/3")

    def test_a_file_without_tests_is_a_failure(self):
        name, code, tests, _ = run_other_tests.run_file("test_no_such_file_here.py")
        self.assertEqual((name, tests), ("test_no_such_file_here.py", 0))
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
