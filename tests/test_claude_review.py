"""Offline checks for the exact-range Claude review CLI and its receipt."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from git_fixture import commit_all, git_env, head_commit, make_git_repo


EXECUTION = Path(__file__).resolve().parents[1] / "src" / "agent_bridge" / "execution"
APPROVAL = {"verdict": "approve", "findings": []}
FINDING = {
    "severity": "high",
    "file": "tracked.txt",
    "line": 1,
    "claim": "The expected marker is absent.",
    "failure_scenario": "The consumer cannot recognize the new marker.",
    "evidence": "The changed first line uses a different marker.",
}
FAKE_CLAUDE = r'''
import json
import os
from pathlib import Path
import sys

argv = sys.argv[1:]
control = Path(__file__).with_name("fixture.json")
mode = json.loads(control.read_text(encoding="utf-8"))["mode"]
log = Path(__file__).with_name("invocations.jsonl")
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(argv) + "\n")

if argv == ["--version"]:
    print("2.1.358 (Claude Code)")
    sys.exit(0)
if "auth" in argv and "status" in argv:
    if mode == "already_signed_out":
        print(json.dumps({"loggedIn": False}))
        sys.exit(1)
    auth = "api" if mode == "api_auth" else "claude.ai"
    print(json.dumps({"loggedIn": True, "authMethod": auth, "subscriptionType": "pro"}))
    sys.exit(0)

def flag(name):
    for index, value in enumerate(argv):
        if value == name:
            return argv[index + 1]
        if value.startswith(name + "="):
            return value.partition("=")[2]
    return None

prompt = sys.stdin.buffer.read()
Path(__file__).with_name("prompt.txt").write_bytes(prompt)
result = {"verdict": "approve", "findings": []}
if mode == "finding":
    result = {"verdict": "changes_required", "findings": __FINDING__}
if mode == "invalid":
    result = {"verdict": "maybe", "findings": []}
if mode == "empty":
    sys.exit(0)
envelope = {"type": "result", "subtype": "success", "is_error": mode in ("error", "limit", "signed_out"),
            "session_id": flag("--session-id"),
            "modelUsage": {"claude-sonnet-test": {"inputTokens": 500, "outputTokens": 16}},
            "num_turns": 1, "terminal_reason": "completed", "stop_reason": "end_turn"}
if mode == "terminal_failure":
    envelope["terminal_reason"] = "api_error"
if mode == "stopped_for_tool":
    envelope["stop_reason"] = "tool_use"
if mode != "missing":
    envelope["structured_output"] = result
if mode == "wrong_session":
    envelope["session_id"] = "another-session"
if mode == "competing_payloads":
    envelope["result"] = json.dumps({"verdict": "blocked", "findings": []})
if mode == "tool_attempt":
    envelope["permission_denials"] = [{"tool_name": "Read", "tool_use_id": "fixture"}]
if mode == "fallback":
    envelope.pop("structured_output")
    envelope["result"] = json.dumps(result)
forms = {"fenced": "```json\n%s\n```", "open_fence": "```json\n%s", "double_fence": "```json\n%s\n```\n```",
         "chatty": "Here is my review: %s", "chatty_nonzero": "Here is my review: %s"}
if mode in forms:
    envelope.pop("structured_output")
    envelope["result"] = forms[mode] % json.dumps(result)
if mode == "tilde_fence":
    envelope.pop("structured_output")
    envelope["result"] = "~~~json\n" + json.dumps(result) + "\n  ~~~"
if mode == "true_beside_one":
    low = {**__FINDING__[0], "severity": "low", "line": 1}
    envelope["structured_output"] = {"verdict": "approve", "findings": [low]}
    envelope["result"] = json.dumps({"verdict": "approve", "findings": [{**low, "line": True}]})
if mode == "login_as_answer":
    envelope.pop("structured_output")
    envelope["result"] = "Invalid bearer token. Open https://example.invalid/?code=secret-fixture"
if mode == "status_429":
    envelope.update(is_error=True, api_error_status=429, result="Request failed")
if mode == "nested_login":
    envelope = {"error": {"message": "Not logged in secret-fixture"}}
if mode in ("login_exit_zero", "answer_then_login"):
    print("Not logged in secret-fixture", file=sys.stderr)
    envelope["is_error"] = mode == "login_exit_zero"
if mode == "null_beside_approval":
    envelope["result"] = "```json\nnull\n```"
if mode in ("limit", "signed_out"):
    envelope.pop("structured_output")
    envelope["result"] = ("You've hit your limit, resets 3pm" if mode == "limit"
                          else "OAuth token has expired. Please run /login https://example.invalid/?code=secret-fixture")
if mode in ("plain_login", "stderr_login"):
    print("Not logged in. Please run /login secret-fixture", file=sys.stderr if mode == "stderr_login" else sys.stdout)
    sys.exit(1)
line = json.dumps(envelope)
if mode == "ambiguous":
    line += "\n" + line
if mode == "duplicate_key":
    line = '{"type":"result",' + line[1:]

Path(__file__).with_name("provider.json").write_text(json.dumps({
    "argv": argv,
    "cwd": str(Path.cwd()),
    "cwd_entries": sorted(p.name for p in Path.cwd().iterdir()),
    "config": os.environ.get("CLAUDE_CONFIG_DIR"),
    "paid_keys": [key for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                                 "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")
                  if key in os.environ],
}), encoding="utf-8")
Path(__file__).with_name("output.bin").write_bytes((line + "\n").encode("utf-8"))
print(line)
sys.exit(7 if mode in ("nonzero", "limit", "chatty_nonzero", "status_429", "answer_then_login", "login_as_answer") else 0)
'''


@unittest.skipUnless(os.name == "posix", "the review worker requires a POSIX host")
class ClaudeReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="claude-review-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = make_git_repo(self.root / "repository")
        self.base = head_commit(self.repo)
        tracked = self.repo / "tracked.txt"
        tracked.write_text("middle marker\n", encoding="utf-8")
        self.middle = commit_all(self.repo, "middle")
        tracked.write_text("committed marker\n", encoding="utf-8")
        (self.repo / "other.txt").write_text("second changed file\n", encoding="utf-8")
        self.head = commit_all(self.repo, "pinned review head")
        tracked.write_text("newer committed marker\n", encoding="utf-8")
        self.later = commit_all(self.repo, "after review head")
        self.dirty_path = self.repo / "uncommitted.txt"
        self.dirty_path.write_text("private working copy marker\n", encoding="utf-8")

        self.brief = self.root / "brief.md"
        self.brief.write_text("Check the synthetic marker contract.\n", encoding="utf-8")
        self.tasks = self.root / "jobs"
        self.dispositions = self.root / "dispositions.json"
        self.dispositions.write_text('{"dispositions":[]}', encoding="utf-8")
        self.test_home = self.root / "home"
        self.config = self.test_home / ".agent-bridge" / "claude-home"
        self.config.mkdir(mode=0o700, parents=True)
        self.operator = self.root / "operator-state"
        self.operator.mkdir()
        self.fake = self.root / "fake-claude"
        self.fake.write_text("#!/usr/bin/env python3\n" + FAKE_CLAUDE.replace(
            "__FINDING__", repr([FINDING])), encoding="utf-8")
        self.fake.chmod(0o700)
        self.mode = self.root / "fixture.json"
        self.log = self.root / "invocations.jsonl"
        self.prompt = self.root / "prompt.txt"
        self.provider = self.root / "provider.json"

    def git(self, *args: str) -> bytes:
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=git_env(), check=True, capture_output=True,
        ).stdout

    def cli(self, module: str, *args: str) -> tuple[int, dict]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.test_home),
            "TMPDIR": str(self.root),
            "AGENT_BRIDGE_DISABLE_CLAUDE_TOKEN": "1",
            "AGENT_BRIDGE_NO_DESKTOP_ALERTS": "1",
            "AGENT_BRIDGE_NO_AUTO_REQUALIFY": "1",
            "CODEX_JOB_RUNNER_STATE": str(self.operator),
            "ANTHROPIC_API_KEY": "synthetic-test-api-key",
            "ANTHROPIC_AUTH_TOKEN": "synthetic-test-auth-token",
            "ANTHROPIC_BASE_URL": "https://example.invalid",
            "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-test-oauth-token",
        }
        result = subprocess.run(
            [sys.executable, "-B", "-P", str(EXECUTION / module), *args],
            cwd=self.root, env=env, capture_output=True, text=True, encoding="utf-8",
            timeout=30,
        )
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        return result.returncode, json.loads(result.stdout)

    def review(self, mode: str, *, classification: str = "synthetic",
               author: str = "codex", extra: tuple[str, ...] = ()) -> tuple[int, dict]:
        self.mode.write_text(json.dumps({"mode": mode}), encoding="utf-8")
        return self.cli(
            "claude_review.py", "run", str(self.brief), "--repo", str(self.repo),
            "--base", self.base, "--head", self.head, "--classification", classification,
            "--author-provider", author, "--reviewer-provider", "claude",
            "--model", "sonnet", "--reasoning-effort", "high", "--tasks-dir", str(self.tasks),
            "--claude-bin", str(self.fake), "--claude-config-dir", str(self.config), *extra,
        )

    def verify(self, receipt: Path, *, head: str | None = None,
               base: str | None = None) -> tuple[int, dict]:
        return self.cli(
            "codex_review.py", "verify", "--repo", str(self.repo), "--base", base or self.base,
            "--head", head or self.head, "--receipt", str(receipt), "--tasks-dir",
            str(self.tasks), "--dispositions", str(self.dispositions),
        )

    def test_complete_receipt_covers_only_the_pinned_git_range(self) -> None:
        rc, result = self.review("approve")
        self.assertEqual(rc, 0, result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["claude_cli_version"], "2.1.358 (Claude Code)")
        self.assertEqual((result["author_provider"], result["reviewer_provider"]), ("codex", "claude"))
        self.assertEqual((result["base"], result["merge_base"], result["head"]),
                         (self.base, self.base, self.head))
        tree = self.git("rev-parse", f"{self.head}^{{tree}}").decode().strip()
        self.assertEqual(result["tree"], tree)
        self.assertEqual(result["evidence_class"], "exact commit diff, tools disabled")
        self.assertEqual(result["raw_output_sha256"], hashlib.sha256((self.root / "output.bin").read_bytes()).hexdigest())
        self.assertEqual(result["validated_findings"], APPROVAL)
        paths = {item["path"]: (item["base_blob"], item["head_blob"]) for item in result["paths"]}
        self.assertEqual(paths, {
            "tracked.txt": tuple(self.git("rev-parse", f"{rev}:tracked.txt").decode().strip()
                                 for rev in (self.base, self.head)),
            "other.txt": (None, self.git("rev-parse", f"{self.head}:other.txt").decode().strip()),
        })
        diff = self.git("diff", "--binary", "--no-ext-diff", f"{self.base}..{self.head}")
        prompt = self.prompt.read_bytes()
        self.assertIn(diff, prompt)
        self.assertNotIn(b"middle marker", prompt)
        self.assertNotIn(b"newer committed marker", prompt)
        self.assertNotIn(b"private working copy marker", prompt)
        self.assertEqual(result["diff_sha256"], hashlib.sha256(diff).hexdigest())
        self.assertEqual(result["prompt_sha256"], hashlib.sha256(prompt).hexdigest())
        self.assertEqual(result["brief_sha256"], hashlib.sha256(self.brief.read_bytes()).hexdigest())
        self.assertEqual(head_commit(self.repo), self.later)
        self.assertEqual(self.dirty_path.read_text(encoding="utf-8"), "private working copy marker\n")

        receipt = Path(result["receipt_path"])
        self.assertEqual(self.verify(receipt)[0], 0)
        self.assertEqual(self.verify(receipt, head=self.later)[0], 1)
        self.assertEqual(self.verify(receipt, base=self.middle)[0], 1)

    def test_provider_spawn_uses_isolated_no_tools_subscription(self) -> None:
        rc, result = self.review("approve")
        self.assertEqual(rc, 0, result)
        provider = json.loads(self.provider.read_text(encoding="utf-8"))
        argv = provider["argv"]

        def setting(flag: str) -> str:
            for index, value in enumerate(argv):
                if value == flag:
                    return argv[index + 1]
                if value.startswith(flag + "="):
                    return value.partition("=")[2]
            self.fail(f"missing provider flag {flag}")

        self.assertEqual(setting("--tools"), "")
        self.assertEqual(setting("--setting-sources"), "")
        self.assertEqual(setting("--output-format"), "json")
        self.assertEqual(setting("--model"), "sonnet")
        self.assertEqual(setting("--effort"), "high")
        self.assertEqual(json.loads(setting("--mcp-config")), {"mcpServers": {}})
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--safe-mode", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertNotIn("--fallback-model", argv)
        self.assertEqual(provider["config"], str(self.config))
        self.assertEqual(provider["paid_keys"], [])
        self.assertEqual(provider["cwd_entries"], [])
        self.assertNotEqual(Path(provider["cwd"]), self.repo)
        self.assertFalse(Path(provider["cwd"]).exists(), "review directory survived cleanup")
        self.assertEqual((result["model_requested"], result["reasoning_effort_requested"]), ("sonnet", "high"))

    def test_error_ambiguous_or_missing_provider_output_has_no_approval(self) -> None:
        for mode in ("empty", "missing", "invalid", "ambiguous", "duplicate_key",
                     "competing_payloads", "wrong_session", "error", "nonzero", "tool_attempt",
                     "terminal_failure", "stopped_for_tool"):
            with self.subTest(mode=mode):
                rc, result = self.review(mode)
                self.assertEqual(rc, 1, result)
                self.assertFalse(result["ok"], result)
                self.assertNotIn("validated_findings", result)
        for path in self.tasks.rglob("receipt.json"):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotEqual(receipt.get("status"), "complete")

    def test_json_result_fallback_still_produces_a_verifiable_receipt(self) -> None:
        rc, result = self.review("fallback")
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["validated_findings"], APPROVAL)
        self.assertEqual(self.verify(Path(result["receipt_path"]))[0], 0)

    def test_a_review_wrapped_in_a_code_fence_is_kept(self) -> None:
        for mode in ("fenced", "tilde_fence"):
            with self.subTest(mode=mode):
                rc, result = self.review(mode)
                self.assertEqual(rc, 0, result)
                self.assertEqual(result["validated_findings"], APPROVAL)
                self.assertEqual(self.verify(Path(result["receipt_path"]))[0], 0)

    def test_an_unfinished_turn_saves_nothing(self) -> None:
        for mode in ("terminal_failure", "stopped_for_tool", "tool_attempt", "wrong_session", "error"):
            self.assertEqual(self.review(mode)[0], 1)
        self.assertEqual(list(self.tasks.rglob("answer.json")), [])

    def test_answers_that_differ_only_by_true_and_one_are_refused(self) -> None:
        rc, result = self.review("true_beside_one")
        self.assertEqual(rc, 1, result)
        self.assertNotIn("validated_findings", result)

    def test_an_answer_in_another_form_is_saved_but_never_approves(self) -> None:
        for mode in ("chatty", "chatty_nonzero", "open_fence", "double_fence", "null_beside_approval"):
            with self.subTest(mode=mode):
                rc, result = self.review(mode)
                self.assertEqual(rc, 1, result)
                self.assertNotIn("validated_findings", result)
                saved, = self.tasks.rglob("answer.json")
                self.assertLessEqual(set(json.loads(saved.read_text(encoding="utf-8"))), {"result", "structured_output"})
                self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
                saved.unlink()

    def test_a_limit_or_expired_sign_in_says_so_without_repeating_claude(self) -> None:
        for mode, reason in (("limit", "reached its usage limit"), ("signed_out", "Sign in to Claude again"),
                             ("plain_login", "Sign in to Claude again"), ("stderr_login", "Sign in to Claude again"),
                             ("status_429", "reached its usage limit"), ("nested_login", "Sign in to Claude again"),
                             ("already_signed_out", "Sign in to Claude with your plan"),
                             ("login_as_answer", "Sign in to Claude again"),
                             ("login_exit_zero", "Sign in to Claude again"), ("answer_then_login", "Sign in to Claude again")):
            with self.subTest(mode=mode):
                rc, result = self.review(mode)
                self.assertEqual(rc, 1, result)
                self.assertIn(reason, result["error_detail"])
                self.assertEqual(len(list(self.tasks.rglob("answer.json"))), mode == "answer_then_login")
        for path in self.tasks.rglob("*"):
            if path.is_file():
                self.assertNotIn("secret-fixture", path.read_text(encoding="utf-8"))

    def test_finding_survives_receipt_and_requires_disposition(self) -> None:
        rc, result = self.review("finding")
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["validated_findings"], {
            "verdict": "changes_required", "findings": [{**FINDING, "context": False}],
        })
        self.assertEqual(self.verify(Path(result["receipt_path"]))[0], 1)

    def test_incomplete_or_unreadable_text_range_never_reaches_provider(self) -> None:
        for value in (b"binary\0payload", b"non-UTF8-\xff"):
            with self.subTest(value=value):
                (self.repo / "payload").write_bytes(value)
                self.head = commit_all(self.repo, "unreviewable payload")
                rc, result = self.review("approve")
                self.assertEqual(rc, 1, result)
                self.assertFalse(self.log.exists())
                self.assertFalse(result["ok"])

    def test_refuses_same_provider_before_asking_claude(self) -> None:
        rc, result = self.review("approve", author="claude")
        self.assertEqual(rc, 1, result)
        self.assertFalse(result["ok"])
        self.assertFalse(self.log.exists())

    def write_dispatch(self, **overrides: object) -> Path:
        record = self.root / "dispatch.json"
        fields = {
            "kind": "review", "provider": "claude", "classification": "synthetic",
            "repo": str(self.repo), "base": self.base, "base_commit": self.base, "head": self.head,
            "author_provider": "codex", "client_derived_admitted": False, "paid_fallback": False,
            "model": "sonnet", "effort": "high", "timeout_seconds": 900,
            "brief": str(self.brief), "brief_sha256": hashlib.sha256(self.brief.read_bytes()).hexdigest(),
        }
        record.write_text(json.dumps({**fields, **overrides}), encoding="utf-8")
        return record

    def test_dispatch_binding_rejects_changes_and_paid_fallback_before_provider_spawn(self) -> None:
        for change in ({"head": self.later}, {"paid_fallback": True},
                       {"brief_sha256": "0" * 64}, {"effort": "low"}):
            with self.subTest(change=change):
                record = self.write_dispatch(**change)
                rc, result = self.review("approve", extra=("--dispatch-record", str(record)))
                self.assertEqual(rc, 1, result)
                self.assertFalse(result["ok"])
                self.assertFalse(self.log.exists())

    def test_accepts_a_bound_dispatch_for_a_large_text_review(self) -> None:
        # Use the transport on a review at least as large as the motivating use
        # case. No review may silently truncate the diff to fit transport.
        (self.repo / "large.txt").write_text(
            "A deterministic line in the large review fixture.\n" * 4_000,
            encoding="utf-8",
        )
        self.head = commit_all(self.repo, "large pinned change")
        record = self.write_dispatch()
        rc, result = self.review("approve", extra=("--dispatch-record", str(record)))
        self.assertEqual(rc, 0, result)
        diff = self.git("diff", "--binary", "--no-ext-diff", f"{self.base}..{self.head}")
        self.assertGreater(len(diff), 190_000)
        self.assertIn(diff, self.prompt.read_bytes())
        self.assertEqual(self.verify(Path(result["receipt_path"]))[0], 0)

    def test_refuses_client_derived_even_with_dispatch_and_operator_opt_in(self) -> None:
        record = self.write_dispatch(classification="client_derived", client_derived_admitted=True)
        (self.operator / "operator-settings.json").write_text(
            '{"version":1,"client_derived_routes":["execution"]}', encoding="utf-8",
        )
        rc, result = self.review("approve", classification="client_derived",
                                 extra=("--dispatch-record", str(record)))
        self.assertEqual(rc, 1, result)
        self.assertFalse(result["ok"])
        self.assertIn("client", result["error_detail"].lower())
        self.assertFalse(self.log.exists())

    def test_refuses_api_auth_without_starting_a_review(self) -> None:
        rc, result = self.review("api_auth")
        self.assertEqual(rc, 1, result)
        self.assertFalse(result["ok"])
        self.assertIn("subscription", result["error_detail"].lower())
        self.assertFalse(self.prompt.exists())


if __name__ == "__main__":
    unittest.main()
