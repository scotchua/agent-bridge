from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

if __package__:
    from .test_chat_desk_store import DeskTest
else:
    from test_chat_desk_store import DeskTest
from agent_bridge.chat import desk_live


NOW = 2_000_000_000
MARKER = 'message-text-marker'


def line(record):
    return json.dumps(record) + '\n'


class LiveTests(DeskTest):
    def setUp(self):
        super().setUp()
        self.home = self.root.parent.parent
        self.claude = self.home / '.claude'
        self.codex = self.home / '.codex'
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME'):
            os.environ.pop(name, None)

    def file(self, path, text, age=0):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        os.utime(path, (NOW - age, NOW - age))
        return path

    def claude_file(self, name, text, age=0):
        return self.file(self.claude / 'projects' / 'example' / (name + '.jsonl'), text, age)

    def codex_file(self, name, text, age=0):
        return self.file(self.codex / 'sessions' / 'one' / 'two' / ('rollout-' + name + '.jsonl'), text, age)

    def test_claude_titles_states_bad_lines_and_tail(self):
        def user(content):
            return line({'type': 'user', 'message': {'content': content}})
        def assistant(**message):
            return line({'type': 'assistant', 'message': message})
        title = line({'type': 'custom-title', 'customTitle': ' A\x00' + 'x' * 250})
        ai_title = line({'type': 'ai-title', 'aiTitle': 'Question'})
        self.claude_file('huge', user(MARKER) + ('x' * 410_000) + '\n' + title + ai_title
                         + assistant(stop_reason='end_turn') + '{"type":"user"', 1)
        self.claude_file('question', ai_title + assistant(content=[{'type': 'tool_use', 'name': 'AskUserQuestion'}]), 2)
        self.claude_file('interrupted', user('[Request interrupted by user: ' + MARKER), 3)
        self.claude_file('active', assistant(content=[{'type': 'tool_use', 'name': 'ExitPlanMode'}]) + user(MARKER)
                         + line({'type': 'assistant', 'isSidechain': True, 'message': {'stop_reason': 'end_turn'}}), 4)
        self.claude_file('quiet', user(MARKER), 1201)
        self.claude_file('sdk', line({'entrypoint': 'sdk-helper'}) + user(MARKER))
        self.claude_file('old', user(MARKER), 86401)
        self.claude_file('damaged', '{invalid}\n')
        self.file(self.claude / 'projects/example/folder/nested.jsonl', user(MARKER))
        result = desk_live.sessions(self.home, NOW, None)
        self.assertEqual(result['tools'], {'claude': {'state': 'ok'}, 'codex': {'state': 'none'}})
        self.assertEqual([row['state'] for row in result['rows']],
                         ['your_turn', 'your_turn', 'your_turn', 'working', 'quiet'])
        self.assertEqual(result['rows'][0]['title'], ' A' + 'x' * 198)
        self.assertEqual(result['rows'][1]['title'], 'Question')
        self.assertEqual(result['rows'][2]['title'], 'Untitled session')
        self.assertNotIn(MARKER, json.dumps(result))

    def test_codex_states_titles_sources_and_unreadable(self):
        def meta(name, source='cli'):
            return line({'type': 'session_meta', 'payload': {'id': name, 'source': source}})
        def event(kind):
            return line({'type': 'event_msg', 'payload': {'type': kind, 'message': MARKER}})
        self.file(self.codex / 'session_index.jsonl', line({'id': 'two', 'thread_name': 'Old'}) +
                  line({'id': 'two', 'thread_name': 'Latest'}) + '{"id":"two"')
        self.codex_file('one', meta('one') + event('task_complete') + event('task_started'))
        self.codex_file('two', meta('two') + event('task_started') + event('turn_aborted'), 1)
        self.codex_file('three', meta('three') + event('task_complete'), 2)
        self.codex_file('quiet', meta('quiet') + event('other'), 1300)
        for index, source in enumerate(('mcp', 'exec', {'helper': True})):
            self.codex_file(str(index), meta(str(index), source) + event('task_started'))
        self.codex_file('bad', '{}\n')
        self.claude_file('unknown', line({'type': 'unknown', 'message': MARKER}))
        result = desk_live.sessions(self.home, NOW, None)
        self.assertEqual(result['tools'], {'claude': {'state': 'unreadable'}, 'codex': {'state': 'ok'}})
        self.assertEqual([row['state'] for row in result['rows']], ['working', 'your_turn', 'your_turn', 'quiet'])
        self.assertEqual(result['rows'][1]['title'], 'Latest')
        self.assertNotIn(MARKER, json.dumps(result))

    def test_cache_uses_stat_and_configured_home(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = self.file(root / 'projects/example/cache.jsonl', line({'type': 'user', 'message': {'content': 'Hello'}}))
            with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': directory}):
                self.assertEqual(len(desk_live.sessions(self.home, NOW, None)['rows']), 1)
                with patch.object(Path, 'open', side_effect=AssertionError('Reread unchanged file')):
                    self.assertEqual(desk_live.sessions(self.home, NOW + 1201, None)['rows'][0]['state'], 'quiet')
                self.file(path, line({'type': 'assistant', 'message': {'stop_reason': 'refusal'}}), 1)
                self.assertEqual(desk_live.sessions(self.home, NOW, None)['rows'][0]['state'], 'your_turn')

    def test_bridge_jobs_are_read_from_registry_without_mutation(self):
        from agent_bridge import config, registry
        raw = config.load().raw
        raw['state_root'] = str(self.home / 'bridge')
        cfg = config.Config(raw, 'made-up')
        for job, status, label in (('a', 'running', 'General'), ('b', 'running', 'review-desk'),
                                   ('c', 'complete', 'General'), ('d', 'queued', 'General')):
            registry.write_status(cfg, str(UUID(int=ord(job))), status, caller='claude', peer='codex', label=label,
                                  worker_pid=os.getpid(), updated_at=datetime.fromtimestamp(NOW, timezone.utc).isoformat())
        root = Path(cfg.state_root)
        before = {p: p.stat().st_mtime_ns for p in root.rglob('*')}
        rows = desk_live.sessions(self.home, NOW, cfg)['rows']
        self.assertEqual([(r['tool'], r['title'], r['kind'], r['state']) for r in rows],
                         [('codex', 'Answering a question from Claude', 'bridge', 'working')])
        self.assertEqual(desk_live.sessions(self.home, NOW + 1200, cfg)['rows'][0]['state'], 'quiet')
        self.assertEqual({p: p.stat().st_mtime_ns for p in root.rglob('*')}, before)

    def test_working_now_reads_newest_200_files(self):
        for n in range(201):
            self.claude_file(str(n), line({'type': 'custom-title', 'customTitle': f'Session {n}'}), n)
        result = desk_live.sessions(self.home, NOW, None)
        self.assertEqual(len(result['rows']), 200)
        self.assertEqual(result['rows'][-1]['title'], 'Session 199')
        self.assertTrue(all(row['kind'] == 'session' for row in result['rows']))

    def test_a_session_written_during_the_check_still_shows(self):
        self.claude_file('busy', line({'type': 'ai-title', 'aiTitle': 'Busy'}), age=-1)
        self.assertEqual([row['title'] for row in desk_live.sessions(self.home, NOW, None)['rows']], ['Busy'])

    def test_long_claude_sessions_keep_an_early_title(self):
        title = line({'type': 'ai-title', 'aiTitle': 'Early title'})
        done = line({'type': 'assistant', 'message': {'stop_reason': 'end_turn'}})
        self.claude_file('long', title + ('x' * 410_000) + '\n' + done)
        self.claude_file('image', title + done + line({'type': 'user', 'message': {'content': 'x' * 410_000}}), 1)
        result = desk_live.sessions(self.home, NOW, None)
        self.assertEqual(result['tools']['claude'], {'state': 'ok'})
        self.assertEqual([(row['title'], row['state']) for row in result['rows']],
                         [('Early title', 'your_turn'), ('Early title', 'working')])

    def test_a_file_locked_for_a_moment_is_read_again(self):
        self.file(self.codex / 'session_index.jsonl', line({'id': 'one', 'thread_name': 'Named'}))
        self.codex_file('one', line({'type': 'session_meta', 'payload': {'id': 'one', 'source': 'cli'}}))
        with patch.object(Path, 'open', side_effect=PermissionError):
            self.assertEqual(desk_live.sessions(self.home, NOW, None)['rows'], [])
        self.assertEqual([row['title'] for row in desk_live.sessions(self.home, NOW, None)['rows']], ['Named'])

    def test_only_complete_lines_are_read_from_a_long_codex_session(self):
        meta = line({'type': 'session_meta', 'payload': {'id': 'large', 'source': 'cli'}})
        started = line({'type': 'event_msg', 'payload': {'type': 'task_started'}})
        incomplete = '{"type":"event_msg","payload":{"type":"task_complete"}}'
        self.codex_file('large', meta + ('x' * 410_000) + '\n' + started + incomplete)
        [row] = desk_live.sessions(self.home, NOW, None)['rows']
        self.assertEqual((row['tool'], row['state']), ('codex', 'working'))

    def test_unreadable_codex_file_and_ignored_helper_are_distinct(self):
        unknown = self.codex_file('unknown', line({'type': 'unknown'}))
        self.assertEqual(desk_live.sessions(self.home, NOW, None)['tools']['codex']['state'], 'unreadable')
        unknown.unlink()
        self.codex_file('helper', line({'type': 'session_meta', 'payload': {'id': 'helper', 'source': 'exec'}}))
        result = desk_live.sessions(self.home, NOW, None)
        self.assertEqual(result['tools']['codex']['state'], 'ok')
        self.assertEqual(result['rows'], [])
