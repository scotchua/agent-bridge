"""Synthetic regression checks for promotion evidence; never calls providers."""
import copy
import importlib.util
import io
import contextlib
from pathlib import Path
import sys
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge import config, setup_cmd
spec = importlib.util.spec_from_file_location('security_canaries', ROOT / 'canaries/run_canaries.py')
canaries = importlib.util.module_from_spec(spec)
spec.loader.exec_module(canaries)


class SlowStartTests(unittest.TestCase):
    """The free last step on a busy computer, where the stub may not start the first time."""

    refused = {'ok': False, 'error_category': 'peer_spawn_failure'}

    def run_step(self, starts):
        cfg = config.load_effective(config.DEFAULT_CONFIG_PATH)
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                    (canaries, 'timeout_canary_config', mock.Mock(return_value=cfg.raw)),
                    (canaries.store, 'atomic_write_json', mock.Mock()),
                    (canaries.config, 'load', mock.Mock(return_value=cfg)),
                    (canaries.registry, 'reconcile', mock.Mock(return_value={
                        'status': 'timed_out', 'error_category': 'peer_timeout'})),
                    (canaries.store, 'read_json_or_none', mock.Mock(return_value={})),
                    (canaries.time, 'sleep', mock.Mock())):
                stack.enter_context(mock.patch.object(target, name, value))
            start = stack.enter_context(mock.patch.object(canaries.broker, 'start', side_effect=starts))
            return canaries.timeout_canary(cfg, 'claude'), start.call_count

    def test_tries_again(self):
        row, calls = self.run_step([self.refused, {'job_id': str(uuid.uuid4())}])
        self.assertEqual((row['status'], row['orphans'], calls), ('timed_out', 0, 2))

    def test_never_started_is_a_reported_failure_and_not_a_crash(self):
        row, calls = self.run_step([self.refused] * 3)
        self.assertEqual((row['status'], row['error_category'], calls), ('not_started', 'peer_spawn_failure', 3))
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(canaries.report([], [row]), 1)
        self.assertIn('not_started', shown.getvalue())


def evidence():
    rows = []
    for direction in ('codex->claude', 'claude->codex'):
        for kind in ([f'one-turn {i}' for i in range(1, 11)] +
                     [f'3-turn {i} t{t}' for i in range(1, 4) for t in range(1, 4)] +
                     ['schema-pressure']):
            rows.append(dict(direction=direction, kind=kind, status='complete',
                             contract_valid=True, acceptable=True,
                             peer_session_id='synthetic-session',
                             session_id_as_intended=True))
    return dict(verification_profile=setup_cmd.CANARY_VERIFICATION_PROFILE, controls_requested=dict(setup_cmd.MINIMUM_CANARY_CONTROLS),
                controls_executed=dict(setup_cmd.MINIMUM_CANARY_CONTROLS),
                rows=rows, timeouts=[dict(direction=d, status='timed_out', orphans=0)
                for d in ('codex->claude', 'claude->codex')], skipped_controls=[], blocked={})


def evidence_for(peers):
    directions = [f'{caller}->{peer}' for caller in peers for peer in peers if caller != peer]
    rows = []
    for direction in directions:
        for kind in ([f'one-turn {i}' for i in range(1, 11)] +
                     [f'3-turn {i} t{t}' for i in range(1, 4) for t in range(1, 4)] +
                     ['schema-pressure']):
            rows.append(dict(direction=direction, kind=kind, status='complete',
                             contract_valid=True, acceptable=True,
                             peer_session_id='synthetic-session',
                             session_id_as_intended=True))
    controls = {
        'reachability_probes': len(directions), 'one_turn_calls': 10 * len(directions),
        'three_turn_conversations': 3 * len(directions), 'three_turn_calls': 9 * len(directions),
        'schema_pressure_calls': len(directions), 'timeout_canaries': len(directions),
    }
    return dict(verification_profile=setup_cmd.CANARY_VERIFICATION_PROFILE,
                controls_requested=controls, controls_executed=dict(controls), rows=rows,
                timeouts=[dict(direction=d, status='timed_out', orphans=0) for d in directions],
                skipped_controls=[], blocked={})


class CanarySecurityTests(unittest.TestCase):
    def test_full_synthetic_controls_accepted(self):
        setup_cmd.validate_canary_evidence(evidence())

    def test_gemini_enabled_requires_the_four_extra_peer_directions(self):
        peers = ('claude', 'codex', 'gemini')
        result = evidence_for(peers)
        setup_cmd.validate_canary_evidence(result, peers=peers)
        self.assertEqual({row['direction'] for row in result['rows']}, {
            'claude->codex', 'codex->claude', 'claude->gemini',
            'gemini->claude', 'codex->gemini', 'gemini->codex',
        })

    def test_both_lists_gemini_pairs_only_when_gemini_is_enabled(self):
        disabled = SimpleNamespace(peer_enabled=lambda _: False)
        enabled = SimpleNamespace(peer_enabled=lambda _: True)
        self.assertEqual(canaries.directions_for('both', disabled), [
            ('claude', 'codex'), ('codex', 'claude'),
        ])
        self.assertEqual(set(canaries.directions_for('both', enabled)), {
            ('claude', 'codex'), ('codex', 'claude'), ('claude', 'gemini'),
            ('gemini', 'claude'), ('codex', 'gemini'), ('gemini', 'codex'),
        })

    def test_incomplete_and_inconsistent_controls_rejected(self):
        variants = []
        d = evidence(); d['controls_requested'] = {'timeout_canaries': 2}; d['controls_executed'] = dict(d['controls_requested']); variants.append(d)
        d = evidence(); d['rows'] = [r for r in d['rows'] if not r['kind'].startswith('3-turn')]; variants.append(d)
        d = evidence(); d['rows'][0]['status'] = 'timed_out'; variants.append(d)
        d = evidence(); d['rows'][11]['session_id_as_intended'] = False; variants.append(d)
        d = evidence(); d['rows'][11]['peer_session_id'] = 'wrong-session'; variants.append(d)
        d = evidence(); d['timeouts'][0]['cleanup_errors'] = ['synthetic cleanup error']; variants.append(d)
        d = evidence(); d['timeouts'][0]['orphans'] = 1; variants.append(d)
        d = evidence(); d['controls_requested']['timeout_canaries'] = True; variants.append(d)
        d = evidence(); d['rows'][-1]['acceptable'] = False; variants.append(d)
        d = evidence(); d['rows'][0] = copy.deepcopy(d['rows'][1]); variants.append(d)
        d = evidence(); d['rows'] = [r for r in d['rows'] if r['direction'] != 'claude->codex']; variants.append(d)
        d = evidence(); d['rows'][-1]['status'] = 'timed_out'; variants.append(d)
        d = evidence(); d.pop('verification_profile'); variants.append(d)
        d = evidence(); d['controls_requested']['one_turn_calls'] = -1; variants.append(d)
        for i, candidate in enumerate(variants):
            with self.subTest(i=i), self.assertRaises(ValueError):
                setup_cmd.validate_canary_evidence(candidate)

    def short(self):
        result = evidence()
        result['rows'] = [r for r in result['rows'] if r['kind'] in
                          {'one-turn 1', '3-turn 1 t1', '3-turn 1 t2', '3-turn 1 t3', 'schema-pressure'}]
        counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, 2)
        result.update(verification_profile=setup_cmd.SHORT_CANARY_PROFILE,
                      controls_requested=counts, controls_executed=dict(counts))
        return result

    def test_short_check_is_twelve_live_questions(self):
        counts = setup_cmd.canary_minimums(setup_cmd.SHORT_CANARY_PROFILE, 2)
        self.assertEqual(sum(counts[name] for name in (
            'reachability_probes', 'one_turn_calls', 'three_turn_calls', 'schema_pressure_calls')), 12)

    def test_short_check_needs_an_answer_to_the_first_question(self):
        done = {"status": "complete"}
        for final, result, wanted in (
                (done, {"response": {"status": "answer"}}, None),
                (done, {"response": {"status": "refusal"}}, "no_answer"),
                (done, {"response": {"status": "needs_context"}}, "no_answer"),
                (done, None, "no_answer"),
                (done, ["answer"], "no_answer"),
                (done, {"response": "answer"}, "no_answer"),
                ({"status": "failed", "error_category": "peer_timeout"}, None, "peer_timeout"),
                ({"status": "running"}, None, "no_answer")):
            with mock.patch.object(canaries.broker, "resolve_peer", return_value="codex"), \
                    mock.patch.object(canaries.broker, "start", return_value={"job_id": "x"}), \
                    mock.patch.object(canaries.registry, "reconcile", return_value=final), \
                    mock.patch.object(canaries.registry, "read_result", return_value=result), \
                    mock.patch.object(canaries, "now", side_effect=[0, 0, 999]), \
                    mock.patch.object(canaries.time, "sleep"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(canaries.reachability_probe(None, "claude", 10, peer="codex", must_answer=True),
                                 wanted)
        for change in ({'blocked': {'claude->codex': 'peer_timeout'}},
                       {'verification_profile': 'short-setup-v1'}):  # Made before an answer was required.
            with self.assertRaises(ValueError):
                setup_cmd.validate_canary_evidence({**self.short(), **change}, accept_short=True)

    def test_short_check_counts_only_where_it_is_accepted(self):
        setup_cmd.validate_canary_evidence(self.short(), accept_short=True)
        with self.assertRaises(ValueError):
            setup_cmd.validate_canary_evidence(self.short())
        # A short run cannot be passed off as the full one.
        relabelled = {**self.short(), 'verification_profile': setup_cmd.CANARY_VERIFICATION_PROFILE}
        for accept in (False, True):
            with self.assertRaises(ValueError):
                setup_cmd.validate_canary_evidence(relabelled, accept_short=accept)
        setup_cmd.validate_canary_evidence(evidence(), accept_short=True)

    def test_short_check_keeps_every_kind_of_control(self):
        for index in range(len(self.short()['rows'])):
            broken = self.short()
            del broken['rows'][index]
            with self.subTest(removed=index), self.assertRaises(ValueError):
                setup_cmd.validate_canary_evidence(broken, accept_short=True)
        changes = [
            lambda d: d['rows'][0].update(status='timed_out'),
            lambda d: d['rows'][2].update(peer_session_id='other'),
            lambda d: d['rows'][2].update(session_id_as_intended=False),
            lambda d: d['rows'][4].update(acceptable=False),
            lambda d: d['timeouts'][0].update(orphans=1),
            lambda d: d['timeouts'].pop(),
            lambda d: d.update(skipped_controls=['timeout_canary']),
            lambda d: d.update(blocked={'codex->claude': 'peer_auth_failure'}),
        ]
        for index, change in enumerate(changes):
            broken = self.short()
            change(broken)
            with self.subTest(change=index), self.assertRaises(ValueError):
                setup_cmd.validate_canary_evidence(broken, accept_short=True)

    def test_short_runner_result_is_marked_short(self):
        cfg = SimpleNamespace(raw={}, peer_enabled=lambda _: False,
                              peer=lambda _: {'allowed_versions': ['1.0']})
        args = SimpleNamespace(short=True, one_turn=1, three_turn=1, skip_timeout_canary=False,
                               direction='both', job_timeout=600.0)
        result = self.short()
        rows = [{**row, 'peer_observed_version': '1.0'} for row in result['rows']]
        record = canaries.result_record(cfg, args, ['claude', 'codex'], rows, result['timeouts'], {}, 2, 0)
        self.assertEqual((record['verdict'], record['verification_profile']),
                         ('PASS', setup_cmd.SHORT_CANARY_PROFILE))
        args.short = False
        record = canaries.result_record(cfg, args, ['claude', 'codex'], rows, result['timeouts'], {}, 2, 0)
        self.assertEqual(record['verdict'], 'INCOMPLETE')

    def test_abbreviated_run_is_not_promotion_pass(self):
        counts = canaries.requested_controls(['codex', 'claude'], 1, 0)
        self.assertEqual(canaries.result_verdict(0, False, counts, counts), 'INCOMPLETE')

    def test_requested_identity_is_not_observed_identity(self):
        prov = {'peer_session_id': 'wanted', 'attempts': [{'notes': {}}]}
        self.assertFalse(canaries.continuation_identity_matches(prov, 'codex', 'wanted'))
        prov['attempts'][0]['notes']['thread_id_honoured'] = None
        self.assertFalse(canaries.continuation_identity_matches(prov, 'codex', 'wanted'))
        prov['attempts'][0]['notes']['thread_id_honoured'] = True
        self.assertTrue(canaries.continuation_identity_matches(prov, 'codex', 'wanted'))
        prov['peer_session_id'] = 'other'
        self.assertFalse(canaries.continuation_identity_matches(prov, 'codex', 'wanted'))

    def test_schema_pressure_timeout_fails_report(self):
        row = dict(direction='codex->claude', kind='schema-pressure',
                   status='timed_out', error_category='peer_timeout', acceptable=False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertNotEqual(canaries.report([row], []), 0)

if __name__ == '__main__':
    unittest.main()
