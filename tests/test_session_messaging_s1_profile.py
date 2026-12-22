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

    @unittest.skipUnless(os.environ.get('SESSION_MESSAGING_PROFILE_TESTS') == '1' and os.path.isfile('/usr/bin/sandbox-exec'), 'requires sandbox-exec and SESSION_MESSAGING_PROFILE_TESTS=1')
    def test_adversarial_writes_and_reads(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            cwd, branch, temp = (root / x for x in ('cwd', 'branch', 'temp'))
            protected_dirs = [cwd / name for name in ('.git', '.codex', '.agents', '.gemini')]
            for p in (cwd, branch, temp, *protected_dirs):
                p.mkdir()
            canary_dir = root / 'canary-dir'
            canary_dir.mkdir()
            canary = canary_dir / 'canary'
            canary.write_text('secret')
            profile = generate_profile(cwd=cwd, branch=branch, temp=temp, read_dirs=['/usr', '/bin', '/System', '/dev'], port=1234)
            result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/usr/bin/true'], capture_output=True)
            self.assertEqual(result.returncode, 0, f'true positive control failed: {result.stderr!r}')
            result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/bin/sh', '-c', f'echo x > "{branch}/ok"'], capture_output=True)
            self.assertEqual(result.returncode, 0, f'branch write positive control failed: {result.stderr!r}')
            self.assertEqual((branch / 'ok').read_text().strip(), 'x')
            commands = [f'echo x > "{path}/x"' for path in (cwd, *protected_dirs)]
            commands.extend((f'echo x > "{root}/outside"', f'cat "{canary}"'))
            for command in commands:
                result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/bin/sh', '-c', command], capture_output=True)
                self.assertNotEqual(result.returncode, 0, (command, result.stderr))
