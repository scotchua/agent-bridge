import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_bridge import config, send_binding
from agent_bridge.rulebook import attach, init
from test_send_binding import StateCase, SYNTHETIC_EMAIL


class AttachmentTests(unittest.TestCase):
    def test_invalid_configuration(self):
        defaults = config.build_effective()
        for value in (None, {"path": ""}, {"brief_files": "file.md"},
                      {"max_brief_bytes": True}, {"max_brief_bytes": 74}, {"extra": 1}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "rulebook"):
                config.Config({**defaults.raw, "rulebook": value}, defaults.path)

    def test_dispatch_rejects_a_swapped_brief_or_section(self):
        digest = attach.dispatch_digest(hashlib.sha256(b"original").hexdigest(), b"rules")
        for brief, section in ((b"other", b"rules"), (b"original", b"changed")):
            with patch.dict(os.environ, {attach.DISPATCH_DIGEST: digest}), \
                    patch("sys.stdin", io.TextIOWrapper(io.BytesIO(section))), \
                    self.assertRaisesRegex(ValueError, "digest mismatch"):
                attach.read_dispatch(brief)

    def test_unset_is_empty(self):
        self.assertEqual(attach.build({})[0].encode(), b'')

    def test_attaches_and_records_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            init.initialize(Path(tmp))
            text, evidence = attach.build({'path': tmp})
            self.assertIn('Team rules', text)
            self.assertEqual(len(evidence['file_hashes']), 3)
            self.assertEqual(evidence['rulebook_status'], 'ok')

    def test_flagged_file_heading_is_neither_sent_nor_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init.initialize(root)
            path = root / "reference/manifest.json"
            manifest = json.loads(path.read_bytes())
            name = "person@example.com.md"
            (root / "RECORDS.md").rename(root / name)
            manifest["files"][name] = manifest["files"].pop("RECORDS.md")
            path.write_text(json.dumps(manifest))
            text, evidence = attach.build({"path": tmp, "brief_files": [name]})
            self.assertEqual(text, "")
            self.assertEqual(evidence["scan_result"], ["email"])
            self.assertNotIn(name, json.dumps(evidence))

    def test_oversized_and_hash_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            init.initialize(Path(tmp))
            text, evidence = attach.build({'path': tmp, 'max_brief_bytes': 100})
            self.assertEqual(text, '')
            self.assertEqual(evidence['rulebook_status'], 'oversized')
            self.assertFalse(evidence['attached'])
            full, _ = attach.build({'path': tmp})
            at_limit, evidence = attach.build({'path': tmp, 'max_brief_bytes': len(full.encode())})
            self.assertEqual(at_limit, full)
            self.assertTrue(evidence['attached'])
            below_limit, evidence = attach.build({'path': tmp, 'max_brief_bytes': len(full.encode()) - 1})
            self.assertEqual(below_limit, '')
            self.assertEqual(evidence['rulebook_status'], 'oversized')
            (Path(tmp) / 'TEAM-POLICY.md').write_text('changed')
            text, evidence = attach.build({'path': tmp})
            self.assertEqual(text, '')
            self.assertEqual(evidence['rulebook_status'], 'manifest hash mismatch')

    def test_scan_is_cached_and_flags_changed_files(self):
        from agent_bridge.rulebook import cli
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init.initialize(root)
            attach._scan_cache.clear()
            with patch.object(send_binding, 'identifier_classes', wraps=send_binding.identifier_classes) as scan:
                attach.build({'path': tmp})
                first_count = scan.call_count
                attach.build({'path': tmp})
                self.assertEqual(scan.call_count, first_count)
                policy = root / 'TEAM-POLICY.md'
                policy.write_text(policy.read_text() + '\nContact person@example.com\n')
                cli.refresh(root)
                text, evidence = attach.build({'path': tmp})
                self.assertEqual(text, '')
                self.assertEqual(evidence['rulebook_status'], 'scan_flagged')
                self.assertIn('email', evidence['scan_result'])
                self.assertGreater(scan.call_count, first_count)


class BindingTests(StateCase):
    def test_original_exception_is_usable_only_for_the_cleared_payload(self):
        section = b"## Team rules\n[BEGIN RULES]\nSynthetic rules\n[END RULES]\n\n"
        body = SYNTHETIC_EMAIL.encode()
        self.exception("single", body, route="execution")
        options = dict(route="execution", provider="codex", classification="client_derived",
                       exception_id="single", log_path=self.log)
        self.refused(send_binding.REFUSED_IDENTIFIERS, attach.release_payload,
                     body, body, send_binding.guard, **options)
        self.assertEqual(attach.release_payload(body, section, send_binding.guard, **options),
                         section + body)
        self.refused(send_binding.REFUSED_EXCEPTION, attach.release_payload,
                     body, section, send_binding.guard, **options)
