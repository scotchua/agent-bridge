import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from agent_bridge.rulebook import check, init


class RulebookStarterTests(unittest.TestCase):
    def test_init_and_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init.initialize(root)
            manifest = json.loads((root / 'reference/manifest.json').read_text())
            self.assertEqual(manifest['policy_root'], '..')
            for name, record in manifest['files'].items():
                raw = (root / name).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), record['sha256'])
                self.assertNotIn(b'/Users/', raw)
                self.assertNotIn(str(Path.home()).encode(), raw)
            with redirect_stdout(StringIO()):
                self.assertEqual(check.check(root), 0)
            with self.assertRaises(FileExistsError):
                init.initialize(root)

    def test_changed_file_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            init.initialize(root)
            (root / init.ALWAYS[0]).write_text('changed')
            with redirect_stdout(StringIO()):
                self.assertEqual(check.check(root), 1)

class RulebookBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'policy'
        self.receipts = Path(self.tmp.name) / 'receipts'
        init.initialize(self.root)

    def run_check(self, memory=None):
        output = StringIO()
        with redirect_stdout(output):
            result = check.check(self.root, memory, self.receipts)
        return result, output.getvalue()

    def test_historical_session_evidence(self):
        manifest_path = self.root / 'reference/manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['effective_at'] = '2025-01-01T00:00:00Z'
        prior = self.root.parent / 'prior.json'
        prior.write_text(json.dumps(manifest))
        manifest['effective_at'] = '2025-02-01T00:00:00Z'
        manifest_path.write_text(json.dumps(manifest))
        session = {'provider': 'CODEX', 'runtime': 'test', 'session_id': 'sample',
                   'started_at': '2025-01-15T00:00:00Z'}
        logs = self.root.parent / 'sessions.jsonl'
        logs.write_text(json.dumps(session) + '\n')
        evidence = self.root.parent / 'receipts.jsonl'
        evidence.write_text(json.dumps({**session, 'source': 'hook',
            'recorded_at': '2025-01-15T00:00:01Z',
            'loaded': [{'path': name, **manifest['files'][name]} for name in manifest['always_load']]}) + '\n')
        output = StringIO()
        with redirect_stdout(output):
            result = check.check(self.root, prior_manifests=[prior], session_logs=[str(logs)], receipts=[str(evidence)])
        self.assertEqual(result, 0, output.getvalue())
        self.assertIn('PASS startup receipt [CODEX/test', output.getvalue())

    def test_missing_memory_is_no_evidence(self):
        result, out = self.run_check(self.root / 'missing')
        self.assertEqual(result, 0)
        self.assertIn('NO EVIDENCE memory migration', out)

    def test_pointer_mismatch(self):
        path = self.root / 'adapters/CODEX.md'
        path.write_text(path.read_text().replace('../TEAM-POLICY.md', '../unknown.md'))
        self.assertIn('FAIL pointer', self.run_check()[1])

    def test_duplicate_id_and_paragraph(self):
        from agent_bridge.rulebook import cli
        first, second = [self.root / n for n in init.ALWAYS[:2]]
        second.write_text(second.read_text() + '\n<!-- Rule ID: STARTER-1 -->\n' + first.read_text().split('Purpose: ')[1].split('\n')[0] + '\n')
        with redirect_stdout(StringIO()):
            cli.refresh(self.root)
        out = self.run_check()[1]
        self.assertIn('FAIL rule ID', out)

    def test_receipt_and_refresh(self):
        from agent_bridge.rulebook import cli, receipt
        with redirect_stdout(StringIO()):
            path = receipt.write(self.root, self.receipts, 'CODEX', 'test')
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn('PASS startup receipt', self.run_check()[1])
        file = self.root / init.ALWAYS[0]
        file.write_text(file.read_text() + '\nNew guidance.\n')
        self.assertEqual(self.run_check()[0], 1)
        with redirect_stdout(StringIO()):
            cli.refresh(self.root)
        self.assertIn('FAIL stale startup receipt', self.run_check()[1])
        path.unlink()
        self.assertEqual(self.run_check()[0], 0)

    def test_force_preserves_unrelated_files(self):
        extra = self.root / 'unrelated.txt'
        extra.write_text('retain')
        init.initialize(self.root, force=True)
        self.assertEqual(extra.read_text(), 'retain')

    def test_duplicate_paragraph(self):
        from agent_bridge.rulebook import cli
        first, second = [self.root / n for n in init.ALWAYS[:2]]
        second.write_text(second.read_text() + '\n' + first.read_text().splitlines()[4] + '\n')
        with redirect_stdout(StringIO()):
            cli.refresh(self.root)
        self.assertIn('FAIL duplicate paragraph', self.run_check()[1])

    def test_memory_map_and_unclassified_feedback(self):
        from agent_bridge.rulebook import cli
        memory = Path(self.tmp.name) / 'memory'
        memory.mkdir()
        (memory / 'example.md').write_text('---\ntype: feedback\n---\nprivate body\n')
        mapping = self.root / 'reference/memory-migration.csv'
        mapping.write_text('Version: 1\nmemory,class,destination,rule_id,note\nexample,SHARED-RULE,TEAM-POLICY.md,STARTER-1,\n')
        manifest_path = self.root / 'reference/manifest.json'
        manifest = json.loads(manifest_path.read_text())
        manifest['files']['reference/memory-migration.csv'] = {'version': '1', 'sha256': hashlib.sha256(mapping.read_bytes()).hexdigest()}
        manifest['memory_status'] = {'example': 'verified'}
        manifest_path.write_text(json.dumps(manifest))
        result, out = self.run_check(memory)
        self.assertEqual(result, 0, out)
        self.assertIn('PASS shared rule migration', out)
        (memory / 'other.md').write_text('---\ntype: feedback\n---\nprivate body\n')
        result, out = self.run_check(memory)
        self.assertEqual(result, 1)
        self.assertIn('unclassified feedback', out)
        self.assertNotIn('private body', out)

    def test_comment_does_not_count_as_pointer(self):
        adapter = self.root / 'adapters/CLAUDE.md'
        adapter.write_text(adapter.read_text().replace('- ../TEAM-POLICY.md', '<!-- ../TEAM-POLICY.md -->'))
        self.assertIn('FAIL pointer', self.run_check()[1])

    def test_unknown_markdown(self):
        (self.root / 'extra.md').write_text('Extra')
        self.assertIn('FAIL file inventory', self.run_check()[1])

    def test_duplicate_sentence_sequence(self):
        from agent_bridge.rulebook import cli
        first, second = [self.root / n for n in init.ALWAYS[:2]]
        shared = 'Review the pending work. Check the recorded result.'
        first.write_text(first.read_text() + '\n' + shared + ' Another action follows.\n')
        second.write_text(second.read_text() + '\nA separate introduction appears. ' + shared + '\n')
        with redirect_stdout(StringIO()):
            cli.refresh(self.root)
        self.assertIn('FAIL duplicate sentence sequence', self.run_check()[1])

    def test_migration_parser_without_version_preamble(self):
        rows = list(check.migration_rows('memory,class,destination,rule_id,note\nexample,CLAUDE-TOOL-FACT,,,\n'))
        self.assertEqual(rows[0][0], 2)

    def test_cli_init_refuses_overwrite_and_force_succeeds(self):
        import os
        import subprocess
        import sys
        launcher = Path(__file__).resolve().parents[1] / 'setup_bridge.py'
        env = dict(os.environ, HOME=self.tmp.name)
        command = [sys.executable, str(launcher), 'rulebook', 'init', str(self.root)]
        self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
        self.assertEqual(subprocess.run(command + ['--force'], env=env, capture_output=True).returncode, 0)

    def test_memory_destination_must_own_rule(self):
        memory = Path(self.tmp.name) / 'memory'
        memory.mkdir()
        (memory / 'example.md').write_text('---\ntype: feedback\n---\n')
        mapping = self.root / 'reference/memory-migration.csv'
        mapping.write_text('Version: 1\nmemory,class,destination,rule_id,note\nexample,SHARED-RULE,MODEL-AND-EFFORT.md,STARTER-1,\n')
        path = self.root / 'reference/manifest.json'
        manifest = json.loads(path.read_text())
        manifest['files']['reference/memory-migration.csv'] = {'version': '1', 'sha256': hashlib.sha256(mapping.read_bytes()).hexdigest()}
        manifest['memory_status'] = {'example': 'verified'}
        path.write_text(json.dumps(manifest))
        self.assertIn('FAIL memory destination', self.run_check(memory)[1])

    def test_changed_version_and_hash_are_detected(self):
        target = self.root / init.ALWAYS[0]
        target.write_text(target.read_text().replace('Version: 1', 'Version: 2'))
        result, out = self.run_check()
        self.assertEqual(result, 1)
        self.assertIn('FAIL file version', out)
        self.assertIn('FAIL file hash', out)

    def test_missing_file_is_failure(self):
        (self.root / init.ALWAYS[1]).unlink()
        self.assertIn('FAIL file integrity', self.run_check()[1])

    def test_malformed_rule_marker(self):
        from agent_bridge.rulebook import cli
        target = self.root / init.ALWAYS[0]
        target.write_text(target.read_text() + '\n<!-- Rule ID: invalid space -->\n')
        with redirect_stdout(StringIO()):
            cli.refresh(self.root)
        self.assertIn('FAIL rule ID', self.run_check()[1])

    def test_refresh_keeps_manifest_version(self):
        from agent_bridge.rulebook import cli
        manifest_path = self.root / 'reference/manifest.json'
        version = json.loads(manifest_path.read_text())['Version']
        with redirect_stdout(StringIO()):
            cli.refresh(self.root)
        self.assertEqual(json.loads(manifest_path.read_text())['Version'], version)

    def test_proposed_memory_warns_only_in_proposed_mode(self):
        memory = Path(self.tmp.name) / 'memory'
        memory.mkdir()
        (memory / 'example.md').write_text('---\ntype: feedback\n---\n')
        mapping = self.root / 'reference/memory-migration.csv'
        mapping.write_text('Version: 1\nmemory,class,destination,rule_id,note\nexample,SHARED-RULE,TEAM-POLICY.md,STARTER-1,\n')
        path = self.root / 'reference/manifest.json'
        manifest = json.loads(path.read_text())
        manifest['files']['reference/memory-migration.csv'] = {'version': '1', 'sha256': hashlib.sha256(mapping.read_bytes()).hexdigest()}
        manifest['memory_status'] = {'example': 'proposed'}
        path.write_text(json.dumps(manifest))
        self.assertIn('FAIL shared rule migration', self.run_check(memory)[1])
        out = StringIO()
        with redirect_stdout(out):
            result = check.check(self.root, memory, self.receipts, proposed=True)
        self.assertEqual(result, 0)
        self.assertIn('WARN shared rule migration', out.getvalue())
