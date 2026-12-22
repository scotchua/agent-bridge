"""Spec regressions for patch reads and durable completed-job landing."""
import hashlib
import json
import os
import shlex
import subprocess
from unittest import mock

from git_fixture import git_env, make_git_repo

from test_delegation_gate import GateCase, owned_stage
from agent_bridge.capacity_router import CapacityObservation, StageRouter
from agent_bridge.orchestration import gate, landing


class CompletedLandingTests(GateCase):
    COMPLETE_ID = "a" * 32

    def setUp(self):
        super().setUp()
        make_git_repo(self.repo)
        self.receipt(owner_route="codex")
        self.job = self.state / "execution-queue" / self.COMPLETE_ID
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

    def save(self, finished_at=1):
        capture = json.dumps(self.harness).encode() + b"\n"
        (self.job / "harness.stdout").write_bytes(capture)
        self.outcome["stdout_sha256"] = hashlib.sha256(capture).hexdigest()
        (self.job / "request.json").write_text(json.dumps(self.request))
        (self.job / "receipt.json").write_text(json.dumps(dict(
            job_id=self.job.name, state=self.state_value, finished_at=finished_at, harness=self.outcome)))

    def shell(self, command, cwd=None):
        return gate.judge("claude", "Bash", {"command": command}, str(cwd or self.repo),
                          state_root=str(self.state), clock=self.clock, protected=(str(self.state),))

    def matching_job(self, job_id, submitted_at):
        job = self.state / "execution-queue" / job_id
        job.mkdir()
        request = dict(self.request, job_id=job_id, submitted_at=submitted_at)
        (job / "request.json").write_text(json.dumps(request))
        return job

    def test_newer_job_supersedes_only_when_terminal_and_not_cancelled(self):
        newer = self.matching_job("c" * 32, submitted_at=2)
        self.assertEqual(self.shell(f"git apply {self.patch}").code, "execution_job_landing")
        for state, finished, supersedes in (
                ("failed", 3, True), ("blocked", 3, True), ("cancelled", 3, False),
                ("queued", 3, False), ("running", 3, False), ("failed", 0, False)):
            with self.subTest(state=state, finished=finished):
                receipt = dict(job_id=newer.name, state=state, finished_at=finished)
                (newer / "receipt.json").write_text(json.dumps(receipt))
                decision = self.shell(f"git apply {self.patch}")
                if supersedes:
                    self.assertEqual(decision.code, "routed_elsewhere")
                    self.assertIn(newer.name, decision.reason)
                else:
                    self.assertEqual(decision.code, "execution_job_landing")

    def test_tied_finish_times_choose_descending_job_id(self):
        lower, higher = "9" * 32, "b" * 32
        self.assertLess(lower, self.COMPLETE_ID)
        self.assertLess(self.COMPLETE_ID, higher)
        for job_id, winner in ((lower, self.COMPLETE_ID), (higher, higher)):
            with self.subTest(job_id=job_id):
                other = self.matching_job(job_id, submitted_at=0)
                receipt = dict(job_id=job_id, state="failed", finished_at=1)
                (other / "receipt.json").write_text(json.dumps(receipt))
                decision = self.shell(f"git apply {self.patch}")
                if winner == self.COMPLETE_ID:
                    self.assertEqual(decision.code, "execution_job_landing")
                else:
                    self.assertEqual(decision.code, "routed_elsewhere")
                    self.assertIn(winner, decision.reason)

    def test_digest_cache_and_same_size_rewrite(self):
        landing._DIGEST_CACHE.clear()
        original = landing._patch_digest(str(self.patch))
        with mock.patch.object(landing.hashlib, "sha256", side_effect=AssertionError("rehash")):
            self.assertEqual(landing._patch_digest(str(self.patch)), original)
        data = self.patch.read_bytes()
        self.patch.write_bytes(b"x" * len(data))
        self.assertEqual(landing._patch_digest(str(self.patch)), hashlib.sha256(b"x" * len(data)).hexdigest())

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
            self.assertIn(self.harness["patch_sha256"], decision.reason)
            self.assertIn("git apply", decision.reason)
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

    def test_only_latest_completed_revision_can_land_under_the_current_receipt(self):
        first_patch = self.patch
        self.job = self.state / "execution-queue" / ("c" * 32)
        self.patch = self.job / "harness" / ("d" * 32) / "changes.patch"
        self.patch.parent.mkdir(parents=True)
        self.patch.write_bytes(b"second verified patch\n")
        self.request.update(job_id=self.job.name, stage_revision=2, owner_id="second-session")
        self.harness.update(patch=str(self.patch),
                            patch_sha256=hashlib.sha256(self.patch.read_bytes()).hexdigest())
        self.save(finished_at=2)
        self.receipt(owner_route="codex", revision=2, owner_id="second-session")
        decision = self.shell(f"git apply {first_patch}")
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertIn(self.job.name, decision.reason)
        self.assertIn(str(self.patch), decision.reason)
        decision = self.shell(f"git apply {self.patch}")
        self.assertEqual(decision.code, "execution_job_landing")
        self.assertEqual(decision.extra["landing_jobs"][str(self.repo.resolve())], [self.job.name])

    def three_completions(self):
        newest = self.patch.read_bytes()
        paths = []
        for name, finished in (("f", 10), ("a", 20), ("e", 30)):
            self.job = self.state / "execution-queue" / (name * 32)
            self.patch = self.job / "harness" / "changes.patch"
            self.patch.parent.mkdir(parents=True, exist_ok=True)
            self.patch.write_bytes(newest if finished == 30 else newest.replace(b"+landed", b"+old"))
            self.request["job_id"] = self.job.name
            self.harness.update(patch=str(self.patch),
                                patch_sha256=hashlib.sha256(self.patch.read_bytes()).hexdigest())
            self.save(finished_at=finished)
            paths.append(self.patch)
        return paths

    def test_completion_time_takes_precedence_over_job_name(self):
        paths = self.three_completions()
        for patch in paths[:-1]:
            decision = self.shell(f"git apply {patch}")
            self.assertEqual(decision.code, "routed_elsewhere")
            self.assertIn(self.job.name, decision.reason)
            self.assertIn(str(self.patch), decision.reason)
        self.assertEqual(self.shell(f"git apply {paths[-1]}").code, "execution_job_landing")
        self.patch.write_bytes(b"tampered")
        self.assertEqual(self.shell(f"git apply {paths[-2]}").code, "routed_elsewhere")

    def test_missing_finish_time_uses_submission_time(self):
        _, second, newest = self.three_completions()
        receipt_path = second.parents[1] / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        del receipt["finished_at"]
        receipt["submitted_at"] = 40
        receipt_path.write_text(json.dumps(receipt))
        self.assertEqual(self.shell(f"git apply {newest}").code, "routed_elsewhere")
        self.assertEqual(self.shell(f"git apply {second}").code, "execution_job_landing")

    def test_corrupt_newer_receipt_blocks_older_completion(self):
        self.request["submitted_at"] = 1
        self.save(finished_at=10)
        newer = self.matching_job("9" * 32, submitted_at=5)
        (newer / "receipt.json").write_text("{")
        decision = self.shell(f"git apply {self.patch}")
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertIn(newer.name, decision.reason)
        self.assertIn("evidence is invalid", decision.reason)
        (newer / "request.json").write_text(json.dumps(dict(self.request, job_id=newer.name, submitted_at=0)))
        self.assertEqual(self.shell(f"git apply {self.patch}").code, "execution_job_landing")
        request = dict(self.request, job_id=newer.name)
        del request["submitted_at"]
        (newer / "request.json").write_text(json.dumps(request))
        decision = self.shell(f"git apply {self.patch}")
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertIn(newer.name, decision.reason)
        (newer / "request.json").write_text(json.dumps(dict(self.request, job_id=newer.name, submitted_at=0)))
        del self.request["submitted_at"]
        self.save(finished_at=10)
        decision = self.shell(f"git apply {self.patch}")
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertIn(newer.name, decision.reason)

    def test_malformed_newer_receipt_blocks_older_completion(self):
        _, older, newest = self.three_completions()
        self.request["submitted_at"] = 25
        self.save(finished_at=30)
        path = self.job / "receipt.json"
        complete = json.loads(path.read_text())
        del complete["finished_at"]
        for receipt in ([], {}, dict(complete, state=[], finished_at=30), complete,
                        dict(complete, finished_at=True, submitted_at=float("nan")),
                        dict(complete, job_id=self.COMPLETE_ID, finished_at=30)):
            with self.subTest(receipt=receipt):
                path.write_text(json.dumps(receipt))
                for patch in (older, newest):
                    decision = self.shell(f"git apply {patch}")
                    self.assertEqual(decision.code, "routed_elsewhere")
                    self.assertIn(self.job.name, decision.reason)
                    self.assertIn("evidence is invalid", decision.reason)

    def test_damaged_newer_completion_names_invalid_evidence(self):
        _, old, _ = self.three_completions()
        (self.job / "harness.stdout").write_text("damaged")
        decision = self.shell(f"git apply {old}")
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertIn(self.job.name, decision.reason)
        self.assertIn("evidence is invalid", decision.reason)

    def test_landing_in_new_then_registered_worktree(self):
        _, old, newest = self.three_completions()
        copy = self.base / "landing.patch"
        command = shlex.join(["cp", str(newest), str(copy)])
        self.assertTrue(self.shell(command).allowed)
        subprocess.run(shlex.split(command), cwd=self.repo, check=True)
        digest = hashlib.sha256(copy.read_bytes()).hexdigest()
        self.assertIn(f"SHA-256 {digest}", self.shell("touch other.txt").reason)
        linked = self.base / "checkout"
        remote = self.base / "remote.git"
        self.git("init", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        create = f"git worktree add -b fix {linked} HEAD"
        prefix = f"git -C {linked}"
        apply = f"{prefix} apply {copy}"
        self.assertEqual(self.shell(f"{create} && {prefix} apply {old}").code, "routed_elsewhere")
        self.assertEqual(self.shell(f"{create} && {apply}").code, "execution_job_landing")
        self.assertFalse(landing.permits(apply, str(self.repo), str(self.repo),
                                         [(self.job.name, str(newest))]))
        self.git("worktree", "add", "-b", "fix", str(linked), "HEAD")
        self.assertEqual(self.shell(f"git apply {old}", linked).code, "routed_elsewhere")
        self.assertEqual(self.shell("git commit -m early", linked).code, "routed_elsewhere")
        for args in (("apply", str(copy)), ("add", "tracked.txt"),
                     ("commit", "-m", "result"), ("push", "-u", "origin", "fix")):
            for cwd, command in ((linked, shlex.join(["git", *args])),
                                 (self.repo, shlex.join(["git", "-C", str(linked), *args]))):
                decision = self.shell(command, cwd)
                self.assertEqual(decision.code, "execution_job_landing", decision)
                self.assertEqual(decision.extra["landing_jobs"], {str(self.repo.resolve()): [self.job.name]})
            self.git("-C", str(linked), *args)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/fix").split()[0],
                         self.git("-C", str(linked), "rev-parse", "HEAD").strip())

    def test_worktree_creation_is_literal_and_branch_limited(self):
        head = self.repo / ".git" / "refs" / "remotes" / "upstream" / "HEAD"
        head.parent.mkdir(parents=True)
        head.write_text("ref: refs/remotes/upstream/stable\n")
        target = self.base / "checkout"
        for args in (f"{target}", f"{target} HEAD", f"-b fix {target} main"):
            self.assertEqual(self.shell(f"git worktree add {args}").code, "execution_job_landing")
        for args in (f"--force {target}", f"-B fix {target}", f"{target} --detach",
                     f"-b fix {target} HEAD --lock", f"-b main {target}", f"-b master {target}",
                     f"-b stable {target}", f"{target} main", f"{self.base}/stable",
                     f"-b STABLE {target}", f"{self.base}/Main", f"{self.base}/MASTER",
                     f"{self.repo}/.git/new", f"{self.base}/.GiT/new", f"{self.base}/a~b",
                     f"{target} > log", f"{target} 2>&1", f"{target} ; git add .",
                     f"{self.state}/checkout"):
            with self.subTest(args=args):
                self.assertEqual(self.shell(f"git worktree add {args}").permission, "deny")

    def test_shared_landing_does_not_override_a_checkout_receipt(self):
        linked = self.base / "checkout"
        self.git("worktree", "add", "-b", "fix", str(linked))
        gate.record_decision(str(self.state), caller="claude", repo=str(linked),
                             stage_record=owned_stage(item_id="other", owner_route="codex"),
                             reason="separate work", ttl_seconds=3600, clock=self.clock)
        decision = self.shell(f"git apply {self.patch}", linked)
        self.assertEqual(decision.code, "routed_elsewhere")
        self.assertEqual(decision.receipt["item_id"], "other")

    def test_unrelated_worktree_and_copied_marker_do_not_qualify(self):
        make_git_repo(self.other)
        foreign = self.base / "foreign"
        self.git("-C", str(self.other), "worktree", "add", "-b", "foreign", str(foreign))
        linked = self.base / "linked"
        self.git("worktree", "add", "-b", "fix", str(linked))
        copy = self.base / "copy"
        copy.mkdir()
        (copy / ".git").write_bytes((linked / ".git").read_bytes())
        for target in (foreign, copy):
            command = f"git -C {target} apply {self.patch}"
            self.assertFalse(landing.permits(command, str(self.repo), str(self.repo),
                                             [(self.job.name, str(self.patch))]))
            self.assertEqual(self.shell(command).permission, "deny")

    def test_unqualified_receipts_do_not_authorize_landing(self):
        cases = [(self.request, "stage", "other"), (self.request, "repo", str(self.other)),
                 (self.request, "caller", "codex"), (self.request, "provider", "claude"),
                 (self.outcome, "returncode", 1), (self.outcome, "returncode", False),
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

    def test_apply_rejects_extra_options_and_directory_expansion(self):
        for option in ("--index", "--directory=x", "-p0", "--reject", "--unsafe-paths",
                       "--check --check"):
            with self.subTest(option=option):
                self.assertFalse(self.shell(f"git apply {option} {self.patch}").allowed)
        for prefix in ("cd ~ && git", "cd 'a*' && git", "git -C '*'", "cd ./~ && git",
                       "git -C ./~"):
            with self.subTest(prefix=prefix):
                self.assertFalse(self.shell(f"{prefix} apply {self.patch}").allowed)
                # Even when a final absolute -C would select the right repository.
                command = f"{prefix} -C {self.repo} apply {self.patch}"
                self.assertFalse(landing.permits(command, str(self.repo), str(self.repo),
                                                 [(self.job.name, str(self.patch))]))

    def test_worktree_uses_spelled_basename_and_avoids_bare_git_dirs(self):
        target = self.base / "Main"
        empty = self.base / "empty"
        empty.mkdir()
        target.symlink_to(empty, target_is_directory=True)
        bare = self.base / "other-admin"
        self.git("init", "--bare", str(bare))
        for path in (f"{target}/", f"{bare}/objects/new"):
            with self.subTest(path=path):
                self.assertFalse(self.shell(f"git worktree add {path}").allowed)

    def test_push_rejects_case_variants_with_an_otherwise_matching_tip(self):
        self.prepare_push()
        head = self.repo / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        head.parent.mkdir(parents=True)
        head.write_text("ref: refs/remotes/origin/stable\n")
        for branch in ("Main", "MASTER", "Stable"):
            with self.subTest(branch=branch):
                self.git("branch", "-M", branch)
                self.assertTrue(landing._matches_patch(str(self.repo), {str(self.patch)}, branch))
                self.assertEqual(self.shell(f"git push origin {branch}").code, "routed_elsewhere")

    def test_casefold_collision_with_local_branch(self):
        self.prepare_push("feature")
        self.git("tag", "feature")
        self.git("pack-refs", "--all")
        self.assertFalse(self.shell("git worktree add -b FEATURE ../new").allowed)
        self.git("switch", "-c", "FEATURE")
        self.assertEqual(self.shell("git push origin FEATURE").code, "routed_elsewhere")

    def test_corrupt_patch_message_does_not_advise_landing(self):
        _, older, newest = self.three_completions()
        newest.unlink()
        for damage in ("missing", "mismatch"):
            with self.subTest(damage=damage):
                if damage == "mismatch":
                    newest.write_bytes(b"damaged")
                decision = self.shell(f"git apply {older}")
                self.assertEqual(decision.code, "routed_elsewhere")
                self.assertIn(self.job.name, decision.reason)
                self.assertIn("failed verification", decision.reason)
                self.assertNotIn("git apply", decision.reason)
                self.assertNotIn("SHA-256", decision.reason)

    def test_protected_registered_worktree_base(self):
        linked = self.state / "linked"
        self.git("worktree", "add", "-b", "protected-branch", str(linked))
        self.assertTrue(gate._linked_worktree_of(str(linked), str(self.repo)))
        for cwd, prefix in ((linked, "git"), (self.repo, f"git -C {linked}"),
                            (self.repo, f"cd {linked} && git")):
            with self.subTest(prefix=prefix):
                self.assertFalse(landing.permits(
                    f"{prefix} apply {self.patch}", str(cwd), str(self.repo),
                    [(self.job.name, str(self.patch))], protected=(str(self.state),)))

    def test_copy_identity_and_protected_queue(self):
        _, old, newest = self.three_completions()
        copy = self.base / "copy.patch"
        copy.write_bytes(newest.read_bytes())
        self.assertEqual(self.shell(f"git apply {copy}").code, "execution_job_landing")
        copy.write_bytes(newest.read_bytes().replace(b"+landed", b"+Landed"))
        self.assertEqual(self.shell(f"git apply {copy}").code, "routed_elsewhere")
        copy.write_bytes(old.read_bytes())
        self.assertEqual(self.shell(f"git apply {copy}").code, "routed_elsewhere")
        copy.unlink()
        copy.symlink_to(newest)
        self.assertNotEqual(self.shell(f"git apply {copy}").permission, "allow")
        for option in ("", "--check "):
            self.assertEqual(self.shell(f"git apply {option}{newest}").code, "execution_job_landing")
        for command in (f"cat x > {newest}", f"rm {newest}", f"cp x {newest}"):
            self.assertEqual(self.shell(command).code, "gate_state_protected")

    def test_only_the_queue_patch_can_be_applied_inside_protected_state(self):
        duplicate = self.state / "copy.patch"
        duplicate.write_bytes(self.patch.read_bytes())
        jobs = [(self.job.name, str(self.patch))]
        for source, allowed in ((self.patch, True), (duplicate, False)):
            self.assertEqual(landing.permits(f"git apply {source}", str(self.repo),
                                             str(self.repo), jobs), allowed)
        self.assertEqual(self.shell(f"git apply {duplicate}").code, "routed_elsewhere")
        self.assertFalse(self.shell(f"git add {self.patch}").allowed)
        self.assertEqual(self.shell(f"git apply {self.patch} > {self.patch}").code,
                         "gate_state_protected")
        self.patch.unlink()
        self.patch.symlink_to(duplicate)
        self.assertFalse(self.shell(f"git apply {duplicate}").allowed)

    def test_apply_requires_a_bounded_regular_file(self):
        copy = self.base / "copy.patch"
        with copy.open("wb") as handle:
            handle.truncate(64 * 1024 * 1024 + 1)
        self.assertEqual(self.shell(f"git apply {copy}").code, "routed_elsewhere")
        if hasattr(os, "mkfifo"):
            copy.unlink()
            os.mkfifo(copy)
            self.assertEqual(self.shell(f"git apply {copy}").code, "routed_elsewhere")
