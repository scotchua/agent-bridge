from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.orchestration import gate

# POSIX resolves '..' after a symlinked directory physically; Windows path
# APIs remove '..' lexically first, so those layouts cannot escape there.
POSIX_DOTDOT = unittest.skipIf(os.name == 'nt', "Windows resolves '..' lexically")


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
        self.assertIn(r, self.judge('Bash', {'command': 'touch file'}).repos)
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

    def test_edit_and_shell_containment(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for worktree in (self.worktree, outside):
            (worktree / 'existing').write_text('plain')
            for tool in ('Edit', 'Write', 'NotebookEdit'):
                for name in ('new', 'existing'):
                    with self.subTest(worktree=worktree, tool=tool, name=name):
                        payload = {'notebook_path': str(worktree / name), 'file_path': str(worktree / name)}
                        self.assertEqual(self.judge(tool, payload, cwd=worktree).repos, (str(worktree),))
            for command in ('touch f', 'echo x > f', 'cp a b', 'mkdir d', 'rm f', 'mv a b', 'printf x >> f'):
                with self.subTest(worktree=worktree, command=command):
                    repos = self.judge('Bash', {'command': command}, cwd=worktree).repos
                    self.assertEqual(set(repos), {str(worktree), str(self.repo)})

    def test_edit_exceptions_charge_owner(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for worktree in (self.worktree, outside):
            os.link(self.repo / '.git' / 'config', worktree / 'hard')
            (worktree / 'nested' / '.git').mkdir(parents=True)
            (worktree / 'link').symlink_to(self.repo / 'file')
            (worktree / 'outside-link').symlink_to(self.base / 'external-file')
            for tool in ('Edit', 'Write', 'NotebookEdit'):
                for target in (worktree / 'hard', worktree / '.git',
                               worktree / 'nested' / '.git' / 'config', worktree / 'link',
                               worktree / 'outside-link'):
                    with self.subTest(worktree=worktree, tool=tool, target=target):
                        payload = {'notebook_path': str(target), 'file_path': str(target)}
                        self.assertIn(str(self.repo), self.judge(tool, payload, cwd=worktree).repos)

    def test_edit_lstat_error_charges_owner(self):
        target = str(self.worktree / 'f')
        original = os.lstat
        def failing(path, *args, **kwargs):
            if str(path) == target:
                raise PermissionError('unreadable')
            return original(path, *args, **kwargs)
        with mock.patch.object(gate.os, 'lstat', side_effect=failing):
            self.assertIn(str(self.repo), self.judge('Edit', {'file_path': target}).repos)

    @POSIX_DOTDOT
    def test_edit_symlink_parent_and_dotdot(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        (self.repo / 'deep' / 'dir').mkdir(parents=True)
        for worktree in (self.worktree, outside):
            (worktree / 'link').symlink_to(self.repo / 'deep' / 'dir', target_is_directory=True)
            (worktree / 'inside').mkdir()
            for target in (str(worktree / 'link') + '/../x', 'link/../x', 'inside/../x'):
                for tool in ('Edit', 'Write', 'NotebookEdit'):
                    with self.subTest(worktree=worktree, target=target, tool=tool):
                        payload = {'file_path': target, 'notebook_path': target}
                        self.assertIn(str(self.repo), self.judge(tool, payload, cwd=worktree).repos)
                patch = f'*** Begin Patch\n*** Update File: {target}\n@@\n-a\n+b\n*** End Patch'
                decision = gate.judge('codex', 'apply_patch', patch, str(worktree),
                                      state_root=str(self.base / 'state'))
                self.assertIn(str(self.repo), decision.repos)

    def test_entry_symlink_into_worktree_charges_lexical_repo(self):
        target = self.repo / 'sym'
        target.symlink_to(self.worktree / 'f')
        for tool in ('Write', 'Edit'):
            with self.subTest(tool=tool):
                self.assertEqual(set(self.judge(tool, {'file_path': str(target)}).repos),
                                 {str(self.repo), str(self.worktree)})
        for operation in (f'*** Delete File: {target}',
                          f'*** Update File: {target}\n*** Move to: {self.worktree}/moved'):
            patch = f'*** Begin Patch\n{operation}\n*** End Patch'
            decision = gate.judge('codex', 'apply_patch', patch, str(self.worktree),
                                  state_root=str(self.base / 'state'))
            self.assertEqual(set(decision.repos), {str(self.repo), str(self.worktree)})
        external_link = self.base / 'sym'
        external_link.symlink_to(self.worktree / 'f')
        self.assertEqual(set(self.judge('Edit', {'file_path': str(external_link)}).repos),
                         {str(self.repo), str(self.worktree)})

    @POSIX_DOTDOT
    def test_dotdot_resolves_target_repository_before_routing(self):
        other = self.base / 'other'
        (other / 'deep' / 'dir').mkdir(parents=True)
        self.git(other, 'init', '-q')
        (self.worktree / 'link').symlink_to(other / 'deep' / 'dir', target_is_directory=True)
        decision = self.judge('Edit', {'file_path': 'link/../x'})
        self.assertIn(str(other), decision.repos)
        self.assertIn(str(self.repo), decision.repos)

    def test_multiedit_and_patch_inside_worktree(self):
        self.assertEqual(self.judge('MultiEdit', {'file_path': str(self.worktree / 'f')}).repos,
                         (str(self.worktree),))
        for operation in ('Add', 'Update'):
            patch = f'*** Begin Patch\n*** {operation} File: f\n+content\n*** End Patch'
            decision = gate.judge('codex', 'apply_patch', patch, str(self.worktree),
                                  state_root=str(self.base / 'state'))
            self.assertEqual(decision.repos, (str(self.worktree),))

    def test_dev_null_shell_commands_do_not_charge_worktree(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for worktree in (self.worktree, outside):
            for command in ('ls 2>/dev/null',
                            'grep -r foo . >/dev/null 2>&1', 'cat f.txt > /dev/null',
                            'echo x > /dev/null'):
                with self.subTest(worktree=worktree, command=command):
                    decision = self.judge('Bash', {'command': command}, cwd=worktree)
                    self.assertEqual((decision.code, decision.repos), ('outside_repository', ()))
            for command in ('echo x > f', "bash -c 'git commit -am x'"):
                with self.subTest(worktree=worktree, command=command):
                    self.assertEqual(set(self.judge('Bash', {'command': command}, cwd=worktree).repos),
                                     {str(worktree), str(self.repo)})

    def test_shell_cwd_charges_only_linked_worktrees(self):
        other = self.base / 'other'
        other.mkdir()
        self.git(other, 'init', '-q')
        loose = self.base / 'loose'
        decision = self.judge('Bash', {'command': f'echo x > {loose}'}, cwd=self.repo)
        self.assertEqual(decision.code, 'outside_repository')
        self.assertEqual(self.judge('Bash', {'command': f'git -C {other} push'},
                                    cwd=self.repo).repos, (str(other),))
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for worktree in (self.worktree, outside):
            with self.subTest(worktree=worktree):
                repos = self.judge('Bash', {'command': f'echo x > {loose}'}, cwd=worktree).repos
                self.assertEqual(set(repos), {str(worktree), str(self.repo)})

    def test_case_insensitive_git_components_and_symlinks(self):
        outside = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'outside', str(outside))
        for worktree in (self.worktree, outside):
            (worktree / 'sub').mkdir()
            (worktree / 'plain').mkdir()
            (worktree / 'sub' / '.git').symlink_to(worktree / 'plain', target_is_directory=True)
            (worktree / 'alias').symlink_to(worktree / '.git')
            for tool in ('Edit', 'Write', 'NotebookEdit'):
                for target in (worktree / '.GIT', worktree / 'sub' / '.Git' / 'config',
                               worktree / 'sub' / '.git' / 'f', worktree / 'alias'):
                    with self.subTest(worktree=worktree, tool=tool, target=target):
                        payload = {'file_path': str(target), 'notebook_path': str(target)}
                        self.assertIn(str(self.repo), self.judge(tool, payload, cwd=worktree).repos)

    def test_new_shell_escapes_charge_owner(self):
        w, r = self.worktree, self.repo
        outside = self.base / 'outside-wt'
        self.git(r, 'worktree', 'add', '-qb', 'outside', str(outside))
        (w / 'dir').mkdir()
        (w / 'dir' / 'hooks').symlink_to(os.path.relpath(r / '.git' / 'hooks', w / 'dir'))
        self.git(w, 'add', 'dir/hooks')
        self.git(w, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
                 'commit', '-qm', 'relative symlink')
        (w / '-l').touch()
        cases = [(f'cat big > sink && printf x > lk/hooks/post-checkout & mv dir lk', w),
                 (f'cp * {r}/.git/config c', w),
                 ('printf x > ~-/.git/hooks/post-merge', w),
                 (f'printf "gitdir: {r}/.git" > .git', outside)]
        for command, cwd in cases:
            with self.subTest(command=command):
                self.assertIn(str(r), self.judge('Bash', {'command': command}, cwd=cwd).repos)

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
        for directory, cwd, expected in [(other, self.repo, (other,)),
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

    def test_git_directory_above_worktree_charges_owner(self):
        for name in ('refs/heads/evil', 'wt4'):
            worktree = self.repo / '.git' / name
            self.git(self.repo, 'worktree', 'add', '-qb', 'branch-' + name.replace('/', '-'), str(worktree))
            target = str(worktree / 'inj')
            for cwd in (worktree, self.worktree):
                for tool in ('Edit', 'Write', 'NotebookEdit'):
                    with self.subTest(name=name, cwd=cwd, tool=tool):
                        self.assertIn(str(self.repo), self.judge(tool, {'file_path': target, 'notebook_path': target}, cwd).repos)
                patch = f'*** Begin Patch\n*** Add File: {target}\n+x\n*** End Patch'
                decision = gate.judge('codex', 'apply_patch', patch, str(cwd), state_root=str(self.base / 'state'))
                self.assertIn(str(self.repo), decision.repos)

    @POSIX_DOTDOT
    def test_lexical_and_physical_dotdot_destinations(self):
        x, y = self.base / 'x', self.base / 'y'
        x.mkdir()
        (y / 'sub').mkdir(parents=True)
        self.git(x, 'init', '-q')
        self.git(y, 'init', '-q')
        (x / 'dl').symlink_to(y / 'sub', target_is_directory=True)
        (self.repo / 'sub').mkdir()
        (self.worktree / 'dirlink').symlink_to(self.repo / 'sub', target_is_directory=True)
        for cwd, target, expected in ((x, 'dl/../f.txt', {str(x), str(y)}),
                                      (self.worktree, 'dirlink/../f.txt', {str(self.worktree), str(self.repo)})):
            for tool in ('Edit', 'Write', 'NotebookEdit'):
                with self.subTest(cwd=cwd, tool=tool):
                    self.assertTrue(expected <= set(self.judge(tool, {'file_path': target, 'notebook_path': target}, cwd).repos))
            patch = f'*** Begin Patch\n*** Add File: {target}\n+x\n*** End Patch'
            decision = gate.judge('codex', 'apply_patch', patch, str(cwd), state_root=str(self.base / 'state'))
            self.assertTrue(expected <= set(decision.repos))

    def test_other_device_sinks_and_opaque_commands(self):
        sinks = ['/dev/stderr', '/dev/stdout', '/dev/tty', '/dev/fd/2', '/dev//null']
        if os.name != 'nt':
            sinks.append('//dev/null')
        for sink in sinks:
            with self.subTest(sink=sink):
                self.assertEqual(self.judge('Bash', {'command': f'echo hi > {sink}'}).repos, ())
        if os.name == 'nt':
            # A leading '//' is a UNC share on Windows, a real write target.
            for unc in ('//dev/null', '//dev/fd/2', '//dev/stderr'):
                with self.subTest(unc=unc):
                    self.assertEqual(set(self.judge('Bash', {'command': f'echo hi > {unc}'}).repos),
                                     {str(self.worktree), str(self.repo)})
        for command in ('git branch newb > /dev/null', 'sh -c "git branch q" > /dev/null',
                        'bash ./s.sh > /dev/null', 'touch /dev/null'):
            with self.subTest(command=command):
                self.assertEqual(set(self.judge('Bash', {'command': command}).repos),
                                 {str(self.worktree), str(self.repo)})

    def test_explicit_git_dir_and_work_tree(self):
        x = self.base / 'x'
        x.mkdir()
        self.git(x, 'init', '-q')
        for options in (f'--git-dir={x}/.git --work-tree={x}',
                        f'--git-dir {x}/.git --work-tree {x}',
                        f'--git-dir={x}/.git --work-tree {x}'):
            with self.subTest(options=options):
                commands = gate._shell_commands(f'git {options} commit -m x')
                self.assertEqual(gate._git_working_directories(commands, str(self.repo)), [str(x)])
        self.assertEqual(self.judge('Bash', {'command': f'git --git-dir={x}/.git --work-tree={x} commit -m x'}, self.repo).repos, (str(x),))
        self.assertEqual(set(self.judge('Bash', {'command': f'git --work-tree={x} commit -m x'}, self.repo).repos),
                         {str(x), str(self.repo)})

    def test_ambiguous_edit_path_charges_cwd_owner_and_expansion(self):
        other = self.base / 'other'
        other.mkdir()
        self.git(other, 'init', '-q')
        for raw in (f' {other}/f ', f'~/{other.name}/f'):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {'HOME': str(self.base), 'USERPROFILE': str(self.base)}):
                repos = self.judge('Edit', {'file_path': raw}).repos
                self.assertTrue({str(self.repo), str(other)} <= set(repos))

    def test_ecmascript_trim_and_expanded_owner_rules(self):
        other = self.base / 'other'
        other.mkdir()
        self.git(other, 'init', '-q')
        (self.worktree / 'hard').hardlink_to(self.repo / '.git' / 'config')
        (self.worktree / 'escape').symlink_to(self.base / 'outside')
        with mock.patch.dict(os.environ, {'HOME': str(self.base), 'USERPROFILE': str(self.base)}):
            for tool in ('Write', 'Edit', 'NotebookEdit'):
                for space in ('\ufeff', '\u00a0'):
                    raw = space + str(other / 'f') + space
                    with self.subTest(tool=tool, raw=raw):
                        payload = {'file_path': raw, 'notebook_path': raw}
                        self.assertTrue({str(self.repo), str(other)} <= set(self.judge(tool, payload).repos))
                for name in ('hard', '.git/x', 'escape'):
                    target = self.worktree / name
                    for raw in ('~/' + str(target.relative_to(self.base)), ' ' + str(target)):
                        with self.subTest(tool=tool, raw=raw):
                            payload = {'file_path': raw, 'notebook_path': raw}
                            self.assertIn(str(self.repo), self.judge(tool, payload).repos)

    def test_readers_and_untrusted_device_targets(self):
        readers = ('test -f x', '[ -d y ]', 'pwd', 'type git', 'which git',
                   'sha256sum f', 'shasum f', 'md5 f', 'md5sum f', 'cksum f',
                   'stat f', 'file f', 'date', 'basename f', 'dirname f',
                   'realpath f', 'readlink f', 'cd sub', 'git status', 'git log',
                   'git show', 'git rev-parse', 'git ls-files', '')
        for reader in readers:
            for redirect in (' > /dev/null', ' 2>/dev/null'):
                with self.subTest(reader=reader, redirect=redirect):
                    self.assertEqual(self.judge('Bash', {'command': reader + redirect}).repos, ())
        for command in ('git log --output=f > /dev/null', 'git -C X status > /dev/null',
                        'sort -o f x > /dev/null', 'echo hi > /dev/disk9',
                        '> /dev/fd9', 'cat 0<f 1</dev/null > /dev/fd/0',
                        'cat < f > /dev/stdout', 'cat <> f > /dev/stderr'):
            with self.subTest(command=command):
                self.assertEqual(set(self.judge('Bash', {'command': command}).repos),
                                 {str(self.worktree), str(self.repo)})
        for sink in ('/dev/null', '/dev/tty'):
            self.assertEqual(self.judge('Bash', {'command': f'cat < f > {sink}'}).repos, ())

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'requires FIFO support')
    def test_nonregular_ancestor_git_does_not_hang(self):
        ancestor = self.worktree / 'ancestor'
        ancestor.mkdir()
        marker = ancestor / '.git'
        script = ("import sys; sys.path.insert(0, sys.argv[1]); "
                  "from agent_bridge.orchestration import gate; "
                  "gate.judge('claude', 'Edit', {'file_path': 'f'}, sys.argv[2], "
                  "state_root=sys.argv[3])")
        for kind in ('fifo', 'symlink'):
            with self.subTest(kind=kind):
                if kind == 'fifo':
                    os.mkfifo(marker)
                else:
                    marker.symlink_to('/dev/zero')
                try:
                    subprocess.run([sys.executable, '-c', script, str(ROOT / 'src'),
                                    str(ancestor), str(self.base / 'state')],
                                   check=True, capture_output=True, timeout=5)
                finally:
                    marker.unlink()

    def test_resolved_entry_and_parent_repositories(self):
        other, y, x = (self.base / name for name in ('other', 'y', 'x'))
        (other / 'deep' / 'dir').mkdir(parents=True)
        y.mkdir()
        x.mkdir()
        for repo in (other, y, x):
            self.git(repo, 'init', '-q')
        (self.worktree / 'link').symlink_to(other / 'deep' / 'dir', target_is_directory=True)
        (other / 'deep' / 'flink2').symlink_to(y / 'f')
        if os.name != 'nt':  # Windows resolves '..' lexically
            self.assertIn(str(y), self.judge('Edit', {'file_path': 'link/../flink2'}).repos)
        (x / 'sym').symlink_to(self.worktree / 'f')
        self.assertIn(str(x), self.judge('Edit', {'file_path': str(x / 'sym')}).repos)

    def test_only_worktrees_own_parent_is_excluded(self):
        self.git(self.base, 'init', '-q')
        chain = gate.enclosing_repos(str(self.worktree / 'file'))
        self.assertEqual(chain, [str(self.worktree), str(self.base)])
