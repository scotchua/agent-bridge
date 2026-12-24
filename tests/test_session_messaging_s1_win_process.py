"""Process identity and the live session record on real Windows."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

CHILD = 'import sys, time; print("up", flush=True); time.sleep(60)'


@unittest.skipUnless(sys.platform == 'win32', 'reads real Windows processes')
class WindowsProcessTests(unittest.TestCase):
    def setUp(self):
        from agent_bridge.session_messaging import win_process
        self.win = win_process
        self.folder = Path(tempfile.mkdtemp(prefix='ab proc ')).resolve()
        self.addCleanup(self._remove)

    def _remove(self):
        import shutil
        shutil.rmtree(self.folder, ignore_errors=True)

    def child(self, *arguments, **options):
        process = subprocess.Popen([sys.executable, '-c', CHILD, *arguments], cwd=self.folder,
                                   stdout=subprocess.PIPE, **options)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline().strip(), b'up')
        return process

    def test_every_fact_of_a_running_process(self):
        from agent_bridge.session_messaging.broker import ProcessTable
        arguments = ('two words', '', 'quo"te', 'back\\', 'caf\u00e9 \u6f22')
        # A venv's launcher starts the real interpreter as its own child, so
        # the process that runs the code is found by its arguments.
        process, table = self.child(*arguments), ProcessTable()
        found = next(p for pid in self.win.enumerate_pids()
                     if (p := table.get(pid)) is not None and p.argv[-5:] == arguments)
        self.assertEqual(os.path.normcase(found.cwd), os.path.normcase(str(self.folder)))
        self.assertEqual(found.executable, table.executable(found.pid))
        self.assertTrue(found.executable.lower().endswith('.exe'))
        self.assertEqual(found.start, self.win.start(found.pid))
        self.assertIn(os.getpid(), (found.ppid, table.get(process.pid).ppid))
        self.assertEqual(self.win.owner(found.pid), self.win.owner())
        self.assertTrue(table.may_be_local(found.pid))

    def test_a_system_program_is_not_taken_for_a_session(self):
        from agent_bridge.session_messaging.broker import IdentityBroker, ProcessTable, Provider
        from agent_bridge.session_messaging.providers import executable_matches
        from agent_bridge.session_messaging.registry import SessionRecord
        table = ProcessTable()
        broker = IdentityBroker(SimpleNamespace(), {'claude': Provider(lambda p: executable_matches(p, 'claude'), None, None)}, {}, table)
        hidden = [pid for pid in self.win.enumerate_pids() if table.executable(pid) is None]
        self.assertTrue(hidden)
        for pid in hidden:
            self.assertTrue(broker._moved(SessionRecord('claude', 'one', pid, 2, 'claude.exe', 'C:', '5')), pid)

    def test_a_running_program_set_aside_by_an_update_keeps_its_name(self):
        from agent_bridge.session_messaging.broker import ProcessTable
        from agent_bridge.session_messaging.providers import executable_matches
        import shutil
        program = self.folder / 'claude.exe'
        shutil.copyfile(os.path.join(os.environ['SystemRoot'], 'System32', 'cmd.exe'), program)
        process = subprocess.Popen([str(program), '/d', '/q', '/k'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.addCleanup(process.stdin.close)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        table = ProcessTable()
        before = table.get(process.pid)
        self.assertEqual(Path(before.executable), program)
        aside = self.folder / 'claude.exe.old.1798055518413.2348'
        program.rename(aside)
        program.write_bytes(b'the new version')
        self.assertEqual(table.get(process.pid), before)
        self.assertEqual(table.executable(process.pid), before.executable)
        self.assertTrue(self.win.image_name(process.pid).endswith('\\claude.exe'))
        for name in ('claude.exe.old', 'claude.exe.old.1x', 'other.old.1.2'):
            self.assertEqual(self.win._started_as(name), name)
        self.assertTrue(executable_matches(self.win._started_as(str(aside)), 'claude'))

    def test_a_process_that_ended_is_gone_even_while_its_handle_is_open(self):
        from agent_bridge.session_messaging.broker import ProcessTable
        from agent_bridge.session_messaging.registry import pid_absent
        from agent_bridge.session_messaging.tracker import _pid_alive
        process = self.child()
        self.assertFalse(pid_absent(process.pid))
        self.assertTrue(_pid_alive(process.pid))
        process.kill()
        process.wait(10)
        self.assertTrue(pid_absent(process.pid))
        self.assertFalse(_pid_alive(process.pid))
        self.assertIsNone(ProcessTable().get(process.pid))
        self.assertIsNone(self.win.executable(process.pid))
        self.assertFalse(ProcessTable().may_be_local(process.pid))

    def test_another_accounts_process_is_there_but_not_ours(self):
        from agent_bridge.session_messaging.broker import ProcessTable
        self.assertFalse(self.win.absent(4))  # the System process
        self.assertIsNone(ProcessTable().get(4))

    def test_when_any_process_started_even_one_we_may_not_open(self):
        from agent_bridge.session_messaging.broker import ProcessTable, computer_run
        own, table = os.getpid(), ProcessTable()
        self.assertEqual(self.win.listed_start(own), self.win.start(own))
        # An administrator, as on GitHub, may open the System process.
        self.assertIn(self.win.start(4), (None, self.win.listed_start(4)))
        self.assertEqual(computer_run(), self.win.listed_start(4))
        self.assertLessEqual(int(computer_run()), int(self.win.start(own)))
        hidden = [pid for pid in self.win.enumerate_pids() if self.win.start(pid) is None and not self.win.absent(pid)]
        if self.win.start(4) is None:
            self.assertTrue(hidden)
        self.assertEqual([pid for pid in hidden if table.start(pid) is None and not self.win.absent(pid)], [])
        gone = self.child()
        self.assertIsNotNone(table.start(gone.pid))
        gone.kill()
        gone.wait(10)
        self.assertIsNone(table.start(gone.pid))  # its handle is still open
        self.assertIsNone(self.win.listed_start(0xFFFFFFF0))

    def test_every_process_can_be_told_from_claude(self):
        from agent_bridge.session_messaging.broker import IdentityBroker, ProcessTable
        from agent_bridge.session_messaging.providers import executable_matches
        table, provider = ProcessTable(), SimpleNamespace(matches=lambda path: executable_matches(path, 'claude'))
        broker = SimpleNamespace(processes=table)
        closed = [pid for pid in self.win.enumerate_pids() if table.executable(pid) is None]
        self.assertIn(4, closed)
        self.assertEqual([pid for pid in closed if table.may_be_local(pid)
                          and not IdentityBroker._harmless_without_path(broker, provider, pid)], [])
        # One we may open gives the same file under either name.
        own = self.win.image_name(os.getpid())
        self.assertEqual(os.path.basename(own).lower(), os.path.basename(self.win.executable(os.getpid())).lower())
        gone = self.child()
        gone.kill()
        gone.wait(10)
        self.assertFalse(IdentityBroker._harmless_without_path(broker, provider, 0xFFFFFFF0))

    def test_versioned_claude_programs_are_claude(self):
        from agent_bridge.session_messaging.providers import executable_matches
        for path in (r'C:\Users\a\.local\share\claude\versions\2.1.300.exe', r'C:\x\Claude\Versions\2.1.300',
                     r'\Device\HarddiskVolume3\x\claude\versions\2.1.300.EXE', r'C:\x\Claude.exe'):
            self.assertTrue(executable_matches(path, 'claude'), path)
        for path in (r'C:\x\2.1.300.exe', r'C:\claude\versions\setup.exe', 'Windows', ''):
            self.assertFalse(executable_matches(path, 'claude'), path)

    def test_the_environment_of_a_child(self):
        process = self.child(env={**os.environ, 'AB_PROOF': 'x=y \u6f22', 'AB_EMPTY': ''})
        environment = self.win.environment(process.pid)
        self.assertEqual((environment['AB_PROOF'], environment['AB_EMPTY']), ('x=y \u6f22', ''))

    def test_the_account_home_ignores_the_environment(self):
        code = 'from agent_bridge.session_messaging.win_process import account_home; print(account_home())'
        said = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30,
                              env={**os.environ, 'USERPROFILE': str(self.folder), 'HOME': str(self.folder),
                                   'PYTHONPATH': os.pathsep.join(sys.path)})
        self.assertEqual(said.stdout.strip(), self.win.account_home(), said.stderr)
        self.assertTrue(os.path.isdir(self.win.account_home()))


@unittest.skipUnless(sys.platform == 'win32', 'reads real Windows files')
class WindowsRecordTests(unittest.TestCase):
    def setUp(self):
        from agent_bridge.session_messaging import win_process
        from agent_bridge.session_messaging.broker import Process
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name).resolve()
        self.sessions = self.home / '.claude' / 'sessions'
        self.sessions.mkdir(parents=True)
        self.process = Process(os.getpid(), 1, win_process.start(os.getpid()), sys.executable, ('claude',), str(self.home))
        self.path = self.sessions / f'{os.getpid()}.json'
        self.write()

    def write(self, **changes):
        self.path.write_text(json.dumps({'pid': os.getpid(), 'sessionId': 'abc-1', 'procStart': self.process.start,
                                         **changes}), 'utf-8')

    def session(self):
        from agent_bridge.session_messaging.session_store import claude_session
        return claude_session(self.process, home=str(self.home))

    def icacls(self, path, *arguments):
        subprocess.run(['icacls', str(path), *arguments], check=True, capture_output=True, timeout=30)

    def test_the_record_of_exactly_this_process(self):
        self.assertEqual(self.session(), 'abc-1')
        for changes in ({'procStart': str(int(self.process.start) + 1)}, {'procStart': int(self.process.start)},
                        {'procStart': None}, {'pid': 4}, {'sessionId': '../x'}, {'padding': 'x' * 70000}):
            self.write(**changes)
            self.assertIsNone(self.session(), changes)

    def test_a_record_someone_else_could_change_is_refused(self):
        self.icacls(self.path, '/grant', '*S-1-1-0:(R)')
        self.assertEqual(self.session(), 'abc-1')  # reading it is harmless
        self.icacls(self.path, '/grant', '*S-1-1-0:(W)')
        self.assertIsNone(self.session())
        self.icacls(self.path, '/remove', '*S-1-1-0')
        self.assertEqual(self.session(), 'abc-1')
        self.icacls(self.sessions, '/grant', '*S-1-1-0:(DC)')
        self.assertIsNone(self.session())

    def test_no_link_is_followed(self):
        real = self.home / 'elsewhere'
        self.sessions.rename(real)
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(self.sessions), str(real)], check=True, capture_output=True, timeout=30)
        self.assertTrue(self.path.exists())
        self.assertIsNone(self.session())
        os.rmdir(self.sessions)
        real.rename(self.sessions)
        self.assertEqual(self.session(), 'abc-1')
        os.link(self.path, self.home / 'second-name')
        self.assertIsNone(self.session())


if __name__ == '__main__':
    unittest.main()
