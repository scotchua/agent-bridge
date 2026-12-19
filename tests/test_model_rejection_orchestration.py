import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agent_bridge import model_rejection_memory as memory
from agent_bridge.orchestration import execution_queue as eq, audit, mcp
from test_model_rejection_lanes import LaneRejectionTests


class RejectionOrchestrationTests(LaneRejectionTests):
    def test_memory_from_harness_and_admission_expiry(self):
        state = self.root / 'state'
        fixture = self.fixture('codex')
        model = fixture['argv_tail'][-2]
        with mock.patch.dict(os.environ, {'AGENT_BRIDGE_STATE_ROOT': str(state)}):
            self.run_lane('codex', fixture['stdout'], 1, model)
        self.assertIn(model, memory.active(str(state), 'codex'))
        self.assertEqual((state / 'model_rejections.json').stat().st_mode & 0o777, 0o600)
        self.assertFalse(memory.active(str(state), 'codex', now=__import__('time').time() + 86401))
        catalog = {'models': [{'slug': model}]}
        queue = eq.ExecutionQueue(self.root / 'queue', None, model_reserved=lambda x: None,
                                  state_root=str(state), home=str(self.home), model_catalog=lambda p: catalog)
        args = dict(caller='claude', provider='codex', repo=str(self.repo), brief=str(self.brief), base='HEAD', classification='synthetic', model=model, effort='high', item_id='i', stage='s', owner_id='o', stage_revision=1)
        for kind in ('execution', 'review'):
            opts = {} if kind == 'execution' else dict(kind='review', head='HEAD', author_provider='claude')
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                queue.submit(**args, **opts)
            self.assertEqual(str(caught.exception), 'model_unavailable')
        queue.clock = lambda: __import__('time').time() + 86401
        queue.submit(**args, kind='review', head='HEAD', author_provider='claude')
        catalog['models'] = []
        with self.assertRaises(eq.ExecutionAdmissionError) as caught:
            queue.submit(**args, kind='review', head='HEAD', author_provider='claude')
        self.assertEqual(str(caught.exception), 'model_unavailable')

    def test_real_resolver_successor_and_ineligible_effort(self):
        from types import SimpleNamespace
        fixture = self.fixture('codex'); old = fixture['argv_tail'][-2]
        model = 'gpt-5-terra'; state = self.root / 'state'
        with mock.patch.dict(os.environ, {'AGENT_BRIDGE_STATE_ROOT': str(state)}):
            self.run_lane('codex', fixture['stdout'].replace(old, model), 1, model)
        catalog = {'models': [{'slug': model}, {'slug':'gpt-6-terra', 'supported_reasoning_levels':[{'effort':'high'}]}]}
        queue = eq.ExecutionQueue(self.root / 'queue', None, model_reserved=lambda x: None,
                                  state_root=str(state), home=str(self.home), model_catalog=lambda p: catalog)
        args = dict(caller='claude', provider='codex', repo=str(self.repo), brief=str(self.brief), base='HEAD', classification='synthetic', model=model, effort='high', item_id='i', stage='s', owner_id='o', stage_revision=1, kind='review', head='HEAD', author_provider='claude')
        with mock.patch.object(eq.model_resolver.autoroute, 'load_policy', return_value=SimpleNamespace(reserved_models=())):
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                queue.submit(**args)
            self.assertEqual(caught.exception.suggested_model, 'gpt-6-terra')
            job_id = '33333333333343338333333333333333'; job = queue.root / job_id; job.mkdir()
            (job / 'request.json').write_text(json.dumps({'effort':'high'}))
            rejection = {'provider':'codex', 'model':model, 'code':'model_not_found'}
            (job / 'receipt.json').write_text(json.dumps({'state':'failed', 'harness':{'error':'ModelUnavailable', 'model_rejection':rejection}}))
            self.assertEqual(queue.result(job_id)['suggested_model'], 'gpt-6-terra')
            catalog['models'][1]['supported_reasoning_levels'] = [{'effort':'low'}]
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                queue.submit(**args)
            self.assertIsNone(caught.exception.suggested_model)

    def test_failed_job_is_not_retried(self):
        fixture = self.fixture('codex'); model = fixture['argv_tail'][-2]
        _, _, printed = self.run_lane('codex', fixture['stdout'], 1, model, cli=True)
        outcome = {'returncode': 1, **eq._harness_summary(printed.encode())}
        executor = mock.Mock(return_value=outcome)
        queue = eq.ExecutionQueue(self.root / 'queue', executor, model_reserved=lambda x: None, home=str(self.home))
        args = dict(caller='claude', provider='codex', repo=str(self.repo), brief=str(self.brief), base='HEAD', classification='synthetic', model=model, effort='high', item_id='i', stage='s', owner_id='o', stage_revision=1)
        job = queue.submit(**args, kind='review', head='HEAD', author_provider='claude')
        queue.run_once('worker')
        self.assertEqual(queue.result(job['job_id'])['error'], 'model_unavailable')
        self.assertIsNone(queue.run_once('worker'))
        self.assertEqual(executor.call_count, 1)

    def test_suggestion_reserved_and_claude_alias(self):
        from agent_bridge.model_resolver import Decision
        fixture = self.fixture('codex'); model = fixture['argv_tail'][-2]
        state = self.root / 'state'
        with mock.patch.dict(os.environ, {'AGENT_BRIDGE_STATE_ROOT': str(state)}):
            self.run_lane('codex', fixture['stdout'], 1, model)
        catalog = {'models': [{'slug': model}, {'slug': 'gpt-6-terra'}]}
        queue = eq.ExecutionQueue(self.root / 'queue', None, model_reserved=lambda x: 'reserved' if x == 'gpt-6-terra' else None,
                                  state_root=str(state), home=str(self.home), model_catalog=lambda p: catalog)
        args = dict(caller='claude', provider='codex', repo=str(self.repo), brief=str(self.brief), base='HEAD', classification='synthetic', model=model, effort='high', item_id='i', stage='s', owner_id='o', stage_revision=1)
        with mock.patch.object(eq.model_resolver, 'resolve_for_lane', return_value=(model, Decision('unavailable', model='gpt-6-terra'))):
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                queue.submit(**args)
            self.assertIsNone(caught.exception.suggested_model)
        queue._model_reserved = lambda x: None
        with mock.patch.object(eq.model_resolver, 'resolve_for_lane', return_value=(model, Decision('unavailable', model='gpt-6-terra'))):
            with self.assertRaises(eq.ExecutionAdmissionError) as caught:
                queue.submit(**args)
            self.assertEqual(caught.exception.suggested_model, 'gpt-6-terra')
        rejection = {'provider':'claude', 'model':'claude-sonnet-4-20260101', 'code':'model_not_found'}
        job_id = '22222222222242228222222222222222'; job = queue.root / job_id; job.mkdir()
        (job / 'request.json').write_text(json.dumps({'effort':'high'}))
        harness = {'error':'ModelUnavailable', 'model_rejection':rejection}
        (job / 'receipt.json').write_text(json.dumps({'state':'failed','harness':harness}))
        self.assertEqual(queue.result(job_id)['suggested_model'], 'sonnet')
        rejection['model'] = 'sonnet'
        (job / 'receipt.json').write_text(json.dumps({'state':'failed','harness':harness}))
        self.assertNotIn('suggested_model', queue.result(job_id))

    def test_unrecognised_failure_retains_existing_result_and_audit(self):
        fixture = self.fixture('codex'); model = fixture['argv_tail'][-2]
        changed = fixture['stdout'].replace('model_not_found', 'rate_limit_exceeded')
        receipt, _, printed = self.run_lane('codex', changed, 1, model, cli=True)
        self.assertNotIn('model_rejection', receipt)
        summary = eq._harness_summary(printed.encode())
        self.assertEqual(summary['error'], 'TaskError')
        self.assertNotIn('model_rejection', summary)
        queue = eq.ExecutionQueue(self.root / 'queue', None, model_reserved=lambda x: None)
        job_id = '44444444444444448444444444444444'; job = queue.root / job_id; job.mkdir()
        stored = {'job_id':job_id, 'state':'failed', 'caller':'claude', 'provider':'codex', 'harness':summary}
        (job / 'receipt.json').write_text(json.dumps(stored))
        self.assertEqual(queue.result(job_id), {**stored, 'receipt_path':str(job / 'receipt.json')})
        failure = audit._queue_report(str(queue.root))['failures'][0]
        self.assertEqual(failure['harness_error'], summary['error'])
        self.assertEqual(failure['harness_error_detail'], summary['error_detail'])
        self.assertNotIn('model_rejection', failure)

    def test_result_and_audit_allowlist_and_write_failure(self):
        fixture = self.fixture('claude'); model = fixture['argv_tail'][-1]
        state = self.root / 'state'
        with mock.patch.dict(os.environ, {'AGENT_BRIDGE_STATE_ROOT': str(state)}), mock.patch.object(memory.store, 'atomic_write_json', side_effect=OSError('private')):
            receipt, _, printed = self.run_lane('claude', fixture['stdout'], 1, model, cli=True)
        self.assertEqual(receipt['error'], 'ModelUnavailable')
        self.assertFalse(memory.active(str(state), 'claude'))
        summary = eq._harness_summary(printed.encode())
        queue = eq.ExecutionQueue(self.root / 'queue', None, model_reserved=lambda x: None, home=str(self.home))
        job_id = '11111111111141118111111111111111'
        job = queue.root / job_id; job.mkdir()
        (job / 'request.json').write_text(json.dumps({'effort': 'high'}))
        (job / 'receipt.json').write_text(json.dumps({'job_id':job_id, 'state':'failed', 'caller':'codex', 'provider':'claude', 'harness':summary}))
        result = queue.result(job_id)
        self.assertEqual(result['error'], 'model_unavailable')
        self.assertEqual(result['model_rejection'], receipt['model_rejection'])
        message = json.loads(fixture['stdout'])['result']
        self.assertNotIn(message, json.dumps(result))
        local_queue = mock.Mock(); local_queue.backend_id = 'test'; local_queue.allowed_task_types = set()
        tools = mcp.build_tools('codex', mock.Mock(), local_queue, mock.Mock(), execution=queue)
        for name in ('execution_result', 'review_result'):
            surfaced = tools[name]['handler']({'job_id':job_id})
            self.assertEqual(surfaced['error'], 'model_unavailable')
            self.assertEqual(surfaced['model_rejection'], receipt['model_rejection'])
            self.assertNotIn(message, json.dumps(surfaced))
        self.assertNotIn(message, json.dumps(audit._queue_report(str(queue.root))))

    def test_gemini_rejection_detection_and_queue_surface(self):
        from agent_bridge import drift, model_rejection
        positive_plain = (
            'Error: invalid model selection (--model "gemini-9-bad" --effort ""): '
            'model gemini-9-bad is not recognized as a known model or custom model in settings'
        )
        positive_json = json.dumps({
            'event': 'result',
            'result': {'status': 'ERROR', 'num_turns': 0, 'usage': {'output_tokens': 0}, 'error': positive_plain},
        })
        for out, err in (
            (positive_plain, ''),
            ('', positive_plain),
            (positive_json, ''),
            ('invalid model selection: model gemini-9-bad is not recognized as a known model.', '',),
            ('invalid model selection: (gemini-9-bad) is not recognized as a known model', '',),
        ):
            self.assertEqual(
                model_rejection.gemini(out, err, 1, 'gemini-9-bad'),
                {'provider': 'gemini', 'model': 'gemini-9-bad', 'code': 'model_not_found'},
            )
        negatives = [
            (positive_plain, '', 0, 'gemini-9-bad'),
            (positive_plain, '', 1, 'other-model'),
            ('invalid model selection (--model "gemini-4-neon-high" --effort ""): model gemini-4-neon-high is not recognized as a known model', '', 1, 'gemini-4-neon'),
            ('invalid model selection (--model "gemini-4-hydrogen-low" --effort "high"): --model gemini-4-hydrogen-low conflicts with --effort=high', '', 1, 'gemini-4-hydrogen-low'),
            ('invalid model selection (--model "gemini-pro-orchestrator" --effort "medium"): --effort is not supported for model "gemini-pro-orchestrator"', '', 1, 'gemini-pro-orchestrator'),
            (json.dumps({'event': 'step_update', 'step_update': {'text': 'hi'}}) + '\n' + positive_json, '', 1, 'gemini-9-bad'),
            (json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'num_turns': 1, 'error': positive_plain}}), '', 1, 'gemini-9-bad'),
            (json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'num_turns': 0, 'usage': {'output_tokens': 5}, 'error': positive_plain}}), '', 1, 'gemini-9-bad'),
        ]
        for out, err, rc, model in negatives:
            with self.subTest(out=out[:40], rc=rc, model=model):
                self.assertIsNone(model_rejection.gemini(out, err, rc, model))

        state = self.root / 'gem-state'
        rejection = {'provider': 'gemini', 'model': 'gemini-neon', 'code': 'model_not_found'}
        with mock.patch.dict(os.environ, {'AGENT_BRIDGE_STATE_ROOT': str(state)}):
            memory.record(rejection)
        catalog = drift._parse_gemini_models_output(
            'gemini-4-neon-high\tGemini Neon (High)\n'
            'gemini-4-neon-medium\tGemini Neon (Medium)\n'
        )
        queue = eq.ExecutionQueue(
            self.root / 'gem-queue', None, model_reserved=lambda x: None,
            state_root=str(state), home=str(self.home), model_catalog=lambda p: catalog,
        )
        with self.assertRaises(eq.ExecutionAdmissionError) as caught:
            queue.submit(
                caller='codex', provider='gemini', repo=str(self.repo), brief=str(self.brief),
                base='HEAD', classification='synthetic', model='gemini-neon', effort='high',
                item_id='ig', stage='sg', owner_id='og', stage_revision=1,
            )
        self.assertEqual(str(caught.exception), 'model_unavailable')
        self.assertEqual(caught.exception.suggested_model, 'gemini-4-neon-high')

        job_id = '55555555555545558555555555555555'
        job = queue.root / job_id
        job.mkdir()
        (job / 'request.json').write_text(json.dumps({'effort': 'high', 'provider': 'gemini'}))
        (job / 'receipt.json').write_text(json.dumps({
            'job_id': job_id, 'state': 'failed', 'caller': 'codex', 'provider': 'gemini',
            'harness': {'error': 'ModelUnavailable', 'model_rejection': rejection},
        }))
        surfaced = queue.result(job_id)
        self.assertEqual(surfaced['error'], 'model_unavailable')
        self.assertEqual(surfaced['model_rejection'], rejection)
        self.assertEqual(surfaced['suggested_model'], 'gemini-4-neon-high')

        # A catalog-listed model that was recorded in rejection memory is blocked at admission.
        with mock.patch.dict(os.environ, {'AGENT_BRIDGE_STATE_ROOT': str(state)}):
            memory.record({'provider': 'gemini', 'model': 'gemini-4-neon-medium', 'code': 'model_not_found'})
        with self.assertRaises(eq.ExecutionAdmissionError) as blocked:
            queue.submit(
                caller='codex', provider='gemini', repo=str(self.repo), brief=str(self.brief),
                base='HEAD', classification='synthetic', model='gemini-4-neon-medium', effort='medium',
                item_id='ig2', stage='sg', owner_id='og', stage_revision=1,
            )
        self.assertEqual(str(blocked.exception), 'model_unavailable')


if __name__ == '__main__':
    unittest.main()
