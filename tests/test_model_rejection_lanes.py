import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_bridge.execution import codex_task, codex_review, claude_task
import building_host  # noqa: E402

setUpModule = building_host.available

FIXTURES = Path(__file__).parent / 'fixtures' / 'model_rejection'


class LaneRejectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.repo = self.root / 'repo'; self.repo.mkdir()
        (self.repo / '.git').mkdir()
        self.brief = self.root / 'brief'; self.brief.write_text('brief')
        self.exe = self.root / 'cli'; self.exe.write_text('fake'); self.exe.chmod(0o700)
        self.home = self.root / 'home'; self.home.mkdir()
        self.env = mock.patch.dict(os.environ, {'HOME': str(self.home), 'USERPROFILE': str(self.home), 'AGENT_BRIDGE_NO_DESKTOP_ALERTS': '1'})
        self.env.start(); self.addCleanup(self.env.stop)
        self.backend = SimpleNamespace(name='test', denies_network=True, confines_reads=True, confines_writes=True)
        self.admission = SimpleNamespace(exec_path=self.exe, check_reported_version=lambda v: None, receipt=lambda: {})

    def fixture(self, provider):
        return json.loads((FIXTURES / (provider + '-fake-model-' + ('exec' if provider == 'codex' else 'print') + '.json')).read_text())

    def run_lane(self, lane, stream, rc, model, cli=False):
        mod = claude_task if lane == 'claude' else codex_task
        root = self.root / ('jobs-' + str(len(list(self.root.glob('jobs-*')))))
        response = SimpleNamespace(returncode=rc, stdout=stream.encode(), stderr=b'private stderr')
        generations = []
        def run(argv, **kwargs):
            if '--version' in argv:
                return SimpleNamespace(returncode=0, stdout=b'fake version', stderr=b'')
            if kwargs.get("input_bytes") is not None:
                generations.append(argv)
            return response
        def git(repo, *args, **kwargs):
            if args[:2] == ('worktree', 'add'):
                tree = Path(args[3]); tree.mkdir(); (tree / '.git').write_text('marker')
            return 'base'
        with contextlib.ExitStack() as stack:
            def patch(obj, name, **kw): stack.enter_context(mock.patch.object(obj, name, **kw))
            patch(mod, '_run', side_effect=run)
            patch(mod, '_auth', return_value={})
            patch(mod, '_release_send', return_value=None)
            patch(mod, '_git', side_effect=git)
            patch(mod, '_source_state', return_value={})
            patch(mod, '_require_confinement', return_value=self.backend)
            patch(mod, '_remove', return_value=True)
            if lane != 'claude':
                patch(codex_task.codex_promotion, 'admit', return_value=contextlib.nullcontext(self.admission))
                patch(codex_task, '_assert_no_ancestor_contamination', return_value=None)
                patch(codex_task.preflight, 'assert_peer_home_has_no_config', return_value=None)
                patch(codex_task.preflight, 'peer_home_inventory', return_value={})
            if lane == 'claude':
                patch(mod, '_checked_config_dir', return_value=self.home)
                patch(mod, '_fenced_generation', side_effect=lambda argv, job, gen, config, env, backend: (argv, env, {}))
                call = lambda: mod.run_task(brief=self.brief, repo=self.repo, task_root=root, claude_bin=self.exe, classification='synthetic', model=model, effort='high', verify_argv=[['git', 'status']])
            elif lane == 'codex':
                call = lambda: mod.run_task(brief=self.brief, repo=self.repo, task_root=root, codex_bin=self.exe, codex_home=self.home / 'codex', classification='synthetic', model=model, reasoning_effort='high', verify_argv=[['git', 'status']])
            else:
                review = dict(base='base', head='head', merge_base='base', tree='tree', paths=[], diff_sha256='0'*64, diff=b'')
                patch(codex_review, 'compute_range', return_value=review)
                patch(codex_review, '_git', return_value='')
                call = lambda: codex_review.run_review(brief=self.brief, repo=self.repo, base='base', classification='synthetic', author_provider='claude', model=model, codex_bin=self.exe, task_root=root, codex_home=self.home / 'codex')
            printed = None
            if cli:
                common = [str(self.brief), '--repo', str(self.repo), '--classification', 'synthetic', '--model', model]
                if lane == 'claude':
                    args = common + ['--task-root', str(root), '--claude-bin', str(self.exe), '--claude-config-dir', str(self.home), '--effort', 'high', '--verify-json', '["git", "status"]']
                    main = claude_task.main
                elif lane == 'codex':
                    args = common + ['--tasks-dir', str(root), '--codex-bin', str(self.exe), '--codex-home', str(self.home / 'codex'), '--verify-json', '["git", "status"]']
                    main = codex_task.main
                else:
                    args = ['run'] + common + ['--base', 'base', '--author-provider', 'claude', '--tasks-dir', str(root), '--codex-bin', str(self.exe), '--codex-home', str(self.home / 'codex')]
                    main = codex_review.main
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main(args), 1)
                printed = output.getvalue()
                result = None; error = None
            else:
                try:
                    result = call(); error = None
                except mod.TaskError as exc:
                    result = None; error = exc
            self.assertEqual(len(generations), 1)
            self.assertEqual(generations[0][generations[0].index('--model' if lane == 'claude' else '-m') + 1], model)
            receipts = list(root.glob('*/receipt.json'))
            self.assertEqual(len(receipts), 1)
            receipt = json.loads(receipts[0].read_text())
            self.assertEqual((receipts[0].parent / (provider_file := ('claude.stdout' if lane == 'claude' else 'codex.stdout'))).read_bytes(), stream.encode())
            self.assertEqual((receipts[0].parent / provider_file.replace('stdout', 'stderr')).read_bytes(), b'private stderr')
            return receipt, error, printed

    def test_positive_and_negative_fixtures(self):
        for lane in ('codex', 'review', 'claude'):
            provider = 'claude' if lane == 'claude' else 'codex'
            fixture = self.fixture(provider); original = fixture['argv_tail'][-1 if provider == 'claude' else -2]
            model = original; stream = fixture['stdout']
            with self.subTest(lane=lane, variant='positive'):
                receipt, error, _ = self.run_lane(lane, stream, 1, model)
                self.assertEqual(receipt['status'], 'failed')
                self.assertEqual(receipt['error'], 'ModelUnavailable')
                self.assertEqual(receipt['model_rejection'], dict(provider=provider, model=model, code='model_not_found'))
                self.assertEqual(receipt['error_detail'], 'The requested model is unavailable.')
                self.assertEqual(str(error), receipt['error_detail'])
                message = json.loads(stream)['result'] if provider == 'claude' else json.loads(json.loads(stream.splitlines()[-1])['error']['message'])['error']['message']
                self.assertNotIn(message, json.dumps(receipt)); self.assertNotIn(message, str(error))
                _, _, printed = self.run_lane(lane, stream, 1, model, cli=True)
                self.assertEqual(json.loads(printed)['error'], 'ModelUnavailable')
                self.assertNotIn(message, printed)
            if provider == 'codex':
                variants = [(stream.replace('model_not_found', 'rate_limit_exceeded'), 1), (stream.replace('400', '401'), 1), (stream.replace(model, 'other-model'), 1), ('not json', 1), (stream, 0)]
                for kind in ('agent_message', 'command_execution'):
                    variants.append((json.dumps({'type':'item.completed','item':{'type':kind}}) + '\n' + stream, 1))
            else:
                obj = json.loads(stream); variants = [('not json', 1), (stream, 0)]
                for key, value in [('api_error_status', 401), ('api_error_status', 429)]:
                    changed = copy.deepcopy(obj); changed[key] = value; variants.append((json.dumps(changed), 1))
                changed = copy.deepcopy(obj); changed['usage']['output_tokens'] = 1; variants.append((json.dumps(changed), 1))
            for i, (out, code) in enumerate(variants):
                with self.subTest(lane=lane, variant=i):
                    receipt, error, _ = self.run_lane(lane, out, code, model)
                    self.assertNotIn('model_rejection', receipt)
                    self.assertNotEqual(receipt.get('error'), 'ModelUnavailable')
                    if error is not None:
                        self.assertEqual(receipt['error_detail'], str(error))
                        if provider == 'codex':
                            _, errors, _ = codex_task._parse_events(out.encode())
                            if lane == 'review' and (code or errors): expected = codex_task._with_error_detail('Codex review failed', errors)
                            elif lane == 'codex' and (code or any(e.get('type') == 'turn.failed' for e in codex_task._parse_events(out.encode())[2])): expected = codex_task._with_error_detail(f'Codex exited with status {code}', errors)
                            else: continue
                        elif code: expected = claude_task._with_result_detail(f'Claude exited with status {code}', out.encode())
                        else: expected = claude_task._with_result_detail('Claude output failed success contract', out.encode())
                        self.assertEqual(str(error), expected)
