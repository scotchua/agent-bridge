"""Offline activation and consultation integration tests."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Sandbox
from agent_bridge import broker, drift, model_activation, registry, store, worker
from agent_bridge.orchestration import autoroute, config as orchestration_config


class ModelActivationTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(prefix="activation-home-")
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, {"HOME": home.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.sb = Sandbox(**{"codex.model": "gpt-5-terra", "codex.reasoning_effort": "high"})
        self.addCleanup(self.sb.cleanup)
        self.args = dict(lane="consultation", peer="codex", configured_model="gpt-5-terra", effort="high")

    def activate(self, **changes):
        model_activation.activate(self.sb.state, **(self.args | dict(active_model="gpt-6-terra", trigger="upgrade", qualification_key="key") | changes))

    def lookup(self, **changes):
        return model_activation.effective_model(self.sb.state, **(self.args | changes))

    def test_record_staleness_clear_and_permissions(self):
        self.assertEqual(self.lookup(), ("gpt-5-terra", "configured"))
        self.activate()
        self.assertEqual(self.lookup(), ("gpt-6-terra", "activated"))
        self.assertEqual(self.lookup(effort="low"), ("gpt-5-terra", "configured"))
        self.assertEqual(self.lookup(configured_model="other"), ("other", "configured"))
        if os.name != "nt":
            self.assertEqual(os.stat(os.path.join(self.sb.state, "model-activations.json")).st_mode & 0o777, 0o600)
        model_activation.clear(self.sb.state, lane="consultation", peer="codex")
        self.assertEqual(self.lookup(), ("gpt-5-terra", "configured"))

    def test_untrusted_record_falls_back(self):
        self.activate()
        path = Path(self.sb.state, "model-activations.json")
        if os.name != "nt":
            os.chmod(path, 0o666)
            self.assertEqual(model_activation.lookup(self.sb.state, **self.args),
                             ("gpt-5-terra", "configured", "activation_unreadable"))
            path.unlink()
            target = Path(self.sb.root, "target")
            target.write_text('{}')
            path.symlink_to(target)
            self.assertEqual(model_activation.lookup(self.sb.state, **self.args)[2], "activation_unreadable")

    def test_failure_memory_is_scoped_and_trusted(self):
        model_activation.record_failure(self.sb.state, **self.args, model="gpt-6-terra")
        model_activation.record_failure(self.sb.state, **self.args, model="gpt-6-terra")
        self.assertEqual(model_activation.failed_qualification(self.sb.state, **self.args), {"gpt-6-terra"})
        self.assertFalse(model_activation.failed_qualification(self.sb.state, **(self.args | {"effort": "low"})))
        self.assertFalse(model_activation.failed_qualification(self.sb.state, **(self.args | {"configured_model": "other"})))
        path = Path(self.sb.state, "model-qualification-failures.json")
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o666)
            with self.assertRaises(ValueError):
                model_activation.failed_qualification(self.sb.state, **self.args)

    def baseline_argv(self, job, conversation_id, thread_id=None):
        job_dir = self.sb.cfg.job_dir(job)
        argv = [self.sb.cfg.peer("codex")["executable"], "exec"]
        if thread_id:
            argv += ["resume", thread_id, "-"]
        argv += ["--json", "--ignore-user-config", "--ignore-rules", "--strict-config",
                 "--skip-git-repo-check", "--output-schema", os.path.join(job_dir, "contract.schema.json"),
                 "--output-last-message", os.path.join(job_dir, "attempts", "1", "last_message.txt"),
                 "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"',
                 "-c", 'model_reasoning_effort="high"',
                 "-c", 'web_search="disabled"']
        if not thread_id:
            argv += ["-s", "read-only", "-C", self.sb.cfg.workspace("codex", conversation_id),
                     "-m", "gpt-5-terra"]
        return argv

    def test_start_and_continue_preserve_exact_argv_and_reject_changed_model(self):
        started, status, _ = self.sb.run_to_completion("claude")
        self.assertEqual(status["status"], "complete")
        conv = registry.load_conversation(self.sb.cfg, started["conversation_id"])
        self.assertEqual(conv["start_model"], "gpt-5-terra")
        job = started["job_id"]
        argv = store.read_json(os.path.join(self.sb.cfg.job_dir(job), "attempts", "1", "argv.json"))
        expected = self.baseline_argv(job, started["conversation_id"])
        self.assertEqual(argv, expected)
        def resume():
            return broker.continue_(self.sb.cfg, "claude", {"conversation_id": started["conversation_id"], "prompt": "continue", "source_classification": "internal"})
        second = resume()
        self.assertEqual(self.sb.wait(second["job_id"])["status"], "complete")
        job = second["job_id"]
        argv = store.read_json(os.path.join(self.sb.cfg.job_dir(job), "attempts", "1", "argv.json"))
        expected = self.baseline_argv(job, started["conversation_id"], conv["peer_session_id"])
        self.assertEqual(argv, expected)
        self.activate(effort="low")
        stale = resume()
        self.assertEqual(self.sb.wait(stale["job_id"])["status"], "complete")
        argv = store.read_json(os.path.join(self.sb.cfg.job_dir(stale["job_id"]), "attempts", "1", "argv.json"))
        self.assertEqual(argv, self.baseline_argv(stale["job_id"], started["conversation_id"], conv["peer_session_id"]))
        self.activate()
        third = resume()
        status = self.sb.wait(third["job_id"])
        self.assertEqual(status["error_category"], "model_retired_start_new")
        self.assertEqual(status["attempts"], 0)
        result = broker.read(self.sb.cfg, "claude", {"job_id": third["job_id"]})
        self.assertIn("Start a new conversation", json.dumps(result))

    def test_reserved_activation_is_refused_before_peer_call(self):
        self.activate()
        with patch.object(broker, "_dispatch", side_effect=lambda cfg, peer, cid, job: {
                "job_id": job, "conversation_id": cid}):
            started = self.sb.consult("claude")
        with patch.object(drift, "discover_config", return_value="synthetic"), \
                patch.object(orchestration_config, "load", return_value=SimpleNamespace(state_root=self.sb.state)), \
                patch.object(autoroute, "load_policy", return_value=SimpleNamespace(reserved_models=("terra",))), \
                patch.object(worker, "_run_peer") as call:
            worker.execute(self.sb.cfg.job_dir(started["job_id"]))
        self.assertEqual(registry.read_status(self.sb.cfg, started["job_id"])["error_category"],
                         "model_activation_refused")
        call.assert_not_called()

    def test_config_edit_keeps_existing_conversation(self):
        from agent_bridge import config
        for activated in (False, True):
            with self.subTest(activated=activated):
                if activated:
                    self.activate()
                started, status, _ = self.sb.run_to_completion("claude")
                self.assertEqual(status["status"], "complete")
                conv = registry.load_conversation(self.sb.cfg, started["conversation_id"])
                with open(self.sb.config_path, encoding="utf-8") as handle:
                    document = json.load(handle)
                document["peers"]["codex"]["model"] = "gpt-7-terra"
                with open(self.sb.config_path, "w", encoding="utf-8") as handle:
                    json.dump(document, handle)
                self.sb.cfg = config.load(self.sb.config_path)
                result = broker.continue_(self.sb.cfg, "claude", {"conversation_id": started["conversation_id"], "prompt": "continue", "source_classification": "internal"})
                self.assertEqual(self.sb.wait(result["job_id"])["status"], "complete")
                argv = store.read_json(os.path.join(self.sb.cfg.job_dir(result["job_id"]), "attempts", "1", "argv.json"))
                self.assertEqual(argv, self.baseline_argv(result["job_id"], started["conversation_id"], conv["peer_session_id"]))
                document["peers"]["codex"]["model"] = "gpt-5-terra"
                with open(self.sb.config_path, "w", encoding="utf-8") as handle:
                    json.dump(document, handle)
                self.sb.cfg = config.load(self.sb.config_path)

    def test_stale_model_does_not_change_start_argv(self):
        self.activate(configured_model="older")
        started, status, _ = self.sb.run_to_completion("claude")
        self.assertEqual(status["status"], "complete")
        job = started["job_id"]
        argv = store.read_json(os.path.join(self.sb.cfg.job_dir(job), "attempts", "1", "argv.json"))
        self.assertEqual(argv, self.baseline_argv(job, started["conversation_id"]))

    def test_activated_start_and_unreadable_fallback(self):
        self.activate()
        started, status, _ = self.sb.run_to_completion("claude")
        self.assertEqual(status["status"], "complete")
        self.assertEqual(registry.load_conversation(self.sb.cfg, started["conversation_id"])["start_model"], "gpt-6-terra")
        argv = store.read_json(os.path.join(self.sb.cfg.job_dir(started["job_id"]), "attempts", "1", "argv.json"))
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-terra")
        Path(self.sb.state, "model-activations.json").write_text("{")
        self.assertEqual(model_activation.lookup(self.sb.state, **self.args), ("gpt-5-terra", "configured", "activation_unreadable"))
        started, status, _ = self.sb.run_to_completion("claude")
        self.assertEqual(status["status"], "complete")
        argv = store.read_json(os.path.join(self.sb.cfg.job_dir(started["job_id"]), "attempts", "1", "argv.json"))
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-5-terra")
        attention = store.read_json(os.path.join(os.environ["HOME"], ".agent-bridge", "drift", "attention.json"))["attention"]
        self.assertEqual(sum("Model activation record" in item for item in attention), 1)


if __name__ == "__main__":
    unittest.main()
