"""AUTH-S4A-R1 regressions; synthetic records and no elevation or real PAM."""
import ast
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.authority import Receipt, effective_policy_digest, evaluate_mode_b
from agent_bridge.authority import admin
from agent_bridge.authority.leakscan import scan
from agent_bridge.authority.service import AuthorityService, StoredReceiptVerifier
from agent_bridge.authority.service import privileged, security
from test_authority_envelope import envelope
from test_authority_grants import grant, request as evaluation_request
from test_authority_service import storage


class PeerCorrectionTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin', 'LOCAL_PEERCRED xucred is a Darwin kernel API')
    def test_real_unix_socketpair_returns_process_uid(self):
        left, right = socket.socketpair(socket.AF_UNIX)
        with left, right:
            self.assertEqual(security.peer_credentials(left)[0], os.getuid())
            self.assertEqual(security.peer_credentials(right)[0], os.getuid())

    def test_xucred_version_and_group_count_are_checked(self):
        connection = Mock()
        with patch.object(socket, 'LOCAL_PEERCRED', 1, create=True):
            for version, count in ((1, 1), (0, 0), (0, 17)):
                connection.getsockopt.return_value = struct.pack('@IIh2x16I', version, 51, count, *([52] * 16))
                with self.assertRaisesRegex(security.SecurityError, 'xucred'):
                    security.peer_credentials(connection)
            connection.getsockopt.return_value = b'short'
            with self.assertRaises(security.SecurityError):
                security.peer_credentials(connection)

    def test_unsupported_platform_refuses_clearly(self):
        with patch.object(security, 'socket', SimpleNamespace()):
            with self.assertRaisesRegex(security.SecurityError, 'LOCAL_PEERCRED'):
                security.peer_credentials(Mock())


@unittest.skipIf(os.name == 'nt', 'installed interpreter checks use POSIX root ownership')
class InterpreterCorrectionTests(unittest.TestCase):
    def lookup(self, path):
        mode = stat.S_IFREG | 0o555 if path.name in ('python3', 'interpreter') else stat.S_IFDIR | 0o755
        return SimpleNamespace(st_uid=0, st_mode=mode)

    def test_root_chain_accepts_and_writable_ancestor_names_failure(self):
        path = Path('/opt/authority/bin/python3')
        seen = []
        def clean(candidate):
            seen.append(candidate)
            return self.lookup(candidate)
        self.assertEqual(security.validate_root_path(path, executable=True, lookup=clean), path)
        self.assertEqual(seen, [path, *path.parents])
        for ancestor in (path, *path.parents):
            def unsafe(candidate):
                info = self.lookup(candidate)
                if candidate == ancestor:
                    info.st_mode |= 0o020
                return info
            with self.subTest(path=str(ancestor)), self.assertRaisesRegex(security.SecurityError, str(ancestor)):
                security.validate_root_path(path, executable=True, lookup=unsafe)
        for mode, uid in ((stat.S_IFREG | 0o555, 1001), (stat.S_IFLNK | 0o777, 0)):
            with self.assertRaises(security.SecurityError):
                security.validate_root_path(path, lookup=lambda candidate: SimpleNamespace(st_mode=mode, st_uid=uid))

    def test_privileged_command_uses_only_installed_record(self):
        with patch.object(sys, 'executable', '/untrusted/python3'), patch.object(Path, 'read_text', return_value='/opt/authority/bin/python3\n'), patch.object(Path, 'lstat', autospec=True, side_effect=self.lookup):
            command = admin.privileged_command('a' * 64, '/private/change.json')
        self.assertEqual(command[3], '/opt/authority/bin/python3')
        self.assertNotIn('/untrusted/python3', command)
        tree = ast.parse((ROOT / 'src/agent_bridge/authority/admin.py').read_text())
        self.assertFalse(any(isinstance(node, ast.Attribute) and node.attr == 'executable' for node in ast.walk(tree)))

    def test_installer_records_interpreter_before_building_release(self):
        source = (ROOT / 'scripts/install-authority-service.sh').read_text()
        embedded = source.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        # Execute just the record-writing block with isolated filesystem inputs.
        block = embedded.split("record = code / 'interpreter'", 1)[1].split('with tempfile.TemporaryDirectory()', 1)[0]
        block = "record = code / 'interpreter'" + block
        with tempfile.TemporaryDirectory() as temporary:
            code = Path(temporary)
            namespace = dict(code=code, interpreter=Path('/opt/authority/bin/python3'), os=os,
                             protected=Mock())
            exec(compile(block, '<installer record>', 'exec'), namespace)
            record = code / 'interpreter'
            self.assertEqual(record.read_text(), '/opt/authority/bin/python3\n')
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o444)
            exec(compile(block, '<installer record>', 'exec'), namespace)
            namespace['interpreter'] = Path('/different/python3')
            with self.assertRaises(SystemExit):
                exec(compile(block, '<installer record>', 'exec'), namespace)


@unittest.skipIf(os.name == 'nt', 'admin service requires POSIX identities and locks')
class AdminCorrectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        storage(self.root)
        self.changes = admin.PreparedChanges(self.root)

    def prepared(self, kind, payload):
        path = self.root / (secrets.token_hex(8) + '.json')
        digest = admin.prepare(kind, payload, path, lambda req: self.changes.register(req, (1001, 1002)))
        return digest, json.loads(path.read_text()), path

    def receipt(self, receipt_id, digest):
        return dict(receipt_id=receipt_id, typed_text='yes', origin_stamp='synthetic-attestation',
                    named_digest=digest, created_at='2026-01-01T00:00:00Z')

    def terminal(self, digest, answer=None):
        terminal = Mock()
        terminal.fileno.return_value = 10
        terminal.readline.return_value = (digest[:8] if answer is None else answer) + '\n'
        handle = Mock()
        handle.__enter__ = Mock(return_value=terminal)
        handle.__exit__ = Mock(return_value=False)
        return handle, terminal

    def test_summary_is_from_verified_file_and_wrong_confirmation_precedes_auth(self):
        content = b'["synthetic-exception"]'
        digest, req, path = self.prepared('exceptions', dict(content=base64.b64encode(content).decode(), digest=hashlib.sha256(content).hexdigest()))
        handle, terminal = self.terminal(digest, 'wrong')
        with patch.object(os, 'geteuid', return_value=0), patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}), patch('builtins.open', return_value=handle), patch.object(os, 'isatty', return_value=True), patch.object(privileged, 'authenticate_admin') as auth:
            with self.assertRaisesRegex(PermissionError, 'confirmation refused'):
                privileged.privileged_apply(digest, path)
            auth.assert_not_called()
        text = ''.join(call.args[0] for call in terminal.write.call_args_list)
        self.assertIn('Change kind: exceptions', text)
        self.assertIn('synthetic-exception', text)
        path.write_text(json.dumps({**req, 'kind': 'ceilings'}))
        with patch.object(privileged, 'confirm_change') as confirm:
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                privileged.review_request(digest, path, os.getuid())
            confirm.assert_not_called()

    def test_cli_confirmation_refuses_before_sudo(self):
        content = b'[]'
        digest, _, path = self.prepared('exceptions', dict(content=base64.b64encode(content).decode(), digest=hashlib.sha256(content).hexdigest()))
        handle, _ = self.terminal(digest, 'wrong')
        with patch.object(sys, 'argv', ['admin', 'apply', digest, '--request', str(path)]), patch.object(os, 'geteuid', return_value=1001), patch('builtins.open', return_value=handle), patch.object(os, 'isatty', return_value=True), patch('subprocess.run') as run:
            with self.assertRaises(PermissionError):
                admin.main()
            run.assert_not_called()

    def test_summaries_cover_all_kinds_and_protected_revocation_details(self):
        item = grant()
        receipt = self.receipt('synthetic-grant', item.payload_digest())
        (self.root / 'credentials/receipts.json').write_text(json.dumps({receipt['receipt_id']: receipt}))
        payload = dict(grant=json.loads(item.canonical_json()), grant_digest=item.payload_digest(), receipt=receipt)
        digest, req, _ = self.prepared('grant_issue', payload)
        summary = privileged.change_summary(req, self.root)
        for value in (item.id, 'Allowed effects', 'Forbidden effects', 'Caps', receipt['receipt_id']):
            self.assertIn(value, summary)
        self.changes.apply(digest, req, admin.Authentication(digest))
        _, revoke, _ = self.prepared('grant_revoke', {'grant_digest': item.payload_digest()})
        summary = privileged.change_summary(revoke, self.root)
        for value in (item.id, 'Allowed effects', 'Forbidden effects', 'Caps', receipt['receipt_id']):
            self.assertIn(value, summary)
        for kind, payload, expected in (
            ('release', {'release_digest': 'f' * 64}, ['f' * 64]),
            ('policy', {'files': {'src/synthetic.py': ''}, 'directory_digest': 'e' * 64}, ['src/synthetic.py', 'e' * 64]),
            ('ceilings', {'content': base64.b64encode(b'{"job_usd":"3"}').decode(), 'digest': hashlib.sha256(b'{"job_usd":"3"}').hexdigest()}, ['job_usd', '3']),
        ):
            summary = privileged.change_summary({'kind': kind, 'payload': payload})
            self.assertIn(kind, summary)
            for value in expected:
                self.assertIn(value, summary)

    def record_receipt(self, receipt):
        digest, req, path = self.prepared('receipt_record', {'receipt': receipt})
        handle, _ = self.terminal(digest)
        # Drive the privileged path through terminal review and fake PAM, then run
        # the service child in-process. Never use sudo, fork or real credentials.
        def fake_fork():
            return 0
        class ChildExit(BaseException):
            pass
        def child_exit(status):
            if status:
                raise AssertionError('service child refused')
            raise ChildExit()
        with ExitStack() as stack:
            stack.enter_context(patch.object(os, 'geteuid', return_value=0))
            stack.enter_context(patch.dict(os.environ, {'SUDO_UID': str(os.getuid())}))
            stack.enter_context(patch.object(privileged, 'SERVICE_ROOT', self.root))
            stack.enter_context(patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_name='synthetic-service')))
            stack.enter_context(patch('builtins.open', return_value=handle))
            stack.enter_context(patch.object(os, 'isatty', return_value=True))
            auth = stack.enter_context(patch.object(privileged, 'authenticate_admin'))
            stack.enter_context(patch.object(os, 'fork', side_effect=fake_fork))
            for name in ('initgroups', 'setgid', 'setuid'):
                stack.enter_context(patch.object(os, name))
            stack.enter_context(patch.object(os, '_exit', side_effect=child_exit))
            with self.assertRaises(ChildExit):
                privileged.privileged_apply(digest, path)
            auth.assert_called_once_with(os.getuid())
        self.assertTrue(StoredReceiptVerifier(self.root).verify_origin(Receipt(**receipt)))

    def test_receipt_record_then_grant_issue_and_approval_link_end_to_end(self):
        item = grant()
        grant_receipt = self.receipt('synthetic-grant', item.payload_digest())
        self.record_receipt(grant_receipt)
        digest, req, _ = self.prepared('grant_issue', dict(grant=json.loads(item.canonical_json()), grant_digest=item.payload_digest(), receipt=grant_receipt))
        self.changes.apply(digest, req, admin.Authentication(digest))
        service = AuthorityService(self.root)
        env = envelope(effective_policy_digest=effective_policy_digest(self.root / 'policy'))
        value = service.dispatch({'operation': 'submit_proposal', 'arguments': {'envelope': json.loads(env.canonical_json())}}, (1001, 1002))
        approval = self.receipt('synthetic-approval', value['digest'])
        self.record_receipt(approval)
        self.assertEqual(service.dispatch({'operation': 'submit_approval_receipt', 'arguments': {'receipt': approval}}, (1001, 1002)), {'linked': True})
        with self.assertRaises(ValueError):
            service.submit_approval_receipt(grant_receipt)
        for operation in ('receipt_record', 'apply'):
            with self.assertRaises(ValueError):
                service.dispatch({'operation': operation, 'arguments': {'receipt': approval}}, (1001, 1002))

    def test_unverified_receipt_is_not_stored(self):
        receipt = self.receipt('synthetic-unverified', 'f' * 64)
        digest, req, _ = self.prepared('receipt_record', {'receipt': receipt})
        with self.assertRaisesRegex(ValueError, 'unverified'):
            self.changes.apply(digest, req, admin.Authentication(digest))
        self.assertFalse((self.root / 'credentials/receipts.json').exists())
        verifier = StoredReceiptVerifier(self.root, owner_attestation=Receipt(**req['payload']['receipt']))
        self.assertFalse(verifier.verify_origin(Receipt(**{**receipt, 'origin_stamp': 'changed'})))


class LeakCorrectionTests(unittest.TestCase):
    def test_python_identifiers_pass_and_dns_hosts_stage(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy = Path(temporary)
            (policy / 'deny-terms.txt').write_text('SYNTHETIC_PRIVATE_MARKER\n')
            for text, expected in (
                ('diff --git a/src/module.py b/src/module.py\n+if os.path.exists(path):\n+    self.store.path.read_text()\n+    json.decoder.JSONDecoder().decode(value)\n+    pathlib.Path.cwd().resolve()\n+    self.io.write(text)\n+    self.dev = value\n', 'AUTHORIZE'),
                ('+endpoint = "build01.example-corp.com"\n', 'STAGE'),
                ('+endpoint = "build01.internal"\n', 'STAGE'),
                ('+endpoint = "BUILD01.EXAMPLE-CORP.COM"\n', 'STAGE'),
                ('+endpoint = "BUILD01.INTERNAL"\n', 'STAGE'),
            ):
                data = text.encode()
                env = envelope(artifacts={'diff': hashlib.sha256(data).hexdigest()})
                proof = scan(env, SimpleNamespace(read=lambda name: data), policy)
                from agent_bridge.authority import GrantAssociation
                association = GrantAssociation(grant(requires=['leak_scan_clean']), '2026-01-01T00:00:00Z', None)
                result = evaluate_mode_b(env, evaluation_request(evidence={}, leak_scan=proof), [association], datetime(2026, 1, 2, tzinfo=timezone.utc), [])
                self.assertEqual(result.outcome, expected)
