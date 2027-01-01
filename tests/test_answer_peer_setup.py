"""Optional setup and nightly checks with real child processes and fake models."""
import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from harness import FAKES, Sandbox
from test_easy_setup import Computer

from agent_bridge import config, drift, easy_setup, onboard, operator_settings


HERMES = "Hermes is set to"
GROK = "Grok is being tested"
HERMES_CLIENT = "May Hermes send client questions"
GROK_CLIENT = "May Grok send client questions"
HELPERS = "Setup can point the models"
LOCAL = {"provider": "custom:local", "address": "http://127.0.0.1:11434/v1"}
REMOTE = {"provider": "openrouter", "default": "fixture/model"}
SCHEDULED_BASELINE = drift.scheduled_baseline


class AnswerPeerSetupTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Sandbox()
        self.addCleanup(self.sandbox.cleanup)
        self.pc = Computer(self, windows=os.name == "nt")
        self.profiles = {peer: Path(self.pc.home, peer) for peer in config.ANSWER_ONLY_PEERS}
        env = {}
        for peer, profile in self.profiles.items():
            profile.mkdir()
            env[peer.upper() + "_HOME"] = str(profile)
        patcher = mock.patch.dict(os.environ, {**env, "XAI_API_KEY": "fake-key-from-environment"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pc.answer_replies.update({key: "" for key in (HERMES, GROK, HERMES_CLIENT, GROK_CLIENT, HELPERS)})

    def install(self, *peers):
        for peer in peers:
            self.pc.answer_programs[peer] = self.sandbox._executable_for(str(Path(FAKES, f"fake_{peer}.py")))
            if peer == "grok":
                (self.profiles[peer] / "auth.json").write_text('{"fixture": true}', encoding="utf-8")

    def choices(self):
        return operator_settings.usable_document(self.pc.home).get("peer_client_choices", {})

    def enabled(self, peer):
        return config.load(self.pc.local).peer_enabled(peer)

    def fake(self, peer, **data):
        (self.profiles[peer] / "fake-settings.json").write_text(json.dumps(data), encoding="utf-8")

    def questions(self, peer):
        path = self.profiles[peer] / "calls.jsonl"
        return [json.loads(line)["question"] for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def nightly(self, day="2027-01-01"):
        checked, needs, quiet = {}, [], []
        with mock.patch.object(drift.time, "strftime", return_value=day):
            drift._check_answer_peers(self.pc.home, config.load(self.pc.local), checked, needs, quiet)
        return checked, needs, " ".join(quiet)

    def test_older_setup_and_missing_programs_add_no_questions(self):
        initial = self.pc.go()
        self.assertIn("Done.", initial)
        self.assertEqual(self.pc.answer_asked, [])
        self.assertEqual(self.nightly(), ({}, [], ""))
        self.install("hermes", "grok")
        shown = self.pc.go()
        self.assertIn("Done.", shown)
        self.assertEqual(self.pc.kinds(), [])
        self.assertEqual(len(self.pc.answer_asked), 2)
        self.assertTrue(all("[y/N]" in question for question in self.pc.answer_asked))
        self.assertIn("a model on this computer", self.pc.answer_asked[0])
        self.assertIn("your own plan", self.pc.answer_asked[1])
        self.assertIn("runs out", self.pc.answer_asked[1])
        for peer in config.ANSWER_ONLY_PEERS:
            self.assertIs(self.pc.settings()["peers"][peer]["enabled"], False)
            self.assertEqual(self.questions(peer), [])

    def test_reopen_and_turn_optional_peers_on_then_off(self):
        self.install("hermes", "grok")
        self.pc.answer_replies.update({HERMES: "y", GROK: "y"})
        shown = self.pc.go()
        for peer in config.ANSWER_ONLY_PEERS:
            self.assertIn(f"Ask {peer.title()}", shown)
            self.assertTrue(self.enabled(peer))
            self.assertEqual(len(self.questions(peer)), 1)
            self.assertIn("ripe banana", self.questions(peer)[0])
        self.pc.answer_replies.update({HERMES: "", GROK: ""})
        self.pc.go()
        self.assertTrue(all("[Y/n]" in question for question in self.pc.answer_asked))
        self.assertEqual(self.pc.kinds(), [])
        self.pc.answer_replies.update({HERMES: "n", GROK: "n"})
        shown = self.pc.go()
        for peer in config.ANSWER_ONLY_PEERS:
            self.assertFalse(self.enabled(peer))
            self.assertNotIn(f"Ask {peer.title()}", shown)
            self.assertEqual(len(self.questions(peer)), 1)
        self.assertEqual(self.nightly(), ({}, [], ""))

    def test_hermes_that_fails_does_not_stop_existing_assistants(self):
        self.install("hermes", "grok")
        self.fake("hermes", error="test failure with a secret")
        self.pc.answer_replies.update({HERMES: "y", GROK: "y"})
        self.pc.programs.add("gemini")
        self.pc.signed.add("gemini")
        shown = self.pc.go()
        self.assertIn("Done.", shown)
        self.assertIn("Hermes is off because its test question failed", shown)
        self.assertNotIn("test failure with a secret", shown)
        self.assertNotIn("Ask Hermes", shown)
        self.assertIn("Ask Grok", shown)
        self.assertEqual(len(self.questions("hermes")), 1)
        self.assertIn("claude-peer", self.pc.codex_settings()["mcp_servers"])
        if os.name != "nt":
            self.assertIn("agent-bridge", self.pc.gemini_servers())
        self.pc.answer_replies[HERMES] = ""
        self.pc.go()
        self.assertIn("[Y/n]", self.pc.answer_asked[0])

    def test_unknown_hermes_and_signed_out_grok_stay_off(self):
        self.install("hermes", "grok")
        (self.profiles["grok"] / "auth.json").unlink()
        self.fake("hermes", config={"model": {"secret": "fixture-secret"}})
        self.pc.answer_replies[GROK] = "y"
        shown = self.pc.go()
        self.assertEqual(len(self.pc.answer_asked), 1)
        self.assertIn("run hermes model", shown)
        self.assertIn("run grok login", shown)
        self.assertNotIn("fixture-secret", shown)
        self.assertFalse(self.enabled("hermes"))
        self.assertFalse(self.enabled("grok"))
        self.assertEqual(self.questions("grok"), [])

    def test_client_choices_are_separate_and_global_no_clears_them(self):
        self.install("hermes", "grok")
        self.pc.answer_replies.update({HERMES: "y", GROK: "y", HERMES_CLIENT: "y", GROK_CLIENT: "n"})
        self.pc.go("y", "y")
        self.assertEqual(self.choices(), {"hermes": {"allow": True, **LOCAL}})
        self.assertTrue(any("to xAI?" in question for question in self.pc.answer_asked))
        self.pc.answer_replies.update({HERMES_CLIENT: "n", GROK_CLIENT: "y"})
        self.pc.go()
        self.assertEqual(self.choices(), {"grok": True})
        self.pc.go("n", "y", "n")
        self.assertEqual(self.choices(), {})
        self.assertEqual(len(self.pc.answer_asked), 2)

    def test_hermes_changes_only_six_fields_after_separate_permission(self):
        self.install("hermes")
        foreign = {"provider": "another", "model": "old", "enabled": True, "api_key": "fixture-secret"}
        initial = {"model": REMOTE, "auxiliary.title_generation": foreign, "auxiliary.compression": foreign,
                   "auxiliary.vision": foreign}
        self.fake("hermes", config=initial)
        self.pc.answer_replies.update({HERMES: "y", HERMES_CLIENT: "y", HELPERS: "n"})
        initial_bytes = (self.profiles["hermes"] / "fake-settings.json").read_bytes()
        shown = self.pc.go("y", "y")
        self.assertNotIn("fixture-secret", shown + repr(self.pc.answer_asked))
        self.assertIn("Hermes is set to openrouter", self.pc.answer_asked[0])
        self.assertEqual(self.choices(), {})
        self.assertEqual((self.profiles["hermes"] / "fake-settings.json").read_bytes(), initial_bytes)
        self.pc.answer_replies[HELPERS] = "y"
        self.pc.go()
        saved = json.loads((self.profiles["hermes"] / "fake-settings.json").read_bytes())["config"]
        expected = {**foreign, "provider": "openrouter", "base_url": "", "model": "fixture/model"}
        self.assertEqual(saved, {**initial, "auxiliary.title_generation": expected, "auxiliary.compression": expected})
        self.assertEqual(self.choices(), {"hermes": {"allow": True, "provider": "openrouter", "address": None}})

    def test_nightly_checks_version_and_service_and_obeys_daily_budget(self):
        self.install("hermes", "grok")
        self.pc.answer_replies.update({HERMES: "y", GROK: "y", HERMES_CLIENT: "y", GROK_CLIENT: "y"})
        self.pc.go("y", "y")
        self.assertEqual(self.nightly(), ({}, [], ""))
        self.fake("hermes", config={"model": {**REMOTE, "api_key": "secret-fixture"}})
        self.fake("grok", version="grok 1.1.0")
        settings = self.profiles["hermes"] / "fake-settings.json"
        before = settings.read_bytes()
        checked, needs, message = self.nightly()
        self.assertEqual(needs, [])
        self.assertTrue(checked["hermes"]["ok"] and checked["grok"]["ok"])
        self.assertIn("client questions are paused", message)
        self.assertIn("Grok changed and its test question passed", message)
        self.assertEqual(self.choices()["hermes"], {"allow": True, **LOCAL})
        self.assertEqual(settings.read_bytes(), before)
        self.assertNotIn("secret-fixture", Path(drift._answer_peer_state(self.pc.home)).read_text(encoding="utf-8"))
        self.fake("hermes", version="Hermes v0.22", config={"model": REMOTE})
        self.assertEqual(self.nightly()[0], {})
        self.assertEqual(len(self.questions("hermes")), 2)
        self.assertTrue(self.nightly("2027-01-02")[0]["hermes"]["ok"])
        self.assertEqual(self.nightly("2027-01-03")[0], {})
        self.assertEqual(len(self.questions("hermes")), 3)
        self.assertEqual(len(self.questions("grok")), 2)

    def test_nightly_auth_and_plan_are_soft_and_failures_do_not_retry_unchanged(self):
        self.install("hermes", "grok")
        self.pc.answer_replies.update({HERMES: "y", GROK: "y"})
        self.pc.go()
        self.fake("hermes", version="Hermes v0.22", error="401 Authentication failed")
        self.fake("grok", version="grok 1.1.0", error="Plan used up")
        checked, needs, message = self.nightly()
        self.assertIsNone(checked["hermes"]["ok"])
        self.assertIsNone(checked["grok"]["ok"])
        self.assertEqual(needs, [])
        self.assertIn("sign in", message)
        self.assertIn("plan is used up", message)
        self.nightly("2027-01-02")
        self.assertEqual(len(self.questions("grok")), 2)
        self.fake("hermes", version="Hermes v0.23", error="cannot answer")
        checked, needs, _ = self.nightly("2027-01-02")
        self.assertIs(checked["hermes"]["ok"], False)
        self.assertIn("test question failed", needs[0])
        self.assertTrue(self.enabled("hermes"))

    def test_grok_refuses_api_key_settings_without_a_question(self):
        self.install("grok")
        (self.profiles["grok"] / "config.toml").write_text('[model.grok]\napi_key = "secret"\n', encoding="utf-8")
        self.pc.answer_replies[GROK] = "y"
        shown = self.pc.go()
        self.assertIn("settings may use an API key", shown)
        self.assertNotIn("secret", shown)
        self.assertFalse(self.enabled("grok"))
        self.assertEqual(self.questions("grok"), [])

    def test_first_scheduled_run_reports_plan_limit_and_succeeds(self):
        self.install("grok")
        self.pc.answer_replies[GROK] = "y"
        self.pc.go()
        self.fake("grok", version="grok 1.1.0", reply={"type": "error", "message": "Plan used up"})
        cfg = config.load(self.pc.local)
        core = {"executables": {peer: {"version": "1.0"} for peer in ("codex", "claude")}}
        with (mock.patch.object(drift, "_bridge", return_value=cfg),
              mock.patch.object(drift, "scheduled_baseline", SCHEDULED_BASELINE),
              mock.patch.object(drift, "inventory", return_value=core),
              mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}),
              mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}),
              mock.patch.object(drift, "_model_check", return_value={"ok": True}),
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(drift.main(["--scheduled", "--quiet", "--json"]), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["checks"]["grok"], {"ok": None, "reason": "peer_plan_used_up"})
        self.assertTrue(any("plan is used up" in line for line in report["no_alert"]))
        self.assertEqual(len(self.questions("grok")), 2)

    def test_uninstall_switches_both_off_and_clears_client_choices(self):
        self.install("hermes", "grok")
        self.pc.answer_replies.update({HERMES: "y", GROK: "y", HERMES_CLIENT: "y", GROK_CLIENT: "y"})
        self.pc.go("y", "y")
        notes = easy_setup.record_path(self.pc.home)
        answers = onboard.load_answers(notes)
        onboard.uninstall(answers, config.REPO_ROOT, home=self.pc.home)
        self.assertTrue(self.enabled("grok"))
        onboard.uninstall(answers, config.REPO_ROOT, home=self.pc.home, apply_changes=True)
        self.assertFalse(self.enabled("hermes"))
        self.assertFalse(self.enabled("grok"))
        self.assertEqual(self.choices(), {})
        self.assertEqual(self.nightly(), ({}, [], ""))
        self.pc.answer_replies.update({HERMES: "", GROK: ""})
        self.assertIn("Done.", self.pc.go())
        self.assertTrue(all("[y/N]" in question for question in self.pc.answer_asked))
