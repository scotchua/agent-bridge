"""Spec regressions for patch reads and durable completed-job landing."""
import hashlib
import json
import shlex
import subprocess

from git_fixture import git_env, make_git_repo

from test_delegation_gate import GateCase
from agent_bridge.capacity_router import CapacityObservation, StageRouter
from agent_bridge.orchestration import gate, landing


class CompletedLandingTests(GateCase):
    def setUp(self):
        super().setUp()
        make_git_repo(self.repo)
        self.receipt(owner_route="codex")
        self.job = self.state / "execution-queue" / ("a" * 32)
        self.patch = self.job / "harness" / ("b" * 32) / "changes.patch"
        self.patch.parent.mkdir(parents=True)
        (self.repo / "tracked.txt").write_text("landed\n")
        self.patch.write_bytes(self.git("diff", "--binary"))
        self.git("checkout", "--", "tracked.txt")
        self.request = dict(job_id=self.job.name, caller="claude", provider="codex",
                            repo=str(self.repo), item_id="item-1", stage="implement",
                            owner_id="claude-session", stage_revision=1)
        self.harness = dict(ok=True, status="complete", patch=str(self.patch),
                            patch_sha256=hashlib.sha256(self.patch.read_bytes()).hexdigest(),
                            verification=[dict(returncode=0)])
        self.outcome = dict(harness_ok=True, returncode=0, verification=[dict(returncode=0)])
        self.state_value = "complete"
        self.save()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=git_env(),
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def prepare_push(self, branch="fix"):
        self.git("switch", "-c", branch)
        self.git("apply", str(self.patch))
        self.git("add", "tracked.txt")
        self.git("commit", "-m", "land result")

    def save(self):
        capture = json.dumps(self.harness).encode() + b"\n"
        (self.job / "harness.stdout").write_bytes(capture)
        self.outcome["stdout_sha256"] = hashlib.sha256(capture).hexdigest()
        (self.job / "request.json").write_text(json.dumps(self.request))
        (self.job / "receipt.json").write_text(json.dumps(dict(
            job_id=self.job.name, state=self.state_value, harness=self.outcome)))

    def shell(self, command):
        return gate.judge("claude", "Bash", {"command": command}, str(self.repo),
                          state_root=str(self.state), clock=self.clock, protected=(str(self.state),))

    def test_completed_job_landing_verbs_and_compound_command(self):
        prefix = f"git -C {shlex.quote(str(self.repo))}"
        commands = [f"{prefix} checkout -b fix origin/main",
                    f"{prefix} switch -c fix", f"{prefix} apply {self.patch}",
                    f"{prefix} apply --check {self.patch}", f"{prefix} add tracked.txt"]
        for command in commands + [commands[0] + " && " + commands[2]]:
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).permission, "allow", self.shell(command))

    def test_other_implementation_stays_routed_and_names_completed_job(self):
        for command in ("touch app.py", "git reset --hard", "git commit --amend --no-edit",
                        f"git apply {self.base}/changes.patch", f"git push {self.state}",
                        "git -c core.hooksPath=x commit -m x",
                        f"git --git-dir={self.repo}/.git worktree add other"):
            decision = self.shell(command)
            self.assertEqual(decision.code, "routed_elsewhere")
            self.assertIn(self.job.name, decision.reason)
            self.assertIn(str(self.patch), decision.reason)
            self.assertNotIn("Call execution_dispatch", decision.reason)

    def test_advertised_sequence_executes_with_both_commit_message_forms(self):
        remote = self.base / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote)], env=git_env(),
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.git("remote", "add", "origin", str(remote))
        message = self.base / "message.txt"
        message.write_text("land result\n")
        for args in (("-q", "-m", "land result"), ("-q", "-F", str(message))):
            branch = "fix-message" if "-m" in args else "fix-file"
            if "-F" in args:
                self.git("checkout", "--detach", "HEAD~1")
            commands = [f"git switch -c {branch}", f"git apply {self.patch}",
                        "git add tracked.txt", shlex.join(["git", "commit", *args]),
                        f"git push -u origin {branch}"]
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(self.shell(command).code, "execution_job_landing")
                    subprocess.run(shlex.split(command), cwd=self.repo, env=git_env(),
                                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{branch}").split()[0],
                             self.git("rev-parse", "HEAD").strip())

    def test_commit_requires_exact_staged_patch_and_push_requires_matching_tip(self):
        self.assertEqual(self.shell("git commit -q -m result").code, "routed_elsewhere")
        self.git("switch", "-c", "fix")
        self.git("apply", str(self.patch))
        self.git("add", "tracked.txt")
        index = self.repo / ".git" / "index"
        before = index.read_bytes()
        for args in ("-m result", "-q -m result", "--quiet --message result",
                     f"-q -F {self.base}/message.txt", "-m -q"):
            self.assertEqual(self.shell(f"git commit {args}").code, "execution_job_landing")
        self.assertEqual(index.read_bytes(), before)
        (self.repo / "unrelated.txt").write_text("unrelated\n")
        self.git("add", "unrelated.txt")
        for args in ("-q -m result", f"-q -F {self.base}/message.txt"):
            self.assertEqual(self.shell(f"git commit {args}").code, "routed_elsewhere")
        self.git("commit", "-m", "unrelated content")
        self.assertEqual(self.shell("git push origin fix").code, "routed_elsewhere")
        self.assertEqual(self.shell("touch other.txt").code, "routed_elsewhere")

    def test_reads_stay_reads_even_when_searching_for_write_commands(self):
        for command in ("git log -5 --oneline", "git status --short", "git diff", "git show HEAD",
                        "git log --grep='git tag created'", "git log --grep='git worktree add'",
                        "git --no-pager log --grep='git tag created'", "git grep 'git worktree add'",
                        "grep 'git commit' tracked.txt", "rg 'touch|git push' .", "ls", "cat tracked.txt",
                        "git log --oneline | grep 'git tag created'"):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).permission, "allow")
                self.assertFalse(gate.shell_writes(command))

    def test_push_requires_one_explicit_remote_and_plain_nonprotected_branch(self):
        self.prepare_push()
        refused = (
            "git push", "git push origin", "git push origin HEAD:main",
            "git push origin main", "git push origin fix:master", "git push origin +fix",
            "git push origin master", "git push origin HEAD", "git push origin refs/heads/fix",
            "git push origin refs-fix", "git push origin fix other",
            "git push --force origin fix", "git push origin --set-upstream fix",
            "git push -u --set-upstream origin fix",
        )
        for command in refused:
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).code, "routed_elsewhere")
        for command in ("git push origin fix", "git push -u origin fix",
                        "git push --set-upstream origin fix"):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).code, "execution_job_landing")

    def test_push_refuses_locally_recorded_default_for_the_selected_remote(self):
        self.prepare_push()
        head = self.repo / ".git" / "refs" / "remotes" / "upstream" / "HEAD"
        head.parent.mkdir(parents=True)
        head.write_text("ref: refs/remotes/upstream/release/stable\n", encoding="utf-8")
        for flag in ("", "-u ", "--set-upstream "):
            with self.subTest(flag=flag):
                self.assertEqual(self.shell(f"git push {flag}upstream release/stable").code,
                                 "routed_elsewhere")
                self.assertEqual(self.shell(f"git push {flag}upstream fix").code,
                                 "execution_job_landing")
        self.git("branch", "-m", "release/stable")
        self.assertEqual(self.shell("git push origin release/stable").code,
                         "execution_job_landing")

    def test_push_checks_default_in_linked_worktrees_shared_refs(self):
        linked = self.base / "linked"
        self.git("worktree", "add", "-b", "fix", str(linked))
        for args in (("apply", str(self.patch)), ("add", "tracked.txt"),
                     ("commit", "-m", "land result")):
            subprocess.run(["git", "-C", str(linked), *args], env=git_env(), check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        head = self.repo / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        head.parent.mkdir(parents=True)
        head.write_text("ref: refs/remotes/origin/develop\n", encoding="utf-8")
        for branch, allowed in (("develop", False), ("fix", True)):
            with self.subTest(branch=branch):
                self.assertEqual(landing.permits(f"git push origin {branch}", str(linked),
                                                str(linked), [(self.job.name, str(self.patch))]),
                                 allowed)

    def test_both_completed_revisions_can_land_under_the_current_receipt(self):
        first_patch = self.patch
        first_job = self.job.name
        self.job = self.state / "execution-queue" / ("c" * 32)
        self.patch = self.job / "harness" / ("d" * 32) / "changes.patch"
        self.patch.parent.mkdir(parents=True)
        self.patch.write_bytes(b"second verified patch\n")
        self.request.update(job_id=self.job.name, stage_revision=2, owner_id="second-session")
        self.harness.update(patch=str(self.patch),
                            patch_sha256=hashlib.sha256(self.patch.read_bytes()).hexdigest())
        self.save()
        self.receipt(owner_route="codex", revision=2, owner_id="second-session")
        for patch in (first_patch, self.patch):
            with self.subTest(patch=patch):
                decision = self.shell(f"git apply {patch}")
                self.assertEqual(decision.code, "execution_job_landing")
                self.assertEqual(set(decision.extra["landing_jobs"][str(self.repo.resolve())]),
                                 {first_job, self.job.name})

    def test_unqualified_receipts_do_not_authorize_landing(self):
        cases = [(self.request, "stage", "other"), (self.request, "repo", str(self.other)),
                 (self.request, "caller", "codex"), (self.request, "provider", "claude"),
                 (self.outcome, "returncode", 1),
                 (self.request, "item_id", "other"), (self.outcome, "harness_ok", False),
                 (self.outcome, "verification", [dict(returncode=1)]),
                 (self.harness, "verification", [dict(returncode=1)]),
                 (self.harness, "patch_sha256", "0" * 64),
                 (self.harness, "patch", str(self.base / "changes.patch"))]
        for record, key, value in cases:
            original = record[key]
            record[key] = value
            self.save()
            with self.subTest(key=key, value=value):
                self.assertEqual(self.shell(f"git apply {self.patch}").code, "routed_elsewhere")
                self.assertEqual(self.shell("git push origin fix").code, "routed_elsewhere")
            record[key] = original
        self.state_value = "running"
        self.save()
        self.assertEqual(self.shell(f"git apply {self.patch}").code, "routed_elsewhere")

    def test_landing_checks_live_stage_ownership_and_receipt_expiry(self):
        self.prepare_push()
        db = str(self.base / "capacity.sqlite3")
        router = StageRouter(db, clock=self.clock)
        router.observe_capacity(CapacityObservation(
            route="codex", observed_at=1000.0, fresh_until=5000.0,
            available=True, source="test"), trusted=True)
        router.register("item-1", "implement", allowed_routes=["codex"])
        router.assign("item-1", "implement", owner_id="claude-session",
                      lease_seconds=600, expected_revision=0)
        def live(now):
            return gate.judge("claude", "Bash", {"command": "git push origin fix"}, str(self.repo),
                              state_root=str(self.state), clock=lambda: now, capacity_db=db)
        self.assertEqual(live(1000).code, "execution_job_landing")
        self.assertNotEqual(live(1601).permission, "allow")
        self.assertNotEqual(live(4601).permission, "allow")

    def test_harness_symlink_cannot_borrow_another_jobs_patch(self):
        other_job = self.state / "execution-queue" / ("c" * 32)
        other_harness = other_job / "harness"
        other_harness.mkdir(parents=True)
        other_patch = other_harness / "changes.patch"
        other_patch.write_bytes(self.patch.read_bytes())
        link_job = self.state / "execution-queue" / ("d" * 32)
        link_job.mkdir()
        (link_job / "harness").symlink_to(other_harness, target_is_directory=True)
        (self.job / "receipt.json").unlink()
        self.job = link_job
        self.request["job_id"] = link_job.name
        self.harness["patch"] = str(link_job / "harness" / "changes.patch")
        self.save()
        self.assertEqual(self.shell(f"git apply {other_patch}").code, "routed_elsewhere")

    def test_edited_patch_and_capture_are_refused(self):
        self.patch.write_bytes(b"edited")
        self.assertEqual(self.shell(f"git apply {self.patch}").code, "routed_elsewhere")
        self.assertIn(self.job.name, self.shell("touch app.py").reason)
        self.save()
        (self.job / "harness.stdout").write_bytes(b"forged")
        self.assertEqual(self.shell("git push origin fix").code, "routed_elsewhere")

    def test_patch_operands_are_reads_but_real_state_writes_stay_protected(self):
        for verb in ("apply", "am"):
            for check in ("", "--check "):
                command = f"git checkout -b fix origin/main && git {verb} {check}{self.patch}"
                self.assertIsNotNone(gate._shell_write_targets(command, str(self.repo)))
                self.assertNotEqual(self.shell(command).code, "gate_state_protected")
        for command in (f"cp x {self.state}/x", f"echo x > {self.state}/x",
                        f"git checkout -- {self.state}/x"):
            self.assertEqual(self.shell(command).code, "gate_state_protected")
        for redirect in ("2>/dev/null", ">/dev/null"):
            command = f"grep accepted {self.patch} {redirect}"
            self.assertEqual(gate._shell_write_targets(command, str(self.repo)), [])
            self.assertEqual(self.shell(command).permission, "allow")
