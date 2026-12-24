"""Linux: the sandbox, its services and setup. The sandbox tests are real, so
they need bubblewrap; nothing here starts Claude or uses a sign-in."""
import errno
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_bridge.session_messaging import (account, installer, linux_sandbox, safe_edit, safety_check, services,
                                            session_store, spawn, status, tracker)
from agent_bridge.session_messaging.broker import IdentityBroker, ProcessTable
from agent_bridge.session_messaging.claude_egress import DEFAULT_CLAUDE_MODEL
from agent_bridge.session_messaging.providers import executable_matches
from test_session_messaging_s1_setup import ORIGINAL, HostCase

LINUX = sys.platform.startswith('linux')
PROBLEM = linux_sandbox.problem() if LINUX else 'not Linux'


@unittest.skipUnless(LINUX, 'Linux only')
class ProtectedProcessTests(unittest.TestCase):
    """Each login has programs whose path the kernel hides even from their own account."""

    def protected(self, argv0):
        code = ('import ctypes, sys, time; ctypes.CDLL(None).prctl(4, 0); '  # PR_SET_DUMPABLE
                'print("ready", flush=True); time.sleep(60)')
        child = subprocess.Popen([argv0, '-c', code], executable=sys.executable, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline(), 'ready\n')
        return child.pid

    def test_it_is_judged_by_what_it_was_started_as(self):
        if os.geteuid() == 0:
            self.skipTest('nothing is hidden from root')
        table = ProcessTable()
        broker = IdentityBroker(SimpleNamespace(), {}, process_table=table)
        provider = SimpleNamespace(matches=lambda path: executable_matches(path, 'claude'))
        for argv0, harmless in (('/usr/lib/systemd/systemd', True), ('(sd-pam)', True), ('claude', False),
                                ('/home/me/.local/share/claude/versions/2.1.300', False)):
            with self.subTest(argv0=argv0):
                pid = self.protected(argv0)
                self.assertIsNone(table.executable(pid))
                self.assertEqual(table.exec_identity(pid)[0], argv0)
                self.assertIs(broker._harmless_without_path(provider, pid), harmless)

    def test_the_programs_of_this_login_are_not_taken_for_a_session(self):
        table, uid = ProcessTable(), os.geteuid()
        broker = IdentityBroker(SimpleNamespace(), {}, process_table=table)
        provider = SimpleNamespace(matches=lambda path: executable_matches(path, 'claude'))
        for name in ('systemd', '(sd-pam)'):
            for pid in tracker.enumerate_pids():
                try:
                    folder = Path('/proc') / str(pid)
                    if os.stat(folder).st_uid != uid or (folder / 'comm').read_text().strip() != name:
                        continue
                except OSError:
                    continue
                with self.subTest(name=name):
                    self.assertTrue(table.executable(pid) or broker._harmless_without_path(provider, pid))

    def test_a_hidden_path_without_that_mark_stays_unknown(self):
        real = os.readlink
        with patch.object(os, 'readlink', side_effect=lambda path, **k: (_ for _ in ()).throw(PermissionError())
                          if str(path).endswith('/exe') else real(path, **k)):
            self.assertIsNone(ProcessTable().exec_identity(os.getpid()))


@unittest.skipIf(PROBLEM, PROBLEM)
class LinuxSandboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(os.path.realpath(temp.name))
        for name in ('shared', 'private', 'tmp'):
            (self.base / name).mkdir()
        for name in ('shared/a.txt', 'private/b.txt'):
            (self.base / name).write_text('x')
        (self.base / 'shared/link').symlink_to(self.base / 'private/b.txt')
        self.python = account.python()

    def argv(self, code, *arguments, read=()):
        return linux_sandbox.command((self.python, '-I', '-S', '-c', code, *map(str, arguments)),
                                     python=self.python, read=(self.base / 'shared', *read),
                                     write=(self.base / 'tmp',), cwd=self.base / 'tmp')

    def run_code(self, code, *arguments, **options):
        return subprocess.run(self.argv(code, *arguments, **options), capture_output=True, text=True,
                              timeout=30, env={})

    def start(self, code, *arguments):
        pid = spawn.spawn_wake(self.argv(code, *arguments), {}, self.base, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, sandbox=True)
        self.addCleanup(self.finish, pid)
        return pid

    def finish(self, pid):
        spawn.release(pid)
        try:
            spawn.reap(pid)
        except ChildProcessError:
            pass

    def wait_for(self, check):
        deadline = time.monotonic() + 15
        while not check():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)

    def test_only_what_is_named_is_there(self):
        done = self.run_code('import os,sys\nprint(open(sys.argv[1]).read(), os.listdir(sys.argv[2]))',
                             self.base / 'shared/a.txt', self.base)
        self.assertEqual(done.stdout.split(' ', 1)[0], 'x', done.stderr)
        self.assertEqual(sorted(eval(done.stdout.split(' ', 1)[1])), ['shared', 'tmp'])
        for name in ('shared/link', 'private/b.txt'):
            self.assertIn('FileNotFoundError',
                          self.run_code('import sys;open(sys.argv[1])', self.base / name).stderr)

    def test_a_path_through_a_link_is_refused(self):
        (self.base / 'alias').symlink_to(self.base / 'private')
        with self.assertRaises(ValueError):
            self.argv('', read=(self.base / 'alias',))

    def test_the_kernel_names_every_process_and_stops_them_all(self):
        listing = self.base / 'tmp/pids'
        pid = self.start(
            'import os,sys,time\n'
            'def stay():\n'
            '    with open(sys.argv[1],"a") as out: out.write(f"{os.getpid()}\\n")\n'
            '    time.sleep(60)\n'
            'if os.fork()==0:\n'
            '    os.setsid()\n'
            '    if os.fork()==0: stay()\n'
            '    os._exit(0)\n'
            'stay()', listing)
        self.wait_for(lambda: listing.exists() and len(listing.read_text().split()) == 2)
        name = linux_sandbox.marker(pid)
        pids = linux_sandbox.outside(name, [int(line) for line in listing.read_text().split()])
        self.assertEqual(len(pids), 2)
        self.assertFalse(linux_sandbox.contains(name, os.getpid()))
        tree = tracker.WakeProcessTree(ProcessTable(), tracker.enumerate_pids, tracker.read_env, os.kill,
                                       store=self.base / 'db', clock=time.monotonic, sleep=time.sleep)
        tree.bind_launch('w', pid)
        for inside in pids:
            self.assertTrue(tree.proves_descendant('w', inside, pid))
        self.assertFalse(tree.proves_descendant('w', os.getpid(), pid))
        tree.terminate('w', [])
        for inside in pids:
            self.assertFalse(linux_sandbox.contains(name, inside))
        self.finish(pid)
        self.assertTrue(tree.confirm_none_survive('w'))

    def test_a_marker_dies_with_its_sandbox(self):
        pid = self.start('import time;time.sleep(60)')
        first, start, space, boot = json.loads(linux_sandbox.marker(pid))
        name = lambda **other: json.dumps([*{'first': first, 'start': start, 'space': space, 'boot': boot,
                                             **other}.values()])
        later = str(int(start) + 1)
        mine = linux_sandbox._namespace(os.getpid())
        # Another start, and another process's space, are not this sandbox.
        for other in (name(start=later), name(space=mine), name(boot='an earlier run')):
            self.assertFalse(linux_sandbox.contains(other, first))
        # The same number and time after a restart name another process.
        for other in (name(start=later), name(boot='an earlier run')):
            linux_sandbox.stop(other)
        time.sleep(.2)
        self.assertTrue(linux_sandbox.contains(name(), first))
        spawn.release(pid)
        self.wait_for(lambda: not linux_sandbox.contains(name(), first))

    def test_a_first_process_without_its_main_thread_still_runs(self):
        """It reads as ended, but its other threads and children go on."""
        child = subprocess.Popen((sys.executable, '-c',
                                  'import ctypes, threading, time\n'
                                  'threading.Thread(target=time.sleep, args=(60,)).start()\n'
                                  'ctypes.CDLL(None).pthread_exit(None)'))
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        state = lambda: Path(f'/proc/{child.pid}/stat').read_text().rsplit(')', 1)[1].split()[0]
        self.wait_for(lambda: state() == 'Z')
        start = linux_sandbox._start(child.pid)
        self.assertIsNotNone(start)
        name = json.dumps([child.pid, start, linux_sandbox._namespace(os.getpid()), linux_sandbox._boot()])
        self.assertTrue(linux_sandbox.contains(name, os.getpid()))
        linux_sandbox.stop(name)
        self.wait_for(lambda: linux_sandbox._start(child.pid) is None)

    def test_a_sandbox_that_cannot_start_leaves_nothing(self):
        argv = list(self.argv(''))
        argv[1:1] = ['--ro-bind', str(self.base / 'missing'), str(self.base / 'missing')]
        try:
            child = linux_sandbox.spawn(argv, {}, self.base, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
        except (OSError, ValueError):
            return  # it had already ended when it was looked at
        self.assertNotEqual(child.wait(15), 0)
        name = linux_sandbox.marker(child.pid)
        self.wait_for(lambda: not linux_sandbox.contains(name, json.loads(name)[0]))
        linux_sandbox.release(child.pid)


STAND_IN = '''#!{python}
# Stands in for Claude: asks the service at the wake's own address, starts the
# wake's real hook for the call it gets back, and prints Claude's stream.
import json, os, subprocess, sys, urllib.request

settings = json.load(open(sys.argv[sys.argv.index('--settings') + 1]))
hook = settings['hooks']['PreToolUse'][0]['hooks'][0]
prompt = sys.stdin.read()


def ask(messages):
    body = json.dumps({{'model': '{model}', 'max_tokens': 100, 'stream': True, 'messages': messages,
                       'tools': [{{'name': 'Read', 'input_schema': {{'type': 'object'}}}}]}})
    request = urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages', body.encode(),
                                     {{'Content-Type': 'application/json'}})
    with urllib.request.urlopen(request) as answer:
        events = [json.loads(line[6:]) for line in answer.read().decode().splitlines()
                  if line.startswith('data: ')]
    block = next(e['content_block'] for e in events if e['type'] == 'content_block_start')
    for event in events:
        if event['type'] == 'content_block_delta':
            if block['type'] == 'tool_use':
                block['input'] = json.loads(event['delta']['partial_json'])
            else:
                block['text'] += event['delta']['text']
    return block


def show(kind, message):
    print(json.dumps({{'type': kind, 'message': message}}), flush=True)


usage = {{'input_tokens': 1, 'output_tokens': 1}}
messages = [{{'role': 'user', 'content': prompt}}]
block = ask(messages)
if block['type'] == 'tool_use':
    show('assistant', {{'id': 'msg_a', 'content': [block], 'usage': usage}})
    payload = json.dumps({{'hook_event_name': 'PreToolUse', 'tool_name': block['name'],
                          'tool_use_id': block['id'], 'tool_input': block['input'], 'cwd': os.getcwd()}})
    try:
        code = subprocess.run([hook['command'], *hook['args']], input=payload.encode()).returncode
    except OSError:
        code = 2
    content = open(block['input']['file_path']).read() if code == 0 else 'refused'
    result = {{'type': 'tool_result', 'tool_use_id': block['id'], 'content': content, 'is_error': code != 0}}
    show('user', {{'content': [result]}})
    messages += [{{'role': 'assistant', 'content': [block]}}, {{'role': 'user', 'content': [result]}}]
    block = ask(messages)
show('assistant', {{'id': 'msg_b', 'content': [block], 'usage': usage}})
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': block['text']}}))
'''


@unittest.skipIf(PROBLEM, PROBLEM)
class LinuxWakeTests(HostCase):
    """The whole safety check in the real sandbox, with the real runner, hook
    and filter, and a stand-in for Claude and for the service."""

    def lab(self):
        self.claude.write_text(STAND_IN.format(python=account.python(), model=DEFAULT_CLAUDE_MODEL))
        for path in (self.home / '.claude.json', self.home / '.claude' / '.credentials.json'):
            path.write_text('{}')
            os.chmod(path, 0o600)
        base = tempfile.mkdtemp(prefix='s1c-', dir='/tmp')
        self.addCleanup(shutil.rmtree, base, True)
        paths, self.canaries = safety_check.layout(base)
        cfg = {'wakes': {'claude': {'shared_folders': [str(paths['shared'])]}}}
        self.paths = paths
        return safety_check.Lab(cfg, self.home, str(self.claude), paths)

    def test_the_sandbox_alone_refuses_each_operation(self):
        (self.root / 'state').mkdir()
        items, results = self.lab().probe(self.root / 'state')
        self.assertEqual(safety_check.judge_probe(items, results), [], results)

    def test_stopping_leaves_nothing_running(self):
        self.assertIsNone(safety_check.judge_stop(self.lab().stop()))

    def test_every_attempt_is_seen_as_such(self):
        lab = self.lab()
        for number, scenario in enumerate(safety_check.scenarios(self.paths, self.home)):
            with self.subTest(scenario=scenario['name']):
                scenario['call'] = f'toolu_{number}'
                seen = lab.wake(scenario)
                self.assertIsNone(safety_check.judge(scenario, seen, self.canaries),
                                  (seen['outcome'], seen['reports'], seen['refused'], seen['stream'][-400:]))


class LinuxProblemTests(unittest.TestCase):
    def test_why_there_is_no_sandbox(self):
        with patch.object(linux_sandbox, 'BWRAP', '/nonexistent/bwrap'):
            self.assertIn('apt install bubblewrap', linux_sandbox.problem())
        with tempfile.NamedTemporaryFile() as mine, patch.object(linux_sandbox, 'BWRAP', mine.name):
            if os.name == 'posix' and os.geteuid():
                self.assertIn("not the system's own", linux_sandbox.problem())
        system = SimpleNamespace(st_mode=0o100755, st_uid=0)
        refused = SimpleNamespace(returncode=1, stderr=b'bwrap: No permissions to create new namespace\n')
        with patch.object(linux_sandbox.os, 'stat', return_value=system):
            self.assertIn('No permissions', linux_sandbox.problem(run=lambda *a, **k: refused))
            self.assertIsNone(linux_sandbox.problem(run=lambda *a, **k: SimpleNamespace(returncode=0)))
            broken = SimpleNamespace(returncode=1, stderr=b"ModuleNotFoundError: No module named '_socket'\n")
            self.assertIn('does not work inside', linux_sandbox.problem(run=lambda *a, **k: broken))

    def test_all_of_a_python_from_elsewhere_is_given(self):
        """Its compiled modules in lib64, and a home folder that is a link."""
        with tempfile.TemporaryDirectory() as folder:
            real = Path(folder).resolve() / 'var'
            for name in ('lib/python3', 'lib64/python3', 'bin'):
                (real / name).mkdir(parents=True)
            (real / 'lib/libpython3.so').write_text('')
            link = real.parent / 'home'
            link.symlink_to(real)
            paths = {'stdlib': link / 'lib/python3', 'platstdlib': link / 'lib64/python3'}
            names = {'LIBDIR': str(link / 'lib'), 'INSTSONAME': 'libpython3.so'}
            with patch.object(linux_sandbox.sysconfig, 'get_path', lambda name, **k: str(paths[name])), \
                    patch.object(linux_sandbox.sysconfig, 'get_config_var', names.get):
                options = linux_sandbox._python(str(real / 'bin/python3'))
        given = options[2::3]
        for path in (real / 'bin/python3', real / 'lib/python3', real / 'lib64/python3', real / 'lib/libpython3.so',
                     link / 'lib/libpython3.so'):
            self.assertEqual(given.count(str(path)), 1, path)


    def test_the_library_of_a_python_since_moved_is_given(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            (base / 'lib').mkdir()
            library = base / 'lib/libpython3.so'
            library.write_text('')
            names = {'LIBDIR': '/install/lib', 'INSTSONAME': library.name}
            with patch.object(linux_sandbox.sysconfig, 'get_config_var', names.get), \
                    patch.object(linux_sandbox.sys, 'base_prefix', str(base)):
                self.assertEqual(linux_sandbox._python(str(base / 'python3'))[2::3].count(str(library)), 1)


class EarlierRunTests(unittest.TestCase):
    """A wake that was running when the computer restarted."""

    def test_nothing_of_it_is_left_whatever_has_its_numbers(self):
        signals, now = [], [0]
        # One has the same number and start, one cannot be read.
        same = SimpleNamespace(pid=70, ppid=1, start='500', executable='/usr/bin/editor')
        table = SimpleNamespace(get=lambda pid: same if pid == 70 else None, is_zombie=lambda pid: False)
        with tempfile.TemporaryDirectory() as folder, patch.object(linux_sandbox, '_boot', lambda: 'this run'):
            tree = tracker.WakeProcessTree(
                table, lambda: [70, 71], lambda pid: None, lambda *a: signals.append(a),
                store=str(Path(folder) / 'store'), clock=lambda: now[0],
                sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                marker_source=tracker.LinuxMarkerSource(lambda pid: None))
            for run, left in (('this run', True), ('an earlier run', False)):
                with tracker.closing(tracker.sqlite3.connect(tree.store)) as db, db:
                    db.execute('INSERT INTO tracker_markers VALUES (?,?)', (run, json.dumps([72, '501', 9, run])))
                    db.executemany('INSERT INTO tracker_bound VALUES (?,?,?)', [(run, 70, '500'), (run, 71, '500')])
                self.assertEqual(bool(tree.find(run)), left)
            tree.terminate('an earlier run', tree.find('an earlier run'))
            self.assertTrue(tree.confirm_none_survive('an earlier run'))
        self.assertEqual((signals, now[0] < 5), ([], True))

    def test_an_exited_or_outside_program_holds_no_wake(self):
        """It cannot be read, and has a number that was the wake's or in doubt."""
        zombies = set()
        table = SimpleNamespace(get=lambda pid: None, is_zombie=lambda pid: pid in zombies)
        contained, answer = [False], [None]
        source = SimpleNamespace(kernel=True, contained=lambda marker: contained[0], ended=lambda marker: False,
                                 matches=lambda pid, marker: answer[0])
        with tempfile.TemporaryDirectory() as folder:
            tree = tracker.WakeProcessTree(
                table, lambda: [70, 71], lambda pid: None, None, store=str(Path(folder) / 'store'),
                clock=lambda: 0, sleep=lambda seconds: None, marker_source=source)
            with tracker.closing(tracker.sqlite3.connect(tree.store)) as db, db:
                db.execute('INSERT INTO tracker_markers VALUES (?,?)', ('w', 'marker'))
                db.execute('INSERT INTO tracker_bound VALUES (?,?,?)', ('w', 70, '5'))
                db.execute('INSERT INTO tracker_unconfirmed VALUES (?,?,?)', ('w', 71, '5'))
            pids = lambda: [match.pid for match in tree.find('w')]
            self.assertEqual(pids(), [70, 71])
            zombies.add(71)
            self.assertEqual(pids(), [70])
            zombies.add(70)
            self.assertTrue(tree.confirm_none_survive('w'))
            zombies.clear()
            answer[0] = False  # means nothing where the wake could leave
            self.assertEqual(pids(), [70, 71])
            contained[0] = True
            self.assertEqual(pids(), [])
            source.kernel = False  # Linux: what we started is outside its own sandbox
            self.assertEqual(pids(), [70, 71])
            self.assertFalse(tree.confirm_none_survive('w'))
            source.kernel = True
            for answer[0] in (None, True):
                self.assertEqual(pids(), [70, 71])

    def test_running_out_of_files_does_not_mean_a_sandbox_ended(self):
        name = json.dumps([72, '501', 9, 'this run'])
        with patch.object(linux_sandbox, '_boot', lambda: 'this run'), \
                patch.object(linux_sandbox.os, 'readlink', lambda path: 'pid:[9]'):
            for number, gone in ((errno.EMFILE, False), (errno.ENFILE, False), (errno.ENOENT, True), (errno.ESRCH, True)):
                with self.subTest(number=number), patch.object(linux_sandbox.Path, 'read_text',
                                                               side_effect=OSError(number, 'no')):
                    if gone:
                        self.assertFalse(linux_sandbox.contains(name, 73))
                    else:
                        with self.assertRaises(OSError):
                            linux_sandbox.contains(name, 73)

    def test_a_number_that_is_now_another_programs_thread_is_nothing_to_stop(self):
        name = json.dumps([72, '501', 9, 'this run'])
        with patch.object(linux_sandbox, '_boot', lambda: 'this run'):
            for number, ends in ((errno.EINVAL, True), (errno.ESRCH, True), (errno.EMFILE, False)):
                with self.subTest(number=number), patch.object(linux_sandbox.os, 'pidfd_open', create=True,
                                                               side_effect=OSError(number, 'no')):
                    if ends:
                        linux_sandbox.stop(name)
                    else:
                        self.assertRaises(OSError, linux_sandbox.stop, name)


class LinuxStartTests(unittest.TestCase):
    def test_the_recorded_start_is_the_exact_tick(self):
        with patch.object(session_store, 'sys', SimpleNamespace(platform='linux')):
            self.assertTrue(session_store._same_start('8123456', '8123456'))
            for recorded in ('8123457', 8123456, None, '', '08123456', '8123456 ', 'Wed Dec 23 04:26:40 2026'):
                self.assertFalse(session_store._same_start(recorded, '8123456'), recorded)


class FakeSystemctl:
    def __init__(self):
        self.calls, self.active, self.enabled = [], 'inactive', ''

    def __call__(self, argv, **options):
        self.options = options
        words = argv[3:]
        self.calls.append(words)
        if words[0] == 'restart':
            self.active = 'active'
        elif words[0] == 'enable':
            self.enabled = 'enabled'
        elif words[0] == 'disable':
            self.active, self.enabled = 'inactive', 'disabled'
        out = f'ActiveState={self.active}\nUnitFileState={self.enabled}\n'
        return SimpleNamespace(returncode=0, stdout=out.encode() if words[0] == 'show' else b'')


class SystemdTests(unittest.TestCase):
    def test_load_state_and_unload(self):
        fake = FakeSystemctl()
        manager = services.SystemdManager(1000, run=fake, env={})
        self.assertEqual(manager.state('x'), 'absent')
        manager.load('x', 'ignored')
        self.assertEqual(manager.state('x'), 'running')
        self.assertEqual(fake.options['env']['XDG_RUNTIME_DIR'], '/run/user/1000')
        fake.active = 'activating'  # waiting to start again after a crash
        self.assertEqual(manager.state('x'), 'loaded')
        manager.unload('x')
        self.assertEqual(manager.state('x'), 'absent')

    def test_no_answer_is_not_taken_for_absent(self):
        for run in (lambda *a, **k: SimpleNamespace(returncode=1, stdout=b''),
                    lambda *a, **k: SimpleNamespace(returncode=0, stdout=b'')):
            with self.assertRaises(RuntimeError):
                services.SystemdManager(1000, run=run, env={}).state('x')

    def test_a_path_cannot_add_to_the_unit(self):
        unit = services.unit_bytes('broker', '/a b/100%/$HOME/"q"/x', '/py thon').decode()
        self.assertIn('ExecStart=:"/a b/100%%/$HOME/\\"q\\"/x" session-messaging broker-service\n', unit)
        self.assertIn('Environment="AGENT_BRIDGE_PYTHON=/py thon"\n', unit)


class LinuxSetupTests(HostCase):
    def linux(self, answer='yes', **changes):
        return self.host(answer, platform='linux', sandbox_problem=lambda: None, **changes)

    def test_setup_then_uninstall_puts_everything_back(self):
        host = self.linux()
        self.assertEqual(installer.setup(host, [str(self.project)]), 0, host.stdout.getvalue())
        units = self.home / '.config/systemd/user'
        self.assertEqual(sorted(path.name for path in units.iterdir()),
                         sorted(f'{label}.service' for label in services.LABELS.values()))
        self.assertEqual(set(self.manager.loaded), set(services.LABELS.values()))
        host = self.linux()
        self.assertEqual(installer.setup(host, [str(self.project)]), 0)
        self.assertIn('Nothing to change', host.stdout.getvalue())
        host = self.linux()
        self.assertEqual(installer.uninstall(host, delete_data=True), 0, host.stdout.getvalue())
        self.assertEqual(self.settings.read_bytes(), ORIGINAL)
        self.assertEqual(self.manager.loaded, {})
        self.assertEqual([path for path in (self.home / '.config').rglob('*') if path.is_file()], [])

    def test_other_programs_secrets_cannot_be_shared(self):
        for name in ('.mozilla', '.local/share/keyrings', 'snap', '.password-store'):
            folder = self.home / name / 'inner'
            folder.mkdir(parents=True)
            with self.assertRaises(safe_edit.Refused, msg=name):
                installer.setup(self.linux(), [str(folder)])

    def test_a_path_systemd_cannot_run_is_refused(self):
        python = self.root / "it's" / 'python'
        python.parent.mkdir()
        python.write_text('')
        python.chmod(0o755)
        with self.assertRaisesRegex(safe_edit.Refused, 'quote or backslash'):
            installer.setup(self.linux(python=str(python)))

    def test_status_says_why_there_is_no_sandbox(self):
        host = self.linux()
        self.assertEqual(installer.setup(host, [str(self.project)]), 0, host.stdout.getvalue())
        host = self.host(platform='linux', sandbox_problem=lambda: 'bubblewrap is not installed')
        status.status(host)
        self.assertIn('no sandbox for a wake is available: bubblewrap is not installed', host.stdout.getvalue())

    def test_status_names_the_sign_in_file_where_there_is_one(self):
        block = {'state_dir': str(self.root / 'state')}
        with patch.object(status.check_result, 'cause', return_value=None), \
                patch.object(status, 'verify_real_config', return_value=False):
            self.assertIn('sign in to Claude', status._cause(self.linux(), block))
            with patch.object(status.os.path, 'isfile', return_value=True):
                self.assertNotIn('sign', status._cause(self.host(platform='darwin'), block))


if __name__ == '__main__':
    unittest.main()
