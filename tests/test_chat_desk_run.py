from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

if __package__:
    from .test_chat_desk_store import DeskTest
else:
    from test_chat_desk_store import DeskTest
from agent_bridge.chat.adapters import DeskAdapter
from agent_bridge.chat.desk_rules import choose_lead, revise_prompt
from agent_bridge.chat.desk_run import DeskRunner
from agent_bridge.store import sha256_text


def answer(*entries, status='answer', summary='A guide', questions=()):
    return {'status': status, 'summary': summary, 'analysis': entries, 'questions': questions}


class Adapter:
    def __init__(self, *answers, state='ready'):
        self.answers = list(answers)
        self.state = state
        self.prompts = []
        self.jobs = {}
        self.on_ask = lambda: None
        self.polled = threading.Event()
        self.pending = False

    def status(self):
        return {'state': self.state, 'detail': 'The tool cannot reply.', 'next_step': 'Check setup.'}

    def ask(self, prompt):
        self.prompts.append(prompt)
        self.on_ask()
        response = self.answers.pop(0)
        if response is None:
            return {'ok': False}
        job = str(len(self.prompts))
        self.jobs[job] = {'ok': True, 'job_id': job, 'peer_response': response,
                          'provenance': {'prompt_sha256': sha256_text(prompt)}}
        return {'ok': True, 'job_id': job}

    def poll(self, job_id):
        self.polled.set()
        return {'ok': True, 'status': 'running' if self.pending else 'complete'}

    def read(self, job_id):
        return self.jobs[job_id]


class LeadTests(unittest.TestCase):
    def test_word_rules_and_override(self):
        for word in ('code', 'script', 'bug', 'function', 'python', 'javascript', 'sql', 'regex',
                     'refactor', 'api', 'unit test', 'stack trace'):
            self.assertEqual(choose_lead('Write a ' + word.upper()), ('codex', 'because this is code'))
        for word in ('write', 'draft', 'rewrite', 'edit', 'email', 'letter', 'post', 'article',
                     'newsletter', 'guide', 'blog', 'summary', 'summarize', 'opening'):
            self.assertEqual(choose_lead(word, 'codex'), ('claude', 'because this is writing'))
        self.assertEqual(choose_lead('Decode this posting'), ('claude', 'because it is your usual lead'))
        self.assertEqual(choose_lead('Write code', choice='claude'), ('claude', 'because you chose it'))


class RunnerTests(DeskTest):
    def runner(self, claude, codex, *, consent=True):
        if consent:
            self.store.allow_tools('my_work', ['claude', 'codex'])
        runner = DeskRunner(self.store, {'claude': claude, 'codex': codex})
        self.addCleanup(runner.close)
        return runner

    def start(self, runner, item=None, **kwargs):
        item = item or self.store.create_request('Write a guide')
        started = runner.start(item['id'], item['rev'], **kwargs)
        self.assertEqual(started['status'], 'running')
        run = runner.wait(started['run_id'], 30)
        self.assertNotEqual(run['status'], 'running')
        return item, run

    def test_consent_includes_fallback(self):
        claude, codex = Adapter(), Adapter(state='signed_out')
        runner = self.runner(claude, codex, consent=False)
        item = self.store.create_request('Write a guide')
        result = runner.start(item['id'], item['rev'])
        self.assertEqual(result, {'status': 'needs_ok', 'tools': [
            {'tool': 'claude', 'company': 'Anthropic'}, {'tool': 'codex', 'company': 'OpenAI'}]})
        self.store.allow_tools('my_work', ['claude'])
        self.assertEqual(runner.start(item['id'], item['rev']), result)
        self.assertEqual(claude.prompts + codex.prompts, [])

    def test_private_workspace_private_item_and_unsorted(self):
        claude, codex = Adapter(), Adapter()
        runner = self.runner(claude, codex)
        incoming = self.receive()
        private = self.store.create_request('Draft something')
        private = self.store.keep_private(private['id'], private['rev'], True)
        for item, kind in [(incoming, 'review'), (private, 'request')]:
            self.assertEqual(runner.start(item['id'], item['rev'], kind=kind)['status'], 'blocked')
        self.store.set_workspace_private('my_work', True)
        item = self.store.create_request('Write a guide')
        self.assertEqual(runner.start(item['id'], item['rev'])['status'], 'blocked')
        self.assertEqual(claude.prompts + codex.prompts, [])

    def test_keep_private_between_write_and_review(self):
        claude, codex = Adapter(answer('First draft')), Adapter()
        runner = self.runner(claude, codex)
        item = self.store.create_request('Write a guide')

        def mark_private():
            latest = self.store.item(item['id'])
            self.store.keep_private(latest['id'], latest['rev'], True)

        claude.on_ask = mark_private
        _, run = self.start(runner, item)
        self.assertFalse(codex.prompts)
        self.assertIn('Not reviewed', run['message'])
        self.assertEqual(self.store.item(item['id'])['working_text'], 'First draft')

    def test_fallback_when_lead_offline_or_fails(self):
        for claude in (Adapter(state='signed_out'), Adapter(None)):
            with self.subTest(state=claude.state):
                codex = Adapter(answer('Fallback draft'))
                _, run = self.start(self.runner(claude, codex))
                self.assertEqual(run['lead'], 'codex')
                self.assertIn('Codex wrote', run['message'])
                self.assertIn('Not reviewed', run['message'])
                self.assertEqual([c['tool'] for c in self.store.weighed_in(run['id'])], ['codex'])

    def test_story_note_is_used_preview_matches_and_revision_is_saved(self):
        story = 'I once built a cabin by hand.'
        note = json.dumps({'quote': story, 'problem': 'Unsupported story', 'fix': 'Remove it'})
        used = json.dumps({'note': 1, 'used': True, 'reason': 'Removed the story'})
        claude, codex = Adapter(answer(story, 'Start here.'), answer(used, 'Start here.')), Adapter(answer(note))
        runner = self.runner(claude, codex)
        preview = runner.preview('Write a guide')
        item, run = self.start(runner)
        self.assertEqual(self.store.item(item['id'])['working_text'], 'Start here.')
        [write, review, revise] = self.store.weighed_in(run['id'])
        self.assertEqual(write['prompt'], preview)
        self.assertEqual(write['prompt'], claude.prompts[0])
        self.assertEqual(review['prompt'], codex.prompts[0])
        self.assertEqual(revise['prompt'], claude.prompts[1])
        self.assertEqual(review['version_read'], write['result_version'])
        [record] = self.store.notes(run['id'])
        self.assertEqual((record['quote'], record['used'], record['reason']),
                         (story, 1, 'Removed the story'))

    def test_missing_note_requires_finish_and_retries_only_revision(self):
        note = json.dumps({'quote': 'Draft', 'problem': 'Too short', 'fix': 'Expand'})
        used = json.dumps({'note': 1, 'used': False, 'reason': 'The short draft is intentional.'})
        claude, codex = Adapter(answer('Draft'), answer('Broken'), answer(used, 'Done')), Adapter(answer(note))
        runner = self.runner(claude, codex)
        item, run = self.start(runner)
        self.assertEqual(run['status'], 'needs_finish')
        current = self.store.item(item['id'])
        self.assertEqual(current['working_text'], 'Draft')
        self.assertIsNone(self.store.notes(run['id'])[0]['used'])
        attempt = runner.finish(run['id'], current['rev'])
        self.assertEqual(runner.wait(attempt['run_id'], 30)['status'], 'done')
        self.assertEqual(self.store.item(item['id'])['working_text'], 'Done')
        self.assertEqual((len(claude.prompts), len(codex.prompts)), (3, 1))

    def test_no_notes_skips_revision(self):
        claude, codex = Adapter(answer('Draft')), Adapter(answer())
        _, run = self.start(self.runner(claude, codex))
        self.assertEqual(run['message'], 'Codex reviewed it and had no notes.')
        self.assertEqual(len(claude.prompts), 1)

    def test_nothing_ready_keeps_request_and_next_step(self):
        offline = Adapter(state='signed_out')
        item, run = self.start(self.runner(offline, offline))
        self.assertEqual(run['status'], 'failed')
        self.assertIn('Check setup.', run['message'])
        self.assertEqual(self.store.item(item['id'])['request'], 'Write a guide')
        self.assertEqual(offline.prompts, [])

    def test_incoming_review_uses_working_text_and_lead_only_revises(self):
        claude, codex = Adapter(answer('{"note": 1, "used": true, "reason": "Fixed"}', 'Final')), Adapter(answer('Raw note'))
        runner = self.runner(claude, codex)
        incoming = self.receive()
        moved = self.store.move(incoming['id'], incoming['rev'], 'my_work')
        preview = runner.preview(moved, kind='review')
        item, run = self.start(runner, moved, kind='review')
        self.assertEqual(preview, codex.prompts[0])
        self.assertIn('unsupported', codex.prompts[0])
        self.assertEqual([c['role'] for c in self.store.weighed_in(run['id'])], ['review', 'revise'])
        self.assertEqual(self.store.item(item['id'])['working_text'], 'Final')

    def test_changes_sends_current_draft_and_instructions(self):
        claude, codex = Adapter(answer('Updated')), Adapter(answer())
        runner = self.runner(claude, codex)
        item = self.store.create_request('Write a guide')
        item = self.store.edit(item['id'], item['rev'], 'My current draft')
        self.start(runner, item, kind='changes', instructions='Make it shorter')
        self.assertIn('My current draft', claude.prompts[0])
        self.assertIn('Make it shorter', claude.prompts[0])
        self.assertEqual(self.store.decisions(item['id'])[0]['choice'], 'changes_requested')

    def test_running_work_leaves_later_and_backlog(self):
        claude, codex = Adapter(answer('Final')), Adapter(answer())
        runner = self.runner(claude, codex)
        backlog = self.store.add_workspace(name='Queue', backlog=True)['id']
        self.store.allow_tools(backlog, ['claude', 'codex'])
        item = self.store.create_request('Write a guide', workspace=backlog)
        item = self.store.later(item['id'], item['rev'], (date.today() + timedelta(days=2)).isoformat())
        with patch.object(runner, '_launch', return_value={'status': 'running', 'run_id': 1}):
            runner.start(item['id'], item['rev'])
        item = self.store.item(item['id'])
        self.assertEqual((item['section'], item['later_until']), ('working', None))

    def test_revision_leaves_room_for_every_note(self):
        note = {'quote': '', 'problem': 'Problem', 'fix': 'Fix'}
        for count, entries in ((2, 30), (16, 24)):
            prompt = revise_prompt('Request', 'Draft', [{**note, 'number': n} for n in range(count)])
            self.assertIn(f'at most {entries} entries', prompt)

    def test_changes_keep_the_writer_the_person_picked(self):
        claude, codex = Adapter(answer()), Adapter(answer('First'), answer('Shorter'))
        runner = self.runner(claude, codex)
        item, _ = self.start(runner, self.store.create_request('Write a guide'), choice='codex')
        item = self.store.item(item['id'])
        _, run = self.start(runner, item, kind='changes', instructions='Make it shorter')
        self.assertEqual((run['lead'], run['lead_reason']), ('codex', 'because you chose it'))

    def test_changes_can_be_asked_for_after_approval(self):
        claude, codex = Adapter(answer('Updated')), Adapter(answer())
        runner = self.runner(claude, codex)
        item = self.store.create_request('Write a guide')
        item = self.store.edit(item['id'], item['rev'], 'My draft')
        item = self.store.decide(item['id'], item['rev'], 'approved')
        with self.assertRaisesRegex(ValueError, 'already handled'):
            runner.start(item['id'], item['rev'])
        self.start(runner, item, kind='changes', instructions='Make it shorter')
        latest = self.store.item(item['id'])
        self.assertEqual((latest['status'], latest['working_text']), ('needs_you', 'Updated'))

    def test_draft_with_long_blocks_is_kept(self):
        block = 'x' * 3900
        claude, codex = Adapter(answer(*[block] * 35)), Adapter(answer())
        item, run = self.start(self.runner(claude, codex))
        self.assertEqual(run['status'], 'done')
        self.assertEqual(self.store.item(item['id'])['working_text'], '\n\n'.join([block] * 35))

    def test_provenance_mismatch_is_excluded(self):
        claude, codex = Adapter(answer('Draft')), Adapter(answer())
        codex.read = lambda job: {'ok': True, 'peer_response': answer(), 'provenance': {'prompt_sha256': 'wrong'}}
        _, run = self.start(self.runner(claude, codex))
        self.assertEqual([c['tool'] for c in self.store.weighed_in(run['id'])], ['claude'])
        self.assertIn('Not reviewed', run['message'])

    def test_oversize_prompt_is_never_sent_or_cut(self):
        with patch('agent_bridge.config.load') as load, patch('agent_bridge.broker.start') as ask:
            load.return_value.prompt_budget.return_value = 10
            _, run = self.start(self.runner(DeskAdapter('claude'), DeskAdapter('codex')))
        ask.assert_not_called()
        self.assertEqual(run['message'], 'This is too long to send. Shorten it and try again.')

    def test_context_questions_and_refusal_do_not_trigger_fallback(self):
        for response, message in [
            (answer(status='needs_context', questions=['Who is this for?']),
             'Claude needs to know something first\nWho is this for?'),
            (answer(status='refusal', summary='I cannot answer this request.'), 'I cannot answer this request.'),
        ]:
            codex = Adapter()
            _, run = self.start(self.runner(Adapter(response), codex))
            self.assertEqual((run['status'], run['message']), ('failed', message))
            self.assertFalse(codex.prompts)

    def test_finish_resends_only_revision_after_the_lead_was_unavailable(self):
        note = '{"quote":"Draft","problem":"Brief","fix":"Expand"}'
        used = '{"note":1,"used":true,"reason":"Expanded"}'
        claude, codex = Adapter(answer('Draft'), answer(used, 'Final')), Adapter(answer(note))
        codex.on_ask = lambda: setattr(claude, 'state', 'signed_out')
        runner = self.runner(claude, codex)
        item, run = self.start(runner)
        self.assertEqual(run['status'], 'needs_finish')
        claude.state = 'ready'
        current = self.store.item(item['id'])
        preview = runner.preview(current, run_id=run['id'])
        runner.finish(run['id'], current['rev'])
        self.assertEqual(runner.wait(run['id'], 30)['status'], 'done')
        self.assertEqual(claude.prompts[-1], preview)
        self.assertEqual(len(codex.prompts), 1)

    def test_restart_reuses_the_fallback_writers_finished_job(self):
        claude, codex = Adapter(answer()), Adapter(answer('Fallback draft'))
        claude.state, codex.pending = 'signed_out', True
        runner = self.runner(claude, codex)
        item = self.store.create_request('Write a guide')
        started = runner.start(item['id'], item['rev'])
        self.assertTrue(codex.polled.wait(30))
        runner.close()
        runner.wait(started['run_id'], 30)
        claude.state, codex.pending = 'ready', False
        restarted = self.runner(claude, codex)
        restarted.try_again(started['run_id'], self.store.item(item['id'])['rev'])
        run = restarted.wait(started['run_id'], 30)
        self.assertEqual((run['status'], run['lead']), ('done', 'codex'))
        self.assertEqual(self.store.item(item['id'])['working_text'], 'Fallback draft')
        self.assertEqual(len(codex.prompts), 1)
        self.assertEqual([c['role'] for c in self.store.contributions(run['id']) if c['tool'] == 'claude'], ['review'])

    def test_restart_reuses_finished_bridge_review_and_preserves_persons_edit(self):
        note = '{"quote":"Draft","problem":"Brief","fix":"Expand"}'
        used = '{"note":1,"used":true,"reason":"Expanded"}'
        claude, codex = Adapter(answer('Draft'), answer(used, 'Final')), Adapter(answer(note))
        codex.pending = True
        runner = self.runner(claude, codex)
        item = self.store.create_request('Write a guide')
        started = runner.start(item['id'], item['rev'])
        self.assertTrue(codex.polled.wait(30))
        runner.close()
        runner.wait(started['run_id'], 30)
        codex.pending = False
        restarted = self.runner(claude, codex)
        run = self.store.run(started['run_id'])
        self.assertEqual((run['status'], run['message']), ('interrupted', 'Interrupted. Try again.'))
        self.assertEqual([len(claude.prompts), len(codex.prompts)], [1, 1])
        item = self.store.item(item['id'])
        self.assertEqual(item['status'], 'needs_you')
        self.assertEqual(item['working_text'], 'Draft')
        edited = self.store.edit(item['id'], item['rev'], 'My own text')
        restarted.try_again(run['id'], edited['rev'])
        self.assertEqual(restarted.wait(run['id'], 30)['status'], 'done')
        self.assertEqual([len(claude.prompts), len(codex.prompts)], [2, 1])
        latest = self.store.item(item['id'])
        self.assertEqual(latest['working_text'], 'My own text')
        self.assertEqual(latest['pending_version'], self.store.versions(item['id'])[-1]['id'])


class WorkspaceSelectionTests(unittest.TestCase):
    def test_private_words_win_and_no_match_uses_last_or_main(self):
        from agent_bridge.chat.desk_rules import choose_workspace
        from agent_bridge.chat.desk_store import DeskStore
        with tempfile.TemporaryDirectory() as directory:
            store = DeskStore(Path(directory) / 'desk.sqlite')
            public = store.add_workspace(name='Drafts', words=['sample'])
            private = store.add_workspace(name='Notes', words=['Secret topic'], private=True)
            workspaces = store.workspaces()
            for text, last, wanted, reason in (
                ('Drafts and a SECRET TOPIC', None, private['id'], 'because you wrote "SECRET TOPIC"'),
                ('Drafts and sample', None, public['id'], 'because you wrote "Drafts"'),
                ('samples and Unsorted', private['id'], private['id'], 'because you used it last'),
                ('My work and Unsorted', 'unsorted', 'my_work', 'because it is your main workspace'),
            ):
                with self.subTest(text=text):
                    workspace, why = choose_workspace(text, workspaces, last)
                    self.assertEqual((workspace['id'], why), (wanted, reason))


class GeminiRunTests(DeskTest):
    def test_gemini_can_lead_review_revise_and_take_over(self):
        note = json.dumps({'quote': 'Draft', 'problem': 'Too broad', 'fix': 'Narrow it'})
        response = json.dumps({'note': 1, 'used': True, 'reason': 'Narrowed it'})
        for lead, claude, codex, gemini, roles in (
            ('gemini', Adapter(answer(note)), Adapter(answer()), Adapter(answer('Draft'), answer(response, 'Final')),
             ['write', 'revise']),
            ('claude', Adapter(answer('Draft')), Adapter(answer()), Adapter(answer()), ['review']),
            ('claude', Adapter(state='failed'), Adapter(answer(), state='failed'), Adapter(answer('Draft')),
             ['write']),
        ):
            with self.subTest(lead=lead, roles=roles):
                runner = DeskRunner(self.store, dict(claude=claude, codex=codex, gemini=gemini))
                self.addCleanup(runner.close)
                item = self.store.create_request('Write a draft')
                consent = runner.start(item['id'], item['rev'], choice=lead)
                self.assertEqual(consent['tools'][-1], {'tool': 'gemini', 'company': 'Google'})
                self.store.allow_tools('my_work', runner.adapters)
                running = runner.start(item['id'], item['rev'], choice=lead)
                self.assertEqual(runner.wait(running['run_id'], 10)['status'], 'done')
                steps = self.store.contributions(running['run_id'])
                self.assertEqual([row['role'] for row in steps if row['tool'] == 'gemini'], roles)
                if roles == ['write', 'revise']:
                    self.assertEqual({row['tool'] for row in steps if row['role'] == 'review'}, {'claude', 'codex'})
                    self.assertEqual(self.store.item(item['id'])['working_text'], 'Final')
                with self.store.db(write=True) as db:
                    db.execute("UPDATE workspaces SET ok_tools='[]' WHERE id='my_work'")
