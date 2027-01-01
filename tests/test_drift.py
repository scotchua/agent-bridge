"""Offline contracts for doctor drift checks and the nightly schedule.

Every test has an empty temporary PATH and HOME.  The subprocess guard makes
an accidental return to host PATH discovery fail before it can touch a CLI.
"""
from __future__ import annotations

import ast
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent_bridge import claude_token, drift


def completed(text: str = "", code: int = 0):
    return subprocess.CompletedProcess([], code, text.encode(), b"")


class IsolatedDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.object(claude_token, "child_auth_env", return_value={}))
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.bin = self.home / "empty-bin"; self.bin.mkdir()
        self.config = self.home / "orchestration.json"; self.config.write_text("{}")
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.bin)}, clear=False)
        self.env.start()
        real_run = subprocess.run
        def guarded(argv, *args, **kwargs):
            for arg in argv:
                if isinstance(arg, str) and os.path.isabs(arg):
                    self.assertTrue(Path(arg).resolve().is_relative_to(self.home.resolve()), f"host subprocess path: {arg}")
            return real_run(argv, *args, **kwargs)
        self.guard = mock.patch("agent_bridge.drift.subprocess.run", side_effect=guarded)
        self.guard.start()
        def guarded_run(argv, **kwargs):
            for arg in argv:
                if isinstance(arg, str) and os.path.isabs(arg):
                    self.assertTrue(Path(arg).resolve().is_relative_to(self.home.resolve()), f"host _run path: {arg}")
            return completed()
        self.run_guard = mock.patch.object(drift, "_run", side_effect=guarded_run)
        self.run_guard.start()

    def tearDown(self) -> None:
        self.run_guard.stop(); self.guard.stop(); self.env.stop(); self.temp.cleanup()

    def bridge(self, executable: Path):
        value = mock.Mock()
        value.peer.return_value = {"executable": str(executable), "model": "good"}
        value.peer_reasoning_effort.return_value = "low"
        return value

    def runner(self, calls: list[list[str]]):
        def run(argv, **kwargs):
            calls.append(list(argv))
            if argv[-2:] == ["exec", "--help"] or argv[-3:] == ["exec", "resume", "--help"]:
                return completed(" ".join(drift.CODEX_FLAGS))
            if argv[-2:] == ["debug", "models"]:
                return completed(json.dumps({"models": [{"slug": "good", "supported_reasoning_levels": [{"effort": "low"}]}]}))
            if len(argv) > 1 and argv[1] == "exec":
                return completed('{"type":"thread.started","thread_id":"fixture"}\n{"type":"turn.completed","message":"DRIFT_DOCTOR_WORD"}')
            if argv[-1:] == ["--version"]:
                return completed("1.0")
            return completed()
        return run

    def test_doctor_reports_rulebook_without_holding_work(self):
        from agent_bridge.rulebook import cli, init
        root = self.home / "rules"
        init.initialize(root)
        bridge = self.bridge(self.home / "codex")
        bridge.rulebook = {}

        def check_line(expected):
            report = drift.doctor(str(self.config), home=str(self.home), bridge=bridge,
                                  runner=self.runner([]), live_components=set())
            self.assertFalse(any("rulebook" in item.lower() for item in report["needs_you"]))
            with mock.patch.object(drift, "doctor", return_value=report), mock.patch("builtins.print") as output:
                drift.main([])
            lines = [call.args[0] for call in output.call_args_list if call.args[0].startswith("Rulebook:")]
            self.assertEqual(lines, [expected])

        check_line("Rulebook: unset")
        bridge.rulebook = {"path": str(root)}
        check_line("Rulebook: ok (version 1)")
        policy = root / "TEAM-POLICY.md"
        policy.write_text("Version: 1\nuser@example.com\n")
        check_line("Rulebook: broken (manifest hash mismatch)")
        cli.refresh(root)
        check_line("Rulebook: flagged (scan_flagged)")

    def test_ollama_version_is_stable_when_server_stops(self) -> None:
        executable = str(self.bin / "ollama")
        server_up = mock.Mock(return_value=completed("ollama version is 0.40.18\n"))
        server_down = mock.Mock(return_value=completed(
            "Warning: could not connect to a running Ollama instance\n"
            "Warning: client version is 0.40.18\n"))
        up_version = drift._version(executable, server_up)
        down_version = drift._version(executable, server_down)
        self.assertEqual(up_version, "ollama version is 0.40.18")
        self.assertEqual(down_version, up_version)
        baseline = self.inventory()
        baseline["ollama"] = {"version": up_version}
        current = {**baseline, "ollama": {"version": down_version}}
        self.assertNotIn("ollama", drift.changes(current, baseline))

    def test_version_with_only_warnings_without_client_version_is_unknown(self) -> None:
        for output in (
            "Warning: could not connect to a running Ollama instance\n",
            "\n Warning: could not connect to a running Ollama instance\n"
            "Warning: client version is \n",
            "Warning: client version is multiple tokens\n",
        ):
            with self.subTest(output=output):
                runner = mock.Mock(return_value=completed(output))
                self.assertIsNone(drift._version(str(self.bin / "ollama"), runner))

    def test_version_uses_first_nonempty_nonwarning_line(self) -> None:
        for output in (
            "\nollama version is 0.40.18\nsecond line\n",
            " Warning: could not connect to a running Ollama instance\n"
            "\nollama version is 0.40.18\n",
            "Warning: client version is 0.40.17\nollama version is 0.40.18\n",
        ):
            with self.subTest(output=output):
                runner = mock.Mock(return_value=completed(output))
                self.assertEqual(drift._version(str(self.bin / "ollama"), runner),
                                 "ollama version is 0.40.18")

    def test_version_preserves_normal_codex_and_claude_output(self) -> None:
        for name, version in (("codex", "codex-cli 1.0"), ("claude", "1.0 (Claude Code)")):
            with self.subTest(name=name):
                runner = mock.Mock(return_value=completed(version + "\n"))
                self.assertEqual(drift._version(str(self.bin / name), runner), version)

    def test_inventory_reports_gemini_binary_version_and_unknown_workspace_hook(self) -> None:
        agy = self.home / "agy"
        agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        agy.chmod(0o700)
        bridge = self.bridge(self.home / "codex")
        bridge.peer.return_value = {"executable": str(agy)}
        with mock.patch.object(drift, "_executable", side_effect=lambda name, _: str(agy) if name == "gemini" else None):
            current = drift.inventory(str(self.config), home=str(self.home), bridge=bridge,
                                      runner=lambda *_args, **_kwargs: completed("agy 1.6.0\n"))
        self.assertEqual(current["executables"]["gemini"]["version"], "agy 1.6.0")
        self.assertEqual(current["hooks"]["gemini"]["status"], "unknown")

    def test_codex_probe_uses_configured_and_default_home(self) -> None:
        from agent_bridge.execution import codex_task
        environments = []
        def runner(argv, **kwargs):
            environments.append(kwargs["env"])
            return completed('{"type":"thread.started","thread_id":"fixture"}\n{"type":"turn.completed","message":"DRIFT_DOCTOR_WORD"}')
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "must-not-leak"}):
            for configured in ("~/isolated-codex", None):
                drift.run_cli_check("codex", {"path": "/fixture/codex"}, codex_home=configured, runner=runner)
        self.assertEqual(environments[0]["CODEX_HOME"], str(self.home / "isolated-codex"))
        self.assertEqual(environments[1]["CODEX_HOME"], str(codex_task.DEFAULT_CODEX_HOME))
        for env in environments:
            self.assertNotIn("OPENAI_API_KEY", env)

    def test_doctor_passes_configured_codex_home(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        bridge = self.bridge(self.home / "codex")
        bridge.peer.return_value["codex_home"] = "~/configured-codex"
        environments = []
        def runner(argv, **kwargs):
            if "debug" in argv:
                return completed('{"models": [{"slug": "good", "supported_reasoning_levels": [{"effort": "low"}]}]}')
            if "--help" in argv:
                return completed(" ".join(drift.CODEX_FLAGS))
            if len(argv) > 1 and argv[1] == "exec":
                environments.append(kwargs["env"])
                return completed('{"type":"thread.started","thread_id":"fixture"}\n{"type":"turn.completed","message":"DRIFT_DOCTOR_WORD"}')
            return completed()
        with mock.patch.object(drift, "inventory", side_effect=[current, current]), \
             mock.patch.dict(os.environ, {"OPENAI_API_KEY": "must-not-leak"}):
            drift.doctor(str(self.config), home=str(self.home), bridge=bridge, runner=runner, live_components={"codex"})
        self.assertEqual(len(environments), 2)
        for env in environments:
            self.assertEqual(env["CODEX_HOME"], str(self.home / "configured-codex"))
            self.assertNotIn("OPENAI_API_KEY", env)

    def test_doctor_checks_the_consumers_codex_version_floor(self) -> None:
        source = self.home / ".claude/plugins/cache/market/firm-tools/9.0/skills/codex-job-runner/bridge.py"
        source.parent.mkdir(parents=True)
        source.write_text('PINNED_CODEX_VERSION = "0.160.1"\n', encoding="utf-8")
        promotion = source.parent / "upgrade" / "promotion.py"
        promotion.parent.mkdir()
        current = self.inventory(codex=self.bin / "codex")
        for declaration, installed, allowed in (
            ("MIN_CODEX_VERSION = (0, 156, 1)", "0.156.0", False),
            ("MIN_CODEX_VERSION = (0, 156, 1)", "0.156.1", True),
            ("MIN_CODEX_VERSION = (0, 156, 1)", "0.156.2", True),
            ("MIN_CODEX_VERSION = (0, 156, 1)", "0.158.0", True),
            (None, "0.158.0", False),
            (None, "0.178.0", True),
            ("MIN_CODEX_VERSION = compute_floor()", "0.158.0", False),
            (None, "0.178.0-beta.1", False),
            (None, "malformed", False),
        ):
            with self.subTest(declaration=declaration, installed=installed):
                if declaration is None:
                    promotion.unlink(missing_ok=True)
                else:
                    promotion.write_text(f'raise RuntimeError("Do not import")\n{declaration}\n',
                                         encoding="utf-8")
                floor = "0.156.1" if declaration and declaration.endswith("(0, 156, 1)") else "0.160.1"
                current["consumers"] = drift._consumer_pins(str(self.home))
                current["executables"]["codex"]["version"] = (
                    installed if installed == "malformed" else f"codex-cli {installed}"
                )
                with mock.patch.object(drift, "inventory", return_value=current), \
                     mock.patch.object(drift, "_npm_version_for_executable", return_value=None):
                    report = drift.doctor(str(self.config), home=str(self.home), live_components=set())
                check = report["checks"]["consumer_pins"]
                self.assertIs(check["ok"], allowed)
                self.assertEqual(check["status"], "ok" if allowed else "needs_you")
                self.assertEqual(report["consumers"][0]["floor"], floor)
                self.assertEqual(report["consumers"][0]["version"], "0.160.1")
                message = " ".join(report["needs_you"])
                self.assertNotIn("update that pin", message)
                if not allowed:
                    self.assertIn(f"at or above {floor}. Installed Codex version is {installed}.", message)

    def test_doctor_checks_installed_codex_copies_only_with_a_consumer(self) -> None:
        selected = self.home / "selected-codex"
        selected.touch()
        on_path = self.bin / "codex"
        on_path.touch()
        on_path.chmod(0o700)
        current = self.inventory(codex=selected)
        current["executables"]["codex"]["version"] = "codex-cli 0.160.1"
        for consumers in ([], [{"name": "firm-tools codex-job-runner", "version": "0.160.1"}]):
            with self.subTest(has_consumer=bool(consumers)):
                current["consumers"] = consumers
                runner = mock.Mock(return_value=completed("codex-cli 0.160.2"))
                with mock.patch.object(drift, "inventory", return_value=current):
                    report = drift.doctor(str(self.config), home=str(self.home), live_components=set(),
                                          runner=runner)
                self.assertEqual(report["checks"]["consumer_pins"]["ok"], not consumers)
                self.assertEqual("Installed Codex versions disagree" in " ".join(report["needs_you"]),
                                 bool(consumers))
                version_calls = [call.args[0] for call in runner.call_args_list
                                 if call.args[0][-1:] == ["--version"]]
                self.assertEqual(version_calls, [[str(on_path), "--version"]] if consumers else [])

    def test_doctor_reports_a_launcher_record_failure_without_aborting(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift.python_runtime, "record", return_value=None):
            report = drift.doctor(str(self.config), home=str(self.home),
                                  bridge=self.bridge(self.home / "codex"),
                                  runner=lambda *_args, **_kwargs: completed())
        self.assertIn("launcher_python_record_failed", report["needs_you"])

    def test_consumer_cli_prefix_compares_with_npm_version(self) -> None:
        source = self.home / ".claude/plugins/cache/market/firm-tools/9.0/skills/codex-job-runner/bridge.py"
        source.parent.mkdir(parents=True)
        for pin, matches in (("codex-cli 0.160.1", True), (" codex-cli 0.160.1 ", True),
                             ("codex-cli 0.160.2", False), ("codex-cli 0.160.1-beta.1", False)):
            with self.subTest(pin=pin):
                source.write_text(f'PINNED_CODEX_VERSION = "{pin}"\n')
                current = self.inventory()
                current["consumers"] = drift._consumer_pins(str(self.home))
                with mock.patch.object(drift, "inventory", return_value=current), \
                     mock.patch.object(drift, "_npm_version_for_executable", return_value="0.160.1"):
                    report = drift.doctor(str(self.config), home=str(self.home))
                self.assertEqual(report["checks"]["consumer_pins"]["ok"], matches)
                self.assertEqual(any("requires a stable Codex version" in line for line in report["needs_you"]),
                                 not matches)
                self.assertEqual(report["consumers"][0]["version"], pin)

    def test_model_catalog_verdicts(self) -> None:
        missing = drift._model_check("/ignored", configured_model="missing", configured_effort="low", default_model=None, runner=lambda *a, **k: completed('{"models": []}'))
        unsupported = drift._model_check("/ignored", configured_model="good", configured_effort="high", default_model=None, runner=lambda *a, **k: completed('{"models":[{"slug":"good","supported_reasoning_levels":[{"effort":"low"}]}]}'))
        unknown = drift._model_check("/ignored", configured_model="good", configured_effort="low", default_model=None, runner=lambda *a, **k: None)
        self.assertFalse(missing["ok"]); self.assertFalse(unsupported["ok"]); self.assertIsNone(unknown["ok"])

    def test_pinned_model_check_ignores_cli_default_model(self) -> None:
        catalog = lambda *a, **k: completed('{"models":[{"slug":"good","supported_reasoning_levels":[{"effort":"low"}]}]}')
        pinned = drift._model_check("/ignored", configured_model="good", configured_effort="low",
                                    default_model="newer-only", runner=catalog)
        self.assertEqual(pinned, {"ok": True, "status": "ok"})
        # A missing pinned model, or an unsupported effort, is still reported.
        missing = drift._model_check("/ignored", configured_model="gone", configured_effort="low",
                                     default_model="good", runner=catalog)
        self.assertEqual(missing["status"], "needs_you"); self.assertIn("gone", missing["reason"])
        effort = drift._model_check("/ignored", configured_model="good", configured_effort="high",
                                    default_model="newer-only", runner=catalog)
        self.assertEqual(effort["status"], "needs_you"); self.assertIn("reasoning effort high", effort["reason"])
        self.assertNotIn("newer-only", effort["reason"])
        # With no pinned model (or codex_task's "default", which passes no -m)
        # the config default is still checked, as a conservative check.
        unpinned = drift._model_check("/ignored", configured_model=None, configured_effort=None,
                                      default_model="newer-only", runner=catalog)
        self.assertFalse(unpinned["ok"]); self.assertIn("newer-only", unpinned["reason"])
        spelled_default = drift._model_check("/ignored", configured_model="default", configured_effort=None,
                                             default_model="good", runner=catalog)
        self.assertFalse(spelled_default["ok"])  # "default" itself is not a catalog slug

    def test_pinned_model_check_keeps_retirement_paths(self) -> None:
        catalog = lambda *a, **k: completed('{"models":[{"slug":"good","supported_reasoning_levels":[{"effort":"low"}]}]}')
        bridge = self.bridge(Path("/ignored"))
        held = {"state": "held", "reason": "consent_missing"}
        with mock.patch.object(drift, "_record_retirement", return_value=held):
            report = drift._model_check("/ignored", configured_model="gone", configured_effort="low",
                                        default_model="newer-only", runner=catalog, bridge=bridge)
        self.assertEqual(report["status"], "needs_you")
        self.assertEqual(report["reason"], drift._RETIREMENT_MESSAGES["consent_missing"])
        with mock.patch.object(drift, "_record_retirement", return_value={"state": "candidate"}):
            report = drift._model_check("/ignored", configured_model="gone", configured_effort="low",
                                        default_model="newer-only", runner=catalog, bridge=bridge)
        self.assertEqual(report["status"], "pending")
        with mock.patch.object(drift, "_record_retirement", return_value={"state": "ok"}):
            report = drift._model_check("/ignored", configured_model="gone", configured_effort="low",
                                        default_model="newer-only", runner=catalog, bridge=bridge)
        self.assertEqual(report, {"ok": True, "status": "ok"})

    def test_doctor_does_not_fail_codex_on_cli_default_model_outside_catalog(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current["codex_default_model"] = "newer-only"
        def free_ok(argv, **kwargs):
            if "debug" in argv:
                return completed('{"models":[{"slug":"good","supported_reasoning_levels":[{"effort":"low"}]}]}')
            return completed(" ".join(drift.CODEX_FLAGS if "codex" in argv[0] else drift.CLAUDE_FLAGS))
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_cli_check", return_value={"ok": True}):
            report = drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"), runner=free_ok)
        self.assertEqual(report["checks"]["codex_models"], {"ok": True, "status": "ok"})
        self.assertFalse(any("newer-only" in line for line in report["needs_you"]))
        self.assertNotEqual(report["checks"].get("codex", {}).get("reason"), "model_check_failed")

    def test_quick_check_does_not_alert_on_cli_default_model_outside_catalog(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current["codex_default_model"] = "newer-only"
        catalog = lambda *a, **k: completed('{"models":[{"slug":"good","supported_reasoning_levels":[{"effort":"low"}]}]}')
        bridge = self.bridge(self.home / "codex"); bridge.state_root = str(self.home / "state")
        from agent_bridge import model_retirement
        with mock.patch.object(drift, "_bridge", return_value=bridge), \
             mock.patch.object(drift, "_quick_run", side_effect=catalog), \
             mock.patch.object(drift, "_record_retirement", return_value=None), \
             mock.patch.object(model_retirement, "upgrade_candidate", return_value=None):
            report = self.quick_with_baseline(current, baseline, config=str(self.config))
            self.assertEqual(report["attention"], [])
            bridge.peer.return_value = {"executable": str(self.home / "codex"), "model": "gone"}
            report = self.quick_with_baseline(current, baseline, config=str(self.config))
        self.assertEqual(report["attention"], ["Codex model gone is not available in this CLI's model catalog."])

    def test_doctor_skips_both_codex_paid_checks_when_model_check_fails(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        def free_failure(argv, **kwargs):
            if "debug" in argv: return completed('{"models": []}')
            return completed(" ".join(drift.CODEX_FLAGS if "codex" in argv[0] else drift.CLAUDE_FLAGS))
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_cli_check") as paid:
            report = drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"), runner=free_failure)
        self.assertFalse(any(call.args[0] == "codex" for call in paid.call_args_list))
        self.assertEqual(report["checks"]["codex"]["reason"], "model_check_failed")
        self.assertEqual(report["checks"]["codex_default"]["reason"], "model_check_failed")
        self.assertNotIn("codex", report["requalified"])

    def test_flag_check_uses_whole_flags_and_constants_cover_launchers(self) -> None:
        check = drift._help_has_flags("/ignored", runner=lambda argv, **k: completed("--json"))
        self.assertFalse(check["ok"]); self.assertIn("--model", check["missing"])
        collision = drift._help_has_flags("/ignored", runner=lambda argv, **k: completed("--model-provider"))
        self.assertIn("--model", collision["missing"])
        codex, claude = self.launcher_flags()
        self.assertEqual(codex, set(drift.CODEX_FLAGS))
        self.assertEqual(claude, set(drift.CLAUDE_FLAGS))

    def test_missing_passed_flag_from_constant_fails_source_contract(self) -> None:
        codex, _ = self.launcher_flags()
        declared = set(drift.CODEX_FLAGS) - {"--model"}
        self.assertFalse(codex <= declared)

    def test_isolation_guard_trips_on_host_path(self) -> None:
        with self.assertRaises(AssertionError): subprocess.run(["/outside-temporary-root/codex", "--version"], check=False)
        with self.assertRaises(AssertionError): drift._run(["/outside-temporary-root/codex", "--version"], cwd=str(self.home), text="")

    def test_failed_component_is_not_absorbed_into_baseline(self) -> None:
        old, changed = self.inventory(), self.inventory(); changed["executables"]["codex"]["sha256"] = "new"
        with mock.patch.object(drift, "inventory", side_effect=[old, changed, changed]), \
             mock.patch.object(drift, "run_cli_check", return_value={"ok": False, "reason": "failed"}), \
             mock.patch.object(drift, "run_gemma_check", return_value={"ok": True}):
            drift.doctor(str(self.config), home=str(self.home)); first = drift.doctor(str(self.config), home=str(self.home)); second = drift.doctor(str(self.config), home=str(self.home))
        self.assertIn("codex", first["changed"]); self.assertIn("codex", second["changed"])

    def test_changed_identity_during_check_is_not_written_to_baseline(self) -> None:
        old, checked, replaced = self.inventory(), self.inventory(), self.inventory()
        checked["executables"]["codex"]["sha256"] = "checked"
        replaced["executables"]["codex"]["sha256"] = "replaced"
        drift._write_baseline(str(self.home), old)
        with mock.patch.object(drift, "inventory", side_effect=[checked, replaced]), \
             mock.patch.object(drift, "run_cli_check", return_value={"ok": True}):
            report = drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"))
        self.assertIn("codex", report["changed_during_checks"])
        self.assertEqual(drift._read_baseline(str(self.home))["executables"]["codex"], old["executables"]["codex"])

    def test_doctor_live_components_checks_only_codex_and_preserves_claude_baseline(self) -> None:
        old = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(old))
        current["executables"]["claude"]["sha256"] = "claude-new"
        current["executables"]["codex"]["sha256"] = "codex-new"
        drift._write_baseline(str(self.home), old)
        calls: list[list[str]] = []
        def runner(argv, **kwargs):
            calls.append(list(argv))
            if "debug" in argv:
                return completed('{"models": [{"slug": "good", "supported_reasoning_levels": [{"effort": "low"}]}]}')
            if "--help" in argv:
                return completed(" ".join(drift.CLAUDE_FLAGS if "claude" in argv[0] else drift.CODEX_FLAGS))
            if "codex" in argv[0] and "exec" in argv:
                return completed('{"type":"thread.started","thread_id":"fixture"}\n{"type":"turn.completed","message":"DRIFT_DOCTOR_WORD"}')
            return completed()
        with mock.patch.object(drift, "inventory", side_effect=[current, current]):
            report = drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"),
                                  runner=runner, live_components={"codex"})
        self.assertIn("codex", report["requalified"])
        self.assertFalse(any("claude" in call[0] and "exec" in call for call in calls))
        baseline = drift._read_baseline(str(self.home))
        self.assertEqual(baseline["executables"]["claude"], old["executables"]["claude"])
        self.assertEqual(baseline["executables"]["codex"], current["executables"]["codex"])

    def test_doctor_live_components_skips_gemma_when_only_claude_is_reserved(self) -> None:
        old = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(old))
        current["executables"]["claude"]["sha256"] = "claude-new"
        current["gemma"]["delegate"] = {"path": "/new-gemma", "sha256": "new", "pin_matches": True}
        drift._write_baseline(str(self.home), old)
        def runner(argv, **kwargs):
            if "debug" in argv:
                return completed('{"models": [{"slug": "good", "supported_reasoning_levels": [{"effort": "low"}]}]}')
            if "--help" in argv:
                return completed(" ".join(drift.CLAUDE_FLAGS if "claude" in argv[0] else drift.CODEX_FLAGS))
            return completed()
        with mock.patch.object(drift, "inventory", side_effect=[current, current]), \
             mock.patch.object(drift, "run_gemma_check") as gemma:
            drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"),
                         runner=runner, live_components={"claude"})
        gemma.assert_not_called()

    def test_runtime_update_is_recorded_without_gemma_qualification(self) -> None:
        old, current = self.inventory(), self.inventory()
        old["ollama"] = {"version": "1", "model_present": True, "configured_digest": "abc"}
        current["ollama"] = {**old["ollama"], "version": "2"}
        drift._write_baseline(str(self.home), old)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_gemma_check") as gemma:
            report = drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"))
        gemma.assert_not_called()
        self.assertNotIn("gemma", report["requalified"])
        self.assertEqual(drift._read_baseline(str(self.home))["ollama"]["version"], "2")
        self.assertNotIn("ollama", drift._qualification_components({"changed": ["ollama"]}))

    def test_model_digest_change_requires_gemma_check(self) -> None:
        old, current = self.inventory(), self.inventory()
        old["ollama"] = {"version": "1", "configured_digest": "old", "model_present": True}
        current["ollama"] = {"version": "1", "configured_digest": "new", "model_present": True}
        drift._write_baseline(str(self.home), old)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_gemma_check", return_value={"ok": False}) as gemma:
            report = drift.doctor(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"))
        gemma.assert_called_once()
        self.assertNotIn("gemma", report["requalified"])
        self.assertEqual(drift._read_baseline(str(self.home))["ollama"]["configured_digest"], "old")

    def test_passing_gemma_check_records_ollama_inventory(self) -> None:
        old, current = self.inventory(), self.inventory()
        current["ollama"] = {"version": "1", "configured_digest": "abc", "model_present": True}
        drift._write_baseline(str(self.home), old)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_gemma_check", return_value={"ok": True}) as gemma:
            report = drift.doctor(str(self.config), home=str(self.home),
                                  bridge=self.bridge(self.home / "codex"))
        gemma.assert_called_once_with(str(self.config), home=str(self.home))
        self.assertIn("gemma", report["requalified"])
        baseline = drift._read_baseline(str(self.home))
        self.assertEqual(baseline["ollama"], current["ollama"])
        self.assertNotIn("ollama", drift.changes(current, baseline))

    def test_failed_gemma_check_preserves_model_baseline(self) -> None:
        old, current = self.inventory(), self.inventory()
        current["ollama"] = {"version": "1", "configured_digest": "abc", "model_present": True}
        # A passing CLI check forces a baseline merge despite Gemma's failure.
        current["executables"]["claude"]["sha256"] = "new"
        drift._write_baseline(str(self.home), old)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_cli_check", return_value={"ok": True}), \
             mock.patch.object(drift, "run_gemma_check", return_value={"ok": False}) as gemma:
            report = drift.doctor(str(self.config), home=str(self.home),
                                  bridge=self.bridge(self.home / "codex"))
        gemma.assert_called_once_with(str(self.config), home=str(self.home))
        self.assertNotIn("gemma", report["requalified"])
        baseline = drift._read_baseline(str(self.home))
        self.assertEqual(baseline["executables"]["claude"], current["executables"]["claude"])
        self.assertEqual(baseline["ollama"], {"version": "1"})
        self.assertIn("gemma_model", drift.changes(current, baseline))

    def test_schedule_is_nightly_and_uses_launchctl_wrapper(self) -> None:
        with mock.patch.object(drift.sys, "platform", "darwin"), \
             mock.patch.object(drift, "_schedule_launchctl") as launcher, \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)):
            path = drift.install_schedule(home=str(self.home)); data = plistlib.loads(Path(path).read_bytes()); drift.remove_schedule(home=str(self.home))
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 3, "Minute": 30})
        self.assertEqual(data["ProgramArguments"][2:6], ["doctor", "--requalify-only", "--scheduled", "--quiet"])
        self.assertEqual([call.kwargs for call in launcher.call_args_list], [{"remove": True}, {}, {"remove": True}])

    def test_old_scheduled_command_checks_codex_version_without_starting_npm(self) -> None:
        from agent_bridge import runner

        prefix = self.home / "prefix"
        codex = prefix / "bin" / "codex"
        codex.parent.mkdir(parents=True)
        codex.touch(mode=0o700)
        package = prefix / "lib/node_modules/@openai/codex/package.json"
        package.parent.mkdir(parents=True)
        package.write_text('{"version": "1.2.3"}')
        claude = self.home / "claude"
        claude.touch(mode=0o700)
        current = self.inventory(codex=codex, claude=claude)
        current["executables"]["codex"]["version"] = "1.2.3"
        current["consumers"] = [{"name": "firm-tools codex-job-runner", "version": "1.2.3"}]
        baseline = {**current, "updates": [{"status": "updated"}]}
        drift._write_baseline(str(self.home), baseline)
        doctor = drift.doctor
        calls: list[list[str]] = []
        commands = self.runner(calls)
        def run(argv, **kwargs):
            if argv == [str(claude), "--help"]:
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return commands(argv, **kwargs)
        unknown = runner.RunResult([], 2, b"", b"", False, 0, None)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "doctor", side_effect=lambda *a, **kw: doctor(*a, **kw, runner=run)) as check, \
             mock.patch.object(runner, "run", return_value=unknown) as process:
            self.assertEqual(drift.main(["--update", "--scheduled", "--quiet"]), 0)
        check.assert_called_once()
        self.assertEqual(drift._npm_version_for_executable(str(codex)), "1.2.3")
        self.assertFalse(any(Path(argv[0]).name == "npm" for argv in calls))
        self.assertEqual({tuple(call.args[0][1:]) for call in process.call_args_list},
                         {("--safe-mode", "--setting-sources", "", "auth", "status"), ("login", "status")})
        self.assertEqual(drift._read_baseline(str(self.home))["updates"], baseline["updates"])

    def gemini_fixture(self):
        codex, claude, agy = (self.home / name for name in ("codex", "claude", "agy"))
        for executable in (codex, claude, agy):
            executable.touch(mode=0o700)
        current = self.inventory(codex=codex, claude=claude)
        current["executables"]["gemini"] = {"path": str(agy.resolve()), "version": "agy 1.6.3", "sha256": "after"}
        bridge = self.bridge(codex)
        specs = {"gemini": {"executable": str(agy), "model": "gemini-2.5-flash"},
                 "claude": {"executable": str(claude)}, "codex": {"executable": str(codex), "model": "good"}}
        bridge.peer.side_effect = specs.__getitem__
        bridge.peer_extra_env.return_value = dict.fromkeys(
            ("GEMINI_API_KEY", "AGY_ADC_AUTH", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS"), "never")
        bridge.limit.return_value = 65536
        bridge.state.side_effect = lambda name: str(self.home / name)
        bridge.state_root = str(self.home)
        self.enterContext(mock.patch.object(drift, "_bridge", return_value=bridge))
        self.enterContext(mock.patch.object(drift, "inventory", return_value=current))
        for name in ("_model_check", "_help_has_flags", "_claude_help_has_flags", "run_gemma_check"):
            self.enterContext(mock.patch.object(drift, name, return_value={"ok": True}))
        return current, bridge

    def gemini_process(self, argv, *, response="DRIFT_DOCTOR_WORD", diagnostic=None, signed_out=None, **kwargs):
        from agent_bridge import runner

        name = Path(argv[0]).name
        reply = {"claude": b'{"loggedIn":false,"email":"secret@example.test"}',
                 "codex": b"Not logged in: secret@example.test", "agy": b"not authenticated: secret@example.test"}
        if argv[-1] in ("status", "--status"):
            return runner.RunResult(argv, 1 if name == signed_out else 2,
                                    reply[name] if name == signed_out else b"unknown", b"", False, 0, None)
        self.assertEqual(name, "agy")
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-2.5-flash")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        self.assertIn("--sandbox", argv)
        self.assertIn("--no-server", argv)
        self.assertNotIn("GEMINI_API_KEY", kwargs["env"])
        self.assertNotIn("AGY_ADC_AUTH", kwargs["env"])
        self.assertNotIn("GOOGLE_GENAI_USE_VERTEXAI", kwargs["env"])
        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", kwargs["env"])
        self.assertIn("DRIFT_DOCTOR_WORD", json.loads(kwargs["stdin_data"])["message"]["content"])
        agent = argv[argv.index("--agent") + 1]
        events = [{"event": "init", "conversation_id": "doctor", "init": {"agent": agent}}]
        if diagnostic:
            events.append({"event": "step_update", "step_update": {"step_type": "error_message", "message": diagnostic}})
        else:
            events.append({"event": "result", "result": {"status": "SUCCESS", "conversation_id": "doctor",
                          "response": response, "structured_output": {"answer": response}}})
        return runner.RunResult(argv, 0, "\n".join(map(json.dumps, events)).encode(), b"", False, 0, None)

    def test_nightly_checks_gemini_on_first_run_after_change_and_when_forced(self) -> None:
        from agent_bridge import runner

        current, _ = self.gemini_fixture()
        with mock.patch.object(runner, "run", side_effect=self.gemini_process) as process, \
             mock.patch.object(drift, "run_cli_check") as other:
            # The old command also takes this path on its very first run.
            self.assertEqual(drift.main(["--update", "--scheduled", "--quiet"]), 0)
            first = drift._read_baseline(str(self.home))
            self.assertTrue(first["gemini_qualified"])
            self.assertEqual(first["executables"]["gemini"], current["executables"]["gemini"])
            self.assertNotIn("gemini", drift.doctor(home=str(self.home))["checks"])
            current["executables"]["gemini"]["sha256"] = "new"
            changed = drift.doctor(home=str(self.home))
            self.assertEqual(changed["requalified"], ["gemini"])
            self.assertEqual(drift._read_baseline(str(self.home))["executables"]["gemini"]["sha256"], "new")
            other.assert_not_called()
            forced = drift.doctor(home=str(self.home), force_checks=True, live_components={"gemini"})
            self.assertEqual(forced["requalified"], ["gemini"])
        self.assertEqual(sum("--sandbox" in call.args[0] for call in process.call_args_list), 3)

    def test_nightly_gemini_wrong_answer_and_service_failures_leave_unqualified(self) -> None:
        from agent_bridge import runner

        current, _ = self.gemini_fixture()
        for response, diagnostic, expected in (("DRIFT_DOCTOR_WORD extra", None, "synthetic_failed"),
                                              ("", "RESOURCE_EXHAUSTED: quota exceeded", "usage_limit"),
                                              ("", "connect ECONNREFUSED", "unreachable")):
            with self.subTest(expected=expected):
                # An inventory-only row from an older install is no proof.
                drift._write_baseline(str(self.home), current)
                with mock.patch.object(runner, "run", side_effect=lambda *a, **kw: self.gemini_process(
                        *a, response=response, diagnostic=diagnostic, **kw)), \
                     mock.patch.object(drift, "run_cli_check") as other:
                    report = drift.doctor(home=str(self.home))
                other.assert_not_called()
                self.assertEqual(report["checks"]["gemini"]["reason"], expected)
                self.assertEqual(report["requalified"], [])
                self.assertFalse(drift._read_baseline(str(self.home)).get("gemini_qualified"))
                self.assertIn("gemini", drift.changes(current, drift._read_baseline(str(self.home))))
                if diagnostic:
                    self.assertTrue(report["ok"], report["needs_you"])
                    self.assertEqual(len(report["no_alert"]), 1)
                else:
                    self.assertEqual(len(report["needs_you"]), 1)
                    self.assertIn("Gemini", report["needs_you"][0])

    def test_first_nightly_pass_is_discarded_if_gemini_changes_during_the_check(self) -> None:
        from agent_bridge import runner

        current, _ = self.gemini_fixture()
        replacement = json.loads(json.dumps(current))
        replacement["executables"]["gemini"]["sha256"] = "replacement"
        drift.inventory.side_effect = [current, replacement]
        with mock.patch.object(runner, "run", side_effect=self.gemini_process):
            report = drift.scheduled_baseline(home=str(self.home), nightly=True)
        self.assertEqual(report["checks"]["gemini"]["reason"], "identity_changed_during_check")
        baseline = drift._read_baseline(str(self.home))
        self.assertNotIn("gemini_qualified", baseline)
        self.assertNotIn("gemini", baseline["executables"])

    def test_automatic_gemini_qualification_uses_its_own_budget_and_existing_admission(self) -> None:
        from agent_bridge import consultation_admission, preflight, qualification, runner
        from agent_bridge.errors import BrokerError

        current, _ = self.gemini_fixture()
        home = str(self.home)
        gemini = current["executables"]["gemini"]
        gemini["sha256"] = drift._sha256(gemini["path"])
        drift._write_baseline(home, current)
        drift.store.atomic_write_json(str(self.home / ".agent-bridge/drift/settings.json"),
                                      {"auto_requalify": True, "auto_requalify_daily_budget": 1})
        spawn = mock.Mock(return_value=mock.Mock(pid=os.getpid()))
        status = {"changed": ["gemini"], "inventory": current}
        with self.assertRaises(BrokerError):
            preflight._require_known_version(drift._bridge(), "gemini", gemini["path"], gemini["version"], ["older"])
        with mock.patch.dict(os.environ, {drift.NO_AUTO_REQUALIFY_ENV: "0"}), \
             mock.patch.object(runner, "run", side_effect=self.gemini_process):
            reserved = drift.requalify_on_detect(None, status, home=home, spawner=spawn)
            self.assertEqual(reserved["components"], ["gemini"])
            child = drift.automatic_requalify_child(home=home)
            self.assertEqual(child["automatic_passed"], ["gemini"])
            self.assertEqual(qualification.status(home)["today"], {"gemini": 1})
            admission, = consultation_admission.records(home)
            self.assertEqual(admission["sha256"], gemini["sha256"])
            preflight._require_known_version(drift._bridge(), "gemini", gemini["path"], gemini["version"], ["older"])

            # A job which already accepts this version must keep working
            # after a same-version binary change.
            Path(gemini["path"]).write_text("different program")
            preflight._require_known_version(drift._bridge(), "gemini", gemini["path"], gemini["version"], [gemini["version"]])
            gemini["sha256"] = drift._sha256(gemini["path"])
            refused = drift.requalify_on_detect(None, status, home=home, spawner=spawn)
            self.assertEqual(refused["reason"], "daily_budget_exhausted")
            self.assertTrue(drift.requalify_on_detect(None, {**status, "changed": ["codex"]},
                                                      home=home, spawner=spawn)["started"])

    def test_automatic_gemini_outage_does_not_exhaust_identity_attempts(self) -> None:
        from agent_bridge import qualification, runner

        current, _ = self.gemini_fixture()
        home = str(self.home)
        drift._write_baseline(home, current)
        drift.store.atomic_write_json(str(self.home / ".agent-bridge/drift/settings.json"),
                                      {"auto_requalify_max_attempts": 1})
        self.assertTrue(qualification.reserve(home, ["gemini"], current)["started"])
        with mock.patch.object(runner, "run", side_effect=lambda *a, **kw: self.gemini_process(
                *a, diagnostic="503 Service Unavailable", **kw)):
            child = drift.automatic_requalify_child(home=home)
        self.assertEqual(child["automatic_passed"], [])
        self.assertTrue(child["no_alert"])
        self.assertEqual(qualification.attention(home, ["gemini"], current), [])
        state, = qualification.status(home)["keys"]
        self.assertEqual((state["attempts"], state["last_result"]), (0, "deferred"))

    def test_quick_check_names_gemini_after_its_automatic_tests_run_out(self) -> None:
        from agent_bridge import qualification

        current, _ = self.gemini_fixture()
        before = json.loads(json.dumps(current)); before["executables"]["gemini"]["sha256"] = "before"
        before["gemini_qualified"] = True
        drift._write_baseline(str(self.home), before)
        item = {"component": "gemini", "reason": "attempts_exhausted", "key": "k", "identity": {}}
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(qualification, "attention",
                               side_effect=lambda home, names, live: [item] if "gemini" in names else []):
            status = drift.quick_check(home=str(self.home), force_refresh=True)
        self.assertTrue(any("gemini" in line for line in status["attention"]), status["attention"])

    def test_nightly_skips_gemini_when_off_or_missing(self) -> None:
        from agent_bridge import runner

        current, bridge = self.gemini_fixture()
        for enabled, path in ((False, current["executables"]["gemini"]["path"]), (True, None)):
            with self.subTest(enabled=enabled):
                current["executables"]["gemini"]["path"] = path
                bridge.peer_enabled.side_effect = lambda name: name != "gemini" or enabled
                with mock.patch.object(runner, "run", side_effect=self.gemini_process) as process:
                    report = drift.scheduled_baseline(home=str(self.home), nightly=True)
                self.assertNotIn("gemini", report["checks"])
                self.assertNotIn("gemini", report["checks"]["sign_in"])
                self.assertTrue(report["ok"], report["needs_you"])
                self.assertEqual(process.call_count, 2)
                Path(drift.paths(str(self.home))["baseline"]).unlink()

    def test_doctor_reports_signed_out_once_per_provider_and_skips_its_turns(self) -> None:
        from agent_bridge import runner

        self.gemini_fixture()
        for peer, executable in (("Claude", "claude"), ("Codex", "codex"), ("Gemini", "agy")):
            with self.subTest(peer=peer), \
                 mock.patch.object(runner, "run", side_effect=lambda *a, **kw: self.gemini_process(
                     *a, signed_out=executable, **kw)) as process, \
                 mock.patch.object(drift, "run_cli_check", return_value={"ok": True}) as other:
                report = drift.doctor(home=str(self.home), force_checks=True)
            self.assertEqual(report["needs_you"], [f"{peer} needs you to sign in again. Run setup to do it."])
            self.assertNotIn("secret@example.test", json.dumps(report))
            status = [call.args[0] for call in process.call_args_list if call.args[0][-1] in ("status", "--status")]
            self.assertEqual(len(status), 3)
            paid = [call.args[0] for call in process.call_args_list if "--sandbox" in call.args[0]]
            self.assertEqual(len(paid), 0 if peer == "Gemini" else 1)
            self.assertEqual([call.args[0] for call in other.call_args_list],
                             {"Claude": ["codex", "codex"], "Codex": ["claude"], "Gemini": ["claude", "codex", "codex"]}[peer])

    def test_the_nightly_check_alerts_only_for_what_needs_the_person(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current["hooks"]["codex"]["trust"] = "needs_review"
        old_sessions = {"worker": None, "stale_clients": ["consultation (Codex): 0 live, 2 stale sessions"]}
        for broken in (False, True):
            current["paths"] = {"state_root": {"path": str(self.home / "gone"), "exists": not broken}}
            with self.subTest(broken=broken), \
                 mock.patch.object(drift, "_home", return_value=str(self.home)), \
                 mock.patch.object(drift, "_read_baseline", return_value=current), \
                 mock.patch.object(drift, "inventory", return_value=current), \
                 mock.patch.object(drift, "runtime_revision_status", return_value=old_sessions), \
                 mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}), \
                 mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}), \
                 mock.patch.object(drift, "_model_check", return_value={"ok": True}), \
                 mock.patch.object(drift, "_codex_version_monitor", return_value=({}, [])), \
                 mock.patch.object(drift, "_bridge", return_value=self.bridge(self.home / "codex")), \
                 mock.patch.object(drift, "_desktop_notify") as notify:
                needs = drift.doctor(str(self.config))["needs_you"]
                drift.main(["--scheduled", "--requalify-only", "--quiet", "--config", str(self.config)])
            # Asked by hand, the check still shows both.
            self.assertTrue(any("not trusted" in line for line in needs), needs)
            self.assertTrue(any("Restart those sessions" in line for line in needs), needs)
            self.assertEqual(notify.call_count, int(broken))
            if broken:
                notify.assert_called_with("Ask Claude or Codex to check Agent Bridge.", "Agent Bridge needs attention")
                saved = drift.store.read_json(drift.paths(str(self.home))["attention"])["needs_you"]
                self.assertEqual(len(saved), 1, saved)
                self.assertIn("state_root", saved[0])

    def test_quick_check_missing_baseline_is_attention_not_drift(self) -> None:
        current = self.inventory()
        with mock.patch.object(drift, "inventory", return_value=current):
            report = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(report["changed"], [])
        self.assertEqual(report["baseline"], "missing")
        self.assertEqual(report["attention"], ["Run setup_bridge.py doctor once to record a baseline."])
        self.assertTrue(report["ok"])

    def test_refresh_clears_every_scope_of_the_same_setup(self) -> None:
        drift._quick_cache.clear()
        gone = self.inventory()
        found = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        with mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}), \
             mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}):
            with mock.patch.object(drift, "inventory", return_value=gone):
                held = drift.quick_check(str(self.config), home=str(self.home), providers={"codex"})
            self.assertEqual(held["blocking_changed"], ["codex"])
            with mock.patch.object(drift, "inventory", return_value=found):
                drift.quick_check(str(self.config), home=str(self.home), force_refresh=True)
                after = drift.quick_check(str(self.config), home=str(self.home), providers={"codex"})
        self.assertNotEqual(after["blocking_reasons"].get("codex"), {"reason": "provider_missing"})

    def quick_with_baseline(self, current: dict, baseline: dict, *, config: str) -> dict:
        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=config):
            return drift.quick_check(str(self.config), home=str(self.home))

    def test_quick_check_version_change_alone_needs_no_attention(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current["executables"]["codex"]["version"] = "2"
        report = self.quick_with_baseline(current, baseline, config=str(self.config))
        self.assertFalse(report["ok"])
        self.assertEqual(report["changed"], ["codex"])
        self.assertEqual(report["attention"], [])

    def test_ollama_availability_and_runtime_update_in_quick_check(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        baseline["ollama"] = {"path": "/ollama", "client_version": "1", "version": "1", "sha256": "a", "running": True, "configured_digest": "abc", "model_present": True}
        current = json.loads(json.dumps(baseline))
        current["ollama"].update(version="2", client_version="2", sha256="b")
        drift._write_baseline(str(self.home), baseline)
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)):
            drift._quick_cache.clear()
            report = drift.quick_check(str(self.config), home=str(self.home))
            self.assertEqual(report["local_blocking_changed"], [])
            self.assertIn("ollama", report["changed"])
            self.assertEqual(report["attention"], [])
            self.assertTrue(any("Ollama runtime" in update for update in report["updates"]))
            self.assertFalse(report["ok"])
            with mock.patch.object(drift, "_desktop_notify") as notify:
                drift.report_attention(str(self.home), report)
                notify.assert_not_called()
            state = drift.store.read_json(drift.paths(str(self.home))["attention"])
            self.assertTrue(state["ok"])
            self.assertTrue(state["drift_detected"])
            self.assertEqual(drift._read_baseline(str(self.home))["ollama"]["version"], "2")
            model_changed = json.loads(json.dumps(current))
            model_changed["ollama"]["configured_digest"] = "different"
            with mock.patch.object(drift, "inventory", return_value=model_changed):
                report = drift.quick_check(str(self.config), home=str(self.home), force_refresh=True)
                self.assertIn("gemma_model", report["local_blocking_changed"])
                self.assertTrue(any("Gemma model" in line for line in report["attention"]))
                with mock.patch.object(drift, "_desktop_notify") as notify:
                    drift.report_attention(str(self.home), report)
                    notify.assert_called_once()
                self.assertFalse(drift.store.read_json(drift.paths(str(self.home))["attention"])["ok"])
            for field, value in (("path", None), ("client_version", None), ("running", False)):
                broken = json.loads(json.dumps(current))
                broken["ollama"][field] = value
                with mock.patch.object(drift, "inventory", return_value=broken):
                    report = drift.quick_check(str(self.config), home=str(self.home), force_refresh=True)
                    self.assertNotIn("ollama", report["local_blocking_changed"])
                    if field == "path":
                        self.assertTrue(any("Ollama" in line for line in report["attention"]))

    def test_unpinned_model_and_runtime_changes_are_recorded_without_a_hold(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        baseline["ollama"] = {"path": "/ollama", "client_version": "1", "version": "1",
                              "running": True, "configured_digest": "a" * 64, "model_present": True}
        current = {**baseline, "ollama": {**baseline["ollama"], "configured_digest": None,
                                         "model_present": "unknown",
                                         "installed_model_digests": ["b" * 64]}}
        drift._write_baseline(str(self.home), baseline)
        with mock.patch.object(drift, "inventory", return_value=current):
            unpinned = drift.quick_check(str(self.config), home=str(self.home), force_refresh=True)
            self.assertEqual(unpinned["local_blocking_changed"], [])
            self.assertEqual(unpinned["attention"], [])
            self.assertEqual(drift._read_baseline(str(self.home))["ollama"], current["ollama"])

            current["ollama"].update(version="2", client_version="2",
                                     installed_model_digests=["c" * 64])
            report = drift.quick_check(str(self.config), home=str(self.home), force_refresh=True)
            self.assertEqual(report["changed"], ["ollama", "ollama_models"])
            self.assertEqual(report["local_blocking_changed"], [])
            self.assertEqual(report["attention"], [])
            self.assertEqual(drift._read_baseline(str(self.home))["ollama"], current["ollama"])
        audit = Path(drift.paths(str(self.home))["audit"]).read_text(encoding="utf-8").splitlines()
        last = json.loads(audit[-1])
        self.assertEqual(last["action"], "local_model_changed")
        self.assertEqual(last["model"]["installed_model_digests"], ["c" * 64])

    def test_machine_without_ollama_is_not_held(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        baseline["ollama"] = {"path": None, "client_version": None, "version": None, "running": False,
                              "configured_digest": None, "model_present": "unknown"}
        drift._write_baseline(str(self.home), baseline)
        with mock.patch.object(drift, "inventory", return_value=json.loads(json.dumps(baseline))), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)):
            drift._quick_cache.clear()
            report = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(report["local_blocking_changed"], [])

    def test_ollama_baseline_write_failure_needs_attention(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        baseline["ollama"] = {"path": "/ollama", "client_version": "1", "running": True}
        current = json.loads(json.dumps(baseline))
        current["ollama"]["client_version"] = "2"
        with mock.patch.object(drift, "_write_baseline", side_effect=OSError("failed")):
            report = self.quick_with_baseline(current, baseline, config=str(self.config))
        self.assertIn("Could not record the Ollama runtime identity in the drift baseline.", report["attention"])

    def test_compatible_bump_and_missing_flags_control_blocking(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(baseline))
        current["executables"]["codex"]["version"] = "2"
        with mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}), \
             mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}) as flags:
            report = self.quick_with_baseline(current, baseline, config=str(self.config))
            self.assertEqual(report["changed"], ["codex"])
            self.assertEqual(report["blocking_changed"], [])
            flags.return_value = {"ok": False, "missing": ["--ignore-rules"]}
            report = self.quick_with_baseline(current, baseline, config=str(self.config))
            self.assertEqual(report["blocking_changed"], ["codex"])
            unchanged = self.quick_with_baseline(baseline, baseline, config=str(self.config))
            self.assertEqual(unchanged["changed"], [])
            self.assertEqual(unchanged["blocking_changed"], ["codex"])
            current["executables"]["codex"]["version"] = None
            report = self.quick_with_baseline(current, baseline, config=str(self.config))
            self.assertIn("codex", report["blocking_changed"])

    def test_quick_check_retries_timed_out_codex_exec_help_once_with_retry_timeout(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(baseline))
        calls: list[tuple[list[str], int]] = []
        exec_attempts = 0

        def fake_run(argv, *, cwd, text, timeout=20, env=None):
            nonlocal exec_attempts
            calls.append((list(argv), timeout))
            if argv[-2:] == ["exec", "--help"]:
                exec_attempts += 1
                if exec_attempts == 1:
                    raise subprocess.TimeoutExpired(argv, timeout)
                return completed(" ".join(drift.CODEX_FLAGS))
            if argv[-3:] == ["exec", "resume", "--help"]:
                return completed(" ".join(drift.CODEX_FLAGS))
            if argv[-1:] == ["--help"]:
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return completed()

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=fake_run):
            report = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(report["blocking_changed"], [])
        self.assertEqual(report["blocking_reasons"], {})
        exec_calls = [timeout for argv, timeout in calls if argv[-2:] == ["exec", "--help"]]
        self.assertEqual(exec_calls, [drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT])
        self.assertEqual(drift.PROBE_RETRY_TIMEOUT, 10)

    def test_quick_check_codex_exec_help_both_timeouts_blocks_and_uses_short_cache(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(baseline))
        now = [100.0]
        exec_calls: list[int] = []

        def fake_run(argv, *, cwd, text, timeout=20, env=None):
            if argv[-2:] == ["exec", "--help"]:
                exec_calls.append(timeout)
                raise subprocess.TimeoutExpired(argv, timeout)
            if argv[-1:] == ["--help"]:
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return completed()

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=fake_run), \
             mock.patch.object(drift.time, "monotonic", side_effect=lambda: now[0]):
            first = drift.quick_check(str(self.config), home=str(self.home))
            now[0] = 129.0
            cached = drift.quick_check(str(self.config), home=str(self.home))
            now[0] = 131.0
            reprobed = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(first["blocking_changed"], ["codex"])
        self.assertEqual(first["blocking_reasons"], {
            "codex": {"reason": "provider_probe_failed", "probe": "exec_help", "cause": "timeout"},
        })
        self.assertEqual(cached["blocking_reasons"], first["blocking_reasons"])
        self.assertEqual(cached["cache_age_seconds"], 29.0)
        self.assertEqual(reprobed["cache_age_seconds"], 0.0)
        self.assertEqual(exec_calls, [
            drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT,
            drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT,
        ])
        self.assertEqual(drift.PROBE_FAILURE_CACHE_SECONDS, 30.0)

    def test_quick_check_version_probe_retry_recovers_before_changes(self) -> None:
        codex = self.home / "codex"
        claude = self.home / "claude"
        codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        def clean_runner(argv, **kwargs):
            if argv == [str(codex), "--version"]:
                return completed("codex-cli 1.0\n")
            if argv == [str(claude), "--version"]:
                return completed("1.0\n")
            return completed()

        with mock.patch.object(drift, "_executable", side_effect=lambda name, _: str(codex) if name == "codex" else str(claude) if name == "claude" else None), \
             mock.patch.object(drift, "_codex_native_identity", return_value=("vendor_tree_v1", "tree")), \
             mock.patch.object(drift, "_ollama", return_value={}), \
             mock.patch.object(drift, "_hook_state", return_value={}), \
             mock.patch.object(drift, "_bridge", return_value=None):
            baseline = drift.inventory(str(self.config), home=str(self.home), bridge=None, runner=clean_runner)

        codex_version_timeouts: list[int] = []

        def flaky_run(argv, *, cwd, text, timeout=20, env=None):
            if argv == [str(codex), "--version"]:
                codex_version_timeouts.append(timeout)
                if len(codex_version_timeouts) == 1:
                    raise subprocess.TimeoutExpired(argv, timeout)
                return completed("codex-cli 1.0\n")
            if argv == [str(claude), "--version"]:
                return completed("1.0\n")
            if argv in ([str(codex), "exec", "--help"], [str(codex), "exec", "resume", "--help"]):
                return completed(" ".join(drift.CODEX_FLAGS))
            if argv == [str(claude), "--help"]:
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return completed()

        drift._quick_cache.clear()
        with mock.patch.object(drift, "_executable", side_effect=lambda name, _: str(codex) if name == "codex" else str(claude) if name == "claude" else None), \
             mock.patch.object(drift, "_codex_native_identity", return_value=("vendor_tree_v1", "tree")), \
             mock.patch.object(drift, "_ollama", return_value={}), \
             mock.patch.object(drift, "_hook_state", return_value={}), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_run", side_effect=flaky_run):
            report = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(codex_version_timeouts, [drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT])
        self.assertNotIn("codex", report["changed"])
        self.assertNotIn("codex", report["blocking_changed"])
        self.assertEqual(report["blocking_reasons"], {})
        self.assertEqual(report["inventory"]["executables"]["codex"]["version"], "codex-cli 1.0")

    def test_quick_check_missing_flag_has_no_retry_and_uses_normal_cache(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(baseline))
        now = [100.0]
        help_calls: list[tuple[list[str], int]] = []
        partial_codex = " ".join(flag for flag in drift.CODEX_FLAGS if flag != "--ignore-rules")

        def fake_run(argv, *, cwd, text, timeout=20, env=None):
            if argv[-2:] == ["exec", "--help"] or argv[-3:] == ["exec", "resume", "--help"]:
                help_calls.append((list(argv), timeout))
                return completed(partial_codex)
            if argv[-1:] == ["--help"]:
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return completed()

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=fake_run), \
             mock.patch.object(drift.time, "monotonic", side_effect=lambda: now[0]):
            first = drift.quick_check(str(self.config), home=str(self.home))
            now[0] = 131.0
            cached = drift.quick_check(str(self.config), home=str(self.home))
            now[0] = 700.0
            reprobed = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(first["blocking_changed"], ["codex"])
        self.assertEqual(first["blocking_reasons"], {"codex": {"reason": "provider_flags_missing"}})
        self.assertEqual(cached["cache_age_seconds"], 31.0)
        self.assertEqual(reprobed["cache_age_seconds"], 0.0)
        self.assertEqual([timeout for _, timeout in help_calls], [drift.QUICK_CHECK_TIMEOUT] * 4)

    def test_quick_check_missing_executable_reports_provider_missing_with_no_retry(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = self.inventory(codex=None, claude=self.home / "claude")
        calls: list[list[str]] = []

        def fake_run(argv, *, cwd, text, timeout=20, env=None):
            calls.append(list(argv))
            if argv[-1:] == ["--help"]:
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return completed()

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=fake_run):
            report = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(report["blocking_changed"], ["codex"])
        self.assertEqual(report["blocking_reasons"], {"codex": {"reason": "provider_missing"}})
        self.assertFalse(any("codex" in argv[0] for argv in calls))

    def test_quick_check_changed_version_with_good_help_changes_without_blocking(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(baseline))
        current["executables"]["codex"]["version"] = "2"

        def fake_run(argv, *, cwd, text, timeout=20, env=None):
            if "codex" in argv[0]:
                return completed(" ".join(drift.CODEX_FLAGS))
            return completed(" ".join(drift.CLAUDE_FLAGS))

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=fake_run):
            report = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(report["changed"], ["codex"])
        self.assertEqual(report["blocking_changed"], [])
        self.assertEqual(report["blocking_reasons"], {})

    def test_quick_check_claude_timeout_retry_and_short_cache(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = json.loads(json.dumps(baseline))
        claude_timeouts: list[int] = []

        def recover_run(argv, *, cwd, text, timeout=20, env=None):
            if "claude" in argv[0] and argv[-1:] == ["--help"]:
                claude_timeouts.append(timeout)
                if len(claude_timeouts) == 1:
                    raise subprocess.TimeoutExpired(argv, timeout)
                return completed(" ".join(drift.CLAUDE_FLAGS))
            return completed(" ".join(drift.CODEX_FLAGS))

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=recover_run):
            recovered = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(recovered["blocking_changed"], [])
        self.assertEqual(recovered["blocking_reasons"], {})
        self.assertEqual(claude_timeouts, [drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT])

        now = [100.0]
        both_timeouts: list[int] = []

        def always_timeout(argv, *, cwd, text, timeout=20, env=None):
            if "claude" in argv[0] and argv[-1:] == ["--help"]:
                both_timeouts.append(timeout)
                raise subprocess.TimeoutExpired(argv, timeout)
            return completed(" ".join(drift.CODEX_FLAGS))

        drift._quick_cache.clear()
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_read_baseline", return_value=baseline), \
             mock.patch.object(drift, "discover_config", return_value=str(self.config)), \
             mock.patch.object(drift, "_bridge", return_value=None), \
             mock.patch.object(drift, "_run", side_effect=always_timeout), \
             mock.patch.object(drift.time, "monotonic", side_effect=lambda: now[0]):
            first = drift.quick_check(str(self.config), home=str(self.home))
            now[0] = 129.0
            cached = drift.quick_check(str(self.config), home=str(self.home))
            now[0] = 131.0
            reprobed = drift.quick_check(str(self.config), home=str(self.home))
        self.assertEqual(first["blocking_changed"], ["claude"])
        self.assertEqual(first["blocking_reasons"], {
            "claude": {"reason": "provider_probe_failed", "probe": "help", "cause": "timeout"},
        })
        self.assertEqual(cached["cache_age_seconds"], 29.0)
        self.assertEqual(reprobed["cache_age_seconds"], 0.0)
        self.assertEqual(both_timeouts, [
            drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT,
            drift.QUICK_CHECK_TIMEOUT, drift.PROBE_RETRY_TIMEOUT,
        ])

    def test_failed_and_successful_version_probes_do_not_flap_or_write_baseline(self) -> None:
        from agent_bridge import qualification, store
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        drift._write_baseline(str(self.home), baseline)
        baseline_path = Path(drift.paths(str(self.home))["baseline"])
        original = baseline_path.read_bytes()
        stamp = baseline_path.stat().st_mtime_ns
        failures = (subprocess.TimeoutExpired(["codex", "--version"], 10),
                    OSError("unavailable"), None, completed("error", 1), completed(" \n"))
        drift._quick_cache.clear()
        with mock.patch.dict(os.environ), \
             mock.patch.object(drift, "_write_baseline") as write, \
             mock.patch.object(qualification, "reserve") as reserve, \
             mock.patch.object(drift, "_desktop_notify") as notify:
            os.environ.pop(drift.NO_AUTO_REQUALIFY_ENV, None)
            first_state = None
            for result in (item for failure in failures for item in (failure, completed("1"))):
                fake = mock.Mock(**({"side_effect": result} if isinstance(result, Exception)
                                    else {"return_value": result}))
                current = json.loads(json.dumps(baseline))
                current["executables"]["codex"]["version"] = drift._version(
                    str(self.home / "codex"), runner=fake)
                with mock.patch.object(drift, "inventory", return_value=current):
                    report = drift.quick_check(str(self.config), home=str(self.home), force_refresh=True)
                self.assertTrue(report["ok"])
                self.assertEqual(report["changed"], [])
                self.assertEqual(report["attention"], [])
                self.assertEqual(drift.requalify_on_detect(None, report, home=str(self.home))["started"], False)
                drift.report_attention(str(self.home), report)
                state = drift.store.read_json(drift.paths(str(self.home))["attention"])
                if first_state is None:
                    first_state = state
                self.assertEqual(state, first_state)
            write.assert_not_called()
            reserve.assert_not_called()
            notify.assert_not_called()
        self.assertEqual(qualification.status(str(self.home))["keys"], [])
        self.assertEqual(baseline_path.read_bytes(), original)
        self.assertEqual(baseline_path.stat().st_mtime_ns, stamp)

    def test_doctor_does_not_record_an_unavailable_version(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        failed = json.loads(json.dumps(baseline))
        failed["executables"]["codex"]["version"] = None
        for old in (baseline, None):
            with self.subTest(has_baseline=old is not None), \
                 mock.patch.object(drift, "inventory", return_value=failed), \
                 mock.patch.object(drift, "_read_baseline", return_value=old), \
                 mock.patch.object(drift, "_write_baseline") as write, \
                 mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}), \
                 mock.patch.object(drift, "run_cli_check", return_value={"ok": True}), \
                 mock.patch.object(drift, "run_gemma_check", return_value={"ok": True}):
                bridge = self.bridge(self.home / "codex")
                report = drift.doctor(str(self.config), home=str(self.home), bridge=bridge, runner=self.runner([]))
                self.assertEqual(report["changed"], [])
                write.assert_not_called()
                if old is None:
                    scheduled = drift.scheduled_baseline(str(self.config), home=str(self.home), bridge=bridge, runner=self.runner([]))
                    self.assertTrue(scheduled["ok"])
                    self.assertFalse(scheduled["recorded"])
                    write.assert_not_called()

    def test_unknown_version_keeps_hash_and_move_checks(self) -> None:
        for name in ("claude", "codex"):
            baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
            baseline["executables"][name].update(native_kind="vendor_tree_v1", native_sha256="tree")
            failed = json.loads(json.dumps(baseline))
            failed["executables"][name]["version"] = None
            self.assertEqual(drift.changes(failed, baseline), [])
            for field in ("sha256", "native_sha256", "path"):
                with self.subTest(name=name, field=field):
                    current = json.loads(json.dumps(failed))
                    current["executables"][name][field] = "changed"
                    self.assertEqual(drift.changes(current, baseline), [name])
                    self.assertEqual(drift._moved(current, baseline), [])

    def test_successful_unchanged_probe_clears_only_failed_probe_records(self) -> None:
        from agent_bridge import qualification, store
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        drift._write_baseline(str(self.home), baseline)
        failed = json.loads(json.dumps(baseline))
        failed["executables"]["codex"]["version"] = None
        real_change = json.loads(json.dumps(failed))
        real_change["executables"]["codex"]["sha256"] = "changed"
        for reason in ("attempts_exhausted", "daily_budget_exhausted"):
            with self.subTest(reason=reason):
                qualification.report_refusal(str(self.home), "codex", failed, reason)
                qualification.report_refusal(str(self.home), "codex", real_change, reason)
                with mock.patch.object(drift, "_desktop_notify"):
                    drift.report_attention(str(self.home), {"ok": False, "changed": ["codex"],
                                                           "attention": [reason]})
                old_path = Path(qualification._state_path(str(self.home), qualification.key("codex", failed)))
                original = old_path.read_bytes()
                self.quick_with_baseline(failed, baseline, config=str(self.config))
                self.assertEqual(old_path.read_bytes(), original)
                # Neither a different successful version nor an unknown hash
                # can prove the old exhausted identity was just a failed probe.
                for field, value in (("version", "2"), ("sha256", None)):
                    current = json.loads(json.dumps(baseline))
                    current["executables"]["codex"][field] = value
                    self.quick_with_baseline(current, baseline, config=str(self.config))
                    self.assertTrue(old_path.exists())
                report = self.quick_with_baseline(baseline, baseline, config=str(self.config))
                drift.report_attention(str(self.home), report)
                self.assertTrue(report["ok"])
                self.assertEqual(report["attention"], [])
                self.assertTrue(store.read_json(drift.paths(str(self.home))["attention"])["ok"])
                self.assertFalse(old_path.exists())
                self.assertEqual(len(qualification.status(str(self.home))["keys"]), 1)
                self.assertEqual(qualification.attention(str(self.home), ["codex"], real_change)[0]["reason"], reason)

    def test_quick_check_only_vendor_tree_content_move_is_informational(self) -> None:
        for name in ("claude", "codex"):
            with self.subTest(name=name):
                baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
                baseline["executables"][name].update(
                    native_kind="vendor_tree_v1" if name == "codex" else "file_v1", native_sha256="native")
                current = json.loads(json.dumps(baseline))
                current["executables"][name]["path"] = str(self.home / "moved" / name)
                report = self.quick_with_baseline(current, baseline, config=str(self.config))
                self.assertEqual(report["changed"], [] if name == "codex" else [name])
                self.assertEqual(report["moved"], [name] if name == "codex" else [])
                self.assertEqual(report["ok"], name == "codex")
                self.assertEqual(report["attention"], [])

    def test_quick_check_content_changes_and_unprovable_moves_still_hold(self) -> None:
        for path_changed in (False, True):
            for field, value in (("native_sha256", "different"), ("native_sha256", None),
                                 ("sha256", "different"), ("version", "different")):
                with self.subTest(path_changed=path_changed, field=field, value=value):
                    baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
                    baseline["executables"]["codex"]["native_sha256"] = "native"
                    current = json.loads(json.dumps(baseline))
                    if path_changed:
                        current["executables"]["codex"]["path"] = str(self.home / "moved" / "codex")
                    current["executables"]["codex"][field] = value
                    report = self.quick_with_baseline(current, baseline, config=str(self.config))
                    self.assertEqual(report["changed"], ["codex"])
                    self.assertEqual(report["moved"], [])
                    self.assertFalse(report["ok"])

    def test_quick_check_move_requires_both_native_hashes(self) -> None:
        for before, after in ((None, "native"), ("native", None), (None, None)):
            with self.subTest(before=before, after=after):
                baseline = self.inventory(codex=self.home / "codex")
                baseline["executables"]["codex"]["native_sha256"] = before
                current = json.loads(json.dumps(baseline))
                current["executables"]["codex"].update(path=str(self.home / "moved"), native_sha256=after)
                report = self.quick_with_baseline(current, baseline, config=str(self.config))
                self.assertEqual(report["changed"], ["codex"])
                self.assertFalse(report["ok"])
                self.assertEqual(report["moved"], [])

    def test_quick_check_legacy_baseline_requires_same_path(self) -> None:
        for moved in (False, True):
            with self.subTest(moved=moved):
                baseline = self.inventory(codex=self.home / "codex")
                current = json.loads(json.dumps(baseline))
                current["executables"]["codex"]["native_sha256"] = "native"
                if moved:
                    current["executables"]["codex"]["path"] = str(self.home / "moved")
                report = self.quick_with_baseline(current, baseline, config=str(self.config))
                self.assertEqual(report["changed"], ["codex"] if moved else [])
                self.assertEqual(report["ok"], not moved)
                self.assertEqual(report["moved"], [])

    def test_doctor_records_move_and_legacy_native_hash_without_paid_checks(self) -> None:
        for moved in (False, True):
            with self.subTest(moved=moved):
                baseline = self.inventory(codex=self.home / "codex")
                if moved:
                    baseline["executables"]["codex"].update(native_kind="vendor_tree_v1", native_sha256="native")
                current = json.loads(json.dumps(baseline))
                current["executables"]["codex"]["native_sha256"] = "native"
                if moved:
                    current["executables"]["codex"]["path"] = str(self.home / "moved")
                drift._write_baseline(str(self.home), baseline)
                with mock.patch.object(drift, "inventory", return_value=current), \
                     mock.patch.object(drift, "run_cli_check") as paid:
                    report = drift.doctor(str(self.config), home=str(self.home))
                paid.assert_not_called()
                self.assertEqual(report["changed"], [])
                self.assertEqual(report["moved"], ["codex"] if moved else [])
                self.assertEqual(drift._read_baseline(str(self.home))["executables"], current["executables"])

    def test_doctor_rejects_native_payload_replaced_during_checks(self) -> None:
        baseline = self.inventory(codex=self.home / "codex")
        baseline["executables"]["codex"]["native_sha256"] = "old"
        current = json.loads(json.dumps(baseline))
        current["executables"]["codex"]["native_sha256"] = "checked"
        replaced = json.loads(json.dumps(current))
        replaced["executables"]["codex"]["native_sha256"] = "replaced"
        drift._write_baseline(str(self.home), baseline)
        with mock.patch.object(drift, "inventory", side_effect=[current, replaced]), \
             mock.patch.object(drift, "run_cli_check", return_value={"ok": True}):
            report = drift.doctor(str(self.config), home=str(self.home))
        self.assertIn("codex", report["changed_during_checks"])
        self.assertEqual(drift._read_baseline(str(self.home))["executables"]["codex"], baseline["executables"]["codex"])

    def npm_launcher(self, prefix: str = "") -> Path:
        root = self.home / prefix / "node_modules" / "@openai" / "codex"
        (root / "bin").mkdir(parents=True, exist_ok=True)
        (root / "package.json").write_text('{"name":"@openai/codex"}')
        launcher = root / "bin" / "codex.js"
        launcher.write_text((ROOT / "tests/fixtures/codex_npm_launcher.js").read_text())
        launcher.chmod(0o755)
        return launcher

    def test_native_fingerprint_follows_optional_package_and_vendor_fallback(self) -> None:
        launcher = self.npm_launcher()
        for target in ("aarch64-apple-darwin", "x86_64-apple-darwin", "aarch64-unknown-linux-musl",
                       "x86_64-unknown-linux-musl", "aarch64-pc-windows-msvc", "x86_64-pc-windows-msvc"):
            for optional in (False, True):
                with self.subTest(target=target, optional=optional):
                    root = self.home / "optional" if optional else launcher.parent.parent
                    package_json = root / "package.json"
                    native = root / "vendor" / target / "bin" / ("codex.exe" if "windows" in target else "codex")
                    native.parent.mkdir(parents=True, exist_ok=True)
                    native.write_bytes(b"synthetic native payload")
                    decoy = root / "vendor" / target / "codex" / native.name
                    decoy.parent.mkdir(parents=True, exist_ok=True)
                    decoy.write_bytes(b"wrong payload")
                    response = {"target": target, "package_json": str(package_json) if optional else None}
                    probe = mock.Mock(return_value=completed(json.dumps(response)))
                    with mock.patch.object(drift.shutil, "which", return_value=str(self.bin / "node")):
                        from agent_bridge.execution.codex_promotion import tree_digest
                        self.assertEqual(drift._codex_native_sha256(str(launcher), probe),
                                         tree_digest(root / "vendor" / target))
                        native.unlink()
                        self.assertIsNone(drift._codex_native_sha256(str(launcher), probe))
                    self.assertIn("createRequire", probe.call_args.args[0][2])
                    self.assertEqual(probe.call_args.args[0][3], str(launcher))

    def test_unresolved_native_fingerprint_is_null(self) -> None:
        launcher = self.npm_launcher()
        for result in (None, completed("", 1), completed("bad json"), completed('{"target":"unknown"}')):
            with self.subTest(result=result), \
                 mock.patch.object(drift.shutil, "which", return_value=str(self.bin / "node")):
                self.assertIsNone(drift._codex_native_sha256(str(launcher), lambda *a, **k: result))
        with mock.patch.object(drift.shutil, "which", return_value=None):
            self.assertIsNone(drift._codex_native_sha256(str(launcher)))
        launcher.write_text("// unsupported future launcher")
        probe = mock.Mock()
        self.assertIsNone(drift._codex_native_sha256(str(launcher), probe))
        probe.assert_not_called()

    def test_missing_optional_payload_does_not_select_bundled_fallback(self) -> None:
        launcher = self.npm_launcher()
        target = "aarch64-apple-darwin"
        fallback = launcher.parent.parent / "vendor" / target / "bin" / "codex"
        fallback.parent.mkdir(parents=True)
        fallback.write_bytes(b"bundled decoy")
        response = {"target": target, "package_json": str(self.home / "optional" / "package.json")}
        with mock.patch.object(drift.shutil, "which", return_value=str(self.bin / "node")):
            self.assertIsNone(drift._codex_native_sha256(
                str(launcher), lambda *a, **k: completed(json.dumps(response))))

    def test_direct_native_binary_uses_its_own_digest(self) -> None:
        native = self.home / "codex"
        for magic in (b"\x7fELF", b"MZ00", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
            with self.subTest(magic=magic):
                native.write_bytes(magic + b"synthetic payload")
                self.assertEqual(drift._codex_native_sha256(str(native)), drift._sha256(str(native)))
        native.write_bytes(b"#!/bin/sh\n# unresolved external wrapper")
        self.assertIsNone(drift._codex_native_sha256(str(native)))

    def test_inventory_records_native_hash_and_null_when_unresolved(self) -> None:
        launcher = self.npm_launcher()
        for native in ("native", None):
            with self.subTest(native=native), \
                 mock.patch.object(drift, "_codex_native_identity", return_value=("vendor_tree_v1", native)), \
                 mock.patch.object(drift, "_ollama", return_value={}):
                current = drift.inventory(str(self.config), home=str(self.home),
                                          bridge=self.bridge(launcher), runner=self.runner([]))
            entry = current["executables"]["codex"]
            self.assertIn("native_sha256", entry)
            self.assertEqual(entry["native_sha256"], native)
            self.assertEqual(entry["native_kind"], "vendor_tree_v1")
            self.assertEqual(entry["sha256"], drift._sha256(str(launcher)))

    def npm_inventory(self, launcher: Path) -> dict:
        probe = completed(json.dumps({"target": "aarch64-apple-darwin", "package_json": None}))
        with mock.patch.object(drift, "_executable", side_effect=lambda name, _: str(launcher.resolve()) if name == "codex" else None), \
             mock.patch.object(drift.shutil, "which", return_value=str(self.bin / "node")), \
             mock.patch.object(drift, "_ollama", return_value={}), \
             mock.patch.object(drift, "_hook_state", return_value={}):
            return drift.inventory(str(self.config), home=str(self.home), bridge=self.bridge(launcher),
                                   runner=lambda argv, **kw: probe if "-e" in argv else completed("1.0"))

    def vendor_tree(self, launcher: Path) -> Path:
        tree = launcher.parent.parent / "vendor" / "aarch64-apple-darwin"
        for name in ("bin/codex", "bin/codex-code-mode-host", "codex-path/rg",
                     "codex-resources/zsh/bin/zsh", "codex-resources/voice/bin/codex-voice-host",
                     "codex-resources/voice/lib/one.dylib"):
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic native payload")
        return tree

    def test_vendor_helpers_changed_at_same_path_or_move_still_hold(self) -> None:
        first, second = self.npm_launcher("first"), self.npm_launcher("second")
        tree, moved_tree = self.vendor_tree(first), self.vendor_tree(second)
        baseline = self.npm_inventory(first)
        report = self.quick_with_baseline(self.npm_inventory(second), baseline, config=str(self.config))
        self.assertEqual(report["changed"], [])
        self.assertEqual(report["moved"], ["codex"])
        for relative in ("bin/codex-code-mode-host", "codex-path/rg", "codex-resources/zsh/bin/zsh",
                         "codex-resources/voice/bin/codex-voice-host", "codex-resources/voice/lib/one.dylib"):
            for launcher, root in ((first, tree), (second, moved_tree)):
                with self.subTest(relative=relative, moved=launcher == second):
                    helper = root / relative
                    original = helper.read_bytes()
                    helper.write_bytes(b"changed synthetic helper")
                    current = self.npm_inventory(launcher)
                    self.assertEqual(current["executables"]["codex"]["sha256"], baseline["executables"]["codex"]["sha256"])
                    report = self.quick_with_baseline(current, baseline, config=str(self.config))
                    self.assertEqual(report["changed"], ["codex"])
                    self.assertEqual(report["moved"], [])
                    self.assertFalse(report["ok"])
                    helper.write_bytes(original)

    def test_direct_vendor_binary_helpers_changed_at_same_path_or_move_hold(self) -> None:
        trees = [self.vendor_tree(self.npm_launcher(prefix)) for prefix in ("first", "second")]
        for tree in trees:
            (tree / "bin/codex").write_bytes(b"\xcf\xfa\xed\xfe synthetic codex")
            (tree / "codex-package.json").write_text('{"name":"synthetic codex"}')
        baseline = self.npm_inventory(trees[0] / "bin/codex")
        entry = baseline["executables"]["codex"]
        unchanged = self.quick_with_baseline(self.npm_inventory(trees[1] / "bin/codex"), baseline,
                                             config=str(self.config))
        self.assertEqual(unchanged["changed"], [])
        self.assertEqual(unchanged["moved"], ["codex"])
        for tree in trees:
            for relative in ("bin/codex-code-mode-host", "codex-path/rg", "codex-package.json"):
                with self.subTest(moved=tree == trees[1], relative=relative):
                    helper = tree / relative
                    original = helper.read_bytes()
                    helper.write_bytes(b"different synthetic helper")
                    current = self.npm_inventory(tree / "bin/codex")
                    self.assertEqual(current["executables"]["codex"]["sha256"], entry["sha256"])
                    report = self.quick_with_baseline(current, baseline, config=str(self.config))
                    self.assertEqual(report["changed"], ["codex"])
                    self.assertEqual(report["moved"], [])
                    self.assertFalse(report["ok"])
                    helper.write_bytes(original)
        self.assertEqual(entry["native_kind"], "vendor_tree_v1")

    def test_direct_vendor_binary_and_npm_launcher_share_tree_digest(self) -> None:
        launcher = self.npm_launcher()
        tree = self.vendor_tree(launcher)
        native = tree / "bin/codex"
        native.write_bytes(b"\xcf\xfa\xed\xfe synthetic codex")
        for marker in (False, True):
            with self.subTest(marker=marker):
                if marker:
                    (tree / "codex-package.json").write_text("{}")
                launched = self.npm_inventory(launcher)["executables"]["codex"]
                direct = self.npm_inventory(native)["executables"]["codex"]
                self.assertIsNotNone(direct["native_sha256"])
                self.assertEqual(direct["native_sha256"], launched["native_sha256"])
                self.assertEqual(direct["native_kind"], "vendor_tree_v1")
                self.assertEqual(drift._codex_native_sha256(str(native)), launched["native_sha256"])

    def test_direct_native_package_uses_grandparent_root(self) -> None:
        outer = self.home / "outer"
        tree = outer / "package"
        native = tree / "bin/codex"
        native.parent.mkdir(parents=True)
        native.write_bytes(b"MZ00 synthetic codex")
        for root in (outer, tree):
            (root / "codex-package.json").write_text("{}")
        entry = self.npm_inventory(native)["executables"]["codex"]
        self.assertEqual(entry["native_kind"], "vendor_tree_v1")
        self.assertEqual(entry["native_sha256"], drift._native_tree_sha256(tree))
        deep = tree / "one/two/three/four/codex"
        deep.parent.mkdir(parents=True)
        deep.write_bytes(native.read_bytes())
        deep_entry = self.npm_inventory(deep)["executables"]["codex"]
        self.assertEqual(deep_entry["native_kind"], "file_v1")
        self.assertEqual(deep_entry["native_sha256"], drift._sha256(str(deep)))

    def test_direct_vendor_binary_bin_marker_does_not_hide_helper_changes(self) -> None:
        trees = [self.vendor_tree(self.npm_launcher(prefix)) for prefix in ("first", "second")]
        for tree in trees:
            (tree / "bin/codex").write_bytes(b"MZ00 synthetic codex")
            (tree / "bin/codex-package.json").write_text("{}")
        baseline = self.npm_inventory(trees[0] / "bin/codex")
        for tree in trees:
            with self.subTest(moved=tree == trees[1]):
                helper = tree / "codex-path/rg"
                original = helper.read_bytes()
                helper.write_bytes(b"different synthetic helper")
                current = self.npm_inventory(tree / "bin/codex")
                report = self.quick_with_baseline(current, baseline, config=str(self.config))
                self.assertEqual(report["changed"], ["codex"])
                self.assertEqual(report["moved"], [])
                self.assertFalse(report["ok"])
                helper.write_bytes(original)
        for tree in trees:
            entry = self.npm_inventory(tree / "bin/codex")["executables"]["codex"]
            self.assertEqual(entry["native_kind"], "vendor_tree_v1")
            self.assertEqual(entry["native_sha256"], drift._native_tree_sha256(tree))
        marker = trees[0] / "bin/codex-package.json"
        marker.write_text('{"extra":"marker changed"}')
        self.assertEqual(drift.changes(self.npm_inventory(trees[0] / "bin/codex"), baseline), ["codex"])

    def test_direct_native_marker_outside_grandparent_does_not_qualify(self) -> None:
        for relative, marker_relative in (("bin/codex", "bin/codex-package.json"),
                                          ("bin/deeper/codex", "codex-package.json"),
                                          ("other/codex", "codex-package.json"),
                                          ("bin/other", "codex-package.json")):
            with self.subTest(relative=relative, marker=marker_relative):
                binaries = []
                for prefix in ("first", "second"):
                    root = self.home / prefix / relative.replace("/", "-")
                    native = root / relative
                    native.parent.mkdir(parents=True)
                    native.write_bytes(b"MZ00 synthetic codex")
                    (root / marker_relative).write_text("{}")
                    entry = self.npm_inventory(native)["executables"]["codex"]
                    self.assertEqual(entry["native_kind"], "file_v1")
                    self.assertEqual(entry["native_sha256"], drift._sha256(str(native)))
                    binaries.append(native)
                baseline = self.npm_inventory(binaries[0])
                report = self.quick_with_baseline(self.npm_inventory(binaries[1]), baseline,
                                                 config=str(self.config))
                self.assertEqual(report["changed"], ["codex"])
                self.assertEqual(report["moved"], [])
                self.assertFalse(report["ok"])

    def test_identical_generic_native_shim_moves_hold(self) -> None:
        for shim in ("scoop/codex.exe", ".bunx/codex", "volta/volta-shim"):
            with self.subTest(shim=shim):
                binaries = [self.home / prefix / shim for prefix in ("first", "second")]
                for index, binary in enumerate(binaries):
                    binary.parent.mkdir(parents=True, exist_ok=True)
                    binary.write_bytes(b"MZ00 identical generic shim")
                    binary.with_suffix(".shim").write_text(f"path = synthetic-install-{index}")
                baseline = self.npm_inventory(binaries[0])
                current = self.npm_inventory(binaries[1])
                before, after = (value["executables"]["codex"] for value in (baseline, current))
                self.assertEqual(after["native_sha256"], before["native_sha256"])
                self.assertEqual(drift.changes(self.npm_inventory(binaries[0]), baseline), [])
                report = self.quick_with_baseline(current, baseline, config=str(self.config))
                self.assertEqual(report["changed"], ["codex"])
                self.assertEqual(report["moved"], [])
                self.assertFalse(report["ok"])
                self.assertEqual(after["native_kind"], "file_v1")
                binaries[0].write_bytes(b"MZ00 changed generic shim")
                self.assertEqual(drift.changes(self.npm_inventory(binaries[0]), baseline), ["codex"])

    def test_file_and_legacy_native_kinds_never_prove_moves(self) -> None:
        entry = {"path": "first", "version": "1", "sha256": "file", "native_sha256": "native"}
        for kind in (None, "binary_v1", "file_v1", "vendor_tree_v1"):
            with self.subTest(kind=kind):
                before = {**entry, **({"native_kind": kind} if kind else {})}
                self.assertTrue(drift._same_executable(before, before))
                self.assertEqual(drift._same_executable({**before, "path": "second"}, before),
                                 kind == "vendor_tree_v1")

    def test_round_zero_baseline_upgrades_only_at_same_path(self) -> None:
        for moved in (False, True):
            with self.subTest(moved=moved):
                baseline = self.inventory(codex=self.home / "codex")
                baseline["executables"]["codex"]["native_sha256"] = "old-single-file"
                current = json.loads(json.dumps(baseline))
                current["executables"]["codex"].update(native_sha256="new-tree", native_kind="vendor_tree_v1")
                if moved:
                    current["executables"]["codex"]["path"] = str(self.home / "moved")
                report = self.quick_with_baseline(current, baseline, config=str(self.config))
                self.assertEqual(report["changed"], ["codex"] if moved else [])
                self.assertEqual(report["moved"], [])
                self.assertEqual(report["ok"], not moved)
                if not moved:
                    drift._write_baseline(str(self.home), baseline)
                    with mock.patch.object(drift, "inventory", return_value=current), \
                         mock.patch.object(drift, "run_cli_check") as paid:
                        drift.doctor(str(self.config), home=str(self.home))
                    paid.assert_not_called()
                    self.assertEqual(drift._read_baseline(str(self.home))["executables"], current["executables"])
                for field in ("sha256", "version"):
                    changed = json.loads(json.dumps(current))
                    changed["executables"]["codex"][field] = "real change"
                    self.assertEqual(drift.changes(changed, baseline), ["codex"])

    def test_unknown_executable_identity_fields_fail_closed(self) -> None:
        entry = {"path": "same", "version": "1", "sha256": "shim", "native_sha256": "native"}
        for before, after in ((entry, {**entry, "future": "value"}),
                              ({**entry, "future": "value"}, entry),
                              ({**entry, "future": "one"}, {**entry, "future": "two"}),
                              (entry, {**entry, "future": None})):
            with self.subTest(before=before, after=after):
                self.assertFalse(drift._same_executable(after, before))
        self.assertFalse(drift._same_executable({**entry, "native_kind": ["unknown"]}, entry))

    def test_claude_native_proof_requires_native_magic(self) -> None:
        path = self.home / "claude"
        for contents, native in ((b"#!/bin/sh\nexternal-claude", False),
                                 (b"\xcf\xfa\xed\xfe synthetic binary", True)):
            with self.subTest(native=native):
                path.write_bytes(contents)
                with mock.patch.object(drift, "_ollama", return_value={}):
                    baseline = drift.inventory(str(self.config), home=str(self.home),
                                               bridge=self.bridge(path), runner=self.runner([]))
                entry = baseline["executables"]["claude"]
                self.assertEqual(entry["native_sha256"], entry["sha256"] if native else None)
                current = json.loads(json.dumps(baseline))
                current["executables"]["claude"]["path"] = str(self.home / "moved-claude")
                self.assertEqual(drift.changes(current, baseline), ["claude"])

    def test_claude_native_move_holds(self) -> None:
        binaries = [self.home / name / "claude" for name in ("first", "second")]
        inventories = []
        for binary in binaries:
            binary.parent.mkdir()
            binary.write_bytes(b"\xcf\xfa\xed\xfe identical synthetic claude")
            with mock.patch.object(drift, "_executable", side_effect=lambda name, _: str(binary) if name == "claude" else None), \
                 mock.patch.object(drift, "_ollama", return_value={}), \
                 mock.patch.object(drift, "_hook_state", return_value={}):
                inventories.append(drift.inventory(str(self.config), home=str(self.home),
                                                   bridge=self.bridge(binary), runner=self.runner([])))
        before, after = (value["executables"]["claude"] for value in inventories)
        self.assertEqual(after["native_sha256"], before["native_sha256"])
        report = self.quick_with_baseline(inventories[1], inventories[0], config=str(self.config))
        self.assertEqual(report["changed"], ["claude"])
        self.assertEqual(report["moved"], [])
        self.assertFalse(report["ok"])
        self.assertEqual(after["native_kind"], "file_v1")

    def test_round_zero_claude_baseline_upgrades_only_at_same_path(self) -> None:
        for native in (False, True):
            for moved in (False, True):
                with self.subTest(native=native, moved=moved):
                    baseline = self.inventory(claude=self.home / "claude")
                    baseline["executables"]["claude"]["native_sha256"] = "claude"
                    current = json.loads(json.dumps(baseline))
                    current["executables"]["claude"].update(native_kind="file_v1",
                                                          native_sha256="claude" if native else None)
                    if moved:
                        current["executables"]["claude"]["path"] = str(self.home / "moved-claude")
                    report = self.quick_with_baseline(current, baseline, config=str(self.config))
                    self.assertEqual(report["changed"], ["claude"] if moved else [])
                    self.assertEqual(report["moved"], [])
                    self.assertEqual(report["ok"], not moved)
                    for field in ("sha256", "version"):
                        changed = json.loads(json.dumps(current))
                        changed["executables"]["claude"][field] = "real change"
                        self.assertEqual(drift.changes(changed, baseline), ["claude"])
                    if not moved:
                        drift._write_baseline(str(self.home), baseline)
                        with mock.patch.object(drift, "inventory", return_value=current), \
                             mock.patch.object(drift, "run_cli_check") as paid:
                            drift.doctor(str(self.config), home=str(self.home))
                        paid.assert_not_called()
                        self.assertEqual(drift._read_baseline(str(self.home))["executables"], current["executables"])

    def test_transient_same_path_native_probe_failure_is_not_cached(self) -> None:
        for moved in (False, True):
            for other_change in (False, True):
                with self.subTest(moved=moved, other_change=other_change):
                    baseline = self.inventory(codex=self.home / "codex")
                    baseline["executables"]["codex"].update(native_kind="vendor_tree_v1", native_sha256="tree")
                    failed = json.loads(json.dumps(baseline))
                    failed["executables"]["codex"]["native_sha256"] = None
                    if moved:
                        failed["executables"]["codex"]["path"] = str(self.home / "moved")
                    if other_change:
                        failed["executables"]["codex"]["sha256"] = "changed shim"
                    drift._quick_cache.clear()
                    with mock.patch.object(drift, "inventory", side_effect=[failed, baseline]) as inventory, \
                         mock.patch.object(drift, "_read_baseline", return_value=baseline):
                        first = drift.quick_check(str(self.config), home=str(self.home))
                        second = drift.quick_check(str(self.config), home=str(self.home))
                    self.assertEqual(first["changed"], ["codex"])
                    self.assertEqual(second["changed"], ["codex"] if moved or other_change else [])
                    self.assertEqual(inventory.call_count, 1 if moved or other_change else 2)

    def test_native_tree_rehashes_every_inventory_and_tree_change(self) -> None:
        from agent_bridge.execution import codex_promotion
        launcher = self.npm_launcher(); tree = self.vendor_tree(launcher)
        helper = tree / "codex-path/rg"
        with mock.patch.object(codex_promotion, "tree_digest", wraps=codex_promotion.tree_digest) as digest:
            before = drift._native_tree_sha256(tree)
            self.assertIsNotNone(before)
            self.assertEqual(drift._native_tree_sha256(tree), before)
            self.assertEqual(digest.call_count, 2)
            info = helper.stat()
            helper.write_bytes(b"x" * info.st_size)
            os.utime(helper, ns=(info.st_atime_ns, info.st_mtime_ns))
            after = drift._native_tree_sha256(tree)
            self.assertNotEqual(after, before)
            self.assertEqual(digest.call_count, 3)
            for action in (lambda: helper.rename(helper.with_name("renamed")),
                           lambda: (tree / "extra").write_bytes(b"new"),
                           lambda: (tree / "extra").unlink(),
                           lambda: (tree / "empty-directory").mkdir()):
                previous = after
                action()
                after = drift._native_tree_sha256(tree)
                self.assertIsNotNone(after)
                self.assertNotEqual(after, previous)
            self.assertEqual(digest.call_count, 7)
            if os.name == "posix":
                (tree / "extra-mode").write_bytes(b"mode")
                previous = drift._native_tree_sha256(tree)
                (tree / "extra-mode").chmod(0o500)
                self.assertNotEqual(drift._native_tree_sha256(tree), previous)
                self.assertEqual(digest.call_count, 9)

    def test_windows_coarse_stat_semantics_cannot_reuse_stale_tree_digest(self) -> None:
        from types import SimpleNamespace
        launcher = self.npm_launcher()
        tree = self.vendor_tree(launcher)
        helper = tree / "codex-path/rg"
        real_lstat = Path.lstat
        creation_times = {}
        def windows_lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            creation = creation_times.setdefault(str(path), info.st_ctime_ns)
            return SimpleNamespace(st_size=info.st_size, st_mtime_ns=info.st_mtime_ns // 2_000_000_000 * 2_000_000_000,
                                   st_ctime_ns=creation, st_dev=info.st_dev, st_ino=info.st_ino, st_mode=info.st_mode)
        with mock.patch.object(Path, "lstat", windows_lstat):
            baseline = self.npm_inventory(launcher)
            signature = drift._native_tree_signature(tree.resolve())
            info = helper.stat()
            helper.write_bytes(b"x" * info.st_size)
            os.utime(helper, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertEqual(drift._native_tree_signature(tree.resolve()), signature)
            current = self.npm_inventory(launcher)
        self.assertNotEqual(current["executables"]["codex"]["native_sha256"],
                            baseline["executables"]["codex"]["native_sha256"])
        report = self.quick_with_baseline(current, baseline, config=str(self.config))
        self.assertEqual(report["changed"], ["codex"])
        self.assertEqual(report["moved"], [])
        self.assertFalse(report["ok"])

    def test_native_tree_read_failure_and_mutation_during_hash_are_unprovable(self) -> None:
        from agent_bridge.execution import codex_promotion
        tree = self.vendor_tree(self.npm_launcher())
        self.assertIsNotNone(drift._native_tree_sha256(tree))
        with mock.patch.object(drift.os, "scandir", side_effect=PermissionError("unreadable")):
            self.assertIsNone(drift._native_tree_sha256(tree))
        with mock.patch.object(codex_promotion, "tree_digest", side_effect=PermissionError("unreadable")):
            self.assertIsNone(drift._native_tree_sha256(tree))
        original = codex_promotion.tree_digest
        def mutating(root):
            value = original(root)
            (root / "new-helper").write_bytes(b"changed during hash")
            return value
        with mock.patch.object(codex_promotion, "tree_digest", side_effect=mutating):
            self.assertIsNone(drift._native_tree_sha256(tree))
        self.assertIsNotNone(drift._native_tree_sha256(tree))

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks and FIFO")
    def test_native_tree_links_modes_and_refused_types(self) -> None:
        from agent_bridge.execution.codex_promotion import tree_digest
        tree = self.vendor_tree(self.npm_launcher())
        before = drift._native_tree_sha256(tree)
        helper = tree / "codex-path/rg"
        helper.chmod(0o500)
        after = drift._native_tree_sha256(tree)
        self.assertNotEqual(before, after)
        self.assertEqual(after, tree_digest(tree))
        link = tree / "link"
        link.symlink_to("bin/codex")
        before = drift._native_tree_sha256(tree)
        self.assertEqual(before, tree_digest(tree))
        link.unlink(); link.symlink_to("codex-path/rg")
        self.assertNotEqual(drift._native_tree_sha256(tree), before)
        for target in ("missing", "../outside", str(helper)):
            link.unlink(); link.symlink_to(target)
            self.assertIsNone(drift._native_tree_sha256(tree))
        link.unlink()
        os.mkfifo(tree / "fifo")
        self.assertIsNone(drift._native_tree_sha256(tree))

    def test_quick_check_conditions_that_cannot_repair_themselves_need_attention(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        config = str(self.config)
        cases = {}
        missing_path = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        missing_path["paths"] = {"state_root": {"path": str(self.home / "gone"), "exists": False}}
        cases["missing_path"] = (missing_path, config, "Configured path state_root is missing")
        cases["missing_config"] = (self.inventory(codex=self.home / "codex", claude=self.home / "claude"),
                                   None, "No installed orchestration config")
        for name in ("delegate", "validator"):
            pin = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
            pin["gemma"][name] = {"path": "/configured/gemma", "pin_matches": False}
            cases["pin_" + name] = (pin, config, f"Gemma {name} no longer matches its pinned checksum")
        for name in ("claude", "codex"):
            gone = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
            gone["executables"][name]["path"] = None
            cases["uninstalled_" + name] = (gone, config, f"{name.capitalize()} is no longer installed")
        for label, (current, resolved, message) in cases.items():
            with self.subTest(label=label):
                report = self.quick_with_baseline(current, baseline, config=resolved)
                self.assertFalse(report["ok"])
                self.assertEqual(len(report["attention"]), 1)
                self.assertIn(message, report["attention"][0])

    def test_a_new_setup_without_a_local_model_has_nothing_missing(self) -> None:
        baseline = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        gone = lambda name: {"path": str(self.home / name), "exists": False}
        current["paths"] = {"local_queue_root": gone("local-queue"), "worker_state": gone("local-worker-state"),
                            "worker_executable": gone("no-local-worker-configured")}
        baseline["paths"] = dict(current["paths"])
        report = self.quick_with_baseline(current, baseline, config=str(self.config))
        self.assertEqual((report["ok"], report["changed"], report["attention"]), (True, [], []))
        # Setup makes this one, so it is never missing without a reason.
        lost = {**current, "paths": {**current["paths"], "capacity_db": gone("capacity.sqlite3")}}
        report = self.quick_with_baseline(lost, baseline, config=str(self.config))
        self.assertEqual(len(report["attention"]), 1)
        self.assertIn("capacity_db is missing", report["attention"][0])
        current["paths"]["worker_executable"] = gone("local_worker.py")
        report = self.quick_with_baseline(current, baseline, config=str(self.config))
        self.assertIn("worker_executable", report["changed"])
        self.assertEqual(len(report["attention"]), 3)

    def test_losing_the_codex_hooks_trust_is_noticed(self) -> None:
        def seen(trust: str, definition: str = "one", trusted: str | None = "a") -> dict:
            found = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
            found["hooks"]["codex"].update(trust=trust, definition=definition,
                                           trusted_hash=trusted if trust == "recorded" else None)
            return found

        def nightly(current: dict) -> list:
            with mock.patch.object(drift, "_home", return_value=str(self.home)), \
                 mock.patch.object(drift, "inventory", return_value=current), \
                 mock.patch.object(drift, "_quality_attention", return_value=[]), \
                 mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}), \
                 mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}), \
                 mock.patch.object(drift, "runtime_revision_status", return_value={"worker": None}), \
                 mock.patch.object(drift, "_codex_version_monitor", return_value=({}, [])), \
                 mock.patch.object(drift, "_bridge", return_value=self.bridge(self.home / "codex")), \
                 mock.patch.object(drift, "_desktop_notify") as notify:
                drift.main(["--scheduled", "--requalify-only", "--quiet", "--config", str(self.config)])
            return notify.call_args_list

        # Someone can turn background work on long after the baseline was made.
        before = seen("needs_review")
        before.update(hooks={"claude": before["hooks"]["claude"], "codex": {}})
        for baseline in (seen("needs_review"), before):
            shutil.rmtree(drift.paths(str(self.home))["root"], ignore_errors=True)
            with self.subTest(hook=baseline["hooks"]["codex"]):
                drift._write_baseline(str(self.home), baseline)
                self.assertEqual(nightly(seen("needs_review")), [])
                self.assertEqual(nightly(seen("recorded")), [])
                self.assertEqual(len(nightly(seen("needs_review"))), 1)
                needs = " ".join(drift.store.read_json(drift.paths(str(self.home))["attention"])["needs_you"])
                self.assertIn("not trusted", needs)
        # Codex keeps its earlier approval when the hook changes, but asks for a new one.
        for definition, trusted, notices in (("one", "a", 0), ("two", "a", 1), ("two", "b", 0), ("three", "b", 1)):
            Path(drift.paths(str(self.home))["alerts"]).unlink(missing_ok=True)  # Else one notice a day.
            self.assertEqual(len(nightly(seen("recorded", definition, trusted))), notices, (definition, trusted))

    def test_scheduled_baseline_uses_only_free_checks(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        calls: list[list[str]] = []
        def free_runner(argv, **kwargs):
            calls.append(argv)
            if "debug" in argv:
                return completed('{"models": [{"slug": "good", "supported_reasoning_levels": [{"effort": "low"}]}]}')
            return completed(" ".join(drift.CODEX_FLAGS if "codex" in argv[0] else drift.CLAUDE_FLAGS))
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "run_cli_check") as paid, \
             mock.patch.object(drift, "run_gemma_check") as gemma:
            report = drift.scheduled_baseline(str(self.config), home=str(self.home),
                                              bridge=self.bridge(self.home / "codex"), runner=free_runner)
        self.assertTrue(report["recorded"])
        self.assertIsNotNone(drift._read_baseline(str(self.home)))
        paid.assert_not_called(); gemma.assert_not_called()
        self.assertFalse(any("DRIFT_DOCTOR_WORD" in " ".join(call) for call in calls))

    def test_scheduled_baseline_requires_passing_free_checks(self) -> None:
        current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
        cases = (
            ("codex_flags", {"ok": False, "missing": ["--model"]}, None, None, "Codex free flag check failed"),
            ("claude_flags", None, {"ok": False, "missing": ["--permission-mode"]}, None, "Claude free flag check failed"),
            ("codex_models", None, None, {"ok": False, "reason": "model unavailable"}, "model unavailable"),
        )
        for expected, codex_flags, claude_flags, models, message in cases:
            with self.subTest(expected=expected), \
                 mock.patch.object(drift, "inventory", return_value=current), \
                 mock.patch.object(drift, "_help_has_flags", return_value=codex_flags or {"ok": True}), \
                 mock.patch.object(drift, "_claude_help_has_flags", return_value=claude_flags or {"ok": True}), \
                 mock.patch.object(drift, "_model_check", return_value=models or {"ok": True}):
                report = drift.scheduled_baseline(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"))
            self.assertFalse(report["ok"])
            self.assertFalse(report["recorded"])
            self.assertIn(message, " ".join(report["needs_you"]))
            self.assertIsNone(drift._read_baseline(str(self.home)))
            drift._quick_cache.clear()
            with mock.patch.object(drift, "inventory", return_value=current):
                quick = drift.quick_check(str(self.config), home=str(self.home))
            self.assertEqual(quick["attention"], ["Run setup_bridge.py doctor once to record a baseline."])

    def test_scheduled_baseline_requires_matching_configured_gemma_pins(self) -> None:
        for name in ("delegate", "validator"):
            with self.subTest(name=name):
                current = self.inventory(codex=self.home / "codex", claude=self.home / "claude")
                current["gemma"][name] = {"path": "/configured/gemma", "pin_matches": False}
                with mock.patch.object(drift, "inventory", return_value=current), \
                     mock.patch.object(drift, "_help_has_flags", return_value={"ok": True}), \
                     mock.patch.object(drift, "_claude_help_has_flags", return_value={"ok": True}), \
                     mock.patch.object(drift, "_model_check", return_value={"ok": True}):
                    report = drift.scheduled_baseline(str(self.config), home=str(self.home), bridge=self.bridge(self.home / "codex"))
                self.assertFalse(report["ok"])
                self.assertIn(f"Gemma {name} pin", " ".join(report["needs_you"]))
                self.assertIsNone(drift._read_baseline(str(self.home)))

    def test_unknown_installed_consumer_version_is_not_a_mismatch(self) -> None:
        current = self.inventory(); current["consumers"] = [{"name": "firm-tools codex-job-runner", "version": "1.0"}]
        with mock.patch.object(drift, "inventory", return_value=current), \
             mock.patch.object(drift, "_npm_version_for_executable", return_value=None):
            report = drift.doctor(str(self.config), home=str(self.home))
        self.assertEqual(report["checks"]["consumer_pins"]["status"], "unknown")
        self.assertNotIn("pins 1.0", " ".join(report["needs_you"]))

    def test_ollama_digest_membership(self) -> None:
        class Reply:
            def __init__(self, value): self.value = value
            def read(self): return json.dumps(self.value).encode()
            def __enter__(self): return self
            def __exit__(self, *args): return False
        with mock.patch("agent_bridge.drift.urllib.request.urlopen", side_effect=[Reply({"version": "1"}), Reply({"models": [{"digest": "sha256:no"}, {"digest": "sha256:yes"}]})]): self.assertTrue(drift._ollama({"gemma_model_digest": "yes"})["model_present"])

        a, b = "a" * 64, "b" * 64
        with mock.patch("agent_bridge.drift.urllib.request.urlopen", return_value=Reply({"version": "1"})), \
             mock.patch.object(drift, "_local_ollama_models", return_value=[
                 {"digest": b}, {"digest": f"sha256:{a}"}, {"digest": a}, {"digest": "invalid"}]):
            self.assertEqual(drift._ollama({})["installed_model_digests"], [a, b])

    def test_unpinned_model_inventory_uses_loopback_without_redirects(self) -> None:
        with mock.patch("http.client.HTTPConnection") as connection:
            with self.assertRaises(ValueError):
                drift._local_ollama_models("http://example.invalid:11434")
            connection.assert_not_called()
            response = connection.return_value.getresponse.return_value
            response.status = 302
            self.assertIsNone(drift._local_ollama_models("http://localhost:11434"))
            connection.assert_called_once_with("127.0.0.1", 11434, timeout=2)
            connection.return_value.request.assert_called_once_with("GET", "/api/tags")
            response.read.assert_not_called()

    def inventory(self, *, codex: Path | None = None, claude: Path | None = None) -> dict:
        return {"version": 1, "at": 1.0, "config_path": str(self.config),
                "executables": {"claude": {"path": str(claude) if claude else None, "version": "1", "sha256": "claude"},
                                "codex": {"path": str(codex) if codex else None, "version": "1", "sha256": "codex"}},
                "ollama": {}, "gemma": {"delegate": {}, "validator": {}}, "paths": {},
                "hooks": {"claude": {"present": True, "launcher_exists": True},
                          "codex": {"present": True, "launcher_exists": True, "trust": "recorded"}},
                "codex_default_model": "good", "consumers": []}

    def launcher_flags(self) -> tuple[set[str], set[str]]:
        aliases = {"-m": "--model", "-s": "--sandbox", "-c": "--config", "-C": "--cd", "-p": "--print"}
        locations = (("backends/codex_backend.py", "build_argv", "codex"),
                     ("execution/codex_task.py", "_command", "codex"),
                     ("backends/claude_backend.py", "build_argv", "claude"),
                     ("execution/claude_task.py", "_command", "claude"),
                     ("drift.py", "run_cli_check", "codex"))
        found = {"codex": set(), "claude": set()}
        for relative, function, cli in locations:
            tree = ast.parse((ROOT / "src/agent_bridge" / relative).read_text(encoding="utf-8"))
            node = next(item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name == function)
            flags = {aliases.get(item.value, item.value) for item in ast.walk(node)
                     if isinstance(item, ast.Constant) and isinstance(item.value, str)
                     and item.value.startswith("-") and item.value != "-"}
            for name in (("codex", "claude") if cli == "both" else (cli,)):
                found[name].update(flags)
        return found["codex"], found["claude"]



class CodexNodeProbeTests(unittest.TestCase):
    def test_env_node_launcher_with_isolated_paths(self):
        # A computer with its own node in a usual place must not answer for the test's.
        which = drift.shutil.which
        patcher = mock.patch.object(
            drift.shutil, "which", side_effect=lambda name, *args, path=None, **more: None
            if path in ("/opt/homebrew/bin", "/usr/local/bin") else which(name, *args, path=path, **more))
        patcher.start()
        self.addCleanup(patcher.stop)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"; bin_dir.mkdir()
            bare = root / "bare"; bare.mkdir()
            codex = bin_dir / "codex"
            codex.write_text("#!/usr/bin/env node\nignored\n")
            codex.chmod(0o700)
            node = bin_dir / "node"
            node.write_text("#!/bin/sh\nprintf 'codex-cli 1.0\\n'\n")
            node.chmod(0o700)
            with mock.patch.dict(os.environ, {"HOME": str(root), "PATH": str(bare), "OPENAI_API_KEY": "secret"}):
                self.assertEqual(drift._version(str(codex), drift._run), "codex-cli 1.0")
                self.assertEqual(os.environ["PATH"], str(bare))
                self.assertEqual(drift._probe_env(str(codex))["PATH"], str(bin_dir) + os.pathsep + str(bare))
                node.unlink()
                self.assertEqual(drift._help_has_flags(str(codex))["reason"], "codex_runtime_missing: node")
                self.assertIsNone(drift._version(str(codex), drift._run))
                old = {"path": str(codex), "version": "codex-cli 1.0", "sha256": "same", "native_kind": "vendor_tree_v1", "native_sha256": "proof"}
                current = {**old, "version": None, "native_sha256": None, "runtime_missing": "node"}
                self.assertTrue(drift._same_executable(current, old))
                baseline = {"executables": {"codex": old, "claude": {}},
                            "ollama": None, "gemma": {}, "paths": {}, "hooks": {}}
                inventory = {**baseline, "executables": {"codex": current, "claude": {}}}
                self.assertNotIn("codex", drift.changes(inventory, baseline))
                with mock.patch.object(drift, "_desktop_notify") as notify:
                    drift.report_attention(str(root), {"changed": drift.changes(inventory, baseline), "needs_you": []})
                    notify.assert_not_called()
                fallback = bare / "node"
                fallback.write_text("#!/bin/sh\nprintf 'codex-cli 1.0\\n'\n")
                fallback.chmod(0o700)
                self.assertEqual(drift._version(str(codex), drift._run), "codex-cli 1.0")


if __name__ == "__main__":
    unittest.main()
