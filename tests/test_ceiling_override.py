"""Tests for the operator-only, time-boxed capacity-feed ceiling override."""

import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
sys.path.insert(0, os.path.join(_REPO_ROOT, "src"))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from agent_bridge import capacity_router
from agent_bridge.capacity_router import (
    CAPACITY_NONE, DECLARED_SOURCE, MAX_FRESHNESS_SECONDS, PRESENCE_SOURCE,
    CapacityObservation, RoutingError, StageRouter)
from agent_bridge.orchestration import autodecide, capacity_feed, ceiling_override, gate
from test_capacity_feed import Clock, NOW, claude_bucket, codex_bucket, snapshot


def _load_tool():
    tool_path = os.path.join(_REPO_ROOT, "tools", "ceiling-override")
    loader = importlib.machinery.SourceFileLoader("ceiling_override_tool", tool_path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@unittest.skipIf(os.name != "posix", "POSIX-only ceiling override tests")
class CeilingOverrideReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.trust_root = Path(self.temp.name).resolve()
        os.chmod(self.trust_root, 0o755)
        self.mid = self.trust_root / "agent-bridge"
        self.mid.mkdir(mode=0o755)
        os.chmod(self.mid, 0o755)
        self.override_dir = self.mid / "ceiling-overrides"
        self.override_dir.mkdir(mode=0o755)
        os.chmod(self.override_dir, 0o755)
        self.uid = os.getuid()

    def tearDown(self):
        for path in (self.override_dir, self.mid, self.trust_root):
            try:
                os.chmod(path, 0o755)
            except OSError:
                pass
        self.temp.cleanup()

    def write_record(self, route="codex", data=None, *, filename=None, mode=0o644):
        if data is None:
            data = {"route": route, "set_at": NOW - 60, "expires_at": NOW + 3600}
        path = self.override_dir / (filename or f"{route}.json")
        if isinstance(data, bytes):
            path.write_bytes(data)
        elif isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(path, mode)
        return path

    def read_override(self, route="codex", now=NOW, *, override_dir=None,
                      owner_uid=None, trust_root=None):
        return ceiling_override.active_override(
            route, now,
            override_dir=self.override_dir if override_dir is None else override_dir,
            owner_uid=self.uid if owner_uid is None else owner_uid,
            trust_root=self.trust_root if trust_root is None else trust_root,
        )

    def test_live_record_honored(self):
        self.write_record()
        result = self.read_override()
        self.assertEqual(result, {
            "route": "codex",
            "set_at": NOW - 60.0,
            "expires_at": NOW + 3600.0,
            "source": ceiling_override.OVERRIDE_SOURCE,
        })

    def test_ignored_when_file_group_or_other_writable(self):
        for mode in (0o664, 0o646, 0o666):
            with self.subTest(mode=oct(mode)):
                self.write_record(mode=mode)
                self.assertIsNone(self.read_override())

    def test_ignored_when_dir_or_ancestor_group_or_other_writable(self):
        self.write_record()
        for target in (self.trust_root, self.mid, self.override_dir):
            for mode in (0o775, 0o757):
                with self.subTest(target=target.name, mode=oct(mode)):
                    os.chmod(target, mode)
                    try:
                        self.assertIsNone(self.read_override())
                    finally:
                        os.chmod(target, 0o755)
        self.assertIsNotNone(self.read_override())

    def test_ignored_when_wrong_owner(self):
        self.write_record()
        self.assertIsNone(self.read_override(owner_uid=self.uid + 1))

    def test_ignored_when_symlinked_file(self):
        real_file = self.trust_root / "real-codex.json"
        real_file.write_text(
            json.dumps({"route": "codex", "set_at": NOW - 60, "expires_at": NOW + 3600}),
            encoding="utf-8",
        )
        os.chmod(real_file, 0o644)
        os.symlink(real_file, self.override_dir / "codex.json")
        self.assertIsNone(self.read_override())

    def test_ignored_when_symlinked_dir(self):
        self.write_record()
        link_dir = self.mid / "link-overrides"
        os.symlink(self.override_dir, link_dir)
        self.assertIsNone(self.read_override(override_dir=link_dir))

        link_mid = self.trust_root / "link-mid"
        os.symlink(self.mid, link_mid)
        self.assertIsNone(self.read_override(override_dir=link_mid / "ceiling-overrides"))

    def test_over_24h_span_ignored_and_exact_24h_honored(self):
        self.write_record(data={"route": "codex", "set_at": NOW, "expires_at": NOW + 24 * 3600 + 1})
        self.assertIsNone(self.read_override())

        self.write_record(data={"route": "codex", "set_at": NOW, "expires_at": NOW + 24 * 3600})
        self.assertIsNotNone(self.read_override())

    def test_expired_record_ignored(self):
        for expires_at in (NOW, NOW - 1):
            with self.subTest(expires_at=expires_at):
                self.write_record(data={"route": "codex", "set_at": NOW - 3600, "expires_at": expires_at})
                self.assertIsNone(self.read_override())

    def test_set_at_in_future_over_60s_ignored(self):
        self.write_record(data={"route": "codex", "set_at": NOW + 61, "expires_at": NOW + 3600})
        self.assertIsNone(self.read_override())

        self.write_record(data={"route": "codex", "set_at": NOW + 60, "expires_at": NOW + 3600})
        self.assertIsNotNone(self.read_override())

    def test_expires_at_not_after_set_at_ignored(self):
        for set_at, expires_at in ((NOW + 10, NOW + 10), (NOW + 20, NOW + 10)):
            with self.subTest(set_at=set_at, expires_at=expires_at):
                self.write_record(data={"route": "codex", "set_at": set_at, "expires_at": expires_at})
                self.assertIsNone(self.read_override())

    def test_wrong_route_in_json_or_unknown_route_ignored(self):
        self.write_record(
            route="codex",
            data={"route": "claude", "set_at": NOW - 60, "expires_at": NOW + 3600},
        )
        self.assertIsNone(self.read_override("codex"))
        self.assertIsNone(self.read_override("local"))

    def test_bool_or_non_finite_times_ignored(self):
        bad_records = {
            "bool_set_at_true": {"route": "codex", "set_at": True, "expires_at": NOW + 3600},
            "bool_set_at_false": {"route": "codex", "set_at": False, "expires_at": NOW + 3600},
            "bool_expires_at": {"route": "codex", "set_at": NOW - 60, "expires_at": True},
            "inf_expires_at": {"route": "codex", "set_at": NOW - 60, "expires_at": float("inf")},
            "nan_expires_at": {"route": "codex", "set_at": NOW - 60, "expires_at": float("nan")},
            "neg_inf_set_at": {"route": "codex", "set_at": float("-inf"), "expires_at": NOW + 3600},
            "nan_set_at": {"route": "codex", "set_at": float("nan"), "expires_at": NOW + 3600},
            "str_set_at": {"route": "codex", "set_at": str(NOW - 60), "expires_at": NOW + 3600},
        }
        for name, record in bad_records.items():
            with self.subTest(name=name):
                self.write_record(data=record)
                self.assertIsNone(self.read_override())

    def test_bad_json_ignored(self):
        for name, raw in (("truncated", "{not json"), ("list", "[]"), ("bad_utf8", b"\xff\xfe")):
            with self.subTest(name=name):
                self.write_record(data=raw)
                self.assertIsNone(self.read_override())

    def test_oversize_file_ignored(self):
        base = json.dumps({"route": "codex", "set_at": NOW - 60, "expires_at": NOW + 3600})
        exact = base + " " * (ceiling_override.MAX_OVERRIDE_BYTES - len(base))
        self.write_record(data=exact)
        self.assertIsNotNone(self.read_override())

        oversize = base + " " * (ceiling_override.MAX_OVERRIDE_BYTES + 1 - len(base))
        self.write_record(data=oversize)
        self.assertIsNone(self.read_override())

    def test_directory_outside_trust_root_ignored(self):
        with tempfile.TemporaryDirectory() as other_tmp:
            other_root = Path(other_tmp).resolve()
            os.chmod(other_root, 0o755)
            other_dir = other_root / "ceiling-overrides"
            other_dir.mkdir(mode=0o755)
            os.chmod(other_dir, 0o755)
            path = other_dir / "codex.json"
            path.write_text(
                json.dumps({"route": "codex", "set_at": NOW - 60, "expires_at": NOW + 3600}),
                encoding="utf-8",
            )
            os.chmod(path, 0o644)
            self.assertIsNone(self.read_override(override_dir=other_dir, trust_root=self.trust_root))
        self.assertIsNone(self.read_override(override_dir=Path("relative/overrides")))


@unittest.skipIf(os.name != "posix", "POSIX-only ceiling override tests")
class CeilingOverrideFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        os.chmod(self.root, 0o755)
        self.snapshot_dir = self.root / "snapshots"
        self.snapshot_dir.mkdir(mode=0o755)
        self.override_dir = self.root / "overrides"
        self.override_dir.mkdir(mode=0o755)
        os.chmod(self.override_dir, 0o755)
        self.uid = os.getuid()
        self.clock = Clock()
        self.router = StageRouter(
            self.root / "router.sqlite3",
            clock=self.clock,
            override_dir=self.override_dir,
            override_owner_uid=self.uid,
            override_trust_root=self.root,
        )
        self.suspended_path = self.snapshot_dir / capacity_feed.SUSPENDED_FILE

    def tearDown(self):
        self.temp.cleanup()

    def write_snapshot(self, source, data):
        text = data if isinstance(data, str) else json.dumps(data)
        (self.snapshot_dir / f"{source}.json").write_text(text, encoding="utf-8")

    def write_override(self, route, *, set_at=None, expires_at):
        record = {
            "route": route,
            "set_at": self.clock.now - 60 if set_at is None else set_at,
            "expires_at": expires_at,
        }
        path = self.override_dir / f"{route}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        os.chmod(path, 0o644)
        return path

    def clear_override(self, route):
        path = self.override_dir / f"{route}.json"
        if path.exists():
            path.unlink()

    def run_feed(self, ceiling=90, **kwargs):
        return {
            r["route"]: r
            for r in capacity_feed.feed(
                self.router, self.snapshot_dir, ceiling,
                override_dir=self.override_dir,
                override_owner_uid=self.uid,
                override_trust_root=self.root,
                **kwargs,
            )
        }

    def status(self, route):
        return self.router.report()["capacity"].get(route, {}).get("status")

    def row(self, route):
        return next((r for r in self.router.capacity_rows() if r["route"] == route), None)

    def test_no_override_refuses(self):
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95)]))
        result = self.run_feed()["codex"]
        self.assertEqual(result["action"], "refused")
        self.assertEqual(result["reason"], "over_ceiling")
        self.assertEqual(self.status("codex"), "unavailable")
        self.assertEqual(self.router.ceiling_suspensions(), [])
        self.assertFalse(self.suspended_path.exists())

    def test_honored_override_warns_without_refusal_row(self):
        expires_at = NOW + 7200
        self.write_override("codex", expires_at=expires_at)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=3600)]))
        result = self.run_feed()["codex"]
        self.assertEqual(result["reason"], "over_ceiling_operator_override")
        self.assertEqual(result["action"], "warned")
        self.assertEqual(result["override_expires_at"], expires_at)
        self.assertEqual(result["ceiling_returns_at"], expires_at - capacity_feed.OVERRIDE_LEAD_SECONDS)
        self.assertEqual(result["max_used_percent"], 95)
        self.assertEqual(self.router.capacity_rows(), [])
        self.assertNotEqual(self.status("codex"), "unavailable")
        self.assertFalse(self.suspended_path.exists())
        susp = self.router.ceiling_suspension("codex")
        self.assertIsNotNone(susp)
        self.assertEqual(susp["until"], NOW + 3600)
        self.assertEqual(len(json.loads(susp["causes"])), 1)

    def test_override_lifts_existing_refusal_and_writes_suspension(self):
        self.write_snapshot("claude", snapshot("claude", [
            claude_bucket(95, window="seven_day", resets_in=10800),
        ]))
        self.assertEqual(self.run_feed()["claude"]["action"], "refused")
        self.assertEqual(self.status("claude"), "unavailable")

        self.write_override("claude", expires_at=NOW + 3600)
        self.write_snapshot("claude", snapshot("claude", [
            claude_bucket(92, window="five_hour", resets_in=3600),
        ]))
        result = self.run_feed()["claude"]
        self.assertEqual(result["reason"], "over_ceiling_operator_override")
        self.assertEqual(result["action"], "ended_own_refusal")
        self.assertNotEqual(self.status("claude"), "unavailable")
        self.assertFalse(self.suspended_path.exists())
        susp = self.router.ceiling_suspension("claude")
        self.assertIsNotNone(susp)
        self.assertEqual(susp["until"], NOW + 10800)
        self.assertEqual(
            {c["key"] for c in json.loads(susp["causes"])},
            {"claude|seven_day", "claude|five_hour"},
        )

    def test_ceiling_returns_inside_final_600_seconds(self):
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=7200)]))
        self.write_override("codex", expires_at=NOW + capacity_feed.OVERRIDE_LEAD_SECONDS)
        result = self.run_feed()["codex"]
        self.assertEqual(result["action"], "refused")
        self.assertEqual(result["reason"], "over_ceiling")
        self.assertEqual(self.status("codex"), "unavailable")

    def test_ceiling_returns_on_lead_boundary_after_active_override(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=7200)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.assertNotEqual(self.status("codex"), "unavailable")

        self.clock.now = NOW + 3600 - capacity_feed.OVERRIDE_LEAD_SECONDS
        self.write_snapshot("codex", snapshot(
            "codex",
            [codex_bucket(95, resets_in=7200, freshness_at=self.clock.now - 30)],
            received_at=self.clock.now - 30,
        ))
        result = self.run_feed()["codex"]
        self.assertEqual(result["override_ended"], "restored_after_override")
        self.assertEqual(self.status("codex"), "unavailable")
        self.assertEqual(self.row("codex")["source"], capacity_feed.FEED_SOURCE)

    def test_after_expiry_with_stale_snapshot_restores_suspended_refusal(self):
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=14400)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")

        self.clock.now = NOW + 60
        self.write_override("codex", set_at=self.clock.now, expires_at=self.clock.now + 7200)
        lifted = self.run_feed()["codex"]
        self.assertEqual(lifted["action"], "ended_own_refusal")
        self.assertNotEqual(self.status("codex"), "unavailable")

        # Override expires after 2h; snapshot from NOW - 60 is now >120 min old (stale for codex).
        self.clock.now = NOW + 7261
        result = self.run_feed()["codex"]
        self.assertEqual(result["reason"], "snapshot_stale")
        self.assertEqual(result["override_ended"], "restored_after_override")
        self.assertEqual(self.status("codex"), "unavailable")
        row = self.row("codex")
        self.assertEqual((row["source"], row["trusted"], row["available"]),
                         (capacity_feed.FEED_SOURCE, 1, 0))
        self.assertEqual(row["fresh_until"],
                         min(self.clock.now + MAX_FRESHNESS_SECONDS, NOW + 14400))
        causes = json.loads(self.router.refusal_causes("codex")["causes"])
        self.assertEqual({c["key"] for c in causes}, {"codex|primary|codex|300"})
        self.assertIsNone(self.router.ceiling_suspension("codex"))

    def test_after_expiry_with_missing_snapshot_restores_suspended_refusal(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=10800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.assertEqual(self.router.capacity_rows(), [])

        self.clear_override("codex")
        (self.snapshot_dir / "codex.json").unlink()
        self.clock.now = NOW + 120
        result = self.run_feed()["codex"]
        self.assertEqual(result["reason"], "snapshot_unknown")
        self.assertEqual(result["override_ended"], "restored_after_override")
        self.assertEqual(self.status("codex"), "unavailable")
        self.assertEqual(self.row("codex")["fresh_until"], NOW + 10800)

    def test_expired_suspended_window_not_restored(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=1800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")

        (self.snapshot_dir / "codex.json").unlink()
        self.clock.now = NOW + 3601
        result = self.run_feed()["codex"]
        self.assertNotIn("override_ended", result)
        self.assertEqual(self.router.capacity_rows(), [])
        self.assertIsNone(self.router.ceiling_suspension("codex"))

    def test_under_ceiling_unaffected(self):
        self.write_override("codex", expires_at=NOW + 7200)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(50)]))
        result = self.run_feed()["codex"]
        self.assertEqual((result["action"], result["reason"]), ("none", "under_ceiling"))
        self.assertEqual(self.router.capacity_rows(), [])
        self.assertEqual(self.router.ceiling_suspensions(), [])
        self.assertFalse(self.suspended_path.exists())

    def test_dry_run_writes_nothing(self):
        # Case 1: honored override with no existing refusal.
        self.write_override("codex", expires_at=NOW + 7200)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=7200)]))
        result = self.run_feed(dry_run=True)["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("warned", "over_ceiling_operator_override"))
        self.assertEqual(self.router.capacity_rows(), [])
        self.assertEqual(self.router.ceiling_suspensions(), [])
        self.assertFalse(self.suspended_path.exists())

        # Case 2: honored override with an existing feeder refusal.
        self.clear_override("codex")
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")
        before = self.row("codex").copy()
        self.write_override("codex", expires_at=NOW + 7200)
        result = self.run_feed(dry_run=True)["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("would_end_refusal", "over_ceiling_operator_override"))
        self.assertEqual(self.row("codex"), before)
        self.assertEqual(self.router.ceiling_suspensions(), [])
        self.assertFalse(self.suspended_path.exists())

        # Case 3: ended override with a suspension row in the router DB.
        self.assertEqual(self.run_feed()["codex"]["action"], "ended_own_refusal")
        row_before = self.row("codex").copy()
        susp_before = self.router.ceiling_suspension("codex")
        self.assertIsNotNone(susp_before)
        self.clear_override("codex")
        (self.snapshot_dir / "codex.json").unlink()
        self.clock.now = NOW + 120
        dry = self.run_feed(dry_run=True)["codex"]
        self.assertEqual(dry["override_ended"], "would_restore_after_override")
        self.assertEqual(self.row("codex"), row_before)
        self.assertEqual(self.router.ceiling_suspension("codex"), susp_before)
        # Read-side enforcement already reports unavailable without a feed write.
        self.assertEqual(self.status("codex"), "unavailable")
        self.assertTrue(self.router.report()["capacity"]["codex"].get("ceiling_override_ended"))

        # Case 4: legacy JSON file is neither migrated nor deleted during dry_run.
        legacy_payload = json.dumps({
            "claude": {
                "until": NOW + 7200,
                "causes": [{"key": "claude|five_hour", "resets_at": NOW + 7200, "used_percent": 95}],
            }
        })
        self.suspended_path.write_text(legacy_payload, encoding="utf-8")
        dry_legacy = self.run_feed(dry_run=True)["claude"]
        self.assertEqual(dry_legacy["override_ended"], "would_restore_after_override")
        self.assertTrue(self.suspended_path.exists())
        self.assertEqual(self.suspended_path.read_text(encoding="utf-8"), legacy_payload)
        self.assertIsNone(self.router.ceiling_suspension("claude"))

    def test_corrupt_and_invalid_suspended_file_tolerated(self):
        bad_payloads = [
            "{not json",
            "[]",
            json.dumps({
                "unknown": {"until": NOW + 3600, "causes": [{"key": "k", "resets_at": NOW + 3600, "used_percent": 95}]},
                "codex": {"until": True, "causes": [{"key": "k", "resets_at": NOW + 3600, "used_percent": 95}]},
                "claude": {"until": NOW + 3600, "causes": [{"key": "k", "resets_at": "bad", "used_percent": 95}]},
                "gemini": {"until": NOW + 3600, "causes": []},
            }),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload[:20]):
                self.suspended_path.write_text(payload, encoding="utf-8")
                results = self.run_feed()
                self.assertEqual(set(results), {"codex", "claude", "gemini"})
                self.assertEqual(self.router.capacity_rows(), [])
                self.assertEqual(self.router.ceiling_suspensions(), [])
                self.assertFalse(self.suspended_path.exists())

    def test_feed_writes_suspension_before_ending_own_refusal(self):
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=7200)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")
        self.write_override("codex", expires_at=NOW + 3600)

        calls = []
        orig_suspend = self.router.suspend_ceiling
        orig_end = self.router.end_refusal

        def tracked_suspend(*args, **kwargs):
            calls.append("suspend_ceiling")
            return orig_suspend(*args, **kwargs)

        def tracked_end(*args, **kwargs):
            calls.append("end_refusal")
            return orig_end(*args, **kwargs)

        with mock.patch.object(self.router, "suspend_ceiling", side_effect=tracked_suspend), \
                mock.patch.object(self.router, "end_refusal", side_effect=tracked_end):
            result = self.run_feed()["codex"]

        self.assertEqual(result["action"], "ended_own_refusal")
        self.assertEqual(calls, ["suspend_ceiling", "end_refusal"])
        self.assertIsNotNone(self.router.ceiling_suspension("codex"))

    def test_feed_keeps_suspension_while_another_source_covers_and_restores_later(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=10800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.assertIsNotNone(self.router.ceiling_suspension("codex"))

        # Another source records a fresh trusted refusal covering the route.
        self.router.observe_capacity(
            CapacityObservation("codex", NOW, NOW + 1800, False, "quota:exhausted"),
            trusted=True,
        )
        self.clear_override("codex")
        (self.snapshot_dir / "codex.json").unlink()

        self.clock.now = NOW + 120
        covered = self.run_feed()["codex"]
        self.assertNotIn("override_ended", covered)
        self.assertEqual(self.row("codex")["source"], "quota:exhausted")
        self.assertIsNotNone(self.router.ceiling_suspension("codex"))

        # Once the other refusal expires, a later feed pass restores FEED_SOURCE and clears.
        self.clock.now = NOW + 1801
        restored = self.run_feed()["codex"]
        self.assertEqual(restored["override_ended"], "restored_after_override")
        self.assertEqual(self.row("codex")["source"], capacity_feed.FEED_SOURCE)
        self.assertEqual(self.row("codex")["fresh_until"], NOW + 10800)
        self.assertIsNone(self.router.ceiling_suspension("codex"))

    def test_feed_migrates_legacy_json_file_keeping_max_until_and_deletes_file(self):
        self.router.suspend_ceiling(
            "claude",
            until=NOW + 14400,
            causes=json.dumps([
                {"key": "claude|seven_day", "resets_at": NOW + 14400, "used_percent": 95}
            ]),
        )
        self.suspended_path.write_text(json.dumps({
            "claude": {
                "until": NOW + 7200,
                "causes": [{"key": "claude|five_hour", "resets_at": NOW + 7200, "used_percent": 92}],
            },
            "codex": {
                "until": NOW + 9000,
                "causes": [{"key": "codex|primary|codex|300", "resets_at": NOW + 9000, "used_percent": 96}],
            },
        }), encoding="utf-8")
        # Keep claude overridden so its migrated suspension stays in the table;
        # codex has no override so feed restores its refusal and clears its row.
        self.write_override("claude", set_at=NOW, expires_at=NOW + 7200)

        results = self.run_feed()
        self.assertFalse(self.suspended_path.exists())
        claude_susp = self.router.ceiling_suspension("claude")
        self.assertIsNotNone(claude_susp)
        self.assertEqual(claude_susp["until"], NOW + 14400)
        self.assertEqual(
            {c["key"] for c in json.loads(claude_susp["causes"])},
            {"claude|seven_day", "claude|five_hour"},
        )
        self.assertEqual(results["codex"]["override_ended"], "restored_after_override")
        self.assertEqual(self.row("codex")["source"], capacity_feed.FEED_SOURCE)
        self.assertEqual(self.row("codex")["fresh_until"], NOW + 9000)
        self.assertIsNone(self.router.ceiling_suspension("codex"))


@unittest.skipIf(os.name != "posix", "POSIX-only ceiling override tests")
class CeilingOverrideDispatchEnforcementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        os.chmod(self.root, 0o755)
        self.snapshot_dir = self.root / "snapshots"
        self.snapshot_dir.mkdir(mode=0o755)
        self.override_dir = self.root / "overrides"
        self.override_dir.mkdir(mode=0o755)
        os.chmod(self.override_dir, 0o755)
        self.uid = os.getuid()
        self.clock = Clock()
        self.router = StageRouter(
            self.root / "router.sqlite3",
            clock=self.clock,
            override_dir=self.override_dir,
            override_owner_uid=self.uid,
            override_trust_root=self.root,
        )

    def tearDown(self):
        self.temp.cleanup()

    def write_snapshot(self, source, data):
        text = data if isinstance(data, str) else json.dumps(data)
        (self.snapshot_dir / f"{source}.json").write_text(text, encoding="utf-8")

    def write_override(self, route, *, set_at=None, expires_at):
        record = {
            "route": route,
            "set_at": self.clock.now - 60 if set_at is None else set_at,
            "expires_at": expires_at,
        }
        path = self.override_dir / f"{route}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        os.chmod(path, 0o644)
        return path

    def clear_override(self, route):
        path = self.override_dir / f"{route}.json"
        if path.exists():
            path.unlink()

    def run_feed(self, ceiling=90, **kwargs):
        return {
            r["route"]: r
            for r in capacity_feed.feed(
                self.router, self.snapshot_dir, ceiling,
                override_dir=self.override_dir,
                override_owner_uid=self.uid,
                override_trust_root=self.root,
                **kwargs,
            )
        }

    def observe_available(self, route, *, lifetime=7200, source=DECLARED_SOURCE):
        now = self.clock()
        self.router.observe_capacity(
            CapacityObservation(route, now, now + lifetime, True, source),
            trusted=True,
        )

    def fresh_routes_db(self):
        with self.router._db() as db:
            return self.router._fresh_routes(db, self.clock())

    def test_override_lead_seconds_shared_from_ceiling_override(self):
        self.assertEqual(ceiling_override.OVERRIDE_LEAD_SECONDS, 600.0)
        self.assertIs(capacity_feed.OVERRIDE_LEAD_SECONDS, ceiling_override.OVERRIDE_LEAD_SECONDS)
        self.assertIs(capacity_router.OVERRIDE_LEAD_SECONDS, ceiling_override.OVERRIDE_LEAD_SECONDS)

    def test_g1_sleep_past_lead_boundary_enforces_without_feed_pass(self):
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=14400)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")

        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.assertEqual(self.run_feed()["codex"]["action"], "ended_own_refusal")
        self.assertIsNotNone(self.router.ceiling_suspension("codex"))

        self.observe_available("codex", lifetime=7200, source=PRESENCE_SOURCE)
        self.observe_available("claude", lifetime=7200, source=DECLARED_SOURCE)

        # Just before expires_at - 600: override is still honored.
        self.clock.now = NOW + 2999
        self.assertEqual(self.fresh_routes_db(), {"claude", "codex"})
        self.assertEqual(autodecide.fresh_routes(self.router), frozenset({"claude", "codex"}))
        self.assertEqual(self.router.report()["capacity"]["codex"]["status"], "available")
        self.assertNotIn("ceiling_override_ended", self.router.report()["capacity"]["codex"])

        # Advance past expires_at - 600 (e.g. Mac wakes from sleep) with NO feed pass.
        self.clock.now = NOW + 3000
        self.assertEqual(self.fresh_routes_db(), {"claude"})
        self.assertEqual(autodecide.fresh_routes(self.router), frozenset({"claude"}))

        entry = self.router.report()["capacity"]["codex"]
        self.assertEqual(entry["status"], "unavailable")
        self.assertEqual(entry["available"], 0)
        self.assertEqual(entry["source"], capacity_feed.FEED_SOURCE)
        self.assertTrue(entry["trusted"])
        self.assertTrue(entry["ceiling_override_ended"])

        self.router.register("item-g1", "build", allowed_routes=["codex"])
        blocked = self.router.assign("item-g1", "build", owner_id="owner",
                                     lease_seconds=60, expected_revision=0)
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["blocked_reason"], "no_fresh_eligible_route")
        self.assertEqual(blocked["blocked_reason_detail"], {"codex": "quota_over_ceiling"})

        with self.assertRaisesRegex(RoutingError, "no_fresh_eligible_route"):
            self.router.require_execution_presence("codex")

    def test_clear_takes_effect_on_next_dispatch_without_feed_pass(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 7200)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=10800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.observe_available("codex", lifetime=7200)

        self.assertEqual(self.fresh_routes_db(), {"codex"})

        # Root tool deletes the override record; NO feed pass runs.
        self.clear_override("codex")
        self.assertEqual(self.fresh_routes_db(), set())
        self.assertEqual(autodecide.fresh_routes(self.router), frozenset())

        entry = self.router.report()["capacity"]["codex"]
        self.assertEqual(entry["status"], "unavailable")
        self.assertEqual(entry["available"], 0)
        self.assertEqual(entry["source"], capacity_feed.FEED_SOURCE)
        self.assertTrue(entry["ceiling_override_ended"])

        self.router.register("item-clear", "build", allowed_routes=["codex"])
        blocked = self.router.assign("item-clear", "build", owner_id="owner",
                                     lease_seconds=60, expected_revision=0)
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["blocked_reason"], "no_fresh_eligible_route")

    def test_g2_other_source_refusal_expires_after_override_end_with_no_feed_pass(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=10800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")

        # Another source's trusted refusal covers the route past the override's end.
        self.router.observe_capacity(
            CapacityObservation("codex", NOW, NOW + 4000, False, "quota:exhausted"),
            trusted=True,
        )
        # Override ends; feed pass sees the other refusal and keeps the suspension.
        self.clock.now = NOW + 3000
        (self.snapshot_dir / "codex.json").unlink()
        self.run_feed()
        self.assertIsNotNone(self.router.ceiling_suspension("codex"))

        # Other refusal expires with NO feed pass, and declaration replays available=1.
        self.clock.now = NOW + 4001
        self.observe_available("codex", lifetime=900, source=DECLARED_SOURCE)
        self.assertEqual(self.fresh_routes_db(), set())
        self.assertEqual(autodecide.fresh_routes(self.router), frozenset())

        entry = self.router.report()["capacity"]["codex"]
        self.assertEqual(entry["status"], "unavailable")
        self.assertEqual(entry["available"], 0)
        self.assertEqual(entry["source"], capacity_feed.FEED_SOURCE)
        self.assertTrue(entry["ceiling_override_ended"])

        self.router.register("item-g2", "build", allowed_routes=["codex"])
        blocked = self.router.assign("item-g2", "build", owner_id="owner",
                                     lease_seconds=60, expected_revision=0)
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["blocked_reason"], "no_fresh_eligible_route")

    def test_honored_override_keeps_route_eligible_with_fresh_available_row(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 7200)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=10800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.observe_available("codex", lifetime=3600)

        self.assertEqual(self.fresh_routes_db(), {"codex"})
        self.assertEqual(autodecide.fresh_routes(self.router), frozenset({"codex"}))
        entry = self.router.report()["capacity"]["codex"]
        self.assertEqual(entry["status"], "available")
        self.assertNotIn("ceiling_override_ended", entry)

        self.router.require_execution_presence("codex")
        self.router.register("item-honored", "build", allowed_routes=["codex"])
        owned = self.router.assign("item-honored", "build", owner_id="owner",
                                   lease_seconds=60, expected_revision=0)
        self.assertEqual(owned["state"], "owned")
        self.assertEqual(owned["owner_route"], "codex")

    def test_suspension_until_passed_has_no_enforcement_and_no_fs_access(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=1800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.clear_override("codex")

        self.clock.now = NOW + 1800
        self.observe_available("codex", lifetime=600)
        with mock.patch.object(
            ceiling_override, "active_override",
            side_effect=AssertionError("must not access override filesystem"),
        ):
            self.assertEqual(self.fresh_routes_db(), {"codex"})
            entry = self.router.report()["capacity"]["codex"]
            self.assertEqual(entry["status"], "available")
            self.assertNotIn("ceiling_override_ended", entry)
            self.assertEqual(self.router.capacity_fingerprint(), "codex")
            self.assertEqual(
                gate.capacity_digest(
                    str(self.router.path), self.clock(),
                    override_dir=self.override_dir,
                    override_owner_uid=self.uid,
                    override_trust_root=self.root,
                ),
                "codex",
            )
            self.router.register("item-passed", "build", allowed_routes=["codex"])
            owned = self.router.assign("item-passed", "build", owner_id="owner",
                                       lease_seconds=60, expected_revision=0)
            self.assertEqual(owned["owner_route"], "codex")

    def test_fingerprint_changes_immediately_when_enforcement_starts(self):
        self.write_override("codex", set_at=NOW, expires_at=NOW + 3600)
        self.write_snapshot("codex", snapshot("codex", [codex_bucket(95, resets_in=10800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "warned")
        self.observe_available("claude", lifetime=7200)
        self.observe_available("codex", lifetime=7200)

        def digest():
            return gate.capacity_digest(
                str(self.router.path), self.clock(),
                override_dir=self.override_dir,
                override_owner_uid=self.uid,
                override_trust_root=self.root,
            )

        self.clock.now = NOW + 2999
        self.assertEqual(self.router.capacity_fingerprint(), "claude,codex")
        self.assertEqual(autodecide.capacity_fingerprint(self.router), "claude,codex")
        self.assertEqual(digest(), "claude,codex")

        # Cross expires_at - 600 with no feed pass: fingerprint changes immediately.
        self.clock.now = NOW + 3000
        self.assertEqual(self.router.capacity_fingerprint(), "claude")
        self.assertEqual(autodecide.capacity_fingerprint(self.router), "claude")
        self.assertEqual(digest(), "claude")

        # When the only remaining route is retracted, all three return CAPACITY_NONE.
        self.router.retract_capacity("claude", source=DECLARED_SOURCE)
        self.assertEqual(self.router.capacity_fingerprint(), CAPACITY_NONE)
        self.assertEqual(autodecide.capacity_fingerprint(self.router), CAPACITY_NONE)
        self.assertEqual(digest(), CAPACITY_NONE)

    def test_refresh_harness_presence_skips_probing_enforced_route(self):
        probe = mock.Mock(return_value=True)
        probed_router = StageRouter(
            self.root / "probed.sqlite3",
            clock=self.clock,
            harness_probe=probe,
            override_dir=self.override_dir,
            override_owner_uid=self.uid,
            override_trust_root=self.root,
        )
        probed_router.suspend_ceiling("codex", until=NOW + 3600, causes='[{"key":"k"}]')
        probed_router.register("item-probe", "build", allowed_routes=["codex"])

        blocked = probed_router.assign("item-probe", "build", owner_id="owner",
                                       lease_seconds=60, expected_revision=0)
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["blocked_reason"], "no_fresh_eligible_route")
        probe.assert_not_called()

        with self.assertRaisesRegex(RoutingError, "no_fresh_eligible_route"):
            probed_router.require_execution_presence("codex")
        probe.assert_not_called()


@unittest.skipIf(os.name != "posix", "POSIX-only ceiling override tests")
class CeilingOverrideToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _load_tool()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.tool.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_non_root_set_and_clear_exit_2_and_write_nothing(self):
        if os.geteuid() == 0:
            self.skipTest("requires non-root execution")
        target_dir = self.tmp / "overrides"
        with mock.patch.object(self.tool, "OVERRIDE_DIR", str(target_dir)):
            for argv in (("set", "codex", "--hours", "2"), ("clear", "codex")):
                with self.subTest(argv=argv):
                    code, _, err = self.run_main(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn("sudo", err.lower())
                    self.assertFalse(target_dir.exists())

    def test_hours_bounds(self):
        for bad in ("0.4", "25", "nan", "inf", "-1", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(argparse.ArgumentTypeError):
                    self.tool._hours(bad)
                code, _, err = self.run_main("set", "codex", "--hours", bad)
                self.assertEqual(code, 2)
                self.assertNotIn("sudo", err.lower())

        self.assertEqual(self.tool._hours("0.5"), 0.5)
        self.assertEqual(self.tool._hours("24"), 24.0)
        if os.geteuid() != 0:
            for good in ("0.5", "24"):
                with self.subTest(good=good):
                    code, _, err = self.run_main("set", "codex", "--hours", good)
                    self.assertEqual(code, 2)
                    self.assertIn("sudo", err.lower())

    def test_replace_file_writes_0644_under_umask_0077_and_cleans_up_on_error(self):
        dfd = os.open(self.tmp, os.O_RDONLY | os.O_DIRECTORY)
        old_umask = os.umask(0o077)
        try:
            self.tool._replace_file(dfd, "codex.json", b'{"route":"codex"}')
            target = self.tmp / "codex.json"
            self.assertEqual(target.read_bytes(), b'{"route":"codex"}')
            self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o644)
            self.assertEqual(os.listdir(self.tmp), ["codex.json"])

            with mock.patch.object(self.tool, "_write_all", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    self.tool._replace_file(dfd, "codex.json", b'{"route":"codex"}')
            self.assertEqual(os.listdir(self.tmp), ["codex.json"])

            with mock.patch.object(os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    self.tool._replace_file(dfd, "codex.json", b'{"route":"codex"}')
            self.assertEqual(os.listdir(self.tmp), ["codex.json"])
        finally:
            os.umask(old_umask)
            os.close(dfd)

    def test_audit_appends_json_lines(self):
        dfd = os.open(self.tmp, os.O_RDONLY | os.O_DIRECTORY)
        try:
            audit_path = self.tmp / self.tool.AUDIT_LOG
            if os.geteuid() != 0:
                with self.assertRaises(SystemExit) as cm:
                    self.tool._audit(dfd, {"action": "set", "route": "codex"})
                self.assertIn("root-owned", str(cm.exception))
                if audit_path.exists():
                    audit_path.unlink()

            real_fstat = os.fstat

            def _as_root_fstat(fd):
                st = real_fstat(fd)
                return types.SimpleNamespace(st_mode=st.st_mode, st_uid=0)

            first = {"action": "set", "at": 100.0, "route": "codex"}
            second = {"action": "clear", "at": 200.0, "route": "codex"}
            with mock.patch.object(os, "fstat", side_effect=_as_root_fstat):
                self.tool._audit(dfd, first)
                self.tool._audit(dfd, second)

            self.assertEqual(stat.S_IMODE(os.lstat(audit_path).st_mode), 0o644)
            lines = audit_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual([json.loads(line) for line in lines], [first, second])
        finally:
            os.close(dfd)

    def test_sudo_uid_rejects_non_digits(self):
        with mock.patch.dict(os.environ, {"SUDO_UID": "501"}, clear=False):
            self.assertEqual(self.tool._sudo_uid(), 501)
        with mock.patch.dict(os.environ, {"SUDO_UID": "0"}, clear=False):
            self.assertIsNone(self.tool._sudo_uid())  # root's own domain is never kicked
        for bad in ("", "-1", "abc", "501x", " 501", "501 ", "12.3"):
            with self.subTest(bad=bad):
                with mock.patch.dict(os.environ, {"SUDO_UID": bad}, clear=False):
                    self.assertIsNone(self.tool._sudo_uid())
        env_without = dict(os.environ)
        env_without.pop("SUDO_UID", None)
        with mock.patch.dict(os.environ, env_without, clear=True):
            self.assertIsNone(self.tool._sudo_uid())

    def test_open_dir_refuses_non_root_path(self):
        if os.geteuid() == 0:
            self.skipTest("requires non-root execution")
        target = self.tmp / "agent-bridge" / "ceiling-overrides"
        with self.assertRaises(SystemExit) as cm:
            self.tool._open_dir(str(target))
        self.assertIn("refusing:", str(cm.exception))
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
