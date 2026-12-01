"""No elevation in tests: authentication is an explicit single-use test seam."""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.authority.admin import Authentication, PreparedChanges, change_digest, prepare, main
from agent_bridge.authority.service.privileged import privileged_apply
from test_authority_service import storage
from test_authority_grants import grant


@unittest.skipIf(os.name == 'nt', 'administrative path uses macOS/POSIX identities')
class AdminTests(unittest.TestCase):
    def setUp(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'service'
        self.root.mkdir(mode=0o700)
        storage(self.root)
        self.changes = PreparedChanges(self.root)
        self.request_path = self.root.parent / 'change.json'
        # Isolate the new interactive and installed-host seams; assertions below
        # still exercise fresh authentication and request re-reading.
        confirmation = patch('agent_bridge.authority.service.privileged.confirm_change')
        confirmation.start()
        self.addCleanup(confirmation.stop)
        command = patch('agent_bridge.authority.admin.privileged_command',
                        side_effect=lambda digest, path: ['/usr/bin/sudo', '-k', '--',
                            '/trusted/python3', digest, '--request', str(path)])
        command.start()
        self.addCleanup(command.stop)

    def prepared(self, content=b'[]', kind='exceptions', payload=None):
        value = payload or {'content': base64.b64encode(content).decode(), 'digest': hashlib.sha256(content).hexdigest()}
        path = self.request_path.with_name(secrets.token_hex(8) + '.json')
        digest = prepare(kind, value, path, lambda request: self.changes.register(request, (1001, 1002)))
        return digest, json.loads(path.read_text()), path

    def test_digest_bound_prepare_and_successful_single_use_apply(self):
        digest, request, path = self.prepared()
        self.assertEqual(digest, change_digest(request))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.changes.apply(digest, request, Authentication(digest))
        self.assertEqual((self.root / 'policy/exceptions.json').read_text(), '[]')
        with closing(sqlite3.connect(self.changes.store.path)) as db:
            self.assertEqual(db.execute('SELECT digest,state FROM admin_audit').fetchone(), (digest, 'APPLIED'))
        with self.assertRaises(ValueError):
            self.changes.apply(digest, request, Authentication(digest))

    def test_digest_mismatch_edited_file_and_nonce_reuse_refuse(self):
        digest, request, path = self.prepared()
        with self.assertRaises(ValueError):
            self.changes.apply('f' * 64, request, Authentication('f' * 64))
        edited = {**request, 'payload': {**request['payload'], 'digest': 'f' * 64}}
        path.write_text(json.dumps(edited))
        with self.assertRaises(ValueError):
            self.changes.apply(digest, json.loads(path.read_text()), Authentication(digest))
        new_digest = change_digest(edited)
        with self.assertRaises(ValueError):
            self.changes.apply(new_digest, edited, Authentication(new_digest))
        with self.assertRaises(sqlite3.IntegrityError):
            self.changes.register(request, (1001, 1002))
        self.changes.apply(digest, request, Authentication(digest))
        with self.assertRaises(ValueError):
            self.changes.apply(digest, request, Authentication(digest))

    def test_two_changes_cannot_ride_one_authentication(self):
        first, one, _ = self.prepared()
        second, two, _ = self.prepared(b'["synthetic"]')
        token = Authentication(first)
        with self.assertRaises(ValueError):
            self.changes.apply(second, two, token)
        self.changes.apply(first, one, token)
        with self.assertRaises(ValueError):
            self.changes.apply(second, two, token)
        self.assertEqual((self.root / 'policy/exceptions.json').read_text(), '[]')
        self.changes.apply(second, two, Authentication(second))

    def test_grant_issue_requires_trusted_receipt_and_revocation_uses_admin_path(self):
        item = grant()
        receipt = dict(receipt_id='fixture-grant', typed_text='yes', origin_stamp='opaque',
                       named_digest=item.payload_digest(), created_at='2026-01-01T00:00:00Z')
        payload = {'grant': json.loads(item.canonical_json()), 'grant_digest': item.payload_digest(), 'receipt': receipt}
        digest, request, _ = self.prepared(kind='grant_issue', payload=payload)
        with self.assertRaises(Exception):
            self.changes.apply(digest, request, Authentication(digest))
        (self.root / 'credentials/receipts.json').write_text(json.dumps({'fixture-grant': receipt}))
        digest, request, _ = self.prepared(kind='grant_issue', payload=payload)
        self.changes.apply(digest, request, Authentication(digest))
        digest, request, _ = self.prepared(kind='grant_revoke', payload={'grant_digest': item.payload_digest()})
        self.changes.apply(digest, request, Authentication(digest))
        with closing(sqlite3.connect(self.changes.store.path)) as db:
            row = db.execute('SELECT grant_digest,receipt_id,issued_at,revoked_at FROM grant_associations').fetchone()
            self.assertEqual(row[:2], (item.payload_digest(), 'fixture-grant'))
            self.assertTrue(row[2] and row[3])

    def test_apply_cli_forces_fresh_sudo_and_backend_does_not_trust_cached_sudo(self):
        digest, request, path = self.prepared()
        args = ['admin', 'apply', digest, '--request', str(path)]
        with patch.object(sys, 'argv', args), patch('os.geteuid', return_value=1001), patch('subprocess.run', return_value=Mock(returncode=1)) as run:
            with self.assertRaises(SystemExit):
                main()
            self.assertEqual(run.call_args_list[0].args[0], ['/usr/bin/sudo', '-k'])
            command = run.call_args_list[1].args[0]
            self.assertEqual(run.call_args_list[2].args[0], ['/usr/bin/sudo', '-k'])
            self.assertEqual(command[:3], ['/usr/bin/sudo', '-k', '--'])
            self.assertIn(digest, command)
        with patch('os.geteuid', return_value=1001):
            with self.assertRaises(PermissionError):
                privileged_apply(digest, str(path))
        with patch('os.geteuid', return_value=0), patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}), patch('agent_bridge.authority.service.privileged.authenticate_admin', side_effect=PermissionError('no interactive auth')) as auth:
            with self.assertRaises(PermissionError):
                privileged_apply(digest, str(path))
            auth.assert_called_once()
        self.assertEqual((self.root / 'policy/exceptions.json').read_text().strip(), '[]')

    def test_failed_change_burns_nonce_and_logs_failure(self):
        digest, request, _ = self.prepared(b'not-json')
        with self.assertRaises(ValueError):
            self.changes.apply(digest, request, Authentication(digest))
        with self.assertRaises(ValueError):
            self.changes.apply(digest, request, Authentication(digest))
        with closing(sqlite3.connect(self.changes.store.path)) as db:
            self.assertEqual(db.execute('SELECT state FROM admin_audit').fetchone()[0], 'FAILED')

    def test_policy_snapshot_and_ceiling_changes_verify_contents(self):
        from agent_bridge.authority import effective_policy_digest
        from agent_bridge.authority.ceilings import Ceilings
        import shutil
        policy = self.root.parent / 'private-policy'
        shutil.copytree(self.root / 'policy', policy)
        files = {path.relative_to(policy).as_posix(): base64.b64encode(path.read_bytes()).decode()
                 for path in policy.rglob('*') if path.is_file()}
        payload = {'files': files, 'directory_digest': effective_policy_digest(policy)}
        digest, request, _ = self.prepared(kind='policy', payload=payload)
        self.changes.apply(digest, request, Authentication(digest))
        self.assertEqual(effective_policy_digest(self.root / 'policy'), payload['directory_digest'])
        value = json.loads((policy / 'ceilings.json').read_text())
        value['job_usd'] = '1'
        digest, request, _ = self.prepared(json.dumps(value).encode(), kind='ceilings')
        self.changes.apply(digest, request, Authentication(digest))
        self.assertEqual(Ceilings.load(self.root / 'policy').job_usd, '1')
        bad = {'files': {'../escape': base64.b64encode(b'bad').decode()}, 'directory_digest': 'f' * 64}
        digest, request, _ = self.prepared(kind='policy', payload=bad)
        with self.assertRaises(ValueError):
            self.changes.apply(digest, request, Authentication(digest))
        self.assertFalse((self.root / 'escape').exists())

    def test_request_edited_during_authentication_never_reaches_mutation(self):
        digest, request, path = self.prepared()
        def edit_request(uid):
            path.write_text(json.dumps({**request, 'kind': 'ceilings'}))
        with patch('os.geteuid', return_value=0), patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}), patch('agent_bridge.authority.service.privileged.authenticate_admin', side_effect=edit_request):
            with self.assertRaisesRegex(ValueError, 'changed during authentication'):
                privileged_apply(digest, str(path))
        with closing(sqlite3.connect(self.changes.store.path)) as db:
            self.assertEqual(db.execute('SELECT state FROM admin_nonces').fetchone()[0], 'PREPARED')
