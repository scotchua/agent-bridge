"""Offline tests for the Stage 1b local queue runtime adapters."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_bridge.localq.runtime import (MIN_MEMORY_FREE_PERCENT, MacSampler,
                                         system_runner,
                                         foundation_thermal_state, thermal_level_name)
from agent_bridge.localq.service import IDLE_REFRESH_SECONDS, Service
from agent_bridge.orchestration.autoroute import LocalFirstConfig
from agent_bridge.localq.spool import ResourceSnapshot
from agent_bridge.localq import worker_child


class RuntimeTests(unittest.TestCase):
    def test_system_runner_returns_output_with_bounded_quiet_command(self):
        with patch("agent_bridge.localq.runtime.subprocess.check_output",
                   return_value="ready") as check_output:
            self.assertEqual(system_runner(["/usr/bin/uptime"]), "ready")
        check_output.assert_called_once_with(["/usr/bin/uptime"], text=True,
                                             stderr=subprocess.DEVNULL, timeout=2, shell=False)

    def test_foundation_thermal_probe_rejects_missing_process_info(self):
        objc = Mock()
        objc.objc_getClass.return_value = 1
        objc.sel_registerName.return_value = 2
        objc.objc_msgSend.return_value = 0
        with patch("agent_bridge.localq.runtime.ctypes.CDLL",
                   side_effect=[object(), objc]):
            with self.assertRaisesRegex(RuntimeError, "NSProcessInfo unavailable"):
                foundation_thermal_state()

    def test_sampler_initializes_empty_details(self):
        sampler = MacSampler(runner=lambda _: "", thermal_probe=None,
                             cores_probe=lambda: 4, clock=lambda: 100.0)
        self.assertEqual(sampler.last_details, {})

    def test_memory_threshold_is_the_aggressive_local_first_floor(self):
        self.assertEqual(MIN_MEMORY_FREE_PERCENT, 10.0)
        self.assertEqual(MacSampler._memory("System-wide memory free percentage: 10%"),
                         "normal")
        self.assertEqual(MacSampler._memory("System-wide memory free percentage: 9.9%"),
                         "high")

    def test_memory_rejects_unrecognized_output(self):
        with self.assertRaisesRegex(ValueError, "memory_pressure output not recognized"):
            MacSampler._memory("unrecognized memory status")

    def test_idle_seconds_rejects_unrecognized_output(self):
        with self.assertRaisesRegex(ValueError, "ioreg output not recognized"):
            MacSampler._idle_seconds("unrecognized idle status")

    @staticmethod
    def _sampler_for_validation(thermal="normal", cores=4):
        fixtures = {
            "/usr/bin/memory_pressure": "System-wide memory free percentage: 42%",
            "/usr/bin/pmset": "Now drawing from 'AC Power'",
            "/usr/sbin/ioreg": '"HIDIdleTime" = 1000000000',
            "/usr/bin/uptime": "load averages: 0.4 0.3 0.2",
            "/usr/bin/top": "CPU usage: 10% user, 10% sys, 80% idle",
        }
        return MacSampler(lambda argv: fixtures[argv[0]], thermal_probe=lambda: thermal,
                          cores_probe=lambda: cores, clock=lambda: 100.0)

    def test_sample_rejects_invalid_thermal_state(self):
        with self.assertRaisesRegex(ValueError, "thermal probe returned invalid state"):
            self._sampler_for_validation(thermal="warming").sample()

    def test_sample_rejects_zero_core_count(self):
        with self.assertRaisesRegex(ValueError, "invalid core count"):
            self._sampler_for_validation(cores=0).sample()

    def test_foundation_thermal_probe_returns_supported_state(self):
        self.assertIn(foundation_thermal_state(), {"normal", "high", "unknown"})

    def test_fair_thermal_is_usable_and_serious_defers(self):
        self.assertEqual([thermal_level_name(v) for v in (0, 1, 2, 3, 7)],
                         ["normal", "normal", "high", "high", "unknown"])

    def test_mac_sampler_parses_safe_fixture_and_unknown_thermal_defers(self):
        fixtures = {
            "/usr/bin/memory_pressure": "System-wide memory free percentage: 42%\n",
            "/usr/bin/pmset": "Now drawing from 'AC Power'\n -InternalBattery-0 100%; charging;\n",
            "/usr/sbin/ioreg": '"HIDIdleTime" = 120000000000\n',
            "/usr/bin/uptime": " 10:00 up 1 day, 1 user, load averages: 0.42 0.31 0.22\n",
            "/usr/bin/top": "Processes: 400 total\nCPU usage: 12.5% user, 7.5% sys, 80.0% idle\n",
        }
        sampler = MacSampler(lambda argv: fixtures[argv[0]], thermal_probe=lambda: "normal",
                             cores_probe=lambda: 8, clock=lambda: 100.0)
        snap = sampler.sample()
        self.assertEqual(snap, ResourceSnapshot(100.0, "normal", "normal", True, 120.0, 0.0525, 0.80))
        self.assertEqual(sampler.last_details["load_1"], 0.42)
        self.assertEqual(sampler.last_details["cpu_cores"], 8)
        with self.assertRaises(ValueError):
            MacSampler(lambda _: "bad").sample()

    def test_mac_sampler_tolerates_unparseable_or_failing_top_probe(self):
        fixtures = {
            "/usr/bin/memory_pressure": "System-wide memory free percentage: 42%\n",
            "/usr/bin/pmset": "Now drawing from 'AC Power'\n -InternalBattery-0 100%; charging;\n",
            "/usr/sbin/ioreg": '"HIDIdleTime" = 120000000000\n',
            "/usr/bin/uptime": " 10:00 up 1 day, 1 user, load averages: 0.42 0.31 0.22\n",
            "/usr/bin/top": "unexpected output with no CPU usage line\n",
        }
        sampler = MacSampler(lambda argv: fixtures[argv[0]], thermal_probe=lambda: "normal",
                             cores_probe=lambda: 8, clock=lambda: 100.0)
        snap = sampler.sample()
        self.assertIsNone(snap.cpu_idle_ratio)

        def raising_runner(argv):
            if argv[0] == "/usr/bin/top":
                raise RuntimeError("top unavailable")
            return fixtures[argv[0]]

        sampler = MacSampler(raising_runner, thermal_probe=lambda: "normal",
                             cores_probe=lambda: 8, clock=lambda: 100.0)
        snap = sampler.sample()
        self.assertIsNone(snap.cpu_idle_ratio)

    def test_worker_child_uses_explicit_paths_auto_provider_and_queue_provenance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worker, state = root / "worker.py", root / "state"
            worker.write_text("# fixture", encoding="utf-8")
            state.mkdir()
            import sqlite3
            db = sqlite3.connect(root / "localq.sqlite3")
            db.execute("CREATE TABLE jobs(job_id TEXT,classification TEXT,caller TEXT,purpose TEXT)")
            db.execute("INSERT INTO jobs VALUES('a1','public','codex','work')")
            db.commit(); db.close()
            value = {"status": "draft", "job_id": "b2", "provider": "apple", "output": {"answer": "draft"}}
            wire = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}) + "\n" + json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"isError": False, "content": [{"type": "text", "text": json.dumps(value)}]}}) + "\n"
            class Completed:
                returncode = 0
                stdout = wire
            with patch("agent_bridge.localq.worker_child.subprocess.run", return_value=Completed()) as run:
                output = worker_child.invoke({"job_id": "a1", "task_type": "summarize", "input": "source", "params": {}},
                                             worker=str(worker), state=str(state), queue_root=str(root))
            self.assertEqual(output["provider"], "apple")
            args = run.call_args.args[0]
            self.assertIn("--state", args)
            sent = run.call_args.kwargs["input"].splitlines()[1]
            tool_args = json.loads(sent)["params"]["arguments"]
            self.assertEqual(tool_args["provider"], "auto")
            self.assertEqual(tool_args["classification"], "public")
            self.assertNotIn("API_KEY", " ".join(run.call_args.kwargs["env"]))

    def test_worker_child_reports_its_own_fixed_reason_when_it_fails(self):
        """The exit status alone told the queue nothing; the child now prints
        the fixed diagnostic it raised, and only for the classes it raised."""
        import subprocess
        import sys
        env = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src")}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "state").mkdir()
            argv = [sys.executable, "-P", "-m", "agent_bridge.localq.worker_child", "--worker", str(root / "absent.py"),
                    "--state", str(root / "state"), "--queue-root", str(root)]
            completed = subprocess.run(argv, input=b"not json", capture_output=True, env=env, timeout=60)
            self.assertEqual(completed.returncode, 1)
            self.assertEqual(json.loads(completed.stdout),
                             {"ok": False, "error": "ValueError", "error_detail": "payload is not JSON"})
            completed = subprocess.run(argv, input=json.dumps({"job_id": "a1"}).encode(), capture_output=True, env=env, timeout=60)
            self.assertEqual(json.loads(completed.stdout),
                             {"ok": False, "error": "ValueError",
                              "error_detail": "worker path must be an existing absolute regular file"})

    def test_worker_child_forwards_an_explicit_supported_provider(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            worker, state = root / "worker.py", root / "state"
            worker.write_text("# fixture", encoding="utf-8")
            state.mkdir()
            import sqlite3
            db = sqlite3.connect(root / "localq.sqlite3")
            db.execute("CREATE TABLE jobs(job_id TEXT,classification TEXT,caller TEXT,purpose TEXT)")
            db.execute("INSERT INTO jobs VALUES('a1','synthetic','codex','test')")
            db.commit(); db.close()
            value = {"status": "draft", "job_id": "b2", "provider": "qwen", "output": {"answer": "draft"}}
            wire = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}) + "\n" + json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"isError": False, "content": [{"type": "text", "text": json.dumps(value)}]}}) + "\n"
            class Completed:
                returncode = 0
                stdout = wire
            with patch("agent_bridge.localq.worker_child.subprocess.run", return_value=Completed()) as run:
                worker_child.invoke({"job_id": "a1", "task_type": "summarize", "input": "source",
                                     "params": {"provider": "qwen"}},
                                    worker=str(worker), state=str(state), queue_root=str(root))
            sent = run.call_args.kwargs["input"].splitlines()[1]
            self.assertEqual(json.loads(sent)["params"]["arguments"]["provider"], "qwen")

            with self.assertRaisesRegex(ValueError, "provider must be"):
                worker_child.invoke({"job_id": "a1", "task_type": "summarize", "input": "source",
                                     "params": {"provider": "remote"}},
                                    worker=str(worker), state=str(state), queue_root=str(root))

    def test_service_once_writes_atomic_restartable_metadata_without_inference(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "spool"
            worker, state = Path(temporary) / "worker.py", Path(temporary) / "worker-state"
            worker.write_text("# fixture", encoding="utf-8"); state.mkdir()
            class Sampler:
                last_details = {"fixture": True}
                def sample(self):
                    return ResourceSnapshot(100.0, "normal", "unknown", True, 100.0)
            service = Service(str(root), str(worker), str(state), sampler=Sampler())
            first = service.once()
            restarted = Service(str(root), str(worker), str(state), sampler=Sampler()).once()
            saved = json.loads((root / "runtime-state.json").read_text())
            self.assertEqual(first["version"], 1)
            self.assertEqual(first["backend_id"], "private_worker")
            self.assertEqual(restarted["queue"]["state"], "local_queue")
            self.assertEqual(saved["sampler"], {"fixture": True})

    def _idle_services(self, temporary, *backend_ids):
        root = Path(temporary) / "spool"
        worker, state = Path(temporary) / "worker.py", Path(temporary) / "worker-state"
        worker.write_text("# fixture", encoding="utf-8")
        state.mkdir()
        samples = []

        class Sampler:
            last_details = {}

            def sample(self):
                samples.append(1)
                return ResourceSnapshot(time.time(), "normal", "normal", True, 100.0)

        return samples, [Service(str(root), str(worker), str(state), sampler=Sampler(),
                                 backend_id=backend_id) for backend_id in backend_ids]

    def test_idle_services_sharing_a_queue_share_one_sample(self):
        with tempfile.TemporaryDirectory() as temporary:
            samples, services = self._idle_services(temporary, *["same"] * 16)
            for _ in range(3):
                for instance in services:
                    self.assertIsNone(instance.once()["last_result"])
            self.assertEqual(len(samples), 1)
            saved = json.loads(services[0].state_path.read_text(encoding="utf-8"))
            with patch("agent_bridge.localq.service.time.time",
                       return_value=saved["updated_at"] + IDLE_REFRESH_SECONDS):
                services[1].once()
            self.assertEqual(len(samples), 2)

    @unittest.skipIf(os.name == "nt", "the sampling turn uses flock")
    def test_only_one_idle_service_samples_at_a_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            samples, (first, second) = self._idle_services(temporary, "same", "same")
            with first._sampling_turn() as mine:
                self.assertTrue(mine)
                self.assertIsNone(second.once()["last_result"])
            self.assertEqual(samples, [])
            second.once()
            self.assertEqual(len(samples), 1)

    def test_idle_refresh_stays_well_inside_the_liveness_limit(self):
        self.assertLess(IDLE_REFRESH_SECONDS, LocalFirstConfig().executor_liveness_seconds / 2)

    def test_services_that_disagree_do_not_sample_on_every_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            samples, services = self._idle_services(temporary, "old", "new")
            for _ in range(5):
                for instance in services:
                    instance.once()
            self.assertEqual(len(samples), 2)

    def test_a_hold_that_changes_back_is_published(self):
        for first_sees_the_change in (True, False):
            with self.subTest(first_sees_the_change=first_sees_the_change), \
                    tempfile.TemporaryDirectory() as temporary:
                _, (first, second) = self._idle_services(temporary, "same", "same")
                first.once("gemma_model")
                second.once()
                if first_sees_the_change:
                    first.once()
                first.once("gemma_model")
                saved = json.loads(first.state_path.read_text(encoding="utf-8"))
                self.assertEqual((saved["queue"]["dependency_hold"] or {}).get("dependency"),
                                 "gemma_model")

    def test_a_new_hold_or_a_loop_error_is_published_at_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            samples, (instance,) = self._idle_services(temporary, "same")
            instance.once()
            instance.once("gemma_model")
            saved = json.loads(instance.state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["queue"]["dependency_hold"]["dependency"], "gemma_model")
            instance.record_loop_error()
            instance.once("gemma_model")
            saved = json.loads(instance.state_path.read_text(encoding="utf-8"))
            self.assertIn("queue", saved)
            self.assertEqual(saved["loop_error"]["code"], "local_worker_loop_error")
            self.assertEqual(len(samples), 3)

    def test_service_persists_only_fixed_loop_error_diagnostic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "spool"
            worker, state = Path(temporary) / "worker.py", Path(temporary) / "worker-state"
            worker.write_text("# fixture", encoding="utf-8")
            state.mkdir()
            instance = Service(str(root), str(worker), str(state))
            with patch("agent_bridge.localq.service.time.time", return_value=321.5):
                instance.record_loop_error()
            saved = json.loads((root / "runtime-state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["loop_error"],
                             {"code": "local_worker_loop_error", "recorded_at": 321.5})
            restarted = Service(str(root), str(worker), str(state))
            self.assertEqual(restarted._last_loop_error, saved["loop_error"])


if __name__ == "__main__":
    unittest.main()
