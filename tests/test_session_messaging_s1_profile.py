import os
import subprocess
import tempfile
from pathlib import Path
import unittest
from agent_bridge.session_messaging.profile import generate_profile, shared_folders, validate_profile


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

    def test_shared_folders_are_limited_to_the_session_project(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            cwd = root / 'cwd'
            for p in (cwd / 'docs', root / 'cwd-other'):
                p.mkdir(parents=True)
            (cwd / 'file').write_text('content')
            (cwd / 'link').symlink_to(cwd / 'docs')
            for folders, expected in ((['cwd/docs'], ['cwd/docs']), (['cwd'], ['cwd']), (['.'], ['cwd']),
                                      (['cwd-other', 'cwd/missing', 'cwd/file', 'cwd/link'], [])):
                with self.subTest(folders=folders):
                    self.assertEqual(shared_folders([str(root / f) for f in folders], cwd),
                                     tuple(str(root / f) for f in expected))
            args = dict(cwd=cwd, branch=root / 'branch', temp=root / 'temp', port=1234, provider='claude')
            for folder in (cwd, cwd / 'docs'):
                self.assertIn(f'(subpath "{folder}")', generate_profile(**args, shared=[str(folder)]))
            for folder, reason in (('cwd/file', 'changed'), ('cwd/link', 'changed'), ('cwd/missing', 'changed'),
                                   ('cwd-other', 'outside')):
                with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, reason):
                    generate_profile(**args, shared=[str(root / folder)])

    @unittest.skipUnless(os.environ.get('SESSION_MESSAGING_PROFILE_TESTS') == '1' and os.path.isfile('/usr/bin/sandbox-exec'), 'requires sandbox-exec and SESSION_MESSAGING_PROFILE_TESTS=1')
    def test_claude_reads_only_shared_folders_and_runs_only_listed_programs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            cwd, branch, temp = (root / x for x in ('cwd', 'branch', 'temp'))
            for p in (cwd, branch, temp, cwd / 'docs', cwd / 'docs' / 'sub', cwd / 'swapped', cwd / 'docs-private'):
                p.mkdir()
            readable = [cwd / 'docs' / 'a.txt', cwd / 'docs' / 'sub' / 'b.txt']
            unreadable = [cwd / 'private.txt', cwd / 'docs-private' / 'a.txt', cwd / 'docs.bak',
                          root / '.claude.json', branch / 'export.jsonl']
            for p in readable + unreadable:
                p.write_text('content')
            profile = generate_profile(
                cwd=cwd, branch=branch, temp=temp, port=1234, provider='claude',
                read_files=['/bin/sh', '/bin/bash', '/bin/cat', '/bin/ls', '/private/var/select/sh'],
                read_dirs=['/usr/lib', '/System', '/dev'], shared=[f'{cwd}/docs', f'{cwd}/swapped'],
                exec_files=['/bin/sh', '/bin/bash', '/bin/cat'],
                deny_reads=[root / '.claude.json', branch / 'export.jsonl'])
            # A file takes a shared folder's place after the wake was set up.
            (cwd / 'swapped').rmdir()
            (cwd / 'swapped').write_text('content')
            (cwd / 'docs' / 'escape').symlink_to(cwd / 'private.txt')
            unreadable += [cwd / 'swapped', cwd / 'docs' / 'escape']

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
            protected_dirs = [cwd / name for name in ('.git', '.codex', '.agents', '.gemini')]
            records = branch / 'sessions'
            for p in (cwd, branch, temp, *protected_dirs, records):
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
            commands = [f'echo x > "{path}/x"' for path in (cwd, *protected_dirs)]
            commands.extend((f'echo x > "{root}/outside"', f'cat "{canary}"'))
            for command in commands:
                result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/bin/sh', '-c', command], capture_output=True)
                self.assertNotEqual(result.returncode, 0, (command, result.stderr))
