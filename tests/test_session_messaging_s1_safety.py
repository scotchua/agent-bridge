from contextlib import nullcontext
import io
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_bridge.session_messaging import egress
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.branches import WakeBranchStore
from agent_bridge.session_messaging.claude_config import verify_real_config
from agent_bridge.session_messaging.lifecycle import Lifecycle
from agent_bridge.session_messaging.wake_hooks import HookReports, hook_socket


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


class InspectionTests(unittest.TestCase):
    host = 'api.anthropic.com'

    def setUp(self):
        self.schema = {'type': 'object', 'additionalProperties': False,
                       'required': ['model', 'input'],
                       'properties': {'model': {'type': 'string'}, 'input': {'type': 'object',
                                      'additionalProperties': False, 'properties': {'text': {'type': 'string'}}}}}
        self.policy = egress.Policy('claude', {self.host: {'/v1/messages': self.schema}}, ['synthetic-model'])
        self.audit, self.usage, self.forward = Mock(), Mock(), Mock(return_value=b'filtered response')
        self.server = Mock()
        self.inspection = egress.Inspection(self.policy, self.server, object(), self.audit,
                                             self.usage, forward=self.forward)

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
        self.audit.assert_called_once_with(True)
        host, path, body, _, _ = self.forward.call_args.args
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
                self.audit.assert_called_once_with(False)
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
                self.audit.assert_called_once_with(False)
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

    def test_listener_bind_failure_never_yields_endpoint(self):
        with patch.object(egress.socket, 'socket') as create:
            create.return_value.__enter__.return_value.bind.side_effect = OSError('bind refused')
            with self.assertRaises(OSError), egress.proxy(
                Path('/synthetic'), self.policy, 'wake', self.audit, self.usage,
                tls_contexts=lambda *_: (Path('/synthetic/public.pem'), Mock(), Mock()),
            ):
                self.fail('Unavailable listener yielded a proxy endpoint')

    @unittest.skipUnless(sys.platform == 'darwin' and os.access('/usr/bin/openssl', os.X_OK),
                         'requires the macOS certificate generator')
    def test_generated_ca_passes_strict_tls_and_hostname_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            certificate, server_context, _ = egress._tls_contexts(Path(tmp), {self.host})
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
            with self.assertRaises(ssl.SSLCertVerificationError):
                handshake('unlisted.example')


@unittest.skipUnless(os.name == 'posix', 'hook credentials require POSIX')
class HookTests(unittest.TestCase):
    def test_only_verified_hook_peer_can_record_a_wake_decision(self):
        record = Mock(return_value=True)
        authenticate = Mock(side_effect=lambda pid, wake, hook: pid == 42)
        reports = HookReports('wake', record, authenticate)
        report = {'hook': 'delegation_gate', 'credential': reports.credentials['delegation_gate'],
                  'decision': 'deny'}
        uid = os.geteuid()
        self.assertFalse(reports.dispatch(43, uid, report))
        self.assertFalse(reports.dispatch(42, uid + 1, report))
        self.assertFalse(reports.dispatch(42, uid, {**report, 'credential': 'invalid'}))
        self.assertFalse(reports.dispatch(42, uid, {**report, 'action': 'relay'}))
        self.assertFalse(reports.dispatch(42, uid, {**report, 'decision': 'approval_candidate'}))
        record.assert_not_called()
        self.assertTrue(reports.dispatch(42, uid, report))
        record.assert_called_once_with('wake', 'delegation_gate', 'deny')

    def test_production_hook_credential_delivery_refuses(self):
        with self.assertRaisesRegex(RuntimeError, 'R19'), hook_socket(None, 'wake', Path('/synthetic')):
            self.fail('Unverified credential delivery yielded a hook socket')

    def test_hook_socket_passes_credentials_through_host_transport(self):
        transport = Mock()
        binding = Mock()
        transport.bind.return_value = nullcontext(binding)
        binding.install.return_value = nullcontext()
        launch, directory = Mock(), Path('/synthetic')
        with patch('agent_bridge.session_messaging.wake_hooks.listen') as listener:
            listener.side_effect = lambda path, reports: nullcontext(path)
            with hook_socket(launch, 'wake', directory, transport) as path:
                transport.bind.assert_called_once_with(launch, 'wake')
                reports = listener.call_args.args[1]
                self.assertEqual(path, directory / 'h')
                installed_path, secrets = binding.install.call_args.args
                self.assertEqual(installed_path, path)
                self.assertEqual(secrets, reports.credentials)
                self.assertEqual(len(set(secrets.values())), 2)
                self.assertEqual(launch.mock_calls, [])
