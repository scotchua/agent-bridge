"""Exercise real admission, rulebook attachment and provenance with a fake peer."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from harness import SYNTHETIC_ANSWER, Sandbox
from agent_bridge import broker, envelope, worker
from agent_bridge.backends.base import PeerOutcome
from agent_bridge.errors import ErrorCategory
from agent_bridge.rulebook import cli, init


class ConsultationTests(unittest.TestCase):
    def exercise(self, peer, status):
        sb = Sandbox(enable_gemini=True)
        self.addCleanup(sb.cleanup)
        root = Path(sb.root) / "rules"
        if status != "unset":
            init.initialize(root)
            sb.cfg.raw["rulebook"] = {"path": str(root)}
            Path(sb.config_path).write_text(json.dumps(sb.cfg.raw), encoding="utf-8")
            if status in {"broken", "scan_flagged"}:
                (root / "TEAM-POLICY.md").write_text("Version: 1\nuser@example.com\n")
                if status == "scan_flagged":
                    cli.refresh(root)
        cid = None
        schema, _ = sb.cfg.load_schema()
        args = {"prompt": "Synthetic rulebook question", "source_classification": "synthetic"}
        for operation in (broker.start, broker.continue_):
            if cid is None:
                expected = envelope.build_initial(args["prompt"], schema, sb.cfg.contract_version)
            else:
                args["conversation_id"] = cid
                expected = envelope.build_continuation(args["prompt"], sb.cfg.contract_version)
            with mock.patch.object(broker, "_spawn_worker", return_value=os.getpid()), \
                    mock.patch.object(worker.preflight, "check_peer", return_value={
                        "executable": "synthetic-peer", "observed_version": "synthetic-1"}), \
                    mock.patch.object(worker, "_run_peer", return_value=PeerOutcome(
                        ErrorCategory.OK, payload=SYNTHETIC_ANSWER.copy(), peer_session_id="session-1")) as send:
                job = operation(sb.cfg, "claude", args, peer=peer)
                directory = Path(sb.cfg.job_dir(job["job_id"]))
                self.assertEqual(worker.execute(str(directory)), 0)
            send.assert_called_once()
            payload = send.call_args.kwargs["prompt"]
            evidence = sb.provenance(job["job_id"])["rulebook"]
            if status == "ok":
                self.assertTrue(payload.startswith("## Team rules\n[BEGIN RULES]\n"))
                self.assertTrue(payload.endswith("[END RULES]\n\n" + expected))
                self.assertEqual(evidence["byte_length"], len(payload.encode("utf-8")) - len(expected.encode("utf-8")))
                self.assertEqual(evidence["manifest_version"], "1")
                self.assertEqual(len(evidence["file_hashes"]), 3)
            else:
                self.assertEqual(payload, expected)
            self.assertEqual(evidence["attached"], status == "ok")
            if status == "broken":
                self.assertIn("hash mismatch", evidence["rulebook_status"])
            else:
                self.assertEqual(evidence["rulebook_status"], status)
            cid = job["conversation_id"]

    def test_rulebook_on_start_and_continue(self):
        for peer in ("codex", "gemini"):
            for status in ("unset", "ok", "scan_flagged", "broken"):
                with self.subTest(peer=peer, status=status):
                    self.exercise(peer, status)
