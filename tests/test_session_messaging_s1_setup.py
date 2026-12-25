"""Setup, uninstall and operator commands on a temporary home and a fake service manager."""
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_bridge.session_messaging import (claude_tools, controls, install_paths, installer, launcher, safe_edit,
                                            services, status)
from agent_bridge.session_messaging.broker import Process
from agent_bridge.session_messaging.claude_egress import claude_egress
from agent_bridge.session_messaging.host import Host, is_provider_program
from agent_bridge.session_messaging.messages import MessageStore
from agent_bridge.session_messaging.services import LaunchctlManager

ORIGINAL = (b'{\n    "model": "x",\n    "hooks": {\n        "PreToolUse": [{"hooks": []}],\n'
            b'        "SessionStart": [\n            {"matcher": "startup", "hooks": '
            b'[{"type": "command", "command": "other"}]}\n        ]\n    },\n    "z": "\\u00e9"\n}\n')


class Terminal(io.StringIO):
    def isatty(self):
        return True


class FakeManager:
    def __init__(self):
        self.loaded, self.calls, self.fail = {}, [], False

    def state(self, label):
        return self.loaded.get(label, 'absent')

    def load(self, label, path):
        self.calls.append(('load', label))
        if self.fail:
            raise RuntimeError('load failed')
        self.loaded[label] = 'running'

    def unload(self, label):
        self.calls.append(('unload', label))
        self.loaded.pop(label, None)


def tree(root):
    found = {}
    for item in Path(root).rglob('*'):
        found[str(item.relative_to(root))] = item.read_bytes() if item.is_file() else None
    return found


@unittest.skipUnless(os.name == 'posix', 'session messaging requires POSIX')
class HostCase(unittest.TestCase):
    def setUp(self):
        # Short, so the broker socket path fits macOS's limit.
        self.root = Path(tempfile.mkdtemp(prefix='s1s-', dir='/tmp')).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.home = self.root / 'home'
        (self.home / '.claude').mkdir(mode=0o700, parents=True)
        os.chmod(self.home, 0o700)
        self.repo = self.root / 'repo'
        (self.repo / 'bin').mkdir(parents=True)
        (self.repo / 'config').mkdir()
        program = self.repo / 'bin' / 'agent-bridge'
        program.write_text('#!/bin/sh\necho "$PPID $AGENT_BRIDGE_PYTHON $*"\n')
        program.chmod(0o755)
        self.claude = self.install('2.1.300')
        self.project = self.home / 'project'
        self.project.mkdir()
        self.settings = self.home / '.claude' / 'settings.json'
        self.settings.write_bytes(ORIGINAL)
        os.chmod(self.settings, 0o640)
        self.manager = FakeManager()
        # These describe a Mac, which has this file, on any system.
        sandbox = patch.object(status, 'SANDBOX_EXEC', sys.executable)
        sandbox.start()
        self.addCleanup(sandbox.stop)
        # Not what the app is really running on the computer the tests run on.
        apps = patch.object(status, '_app_copies', return_value=[])
        self.app_copies = apps.start()
        self.addCleanup(apps.stop)

    def install(self, version):
        path = self.home.joinpath(*install_paths.INSTALLER, version)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n')
        path.chmod(0o755)
        return path

    def host(self, answer='yes', **changes):
        values = dict(home=self.home, repo=self.repo, config_path=self.repo / 'config' / 'local.json',
                      python=sys.executable, manager=self.manager, platform='darwin',
                      stdin=Terminal(answer + '\n'), stdout=Terminal(), env={}, pid=500,
                      rows=lambda: {500: (400, 'python3', 'python3 -m x'), 400: (1, '/bin/zsh', '-zsh')},
                      durable=lambda path: True)
        values.update(changes)
        return Host(**values)

    def setup_done(self, folders=()):
        host = self.host()
        self.assertEqual(installer.setup(host, folders), 0, host.stdout.getvalue())
        return host

    def uninstall(self, **options):
        host = self.host()
        self.assertEqual(installer.uninstall(host, **options), 0, host.stdout.getvalue())
        return host

    def block(self):
        return json.loads((self.repo / 'config' / 'local.json').read_text())['session_messaging']

    def state(self):
        return self.home / '.agent-bridge' / 'session-messaging'


class SetupTests(HostCase):
    def test_dry_run_prints_and_writes_nothing(self):
        before = tree(self.root)
        host = self.host()
        self.assertEqual(installer.setup(host, [str(self.project)], dry_run=True), 0)
        out = host.stdout.getvalue()
        self.assertIn('session-hook start', out)
        self.assertIn('com.agent-bridge.session-broker', out)
        self.assertIn('every wake stays refused', out)
        self.assertEqual(tree(self.root), before)
        self.assertEqual(self.manager.calls, [])

    def test_setup_keeps_other_settings_and_leaves_the_switch_off(self):
        self.setup_done([str(self.project)])
        document = json.loads(self.settings.read_bytes())
        self.assertEqual(list(document), ['model', 'hooks', 'z'])
        self.assertEqual(list(document['hooks']), ['PreToolUse', 'SessionStart'])
        start = document['hooks']['SessionStart']
        self.assertEqual(start[0]['hooks'][0]['command'], 'other')
        self.assertEqual(start[1]['hooks'][0]['command'], installer.hook_command(self.host()))
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
        backups = list(self.settings.parent.glob('settings.json.agent-bridge-*.bak'))
        self.assertEqual([(b.read_bytes(), b.stat().st_mode & 0o777) for b in backups], [(ORIGINAL, 0o600)])
        self.assertFalse(installer.switch_on(self.state()))
        block = self.block()
        self.assertEqual(block['wakes']['claude'],
                         {'enabled': False, 'executable': str(self.claude),
                          'shared_folders': [str(self.project)]})
        self.assertEqual(set(self.manager.loaded), set(services.LABELS.values()))

    def test_second_run_changes_nothing(self):
        self.setup_done()
        before, calls = tree(self.root), list(self.manager.calls)
        host = self.host(answer='')
        self.assertEqual(installer.setup(host), 0)
        self.assertIn('Nothing to change.', host.stdout.getvalue())
        self.assertEqual(tree(self.root), before)
        self.assertEqual(self.manager.calls, calls)

    def test_anything_but_yes_changes_nothing(self):
        before = tree(self.root)
        self.assertEqual(installer.setup(self.host(answer='y')), 1)
        self.assertEqual(tree(self.root), before)

    def test_needs_a_terminal_and_no_assistant_above(self):
        before = tree(self.root)
        agent = {500: (400, 'python3', ''), 400: (300, '/bin/zsh', 'zsh -c x'),
                 300: (1, '/opt/x/claude/versions/2.1.300', 'claude')}
        for changes in ({'stdin': io.StringIO('yes\n')}, {'stdout': io.StringIO()},
                        {'env': {'CLAUDECODE': '1'}}, {'rows': lambda: agent},
                        {'rows': lambda: {500: (400, 'python3', '')}}):
            self.assertEqual(installer.setup(self.host(**changes)), 1, changes)
            self.assertEqual(tree(self.root), before)

    def test_provider_programs(self):
        for program, command in (('/usr/local/bin/codex', 'codex'),
                                 ('/opt/homebrew/bin/node', 'node /x/@openai/codex/bin/codex.js'),
                                 ('/Applications/Claude.app/Contents/MacOS/Claude', 'Claude'),
                                 ('/usr/bin/node', 'node /usr/local/bin/gemini')):
            self.assertTrue(is_provider_program(program, command), program)
        self.assertFalse(is_provider_program('/bin/zsh', '-zsh'))
        self.assertFalse(is_provider_program('/usr/bin/login', 'login -pf someone'))

    def test_bad_settings_files_are_refused_untouched(self):
        real = self.root / 'real.json'
        real.write_bytes(ORIGINAL)
        for make in (lambda: self.settings.write_bytes(b'{"a": 1,}'),
                     lambda: self.settings.write_bytes(b'{"a": 1, "a": 2}'),
                     lambda: self.settings.write_bytes(b'[]'),
                     lambda: self.settings.write_bytes(b'{"hooks": {"SessionStart": {}}}'),
                     lambda: (self.settings.unlink(), self.settings.symlink_to(real))):
            make()
            before = tree(self.root)
            with self.assertRaises(safe_edit.Refused):
                installer.setup(self.host())
            self.assertEqual(tree(self.root), before)

    def test_a_file_owned_by_another_account_is_refused(self):
        with self.assertRaises(safe_edit.Refused):
            safe_edit.read(self.settings, uid=os.geteuid() + 1)

    def test_a_file_changed_after_the_preview_is_refused(self):
        settings = self.settings

        class Changing(Terminal):
            def readline(self, *args):
                settings.write_bytes(b'{"changed": true}\n')
                return 'yes\n'

        with self.assertRaises(safe_edit.Refused):
            installer.setup(self.host(stdin=Changing()))
        self.assertEqual(settings.read_bytes(), b'{"changed": true}\n')
        self.assertFalse((self.repo / 'config' / 'local.json').exists())
        self.assertEqual(self.manager.calls, [])

    def test_unwanted_folders_are_refused(self):
        (self.home / '.claude' / 'sub').mkdir()
        link = self.root / 'link'
        link.symlink_to(self.project)
        for folder in (str(self.home), str(self.home.parent), '/', 'relative', str(self.home / 'missing'),
                       str(self.home / '.claude'), str(self.home / '.claude' / 'sub'), str(link)):
            with self.assertRaises(safe_edit.Refused, msg=folder):
                installer.setup(self.host(), [folder])
        self.assertFalse((self.repo / 'config' / 'local.json').exists())

    def test_preconditions(self):
        for changes in ({'platform': 'freebsd'}, {'packaged': True}, {'env': {'AGENT_BRIDGE_CONFIG': '/x'}},
                        {'durable': lambda path: False}):
            with self.assertRaises(safe_edit.Refused):
                installer.setup(self.host(**changes))
        with self.assertRaisesRegex(safe_edit.Refused, 'no bubblewrap'):
            installer.setup(self.host(platform='linux', sandbox_problem=lambda: 'no bubblewrap'))

    def test_a_service_file_setup_did_not_write_is_refused(self):
        path = services.plist_path(self.home, 'broker')
        path.parent.mkdir(parents=True)
        path.write_bytes(b'someone else')
        with self.assertRaises(safe_edit.Refused):
            installer.setup(self.host())
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)

    def test_uninstall_and_off_survive_damaged_state(self):
        def closed():
            os.chmod(self.state(), 0)
            self.addCleanup(lambda: self.state().exists() and os.chmod(self.state(), 0o700))

        def loop():
            self.state().rename(self.root / 'moved')
            self.state().symlink_to(self.state())

        def nested():
            Path(installer.receipt_path(self.state())).write_text('[' * 200000)

        def setting():
            path = self.repo / 'config' / 'local.json'
            document = json.loads(path.read_bytes())
            document['session_messaging']['state_dir'] = 123
            path.write_text(json.dumps(document))

        for damage in (closed, loop, nested, setting):
            with self.subTest(damage=damage.__name__):
                self.tearDown()
                self.doCleanups()
                self.setUp()
                self.setup_done()
                damage()
                if damage in (setting, nested):  # else there is no switch to reach
                    self.assertEqual(controls.off(self.host()), 0)
                self.uninstall()
                self.assertEqual([kind for kind in services.LABELS
                                  if services.plist_path(self.home, kind).exists()], [])
                self.assertNotIn(b'session-hook', self.settings.read_bytes())

    def test_setup_replaces_a_program_no_wake_can_run(self):
        self.setup_done()
        path = self.repo / 'config' / 'local.json'
        document = json.loads(path.read_bytes())
        good = document['session_messaging']['wakes']['claude']['executable']
        document['session_messaging']['wakes']['claude']['executable'] = '/Applications/Claude.app/claude'
        path.write_text(json.dumps(document))
        self.setup_done()
        self.assertEqual(self.block()['wakes']['claude']['executable'], good)

    def test_an_update_moves_only_the_pinned_wake_program(self):
        self.setup_done()
        newer = self.install('2.1.1000')
        self.setup_done()
        self.assertEqual(self.block()['wakes']['claude']['executable'], str(newer))
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertFalse((self.repo / 'config' / 'local.json').exists())


class UninstallTests(HostCase):
    def test_a_hook_is_removed_even_without_its_record(self):
        self.setup_done()
        receipt = installer.read_receipt(str(self.state()))
        del receipt['claude']
        installer.write_receipt(str(self.state()), receipt)
        self.uninstall()
        self.assertNotIn('session-hook start', self.settings.read_text())

    def test_restores_the_original_bytes_and_keeps_data(self):
        config = self.repo / 'config' / 'local.json'
        original = b'{"peers": {},\n "session_messaging": {"input_cap": 5}}'
        config.write_bytes(original)
        self.setup_done([str(self.project)])
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(list(self.settings.parent.glob('*.bak')), [])
        self.assertEqual(list(config.parent.glob('*.bak')), [])
        self.assertEqual(self.manager.loaded, {})
        self.assertFalse(services.plist_path(self.home, 'broker').exists())
        self.assertTrue((self.state() / 'audit.db').exists())
        self.assertFalse((self.state() / 'host').exists())
        host = self.uninstall()
        self.assertIn('Nothing to remove.', host.stdout.getvalue())

    def test_removes_only_our_exact_entry_after_other_changes(self):
        self.setup_done()
        document = json.loads(self.settings.read_bytes())
        ours = installer.hook_command(self.host())
        document['hooks']['SessionStart'].append({'hooks': [{'type': 'command', 'command': ours + ' #'}]})
        document['added'] = True
        self.settings.write_text(json.dumps(document))
        self.uninstall()
        after = json.loads(self.settings.read_bytes())
        self.assertEqual([hook['command'] for group in after['hooks']['SessionStart'] for hook in group['hooks']],
                         ['other', ours + ' #'])
        self.assertTrue(after['added'])
        self.assertEqual(len(list(self.settings.parent.glob('*.bak'))), 1)  # kept

    def test_settings_setup_created_are_deleted(self):
        self.settings.unlink()
        self.setup_done()
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.uninstall()
        self.assertFalse(self.settings.exists())

    def test_running_wakes_are_stopped_before_the_services(self):
        self.setup_done()
        order = []
        self.manager.unload = lambda label: order.append(label)
        with patch.object(controls, 'stop_queued_and_running', lambda root, audit: order.append('stop')):
            self.uninstall()
        self.assertEqual(order[0], 'stop')
        self.assertEqual(len(order), 3)

    def test_a_damaged_state_folder_does_not_block_uninstall(self):
        self.setup_done()
        (self.state() / 'stray').symlink_to(self.root)
        host = self.uninstall()
        self.assertIn('needs repair', host.stdout.getvalue())
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertFalse(services.plist_path(self.home, 'broker').exists())
        self.assertEqual(self.manager.loaded, {})

    def test_data_stays_while_another_program_delivers(self):
        import fcntl
        self.setup_done()
        real = installer._delivery_ended
        with open(self.state() / 'lifecycle.db.lock', 'w+b') as room:
            fcntl.flock(room.fileno(), fcntl.LOCK_EX)
            host = self.host()
            with patch.object(installer, '_delivery_ended', lambda folder: real(folder, wait=.2)):
                self.assertEqual(installer.uninstall(host, delete_data=True), 1)
            self.assertIn('still delivering', host.stdout.getvalue())
            self.assertTrue((self.state() / 'audit.db').exists())
        self.uninstall(delete_data=True)
        self.assertFalse(self.state().exists())

    def test_delete_data(self):
        self.setup_done()
        self.uninstall(delete_data=True)
        self.assertFalse(self.state().exists())

    def test_delete_data_keeps_files_that_are_not_ours(self):
        self.setup_done()
        (self.state() / 'mine.txt').write_text('keep')
        self.uninstall(delete_data=True)
        self.assertEqual([p.name for p in self.state().iterdir()], ['mine.txt'])

    def test_dry_run_writes_nothing(self):
        self.setup_done()
        before, calls = tree(self.root), list(self.manager.calls)
        self.assertEqual(installer.uninstall(self.host(), delete_data=True, dry_run=True), 0)
        self.assertEqual((tree(self.root), self.manager.calls), (before, calls))

    def test_a_failed_setup_can_be_undone(self):
        self.manager.fail = True
        host = self.host()
        self.assertEqual(installer.setup(host), 1)
        self.assertIn('uninstall', host.stdout.getvalue())
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertFalse(services.plist_path(self.home, 'broker').exists())


class FakeTools:
    def __init__(self, present=None):
        self.present, self.calls = present, []

    def program(self):
        return '/claude'

    def current(self):
        return self.present

    def add(self, command):
        self.calls.append('add')
        self.present = command

    def remove(self):
        self.calls.append('remove')
        self.present = None


class ToolsTests(HostCase):
    def test_setup_adds_and_uninstall_removes_the_tools(self):
        tools = FakeTools()
        self.assertEqual(installer.setup(self.host(tools=tools)), 0)
        self.assertEqual(tools.present, [sys.executable, str(self.repo / 'peer_bridge.py'),
                                         '--caller', 'claude', 'mcp'])
        again = self.host(tools=tools)
        self.assertEqual(installer.setup(again), 0)
        self.assertIn('Nothing to change.', again.stdout.getvalue())
        self.assertEqual(installer.uninstall(self.host(tools=tools)), 0)
        self.assertEqual((tools.present, tools.calls), (None, ['add', 'remove']))

    def test_a_moved_checkout_replaces_only_its_own_entry(self):
        tools = FakeTools()
        installer.setup(self.host(tools=tools))
        self.assertEqual(installer.setup(self.host(tools=tools, python='/bin/sh')), 0)
        self.assertEqual(tools.calls, ['add', 'remove', 'add'])
        self.assertEqual(tools.present[0], '/bin/sh')

    def test_a_part_finished_move_can_still_be_undone(self):
        tools = FakeTools()
        installer.setup(self.host(tools=tools))
        first = tools.present
        self.manager.loaded.clear()
        self.manager.fail = True
        self.assertEqual(installer.setup(self.host(tools=tools, python='/bin/sh')), 1)
        self.assertEqual(tools.present, first)
        self.manager.fail = False
        self.assertEqual(installer.uninstall(self.host(tools=tools, python='/bin/sh')), 0)
        self.assertIsNone(tools.present)

    def test_tools_changed_at_the_prompt_are_left_alone(self):
        for action in (installer.setup, installer.uninstall):
            with self.subTest(action.__name__):
                tools = FakeTools()
                installer.setup(self.host(tools=tools))
                host = self.host(tools=tools, python='/bin/sh')
                confirm = host.confirm

                def changed(word):
                    tools.present = ['/theirs']
                    return confirm(word)
                object.__setattr__(host, 'confirm', changed)
                if action is installer.setup:
                    with self.assertRaises(safe_edit.Refused):
                        action(host)
                else:
                    self.assertEqual(action(host), 0)
                self.assertEqual((tools.present, tools.calls), (['/theirs'], ['add']))
                tools.present = None
                installer.uninstall(self.host(tools=tools))

    def test_an_entry_someone_changed_is_not_ours(self):
        document = self.home / '.claude.json'
        tools = claude_tools.ClaudeTools(self.home)
        ours = {'type': 'stdio', 'command': '/py', 'args': ['x'], 'env': {}}
        for entry, expected in ((ours, ['/py', 'x']), ({'command': '/py', 'args': ['x']}, ['/py', 'x']),
                                ({**ours, 'env': {'A': 'b'}}, [claude_tools.CHANGED]),
                                ({**ours, 'type': 'http'}, [claude_tools.CHANGED]),
                                ({**ours, 'timeout': 5}, [claude_tools.CHANGED]),
                                ({**ours, 'args': [1]}, [claude_tools.CHANGED]),
                                ({'type': 'stdio'}, [claude_tools.CHANGED]), (None, [claude_tools.CHANGED])):
            document.write_text(json.dumps({'mcpServers': {claude_tools.NAME: entry}}))
            self.assertEqual(tools.current(), expected, entry)
        document.write_text('{"mcpServers": []}')
        with self.assertRaises(safe_edit.Refused):
            tools.current()
        document.unlink()
        os.mkfifo(document)  # must not block
        with self.assertRaises(safe_edit.Refused):
            tools.current()

    def test_status_does_not_ask_for_a_setup_that_cannot_help(self):
        from agent_bridge.session_messaging import status
        tools = FakeTools()
        tools.program = lambda: None
        self.assertIn('native installer', status._tools(self.host(tools=tools))[1])

    def test_other_tools_of_that_name_are_left_alone(self):
        tools = FakeTools(['/other'])
        with self.assertRaises(safe_edit.Refused):
            installer.setup(self.host(tools=tools))
        self.assertEqual(installer.uninstall(self.host(tools=tools)), 0)
        self.assertEqual((tools.present, tools.calls), (['/other'], []))

    def test_claude_itself_changes_its_file(self):
        document, seen = self.home / '.claude.json', []

        def run(argv, **options):
            seen.append(argv)
            self.assertEqual(set(options['env']), {'HOME', 'PATH'})
            if argv[2] == 'add':
                document.write_text(json.dumps({'mcpServers': {claude_tools.NAME: {
                    'type': 'stdio', 'command': argv[7], 'args': argv[8:], 'env': {}}}}))
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        tools = claude_tools.ClaudeTools(self.home, run)
        self.assertIsNone(tools.current())
        tools.add(['/py', 'x.py', 'mcp'])
        self.assertEqual(seen, [[str(self.claude), 'mcp', 'add', '--scope', 'user', 'session-messaging', '--',
                                 '/py', 'x.py', 'mcp']])
        document.write_text('{"mcpServers": {}}')
        with self.assertRaises(RuntimeError):
            claude_tools.ClaudeTools(self.home, lambda argv, **options: subprocess.CompletedProcess(
                argv, 0, b'', b'')).add(['/py'])
        document.write_text('not json')
        with self.assertRaises(safe_edit.Refused):
            tools.current()


class BackupTests(HostCase):
    def change_and_rerun(self, number):
        """The user rewrites the settings (dropping our hook), then reruns setup."""
        data = json.dumps({'user': number}).encode()
        self.settings.write_bytes(data)
        self.setup_done()
        return data

    def backups(self):
        return {str(path): path.read_bytes()
                for path in self.settings.parent.glob('settings.json.agent-bridge-*.bak')}

    def test_the_original_backup_outlives_later_runs(self):
        stamps = iter(f'2026010{n}-000000' for n in range(1, 10))
        with patch.object(installer.time, 'strftime', lambda *a: next(stamps)):
            self.setup_done()
            self.change_and_rerun(1)
            latest = self.change_and_rerun(2)
        self.assertEqual(sorted(self.backups().values()), sorted([ORIGINAL, latest]))
        host = self.uninstall()
        kept = self.backups()
        self.assertIn(ORIGINAL, kept.values())
        for path in kept:
            self.assertIn(path, host.stdout.getvalue())

    def test_a_taken_backup_name_gets_another(self):
        with patch.object(installer.time, 'strftime', lambda *a: '20260101-000000'):
            self.setup_done()
            later = self.change_and_rerun(1)
        self.assertEqual(sorted(self.backups().values()), sorted([ORIGINAL, later]))

    def test_no_edit_without_a_backup(self):
        taken = self.settings.with_name('settings.json.agent-bridge-20260101-000000.bak')
        with patch.object(installer, '_free_name', lambda path: str(taken), create=True), \
                patch.object(installer.time, 'strftime', lambda *a: '20260101-000000'):
            taken.write_bytes(b'something else')
            host = self.host()
            self.assertEqual(installer.setup(host), 1)
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertEqual(taken.read_bytes(), b'something else')


class Stop(threading.Event):
    """Records each wait instead of sleeping; ``then`` runs on every wait."""

    def __init__(self, then=lambda count: None):
        super().__init__()
        self.waits, self.then = [], then

    def wait(self, timeout=None):
        self.waits.append(timeout)
        self.then(len(self.waits))
        if len(self.waits) > 50:
            self.set()
        return self.is_set()


class RetryTests(HostCase):
    def config(self):
        cfg = {'enabled': True, 'state_dir': str(self.root / 's'), 'socket': str(self.root / 'b.sock')}
        _, _, switches = launcher._state(cfg)
        switches.approval_verifier = lambda ref: True
        switches.set_global(True, 'test')
        return cfg

    def test_delivery_waits_for_the_room_to_let_go(self):
        cfg, stop, built, said = self.config(), Stop(), [], []

        class Coordinator:
            ownership = staticmethod(lambda target: 'closed')
            switches = launcher._state(cfg)[2]
            lifecycle = type('L', (), {'close': lambda self: None})()

        def build(*args):
            built.append(args)
            if len(built) < 3:
                raise RuntimeError('Lifecycle database already owned')
            return Coordinator()

        with patch.object(launcher, 'deliver_once', lambda coordinator, until: stop.set()):
            self.assertEqual(services.run_delivery(stop, lambda: (cfg, 1), said.append, build=build), 0)
        self.assertEqual(len(built), 3)
        self.assertEqual(stop.waits[:2], [30.0, 30.0])
        self.assertEqual(len(said), 2, said)
        self.assertIn('owned', said[0])
        self.assertEqual(said[1], 'delivering')

    def test_broker_waits_for_the_socket_to_be_free(self):
        cfg, said = self.config(), []
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(cfg['socket'])
        server.listen(8)
        stop = Stop(lambda count: server.close() if count == 3 else None)
        with patch.object(launcher, 'build_broker') as build, \
             patch.object(launcher, 'serve_broker', side_effect=lambda *args: stop.set()) as serve:
            self.assertEqual(services.run_broker(stop, lambda: (cfg, 1), said.append), 0)
        self.assertEqual((build.call_count, serve.call_count), (1, 1))
        self.assertEqual(stop.waits, [30.0, 30.0, 30.0])
        self.assertEqual(len(said), 2, said)
        self.assertEqual(said[1], 'broker listening')

    def test_broker_stops_listening_while_switched_off(self):
        cfg, said, served = self.config(), [], []
        switches = launcher._state(cfg)[2]
        switches.approval_verifier = lambda ref: True

        def serve(broker, cfg, until):
            served.append(until.is_set())
            if len(served) == 2:
                stop.set()
                return
            switches.set_global(False)
            while not until.is_set():
                pass
        # Switched on again while it waits.
        stop = Stop(lambda count: switches.set_global(True, 'test') if count == 2 else None)
        with patch.object(services, '_at_most_every', lambda seconds, check: check), \
             patch.object(launcher, 'serve_broker', side_effect=serve):
            self.assertEqual(services.run_broker(stop, lambda: (cfg, 8000), said.append), 0)
        self.assertEqual(served, [False, False])
        self.assertEqual(said, ['broker listening', 'switched off; not listening', 'broker listening'])
        self.assertEqual(stop.waits, [5.0, 5.0])

    def test_the_broker_looks_at_the_apps_copies_as_it_starts(self):
        for accepts in (True, False):
            cfg, stop = {**self.config(), 'claude_installed_paths': accepts}, Stop()
            looked, serving = threading.Event(), threading.Event()
            def look():
                # A slow look must not hold the broker back.
                if serving.wait(5):
                    looked.set()
            launcher._state(cfg)[2].approval_verifier = lambda ref: True
            def serve(*args):
                serving.set()
                self.assertEqual(looked.wait(2 if accepts else 0.1), accepts)
                stop.set()
            with patch.object(install_paths, 'look_ahead', side_effect=look), \
                    patch.object(launcher, 'serve_broker', side_effect=serve) as served:
                self.assertEqual(services.run_broker(stop, lambda: (cfg, 8000), lambda line: None), 0)
            self.assertEqual(served.call_count, 1)

    def test_the_broker_removes_only_its_own_socket(self):
        path = self.root / 'b.sock'
        for replaced in (False, True):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(path))

            def serve(sock, stop):
                if replaced:
                    os.rename(path, self.root / 'moved.sock')
                    path.write_text('another')
            broker = SimpleNamespace(bind=lambda *a: sock, serve_forever=serve)
            launcher.serve_broker(broker, {'socket': str(path)}, None)
            self.assertEqual(path.exists(), replaced)

    def test_a_check_is_repeated_only_after_its_time(self):
        now, calls = [0.0], []
        cached = services._at_most_every(1.0, lambda: calls.append(1) or len(calls) > 1, clock=lambda: now[0])
        self.assertFalse(cached())
        now[0] = 1.0
        self.assertFalse(cached())
        now[0] = 1.5
        self.assertFalse(cached())
        self.assertEqual(len(calls), 1)
        now[0] = 2.0
        self.assertTrue(cached())

    def test_setup_starts_a_loaded_service_that_is_not_running(self):
        self.setup_done()
        label = services.LABELS['delivery']
        self.manager.loaded[label] = 'loaded'
        self.manager.calls.clear()
        self.setup_done()
        self.assertEqual(self.manager.calls, [('unload', label), ('load', label)])
        self.assertEqual(self.manager.loaded[label], 'running')


class FolderTests(HostCase):
    def refused(self, folder):
        with self.assertRaises(safe_edit.Refused, msg=str(folder)):
            self.host().check_folder(str(folder), {})

    def test_credential_and_program_folders(self):
        for name in ('.aws', '.azure', '.gnupg', '.kube', '.docker', '.local/share/claude/x'):
            folder = self.home / name
            folder.mkdir(parents=True, exist_ok=True)
            self.refused(folder)
        self.refused(self.home / 'Library')  # above the desktop app's data
        for name in ('Library/Application Support/Claude', 'Library/Cookies'):
            (self.home / name).mkdir(parents=True)
            self.refused(self.home / name)
        self.refused(self.home / '.local')  # holds the program versions
        self.refused(self.repo / 'config')
        self.refused(self.repo)  # holds config/local.json

    def test_a_private_folder_reached_through_a_link(self):
        for name in ('.aws', '.netrc', '.git-credentials', '.npmrc', '.pypirc'):
            target = self.home / 'dotfiles' / name.lstrip('.')
            target.parent.mkdir(exist_ok=True)
            target.mkdir() if name == '.aws' else target.write_text('x')
            (self.home / name).symlink_to(target)
        self.refused(self.home / 'dotfiles')


class ControlTests(HostCase):
    def test_on_needs_the_typed_phrase_and_off_needs_nothing(self):
        with self.assertRaises(safe_edit.Refused):
            controls.on(self.host())
        self.setup_done()
        self.assertEqual(controls.on(self.host(answer='yes')), 1)
        self.assertEqual(controls.on(self.host(answer='turn on', env={'CLAUDECODE': '1'})), 1)
        self.assertFalse(installer.switch_on(self.state()))
        self.assertEqual(controls.on(self.host(answer='turn on')), 0)
        self.assertTrue(installer.switch_on(self.state()))
        _, audit, _ = launcher._state(self.block())
        messages = MessageStore(self.state() / 'messages.db', None, audit)
        import sqlite3
        with sqlite3.connect(messages.path) as db:
            db.execute("INSERT INTO messages(target, body) VALUES ('t', 'b')")
        off = self.host(stdin=io.StringIO(), stdout=io.StringIO(), env={'CLAUDECODE': '1'})
        self.assertEqual(controls.off(off), 0)
        self.assertFalse(installer.switch_on(self.state()))
        with sqlite3.connect(messages.path) as db:
            self.assertEqual(db.execute('SELECT held FROM messages').fetchone(), (1,))
        self.assertEqual([r['reason'] for r in audit.records() if r['event'] == 'switch_change'],
                         ['on', 'off'])

    def test_off_works_when_the_settings_or_state_folder_are_bad(self):
        self.setup_done()
        self.assertEqual(controls.on(self.host(answer='turn on')), 0)
        stray = self.state() / 'stray'
        stray.symlink_to(self.root)
        host = self.host()
        self.assertEqual(controls.off(host), 0)
        self.assertFalse(installer.switch_on(self.state()))
        self.assertIn('needs repair', host.stdout.getvalue())
        stray.unlink()
        self.assertEqual(controls.on(self.host(answer='turn on')), 0)
        config = self.repo / 'config' / 'local.json'
        config.unlink()
        os.mkfifo(config)
        self.assertEqual(controls.off(self.host()), 0)
        self.assertFalse(installer.switch_on(self.state()))

    def busy(self):
        """One queued message and one running wake."""
        root, audit, _ = launcher._state(self.block())
        store = MessageStore(root / 'messages.db', None, audit)
        with sqlite3.connect(store.path) as db:
            columns = [row for row in db.execute('PRAGMA table_info(messages)')]
            values = {name: ('x' if kind.upper().startswith('TEXT') else 1)
                      for _, name, kind, required, default, key in columns
                      if name in ('target', 'body') or required and default is None and not key}
            db.execute(f"INSERT INTO messages ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                       list(values.values()))
        with sqlite3.connect(root / 'lifecycle.db') as db:
            db.execute('CREATE TABLE wakes (wake TEXT PRIMARY KEY, session TEXT, state TEXT, created REAL)')
            db.execute("INSERT INTO wakes VALUES ('w', 's', 'running', 1)")
        return root

    def stopped(self, root):
        with sqlite3.connect(root / 'messages.db') as db:
            held = db.execute('SELECT held FROM messages').fetchall()
        with sqlite3.connect(root / 'cancel.db') as db:
            cancelled = db.execute('SELECT * FROM cancel_requests_v2').fetchall()
        return held == [(1,)] and [row[:2] for row in cancelled] == [('s', 'w')]

    def test_off_stops_work_although_the_state_folder_is_damaged(self):
        def link(root):
            (root / 'stray').symlink_to(self.root)

        def corrupt(root):
            (root / 'audit.db').write_bytes(b'not a database' * 100)
        for damage in (link, corrupt):
            with self.subTest(damage.__name__):
                self.setup_done()
                self.assertEqual(controls.on(self.host(answer='turn on')), 0)
                root = self.busy()
                damage(root)
                host = self.host()
                self.assertEqual(controls.run(SimpleNamespace(action='off'), host), 0, host.stdout.getvalue())
                self.assertFalse(installer.switch_on(self.state()))
                self.assertTrue(self.stopped(root))
                shutil.rmtree(root)
                launcher._RESOLVED_STATE.clear()
                (self.repo / 'config' / 'local.json').unlink()

    def test_off_never_claims_a_switch_it_could_not_change(self):
        self.setup_done()
        self.assertEqual(controls.on(self.host(answer='turn on')), 0)
        root = self.busy()
        (root / 'switches.db').write_bytes(b'not a database' * 100)
        host = self.host()
        self.assertEqual(controls.run(SimpleNamespace(action='off'), host), 2)
        self.assertIn('could NOT be changed', host.stdout.getvalue())
        self.assertNotIn('switch is off', host.stdout.getvalue())
        self.assertTrue(self.stopped(root))

    def test_off_reads_settings_nested_too_deeply(self):
        self.setup_done()
        self.assertEqual(controls.on(self.host(answer='turn on')), 0)
        (self.repo / 'config' / 'local.json').write_text('[' * 200000)
        self.assertEqual(controls.off(self.host()), 0)
        self.assertFalse(installer.switch_on(self.state()))

    def test_nothing_is_queued_while_switched_off(self):
        self.setup_done()
        broker = launcher.build_broker(self.block(), 8000, include_wakes=False)
        broker.identity = lambda pid: type('R', (), {'provider': 'claude', 'session_id': 's'})()
        request = {'action': 'send_session_message', 'arguments': {
            'target': 't', 'body': 'b', 'classification': 'synthetic', 'thread': 'x', 'kind': 'question'}}
        with patch('agent_bridge.session_messaging.mcp_tools.tools') as tools:
            self.assertIn('switched off', broker.dispatch(1, request)['error'])
            tools.assert_not_called()

    def test_allow_and_remove_folder(self):
        config = self.repo / 'config' / 'local.json'
        self.setup_done()
        other = self.home / 'other'
        other.mkdir()
        self.assertEqual(controls.allow_folder(self.host(answer='allow'), str(other)), 1)
        self.assertNotIn('shared_folders', self.block()['wakes']['claude'])
        self.assertEqual(controls.allow_folder(self.host(answer=f'allow {other}'), str(other)), 0)
        self.assertEqual(self.block()['wakes']['claude']['shared_folders'], [str(other)])
        with self.assertRaises(safe_edit.Refused):
            controls.allow_folder(self.host(), str(self.home))
        self.assertEqual(controls.remove_folder(self.host(stdin=io.StringIO()), str(other)), 0)
        self.assertEqual(self.block()['wakes']['claude']['shared_folders'], [])
        _, audit, _ = launcher._state(self.block())
        rows = [r for r in audit.records() if r['event'] == 'folder_change']
        self.assertEqual([(r['reason'], r['digest']) for r in rows],
                         [(x, hashlib.sha256(str(other).encode()).hexdigest()) for x in ('on', 'off')])
        self.assertEqual(installer.uninstall(self.host()), 0)
        self.assertFalse(config.exists())

    def test_command_line_reaches_the_commands(self):
        with patch.object(controls, 'run', return_value=7) as run:
            for argv in (['setup', '--dry-run'], ['uninstall'], ['status'], ['on'], ['off'], ['deliver'],
                         ['broker-service'], ['allow-folder', '/x'], ['remove-folder', '/x']):
                self.assertEqual(launcher.main(['session-messaging', *argv]), 7)
            self.assertEqual(run.call_count, 9)


class InstallPathTests(HostCase):
    def desktop(self, *parts, folder=install_paths.DESKTOP):
        path = self.home.joinpath(*folder, *parts, 'claude.app', 'Contents', 'MacOS', 'claude')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('x')
        path.chmod(0o755)
        return path

    def test_only_the_two_trusted_layouts(self):
        accepted = lambda path: install_paths.accepted(str(path), self.home)
        self.assertEqual(accepted(self.claude), ('installer', '2.1.300'))
        self.assertEqual(accepted(self.desktop('2.1.301')), ('desktop', '2.1.301'))
        self.assertEqual(accepted(self.desktop('2.1.301', 'abc')), ('desktop', '2.1.301'))
        self.assertIsNone(accepted(self.desktop('latest')))
        self.assertIsNone(accepted(self.desktop('2.1.301', 'a', 'b')))
        link = self.claude.with_name('2.1.999')
        link.symlink_to(self.claude)
        self.assertIsNone(accepted(link))
        for target in (self.claude, self.claude.parent):
            mode = target.stat().st_mode
            target.chmod(mode | 0o020)
            self.assertIsNone(accepted(self.claude))
            target.chmod(mode)
        self.assertIsNone(install_paths.accepted(str(self.claude), self.home, uid=os.geteuid() + 1))

    def test_a_signed_app_copy_counts_wherever_the_app_keeps_it(self):
        accepted = lambda path: install_paths.accepted(str(path), self.home)
        path = self.desktop('new-folder', 'a', folder=install_paths.APP_FOLDER)
        with patch.object(install_paths.sys, 'platform', 'darwin'):
            with patch.object(install_paths, '_signed', return_value=False):
                self.assertIsNone(accepted(path))
            with patch.object(install_paths, '_signed', return_value=True) as signed, \
                    patch.object(install_paths, '_known_signed', return_value=False) as known:
                self.assertEqual(accepted(path), ('desktop', None))
                self.assertFalse(install_paths.is_installer_layout(str(path), self.home))
                self.assertIsNone(accepted(self.desktop('a', folder=('elsewhere',))))
                other = path.with_name('other')
                other.write_text('x')
                other.chmod(0o755)
                self.assertIsNone(accepted(other))
                cfg = {'state_dir': str(self.root / 'state'), 'claude_installed_paths': True}
                with patch.object(install_paths, 'account_home', return_value=self.home):
                    broker = launcher.build_broker(cfg, 8000)
                    process = Process(9, 8, '1', str(path), (str(path), '--args-from-env'), str(self.project))
                    app = Process(8, 1, '1', '/Applications/Claude.app/Contents/Helpers/disclaimer', ('disclaimer',), '/')
                    shell = Process(8, 1, '1', '/bin/zsh', ('zsh',), str(self.project))
                    signed.reset_mock()
                    # Under the lock nothing is asked, only remembered.
                    self.assertIsNone(broker._verified_mode('claude', process, (app,)))
                    signed.assert_not_called()
                    broker.look_first(str(path))
                    signed.assert_called_once()
                    known.return_value = True
                    self.assertEqual(broker._verified_mode('claude', process, (app,)), 'desktop')
                    self.assertIsNone(broker._verified_mode('claude', process, (shell,)))
                signed.reset_mock()
                folder = path.parents[3]
                folder.chmod(folder.stat().st_mode | 0o020)
                self.assertIsNone(accepted(path))
                signed.assert_not_called()
        with patch.object(install_paths.sys, 'platform', 'linux'), patch.object(install_paths, '_signed') as signed:
            self.assertIsNone(accepted(path))
            signed.assert_not_called()

    def test_the_signature_is_asked_about_once_for_an_unchanged_file(self):
        path = str(self.desktop('a', folder=install_paths.APP_FOLDER))
        done = subprocess.CompletedProcess((), 0)
        with patch.object(install_paths.subprocess, 'run', return_value=done) as run:
            self.assertTrue(install_paths._signed(path) and install_paths._signed(path))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][-1], str(Path(path).parents[2]))
            self.assertTrue(install_paths._known_signed(path))
            Path(path).write_text('changed')
            self.assertFalse(install_paths._known_signed(path))
            run.return_value = subprocess.CompletedProcess((), 3)
            self.assertFalse(install_paths._signed(path))
            run.side_effect = subprocess.TimeoutExpired('codesign', 4)
            self.assertFalse(install_paths._signed(path))

    def test_sessions_opened_together_share_one_look(self):
        path = str(self.desktop('a', folder=install_paths.APP_FOLDER))
        def slow(*args, **options):
            time.sleep(0.2)
            return subprocess.CompletedProcess((), 0)
        with patch.object(install_paths.subprocess, 'run', side_effect=slow) as run:
            found = []
            threads = [threading.Thread(target=lambda: found.append(install_paths._signed(path))) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((found, run.call_count), ([True] * 4, 1))
        self.assertLess(install_paths.SIGNATURE_SECONDS, launcher.SIGN_UP_SECONDS)
        self.assertLess(0.5 + launcher.SIGN_UP_SECONDS, 5)  # the hook's own limit

    def test_a_look_longer_than_the_wait_still_counts_for_the_next_session(self):
        path = str(self.desktop('a', folder=install_paths.APP_FOLDER))
        go = threading.Event()
        def slow(*args, **options):
            if not go.wait(min(options['timeout'], 10)):
                raise subprocess.TimeoutExpired('codesign', options['timeout'])
            return subprocess.CompletedProcess((), 0)
        with patch.object(install_paths.subprocess, 'run', side_effect=slow) as run, \
                patch.object(install_paths, 'SIGNATURE_SECONDS', 0.05):
            self.assertFalse(install_paths._signed(path))
            self.assertFalse(install_paths._signed(path))
            go.set()
            look = install_paths._looks[path]
            look.join(5)
            self.assertFalse(look.is_alive())
            self.assertTrue(install_paths._known_signed(path))
            self.assertEqual(run.call_count, 1)
        self.assertGreater(install_paths.LOOK_SECONDS, 10 * install_paths.SIGNATURE_SECONDS)

    def test_a_file_changed_during_the_look_does_not_count(self):
        path = str(self.desktop('a', folder=install_paths.APP_FOLDER))
        def change(*args, **options):
            Path(path).write_text('changed during the look')
            return subprocess.CompletedProcess((), 0)
        with patch.object(install_paths.subprocess, 'run', side_effect=change):
            self.assertFalse(install_paths._signed(path))

    def test_the_apps_copies_are_asked_about_before_a_session_needs_them(self):
        moved = str(self.desktop('new-folder', 'a', folder=install_paths.APP_FOLDER))
        self.desktop('a', folder=('elsewhere',))
        with patch.object(install_paths.sys, 'platform', 'darwin'), \
                patch.object(install_paths, '_signed', return_value=True) as signed:
            install_paths.look_ahead(self.home)
        self.assertEqual([call.args[0] for call in signed.call_args_list], [moved])
        with patch.object(install_paths.sys, 'platform', 'linux'), patch.object(install_paths, 'accepted') as asked:
            install_paths.look_ahead(self.home)
            asked.assert_not_called()

    def test_looks_ahead_are_made_one_at_a_time(self):
        for name in ('a', 'b', 'c'):
            self.desktop('new-folder', name, folder=install_paths.APP_FOLDER)
        now, most = [], []
        def slow(*args, **options):
            now.append(1)
            most.append(len(now))
            time.sleep(0.1)
            now.pop()
            return subprocess.CompletedProcess((), 0)
        with patch.object(install_paths.sys, 'platform', 'darwin'), \
                patch.object(install_paths, 'SIGNATURE_SECONDS', 0.01), \
                patch.object(install_paths.subprocess, 'run', side_effect=slow):
            install_paths.look_ahead(self.home)
        self.assertEqual(most, [1, 1, 1])

    @unittest.skipUnless(sys.platform == 'darwin', 'codesign is part of macOS')
    def test_macos_refuses_programs_anthropic_did_not_sign(self):
        path = self.desktop('a', folder=install_paths.APP_FOLDER)
        self.assertFalse(install_paths._signed(str(path)))
        shutil.copyfile('/bin/ls', path)
        self.assertFalse(install_paths._signed(str(path)))
        # The requirement itself must be readable, or everything is refused.
        check = subprocess.run(['/usr/bin/csreq', f'-r={install_paths._REQUIREMENT}', '-t'],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_newest_skips_untrusted_versions(self):
        self.install('2.1.400').chmod(0o777)
        self.assertEqual(install_paths.newest_installer(self.home), str(self.claude))

    def test_a_new_version_registers_without_an_edit(self):
        cfg = {'state_dir': str(self.root / 'state'), 'claude_installed_paths': True}
        with patch.object(install_paths, 'account_home', return_value=self.home):
            broker = launcher.build_broker(cfg, 8000)
            newer = str(self.install('2.1.500'))
            process = Process(9, 8, '1', newer, (newer,), str(self.project))
            shell = Process(8, 1, '1', '/bin/zsh', ('zsh',), str(self.project))
            self.assertEqual(broker._verified_mode('claude', process, (shell,)), 'tui')
            stray = Process(9, 8, '1', str(self.root / 'claude'), ('claude',), str(self.project))
            self.assertIsNone(broker._verified_mode('claude', stray, (shell,)))
        plain = launcher.build_broker({'state_dir': str(self.root / 'state2')}, 8000)
        self.assertEqual(plain.verified, {})


class ServiceTests(HostCase):
    def test_definition(self):
        for kind, action in services.ACTIONS.items():
            value = plistlib.loads(services.plist_bytes(kind, '/a/agent-bridge', '/a/python'))
            self.assertEqual(value['ProgramArguments'], ['/a/agent-bridge', 'session-messaging', action])
            self.assertEqual(value['KeepAlive'], {'SuccessfulExit': False})
            self.assertEqual(value['EnvironmentVariables'], {'AGENT_BRIDGE_PYTHON': '/a/python'})
            self.assertTrue(value['RunAtLoad'] and value['ThrottleInterval'])
            self.assertNotIn('UserName', value)

    def test_launchctl_stays_in_the_user_domain(self):
        calls = []

        def run(argv, **options):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1 if argv[1] == 'print' else 0, b'', b'')

        manager = LaunchctlManager(501, run=run, sleep=lambda s: None)
        self.assertEqual(manager.state('l'), 'absent')
        manager.load('l', '/p')
        manager.unload('l')
        self.assertIn(['/bin/launchctl', 'bootstrap', 'gui/501', '/p'], calls)
        self.assertTrue(all('system' not in ' '.join(argv) for argv in calls))
        with self.assertRaises(RuntimeError):
            LaunchctlManager(0, run=run).load('l', '/p')

    def test_hook_command_keeps_the_caller_as_parent_and_stays_harmless(self):
        host = self.host()
        command = installer.hook_command(host)
        done = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stdout.split(), [str(os.getpid()), sys.executable, 'session-hook', 'start'])
        host.program.unlink()
        done = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, '', ''))

    def test_real_hook_is_silent_when_the_service_is_down(self):
        repo = Path(__file__).resolve().parents[1]
        config = self.root / 'hook-config.json'
        config.write_text(json.dumps({'session_messaging': {
            'enabled': True, 'socket': str(self.root / 'absent.sock')}}))
        command = installer.hook_command(self.host(repo=repo))
        done = subprocess.run(['/bin/sh', '-c', command], input='{"session_id":"abc"}', text=True,
                              capture_output=True, timeout=30,
                              env={'HOME': str(self.home), 'PATH': '/usr/bin:/bin',
                                   'AGENT_BRIDGE_CONFIG': str(config)})
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, '', ''))

    def test_stale_socket(self):
        path = str(self.root / 'b.sock')
        self.assertTrue(services.clear_stale_socket(path))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            server.listen()
            self.assertFalse(services.clear_stale_socket(path))
        self.assertTrue(services.clear_stale_socket(path))
        self.assertFalse(os.path.exists(path))

    def test_a_slow_or_vanished_socket_does_not_stop_the_service(self):
        path = str(self.root / 'b.sock')
        for error, free in ((TimeoutError(), False), (FileNotFoundError(), True)):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(path)
                with patch.object(services.socket.socket, 'connect', side_effect=error, create=True):
                    self.assertIs(services.clear_stale_socket(path), free)
            os.unlink(path)

    def test_broker_waits_while_off_and_ends_when_disabled(self):
        states = iter([({'enabled': True, 'state_dir': str(self.root / 's')}, 1), ({}, 1)])
        said = []
        with patch.object(launcher, 'build_broker') as build:
            self.assertEqual(services.run_broker(threading.Event(), lambda: next(states), said.append,
                                                 poll=0.01), 0)
        build.assert_not_called()
        self.assertEqual(said, ['session messaging is disabled'])

    def test_delivery_owns_nothing_while_off(self):
        cfg = {'enabled': True, 'state_dir': str(self.root / 's')}
        root, _, switches = launcher._state(cfg)
        stop, built, said = threading.Event(), [], []

        def build(*args):
            built.append(args)
            raise RuntimeError('Lifecycle database already owned')

        def load():
            if load.count:
                stop.set()
            load.count += 1
            return cfg, 1
        load.count = 0
        self.assertEqual(services.run_delivery(stop, load, said.append, poll=0.01, build=build), 0)
        self.assertEqual((built, said), ([], []))

    def test_delivery_stops_between_messages_when_switched_off(self):
        cfg = {'enabled': True, 'state_dir': str(self.root / 's')}
        _, _, switches = launcher._state(cfg)
        switches.approval_verifier = lambda ref: True
        switches.set_global(True, 'test')
        stop = threading.Event()

        def deliver_once(coordinator, until):
            self.assertFalse(until.is_set())
            coordinator.switches.set_global(False)
            self.assertTrue(until.is_set())
            stop.set()

        with patch.object(launcher, 'deliver_once', deliver_once):
            self.assertEqual(services.run_delivery(stop, lambda: (cfg, 8000), lambda text: None, poll=0), 0)
        launcher.build_coordinator(cfg, 8000).lifecycle.close()  # ownership was released

    def test_egress_schema_is_unchanged_by_the_move(self):
        text = json.dumps(claude_egress('m'), sort_keys=True)
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(),
                         '2c1e699ea6358cd0a0aa9dcbd034b89505e7676471a322f748745e822c0f1c58')


if __name__ == '__main__':
    unittest.main()
