"""The capacity feeder writes trusted refusals only, and fails closed."""

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_bridge.capacity_router import (
    DECLARED_SOURCE, MAX_FRESHNESS_SECONDS, PRESENCE_SOURCE, REPLAYED_SOURCES,
    CapacityObservation, StageRouter)
from agent_bridge.orchestration import autodecide, capacity_feed

NOW = 1_800_000_000.0


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def codex_bucket(used=95, *, scope="primary", resets_in=3600, age=60, **extra):
    bucket = {"limit": "codex", "scope": scope, "status": "available", "used_percent": used,
              "window_minutes": 300, "resets_at": NOW + resets_in, "freshness_at": NOW - age}
    bucket.update(extra)
    return bucket


def claude_bucket(used=95, *, window="five_hour", resets_in=3600, age=60, **extra):
    bucket = {"window": window, "status": "available", "used_percent": used,
              "resets_at": NOW + resets_in, "freshness_at": NOW - age}
    bucket.update(extra)
    return bucket


def snapshot(source, buckets, **extra):
    data = {"schema": 1, "source": source, "status": "available", "received_at": NOW - 60,
            "freshness_at": NOW - 60, "source_measurement_at": None,
            "account_binding": "unverified", "buckets": buckets, "seen": {}}
    data.update(extra)
    return data


class CapacityFeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name) / "snapshots"
        self.dir.mkdir()
        self.clock = Clock()
        self.router = StageRouter(Path(self.temp.name) / "router.sqlite3", clock=self.clock)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, source, data):
        text = data if isinstance(data, str) else json.dumps(data)
        (self.dir / f"{source}.json").write_text(text, encoding="utf-8")

    def run_feed(self, ceiling=90, **kwargs):
        return {r["route"]: r for r in capacity_feed.feed(self.router, self.dir, ceiling, **kwargs)}

    def status(self, route):
        return self.router.report()["capacity"].get(route, {}).get("status")

    def row(self, route):
        return next((r for r in self.router.capacity_rows() if r["route"] == route), None)

    def test_over_ceiling_writes_a_trusted_refusal(self):
        self.write("codex", snapshot("codex", [codex_bucket(95)]))
        result = self.run_feed()
        self.assertEqual(result["codex"]["action"], "refused")
        self.assertEqual(self.status("codex"), "unavailable")
        row = self.row("codex")
        self.assertEqual((row["source"], row["trusted"], row["available"]),
                         (capacity_feed.FEED_SOURCE, 1, 0))
        self.assertEqual(row["fresh_until"], NOW + 3600)

    def test_exactly_at_ceiling_refuses(self):
        self.write("claude", snapshot("claude", [claude_bucket(90)]))
        self.assertEqual(self.run_feed()["claude"]["action"], "refused")

    def test_under_ceiling_writes_nothing(self):
        self.write("codex", snapshot("codex", [codex_bucket(40), codex_bucket(89.9, scope="secondary")]))
        result = self.run_feed()
        self.assertEqual((result["codex"]["action"], result["codex"]["reason"]),
                         ("none", "under_ceiling"))
        self.assertEqual(self.router.capacity_rows(), [])

    def test_never_writes_available(self):
        self.write("codex", snapshot("codex", [codex_bucket(1)]))
        self.write("claude", snapshot("claude", [claude_bucket(1)]))
        self.run_feed()
        self.assertEqual(self.router.capacity_rows(), [])

    def test_missing_files_write_nothing(self):
        result = self.run_feed()
        self.assertEqual({r["reason"] for r in result.values()}, {"snapshot_unknown"})
        self.assertEqual(self.router.capacity_rows(), [])

    def test_rejected_snapshots_write_nothing(self):
        bad = {
            "garbage": "{not json",
            "list": "[]",
            "schema": snapshot("codex", [codex_bucket()], schema=2),
            "schema_true": snapshot("codex", [codex_bucket()], schema=True),
            "schema_float": snapshot("codex", [codex_bucket()], schema=1.0),
            "source": snapshot("claude", [codex_bucket()]),
            "status": snapshot("codex", [codex_bucket()], status="unknown"),
            "verified": snapshot("codex", [codex_bucket()], account_binding="verified"),
            "future": snapshot("codex", [codex_bucket()], received_at=NOW + 301),
            "received_bool": snapshot("codex", [codex_bucket()], received_at=True),
            "buckets_dict": snapshot("codex", {"a": codex_bucket()}),
            "bucket_not_dict": snapshot("codex", [codex_bucket(), "x"]),
            "bad_scope": snapshot("codex", [codex_bucket(scope="tertiary")]),
            "bad_limit": snapshot("codex", [codex_bucket(limit="acct-12345")]),
        }
        for name, data in bad.items():
            with self.subTest(name=name):
                self.write("codex", data)
                self.assertEqual(self.run_feed()["codex"]["action"], "none")
                self.assertEqual(self.router.capacity_rows(), [])

    def test_claude_window_must_be_known(self):
        self.write("claude", snapshot("claude", [claude_bucket(window="monthly")]))
        self.assertEqual(self.run_feed()["claude"]["reason"], "snapshot_malformed")

    def test_a_stale_snapshot_writes_nothing(self):
        # Its one bucket is otherwise fresh, usable and over the ceiling.
        self.write("codex", snapshot("codex", [codex_bucket(99)], received_at=NOW - 71 * 60))
        result = self.run_feed()["codex"]
        self.assertEqual((result["action"], result["reason"]), ("none", "snapshot_stale"))
        self.assertEqual(self.router.capacity_rows(), [])

    def test_hour_old_codex_snapshot_refuses_with_bounded_freshness(self):
        for age in (60 * 60, 70 * 60):
            for resets_in in (600, MAX_FRESHNESS_SECONDS + 3600):
                with self.subTest(age=age, resets_in=resets_in):
                    self.write("codex", snapshot(
                        "codex", [codex_bucket(99, age=age, resets_in=resets_in)],
                        received_at=NOW - age))
                    result = self.run_feed()["codex"]
                    self.assertEqual((result["action"], result["reason"]),
                                     ("refused", "over_ceiling"))
                    row = self.row("codex")
                    self.assertEqual((row["trusted"], row["available"]), (1, 0))
                    self.assertEqual(row["fresh_until"],
                                     NOW + min(resets_in, MAX_FRESHNESS_SECONDS))
                    self.router.retract_capacity("codex", source=capacity_feed.FEED_SOURCE)

    def test_twenty_minute_old_claude_snapshot_is_stale(self):
        self.write("claude", snapshot("claude", [claude_bucket(99)],
                                      received_at=NOW - 20 * 60))
        result = self.run_feed()["claude"]
        self.assertEqual((result["action"], result["reason"]), ("none", "snapshot_stale"))
        self.assertEqual(self.router.capacity_rows(), [])

    def test_claude_bucket_keeps_fifteen_minute_limit(self):
        self.write("claude", snapshot("claude", [claude_bucket(99, age=901)]))
        result = self.run_feed()["claude"]
        self.assertEqual((result["action"], result["reason"]), ("none", "no_usable_window"))
        self.assertEqual(self.router.capacity_rows(), [])

    def test_unusable_buckets_are_skipped(self):
        bad = {
            "stale": codex_bucket(age=70 * 60 + 1),
            "future_fresh": codex_bucket(age=-301),
            "reset_passed": codex_bucket(resets_in=0),
            "no_window": codex_bucket(window_minutes=None),
            "no_used": codex_bucket(used=None),
            "partial": codex_bucket(status="unknown (partial)"),
            "absent": codex_bucket(status="unknown (absent)"),
        }
        for name, bucket in bad.items():
            with self.subTest(name=name):
                self.write("codex", snapshot("codex", [bucket]))
                result = self.run_feed()["codex"]
                self.assertEqual((result["action"], result["reason"]), ("none", "no_usable_window"))
                self.assertEqual(self.router.capacity_rows(), [])

    def test_a_malformed_value_rejects_the_whole_snapshot(self):
        bad = {
            "bool_used": codex_bucket(used=True),
            "nan_used": codex_bucket(used=float("nan")),
            "over_100": codex_bucket(used=101),
            "string_used": codex_bucket(used="95"),
            "string_window": codex_bucket(window_minutes="300"),
            "zero_window": codex_bucket(window_minutes=0),
            "string_fresh": codex_bucket(freshness_at="recent"),
            "inf_reset": codex_bucket(resets_at=float("inf")),
            "unknown_status": codex_bucket(status="exhausted"),
            "list_status": codex_bucket(status=[]),
            "dict_status": codex_bucket(status={}),
        }
        for name, bucket in bad.items():
            with self.subTest(name=name):
                # A good over-ceiling bucket beside it must not be trusted.
                # NaN and infinity are not JSON; write them the way Python would.
                self.write("codex", json.dumps(snapshot(
                    "codex", [bucket, codex_bucket(99, scope="secondary")])))
                result = self.run_feed()["codex"]
                self.assertEqual((result["action"], result["reason"]),
                                 ("none", "snapshot_malformed"))
                self.assertEqual(self.router.capacity_rows(), [])

    def test_one_bad_bucket_does_not_hide_a_good_one(self):
        self.write("codex", snapshot("codex", [codex_bucket(99, age=70 * 60 + 1),
                                               codex_bucket(95, scope="secondary")]))
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")

    def test_freshness_is_capped_at_the_ledger_limit(self):
        self.write("claude", snapshot("claude", [claude_bucket(95, window="seven_day",
                                                               resets_in=5 * 86400)]))
        self.run_feed()
        self.assertEqual(self.row("claude")["fresh_until"], NOW + MAX_FRESHNESS_SECONDS)

    def test_refusal_lasts_until_the_last_over_window_resets(self):
        self.write("claude", snapshot("claude", [claude_bucket(95, resets_in=600),
                                                 claude_bucket(91, window="seven_day", resets_in=7200),
                                                 claude_bucket(10, window="seven_day", resets_in=9000)]))
        self.run_feed()
        self.assertEqual(self.row("claude")["fresh_until"], NOW + 7200)

    def test_dry_run_writes_nothing(self):
        self.write("codex", snapshot("codex", [codex_bucket(99)]))
        self.assertEqual(self.run_feed(dry_run=True)["codex"]["action"], "would_refuse")
        self.assertEqual(self.router.capacity_rows(), [])

    def test_overwrites_presence_and_declaration(self):
        for source in sorted(REPLAYED_SOURCES):
            with self.subTest(source=source):
                self.router.observe_capacity(CapacityObservation(
                    "codex", NOW, NOW + 60, True, source), trusted=True)
                self.write("codex", snapshot("codex", [codex_bucket(95)]))
                self.run_feed()
                self.assertEqual(self.status("codex"), "unavailable")

    def test_never_shortens_another_writers_refusal(self):
        self.router.observe_capacity(CapacityObservation(
            "codex", NOW, NOW + 3 * 3600, False, "quota:exhausted"), trusted=True)
        self.write("codex", snapshot("codex", [codex_bucket(95, resets_in=600)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "kept_existing_refusal")
        self.assertEqual(self.row("codex")["source"], "quota:exhausted")
        self.assertEqual(self.row("codex")["fresh_until"], NOW + 3 * 3600)

    def test_extends_its_own_refusal(self):
        self.write("codex", snapshot("codex", [codex_bucket(95, resets_in=600)]))
        self.run_feed()
        self.write("codex", snapshot("codex", [codex_bucket(95, resets_in=1800)]))
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")
        self.assertEqual(self.row("codex")["fresh_until"], NOW + 1800)

    def test_never_shortens_its_own_refusal(self):
        # A long window over the ceiling, then a snapshot without it: the
        # long window has not reset, so the longer refusal stands.
        self.write("claude", snapshot("claude", [claude_bucket(95, window="seven_day",
                                                               resets_in=7200)]))
        self.run_feed()
        self.write("claude", snapshot("claude", [claude_bucket(95, resets_in=600)]))
        self.assertEqual(self.run_feed()["claude"]["action"], "kept_existing_refusal")
        self.assertEqual(self.row("claude")["fresh_until"], NOW + 7200)

    def write_codex_at(self, used, resets_at, *, buckets=None, received_at=None):
        received_at = self.clock.now - 1 if received_at is None else received_at
        if buckets is None:
            buckets = [codex_bucket(used, resets_in=resets_at - NOW,
                                    freshness_at=self.clock.now - 1)]
        self.write("codex", snapshot("codex", buckets, received_at=received_at))

    def test_reset_evidence_cannot_cross_another_writers_hold(self):
        self.router.observe_capacity(CapacityObservation(
            "codex", NOW, NOW + 3600, False, "quota:exhausted"), trusted=True)
        self.write_codex_at(95, NOW + 3 * 3600)
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")
        self.assertEqual(self.router.refusal_causes("codex")["hold_until"], NOW + 3600)
        before = self.row("codex").copy()
        self.clock.now += 600
        self.write_codex_at(8, NOW + 4 * 3600)
        result = self.run_feed()["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("kept_existing_refusal", "covers_earlier_refusal"))
        self.assertEqual(self.row("codex"), before)
        self.router.observe_capacity(CapacityObservation(
            "codex", self.clock.now, self.clock.now + 60, True, PRESENCE_SOURCE), trusted=True)
        self.assertEqual(self.row("codex")["source"], capacity_feed.FEED_SOURCE)
        self.clock.now = NOW + 3601
        self.write_codex_at(8, NOW + 4 * 3600)
        self.assertEqual(self.run_feed()["codex"]["action"], "ended_own_refusal")
        self.router.observe_capacity(CapacityObservation(
            "codex", self.clock.now, self.clock.now + 60, True, PRESENCE_SOURCE), trusted=True)
        self.assertEqual(self.row("codex")["source"], PRESENCE_SOURCE)

    def test_legacy_feeder_refusal_hold_survives_extension(self):
        self.router.observe_capacity(CapacityObservation(
            "codex", NOW, NOW + 3600, False, capacity_feed.FEED_SOURCE), trusted=True)
        self.write_codex_at(95, NOW + 3 * 3600)
        self.run_feed()
        record = self.router.refusal_causes("codex")
        self.assertEqual(record["hold_until"], NOW + 3600)
        self.clock.now += 600
        self.write_codex_at(8, NOW + 4 * 3600)
        self.assertEqual(self.run_feed()["codex"]["reason"], "covers_earlier_refusal")

    def test_reset_evidence_requires_a_lower_used_percent(self):
        self.write_codex_at(95, NOW + 3600)
        self.run_feed(ceiling=90)
        before = self.row("codex").copy()
        self.clock.now += 10
        self.write_codex_at(96, NOW + 4200)
        result = self.run_feed(ceiling=99)["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("kept_existing_refusal", "no_reset_evidence"))
        self.assertEqual(self.row("codex"), before)

    def test_reset_evidence_lifts_with_lower_used_percent(self):
        self.write_codex_at(95, NOW + 3600)
        self.run_feed(ceiling=90)
        self.clock.now += 10
        self.write_codex_at(50, NOW + 4200)
        result = self.run_feed(ceiling=99)["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("ended_own_refusal", "reset_observed"))

    def test_reset_evidence_must_be_newer_than_refusal(self):
        self.write_codex_at(95, NOW + 3600)
        self.run_feed()
        self.clock.now += 10
        self.write_codex_at(8, NOW + 4200, received_at=NOW)
        result = self.run_feed()["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("kept_existing_refusal", "evidence_not_newer"))

    def test_invalid_reset_snapshots_do_not_lift(self):
        self.write_codex_at(95, NOW + 3600)
        self.run_feed()
        before = self.row("codex").copy()
        self.clock.now += 10
        cases = {
            "stale": snapshot("codex", [codex_bucket(8, resets_in=4200)],
                              received_at=self.clock.now - 71 * 60),
            "future": snapshot("codex", [codex_bucket(8, resets_in=4200)],
                               received_at=self.clock.now + capacity_feed.CLOCK_SKEW_SECONDS + 1),
            "malformed": snapshot("codex", [codex_bucket(8, resets_in=4200, used_percent="8")],
                                  received_at=self.clock.now - 1),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.write("codex", data)
                self.assertEqual(self.run_feed()["codex"]["action"], "none")
                self.assertEqual(self.row("codex"), before)

    def test_causes_merge_on_kept_refusal_and_extension(self):
        self.write_codex_at(95, NOW + 7200)
        self.run_feed()
        self.clock.now += 10
        self.write_codex_at(95, NOW + 3600, buckets=[
            codex_bucket(95, scope="primary", resets_in=7200, freshness_at=self.clock.now - 1),
            codex_bucket(95, scope="secondary", resets_in=3600, freshness_at=self.clock.now - 1)])
        self.assertEqual(self.run_feed()["codex"]["action"], "kept_existing_refusal")
        causes = json.loads(self.router.refusal_causes("codex")["causes"])
        self.assertEqual({cause["key"] for cause in causes},
                         {"codex|primary|codex|300", "codex|secondary|codex|300"})
        self.write_codex_at(8, NOW + 8000, buckets=[codex_bucket(
            8, scope="primary", resets_in=8000, freshness_at=self.clock.now - 1)])
        self.assertEqual(self.run_feed()["codex"]["reason"], "no_reset_evidence")

        self.router.retract_capacity("codex", source=capacity_feed.FEED_SOURCE)
        self.clock.now += 10
        self.write_codex_at(95, NOW + 3600)
        self.run_feed()
        self.clock.now += 10
        self.write_codex_at(95, NOW + 7200, buckets=[codex_bucket(
            95, scope="secondary", resets_in=7200, freshness_at=self.clock.now - 1)])
        self.assertEqual(self.run_feed()["codex"]["action"], "refused")
        causes = json.loads(self.router.refusal_causes("codex")["causes"])
        self.assertEqual({cause["key"] for cause in causes},
                         {"codex|primary|codex|300", "codex|secondary|codex|300"})
        self.clock.now += 10
        self.write_codex_at(8, NOW + 8000, buckets=[codex_bucket(
            8, scope="secondary", resets_in=8000, freshness_at=self.clock.now - 1)])
        self.assertEqual(self.run_feed()["codex"]["reason"], "no_reset_evidence")

    def test_merged_causes_block_until_every_window_resets(self):
        first = codex_bucket(95, scope="primary", resets_in=3600)
        second = codex_bucket(95, scope="secondary", resets_in=7200)
        self.write("codex", snapshot("codex", [first, second]))
        self.run_feed()
        self.clock.now += 10
        self.write_codex_at(8, NOW + 4200, buckets=[codex_bucket(
            8, scope="primary", resets_in=4200, freshness_at=self.clock.now - 1)])
        self.assertEqual(self.run_feed()["codex"]["reason"], "no_reset_evidence")
        self.clock.now = NOW + 3601
        self.write_codex_at(8, NOW + 8000, buckets=[
            codex_bucket(8, scope="primary", resets_in=8000, freshness_at=self.clock.now - 1),
            codex_bucket(8, scope="secondary", resets_in=8000, freshness_at=self.clock.now - 1)])
        self.assertEqual(self.run_feed()["codex"]["action"], "ended_own_refusal")

    def test_claude_absent_weekly_cause_blocks_five_hour_reset(self):
        self.write("claude", snapshot("claude", [
            claude_bucket(95, window="five_hour", resets_in=3600),
            claude_bucket(95, window="seven_day", resets_in=7200)]))
        self.run_feed()
        self.clock.now += 10
        self.write("claude", snapshot("claude", [claude_bucket(
            8, window="five_hour", resets_in=4200, freshness_at=self.clock.now - 1)],
            received_at=self.clock.now - 1))
        self.assertEqual(self.run_feed()["claude"]["reason"], "no_reset_evidence")
        self.clock.now = NOW + 3601
        self.write("claude", snapshot("claude", [
            claude_bucket(8, window="five_hour", resets_in=8000, freshness_at=self.clock.now - 1),
            claude_bucket(8, window="seven_day", resets_in=8000, freshness_at=self.clock.now - 1)],
            received_at=self.clock.now - 1))
        self.assertEqual(self.run_feed()["claude"]["action"], "ended_own_refusal")

    def test_reset_evidence_ends_only_its_own_refusal(self):
        old_reset = NOW + 3600
        self.write_codex_at(95, old_reset)
        self.run_feed()
        self.clock.now += 10
        self.write_codex_at(8, old_reset + capacity_feed.RESET_ADVANCE_SECONDS)
        result = self.run_feed()["codex"]
        row = self.row("codex")
        self.assertEqual((result["action"], result["reason"]),
                         ("ended_own_refusal", "reset_observed"))
        self.assertEqual((row["available"], row["source"]),
                         (0, capacity_feed.FEED_SOURCE))
        self.assertLess(row["fresh_until"], self.clock.now)
        self.assertEqual(self.status("codex"), "stale")
        policy = types.SimpleNamespace(declared_routes=frozenset({"codex"}))
        autodecide._observe_declared_routes(self.router, policy, client="claude")
        self.assertEqual((self.status("codex"), self.row("codex")["source"]),
                         ("available", DECLARED_SOURCE))

    def test_capped_weekly_refusal_lifts_on_new_weekly_window(self):
        old_reset = NOW + 7 * 86400
        self.write_codex_at(95, old_reset)
        self.run_feed()
        self.assertEqual(self.row("codex")["fresh_until"], NOW + MAX_FRESHNESS_SECONDS)
        self.clock.now += 601
        self.write_codex_at(8, self.clock.now + 7 * 86400)
        self.assertEqual(self.run_feed()["codex"]["action"], "ended_own_refusal")

    def test_lower_number_without_advanced_reset_does_not_lift(self):
        old_reset = NOW + 3600
        self.write_codex_at(95, old_reset)
        self.run_feed()
        self.clock.now += 10
        self.write_codex_at(8, old_reset + capacity_feed.RESET_ADVANCE_SECONDS - 1)
        result = self.run_feed()["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("kept_existing_refusal", "no_reset_evidence"))

    def test_never_lifts_another_writer_or_legacy_feeder_row(self):
        old_reset = NOW + 3600
        self.router.observe_capacity(CapacityObservation(
            "codex", NOW, NOW + 600, False, "quota:exhausted"), trusted=True)
        self.clock.now += 10
        self.write_codex_at(8, old_reset + 600)
        self.assertEqual(self.run_feed()["codex"]["action"], "none")
        self.assertEqual(self.row("codex")["source"], "quota:exhausted")
        self.router.observe_capacity(CapacityObservation(
            "codex", self.clock.now, self.clock.now + 600, False,
            capacity_feed.FEED_SOURCE), trusted=True)
        self.clock.now += 10
        self.write_codex_at(8, old_reset + 1200)
        result = self.run_feed()["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("kept_existing_refusal", "no_cause_record"))

    def test_absent_or_duplicate_cause_bucket_is_not_reset_evidence(self):
        old_reset = NOW + 3600
        self.write_codex_at(95, old_reset)
        self.run_feed()
        self.clock.now += 10
        absent = codex_bucket(0, status="unknown (absent)")
        self.write_codex_at(0, old_reset + 600, buckets=[absent])
        self.assertEqual(self.run_feed()["codex"]["action"], "none")
        self.assertEqual(self.status("codex"), "unavailable")
        first = codex_bucket(8, resets_in=old_reset + 600 - NOW,
                             freshness_at=self.clock.now - 1)
        duplicate = codex_bucket(7, resets_in=old_reset + 600 - NOW,
                                 freshness_at=self.clock.now - 1)
        self.write_codex_at(0, old_reset + 600, buckets=[first, duplicate])
        self.assertEqual(self.run_feed()["codex"]["reason"], "no_reset_evidence")

    def test_reset_lift_dry_run_writes_nothing(self):
        old_reset = NOW + 3600
        self.write_codex_at(95, old_reset)
        self.run_feed()
        before = self.row("codex").copy()
        self.clock.now += 10
        self.write_codex_at(8, old_reset + 600)
        result = self.run_feed(dry_run=True)["codex"]
        self.assertEqual((result["action"], result["reason"]),
                         ("would_end_refusal", "reset_observed"))
        self.assertEqual(self.row("codex"), before)

    def test_ceiling_must_be_set_and_sane(self):
        for value in (0, -1, 101, float("nan"), True, None, "90"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                capacity_feed.feed(self.router, self.dir, value)


class ReplayCannotClearRefusalTests(unittest.TestCase):
    """The ledger keeps one row per route, so this guard is what keeps a
    feeder refusal from being erased by the next hook call."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.router = StageRouter(Path(self.temp.name) / "router.sqlite3", clock=self.clock)
        self.router.observe_capacity(CapacityObservation(
            "codex", NOW, NOW + 600, False, capacity_feed.FEED_SOURCE), trusted=True)

    def tearDown(self):
        self.temp.cleanup()

    def status(self):
        return self.router.report()["capacity"]["codex"]

    def test_declared_replay_keeps_the_refusal(self):
        policy = types.SimpleNamespace(declared_routes=frozenset({"codex"}))
        autodecide._observe_declared_routes(self.router, policy, client="claude")
        self.assertEqual((self.status()["status"], self.status()["source"]),
                         ("unavailable", capacity_feed.FEED_SOURCE))

    def test_presence_keeps_the_refusal(self):
        self.router.observe_capacity(CapacityObservation(
            "codex", NOW, NOW + 60, True, PRESENCE_SOURCE), trusted=True)
        self.assertEqual(self.status()["status"], "unavailable")

    def test_withdrawn_declaration_does_not_retract_the_refusal(self):
        policy = types.SimpleNamespace(declared_routes=frozenset())
        autodecide._observe_declared_routes(self.router, policy, client="claude")
        self.assertEqual(self.status()["source"], capacity_feed.FEED_SOURCE)

    def test_declaration_resumes_after_the_refusal_expires(self):
        self.clock.now = NOW + 601
        policy = types.SimpleNamespace(declared_routes=frozenset({"codex"}))
        autodecide._observe_declared_routes(self.router, policy, client="claude")
        self.assertEqual((self.status()["status"], self.status()["source"]),
                         ("available", DECLARED_SOURCE))

    def test_feed_source_is_not_a_replayed_source(self):
        self.assertNotIn(capacity_feed.FEED_SOURCE, REPLAYED_SOURCES)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "router.sqlite3"
        self.dir = Path(self.temp.name) / "snapshots"
        self.dir.mkdir()
        config = types.SimpleNamespace(capacity_db=self.db)
        patcher = mock.patch.object(capacity_feed, "load", return_value=config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = capacity_feed.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_ceiling_is_required(self):
        code, _, err = self.main("--config", "c.json", "--snapshot-dir", str(self.dir))
        self.assertEqual(code, 2)
        self.assertIn("--ceiling-percent", err)

    def test_bad_ceiling_is_refused(self):
        for value in ("0", "101", "nan", "inf", "ninety"):
            with self.subTest(value=value):
                code, _, _ = self.main("--config", "c.json", "--snapshot-dir", str(self.dir),
                                       "--ceiling-percent", value)
                self.assertEqual(code, 2)

    def test_prints_a_json_summary(self):
        code, out, _ = self.main("--config", "c.json", "--snapshot-dir", str(self.dir),
                                 "--ceiling-percent", "90", "--dry-run")
        self.assertEqual(code, 0)
        summary = json.loads(out)
        self.assertEqual((summary["dry_run"], summary["ceiling_percent"]), (True, 90.0))
        self.assertEqual({r["route"] for r in summary["routes"]}, {"codex", "claude", "gemini"})

    def test_unreadable_config_fails_closed(self):
        with mock.patch.object(capacity_feed, "load", side_effect=OSError("nope")):
            code, out, err = self.main("--config", "c.json", "--snapshot-dir", str(self.dir),
                                       "--ceiling-percent", "90")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("config unreadable", err)


if __name__ == "__main__":
    unittest.main()
