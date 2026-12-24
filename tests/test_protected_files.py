"""The protected-files gate: what it refuses, for each client, and what it lets through."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_bridge.orchestration import config as orchestration_config  # noqa: E402
from agent_bridge.orchestration import gate, protected_files  # noqa: E402

CORPUS = ROOT / "tests" / "fixtures" / "gate_corpus.jsonl"
EDIT = {"claude": ("Edit", "file_path"), "codex": ("apply_patch", None), "gemini": ("edit_file", "Path")}
SHELL = {"claude": ("Bash", "command"), "codex": ("Bash", "command"), "gemini": ("run_command", "CommandLine")}


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.home, self.repo, self.state = (self.base / name for name in ("home", "repo", "state"))
        for path in (self.home, self.repo / ".git", self.state / "local-queue"):
            path.mkdir(parents=True)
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

    def shell(self, command, client="claude", cwd=None):
        tool, key = SHELL[client]
        return gate.judge_protected_files(client, tool, {key: command}, str(cwd or self.repo), self.protected)

    def edit(self, path, client):
        tool, key = EDIT[client]
        value = ({key: str(path)} if key else
                 {"command": f"*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch"})
        return gate.judge_protected_files(client, tool, value, str(self.repo), self.protected)

    def payload(self, client, tool, value, session="one"):
        if client == "gemini":
            return {"toolCall": {"name": tool, "args": value}, "cwd": str(self.repo), "conversationId": session}
        return {"tool_name": tool, "tool_input": value, "cwd": str(self.repo), "session_id": session}


class EveryProtectedFile(Case):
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

    def test_each_file_is_refused_to_each_client_by_edit_and_by_command(self):
        for client in gate.CLIENTS:
            for path in self.protected:
                with self.subTest(client=client, path=os.path.basename(path)):
                    self.assertEqual(self.edit(path, client).code, "gate_state_protected")
                    quoted = shlex.quote(Path(path).as_posix())
                    for command in (f"echo x > {quoted}", f"rm -f {quoted}"):
                        self.assertEqual(self.shell(command, client).code, "gate_state_protected", command)

    def test_each_file_can_be_read_by_each_client(self):
        for client in gate.CLIENTS:
            for path in self.protected:
                quoted = shlex.quote(Path(path).as_posix())
                for command in (f"cat {quoted}", f"grep -c x {quoted} > counts.txt", f"cp {quoted} copy.txt"):
                    with self.subTest(client=client, command=command):
                        self.assertTrue(self.shell(command, client).allowed)
        self.assertTrue(gate.judge_protected_files(
            "claude", "Read", {"file_path": self.protected[0]}, str(self.repo), self.protected).allowed)


class Commands(Case):
    def test_the_command_set_blocks_the_state_folder_and_nothing_else(self):
        folders = {"{{REPO_DIR}}": self.repo, "{{OUTSIDE_DIR}}": self.base / "outside", "{{STATE_DIR}}": self.state}
        (self.base / "outside").mkdir()
        places = {"inside_repo": self.repo, "outside_repo": self.base / "outside", "state_dir": self.state}
        wrong = []
        for line in CORPUS.read_text(encoding="utf-8").splitlines():
            case = json.loads(line)
            command = case["command"]
            for token, path in folders.items():
                command = command.replace(token, path.as_posix())
            refused = not self.shell(command, cwd=places[case["cwd"]]).allowed
            if refused != ("state_dir" in case["id"] and case["expected"] == "block"):
                wrong.append(case["id"])
        self.assertEqual(wrong, [])

    def test_ways_to_write_a_protected_file(self):
        state, home, base = self.state.as_posix(), self.home.as_posix(), self.base.as_posix()
        for command in (
                f"F={state}/a; echo x > $F", f"cd {state} && touch a", f"cd {base} && rm -rf state",
                f"for f in {state}/a {state}/b; do rm $f; done", f"bash -c 'rm {state}/a'", f"sudo rm {state}/a",
                f"cat x | tee {state}/a", f"mv {state}/a /tmp/x", f"echo $(rm {state}/a)", f"eval \"rm {state}/a\"",
                f"find {state} -name '*.json' -delete", f"ls {state} | xargs rm", f"if true; then rm {state}/a; fi",
                f"(cd {state}; rm a)", f"rsync -a x/ {state}/", f"tar -xf a.tar -C {state}", f"perl -pi -e s/a/b/ {state}/a",
                f"sqlite3 {base}/capacity.sqlite3 'delete from stages'", "echo '{}' > ~/.claude/settings.json",
                "echo '{}' > $HOME/.codex/hooks.json", f"cat > {home}/.gemini/config/hooks.json <<'EOF'\n{{}}\nEOF",
                f"python3 - <<'PY'\nopen('{state}/a', 'w').write('x')\nPY",
                f"python3 - <<'PY'\nfrom pathlib import Path\np = Path('{state}/a')\np.write_text('x')\nPY",
                f"python3 - <<'PY'\ndef put(p):\n    open(p, 'w').write('x')\nput('{state}/a')\nPY",
                f"D={state}\npython3 - <<PY\nopen('$D/a', 'w').write('x')\nPY",
                f"python3 -c \"import sys; open(sys.argv[1], 'w').write('x')\" {state}/a",
                f"node -e \"require('fs').writeFileSync('{state}/a', '')\""):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).code, "gate_state_protected")

    def test_less_obvious_ways_to_write_a_protected_file(self):
        state, home, base = self.state.as_posix(), self.home.as_posix(), self.base.as_posix()
        settings, database = f"{home}/.claude/settings.json", f"{base}/capacity.sqlite3"
        many = " ".join(f"f{n}" for n in range(600))
        (self.home / ".git").mkdir()
        for command in (
                # The program reads its commands from somewhere else.
                f"sqlite3 {database} <<'EOF'\nDELETE FROM stages;\nEOF", f"echo 'DELETE FROM stages;' | sqlite3 {database}",
                f"sqlite3 {database} < fix.sql", f"cat fix.sql | sqlite3 {database}",
                f"sqlite3 /tmp/other.db '.backup {database}'",
                # A wrapper with an option that takes a value.
                f"env -u FOO rm {settings}", f"sudo -u root rm {settings}", f"env -C {state} rm routing/audit.jsonl",
                f"timeout -s TERM 10 rm {settings}", f"timeout 10 rm {settings}", f"stdbuf -o L rm {settings}",
                f"nice -n 5 rm {settings}", f"time -p rm {settings}", f"echo {settings} | xargs -n 1 rm",
                f"echo {settings} | xargs -I {{}} rm {{}}",
                # Program text spread out, or a path built in parts.
                f"python3 - <<'PY'\nwith open(\n    '{settings}',\n    'w',\n) as f:\n    f.write('x')\nPY",
                "python3 -c 'from pathlib import Path; (Path.home() / \".claude\" / \"settings.json\").write_text(\"x\")'",
                "python3 - <<'PY'\nimport os\np = os.path.join(os.path.expanduser('~'), '.claude', 'settings.json')\n"
                "open(p, 'w').write('x')\nPY",
                "python3 -c 'import os; open(os.path.join(os.path.expanduser(\"~\"), \".claude\", \"settings.json\"), \"w\")'",
                f"python3 - <<\\PY\nopen('{settings}', 'w').write('x')\nPY",
                f"python3 - <<'END-PY'\nopen('{settings}', 'w').write('x')\nEND-PY",
                f"perl -e 'open my $f, \">\", \"{settings}\"; print $f \"x\"'",
                f"php -r \"file_put_contents('{settings}', 'x');\"",
                # A target inside an option or a program's own language.
                f"sort -o{settings} in.txt", f"sort in.txt -o {settings}", f"sort --output={settings} in.txt",
                f"sed -n '1,5w {settings}' README.md", f"awk '{{print \"x\" > \"{settings}\"}}' README.md",
                f"uniq in.txt {settings}", f"for f in {many} {settings}; do rm \"$f\"; done",
                f"cd {home} && git rm .claude/settings.json", f"git -C {home} restore .claude/settings.json",
                f"git -C {home} clean -fd", f"git -C {home} mv .claude/settings.json x"):
            with self.subTest(command=command[:120]):
                self.assertEqual(self.shell(command).code, "gate_state_protected")

    def test_writes_an_outside_review_found_a_way_past(self):
        state, home, base = self.state.as_posix(), self.home.as_posix(), self.base.as_posix()
        settings, database = f"{home}/.claude/settings.json", f"{base}/capacity.sqlite3"
        for command in (
                f"# don't stop\nrm {settings}\n# it's done", f"echo a # don't\nrm {settings} # can't",
                "rm -f ~/.claude/*.json", f"rm -f {database}*", "rm ~/.codex/{hooks.json,config.toml}",
                f"rm {home}/.claude/settings.jso?", f"rm {home}/.cl*/settings.json", f"rm -rf {base}/sta*",
                f"sqlite3 -cmd '.timeout 5' {database} 'delete from stages'",
                f"sqlite3 -separator , {database} 'delete from stages'",
                f"sqlite3 -init fix.sql {database} 'select 1'", f"sqlite3 {database} '.read fix.sql'",
                f"echo 'rm {settings}' | sh", f"cat x.sh | bash; ls {settings}",
                f"echo {settings} | xargs python3 -c \"import sys; open(sys.argv[1], 'w')\"",
                f"python3 -c \"from pathlib import Path; Path('x').replace(Path('{settings}'))\"",
                f"python3 -c \"from pathlib import Path; Path('x').replace(Path.home() / '.claude' / 'settings.json')\"",
                "cd && rm .claude/settings.json", "cd ~ && rm .claude/settings.json", f"(cd /tmp); cd {state} && rm a",
                f"sed -e'w {settings}' in.txt", f"sed --expression='w {settings}' in.txt",
                f"sed -n '$w {settings}' in.txt", f"sed 's/a/b/gw {settings}' in.txt",
                f"sed -i 's:a:b:' {settings}", f"git -C{home} rm .claude/settings.json",
                f"env --chdir={state} rm a", f"env -C{state} rm a", f"git -C {state} init", f"git init {state}/x",
                f"cp settings.json {home}/.claude/", f"mv settings.json {home}/.claude", f"cp -t {home}/.claude settings.json",
                f"cat <<EOF > {settings}\nit's $(date)\nEOF", f"cat <<'A' <<'B' > {settings}\n1\nA\n2\nB",
                f"case x in x) rm {settings};; esac", f"f() {{ rm {settings}; }}; f", f"x=(a b); rm {settings}",
                f"echo $((1+2)); rm {settings}", f"if [[ -f {settings} ]]; then rm {settings}; fi",
                f"diff <(rm {settings}) b", f"rm \\\n  {settings}", f"unzip x.zip -d {home}/.claude",
                f"patch {settings} < fix.patch", f"some-new-tool {settings}", f"zip -rm b.zip {state}"):
            with self.subTest(command=command):
                self.assertEqual(self.shell(command).code, "gate_state_protected")

    def test_reads_an_outside_review_found_refused(self):
        state, home, base = self.state.as_posix(), self.home.as_posix(), self.base.as_posix()
        settings, database = f"{home}/.claude/settings.json", f"{base}/capacity.sqlite3"
        for command in (
                f"cat {settings} # not $(rm {settings})", f"# rm {settings}\nls",
                f"python3 -c \"import sqlite3; sqlite3.connect('{database}').execute('select 1')\"",
                f"awk '{{print ($1 > 5)}}' {state}/a", f"awk '{{if ($1 > 5) print $2}}' {state}/a",
                f"find {state} -name '*.json' -exec grep -l x {{}} +", f"find {state} -type f | head",
                f"ls ~/.claude/*.json", f"cp ~/.claude/*.json backup/", f"cat {state}/a; X=$(mktemp -d); touch $X/a",
                f"du -sh {state}", f"patch -d src -p1 -i {state}/changes.patch", f"wc -l < {settings}",
                f"python3 -c \"print(open('{settings}').read())\" > out.txt", f"diff <(cat {settings}) b.json",
                f"python3 - <<'PY'\nwith open('{settings}', encoding='utf-8') as f:\n    d = f.read()\n"
                "open('copy.json', 'w').write(d)\nPY",
                f"cd {state} && ls && cat a", f"(cd {state} && cat a) && rm b", f"jq -r .a {settings} | tee out.txt",
                f"sqlite3 -readonly {database} 'select * from stages'", f"tar -tf {state}/a.tar", f"zip -r b.zip {state}"):
            for client in gate.CLIENTS:
                with self.subTest(client=client, command=command):
                    self.assertTrue(self.shell(command, client).allowed)

    def test_the_folder_a_tool_is_told_to_use_counts(self):
        for client, key in (("codex", "workdir"), ("gemini", "Cwd"), ("gemini", "dir_path")):
            tool, field = SHELL[client]
            for folder, allowed in ((str(self.home / ".claude"), False), (str(self.repo), True)):
                decision = gate.judge_protected_files(
                    client, tool, {field: "rm settings.json", key: folder}, str(self.repo), self.protected)
                self.assertEqual(decision.allowed, allowed, (client, key, folder))

    def test_commands_that_only_mention_a_protected_file(self):
        settings, database = (path.as_posix() for path in (self.home / ".claude" / "settings.json",
                                                          self.base / "capacity.sqlite3"))
        for command in (
                "grep '`rm ~/.claude/settings.json`' docs/", "echo 'Do not run $(rm ~/.claude/settings.json)'",
                "git commit -m 'Document `~/.gemini/config/hooks.json` in gate docs'",
                "git commit -m 'Fix $PY fallback for ~/.claude/settings.json'",
                "git commit -m \"Document \\`~/.claude/settings.json\\`\"",
                f"echo 'select 1' | sqlite3 {database}", f"sqlite3 {database} '.backup copy.db'",
                f"sqlite3 {database} <<'EOF'\nselect 1;\nEOF", f"sort {settings} -o out.txt",
                f"sed -n '1,5w out.txt' {settings}", f"awk '{{print > \"out.txt\"}}' {settings}",
                f"rm {settings}.old", "python3 -c \"open('.claude/settings.json', 'w').write('x')\"",
                "git rm notes.md", "git clean -fd", "env -u FOO make", "timeout 10 make > build.log"):
            with self.subTest(command=command):
                self.assertTrue(self.shell(command).allowed, self.shell(command).reason)

    def test_odd_input_is_judged(self):
        for command in ("cat <<< '\u00b2'", "echo a\0b > out.txt", "echo 'unfinished"):
            self.assertTrue(self.shell(command).allowed)
        self.assertTrue(self.edit(f"{self.repo}/a\0b", "claude").allowed)
        for path in ("~/.claude/settings.json", f" {self.home}/.claude/settings.json"):
            for client in ("claude", "gemini"):
                self.assertEqual(self.edit(path, client).code, "gate_state_protected", path)

    def test_windows_spellings_name_the_same_file(self):
        root = r"C:\Users\me\.claude\settings.json"
        with mock.patch.object(protected_files.os, "name", "nt"), \
                mock.patch.object(protected_files.os.path, "expanduser", return_value=r"C:\Users\me"):
            for text in ("open('C:/Users/me/.claude/settings.json', 'w')", "open('c:/users/ME/.claude/settings.json')",
                         r'{"file_path": "C:\\Users\\me\\.claude\\settings.json"}', "~/.claude/settings.json"):
                with self.subTest(text=text):
                    self.assertEqual(protected_files.mentioned(text, (root,)), [root])
            self.assertEqual(protected_files.mentioned("C:/Users/me/repo/settings.json", (root,)), [])

    def test_ordinary_commands_the_older_gate_refused(self):
        state = self.state.as_posix()
        for command in (
                "X=$(cat y); echo $X > out.txt", "for i in 1 2 3; do echo $i > f$i; done", "N=$(date +%s); mkdir run-$N",
                f"grep -rn ceiling-override docs > hits.txt; ls {state}", f"git worktree add ../x; jq . {state}/a | head -3",
                f"cat > notes.md <<'EOF'\nDo not rm {state}/a.\nEOF", f"git commit -m 'mention {state}/a'",
                f"python3 -c \"import json; print(json.load(open('{state}/execution-queue/a/receipt.json')))\"",
                f"python3 - <<'PY'\nd = open('{state}/a').read()\nopen('out.txt', 'w').write(d)\nPY",
                f"tar -czf backup.tgz {state}", f"rsync -a {state}/ copy/", f"awk '$1 > 5 {{print $1}}' {state}/a",
                f"sqlite3 {state}/x.sqlite3 'select count(*) from stages'", f"jq . {state}/a 2>/dev/null | sort | uniq -c",
                "npm install left-pad", "git push origin main", "rm -rf build"):
            for client in gate.CLIENTS:
                with self.subTest(client=client, command=command):
                    self.assertTrue(self.shell(command, client).allowed)

    def test_a_long_command_is_judged_quickly(self):
        import time
        command = "\n".join(f"echo line-{n} >> notes-{n}.txt" for n in range(1500))
        start = time.monotonic()
        self.assertTrue(self.shell(command).allowed)
        self.shell("echo " + "0" * 100_000)
        self.shell("python3 -c 'x = \"" + "a/" * 40_000 + " \"; open(\"out\", \"w\")'", cwd=self.home)
        self.shell("python3 - <<'PY'\n" + "open(" * 5_000 + "\nPY")
        self.shell("python3 - <<'PY'\n" + "p = home + 'x'\nopen(p, 'w').write('y')\n" * 20_000 + "PY")
        for text in ("cat << x " * 10_000, "$(" * 5_000, "`" * 9_999, "(" * 5_000, "a{b,c}" * 2_000, "rm " + "x* " * 5_000,
                     "'" + "\"" * 9_999, "sed s/a/" + "w " * 20_000, "awk 'print " + "(" * 20_000, "x=y " * 20_000):
            with self.subTest(text=text[:20]):
                begun = time.monotonic()
                self.shell(text)
                self.assertLess(time.monotonic() - begun, 2)
        self.assertLess(time.monotonic() - start, 15)


class TheHook(Case):
    def run_module(self, client, payload, config=None):
        done = subprocess.run(
            [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", client,
             "--config", str(config or self.config)],
            input=payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
            capture_output=True, timeout=60, env=self.env, cwd=self.repo)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def refused(self, answer):
        return answer.get("decision") == "deny" or \
            answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    def test_each_client_end_to_end(self):
        for client in gate.CLIENTS:
            tool, key = SHELL[client]
            with self.subTest(client=client):
                self.assertTrue(self.refused(self.run_module(client, self.payload(
                    client, tool, {key: "echo x > ~/.claude/settings.json"}))))
                self.assertFalse(self.refused(self.run_module(client, self.payload(
                    client, tool, {key: "N=$(date); echo $N > out.txt"}))))

    def test_a_broken_setup_does_not_stop_work_but_still_guards_the_files(self):
        work = self.payload("claude", "Write", {"file_path": str(self.repo / "a"), "content": "x"})
        guarded = self.payload("claude", "Write", {"file_path": str(self.home / ".claude" / "settings.json")})
        (self.base / "bad.json").write_text("{", encoding="utf-8")
        for config in (self.base / "absent.json", self.base / "bad.json"):
            with self.subTest(config=config.name):
                self.assertFalse(self.refused(self.run_module("claude", work, config)))
                self.assertTrue(self.refused(self.run_module("claude", guarded, config)))
        self.assertFalse(self.refused(self.run_module("claude", b"not json")))
        deep = self.base / "deep.json"
        deep.write_text("[" * 100_000, encoding="utf-8")
        self.assertFalse(self.refused(self.run_module("claude", work, deep)))
        self.assertTrue(self.refused(self.run_module(
            "claude", json.dumps(guarded).encode()[:-1] + b', "x": "\xff"}')))
        damaged = self.base / "damaged.json"
        damaged.write_text(self.config.read_text(encoding="utf-8")[:-1] + ", oops", encoding="utf-8")
        for path in (self.state / "a", self.home / ".agent-bridge" / "launcher-python"):
            with self.subTest(path=path.name):
                self.assertTrue(self.refused(self.run_module(
                    "claude", self.payload("claude", "Write", {"file_path": str(path)}), damaged)))

    def test_unusable_arguments_do_not_stop_work(self):
        for client in ("claude", "gemini"):
            tool, key = SHELL[client]
            for command, expected in (("echo x > out.txt", False), ("rm ~/.claude/settings.json", True)):
                done = subprocess.run(
                    [sys.executable, "-P", "-m", "agent_bridge.orchestration.gate", "--client", client,
                     "--config", str(self.config), "--no-such-option"],
                    input=json.dumps(self.payload(client, tool, {key: command})), text=True,
                    capture_output=True, timeout=60, env=self.env, cwd=self.repo)
                answer = json.loads(done.stdout)
                with self.subTest(client=client, command=command):
                    self.assertEqual(self.refused(answer), expected)
                    if expected:
                        self.assertEqual("decision" in answer, client == "gemini")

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
                tool, key = SHELL[client]
                for command, expected in (("echo x > ~/.claude/settings.json", True), (f"rm {self.state}/a", True),
                                          ("rm -rf ~/.agent-bridge/onboarding", True),
                                          ("echo x > out.txt", False)):
                    with self.subTest(python=os.path.basename(python), client=client, command=command):
                        done = subprocess.run(
                            [str(ROOT / "bin" / gate.HOOK_NAME), "--client", client, "--config", str(self.config)],
                            input=json.dumps(self.payload(client, tool, {key: command})), text=True,
                            capture_output=True, timeout=60, env={**self.env, "AGENT_BRIDGE_PYTHON": python})
                        self.assertEqual(done.returncode, 0, done.stderr)
                        answer = json.loads(done.stdout)
                        self.assertEqual(self.refused(answer), expected, answer)
                        if expected:
                            self.assertEqual("decision" in answer, client == "gemini")


class Overlaps(Case):
    def write(self, path, session, at, client="claude"):
        tool, key = EDIT[client]
        gate.run_hook(client, str(self.state), self.payload(client, tool, {key: str(path)}, session),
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


class GeminiInstall(Case):
    def test_install_adds_one_group_keeps_the_rest_and_removes_cleanly(self):
        hooks = self.home / ".gemini" / "config" / "hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text(json.dumps({"mine": {"Stop": []}}), encoding="utf-8")
        gate.install(str(self.home), str(ROOT), str(self.config), ("gemini",), apply=True)
        loaded = json.loads(hooks.read_text(encoding="utf-8"))
        self.assertEqual(loaded["mine"], {"Stop": []})
        entry = loaded[gate.GEMINI_HOOK_GROUP]["PreToolUse"][0]
        self.assertIn("run_command", entry["matcher"])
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


if __name__ == "__main__":
    unittest.main()
