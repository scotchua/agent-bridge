from contextlib import nullcontext
import io
import json
import sqlite3
import os
from pathlib import Path
import shlex
import socket
import ssl
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_bridge.session_messaging import egress
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.branches import WakeBranchStore
from agent_bridge.session_messaging.broker import PeerCredentials
from agent_bridge.session_messaging.claude_config import verify_real_config
from agent_bridge.session_messaging.lifecycle import Lifecycle
from agent_bridge.session_messaging.tracker import WakeProcessTree
from agent_bridge.session_messaging.wake_hook_client import run
from agent_bridge.session_messaging.wake_hooks import HookReports, hook_socket, install
from mac_wakes import as_mac


@unittest.skipUnless(os.name == 'posix', 'wake state requires POSIX')
class WakeStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.branches = WakeBranchStore(self.root / 'wakes')
        self.audit = Audit(self.root / 'audit.db')
        self.processes = Mock()
        self.processes.find.return_value = ['synthetic-child']
        self.processes.confirm_none_survive.return_value = True
        self.export = self.root / 'rollout-2026-01-02T03-04-05-synthetic-session.jsonl'
        self.export.touch(mode=0o600)
        self.export.write_text('{"synthetic":true}\n')

    def lifecycle(self):
        lifecycle = Lifecycle(self.root / 'lifecycle.db', self.audit, self.processes, self.branches)
        self.addCleanup(lifecycle.close)
        return lifecycle

    def test_recovery_holds_branch_until_tree_is_confirmed(self):
        first = self.lifecycle()
        self.assertTrue(first.acquire('session', 'wake'))
        target = self.branches.stage('wake', 'codex', 'synthetic-session', self.export)
        self.assertEqual(target.read_bytes(), self.export.read_bytes())
        first.running('wake')
        first.close()

        def terminate(wake, found):
            self.assertEqual((wake, found), ('wake', ['synthetic-child']))
            self.assertTrue(target.is_file())

        self.processes.terminate.side_effect = terminate
        self.processes.confirm_none_survive.return_value = False
        recovered = self.lifecycle()
        self.assertEqual(recovered.active_wakes(), ['wake'])
        self.assertTrue(target.is_file())
        self.processes.confirm_none_survive.return_value = True
        recovered.recover()
        self.assertTrue(self.branches.verify_gone('wake'))
        self.assertEqual(recovered.active_wakes(), [])
        self.assertEqual(self.export.read_text(), '{"synthetic":true}\n')

    def test_changed_original_disables_session_and_discards_branch(self):
        lifecycle = self.lifecycle()
        self.assertTrue(lifecycle.acquire('session', 'wake'))
        self.branches.stage('wake', 'codex', 'synthetic-session', self.export)
        self.export.write_text('{"changed":true}\n')
        self.assertTrue(lifecycle.finish('wake'))
        self.assertTrue(self.branches.verify_gone('wake'))
        self.assertFalse(lifecycle.acquire('session', 'later'))
        self.assertIn('original_changed', [row['reason'] for row in self.audit.records()])

    def test_symlink_export_and_symlink_branch_are_refused(self):
        lifecycle = self.lifecycle()
        self.assertTrue(lifecycle.acquire('session', 'wake'))
        alias = self.root / 'alias'
        alias.mkdir()
        export = alias / self.export.name
        export.symlink_to(self.export)
        with self.assertRaises(OSError):
            self.branches.stage('wake', 'codex', 'synthetic-session', export)
        self.assertTrue(lifecycle.finish('wake'))
        path = self.branches._path('different')
        path.symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.branches.delete('different')
        self.assertFalse(self.branches.verify_gone('different'))
        self.assertTrue(self.export.is_file())

    def test_claude_config_preflight_reads_only_metadata(self):
        as_mac(self)
        home = self.root / 'home'
        home.mkdir(mode=0o700)
        config = home / '.claude.json'
        (home / '.claude').mkdir(mode=0o700)
        config.touch(mode=0o600)
        with patch.object(Path, 'open', side_effect=AssertionError('File contents accessed')):
            self.assertTrue(verify_real_config(home))
            config.chmod(0o644)
            self.assertFalse(verify_real_config(home))
            config.unlink()
            config.symlink_to(self.export)
            self.assertFalse(verify_real_config(home))


class FakeConnection:
    def __init__(self, message, *, sni=None):
        self.input = io.BytesIO(message)
        self.sent = []
        self.wake_sni = sni

    def recv(self, size):
        return self.input.read(size)

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        self.sent.append(data)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ClientToolPolicyTests(unittest.TestCase):
    host = 'api.anthropic.com'
    path = '/v1/messages'

    def setUp(self):
        self.tool_properties = {'name': {'type': 'string', 'enum': ['Read', 'Grep', 'Glob']},
                                'type': {'type': 'string', 'enum': ['function', 'custom']},
                                'input_schema': {'type': 'object'},
                                'parameters': {'type': 'object', 'additionalProperties': True}}
        self.tools = {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                                                 'properties': self.tool_properties}}
        self.properties = {'model': {'type': 'string'}, 'tools': self.tools,
                           'tool_choice': {'type': 'object', 'additionalProperties': False,
                                           'properties': {'type': {'type': 'string', 'enum': ['auto']}}}}
        self.schema = {'type': 'object', 'additionalProperties': False, 'properties': self.properties}

    def policy(self, provider='claude', host=host, path=path):
        return egress.Policy(provider, {host: {path: self.schema}}, ['synthetic-model'])

    def test_named_client_tools_accept_opaque_input_descriptions(self):
        description = {'type': 'object', 'properties': {'tools': {'$ref': '#/$defs/synthetic'}},
                       '$defs': {'synthetic': {'type': 'string'}}}
        for provider, host, path, schema_key in (
            ('claude', self.host, self.path, 'input_schema'),
            ('codex', 'api.openai.com', '/v1/responses', 'parameters'),
        ):
            with self.subTest(provider=provider):
                tools = [{'name': name, schema_key: description} for name in ('Read', 'Grep', 'Glob')]
                if provider == 'codex':
                    for tool in tools:
                        tool['type'] = 'function'
                body = {'model': 'synthetic-model', 'tools': tools, 'tool_choice': {'type': 'auto'}}
                self.assertEqual(json.loads(self.policy(provider, host, path).inspect(
                    host, 'POST', path, json.dumps(body).encode())), body)

    def test_provider_tools_and_unlisted_names_are_refused(self):
        policy = self.policy()
        for fields in ({'tools': [{'type': 'web_search_20250305', 'name': 'Read'}]},
                       {'tools': [{'type': 'mcp', 'name': 'Read'}]},
                       {'tools': [{'name': 'Bash'}]}, {'tools': [{}]}, {'mcp_servers': []}):
            with self.subTest(fields=fields), self.assertRaises(egress.Refused):
                policy.inspect(self.host, 'POST', self.path, json.dumps({'model': 'synthetic-model', **fields}).encode())

    def test_opaque_input_descriptions_still_reject_ambiguous_json(self):
        policy = self.policy()
        for value in (b'{"duplicate":1,"duplicate":2}', b'{"value":1e999}', b'{"value":NaN}'):
            with self.subTest(value=value), self.assertRaises(egress.Refused):
                policy.inspect(self.host, 'POST', self.path,
                               b'{"model":"synthetic-model","tools":[{"name":"Read","input_schema":'
                               + value + b'}]}')

    def test_operator_schema_cannot_widen_the_client_tool_exception(self):
        for key, invalid in (
            ('tools', {'type': 'object', 'additionalProperties': False}),
            ('tools', {'type': 'array', 'items': {'type': 'object'}}),
            ('tool_choice', {'type': 'object', 'additionalProperties': True}),
            ('tool_choice', {'type': 'object', 'additionalProperties': False, 'properties': {'tools': self.tools}}),
            ('mcp_servers', {'type': 'array', 'items': {'type': 'string'}}),
        ):
            with self.subTest(key=key, invalid=invalid), patch.dict(self.properties, {key: invalid}):
                with self.assertRaises(egress.Refused):
                    self.policy()
        for key, invalid in (('name', {'type': 'string'}), ('type', {'type': 'string', 'enum': ['mcp']}),
                             ('extra', {'type': 'object'})):
            with self.subTest(key=key, invalid=invalid), patch.dict(self.tool_properties, {key: invalid}):
                with self.assertRaises(egress.Refused):
                    self.policy()


class InspectionTests(unittest.TestCase):
    host = 'api.anthropic.com'

    def setUp(self):
        self.schema = {'type': 'object', 'additionalProperties': False,
                       'required': ['model', 'input'],
                       'properties': {'model': {'type': 'string'}, 'input': {'type': 'object',
                                      'additionalProperties': False, 'properties': {'text': {'type': 'string'}}}}}
        self.policy = egress.Policy('claude', {self.host: {'/v1/messages': self.schema}}, ['synthetic-model'])
        self.audit, self.usage, self.forward = Mock(), Mock(), Mock(side_effect=self.forward_synthetic)
        self.server = Mock()
        self.inspection = egress.Inspection(self.policy, self.server, object(), self.audit,
                                             self.usage, forward=self.forward)

    def forward_synthetic(self, host, path, body, headers, context, usage, authorize):
        authorize()
        return b'filtered response'

    def inspect(self, body=None, *, host=None, sni=None, path='/v1/messages', extra=b''):
        body = b'{ "input": {"text":"synthetic"}, "model":"synthetic-model" }' if body is None else body
        host = host or self.host
        client = FakeConnection(f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n'.encode())
        message = (f'POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n'
                   f'Content-Length: {len(body)}\r\n'.encode() + extra + b'\r\n' + body)
        tls = FakeConnection(message, sni=sni)
        self.server.wrap_socket.return_value = tls
        self.inspection.handle(client)
        return tls.sent

    def test_inspected_request_is_reserialized(self):
        self.assertEqual(self.inspect(sni=self.host), [b'filtered response'])
        self.audit.assert_called_once_with(self.host, '/v1/messages', 60, True)
        host, path, body, _, _, _, _ = self.forward.call_args.args
        self.assertEqual((host, path), (self.host, '/v1/messages'))
        self.assertEqual(body, b'{"input":{"text":"synthetic"},"model":"synthetic-model"}')

    def test_target_sni_path_and_framing_refusals_are_audited(self):
        for kwargs in ({'host': 'api.openai.com'}, {'host': '127.0.0.1'},
                       {'sni': None}, {'sni': 'another.example'},
                       {'sni': self.host, 'path': '/v1/connectors'},
                       {'sni': self.host, 'extra': b'Content-Encoding: gzip\r\n'},
                       {'sni': self.host, 'extra': b'Transfer-Encoding: chunked\r\n'},
                       {'sni': self.host, 'extra': b'Content-Type: application/json\r\n'},
                       {'sni': self.host, 'extra': b'Upgrade: websocket\r\n'}):
            with self.subTest(kwargs=kwargs):
                self.audit.reset_mock()
                self.inspect(**kwargs)
                self.audit.assert_called_once()
                self.assertIs(self.audit.call_args.args[-1], False)
        self.forward.assert_not_called()

    def test_nested_unknown_keys_model_and_ambiguous_json_are_refused(self):
        for body in (b'{"model":"synthetic-model","input":{"connectors":[]}}',
                     b'{"model":"other-model","input":{}}',
                     b'{"model":"synthetic-model","input":{"text":"x","text":"y"}}',
                     b'{"model":"synthetic-model","input":{}}{}',
                     b'{"model":"synthetic-model","input":{"text":NaN}}'):
            with self.subTest(body=body):
                self.audit.reset_mock()
                self.inspect(body, sni=self.host)
                self.audit.assert_called_once()
                self.assertIs(self.audit.call_args.args[-1], False)
        self.forward.assert_not_called()

    def test_resolution_refuses_every_answer_if_one_is_non_public(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443))
        private = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('::ffff:127.0.0.1', 443, 0, 0))
        lookup = Mock(return_value=[public])
        self.assertEqual(egress.resolve_upstream(self.host, lookup), (*public[:3], public[-1]))
        lookup.assert_called_once_with(self.host, 443, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        lookup.return_value = [public, private]
        with self.assertRaises(egress.Refused):
            egress.resolve_upstream(self.host, lookup)

    def test_listener_bind_failure_removes_certificate(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(egress.socket, 'socket') as create:
            create.return_value.__enter__.return_value.bind.side_effect = OSError('bind refused')
            with self.assertRaises(OSError), egress.proxy(
                Path(tmp), self.policy, self.audit, self.usage, tls_contexts=self.fake_ca,
            ):
                self.fail('Unavailable listener yielded a proxy endpoint')
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def fake_ca(self, directory, hosts):
        cert = directory / 'public.pem'
        cert.write_bytes(b'synthetic')
        (directory / 'private.key').write_bytes(b'synthetic key')
        return cert, Mock(), Mock()

    def test_wake_exit_removes_ca_and_leaf_material(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(egress, '_listen') as listen:
            listen.side_effect = lambda cert, *_: nullcontext(egress.ProxyEndpoint(12345, cert))
            with egress.proxy(Path(tmp), self.policy, self.audit, self.usage,
                              tls_contexts=self.fake_ca) as endpoint:
                self.assertTrue(endpoint.certificate.is_file())
                self.assertEqual(endpoint.certificate.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_ca_failure_never_opens_listener_and_removes_partial_material(self):
        def failing_ca(directory, hosts):
            self.fake_ca(directory, hosts)
            raise OSError('synthetic CA failure')

        with tempfile.TemporaryDirectory() as tmp, patch.object(egress, '_listen') as listen:
            with self.assertRaises(OSError), egress.proxy(Path(tmp), self.policy, self.audit,
                                                          self.usage, tls_contexts=failing_ca):
                self.fail('Failed CA yielded a proxy endpoint')
            listen.assert_not_called()
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_auth_values_pass_unchanged_and_are_absent_from_audit(self):
        auth = b'Authorization: Bearer synthetic-value'
        key = b'x-api-key:\tsynthetic-key  '
        with tempfile.TemporaryDirectory() as tmp:
            audit = Audit(Path(tmp) / 'audit.db')
            self.inspection.audit = audit.egress
            self.assertEqual(self.inspect(sni=self.host, extra=auth + b'\r\n' + key + b'\r\n'),
                             [b'filtered response'])
            self.assertEqual(self.forward.call_args.args[3], (auth, key))
            self.inspect(sni=self.host, path='/synthetic-value', extra=auth + b'\r\n')
            with sqlite3.connect(audit.path) as db:
                rows = db.execute('SELECT * FROM wake_egress ORDER BY rowid').fetchall()
            self.assertEqual(rows, [(self.host, '/v1/messages', 60, 'allow')])
            self.assertEqual(audit.egress_refusals(), [{'reason': 'endpoint', 'fields': []}])
            self.assertNotIn(b'synthetic-value', audit.path.read_bytes())
            self.assertNotIn(b'synthetic-key', audit.path.read_bytes())
            self.assertNotIn(b'"text"', audit.path.read_bytes())

    def test_schema_diagnostics_only_keep_top_level_field_names(self):
        with tempfile.TemporaryDirectory() as temp:
            audit = Audit(Path(temp) / 'audit.db')
            self.inspection.audit = audit.egress
            body = (b'{"model":"synthetic-model","hunter2":"synthetic-private-value",'
                    b'"input":{"nested_field":"another-private-value"}}')
            self.assertTrue(self.inspect(body, sni=self.host,
                                         extra=b'Authorization: Bearer synthetic-secret\r\n')[0]
                            .startswith(b'HTTP/1.1 403'))
            self.assertEqual(audit.egress_refusals(), [
                {'reason': 'schema', 'fields': ['input', 'unknown_field']},
            ])
            for secret in (b'synthetic-private-value', b'another-private-value', b'synthetic-secret',
                           b'nested_field', b'hunter2'):
                self.assertNotIn(secret, audit.path.read_bytes())
            self.forward.assert_not_called()

    def test_upstream_tls_failure_marks_proxy_failed(self):
        self.forward.side_effect = ssl.SSLCertVerificationError('synthetic verification failure')
        self.assertTrue(self.inspect(sni=self.host)[0].startswith(b'HTTP/1.1 403'))
        self.assertTrue(self.inspection.failed.is_set())
        self.audit.assert_called_once_with(None, None, None, False, reason='upstream', fields=())

    def test_forward_sends_original_auth_header_only_after_tls_verification(self):
        response = Mock(status=200, length=0, headers={'Content-Type': 'application/json'})
        response.read.return_value = b'{}'
        tls = FakeConnection(b'')
        upstream = Mock()
        upstream.wrap_socket.return_value = tls
        auth = b'Authorization: Bearer synthetic-value'
        authorize = Mock(side_effect=lambda: self.assertEqual(tls.sent, []))
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ('93.184.216.34', 443))
        with patch.object(egress, 'resolve_upstream', return_value=address), \
             patch.object(egress.socket, 'socket'), \
             patch.object(egress.http.client, 'HTTPResponse', return_value=nullcontext(response)):
            egress._forward(self.host, '/v1/messages', b'{}', (auth,), upstream, self.usage, authorize)
            authorize.assert_called_once()
            self.assertIn(b'\r\n' + auth + b'\r\n\r\n{}', tls.sent[0])
            self.assertEqual(upstream.wrap_socket.call_args.kwargs, {'server_hostname': self.host})
            upstream.wrap_socket.side_effect = ssl.SSLCertVerificationError('synthetic')
            authorize.reset_mock()
            tls.sent.clear()
            with self.assertRaises(ssl.SSLCertVerificationError):
                egress._forward(self.host, '/v1/messages', b'{}', (auth,), upstream, self.usage, authorize)
            authorize.assert_not_called()
            self.assertEqual(tls.sent, [])

    def test_usage_limit_ends_the_wake_before_the_next_call_is_sent(self):
        self.inspection.admit = lambda: False
        self.assertTrue(self.inspect(sni=self.host)[0].startswith(b'HTTP/1.1 403'))
        self.forward.assert_not_called()
        self.assertTrue(self.inspection.failed.is_set())
        self.audit.assert_called_once_with(None, None, None, False, reason='usage', fields=())

    def test_provider_refusal_is_not_unknown_usage(self):
        def error(kind, **extra):
            return json.dumps({'type': 'error', 'error': {'type': kind}, **extra}).encode()

        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ('93.184.216.34', 443))
        for status, body, unused in ((529, error('overloaded_error'), True), (429, error('rate_limit_error'), True),
                                     (529, b'{}', False), (529, b'not json', False),
                                     (402, error('billing_error'), False), (500, error('api_error'), False),
                                     (429, error('overloaded_error'), False),
                                     (429, error('rate_limit_error', usage={'input_tokens': 5}), False),
                                     (429, error('rate_limit_error', x=[{'usage': None}]), False),
                                     (429, error('rate_limit_error', usage=1).replace(b'usage', b'us\\u0061ge'), False),
                                     (429, error('rate_limit_error')[:-1] + b',"type":"error"}', False)):
            with self.subTest(status=status, body=body):
                self.usage.reset_mock()
                response = Mock(status=status, length=0, headers={'Content-Type': 'application/json'})
                response.read.return_value = body
                upstream = Mock()
                upstream.wrap_socket.return_value = FakeConnection(b'')
                with patch.object(egress, 'resolve_upstream', return_value=address), \
                     patch.object(egress.socket, 'socket'), \
                     patch.object(egress.http.client, 'HTTPResponse', return_value=nullcontext(response)):
                    egress._forward('api.anthropic.com', '/v1/messages', b'{}', (), upstream, self.usage, Mock())
                if unused:
                    self.usage.assert_called_once_with(None, False, rejected=True)
                else:
                    self.usage.assert_called_once_with(body, False)

    def test_forward_keeps_the_transport_error_when_usage_fails(self):
        upstream = Mock()
        transport_error = ssl.SSLCertVerificationError('synthetic verification failure')
        upstream.wrap_socket.side_effect = transport_error
        self.usage.side_effect = RuntimeError('synthetic accounting failure')
        address = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ('93.184.216.34', 443))
        self.inspection.upstream = upstream
        self.inspection.forward = egress._forward
        with patch.object(egress, 'resolve_upstream', return_value=address), patch.object(egress.socket, 'socket'):
            with self.assertRaises(ssl.SSLCertVerificationError) as raised:
                egress._forward(self.host, '/v1/messages', b'{}', (), upstream, self.usage, Mock())
            self.assertIs(raised.exception, transport_error)
            self.usage.reset_mock()
            self.assertTrue(self.inspect(sni=self.host)[0].startswith(b'HTTP/1.1 403'))
        self.usage.assert_called_once_with(None, False)
        self.assertTrue(self.inspection.failed.is_set())

    @unittest.skipUnless(sys.platform == 'darwin' and os.access('/usr/bin/openssl', os.X_OK),
                         'requires the macOS certificate generator')
    def test_generated_ca_passes_strict_tls_and_hostname_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            other_host = 'api.openai.com'
            certificate, server_context, _ = egress._tls_contexts(Path(tmp), {self.host, other_host})
            client_context = ssl.create_default_context(cafile=str(certificate))
            client_context.verify_flags |= ssl.VERIFY_X509_STRICT

            def handshake(host):
                client_input, client_output = ssl.MemoryBIO(), ssl.MemoryBIO()
                server_input, server_output = ssl.MemoryBIO(), ssl.MemoryBIO()
                client = client_context.wrap_bio(client_input, client_output, server_hostname=host)
                server = server_context.wrap_bio(server_input, server_output, server_side=True)
                complete = set()
                for _ in range(20):
                    for endpoint, incoming, outgoing in ((client, server_input, client_output),
                                                         (server, client_input, server_output)):
                        if endpoint not in complete:
                            try:
                                endpoint.do_handshake()
                                complete.add(endpoint)
                            except ssl.SSLWantReadError:
                                pass
                        if outgoing.pending:
                            incoming.write(outgoing.read())
                    if len(complete) == 2:
                        return server.wake_sni
                self.fail('In-memory TLS handshake did not complete')

            self.assertEqual(handshake(self.host), self.host)
            self.assertEqual(handshake(other_host), other_host)
            with self.assertRaises(ssl.SSLError):
                handshake('unlisted.example')


@unittest.skipUnless(os.name == 'posix', 'hook credentials require POSIX')
class HookTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin' or sys.platform.startswith('linux'), 'requires kernel peer credentials')
    def test_socket_report_uses_kernel_pid(self):
        reports = HookReports(Mock(return_value=False))
        forged = {'hook': 'delegation_gate', 'call': 'synthetic-call', 'tool': 'Read', 'decision': 'allow'}
        try:
            sender, receiver = socket.socketpair()
        except PermissionError:
            self.skipTest('local socket pair unavailable')
        with sender:
            sender.settimeout(1)
            sender.sendall(json.dumps(forged).encode('ascii') + b'\n')
            reports.serve(receiver, PeerCredentials())
            self.assertEqual(sender.recv(64), b'{"ok":false}\n')
        reports.authenticate_peer.assert_called_once_with(os.getpid())

    def test_only_proven_descendant_can_record_wake_decisions(self):
        def process(pid, parent, start):
            return SimpleNamespace(pid=pid, ppid=parent, start=start)

        with tempfile.TemporaryDirectory() as tmp:
            table = Mock()
            processes = {41: process(41, 1, 1), 42: process(42, 41, 2),
                         43: process(43, 1, 3)}
            table.get.side_effect = processes.get
            tree = WakeProcessTree(table, lambda: [], Mock(), Mock(), store=Path(tmp) / 'tracker.db',
                                   clock=Mock(), sleep=Mock(), marker_source=Mock(
                                       marker_for=lambda p: 'marker', contained=lambda marker: False))
            tree.bind_launch('wake', 41)
            reports = HookReports(lambda pid: tree.proves_descendant('wake', pid, 41))
            report = {'hook': 'delegation_gate', 'call': 'synthetic-call', 'tool': 'Read', 'decision': 'allow'}
            uid = os.geteuid()
            self.assertFalse(reports.dispatch(43, uid, report))
            self.assertFalse(reports.dispatch(41, uid, report))
            self.assertFalse(reports.dispatch(42, uid + 1, report))
            self.assertFalse(reports.dispatch(42, uid, {**report, 'credential': 'legacy'}))
            self.assertTrue(reports.dispatch(42, uid, report))
            processes[41] = process(41, 1, 4)
            approval = {**report, 'hook': 'approval_receipt'}
            self.assertFalse(reports.dispatch(42, uid, approval))
            processes[41] = process(41, 1, 1)
            self.assertTrue(reports.dispatch(42, uid, approval))
            self.assertEqual(reports.complete('synthetic-call', 'Read'), 'allow')
            self.assertIsNone(reports.complete('synthetic-call', 'Read'))

    def test_hook_denies_locally_even_when_receiver_acknowledges(self):
        payload = {'hook_event_name': 'PreToolUse', 'tool_use_id': 'synthetic-call', 'tool_name': 'Bash'}
        with patch('agent_bridge.session_messaging.wake_hook_client.report', return_value=True) as send:
            self.assertEqual(run('claude', 'socket', io.BytesIO(json.dumps(payload).encode())), 2)
            self.assertEqual([call.args[1]['decision'] for call in send.call_args_list], ['deny', 'deny'])
            shared = [os.path.realpath(tempfile.gettempdir())]
            payload.update(tool_name='Read', cwd='/wake', tool_input={'file_path': shared[0] + '/sample.txt'})
            self.assertEqual(run('claude', 'socket', io.BytesIO(json.dumps(payload).encode()), shared), 0)
            self.assertEqual(run('claude', 'socket', io.BytesIO(json.dumps(payload).encode())), 2)
            send.return_value = False
            self.assertEqual(run('claude', 'socket', io.BytesIO(json.dumps(payload).encode()), shared), 2)

    def test_wake_owned_hook_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for provider in ('claude', 'codex'):
                with self.subTest(provider=provider):
                    branch = root / provider
                    branch.mkdir(mode=0o700)
                    socket_path = root / 'sock'
                    args = install(provider, branch, socket_path, ('/project/a b.txt',))
                    config = branch / ('settings.json' if provider == 'claude' else 'hooks.json')
                    hook = json.loads(config.read_text())['hooks']['PreToolUse'][0]['hooks'][0]
                    self.assertEqual(hook.get('onFailure'), 'block' if provider == 'claude' else None)
                    command = [*shlex.split(hook['command']), *hook.get('args', ())]
                    self.assertIn(str(socket_path), command)
                    self.assertEqual(json.loads(command[-1]), ['/project/a b.txt'])
                    self.assertEqual(args, ('--settings', str(config)) if provider == 'claude' else ())
                    if provider == 'codex':
                        self.assertEqual((branch / 'config.toml').read_text(), '[features]\nhooks = true\n')

    def test_codex_without_provider_issued_trust_refuses(self):
        with tempfile.TemporaryDirectory() as tmp, patch(
                'agent_bridge.session_messaging.wake_hooks.listen', side_effect=lambda path, _: nullcontext(path)):
            directory = Path(tmp)
            (directory / 'branch').mkdir(mode=0o700)
            with self.assertRaisesRegex(RuntimeError, 'R19 Codex wake hook trust'), hook_socket(
                    SimpleNamespace(provider='codex'), directory, HookReports(Mock())):
                self.fail('Untrusted Codex hooks yielded a launch configuration')
