"""Artifact-specific leak evidence and fail-closed scanning."""
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.authority import GrantAssociation, evaluate_mode_b
from agent_bridge.authority.leakscan import scan, artifact_binding
from test_authority_envelope import envelope
from test_authority_grants import grant, request


class LeakScanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'deny-terms.txt').write_text('SYNTHETIC_PRIVATE_MARKER\n')
        self.data = b'+def safe_function(): pass\n'
        self.env = envelope(artifacts={'diff': hashlib.sha256(self.data).hexdigest()})
        self.source = type('Source', (), {'read': lambda inner, name: self.data})()
        self.grant = grant(requires=['leak_scan_clean'])
        self.snapshot = GrantAssociation(self.grant, '2026-01-01T00:00:00Z', None)

    def evaluate(self, proof, env=None):
        return evaluate_mode_b(env or self.env, request(evidence={}, leak_scan=proof), [self.snapshot],
                               datetime(2026, 1, 2, tzinfo=timezone.utc), [])

    def test_clean_bound_to_every_exact_artifact(self):
        proof = scan(self.env, self.source, self.root)
        result = self.evaluate(proof)
        self.assertEqual(result.outcome, 'AUTHORIZE')
        self.assertEqual(result.evidence_digests['leak_scan_clean'], artifact_binding(self.env))
        for env in (replace(self.env, artifacts={'other': next(iter(self.env.artifacts.values()))}),
                    replace(self.env, artifacts={**self.env.artifacts, 'extra': 'f' * 64}),
                    replace(self.env, job_id='different')):
            self.assertEqual(self.evaluate(proof, env).outcome, 'STAGE')

    def test_private_term_and_generic_patterns_stage(self):
        examples = ['SYNTHETIC_PRIVATE_MARKER', '/Users/<owner>/private', '/home/<owner>/private',
                    r'C:\Users\<owner>\private', 'owner@example.invalid', 'host.local', 'host.example.invalid',
                    '192.0.2.1', '2001:db8::1', '::1', '123456789012']
        for value in examples:
            with self.subTest(pattern=value):
                self.data = ('+' + value).encode()
                self.env = replace(self.env, artifacts={'diff': hashlib.sha256(self.data).hexdigest()})
                proof = scan(self.env, self.source, self.root)
                self.assertEqual(proof.reason, 'leak_detected')
                self.assertEqual(self.evaluate(proof).outcome, 'STAGE')

    def test_missing_empty_list_errors_mismatch_and_forged_claim_stage(self):
        path = self.root / 'deny-terms.txt'
        path.unlink()
        self.assertEqual(scan(self.env, self.source, self.root).reason, 'missing_term_list')
        self.assertEqual(self.evaluate(scan(self.env, self.source, self.root)).outcome, 'STAGE')
        path.write_text('# comments only\n')
        self.assertEqual(self.evaluate(scan(self.env, self.source, self.root)).outcome, 'STAGE')
        path.write_text('SYNTHETIC_PRIVATE_MARKER')
        with patch.object(type(self.source), 'read', side_effect=OSError):
            proof = scan(self.env, self.source, self.root)
        self.assertEqual(proof.reason, 'scanner_error')
        self.assertEqual(self.evaluate(proof).outcome, 'STAGE')
        self.data = b'changed'
        self.assertEqual(self.evaluate(scan(self.env, self.source, self.root)).outcome, 'STAGE')
        self.assertEqual(self.evaluate('f' * 64).outcome, 'STAGE')

    def test_example_grant_requires_scan(self):
        from agent_bridge.authority import parse_grant
        item = parse_grant((ROOT / 'config/authority-policy.example/grants/internal-code-change-v1.json').read_bytes())
        self.assertIn('leak_scan_clean', item.requires)
        self.assertEqual(item.on_missing_evidence, 'stage')
