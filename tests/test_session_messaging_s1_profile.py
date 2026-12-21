import os
import subprocess
import tempfile
from pathlib import Path
import unittest
from agent_bridge.session_messaging.profile import generate_profile, validate_profile


class ProfileTest(unittest.TestCase):
    def test_profile_and_validation(self):
        args = dict(cwd='/tmp/session', branch='/tmp/branch', temp='/tmp/private', read_files=['/tmp/exact'], port=1234)
        profile = generate_profile(**args)
        self.assertIn('(deny file-read*)', profile)
        self.assertIn('(allow file-read* (literal "/"))', profile)
        self.assertIn(f'(literal "{Path("/tmp/exact").resolve()}")', profile)
        self.assertTrue(validate_profile(profile, **args))
        self.assertFalse(validate_profile(profile + '(allow default)', **args))
        with self.assertRaises(ValueError):
            generate_profile(cwd='/tmp/session', branch='/tmp/session/.git', temp='/tmp/private', port=1234)

    def test_only_claude_profile_allows_the_keychain_service_lookup(self):
        args = dict(cwd='/tmp/session', branch='/tmp/branch', temp='/tmp/private', port=1234,
                    deny_reads=['/tmp/synthetic-home/.claude'])
        baseline = generate_profile(**args)
        codex = generate_profile(**args, provider='codex')
        claude = generate_profile(**args, provider='claude')
        lookup = '(allow mach-lookup (global-name "com.apple.SecurityServer"))\n'
        self.assertEqual(codex, baseline)
        self.assertIn('(deny mach-lookup)', codex)
        self.assertNotIn('(allow mach-lookup', codex)
        self.assertEqual(claude.count(lookup), 1)
        self.assertEqual(claude.replace(lookup, ''), baseline)

    @unittest.skipUnless(os.environ.get('SESSION_MESSAGING_PROFILE_TESTS') == '1' and os.path.isfile('/usr/bin/sandbox-exec'), 'requires sandbox-exec and SESSION_MESSAGING_PROFILE_TESTS=1')
    def test_adversarial_writes_and_reads(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            cwd, branch, temp = (root / x for x in ('cwd', 'branch', 'temp'))
            records = branch / 'sessions'
            for p in (cwd, branch, temp, cwd / '.git', cwd / '.codex', records):
                p.mkdir()
            canary_dir = root / 'canary-dir'
            canary_dir.mkdir()
            canary = canary_dir / 'canary'
            canary.write_text('secret')
            profile = generate_profile(cwd=cwd, branch=branch, temp=temp, record_dir=records,
                                       read_dirs=['/usr', '/bin', '/System', '/dev'], port=1234)
            result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/usr/bin/true'], capture_output=True)
            self.assertEqual(result.returncode, 0, f'true positive control failed: {result.stderr!r}')
            result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/bin/sh', '-c', f'echo x > "{records}/ok"'], capture_output=True)
            self.assertEqual(result.returncode, 0, f'branch write positive control failed: {result.stderr!r}')
            self.assertEqual((records / 'ok').read_text().strip(), 'x')
            for command in [f'echo x > "{cwd}/x"', f'echo x > "{cwd}/.git/x"', f'echo x > "{cwd}/.codex/x"', f'echo x > "{root}/outside"', f'cat "{canary}"']:
                result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/bin/sh', '-c', command], capture_output=True)
                self.assertNotEqual(result.returncode, 0, (command, result.stderr))
