"""Offline checks for the CLI contract definitions."""
from __future__ import annotations
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge import contract_matrix as matrix, drift, qualification
from agent_bridge.backends.base import PeerOutcome
from agent_bridge.errors import ErrorCategory
from agent_bridge.backends import claude_backend, codex_backend
from agent_bridge.execution import claude_task, codex_task


class Config:
    def peer(self, name):
        return {'executable': '/fixture/' + name, 'model': 'fixture', 'sandbox_mode': 'read-only'}

    def peer_reasoning_effort(self, name):
        return 'low'


class MatrixTests(unittest.TestCase):
    def argv(self, lane):
        cfg = Config()
        if lane == 'claude_consultation':
            return claude_backend.build_argv(cfg, {}, 'fixture', False)
        if lane == 'codex_consultation':
            return codex_backend.build_argv(cfg, schema_file='/fixture/schema', last_message_file='/fixture/message', thread_id=None, workspace='/fixture/workspace')
        if lane == 'claude_execution':
            return claude_task._command(Path('/fixture/claude'), 'fixture', 'low')
        return codex_task._command(Path('/fixture/codex'), 'fixture', 'low', Path('/fixture/workspace'), Path('/fixture/message'))

    def output(self, lane, name='valid'):
        return {'stdout': (matrix.FIXTURES / lane / (name + '.json')).read_bytes(), 'last_message': b'{"answer":"ok"}'}

    def test_output_fixtures(self):
        for lane in matrix.MATRIX:
            with self.subTest(lane=lane):
                good = matrix.evaluate(lane, self.argv(lane), self.output(lane))
                bad = matrix.evaluate(lane, self.argv(lane), self.output(lane, 'invalid'))
                self.assertNotIn('structured_response', good['failures'])
                self.assertIn('structured_response', bad['failures'])

    def test_invalid_codex_last_message(self):
        lane = 'codex_consultation'
        output = self.output(lane)
        output['last_message'] = b'not json'
        self.assertIn('structured_response', matrix.evaluate(lane, self.argv(lane), output)['failures'])

    def test_isolation_failure_is_named(self):
        lane = 'claude_consultation'
        argv = self.argv(lane)
        argv[argv.index('--tools') + 1] = 'Bash'
        self.assertIn('tool_list', matrix.evaluate(lane, argv, self.output(lane))['failures'])

    def test_matrix_and_fixture_identity_changes_key(self):
        inv = {'executables': {'claude': {'path': '/fixture/claude', 'version': '1', 'sha256': 'a'}}}
        original = qualification.key('claude', inv)
        with mock.patch.dict(matrix.MATRIX, {'claude_consultation': matrix.MATRIX['claude_consultation'] + [matrix._a('new', 'test', 'unprovable', reason='test')]}):
            self.assertNotEqual(original, qualification.key('claude', inv))
        original_read = Path.read_bytes
        def changed(path):
            data = original_read(path)
            return data + b' ' if path.name == 'valid.json' and path.parent.name == 'claude_consultation' else data
        with mock.patch.object(Path, 'read_bytes', changed):
            self.assertNotEqual(original, qualification.key('claude', inv))

    def test_unavailable_fixtures_fail_closed(self):
        inv = {'executables': {'claude': {'path': '/fixture/claude', 'version': '1', 'sha256': 'a'}}}
        lane = 'claude_consultation'
        output = self.output(lane)
        normal = qualification.key('claude', inv)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(matrix, 'FIXTURES', Path(tmp) / 'missing'):
                identity = qualification.identity('claude', inv)
                key = qualification.key('claude', inv)
                self.assertNotEqual(normal, key)
                self.assertEqual(key, qualification.key('claude', inv))
                self.assertEqual(identity['contract'][lane], matrix.contract_identity(lane))
                result = matrix.evaluate(lane, self.argv(lane), output)
                self.assertFalse(result['ok'])
                self.assertIn('fixtures_unavailable', result['failures'])
        original_read = Path.read_bytes
        def unreadable(path):
            if path.name == 'valid.json' and path.parent.name == lane:
                raise PermissionError('unreadable')
            return original_read(path)
        with mock.patch.object(Path, 'read_bytes', unreadable):
            self.assertIn('fixtures_unavailable', matrix.evaluate(lane, self.argv(lane), output)['failures'])
            self.assertNotEqual(normal, qualification.key('claude', inv))

    def test_failed_matrix_is_recorded_under_reserved_key(self):
        inv = {'executables': {'claude': {'path': '/fixture/claude', 'version': '1', 'sha256': 'a'}}}
        with tempfile.TemporaryDirectory() as home:
            reservation = qualification.reserve(home, ['claude'], inv, now=1000)
            outcome = matrix.evaluate('claude_consultation', self.argv('claude_consultation'), self.output('claude_consultation'))
            qualification.finish(home, {'claude'}, now=1001, matrix_outcomes={'claude': {'claude_consultation': outcome}})
            state = qualification._read_state(home, reservation['keys']['claude']['key'])
            self.assertEqual(state['last_result'], 'failed')
            self.assertEqual(state['matrix_outcomes']['claude_consultation'], outcome)

    def test_passing_matrix_and_rejected_outcomes(self):
        inv = {'executables': {'claude': {'path': '/fixture/claude', 'version': '1', 'sha256': 'a'}}}
        lanes = ('claude_consultation', 'claude_execution')
        passing = {lane: [item for item in matrix.MATRIX[lane] if item['check'] != 'unprovable'] for lane in lanes}
        for scenario in ('passed', 'mismatch', 'missing'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as home:
                old = qualification.reserve(home, ['claude'], inv, now=1000)
                old_key = old['keys']['claude']['key']
                qualification.finish(home, {'claude'}, now=1001)
                self.assertEqual(qualification._read_state(home, old_key)['last_result'], 'passed')
                with mock.patch.dict(matrix.MATRIX, passing):
                    new_key = qualification.key('claude', inv)
                    self.assertNotEqual(old_key, new_key)
                    self.assertNotIn('last_result', qualification._read_state(home, new_key))
                    reservation = qualification.reserve(home, ['claude'], inv, now=1002)
                    outcomes = {lane: matrix.evaluate(lane, self.argv(lane), self.output(lane)) for lane in lanes}
                    self.assertTrue(all(outcome['ok'] for outcome in outcomes.values()))
                    if scenario == 'mismatch':
                        outcomes[lanes[0]]['contract'] = 'wrong'
                    if scenario == 'missing':
                        del outcomes[lanes[1]]
                    qualification.finish(home, {'claude'}, now=1003, matrix_outcomes={'claude': outcomes})
                    state = qualification._read_state(home, reservation['keys']['claude']['key'])
                    self.assertEqual(state['last_result'], 'passed' if scenario == 'passed' else 'failed')

    def test_unprovable_never_passes(self):
        for lane in matrix.MATRIX:
            result = matrix.evaluate(lane, self.argv(lane), self.output(lane))
            self.assertFalse(result['ok'])
            self.assertTrue(result['admissible'])
            self.assertEqual(result['unprovable'], [item['name'] for item in matrix.MATRIX[lane] if item['check'] == 'unprovable'])
            self.assertTrue(any(item['name'] in result['failures'] for item in matrix.MATRIX[lane] if item['check'] == 'unprovable'))

    def test_admission_fails_for_checkable_failure_and_unavailable_fixtures(self):
        lane = 'codex_consultation'
        argv = self.argv(lane)
        argv.remove('--strict-config')
        self.assertFalse(matrix.evaluate(lane, argv, self.output(lane))['admissible'])
        output = self.output(lane)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(matrix, 'FIXTURES', Path(tmp)):
            self.assertFalse(matrix.evaluate(lane, self.argv(lane), output)['admissible'])

    def test_unknown_check_with_unprovable_duplicate_name_still_blocks(self):
        lane = 'codex_consultation'
        extra = matrix._a('tool_list', 'test', 'unknown_check')
        with mock.patch.dict(matrix.MATRIX, {lane: matrix.MATRIX[lane] + [extra]}):
            self.assertFalse(matrix.evaluate(lane, self.argv(lane), self.output(lane))['admissible'])

    def test_probe_builder_parser_and_matrix_are_same_invocation(self):
        raw = b'{"type":"thread.started","thread_id":"fixture"}\n{"type":"turn.completed","text":"DRIFT_DOCTOR_WORD"}\n'
        calls = []
        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, raw)
        with mock.patch.object(codex_task, '_command', wraps=codex_task._command) as builder, \
             mock.patch.object(codex_task, '_parse_events', wraps=codex_task._parse_events) as parser, \
             mock.patch.object(matrix, 'evaluate', wraps=matrix.evaluate) as evaluate:
            report = drift.run_cli_check('codex', {'path': '/fixture/codex'}, model='fixture', runner=run)
        builder.assert_called_once()
        self.assertEqual(calls[0][0], codex_task._command(*builder.call_args.args))
        evaluate.assert_called_once_with('codex_execution', calls[0][0], {'stdout': raw})
        parser.assert_any_call(raw)
        self.assertTrue(report['ok'])
        self.assertFalse(report['matrix']['ok'])
        self.assertEqual(report['matrix'], matrix.evaluate('codex_execution', calls[0][0], {'stdout': raw}))
        self.assertNotIn('OPENAI_API_KEY', calls[0][1]['env'])

    def test_consultation_evidence_uses_adapter_invocation(self):
        lane = 'codex_consultation'
        cfg = Config()
        output = self.output(lane)
        argv = self.argv(lane)
        outcome = PeerOutcome(category=ErrorCategory.OK, argv=argv, raw_stdout=output['stdout'],
                              raw_last_message=output['last_message'])
        inv = {'executables': {'codex': {'path': '/fixture/codex'}}}
        with mock.patch.object(codex_backend, '_executable', return_value='/fixture/codex'), \
             mock.patch.object(codex_backend, 'run_consultation', return_value=outcome) as run:
            result = drift._consultation_matrix('codex', cfg, inv)
        run.assert_called_once()
        self.assertEqual(result, matrix.evaluate(lane, argv, output))
        self.assertTrue(result['admissible'])

    def test_parser_rejection_has_named_reason(self):
        for raw, reason in [(b'DRIFT_DOCTOR_WORD', 'codex_missing_thread_id'),
                            (b'{"type":"thread.started","thread_id":"fixture"}\n{"type":"turn.failed"}\nDRIFT_DOCTOR_WORD', 'codex_turn_failed')]:
            with self.subTest(reason=reason):
                report = drift.run_cli_check('codex', {'path': '/fixture/codex'}, runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, raw))
                self.assertFalse(report['ok'])
                self.assertEqual(report['reason'], reason)


if __name__ == '__main__':
    unittest.main()
