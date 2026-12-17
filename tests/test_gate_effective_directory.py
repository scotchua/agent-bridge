from pathlib import Path
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.orchestration import gate


@unittest.skipIf(os.name == 'nt', 'Bash command semantics require POSIX')
class EffectiveDirectory(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cwd = self.root / 'cwd'
        self.cwd.mkdir()
        self.plain = self.root / 'plain_repo'
        self.owner = self.root / 'owner repo'
        for repo in (self.plain, self.owner):
            repo.mkdir()
            self.git(repo, 'init', '-q')
            self.git(repo, 'config', 'user.name', 'Test')
            self.git(repo, 'config', 'user.email', 'test@example.test')
            (repo / 'tracked').write_text('initial\n')
            self.git(repo, 'add', 'tracked')
            self.git(repo, 'commit', '-qm', 'initial')
        self.inside = self.owner / 'inside'
        self.outside = self.root / 'outside worktree'
        self.git(self.owner, 'worktree', 'add', '-qb', 'inside', str(self.inside))
        self.git(self.owner, 'worktree', 'add', '-qb', 'outside', str(self.outside))

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def repos(self, command, cwd=None):
        return set(gate.judge('claude', 'Bash', {'command': command}, str(cwd or self.cwd),
                              state_root=str(self.root / 'state')).repos)

    def test_forms_and_spacing(self):
        for repo in (self.plain, self.owner, self.outside):
            x = shlex.quote(str(repo))
            forms = [f"cd {x}; bash -c 'git commit -qam x'", f"cd {x}; sh -c 'git commit -qam x'",
                     f'cd {x}; (git commit -qam x)', f'pushd {x}; git commit -qam x',
                     f"pushd {x}; bash -c 'git commit -qam x'"]
            forms += [f"cd {x}{sep}bash -c 'git commit -qam x'" for sep in
                      (';', ' ;', ' ; ', '&&', ' && ', ' || ', '\n')]
            for command in forms:
                with self.subTest(repo=repo, command=command):
                    repos = self.repos(command)
                    self.assertIn(str(repo), repos)
                    if repo == self.outside:
                        self.assertIn(str(self.owner), repos)

    def test_commands_really_move_refs(self):
        for repo in (self.plain, self.owner, self.outside):
            with self.subTest(repo=repo):
                before = self.git(repo, 'rev-parse', 'HEAD')
                (repo / 'tracked').write_text('changed\n')
                subprocess.run(['bash', '-c', f"cd {shlex.quote(str(repo))}; bash -c 'git commit -qam x'"],
                               cwd=self.cwd, check=True, capture_output=True)
                self.assertNotEqual(before, self.git(repo, 'rev-parse', 'HEAD'))

    def test_controls(self):
        x = shlex.quote(str(self.plain))
        self.assertNotIn(str(self.plain), self.repos(f'cd {x}; echo hi > {self.root}/out'))
        self.assertIn(str(self.plain), self.repos("cd /tmp; bash -c 'git commit -qam x'", self.plain))
        self.assertEqual(set(), self.repos('cd "$VAR"; bash -c \'git commit -qam x\''))
        self.assertIn(str(self.plain), self.repos(f"pushd {x}; popd; bash -c 'git commit -qam x'"))
        self.assertEqual(set(), self.repos("(git commit -qam x)"))

    def test_tracker_and_relative_targets(self):
        x = shlex.quote(str(self.plain))
        self.assertIn(str(self.plain), self.repos(f'cd {x}; echo hi > relative'))
        self.assertIn(str(self.plain), self.repos(f'cd -- {x}; bash -c \'git commit -qam x\''))
        commands = [(['pushd', str(self.plain)], []), (['popd'], []), (['git', 'commit'], [])]
        self.assertEqual(gate._git_working_directories(commands, str(self.cwd)), [str(self.cwd)])
        commands = [(['pushd', str(self.plain)], []), (['git', '-C', '.', 'commit'], [])]
        self.assertIn(str(self.plain), gate._git_working_directories(commands, str(self.cwd)))

    def test_reanchor_after_unresolved_change(self):
        for repo in (self.plain, self.outside):
            for initial in ('cd', 'cd -', 'cd "$V"'):
                for change in ('cd', 'pushd'):
                    command = f"{initial}; {change} {shlex.quote(str(repo))}; bash -c 'git commit -qam x'"
                    with self.subTest(repo=repo, initial=initial, change=change):
                        repos = self.repos(command)
                        self.assertIn(str(repo), repos)
                        if repo == self.outside:
                            self.assertIn(str(self.owner), repos)
            commands = [(['cd', '-'], []), (['cd', str(repo)], []), (['git', 'commit'], [])]
            self.assertIn(str(repo), gate._git_working_directories(commands, str(self.cwd)))

        self.assertEqual(set(), self.repos("cd -; cd relative_dir; bash -c 'git commit -qam x'"))
        commands = [(['cd', '-'], []), (['pushd', str(self.plain)], []),
                    (['popd'], []), (['git', 'commit'], [])]
        self.assertEqual(gate._effective_directories(commands, str(self.cwd))[-1], None)
        with mock.patch.dict(os.environ, {'HOME': str(self.root)}):
            commands = [(['cd'], []), (['cd', '~/plain_repo'], []), (['git', 'commit'], [])]
            self.assertIn(str(self.plain), gate._git_working_directories(commands, str(self.cwd)))

    def test_fallback_tokenizer_failure_is_safe(self):
        with mock.patch.object(gate.shlex, 'shlex', side_effect=ValueError('bad')):
            self.assertEqual(set(), gate._fallback_directories('(git commit -qam x)', str(self.cwd)))


if __name__ == '__main__':
    unittest.main()
