"""Offline action API and startup security tests, with synthetic ownership."""
import ast
import base64
from contextlib import closing
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent_bridge.authority import effective_policy_digest
from agent_bridge.authority.service import AuthorityService, StoredReceiptVerifier
from agent_bridge.authority.service.security import SecurityError, peer_credentials, validate_tree
from test_authority_envelope import envelope


def storage(root):
    policy = root / "policy"
    shutil.copytree(ROOT / "config/authority-policy.example", policy)
    (root / "credentials").mkdir()
    (root / "artifacts").mkdir()
    for path in (root, *root.rglob("*")):
        path.chmod(0o700 if path.is_dir() else 0o600)
    return policy


@unittest.skipIf(os.name == "nt", "macOS service uses POSIX ownership and file locking")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.policy = storage(self.root)
        self.service = AuthorityService(self.root)
        self.env = envelope(effective_policy_digest=effective_policy_digest(self.policy))

    def call(self, operation, **arguments):
        return self.service.dispatch({"operation": operation, "arguments": arguments}, (1001, 1002))

    def test_dispatch_has_only_action_handlers_and_no_admin_call_graph(self):
        self.assertEqual(set(self.service.DISPATCH), {"submit_proposal", "status", "envelope", "staged_list",
                         "submit_approval_receipt", "gate_authorize", "gate_run", "gate_resume"})
        # Follow local helper references too; a hidden self._admin() fails this test.
        forbidden = {"issue", "revoke", "apply", "prepare", "_apply_payload", "register",
                     "privileged_apply", "authenticate_admin", "symlink_to", "chmod", "chown",
                     "system", "exec", "eval", "subprocess", "admin", "PreparedChanges"}
        seen = set()
        def inspect_handler(name):
            if name in seen:
                return
            seen.add(name)
            function = getattr(AuthorityService, name)
            tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, forbidden, (name, node.attr))
                    if isinstance(node.value, ast.Name) and node.value.id == "self" and callable(getattr(AuthorityService, node.attr, None)):
                        inspect_handler(node.attr)
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, forbidden, (name, node.id))
        for name in self.service.DISPATCH.values():
            inspect_handler(name)
        with self.assertRaises(TypeError):
            self.service.DISPATCH["apply"] = "apply"
        for operation in ("apply", "grant_issue", "grant_revoke", "release", "policy", "exceptions", "ceilings"):
            with self.assertRaises(ValueError):
                self.call(operation)

    def test_proposal_queries_and_peer_audit(self):
        digest = self.call("submit_proposal", envelope=json.loads(self.env.canonical_json()))["digest"]
        self.assertEqual(self.call("envelope", digest=digest), json.loads(self.env.canonical_json()))
        self.assertEqual(self.call("status", digest=digest)["state"], "STAGED")
        self.assertEqual(self.call("staged_list"), [digest])
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute("SELECT DISTINCT uid,gid FROM request_audit").fetchall(), [(1001, 1002)])

    def test_forged_copied_and_self_made_receipts_refused(self):
        digest = self.call("submit_proposal", envelope=json.loads(self.env.canonical_json()))["digest"]
        receipt = dict(receipt_id="fixture", typed_text="yes", origin_stamp="claimed",
                       named_digest=digest, created_at="2026-01-01T00:00:00Z")
        for changes in ({}, {"origin_stamp": "forged"}, {"receipt_id": "copied"}):
            with self.assertRaises(Exception):
                self.call("submit_approval_receipt", receipt={**receipt, **changes})
        (self.root / "credentials/receipts.json").write_text(json.dumps({"fixture": receipt}))
        self.assertEqual(self.call("submit_approval_receipt", receipt=receipt), {"linked": True})
        with self.assertRaises(Exception):
            self.call("submit_approval_receipt", receipt=receipt)
        self.assertFalse(StoredReceiptVerifier(self.root).verify_origin(Mock(receipt_id="other")))

    def test_no_adapters_no_execution_or_provider_usage_injection(self):
        for operation in ("gate_run", "gate_resume"):
            with self.assertRaises(ValueError):
                self.call(operation, attempt_key="unknown")
        with self.assertRaises(TypeError):
            self.call("gate_run", attempt_key="unknown", usage={"input_tokens": 0})

    def test_startup_bad_ownership_modes_symlinks_and_hardlinks(self):
        # Fake UID avoids needing either root or the installed service account.
        validate_tree(self.root, 4242, owner=lambda info: 4242)
        with self.assertRaises(SecurityError):
            validate_tree(self.root, 4242, owner=lambda info: 4243)
        for mode in (0o777, 0o770, 0o750, 0o755):
            self.policy.chmod(mode)
            with self.assertRaises(SecurityError):
                validate_tree(self.root, 4242, owner=lambda info: 4242)
        self.policy.chmod(0o700)
        rules = self.policy / "ceilings.json"
        rules.chmod(0o622)
        with self.assertRaises(SecurityError):
            validate_tree(self.root, 4242, owner=lambda info: 4242)
        rules.chmod(0o600)
        link = self.root / "link"
        link.symlink_to(rules)
        with self.assertRaises(SecurityError):
            validate_tree(self.root, 4242, owner=lambda info: 4242)
        link.unlink()
        os.link(rules, link)
        with self.assertRaises(SecurityError):
            validate_tree(self.root, 4242, owner=lambda info: 4242)

    def test_getpeereid_uses_kernel_values(self):
        # Keep the kernel-value mock test, replacing the nonexistent socket API.
        import socket
        import struct
        connection = Mock()
        connection.getsockopt.return_value = struct.pack('@IIh2x16I', 0, 51, 1, 52, *([0] * 15))
        with patch.object(socket, 'LOCAL_PEERCRED', 1, create=True):
            self.assertEqual(peer_credentials(connection), (51, 52))
        connection.getsockopt.assert_called_once_with(getattr(socket, 'SOL_LOCAL', 0), 1, 76)

    def test_reservation_and_gate_commit_or_roll_back_together(self):
        from agent_bridge.authority import Receipt
        from test_authority_grants import Verifier
        contents = {'diff': b'+safe = True\n'}
        env = envelope(inputs={}, artifacts={name: hashlib.sha256(data).hexdigest() for name, data in contents.items()},
                       effective_policy_digest=effective_policy_digest(self.policy))
        digest = self.call('submit_proposal', envelope=json.loads(env.canonical_json()))['digest']
        self.service.binder.bind(Receipt('fixture', 'yes', 'opaque', digest, '2026-01-01T00:00:00Z'), Verifier())
        options = dict(digest=digest, mode='A', current_generation=env.lease_generation,
                       attempt_key='fixture-attempt', contents={name: base64.b64encode(data).decode() for name, data in contents.items()},
                       reservation_microusd=5_000_001, wall_seconds=60, receipt_id='fixture')
        self.assertEqual(self.call('gate_authorize', **options)['outcome'], 'WAITING')
        self.assertEqual(self.call('status', digest=digest)['state'], 'WAITING')
        options['reservation_microusd'] = 5_000_000
        options['receipt_id'] = 'forged'
        with self.assertRaises(Exception):
            self.call('gate_authorize', **options)
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM spend').fetchone()[0], 0)
        options['receipt_id'] = 'fixture'
        answer = self.call('gate_authorize', **options)
        self.assertEqual(answer['attempt_key'], 'fixture-attempt')
        self.assertEqual(self.call('status', digest=digest)['attempt']['state'], 'INTENT')
        self.assertEqual(self.call('status', digest=digest)['state'], 'STAGED')
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute('SELECT reserved FROM spend').fetchall(), [(5_000_000,)])
        with self.assertRaises(Exception):
            self.call('gate_authorize', **{**options, 'attempt_key': 'replacement'})

    def test_gate_recomputes_scan_and_does_not_trust_client_claim(self):
        from agent_bridge.authority import GrantAssociations, Receipt
        from test_authority_grants import Verifier, grant
        item = grant(requires=['leak_scan_clean'])
        (self.policy / 'grants/scan.json').write_text(item.canonical_json())
        (self.policy / 'deny-terms.txt').write_text('SYNTHETIC_PRIVATE_MARKER\n')
        GrantAssociations(self.service.path).issue(item, Receipt('fixture-grant', 'yes', 'opaque', item.payload_digest(), '2026-01-01T00:00:00Z'), Verifier())
        for index, content in enumerate((b'+SYNTHETIC_PRIVATE_MARKER', b'+safe = True')):
            env = envelope(inputs={}, job_id=f'scan-{index}', artifacts={'diff': hashlib.sha256(content).hexdigest()},
                           effective_policy_digest=effective_policy_digest(self.policy))
            digest = self.call('submit_proposal', envelope=json.loads(env.canonical_json()))['digest']
            answer = self.call('gate_authorize', digest=digest, mode='B', current_generation=env.lease_generation,
                               attempt_key=f'scan-{index}', contents={'diff': base64.b64encode(content).decode()},
                               reservation_microusd=1, wall_seconds=1,
                               evaluation=dict(classified_effects=['write'], changed_paths=['src/ordinary.py'],
                                               dependency_changed=False, evidence={'leak_scan_clean': next(iter(env.artifacts.values()))}))
            self.assertEqual(answer.get('outcome', 'AUTHORIZE'), 'STAGE' if index == 0 else 'AUTHORIZE')
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM spend').fetchone()[0], 1)

    def test_trusted_adapter_receives_budget_and_only_provider_readback_reconciles(self):
        from agent_bridge.authority import Receipt
        from test_authority_grants import Verifier
        env = envelope(inputs={}, artifacts={}, effective_policy_digest=effective_policy_digest(self.policy))
        digest = self.call('submit_proposal', envelope=json.loads(env.canonical_json()))['digest']
        self.service.binder.bind(Receipt('fixture', 'yes', 'opaque', digest, '2026-01-01T00:00:00Z'), Verifier())
        answer = self.call('gate_authorize', digest=digest, mode='A', current_generation=env.lease_generation,
                           attempt_key='billed', contents={}, reservation_microusd=5_000_000, wall_seconds=60, receipt_id='fixture')
        executor = Mock()
        executor.execute_with_limits.return_value = {'written': True}
        reconciler = Mock()
        reconciler.provider_usage.return_value = ({'input_tokens': 100_000, 'output_tokens': 20_000}, 5)
        self.service.executor, self.service.reconciler = executor, reconciler
        self.assertEqual(self.call('gate_run', attempt_key=answer['attempt_key'])['outcome'], 'CONFIRMED')
        executor.execute_with_limits.assert_called_once_with(env, 'billed', 5_000_000, 60)
        reconciler.provider_usage.assert_called_once_with('billed')
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute('SELECT charged,seconds FROM spend').fetchone(), (1_000_000, 5))
        with self.assertRaises(Exception):
            self.call('gate_run', attempt_key='billed')
        self.assertEqual(executor.execute_with_limits.call_count, 1)

    def test_usage_readback_failure_resumes_original_confirmed_attempt(self):
        from agent_bridge.authority import Receipt
        from test_authority_grants import Verifier
        env = envelope(inputs={}, artifacts={}, effective_policy_digest=effective_policy_digest(self.policy))
        digest = self.call('submit_proposal', envelope=json.loads(env.canonical_json()))['digest']
        self.service.binder.bind(Receipt('fixture', 'yes', 'opaque', digest, '2026-01-01T00:00:00Z'), Verifier())
        self.call('gate_authorize', digest=digest, mode='A', current_generation=env.lease_generation,
                  attempt_key='usage-retry', contents={}, reservation_microusd=1_000_000, wall_seconds=30, receipt_id='fixture')
        self.service.executor = Mock()
        self.service.executor.execute_with_limits.return_value = {'written': True}
        self.service.reconciler = Mock()
        self.service.reconciler.provider_usage.side_effect = [OSError('synthetic unavailable'), ({'input_tokens': 1, 'output_tokens': 0}, 2)]
        with self.assertRaises(OSError):
            self.call('gate_run', attempt_key='usage-retry')
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertIsNone(db.execute('SELECT charged FROM spend').fetchone()[0])
        self.assertEqual(self.call('gate_resume', attempt_key='usage-retry')['outcome'], 'CONFIRMED')
        self.assertEqual(self.call('status', digest=digest)['attempt']['state'], 'CONFIRMED')
        self.assertEqual(self.service.executor.execute_with_limits.call_count, 1)
        with closing(sqlite3.connect(self.service.path)) as db:
            self.assertEqual(db.execute('SELECT charged,seconds FROM spend').fetchone(), (5, 2))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0], 1)
