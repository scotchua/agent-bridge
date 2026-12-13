"""Offline regressions for moved CLIs and scrubbed Node runtimes."""
import contextlib
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from agent_bridge import preflight, runner
from agent_bridge.errors import BrokerError, ErrorCategory
from agent_bridge.execution import codex_promotion, codex_task
from agent_bridge.orchestration import execution_worker


class CliUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.empty = self.root / 'empty'
        self.empty.mkdir()
        self.cli = self.root / 'codex'
        self.cli.write_text('#!/usr/bin/env node\n')
        self.cli.chmod(0o755)
        self.node = self.root / 'node'
        self.node.write_text('#!/bin/sh\nprintf "fake-cli 2\\n"\n')
        self.node.chmod(0o755)
        self.cfg = mock.Mock()
        self.cfg.peer.return_value = {'executable': str(self.cli)}

    def test_stale_pin_falls_back_without_changing_config(self):
        self.cfg.peer.return_value = {'executable': '/missing/codex'}
        self.cfg.peer_extra_env.return_value = {}
        self.cfg.state_root = str(self.root / 'state')
        with mock.patch.dict(os.environ, {'PATH': str(self.root)}):
            self.assertEqual(preflight.resolve_executable(self.cfg, 'codex'), str(self.cli))
            self.assertEqual(preflight.check_peer(self.cfg, 'codex')['executable'], str(self.cli))
        self.assertEqual(self.cfg.peer.return_value['executable'], '/missing/codex')

    def test_node_script_version_under_scrubbed_path(self):
        env = {'PATH': str(self.empty), 'KEEP': 'value'}
        with mock.patch.object(runner, 'scrubbed_env', return_value=env):
            self.assertEqual(preflight.observed_version(str(self.cli), ['--version']), 'fake-cli 2')
            self.assertEqual(preflight.observed_version(str(self.cli), ['--version'],
                                                       deadline=time.monotonic() + 5), 'fake-cli 2')
        self.assertEqual(runner.env_with_script_runtime(str(self.cli), env),
                         {'PATH': str(self.root) + os.pathsep + env['PATH'], 'KEEP': 'value'})
        self.assertEqual(env['PATH'], str(self.empty))

    def test_runtime_search_prefers_launcher_then_realpath_then_caller(self):
        target_dir = self.root / 'target'
        target_dir.mkdir()
        caller_dir = self.root / 'caller'
        caller_dir.mkdir()
        target = target_dir / 'codex'
        target.write_text('#!/usr/bin/env node\n')
        target.chmod(0o755)
        launcher = self.root / 'link'
        launcher.symlink_to(target)
        for directory in (target_dir, caller_dir):
            node = directory / 'node'
            node.write_text('#!/bin/sh\n')
            node.chmod(0o755)
        with mock.patch.dict(os.environ, {'PATH': str(caller_dir)}):
            env = {'PATH': str(self.empty)}
            self.assertEqual(runner.env_with_script_runtime(str(launcher), env)['PATH'].split(os.pathsep)[0], str(self.root))
            self.node.unlink()
            self.assertEqual(runner.env_with_script_runtime(str(launcher), env)['PATH'].split(os.pathsep)[0], str(target_dir.resolve()))
            (target_dir / 'node').unlink()
            self.assertEqual(runner.env_with_script_runtime(str(launcher), env)['PATH'].split(os.pathsep)[0], str(caller_dir))

    def test_nonzero_version_is_missing_in_both_probe_paths(self):
        self.cli.write_text('#!/bin/sh\necho error >&2\nexit 1\n')
        for deadline in (None, time.monotonic() + 5):
            with self.subTest(deadline=deadline), self.assertRaises(BrokerError) as raised:
                preflight.observed_version(str(self.cli), ['--version'], deadline=deadline)
            self.assertEqual(raised.exception.category, ErrorCategory.PREFLIGHT_EXECUTABLE_MISSING)

    def test_worker_and_task_admission_use_pin_and_sibling_node(self):
        admission = codex_promotion.Admission('no_record', self.cli)
        with (mock.patch.object(execution_worker.bridge_config, 'load', return_value=self.cfg),
              mock.patch.object(codex_task, 'DEFAULT_CODEX_HOME', self.root),
              mock.patch.object(codex_task, '_env', return_value={'PATH': str(self.empty)}),
              mock.patch.object(preflight, 'assert_peer_home_has_no_config'),
              mock.patch.object(codex_promotion, 'admit', return_value=contextlib.nullcontext(admission)) as admit,
              mock.patch.object(execution_worker.health, 'auth_status', return_value={'state': 'signed_in', 'authMethod': 'chatgpt'}) as auth):
            self.assertTrue(execution_worker._codex_ready())
            admit.assert_called_with(self.cli, node_bin=str(self.node))
            self.assertTrue(auth.call_args.args[2]['PATH'].startswith(str(self.root)))
            with mock.patch.object(codex_task, '_run_admitted', return_value='done') as run:
                self.assertEqual(codex_task.run_task(codex_bin=self.cli), 'done')
                admit.assert_called_with(self.cli, promotion_dir=None, node_bin=str(self.node))
                self.assertTrue(run.call_args.kwargs['runtime_env']['PATH'].startswith(str(self.root)))
