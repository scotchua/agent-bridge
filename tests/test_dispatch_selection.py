"""Subscription selection with offline catalogs and a durable execution queue."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_execution_dispatcher import FakeExecutor
from test_gemini_execution import _git, _init_repo
from agent_bridge import config, drift, model_resolver, operator_settings
from agent_bridge.orchestration import autoroute, mcp
from agent_bridge.orchestration.execution_queue import ExecutionQueue, reserve_nothing


def catalog(**models):
    return {"models": [{"slug": slug, "supported_reasoning_levels": [
        {"effort": effort} for effort in levels]} for slug, levels in models.items()]}


class SelectionTests(unittest.TestCase):
    def test_bad_full_snapshot_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "snapshot.json"
            snapshot = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())
            snapshot["dispatch_selection"]["table"] = {}
            path.write_text(json.dumps(snapshot))
            with self.assertRaisesRegex(ValueError, "dispatch_selection"):
                config.load(str(path))

    def test_bad_config_rejected_at_load(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "overlay.json"
            for bad in (None, {"table": []}, {"table": {"other.hard": ["top", "high"]}},
                        {"table": {"production.routine": ["top"]}},
                        {"table": {"review.hard": ["heavy", "high"]}},
                        {"table": {"visual.routine": ["light", "auto"]}},
                        {"candidates": {"local": {}}},
                        {"candidates": {"codex": {"light": "gpt"}}},
                        {"candidates": {"claude": {"top": ["--flag"]}}}):
                path.write_text(json.dumps({"dispatch_selection": bad}))
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "dispatch_selection"):
                    config.load(str(path))

    def select(self, provider, models, *, tier="standard", effort="medium", reserved=(), excluded=()):
        choices = config.build_effective().dispatch_selection["candidates"][provider]
        return model_resolver.auto_model(
            provider, tier, effort, choices, catalog=models, excluded=excluded,
            reserved=lambda slug: autoroute.reserved_model_match(slug, reserved))

    def test_claude_alias_and_reservation(self):
        self.assertEqual(self.select("claude", None), ("sonnet", "standard", None))
        choice = self.select("claude", None, tier="top", reserved=("opus",), excluded=("SONNET",))
        self.assertEqual(choice[:2], ("haiku", "light"))
        self.assertIn("top, standard", choice[2])

    def test_codex_requires_catalog_and_effort(self):
        for models in (None, {}, catalog(), catalog(**{"gpt-5": ["low"]})):
            self.assertIsNone(self.select("codex", models))
        models = catalog(**{"gpt-5": ["medium"], "gpt-5-codex": ["medium"]})
        self.assertEqual(self.select("codex", models)[0], "gpt-5-codex")
        self.assertEqual(self.select("codex", models, reserved=("codex",))[0], "gpt-5")

    def test_gemini_uses_real_suffix_and_skips_orchestrators(self):
        models = drift._parse_gemini_models_output(
            "gemini-pro-orchestrator\tOrchestrator\n"
            "gemini-4-neon-high\tHigh\ngemini-4-neon-medium\tMedium\n"
            "gemini-4-hydrogen-low\tLow\n")
        self.assertEqual(self.select("gemini", models)[0], "gemini-4-neon-medium")
        self.assertEqual(self.select("gemini", models, tier="light", effort="low")[0],
                         "gemini-4-hydrogen-low")
        self.assertIsNone(self.select("gemini", models, excluded=("gemini-4-neon-medium",)))
        self.assertIsNone(self.select("gemini", catalog(**{"gemini-pro-orchestrator": ["medium"]})))
        self.assertEqual(self.select("gemini", catalog(**{"gemini-pro-medium": []}))[0],
                         "gemini-pro-medium")
        self.assertIsNone(self.select("gemini", catalog(**{"gemini-pro": ["default"]}),
                                      effort="default"))

    def test_effort_encoded_or_unavailable_on_a_pin(self):
        self.assertEqual(model_resolver.dispatch_effort("gemini", "gemini-pro-high", "low"), "high")
        self.assertEqual(model_resolver.dispatch_effort("gemini", "gemini-pro-orchestrator", "medium"),
                         "default")
        self.assertEqual(model_resolver.dispatch_effort("aider", "manual", "high"), "default")


class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.overlay = root / "overlay.json"
        self.overlay.write_text("{}")
        self.settings = root / "operator-settings.json"
        self.enterContext(patch.dict(os.environ, {
            config.CONFIG_ENV: str(self.overlay), operator_settings.STATE_ENV: str(root)}))
        repo, base = _init_repo(root)
        (repo / "app.py").write_text("change\n")
        _git(repo, "commit", "-qam", "change")
        brief = root / "brief.md"
        brief.write_text("Synthetic change")
        policy = Path(autoroute.policy_path(str(root)))
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({"version": 1, "reserved_models": ["held"], "repos": {
            str(repo): {"classification": "synthetic", "allowed_routes": ["codex"]}}}))
        self.models = catalog(**{"gpt-5": ["medium", "high"]})
        self.executor = FakeExecutor()
        self.queue = ExecutionQueue(root / "queue", self.executor, model_reserved=reserve_nothing,
                                    home=str(root), model_catalog=lambda provider: self.models)
        stage = dict(state="owned", owner_id="owner", revision=1,
                     owner_route="codex", author_route="claude")
        router = SimpleNamespace(get=lambda *_: stage, require_execution_presence=lambda *_: None,
                                 clock=lambda: 100)
        local = SimpleNamespace(allowed_task_types=(), backend_id="fixture")
        self.tools = mcp.build_tools("claude", router, local, None,
                                     execution=self.queue, state_root=str(root))
        self.args = dict(provider="codex", repo=str(repo), brief=str(brief), base=base,
                         item_id="item", stage="implement", owner_id="owner", stage_revision=1)

    def dispatch(self, **kwargs):
        return self.tools["execution_dispatch"]["handler"]({**self.args, **kwargs})

    def test_auto_retry_survives_catalog_change(self):
        first = self.dispatch(idempotency_key="retry")
        self.assertTrue(first["ok"], first)
        self.models = catalog()
        self.overlay.write_text(json.dumps({"dispatch_selection": None}))
        retry = self.dispatch(idempotency_key="retry")
        self.assertEqual(retry.get("job_id"), first["job_id"], retry)
        conflict = self.dispatch(idempotency_key="retry", effort="high")
        self.assertIn("idempotency_conflict", conflict["error"])

    def test_pin_ignores_broken_selection_config(self):
        self.overlay.write_text(json.dumps({"dispatch_selection": None}))
        job = self.dispatch(model="gpt-5", effort="medium")
        self.assertTrue(job["ok"], job)
        self.assertIsNone(job["tier"])

    def test_risk_floor_refuses_light(self):
        self.overlay.write_text(json.dumps({"dispatch_selection": {
            "candidates": {"codex": {"top": [], "standard": [], "light": ["gpt-5"]}}}}))
        for profile in ({"kind": "design", "difficulty": "routine"},
                        {"kind": "production", "difficulty": "named_risk"}):
            with self.subTest(profile=profile):
                self.assertEqual(self.dispatch(work_profile=profile)["error"], "auto_model_unavailable")

    def test_gemini_dispatch_suffix_default_and_orchestrator(self):
        self.models = drift._parse_gemini_models_output(
            "gemini-pro-orchestrator\tOrchestrator\ngemini-4-neon-medium\tMedium\n")
        args = {**self.args, "provider": "gemini", "caller": "claude",
                "classification": "synthetic", "check_active_sessions": False}
        job = self.queue.submit(**args, effort="default")
        self.assertEqual((job["model"], job["effort"]), ("gemini-4-neon-medium", "medium"))

    def test_claude_dispatch_alias(self):
        self.queue._model_catalog = lambda provider: None
        args = {**self.args, "provider": "claude", "caller": "codex",
                "classification": "synthetic", "verify_argv": [["python3", "-m", "unittest"]]}
        job = self.queue.submit(**args)
        self.assertEqual(job["model"], "sonnet")

    def test_review_skips_excluded_and_reserved_then_steps_down(self):
        self.overlay.write_text(json.dumps({"dispatch_selection": {
            "table": {"review.routine": ["top", "high"]},
            "candidates": {"codex": {"top": ["held", "excluded"], "standard": ["second"]}}}}))
        self.settings.write_text(json.dumps({"version": 1, "no_auto_models": ["excluded"]}))
        self.models = catalog(held=["high"], excluded=["high"], second=["high"])
        job = self.tools["review_dispatch"]["handler"]({**self.args, "head": "HEAD", "stage": "review"})
        self.assertTrue(job["ok"], job)
        self.assertEqual((job["model"], job["tier"]), ("second", "standard"))
        self.assertIn("top", job["step_down_reason"])

    def test_omission_both_tools_and_durable_receipts(self):
        for tool, kind, extra in (("execution_dispatch", "production", {}),
                                  ("review_dispatch", "review", {"head": "HEAD", "stage": "review"})):
            schema = self.tools[tool]["inputSchema"]
            self.assertFalse({"model", "effort", "work_profile"} & set(schema["required"]))
            job = self.tools[tool]["handler"]({**self.args, **extra})
            self.assertTrue(job["ok"], job)
            key = {"job_id": job["job_id"]}
            directory = self.queue.root / job["job_id"]
            status = self.tools["execution_status"]["handler"](key)
            self.queue.run_once("offline")
            result = self.tools["execution_result"]["handler"](key)
            self.assertEqual(result["state"], "complete", result)
            expected = dict(model_selection="auto", model_requested="auto", tier="standard",
                            work_profile={"kind": kind, "difficulty": "routine"},
                            model="gpt-5", model_resolved="gpt-5", effort="medium", step_down_reason=None)
            for record in (job, status, result, json.loads((directory / "request.json").read_text()),
                           json.loads((directory / "receipt.json").read_text()), self.executor.requests[-1]):
                self.assertEqual({k: record[k] for k in expected}, expected)

    def test_overrides_exclusions_and_step_down(self):
        self.overlay.write_text(json.dumps({"dispatch_selection": {
            "table": {"lookup.routine": ["top", "high"]},
            "candidates": {"codex": {"top": ["held", "excluded"], "standard": ["second", "first"]}}}}))
        self.settings.write_text(json.dumps({"version": 1, "no_auto_models": ["EXCLUDED"]}))
        self.models = catalog(first=["high"], second=["high"], held=["high"], excluded=["high"])
        job = self.dispatch(model="auto", effort="auto", work_profile={"kind": "lookup", "difficulty": "routine"})
        self.assertTrue(job["ok"], job)
        self.assertEqual((job["model"], job["tier"], job["effort"]), ("second", "standard", "high"))
        self.assertIn("top", job["step_down_reason"])
        self.assertEqual(self.queue.status(job["job_id"])["step_down_reason"], job["step_down_reason"])

    def test_pin_and_mixed_inputs(self):
        self.settings.write_text(json.dumps({"no_auto_models": ["manual"]}))
        self.models = catalog(**{"manual": [], "gpt-5": ["high"]})
        job = self.dispatch(model="manual", effort="low")
        self.assertEqual((job["model_selection"], job["model"], job["effort"]),
                         ("caller_pinned", "manual", "low"))
        self.assertEqual(self.dispatch(model="manual")["effort"], "medium")
        self.assertEqual(self.dispatch(effort="high")["model"], "gpt-5")
        self.assertIn("model_reserved_to_operator", self.dispatch(model="held", effort="high")["error"])
        self.assertIn("model_unavailable", self.dispatch(model="absent", effort="low")["error"])

    def test_auto_cannot_switch_to_paid_or_ignore_remembered_rejections(self):
        with patch("agent_bridge.model_rejection_memory.active", return_value={"gpt-5"}):
            self.assertEqual(self.dispatch()["error"], "auto_model_unavailable")
        with self.assertRaisesRegex(ValueError, "auto_model_unavailable"):
            self.queue.submit(**{**self.args, "provider": "aider"}, caller="claude",
                              classification="synthetic")
        self.assertEqual(list(self.queue.root.iterdir()), [])

    def test_named_risk_precedes_kind_and_refusals_publish_nothing(self):
        for profile in (None, {}, {"kind": "design"}, {"kind": "review", "difficulty": "easy"},
                        {"kind": "visual", "difficulty": "hard", "extra": True}):
            self.assertEqual(self.dispatch(work_profile=profile)["error"], "work_profile_invalid")
        self.models = None
        self.assertEqual(self.dispatch()["error"], "auto_model_unavailable")
        self.assertEqual(list(self.queue.root.iterdir()), [])
        self.models = catalog(**{"gpt-5-pro": ["high"]})
        job = self.dispatch(work_profile={"kind": "lookup", "difficulty": "named_risk"})
        self.assertEqual((job["tier"], job["effort"]), ("top", "high"))
