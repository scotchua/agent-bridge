from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tests'))
from agent_bridge.orchestration import gate
from platform_support import require_symlinks
import building_host

setUpModule = building_host.available


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith('GIT_')}
    env.update({
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_SYSTEM': os.devnull,
        'GIT_AUTHOR_NAME': 'Test',
        'GIT_AUTHOR_EMAIL': 'test@example.test',
        'GIT_COMMITTER_NAME': 'Test',
        'GIT_COMMITTER_EMAIL': 'test@example.test',
    })
    return env


def _q(path: Path | str) -> str:
    if os.name == 'nt':
        return f'"{Path(path).as_posix()}"'
    return shlex.quote(str(path))


class GateChargeOwners(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.plain = self.base / 'plain'
        self.plain.mkdir()
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q')
        (self.repo / 'tracked.txt').write_text('initial\n', encoding='utf-8')
        self.git(self.repo, 'add', 'tracked.txt')
        self.git(self.repo, 'commit', '-qm', 'initial')
        self.worktree = self.base / 'outside-wt'
        self.git(self.repo, 'worktree', 'add', '-qb', 'work', str(self.worktree))

    def git(self, cwd: Path, *args: str) -> str:
        result = subprocess.run(
            ['git', *args], cwd=cwd, env=_git_env(),
            check=True, capture_output=True, text=True,
        )
        return result.stdout.strip()

    def judge(self, tool: str, payload: dict, cwd: Path | None = None,
              state_root: Path | None = None) -> gate.Decision:
        return gate.judge(
            'claude', tool, payload, str(cwd or self.worktree),
            state_root=str(state_root or (self.base / 'state')),
        )

    def _make_separate_git_dir_repo(self, name: str) -> tuple[Path, Path, Path]:
        repo = self.base / f'{name}-repo'
        gd = self.base / f'{name}-gd'
        wt = self.base / f'{name}-wt'
        repo.mkdir()
        self.git(repo, 'init', '-q', '--separate-git-dir', str(gd))
        (repo / 'f.txt').write_text('hello\n', encoding='utf-8')
        self.git(repo, 'add', 'f.txt')
        self.git(repo, 'commit', '-qm', 'initial')
        self.git(repo, 'worktree', 'add', '-qb', 'sep-work', str(wt))
        return repo, gd, wt

    def test_separate_git_dir_charges_owner_from_receipt(self):
        repo, gd, wt = self._make_separate_git_dir_repo('sep-rcpt')
        state = self.base / 'state-rcpt'
        stage = {
            'item_id': 'item-1', 'stage': 'implementation', 'state': 'owned',
            'owner_id': 'claude-1', 'owner_route': 'claude', 'revision': 1,
        }
        gate.record_decision(
            str(state), caller='claude', stage_record=stage,
            repo=str(repo), reason='seeded receipt', ttl_seconds=3600,
        )
        decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=state)
        self.assertEqual(decision.code, 'no_routing_receipt')
        self.assertIn(str(repo), decision.repos)
        self.assertIn(str(wt), decision.repos)

        direct = self.judge(
            'Bash', {'command': f'git --git-dir {_q(gd)} commit -m x'},
            cwd=self.plain, state_root=state,
        )
        self.assertIn(str(repo), direct.repos)

    def test_separate_git_dir_charges_owner_from_policy(self):
        repo, gd, wt = self._make_separate_git_dir_repo('sep-pol')
        state = self.base / 'state-pol'
        routing = state / 'routing'
        routing.mkdir(parents=True)
        policy = {
            'version': 1,
            'repos': {
                str(repo): {
                    'classification': 'internal_nonclient',
                    'allowed_routes': ['claude', 'codex'],
                },
            },
        }
        (routing / 'routing-policy.json').write_text(json.dumps(policy), encoding='utf-8')
        decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=state)
        self.assertEqual(decision.code, 'no_routing_receipt')
        self.assertIn(str(repo), decision.repos)
        self.assertIn(str(wt), decision.repos)

        direct = self.judge(
            'Bash', {'command': f'git --git-dir {_q(gd)} commit -m x'},
            cwd=self.plain, state_root=state,
        )
        self.assertIn(str(repo), direct.repos)

        empty_state = self.base / 'state-empty'
        unknown = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=empty_state)
        self.assertEqual(unknown.repos, (str(wt),))

    def test_separate_git_dir_unreadable_policy_or_state_denies(self):
        _repo, _gd, wt = self._make_separate_git_dir_repo('sep-bad')
        bad_policy_state = self.base / 'state-bad-policy'
        (bad_policy_state / 'routing').mkdir(parents=True)
        (bad_policy_state / 'routing' / 'routing-policy.json').write_text('{broken', encoding='utf-8')
        decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=bad_policy_state)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.code, 'gate_state_unavailable')

        bad_receipt_state = self.base / 'state-bad-receipt'
        (bad_receipt_state / 'routing').mkdir(parents=True)
        (bad_receipt_state / 'routing' / 'corrupt.json').write_text('{broken', encoding='utf-8')
        decision2 = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=bad_receipt_state)
        self.assertFalse(decision2.allowed)
        self.assertEqual(decision2.code, 'gate_state_unavailable')

        file_state = self.base / 'state-is-file'
        file_state.write_text('not a dir', encoding='utf-8')
        decision3 = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=file_state)
        self.assertFalse(decision3.allowed)
        self.assertEqual(decision3.code, 'gate_state_unavailable')

    def test_submodule_worktree_charges_worktree_superproject_and_submodule(self):
        upstream = self.base / 'upstream'
        upstream.mkdir()
        self.git(upstream, 'init', '-q')
        (upstream / 'm.txt').write_text('sub\n', encoding='utf-8')
        self.git(upstream, 'add', 'm.txt')
        self.git(upstream, 'commit', '-qm', 'sub initial')

        super_repo = self.base / 'super'
        super_repo.mkdir()
        self.git(super_repo, 'init', '-q')
        (super_repo / 'root.txt').write_text('root\n', encoding='utf-8')
        self.git(super_repo, 'add', 'root.txt')
        self.git(super_repo, 'commit', '-qm', 'super initial')
        self.git(super_repo, '-c', 'protocol.file.allow=always',
                 'submodule', 'add', '-q', str(upstream), 'm')
        self.git(super_repo, 'commit', '-qm', 'add submodule')

        sub = super_repo / 'm'
        sub_wt = self.base / 'sub-wt'
        self.git(sub, 'worktree', 'add', '-qb', 'sub-work', str(sub_wt))

        decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=sub_wt)
        self.assertEqual(decision.code, 'no_routing_receipt')
        self.assertTrue({str(sub_wt), str(super_repo), str(sub)} <= set(decision.repos))

        mod_git = super_repo / '.git' / 'modules' / 'm'
        direct = self.judge('Bash', {'command': f'git --git-dir {_q(mod_git)} commit -m x'}, cwd=self.plain)
        self.assertTrue({str(super_repo), str(sub)} <= set(direct.repos))

    def test_moved_worktree_without_repair_charges_owner(self):
        moved = self.base / 'moved-wt'
        os.rename(self.worktree, moved)
        decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=moved)
        self.assertEqual(decision.code, 'no_routing_receipt')
        self.assertIn(str(self.repo), decision.repos)
        self.assertIn(str(moved), decision.repos)

    def test_case_variant_worktree_charges_owner(self):
        probe = self.base / 'case-probe'
        probe.mkdir()
        variant_probe = self.base / 'CASE-PROBE'
        if not (variant_probe.exists() and os.path.samefile(probe, variant_probe)):
            self.skipTest('filesystem is case-sensitive')

        variant_wt = self.base / 'OUTSIDE-WT'
        as_cwd = self.judge('Bash', {'command': 'git commit -m x'}, cwd=variant_wt)
        self.assertEqual(as_cwd.code, 'no_routing_receipt')
        self.assertIn(str(self.repo), as_cwd.repos)

        via_dash_c = self.judge(
            'Bash', {'command': f'git -C {_q(variant_wt)} commit -m x'},
            cwd=self.plain,
        )
        self.assertEqual(via_dash_c.code, 'no_routing_receipt')
        self.assertIn(str(self.repo), via_dash_c.repos)

    def test_git_global_options_with_separate_values_and_timing(self):
        r_git = _q(self.repo / '.git')
        r_dir = _q(self.repo)
        write_commands = [
            f'git --git-dir {r_git} commit -m x',
            f'git --work-tree {r_dir} commit -m x',
            f'git --git-dir {r_git} --work-tree {r_dir} commit -m x',
            f'git --namespace n -C {r_dir} commit -m x',
        ]
        for command in write_commands:
            with self.subTest(command=command):
                kind, _ = gate.classify('claude', 'Bash', {'command': command}, str(self.plain))
                self.assertEqual(kind, 'shell')
                decision = self.judge('Bash', {'command': command}, cwd=self.plain)
                self.assertEqual(decision.code, 'no_routing_receipt')
                self.assertIn(str(self.repo), decision.repos)

        for subcmd in ('status', 'log', 'diff', 'worktree list'):
            command = f'git --git-dir {r_git} {subcmd}'
            with self.subTest(read_command=command):
                decision = self.judge('Bash', {'command': command}, cwd=self.plain)
                self.assertTrue(decision.allowed)
                self.assertEqual(decision.code, 'shell_read_only_heuristic')

        wt_add = f'git --git-dir {r_git} worktree add {_q(self.plain / "P")}'
        kind, _ = gate.classify('claude', 'Bash', {'command': wt_add}, str(self.plain))
        self.assertEqual(kind, 'shell')
        wt_decision = self.judge('Bash', {'command': wt_add}, cwd=self.plain)
        self.assertEqual(wt_decision.code, 'no_routing_receipt')
        self.assertIn(str(self.repo), wt_decision.repos)

        adversarial = 'git ' + '--git-dir ' * 5000
        started = time.process_time()
        kind, _ = gate.classify('claude', 'Bash', {'command': adversarial}, str(self.plain))
        elapsed = time.process_time() - started
        self.assertLess(elapsed, 2.0)
        self.assertEqual(kind, 'shell_read')

    @unittest.expectedFailure
    def test_hardlink_to_unrelated_repo_cannot_be_derived_from_inode(self):
        # X cannot be derived from an inode (st_nlink > 1 reveals another link exists
        # without identifying its directory); the operator accepted this as a documented limit.
        unrelated = self.base / 'unrelated-x'
        unrelated.mkdir()
        self.git(unrelated, 'init', '-q')
        target = unrelated / 'secret.txt'
        target.write_text('secret\n', encoding='utf-8')
        hardlink = self.worktree / 'hardlink.txt'
        os.link(target, hardlink)
        decision = self.judge('Edit', {'file_path': str(hardlink)}, cwd=self.worktree)
        self.assertIn(str(unrelated), decision.repos)

    def test_symlinked_dot_git_charges_target_repo(self):
        require_symlinks(self)
        linked = self.base / 'linked'
        linked.mkdir()
        (linked / '.git').symlink_to(self.repo / '.git', target_is_directory=True)
        for command in ('git commit -m x', 'touch f'):
            with self.subTest(command=command):
                decision = self.judge('Bash', {'command': command}, cwd=linked)
                self.assertEqual(decision.code, 'no_routing_receipt')
                self.assertIn(str(self.repo), decision.repos)

    def test_regressions_plain_edit_bare_worktree_and_forged_marker(self):
        nested = self.repo / '.claude' / 'worktrees' / 'nested'
        nested.parent.mkdir(parents=True)
        self.git(self.repo, 'worktree', 'add', '-qb', 'nested-branch', str(nested))
        for wt in (self.worktree, nested):
            with self.subTest(worktree=wt):
                decision = self.judge('Edit', {'file_path': str(wt / 'plain.txt')}, cwd=wt)
                self.assertEqual(decision.repos, (str(wt),))

        bare = self.base / 'bare.git'
        self.git(self.base, 'clone', '--bare', '-q', str(self.repo), str(bare))
        bare_wt = self.base / 'bare-wt'
        self.git(bare, 'worktree', 'add', '-qb', 'bare-branch', str(bare_wt))
        bare_decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=bare_wt)
        self.assertEqual(bare_decision.repos, (str(bare_wt),))

        forged = self.repo / 'forged'
        forged.mkdir()
        (forged / '.git').write_text(
            f'gitdir: {self.repo / ".git" / "worktrees" / self.worktree.name}\n',
            encoding='utf-8',
        )
        self.assertIn(str(self.repo), gate.enclosing_repos(str(forged / 'file.txt')))
        forged_decision = self.judge('Edit', {'file_path': str(forged / 'file.txt')}, cwd=forged)
        self.assertIn(str(self.repo), forged_decision.repos)

    def test_unverified_owner_cannot_supply_landing_exemption(self):
        owner = self.base / 'a-owner'
        owner.mkdir()
        self.git(owner, 'init', '-q')
        (owner / 'tracked.txt').write_text('initial\n', encoding='utf-8')
        self.git(owner, 'add', 'tracked.txt')
        self.git(owner, 'commit', '-qm', 'initial')
        wt_ok = self.base / 'm-wt-ok'
        self.git(owner, 'worktree', 'add', '-qb', 'landing-branch', str(wt_ok))

        # Produce a real unified diff against owner's tracked file.
        (owner / 'tracked.txt').write_text('updated\n', encoding='utf-8')
        patch_text = self.git(owner, 'diff') + '\n'
        (owner / 'tracked.txt').write_text('initial\n', encoding='utf-8')

        state = self.base / 'state-landing'
        stage = {
            'item_id': 'item-land', 'stage': 'implementation', 'state': 'owned',
            'owner_id': 'codex-1', 'owner_route': 'codex', 'revision': 1,
        }
        gate.record_decision(
            str(state), caller='claude', stage_record=stage,
            repo=str(owner), reason='routed to codex', ttl_seconds=3600,
        )

        job_id = 'job-0001'
        job_dir = state / 'execution-queue' / job_id
        patch_path = job_dir / 'harness' / 'run1' / 'changes.patch'
        patch_path.parent.mkdir(parents=True)
        patch_bytes = patch_text.encode('utf-8')
        patch_path.write_bytes(patch_bytes)
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()

        stdout_obj = {
            'ok': True, 'status': 'complete',
            'patch': str(patch_path), 'patch_sha256': patch_sha,
            'verification': [{'returncode': 0}],
        }
        stdout_bytes = (json.dumps(stdout_obj) + '\n').encode('utf-8')
        (job_dir / 'harness.stdout').write_bytes(stdout_bytes)
        stdout_sha = hashlib.sha256(stdout_bytes).hexdigest()

        (job_dir / 'request.json').write_text(json.dumps({
            'job_id': job_id, 'caller': 'claude', 'provider': 'codex',
            'item_id': 'item-land', 'stage': 'implementation',
            'repo': str(owner), 'submitted_at': 1000,
        }), encoding='utf-8')
        (job_dir / 'receipt.json').write_text(json.dumps({
            'job_id': job_id, 'state': 'complete',
            'finished_at': 1010, 'submitted_at': 1000,
            'harness': {
                'harness_ok': True, 'returncode': 0,
                'verification': [{'returncode': 0}],
                'stdout_sha256': stdout_sha,
            },
        }), encoding='utf-8')

        # Positive control: a verified linked worktree uses the owner's landing exemption.
        ok_cmd = f'git -C {_q(wt_ok)} apply {_q(patch_path)}'
        ok_decision = self.judge('Bash', {'command': ok_cmd}, cwd=self.plain, state_root=state)
        self.assertTrue(ok_decision.allowed)
        self.assertEqual(ok_decision.code, 'execution_job_landing')

        # Once moved without repair, owner is found only by the unverified lookup
        # and must never grant the worktree a landing exemption.
        z_moved = self.base / 'z-wt-moved'
        os.rename(wt_ok, z_moved)
        moved_cmd = f'git -C {_q(z_moved)} apply {_q(patch_path)}'
        moved_decision = self.judge('Bash', {'command': moved_cmd}, cwd=self.plain, state_root=state)
        self.assertFalse(moved_decision.allowed)
        self.assertNotEqual(moved_decision.code, 'execution_job_landing')
        self.assertIn(str(owner), moved_decision.repos)
        self.assertIn(str(z_moved), moved_decision.repos)

        # Even if landing.permits were to accept the command for owner, judge_held's
        # strict owners mapping must still refuse to supply z_moved's missing receipt.
        with mock.patch('agent_bridge.orchestration.landing.permits', return_value=True):
            strict_decision = self.judge('Bash', {'command': moved_cmd}, cwd=self.plain, state_root=state)
        self.assertFalse(strict_decision.allowed)
        self.assertEqual(strict_decision.code, 'no_routing_receipt')
        self.assertIn(str(owner), strict_decision.repos)
        self.assertIn(str(z_moved), strict_decision.repos)

    def test_unrelated_enclosing_repo_does_not_hide_separate_git_dir_owner(self):
        enclosing = self.base / 'enclosing-p'
        enclosing.mkdir()
        self.git(enclosing, 'init', '-q')
        (enclosing / 'p.txt').write_text('p\n', encoding='utf-8')
        self.git(enclosing, 'add', 'p.txt')
        self.git(enclosing, 'commit', '-qm', 'p initial')

        for mode in ('policy', 'receipt'):
            with self.subTest(mode=mode):
                repo = self.base / f'enclosed-{mode}-repo'
                gd = enclosing / 'gitdirs' / mode
                gd.parent.mkdir(parents=True, exist_ok=True)
                wt = self.base / f'enclosed-{mode}-wt'
                repo.mkdir()
                self.git(repo, 'init', '-q', '--separate-git-dir', str(gd))
                (repo / 'r.txt').write_text('r\n', encoding='utf-8')
                self.git(repo, 'add', 'r.txt')
                self.git(repo, 'commit', '-qm', 'r initial')
                self.git(repo, 'worktree', 'add', '-qb', f'work-{mode}', str(wt))

                state = self.base / f'state-enclosed-{mode}'
                if mode == 'policy':
                    routing = state / 'routing'
                    routing.mkdir(parents=True)
                    policy = {
                        'version': 1,
                        'repos': {
                            str(repo): {
                                'classification': 'internal_nonclient',
                                'allowed_routes': ['claude', 'codex'],
                            },
                        },
                    }
                    (routing / 'routing-policy.json').write_text(json.dumps(policy), encoding='utf-8')
                else:
                    stage = {
                        'item_id': f'item-{mode}', 'stage': 'implementation', 'state': 'owned',
                        'owner_id': 'claude-1', 'owner_route': 'claude', 'revision': 1,
                    }
                    gate.record_decision(
                        str(state), caller='claude', stage_record=stage,
                        repo=str(repo), reason='seeded receipt', ttl_seconds=3600,
                    )

                wt_decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt, state_root=state)
                self.assertTrue({str(wt), str(enclosing), str(repo)} <= set(wt_decision.repos))

                gd_decision = self.judge(
                    'Bash', {'command': f'git --git-dir {_q(gd)} commit -m x'},
                    cwd=self.plain, state_root=state,
                )
                self.assertTrue({str(enclosing), str(repo)} <= set(gd_decision.repos))

    def test_submodule_checkout_write_skips_known_repos_lookup(self):
        upstream = self.base / 'upstream-no-lookup'
        upstream.mkdir()
        self.git(upstream, 'init', '-q')
        (upstream / 'm.txt').write_text('sub\n', encoding='utf-8')
        self.git(upstream, 'add', 'm.txt')
        self.git(upstream, 'commit', '-qm', 'sub initial')

        super_repo = self.base / 'super-no-lookup'
        super_repo.mkdir()
        self.git(super_repo, 'init', '-q')
        (super_repo / 'root.txt').write_text('root\n', encoding='utf-8')
        self.git(super_repo, 'add', 'root.txt')
        self.git(super_repo, 'commit', '-qm', 'super initial')
        self.git(super_repo, '-c', 'protocol.file.allow=always',
                 'submodule', 'add', '-q', str(upstream), 'm')
        self.git(super_repo, 'commit', '-qm', 'add submodule')

        sub = super_repo / 'm'
        with mock.patch.object(gate, '_known_repos', wraps=gate._known_repos) as spy:
            decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=sub)
        spy.assert_not_called()
        self.assertTrue({str(super_repo), str(sub)} <= set(decision.repos))

    def test_plain_edit_in_bare_worktree_ignores_unrelated_corrupt_receipt(self):
        bare = self.base / 'bare-edit.git'
        self.git(self.base, 'clone', '--bare', '-q', str(self.repo), str(bare))
        bare_wt = self.base / 'bare-edit-wt'
        self.git(bare, 'worktree', 'add', '-qb', 'bare-edit-branch', str(bare_wt))
        (bare_wt / 'sub').mkdir()

        state = self.base / 'state-unrelated-corrupt'
        (state / 'routing').mkdir(parents=True)
        (state / 'routing' / 'unrelated.json').write_text('{broken', encoding='utf-8')

        plain = self.judge('Edit', {'file_path': str(bare_wt / 'f')}, cwd=bare_wt, state_root=state)
        self.assertEqual(plain.code, 'no_routing_receipt')
        self.assertEqual(plain.repos, (str(bare_wt),))

        dotdot = self.judge(
            'Edit', {'file_path': os.path.join('sub', '..', 'f')},
            cwd=bare_wt, state_root=state,
        )
        self.assertFalse(dotdot.allowed)
        self.assertEqual(dotdot.code, 'gate_state_unavailable')

    def test_git_short_pager_flags_and_timing(self):
        r_dir = _q(self.repo)
        for flag in ('-P', '-p'):
            command = f'git {flag} -C {r_dir} commit -m x'
            with self.subTest(write_command=command):
                kind, _ = gate.classify('claude', 'Bash', {'command': command}, str(self.plain))
                self.assertEqual(kind, 'shell')
                decision = self.judge('Bash', {'command': command}, cwd=self.plain)
                self.assertEqual(decision.code, 'no_routing_receipt')
                self.assertIn(str(self.repo), decision.repos)

        for command in ('git -P log', 'git -P status', 'git -p diff'):
            with self.subTest(read_command=command):
                decision = self.judge('Bash', {'command': command}, cwd=self.repo)
                self.assertTrue(decision.allowed)
                self.assertEqual(decision.code, 'shell_read_only_heuristic')

        for piece in ('-P ', "-C 'a' "):
            adversarial = 'git ' + piece * 5000
            with self.subTest(piece=piece):
                started = time.process_time()
                kind, _ = gate.classify('claude', 'Bash', {'command': adversarial}, str(self.plain))
                elapsed = time.process_time() - started
                self.assertLess(elapsed, 2.0)
                self.assertEqual(kind, 'shell_read')

    def test_git_quoted_and_escaped_option_values_and_timing(self):
        writes = [
            r"git -C $'/tmp/it\'s' commit -m x",
            "git -C /tmp/it's commit -m x",
            r"git -C /tmp/it\'s commit -m 'x'",
            r"git -c user.name=O\'Brien commit -m x",
            r"git --git-dir /tmp/it\'s/.git commit -m x",
            r'git -C "/tmp/a \"q\" b" commit -m x',
            'git -c user.name="A B" commit -m x',
            r"env A=1 bash -c 'git -C '\''/T/R'\'' commit -m x'",
            r"nohup bash -c 'git -C '\''/T/R'\'' commit -m x'",
            r"timeout 60 bash -c 'git -C '\''/T/R'\'' commit -m x'",
            r"timeout 60 bash -c 'git --git-dir='\''/r/.git'\'' commit -m x'",
            'git --git-dir commit log',
        ]
        for command in writes:
            with self.subTest(write_command=command):
                kind, _ = gate.classify('claude', 'Bash', {'command': command}, str(self.plain))
                self.assertEqual(kind, 'shell')

        nt_writes = [
            r'git -C "C:\repos\" commit -m "x"',
            r'git -C C:\repos\ commit -m x',
            r'git --git-dir="C:\r\.git\" commit -m "x"',
        ]
        with mock.patch.object(gate.os, 'name', 'nt'):
            for command in nt_writes:
                with self.subTest(nt_write=command):
                    self.assertTrue(gate.shell_writes(command))

        reads = [
            r"git -C /tmp/it\'s status",
            "git -C '/a b' log",
        ]
        for command in reads:
            with self.subTest(read_command=command):
                kind, _ = gate.classify('claude', 'Bash', {'command': command}, str(self.plain))
                self.assertEqual(kind, 'shell_read')

        timing_cases = [
            ("-C 'a' ", 5000, ('shell_read',)),
            ("--git-dir 'a' ", 5000, ('shell_read',)),
            ("-C a'b ", 5000, ('shell_read',)),
            ('-C "a ', 5000, ('shell_read',)),
            ('git --git-dir ', 4000, ('shell_read',)),
            ('git -C ', 4000, ('shell_read',)),
            ('-C\\ ', 4000, ('shell_read', 'shell')),
        ]
        for piece, count, expected_kinds in timing_cases:
            adversarial = 'git ' + piece * count
            with self.subTest(piece=piece, count=count):
                started = time.process_time()
                kind, _ = gate.classify('claude', 'Bash', {'command': adversarial}, str(self.plain))
                elapsed = time.process_time() - started
                self.assertLess(elapsed, 2.0)
                self.assertIn(kind, expected_kinds)

    def test_padded_git_and_commondir_files_still_charge_owner(self):
        marker = self.worktree / '.git'
        # Git for Windows hides this file, and Windows refuses to truncate a
        # hidden file on open. Appending works on every platform.
        with marker.open('a', encoding='utf-8') as handle:
            handle.write('\n' * 5000)
        (self.worktree / 's').mkdir()

        shell_decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=self.worktree)
        self.assertEqual(shell_decision.code, 'no_routing_receipt')
        self.assertTrue({str(self.repo), str(self.worktree)} <= set(shell_decision.repos))

        edit_decision = self.judge(
            'Edit', {'file_path': os.path.join('s', '..', 'f')}, cwd=self.worktree,
        )
        self.assertIn(str(self.repo), edit_decision.repos)

        # Pad commondir on a moved worktree so the back-link helper returns None
        # and the 65,536-byte commondir reader is exercised directly.
        wt2 = self.base / 'padded-common-orig'
        self.git(self.repo, 'worktree', 'add', '-qb', 'padded-common', str(wt2))
        admin_dir = self.repo / '.git' / 'worktrees' / wt2.name
        commondir = admin_dir / 'commondir'
        commondir.write_text(commondir.read_text(encoding='utf-8') + '\n' * 5000, encoding='utf-8')
        wt2_moved = self.base / 'padded-common-moved'
        os.rename(wt2, wt2_moved)
        moved_decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=wt2_moved)
        self.assertEqual(moved_decision.code, 'no_routing_receipt')
        self.assertTrue({str(self.repo), str(wt2_moved)} <= set(moved_decision.repos))

    def test_submodule_worktree_with_config_worktree_charges_submodule(self):
        upstream = self.base / 'upstream-sparse'
        upstream.mkdir()
        self.git(upstream, 'init', '-q')
        (upstream / 'm.txt').write_text('sub\n', encoding='utf-8')
        self.git(upstream, 'add', 'm.txt')
        self.git(upstream, 'commit', '-qm', 'sub initial')

        super_repo = self.base / 'super-sparse'
        super_repo.mkdir()
        self.git(super_repo, 'init', '-q')
        (super_repo / 'root.txt').write_text('root\n', encoding='utf-8')
        self.git(super_repo, 'add', 'root.txt')
        self.git(super_repo, 'commit', '-qm', 'super initial')
        self.git(super_repo, '-c', 'protocol.file.allow=always',
                 'submodule', 'add', '-q', str(upstream), 'm')
        self.git(super_repo, 'commit', '-qm', 'add submodule')

        sub = super_repo / 'm'
        sub_wt = self.base / 'sub-sparse-wt'
        self.git(sub, 'worktree', 'add', '-qb', 'sub-sparse-work', str(sub_wt))

        # Simulate git sparse-checkout moving core.worktree to config.worktree.
        mod_git = super_repo / '.git' / 'modules' / 'm'
        config_file = mod_git / 'config'
        lines = [line for line in config_file.read_text(encoding='utf-8').splitlines()
                 if 'worktree' not in line.lower()]
        config_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        (mod_git / 'config.worktree').write_text('[core]\n\tworktree = ../../../m\n', encoding='utf-8')

        decision = self.judge('Bash', {'command': 'git commit -m x'}, cwd=sub_wt)
        self.assertEqual(decision.code, 'no_routing_receipt')
        self.assertTrue({str(sub_wt), str(super_repo), str(sub)} <= set(decision.repos))

    def test_known_repos_and_owners_cached_per_judgment_only(self):
        bare = self.base / 'bare-perf.git'
        self.git(self.base, 'clone', '--bare', '-q', str(self.repo), str(bare))
        bare_wt = self.base / 'bare-perf-wt'
        self.git(bare, 'worktree', 'add', '-qb', 'bare-perf-branch', str(bare_wt))

        state = self.base / 'state-perf'
        routing = state / 'routing'
        routing.mkdir(parents=True)
        for index in range(100):
            (routing / f'r{index:03d}.json').write_text(json.dumps({
                'version': 1, 'repo': str(self.base / f'nonexistent-{index}'),
            }), encoding='utf-8')

        rm_cmd = 'rm ' + ' '.join(f'f{i}' for i in range(300))
        with mock.patch.object(gate, '_known_repos', wraps=gate._known_repos) as spy:
            started = time.process_time()
            decision = self.judge('Bash', {'command': rm_cmd}, cwd=bare_wt, state_root=state)
            elapsed = time.process_time() - started
        self.assertEqual(decision.code, 'no_routing_receipt')
        self.assertEqual(decision.repos, (str(bare_wt),))
        self.assertEqual(spy.call_count, 1)
        self.assertLess(elapsed, 2.0)

        # Cache must not persist across calls: a corrupt receipt added later still denies.
        (routing / 'corrupt.json').write_text('{broken', encoding='utf-8')
        denied = self.judge('Bash', {'command': 'rm f0'}, cwd=bare_wt, state_root=state)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.code, 'gate_state_unavailable')

    def test_write_patterns_git_entry_and_anchored_separator(self):
        for command in ('git checkout -m /x/f', "git -C '/a b' commit -m x"):
            with self.subTest(search_true=command):
                self.assertTrue(any(p.search(command) for p in gate._WRITE_PATTERNS))
        self.assertFalse(any(p.search('git status') for p in gate._WRITE_PATTERNS))

        for command in ('git push x', ' git push x', "'git push x", ';git commit -m x'):
            with self.subTest(match_true=command):
                self.assertTrue(any(p.match(command) for p in gate._WRITE_PATTERNS))
        self.assertFalse(any(p.match('echo git push x') for p in gate._WRITE_PATTERNS))

        self.assertTrue(gate.shell_writes('git"\npush "'))


if __name__ == '__main__':
    unittest.main()
