"""Exercise real admission, handoff validation and provenance with a fake peer."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from harness import Sandbox
from redaction_handoff import Preparation, VALID
from agent_bridge import broker, registry, worker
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
        cid = session = None
        for operation in (broker.start, broker.continue_):
            # The handoff fixture only knows the original two default peers.
            with mock.patch.dict(broker.PEER_OF, {peer: "claude"}):
                prep = Preparation(sb, peer, conversation_id=cid, session_id=session)
            cleared = (prep.root / "prompt.txt").read_bytes()
            clearance = (prep.root / "clearance.json").read_bytes()
            with mock.patch.object(broker, "_spawn_worker", return_value=os.getpid()), \
                    mock.patch.object(worker.preflight, "check_peer", return_value={
                        "executable": "synthetic-peer", "observed_version": "synthetic-1"}), \
                    mock.patch.object(worker, "_run_peer", return_value=PeerOutcome(
                        ErrorCategory.OK, payload=VALID.copy(), peer_session_id="session-1")) as send:
                job = operation(sb.cfg, "claude", prep.args, peer=peer)
                directory = Path(sb.cfg.job_dir(job["job_id"]))
                self.assertEqual(worker.execute(str(directory)), 0)
            send.assert_called_once()
            payload = send.call_args.kwargs["prompt"]
            evidence = sb.provenance(job["job_id"])["rulebook"]
            self.assertEqual((prep.root / "prompt.txt").read_bytes(), cleared)
            self.assertEqual((prep.root / "clearance.json").read_bytes(), clearance)
            if status == "ok":
                self.assertTrue(payload.startswith(b"## Team rules\n[BEGIN RULES]\n"))
                self.assertTrue(payload.endswith(b"[END RULES]\n\n" + cleared))
                self.assertEqual(evidence["byte_length"], len(payload) - len(cleared))
                self.assertEqual(evidence["manifest_version"], "1")
                self.assertEqual(len(evidence["file_hashes"]), 3)
            else:
                self.assertEqual(payload, cleared)
            self.assertEqual(evidence["attached"], status == "ok")
            if status == "broken":
                self.assertIn("hash mismatch", evidence["rulebook_status"])
            else:
                self.assertEqual(evidence["rulebook_status"], status)
            cid = prep.cid
            session = registry.load_conversation(sb.cfg, cid)["peer_session_id"]

    def test_cleared_start_and_continue(self):
        for peer in ("codex", "gemini"):
            for status in ("unset", "ok", "scan_flagged", "broken"):
                with self.subTest(peer=peer, status=status):
                    self.exercise(peer, status)
