"""Every unattended `codex exec` the bridge builds says approvals are impossible.

Codex 0.178 warns that a thread "is configured to ask a human for approval"
and then rejects each request mid-turn, which cut execution jobs short.  The
bridge has nobody to approve, so every argv pins approval_policy="never" and
keeps its sandbox exactly as before.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
from harness import Sandbox
from agent_bridge.backends import codex_backend
from agent_bridge.execution import codex_review, codex_task
from agent_bridge.orchestration import guest_runner

NEVER = 'approval_policy="never"'


def config_values(argv):
    return [argv[i + 1] for i, word in enumerate(argv[:-1]) if word == '-c']


class CodexExecNoApprovalsTests(unittest.TestCase):
    def assert_never_and_sandbox(self, argv, sandbox):
        values = config_values(argv)
        self.assertIn(NEVER, values)
        self.assertEqual([v for v in values if v.startswith('approval_policy=')], [NEVER])
        self.assertIn(f'sandbox_mode="{sandbox}"', values)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', argv)

    def test_execution_task(self):
        argv = codex_task._command(Path('/synthetic/codex'), 'm', 'high',
                                   Path('/synthetic/ws'), Path('/synthetic/last'))
        self.assert_never_and_sandbox(argv, 'workspace-write')
        self.assertEqual(argv[argv.index('-s') + 1], 'workspace-write')

    def test_execution_review(self):
        argv = codex_review._review_command(Path('/synthetic/codex'), 'm', 'high',
                                            Path('/synthetic/ws'), Path('/synthetic/out'))
        self.assert_never_and_sandbox(argv, 'read-only')
        self.assertEqual(argv[argv.index('-s') + 1], 'read-only')

    def test_consultation_start_and_resume(self):
        sb = Sandbox()
        self.addCleanup(sb.cleanup)
        sb.cfg.raw['peers']['codex'].update({'sandbox_mode': 'read-only'})
        kwargs = dict(schema_file='/synthetic/schema', last_message_file='/synthetic/message',
                      workspace='/synthetic/workspace')
        with patch.object(codex_backend, '_executable', return_value='/synthetic/codex'):
            for thread_id in (None, 'thread-aster'):
                argv = codex_backend.build_argv(sb.cfg, thread_id=thread_id, **kwargs)
                self.assert_never_and_sandbox(argv, 'read-only')

    def test_guest_runner_provider_and_probe(self):
        argv = guest_runner.provider_argv('codex', '/synthetic/codex', model='m', effort='high',
                                          workdir='/synthetic/ws', last_message_path='/synthetic/last')
        self.assert_never_and_sandbox(argv, 'workspace-write')
        probe = guest_runner.auth_probe_argv('codex', '/synthetic/codex', workdir='/synthetic/ws',
                                             last_message_path='/synthetic/last')
        self.assert_never_and_sandbox(probe, 'read-only')


if __name__ == '__main__':
    unittest.main()
