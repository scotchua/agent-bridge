"""Offline tests for the standalone model resolver and its settings."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import operator_isolation  # noqa: E402,F401
from agent_bridge import model_resolver as resolver  # noqa: E402
from agent_bridge import drift  # noqa: E402


class ResolverTests(unittest.TestCase):
    def test_catalog_adapter_preserves_unknown_and_supported_efforts(self):
        self.assertIsNone(drift._resolver_catalog(None))
        self.assertEqual(drift._resolver_catalog({"models": [
            {"slug": "gpt-6-terra", "supported_reasoning_levels": [
                {"effort": "high"}, {"effort": "low"}, {}]},
            {"slug": "gpt-7-terra"}, None,
        ]}), {"gpt-6-terra": ["high", "low"], "gpt-7-terra": []})

    def decide(self, catalog, **kwargs):
        return resolver.resolve("codex", "gpt-5.6-terra", "high", catalog, **kwargs)

    def test_configured_model_and_claude_alias_are_kept(self):
        self.assertEqual(self.decide({"gpt-5.6-terra": []}).action, "keep")
        self.assertEqual(resolver.resolve("claude", "claude-opus-5", "high",
                                         {"claude-opus-5": []}).action, "keep")
        self.assertEqual(resolver.resolve("claude", "opus", "high", {}).action, "keep")

    def test_upgrade_mode_checks_the_next_version_even_when_current_is_present(self):
        catalog = {"gpt-5.6-terra": ["high"], "gpt-6-terra": ["high"],
                   "gpt-7-terra": ["high"]}
        self.assertEqual(self.decide(catalog).action, "keep")
        self.assertEqual(self.decide(catalog, mode="upgrade").model, "gpt-6-terra")
        self.assertEqual(self.decide(catalog, mode="upgrade",
                                     failed_qualification={"gpt-6-terra"}).reason,
                         "successor_failed_qualification")
        self.assertEqual(self.decide(catalog, mode="upgrade",
                                     no_auto_models={"gpt-6-terra"}).action, "hold")
        with self.assertRaises(ValueError):
            self.decide(catalog, mode="invalid")

    def test_claude_upgrade_keeps_alias_and_full_id(self):
        for model in ("opus", "claude-opus-5", "custom"):
            decision = resolver.resolve("claude", model, "high", {}, mode="upgrade")
            self.assertEqual((decision.action, decision.model), ("keep", model))

    def test_lowest_same_family_version_and_effort(self):
        result = self.decide({"gpt-7-terra": ["high"], "gpt-6.1-terra": ["high"],
                              "gpt-6-terra": ["high"], "gpt-5.7-sol": ["high"]})
        self.assertEqual((result.action, result.model), ("candidate", "gpt-6-terra"))
        self.assertIn("effort_supported", result.trail)

    def test_first_failure_never_skips_to_later(self):
        catalog = {"gpt-6-terra": ["high"], "gpt-7-terra": ["high"]}
        self.assertEqual(self.decide(catalog, failed_qualification={"gpt-6-terra"}).reason,
                         "successor_failed_qualification")
        for kwargs in ({"reserved_models": ["TERRA"]},
                       {"no_auto_models": ["gpt-6-terra"]}):
            self.assertEqual(self.decide(catalog, **kwargs).reason, "no_eligible_replacement")
        self.assertEqual(self.decide({"gpt-6-terra": ["low"],
                                      "gpt-7-terra": ["high"]}).reason,
                         "no_eligible_replacement")

    def test_different_tier_and_unknown_shapes_hold(self):
        self.assertEqual(self.decide({"gpt-6-sol": ["high"]}).reason,
                         "no_eligible_replacement")
        self.assertEqual(resolver.resolve("codex", "custom-v1", "high",
                                          {"custom-v2": ["high"]}).action, "hold")
        self.assertEqual(self.decide({"gpt-6-terra-2026-01-01": ["high"]}).action, "hold")

    def test_map_pin_block_and_checks(self):
        catalog = {"gpt-6-terra": ["high"], "custom": ["high"]}
        result = self.decide(catalog, model_successors={"gpt-5.6-terra": "custom"})
        self.assertEqual((result.action, result.model), ("candidate", "custom"))
        self.assertEqual(self.decide(catalog, model_successors={"gpt-5.6-terra": None}).reason,
                         "blocked_by_map")
        for changes in ({"reserved_models": ["CUSTOM"]},
                        {"no_auto_models": ["custom"]},
                        {"failed_qualification": ["custom"]}):
            self.assertEqual(self.decide(catalog, model_successors={"gpt-5.6-terra": "custom"},
                                         **changes).action, "hold")
        self.assertEqual(self.decide({"custom": ["low"]},
                                     model_successors={"gpt-5.6-terra": "custom"}).action, "hold")
        self.assertEqual(self.decide({}, model_successors={"gpt-5.6-terra": "custom"}).action, "hold")
        self.assertEqual(self.decide({"gpt-6-sol": ["high"]},
                                     model_successors={"gpt-5.6-terra": "gpt-6-sol"}).action, "hold")
        self.assertEqual(self.decide({"gpt-6-terra": ["high"], "gpt-7-terra": ["high"]},
                                     model_successors={"gpt-5.6-terra": "gpt-7-terra"}).action, "hold")
        self.assertEqual(resolver.resolve("codex", "custom-v1", "high", {"custom-v2": ["high"]},
                                          model_successors={"custom-v1": "custom-v2"}).model, "custom-v2")

    def test_claude_full_id_holds_even_with_pin(self):
        result = resolver.resolve("claude", "claude-sonnet-5", "high", {"claude-sonnet-6": ["high"]},
                                  model_successors={"claude-sonnet-5": "claude-sonnet-6"})
        self.assertEqual((result.action, result.reason, result.alias),
                         ("hold", "claude_full_id", "sonnet"))


class ResolverSettingsTests(unittest.TestCase):
    def test_absent_and_trusted_operator_overrides(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "state"
            state.mkdir(mode=0o700)
            env = {"CODEX_JOB_RUNNER_STATE": str(state)}
            self.assertEqual(resolver.load_resolver_settings(home=temp, environ=env), (frozenset(), {}))
            path = state / "operator-settings.json"
            path.write_text(json.dumps({"version": 1, "no_auto_models": ["a"],
                                        "model_successors": {"a": None, "b": "c"}}))
            os.chmod(path, 0o600)
            self.assertEqual(resolver.load_resolver_settings(home=temp, environ=env),
                             (frozenset({"a"}), {"a": None, "b": "c"}))
            for doc in ({"version": 2}, {"no_auto_models": "a"},
                        {"model_successors": {"a": 3}}):
                path.write_text(json.dumps(doc))
                with self.assertRaises(ValueError):
                    resolver.load_resolver_settings(home=temp, environ=env)
            path.write_text("{")
            with self.assertRaises(ValueError):
                resolver.load_resolver_settings(home=temp, environ=env)


if __name__ == "__main__":
    unittest.main()
