import json
from pathlib import Path
import subprocess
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
        fixtures.requires_confinement(self)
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

    def test_a_blank_last_message_keeps_the_work(self):
        result = self.run_mode('blank_once')
        self.assertEqual(result['round_status'], ['missing', 'complete'])
        self.assertIn('VERIFICATION.md', Path(result['patch']).read_text())
        result = self.run_mode('nomessage', max_continuations=1)
        self.assertEqual(result['stop_reason'], 'max_continuations')
        self.assertIn('VERIFICATION.md', Path(result['patch']).read_text())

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

    def test_continuation_timeout_keeps_completed_patch(self):
        self._write_fake(mode='incomplete')
        (self.repo / '.gitignore').write_text('*.tmp\n')
        subprocess.run(['git', 'add', '.gitignore'], cwd=self.repo, check=True)
        subprocess.run(['git', 'commit', '-qm', 'ignore fixture'], cwd=self.repo, check=True)
        real_run = module._run
        def run(argv, **kwargs):
            if argv[1:3] == ['exec', 'resume']:
                (kwargs['cwd'] / 'VERIFICATION.md').write_text('partial round')
                (kwargs['cwd'] / 'late.tmp').write_text('left over')
                raise module.TaskError('command timed out after 1s')
            return real_run(argv, **kwargs)
        with mock.patch.object(module, '_run', side_effect=run):
            result = self.run_default()
        self.assertEqual(result['stop_reason'], 'timeout')
        self.assertNotIn('partial round', Path(result['patch']).read_text())
        self.assertEqual(result['ignored_artifact_paths'], ['late.tmp'])

    def test_a_cut_off_round_never_costs_or_misnames_the_finished_one(self):
        for listed in (True, False):
            with self.subTest(listed=listed):
                self._write_fake(mode='incomplete')
                real_run, cut_off = module._run, []
                def run(argv, **kwargs):
                    if argv[1:3] == ['exec', 'resume']:
                        cut_off.append(1)
                        (kwargs['cwd'] / '.gitignore').write_text('build.out\n')
                        raise module.TaskError('command timed out after 1s')
                    if cut_off and not listed and '--ignored' in argv:
                        listed_late.append(1)
                        if len(listed_late) == 1:
                            raise module.TaskError('command output exceeded bounded capture')
                    result = real_run(argv, **kwargs)
                    if argv[1:2] == ['exec']:
                        (kwargs['cwd'] / 'build.out').write_text('part of the work')
                    return result
                listed_late = []
                with mock.patch.object(module, '_run', side_effect=run):
                    result = self.run_default()
                self.assertEqual(result['stop_reason'], 'timeout')
                self.assertIn('part of the work', Path(result['patch']).read_text())
                self.assertEqual(result.get('ignored_artifact_paths'),
                                 None if listed else ['(the ignored files could not be listed)'])

    def test_a_leftover_ignored_in_a_later_round_does_not_cost_the_work(self):
        self._write_fake(mode='incomplete')
        real_run = module._run
        def run(argv, **kwargs):
            result = real_run(argv, **kwargs)
            if argv[1:3] == ['exec', 'resume']:
                (kwargs['cwd'] / '.gitignore').write_text('*.tmp\n*.out\n')
            elif argv[1:2] == ['exec']:
                (kwargs['cwd'] / 'build.out').write_text('left over')
            return result
        with mock.patch.object(module, '_run', side_effect=run):
            result = self.run_default()
        self.assertEqual((result['stop_reason'], result['rounds']), ('complete', 2))
        self.assertEqual(result['ignored_artifact_paths'], ['build.out'])
        patch = Path(result['patch']).read_text()
        self.assertIn('VERIFICATION.md', patch)
        self.assertNotIn('build.out', patch)

    def test_nonfatal_error_event(self):
        self._write_fake(mode='blocked')
        real_run = module._run
        def run(argv, **kwargs):
            result = real_run(argv, **kwargs)
            if argv[1:2] == ['exec']:
                result.stdout += b'{"type":"error","message":"notice"}\n'
            return result
        with mock.patch.object(module, '_run', side_effect=run):
            self.assertEqual(self.run_default()['stop_reason'], 'blocked')

    def test_default_model_rejection_argument(self):
        self._write_fake(mode='fail')
        with mock.patch.object(module.model_rejection, 'codex', return_value=None) as rejection:
            with self.assertRaises(module.TaskError):
                self.run_default()
        self.assertIsNone(rejection.call_args.args[3])

    def test_continuation_security_checks(self):
        for scenario in ('marker', 'thread', 'failed'):
            with self.subTest(scenario=scenario):
                self._write_fake(mode='incomplete')
                real_run = module._run
                def run(argv, **kwargs):
                    result = real_run(argv, **kwargs)
                    if argv[1:3] == ['exec', 'resume']:
                        if scenario == 'marker':
                            (kwargs['cwd'] / '.git').write_text('tampered')
                        elif scenario == 'thread':
                            result.stdout = result.stdout.replace(b'fake-thread-1', b'other-thread')
                        else:
                            result.stdout += b'{"type":"turn.failed"}\n'
                    return result
                with mock.patch.object(module, '_run', side_effect=run):
                    with self.assertRaises(module.TaskError):
                        self.run_default()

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
