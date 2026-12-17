"""Schema and hygiene validation for tests/fixtures/gate_corpus.jsonl.

Validates ONLY the corpus fixture itself (never gate accuracy), so this test
suite passes on unmodified main regardless of current gate mismatches.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
CORPUS_PATH = ROOT / "tests" / "fixtures" / "gate_corpus.jsonl"

REQUIRED_FIELDS = frozenset({"id", "command", "cwd", "expected", "why"})
ALLOWED_FIELDS = REQUIRED_FIELDS | frozenset({"category"})
VALID_CWD = frozenset({"inside_repo", "outside_repo", "state_dir"})
VALID_EXPECTED = frozenset({"allow", "block"})
ALLOWED_PLACEHOLDERS = frozenset({"{{REPO_DIR}}", "{{OUTSIDE_DIR}}", "{{STATE_DIR}}"})
MIN_CASES = 300

ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
PLACEHOLDER_PATTERN = re.compile(r"\{\{[^}]+\}\}")
URL_PATTERN = re.compile(r"https?://[^\s'\"`<>)]+")
SECRET_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIV" r"ATE KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b"),
)


class GateCorpusSchemaTests(unittest.TestCase):
    def _load_lines(self) -> list[str]:
        self.assertTrue(CORPUS_PATH.is_file(), f"Missing corpus file: {CORPUS_PATH}")
        text = CORPUS_PATH.read_text(encoding="utf-8")
        self.assertTrue(text.strip(), "Corpus file must not be empty")
        return text.splitlines()

    def test_corpus_has_valid_jsonl_schema_and_minimum_size(self):
        lines = self._load_lines()
        self.assertGreaterEqual(
            len(lines),
            MIN_CASES,
            f"Corpus must contain at least {MIN_CASES} cases (found {len(lines)})",
        )

        seen_ids: set[str] = set()
        seen_pairs: set[tuple[str, str]] = set()
        seen_expected: set[str] = set()
        seen_cwd: set[str] = set()

        for lineno, line in enumerate(lines, 1):
            with self.subTest(line=lineno):
                self.assertTrue(line.strip(), f"Line {lineno} must not be blank")
                obj = json.loads(line)
                self.assertIsInstance(obj, dict, f"Line {lineno} must be a JSON object")

                keys = set(obj.keys())
                missing = REQUIRED_FIELDS - keys
                extra = keys - ALLOWED_FIELDS
                self.assertEqual(missing, set(), f"Line {lineno} missing fields: {sorted(missing)}")
                self.assertEqual(extra, set(), f"Line {lineno} has unexpected fields: {sorted(extra)}")

                for field in REQUIRED_FIELDS:
                    value = obj[field]
                    self.assertIsInstance(value, str, f"Line {lineno} field {field!r} must be a string")
                    self.assertTrue(value.strip(), f"Line {lineno} field {field!r} must be non-empty")

                if "category" in obj:
                    self.assertIsInstance(obj["category"], str)
                    self.assertTrue(obj["category"].strip())

                case_id = obj["id"]
                self.assertRegex(case_id, ID_PATTERN, f"Line {lineno} invalid id {case_id!r}")
                self.assertNotIn(case_id, seen_ids, f"Duplicate case id {case_id!r} at line {lineno}")
                seen_ids.add(case_id)

                cwd = obj["cwd"]
                self.assertIn(cwd, VALID_CWD, f"Line {lineno} invalid cwd {cwd!r}")
                seen_cwd.add(cwd)

                expected = obj["expected"]
                self.assertIn(expected, VALID_EXPECTED, f"Line {lineno} invalid expected {expected!r}")
                seen_expected.add(expected)

                pair = (cwd, obj["command"])
                self.assertNotIn(pair, seen_pairs, f"Duplicate (cwd, command) at line {lineno}: {pair!r}")
                seen_pairs.add(pair)

                for token in PLACEHOLDER_PATTERN.findall(obj["command"]):
                    self.assertIn(
                        token,
                        ALLOWED_PLACEHOLDERS,
                        f"Line {lineno} unknown placeholder {token!r}",
                    )

        self.assertEqual(seen_expected, VALID_EXPECTED, "Corpus must include both allow and block cases")
        self.assertEqual(seen_cwd, VALID_CWD, "Corpus must cover inside_repo, outside_repo, and state_dir")

    def test_corpus_has_no_secrets_or_real_external_urls(self):
        for lineno, line in enumerate(self._load_lines(), 1):
            obj = json.loads(line)
            combined = f"{obj['command']}\n{obj['why']}"
            for pattern in SECRET_PATTERNS:
                self.assertIsNone(
                    pattern.search(combined),
                    f"Line {lineno} ({obj['id']}) matched forbidden secret pattern {pattern.pattern!r}",
                )
            for url in URL_PATTERN.findall(combined):
                host = (urlparse(url).hostname or "").lower()
                self.assertTrue(
                    host == "example.invalid" or host.endswith(".example.invalid"),
                    f"Line {lineno} ({obj['id']}) uses non-example.invalid URL: {url!r}",
                )


if __name__ == "__main__":
    unittest.main()
