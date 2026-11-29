"""Recognition is limited to observed rejection envelopes."""
import copy
import json
from pathlib import Path
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_bridge import model_rejection

FIXTURES = Path(__file__).parent / 'fixtures' / 'model_rejection'


class RejectionTests(unittest.TestCase):
    def fixture(self, name):
        return json.loads((FIXTURES / name).read_text())

    def test_codex_fixture_and_negatives(self):
        f = self.fixture('codex-fake-model-exec.json')
        model = f['argv_tail'][-2]
        check = lambda out, rc=1: model_rejection.codex(out, '', rc, model)
        self.assertEqual(check(f['stdout']), {'provider': 'codex', 'model': model, 'code': 'model_not_found'})
        self.assertIsNone(check(f['stdout'], 0))
        self.assertIsNone(check('not json'))
        for old, new in [('model_not_found', 'rate_limit_exceeded'), ('400', '401'), (model, 'other-model')]:
            self.assertIsNone(check(f['stdout'].replace(old, new)))
        for kind in ('agent_message', 'command_execution'):
            event = json.dumps({'type': 'item.completed', 'item': {'type': kind}})
            self.assertIsNone(check(event + '\n' + f['stdout']))

    def test_claude_fixture_and_negatives(self):
        f = self.fixture('claude-fake-model-print.json')
        model = f['argv_tail'][-1]
        check = lambda out, rc=1: model_rejection.claude(out, f['stderr'], rc, model)
        self.assertEqual(check(f['stdout']), {'provider': 'claude', 'model': model, 'code': 'model_not_found'})
        self.assertIsNone(check(f['stdout'], 0))
        self.assertIsNone(check('not json'))
        original = json.loads(f['stdout'])
        for status in (401, 429):
            obj = copy.deepcopy(original); obj['api_error_status'] = status
            self.assertIsNone(check(json.dumps(obj)))
        obj = copy.deepcopy(original); obj['usage']['output_tokens'] = 1
        self.assertIsNone(check(json.dumps(obj)))

class BackendAndWorkerTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest import mock
        from harness import Sandbox
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict('os.environ', {'HOME': self.home.name, 'AGENT_BRIDGE_NO_DESKTOP_ALERTS': '1'})
        env.start(); self.addCleanup(env.stop)
        self.sb = Sandbox(**{'codex.model': 'gpt-5-terra', 'codex.reasoning_effort': 'high', 'claude.model': 'claude-sonnet-5'})
        self.addCleanup(self.sb.cleanup)

    def test_backend_classifies_fixture_and_preserves_nonmatches(self):
        import tempfile
        from unittest import mock
        from agent_bridge import runner
        from agent_bridge.backends import codex_backend, claude_backend
        from agent_bridge.errors import ErrorCategory
        for provider, backend, fixture, model in (
            ('codex', codex_backend, 'codex-fake-model-exec.json', 'gpt-5-terra'),
            ('claude', claude_backend, 'claude-fake-model-print.json', 'claude-sonnet-5')):
            data = json.loads((FIXTURES / fixture).read_text())
            original = data['argv_tail'][-2 if provider == 'codex' else -1]
            stream = data['stdout'].replace(original, model)
            def run(out):
                result = runner.RunResult(argv=[], returncode=1, stdout=out.encode(), stderr=b'', duration_seconds=0, pgid=None, timed_out=False)
                with tempfile.TemporaryDirectory() as attempt, mock.patch.object(runner, 'run', return_value=result):
                    if provider == 'codex':
                        return backend.run_consultation(self.sb.cfg, prompt='x', schema_file='/fake', thread_id=None, workspace=self.sb.root, attempt_dir=attempt)
                    return backend.run_consultation(self.sb.cfg, prompt='x', schema={}, session_id='x', resume=False, workspace=self.sb.root, attempt_dir=attempt)
            self.assertEqual(run(stream).category, ErrorCategory.PEER_MODEL_UNAVAILABLE)
            if provider == 'codex':
                negatives = [stream.replace('model_not_found', 'rate_limit_exceeded'),
                             stream.replace('400', '401'), stream.replace(model, 'different-model'),
                             json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message'}}) + '\n' + stream,
                             json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution'}}) + '\n' + stream,
                             'not json']
            else:
                negatives = [stream.replace('"api_error_status":404', '"api_error_status":429'),
                             stream.replace('"api_error_status":404', '"api_error_status":401'),
                             stream.replace('"output_tokens":0', '"output_tokens":1'), 'not json']
            for altered in negatives:
                self.assertEqual(run(altered).category, ErrorCategory.PEER_NONZERO_EXIT)

    def test_fresh_rejection_holds_without_consuming_attempt(self):
        from unittest import mock
        from agent_bridge import broker, worker, drift, registry, store, model_retirement
        from agent_bridge.backends.base import PeerOutcome
        from agent_bridge.errors import ErrorCategory
        with mock.patch.object(broker, '_dispatch', side_effect=lambda cfg, peer, cid, job: {'job_id': job, 'conversation_id': cid}):
            job = self.sb.consult('claude')
        outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, raw_stdout=b'secret-service-text', notes={'model_rejection': {'provider': 'codex', 'model': 'gpt-5-terra', 'code': 'model_not_found'}})
        catalog = {'models': [{'slug': x, 'supported_reasoning_levels': [{'effort': 'high'}]} for x in ('gpt-5-terra', 'gpt-6-terra')]}
        with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', return_value=outcome), mock.patch.object(drift, '_model_catalog', return_value=catalog), mock.patch('agent_bridge.qualification.enabled', return_value=True), mock.patch('agent_bridge.packaged.enabled', return_value=False), mock.patch('agent_bridge.consultation_hold.schedule_waiter') as schedule:
            self.assertEqual(worker.execute(self.sb.cfg.job_dir(job['job_id'])), 0)
        status = registry.read_status(self.sb.cfg, job['job_id'])
        self.assertEqual((status['status'], status['attempts']), ('waiting_on_model:codex:consultation', 0))
        self.assertEqual(model_retirement.candidate(self.sb.state, configured_model='gpt-5-terra', effort='high'), 'gpt-6-terra')
        self.assertTrue(store.read_json(self.sb.cfg.job_dir(job['job_id']) + '/request.json')['job_time_reresolved'])
        schedule.assert_called_once()
        self.assertNotIn('secret-service-text', json.dumps(status))
        from agent_bridge import consultation_hold, model_activation, model_qualification, qualification
        inv = {'executables': {'codex': {'path': self.sb.cfg.peer('codex')['executable'], 'version': 'test', 'sha256': 'a' * 64}}}
        scoped = drift._model_qualification_inventory(self.sb.cfg, inv)
        key = qualification.key('codex_model', scoped)
        model_qualification.write(self.sb.state, configured_model='gpt-5-terra', effort='high', candidate_model='gpt-6-terra', passed=True, qualification_key=key)
        with mock.patch.object(consultation_hold, '_inventory', return_value=inv), mock.patch.object(drift, '_model_catalog', return_value=catalog), mock.patch('agent_bridge.qualification.enabled', return_value=True), mock.patch('agent_bridge.packaged.enabled', return_value=False), mock.patch.object(broker, '_dispatch') as dispatch:
            consultation_hold.refresh(self.sb.cfg)
        dispatch.assert_called_once()
        self.assertEqual(model_activation._read(self.sb.state)[0]['active_model'], 'gpt-6-terra')
        with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', return_value=PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE)) as run:
            worker.execute(self.sb.cfg.job_dir(job['job_id']))
        self.assertEqual(run.call_args.kwargs['model_override'], 'gpt-6-terra')

    def test_terminal_rejections_are_safe_and_do_not_retry(self):
        from unittest import mock
        from agent_bridge import broker, worker, registry, store, drift
        from agent_bridge.backends.base import PeerOutcome
        from agent_bridge.errors import ErrorCategory
        for caller, provider, model in [('claude', 'codex', 'gpt-5-terra'), ('codex', 'claude', 'claude-sonnet-5')]:
            with self.subTest(provider=provider), mock.patch.object(broker, '_dispatch', side_effect=lambda cfg, peer, cid, job: {'job_id': job, 'conversation_id': cid}):
                job = self.sb.consult(caller)
                path = self.sb.cfg.job_dir(job['job_id'])
                if provider == 'codex':
                    request = store.read_json(path + '/request.json')
                    request['job_time_reresolved'] = True
                    store.atomic_write_json(path + '/request.json', request)
                rejection = {'provider': provider, 'model': model, 'code': 'model_not_found'}
                outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, raw_stdout=b'SERVICE SECRET', notes={'model_rejection': rejection})
                with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', return_value=outcome) as run, mock.patch.object(drift, 'note_job_time_rejection') as resolve:
                    self.assertEqual(worker.execute(path), 1)
                run.assert_called_once(); resolve.assert_not_called()
                status = registry.read_status(self.sb.cfg, job['job_id'])
                result = broker.read(self.sb.cfg, caller, {'job_id': job['job_id']})
                self.assertEqual(status['error_category'], 'peer_model_unavailable')
                self.assertEqual(result['model_rejection'], rejection)
                self.assertNotIn('SERVICE SECRET', json.dumps((status, result)))
        attention = store.read_json(drift.paths(self.home.name)['attention'])['attention']
        self.assertEqual(len(attention), 1)
        self.assertIn('sonnet', attention[0])


    def test_rejection_rechecks_restrictions_and_clears_activation(self):
        from unittest import mock
        from agent_bridge import drift, model_activation, model_retirement
        catalog = {'models': [{'slug': name, 'supported_reasoning_levels': [{'effort': 'high'}]} for name in ('gpt-5-terra', 'gpt-6-terra')]}
        with mock.patch.object(drift, '_model_catalog', return_value=catalog), mock.patch('agent_bridge.qualification.enabled', return_value=True), mock.patch('agent_bridge.packaged.enabled', return_value=False), mock.patch('agent_bridge.model_resolver.load_resolver_settings', return_value=(frozenset({'gpt-6-terra'}), {})):
            self.assertEqual(drift.note_job_time_rejection(self.sb.cfg, 'gpt-5-terra', home=self.home.name)['state'], 'held')
        self.assertTrue(model_retirement.held(self.sb.state, configured_model='gpt-5-terra', effort='high'))
        model_activation.activate(self.sb.state, lane='consultation', peer='codex', configured_model='gpt-5-terra', effort='high', active_model='gpt-6-terra', trigger='retirement', qualification_key='test')
        with mock.patch.object(drift, '_model_catalog', return_value=catalog), mock.patch.object(drift, '_audit') as audit:
            self.assertEqual(drift.note_job_time_rejection(self.sb.cfg, 'gpt-6-terra', home=self.home.name)['state'], 'ok')
        self.assertEqual(model_activation._read(self.sb.state), [])
        audit.assert_called_once()


    def test_resumed_rejection_ends_thread_and_resolves_for_future(self):
        from unittest import mock
        from agent_bridge import broker, worker, drift, registry, store
        from agent_bridge.backends.base import PeerOutcome
        from agent_bridge.errors import ErrorCategory
        with mock.patch.object(broker, '_dispatch', side_effect=lambda cfg, peer, cid, job: {'job_id': job, 'conversation_id': cid}):
            job = self.sb.consult('claude')
        path = self.sb.cfg.job_dir(job['job_id'])
        request = store.read_json(path + '/request.json'); request['resume'] = True
        store.atomic_write_json(path + '/request.json', request)
        conversation = registry.load_conversation(self.sb.cfg, job['conversation_id'])
        conversation['peer_session_id'] = 'existing-thread'
        registry.create_conversation(self.sb.cfg, conversation)
        rejection = {'provider': 'codex', 'model': 'gpt-5-terra', 'code': 'model_not_found'}
        outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, peer_session_id='existing-thread', notes={'model_rejection': rejection})
        with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', return_value=outcome) as run, mock.patch.object(drift, 'note_job_time_rejection', return_value={'state': 'candidate', 'model': 'gpt-6-terra'}) as resolve:
            self.assertEqual(worker.execute(path), 1)
        run.assert_called_once(); resolve.assert_called_once()
        self.assertEqual(registry.read_status(self.sb.cfg, job['job_id'])['error_category'], 'model_retired_start_new')
        self.assertEqual(registry.load_conversation(self.sb.cfg, job['conversation_id'])['peer_session_id'], 'existing-thread')
        self.assertTrue(registry.load_conversation(self.sb.cfg, job['conversation_id'])['closed'])


    def test_no_eligible_successor_fails_and_reports_attention(self):
        from unittest import mock
        from agent_bridge import broker, worker, drift, registry, store
        from agent_bridge.backends.base import PeerOutcome
        from agent_bridge.errors import ErrorCategory
        with mock.patch.object(broker, '_dispatch', side_effect=lambda cfg, peer, cid, job: {'job_id': job, 'conversation_id': cid}):
            job = self.sb.consult('claude')
        rejection = {'provider': 'codex', 'model': 'gpt-5-terra', 'code': 'model_not_found'}
        outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, raw_stdout=b'SERVICE SECRET', notes={'model_rejection': rejection})
        catalog = {'models': [{'slug': 'gpt-6-sol', 'supported_reasoning_levels': [{'effort': 'high'}]}]}
        with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', return_value=outcome) as run, mock.patch.object(drift, '_model_catalog', return_value=catalog), mock.patch('agent_bridge.qualification.enabled', return_value=True), mock.patch('agent_bridge.packaged.enabled', return_value=False):
            self.assertEqual(worker.execute(self.sb.cfg.job_dir(job['job_id'])), 1)
        run.assert_called_once()
        status = registry.read_status(self.sb.cfg, job['job_id'])
        self.assertEqual(status['error_category'], 'peer_model_unavailable')
        attention = store.read_json(drift.paths(self.home.name)['attention'])['attention']
        self.assertEqual(len(attention), 1)
        self.assertNotIn('SERVICE SECRET', json.dumps((attention, status)))


    def test_rejection_preserves_earlier_attempt_budget(self):
        from unittest import mock
        from agent_bridge import broker, worker, drift, registry, store
        from agent_bridge.backends.base import PeerOutcome
        from agent_bridge.errors import ErrorCategory
        with mock.patch.object(broker, '_dispatch', side_effect=lambda cfg, peer, cid, job: {'job_id': job, 'conversation_id': cid}):
            job = self.sb.consult('claude')
        rejection = {'provider': 'codex', 'model': 'gpt-5-terra', 'code': 'model_not_found'}
        attempts = [PeerOutcome(category=ErrorCategory.PEER_NONZERO_EXIT), PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, notes={'model_rejection': rejection})]
        catalog = {'models': [{'slug': name, 'supported_reasoning_levels': [{'effort': 'high'}]} for name in ('gpt-5-terra', 'gpt-6-terra')]}
        with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', side_effect=attempts) as run, mock.patch.object(drift, '_model_catalog', return_value=catalog), mock.patch('agent_bridge.qualification.enabled', return_value=True), mock.patch('agent_bridge.packaged.enabled', return_value=False), mock.patch('agent_bridge.consultation_hold.schedule_waiter'):
            self.assertEqual(worker.execute(self.sb.cfg.job_dir(job['job_id'])), 0)
        self.assertEqual(run.call_count, 2)
        status = registry.read_status(self.sb.cfg, job['job_id'])
        self.assertEqual(status['attempts'], 1)
        request = store.read_json(self.sb.cfg.job_dir(job['job_id']) + '/request.json')
        self.assertEqual(len(request['job_time_prior_attempts']), 1)
        self.assertEqual(request['job_time_prior_attempts'][0]['category'], 'peer_nonzero_exit')


    def test_claude_alias_attention_has_no_suggestion(self):
        from unittest import mock
        from agent_bridge import broker, worker, drift, store
        from agent_bridge.backends.base import PeerOutcome
        from agent_bridge.errors import ErrorCategory
        with mock.patch.object(broker, '_dispatch', side_effect=lambda cfg, peer, cid, job: {'job_id': job, 'conversation_id': cid}):
            job = self.sb.consult('codex')
        rejection = {'provider': 'claude', 'model': 'sonnet', 'code': 'model_not_found'}
        outcome = PeerOutcome(category=ErrorCategory.PEER_MODEL_UNAVAILABLE, notes={'model_rejection': rejection})
        with mock.patch.object(worker, 'load_config', return_value=self.sb.cfg), mock.patch.object(worker, '_run_peer', return_value=outcome) as run:
            self.assertEqual(worker.execute(self.sb.cfg.job_dir(job['job_id'])), 1)
        run.assert_called_once()
        self.assertEqual(store.read_json(drift.paths(self.home.name)['attention'])['attention'], ['The Claude consultation model is unavailable.'])


if __name__ == '__main__':
    unittest.main()
