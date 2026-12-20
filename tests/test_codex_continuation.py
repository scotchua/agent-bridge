import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

import test_codex_task as fixtures

module = fixtures.module


def setUpModule():
    fixtures.setUpModule()


def tearDownModule():
    fixtures.tearDownModule()


class CodexContinuationTests(unittest.TestCase):
    setUp = fixtures.CodexTaskTests.setUp
    tearDown = fixtures.CodexTaskTests.tearDown
    _write_fake = fixtures.CodexTaskTests._write_fake
    run_default = fixtures.CodexTaskTests.run_default

    def setUp(self):
        fixtures.CodexTaskTests.setUp(self)
        # Verification confinement is tested elsewhere; these tests exercise
        # real worktrees and the fake CLI, without requiring nested sandboxing.
        verify = SimpleNamespace(stdout=b'', stderr=b'', returncode=0,
                                 sandbox_backend='fixture', sandbox_profile_sha256=None,
                                 duration_seconds=0.0)
        self.verifier = mock.patch.object(module, '_sandboxed', return_value=verify)
        self.verifier.start()
        self.addCleanup(self.verifier.stop)

    def run_mode(self, mode, **kwargs):
        self._write_fake(mode=mode)
        return self.run_default(**kwargs)

    def test_incomplete_then_complete_and_receipt(self):
        with mock.patch.object(module, '_release_send', wraps=module._release_send) as release:
            result = self.run_mode('incomplete')
        self.assertEqual(result['rounds'], 2)
        self.assertEqual(result['round_status'], ['incomplete', 'complete'])
        self.assertEqual(result['stop_reason'], 'complete')
        self.assertEqual(result['response_metadata']['thread_id'], 'fake-thread-1')
        self.assertEqual([u['turns'][0]['resumed'] for u in result['token_usage_per_round']], [False, True])
        self.assertEqual(release.call_count, 2)
        self.assertIn(b'TASK BRIEF', release.call_args_list[0].args[0])
        self.assertEqual(release.call_args_list[1].args[0], module.CONTINUATION_PROMPT)
        self.assertIn('VERIFICATION.md', Path(result['patch']).read_text())
        self.assertEqual(json.loads((Path(result['job_dir']) / 'receipt.json').read_text())['round_status'], result['round_status'])

    def test_missing_status_continues(self):
        result = self.run_mode('missing')
        self.assertEqual(result['round_status'], ['missing', 'complete'])
        self.assertEqual(result['rounds'], 2)

    def test_blocked_stops(self):
        result = self.run_mode('blocked')
        self.assertEqual(result['round_status'], ['blocked: needs input'])
        self.assertEqual(result['stop_reason'], 'blocked')
        self.assertEqual(result['rounds'], 1)

    def test_two_flat_rounds_stop(self):
        result = self.run_mode('flat')
        self.assertEqual(result['rounds'], 3)
        self.assertEqual(result['stop_reason'], 'no_progress')

    def test_max_continuations(self):
        result = self.run_mode('cap', max_continuations=2)
        self.assertEqual(result['rounds'], 3)
        self.assertEqual(result['stop_reason'], 'max_continuations')

    def test_total_timeout_stops_before_next_round(self):
        self._write_fake(mode='timeout')
        real_release = module._release_send
        # Advance the clock after the first send, making the next deadline
        # check expire without slowing the test or invoking a second CLI.
        real_monotonic = module.time.monotonic
        times = [real_monotonic()]
        def clock():
            return times[0]
        def release(*args, **kwargs):
            real_release(*args, **kwargs)
            if args[0] == module.CONTINUATION_PROMPT:
                times[0] += 2
        with mock.patch.object(module.time, 'monotonic', side_effect=clock), \
             mock.patch.object(module, '_release_send', side_effect=release):
            result = self.run_default(timeout=1)
        self.assertEqual(result['rounds'], 1)
        self.assertEqual(result['stop_reason'], 'timeout')
