"""Literal Git landing commands do not need an implementation receipt."""
from __future__ import annotations

from agent_bridge.orchestration import gate
from test_delegation_gate import GateCase


class GitLandingTests(GateCase):
    def commands(self, subcommands):
        for prefix in ("git", f"git -C {self.repo}"):
            for subcommand in subcommands:
                yield f"{prefix} {subcommand}"

    def assertReadAllowed(self, command):
        self.assertFalse(gate.shell_writes(command), command)
        for client in ("claude", "codex"):
            self.assertEqual(gate.classify(client, "Bash", {"command": command}, str(self.repo)),
                             ("shell_read", []), command)
            self.assertTrue(self.judge(client, "Bash", {"command": command}).allowed, command)

    def test_fast_forward_and_fetch_allow_without_a_receipt(self):
        for command in self.commands((
                "merge --ff-only origin/main", "merge --ff-only upstream/release/topic",
                "pull --ff-only", "pull --ff-only upstream main",
                "fetch", "fetch upstream", "fetch upstream main",
                "fetch git@example.invalid:project/repo")):
            with self.subTest(command=command):
                self.assertReadAllowed(command)

    def test_fast_forward_and_fetch_allow_when_routed_elsewhere(self):
        self.receipt()
        for command in self.commands(("merge --ff-only origin/main", "pull --ff-only",
                                      "fetch another-remote")):
            with self.subTest(command=command):
                self.assertReadAllowed(command)

    def test_only_existing_reads_may_be_chained_with_and(self):
        for command in self.commands(("merge --ff-only origin/main", "pull --ff-only", "fetch")):
            for compound in (f"{command} && git status", f"git diff --stat && {command}",
                             f"pwd && {command} && git log --oneline"):
                with self.subTest(command=compound):
                    self.assertReadAllowed(compound)

    def test_other_git_mutations_still_need_the_owning_route(self):
        self.receipt()
        for command in self.commands((
                "merge origin/main", "merge --no-ff origin/main", "merge --squash origin/main",
                "merge --ff-only --no-ff origin/main", "merge --ff-only --squash origin/main",
                "pull", "pull origin main", "pull --no-ff", "pull --squash",
                "pull --ff-only --no-ff", "pull --ff-only --squash",
                "pull --ff-only origin main:refs/heads/local",
                "fetch origin main:main", "fetch origin main:refs/heads/main",
                "fetch --update-head-ok origin main:main",
                "worktree remove --force p", "worktree remove -f p", "worktree remove -ff p",
                "worktree add p", "worktree move p q", "worktree prune")):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command), command)
                decision = self.judge("codex", "Bash", {"command": command})
                self.assertEqual(decision.code, "routed_elsewhere", command)

    def test_config_wrappers_and_dynamic_syntax_do_not_gain_an_exception(self):
        self.receipt()
        for command in (
                "git -c core.hooksPath=x merge --ff-only", "git -c core.hooksPath=x merge --ff-only origin/main",
                "git -ccore.hooksPath=x merge --ff-only origin/main",
                "git -c alias.land=merge land --ff-only origin/main",
                "git -c core.hooksPath=x fetch", "git -c core.hooksPath=x pull --ff-only",
                "git --exec-path=x merge --ff-only origin/main",
                "git merge --ff-only origin/main --exec x",
                "GIT_DIR=x git merge --ff-only origin/main", "env GIT_DIR=x git pull --ff-only",
                "git merge --ff-only $(echo x)", "git merge --ff-only $branch",
                "git merge --ff-only `echo origin/main`", "git merge --ff-only 'origin/main'",
                'git merge --ff-only "origin/main"', "git merge --ff-only 'origin/main",
                "git merge --ff-only origin/ma\\in"):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command), command)
                self.assertEqual(self.judge("codex", "Bash", {"command": command}).code,
                                 "routed_elsewhere", command)
        self.assertFalse(gate._git_landing_read("git land --ff-only origin/main"))

    def test_shell_control_and_chained_writes_keep_the_write_classification(self):
        self.receipt()
        for command in self.commands(("merge --ff-only origin/main", "pull --ff-only", "fetch")):
            for suffix in ("; rm -rf y", " && touch y", " | tee y", " || touch y", " > y",
                           " | git status", "; git status", " || git status", " & git status",
                           " && git unknown-alias", " && git -c core.hooksPath=x status",
                           " && cd", " && cd -", " && sh -c cd",
                           " && git merge --ff-only origin/main"):
                compound = command + suffix
                with self.subTest(command=compound):
                    self.assertTrue(gate.shell_writes(compound), compound)
                    self.assertEqual(self.judge("codex", "Bash", {"command": compound}).code,
                                     "routed_elsewhere", compound)
        self.assertTrue(gate.shell_writes("git merge --ff-only x; rm -rf y"))

    def test_landing_does_not_bypass_protected_state(self):
        for command in (f"git -C {self.state} merge --ff-only origin/main",
                        f"git -C {self.state} pull --ff-only", f"git -C {self.state} fetch"):
            with self.subTest(command=command):
                decision = gate.judge("codex", "Bash", {"command": command}, str(self.repo),
                                      state_root=str(self.state), protected=(str(self.state),))
                self.assertEqual(decision.code, "gate_state_protected")

    def test_worktree_remove_is_a_write_without_prune_roots(self):
        for command in self.commands(("worktree remove p", f"worktree remove {self.other}")):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command), command)
                self.assertFalse(gate._git_landing_read(command), command)
                for client in ("claude", "codex"):
                    self.assertEqual(self.judge(client, "Bash", {"command": command}).code,
                                     "no_routing_receipt", command)

    def test_other_worktree_forms_remain_writes(self):
        self.receipt()
        for command in self.commands((
                "worktree remove", "worktree remove p q", "worktree remove -- p",
                "worktree remove --force p", "worktree remove -f p", "worktree remove -ff p",
                "worktree remove p --force", "worktree remove p -f", "worktree remove p -ff",
                "worktree remove --quiet p", "worktree remove --dry-run p",
                "worktree remove p && git status -sb", "worktree remove p && echo done",
                "worktree add p", "worktree move p q", "worktree prune",
                "worktree lock p", "worktree unlock p", "worktree repair p")):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command), command)
                self.assertEqual(self.judge("codex", "Bash", {"command": command}).code,
                                 "routed_elsewhere", command)

    def test_fetch_accepts_only_the_allowed_flags(self):
        self.receipt()
        for flag in ("-q", "--quiet", "-v", "--verbose", "-p", "--prune", "--all",
                     "--tags", "--no-tags"):
            for command in self.commands((f"fetch {flag}", f"fetch {flag} origin",
                                          f"fetch origin {flag} main")):
                with self.subTest(command=command):
                    self.assertReadAllowed(command)
        for command in self.commands(("fetch -q --prune --tags origin main",
                                      "fetch -q origin && git status -sb")):
            self.assertReadAllowed(command)

    def test_quiet_fast_forward_pull_allows_when_routed_elsewhere(self):
        self.receipt()
        for flag in ("-q", "--quiet"):
            for command in self.commands((f"pull --ff-only {flag}",
                                          f"pull --ff-only {flag} origin main",
                                          f"pull {flag} --ff-only origin main",
                                          f"pull --ff-only origin main {flag} && git status -sb")):
                with self.subTest(command=command):
                    self.assertReadAllowed(command)

    def test_fetch_and_pull_reject_other_flags_and_writing_refspecs(self):
        self.receipt()
        denied = (
            "fetch --update-head-ok origin", "fetch --upload-pack=x origin",
            "fetch --upload-pack x origin", "fetch --refmap=x origin", "fetch --refmap x origin",
            "fetch -c x origin", "fetch -cfoo=bar origin", "fetch --exec x origin",
            "fetch --exec-path=x origin", "fetch --unknown origin", "fetch -qv origin",
            "fetch --depth=1 origin", "fetch -q origin x:y", "fetch --prune origin +main",
            "fetch --all +main", "fetch --tags origin +main:main",
            "fetch origin main --prune x:y", "fetch --prune origin x:y && git status -sb",
            "pull --ff-only -v", "pull --ff-only --verbose", "pull --ff-only -p",
            "pull --ff-only --prune", "pull --ff-only --all", "pull --ff-only --tags",
            "pull --ff-only --no-tags", "pull --ff-only -q origin x:y",
            "pull --ff-only --quiet origin +main", "pull --ff-only --exec x",
            "pull --ff-only -c x", "pull -q origin main")
        for command in self.commands(denied):
            with self.subTest(command=command):
                self.assertTrue(gate.shell_writes(command), command)
                self.assertEqual(self.judge("codex", "Bash", {"command": command}).code,
                                 "routed_elsewhere", command)
        for prefix in ("git", f"git -C {self.repo}"):
            for override in ("-c core.hooksPath=x", "-ccore.hooksPath=x", "--exec-path=x"):
                for subcommand in ("fetch -q origin", "pull --ff-only -q", "worktree remove p"):
                    command = f"{prefix} {override} {subcommand}"
                    with self.subTest(command=command):
                        self.assertTrue(gate.shell_writes(command), command)
                        self.assertEqual(self.judge("codex", "Bash", {"command": command}).code,
                                         "routed_elsewhere", command)

    def test_fetch_and_quiet_pull_keep_protected_target_checks(self):
        for subcommand in ("fetch -q origin", "fetch --prune origin", "fetch --all",
                           "pull --ff-only -q", "pull --ff-only --quiet origin main"):
            for command, cwd in ((f"git {subcommand}", self.state),
                                 (f"git -C {self.state} {subcommand}", self.repo),
                                 (f"cd {self.state} && git {subcommand}", self.repo)):
                with self.subTest(command=command, cwd=cwd):
                    decision = gate.judge("codex", "Bash", {"command": command}, str(cwd),
                                          state_root=str(self.state), protected=(str(self.state),))
                    self.assertEqual(decision.code, "gate_state_protected")
