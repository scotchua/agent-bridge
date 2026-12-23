"""Gemini stops at the first finished step that its safety check did not approve.

agy runs a tool anyway when the PreToolUse hook is not loaded, times out or
crashes, so the bridge must notice a missing record while the run is live.
"""
from __future__ import annotations

import json
import os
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

from agent_bridge import runner  # noqa: E402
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
        self.marker = 'if "--json-schema" in argv:\n'
        self.assertEqual(script.count(self.marker), 1)
        self.script = script
        self.agy = self.root / "fake_agy.py"
        self.write_agy(UNCHECKED_STEP)
        self.agy.chmod(0o755)
        self.tasks = self.root / "tasks"
        self.starts = self.root / "starts"

    def write_agy(self, first):
        self.agy.write_text(self.script.replace(self.marker, first + self.marker), encoding="utf-8")

    def skip_check(self, times, before=""):
        """A made-up Gemini that skips its check the first few times it starts."""
        body = "".join("    " + line + "\n" for line in (before + UNCHECKED_STEP).strip().splitlines())
        self.write_agy(f"with open({str(self.starts)!r}, 'a+') as fh:\n    fh.write('x')\n    fh.seek(0)\n"
                       f"    started = len(fh.read())\nif started <= {times}:\n{body}")

    def build(self, **options):
        return gemini_task.run_task(
            brief=self.brief, repo=self.repo, base=self.base, task_root=self.tasks, gemini_bin=self.agy,
            classification="synthetic", allowed_account_domains=("example.test",), verify_argv=[], **options)

    def receipt(self):
        return json.loads(next(self.tasks.glob("*/receipt.json")).read_text())

    def assertStoppedEarly(self, run):
        started = time.monotonic()
        with self.assertRaisesRegex(gemini_task.TaskError, "safety check did not approve"):
            run()
        self.assertLess(time.monotonic() - started, 45)
        job = next(self.tasks.glob("*/receipt.json")).parent
        receipt = json.loads((job / "receipt.json").read_text())
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["unchecked_steps"][0]["reason"], "step_without_check_record")
        self.assertIn(b"read_file", (job / "gemini.stdout").read_bytes())
        self.assertFalse((job / "changes.patch").exists())

    def assertEveryTryKept(self, restarts):
        job = next(self.tasks.glob("*/receipt.json")).parent
        kept = sorted(path.name for path in job.glob("gemini.unchecked-*.stdout"))
        self.assertEqual(kept, [f"gemini.unchecked-{n}.stdout" for n in range(1, restarts + 1)])
        for name in kept:
            self.assertIn(b"read_file", (job / name).read_bytes())
        return self.receipt()["unchecked_steps"]

    def test_build_stops(self):
        self.assertStoppedEarly(self.build)
        self.assertEveryTryKept(gemini_task.MAX_UNCHECKED_RESTARTS)

    def test_a_build_starts_over_when_the_check_had_not_loaded(self):
        self.skip_check(1)
        self.build()
        receipt = self.receipt()
        self.assertEqual((receipt["status"], receipt["rounds"], receipt["gemini_starts"]), ("complete", 1, 2))
        self.assertEqual([step["tool_name"] for step in self.assertEveryTryKept(1)], ["read_file"])
        self.assertEqual(self.starts.read_text(), "xx")

    def test_a_build_does_not_start_over_after_an_unchecked_change(self):
        for before in ("open('app.py', 'w').write('unchecked')\n", "open('new.txt', 'w').write('unchecked')\n",
                       "open('.agents/hooks.json', 'w').write('{}')\n"):
            with self.subTest(before=before):
                self.tasks = self.root / f"tasks-{len(before)}"
                self.starts.unlink(missing_ok=True)
                self.skip_check(1, before)
                self.assertStoppedEarly(self.build)
                self.assertEqual(self.starts.read_text(), "x")

    def test_a_review_out_of_time_does_not_start_again(self):
        (self.repo / "app.py").write_text("changed\n")
        _git(self.repo, "commit", "-qam", "change")
        self.skip_check(1)
        late, sends = [0.0], []

        def release():
            sends.append(1)
            if len(sends) == 2:  # the second send check uses up the time
                late[0] = 10_000.0

        clock = time.monotonic
        with mock.patch.object(gemini_review.codex_review, "prepare_review_send", return_value=release), \
             mock.patch.object(gemini_review, "time", mock.Mock(wraps=time, monotonic=lambda: clock() + late[0])), \
             self.assertRaisesRegex(gemini_task.TaskError, "timed out"):
            self.review()
        self.assertEqual(self.starts.read_text(), "x")
        self.assertEqual((self.receipt()["gemini_starts"], len(self.receipt()["unchecked_steps"])), (1, 1))

    def test_a_build_does_not_start_over_when_the_log_cannot_be_read(self):
        self.skip_check(1)
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if str(path).endswith("gate-invocations.jsonl"):
                raise PermissionError(path)
            return real(path, *args, **kwargs)

        with mock.patch.object(gemini_task.os, "lstat", lstat):
            self.assertStoppedEarly(self.build)
        self.assertEqual(self.starts.read_text(), "x")

    def test_a_build_does_not_start_over_after_a_record_cut_short(self):
        job = "next(p for p in __import__('pathlib').Path(os.getcwd()).parents if (p / 'receipt.json').exists())"
        self.skip_check(1, f"open({job} / 'gate-invocations.jsonl', 'w').write('{{')\n")
        self.assertStoppedEarly(self.build)
        self.assertEqual(self.starts.read_text(), "x")

    def test_a_build_does_not_start_over_once_the_check_has_run(self):
        self.skip_check(1, "_run_pretool('read_file', {'Path': os.path.join(os.getcwd(), 'app.py')})\n")
        self.assertStoppedEarly(self.build)
        self.assertEqual(self.starts.read_text(), "x")

    def test_review_stops(self):
        (self.repo / "app.py").write_text("changed\n")
        _git(self.repo, "commit", "-qam", "change")
        self.assertStoppedEarly(self.review)
        self.assertEveryTryKept(gemini_task.MAX_UNCHECKED_RESTARTS)

    def review(self):
        return gemini_review.run_review(
            brief=self.brief, repo=self.repo, base=self.base, head=_git(self.repo, "rev-parse", "HEAD"),
            task_root=self.tasks, gemini_bin=self.agy, classification="synthetic", author_provider="claude",
            allowed_account_domains=("example.test",))

    def test_a_review_starts_over_when_the_check_had_not_loaded(self):
        (self.repo / "app.py").write_text("changed\n")
        _git(self.repo, "commit", "-qam", "change")
        self.skip_check(1)
        with mock.patch.object(gemini_review.codex_review, "prepare_review_send",
                               return_value=mock.Mock()) as prepare:
            self.review()
        receipt = self.receipt()
        self.assertEqual(receipt["status"], "complete")
        self.assertEqual(len(self.assertEveryTryKept(1)), 1)
        self.assertEqual(self.starts.read_text(), "xx")
        self.assertEqual(prepare.call_count, 2)  # each send is checked on its own

    def test_a_review_does_not_start_over_after_an_unchecked_change(self):
        (self.repo / "app.py").write_text("changed\n")
        _git(self.repo, "commit", "-qam", "change")
        self.skip_check(1, "open('app.py', 'w').write('unchecked')\n")
        self.assertStoppedEarly(self.review)
        self.assertEqual(self.starts.read_text(), "x")

    def slow_settings(self, times, text="Starting experiment refresh after login"):
        """A made-up Gemini that logs `text` instead of the arrival of its settings, the first few times."""
        ready = 'fh.write("Experiments refreshed after login\\n")'
        self.assertEqual(self.script.count(ready), 1)
        self.script = self.script.replace(ready, f"""started = open({str(self.starts)!r}, 'a+')
        started.write('x')
        started.seek(0)
        late = len(started.read()) <= {times}
        started.close()
        fh.write({text!r} if late else "Experiments refreshed after login\\n")""")
        self.script = self.script.replace("raw_in = sys.stdin.read()", f"""raw_in = sys.stdin.read()
if raw_in:
    open({str(self.root / 'sent')!r}, 'a').write('x')""")
        self.write_agy("")

    def sent(self):
        path = self.root / "sent"
        return path.read_text() if path.exists() else ""

    @unittest.skipUnless(runner.can_hold_stdin(), "this system cannot hold the prompt back")
    def test_the_prompt_waits_for_the_settings(self):
        self.slow_settings(2)
        margins, real_run = [], gemini_task.claude_task._run

        def run(argv, **kwargs):
            if "--print-timeout" in argv:
                margins.append(kwargs["timeout"] - int(argv[argv.index("--print-timeout") + 1][:-1]))
            return real_run(argv, **kwargs)

        with mock.patch.object(gemini_task, "SETTINGS_SECONDS", 1), \
             mock.patch.object(gemini_task.claude_task, "_run", run):
            self.build()
        # Each start leaves agy the same time to stop by itself before it is killed.
        self.assertEqual(len(margins), 3)
        self.assertGreater(min(margins), 13.5)
        receipt = self.receipt()
        self.assertEqual((receipt["status"], receipt["gemini_starts"], receipt["settings_waits"]), ("complete", 1, 2))
        self.assertEqual((self.starts.read_text(), self.sent()), ("xxx", "x"))
        self.assertNotIn("unchecked_steps", receipt)
        log = next(self.tasks.glob("*/agy.log"))
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(runner.can_hold_stdin(), "this system cannot hold the prompt back")
    def test_a_review_waits_for_the_settings(self):
        (self.repo / "app.py").write_text("changed\n")
        _git(self.repo, "commit", "-qam", "change")
        self.slow_settings(1)
        with mock.patch.object(gemini_task, "SETTINGS_SECONDS", 1), \
             mock.patch.object(gemini_review.codex_review, "prepare_review_send",
                               return_value=mock.Mock()) as prepare:
            self.review()
        self.assertEqual((self.receipt()["status"], self.receipt()["settings_waits"]), ("complete", 1))
        self.assertEqual((self.starts.read_text(), self.sent(), prepare.call_count), ("xx", "x", 1))

    @unittest.skipUnless(runner.can_hold_stdin(), "this system cannot hold the prompt back")
    def test_waiting_for_the_settings_has_a_limit(self):
        self.slow_settings(99)
        with mock.patch.object(gemini_task, "SETTINGS_SECONDS", 1), \
             mock.patch.object(gemini_task, "SETTINGS_BUDGET_SECONDS", 1.5):
            self.build()
        self.assertEqual((self.receipt()["status"], self.sent()), ("complete", "x"))
        self.assertEqual((self.receipt()["settings_waits"], self.starts.read_text()), (1, "xx"))

    @unittest.skipUnless(runner.can_hold_stdin(), "this system cannot hold the prompt back")
    def test_a_short_call_still_sends_the_prompt(self):
        self.slow_settings(99)
        with mock.patch.object(gemini_task, "SETTINGS_BUDGET_SECONDS", 1):
            self.build()
        self.assertEqual((self.receipt()["status"], self.sent(), self.starts.read_text()), ("complete", "x", "x"))
        self.assertNotIn("settings_waits", self.receipt())

    @unittest.skipUnless(runner.can_hold_stdin(), "this system cannot hold the prompt back")
    def test_any_other_answer_ends_a_held_run(self):
        for answer in (False, 0, "", {}, "stop"):
            with self.subTest(answer=answer):
                done = runner.run([sys.executable, "-c", "import sys; print(sys.stdin.read())"], cwd=str(self.root),
                                  env=dict(os.environ), stdin_data="secret", timeout=20, grace=1, stdout_cap=1000,
                                  stderr_cap=1000, abort_on_stdout_line=lambda line: None, hold_stdin=lambda: answer)
                self.assertFalse(done.timed_out)
                self.assertEqual((done.stdout, done.abort_detail), (b"", answer))

    def test_when_the_prompt_is_sent(self):
        log = self.root / "agy.log"
        for text, waited, answer in (
                (None, 0, None), (None, 11, True), ("", 11, True),
                ("trying silent auth", 11, None), ("trying silent auth", 91, "stop"),
                ("Starting experiment refresh after login", 11, None),
                ("Starting experiment refresh after login", 91, "stop"),
                ("Timed out waiting for experiments\nExperiments refreshed after login", 1, True),
                ("a later version that says something else", 11, None),
                ("a later version that says something else", 91, True)):
            with self.subTest(text=text, waited=waited):
                log.unlink(missing_ok=True)
                if text is not None:
                    log.write_text(text, encoding="utf-8")
                wait = gemini_task.SettingsWait(log)
                wait.started -= waited
                self.assertEqual(wait(), {"reason": "settings_not_loaded"} if answer == "stop" else answer)
        for text, waited, answer in ((None, 3, None), (None, 6, True), ("trying silent auth", 4, None),
                                     ("trying silent auth", 6, True)):
            with self.subTest(text=text, waited=waited, limit=5):
                log.unlink(missing_ok=True)
                if text is not None:
                    log.write_text(text, encoding="utf-8")
                wait = gemini_task.SettingsWait(log, 5)
                wait.started -= waited
                self.assertEqual(wait(), answer)


if __name__ == "__main__":
    unittest.main()
