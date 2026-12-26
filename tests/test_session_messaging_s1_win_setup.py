"""Setup, uninstall and the sign-in tasks on real Windows, with a stand-in for the task service."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from agent_bridge.session_messaging import account

REPO = Path(__file__).resolve().parents[1]
ORIGINAL = b'{\r\n  "model": "x",\r\n  "hooks": {"PreToolUse": []},\r\n  "z": "\\u00e9"\r\n}\r\n'
TASK = '{http://schemas.microsoft.com/windows/2004/02/mit/task}'


class Terminal(io.StringIO):
    def isatty(self):
        return True


class FakeManager:
    def __init__(self):
        self.loaded = {}

    def state(self, label):
        return self.loaded.get(label, 'absent')

    def load(self, label, path):
        self.loaded[label] = 'running'

    def unload(self, label):
        self.loaded.pop(label, None)


@unittest.skipUnless(sys.platform == 'win32', 'uses real Windows files')
class WindowsSetupTests(unittest.TestCase):
    def setUp(self):
        from agent_bridge.session_messaging import installer
        self.home = Path(tempfile.mkdtemp(prefix='ab home ')).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.repo = self.home / 'repo'
        shutil.copytree(REPO / 'bin', self.repo / 'bin')
        (self.repo / 'config').mkdir()
        claude = self.home / '.local' / 'share' / 'claude' / 'versions' / '2.1.300'
        claude.parent.mkdir(parents=True)
        claude.write_bytes(b'MZ')
        (self.home / '.claude').mkdir()
        self.settings = self.home / '.claude' / 'settings.json'
        self.settings.write_bytes(ORIGINAL)
        self.project = self.home / 'project'
        self.project.mkdir()
        self.manager = FakeManager()
        # GitHub's Windows runners are elevated.
        elevated = patch.object(installer, '_elevated', lambda: False)
        elevated.start()
        self.addCleanup(elevated.stop)

    def host(self, answer='yes'):
        from agent_bridge.session_messaging.host import Host
        return Host(home=self.home, repo=self.repo, config_path=self.repo / 'config' / 'local.json',
                    python=account.python(), manager=self.manager, platform='win32',
                    stdin=Terminal(answer + '\n'), stdout=Terminal(), env={}, pid=500,
                    rows=lambda: {500: (400, 'python.exe', 'python.exe x'), 400: (0, 'cmd.exe', 'cmd.exe')},
                    durable=lambda path: True)

    def setup_done(self):
        from agent_bridge.session_messaging import installer
        host = self.host()
        self.assertEqual(installer.setup(host, [str(self.project)]), 0, host.stdout.getvalue())
        return host

    def test_the_desktop_apps_program_can_sign_up_and_its_window_is_no_session(self):
        from agent_bridge.session_messaging import install_paths, launcher
        from agent_bridge.session_messaging.broker import Process
        from agent_bridge.session_messaging.providers import app_window, executable_matches
        def program(*parts):
            path = self.home.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'MZ')
            return path
        folder = install_paths.WINDOWS_DESKTOP
        good = program(*folder, '2.1.355', '081c14f6eb49', 'claude.exe')
        self.assertEqual(install_paths.accepted(good, self.home), ('desktop', '2.1.355'))
        self.assertFalse(install_paths.is_installer_layout(str(good), self.home))
        self.assertTrue(install_paths.is_app_copy(good))
        for parts in ((*folder, 'latest', 'claude.exe'), (*folder, '2.1.355', 'a', 'b', 'claude.exe'),
                      (*folder, '2.1.355', 'other.exe'),
                      ('AppData', 'Local', 'Claude-Data', 'claude_other', 'claude-code', '2.1.355', 'claude.exe')):
            with self.subTest(parts=parts):
                self.assertIsNone(install_paths.accepted(program(*parts), self.home))

        apps = Path(os.environ['ProgramFiles'], 'WindowsApps')
        window = apps / 'Claude_19.56994.1.0_arm64__pzs8sxrjxfjjc' / 'app' / 'Claude.exe'
        self.assertTrue(app_window(window))
        self.assertFalse(executable_matches(window, 'claude'))
        with patch.dict(os.environ, {'ProgramW6432': os.environ['ProgramFiles'], 'ProgramFiles': r'C:\Program Files (x86)'}):
            self.assertTrue(app_window(window))  # as a 32-bit program sees it
        for path in (good, self.home / 'WindowsApps' / window.parent.parent.name / 'app' / 'Claude.exe',
                     apps / 'Claude_19.56994.1.0_arm64__other' / 'app' / 'Claude.exe', window.parent / 'x' / 'Claude.exe'):
            with self.subTest(path=path):
                self.assertFalse(app_window(path))
                self.assertTrue(executable_matches(path, 'claude'))

        cfg = {'state_dir': str(self.home / 'state'), 'claude_installed_paths': True}
        with patch.object(install_paths, 'account_home', return_value=self.home):
            broker = launcher.build_broker(cfg, 8000)
            app = Process(8, 1, '1', str(window), ('Claude.exe',), str(self.home))
            shell = Process(8, 1, '1', r'C:\Windows\System32\cmd.exe', ('cmd.exe',), str(self.home))
            def mode(*arguments, above=app):
                return broker._verified_mode('claude', Process(9, 8, '1', str(good), (str(good), *arguments), str(self.project)), (above,))
            self.assertEqual(mode('--session-id', 'x'), 'desktop')
            self.assertEqual(mode('--resume', 'x'), 'desktop')
            self.assertIsNone(mode('-p'))
            self.assertIsNone(mode(above=shell))

    def test_setup_then_uninstall_puts_everything_back(self):
        from agent_bridge.session_messaging import installer, services
        from agent_bridge.session_messaging.win_sandbox import READ_TREE, Grants
        host = self.setup_done()
        document = json.loads(self.settings.read_bytes())
        self.assertEqual(document['hooks']['SessionStart'], [{'hooks': [{
            'type': 'command', 'command': account.python(),
            'args': ['-P', str(self.repo / 'bin' / 'agent-bridge.py'), 'session-hook', 'start'], 'timeout': 5}]}])
        self.assertEqual(document['z'], '\u00e9')
        self.assertEqual(set(self.manager.loaded), set(services.LABELS.values()))
        again = self.host()
        self.assertEqual(installer.setup(again, [str(self.project)]), 0)
        self.assertIn('Nothing to change', again.stdout.getvalue())
        host = self.host()
        # The rule a wake leaves on an allowed folder.
        Grants(host.state_dir(host.block()) / 'grants').lasting(self.project, READ_TREE)
        self.assertEqual(installer.uninstall(host, delete_data=True), 0, host.stdout.getvalue())
        self.assertIn('Take back the read rules', host.stdout.getvalue())
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertEqual(self.manager.loaded, {})
        self.assertFalse((self.repo / 'config' / 'local.json').exists())
        left = [str(path) for path in (self.home / '.agent-bridge').rglob('*')]
        self.assertEqual(left, [])

    def test_setup_and_status_look_for_every_program_that_is_started(self):
        from agent_bridge.session_messaging import installer, safe_edit, status
        host = self.setup_done()
        self.assertTrue(status._hook(host)[0], status._hook(host))
        there = os.access
        for name in (Path(host.starter).name, 'pythonw.exe'):
            with self.subTest(name=name), patch.object(
                    os, 'access', lambda path, mode, name=name: Path(path).name != name and there(path, mode)):
                self.assertFalse(status._hook(host)[0])
                with self.assertRaises(safe_edit.Refused):
                    installer.setup(self.host(), [str(self.project)])

    def test_a_service_and_a_terminal_use_the_same_python(self):
        from agent_bridge.session_messaging import runner
        program = Path(account.python())
        self.assertEqual(program, Path(os.path.realpath(sys._base_executable)))
        seen = runner.identity(True, False, 'policy')
        with patch.object(sys, '_base_executable', str(program.with_name('pythonw.exe'))), \
             patch.object(sys, 'executable', str(program.with_name('pythonw.exe'))):
            self.assertEqual(Path(account.python()), program)
            self.assertEqual(runner.identity(True, False, 'policy'), seen)

    def test_a_link_to_python_is_followed(self):
        program, link = account.python(), self.home / 'python3.exe'
        try:
            link.symlink_to(program)
        except OSError:
            self.skipTest('this account may not make links')
        with patch.object(sys, '_base_executable', str(link)):
            self.assertEqual(account.python(), program)

    def test_uninstall_leaves_other_hooks_that_start_the_same_python(self):
        from agent_bridge.session_messaging import installer
        self.setup_done()
        document = json.loads(self.settings.read_bytes())
        other = {'hooks': [{'type': 'command', 'command': account.python(), 'args': ['other.py']}]}
        document['hooks']['SessionStart'].append(other)
        self.settings.write_text(json.dumps(document))
        host = self.host()
        self.assertEqual(installer.uninstall(host), 0, host.stdout.getvalue())
        self.assertEqual(json.loads(self.settings.read_bytes())['hooks']['SessionStart'], [other])

    def test_removing_a_folder_takes_back_its_read_rule(self):
        from agent_bridge.session_messaging import controls
        from agent_bridge.session_messaging.win_sandbox import READ_TREE, Grants
        host = self.setup_done()
        grants = Grants(host.state_dir(host.block()) / 'grants')

        def rules():
            return subprocess.run([r'C:\Windows\System32\icacls.exe', str(self.project)], check=True,
                                  capture_output=True).stdout.count(b'S-1-15-3-')

        before = rules()
        grants.lasting(self.project, READ_TREE)
        self.assertEqual(rules(), before + 1)
        host = self.host()
        self.assertEqual(controls.remove_folder(host, str(self.project)), 0, host.stdout.getvalue())
        self.assertEqual(rules(), before)

    def test_the_task_runs_python_without_a_window_and_comes_back(self):
        from agent_bridge.session_messaging import account, services
        host = self.host()
        root = ElementTree.fromstring(services.definition(host, 'broker'))
        action = root.find(f'{TASK}Actions/{TASK}Exec')
        self.assertEqual(Path(action.find(f'{TASK}Command').text).name, 'pythonw.exe')
        self.assertTrue(action.find(f'{TASK}Arguments').text.endswith('session-messaging broker-service'))
        self.assertIn(f'"{host.starter}"', action.find(f'{TASK}Arguments').text)
        self.assertEqual({item.text for item in root.iter(f'{TASK}UserId')}, {account.current()})
        self.assertEqual(root.find(f'.//{TASK}RunLevel').text, 'LeastPrivilege')
        self.assertEqual(root.find(f'.//{TASK}Interval').text, 'PT1M')
        self.assertEqual(root.find(f'.//{TASK}ExecutionTimeLimit').text, 'PT0S')

    def test_task_states_and_failures(self):
        from agent_bridge.session_messaging.services import TaskManager
        for answer, code, state in ((b'4\r\n', 0, 'running'), (b'3\r\n', 0, 'loaded'), (b'absent\r\n', 0, 'absent')):
            manager = TaskManager(run=lambda *a, **k: SimpleNamespace(returncode=code, stdout=answer))
            self.assertEqual(manager.state('x'), state)
        for answer, code in ((b'', 1), (b'', 0)):
            manager = TaskManager(run=lambda *a, **k: SimpleNamespace(returncode=code, stdout=answer))
            with self.assertRaises(RuntimeError):
                manager.state('x')
        self.assertEqual(TaskManager().state('com.agent-bridge.no-such-task'), 'absent')

    def test_an_edit_keeps_the_files_own_rules_and_refuses_links(self):
        from agent_bridge.session_messaging import safe_edit
        icacls = r'C:\Windows\System32\icacls.exe'
        subprocess.run([icacls, str(self.settings), '/grant', '*S-1-5-32-546:R'], check=True, capture_output=True)
        before = subprocess.run([icacls, str(self.settings)], check=True, capture_output=True).stdout
        safe_edit.write(safe_edit.read(self.settings), b'{}')
        self.assertEqual(self.settings.read_bytes(), b'{}')
        self.assertEqual(subprocess.run([icacls, str(self.settings)], check=True, capture_output=True).stdout, before)
        new = self.project / 'new.json'
        snapshot = safe_edit.read(new)
        new.write_bytes(b'mine')
        with self.assertRaises((OSError, safe_edit.Refused)):
            safe_edit.write(snapshot, b'{}')
        self.assertEqual(new.read_bytes(), b'mine')
        link = self.home / 'link'
        subprocess.run([r'C:\Windows\System32\cmd.exe', '/c', 'mklink', '/J', str(link), str(self.project)],
                       check=True, capture_output=True)
        with self.assertRaises(safe_edit.Refused):
            safe_edit.read(link / 'new.json')

    def test_the_hook_is_silent_quick_and_successful(self):
        for given in (b'', b'{"session_id": "x"}', b'not json'):
            done = subprocess.run([sys._base_executable, '-P', str(REPO / 'bin' / 'agent-bridge.py'),
                                   'session-hook', 'start'], input=given, capture_output=True, timeout=30)
            self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b'', b''))

    def test_an_assistant_above_us_is_recognised(self):
        from agent_bridge.session_messaging.host import is_provider_program, process_rows
        rows = process_rows()
        self.assertEqual(os.path.basename(rows[os.getpid()][1]).lower(), os.path.basename(account.python()).lower())
        self.assertIn(os.getppid(), rows)
        self.assertTrue(is_provider_program(r'C:\Users\x\.local\bin\claude.exe', r'claude.exe --resume'))
        self.assertFalse(is_provider_program(r'C:\Windows\System32\cmd.exe', 'cmd.exe'))


if __name__ == '__main__':
    unittest.main()
