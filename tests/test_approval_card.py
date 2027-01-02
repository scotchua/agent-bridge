"""The approval card's own program, run the way the card runs it."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from agent_bridge import one_yes, send_binding
from agent_bridge.capacity_router import StageRouter
from agent_bridge.orchestration import autoroute, capacity_feed, delegation
from test_capacity_feed import NOW, codex_bucket, snapshot

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "approval-card" / "hooks" / "bridge.ts").read_text(encoding="utf-8")
PROGRAM = re.search(r"export const program = `\n(.*?)`\n", SOURCE, re.DOTALL).group(1)
LAUNCHER = re.search(r"export const launcher = '(.*)'\n", SOURCE).group(1)


@unittest.skipIf(os.name == "nt", "handing off work is not supported on Windows")
class ApprovalCardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "home"
        bridge = self.home / ".agent-bridge"
        bridge.mkdir(parents=True, mode=0o700)
        (bridge / "launcher-python").write_text(sys.executable + "\n", encoding="utf-8")
        os.chmod(bridge / "launcher-python", 0o600)
        self.repo = self.home / "demo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def card(self, *call, bridge=ROOT):
        done = subprocess.run(
            ["/usr/bin/env", "-i", f"HOME={self.home}", "PATH=/usr/bin:/bin", "/bin/sh", "-c", LAUNCHER,
             "agent-bridge-approvals", str(bridge), *call],
            input=PROGRAM, capture_output=True, text=True, timeout=60, cwd=self.home)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def set_up(self):
        paths = delegation.paths_for(str(self.home), str(ROOT))
        self.root, self.database = paths["state_root"], paths["capacity_db"]
        for folder in (self.root, os.path.join(self.root, "routing"), paths["execution_queue_root"]):
            os.makedirs(folder, mode=0o700, exist_ok=True)
        settings = delegation.build_config(str(self.home), str(ROOT), local_worker_executable=None)
        Path(paths["config"]).write_bytes(delegation.render_config_bytes(settings))
        os.chmod(paths["config"], 0o600)

    def access(self):
        return autoroute.load_policy(self.root).for_explicit_repo(str(self.repo))

    def test_it_says_so_when_work_cannot_be_handed_off_here(self):
        self.assertIn("not set up", self.card("show-project", str(self.repo))["error"])

    def test_it_says_so_when_the_bridge_is_too_old(self):
        old = self.home / "old"
        (old / "bin").mkdir(parents=True)
        shutil.copy(ROOT / "bin" / "agent-bridge-python", old / "bin")
        self.assertIn("too old", self.card("recent", "", bridge=old)["error"])

    def test_looking_at_a_project_allows_nothing_and_a_yes_allows_only_it(self):
        self.set_up()
        shown = self.card("show-project", str(self.repo))
        self.assertEqual(shown["project"], str(self.repo))
        self.assertEqual(self.access().rule, "none")
        (self.repo / "notes.txt").write_text("x", encoding="utf-8")
        for other in (self.repo / "notes.txt", self.repo / "missing"):
            self.assertIn("not a folder", self.card("show-project", str(other))["error"])
        self.assertIn("error", self.card("approve-project", str(self.repo), "0" * 64, "own"))
        self.assertIn("error", self.card("approve-project", str(self.repo), shown["seen"], ""))
        self.assertEqual(self.access().rule, "none")
        self.assertEqual(self.card("approve-project", str(self.repo), shown["seen"], "own"), {"approved": True})
        self.assertEqual(self.access().entry.classification, one_yes.PROJECT_ANSWERS["own"])
        found = self.card("recent", "")
        self.assertEqual((found["yeses"], found["more"]), ([str(self.repo)], False))
        self.assertEqual(self.card("recent", found["mark"])["yeses"], [])

    def test_an_id_number_in_a_folder_name_is_never_shown(self):
        self.repo = self.home / "client 123-45-6789"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.set_up()
        shown = self.card("show-project", str(self.repo))
        self.assertNotIn("6789", json.dumps(shown))
        self.assertFalse(shown["project"].startswith("/"))  # The card then shows nothing and names the command.
        one_yes.approve_project(self.root, str(self.repo), "own", seen=shown["seen"], approval_ref="test")
        self.assertEqual(self.card("recent", "")["yeses"], ["a project with a number in its name"])

    def test_a_limit_yes_lasts_until_the_reset_that_was_shown(self):
        self.set_up()
        self.assertIn("error", self.card("show-limit", "codex"))
        snapshots = Path(self.root, "snapshots")
        snapshots.mkdir()
        router, now = StageRouter(self.database), time.time()
        shift = now - NOW
        reading = snapshot("codex", [dict(bucket, freshness_at=bucket["freshness_at"] + shift,
                                          resets_at=bucket["resets_at"] + shift) for bucket in [codex_bucket(95)]])
        reading["received_at"] += shift
        (snapshots / "codex.json").write_text(json.dumps(reading), encoding="utf-8")
        capacity_feed.feed(router, snapshots, 90)
        shown = self.card("show-limit", "codex")
        self.assertEqual((shown["service"], shown["used_percent"]), ("codex", 95))
        self.assertRegex(shown["when"], r"^[A-Za-z0-9,:+ -]{5,60}$")  # The card shows nothing else.
        self.assertIn("error", self.card("approve-limit", "codex", "[]"))
        self.assertEqual(self.card("approve-limit", "codex", shown["seen"]), {"approved": True})
        self.assertEqual(self.card("recent", "")["yeses"], ["Codex usage limit"])

    def held_review(self, job, where="Test Data/example.txt"):
        folder = Path(self.root, "execution-queue", job, "harness", "review-1")
        folder.mkdir(parents=True)
        (folder / "receipt.json").write_text(json.dumps({
            "status": "refused", "reason": send_binding.REFUSED_IDENTIFIERS, "review_sha256": job[0] * 64,
            "reviewer_provider": "codex", "repo": str(self.repo), "base": "1" * 40, "head": "2" * 40,
            "identifier_classes": ["email"],
            "identifier_locations": [{"class": "email", "side": "head", "path": where, "line": 1}]}), encoding="utf-8")

    def test_a_review_yes_covers_the_one_shown_and_is_named_later(self):
        self.set_up()
        first, second = "a" * 32, "b" * 32
        for job in (first, second):
            self.held_review(job)
        shown, other = self.card("show-review", first), self.card("show-review", second)
        self.assertEqual((shown["ref"], other["ref"]), ("a" * 8, "b" * 8))  # Two alike can be told apart.
        self.assertEqual(shown["places"][0]["where"], "Test Data/example.txt")
        self.assertIn("error", self.card("approve-review", first, other["seen"]))
        self.assertEqual(self.card("recent", "")["yeses"], [])
        self.assertEqual(self.card("approve-review", first, shown["seen"]), {"approved": True})
        self.assertEqual(self.card("recent", "")["yeses"], ["sending review " + "a" * 8])
        saved = [json.loads(one.read_text(encoding="utf-8"))
                 for one in self.home.rglob(send_binding.EXCEPTIONS_DIR + "/*.json")]
        self.assertEqual([one["body_sha256"] for one in saved], ["a" * 64])

    def test_two_open_cards_for_one_review_give_one_send(self):
        self.set_up()
        job = "a" * 32
        self.held_review(job)
        shown, twin = self.card("show-review", job), self.card("show-review", job)
        self.assertEqual(shown, twin)
        self.assertEqual(self.card("approve-review", job, shown["seen"]), {"approved": True})
        self.assertIn("was approved after it was shown", self.card("approve-review", job, twin["seen"])["error"])
        self.assertEqual(len(list(self.home.rglob(send_binding.EXCEPTIONS_DIR + "/*.json"))), 1)
        self.assertEqual(len(self.card("recent", "")["yeses"]), 1)
        # A new card says what it would do, so its yes counts.
        self.assertEqual(self.card("approve-review", job, self.card("show-review", job)["seen"]), {"approved": True})

    def test_only_a_record_nobody_else_could_change_is_shown(self):
        self.set_up()
        one_yes.record_review(self.root, "a" * 8, approval_ref="test")
        one_yes.record_review(self.root, "not a review", approval_ref="test")
        self.assertEqual(self.card("recent", "")["yeses"], ["sending review " + "a" * 8, "an entry that cannot be read"])
        log = Path(self.root, one_yes.LOG_FILE)
        os.chmod(log, 0o666)
        self.assertIn("other accounts can change it", self.card("recent", "")["error"])
        os.chmod(log, 0o600)
        log.rename(log.with_name("real"))
        log.symlink_to(log.with_name("real"))
        self.assertIn("is a link", self.card("recent", "")["error"])

    def test_a_review_that_was_not_held_has_no_card(self):
        self.set_up()
        for call in (("show-review", "a" * 32), ("approve-review", "a" * 32, "b" * 64)):
            self.assertIn("error", self.card(*call))


if __name__ == "__main__":
    unittest.main()
