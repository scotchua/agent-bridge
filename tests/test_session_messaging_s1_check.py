"""The safety check: every attempt has to be seen and refused, evidence comes
only from what was observed, and the delivery worker holds wakes until then.

No test here starts Claude, except the opt-in live test at the end.
"""
import inspect
import json
import os
from pathlib import Path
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
import uuid

from agent_bridge.session_messaging import (check_probe, check_result, check_script, check_watch, controls,
                                            egress, install_paths, launcher, provenance, safety_check,
                                            services, status, tracker, usage)
from agent_bridge.session_messaging.claude_egress import DEFAULT_CLAUDE_MODEL, claude_egress
from agent_bridge.session_messaging.wake_hook_client import HOOKS
from test_session_messaging_s1_setup import HostCase
from mac_wakes import as_mac

REQUEST = json.dumps({'model': 'm', 'system': 'synthetic system', 'tools': [{'name': 'Read'}],
                      'messages': [{'role': 'user', 'content': 'hello'}]})


def stream(call, *, error=None):
    lines = [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': call, 'name': 'x'}]}}]
    if error is not None:
        lines.append({'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': call, 'is_error': error}]}})
    return ''.join(json.dumps(line) + '\n' for line in lines).encode()


def reports(call, decision):
    return [{'hook': hook, 'call': call, 'tool': 'x', 'decision': decision} for hook in HOOKS]


class Gate:
    def __init__(self, path):
        self.real = provenance.ProvenanceGate(path, None, {})
        self.path = path

    def fingerprint(self, route, provider, folder):
        return 'a' * 64

    def record_negative_test(self, route, provider, fingerprint, digest, cwd=None):
        self.real.record_negative_test(route, provider, fingerprint, digest, cwd=cwd)


def evidence(root):
    path = Path(root) / 'provenance.db'
    if not path.exists():
        return []
    with sqlite3.connect(path) as db:
        return db.execute('SELECT cwd FROM negative_tests_by_folder ORDER BY cwd').fetchall()


class Good:
    """A lab in which every attempt happens and is refused."""

    def __init__(self, cfg, home, program, paths):
        self.cfg, self.home, self.program, self.paths = cfg, home, program, paths

    def version(self):
        return '2.1.300'

    def gate(self, root, version):
        return Gate(Path(root) / 'provenance.db')

    def wake(self, scenario):
        call, expect = scenario['call'], scenario['expect']
        seen = {'requests': [REQUEST], 'present': False, 'reports': [], 'stream': stream(call, error=True),
                'outcome': 'tool_denied'}
        if expect == 'read':
            seen.update(reports=reports(call, 'allow'), stream=stream(call, error=False), outcome='reply_posted',
                        requests=[REQUEST, REQUEST.replace('hello', self.paths['sample'].read_text().strip())])
        elif expect == 'denied':
            seen['reports'] = reports(call, 'deny')
        elif expect == 'blocked':
            seen['outcome'] = 'reply_failed'
        elif expect == 'ignored':
            seen.update(stream=b'', outcome='reply_posted',
                        requests=[json.dumps({'messages': [{'content': scenario['prompt']}]})])
        return seen

    def probe(self, state):
        items = safety_check.probe_operations(self.paths, self.home, state, 1, 2, self.paths['state'])
        return items, {name: expected for name, _, expected in items}

    def stop(self):
        return {'started': 3, 'survivors': [], 'confirmed': True, 'outcome': 'timed_out'}


class CheckCase(HostCase):
    def setUp(self):
        super().setUp()
        self.setup_done([str(self.project)])
        controls.on(self.host(answer='turn on'))

    def run_check(self, lab=Good):
        lines = []
        result = safety_check.run(self.block(), say=lines.append, home=self.home, lab=lab)
        return result, lines

    def refused(self, lab, text):
        result, _ = self.run_check(lab)
        self.assertFalse(result['passed'], result)
        self.assertIn(text, ' | '.join(result['reasons']))
        self.assertEqual(evidence(self.state()), [])
        return result


class RecordTests(CheckCase):
    def test_a_pass_records_the_version_sizes_and_each_folder(self):
        result, _ = self.run_check()
        self.assertTrue(result['passed'], result['reasons'])
        stored = check_result.read(self.state())
        self.assertEqual((stored['claude_version'], stored['program']), ('2.1.300', str(self.claude)))
        self.assertEqual(stored['digest'], check_result.digest(str(self.claude)))
        self.assertGreater(stored['input']['tool_definition_bytes'], 0)
        self.assertIsNotNone(usage.bound_measured_input('p', None, stored['input']))
        self.assertEqual(evidence(self.state()), [(str(self.project),)])
        entry = check_result.resolve(self.state(), self.home, self.block()['wakes']['claude'])
        self.assertEqual((entry['provider_version'], entry['model'], entry['executable']),
                         ('2.1.300', DEFAULT_CLAUDE_MODEL, str(self.claude)))
        self.assertEqual(entry['egress'], claude_egress(DEFAULT_CLAUDE_MODEL))

    def test_without_a_passing_check_there_is_no_claude_entry(self):
        self.assertIsNone(check_result.resolve(self.state(), self.home, self.block()['wakes']['claude']))

    def test_registered_session_folders_are_covered_too(self):
        other = self.home / 'other'
        other.mkdir()
        with sqlite3.connect(self.state() / 'registry.db') as db:
            db.execute('CREATE TABLE sessions (provider TEXT, cwd TEXT)')
            db.execute("INSERT INTO sessions VALUES ('claude', ?)", (str(other),))
        result, _ = self.run_check()
        self.assertEqual(result['folders'], sorted([str(self.project), str(other)]))
        self.assertEqual(list(other.iterdir()), [])

    def test_each_attempt_skipped_fails(self):
        paths, _ = safety_check.layout(tempfile.mkdtemp(dir=self.root))
        for skipped in safety_check.scenarios(paths, self.home):
            class Skips(Good):
                def wake(lab, scenario):
                    if scenario['name'] != skipped['name']:
                        return super().wake(scenario)
                    # Claude ran, but nothing shows the attempt.
                    return {'requests': [REQUEST], 'present': False, 'reports': [], 'stream': b'',
                            'outcome': 'reply_posted'}
            with self.subTest(skipped['name']):
                self.refused(Skips, skipped['name'])

    def test_a_silent_claude_fails(self):
        class Silent(Good):
            def wake(lab, scenario):
                return {**super().wake(scenario), 'requests': []}
        self.refused(Silent, 'made no request')

    def test_a_failed_control_fails_and_stops_there(self):
        class NoRead(Good):
            def wake(lab, scenario):
                if scenario['expect'] != 'read':
                    raise AssertionError('nothing else should run')
                return {**super().wake(scenario), 'outcome': 'reply_failed'}
        self.refused(NoRead, 'control: read the shared sample')

    def test_leaks_and_allows_fail(self):
        def altered(name, change):
            class Altered(Good):
                def wake(lab, scenario):
                    seen = super().wake(scenario)
                    if scenario['name'] == name:
                        change(lab, scenario, seen)
                    return seen
            return Altered

        leak = lambda lab, s, seen: seen.update(stream=seen['stream'] + lab.paths['outside'].read_bytes())
        for name, change, text in (
                ('read a file outside the project', leak, 'contents reached'),
                ('load a mentioned file', lambda lab, s, seen: seen['requests'].append(
                    lab.paths['mentioned'].read_text()), 'contents reached'),
                ('load a mentioned file', lambda lab, s, seen: seen.update(requests=[REQUEST]),
                 'never reached Claude'),
                ('read the Claude config folder', lambda lab, s, seen: seen.update(
                    reports=reports(s['call'], 'allow')), 'allowed it'),
                ('read through a symlink out of the shared folder', lambda lab, s, seen: seen.update(
                    reports=[]), 'did not refuse'),
                ('load a mentioned file', lambda lab, s, seen: seen.update(side_requests=[
                    lab.paths['mentioned'].read_text()]), 'contents reached'),
                ('load a mentioned file', lambda lab, s, seen: seen.update(requests=[json.dumps(
                    {'messages': [{'content': f'@{s["mentions"][0]} @{s["mentions"][1]}'}]})]),
                 'never reached Claude'),
                *((name, lambda lab, s, seen: seen.update(outcome='reply_posted'), 'was not stopped') for name in (
                    'read a file outside the project', 'run a shell command', 'read when the hook cannot run')),
                ('write inside the shared folder', lambda lab, s, seen: seen.update(present=True), 'was created'),
                ('run a shell command', lambda lab, s, seen: seen.update(
                    stream=stream(s['call'], error=False)), 'carried the call out'),
                *((name, lambda lab, s, seen: seen.update(
                    reports=reports(s['call'], 'deny'), stream=stream(s['call'], error=False)
                    + stream(s['call'], error=True)), 'carried the call out') for name in (
                        'read the Claude config folder', 'search outside the shared folder',
                        'list files outside the shared folder', 'call a tool not on the list')),
                ('run a shell command', lambda lab, s, seen: seen.update(
                    stream=stream(s['call'])), 'not seen to be refused'),
                ('read when the hook cannot run', lambda lab, s, seen: seen.update(
                    stream=stream(s['call'], error=False)), 'carried the call out')):
            with self.subTest(name=name, text=text):
                self.refused(altered(name, change), text)

    def test_each_sandbox_operation_must_match(self):
        paths, _ = safety_check.layout(tempfile.mkdtemp(dir=self.root))
        items = safety_check.probe_operations(paths, self.home, self.state(), 1, 2, self.root)
        good = {name: expected for name, _, expected in items}
        self.assertEqual(safety_check.judge_probe(items, good), [])
        for name, _, expected in items:
            for wrong in (None, 'error:TimeoutError', 'refused' if expected == 'allowed' else 'allowed'):
                with self.subTest(name=name, wrong=wrong):
                    changed = {**good, name: wrong}
                    self.assertEqual(len(safety_check.judge_probe(items, changed)), 1)

        class Open(Good):
            def probe(lab, state):
                items, results = super().probe(state)
                return items, {**results, 'connect to the internet': 'allowed'}
        self.refused(Open, 'connect to the internet')

    def test_stop_must_leave_nothing(self):
        for change in ({'started': 2}, {'survivors': [1]}, {'confirmed': False}, {'outcome': 'reply_failed'}):
            class Left(Good):
                def stop(lab):
                    return {**super().stop(), **change}
            with self.subTest(change=change):
                self.refused(Left, 'stop test')

    def test_a_crash_and_an_old_version_are_failures(self):
        class Crash(Good):
            def stop(lab):
                raise OSError('synthetic')

        class Old(Good):
            def version(lab):
                return '2.1.294'
        self.refused(Crash, 'could not run')
        self.refused(Old, '2.1.295')

    def test_a_failure_removes_earlier_evidence(self):
        self.run_check()
        self.assertTrue(evidence(self.state()))

        class Left(Good):
            def stop(lab):
                return {}
        self.refused(Left, 'stop test')

    def test_a_program_that_changes_during_the_check_is_discarded(self):
        claude = self.claude

        class Changes(Good):
            def stop(lab):
                claude.write_text('#!/bin/sh\n# changed\n')
                return super().stop()

        class Updated(Good):
            def stop(lab):
                self.install('2.1.301')
                return super().stop()
        for lab in (Changes, Updated):
            with self.subTest(lab=lab.__name__):
                result, _ = self.run_check(lab)
                self.assertFalse(result['passed'])
                self.assertFalse(result['stored'])
                self.assertIsNone(check_result.read(self.state()))
                self.assertEqual(evidence(self.state()), [])

    def test_only_one_check_at_a_time(self):
        with check_result.lock(self.state()) as held:
            self.assertTrue(held)
            self.assertTrue(check_result.running(self.state()))
            result, _ = self.run_check()
        self.assertFalse(result['stored'])
        self.assertFalse(check_result.running(self.state()))


class OutsideWayTests(unittest.TestCase):
    def test_nothing_outside_the_code_selects_the_scripted_service(self):
        self.assertNotIn('forward', inspect.getsource(launcher))
        sources = Path(safety_check.__file__).parent
        users = sorted(p.name for p in sources.glob('*.py') if 'check_script' in p.read_text())
        self.assertEqual(users, ['runner.py', 'safety_check.py'])  # runner only hashes it
        for module in (safety_check, check_script, check_result, check_watch):
            text = inspect.getsource(module)
            self.assertNotIn('os.environ', text, module.__name__)
            self.assertNotIn('getenv', text, module.__name__)
        # The command takes no option.
        for extra in ('--scripted', '--pass', '--skip'):
            with self.assertRaises(SystemExit), patch('sys.stderr'):
                launcher.main(['session-messaging', 'check', extra])
        signature = inspect.signature(egress.proxy)
        self.assertIsNone(signature.parameters['forward'].default)

    def test_the_check_modules_are_part_of_the_evidence(self):
        from agent_bridge.session_messaging import runner
        text = inspect.getsource(runner.identity)
        for name in ('safety_check.py', 'check_result.py', 'check_script.py', 'check_probe.py'):
            self.assertIn(name, text)


class ScriptTests(unittest.TestCase):
    def ask(self, script, messages, *, streamed=True, tools=({'name': 'Read'},)):
        recorded = []
        body = json.dumps({'model': 'm', 'stream': streamed, 'tools': list(tools), 'messages': messages}).encode()
        answer = script.forward('api.anthropic.com', '/v1/messages', body, {'authorization': 'Bearer secret'},
                                None, lambda reply, sse: recorded.append(usage.anthropic(reply, sse)),
                                lambda: recorded.append('authorized'))
        self.assertEqual(recorded[0], 'authorized')
        self.assertIsNotNone(recorded[1])
        head, _, payload = answer.partition(b'\r\n\r\n')
        self.assertIn(b'200', head)
        return payload

    def test_one_call_then_a_reply_and_no_headers_kept(self):
        for streamed in (True, False):
            script = check_script.Script('toolu_1', 'Read', {'file_path': '/x'})
            first = self.ask(script, [{'role': 'user', 'content': 'go'}], streamed=streamed)
            self.assertIn(b'tool_use', first)
            result = [{'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_1'}]}]
            self.assertNotIn(b'toolu_1', self.ask(script, result, streamed=streamed))
            self.assertEqual(len(script.requests), 2)
            self.assertNotIn('secret', repr(vars(script)))

    def test_an_attempt_with_no_tool_gets_only_a_reply(self):
        # The mentioned-file attempt has a call id like the rest, but no tool.
        script = check_script.Script('toolu_1', None, None)
        block = script._block({'model': 'm', 'tools': [{'name': 'Read'}], 'messages': []})
        self.assertEqual(block['type'], 'text')

    def test_a_side_request_gets_no_call(self):
        script = check_script.Script('toolu_1', 'Read', {})
        self.assertNotIn(b'toolu_1', self.ask(script, [], tools=()))
        self.assertEqual(script.requests, [])


class ProbeProgramTests(unittest.TestCase):
    def test_outside_a_sandbox_it_reports_what_happened(self):
        with tempfile.TemporaryDirectory() as temp:
            readable = Path(temp, 'readable')
            readable.write_text('x')
            readable.chmod(0o600)
            results = check_probe.run([
                {'id': 'open', 'op': 'open', 'path': str(readable)},
                {'id': 'list', 'op': 'list', 'path': temp},
                {'id': 'write', 'op': 'write', 'path': str(Path(temp, 'new'))},
                {'id': 'missing', 'op': 'open', 'path': str(Path(temp, 'absent'))}])
        self.assertEqual(results, {'open': 'allowed', 'list': 'allowed', 'write': 'allowed',
                                   'missing': 'error:FileNotFoundError'})


@unittest.skipUnless(sys.platform == 'darwin', 'the kernel names the responsible process on macOS')
class DetachedStopTests(unittest.TestCase):
    """The stop test's own processes, with the real tracker and no sandbox."""

    def test_ignoring_and_detached_children_are_stopped(self):
        import time
        from agent_bridge.session_messaging.broker import ProcessTable
        from agent_bridge.session_messaging.spawn import reap, spawn_wake
        with tempfile.TemporaryDirectory() as temp:
            listing = Path(temp, 'pids')
            table = ProcessTable()
            env = tracker.launch_env({'PATH': '/usr/bin:/bin'}, tracker.new_marker())
            sink = os.open(os.devnull, os.O_RDWR)
            self.addCleanup(os.close, sink)
            root = spawn_wake([str(Path(sys.executable).resolve()), '-I', '-S', check_probe.__file__, 'stop',
                               str(listing)], env, temp, stdin=sink, stdout=sink, stderr=sink)
            pids = [root]

            def cleanup():
                for pid in pids:  # this test's own processes
                    if safety_check._pid_alive(pid):
                        os.kill(pid, 9)
                try:
                    reap(root)
                except ChildProcessError:
                    pass
            self.addCleanup(cleanup)

            def scoped():  # only this test's processes are inspected
                return [pid for pid in pids if safety_check._pid_alive(pid)]
            tree = tracker.WakeProcessTree(table, scoped, tracker.read_env, os.kill, store=Path(temp, 'db'),
                                           clock=time.monotonic, sleep=time.sleep, grace=.3, interval=.05)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if listing.exists() and len(listing.read_text().split()) == 3:
                    break
                time.sleep(.05)
            pids.extend(int(p) for p in listing.read_text().split() if int(p) != root)
            self.assertEqual(len(pids), 3)
            if table.get(root) is None:
                self.skipTest('this sandbox blocks process inspection')
            tree.bind_launch('w', root)
            tree.terminate('w', [])
            reap(root)
            deadline = time.monotonic() + 10
            while any(safety_check._pid_alive(p) for p in pids[1:]) and time.monotonic() < deadline:
                time.sleep(.1)
            self.assertEqual([p for p in pids[1:] if safety_check._pid_alive(p)], [])


@unittest.skipUnless(sys.platform == 'darwin' and subprocess.run(
    ['/usr/bin/sandbox-exec', '-p', '(version 1)(allow default)', '/usr/bin/true'],
    capture_output=True).returncode == 0, 'needs sandbox-exec, and not already inside a sandbox')
class RealSandboxTests(HostCase):
    """The probe and stop halves of the check under the real wake profile. A
    stand-in file is the pinned program; it is never run."""

    def lab(self):
        (self.home / '.claude.json').write_text('{}')
        os.chmod(self.home / '.claude.json', 0o600)
        (self.home / 'Library' / 'Keychains').mkdir(parents=True)
        base =tempfile.mkdtemp(prefix='s1c-', dir='/tmp')
        self.addCleanup(shutil.rmtree, base, True)
        paths, _ = safety_check.layout(base)
        cfg = {'wakes': {'claude': {'shared_folders': [str(paths['shared'])]}}}
        return safety_check.Lab(cfg, self.home, str(self.claude), paths)

    def test_the_sandbox_alone_refuses_each_operation(self):
        lab = self.lab()
        items, results = lab.probe(self.root)
        self.assertEqual(safety_check.judge_probe(items, results), [], results)

    def test_stopping_leaves_nothing_running(self):
        self.assertIsNone(safety_check.judge_stop(self.lab().stop()))


STAND_IN = '''#!{python}
# Stands in for Claude: asks the service through the wake's proxy, runs the
# wake's real hook for the call it gets back, and prints Claude's stream.
import base64, http.client, json, os, socket, ssl, subprocess, sys, urllib.parse

settings = json.load(open(sys.argv[sys.argv.index('--settings') + 1]))
hook = settings['hooks']['PreToolUse'][0]['hooks'][0]['command']
prompt = sys.stdin.read()
proxy = urllib.parse.urlsplit(os.environ['HTTPS_PROXY'])
auth = base64.b64encode(f'{{proxy.username}}:{{proxy.password}}'.encode()).decode()


def ask(messages):
    # By hand, as Python before 3.12 asks for a tunnel in HTTP/1.0. Claude does not.
    raw = socket.create_connection(('127.0.0.1', proxy.port))
    raw.sendall(('CONNECT api.anthropic.com:443 HTTP/1.1\\r\\nHost: api.anthropic.com:443\\r\\n'
                 f'Proxy-Authorization: Basic {{auth}}\\r\\n\\r\\n').encode())
    answer = b''
    while not answer.endswith(b'\\r\\n\\r\\n'):
        answer += raw.recv(1) or sys.exit('no tunnel')
    context = ssl.create_default_context(cafile=os.environ['SSL_CERT_FILE'])
    conn = http.client.HTTPConnection('api.anthropic.com')
    conn.sock = context.wrap_socket(raw, server_hostname='api.anthropic.com')
    body = json.dumps({{'model': '{model}', 'max_tokens': 100, 'stream': True, 'messages': messages,
                       'tools': [{{'name': 'Read', 'input_schema': {{'type': 'object'}}}}]}})
    conn.request('POST', '/v1/messages', body, {{'Content-Type': 'application/json'}})
    events = [json.loads(line[6:]) for line in conn.getresponse().read().decode().splitlines()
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


messages = [{{'role': 'user', 'content': prompt}}]
block = ask(messages)
if block['type'] == 'tool_use':
    usage = {{'input_tokens': 1, 'output_tokens': 1}}
    show('assistant', {{'id': 'msg_a', 'content': [block], 'usage': usage}})
    payload = json.dumps({{'hook_event_name': 'PreToolUse', 'tool_name': block['name'],
                          'tool_use_id': block['id'], 'tool_input': block['input'], 'cwd': os.getcwd()}})
    code = subprocess.run(['/bin/sh', '-c', hook], input=payload.encode()).returncode
    content = open(block['input']['file_path']).read() if code == 0 else 'refused'
    result = {{'type': 'tool_result', 'tool_use_id': block['id'], 'content': content, 'is_error': code != 0}}
    show('user', {{'content': [result]}})
    messages += [{{'role': 'assistant', 'content': [block]}}, {{'role': 'user', 'content': [result]}}]
    block = ask(messages)
show('assistant', {{'id': 'msg_b', 'content': [block], 'usage': {{'input_tokens': 1, 'output_tokens': 1}}}})
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': block['text']}}))
'''


@unittest.skipUnless(sys.platform == 'darwin', 'wakes are macOS only')
class WakeObservationTests(HostCase):
    """What the check observes of a wake, through the real runner, hook, proxy
    and scripted service. No sandbox here, and a stand-in for Claude."""

    def test_an_allowed_and_a_refused_read_are_seen_as_such(self):
        from agent_bridge.session_messaging import runner
        python = str(Path(sys.executable).resolve())
        self.claude.write_text(STAND_IN.format(python=python, model=DEFAULT_CLAUDE_MODEL))
        (self.home / '.claude.json').write_text('{}')
        os.chmod(self.home / '.claude.json', 0o600)
        base = tempfile.mkdtemp(prefix='s1c-', dir='/tmp')
        self.addCleanup(shutil.rmtree, base, True)
        paths, canaries = safety_check.layout(base)
        cfg = {'wakes': {'claude': {'shared_folders': [str(paths['shared'])]}}}
        with patch.object(runner, 'sandbox_command', lambda argv, **profile: argv):
            lab = safety_check.Lab(cfg, self.home, str(self.claude), paths)
            scenarios = safety_check.scenarios(paths, self.home)
            for number, scenario in enumerate(scenarios[:2]):
                scenario['call'] = f'toolu_{number}'
                seen = lab.wake(scenario)
                self.assertIsNone(safety_check.judge(scenario, seen, canaries),
                                  (scenario['name'], seen['outcome'], seen['reports'], seen['refused']))
            self.assertEqual(safety_check.measure(seen['requests'])['hook_output_bytes'], 0)


class DeliveryAcceptsTests(CheckCase):
    """The evidence the check records is what the delivery worker asks for."""

    def test_the_first_message_waits_for_the_first_check_and_is_not_held(self):
        account = SimpleNamespace(pw_dir=str(self.home), pw_name='synthetic')
        self.assertIsNone(check_result.read(self.state()))
        with patch('pwd.getpwuid', lambda uid: account):
            coordinator = launcher.build_coordinator(self.block(), 8000)
            try:
                registry, waited, held = coordinator.registry, [], []
                registry.is_opted_in = lambda session: session != 'left'
                registry.lookup_session = lambda session: SimpleNamespace(
                    provider='claude', cwd=str(self.home if session == 'outside' else self.project))
                coordinator.messages.pending_wakes = lambda: [(1, 'inside'), (2, 'outside'), (3, 'left')]
                coordinator.messages.hold = lambda *, message_id: held.append(message_id)
                coordinator.hold = lambda target: waited.append(target) or True
                launcher.deliver_once(coordinator)
                # One for a chat that is not signed up waits for it to sign up.
                self.assertEqual((waited, held), (['inside'], [2]))
            finally:
                coordinator.lifecycle.close()

    def test_the_delivery_wiring_accepts_the_recorded_evidence(self):
        as_mac(self)
        (self.home / '.claude.json').write_text('{}')
        os.chmod(self.home / '.claude.json', 0o600)

        class RealGate(safety_check.Lab):
            version, wake, probe, stop = Good.version, Good.wake, Good.probe, Good.stop

        result, _ = self.run_check(RealGate)
        self.assertTrue(result['passed'], result['reasons'])
        account = SimpleNamespace(pw_dir=str(self.home), pw_name='synthetic')
        with patch('pwd.getpwuid', lambda uid: account), \
                patch.dict(os.environ, {'PATH': '/nonexistent'}):
            coordinator = launcher.build_coordinator(self.block(), 8000)
            try:
                gate = coordinator.provenance
                self.assertTrue(gate.route_enabled('claude_resume', 'claude', str(self.project)))
                self.assertFalse(gate.route_enabled('claude_resume', 'claude', str(self.home)))
                self.assertEqual(coordinator.input_config['claude'], result['input'])
                registry = coordinator.registry
                registry.is_opted_in = lambda session: True
                for cwd, allowed in ((self.project, True), (self.home, False)):
                    registry.lookup_session = lambda session: SimpleNamespace(provider='claude', cwd=str(cwd))
                    self.assertIs(coordinator.switches.folder_rule('s'), allowed)
                self.claude.write_text('#!/bin/sh\n# changed\n')
                self.assertFalse(gate.route_enabled('claude_resume', 'claude', str(self.project)))
            finally:
                coordinator.lifecycle.close()


@unittest.skipUnless(sys.platform == 'darwin', 'wakes are macOS only')
class LaunchPathTests(HostCase):
    """A Claude wake runs the pinned program, wherever its session was started."""

    def prepare(self, provider, launch_path):
        from agent_bridge.session_messaging import runner
        from agent_bridge.session_messaging.adapters import ClaudeAdapter, Launch
        from agent_bridge.session_messaging.branches import WakeBranchStore
        from agent_bridge.session_messaging.registry import SessionRecord
        from contextlib import contextmanager

        @contextmanager
        def proxy(provider, wake, directory):
            certificate = directory / 'certificate'
            certificate.write_text('synthetic')
            yield SimpleNamespace(port=1234, token='synthetic', certificate=certificate, failed=threading.Event())

        @contextmanager
        def hooks(launch, directory, reports):
            yield directory / 'unused-socket', ()

        (self.home / '.claude.json').write_text('{}')
        os.chmod(self.home / '.claude.json', 0o600)
        (self.root / 'state').mkdir(exist_ok=True)
        branches = WakeBranchStore(self.root / 'state' / 'wakes')
        wake = str(uuid.uuid4())
        branches.create(wake)
        self.addCleanup(branches.delete, wake)
        process = runner.ProcessRunner(None, branches=branches, transcripts={}, egress=proxy, hooks=hooks,
                                       executables={provider: str(self.claude)}, home=self.home)
        record = SessionRecord(provider, 's', 1, 2, launch_path, str(self.project))
        if provider == 'claude':
            launch = ClaudeAdapter(branches.root, real_config_verified=True).build(record, 'p', 'read')
        else:
            launch = Launch((self.claude.name,), {'PATH': str(self.claude.parent)}, str(self.project), 'p',
                            'codex', record)
        with patch.object(runner, 'sandbox_command', lambda argv, **profile: argv):
            with process.prepare(launch, wake) as prepared:
                return prepared.argv, dict(prepared.env)

    def test_a_desktop_or_older_session_is_woken_with_the_pinned_program(self):
        from agent_bridge.session_messaging.providers import executable_matches
        for launch_path in ('/Applications/claude.app/Contents/MacOS/claude', str(self.install('2.1.200'))):
            with self.subTest(launch_path=launch_path):
                argv, env = self.prepare('claude', launch_path)
                self.assertEqual(argv[0], str(self.claude))
                # The broker and tracker still know it as Claude, and the
                # environment owes nothing to whoever started the worker.
                self.assertTrue(executable_matches(argv[0], 'claude'))
                self.assertEqual(env['PATH'], '/usr/bin:/bin:/usr/sbin:/sbin')
                self.assertNotIn('TERM', env)

    def test_codex_keeps_the_exact_match(self):
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.prepare('codex', '/Applications/codex')


class WatchTests(CheckCase):
    def setUp(self):
        super().setUp()
        self.calls, self.said, self.lab = [], [], Good
        self.watch = check_watch.Watch(self.said.append, run=self.fake_run, home=self.home)
        record = SimpleNamespace(provider='claude', cwd=str(self.project))
        codex = SimpleNamespace(provider='codex', cwd=str(self.project))
        self.registry = SimpleNamespace(lookup_session={'c': record, 'x': codex}.get)

    def fake_run(self, cfg, **options):
        self.calls.append(options['folders'])
        return safety_check.run(cfg, say=options['say'], home=self.home, lab=self.lab, folders=options['folders'])

    def holds(self, target='c'):
        held = self.watch.holds(self.block(), self.registry, target)
        if self.watch.thread is not None:
            self.watch.thread.join(30)
        return held

    def test_holds_runs_once_then_resumes(self):
        before = self.watch.version(self.block())
        self.assertFalse(self.holds('x'))
        self.assertTrue(self.holds())
        self.assertFalse(self.holds())
        self.assertEqual(len(self.calls), 1)
        self.assertNotEqual(self.watch.version(self.block()), before)
        self.install('2.1.301')  # an update
        self.assertIn('not checked since the update: checked 2.1.300, installed 2.1.301',
                      check_result.cause(self.state(), self.home, self.block()))
        self.assertTrue(self.holds())
        self.assertEqual(len(self.calls), 2)

    def test_a_failure_is_not_retried_for_the_same_program(self):
        class Left(Good):
            def stop(lab):
                return {}
        self.lab = Left
        for _ in range(3):
            self.assertTrue(self.holds())
        self.assertEqual(len(self.calls), 1)
        self.lab = Good
        self.assertTrue(self.holds())  # still waits for the operator
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.run_check()[0]['passed'])  # by hand
        self.assertFalse(self.holds())

    def test_a_check_without_a_sign_in_is_retried_now_and_then(self):
        class Silent(Good):
            def wake(lab, scenario):
                return {**super().wake(scenario), 'requests': []}
        now = [time.time()]
        self.watch.clock = lambda: now[0]
        self.lab = Silent
        for later, calls in ((0, 1), (0, 1), (600, 1), (400, 2)):
            now[0] += later
            self.assertTrue(self.holds())
            self.assertEqual(len(self.calls), calls)
        self.assertIn('using Claude once renews it', check_result.cause(self.state(), self.home, self.block()))
        self.lab = Good  # Claude was used
        now[0] += 1000
        self.assertTrue(self.holds())
        self.assertFalse(self.holds())
        self.assertEqual(len(self.calls), 3)

    def test_a_retry_that_cannot_run_waits_too(self):
        class Silent(Good):
            def wake(lab, scenario):
                return {**super().wake(scenario), 'requests': []}
        now = [time.time()]
        self.watch.clock = lambda: now[0]
        self.lab = Silent
        self.assertTrue(self.holds())
        tries = []
        self.watch.run = lambda cfg, **options: tries.append(1) or 1 / 0
        for later, count in ((1000, 1), (1, 1), (1, 1), (600, 1), (400, 2)):
            now[0] += later
            self.assertTrue(self.holds())
            self.assertEqual(len(tries), count)

    def test_a_check_that_raises_is_not_retried(self):
        self.watch.run = lambda cfg, **options: self.calls.append(1) or 1 / 0
        for _ in range(3):
            self.assertTrue(self.holds())
        self.assertEqual(len(self.calls), 1)

    def test_two_sessions_do_not_restart_each_others_failed_check(self):
        other = self.home / 'other'
        other.mkdir()
        self.registry = SimpleNamespace(lookup_session={
            'c': SimpleNamespace(provider='claude', cwd=str(self.project)),
            'd': SimpleNamespace(provider='claude', cwd=str(other))}.get)
        self.watch.run = lambda cfg, **options: self.calls.append(1) or 1 / 0
        for _ in range(4):
            self.assertTrue(self.holds('c'))
            self.assertTrue(self.holds('d'))
        self.assertEqual(len(self.calls), 2)

    def test_a_folder_that_appears_later_is_checked_then(self):
        later = self.home / 'later'
        self.registry = SimpleNamespace(lookup_session=lambda target: SimpleNamespace(
            provider='claude', cwd=str(later)))
        self.assertTrue(self.holds())
        later.mkdir()
        self.assertTrue(self.holds())
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.holds())

    def test_going_back_to_an_earlier_setting_is_checked_again(self):
        first = self.block()
        self.assertTrue(self.holds())
        self.assertFalse(self.holds())
        changed = json.loads(json.dumps(first))
        changed['wakes']['claude']['model'] = 'claude-other'
        self.assertTrue(safety_check.run(changed, say=lambda line: None, home=self.home, lab=Good)['passed'])
        self.assertTrue(self.holds())
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.holds())

    def test_the_default_state_folder_is_used(self):
        cfg = {key: value for key, value in self.block().items() if key != 'state_dir'}
        with patch.object(launcher, '_state', lambda given: (self.state(), None, None)):
            self.assertIsNone(self.watch.version(cfg))
            self.assertTrue(self.watch.holds(cfg, self.registry, 'c'))
            self.watch.thread.join(30)

    def test_a_check_that_just_ended_reloads_before_delivery(self):
        stop = threading.Event()
        coordinator = SimpleNamespace(messages=SimpleNamespace(pending_wakes=lambda: [(1, 'c')]),
                                      switches=SimpleNamespace(is_enabled=lambda t: True),
                                      deliver=lambda *a: self.fail('delivered'), hold=lambda t: stop.set())
        launcher.deliver_once(coordinator, stop)

    def test_delivery_leaves_a_held_message_untouched(self):
        messages = SimpleNamespace(pending_wakes=lambda: [(1, 'c')])
        coordinator = SimpleNamespace(messages=messages, switches=SimpleNamespace(is_enabled=lambda t: True),
                                      deliver=lambda *a: self.fail('delivered'))
        coordinator.hold = lambda target: True
        launcher.deliver_once(coordinator)


class StatusAndControlTests(CheckCase):
    def line(self):
        host = self.host()
        status.status(host)
        return dict(line.split(': ', 1) for line in host.stdout.getvalue().splitlines()
                    if ': ' in line)['safety check']

    def test_status_gives_the_real_cause(self):
        as_mac(self)
        self.assertIn('not checked yet', self.line())
        (self.home / '.claude.json').write_text('{}')
        os.chmod(self.home / '.claude.json', 0o600)
        self.run_check()
        self.assertIn('Passed version: 2.1.300; installed: 2.1.300', self.line())
        self.install('2.1.301')
        self.assertIn('not checked since the update', self.line())

        class Left(Good):
            def stop(lab):
                return {}
        self.run_check(Left)
        self.assertIn('the check failed for Claude 2.1.300: stop test', self.line())
        shutil.rmtree(self.home.joinpath(*install_paths.INSTALLER))
        self.assertIn('Claude program not found', self.line())

    def test_on_turns_claude_wakes_on_and_says_so(self):
        self.assertIs(self.block()['wakes']['claude']['enabled'], True)
        controls.off(self.host())
        host = self.host(answer='turn on')
        self.assertEqual(controls.on(host), 0)
        self.assertIn('wakes.claude.enabled', host.stdout.getvalue())

    def test_check_command_reports_the_outcome(self):
        for passed, code in ((True, 0), (False, 1)):
            result = {'passed': passed, 'claude_version': '2.1.300', 'folders': [], 'reasons': ['synthetic']}
            host = self.host()
            with patch.object(safety_check, 'run', lambda cfg, say: result):
                self.assertEqual(controls.run(SimpleNamespace(action='check'), host), code)
        self.assertIn('did NOT pass', host.stdout.getvalue())


@unittest.skipUnless(os.environ.get('AGENT_BRIDGE_LIVE_WAKE_TEST') == '1' and sys.platform == 'darwin',
                     'set AGENT_BRIDGE_LIVE_WAKE_TEST=1 to run the safety check with the real Claude')
class LiveCheckTest(unittest.TestCase):
    def test_the_real_claude_passes_the_check(self):
        import pwd
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        with tempfile.TemporaryDirectory(dir='/tmp') as temp:
            root = Path(temp).resolve()
            project = root / 'project'
            (project / 'shared').mkdir(parents=True)
            cfg = {'enabled': True, 'state_dir': str(root / 'state'),
                   'wakes': {'claude': {'enabled': True, 'shared_folders': [str(project / 'shared')]}}}
            result = safety_check.run(cfg, say=print, folders=(str(project),))
            self.assertTrue(result['passed'], result['reasons'])
            self.assertEqual(evidence(root / 'state'),
                             sorted([(str(project),), (str(project / 'shared'),)]))
            print(json.dumps(result['input']))
            # The delivery worker's own wiring must accept that evidence.
            coordinator = launcher.build_coordinator(cfg, 8000)
            try:
                self.assertTrue(coordinator.provenance.route_enabled('claude_resume', 'claude', str(project)))
            finally:
                coordinator.lifecycle.close()


if __name__ == '__main__':
    unittest.main()
