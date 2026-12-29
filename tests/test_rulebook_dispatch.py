"""Run the queue and execution/review harnesses through to fake providers."""
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_codex_task import requires_confinement
from test_gemini_execution import FAKE_AGY_SCRIPT, _git, _init_repo
from agent_bridge import config, send_binding
from agent_bridge.backends import gemini_backend
from agent_bridge.execution import aider_task, codex_review, codex_task, gemini_task, job_source
from agent_bridge.orchestration import autoroute, mcp
from agent_bridge.orchestration.execution_queue import (
    ExecutionQueue, Harnesses, SubprocessHarnessExecutor, reserve_nothing,
)
from agent_bridge.rulebook import attach, cli, init
from agent_bridge.random_id import random_hex_id
import building_host  # noqa: E402

setUpModule = building_host.available


FAKE_PROVIDER = r'''#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
if "--version" in args:
    print("codex-cli 0.147.0" if "codex" in sys.argv[0] else "1.0.0")
elif args[:2] == ["login", "status"]:
    print("Logged in using ChatGPT")
elif "auth" in args:
    print('{"loggedIn":true,"authMethod":"claude.ai","subscriptionType":"team"}')
else:
    if "--message-file" in args:
        data = Path(args[args.index("--message-file") + 1]).read_bytes()
    else:
        data = sys.stdin.buffer.read()
    Path(__file__).with_name("observed.json").write_bytes(data)
    review = "--output-schema" in args
    if not review:
        Path("app.py").write_text("value = 2\n")
    if "--output-last-message" in args:
        output = '{"verdict":"approve","findings":[]}' if review else "BRIDGE-STATUS: complete\n"
        Path(args[args.index("--output-last-message") + 1]).write_text(output)
        print('{"type":"thread.started","thread_id":"fixture"}')
        print('{"type":"turn.completed"}')
    elif "-p" in args:
        print('{"result":"done","is_error":false}')
'''


# The queue starts a fresh interpreter. Substitute host-only services there,
# keeping the lane's main(), dispatch reader and provider I/O intact.
OFFLINE_HARNESS = '''
from pathlib import Path
from types import SimpleNamespace
import secrets
import sys

sys.path.insert(0, {src!r})
from agent_bridge.execution import {provider}_task as lane, hostenv

lane._require_confinement = lambda *a, **kw: hostenv.LINUX_CONFINEMENT
lane._sandboxed = lambda *a, **kw: SimpleNamespace(
    returncode=0, stdout=b"", stderr=b"", sandbox_backend="mocked",
    sandbox_profile_sha256="a"*64, duration_seconds=0.01)
if {real_verify!r}:
    def fixture_verify(command, tree, scratch, env, timeout, backend, **kwargs):
        assert command == ["git", "diff", "--check"]
        result = lane._run([str(lane._git_bin()), *command[1:]], cwd=tree, env=env, timeout=timeout)
        result.sandbox_backend = "mocked"
        result.sandbox_profile_sha256 = None
        result.duration_seconds = 0.01
        return result
    lane._sandboxed = fixture_verify
if {provider!r} == "codex":
    lane.codex_promotion.account_home = Path.home
elif {provider!r} == "aider":
    lane.platform.system = lambda: "Darwin"
    lane.keychain_key = lambda: "synthetic-key"
    lane.request = lambda *a, **kw: (403, b"data region restriction")
    lane.usage = lambda key: 0
    run = lane._run
    def run_fixture(argv, **kwargs):
        if argv[0] == hostenv.SANDBOX_EXEC:
            assert argv[3] == {fake!r}
            argv = argv[3:]
        return run(argv, **kwargs)
    lane._run = run_fixture
id_draws = iter(("1234567890" + "a" * 22, "cd" * 16, "1234567890" + "a" * 22, "ab" * 16))
name_draws = iter(("1234567890" + "a" * 6, "ef" * 8))
original_draw = secrets.token_hex
def draw(n):
    if n == 16:
        return next(id_draws, None) or original_draw(n)
    if n == 8:
        return next(name_draws, None) or original_draw(n)
    return original_draw(n)
secrets.token_hex = draw
if len(sys.argv) > 1 and sys.argv[1] == "run":
    from agent_bridge.execution import {provider}_review as review_lane
    raise SystemExit(review_lane.main())
raise SystemExit(lane.main())
'''


@unittest.skipUnless(os.name == "posix", "POSIX subprocess harnesses")
class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.base = _init_repo(self.root)
        (self.repo / "app.py").write_text("edited\n")
        _git(self.repo, "commit", "-qam", "change")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        self.brief = self.root / "brief.md"
        self.raw = "Check café.\r\n".encode()
        self.brief.write_bytes(self.raw)
        self.payload = self.root / "observed.json"
        self.rules = self.root / "rules"
        init.initialize(self.rules)
        self.enterContext(patch.object(attach, "_scan_cache", {}))
        self.overlay = self.root / "config.json"
        self.enterContext(patch.dict(os.environ, {config.CONFIG_ENV: str(self.overlay), "HOME": str(self.root)}))

    def configure_lane(self, provider, *, real_verify=False):
        self.provider = provider
        lane = Path(gemini_task.__file__).resolve()
        fake = self.root / provider
        store = None
        if provider == "gemini":
            fake.write_text(FAKE_AGY_SCRIPT.replace(
                "raw_in = sys.stdin.read()",
                "agent_prefix = 'agent-bridge-rev-' if '--json-schema' in argv else 'agent-bridge-exec-'\n"
                "assert argv[argv.index('--agent') + 1] == agent_prefix + 'ef' * 8\n"
                f"raw_in = sys.stdin.read()\nwith open({str(self.payload)!r}, 'w') as f: f.write(raw_in)"))
        else:
            fake.write_text(FAKE_PROVIDER)
            if provider == "claude":
                store = self.root / ".agent-bridge" / "claude-home"
                store.mkdir(mode=0o700, parents=True)
            elif provider == "aider":
                self.raw = b'AIDER_FILES: ["app.py"]\n' + self.raw
                self.brief.write_bytes(self.raw)
        fake.chmod(0o700)
        src = lane.parents[2]
        lane = self.root / "offline_harness.py"
        lane.write_text(OFFLINE_HARNESS.format(src=str(src), provider=provider,
                                               fake=str(fake), real_verify=real_verify))
        executor = SubprocessHarnessExecutor(Harnesses(
            python=Path(sys.executable), codex=lane, claude=lane, aider=lane, gemini=lane, codex_review=lane,
            claude_config_dir=store, gemini_review=lane,
            provider_executable=lambda _: str(fake)))
        self.queue = ExecutionQueue(self.root / "queue", executor, model_reserved=reserve_nothing,
                                    state_root=str(self.root))

    def test_linked_checkout_dispatch_pins_and_verifies_its_own_base(self):
        self.configure_lane("codex", real_verify=True)
        linked = self.root / "linked"
        _git(self.repo, "worktree", "add", "--quiet", "--detach", str(linked))
        (linked / "app.py").write_text("linked base\n", encoding="utf-8")
        _git(linked, "commit", "-qam", "linked base")
        linked_base = _git(linked, "rev-parse", "HEAD")
        self.assertNotEqual(linked_base, _git(self.repo, "rev-parse", "HEAD"))
        registrations = _git(self.repo, "worktree", "list", "--porcelain")
        self.overlay.write_text(json.dumps({"rulebook": {}}), encoding="utf-8")
        path = Path(autoroute.policy_path(str(self.root)))
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"version": 1, "repos": {
            str(self.repo): {"classification": "synthetic", "allowed_routes": ["codex"]},
        }}), encoding="utf-8")
        stage = {"state": "owned", "owner_id": "owner", "revision": 1,
                 "owner_route": "codex", "item_id": "worktree", "stage": "implement"}
        router = SimpleNamespace(get=lambda *_: stage, require_execution_presence=lambda _: None,
                                 require_live_execution_binding=lambda *_, **__: stage,
                                 clock=lambda: 100.0)
        local = SimpleNamespace(allowed_task_types=(), backend_id="fixture")
        tools = mcp.build_tools("claude", router, local, None, execution=self.queue, state_root=str(self.root))
        job = tools["execution_dispatch"]["handler"]({
            "provider": "codex", "repo": str(linked), "brief": str(self.brief), "base": "HEAD",
            "model": "pro", "effort": "medium", "item_id": "worktree", "stage": "implement",
            "owner_id": "owner", "stage_revision": 1, "verify_argv": [["git", "diff", "--check"]],
        })
        self.assertTrue(job["ok"], job)
        directory = self.queue.root / job["job_id"]
        request = json.loads((directory / "request.json").read_bytes())
        self.assertEqual(request["repo"], str(linked))
        self.assertEqual(request["base_commit"], linked_base)
        manifest = json.loads((directory / "job-source-manifest.json").read_bytes())
        self.assertEqual(manifest["commit"], linked_base)
        self.assertEqual(job_source.verify_job_source(directory, manifest), [])

        self.queue.run_once("worker")
        result = self.queue.result(job["job_id"])
        self.assertEqual(result["state"], "complete", result)
        receipt = json.loads(next((directory / "harness").glob("*/receipt.json")).read_bytes())
        self.assertTrue(receipt["source_integrity_match"])
        self.assertEqual(receipt["job_source_checks"][-1], {"checkpoint": "after_cleanup", "reasons": []})
        self.assertEqual([check["returncode"] for check in receipt["verification"]], [0])
        patch = Path(result["patch"]["path"])
        self.assertIn("-linked base", patch.read_text(encoding="utf-8"))
        _git(linked, "apply", "--check", str(patch))
        for kind in ("generation", "verification"):
            self.assertTrue(receipt["cleanup"][f"{kind}_removed"])
            self.assertFalse(Path(receipt["cleanup"][f"{kind}_worktree"]).exists())
        self.assertEqual(_git(self.repo, "worktree", "list", "--porcelain"), registrations)
        self.assertEqual(_git(linked, "status", "--porcelain"), "")

    def dispatch(self, kind, settings):
        self.overlay.write_text(json.dumps({"rulebook": settings}))
        self.payload.unlink(missing_ok=True)
        caller = "claude" if self.provider == "codex" else "codex"
        args = dict(
            provider=self.provider, repo=str(self.repo),
            brief=str(self.brief), base=self.base,
            model=aider_task.DEFAULT_MODEL if self.provider == "aider" else "pro", effort="medium",
            item_id="sample", stage=kind, owner_id="owner", stage_revision=1)
        if kind == "review":
            policy = Path(autoroute.policy_path(str(self.root)))
            policy.parent.mkdir(parents=True, exist_ok=True)
            policy.write_text(json.dumps({"version": 1, "repos": {
                str(self.repo): {"classification": "synthetic", "allowed_routes": [self.provider],
                                 "mechanical_ok": False}}}))
            stage = {"state": "owned", "owner_id": "owner", "revision": 1,
                     "owner_route": self.provider, "author_route": caller}
            router = SimpleNamespace(get=lambda item, stage_name: stage,
                                     require_live_execution_binding=lambda *args, **kwargs: stage)
            local = SimpleNamespace(allowed_task_types=(), backend_id="fixture")
            tools = mcp.build_tools(caller, router, local, None, execution=self.queue, state_root=str(self.root))
            # Seed a rejected draw in the non-pinned (review) queue branch.
            queue_id = random_hex_id(32)
            with patch("secrets.token_hex", side_effect=["1234567890" + "a" * 22, queue_id]):
                job = tools["review_dispatch"]["handler"]({**args, "head": self.head})
            self.assertEqual(job.get("job_id"), queue_id, job)
            self.assertTrue(job["ok"], job)
        else:
            job = self.queue.submit(
                **args, caller=caller, kind=kind, classification="synthetic", check_active_sessions=False,
                verify_argv=[["git", "diff", "--check"]] if self.provider in {"claude", "aider"} else [])
        directory = self.queue.root / job["job_id"]
        self.queue.run_once("worker")
        result = self.queue.result(job["job_id"])
        self.assertEqual(result["state"], "complete", result)
        self.assertEqual(self.brief.read_bytes(), self.raw)
        digest = hashlib.sha256(self.raw).hexdigest()
        self.assertEqual(json.loads((directory / "request.json").read_bytes())["brief_sha256"], digest)
        receipt_path = next((directory / "harness").glob("*/receipt.json"))
        self.assertEqual(receipt_path.parent.name, ("review-" if kind == "review" else "") + "cd" * 16)
        receipt = json.loads(receipt_path.read_bytes())
        if result['rulebook']['offered']:
            self.assertEqual(receipt['rulebook'], {'attached': True})
        else:
            self.assertNotIn('rulebook', receipt)
        self.assertEqual(receipt["brief_sha256"], digest)
        wire = self.payload.read_bytes()
        if self.provider == "codex" and kind == "review":
            self.assertEqual(receipt["prompt_sha256"], hashlib.sha256(wire).hexdigest())
            if not settings:
                review = codex_review.compute_range(self.repo, self.base, self.head)
                with patch("secrets.token_hex", return_value="ab" * codex_review.DIFF_TOKEN_BYTES):
                    self.assertEqual(wire, codex_review.build_prompt(self.raw.decode(), review))
            return wire, result["rulebook"]
        if self.provider != "gemini":
            if not settings:
                original = self.raw if self.provider == "aider" else b"TASK BRIEF\n\n" + self.raw
                if self.provider == "codex":
                    original += codex_task.STATUS_INSTRUCTION.encode()
                self.assertEqual(wire, original)
            return wire, result["rulebook"]
        prompt = json.loads(wire)["message"]["content"]
        self.assertIn(self.raw.decode(), prompt)
        if not settings:
            if kind == "review":
                token = re.search(rf"UNTRUSTED_DIFF_([0-9a-f]{{{2 * codex_review.DIFF_TOKEN_BYTES}}})", prompt)[1]
                self.assertEqual(token, "ab" * codex_review.DIFF_TOKEN_BYTES)
                review = codex_review.compute_range(self.repo, self.base, self.head)
                with patch("secrets.token_hex", return_value=token):
                    original = codex_review.build_prompt(self.raw.decode(), review).decode()
            else:
                original = (
                    f"Current execution worktree: {receipt_path.parent / 'generation-worktree'}\n"
                    "This is the allowed root for this turn, including a resumed conversation. "
                    "Use this path instead of any workspace path from earlier turns.\n\n"
                    f"TASK BRIEF\n\n{self.raw.decode()}\n\n"
                    "Instructions: Read, edit, delete, list and search only inside the current worktree "
                    "using the file tools. Command execution is unavailable because the native "
                    "tool cannot guarantee the required confinement. "
                    "Do not use shell commands, web search, or subagents." + codex_task.STATUS_INSTRUCTION
                )
            self.assertEqual(wire, gemini_backend.stdin_message(original).encode())
        # The worktree and untrusted diff delimiter are unique per run.
        if kind == "execution":
            self.assertEqual(receipt["stdin_payload_sha256"], hashlib.sha256(wire).hexdigest())
            prompt = re.sub(r"^Current execution worktree: [^\n]+", "WORKTREE", prompt)
        else:
            self.assertEqual(receipt["prompt_sha256"], hashlib.sha256(prompt.encode()).hexdigest())
            prompt = re.sub(r"UNTRUSTED_DIFF_[0-9a-f]{32}", "DELIMITER", prompt)
        return prompt.encode(), result["rulebook"]

    def exercise(self, kind, provider="gemini"):
        self.configure_lane(provider)
        baseline, unset = self.dispatch(kind, {})
        self.assertNotIn(b"[BEGIN RULES]", baseline)
        self.assertEqual(unset["rulebook_status"], "unset")
        self.assertFalse(unset["offered"])
        settings = {"path": str(self.rules)}
        payload, oversized = self.dispatch(kind, {**settings, "max_brief_bytes": 100})
        self.assertEqual(payload, baseline)
        self.assertEqual(oversized["rulebook_status"], "oversized")
        self.assertFalse(oversized["offered"])
        with patch.object(send_binding, "identifier_classes", wraps=send_binding.identifier_classes) as scan:
            payload, evidence = self.dispatch(kind, settings)
            count = scan.call_count
            start = payload.index(b"## Team rules\n[BEGIN RULES]\n")
            end = payload.index(b"[END RULES]\n\n") + len(b"[END RULES]\n\n")
            self.assertEqual(payload[:start] + payload[end:], baseline)
            self.assertTrue(evidence["offered"])
            self.assertNotIn("attached", evidence)
            self.assertEqual(evidence["byte_length"], end - start)
            self.assertEqual(evidence["scan_result"], [])
            self.assertEqual(evidence["manifest_version"], "1")
            self.assertEqual(set(evidence["file_hashes"]), set(init.ALWAYS))
            for name, digest in evidence["file_hashes"].items():
                raw = (self.rules / name).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
                self.assertIn(raw, payload[start:end])
            policy = self.rules / "TEAM-POLICY.md"
            policy.write_text("Version: 1\nperson@example.com\n")
            payload, broken = self.dispatch(kind, settings)
            self.assertEqual(payload, baseline)
            self.assertIn("hash mismatch", broken["rulebook_status"])
            self.assertFalse(broken["offered"])
            cli.refresh(self.rules)
            payload, flagged = self.dispatch(kind, settings)
            self.assertEqual(payload, baseline)
            self.assertGreater(scan.call_count, count)
            self.assertNotEqual(flagged["scan_cache_key"], evidence["scan_cache_key"])
            self.assertEqual(flagged["rulebook_status"], "scan_flagged")
            self.assertEqual(flagged["scan_result"], ["email"])
            self.assertNotIn("person@example.com", json.dumps(flagged))
            self.assertFalse(flagged["offered"])
            self.assertEqual(flagged["byte_length"], 0)

    def test_execution(self):
        requires_confinement(self)
        self.exercise("execution")

    def test_codex_execution(self):
        self.exercise("execution", "codex")

    def test_claude_execution(self):
        self.exercise("execution", "claude")

    def test_aider_execution(self):
        self.exercise("execution", "aider")

    def test_review(self):
        self.exercise("review")

    def test_codex_review(self):
        self.exercise("review", "codex")
