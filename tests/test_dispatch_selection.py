"""Subscription selection with offline catalogs and a durable execution queue."""
import json
import os
import sys
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import platform_support
from test_execution_dispatcher import FakeExecutor
from test_gemini_execution import _git, _init_repo
from agent_bridge import config, drift, model_resolver, operator_settings
from agent_bridge.execution import codex_review
from agent_bridge.orchestration import autoroute, execution_queue, mcp
from agent_bridge.orchestration.execution_queue import ExecutionQueue, reserve_nothing
import building_host  # noqa: E402

setUpModule = building_host.available


def catalog(**models):
    return {"models": [{"slug": slug, "supported_reasoning_levels": [
        {"effort": effort} for effort in levels]} for slug, levels in models.items()]}


GEMINI_BASES = {
    "hydrogen": "gemini-4-hydrogen", "carbon": "gemini-4-carbon",
    "neon": "gemini-4-neon", "helium": "gemini-helium",
}
GEMINI_ROWS = [
    f"{base}-{effort}\t{family} {effort}"
    for family, base in GEMINI_BASES.items() for effort in ("low", "medium", "high")
] + [
    "gemini-pro-orchestrator-neon\tNeon Orchestrator",
    "gemini-pro-orchestrator\tCarbon Orchestrator",
]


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

    def test_bad_profile_candidates_rejected_at_load(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "overlay.json"
            for bad in (None, [], {"local": {}}, {"gemini": []}, {"gemini": {"other.hard": {}}},
                        {"gemini": {"review.hard": ["neon"]}},
                        {"gemini": {"review.hard": {"ultra": ["neon"]}}}):
                path.write_text(json.dumps({"dispatch_selection": {"profile_candidates": bad}}))
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "profile_candidates"):
                    config.load(str(path))
            for names in ("neon", [None], ["--flag"], ["neonish-carbon"], ["auto"]):
                bad = {"gemini": {"review.hard": {"standard": names}}}
                path.write_text(json.dumps({"dispatch_selection": {"profile_candidates": bad}}))
                with self.subTest(names=names), self.assertRaisesRegex(
                        ValueError, r"profile_candidates\.gemini\.review\.hard\.standard"):
                    config.load(str(path))

    def select_profile(self, provider, models, kind, difficulty, *, selection=None):
        if selection is None:
            selection = config.build_effective().dispatch_selection
        key = f"{kind}.{difficulty}"
        tier, effort = selection["table"][key]
        choice = model_resolver.auto_model(
            provider, tier, effort, selection["candidates"][provider], catalog=models,
            excluded=(), reserved=reserve_nothing,
            floor="standard" if kind == "design" or difficulty == "named_risk" else "light",
            profile_candidates=selection.get("profile_candidates", {}).get(provider, {}).get(key))
        return choice, effort

    def test_gemini_profiles_in_catalog_orders(self):
        routine_hard = {
            "lookup": [("helium", "light", "low")] * 2,
            "production": [("helium", "standard", "medium"), ("neon", "standard", "high")],
            "review": [("helium", "standard", "medium"), ("neon", "standard", "high")],
            "visual": [("helium", "standard", "medium"), ("neon", "standard", "medium")],
            "design": [("carbon", "top", "high")] * 2,
        }
        for rows in (GEMINI_ROWS, GEMINI_ROWS[::-1], GEMINI_ROWS[5:] + GEMINI_ROWS[:5]):
            models = drift._parse_gemini_models_output("\n".join(rows))
            for kind, expected in routine_hard.items():
                for difficulty, (family, tier, effort) in zip(
                        ("routine", "hard", "named_risk"), expected + [("carbon", "top", "high")]):
                    with self.subTest(kind=kind, difficulty=difficulty, first_row=rows[0]):
                        self.assertEqual(self.select_profile("gemini", models, kind, difficulty),
                                         ((f"{GEMINI_BASES[family]}-{effort}", tier, None), effort))

    def test_claude_and_codex_profile_snapshot(self):
        levels = ["low", "medium", "high"]
        models = catalog(**{slug: levels for slug in ("gpt-5", "gpt-5-pro", "gpt-5-codex", "gpt-5-mini")})
        snapshot = {
            "lookup": [("haiku", "gpt-5-mini", "light", "low")] * 2,
            "production": [("sonnet", "gpt-5-codex", "standard", "medium"),
                           ("sonnet", "gpt-5-codex", "standard", "high")],
            "review": [("sonnet", "gpt-5-codex", "standard", "medium"),
                       ("sonnet", "gpt-5-codex", "standard", "high")],
            "visual": [("sonnet", "gpt-5-codex", "standard", "medium")] * 2,
            "design": [("opus", "gpt-5-pro", "top", "high")] * 2,
        }
        for kind, expected in snapshot.items():
            for difficulty, (claude, codex, tier, effort) in zip(
                    ("routine", "hard", "named_risk"), expected + [("opus", "gpt-5-pro", "top", "high")]):
                with self.subTest(kind=kind, difficulty=difficulty):
                    self.assertEqual(self.select_profile("claude", None, kind, difficulty),
                                     ((claude, tier, None), effort))
                    # These older families have no visual model, and the choice says so.
                    note = ("no eligible model for gpt-terra, gpt-sol"
                            if kind == "visual" and difficulty != "named_risk" else None)
                    self.assertEqual(self.select_profile("codex", models, kind, difficulty),
                                     ((codex, tier, note), effort))

    def test_current_codex_families_cover_every_profile(self):
        # Names as the Codex CLI listed them in December 2026, newest first.
        models = catalog(**{slug: ["low", "medium", "high"] for slug in (
            "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-reserve", "gpt-6.1-terra", "gpt-6.1-sol",
            "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "codex-auto-review")})
        selection = config.build_effective().dispatch_selection
        family = {"lookup": "gpt-6-luna", "production": "gpt-6.2-sol", "review": "gpt-6.2-sol",
                  "visual": "gpt-6.1-terra", "design": "gpt-6.3-astra"}
        for kind in config.WORK_KINDS:
            for difficulty in config.DIFFICULTIES:
                expected = "gpt-6.3-astra" if difficulty == "named_risk" else family[kind]
                with self.subTest(kind=kind, difficulty=difficulty):
                    choice, _ = self.select_profile("codex", models, kind, difficulty)
                    self.assertEqual((choice[0], choice[2]), (expected, None))
                    # With the top family reserved, the work still gets a model.
                    key = f"{kind}.{difficulty}"
                    tier, effort = selection["table"][key]
                    held = model_resolver.auto_model(
                        "codex", tier, effort, selection["candidates"]["codex"], catalog=models, excluded=(),
                        reserved=lambda slug: "astra" if "astra" in slug else None,
                        profile_candidates=selection["profile_candidates"]["codex"].get(key))
                    self.assertEqual(held[0], "gpt-6.2-sol" if "astra" in expected else expected)

    def test_a_reserved_model_is_used_only_when_the_usual_one_is_not_available(self):
        selection = config.build_effective().dispatch_selection
        levels = ["low", "medium", "high"]
        def pick(provider, key, *slugs, excluded=()):
            tier, effort = selection["table"][key]
            models = None if provider == "claude" else catalog(**{slug: levels for slug in slugs})
            choice = model_resolver.auto_model(
                provider, tier, effort, selection["candidates"][provider], catalog=models, excluded=excluded,
                reserved=lambda slug: "saved" if "astra" in slug or slug == "opus" else None,
                profile_candidates=selection["profile_candidates"].get(provider, {}).get(key),
                floor="standard" if key.startswith("design") else "light")
            return choice and choice[:2]
        everything = ("gpt-7-astra", "gpt-7-sol", "gpt-7-luna")
        for key, slugs, expected in (
                ("review.hard", everything, ("gpt-7-sol", "standard")),
                ("review.hard", ("gpt-7-astra", "gpt-7-luna"), ("gpt-7-astra", "top")),
                ("review.hard", ("gpt-7-luna",), ("gpt-7-luna", "light")),
                ("lookup.routine", everything, ("gpt-7-luna", "light")),
                ("lookup.routine", ("gpt-7-astra", "gpt-7-sol"), ("gpt-7-sol", "standard")),
                ("visual.hard", ("gpt-7-astra", "gpt-7-luna"), ("gpt-7-astra", "top")),
                ("design.hard", everything, ("gpt-7-sol", "standard")),
                ("design.hard", ("gpt-7-astra", "gpt-7-luna"), ("gpt-7-astra", "top"))):
            with self.subTest(key=key, slugs=slugs):
                self.assertEqual(pick("codex", key, *slugs), expected)
        self.assertEqual(pick("claude", "review.hard"), ("sonnet", "standard"))
        self.assertEqual(pick("claude", "review.hard", excluded={"sonnet"}), ("opus", "top"))
        self.assertIsNone(pick("codex", "review.hard", "gpt-7-astra", excluded={"gpt-7-astra"}))

    def test_gemini_goes_up_a_tier_when_its_row_names_no_stronger_one(self):
        models = catalog(**{"gemini-4-neon-medium": ["medium"]})
        (model, tier, reason), _ = self.select_profile("gemini", models, "review", "routine")
        self.assertEqual((model, tier), ("gemini-4-neon-medium", "top"))
        self.assertIn("no eligible model in standard", reason)

    def test_codex_visual_work_can_fall_back_to_the_light_tier(self):
        models = catalog(**{"gpt-6-luna": ["low", "medium", "high"]})
        for difficulty in ("routine", "hard"):
            with self.subTest(difficulty=difficulty):
                (model, tier, reason), _ = self.select_profile("codex", models, "visual", difficulty)
                self.assertEqual((model, tier), ("gpt-6-luna", "light"))
                self.assertIn("no eligible model in standard", reason)

    def test_unconfigured_profiles_keep_legacy_selection(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "snapshot.json"
            snapshot = json.loads(Path(config.DEFAULT_CONFIG_PATH).read_text())
            selection = snapshot["dispatch_selection"]
            refinements = selection.pop("profile_candidates")
            models = catalog(**{"gemini-4-neon-medium": ["medium"], "gemini-helium-medium": ["medium"]})
            for refinement in (None, {}, {"gemini": {"lookup.hard": refinements["gemini"]["lookup.hard"]}}):
                if refinement is not None:
                    selection["profile_candidates"] = refinement
                path.write_text(json.dumps(snapshot))
                loaded = config.load(str(path)).dispatch_selection
                self.assertEqual(self.select_profile("gemini", models, "production", "routine",
                                                     selection=loaded),
                                 (("gemini-4-neon-medium", "standard", None), "medium"))

    def select(self, provider, models, *, tier="standard", effort="medium", reserved=(), excluded=(), floor="light"):
        choices = config.build_effective().dispatch_selection["candidates"][provider]
        return model_resolver.auto_model(
            provider, tier, effort, choices, catalog=models, excluded=excluded, floor=floor,
            reserved=lambda slug: autoroute.reserved_model_match(slug, reserved))

    def test_claude_alias_and_reservation(self):
        self.assertEqual(self.select("claude", None), ("sonnet", "standard", None))
        choice = self.select("claude", None, tier="top", reserved=("opus",), excluded=("SONNET",))
        self.assertEqual(choice[:2], ("haiku", "light"))
        self.assertIn("top, standard", choice[2])

    def test_a_reserved_model_is_the_last_choice_in_any_tier_down_to_the_floor(self):
        light = catalog(**{"gpt-7-luna": ["medium"]})
        self.assertEqual(self.select("codex", light, reserved=("luna",))[:2], ("gpt-7-luna", "light"))
        both = catalog(**{"gpt-7-luna": ["medium"], "gpt-7-sol": ["medium"]})
        self.assertEqual(self.select("codex", both, reserved=("sol",))[:2], ("gpt-7-luna", "light"))
        self.assertIsNone(self.select("codex", light, reserved=("luna",), floor="standard"))

    def test_a_row_below_the_floor_starts_at_the_floor(self):
        self.assertEqual(self.select("claude", None, tier="light", floor="standard")[:2], ("sonnet", "standard"))
        self.assertEqual(self.select("claude", None, tier="light", floor="standard", excluded=("sonnet",))[:2],
                         ("opus", "top"))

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
        self.policy = Path(autoroute.policy_path(str(root)))
        self.policy.parent.mkdir(parents=True, exist_ok=True)
        self.policy.write_text(json.dumps({"version": 1, "reserved_models": ["held"], "repos": {
            str(repo): {"classification": "synthetic", "allowed_routes": ["codex"]}}}))
        self.models = catalog(**{"gpt-5": ["medium", "high"]})
        self.executor = FakeExecutor()
        self.queue = ExecutionQueue(root / "queue", self.executor, model_reserved=reserve_nothing,
                                    home=str(root), model_catalog=lambda provider: self.models)
        self.stage = dict(state="owned", owner_id="owner", revision=1,
                          owner_route="codex", author_route="claude")
        router = SimpleNamespace(get=lambda *_: self.stage, require_execution_presence=lambda *_: None,
                                 require_live_execution_binding=lambda *_, **__: {
                                     **self.stage, "assignment": 1},
                                 clock=lambda: 100)
        local = SimpleNamespace(allowed_task_types=(), backend_id="fixture")
        self.tools = mcp.build_tools("claude", router, local, None,
                                     execution=self.queue, state_root=str(root))
        self.args = dict(provider="codex", repo=str(repo), brief=str(brief), base=base,
                         item_id="item", stage="implement", owner_id="owner", stage_revision=1)

    def dispatch(self, **kwargs):
        return self.tools["execution_dispatch"]["handler"]({**self.args, **kwargs})

    def test_a_review_too_large_for_codex_is_refused_before_it_is_queued(self):
        send = {**self.args, "head": "HEAD", "stage": "review"}
        for classification in ("synthetic", "client_derived"):
            entry = json.loads(self.policy.read_text())
            entry["repos"][self.args["repo"]]["classification"] = classification
            self.policy.write_text(json.dumps(entry))
            with self.subTest(classification), \
                    patch.object(mcp, "_execution_route_classifications", return_value=frozenset({classification})), \
                    patch.object(codex_review, "CODEX_MAX_INPUT_CHARACTERS", 60):
                refused = self.tools["review_dispatch"]["handler"](send)
                self.assertEqual(refused["error"], "review_dispatch_refused:review_too_large")
                self.assertIn("Split the commits into smaller ranges", refused["detail"])
        self.assertEqual(list(self.queue.root.glob("*/request.json")), [])

    def test_only_a_brief_the_queue_would_take_is_read_to_measure_it(self):
        folder = Path(self.args["brief"]).parent
        good, large = folder / "good.md", folder / "large.md"
        good.write_bytes(b"x" * 100_000)
        large.write_bytes(b"x" * 100_001)
        self.assertEqual(len(mcp._brief_to_measure(str(good))), 100_000)
        for refused in (str(large), str(folder), str(folder / "missing"), "good.md", None):
            with self.subTest(refused):
                self.assertEqual(mcp._brief_to_measure(refused), b"")
        platform_support.require_symlinks(self)
        (folder / "link.md").symlink_to(good)
        self.assertEqual(mcp._brief_to_measure(str(folder / "link.md")), b"")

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
        job = self.queue.submit(**args, effort="default",
                                work_profile={"kind": "visual", "difficulty": "hard"})
        self.assertEqual((job["model"], job["effort"]), ("gemini-4-neon-medium", "medium"))

    def test_gemini_family_fallbacks_and_receipts(self):
        args = {**self.args, "provider": "gemini", "caller": "claude",
                "classification": "synthetic", "check_active_sessions": False}
        self.models = drift._parse_gemini_models_output("\n".join(GEMINI_ROWS))
        for kind, difficulty, effort, missing, family, tier in (
                ("lookup", "hard", "low", ("helium",), "hydrogen", "light"),
                ("production", "routine", "medium", ("helium",), "hydrogen", "standard"),
                ("review", "hard", "high", ("neon",), "carbon", "top"),
                ("visual", "hard", "medium", ("neon",), "carbon", "top"),
                ("design", "routine", "high", ("carbon",), "neon", "standard"),
                ("lookup", "named_risk", "high", ("carbon",), "neon", "standard")):
            with self.subTest(kind=kind, difficulty=difficulty):
                rejected = {f"{GEMINI_BASES[missing[0]]}-{effort}"}
                with patch("agent_bridge.model_rejection_memory.active", return_value=rejected):
                    job = self.queue.submit(
                        **args, work_profile={"kind": kind, "difficulty": difficulty},
                        reserved_models=missing[1:])
                self.assertEqual((job["model"], job["tier"]), (f"{GEMINI_BASES[family]}-{effort}", tier))
                self.assertIn(f"no eligible model for {', '.join(missing)}", job["step_down_reason"])
                self.assertEqual(self.queue.status(job["job_id"])["step_down_reason"], job["step_down_reason"])

    def test_gemini_execution_and_review_use_profile_candidates(self):
        policy = json.loads(self.policy.read_text())
        policy["repos"][self.args["repo"]]["allowed_routes"] = ["gemini"]
        self.policy.write_text(json.dumps(policy))
        self.stage["owner_route"] = "gemini"
        self.queue._resolver_state_root = str(self.overlay.parent)
        self.executor.harnesses = SimpleNamespace(provider_executable=None)
        self.models = drift._parse_gemini_models_output("\n".join(GEMINI_ROWS))
        self.overlay.write_text(json.dumps({"dispatch_selection": {"profile_candidates": {
            "gemini": {"review.hard": {"standard": ["hydrogen", "neon"]}}}}}))
        with patch("agent_bridge.execution.gemini_sessions.check_active_conflict", return_value=None):
            execution = self.dispatch(provider="gemini")
        review = self.tools["review_dispatch"]["handler"]({
            **self.args, "provider": "gemini", "head": "HEAD", "stage": "review",
            "work_profile": {"kind": "review", "difficulty": "hard"}})
        for job, model, effort in ((execution, "gemini-helium-medium", "medium"),
                                   (review, "gemini-4-hydrogen-high", "high")):
            self.assertTrue(job["ok"], job)
            self.assertEqual((job["model"], job["effort"], job["tier"]), (model, effort, "standard"))

    def test_gemini_risk_profiles_refuse_flash_and_non_family_matches(self):
        self.models = drift._parse_gemini_models_output("\n".join(
            row for row in GEMINI_ROWS if "-carbon-" not in row and "-neon-" not in row
        ) + "\ngemini-carbonish-high\tNot a Carbon token\ngemini-4-neon-low\tWrong effort")
        args = {**self.args, "provider": "gemini", "caller": "claude",
                "classification": "synthetic", "check_active_sessions": False}
        for kind in config.WORK_KINDS:
            difficulties = config.DIFFICULTIES if kind == "design" else ("named_risk",)
            for difficulty in difficulties:
                with self.subTest(kind=kind, difficulty=difficulty):
                    with self.assertRaisesRegex(ValueError, "^auto_model_unavailable$"):
                        self.queue.submit(**args, work_profile={"kind": kind, "difficulty": difficulty})
        self.assertEqual(list(self.queue.root.iterdir()), [])

    def test_gemini_explicit_pro_and_flash_still_use_pinned_path(self):
        args = {**self.args, "provider": "gemini", "caller": "claude",
                "classification": "synthetic", "check_active_sessions": False}
        self.models = catalog(pro=["medium"], flash=["medium"])
        for model in ("pro", "flash"):
            job = self.queue.submit(**args, model=model)
            self.assertEqual((job["model"], job["model_selection"]), (model, "caller_pinned"))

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
        # Without its assignment a waiting review's claim can expire in the queue.
        request = json.loads((self.queue.root / job["job_id"] / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request["stage_assignment"], 1)

    def test_caller_cannot_replace_the_values_the_bridge_sets(self):
        forged = {"stage_assignment": None, "caller": "forged", "classification": "public",
                  "client_derived_admitted": True}
        review = {"head": "HEAD", "stage": "review"}
        for tool, plain, extra in (
            ("execution_dispatch", {}, {"kind": "review", "head": "HEAD", "author_provider": "claude"}),
            ("review_dispatch", review, {**review, "kind": "execution", "author_provider": "forged",
                                         "verify_argv": [["false"]]}),
        ):
            with self.subTest(tool=tool):
                requests = []
                for args in ({**self.args, **plain}, {**self.args, **extra, **forged}):
                    job = self.tools[tool]["handler"](args)
                    self.assertTrue(job["ok"], job)
                    requests.append(json.loads((self.queue.root / job["job_id"] / "request.json")
                                               .read_text(encoding="utf-8")))
                for key in ("stage_assignment", "caller", "classification", "kind", "head", "author_provider",
                            "client_derived_admitted"):
                    self.assertEqual(requests[1].get(key), requests[0].get(key), key)
                self.assertEqual(requests[1]["stage_assignment"], 1)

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
        self.assertIn("model_unavailable", self.dispatch(model="absent", effort="low")["error"])

    def test_a_reserved_model_is_saved_for_a_named_risk_a_full_model_or_a_request(self):
        policy = json.loads(self.policy.read_text())
        self.policy.write_text(json.dumps({**policy, "reserved_models": ["astra"]}))
        levels = ["low", "medium", "high"]
        self.models = catalog(**{"gpt-7-astra": levels, "gpt-7-sol": levels})
        review = self.tools["review_dispatch"]["handler"]
        for name, send in (("execution", lambda **more: self.dispatch(**more)),
                           ("review", lambda **more: review({**self.args, "head": "HEAD", **more}))):
            kind = {"execution": "production", "review": "review"}[name]
            hard, risk = ({"kind": kind, "difficulty": level} for level in ("hard", "named_risk"))
            with self.subTest(name):
                self.assertEqual(send(work_profile=hard)["model"], "gpt-7-sol")
                self.assertEqual(send(work_profile=risk)["model"], "gpt-7-astra")
                named = send(model="gpt-7-astra", effort="high")
                self.assertEqual((named["model"], named["model_selection"]), ("gpt-7-astra", "caller_pinned"))
                with patch("agent_bridge.model_rejection_memory.active", return_value={"gpt-7-sol"}):
                    self.assertEqual(send(work_profile=hard, effort="medium")["model"], "gpt-7-astra")

    FULL = "Codex review failed: Selected model is at capacity. Please try a different model."

    def run_with(self, *details):
        """Run the waiting job; each detail is one run's failure, None is a success."""
        answers = iter(details)

        def executor(request, _folder):
            self.ran.append((request["model"], request["effort"]))
            detail = next(answers)
            if detail is None:
                return FakeExecutor()(request, _folder)
            return {"returncode": 1, "harness_ok": False, "harness_status": "failed",
                    "harness_verdict": "read_failure", "error": "TaskError", "error_detail": detail}
        self.ran, self.queue.executor = [], executor
        for _ in details:
            self.queue.run_once("worker")

    def test_a_job_moves_to_another_model_when_its_own_is_full(self):
        levels = ["low", "medium", "high"]
        self.models = catalog(**{"gpt-7-astra": levels, "gpt-7-sol": levels, "gpt-7-luna": levels})
        self.queue._model_reserved = lambda slug: "astra" if "astra" in slug else None
        for name, send in (("execution", self.dispatch),
                           ("review", lambda **more: self.tools["review_dispatch"]["handler"](
                               {**self.args, "head": "HEAD", "stage": "review", **more}))):
            with self.subTest(name):
                job = send(idempotency_key=name)["job_id"]
                self.run_with(self.FULL, None)
                self.assertEqual(self.ran, [("gpt-7-sol", "medium"), ("gpt-7-astra", "medium")])
                done = self.queue.status(job)
                self.assertEqual((done["state"], done["model"], done["tier"], done["step_down_reason"]),
                                 ("complete", "gpt-7-astra", "top", "gpt-7-sol had no room"))
                self.assertFalse(self.queue.result(job).get("error"))
                # Asking again for the same work still finds the finished job.
                self.assertEqual(send(idempotency_key=name)["job_id"], job)

    @unittest.skipIf(os.name != "posix", "POSIX subprocess harness")
    def test_a_moved_job_runs_as_a_real_program_and_keeps_both_outputs(self):
        levels = ["low", "medium", "high"]
        self.models = catalog(**{"gpt-7-astra": levels, "gpt-7-sol": levels})
        harness = self.queue.root.parent / "harness.py"
        harness.write_text(
            "import json, sys\n"
            "if 'gpt-7-sol' in sys.argv:\n"
            f"    print(json.dumps({{'ok': False, 'status': 'failed', 'error': 'TaskError', 'error_detail': {self.FULL!r}}}))\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'ok': True, 'status': 'complete'}))\n", encoding="utf-8")
        self.queue.executor = execution_queue.SubprocessHarnessExecutor(execution_queue.Harnesses(
            codex=harness, claude=harness, python=Path(sys.executable)))
        job = self.dispatch()["job_id"]
        self.assertEqual(self.queue.run_once("worker")["state"], "queued")
        self.assertEqual(self.queue.run_once("worker")["state"], "complete")
        folder = self.queue.root / job
        self.assertIn("at capacity", (folder / "harness.stdout.1").read_text(encoding="utf-8"))
        self.assertNotIn("at capacity", (folder / "harness.stdout").read_text(encoding="utf-8"))

    def test_a_moved_job_stopped_before_it_was_sent_goes_back_in_line(self):
        levels = ["low", "medium", "high"]
        self.models = catalog(**{f"gpt-7-{name}": levels for name in ("astra", "sol", "luna")})
        job = self.dispatch()["job_id"]
        spawned = execution_queue.STEP_PROVIDER_SPAWNED

        def full(_request, folder):
            execution_queue._append_step(folder, spawned, "begin", 1.0, execution_queue._attempt_of(folder))
            return {"returncode": 1, "harness_ok": False, "harness_status": "failed",
                    "harness_verdict": "read_failure", "error": "TaskError", "error_detail": self.FULL}
        self.queue.executor = full
        for _ in range(execution_queue.MAX_RESUMES):
            self.queue.run_once("worker")
            self.assertEqual(self.queue.status(job)["state"], "queued")
        # Moves do not use up the restarts a job gets when its worker stops.
        for _ in range(execution_queue.MAX_RESUMES):
            self.queue.claim_next("worker")
            self.queue._recover_interrupted()
            self.assertEqual(self.queue.status(job)["state"], "queued")
        # Once this run has been sent, it is held as before.
        claim = self.queue.claim_next("worker")
        execution_queue._append_step(claim.directory, spawned, "begin", 1.0,
                                     execution_queue._attempt_of(claim.directory))
        self.queue._recover_interrupted()
        self.assertEqual(self.queue.status(job)["state"], "blocked")

    def test_a_job_stops_after_two_moves_and_keeps_the_reason(self):
        levels = ["low", "medium", "high"]
        self.models = catalog(**{f"gpt-7-{name}": levels for name in ("astra", "sol", "luna")} | {"gpt-7": levels})
        job = self.dispatch()["job_id"]
        self.run_with(self.FULL, self.FULL, self.FULL)
        self.assertEqual(len({model for model, _ in self.ran}), 3)
        self.assertEqual(self.queue.status(job)["state"], "failed")
        self.assertIn("at capacity", self.queue.result(job)["harness"]["error_detail"])
        self.assertIsNone(self.queue.run_once("worker"))

    def test_only_a_full_model_the_bridge_chose_is_replaced(self):
        levels = ["low", "medium", "high"]
        self.models = catalog(**{"gpt-7-astra": levels, "gpt-7-sol": levels})
        for index, (more, detail) in enumerate((
                ({"model": "gpt-7-sol", "effort": "high"}, self.FULL),
                ({}, "Codex review failed: some other problem"),
                ({}, "Quota pool exhausted. Contact your administrator to enable overages."))):
            with self.subTest(detail=detail, more=more):
                job = self.dispatch(idempotency_key=f"kept-{index}", **more)["job_id"]
                self.run_with(detail)
                self.assertEqual(self.ran[0][0], "gpt-7-sol")
                self.assertEqual(self.queue.status(job)["state"], "failed")

    def test_every_provider_words_for_a_full_model_are_known(self):
        for text in ("Codex exited with status 1: Selected model is at capacity. Please try a different model.",
                     "UNAVAILABLE (code 503): The service is currently unavailable.",
                     'Claude exited with status 1: API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}',
                     "API Error: Repeated 529 Overloaded errors"):
            self.assertRegex(text, execution_queue.MODEL_FULL)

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
