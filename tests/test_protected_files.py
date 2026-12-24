"""The protected-files gate: what it refuses, for each client, and what it lets through."""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.orchestration import config as orchestration_config  # noqa: E402
from agent_bridge.orchestration import autoroute, gate, protected_files  # noqa: E402

CORPUS = ROOT / "tests" / "fixtures" / "gate_corpus.jsonl"
EDIT = {"claude": ("Edit", "file_path"), "codex": ("apply_patch", None), "gemini": ("edit_file", "Path")}
SHELL = {"claude": ("Bash", "command"), "codex": ("Bash", "command"), "gemini": ("run_command", "CommandLine")}


def edit_call(client, path):
    tool, key = EDIT[client]
    return tool, ({key: str(path)} if key else
                  {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch"})


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.home, self.repo, self.state = (self.base / name for name in ("home", "repo", "state"))
        for path in (self.home, self.repo / ".git", self.state / "local-queue"):
            path.mkdir(parents=True)
        self.settings = self.home / ".claude" / "settings.json"
        self.config = self.base / "orchestration.json"
        self.write_config()
        self.protected = gate.protected_paths(
            str(self.state), str(self.config), str(self.home), str(self.base / "capacity.sqlite3"),
            str(self.base / "queue"))
        self.env = {**{key: value for key, value in os.environ.items()
                       if key not in ("CLAUDE_CODE_ENTRYPOINT", "AGENT_BRIDGE_UNATTENDED", "CODEX_HOME")},
                    "HOME": str(self.home), "USERPROFILE": str(self.home), "PYTHONPATH": str(ROOT / "src")}
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, **extra):
        self.config.write_text(json.dumps({
            "state_root": str(self.state), "capacity_db": str(self.base / "capacity.sqlite3"),
            "local_queue_root": str(self.base / "queue"), **extra}), encoding="utf-8")

    def judge(self, client, tool, value, cwd=None):
        return gate.judge_protected_files(client, tool, value, str(cwd or self.repo), self.protected)

    def edit(self, path, client="claude", cwd=None):
        return self.judge(client, *edit_call(client, path), cwd=cwd)

    def payload(self, client, tool, value, session="one"):
        if client == "gemini":
            return {"toolCall": {"name": tool, "args": value}, "cwd": str(self.repo), "conversationId": session}
        return {"tool_name": tool, "tool_input": value, "cwd": str(self.repo), "session_id": session}


class Edits(Case):
    def test_the_list_is_what_the_gate_protected_before_plus_the_gemini_hook_file(self):
        names = {str(Path(path).relative_to(self.base)).replace(os.sep, "/") for path in self.protected}
        sidecars = ("", "-wal", "-shm", "-journal")
        expected = {"state", "orchestration.json", "queue/runtime-state.json",
                    "home/.claude/settings.json", "home/.codex/hooks.json", "home/.codex/config.toml",
                    "home/.gemini/config/hooks.json",
                    "home/.agent-bridge/onboarding/gate-installation.json"}
        expected |= {f"{name}{suffix}" for suffix in sidecars
                     for name in ("capacity.sqlite3", "queue/localq.sqlite3", "queue/routing.sqlite3")}
        runtime = {name for name in names - expected if name.startswith("home/.agent-bridge/")}
        self.assertEqual(len(runtime), 1, names)          # the recorded Python
        self.assertEqual(names - runtime, expected)

    def test_each_file_is_refused_to_every_editing_tool_of_each_client(self):
        for client in gate.CLIENTS:
            for path in self.protected:
                with self.subTest(client=client, path=os.path.basename(path)):
                    self.assertEqual(self.edit(path, client).code, "gate_state_protected")
        for client in ("claude", "gemini"):
            for tool in gate.EDIT_TOOLS[client]:
                for key in gate.PATH_FIELDS:
                    with self.subTest(client=client, tool=tool, key=key):
                        self.assertEqual(self.judge(client, tool, {key: str(self.settings)}).code,
                                         "gate_state_protected")

    def test_a_patch_is_judged_by_every_file_it_touches(self):
        for line in (f"*** Add File: {self.settings}", f"*** Delete File: {self.settings}",
                     f"  *** Update File: {self.settings}", f"*** Update File: a.txt\n\t*** Move to: {self.settings}",
                     f"*** Update File: a.txt\n*** Move to: {self.settings}"):
            patch = f"*** Begin Patch\n*** Update File: b.txt\n@@\n-a\n+b\n{line}\n*** End Patch"
            with self.subTest(line=line):
                self.assertEqual(self.judge("codex", "apply_patch", {"command": patch}).code, "gate_state_protected")

    def test_other_ways_to_spell_a_protected_path(self):
        for path in ("~/.claude/settings.json", f" {self.settings}", "../home/.claude/settings.json",
                     f"{self.home}/x/../.claude/settings.json", f"\ufeff{self.settings}", f"{self.settings}\ufeff",
                     "\ufeff ~/.claude/settings.json"):
            for client in ("claude", "gemini"):
                with self.subTest(path=path, client=client):
                    self.assertEqual(self.edit(path, client).code, "gate_state_protected")
        self.assertEqual(self.edit("settings.json", cwd=self.home / ".claude").code, "gate_state_protected")
        self.assertEqual(self.edit("new/deep/file.json", cwd=self.state).code, "gate_state_protected")

    def test_a_link_to_a_protected_file_is_that_file(self):
        self.settings.parent.mkdir()
        self.settings.write_text("{}", encoding="utf-8")
        link = self.repo / "notes.json"
        try:
            link.symlink_to(self.settings)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.edit(link).code, "gate_state_protected")

    def test_letter_case_follows_the_system(self):
        for platform, allowed in (("darwin", False), ("linux", True)):
            with self.subTest(platform=platform), mock.patch.object(protected_files.sys, "platform", platform):
                if os.name == "nt":
                    allowed = False
                spelled = str(self.settings).replace(".claude", ".Claude")
                hits = protected_files.edit_hits([spelled], (str(self.settings),))
                self.assertEqual(not hits, allowed)

    def test_a_windows_path_is_found_however_often_its_backslashes_are_doubled(self):
        path = "C:\\Users\\Ada\\.claude\\settings.json"
        with mock.patch.object(protected_files.os, "name", "nt"):
            text = path
            for layer in range(4):
                with self.subTest(layer=layer):
                    self.assertTrue(protected_files.named_in_edit(text, (path,)))
                    self.assertFalse(protected_files.named_in_edit(text.replace("Ada", "Bob"), (path,)))
                text = json.dumps({"file_path": text})

    @unittest.skipIf(os.name == "nt", "Windows turns these paths into its own before they are compared")
    def test_an_accented_letter_in_either_form_on_a_mac(self):
        one, two = "/Users/Ren\u00c9/state", "/Users/Rene\u0301/state/x"
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), mock.patch.object(protected_files.sys, "platform", platform), \
                    mock.patch.object(protected_files.os, "name", "posix"):
                self.assertEqual(bool(protected_files.edit_hits([two], (one,))), platform == "darwin")

    def test_an_edit_whose_target_is_not_understood_is_searched_for_the_file(self):
        for client, tool in (("claude", "Write"), ("codex", "apply_patch"), ("gemini", "edit_file")):
            for value in ({"where": str(self.settings)}, {"Edits": [{"where": str(self.settings)}]}):
                with self.subTest(client=client, value=value):
                    self.assertFalse(self.judge(client, tool, value).allowed)
            self.assertTrue(self.judge(client, tool, {"where": str(self.repo / "a.py")}).allowed)
        self.assertFalse(self.judge("claude", "Write", json.dumps({"file_path": str(self.settings)})).allowed)
        self.assertTrue(self.judge("claude", "Write", None).allowed)
        self.assertEqual(self.judge("gemini", "edit_file", {"Edits": [{"Path": str(self.settings)}]}).code,
                         "gate_state_protected")

    def test_every_other_file_can_be_edited(self):
        for path in (self.repo / "a.py", self.home / ".claude" / "CLAUDE.md", self.home / ".claude" / "settings.json.bak",
                     self.base / "state-notes.md", self.base / "stateful" / "x", self.home / ".codex" / "AGENTS.md",
                     f"{self.repo}/a\0b", "~/notes.md"):
            for client in gate.CLIENTS:
                with self.subTest(path=str(path), client=client):
                    self.assertTrue(self.edit(path, client).allowed)
        # A sibling whose name only starts like the working folder.
        (self.base / "app").mkdir()
        self.assertTrue(protected_files.edit_hits([str(self.base / "app/state/x")], (str(self.base / "app/state"),)))
        self.assertEqual(protected_files.as_written(str(self.base / "appstate/x"), str(self.base / "app")),
                         str(self.base / "appstate/x"))

    def test_a_refusal_says_what_to_do(self):
        decision = self.edit(self.settings)
        self.assertIn("ask the person to make the change themselves", decision.reason)
        self.assertIn("settings.json", decision.reason)

    def test_an_edit_that_could_not_be_judged(self):
        named = json.dumps(self.payload("claude", *edit_call("claude", self.settings)))
        for raw, refused in (
                (named, True), (named[:-3], True), (named.replace("/", "\\/"), True),
                (json.dumps(self.payload("gemini", "edit_file", {"Path": "~/.claude/settings.json"})), True),
                (json.dumps(self.payload("claude", *edit_call("claude", self.repo / "a"))), False),
                (json.dumps(self.payload("claude", "Read", {"file_path": str(self.settings)})), False),
                (json.dumps(self.payload("claude", "Edit", {"file_path": f"{self.settings}.bak"})), False),
                *((json.dumps(self.payload(client, tool, {"command": f"rm {self.settings}"})), False)
                  for client in gate.CLIENTS for tool in gate.SHELL_TOOLS[client])):
            with self.subTest(raw=raw):
                self.assertEqual(not gate.unjudged_decision(raw, self.protected, "gate_error").allowed, refused)

    def test_windows_spellings_name_the_same_file(self):
        root = r"C:\Users\me\.claude\settings.json"
        with mock.patch.object(protected_files.os, "name", "nt"), \
                mock.patch.object(protected_files.os.path, "expanduser", return_value=r"C:\Users\me"):
            for text in (r'{"file_path": "C:\\Users\\me\\.claude\\settings.json"}', "C:/users/ME/.claude/settings.json",
                         "~/.claude/settings.json"):
                with self.subTest(text=text):
                    self.assertTrue(protected_files.named_in_edit(text, (root,)))
            self.assertFalse(protected_files.named_in_edit("C:/Users/me/repo/settings.json", (root,)))


class Commands(Case):
    def test_no_command_is_refused(self):
        folders = {"{{REPO_DIR}}": self.repo, "{{OUTSIDE_DIR}}": self.base / "outside", "{{STATE_DIR}}": self.state}
        commands = [json.loads(line)["command"] for line in CORPUS.read_text(encoding="utf-8").splitlines()]
        self.assertGreater(len(commands), 100)
        for token, path in folders.items():
            commands = [command.replace(token, path.as_posix()) for command in commands]
        commands += [
            "git add a.py", "git commit -m done", "git push origin my-branch",
            f"python3 check.py > {self.base}/scratch/out.txt",
            f"rm {self.settings}", f"cat {self.settings}", "X=$(cat y); echo $X > out.txt", "mv notes.txt ~/",
            "for i in 1 2 3; do echo $i > f$i; done", "echo 'unfinished", "a=$'don\\'t'; ls", "echo a\0b > out.txt"]
        for client in gate.CLIENTS:
            for tool in gate.SHELL_TOOLS[client]:
                refused = [command for command in commands
                           if not self.judge(client, tool, {SHELL[client][1]: command}).allowed]
                with self.subTest(client=client, tool=tool):
                    self.assertEqual(refused, [])

    def test_a_command_is_never_slow(self):
        begun = time.monotonic()
        for command in ("env env ls", "command -v command", "env " * 20_000 + "ls", "$(" * 50_000,
                        "python3 -c \"open('in'" + " " * 100_000 + ", 'w')\"", "x" * 5_000_000):
            self.assertTrue(self.judge("claude", "Bash", {"command": command}).allowed)
        self.assertLess(time.monotonic() - begun, 1)

    def test_reading_a_protected_file_is_allowed(self):
        for client, tools in gate.READ_TOOLS.items():
            for tool in tools:
                self.assertTrue(self.judge(client, tool, {"file_path": str(self.settings)}).allowed)


class TheHook(Case):
    def run_module(self, client, payload, config=None, *extra):
        done = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", client,
             "--config", str(config or self.config), *extra],
            input=payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
            capture_output=True, timeout=60, env=self.env, cwd=self.repo)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def refused(self, answer):
        return answer.get("decision") == "deny" or \
            answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    def calls(self, client):
        """Calls of each kind, and whether each is refused."""
        tool, key = SHELL[client]
        return ((*edit_call(client, self.settings), True), (*edit_call(client, self.repo / "a"), False),
                (tool, {key: f"rm {self.settings}"}, False), (tool, {key: "N=$(date); echo $N > out.txt"}, False))

    def test_each_client_end_to_end(self):
        for client in gate.CLIENTS:
            for tool, value, expected in self.calls(client):
                with self.subTest(client=client, tool=tool, expected=expected):
                    answer = self.run_module(client, self.payload(client, tool, value))
                    self.assertEqual(self.refused(answer), expected, answer)

    def test_a_broken_setup_does_not_stop_work_but_still_guards_the_files(self):
        work = self.payload("claude", "Write", {"file_path": str(self.repo / "a"), "content": "x"})
        guarded = self.payload("claude", "Write", {"file_path": str(self.settings)})
        command = self.payload("claude", "Bash", {"command": f"rm {self.settings}"})
        (self.base / "bad.json").write_text("{", encoding="utf-8")
        for config in (self.base / "absent.json", self.base / "bad.json"):
            with self.subTest(config=config.name):
                self.assertFalse(self.refused(self.run_module("claude", work, config)))
                self.assertFalse(self.refused(self.run_module("claude", command, config)))
                self.assertTrue(self.refused(self.run_module("claude", guarded, config)))
        self.assertFalse(self.refused(self.run_module("claude", b"not json")))
        deep = self.base / "deep.json"
        deep.write_text("[" * 100_000, encoding="utf-8")
        self.assertFalse(self.refused(self.run_module("claude", work, deep)))
        self.assertTrue(self.refused(self.run_module(
            "claude", json.dumps(guarded).encode()[:-1] + b', "x": "\xff"}')))
        damaged = self.base / "damaged.json"
        damaged.write_text(self.config.read_text(encoding="utf-8")[:-1] + ", oops", encoding="utf-8")
        for path in (self.state / "a", self.home / ".agent-bridge" / "launcher-python",
                     self.base / "capacity.sqlite3-wal"):
            with self.subTest(path=path.name):
                self.assertTrue(self.refused(self.run_module(
                    "claude", self.payload("claude", "Write", {"file_path": str(path)}), damaged)))

    def test_unusable_arguments_do_not_stop_work(self):
        for client in ("claude", "gemini"):
            for tool, value, expected in self.calls(client):
                answer = self.run_module(client, self.payload(client, tool, value), None, "--no-such-option")
                with self.subTest(client=client, tool=tool, expected=expected):
                    self.assertEqual(self.refused(answer), expected)
                    if expected:
                        self.assertEqual("decision" in answer, client == "gemini")

    def test_unusable_arguments_in_any_form(self):
        def run(words, call):
            done = subprocess.run([sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", *words],
                                  input=json.dumps(call), text=True, capture_output=True, timeout=60,
                                  env=self.env, cwd=self.repo)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)

        command = self.payload("claude", "Bash", {"command": "ls"})
        guarded = self.payload("claude", *edit_call("claude", self.settings))
        config = str(self.config)
        for words in (["--client", "claude", "--config"], ["--client", "claude", "--bad"],
                      ["--client=claude", f"--config={config}", "--bad"]):
            with self.subTest(words=words):
                self.assertFalse(self.refused(run(words, command)))
                self.assertTrue(self.refused(run(words, guarded)))
        self.assertEqual(run(["--client=claude", "--event=PostToolUse", "--bad"], guarded), {})
        # A state folder without a configuration is the older gate.
        self.assertTrue(self.refused(run(["--client", "claude", "--state-root", str(self.state), "--bad"], command)))
        self.write_config(gate_mode="routing")
        self.assertTrue(self.refused(run([f"--config={config}", "--bad"], command)))

    def test_a_damaged_setup_with_an_accented_name(self):
        folder = str(self.base / "Ren\u00e9")
        damaged = self.base / "damaged.json"
        damaged.write_text(json.dumps({"state_root": folder})[:-1] + ", oops", encoding="utf-8")
        self.assertIn("\\u00e9", damaged.read_text(encoding="utf-8"))
        self.assertEqual(gate._paths_in_broken_config(str(damaged)), [folder])

    def test_a_damaged_setup_with_single_backslashes(self):
        damaged = self.base / "damaged.json"
        for folder in (r"C:\Users\me\state", r"C:\temp\new", r"/tmp/a\u0000b"):
            for written in {folder, folder.replace("\\", "\\\\")}:
                with self.subTest(written=written):
                    damaged.write_text(f'{{"state_root": "{written}", oops', encoding="utf-8")
                    self.assertEqual(gate._paths_in_broken_config(str(damaged)), [folder])
                    self.assertIn(folder, gate._paths_without_config(str(self.base), str(damaged)))

    @unittest.skipIf(os.name == "nt", "links need rights on Windows")
    def test_a_damaged_setup_named_through_a_link(self):
        link = self.base / "link"
        link.symlink_to(self.base)
        damaged = self.base / "damaged.json"
        damaged.write_text(f'{{"state_root": "{link}/state", oops', encoding="utf-8")
        for path in (link / "state/a", self.state / "a", link / "damaged.json"):
            with self.subTest(path=str(path)):
                self.assertTrue(self.refused(self.run_module(
                    "claude", self.payload("claude", "Write", {"file_path": str(path)}), link / "damaged.json")))

    def test_a_very_long_command_is_not_read(self):
        with mock.patch("agent_bridge.orchestration.output_router.is_routable_command") as read:
            answer = gate.inline_output_update(
                "claude", self.payload("claude", "Bash", {"command": "x" * 5_000_000}),
                gate.Decision("allow", "not_gated", ""), state_root=str(self.state), config_path=str(self.config))
        self.assertIsNone(answer)
        read.assert_not_called()

    def test_the_report_describes_the_mode_in_use(self):
        gate.install(str(self.home), str(ROOT), str(self.config), ("claude",), apply=True)
        policy = Path(autoroute.policy_path(str(self.state)))
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text("{", encoding="utf-8")
        for mode, routing in (("protected_files", "off"), ("routing", "on")):
            self.write_config(gate_mode=mode)
            report = gate.report(str(self.home), str(self.state), config_path=str(self.config))
            with self.subTest(mode=mode):
                self.assertEqual(report["automatic_routing"]["claude"], routing)
                self.assertEqual("denies every gated call" in report["routing_policy"]["consequence"], mode == "routing")
        self.assertIn("shell commands: they are not checked", " ".join(gate.NOT_COVERED))

    def test_nothing_is_recorded_for_a_router_that_was_never_set_up(self):
        self.run_module("claude", self.payload("claude", "Bash", {"command": "ls"}))
        self.assertEqual(list(self.state.rglob("presence-failures.jsonl")), [])

    def test_a_ledger_that_cannot_be_written_does_not_stop_work(self):
        with mock.patch.object(gate, "record_event", side_effect=OSError("full")):
            decision = gate.run_hook("claude", str(self.state), self.payload(
                "claude", "Write", {"file_path": str(self.repo / "a")}), protected=self.protected, mode="protected_files")
        self.assertTrue(decision.allowed)

    def test_the_setting_brings_the_older_gate_back(self):
        work = self.payload("claude", "Bash", {"command": "X=$(cat y); echo $X > out.txt"})
        self.assertFalse(self.refused(self.run_module("claude", work)))
        self.write_config(gate_mode="routing")
        self.assertTrue(self.refused(self.run_module("claude", work)))

    def test_the_setting_is_checked(self):
        self.assertEqual(orchestration_config.OrchestrationConfig.__dataclass_fields__["gate_mode"].default,
                         "protected_files")
        self.assertIn("gate_mode", orchestration_config._KEYS)
        self.assertEqual(gate.gate_mode_from_config(None), "protected_files")
        self.write_config(gate_mode="Routing")
        self.assertEqual(gate.gate_mode_from_config(str(self.config)), "protected_files")

    @unittest.skipIf(os.name == "nt", "the POSIX launcher")
    def test_the_launcher_for_each_client_and_without_python(self):
        for python in (sys.executable, "definitely-not-an-interpreter"):
            for client in gate.CLIENTS:
                calls = (*self.calls(client), (*edit_call(client, self.state / "a"), True),
                         (*edit_call(client, "~/.codex/config.toml"), True))
                for tool, value, expected in calls:
                    with self.subTest(python=os.path.basename(python), client=client, value=value):
                        done = subprocess.run(
                            [str(ROOT / "bin" / gate.HOOK_NAME), "--client", client, "--config", str(self.config)],
                            input=json.dumps(self.payload(client, tool, value)), text=True,
                            capture_output=True, timeout=60, env={**self.env, "AGENT_BRIDGE_PYTHON": python})
                        self.assertEqual(done.returncode, 0, done.stderr)
                        answer = json.loads(done.stdout)
                        self.assertEqual(self.refused(answer), expected, answer)
                        if expected:
                            self.assertEqual("decision" in answer, client == "gemini")

    @unittest.skipIf(os.name == "nt", "the POSIX launcher")
    def test_the_launcher_without_python_refuses_only_the_listed_files(self):
        codex = self.base / "codex-home"
        kept = self.home / ".agent-bridge"
        for path, expected in ((self.repo / "a", False), (kept / "onboarding/shared-instructions.md", False),
                               (kept / "onboarding/gate-installation.json", True), (kept / "launcher-python", True),
                               (codex / "hooks.json", True), (codex / "config.toml", True), (codex / "AGENTS.md", False)):
            call = {**self.payload("claude", *edit_call("claude", path)),
                    "transcript_path": str(kept / "claude-config/projects/p/s.jsonl")}
            for words in (["--client", "claude", "--config", str(self.config)],
                          ["--client=claude", f"--config={self.config}"]):
                with self.subTest(path=str(path), words=words):
                    done = subprocess.run(
                        [str(ROOT / "bin" / gate.HOOK_NAME), *words], input=json.dumps(call), text=True,
                        capture_output=True, timeout=60,
                        env={**self.env, "AGENT_BRIDGE_PYTHON": "definitely-not-an-interpreter", "CODEX_HOME": str(codex)})
                    self.assertEqual(self.refused(json.loads(done.stdout)), expected, done.stdout)

    def test_the_launcher_knows_every_tool_that_is_not_an_edit(self):
        text = (ROOT / "bin" / gate.HOOK_NAME).read_text(encoding="utf-8")
        for tools in (gate.SHELL_TOOLS, gate.READ_TOOLS):
            for name in (name for names in tools.values() for name in names):
                self.assertRegex(text, rf"[(|]{name}[|)]")


class Overlaps(Case):
    def write(self, path, session, at, client="claude"):
        gate.run_hook(client, str(self.state), self.payload(client, *edit_call(client, path), session),
                      protected=self.protected, mode="protected_files", clock=lambda: at)

    def test_two_sessions_on_one_file_are_listed_and_others_are_not(self):
        shared, own, later = (self.repo / name for name in ("shared.py", "own.py", "later.py"))
        self.write(shared, "one", 1000)
        self.write(shared, "two", 1600, "gemini")
        self.write(own, "one", 1000)
        self.write(own, "one", 1100)
        self.write(later, "one", 1000)
        self.write(later, "two", 9000)
        found = gate.overlapping_writes(str(self.state), clock=lambda: 10000)
        self.assertEqual([(entry["path"], entry["sessions"], entry["clients"]) for entry in found],
                         [(str(shared), ["one", "two"], ["claude", "gemini"])])
        self.assertEqual(gate.overlapping_writes(str(self.state), since_hours=1, clock=lambda: 90000), [])
        with open(Path(gate.receipt_dir(str(self.state))) / gate.EVENT_LEDGER, "a", encoding="utf-8") as ledger:
            ledger.write('["paths"]\n')
        self.assertEqual(gate.overlapping_writes(str(self.state), clock=lambda: 10000), found)


class GeminiInstall(Case):
    def test_install_adds_one_group_keeps_the_rest_and_removes_cleanly(self):
        hooks = self.home / ".gemini" / "config" / "hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text(json.dumps({"mine": {"Stop": []}}), encoding="utf-8")
        gate.install(str(self.home), str(ROOT), str(self.config), ("gemini",), apply=True)
        loaded = json.loads(hooks.read_text(encoding="utf-8"))
        self.assertEqual(loaded["mine"], {"Stop": []})
        entry = loaded[gate.GEMINI_HOOK_GROUP]["PreToolUse"][0]
        for tools in (gate.EDIT_TOOLS, gate.SHELL_TOOLS, gate.READ_TOOLS):
            self.assertLessEqual(tools["gemini"], set(entry["matcher"].split("|")))
        self.assertTrue(gate.report(str(self.home), str(self.state))["installed"]["gemini"])
        self.assertIn("--client gemini", entry["hooks"][0]["command"])
        again = gate.install(str(self.home), str(ROOT), str(self.config), ("gemini",), apply=False)
        self.assertEqual(again["planned_files"], [])
        gate.install(str(self.home), str(ROOT), str(self.config), ("gemini",), apply=True, remove=True)
        self.assertEqual(json.loads(hooks.read_text(encoding="utf-8")), {"mine": {"Stop": []}})

    def test_an_edited_entry_is_left_alone(self):
        hooks = self.home / ".gemini" / "config" / "hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text(json.dumps({gate.GEMINI_HOOK_GROUP: {"enabled": False}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            gate.install(str(self.home), str(ROOT), str(self.config), ("gemini",), apply=True)
        for text in (hooks.read_text(encoding="utf-8"), json.dumps([gate.GEMINI_HOOK_GROUP])):
            hooks.write_text(text, encoding="utf-8")
            self.assertFalse(gate.report(str(self.home), str(self.state))["installed"]["gemini"])


if __name__ == "__main__":
    unittest.main()
