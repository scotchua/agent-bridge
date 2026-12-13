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
