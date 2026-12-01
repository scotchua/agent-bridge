"""Pessimistic reservations, calendar boundaries and usage reconciliation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.authority.ceilings import Ceilings, SpendLedger

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


class CeilingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'state.db'
        self.ledger = SpendLedger(self.path)
        self.caps = Ceilings.load(ROOT / 'config/authority-policy.example')

    def reserve(self, key, job=None, amount=5_000_000, seconds=60, now=NOW, caps=None):
        return self.ledger.reserve(key, job or key, amount, seconds, caps or self.caps, now)

    def test_per_job_amount_and_aggregate_wall_clock(self):
        self.assertFalse(self.reserve('over', amount=5_000_001))
        self.assertFalse(self.reserve('long', seconds=2701))
        self.assertTrue(self.reserve('first', job='job', amount=3_000_000, seconds=2600))
        self.assertFalse(self.reserve('second', job='job', amount=3_000_000))
        self.assertFalse(self.reserve('third', job='job', amount=1, seconds=101))
        self.assertTrue(self.reserve('fourth', job='job', amount=2_000_000, seconds=100))

    def test_daily_limit_and_utc_calendar_reset(self):
        for i in range(3):
            self.assertTrue(self.reserve(str(i)))
        self.assertFalse(self.reserve('fourth', amount=1))
        self.assertTrue(self.reserve('next-day', now=datetime(2026, 1, 3, tzinfo=timezone.utc)))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT reason FROM waiting_jobs WHERE job_id='fourth'").fetchone()[0], 'spend_ceiling')

    def test_monthly_limit_and_month_reset(self):
        for i in range(36):
            self.assertTrue(self.reserve(str(i), now=datetime(2026, 1, i // 3 + 1, tzinfo=timezone.utc)))
        self.assertFalse(self.reserve('over', amount=1, now=datetime(2026, 1, 31, tzinfo=timezone.utc)))
        self.assertTrue(self.reserve('reset', now=datetime(2026, 2, 1, tzinfo=timezone.utc)))

    def test_concurrent_daily_monthly_and_job_reservations_do_not_oversubscribe(self):
        cases = [(self.caps, False), (replace(self.caps, monthly_usd='15'), False),
                 (replace(self.caps, job_usd='15'), True)]
        for index, (caps, same_job) in enumerate(cases):
            ledger = SpendLedger(self.path.parent / f'race-{index}.db')
            barrier = threading.Barrier(12)
            def reserve(i):
                barrier.wait(timeout=20)
                return ledger.reserve(str(i), 'shared' if same_job else str(i),
                                      5_000_000, 1, caps, NOW)
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(reserve, range(12)))
            self.assertEqual(sum(results), 3)
            with closing(sqlite3.connect(ledger.store.path)) as db:
                self.assertEqual(db.execute('SELECT SUM(reserved) FROM spend').fetchone()[0], 15_000_000)

    def test_usage_uses_reserved_rates_and_is_once_only(self):
        self.assertTrue(self.reserve('attempt'))
        usage = {'input_tokens': 100_000, 'output_tokens': 20_000}
        self.assertEqual(self.ledger.reconcile('attempt', usage, 12), 1_000_000)
        self.assertEqual(self.ledger.reconcile('attempt', usage, 12), 1_000_000)
        with self.assertRaises(ValueError):
            self.ledger.reconcile('attempt', {**usage, 'output_tokens': 0}, 12)
        self.assertTrue(self.reserve('same', job='attempt', amount=4_000_000))
        self.assertFalse(self.reserve('over', job='attempt', amount=1))
        for usage in ({'input_tokens': -1, 'output_tokens': 0}, {'input_tokens': True, 'output_tokens': 0}, {}):
            with self.assertRaises(ValueError):
                self.ledger.reconcile('attempt', usage, 1)

    def test_durable_attempt_reservations_cannot_change(self):
        self.assertTrue(self.reserve('attempt'))
        reopened = SpendLedger(self.path)
        self.assertTrue(reopened.reserve('attempt', 'attempt', 5_000_000, 60, self.caps, NOW))
        for job, amount, seconds in [('other', 5_000_000, 60), ('attempt', 1, 60), ('attempt', 5_000_000, 61)]:
            with self.assertRaises(ValueError):
                reopened.reserve('attempt', job, amount, seconds, self.caps, NOW)

    def test_invalid_policy_refuses(self):
        for changes in ({'daily_usd': 'NaN'}, {'job_usd': '-1'}, {'job_seconds': True},
                        {'monthly_usd': '0'}, {'job_usd': '0.0000001'}):
            with self.assertRaises((ValueError, ArithmeticError)):
                replace(self.caps, **changes)
