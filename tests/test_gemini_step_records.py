"""Gemini stops at the first finished step that its safety check did not approve.

agy runs a tool anyway when the PreToolUse hook is not loaded, times out or
crashes, so the bridge must notice a missing record while the run is live.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))

from agent_bridge.execution import gemini_exec_tool_gate, gemini_review, gemini_task  # noqa: E402
from test_gemini_execution import FAKE_AGY_SCRIPT, _git, _init_repo, requires_confinement  # noqa: E402

NONCE = "test-nonce"

# Reports a finished read without asking the hook, then keeps going.
UNCHECKED_STEP = '''
import time
print(json.dumps({"event": "init", "conversation_id": out_cid}), flush=True)
print(json.dumps({"event": "step_update", "step_update": {
    "conversation_id": out_cid, "step_index": 2, "state": "DONE", "step_type": "tool",
    "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {
        "Path": os.path.join(os.getcwd(), "app.py")}}}}), flush=True)
time.sleep(60)
'''


def step(index, tool="read_file", state="DONE", conversation="c1", **extra):
    return json.dumps({"event": "step_update", "step_update": {
        "conversation_id": conversation, "step_index": index, "state": state, "step_type": "tool",
        "tool_name": tool, "tool_info": {"name": tool}, **extra}}).encode()


class StepRecordGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.wt = self.root / "generation-worktree"
        self.wt.mkdir()
        self.file = self.wt / "a.txt"
        self.file.write_text("made up\n")
        self.log = self.root / "gate.jsonl"
        self.guard = gemini_task.StepRecordGuard(self.log, NONCE)

    def check(self, index, tool="read_file", conversation="c1", nonce=NONCE, path=None, **params):
        """Run the real check, as agy would before the tool."""
        if tool != "finish":
            params["Path"] = str(path or self.file)
        result = subprocess.run(
            [sys.executable, "-I", str(gemini_task.EXEC_TOOL_GATE_SCRIPT), "--lane", "execution",
             "--worktree", str(self.wt), "--nonce", nonce, "--log", str(self.log)],
            input=json.dumps({"toolCall": {"name": tool, "args": params},
                              "stepIdx": index, "conversationId": conversation}),
            text=True, capture_output=True, check=True)
        return json.loads(result.stdout)["decision"]

    def assertStopped(self, line, reason="step_without_check_record"):
        self.assertEqual((self.guard(line) or {}).get("reason"), reason)

    def test_checked_steps_pass(self):
        for index, tool in enumerate(("read_file", "edit_file", "write_file", "finish")):
            self.assertEqual(self.check(index, tool), "allow")
            self.assertIsNone(self.guard(step(index, tool, state="ACTIVE")))
            self.assertIsNone(self.guard(step(index, tool)))
            self.assertIsNone(self.guard(step(index, tool)))  # the same step reported twice

    def test_a_check_that_never_ran_stops_the_first_step(self):
        self.assertIsNone(self.guard(step(1, state="ACTIVE")))
        self.assertStopped(step(1))

    def test_an_identical_checked_step_cannot_vouch(self):
        for index in (1, 2, 3):
            self.check(index)
        self.assertStopped(step(4))

    def test_steps_that_finish_out_of_order_pass(self):
        for index in (1, 2):
            self.check(index)
        self.assertIsNone(self.guard(step(2)))
        self.assertIsNone(self.guard(step(1)))

    def test_a_refused_step_may_fail_but_never_finish(self):
        self.assertEqual(self.check(1, path=self.root / "outside.txt"), "deny")
        self.assertIsNone(self.guard(step(1, state="ERROR")))
        self.assertStopped(step(1))

    def test_a_failed_step_does_not_use_up_another_steps_record(self):
        self.check(1)
        self.check(2, path=self.root / "outside.txt")
        self.assertIsNone(self.guard(step(2, state="ERROR")))
        self.assertIsNone(self.guard(step(1)))
        self.assertStopped(step(3, state="ERROR"))

    def test_a_file_that_moved_after_the_check_still_passes(self):
        link = self.wt / "link.txt"
        link.symlink_to(self.file)
        self.assertEqual(self.check(1, path=link), "allow")
        link.unlink()
        self.assertIsNone(self.guard(step(1)))

    def test_a_reused_step_number_needs_its_own_record(self):
        self.check(1)
        self.assertStopped(step(1, conversation="c2"))
        self.assertStopped(step(1, "edit_file"))

    def test_conflicting_records_stop(self):
        self.check(1)
        self.check(1, path=self.root / "outside.txt")
        self.assertStopped(step(1))

    def test_records_from_another_run_do_not_count(self):
        self.check(1, nonce="older-run")
        self.assertStopped(step(1))

    def test_a_record_missing_only_its_newline_does_not_count(self):
        self.check(1)
        self.assertIsNone(self.guard(step(1)))
        self.log.write_bytes(self.log.read_bytes()[:-1])
        self.assertStopped(step(1))

    def test_missing_step_details_stop(self):
        self.check(None)
        self.check(True)
        for index in (None, True, "1"):
            self.assertStopped(step(index))
        self.check(1, conversation=None)
        self.assertStopped(step(1, conversation=None))

    def test_unknown_end_states_and_unreadable_events_stop(self):
        self.assertStopped(step(1, state="CANCELLED"))
        self.assertStopped(b'{"event": "step_update", "step_upd', "unreadable_event")

    def test_other_output_is_left_alone(self):
        for line in (b"", b"AGY_ERROR something", b'{"event": "init", "conversation_id": "c1"}',
                     b'{"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE"}}'):
            self.assertIsNone(self.guard(line))


class CheckRecordTests(unittest.TestCase):
    def test_a_check_that_cannot_record_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            (wt / "a.txt").write_text("made up\n")
            result = subprocess.run(
                [sys.executable, "-I", str(gemini_task.EXEC_TOOL_GATE_SCRIPT), "--lane", "execution",
                 "--worktree", str(wt), "--nonce", NONCE, "--log", str(Path(tmp) / "missing" / "gate.jsonl")],
                input=json.dumps({"toolCall": {"name": "read_file", "args": {"Path": str(wt / "a.txt")}}}),
                text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)["decision"], "deny")

    def test_a_short_write_is_not_a_record(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(gemini_exec_tool_gate.os, "write", return_value=1):
            self.assertFalse(gemini_exec_tool_gate._record_invocation(
                str(Path(tmp) / "gate.jsonl"), NONCE, "read_file", {"decision": "allow"}))

    def test_the_check_gets_a_minute_to_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            state = gemini_task._install_worktree_guards(wt, "test-agent", nonce=NONCE, log_path=wt / "gate.jsonl")
            hook = json.loads((wt / ".agents/hooks.json").read_text())
            gemini_task._restore_worktree_guards(wt, state)
        self.assertEqual(hook["agent-bridge-exec-gate"]["PreToolUse"][0]["hooks"][0]["timeout"], 60)


class LiveStopTests(unittest.TestCase):
    """The whole build and review paths, with a made-up Gemini that skips its check."""

    def setUp(self):
        requires_confinement(self)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo, self.base = _init_repo(self.root)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Update app.py cleanly.", encoding="utf-8")
        script = FAKE_AGY_SCRIPT.replace("__LOG_PATH__", "")
        marker = 'if "--json-schema" in argv:\n'
        self.assertEqual(script.count(marker), 1)
        self.agy = self.root / "fake_agy.py"
        self.agy.write_text(script.replace(marker, UNCHECKED_STEP + marker), encoding="utf-8")
        self.agy.chmod(0o755)
        self.tasks = self.root / "tasks"

    def assertStoppedEarly(self, run):
        started = time.monotonic()
        with self.assertRaisesRegex(gemini_task.TaskError, "safety check did not approve"):
            run()
        self.assertLess(time.monotonic() - started, 45)
        job = next(self.tasks.glob("*/receipt.json")).parent
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["unchecked_step"]["reason"], "step_without_check_record")
        self.assertIn(b"read_file", (job / "gemini.stdout").read_bytes())
        self.assertFalse((job / "changes.patch").exists())

    def test_build_stops(self):
        self.assertStoppedEarly(lambda: gemini_task.run_task(
            brief=self.brief, repo=self.repo, base=self.base, task_root=self.tasks, gemini_bin=self.agy,
            classification="synthetic", allowed_account_domains=("example.test",), verify_argv=[]))

    def test_review_stops(self):
        (self.repo / "app.py").write_text("changed\n")
        _git(self.repo, "commit", "-qam", "change")
        self.assertStoppedEarly(lambda: gemini_review.run_review(
            brief=self.brief, repo=self.repo, base=self.base, head=_git(self.repo, "rev-parse", "HEAD"),
            task_root=self.tasks, gemini_bin=self.agy, classification="synthetic", author_provider="claude",
            allowed_account_domains=("example.test",)))


if __name__ == "__main__":
    unittest.main()
