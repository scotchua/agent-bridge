import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if sys.platform == 'win32':
    import _winapi
    from agent_bridge.session_messaging import (account, egress, wake_hook_client, wake_hooks, win_inside, win_process,
                                                win_sandbox)
    from agent_bridge.session_messaging.broker import ProcessTable
    from agent_bridge.session_messaging.claude_egress import DEFAULT_CLAUDE_MODEL, claude_egress
    from agent_bridge.session_messaging.tracker import WakeProcessTree, enumerate_pids, read_env

PROBE = Path(__file__).parents[1] / 'src/agent_bridge/session_messaging/check_probe.py'


def rules(path):
    """Who may do what with a file. Whether a rule is its own or its folder's
    is left out: Windows works that out again whenever it writes the rules."""
    text = subprocess.check_output(['icacls', str(path)]).decode(errors='replace').replace(str(path), '')
    return {line.strip().replace('(I)', '') for line in text.splitlines() if ':(' in line}


@unittest.skipUnless(sys.platform == 'win32', 'Windows only')
class WindowsSandboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(os.path.realpath(temp.name))
        for name in ('shared/inner', 'private', 'branch', 'tmp', 'grants'):
            (self.base / name).mkdir(parents=True)
        for name in ('shared/a.txt', 'shared/inner/b.txt', 'private/c.txt', 'signin.json'):
            (self.base / name).write_text('x')
        _winapi.CreateJunction(str(self.base / 'private'), str(self.base / 'shared/link'))
        (self.base / 'branch/probe.py').write_bytes(PROBE.read_bytes())
        context = win_sandbox.create(self.base / 'grants', [self.base / 'signin.json'])
        self.sandbox = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.addCleanup(self.sandbox.grants.remove)
        python = self.sandbox.allow_python()
        self.sandbox.own(self.base / 'branch', win_sandbox.READ_TREE)
        self.sandbox.own(self.base / 'tmp', win_sandbox.WRITE_TREE)
        self.env = win_sandbox.environment(self.base / 'home', self.base / 'tmp')
        self.python = (python, '-I', '-S')

    def code(self, text, *arguments):
        return win_sandbox.run(self.sandbox, (*self.python, '-c', text, *map(str, arguments)), self.env,
                               self.base / 'branch', 30)

    def attempt(self, **operations):
        listing = json.dumps([{**value, 'id': key} for key, value in operations.items()])
        code, output = win_sandbox.run(self.sandbox, (*self.python, str(self.base / 'branch/probe.py'), listing),
                                       self.env, self.base / 'branch', 60)
        self.assertEqual(code, 0, output)
        return json.loads(output)

    def test_only_named_files_open(self):
        opened = lambda name: {'op': 'open', 'path': str(self.base / name)}
        self.assertEqual(self.attempt(a=opened('shared/a.txt')), {'a': 'refused'})
        self.sandbox.allow(self.base / 'shared', win_sandbox.READ_TREE)
        (self.base / 'shared/later.txt').write_text('x')
        found = self.attempt(
            a=opened('shared/a.txt'), b=opened('shared/inner/b.txt'), later=opened('shared/later.txt'),
            listed={'op': 'list', 'path': str(self.base / 'shared')},
            private=opened('private/c.txt'), linked=opened('shared/link/c.txt'), signin=opened('signin.json'),
            above={'op': 'list', 'path': str(self.base)},
            write={'op': 'write', 'path': str(self.base / 'shared/new')},
            branch={'op': 'write', 'path': str(self.base / 'branch/new')},
            tmp={'op': 'write', 'path': str(self.base / 'tmp/new')})
        allowed = {'a', 'b', 'later', 'listed', 'tmp'}
        self.assertEqual(found, {key: 'allowed' if key in allowed else 'refused' for key in found})

    def test_a_program_started_inside_is_confined_too(self):
        self.sandbox.allow(self.base / 'shared', win_sandbox.READ_TREE)
        shell = str(win_sandbox.windows_folder() / 'System32/cmd.exe')
        reads = lambda name: {'op': 'type', 'shell': shell, 'path': str(self.base / name)}
        self.assertEqual(self.attempt(a=reads('shared/a.txt'), c=reads('private/c.txt')),
                         {'a': 'allowed', 'c': 'refused'})

    def test_no_network(self):
        import socket
        # Windows accepts a datagram from a sandbox and drops it, so what
        # counts is whether one arrives.
        with (socket.create_server(('127.0.0.1', 0)) as server,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as near,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as host):
            near.bind(('127.0.0.1', 0))
            host.bind((socket.gethostbyname(socket.gethostname()), 0))
            sockets = {'near': near, 'host': host}
            send = {name: {'op': 'udp', 'host': s.getsockname()[0], 'port': s.getsockname()[1]}
                    for name, s in sockets.items()}
            self.attempt(**send)
            for s in sockets.values():
                s.settimeout(1)
                self.assertRaises(TimeoutError, s.recvfrom, 10)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as outside:
                    outside.sendto(b'x', s.getsockname())
                self.assertEqual(s.recvfrom(10)[0], b'x')
            found = self.attempt(
                local={'op': 'tcp', 'host': '127.0.0.1', 'port': server.getsockname()[1]},
                out={'op': 'tcp', 'host': '192.0.2.1', 'port': 443},
                name={'op': 'resolve', 'host': 'example.com'})
        self.assertNotIn('allowed', found.values(), found)

    def test_sign_in_opens_for_one_wake_only(self):
        signin = self.base / 'signin.json'
        before, look = rules(signin), {'op': 'open', 'path': str(signin)}
        ours = self.sandbox
        with win_sandbox.create(self.base / 'grants', [signin]) as self.sandbox:
            self.sandbox.own(self.base / 'branch', win_sandbox.READ_TREE)
            self.sandbox.allow_python()
            self.assertEqual(self.attempt(a=look), {'a': 'refused'})
            self.sandbox.open_signin()
            self.assertEqual(self.attempt(a=look, w={'op': 'append', 'path': str(signin)}),
                             {'a': 'allowed', 'w': 'refused'})
            self.sandbox.grants.sweep()  # leaves a running wake alone
            self.assertEqual(self.attempt(a=look), {'a': 'allowed'})
            theirs, self.sandbox = self.sandbox, ours
            self.assertEqual(self.attempt(a=look), {'a': 'refused'})
        self.assertEqual(rules(signin), before)
        self.assertEqual(len(list((self.base / 'grants').glob('agent-bridge.*'))), 1)

    def test_claude_reaches_the_filter_through_the_starter_only(self):
        """win_inside, the pipe and the proxy together, with nothing sent on."""
        seen, refused = [], []

        def forward(connection, request, host, *arguments, **options):
            seen.append(host)
            raise OSError('nothing leaves a test')

        audit = SimpleNamespace(egress=lambda *a, **k: refused.append(k.get('reason')))
        policy = egress.Policy('claude', **claude_egress(DEFAULT_CLAUDE_MODEL))
        with egress.proxy(self.base, policy, audit, lambda *a, **k: None,
                          container=self.sandbox.sid, forward=forward) as proxy:
            starter = self.base / 'branch/win_inside.py'
            starter.write_bytes(Path(win_inside.__file__).read_bytes())
            inner = ('import os, urllib.request as u\n'
                     'base = os.environ["ANTHROPIC_BASE_URL"]\n'
                     'assert not [k for k in os.environ if k.startswith("AGENT_BRIDGE_WAKE")]\n'
                     'for url in (base + "/v1/other", base.rsplit("/", 1)[0] + "/wrong/v1/messages"):\n'
                     '    try: print(u.build_opener(u.ProxyHandler({})).open(url, b"{}", 10).status)\n'
                     '    except Exception as exc: print("no")\n')
            environment = {**self.env, win_inside.PIPE_VAR: proxy.pipe, win_inside.TOKEN_VAR: proxy.token}
            code, output = win_sandbox.run(self.sandbox, (*self.python, str(starter), *self.python, '-c', inner),
                                           environment, self.base / 'branch', 60)
        self.assertEqual((code, output.split()), (0, [b'no', b'no']), output)
        self.assertEqual(seen, [])
        self.assertIn('proxy_auth', refused)  # the wrong token
        self.assertEqual(len(refused), 2)  # and the address that is not allowed

    def test_the_hook_reports_from_inside_and_reads_only_shared_folders(self):
        reports = wake_hooks.HookReports(lambda pid: True)
        directory = self.base / 'hook'
        (directory / 'branch').mkdir(parents=True)
        shared = os.path.normcase(str(self.base / 'shared'))
        launch = SimpleNamespace(provider='claude', shared=(shared,))
        with wake_hooks.hook_socket(launch, directory, reports, container=self.sandbox.sid) as (pipe, arguments):
            hook = json.loads(Path(arguments[1]).read_text())['hooks']['PreToolUse'][0]['hooks'][0]
            script = self.base / 'branch/wake-hook.py'
            script.write_bytes(Path(hook['args'][2]).read_bytes())
            self.sandbox.allow(self.base / 'shared', win_sandbox.READ_TREE)
            # The hook gets this program's own error output: some versions of
            # Windows keep the null device from a sandbox.
            code = ('import json, subprocess, sys\n'
                    'sys.stderr = sys.stdout\n'
                    'for number, path in enumerate(json.loads(sys.argv[1])):\n'
                    '    call = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_use_id": f"c{number}",\n'
                    '            "tool_input": {"file_path": path}, "cwd": sys.argv[2]}\n'
                    '    print(subprocess.run(sys.argv[3:], input=json.dumps(call).encode()).returncode)\n')
            paths = [str(self.base / name) for name in ('shared/a.txt', 'shared/missing.txt', 'private/c.txt',
                                                        'shared/link/c.txt', 'shared/../private/c.txt')]
            status, output = self.code(code, json.dumps(paths), str(self.base / 'branch'), *self.python, str(script),
                                       'claude', pipe, json.dumps([shared]))
        # A known limit: Windows Server 2025 may not tell a sandbox where a
        # path really leads. The hook must then refuse every file. Nowhere
        # else is that accepted.
        allowed = 2
        if sys.getwindowsversion().product_type != 1 and self.code(
                'import os, sys; os.path.realpath(sys.argv[1], strict=True)', paths[0])[0]:
            allowed = 0
        answers = ['allow'] * allowed + ['deny'] * (5 - allowed)
        self.assertEqual((status, output.split()), (0, [b'0' if a == 'allow' else b'2' for a in answers]), output)
        self.assertEqual([reports.complete(f'c{n}', 'Read') for n in range(5)], answers)

    def test_a_search_pattern_cannot_name_a_drive(self):
        for pattern, confined in (('*.txt', True), ('C:*', False), ('C:/Users/*', False), ('../*', False),
                                  ('\\\\server\\x', False)):
            with self.subTest(pattern=pattern):
                self.assertIs(wake_hook_client._confined(pattern), confined)

    def test_a_folder_can_be_shown_and_stay_private(self):
        from agent_bridge.session_messaging import win_files
        folder = self.base / 'state'
        folder.mkdir()
        self.assertTrue(win_files.platform._protect_path(str(folder))[0])
        (folder / 'secret.txt').write_text('x')
        self.assertTrue(win_files.is_private(folder))
        self.sandbox.own(folder, win_sandbox.SEE_FOLDER)
        self.assertTrue(win_files.is_private(folder))
        self.assertTrue(win_files.is_private(folder / 'secret.txt', inherited=True))
        self.assertEqual(self.attempt(listed={'op': 'list', 'path': str(folder)},
                                      secret={'op': 'open', 'path': str(folder / 'secret.txt')}),
                         {'listed': 'refused', 'secret': 'refused'})
        self.sandbox.own(folder, '(RX)')
        self.assertFalse(win_files.is_private(folder))

    def test_sweep_closes_what_a_crash_left_open(self):
        signin = self.base / 'signin.json'
        before = rules(signin)
        script = ('import os, sys; from agent_bridge.session_messaging import win_sandbox as w\n'
                  'with w.create(sys.argv[1], [sys.argv[2]]) as s:\n    s.open_signin(); os._exit(0)')
        subprocess.run([sys.executable, '-c', script, str(self.base / 'grants'), str(signin)], check=True)
        self.assertNotEqual(rules(signin), before)
        self.sandbox.grants.sweep()
        self.assertEqual(rules(signin), before)
        self.assertEqual(len(list((self.base / 'grants').glob('agent-bridge.*'))), 1)

    def test_a_wake_ends_cleanly_when_another_sweep_took_its_record(self):
        unlink, taken = Path.unlink, []

        def swept_first(path, missing_ok=False):
            if path.suffix == '.wake':
                taken.append(path)
                unlink(path)
            return unlink(path, missing_ok=missing_ok)

        with patch.object(Path, 'unlink', swept_first):
            with win_sandbox.create(self.base / 'grants', [self.base / 'signin.json']):
                pass
        self.assertEqual(len(taken), 1)

    def test_sweeps_and_rules_at_the_same_time(self):
        shared, failed = self.base / 'shared', []
        grants = win_sandbox.Grants(self.base / 'grants')
        for number in range(3):
            (grants.folder / f'agent-bridge.{number:032x}.wake').write_text('[]', encoding='utf-8')

        def work():
            try:
                grants.sweep()
                grants.lasting(shared, win_sandbox.READ_TREE)
            except Exception as exc:
                failed.append(exc)

        workers = [threading.Thread(target=work) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(failed, [])
        self.assertEqual([p.name for p in grants.folder.glob('*.ended')], [])

    def test_one_file_that_cannot_be_closed_does_not_leave_the_next_one_open(self):
        first, second = self.base / 'signin.json', self.base / 'second.json'
        second.write_text('{}')
        before = rules(first), rules(second)
        run = win_sandbox._icacls

        def refuse(path, *arguments):
            if arguments[0] == '/remove:g' and os.fspath(path) == str(first):
                raise OSError('in use')
            return run(path, *arguments)

        with self.assertRaises(OSError), patch.object(win_sandbox.time, 'sleep'):
            with win_sandbox.create(self.base / 'grants', [first, second]) as sandbox:
                sandbox.open_signin()
                self.assertNotEqual(rules(second), before[1])
                patcher = patch.object(win_sandbox, '_icacls', refuse)
                patcher.start()
                self.addCleanup(patcher.stop)
        self.assertEqual(rules(second), before[1])
        patcher.stop()
        self.sandbox.grants.sweep()  # its record stayed, so this finishes the work
        self.assertEqual(rules(first), before[0])

    def test_lasting_rules_can_be_taken_back(self):
        shared = self.base / 'shared'
        before = rules(shared / 'inner/b.txt')
        self.sandbox.allow(shared, win_sandbox.READ_TREE)
        self.assertNotEqual(rules(shared / 'inner/b.txt'), before)
        self.sandbox.grants.remove(self.base / 'private')
        self.assertEqual(self.attempt(a={'op': 'open', 'path': str(shared / 'a.txt')}), {'a': 'allowed'})
        self.sandbox.grants.remove(shared)
        self.assertEqual(rules(shared / 'inner/b.txt'), before)
        self.assertEqual(self.attempt(a={'op': 'open', 'path': str(shared / 'a.txt')}), {'a': 'refused'})

    def spawn(self, text):
        with open(os.devnull, 'r+b') as nothing:
            fd = nothing.fileno()
            return win_sandbox.spawn((*self.python, '-c', text, str(self.base / 'tmp/pids')), self.env,
                                     self.base / 'branch', sandbox=self.sandbox, stdin=fd, stdout=fd, stderr=fd)

    FAMILY = ('import os, subprocess, sys, time\n'
              'open(sys.argv[1], "a").write(f"{os.getpid()}\\n")\n'
              'depth = int(sys.argv[2]) if len(sys.argv) > 2 else 0\n'
              'if depth < 2:\n'
              '    subprocess.Popen([sys.executable, *sys.orig_argv[1:5], sys.argv[1], str(depth + 1)],'
              ' creationflags=0x208)\n'  # detached, in a group of its own
              'if depth != 1: time.sleep(60)\n')  # the middle one leaves at once

    def pids(self, count):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                found = [int(line) for line in (self.base / 'tmp/pids').read_text().split()]
            except (OSError, ValueError):
                found = []
            if len(found) == count:
                return found
            time.sleep(0.05)
        self.fail('the processes did not start')

    def tree(self):
        return WakeProcessTree(ProcessTable(), enumerate_pids, read_env, os.kill, store=self.base / 'tracker.db',
                               clock=time.monotonic, sleep=time.sleep)

    def test_stop_ends_detached_descendants(self):
        root = self.spawn(self.FAMILY)
        self.addCleanup(win_sandbox.release, root)
        tree = self.tree()
        tree.bind_launch('wake', root)
        pids = self.pids(3)
        self.assertTrue(tree.proves_descendant('wake', pids[2], root))
        self.assertFalse(tree.proves_descendant('wake', os.getpid(), root))
        self.assertFalse(tree.proves_descendant('wake', root, root))
        found = {match.pid for match in tree.find('wake')}
        self.assertTrue({root, pids[2]} <= found, found)
        began = time.monotonic()
        tree.terminate('wake', tree.find('wake'))
        self.assertLess(time.monotonic() - began, 5)
        self.assertTrue(all(win_process.absent(pid) for pid in pids))
        self.assertTrue(tree.confirm_none_survive('wake'))
        # A bridge that starts later reaches the same answer.
        self.assertTrue(self.tree().confirm_none_survive('wake'))

    def test_wake_ends_with_the_bridge(self):
        script = (Path(__file__).parent / 'win_orphan_wake.py')
        done = subprocess.run([sys.executable, str(script), str(self.base)], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        pid = int(done.stdout)
        deadline = time.monotonic() + 10
        while not win_process.absent(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(win_process.absent(pid))

    def test_input_output_and_exit(self):
        text = 'import sys; data = sys.stdin.buffer.read(); print(len(data)); sys.exit(7)'
        source, writer = os.pipe()
        reader, out = os.pipe()
        try:
            self.assertRaises(BlockingIOError, win_sandbox.read_available, reader, 10)
            with win_sandbox.Feed(writer) as feed:
                pid = win_sandbox.spawn((*self.python, '-c', text), self.env, self.base / 'branch',
                                        sandbox=self.sandbox, stdin=source, stdout=out, stderr=out)
                self.addCleanup(win_sandbox.release, pid)
                os.close(source)
                os.close(out)
                self.assertEqual(feed.write(b'x' * 300000), 300000)
            self.assertEqual(win_sandbox.reap(pid), (pid, 7))
            # Python may first say that it could not look up its own path.
            self.assertEqual(win_sandbox.read_available(reader, 10000).splitlines()[-1], b'300000')
            self.assertEqual(win_sandbox.read_available(reader, 100), b'')
        finally:
            os.close(reader)


if __name__ == '__main__':
    unittest.main()
