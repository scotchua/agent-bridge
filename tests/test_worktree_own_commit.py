"""A linked worktree's own assignment covers its own commits, and nothing else."""
import os
import subprocess
import unittest
from unittest import mock

from git_fixture import git_env, make_git_repo
from platform_support import require_symlinks
from test_delegation_gate import GateCase, owned_stage

from agent_bridge.capacity_router import CapacityObservation, StageRouter
from agent_bridge.orchestration import autoroute, gate, landing
import building_host

setUpModule = building_host.available

HINT = "This worktree has its own assignment"


class OwnCommitCase(GateCase):
    """The main repository belongs to a peer and the worktree to this client."""

    def setUp(self):
        super().setUp()
        self.base = self.base.resolve()
        self.repo = self.base / "repo"
        make_git_repo(self.repo)
        # Keep the developer's own Git settings out of the hook lookup.
        for key in [key for key in os.environ if key.upper().startswith("GIT_")]:
            del os.environ[key]
        os.environ.update(HOME=str(self.base), USERPROFILE=str(self.base), XDG_CONFIG_HOME=str(self.base / "xdg"))
        self.wt = self.base / "wt"
        self.git(self.repo, "worktree", "add", "-q", "-b", "work", str(self.wt))
        self.message = self.base / "message.txt"
        self.message.write_text("a message\n")
        self.db = str(self.base / "capacity.sqlite3")
        self.router = StageRouter(self.db, clock=self.clock)
        for route in ("claude", "codex", "gemini"):
            self.router.observe_capacity(CapacityObservation(
                route=route, observed_at=1000.0, fresh_until=5000.0, available=True, source="test"), trusted=True)
        self.assign(self.repo, "main-item", "codex")
        self.assign(self.wt, "wt-item", "claude")

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], env=git_env(), check=True,
                              capture_output=True, text=True).stdout.strip()

    def assign(self, repo, item, route, **options):
        self.router.register(item, "implement", allowed_routes=[route])
        self.router.assign(item, "implement", owner_id=f"{route}-session", lease_seconds=3000, expected_revision=0)
        return gate.record_decision(
            str(self.state), caller="claude", repo=str(repo), reason="test", ttl_seconds=options.pop("ttl", 3600),
            stage_record=owned_stage(item_id=item, owner_id=f"{route}-session", owner_route=route),
            clock=self.clock, **options)

    def run_gate(self, command, cwd=None, client="claude", **options):
        options.setdefault("capacity_db", self.db)
        return gate.judge(client, "Bash", {"command": command}, str(cwd or self.wt),
                          state_root=str(self.state), clock=options.pop("clock", self.clock),
                          protected=(str(self.state),), **options)

    def assertOwn(self, command, **options):
        decision = self.run_gate(command, **options)
        self.assertEqual((decision.permission, decision.code), ("allow", "routing_receipt_valid"),
                         f"{command}: {decision.reason}")
        self.assertEqual(decision.repos, (str(self.wt),), command)

    def assertCharged(self, command, **options):
        decision = self.run_gate(command, **options)
        self.assertNotEqual(decision.permission, "allow", command)
        self.assertIn(str(self.repo), decision.repos, command)
        return decision


class AllowedCommitTests(OwnCommitCase):
    def test_plain_commits_use_the_worktrees_own_assignment(self):
        (self.wt / "new file.txt").write_text("new\n")
        before = gate.read_receipt(str(self.state), str(self.repo)), self.router.get("main-item", "implement")
        for command in (
                "git add tracked.txt", "git add ./tracked.txt", "git add tracked.txt 'new file.txt'", "git add -- 'new file.txt'",
                "git commit -m 'a * message; with (marks) && more'", 'git commit -m "two\nlines"',
                "git commit -q -m one -m two", "git commit -qsm one", "git commit -qm one", "git commit -s -F ../message.txt",
                f"git commit -F {self.message}", "git add tracked.txt && git commit -m x",
                "git add tracked.txt && git commit -m x && git status -sb",
                "git status --short && git add tracked.txt && git commit --quiet --message x"):
            with self.subTest(command=command):
                self.assertOwn(command)
        for command in (f"git -C {self.wt} add tracked.txt", f"git -C {self.wt} commit -m x", f"cd {self.wt} && git commit -m x",
                        f"cd {self.wt} && git add tracked.txt && git commit -m x", f"cd {self.base} && git -C wt commit -m x"):
            for cwd in (self.wt, self.repo, self.base):
                with self.subTest(command=command, cwd=cwd):
                    self.assertOwn(command, cwd=cwd)
        self.assertEqual((gate.read_receipt(str(self.state), str(self.repo)),
                          self.router.get("main-item", "implement")), before)

    def test_the_rule_is_the_same_for_every_client(self):
        for client, peer in (("claude", "codex"), ("codex", "gemini"), ("gemini", "claude")):
            with self.subTest(client=client):
                self.assign(self.repo, f"main-{client}", peer)
                self.assign(self.wt, f"wt-{client}", client)
                self.assertTrue(landing.own_worktree_commit(
                    "git commit -m x", str(self.wt),
                    assigned=lambda repo: gate._own_live_assignment(client, repo, str(self.state), self.db, 1000.0)))
                tool, payload = {"gemini": ("run_shell_command", {"command": "git commit -m x"})}.get(
                    client, ("Bash", {"command": "git commit -m x"}))
                decision = gate.judge(client, tool, payload, str(self.wt), state_root=str(self.state),
                                      clock=self.clock, capacity_db=self.db)
                self.assertEqual((decision.permission, decision.repos), ("allow", (str(self.wt),)), decision.reason)

    def test_a_worktree_inside_the_main_folder(self):
        inner = self.repo / ".claude" / "worktrees" / "inner"
        self.git(self.repo, "worktree", "add", "-q", "-b", "inner", str(inner))
        self.assign(inner, "inner-item", "claude")
        decision = self.run_gate("git add tracked.txt && git commit -m x", cwd=inner)
        self.assertEqual((decision.permission, decision.repos), ("allow", (str(inner),)), decision.reason)
        self.assertCharged("git add ../../../tracked.txt", cwd=inner)

    def test_the_decider_is_never_asked_about_the_main_repository(self):
        asked = []

        def decide(repo, task_type, **_):
            asked.append(repo)
            raise RuntimeError("no decision expected")

        self.run_gate("git commit -m x", decide=decide)
        self.assertNotIn(str(self.repo), asked)

    def test_an_own_assignment_beside_another_clients(self):
        for client, alongside in (("codex", False), ("claude", True)):
            item = f"retain-{client}"
            self.router.register(item, "implementation", allowed_routes=[client])
            self.router.assign(item, "implementation", owner_id=f"{client}-session", lease_seconds=3000,
                               expected_revision=0)
            gate.record_decision(str(self.state), caller=client, repo=str(self.wt), reason="test", ttl_seconds=3600,
                                 stage_record=owned_stage(item_id=item, stage="implementation",
                                                          owner_id=f"{client}-session", owner_route=client),
                                 clock=self.clock, automatic=True, code="retained_test", retained_alongside=alongside,
                                 policy_fingerprint=autoroute.policy_fingerprint(str(self.state)),
                                 capacity_fingerprint=gate.capacity_digest(self.db, 1000.0))
        self.assertOwn("git commit -m x")


class StillChargedTests(OwnCommitCase):
    def test_other_commands(self):
        for command in (
                "git push origin work", "git merge other", "git rebase other", "git reset --hard", "git checkout -b x",
                "git switch -c x", "git tag x", "git stash",
                "git worktree add ../other", "git commit --amend -m x", "git commit --no-verify -m x", "git commit -nm x",
                "git commit", "git commit -a", "git commit -m", "git commit -m x tracked.txt", "git commit -m x -- tracked.txt",
                "git -c core.hooksPath=/x commit -m x", f"git --git-dir={self.repo}/.git commit -m x",
                f"git --work-tree={self.wt} commit -m x", "git --no-pager commit -m x",
                f"GIT_DIR={self.repo}/.git git commit -m x", "env git commit -m x", "command git commit -m x",
                "git commit -m x > out.txt", "git commit -m x 2>&1", "git commit -m x | cat", "git commit -m x; git status",
                "git commit -m x || true", "git commit -m x &", "git commit -m x\ngit push origin work",
                'git commit -m "$(date)"', "git commit -m `date`", "git commit -m *", "git commit -m {a,b}",
                "git commit -F -", "git commit -F ~/message.txt", "git commit -m x && ./script.sh",
                "git commit -m x && git push origin work", "git add tracked.txt && git commit -m x && python3 run.py",
                "git add -f tracked.txt", "git add -p", "git add *", "git add '*.txt'", "git add ':/'", "git add ~/x",
                "git add =ls", "git add ../repo/tracked.txt", f"git add {self.repo}/tracked.txt", "git add .git/config",
                f"cd {self.wt} && cd - && git commit -m x"):
            with self.subTest(command=command):
                self.assertIsNone(landing.own_worktree_commit(command, str(self.wt), assigned=lambda _: True))
                self.assertCharged(command)

    def test_commands_the_gate_already_reads(self):
        for command in ("git branch x", "git config a.b c", "git status", "git log"):
            with self.subTest(command=command):
                self.assertIsNone(landing.own_worktree_commit(command, str(self.wt), assigned=lambda _: True))

    def test_folders(self):
        second = self.base / "second"
        self.git(self.repo, "worktree", "add", "-q", "-b", "second", str(second))
        self.assign(second, "second-item", "claude")
        self.assertCharged("git commit -m x", cwd=self.repo)
        self.assertCharged(f"git -C {self.wt} commit -m x && git -C {second} commit -m x")
        self.assertCharged(f"git add tracked.txt && cd {self.repo} && git commit -m x")
        nested = self.wt / "nested"
        make_git_repo(nested)
        for command in ("git add nested", "git add nested/tracked.txt", "cd nested && git commit -m x"):
            with self.subTest(command=command):
                self.assertCharged(command)

    def test_only_named_files(self):
        (self.wt / "vendor").mkdir()
        (self.wt / "vendor" / "file.txt").write_text("x\n")
        for command in ("git add -A", "git add --all", "git add -u", "git add --update", "git add .", "git add vendor",
                        "git add -- vendor", "git add -A tracked.txt", "git add tracked.txt vendor", "git add",
                        "git add --", "git commit -a -m x", "git commit -am x", "git commit -qam x",
                        "git commit --all -m x", "git add tracked.txt && git commit -am x"):
            with self.subTest(command=command):
                self.assertCharged(command)
        self.assertOwn("git add vendor/file.txt tracked.txt && git commit -m x")

    def test_names_of_removed_and_replaced_files(self):
        docs = self.wt / "docs"
        docs.mkdir()
        for name in ("a.txt", "b.txt"):
            (docs / name).write_text("x\n")
        self.git(self.wt, "add", "docs")
        self.git(self.wt, "commit", "-q", "-m", "docs")
        (docs / "a.txt").unlink()
        self.assertOwn("git add docs/a.txt tracked.txt && git commit -m x")
        (docs / "b.txt").unlink()
        docs.rmdir()
        self.assertOwn("git add docs/a.txt docs/b.txt")
        for command in ("git add docs", "git add docs docs/a.txt docs/b.txt", "git add never-there.txt",
                        "git add docs/a.txt never-there.txt", "git add tracked.txt && git add docs && git commit -m x"):
            with self.subTest(command=command):
                self.assertCharged(command)
        docs.write_text("a file where the folder was\n")
        self.assertCharged("git add docs")
        self.assertCharged("git add docs && git add docs/a.txt docs/b.txt")

    def test_a_removed_link_to_another_repository(self):
        self.git(self.wt, "update-index", "--add", "--cacheinfo",
                 f"160000,{self.git(self.wt, 'rev-parse', 'HEAD')},vendor/lib")
        self.assertCharged("git add vendor/lib")
        self.assertCharged("git add tracked.txt vendor/lib")
        self.assertOwn("git add tracked.txt")

    def test_files_of_another_repository(self):
        (self.wt / "vendor").mkdir()
        make_git_repo(self.wt / "vendor" / "lib")
        self.git(self.wt, "init", "-q", "--bare", str(self.wt / "vendor" / "archive.git"))
        for command in ("git add vendor/lib", "git add vendor/lib/tracked.txt", "git add vendor/archive.git",
                        "git add vendor/archive.git/config", "git add vendor/archive.git/objects/info"):
            with self.subTest(command=command):
                self.assertCharged(command)
        self.assertOwn("git add tracked.txt")

    def test_slow_lookups_share_one_limit(self):
        real, waits = subprocess.run, []

        def slow(*args, **kwargs):
            waits.append(round(kwargs["timeout"], 2))
            clock[0] += 0.6
            return real(*args, **dict(kwargs, timeout=30))

        clock = [100.0]
        with mock.patch.object(landing.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(landing.subprocess, "run", side_effect=slow):
            self.assertIsNone(landing.own_worktree_commit("git commit -m x", str(self.wt), assigned=lambda _: True))
        self.assertEqual(waits, [1.0, 0.4])  # the third is never started

    def test_lookups_spend_the_judgments_own_time(self):
        clock = [100.0]

        def slow(*args, **kwargs):
            clock[0] += gate.JUDGMENT_BUDGET_SECONDS + 1

        def decide(*args, **kwargs):
            raise AssertionError("no time is left to decide")

        os.unlink(gate.receipt_path(str(self.state), str(self.repo)))
        with mock.patch.object(landing, "own_worktree_commit", side_effect=slow), \
                mock.patch.dict(gate._judge_write.__kwdefaults__, monotonic=lambda: clock[0]):
            decision = self.run_gate("git push origin work", decide=decide)
        self.assertEqual((decision.permission, decision.code), ("deny", "gate_state_unavailable"), decision.reason)

    def test_forged_and_one_way_links(self):
        forged = self.base / "forged"
        forged.mkdir()
        (forged / ".git").write_text((self.wt / ".git").read_text())
        self.assertIsNone(landing.own_worktree_commit("git commit -m x", str(forged), assigned=lambda _: True))
        (self.repo / ".git" / "worktrees" / "wt" / "gitdir").write_text(str(forged / ".git") + "\n")
        self.assertIsNone(landing.own_worktree_commit("git commit -m x", str(self.wt), assigned=lambda _: True))

    def test_links_that_leave_the_worktree(self):
        require_symlinks(self)
        (self.wt / "out").symlink_to(self.repo, target_is_directory=True)
        self.assertCharged("git add out/tracked.txt")
        self.assertCharged("cd out && git commit -m x")
        (self.repo / "link").symlink_to(self.wt / "sub", target_is_directory=True)
        (self.wt / "sub").mkdir()
        for command in ("cd link/.. && git commit -m x", "cd link && cd .. && git commit -m x"):
            self.assertCharged(command, cwd=self.repo)  # the shell is back in the main repository
        self.assertOwn("cd link && git commit -m x", cwd=self.repo)
        self.assertOwn("git add out")  # adds the link itself

    def test_branches(self):
        self.git(self.wt, "checkout", "-q", "--detach")
        self.assertCharged("git commit -m x")
        own = self.git(self.repo, "symbolic-ref", "--short", "HEAD")
        self.git(self.repo, "checkout", "-q", "-b", "parked")
        for branch in {"main", "master", own}:
            with self.subTest(branch=branch):
                self.git(self.wt, "checkout", "-q", "-B", branch)
                if branch in ("main", "master"):
                    self.assertCharged("git commit -m x")
        self.git(self.wt, "checkout", "-q", "-B", "trunk")
        self.assertOwn("git commit -m x")
        remote = self.repo / ".git" / "refs" / "remotes" / "origin"
        remote.mkdir(parents=True)
        (remote / "HEAD").write_text("ref: refs/remotes/origin/trunk\n")
        self.assertCharged("git commit -m x")
        (remote / "HEAD").unlink()
        self.assertOwn("git commit -m x")
        (remote / "team").mkdir()
        (remote / "team" / "HEAD").write_text("ref: refs/remotes/origin/team/trunk\n")
        self.assertCharged("git commit -m x")
        (remote / "team" / "HEAD").write_text("ref: refs/remotes/origin/team/other\n")
        self.assertOwn("git commit -m x")
        scan = os.scandir

        for blocked in ("remotes", "team"):
            def refuse(path):
                if str(path).endswith(blocked):
                    raise PermissionError(13, "no access", str(path))
                return scan(path)

            with self.subTest(blocked=blocked), mock.patch.object(os, "scandir", side_effect=refuse):
                self.assertIsNone(landing.own_worktree_commit("git commit -m x", str(self.wt), assigned=lambda _: True))

    def test_linked_remote_folders(self):
        require_symlinks(self)
        remotes = self.repo / ".git" / "refs" / "remotes"
        remotes.mkdir(parents=True)
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "HEAD").write_text("ref: refs/remotes/team/other\n")
        (remotes / "team").symlink_to(elsewhere, target_is_directory=True)
        self.assertOwn("git commit -m x")
        (elsewhere / "HEAD").write_text("ref: refs/remotes/team/work\n")
        self.assertCharged("git commit -m x")
        (remotes / "team").unlink()
        for target in (remotes / "team", remotes):  # a link to itself, and one back to its own folder
            with self.subTest(target=target):
                (remotes / "team").symlink_to(target, target_is_directory=True)
                self.assertCharged("git commit -m x")
                (remotes / "team").unlink()
        self.assertOwn("git commit -m x")

    def test_a_branch_name_that_stands_for_main(self):
        self.git(self.repo, "checkout", "-q", "-b", "parked")
        self.git(self.repo, "branch", "-f", "main")
        self.git(self.repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
        self.git(self.wt, "symbolic-ref", "HEAD", "refs/heads/alias")
        self.assertCharged("git commit -m x")

    def test_a_merge_or_rebase_under_way(self):
        admin = self.repo / ".git" / "worktrees" / "wt"
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge"):
            with self.subTest(name=name):
                (admin / name).write_text("x\n")
                self.assertCharged("git commit -m x")
                (admin / name).unlink()
        self.assertOwn("git commit -m x")

    def test_assignments(self):
        path = gate.receipt_path(str(self.state), str(self.wt))
        self.assertCharged("git commit -m x", capacity_db=None)
        self.assertCharged("git commit -m x", capacity_db=str(self.base / "missing.sqlite3"))
        self.assertCharged("git commit -m x", clock=lambda: 4500.0)  # the lease and the assignment have run out
        self.assertCharged("git commit -m x", client="codex")
        self.assign(self.wt, "peer-item", "codex")
        self.assertCharged("git commit -m x")
        self.assign(self.wt, "own-item", "claude")
        self.assertOwn("git commit -m x")
        self.router.complete("own-item", "implement", owner_id="claude-session", expected_revision=1)
        self.assertCharged("git commit -m x")
        os.unlink(path)
        self.assertCharged("git commit -m x")

    def test_hooks_the_session_could_edit(self):
        self.assertOwn("git commit -m x")
        for value in (".githooks", str(self.wt / "hooks")):
            with self.subTest(value=value):
                self.git(self.repo, "config", "core.hooksPath", value)
                self.assertCharged("git commit -m x")
        shared = self.base / "shared-hooks"
        self.git(self.repo, "config", "core.hooksPath", str(shared))
        self.assertOwn("git commit -m x")
        shared.mkdir()
        (shared / "post-commit").write_text("#!/bin/sh\n")
        self.assertOwn("git commit -m x")
        if hasattr(os, "symlink") and os.name != "nt":
            (shared / "pre-commit").symlink_to(self.wt / "tracked.txt")
            self.assertCharged("git commit -m x")
            (shared / "pre-commit").unlink()
        self.git(self.repo, "config", "--unset", "core.hooksPath")
        (self.base / ".gitconfig").write_text("[core]\n\thooksPath = .githooks\n")  # the user's own setting
        self.assertCharged("git commit -m x")

    def test_git_settings_in_the_environment(self):
        for key in ("GIT_EDITOR", "GIT_AUTHOR_NAME"):
            with self.subTest(key=key), mock.patch.dict(os.environ, {key: "x"}):
                self.assertOwn("git commit -m x")
        for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT", "GIT_CONFIG_GLOBAL", "GIT_ICASE_PATHSPECS",
                    "GIT_GLOB_PATHSPECS", "GIT_TRACE", "GIT_SOMETHING_NEW"):
            with self.subTest(key=key), mock.patch.dict(os.environ, {key: "x"}):
                self.assertIsNone(landing.own_worktree_commit("git commit -m x", str(self.wt), assigned=lambda _: True))
        with mock.patch.dict(os.environ, {"CDPATH": str(self.base)}):
            self.assertIsNone(landing.own_worktree_commit("cd wt && git commit -m x", str(self.base), assigned=lambda _: True))

    def test_protected_paths_stay_protected(self):
        for command in (f"git add {self.state}/x", f"git commit -F {self.state}/x", f"git -C {self.state} commit -m x"):
            with self.subTest(command=command):
                self.assertNotEqual(self.run_gate(command).permission, "allow")

    def test_a_git_that_fails_or_hangs(self):
        for error in (OSError(), subprocess.TimeoutExpired("git", 10)):
            with self.subTest(error=error), mock.patch.object(landing.subprocess, "run", side_effect=error):
                self.assertIsNone(landing.own_worktree_commit("git commit -m x", str(self.wt), assigned=lambda _: True))


class MessageTests(OwnCommitCase):
    def test_the_refusal_says_how_to_commit(self):
        for command in ('git commit -m "$(date)"', "git commit -m x && git push origin work", "git commit -m x | cat"):
            with self.subTest(command=command):
                decision = self.assertCharged(command)
                self.assertEqual(decision.code, "routed_elsewhere")
                self.assertIn(HINT, decision.reason)
        self.assertIn(HINT, self.assertCharged(f'cd {self.wt.as_posix()} && git commit -m "$(date)"', cwd=self.base).reason)

    def test_no_hint_when_windows_folders_cannot_be_read(self):
        def hint(command):
            return landing.could_be_own_commit(command, str(self.wt), str(self.repo), directories=[], assigned=lambda _: True)

        self.assertTrue(hint("git commit -m x | cat"))
        with mock.patch.object(landing.os, "name", "nt"):
            self.assertFalse(hint("git -C C:\\main commit -m x"))

    def test_the_hint_appears_nowhere_else(self):
        repo, wt = self.repo.as_posix(), self.wt.as_posix()
        self.assertNotIn(HINT, self.assertCharged("git push origin work").reason)
        self.assertNotIn(HINT, self.assertCharged("git commit -m x", cwd=self.repo).reason)
        self.assertNotIn(HINT, self.assertCharged(f"git -C {repo} commit -m x").reason)
        self.assertNotIn(HINT, self.assertCharged(f"git -C {self.repo} commit -m x").reason)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(self.repo)}):
            self.assertNotIn(HINT, self.assertCharged("git commit -m x").reason)
        self.assertNotIn(HINT, self.assertCharged(
            f"git --git-dir={repo}/.git --work-tree={repo} commit -m x").reason)
        self.assertNotIn(HINT, self.assertCharged(
            f"cd {wt} && git -C {repo} commit -m x", cwd=self.repo).reason)
        self.assertNotIn(HINT, self.assertCharged(
            f"git -C {wt} status && git commit -m x", cwd=self.repo).reason)
        self.git(self.wt, "checkout", "-q", "--detach")
        self.assertNotIn(HINT, self.assertCharged("git commit -m x").reason)
        self.git(self.wt, "checkout", "-q", "work")
        self.assign(self.wt, "peer-item", "codex")
        self.assertNotIn(HINT, self.assertCharged("git commit -m x").reason)


if __name__ == "__main__":
    unittest.main()
