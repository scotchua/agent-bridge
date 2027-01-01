"""Offline tests for portable onboarding; all home paths are throwaways."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent_bridge import config, onboard, preflight, setup_cmd, store  # noqa: E402
from agent_bridge.errors import BrokerError  # noqa: E402


def answers(**changes):
    base = {"version": 1, "directions": "both",
            "targets": {"codex": True, "claude_code": True, "claude_desktop": False},
            "privacy": {"mode": "baseline", "peers": {}}, "local_ollama": {"enabled": False}}
    base.update(changes)
    return base


def active_in(directory):
    raw = store.read_json(config.DEFAULT_CONFIG_PATH)
    raw["state_root"] = os.path.join(directory, "state")
    raw["peers"]["codex"]["codex_home"] = os.path.join(directory, "isolated-codex")
    return config.Config(raw, config.DEFAULT_CONFIG_PATH)


class OnboardingTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, "needs folder permissions")
    def test_a_file_that_cannot_be_opened_is_not_taken_for_a_missing_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary, "locked")
            self.assertIsNone(onboard._bytes(str(folder / "settings.json")))
            folder.mkdir()
            (folder / "settings.json").write_text("{}", encoding="utf-8")
            folder.chmod(0)
            self.addCleanup(lambda: folder.exists() and folder.chmod(0o700))
            try:
                with self.assertRaises(PermissionError):
                    onboard._bytes(str(folder / "settings.json"))
            finally:
                folder.chmod(0o700)

    def test_routing_policy_scaffold_offers_gemini(self):
        scaffold = json.loads(onboard._routing_policy_scaffold())
        example = next(iter(scaffold["_example"].values()))
        self.assertEqual(example["allowed_routes"], ["claude", "codex", "gemini"])
        self.assertIn("allowed_routes: claude, codex, gemini", " ".join(scaffold["_comment"]))
        self.assertEqual(scaffold["repos"], {})

    def test_shared_instructions_state_the_digest_rule_before_the_local_worker(self):
        """A rule to follow, not a claim that a hook enforces it: by default none does."""
        text = onboard._shared_instructions(answers())
        self.assertIn("Exact tools first: grep, rg, head, tail, and bounded reads.", text)
        self.assertNotIn("before you read it whole", text)
        self.assertIn("If a hook refuses the read, answer with the one call it names.", text)
        self.assertIn("work_route_local", text)
        self.assertIn("None of this is enforcement.", text)
        self.assertNotIn("the gate requires", text)

    def test_privacy_never_widens_blocked_labels(self):
        bad = answers(privacy={"mode": "custom", "peers": {"claude": ["public", "secret"], "codex": ["synthetic"]}})
        with self.assertRaisesRegex(ValueError, "client and secret"):
            onboard.validate_answers(bad)
        strict = onboard.validate_answers(answers(privacy={"mode": "strict", "peers": {}}))
        self.assertEqual(onboard.privacy_overlay(strict)["allowed_source_classifications"], ["public", "synthetic"])

    def test_stage_uses_discovered_logged_in_pins_and_writes_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = os.path.join(tmp, "candidate.json")
            active = active_in(tmp)
            signed = {"claude": True, "codex": True}
            with mock.patch.object(config, "load", return_value=active), \
                 mock.patch.object(setup_cmd, "find_all", side_effect=lambda peer: [f"/{peer}"]), \
                 mock.patch.object(setup_cmd, "is_durable", return_value=True), \
                 mock.patch.object(setup_cmd, "version_of", side_effect=lambda path: path + " version"), \
                 mock.patch.object(setup_cmd, "claude_signed_in", return_value=signed["claude"]), \
                 mock.patch.object(setup_cmd, "codex_signed_in", return_value=signed["codex"]):
                record = onboard.stage(onboard.validate_answers(answers()), candidate)
            staged = config.load_effective(candidate)
            self.assertEqual(staged.peer("claude")["allowed_versions"], ["/claude version"])
            self.assertEqual(store.read_json(candidate + ".onboarding-plan.json"), record)

    def test_manual_setup_pins_versions_again_after_easy_setup(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = os.path.join(tmp, "candidate.json")
            active = active_in(tmp)
            for peer in ("claude", "codex"):
                active.raw["peers"][peer]["follow_updates"] = True
            with mock.patch.object(config, "load", return_value=active), \
                 mock.patch.object(setup_cmd, "find_all", return_value=[sys.executable]), \
                 mock.patch.object(setup_cmd, "is_durable", return_value=True), \
                 mock.patch.object(setup_cmd, "version_of", return_value="1.0"), \
                 mock.patch.object(setup_cmd, "claude_signed_in", return_value=True), \
                 mock.patch.object(setup_cmd, "codex_signed_in", return_value=True):
                for follow in (True, False):
                    onboard.stage(onboard.validate_answers(answers()), candidate, follow_updates=follow)
                    staged = config.load_effective(candidate)
                    for peer in ("claude", "codex"):
                        self.assertIs(staged.peer(peer).get("follow_updates", False), follow)
            with mock.patch.object(preflight, "observed_version", return_value="2.0"), \
                 self.assertRaises(BrokerError):
                preflight.check_peer(staged, "codex")

    def test_the_other_manual_setup_pins_versions_again_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            active = active_in(tmp)
            active.raw["peers"]["codex"]["follow_updates"] = True
            pin = {"peers": {"codex": {"executable": sys.executable, "allowed_versions": ["1.0"]}}}
            staged = setup_cmd.write_candidate(os.path.join(tmp, "candidate.json"), pin, active)
            self.assertNotIn("follow_updates", staged.peer("codex"))
            self.assertTrue(active.peer("codex")["follow_updates"])

    def test_stage_refuses_missing_login_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(setup_cmd, "find_all", return_value=["/claude"]), \
             mock.patch.object(setup_cmd, "is_durable", return_value=True), \
             mock.patch.object(setup_cmd, "version_of", return_value="v"), \
             mock.patch.object(setup_cmd, "claude_signed_in", return_value=False):
            candidate = os.path.join(tmp, "candidate.json")
            with mock.patch.object(config, "load", return_value=active_in(tmp)):
                with self.assertRaisesRegex(ValueError, "confirmed login"):
                    onboard.stage(onboard.validate_answers(answers()), candidate)
            self.assertFalse(os.path.exists(candidate))

    def test_a_plan_staged_before_the_windows_paths_were_retired_still_applies(self):
        paths = {"windows_wsl_manifest_path": "C:\\a\\m.json", "windows_wsl_rootfs_path": "C:\\a\\r.tar"}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "answers.json")
            store.atomic_write_json(path, answers(automatic_delegation={"enabled": True, **paths}))
            now = onboard.load_answers(path)
            before = {**now, "automatic_delegation": {"enabled": True, **paths}}
            self.assertNotEqual(onboard._sha(before), onboard._sha(now))
            self.assertEqual(onboard._sha_with_retired_paths(store.read_json(path), onboard.load_answers(path)), onboard._sha(before))
            candidate = os.path.join(tmp, "candidate.json")
            for name in (candidate, os.path.join(tmp, "results.json")):
                store.atomic_write_json(name, {})
            for recorded, accepted in ((onboard._sha(before), True), (onboard._sha(now), True),
                                       ("0" * 64, False), (None, False)):
                store.atomic_write_json(candidate + ".onboarding-plan.json", {"answers_sha256": recorded})
                # The next check after the answers is the candidate's own.
                expected = "candidate differs" if accepted else "answers differ"
                said = io.StringIO()
                with self.subTest(recorded=recorded), contextlib.redirect_stderr(said), \
                        mock.patch.object(onboard.config, "load_effective", return_value=active_in(tmp)):
                    onboard.main(["apply", "--answers", path, "--candidate", candidate,
                                  "--results", os.path.join(tmp, "results.json"), "--root", str(ROOT),
                                  "--home", os.path.join(tmp, "home")])
                    self.assertIn(expected, said.getvalue())
            for choice in ({"enabled": True}, {"enabled": False, **paths},
                           {"enabled": True, "windows_wsl_manifest_path": "C:\\a"}, None):
                store.atomic_write_json(path, answers(**({"automatic_delegation": choice} if choice else {})))
                self.assertIsNone(onboard._sha_with_retired_paths(store.read_json(path), onboard.load_answers(path)))

    def test_apply_reads_the_answers_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "answers.json")
            store.atomic_write_json(path, answers())
            real, reads = store.read_json, []

            def read(name, *args, **kwargs):
                reads.append(name)
                return real(name, *args, **kwargs)

            with mock.patch.object(onboard.store, "read_json", read), mock.patch.object(onboard, "apply"), \
                    contextlib.redirect_stdout(io.StringIO()):
                onboard.main(["apply", "--answers", path, "--candidate", "c", "--results", "r"])
            self.assertEqual(reads, [path])

    def test_apply_merges_named_configs_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, candidate, results = os.path.join(tmp, "home"), os.path.join(tmp, "candidate.json"), os.path.join(tmp, "results.json")
            os.makedirs(os.path.join(home, ".codex"), exist_ok=True)
            Path(os.path.join(home, ".codex", "config.toml")).write_text('[projects."x"]\ntrust_level = "trusted"\n')
            Path(os.path.join(home, ".claude.json")).write_text(json.dumps({"mcpServers": {"keep": {"command": "else"}}, "other": 1}))
            active = active_in(tmp)
            staged = setup_cmd.write_candidate(candidate, onboard.privacy_overlay(onboard.validate_answers(answers())), active)
            plan = {"answers_sha256": onboard._sha(onboard.validate_answers(answers())), "effective_config_sha256": config.effective_config_sha256(staged.raw), "directions": "both", "targets": answers()["targets"], "pins": {peer: {key: staged.peer(peer).get(key) for key in ("executable", "allowed_versions")} for peer in ("claude", "codex")}}
            store.atomic_write_json(candidate + ".onboarding-plan.json", plan)
            results_doc = {"verdict": "PASS", "effective_config_sha256": config.effective_config_sha256(staged.raw), "configured_versions": {"claude": [], "codex": []}, "observed_versions": {"claude": [], "codex": []}, "controls_requested": {"timeout_canaries": 1}, "controls_executed": {"timeout_canaries": 1}}
            store.atomic_write_json(results, results_doc)
            # The promotion validator insists on pins; patch it and promotion so this remains offline.
            with mock.patch.object(setup_cmd, "validate_promotion"), mock.patch.object(setup_cmd, "candidate_overlay", return_value={}), mock.patch.object(setup_cmd, "is_durable", return_value=True), mock.patch.object(config, "local_config_path", return_value=os.path.join(tmp,"local.json")):
                onboard.apply(onboard.validate_answers(answers()), candidate, results, str(ROOT), home=home)
                onboard.apply(onboard.validate_answers(answers()), candidate, results, str(ROOT), home=home)
                shared = Path(onboard._paths(home)["shared"])
                edited = shared.read_bytes() + b"User-authored rule\n"
                shared.write_bytes(edited)
                with self.assertRaisesRegex(ValueError, "shared instructions were edited"):
                    onboard.apply(onboard.validate_answers(answers()), candidate, results, str(ROOT), home=home)
                self.assertEqual(shared.read_bytes(), edited)
            self.assertIn('mcp_servers."claude-peer"', Path(os.path.join(home, ".codex", "config.toml")).read_text())
            self.assertEqual(store.read_json(os.path.join(home, ".claude.json"))["mcpServers"]["keep"]["command"], "else")
            self.assertTrue(list(Path(home).glob(".claude.json.agent-bridge.*.bak")))

    def test_apply_refuses_unmanaged_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            Path(path).write_text('[mcp_servers."claude-peer"]\ncommand = "other"\n')
            with self.assertRaisesRegex(ValueError, "unmanaged"):
                onboard._toml_registration_update(path, "claude-peer", {"command": "python", "args": []})

    def test_uninstall_preserves_unmanaged_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "claude.json")
            store.atomic_write_json(path, {"mcpServers": {"codex-peer": {"command": "someone-else"}}})
            self.assertIsNone(onboard._remove_json_registration(path, "codex-peer", {"command": "python", "args": []}))

    def test_stale_managed_registration_requires_explicit_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = onboard._paths(tmp)
            os.makedirs(os.path.dirname(paths["codex_toml"]), exist_ok=True)
            Path(paths["codex_toml"]).write_text(onboard._toml_block("claude-peer", {"command": "python", "args": []}))
            with self.assertRaisesRegex(ValueError, "uninstall"):
                onboard._refuse_stale_registrations(paths, {"codex_toml": set(), "claude_json": set(), "desktop_json": set()})

    def test_local_route_is_explicit_loopback_only(self):
        data = answers(local_ollama={"enabled": True, "endpoint": "http://127.0.0.1:11434", "model": "llama3", "allow_internal": True})
        output = onboard.plan(onboard.validate_answers(data), str(ROOT))
        self.assertEqual(output["local_worker"][-1], "--allow-internal")
        data["local_ollama"]["endpoint"] = "http://example.com:11434"
        with self.assertRaisesRegex(ValueError, "loopback"):
            onboard.validate_answers(data)

    def test_questionnaire_asks_once_about_private_local_material(self):
        for response in ("yes", "no"):
            with self.subTest(response=response):
                replies = mock.Mock(side_effect=["both", "baseline", "yes", "yes", "no", "n", "yes",
                                                 "http://localhost:11434", "chosen", response])
                with mock.patch.object(onboard, "delegation_platform_blocker", return_value="unavailable"):
                    choices = onboard.questionnaire(replies)
                questions = [call.args[0] for call in replies.call_args_list]
                self.assertEqual([question for question in questions if "material" in question], [
                    "May this local worker receive private material, including your clients' information? [yes/no]: "])
                allowed = response == "yes"
                self.assertIs(choices["local_ollama"]["allow_internal"], allowed)
                self.assertIs(choices["local_ollama"]["allow_client_data"], allowed)
                argv = onboard.plan(choices, str(ROOT))["local_worker"]
                self.assertEqual("--allow-internal" in argv, allowed)
                self.assertEqual("--allow-client-data" in argv, allowed)
                instructions = onboard._shared_instructions(choices)
                self.assertIn("local_worker_process", instructions)
                self.assertIn("visible to the AI chat", instructions)
                self.assertNotIn("Use local_worker_process for", instructions)
                self.assertEqual("through the bridge, except client_derived text through local_worker_process."
                                 in instructions, allowed)
                self.assertEqual("Label anything with client information client_derived." in instructions, allowed)
                self.assertEqual("The direct worker refuses client work." in instructions, not allowed)
                self.assertEqual("The direct worker admits synthetic, public, internal, internal_nonclient, client_derived."
                                 in instructions, allowed)

    def test_old_local_answers_keep_internal_access_and_default_client_access_off(self):
        old = {"enabled": True, "endpoint": "http://127.0.0.1:11434", "model": "chosen", "allow_internal": True}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "answers.json")
            store.atomic_write_json(path, answers(local_ollama=old))
            loaded = onboard.load_answers(path)
        self.assertEqual(loaded["local_ollama"], old)  # Preserve the staged answer hash.
        self.assertEqual(onboard._local_command(loaded["local_ollama"], str(ROOT))["args"][-1], "--allow-internal")
        self.assertIn("The direct worker refuses client work.", onboard._shared_instructions(loaded))

    def test_local_answers_require_a_boolean_opt_in_for_client_access(self):
        local = {"enabled": True, "endpoint": "http://127.0.0.1:11434", "model": "chosen", "allow_internal": False}
        for invalid in (None, "true", 1, []):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "allow_client_data"):
                onboard.validate_answers(answers(local_ollama={**local, "allow_client_data": invalid}))
        loaded = onboard.validate_answers(answers(local_ollama={**local, "allow_client_data": True}))
        argv = onboard._local_command(loaded["local_ollama"], str(ROOT))["args"]
        self.assertIn("--allow-client-data", argv)
        self.assertNotIn("--allow-internal", argv)


class HardeningTests(unittest.TestCase):
    def test_unknown_or_bad_privacy_is_not_guessed(self):
        for changes in ({"directions":[]}, {"privacy":{"mode":[]}}, {"typo_restriction":True}):
            with self.assertRaises(ValueError):onboard.validate_answers(answers(**changes))

    def test_toml_unicode_and_dotted_collision(self):
        import tomllib
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"config.toml")
            command={"command":"C:\\People\\Zoë 🐈\\python.exe","args":["path with spaces/setup_bridge.py"]}
            update=onboard._toml_registration_update(path,"claude-peer",command)
            self.assertEqual(tomllib.loads(update.decode())["mcp_servers"]["claude-peer"],command)
            Path(path).write_text('mcp_servers.claude-peer = { command = "other" }\n')
            with self.assertRaises(ValueError):onboard._toml_registration_update(path,"claude-peer",command)

    def test_failed_second_write_rolls_back_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            first,second=[os.path.join(tmp,n) for n in ("first","second")]
            Path(first).write_bytes(b"old");Path(second).write_bytes(b"other")
            original_writer=store.atomic_write_bytes
            def writer(path,data,**kwargs):
                if path==second:raise OSError("synthetic failure")
                return original_writer(path,data,**kwargs)
            with mock.patch.object(store,"atomic_write_bytes",side_effect=writer):
                with self.assertRaises(OSError):onboard._commit_updates({first:b"new",second:b"next"},{first:b"old",second:b"other"})
            self.assertEqual(Path(first).read_bytes(),b"old")
            self.assertEqual(Path(second).read_bytes(),b"other")

    def test_shared_paths_skip_the_owner_only_lockdown(self):
        """A file this project does not own (named in shared_paths) is written
        with owner_only=False, so an atomic replace does not strip whatever
        ACL/permissions it already had; an unnamed path keeps owner_only=True."""
        with tempfile.TemporaryDirectory() as tmp:
            host_owned, own_state = [os.path.join(tmp, n) for n in ("host_owned", "own_state")]
            Path(host_owned).write_bytes(b"old"); Path(own_state).write_bytes(b"old")
            calls = {}
            original_writer = store.atomic_write_bytes
            def writer(path, data, owner_only=True):
                calls[path] = owner_only
                return original_writer(path, data, owner_only=owner_only)
            with mock.patch.object(store, "atomic_write_bytes", side_effect=writer):
                onboard._commit_updates(
                    {host_owned: b"new", own_state: b"new"},
                    {host_owned: b"old", own_state: b"old"},
                    shared_paths=frozenset({host_owned}))
            self.assertEqual(calls[host_owned], False)
            self.assertEqual(calls[own_state], True)

    def test_host_owned_paths_names_the_files_this_project_does_not_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = onboard._paths(tmp)
            shared = onboard._host_owned_paths(paths)
            for key in ("codex_toml", "claude_json", "desktop_json", "agents", "claude_md"):
                self.assertIn(paths[key], shared)
            for key in ("shared", "receipt", "delegation_config", "delegation_receipt", "launch_agent"):
                self.assertNotIn(paths[key], shared)

    def test_concurrent_edit_refused_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"file");Path(path).write_bytes(b"new by host")
            with self.assertRaises(ValueError):onboard._commit_updates({path:b"installer"},{path:b"old"})
            self.assertEqual(Path(path).read_bytes(),b"new by host")

    def test_undo_leaves_an_edited_file_and_puts_back_the_others(self):
        for keep_earlier, first in ((False, b"old"), (True, b"new")):
            with self.subTest(keep_earlier=keep_earlier), tempfile.TemporaryDirectory() as tmp:
                paths = [os.path.join(tmp, name) for name in ("first", "edited", "third", "fails")]
                for path in paths:
                    Path(path).write_bytes(b"old")
                real = store.atomic_write_bytes

                def writer(path, data, **kwargs):
                    if path == paths[3] and data == b"new":
                        Path(paths[1]).write_bytes(b"edited by its own program")
                        raise OSError("synthetic failure")
                    return real(path, data, **kwargs)

                with mock.patch.object(store, "atomic_write_bytes", side_effect=writer), self.assertRaises(OSError):
                    onboard._commit_updates(dict.fromkeys(paths, b"new"), dict.fromkeys(paths, b"old"),
                                            keep_earlier=keep_earlier)
                self.assertEqual([Path(path).read_bytes() for path in paths],
                                 [first, b"edited by its own program", b"old", b"old"])

    def test_undo_puts_back_the_others_when_one_file_cannot_be_opened(self):
        for keep_earlier, first in ((False, b"old"), (True, b"new")):
            with self.subTest(keep_earlier=keep_earlier), tempfile.TemporaryDirectory() as tmp:
                paths = [os.path.join(tmp, name) for name in ("first", "locked", "third", "fails")]
                for path in paths:
                    Path(path).write_bytes(b"old")
                write, read, locked = store.atomic_write_bytes, onboard._bytes, []

                def writer(path, data, **kwargs):
                    if path == paths[3] and data == b"new":
                        locked.append(paths[1])
                        raise OSError("the first problem")
                    return write(path, data, **kwargs)

                def reader(path):
                    if path in locked:
                        raise PermissionError("the second problem")
                    return read(path)

                said = io.StringIO()
                with mock.patch.object(store, "atomic_write_bytes", side_effect=writer), \
                        mock.patch.object(onboard, "_bytes", side_effect=reader), \
                        contextlib.redirect_stderr(said), self.assertRaisesRegex(OSError, "the first problem"):
                    onboard._commit_updates(dict.fromkeys(paths, b"new"), dict.fromkeys(paths, b"old"),
                                            keep_earlier=keep_earlier)
                self.assertEqual([Path(path).read_bytes() for path in paths], [first, b"new", b"old", b"old"])
                self.assertIn(paths[1], said.getvalue())
                self.assertNotIn(paths[2], said.getvalue())

    def test_a_failed_uninstall_reconnects_codex_when_claude_saved_its_own_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            choices = onboard.validate_answers(answers())
            paths = onboard._paths(tmp)
            store.atomic_write_json(paths["claude_json"], {"mcpServers": {
                "codex-peer": onboard._command("claude", str(ROOT))}})
            store.atomic_write_bytes(paths["codex_toml"], onboard._toml_block(
                "claude-peer", onboard._command("codex", str(ROOT))).encode())
            store.atomic_write_bytes(paths["agents"], onboard._managed_text_update(
                paths["agents"], "instructions", f"Read {paths['shared']} before bridge work.\n"))
            before = Path(paths["codex_toml"]).read_bytes()
            seen, real = [], store.atomic_write_bytes

            def writer(path, data, **kwargs):
                if path == paths["agents"]:
                    seen.append(Path(paths["codex_toml"]).read_bytes())
                    Path(paths["claude_json"]).write_text('{"theme": "dark"}', encoding="utf-8")
                    raise OSError("synthetic failure")
                return real(path, data, **kwargs)

            with mock.patch.object(store, "atomic_write_bytes", side_effect=writer), \
                    self.assertRaisesRegex(OSError, "synthetic failure"):
                onboard.uninstall(choices, str(ROOT), home=tmp, apply_changes=True)
            self.assertNotIn(b"claude-peer", seen[0])  # It had been taken out.
            self.assertEqual(Path(paths["codex_toml"]).read_bytes(), before)
            self.assertEqual(Path(paths["claude_json"]).read_text(encoding="utf-8"), '{"theme": "dark"}')

    def test_uninstall_composes_peer_and_local_and_preserves_user_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            choices=onboard.validate_answers(answers(local_ollama={"enabled":True,"endpoint":"http://127.0.0.1:11434","model":"example:local","allow_internal":False}))
            paths=onboard._paths(tmp)
            peer=onboard._command("claude",str(ROOT));local=onboard._local_command(choices["local_ollama"],str(ROOT))
            store.atomic_write_json(paths["claude_json"],{"keep":1,"mcpServers":{"codex-peer":peer,"local-peer":local,"other":{"command":"keep"}}})
            store.atomic_write_bytes(paths["codex_toml"],(onboard._toml_block("claude-peer",onboard._command("codex",str(ROOT)))+onboard._toml_block("local-peer",local)).encode())
            originals={path:Path(path).read_bytes() for path in (paths["claude_json"],paths["codex_toml"])}
            onboard.uninstall(choices,str(ROOT),home=tmp)
            self.assertEqual({path:Path(path).read_bytes() for path in originals},originals)
            onboard.uninstall(choices,str(ROOT),home=tmp,apply_changes=True)
            self.assertEqual(store.read_json(paths["claude_json"])["mcpServers"],{"other":{"command":"keep"}})
            self.assertNotIn("mcp_servers",Path(paths["codex_toml"]).read_text())

    def test_edited_managed_pointer_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"AGENTS.md")
            store.atomic_write_bytes(path,onboard._managed_text_update(path,"instructions","original"))
            Path(path).write_text(Path(path).read_text().replace("original","my changes"))
            self.assertIsNone(onboard._remove_managed_text(path,"instructions","original"))
            with self.assertRaises(ValueError):onboard._managed_text_update(path,"instructions","original")

    def test_invalid_canary_never_reaches_writes(self):
        cfg=active_in(tempfile.gettempdir())
        with self.assertRaisesRegex(ValueError,"not PASS"):
            setup_cmd.validate_promotion(cfg,{"verdict":"FAIL"})

    def test_home_override_never_uses_real_appdata(self):
        with mock.patch.dict(os.environ,{"APPDATA":"do-not-use"}), mock.patch.object(onboard.os,"name","nt"):
            paths=onboard._paths("synthetic-home")
            self.assertNotIn("do-not-use",paths["desktop_json"])


class ReviewRegressionTests(unittest.TestCase):
    def test_failing_gate_preserves_every_configuration_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            choices = onboard.validate_answers(answers())
            active = active_in(tmp)
            candidate = os.path.join(tmp, "candidate.json")
            results = os.path.join(tmp, "results.json")
            staged = setup_cmd.write_candidate(candidate, onboard.privacy_overlay(choices), active)
            store.atomic_write_json(candidate + ".onboarding-plan.json", {
                "answers_sha256": onboard._sha(choices),
                "effective_config_sha256": config.effective_config_sha256(staged.raw),
                "pins": {peer: {key: staged.peer(peer).get(key) for key in ("executable", "allowed_versions")}
                         for peer in ("claude", "codex")}})
            store.atomic_write_json(results, {"verdict": "FAIL"})
            home = os.path.join(tmp, "home")
            paths = onboard._paths(home)
            paths["active"] = os.path.join(tmp, "local.json")
            originals = {}
            for path in paths.values():
                store.atomic_write_bytes(path, b"existing user content\n")
                originals[path] = Path(path).read_bytes()
            with mock.patch.object(config, "load", return_value=active), \
                 mock.patch.object(config, "local_config_path", return_value=paths["active"]), \
                 mock.patch.object(setup_cmd, "candidate_overlay") as promote:
                with self.assertRaisesRegex(ValueError, "not PASS"):
                    onboard.apply(choices, candidate, results, str(ROOT), home=home)
                promote.assert_not_called()
            self.assertEqual({path: Path(path).read_bytes() for path in originals}, originals)

    def test_custom_privacy_refuses_before_peer_dispatch(self):
        from agent_bridge import broker
        from agent_bridge.errors import BrokerError, ErrorCategory
        with tempfile.TemporaryDirectory() as tmp:
            choices = onboard.validate_answers(answers(privacy={"mode": "custom", "peers": {
                "claude": ["public", "synthetic"], "codex": ["internal", "synthetic"]}}))
            cfg = config.Config(config.merge(active_in(tmp).raw, onboard.privacy_overlay(choices)), config.DEFAULT_CONFIG_PATH)
            self.assertIn("internal", cfg.allowed_classifications)
            for caller, label in (("codex", "internal"), ("claude", "public")):
                with mock.patch.object(broker.preflight, "check_peer") as preflight:
                    with self.assertRaises(BrokerError) as error:
                        broker.start(cfg, caller, {"prompt": "invented test", "source_classification": label})
                    self.assertEqual(error.exception.category, ErrorCategory.SOURCE_CLASSIFICATION_REFUSED)
                    preflight.assert_not_called()

    def test_known_generated_pointer_upgrades_but_user_edit_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "AGENTS.md")
            store.atomic_write_bytes(path, onboard._managed_text_update(path, "instructions", "version one"))
            replacement = onboard._managed_text_update(path, "instructions", "version two", previous_body="version one")
            self.assertIn(b"version two", replacement)
            with self.assertRaises(ValueError):
                onboard._managed_text_update(path, "instructions", "version two", previous_body="different content")

    def test_uninstall_reports_edited_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = onboard._paths(tmp)
            store.atomic_write_json(paths["claude_json"], {"mcpServers": {"codex-peer": {"command": "user-edited"}}})
            before = Path(paths["claude_json"]).read_bytes()
            report = onboard.uninstall(onboard.validate_answers(answers()), str(ROOT), home=tmp, apply_changes=True)
            self.assertTrue(report["preserved_conflicts"])
            self.assertEqual(Path(paths["claude_json"]).read_bytes(), before)
            self.assertIn(paths["shared"], report["retained_files"])

    def test_choice_retries_without_guessing(self):
        replies = iter(["typo", "yes"])
        self.assertEqual(onboard._choice("Use?", {"yes", "no"}, lambda _: next(replies)), "yes")
        with self.assertRaises(ValueError):
            onboard._choice("Use?", {"yes", "no"}, lambda _: "")


class LauncherTests(unittest.TestCase):
    def test_absolute_launcher_exposes_only_intended_tools_from_other_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = active_in(tmp)
            candidate = os.path.join(tmp, "isolated.json")
            # Its own home, so a Review Desk this person turned on adds no tool here.
            env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp}
            store.atomic_write_json(candidate, cfg.raw)
            requests = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": {}})
                                  for i, method in ((1, "initialize"), (2, "tools/list"))) + "\n"
            for caller, peer in (("codex", "claude"), ("claude", "codex")):
                proc = subprocess.run([sys.executable, str(ROOT / "setup_bridge.py"), "serve-peer",
                                       "--caller", caller, "--config", candidate], input=requests,
                                      capture_output=True, text=True, encoding="utf-8", cwd=tmp, env=env, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                messages = [json.loads(line) for line in proc.stdout.splitlines()]
                names = {t["name"] for m in messages if m.get("id") == 2 for t in m["result"]["tools"]}
                self.assertEqual(names, {peer + "_" + verb for verb in ("start", "continue", "poll", "cancel", "read", "close")})
            proc = subprocess.run([sys.executable, str(ROOT / "setup_bridge.py"), "serve-local",
                                   "--endpoint", "http://127.0.0.1:11434", "--model", "synthetic-fixture",
                                   "--allow-client-data"],
                                  input=requests, capture_output=True, text=True, encoding="utf-8", cwd=tmp, env=env, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            messages = [json.loads(line) for line in proc.stdout.splitlines()]
            tools = {t["name"]: t for m in messages if m.get("id") == 2 for t in m["result"]["tools"]}
            self.assertEqual(set(tools), {"local_worker_info", "local_worker_process"})
            labels = tools["local_worker_process"]["inputSchema"]["properties"]["source_classification"]["enum"]
            self.assertEqual(labels, ["synthetic", "public", "client_derived"])


class GeminiAnswerTests(unittest.TestCase):
    def test_answers_without_gemini_are_unchanged_and_keep_their_hash(self):
        normal = onboard.validate_answers(answers())
        self.assertNotIn("gemini", normal)
        # Recorded from the code before the Gemini choice existed.
        self.assertEqual(onboard._sha(normal), "5907de86302c664ee3daef99dd8c3329864fbd831a82fb304cd280e64ed58e19")
        self.assertEqual(onboard.chosen_peers(normal), ("claude", "codex"))
        self.assertEqual(set(onboard.privacy_overlay(normal)["peers"]), {"claude", "codex"})

    def test_gemini_is_an_explicit_choice_that_custom_privacy_refuses(self):
        on = onboard.validate_answers(answers(gemini={"enabled": True}))
        self.assertEqual(onboard.chosen_peers(on), ("claude", "codex", "gemini"))
        for bad in (True, {}, {"enabled": "yes"}, {"enabled": True, "model": "x"}):
            with self.assertRaisesRegex(ValueError, "gemini must contain"):
                onboard.validate_answers(answers(gemini=bad))
        custom = {"mode": "custom", "peers": {name: ["synthetic"] for name in ("claude", "codex")}}
        with self.assertRaisesRegex(ValueError, "Gemini can't be used with the custom privacy choice"):
            onboard.validate_answers(answers(gemini={"enabled": True}, privacy=custom))


class ReadTextBomTests(unittest.TestCase):
    # A BOM-prefixed hooks.json/config.toml (Windows editor, PowerShell
    # default encoding) must not surface as U+FEFF inside the text handed to
    # tomllib.loads or the managed-marker scan.
    def test_strips_a_leading_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            Path(path).write_bytes(b"\xef\xbb\xbf" + b'key = "value"\n')
            self.assertEqual(onboard._read_text(path), 'key = "value"\n')

    def test_without_a_bom_is_unaffected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.toml")
            Path(path).write_bytes(b'key = "value"\n')
            self.assertEqual(onboard._read_text(path), 'key = "value"\n')

    def test_missing_file_is_still_empty_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(onboard._read_text(os.path.join(tmp, "absent.toml")), "")


if __name__ == "__main__":
    unittest.main()
