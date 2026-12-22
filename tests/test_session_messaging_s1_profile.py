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
        lookup = ('(allow mach-lookup (require-all (global-name "com.apple.SecurityServer") '
                  '(process-path "/usr/bin/security")))')
        self.assertEqual(codex, baseline)
        self.assertIn('(deny mach-lookup)', codex)
        self.assertNotIn('(allow mach-lookup', codex)
        self.assertEqual([line for line in claude.splitlines() if line.startswith('(allow mach-lookup')], [lookup])

    def test_an_approved_path_that_changes_kind_or_target_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            cwd = root / 'cwd'
            for p in (cwd, cwd / 'docs', cwd / 'was-file'):
                p.mkdir()
            (cwd / 'sample.txt').write_text('content')
            (cwd / 'swapped').symlink_to(cwd / 'sample.txt')
            args = dict(cwd=cwd, branch=root / 'branch', temp=root / 'temp', port=1234, provider='claude')
            text = generate_profile(**args, approved_reads=[f'{cwd}/sample.txt', f'{cwd}/docs/'])
            self.assertIn(f'(literal "{cwd}/sample.txt") (subpath "{cwd}/docs")', text)
            for path in ('was-file', 'sample.txt/', 'swapped', 'missing'):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'changed after it was approved'):
                    generate_profile(**args, approved_reads=[f'{cwd}/{path}'])

    @unittest.skipUnless(os.environ.get('SESSION_MESSAGING_PROFILE_TESTS') == '1' and os.path.isfile('/usr/bin/sandbox-exec'), 'requires sandbox-exec and SESSION_MESSAGING_PROFILE_TESTS=1')
    def test_claude_reads_only_approved_paths_and_runs_only_listed_programs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            cwd, branch, temp = (root / x for x in ('cwd', 'branch', 'temp'))
            for p in (cwd, branch, temp, cwd / 'docs', cwd / 'docs-private'):
                p.mkdir()
            readable = [cwd / 'sample.txt', cwd / 'docs' / 'a.txt']
            unreadable = [cwd / 'private.txt', cwd / 'docs-private' / 'a.txt', cwd / 'sample.txt.bak',
                          root / '.claude.json', branch / 'export.jsonl']
            for p in readable + unreadable:
                p.write_text('content')
            profile = generate_profile(
                cwd=cwd, branch=branch, temp=temp, port=1234, provider='claude',
                read_files=['/bin/sh', '/bin/bash', '/bin/cat', '/bin/ls', '/private/var/select/sh'],
                read_dirs=['/usr/lib', '/System', '/dev'], approved_reads=[f'{cwd}/sample.txt', f'{cwd}/docs/'],
                exec_files=['/bin/sh', '/bin/bash', '/bin/cat'],
                deny_reads=[root / '.claude.json', branch / 'export.jsonl'])

            def run(*argv):
                return subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, *map(str, argv)], capture_output=True)

            for p in readable:
                self.assertEqual(run('/bin/cat', p).stdout, b'content', p)
            for p in unreadable:
                result = run('/bin/cat', p)
                self.assertNotEqual(result.returncode, 0, p)
                self.assertEqual(result.stdout, b'', p)
            self.assertEqual(run('/bin/sh', '-c', '/bin/cat ' + str(readable[0])).stdout, b'content')
            # Readable, but not on the list of programs.
            self.assertNotEqual(run('/bin/sh', '-c', '/bin/ls /dev/null').returncode, 0)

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
