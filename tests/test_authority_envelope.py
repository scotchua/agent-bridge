"""Canonical action identities and clean policy snapshots."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.authority.envelope import (  # noqa: E402
    ActionEnvelope, ActionType, BatchEnvelope)
from agent_bridge.authority.errors import (  # noqa: E402
    InvalidEnvelopeError, PolicyDirtyError)
from agent_bridge.authority.policy_digest import effective_policy_digest  # noqa: E402


def envelope(**changes) -> ActionEnvelope:
    values = dict(
        action_type="merge_and_release_internal", target="internal/release",
        source_commit="a" * 40, destination_commit="b" * 40,
        inputs={"source": "1" * 64, "checks": "2" * 64},
        artifacts={"package": "3" * 64, "manifest": "4" * 64},
        effective_policy_digest="5" * 64, acceptance_version=1,
        lease_generation=7, expires_at="2999-01-01T00:00:00Z", job_id="job-1")
    values.update(changes)
    return ActionEnvelope(**values)


class EnvelopeTests(unittest.TestCase):
    def test_canonical_utf8_and_mapping_order(self):
        first = envelope(target="release/\u00e9")
        second = replace(first, inputs=dict(reversed(list(first.inputs.items()))),
                         artifacts=dict(reversed(list(first.artifacts.items()))))
        expected = json.dumps(json.loads(first.canonical_json()), sort_keys=True,
                              separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(first.canonical_json(), expected)
        self.assertIn("\u00e9", expected)
        self.assertEqual(first.digest(), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(first.digest(), second.digest())
        self.assertEqual(first.action_type, ActionType.MERGE_AND_RELEASE_INTERNAL)

    def test_each_field_changes_digest(self):
        first = envelope()
        changes = dict(
            action_type="test_external_write", target="another/release",
            source_commit="c" * 40, destination_commit="d" * 40,
            inputs={"source": "6" * 64}, artifacts={"package": "7" * 64},
            effective_policy_digest="8" * 64, acceptance_version=2,
            lease_generation=8, expires_at="2999-01-02T00:00:00Z", job_id="job-2")
        self.assertEqual(set(changes), set(first.__dataclass_fields__))
        for name, value in changes.items():
            with self.subTest(field=name):
                self.assertNotEqual(first.digest(), replace(first, **{name: value}).digest())

    def test_envelope_owns_immutable_mapping_copies(self):
        source = {"input": "a" * 64}
        first = envelope(inputs=source, artifacts=source)
        digest = first.digest()
        source["input"] = "b" * 64
        self.assertEqual(first.digest(), digest)
        with self.assertRaises(TypeError):
            first.inputs["input"] = "c" * 64
        with self.assertRaises(TypeError):
            first.artifacts["input"] = "c" * 64
        with self.assertRaises(FrozenInstanceError):
            first.job_id = "changed"

    def test_invalid_fields_are_refused(self):
        cases = [
            ("action_type", "execute"), ("action_type", None),
            ("source_commit", "a" * 39), ("source_commit", "z" * 40),
            ("destination_commit", "b" * 41), ("destination_commit", 12),
            ("effective_policy_digest", "g" * 64),
            ("effective_policy_digest", "a" * 63),
            ("inputs", {"source": "z" * 64}), ("artifacts", {"out": "a"}),
            ("inputs", {1: "a" * 64}), ("artifacts", []),
            ("expires_at", "2999-01-01"), ("expires_at", "2999-01-01T00:00:00"),
            ("expires_at", "2999-01-01T01:00:00+01:00"),
            ("expires_at", "2999-02-30T00:00:00Z"),
            ("acceptance_version", True), ("lease_generation", "7"),
            ("job_id", ""), ("target", None),
        ]
        for name, value in cases:
            with self.subTest(field=name, value=value):
                with self.assertRaises(InvalidEnvelopeError):
                    envelope(**{name: value})

    def test_full_sha256_commits_and_utc_offset_are_supported(self):
        envelope(source_commit="a" * 64, destination_commit="b" * 64,
                 expires_at="2999-01-01T00:00:00.123456+00:00")

    def test_batch_is_fixed_sorted_and_sensitive_to_membership(self):
        a, b = envelope().digest(), envelope(job_id="job-2").digest()
        source = [b, a]
        batch = BatchEnvelope(source)
        source.clear()
        self.assertEqual(batch.members, tuple(sorted((a, b))))
        self.assertEqual(batch.digest(), BatchEnvelope((a, b)).digest())
        self.assertNotEqual(batch.digest(), BatchEnvelope((a,)).digest())
        self.assertNotEqual(batch.digest(), BatchEnvelope((a, b, b)).digest())
        self.assertEqual(batch.digest(), hashlib.sha256(
            batch.canonical_json().encode("utf-8")).hexdigest())
        with self.assertRaises(FrozenInstanceError):
            batch.members = ()
        with self.assertRaises(InvalidEnvelopeError):
            BatchEnvelope(("not-a-digest",))


class PolicyDigestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "policy"
        self.path.mkdir()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.path), *args], check=True,
                              capture_output=True, timeout=30)

    def clean_repo(self):
        self.git("init", "-q")
        (self.path / "rules.txt").write_text("deny by default\n", encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "policy")

    def test_clean_git_tree_and_metadata_independence(self):
        self.clean_repo()
        digest = effective_policy_digest(self.path)
        self.assertEqual(len(digest), 64)
        (self.path / ".git" / "synthetic-metadata").write_text("metadata", encoding="utf-8")
        self.assertEqual(digest, effective_policy_digest(self.path))

    def test_modified_staged_untracked_and_ignored_refused(self):
        self.clean_repo()
        original = (self.path / "rules.txt").read_bytes()
        for state in ("modified", "staged", "untracked", "ignored"):
            with self.subTest(state=state):
                if state in ("modified", "staged"):
                    (self.path / "rules.txt").write_text("changed", encoding="utf-8")
                    if state == "staged":
                        self.git("add", "rules.txt")
                else:
                    (self.path / "extra.txt").write_text("new", encoding="utf-8")
                    if state == "ignored":
                        (self.path / ".git" / "info" / "exclude").write_text(
                            "extra.txt\n", encoding="utf-8")
                with self.assertRaises(PolicyDirtyError):
                    effective_policy_digest(self.path)
                if state == "staged":
                    self.git("reset", "-q", "HEAD", "--", "rules.txt")
                (self.path / "rules.txt").write_bytes(original)
                (self.path / "extra.txt").unlink(missing_ok=True)

    def test_plain_tree_hashes_names_contents_and_nested_files(self):
        (self.path / "nested").mkdir()
        first = self.path / "nested" / "first"
        first.write_bytes(b"a\x00b")
        initial = effective_policy_digest(self.path)
        first.write_bytes(b"a\x00c")
        changed = effective_policy_digest(self.path)
        self.assertNotEqual(initial, changed)
        first.rename(first.with_name("second"))
        self.assertNotEqual(changed, effective_policy_digest(self.path))

    def test_tree_digest_ignores_creation_order(self):
        (self.path / "b").write_bytes(b"second")
        (self.path / "a").write_bytes(b"first")
        digest = effective_policy_digest(self.path)
        (self.path / "b").unlink()
        (self.path / "a").unlink()
        (self.path / "a").write_bytes(b"first")
        (self.path / "b").write_bytes(b"second")
        self.assertEqual(digest, effective_policy_digest(self.path))

    def test_policy_subdirectory_refuses_dirty_sibling(self):
        self.clean_repo()
        nested = self.path / "nested"
        nested.mkdir()
        (nested / "rules").write_bytes(b"policy")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "nested policy")
        self.assertEqual(len(effective_policy_digest(nested)), 64)
        (self.path / "rules.txt").write_bytes(b"changed sibling")
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(nested)

    def test_symlink_file_directory_and_root_refused(self):
        target = self.path / "target"
        target.write_text("policy", encoding="utf-8")
        link = self.path / "link"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(self.path)
        link.unlink()
        directory = self.path / "nested"
        directory.mkdir()
        link.symlink_to(directory, target_is_directory=True)
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(self.path)
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(link)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO unavailable")
    def test_special_file_refused_without_reading_it(self):
        os.mkfifo(self.path / "pipe")
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(self.path)

    def test_missing_or_file_root_refused(self):
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(self.path / "missing")
        file = self.path / "rules"
        file.write_bytes(b"rules")
        with self.assertRaises(PolicyDirtyError):
            effective_policy_digest(file)


if __name__ == "__main__":
    unittest.main()
