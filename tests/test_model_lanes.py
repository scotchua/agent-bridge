"""Offline checks for lane resolution and shared safety rules."""
import tempfile
import unittest
from unittest.mock import patch
from agent_bridge import model_resolver, consultation_hold


class LaneResolutionTests(unittest.TestCase):
    def test_requested_and_unknown_catalog(self):
        for catalog in (None, {"models": [{"slug": "gpt-5-terra"}]}):
            model, outcome = model_resolver.resolve_for_lane("codex", "gpt-5-terra", "high", catalog=catalog)
            self.assertEqual((model, outcome.action), ("gpt-5-terra", "requested"))
        for model in ("sonnet", "claude-sonnet-4"):
            self.assertEqual(model_resolver.resolve_for_lane("claude", model, "low", catalog={})[1].action, "requested")

    def test_candidate_is_only_a_suggestion(self):
        catalog = {"models": [{"slug": "gpt-6-terra", "supported_reasoning_levels": [{"effort": "high"}]}]}
        with tempfile.TemporaryDirectory() as home:
            model, outcome = model_resolver.resolve_for_lane("codex", "gpt-5-terra", "high", catalog=catalog, home=home)
        self.assertEqual((model, outcome.action, outcome.model), ("gpt-5-terra", "unavailable", "gpt-6-terra"))

    def test_shared_reservation_matcher_and_casefold_exclusions(self):
        catalog = {"gpt-6-terra": ["high"]}
        with patch.object(model_resolver.autoroute, "reserved_model_match", return_value="reserved") as matcher:
            self.assertEqual(model_resolver.resolve("codex", "gpt-5-terra", "high", catalog).action, "hold")
            matcher.assert_called_once()
        self.assertEqual(model_resolver.resolve("codex", "gpt-5-terra", "high", catalog, no_auto_models=["GPT-6-TERRA"]).action, "hold")

    def test_allowed_uses_supplied_home(self):
        with patch.object(consultation_hold.packaged, "enabled", return_value=False), patch.object(consultation_hold.qualification, "enabled", return_value=True) as enabled:
            self.assertTrue(consultation_hold.allowed(object(), home="/tmp/isolated"))
            self.assertEqual(enabled.call_args.args[0], "/tmp/isolated")


class QueueLaneTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from agent_bridge.orchestration import execution_queue as eq
        self.eq = eq
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        (self.repo / '.git').mkdir()
        self.brief = self.repo / 'brief'
        self.brief.write_text('test')
        self.catalog = None
        self.queue = eq.ExecutionQueue(root / 'queue', lambda *args: {}, model_reserved=lambda model: 'reserved' if 'reserved' in model else None, home=self.temp.name, model_catalog=lambda provider: self.catalog)
        self.args = dict(caller='claude', provider='codex', repo=str(self.repo), brief=str(self.brief), base='HEAD', classification='synthetic', model='gpt-5-terra', effort='high', item_id='item', stage='stage', owner_id='owner', stage_revision=1, kind='review', head='HEAD', author_provider='claude')

    def test_admission_and_unavailable_no_directory(self):
        import json
        catalog = {'models': [{'slug': 'gpt-6-terra', 'supported_reasoning_levels': [{'effort': 'high'}]}]}
        self.catalog = catalog
        with self.assertRaises(self.eq.ExecutionAdmissionError) as caught:
            self.queue.submit(**self.args)
        self.assertEqual((str(caught.exception), caught.exception.suggested_model), ('model_unavailable', 'gpt-6-terra'))
        self.assertEqual(list(self.queue.root.iterdir()), [])
        present = {'models': [{'slug': 'gpt-5-terra'}]}
        self.catalog = present
        job = self.queue.submit(**self.args)
        request = json.loads((self.queue.root / job['job_id'] / 'request.json').read_text())
        self.assertEqual((request['model'], request['model_requested'], request['model_resolved']), ('gpt-5-terra',) * 3)

    def test_reserved_suggestion_is_dropped(self):
        from agent_bridge.model_resolver import Decision
        with patch.object(self.eq.model_resolver, 'resolve_for_lane', return_value=('gpt-5-terra', Decision('unavailable', model='reserved-model'))):
            with self.assertRaises(self.eq.ExecutionAdmissionError) as caught:
                self.queue.submit(**self.args)
        self.assertIsNone(caught.exception.suggested_model)
        self.assertEqual(list(self.queue.root.iterdir()), [])

    def test_spawn_rechecks_resolved_model(self):
        import json
        job = self.queue.submit(**self.args)
        path = self.queue.root / job['job_id'] / 'request.json'
        request = json.loads(path.read_text())
        request['model_resolved'] = 'reserved-model'
        path.write_text(json.dumps(request))
        executor = unittest.mock.Mock()
        self.queue.executor = executor
        self.queue.run_once('worker')
        executor.assert_not_called()
        receipt = json.loads((path.parent / 'receipt.json').read_text())
        self.assertEqual(receipt['error_detail'], 'model_reserved_to_operator:reserved')


class ProductionCatalogTests(unittest.TestCase):
    def test_configured_path_cache_and_failure(self):
        import json
        import subprocess
        from pathlib import Path
        from agent_bridge import drift
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "configured-codex"
            executable.touch()
            executable.chmod(0o755)
            bridge = unittest.mock.Mock()
            bridge.peer.return_value = {"executable": str(executable)}
            now = [0.0]
            calls = []
            results = [None, subprocess.CompletedProcess([], 0, json.dumps({"models": []}).encode(), b""),
                       subprocess.CompletedProcess([], 0, json.dumps({"models": []}).encode(), b"")]
            def runner(argv, **kwargs):
                calls.append(argv)
                return results.pop(0)
            with patch.object(drift, "_bridge", return_value=bridge), patch.object(drift.shutil, "which", side_effect=AssertionError("PATH lookup")):
                catalog = drift.admission_model_catalog(runner=runner, clock=lambda: now[0])
                self.assertIsNone(catalog("codex"))
                self.assertEqual(catalog("codex"), {"models": []})
                now[0] = 299
                self.assertEqual(catalog("codex"), {"models": []})
                self.assertEqual(len(calls), 2)
                now[0] = 300
                self.assertEqual(catalog("codex"), {"models": []})
            self.assertEqual(calls, [[str(executable.resolve()), "debug", "models"]] * 3)


SAMPLE_AGY_MODELS_OUTPUT = (
    "Fetching available models...\r\n"
    "\x1b[32mgemini-4-neon-high\x1b[0m\tGemini Neon (High)\r\n"
    "gemini-4-neon-xhigh\tGemini Neon (XHigh)\n"
    "gemini-4-neon-medium\tGemini Neon (Medium)\n"
    "gemini-4-neon-low\tGemini Neon (Low)\n"
    "gemini-4-carbon-medium\tGemini Carbon (Medium)\n"
    "gemini-4-carbon-high\tGemini Carbon (High)\n"
    "gemini-4-carbon-low\tGemini Carbon (Low)\n"
    "gemini-helium-high\tGemini Helium (High)\n"
    "gemini-helium-xhigh\tGemini Helium (XHigh)\n"
    "gemini-helium-medium\tGemini Helium (Medium)\n"
    "gemini-helium-low\tGemini Helium (Low)\n"
    "gemini-4-hydrogen-high\tGemini Hydrogen (High)\n"
    "gemini-4-hydrogen-xhigh\tGemini Hydrogen (XHigh)\n"
    "gemini-4-hydrogen-medium\tGemini Hydrogen (Medium)\n"
    "gemini-4-hydrogen-low\tGemini Hydrogen (Low)\n"
    "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
    "gemini-pro-orchestrator\tOrchestrator (Carbon)\n"
    "gemini-trailing-\tBad Trailing Hyphen\n"
    "claude-sonnet-4-5\tClaude Sonnet 4.5 (PAYG)\n"
    "gpt-5-paid\tGPT 5 (PAYG)\n"
    "gemini-4-neon-high\tDuplicate Neon (High)\n"
)


class GeminiCatalogAndResolverTests(unittest.TestCase):
    def setUp(self):
        from agent_bridge import drift
        self.drift = drift
        self.catalog = drift._parse_gemini_models_output(SAMPLE_AGY_MODELS_OUTPUT)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_parse_gemini_models_output_filters_and_synthesizes(self):
        self.assertIsNotNone(self.catalog)
        slugs = [row["slug"] for row in self.catalog["models"]]
        self.assertIn("gemini-4-neon-high", slugs)
        self.assertIn("gemini-4-neon", slugs)
        self.assertIn("gemini-4-hydrogen-low", slugs)
        self.assertIn("gemini-pro-orchestrator", slugs)
        self.assertNotIn("claude-sonnet-4-5", slugs)
        self.assertNotIn("gpt-5-paid", slugs)
        self.assertNotIn("gemini-trailing-", slugs)
        self.assertEqual(len(slugs), len(set(slugs)))

        by_slug = {row["slug"]: row for row in self.catalog["models"]}
        self.assertEqual(
            [lvl["effort"] for lvl in by_slug["gemini-4-neon-high"]["supported_reasoning_levels"]],
            ["high", "default"],
        )
        self.assertEqual(
            [lvl["effort"] for lvl in by_slug["gemini-4-neon"]["supported_reasoning_levels"]],
            ["high", "xhigh", "medium", "low", "default"],
        )
        self.assertTrue(by_slug["gemini-4-neon"].get("synthesized_family"))
        self.assertEqual(
            [lvl["effort"] for lvl in by_slug["gemini-pro-orchestrator"]["supported_reasoning_levels"]],
            ["default"],
        )
        self.assertIsNone(self.drift._parse_gemini_models_output("Fetching available models...\n"))

    def test_admission_model_catalog_gemini_cache_failure_and_scrubbed_env(self):
        import os
        import subprocess
        from pathlib import Path
        from agent_bridge.backends import gemini_backend

        executable = Path(self.temp.name) / "configured-agy"
        executable.touch()
        executable.chmod(0o755)
        bridge = unittest.mock.Mock()
        bridge.peer.return_value = {"executable": str(executable)}
        now = [0.0]
        calls = []
        envs = []
        results = [
            None,
            subprocess.CompletedProcess([], 0, SAMPLE_AGY_MODELS_OUTPUT.encode(), b""),
            subprocess.CompletedProcess([], 0, SAMPLE_AGY_MODELS_OUTPUT.encode(), b""),
        ]

        def runner(argv, **kwargs):
            calls.append(argv)
            envs.append(kwargs.get("env") or {})
            return results.pop(0)

        poison = {key: "secret" for key in gemini_backend.BANNED_GEMINI_ENV_KEYS}
        with (
            patch.dict(os.environ, poison, clear=False),
            patch.object(self.drift, "_bridge", return_value=bridge),
            patch.object(self.drift.shutil, "which", side_effect=AssertionError("PATH lookup")),
        ):
            catalog = self.drift.admission_model_catalog(runner=runner, clock=lambda: now[0])
            self.assertIsNone(catalog("gemini"))
            first = catalog("gemini")
            self.assertIsNotNone(first)
            now[0] = 299
            self.assertEqual(catalog("gemini"), first)
            self.assertEqual(len(calls), 2)
            now[0] = 300
            self.assertEqual(catalog("gemini"), first)
        self.assertEqual(calls, [[str(executable.resolve()), "models"]] * 3)
        for env in envs:
            for banned in gemini_backend.BANNED_GEMINI_ENV_KEYS:
                self.assertNotIn(banned, env)
            self.assertEqual(env.get("AGENT_BRIDGE_DEPTH"), "1")

    def test_resolve_for_lane_gemini_production_cases_and_safety(self):
        cases = [
            ("gemini-3-pro", "high", "unavailable", "gemini-4-neon-high", "model_not_in_catalog"),
            ("gemini-neon", "high", "unavailable", "gemini-4-neon-high", "model_not_in_catalog"),
            ("auto", "medium", "unavailable", "gemini-4-neon-medium", "model_not_in_catalog"),
            ("Gemini Neon", "medium", "unavailable", "gemini-4-neon-medium", "model_not_in_catalog"),
            ("gemini-3-pro", "default", "unavailable", "gemini-4-neon-medium", "model_not_in_catalog"),
            ("gemini-4-hydrogen-low", "high", "unavailable", "gemini-4-hydrogen-high", "effort_mismatch"),
            ("gemini-4-neon-medium", "medium", "requested", "gemini-4-neon-medium", None),
            ("gemini-4-neon-medium", "default", "requested", "gemini-4-neon-medium", None),
            ("gemini-4-neon", "high", "requested", "gemini-4-neon", None),
            ("gemini-pro-orchestrator", "default", "requested", "gemini-pro-orchestrator", None),
            ("gemini-pro-orchestrator", "", "requested", "gemini-pro-orchestrator", None),
            ("gemini-pro-orchestrator", None, "requested", "gemini-pro-orchestrator", None),
            ("gemini-4-neon-high", "", "requested", "gemini-4-neon-high", None),
            ("Gemini-4-Neon-High", "high", "requested", "Gemini-4-Neon-High", None),
            ("gemini-pro-orchestrator", "medium", "unavailable", None, "effort_not_supported"),
            ("default", "high", "requested", "default", None),
        ]
        for model, effort, action, suggested, reason in cases:
            with self.subTest(model=model, effort=effort):
                req, dec = model_resolver.resolve_for_lane(
                    "gemini", model, effort, catalog=self.catalog, home=self.temp.name,
                )
                self.assertEqual(req, model)
                self.assertEqual(dec.action, action)
                self.assertEqual(dec.model, suggested)
                self.assertEqual(dec.reason, reason)

        # None catalog passes through unchanged (keeps offline fixtures green).
        _, none_dec = model_resolver.resolve_for_lane(
            "gemini", "pro", "medium", catalog=None, home=self.temp.name,
        )
        self.assertEqual(none_dec.action, "requested")

        # Reserved and no_auto_models exclusions are never suggested.
        from types import SimpleNamespace
        with (
            patch.object(
                model_resolver, "load_resolver_settings",
                return_value=(frozenset({"gemini-4-neon-high", "gemini-4-neon"}), {}),
            ),
            patch.object(
                model_resolver.autoroute, "load_policy",
                return_value=SimpleNamespace(reserved_models=("carbon",)),
            ),
        ):
            _, dec = model_resolver.resolve_for_lane(
                "gemini", "gemini-3-pro", "high",
                catalog=self.catalog, home=self.temp.name, state_root=self.temp.name,
            )
            self.assertEqual(dec.action, "unavailable")
            self.assertIsNone(dec.model)

        # With only neon excluded, pro falls back to carbon (never flash or orchestrator).
        with patch.object(
            model_resolver, "load_resolver_settings",
            return_value=(frozenset({"gemini-4-neon-high"}), {}),
        ):
            _, dec_carbon = model_resolver.resolve_for_lane(
                "gemini", "gemini-3-pro", "high",
                catalog=self.catalog, home=self.temp.name,
            )
            self.assertEqual((dec_carbon.action, dec_carbon.model), ("unavailable", "gemini-4-carbon-high"))

        # model_successors pin and None block respected.
        with patch.object(
            model_resolver, "load_resolver_settings",
            return_value=(frozenset(), {"legacy-gem": "gemini-4-carbon-high", "blocked-gem": None}),
        ):
            _, pinned = model_resolver.resolve_for_lane(
                "gemini", "legacy-gem", "high", catalog=self.catalog, home=self.temp.name,
            )
            self.assertEqual((pinned.action, pinned.model), ("unavailable", "gemini-4-carbon-high"))
            _, blocked = model_resolver.resolve_for_lane(
                "gemini", "blocked-gem", "high", catalog=self.catalog, home=self.temp.name,
            )
            self.assertEqual((blocked.action, blocked.model, blocked.reason), ("unavailable", None, "blocked_by_map"))
