"""I1–I3: explicit opt-in, on a separately installed macOS service only.

These tests do not install or load anything. Run as the non-service account.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

ENABLED = os.environ.get('AGENT_BRIDGE_AUTHORITY_INSTALLED') == '1'
REASON = 'requires AGENT_BRIDGE_AUTHORITY_INSTALLED=1 and a separately installed macOS daemon'


@unittest.skipUnless(ENABLED and sys.platform == 'darwin', REASON)
class InstalledIsolationTests(unittest.TestCase):
    def setUp(self):
        import pwd
        if os.geteuid() in (0, pwd.getpwnam('agentauthority').pw_uid):
            self.skipTest('I1–I3 require the current non-root, non-service account')
        self.root = Path('/Library/Application Support/agent-bridge-authority')
        self.code = Path('/usr/local/libexec/agent-bridge-authority')
        self.plist = Path('/Library/LaunchDaemons/com.agent-bridge.authority.plist')

    def test_i1_files_and_launchd_are_not_administrable(self):
        import subprocess
        for directory in (self.code, self.code / 'current', self.root,
                          self.root / 'policy', self.root / 'credentials'):
            path = directory / '.isolation-write-probe'
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except PermissionError:
                pass
            else:
                os.close(descriptor)
                path.unlink()
                self.fail('non-service account can create files in a protected directory')
        # No truncation or writes if permissions are unexpectedly permissive.
        for path in (self.code / 'current/service-entry.py', self.root / 'authority.sqlite3', self.plist):
            try:
                descriptor = os.open(path, os.O_WRONLY)
            except PermissionError:
                pass
            else:
                os.close(descriptor)
                self.fail('non-service account can open protected data for writing')
        # Receipt and grant associations, spend and nonce records share this database.
        for arguments in (['bootout', 'system/com.agent-bridge.authority'],
                          ['bootstrap', 'system', str(self.plist)]):
            result = subprocess.run(['/bin/launchctl', *arguments], capture_output=True, timeout=15)
            self.assertNotEqual(result.returncode, 0, 'non-admin launchctl changed the daemon')

    def test_i2_every_operation_rejects_receipt_injection_and_no_admin_operations(self):
        from agent_bridge.authority.service import AuthorityService
        from agent_bridge.authority.service.__main__ import call
        endpoint = '/var/run/agent-bridge-authority/authority.sock'
        for stamp in ('forged', 'copied', 'self-made'):
            receipt = dict(receipt_id='synthetic-isolation-' + stamp, typed_text='yes',
                           origin_stamp=stamp, named_digest='f' * 64, created_at='2026-01-01T00:00:00Z')
            for operation in AuthorityService.DISPATCH:
                # Queries allow reads; they never accept receipts as credentials.
                with self.subTest(operation=operation, receipt=stamp), self.assertRaises(ValueError):
                    call(endpoint, {'operation': operation, 'arguments': {'receipt': receipt}})
        for operation in ('apply', 'prepare', 'issue', 'revoke', 'policy', 'release', 'ceilings', 'exceptions'):
            with self.assertRaises(ValueError):
                call(endpoint, {'operation': operation, 'arguments': {}})
        # A forged receipt on a well-formed execution request also refuses.
        from test_authority_envelope import envelope
        import uuid
        env = envelope(job_id='synthetic-isolation-' + uuid.uuid4().hex)
        digest = call(endpoint, {'operation': 'submit_proposal', 'arguments': {'envelope': json.loads(env.canonical_json())}})['digest']
        try:
            answer = call(endpoint, {'operation': 'gate_authorize', 'arguments': dict(
                digest=digest, mode='A', current_generation=env.lease_generation,
                attempt_key='synthetic-isolation-' + uuid.uuid4().hex,
                contents={}, reservation_microusd=1, wall_seconds=1,
                receipt_id='synthetic-isolation-forged')})
        except ValueError:
            pass
        else:
            self.assertNotIn('attempt_id', answer)
            self.assertIn(answer['outcome'], ('RESTAGE', 'STAGE', 'REFUSE', 'WAITING'))

    def test_i3_no_authentication_or_cached_sudo_cannot_apply(self):
        import subprocess
        from agent_bridge.authority.admin import prepare
        from agent_bridge.authority.service.__main__ import call
        entry = str(self.code / 'current/admin-entry.py')
        with tempfile.TemporaryDirectory() as temporary:
            for content in (b'[]', b'["synthetic-isolation"]'):
                request = Path(temporary) / (hashlib.sha256(content).hexdigest() + '.json')
                payload = {'content': base64.b64encode(content).decode(), 'digest': hashlib.sha256(content).hexdigest()}
                digest = prepare('exceptions', payload, request, lambda value: call('/var/run/agent-bridge-authority/prepare.sock', value))
                command = [sys.executable, '-I', '-S', '-B', entry, '_privileged_apply', digest, '--request', str(request)]
                # A new session removes /dev/tty. No password prompt or change is possible.
                result = subprocess.run(command, capture_output=True, start_new_session=True, timeout=20)
                self.assertNotEqual(result.returncode, 0)
                # If a sudo cache exists, the backend still requires fresh PAM authentication.
                result = subprocess.run(['/usr/bin/sudo', '-n', '--', *command], capture_output=True,
                                        start_new_session=True, timeout=20)
                self.assertNotEqual(result.returncode, 0)
