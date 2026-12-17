"""Direction-scoped admission accounting."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_bridge import registry


class DirectionConcurrencyTests(unittest.TestCase):
    def test_counts_direction_and_legacy_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('legacy', 'gemini_claude', 'gemini_codex'):
                (root / name).touch()
            class Config:
                def state(self, name):
                    return str(root)
            statuses = {
                'legacy': {'peer': 'claude'},
                'gemini_claude': {'caller': 'gemini', 'peer': 'claude'},
                'gemini_codex': {'caller': 'gemini', 'peer': 'codex'},
            }
            with patch.object(registry, '_job_still_running', return_value=True), patch.object(
                registry, 'read_status', side_effect=lambda cfg, job: statuses[job]
            ):
                cfg = Config()
                self.assertEqual(registry.count_active(cfg), 3)
                for caller, peer in (('codex', 'claude'), ('gemini', 'claude'), ('gemini', 'codex')):
                    self.assertEqual(registry.count_active(cfg, caller=caller, peer=peer), 1)
                self.assertEqual(registry.count_active(cfg, caller='claude', peer='codex'), 0)

class DirectionReportingTests(unittest.TestCase):
    def test_local_first_report_separates_callers_and_legacy(self):
        import argparse
        import contextlib
        import io
        from agent_bridge import admin
        rows = [
            {'peer': 'claude', 'local_first': {'bypass': 'needs_judgment'}},
            {'caller': 'gemini', 'peer': 'claude', 'local_first': {'digest_receipt_id': 'id'}},
            {'caller': 'gemini', 'peer': 'codex', 'local_first': {'bypass': 'local_unavailable'}},
        ]
        with patch.object(admin, '_reporting_rows', return_value=rows):
            for caller, peer, expected, excluded in (
                ('codex', 'claude', 'needs_judgment', 'digest_receipt_id'),
                ('gemini', 'claude', 'digest_receipt_id', 'needs_judgment'),
                ('gemini', 'codex', 'local_unavailable', 'digest_receipt_id'),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    admin.cmd_local_first(None, argparse.Namespace(caller=caller, peer=peer))
                self.assertIn(expected, out.getvalue())
                self.assertNotIn(excluded, out.getvalue())


if __name__ == '__main__':
    unittest.main()
