"""Offline tests for screened bridge IDs and guarded execution sends."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import operator_isolation  # noqa: F401

from agent_bridge import random_id, send_binding
from agent_bridge.backends import gemini_backend
from agent_bridge.execution import aider_task, claude_task, codex_review, codex_task


class RandomIdTests(unittest.TestCase):
    def test_length_and_alphabet(self):
        for length in (1, 15, 16, 31, 32, 33):
            value = random_id.random_hex_id(length)
            self.assertEqual(len(value), length)
            self.assertRegex(value, r"^[0-9a-f]+$")

    def test_retries_when_context_joins_two_clean_parts(self):
        self.assertEqual(send_binding.identifier_classes("1234-"), ())
        self.assertEqual(send_binding.identifier_classes("5678abcd"), ())
        with mock.patch("secrets.token_hex", side_effect=["5678abcd", "a678abcd"]) as draw:
            self.assertEqual(random_id.random_hex_id(8, prefix="1234-"), "a678abcd")
        self.assertEqual(draw.call_args_list, [mock.call(4), mock.call(4)])

    def test_retries_are_bounded(self):
        with mock.patch("secrets.token_hex", return_value="1234567890abcdef" * 2) as draw:
            with self.assertRaisesRegex(RuntimeError, "could not generate an identifier-free random hex ID"):
                random_id.random_hex_id(32)
        self.assertEqual(draw.call_count, random_id._MAX_ATTEMPTS)

    def test_generated_ids_in_provider_context(self):
        for _ in range(2000):
            job = random_id.random_hex_id(32, prefix="/", suffix="/harness/")
            harness = random_id.random_hex_id(32, prefix="/harness/", suffix="/generation-worktree")
            review = random_id.random_hex_id(32, prefix="review-", suffix="/")
            delimiter = random_id.random_hex_id(32, prefix="<UNTRUSTED_DIFF_", suffix=">")
            self.assertEqual(send_binding.identifier_classes(f"/{job}/harness/{harness}/generation-worktree"), ())
            self.assertEqual(send_binding.identifier_classes(f"/{job}/harness/review-{review}/"), ())
            self.assertEqual(send_binding.identifier_classes(f"<UNTRUSTED_DIFF_{delimiter}></UNTRUSTED_DIFF_{delimiter}>"), ())

    def test_gemini_consultation_agent_name_retries(self):
        with mock.patch("secrets.token_hex", side_effect=["1234567890abcdef", "ab" * 8]) as draw:
            name = gemini_backend.new_agent_name()
        self.assertEqual(name, gemini_backend.AGENT_PREFIX + "ab" * 8)
        self.assertEqual(draw.call_args_list, [mock.call(8), mock.call(8)])


class ClientDerivedRefusalTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def check_refusal(self, category, identifier):
        brief = f"Check this synthetic identifier {identifier} before the update."
        for provider, lane, payload in (
            ("claude", claude_task, brief.encode()),
            ("codex", codex_task, brief.encode()),
            ("gemini", claude_task, gemini_backend.stdin_message(brief).encode()),
        ):
            with self.subTest(execution=provider):
                job = self.root / provider
                job.mkdir(mode=0o700)
                with self.assertRaisesRegex(lane.TaskError, "identifiers_need_exception") as refused:
                    lane._release_send(payload, provider, "client_derived", job, ("execution",))
                self.assertIn(category, refused.exception.__cause__.classes)

            with self.subTest(consultation=provider):
                self.check_guard("peer", provider, brief, category)

        # Test the guard on complete review bodies. The review harnesses
        # currently pass these directly to the CLI without invoking the guard.
        review = dict(base="a" * 40, head="b" * 40, merge_base="c" * 40, diff=b"example")
        prompt = codex_review.build_prompt(brief, review)
        with self.subTest(review="codex"):
            self.check_guard("execution", "codex", prompt, category)
        with self.subTest(review="gemini"):
            wire = gemini_backend.stdin_message(prompt.decode()).encode()
            self.check_guard("execution", "gemini", wire, category)

        brief_path = self.root / "brief.md"
        brief_path.write_text(brief, encoding="utf-8")
        with self.assertRaisesRegex(aider_task.TaskError, "aider refuses client_derived"):
            aider_task.run_task(brief=brief_path, repo=self.root, task_root=self.root,
                                aider_bin=self.root / "aider", classification="client_derived",
                                verify_argv=[])

    def check_guard(self, route, provider, payload, category):
        with self.assertRaises(send_binding.SendRefused) as refused:
            send_binding.guard(payload, route=route, provider=provider,
                               classification="client_derived", legacy=[(route,)],
                               log_path=str(self.root / "decisions.jsonl"))
        self.assertEqual(refused.exception.reason, send_binding.REFUSED_IDENTIFIERS)
        self.assertIn(category, refused.exception.classes)

    def test_account(self):
        self.check_refusal("account", "4111 1111 1111 1111")

    def test_ssn(self):
        self.check_refusal("ssn", "123-45-6789")

    def test_ein(self):
        self.check_refusal("ein", "12-3456789")

    def test_phone(self):
        self.check_refusal("phone", "(555) 010-0199")

    def test_email(self):
        self.check_refusal("email", "contact@example.invalid")
