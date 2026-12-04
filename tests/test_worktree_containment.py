from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.orchestration import gate


class WorktreeContainment(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q')
        self.git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                 'commit', '--allow-empty', '-qm', 'initial')
        self.worktree = self.repo / '.claude' / 'worktrees' / 'w'
        self.worktree.parent.mkdir(parents=True)
        self.git(self.repo, 'worktree', 'add', '-qb', 'work', str(self.worktree))

    def git(self, cwd, *args):
        subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)

    def judge(self, tool, payload, cwd=None):
        return gate.judge('claude', tool, payload, str(cwd or self.worktree),
                          state_root=str(self.base / 'state'))

    def test_containment_and_escapes(self):
        w, r = str(self.worktree), str(self.repo)
        self.assertEqual(self.judge('Edit', {'file_path': str(self.worktree / 'file')}).repos, (w,))
        self.assertIn(r, self.judge('Edit', {'file_path': str(self.repo / 'file')}).repos)
        self.assertIn(r, self.judge('Edit', {'file_path': '../../../file'}).repos)
        (self.worktree / 'link').symlink_to(self.repo / 'file')
        self.assertIn(r, self.judge('Edit', {'file_path': 'link'}).repos)
        self.assertIn(r, self.judge('Bash', {'command': 'git commit -m x'}).repos)
        self.assertIn(r, self.judge('Bash', {'command': f'git -C{self.worktree} commit -m x'},
                                    cwd=self.base).repos)
        self.assertNotIn(r, self.judge('Bash', {'command': 'touch file'}).repos)
        self.assertIn(r, self.judge('Bash', {'command': 'git status > file'}).repos)

    def test_shell_writes_charge_shared_owner(self):
        w, r = str(self.worktree), str(self.repo)
        cases = [
            'bash -c "git commit -am x"', "sh -c 'git add f'",
            "zsh -c 'git push'", "bash -lc 'git commit -am x'",
            "sh -c 'git -C . reset --hard'", "bash -c 'git stash'",
            "eval 'git commit -m x'", '(git commit -m x)',
            'x=$(git commit -m y)', 'npm version patch', 'pre-commit install',
            "python3 -c \"import os; os.system('git commit -am x')\"",
            'cd && rm repo/file', 'cd; rm repo/file', '(cd && rm repo/file)',
            'cd && rm -rf repo/.git/hooks', 'cd - && rm file',
        ]
        for command in cases:
            with self.subTest(command=command):
                self.assertIn(r, self.judge('Bash', {'command': command}).repos)
        command = f'bash -c "git -C {w} commit -m x"'
        self.assertIn(r, self.judge('Bash', {'command': command}, cwd=self.base).repos)

    def test_contained_tools_and_file_utilities(self):
        w = str(self.worktree)
        for tool in ('Edit', 'Write', 'NotebookEdit'):
            payload = {'notebook_path': w + '/file', 'file_path': w + '/file'}
            with self.subTest(tool=tool):
                self.assertEqual(self.judge(tool, payload).repos, (w,))
        for command in ('touch f', 'echo x > f', 'cp a b', 'mkdir d', 'rm f', 'mv a b'):
            with self.subTest(command=command):
                self.assertEqual(self.judge('Bash', {'command': command}).repos, (w,))

    def test_outside_worktree_git_writes_charge_shared_owner(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for command, cwd in [('git commit -am x', outside),
                             ('git push origin HEAD', outside),
                             ('git branch -D work', outside),
                             (f'git -C {outside} commit -am x', self.base),
                             (f'git -C{outside} commit -am x', self.base)]:
            with self.subTest(command=command):
                self.assertIn(str(self.repo), self.judge('Bash', {'command': command}, cwd=cwd).repos)
        # Directly exercise attached -C resolution, independently of classify.
        commands = gate._shell_commands(f'git -C{outside} commit -am x')
        self.assertEqual(gate._git_working_directories(commands, str(self.base)), [str(outside)])

    def test_outside_worktree_opaque_writes(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        commands = ["bash -c 'git commit -am x'", "sh -c 'git add f'",
                    "bash -lc 'git commit -am x'", "eval 'git commit -m x'",
                    '(git commit -m x)', 'x=$(git commit -m y)',
                    'npm version patch', 'pre-commit install',
                    'python3 -c "import os; os.system(\'git commit -am x\')"',
                    'cd - && git commit']
        for command in commands:
            with self.subTest(command=command):
                self.assertIn(str(self.repo), self.judge('Bash', {'command': command}, cwd=outside).repos)
        command = f'bash -c "git -C {outside} commit -m x"'
        self.assertIn(str(self.repo), self.judge('Bash', {'command': command}, cwd=self.base).repos)

    def test_git_after_cd_charges_working_directory(self):
        other = self.base / 'other'
        other.mkdir()
        self.git(other, 'init', '-q')
        vendor = self.repo / 'vendor'
        vendor.mkdir()
        self.git(vendor, 'init', '-q')
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for suffix in ('git commit -m x', 'git reset --hard HEAD~1',
                       'git push origin HEAD', 'git stash', 'true; git commit -m x',
                       'git -C sub commit -m x'):
            with self.subTest(suffix=suffix):
                self.assertIn(str(other), self.judge('Bash', {'command': f'cd {other}; {suffix}'}, cwd=self.base).repos)
        for directory, cwd, expected in [(other, self.repo, (self.repo, other)),
                                          (vendor, self.repo, (self.repo, vendor)),
                                          (self.worktree, self.repo, (self.repo, self.worktree)),
                                          (outside, self.base, (self.repo, outside))]:
            with self.subTest(directory=directory):
                repos = self.judge('Bash', {'command': f'cd {directory}; git commit -m x'}, cwd=cwd).repos
                for repo in expected:
                    self.assertIn(str(repo), repos)

    def test_link_escapes_charge_owner(self):
        w, r = self.worktree, self.repo
        nested = w / 'x' / 'y' / 'z'
        nested.mkdir(parents=True)
        (w / 'dir').mkdir()
        (w / 'dir' / 'l').symlink_to(r / '.git' / 'hooks')
        (w / 'inside-link').symlink_to(w / 'dir')
        (w / 'hard').hardlink_to(r / '.git' / 'config')
        (w / '-hard').hardlink_to(r / '.git' / 'config')
        cases = [f'ln -s ../../.. {w}/lk && printf hi > {w}/lk/.git/hooks/post-checkout',
                 f'cp -l {r}/.git/config {w}/c', f'cp -Rl {r}/.git/config {w}/c',
                 f'cp -l {r}/.git/config {w}/c && printf x >> {w}/c',
                 f'printf x >> {w}/hard', f'chmod -R -L 700 {w}/dir',
                 f'touch {w}/inside-link/f', f'cp a {w}/dir',
                 'cp -s a b', 'cp --link a b', 'cp --symbolic-link a b',
                 'cp -L a b', 'cp -H a b', 'cp --dereference a b',
                 'cp -a a b', 'cp -R a b', 'cp -P a b', 'cp -d a b',
                 'chmod -R 700 dir', 'chmod -L 700 dir', 'chmod -H 700 dir',
                 'mkdir d && touch d/f', 'cp a d && touch d/f', 'mv a d && touch d/f']
        for command in cases:
            with self.subTest(command=command):
                self.assertIn(str(r), self.judge('Bash', {'command': command}, cwd=nested).repos)
        self.assertIn(str(r), self.judge('Bash', {'command': 'printf x > -hard'}).repos)

    def test_containment_requires_resolved_nonempty_in_tree_targets(self):
        w, r = str(self.worktree), str(self.repo)
        commands = [(['touch', 'f'], [])]
        self.assertFalse(gate._contained_shell(commands, [], w, w))
        self.assertFalse(gate._contained_shell(commands, [(str(self.base / 'f'), False)], w, w))
        with mock.patch.object(gate, '_shell_write_targets', return_value=None), \
             mock.patch.object(gate, '_command_paths', return_value=[str(self.worktree / 'f')]):
            self.assertIn(r, self.judge('Bash', {'command': 'touch f'}).repos)
        with mock.patch.object(gate, 'classify', return_value=('shell', [str(self.base / 'f')])), \
             mock.patch.object(gate, '_shell_write_targets', return_value=None):
            self.assertIn(r, self.judge('Bash', {'command': 'touch f'}).repos)

    def test_forged_admin_outside_worktrees_is_not_exempt(self):
        fake = self.repo / 'forged'
        fake.mkdir()
        admin = self.base / 'outside-admin'
        admin.mkdir()
        marker = fake / '.git'
        marker.write_text('gitdir: ' + str(admin))
        (admin / 'gitdir').write_text(str(marker))
        (admin / 'commondir').write_text(str(self.repo / '.git'))
        self.assertIn(str(self.repo), gate.enclosing_repos(str(fake / 'file')))

    def test_forged_and_independent_repositories(self):
        fake = self.repo / 'fake'
        fake.mkdir()
        marker = fake / '.git'
        admin = self.repo / '.git' / 'worktrees' / 'fake'
        marker.write_text('gitdir: ' + str(admin) + '\n')
        self.assertIn(str(self.repo), gate.enclosing_repos(str(fake / 'file')))
        admin.mkdir()
        (admin / 'gitdir').write_text(str(self.base / 'elsewhere'))
        (admin / 'commondir').write_text('../..')
        self.assertIn(str(self.repo), gate.enclosing_repos(str(fake / 'file')))
        (admin / 'gitdir').write_text(str(marker))
        (admin / 'commondir').write_text(str(self.base))
        self.assertIn(str(self.repo), gate.enclosing_repos(str(fake / 'file')))
        (admin / 'commondir').write_text('../..')
        marker.unlink()
        target = self.base / 'marker'
        target.write_text('gitdir: ' + str(admin))
        marker.symlink_to(target)
        self.assertIn(str(self.repo), gate.enclosing_repos(str(fake / 'file')))
        vendor = self.repo / 'vendor'
        vendor.mkdir()
        self.git(vendor, 'init', '-q')
        self.assertIn(str(self.repo), gate.enclosing_repos(str(vendor / 'file')))
        other = self.base / 'other'
        other.mkdir()
        self.git(other, 'init', '-q')
        self.git(other, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                 'commit', '--allow-empty', '-qm', 'initial')
        alien = self.repo / 'alien'
        self.git(other, 'worktree', 'add', '-qb', 'alien', str(alien))
        self.assertIn(str(self.repo), gate.enclosing_repos(str(alien / 'file')))
        self.git(self.repo, '-c', 'protocol.file.allow=always', 'submodule',
                 'add', '-q', str(other), 'submodule')
        self.assertIn(str(self.repo), gate.enclosing_repos(str(self.repo / 'submodule' / 'file')))

    def test_only_worktrees_own_parent_is_excluded(self):
        self.git(self.base, 'init', '-q')
        chain = gate.enclosing_repos(str(self.worktree / 'file'))
        self.assertEqual(chain, [str(self.worktree), str(self.base)])
