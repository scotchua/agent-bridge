"""A consultation that names a risk runs on a stronger model, and only then."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from harness import Sandbox  # noqa: E402
from agent_bridge import (broker, consultation_model, drift, mcp_server, model_rejection_memory,  # noqa: E402
                          model_retirement, registry, store, worker)
from agent_bridge.backends.base import PeerOutcome  # noqa: E402
from agent_bridge.errors import BrokerError, ErrorCategory  # noqa: E402

RISK = "an off-by-one here would lose data"
LEVELS = [{"effort": effort} for effort in ("low", "medium", "high")]
CODEX = {"models": [{"slug": slug, "supported_reasoning_levels": LEVELS}
                    for slug in ("gpt-7.1-astra", "gpt-7-sol", "gpt-6-sol", "gpt-6-luna")]}
GEMINI = {"models": [{"slug": slug, "supported_reasoning_levels": [{"effort": "high"}]}
                     for slug in ("gemini-4-neon-high", "gemini-4-carbon-high")]}


class NamedRiskTests(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(enable_gemini=True, **{
            "claude.model": "sonnet", "claude.reasoning_effort": "medium",
            "codex.model": "gpt-6-sol", "codex.reasoning_effort": "medium"})
        self.addCleanup(self.sb.cleanup)
        for name, value in (("_model_catalog", CODEX), ("_gemini_model_catalog", GEMINI)):
            patcher = mock.patch.object(drift, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(drift, "discover_config", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def exclude(self, *models):
        patcher = mock.patch.object(consultation_model.model_resolver, "load_resolver_settings",
                                    return_value=(frozenset(models), {}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def used(self, job_id, peer):
        spec = store.read_json(os.path.join(self.sb.cfg.job_dir(job_id), "config.snapshot.json"))["peers"][peer]
        return spec["model"], spec["reasoning_effort"]

    def queue(self, caller, peer, **extra):
        with mock.patch.object(broker, "_spawn_worker", return_value=os.getpid()):
            return self.sb.consult(caller, peer=peer, **extra)

    def test_ordinary_questions_keep_the_configured_model(self):
        with mock.patch.object(consultation_model, "choose") as choose:
            for caller, peer, expected in (("codex", "claude", ("sonnet", "medium")),
                                           ("claude", "codex", ("gpt-6-sol", "medium"))):
                started = self.queue(caller, peer)
                self.assertEqual(self.used(started["job_id"], peer), expected)
                self.assertNotIn("Named risk", started["note"])
        choose.assert_not_called()

    def test_named_risk_reaches_the_top_model_on_every_provider(self):
        for caller, peer, model in (("codex", "claude", "opus"), ("claude", "codex", "gpt-7.1-astra"),
                                    ("claude", "gemini", "gemini-4-carbon-high")):
            with self.subTest(peer=peer):
                started = self.queue(caller, peer, named_risk=RISK)
                self.assertEqual(self.used(started["job_id"], peer), (model, "high"))
                self.assertIn(model, started["note"])

    def test_the_peer_process_is_started_on_the_chosen_model(self):
        started, status, _ = self.sb.run_to_completion("codex", named_risk=RISK)
        self.assertEqual(status["status"], "complete")
        argv = json.loads(next(Path(self.sb.cfg.job_dir(started["job_id"])).rglob("argv.json")).read_text())
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        row = self.sb.ledger()[-1]
        self.assertEqual((row["peer_requested_model"], row["peer_requested_reasoning_effort"]), ("opus", "high"))
        # A follow-up without the field stays on the same model.
        follow = broker.continue_(self.sb.cfg, "codex", {
            "conversation_id": started["conversation_id"], "prompt": "And then?",
            "source_classification": "internal"})
        self.assertEqual(self.used(follow["job_id"], "claude"), ("opus", "high"))
        self.assertEqual(self.sb.wait(follow["job_id"])["status"], "complete")

    def test_a_follow_up_can_name_the_risk(self):
        started, _, _ = self.sb.run_to_completion("codex")
        ask = {"conversation_id": started["conversation_id"], "prompt": "And then?",
               "source_classification": "internal"}
        for extra in ({"named_risk": RISK}, {}):
            follow = broker.continue_(self.sb.cfg, "codex", {**ask, **extra})
            self.assertEqual(self.used(follow["job_id"], "claude"), ("opus", "high"))
            self.sb.wait(follow["job_id"])

    def follow_up(self, caller, peer, conversation_id, **extra):
        with mock.patch.object(broker, "_spawn_worker", return_value=os.getpid()):
            return broker.continue_(self.sb.cfg, caller, {
                "conversation_id": conversation_id, "prompt": "And then?",
                "source_classification": "internal", **extra}, peer=peer)

    def argv(self, job_id):
        return json.loads(next(Path(self.sb.cfg.job_dir(job_id)).rglob("argv.json")).read_text())

    def test_a_codex_conversation_keeps_the_model_it_started_with(self):
        started, status, _ = self.sb.run_to_completion("claude")
        self.assertEqual(status["status"], "complete")
        follow = broker.continue_(self.sb.cfg, "claude", {
            "conversation_id": started["conversation_id"], "prompt": "And then?",
            "source_classification": "internal", "named_risk": RISK})
        self.assertIn("start a new consultation", follow["note"])
        self.assertNotIn("Named risk: using", follow["note"])
        self.assertEqual(self.sb.wait(follow["job_id"])["status"], "complete")
        self.assertEqual(self.sb.ledger()[-1]["peer_requested_model"], "gpt-6-sol")

    def test_a_codex_risk_conversation_starts_and_stays_on_the_chosen_model(self):
        started, status, _ = self.sb.run_to_completion("claude", named_risk=RISK)
        self.assertEqual(status["status"], "complete")
        argv = self.argv(started["job_id"])
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-7.1-astra")
        follow = broker.continue_(self.sb.cfg, "claude", {
            "conversation_id": started["conversation_id"], "prompt": "And then?",
            "source_classification": "internal"})
        self.assertEqual(self.sb.wait(follow["job_id"])["status"], "complete")
        self.assertEqual(self.sb.ledger()[-1]["peer_requested_model"], "gpt-7.1-astra")

    def test_a_later_exclusion_applies_to_the_next_question(self):
        claude, _, _ = self.sb.run_to_completion("codex", named_risk=RISK)
        codex, _, _ = self.sb.run_to_completion("claude", named_risk=RISK)
        with mock.patch.object(consultation_model.model_resolver, "load_resolver_settings",
                               side_effect=ValueError):
            follow = self.follow_up("codex", "claude", claude["conversation_id"])
            self.assertEqual(self.used(follow["job_id"], "claude"), ("sonnet", "medium"))
            self.assertIn("used the configured model", follow["note"])
            registry.release_conversation_slot(self.sb.cfg, claude["conversation_id"], follow["job_id"])
        self.exclude("gpt-7.1-astra", "opus")
        follow = self.follow_up("codex", "claude", claude["conversation_id"])
        self.assertEqual(self.used(follow["job_id"], "claude"), ("sonnet", "high"))
        with self.assertRaises(BrokerError) as caught:
            self.follow_up("claude", "codex", codex["conversation_id"])
        self.assertEqual(caught.exception.category, ErrorCategory.MODEL_RETIRED_START_NEW)
        self.assertIsNone(registry.load_conversation(self.sb.cfg, codex["conversation_id"])["active_job_id"])

    def test_every_rule_is_checked_again(self):
        choice = {"model": "gemini-4-carbon-high", "effort": "high", "tier": "top"}
        resolver = consultation_model.model_resolver

        def allowed():
            return consultation_model.still_allowed(self.sb.cfg, "gemini", choice)
        self.assertTrue(allowed())
        for name in ("carbon", "gemini-4-carbon", "gemini-4-carbon-high"):
            with self.subTest(name=name), mock.patch.object(
                    resolver, "load_resolver_settings", return_value=({name}, None)):
                self.assertFalse(allowed())
        with mock.patch.object(resolver, "load_resolver_settings", side_effect=ValueError):
            self.assertFalse(allowed())
        with mock.patch.object(model_rejection_memory, "active", return_value={"gemini-4-carbon-high"}):
            self.assertFalse(allowed())
        self.assertFalse(consultation_model.still_allowed(self.sb.cfg, "gemini", {}))

    def run_worker(self, job_id):
        path = self.sb.cfg.job_dir(job_id)
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_CONFIG": os.path.join(path, "config.snapshot.json")}):
            return worker.execute(path)

    def test_a_waiting_job_refuses_a_model_excluded_since(self):
        started = self.queue("claude", "codex", named_risk=RISK)
        self.exclude("gpt-7.1-astra")
        with mock.patch.object(worker, "_run_peer") as run:
            self.assertEqual(self.run_worker(started["job_id"]), 1)
        run.assert_not_called()
        self.assertEqual(registry.read_status(self.sb.cfg, started["job_id"])["error_category"],
                         "model_activation_refused")

    def test_records_about_the_configured_model_do_not_touch_the_choice(self):
        from agent_bridge import model_activation
        started = self.queue("claude", "codex", named_risk=RISK)
        outcome = PeerOutcome(category=ErrorCategory.PEER_TOOL_USE_REFUSED)
        with mock.patch.object(model_retirement, "held", return_value=True), \
                mock.patch.object(model_retirement, "candidate", return_value="gpt-7-sol"), \
                mock.patch.object(model_activation, "lookup", return_value=("gpt-7-sol", "activated", None)), \
                mock.patch.object(worker, "_run_peer", return_value=outcome) as run:
            self.run_worker(started["job_id"])
        run.assert_called()
        self.assertNotIn("model_override", run.call_args.kwargs)
        self.assertEqual(self.sb.ledger()[-1]["peer_requested_model"], "gpt-7.1-astra")

    def test_a_failed_launch_does_not_change_the_conversation(self):
        started, _, _ = self.sb.run_to_completion("codex")
        for name in ("_prepare_job", "_dispatch"):
            with self.subTest(name=name), \
                    mock.patch.object(broker, name, side_effect=BrokerError(ErrorCategory.PEER_SPAWN_FAILURE)), \
                    self.assertRaises(BrokerError):
                self.follow_up("codex", "claude", started["conversation_id"], named_risk=RISK)
            record = registry.load_conversation(self.sb.cfg, started["conversation_id"])
            self.assertNotIn("model_choice", record)
            self.assertIsNone(record["active_job_id"])
        follow = self.follow_up("codex", "claude", started["conversation_id"])
        self.assertEqual(self.used(follow["job_id"], "claude"), ("sonnet", "medium"))

    def test_a_choice_saved_by_a_turn_that_just_finished_is_used(self):
        started, _, _ = self.sb.run_to_completion("codex")
        real, choice = registry.claim_conversation_slot, {"model": "opus", "effort": "high", "tier": "top"}

        def claim(cfg, conversation_id, *args, **kwargs):
            registry.update_conversation(cfg, conversation_id, model_choice=choice)
            return real(cfg, conversation_id, *args, **kwargs)
        with mock.patch.object(registry, "claim_conversation_slot", side_effect=claim):
            follow = self.follow_up("codex", "claude", started["conversation_id"])
        self.assertEqual(self.used(follow["job_id"], "claude"), ("opus", "high"))
        self.assertIn("opus", follow["note"])

    def test_a_saved_choice_that_is_no_longer_allowed_is_dropped(self):
        started, _, _ = self.sb.run_to_completion("codex", named_risk=RISK)
        real, saved = registry.claim_conversation_slot, {"model": "sonnet", "effort": "high", "tier": "standard"}

        def claim(cfg, conversation_id, *args, **kwargs):
            registry.update_conversation(cfg, conversation_id, model_choice=saved)
            self.exclude("opus", "sonnet")
            return real(cfg, conversation_id, *args, **kwargs)
        with mock.patch.object(registry, "claim_conversation_slot", side_effect=claim):
            follow = self.follow_up("codex", "claude", started["conversation_id"])
        self.assertEqual(self.used(follow["job_id"], "claude"), ("sonnet", "medium"))
        self.assertIn("used the configured model", follow["note"])

    def test_a_rejected_follow_up_ends_only_a_codex_conversation(self):
        for caller, peer, model, closed in (("codex", "claude", "opus", False),
                                            ("claude", "codex", "gpt-7.1-astra", True)):
            with self.subTest(peer=peer):
                started, _, _ = self.sb.run_to_completion(caller, named_risk=RISK)
                conversation = started["conversation_id"]
                follow = self.follow_up(caller, peer, conversation)
                rejection = {"provider": peer, "model": model, "code": "model_not_found"}
                outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE,
                                      notes={"model_rejection": rejection})
                with mock.patch.object(worker, "_run_peer", return_value=outcome):
                    self.assertEqual(self.run_worker(follow["job_id"]), 1)
                self.assertEqual(registry.read_status(self.sb.cfg, follow["job_id"])["error_category"],
                                 "model_retired_start_new" if closed else "peer_model_unavailable")
                self.assertEqual(registry.load_conversation(self.sb.cfg, conversation)["closed"], closed)
                if not closed:  # It goes on with the next model.
                    again = self.follow_up(caller, peer, conversation)
                    self.assertEqual(self.used(again["job_id"], peer), ("sonnet", "high"))

    def test_excluded_models_are_never_picked(self):
        self.exclude("gpt-7.1-astra", "opus")
        self.assertEqual(consultation_model.choose(self.sb.cfg, "codex")["model"], "gpt-7-sol")
        self.assertEqual(consultation_model.choose(self.sb.cfg, "claude")["model"], "sonnet")

    def test_unsafe_choices_keep_the_configured_model_and_say_so(self):
        broken = (mock.patch.object(drift, "_model_catalog", return_value=None),
                  mock.patch.object(consultation_model.model_resolver, "load_resolver_settings",
                                    side_effect=ValueError))
        for patcher in broken:
            with patcher:
                started = self.queue("claude", "codex", named_risk=RISK)
            self.assertEqual(self.used(started["job_id"], "codex"), ("gpt-6-sol", "medium"))
            self.assertIn("used the configured model", started["note"])

    def test_a_rejected_choice_does_not_retire_the_configured_model(self):
        started = self.queue("claude", "codex", named_risk=RISK)
        path = self.sb.cfg.job_dir(started["job_id"])
        rejection = {"provider": "codex", "model": "gpt-7.1-astra", "code": "model_not_found"}
        outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, notes={"model_rejection": rejection})
        with mock.patch.object(worker, "_run_peer", return_value=outcome), \
                mock.patch.object(drift, "note_job_time_rejection") as retire, \
                mock.patch.dict(os.environ, {"AGENT_BRIDGE_CONFIG": os.path.join(path, "config.snapshot.json")}):
            self.assertEqual(worker.execute(path), 1)
        retire.assert_not_called()
        self.assertIsNone(model_retirement.candidate(self.sb.state, configured_model="gpt-6-sol", effort="medium"))
        self.assertEqual(registry.read_status(self.sb.cfg, started["job_id"])["error_category"],
                         "peer_model_unavailable")
        self.assertEqual(model_rejection_memory.active(self.sb.state, "codex"), {"gpt-7.1-astra"})
        self.assertEqual(consultation_model.choose(self.sb.cfg, "codex")["model"], "gpt-7-sol")

    def test_bad_values_are_refused(self):
        for value in ("", "   ", "x" * 201, True, None, 3):
            with self.subTest(value=value), self.assertRaises(BrokerError) as caught:
                self.queue("codex", "claude", named_risk=value)
            self.assertEqual(caught.exception.category, ErrorCategory.INPUT_SCHEMA_INVALID)

    def test_both_tools_offer_the_field(self):
        for schema in (mcp_server._start_schema("claude"), mcp_server._continue_schema("claude")):
            self.assertEqual(schema["properties"]["named_risk"]["maxLength"], consultation_model.MAX_REASON_CHARS)
            self.assertNotIn("named_risk", schema["required"])


if __name__ == "__main__":
    unittest.main()
