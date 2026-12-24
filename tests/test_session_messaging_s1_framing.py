"""Rules added after the first live Claude wake: request framing, list types,
keychain and loader reads in the sandbox profile."""
import unittest
from pathlib import Path

from agent_bridge import schema_validate as sv
from agent_bridge.session_messaging import egress
from agent_bridge.session_messaging.profile import SECURITY_BIN, generate_profile

from test_session_messaging_s1_safety import InspectionTests

KNOWN_BETA = sorted(egress.CLAUDE_BETAS)[0].encode()


class FramingTests(InspectionTests):
    def refused(self, **kwargs):
        self.audit.reset_mock()
        self.forward.reset_mock()
        sent = self.inspect(sni=self.host, **kwargs)
        self.forward.assert_not_called()
        return sent[0].startswith(b'HTTP/1.1 403') and self.audit.call_args.args[-1] is False

    def test_exact_beta_query_and_known_flags_are_forwarded(self):
        extra = b'anthropic-beta: ' + KNOWN_BETA + b'\r\nx-stainless-lang: js\r\nx-app: cli\r\n'
        self.assertEqual(self.inspect(sni=self.host, path='/v1/messages?beta=true', extra=extra),
                         [b'filtered response'])
        host, path, _, headers, _, _, _ = self.forward.call_args.args
        self.assertEqual(path, '/v1/messages?beta=true')
        self.assertEqual(headers, (b'anthropic-beta: ' + KNOWN_BETA,))
        self.audit.assert_called_once_with(self.host, '/v1/messages', 60, True)

    def test_unknown_betas_never_leave_and_do_not_stop_the_request(self):
        for sent, forwarded in ((b'synthetic-unknown-2099-01-01', ()),
                                (KNOWN_BETA + b',synthetic-unknown', (b'anthropic-beta: ' + KNOWN_BETA,)),
                                (b'synthetic-unknown,' + KNOWN_BETA, (b'anthropic-beta: ' + KNOWN_BETA,))):
            with self.subTest(sent=sent):
                self.forward.reset_mock()
                self.assertEqual(self.inspect(sni=self.host, extra=b'Anthropic-Beta: ' + sent + b'\r\n'),
                                 [b'filtered response'])
                self.assertEqual(self.forward.call_args.args[3], forwarded)

    def test_other_queries_malformed_betas_and_headers_are_refused(self):
        for kwargs in ({'path': '/v1/messages?beta=false'}, {'path': '/v1/messages?beta=true&x=1'},
                       {'path': '/v1/messages?'},
                       {'extra': b'anthropic-beta: ' + KNOWN_BETA + b', spaced\r\n'},
                       {'extra': b'anthropic-beta: ' + KNOWN_BETA + b',\r\n'},
                       {'extra': b'anthropic-beta: ' + b'a' * 81 + b'\r\n'},
                       {'extra': b'anthropic-beta: free text, "quoted"\r\n'},
                       {'extra': b'anthropic-beta: \r\n'},
                       {'extra': b'x-synthetic-extra: 1\r\n'},
                       {'extra': b'x-stainless-' + b'a' * 41 + b': 1\r\n'}):
            with self.subTest(kwargs=kwargs):
                self.assertTrue(self.refused(**kwargs))

    def test_beta_header_is_refused_on_other_hosts(self):
        self.policy = egress.Policy('codex', {'api.openai.com': {'/v1/responses': self.schema}},
                                    ['synthetic-model'])
        self.inspection.policy, self.host = self.policy, 'api.openai.com'
        self.assertTrue(self.refused(path='/v1/responses', extra=b'anthropic-beta: ' + KNOWN_BETA + b'\r\n'))

    def test_well_formed_non_model_calls_are_endpoint_refusals(self):
        for path in ('/api/claude_code/settings', '/v1/mcp_servers', '/api/claude_code/policy_limits'):
            with self.subTest(path=path):
                self.assertTrue(self.refused(path=path))
                self.assertEqual(self.audit.call_args.kwargs['reason'], 'endpoint')


class ListTypeTests(unittest.TestCase):
    def test_scalar_type_lists_validate_each_alternative(self):
        schema = {'type': ['string', 'null']}
        sv.assert_supported(schema)
        self.assertEqual(sv.validate('synthetic', schema), [])
        self.assertEqual(sv.validate(None, schema), [])
        self.assertNotEqual(sv.validate(3, schema), [])
        self.assertNotEqual(sv.validate(True, {'type': ['integer', 'null']}), [])

    def test_string_or_array_applies_items_only_to_arrays(self):
        schema = {'type': ['string', 'array'], 'items': {'type': 'integer'}}
        sv.assert_supported(schema)
        self.assertEqual(sv.validate('synthetic', schema), [])
        self.assertEqual(sv.validate([1, 2], schema), [])
        self.assertNotEqual(sv.validate(['x'], schema), [])
        self.assertNotEqual(sv.validate({}, schema), [])

    def test_bad_type_lists_are_unsupported(self):
        for t in ([], ['string', 'string'], ['string', 'currency'], ['string', 7]):
            with self.subTest(t=t), self.assertRaises(sv.SchemaSupportError):
                sv.assert_supported({'type': t})

    def test_egress_closed_schema_check_follows_list_types(self):
        with self.assertRaises(egress.Refused):
            egress._closed_schema({'type': ['string', 'object'], 'properties': {}})
        egress._closed_schema({'type': ['string', 'array'], 'items': {'type': 'string'}})


class ProfileReadTests(unittest.TestCase):
    args = dict(cwd='/tmp/session', branch='/tmp/branch', temp='/tmp/private', port=1234)

    def test_keychain_read_is_claude_only_and_bound_to_security_tool(self):
        with self.assertRaises(ValueError):
            generate_profile(**self.args, provider='codex', keychain_dir='/tmp/synthetic-home/Library/Keychains')
        profile = generate_profile(**self.args, provider='claude', deny_reads=['/tmp/synthetic-home/.claude'],
                                   keychain_dir='/tmp/synthetic-home/Library/Keychains')
        keychain = Path('/tmp/synthetic-home/Library/Keychains').resolve()
        rule = (f'(allow file-read* (require-all (subpath "{keychain}") '
                f'(process-path "{SECURITY_BIN}")))')
        self.assertIn(rule, profile)
        self.assertLess(profile.index('(deny file-read* (subpath'), profile.index(rule))
        self.assertNotIn('file-write', rule)

    def test_parent_directories_get_metadata_only(self):
        profile = generate_profile(**self.args, read_files=['/tmp/deep/dir/exact'])
        parent = Path('/tmp/deep/dir/exact').resolve().parent
        line = next(row for row in profile.splitlines() if row.startswith('(allow file-read-metadata'))
        self.assertIn(f'(literal "{parent}")', line)
        self.assertNotIn('(literal "/")', line)
        self.assertNotIn(f'(subpath "{parent}")', profile)
        self.assertEqual(generate_profile(**self.args).count('file-read-metadata'), 0)


del InspectionTests  # Its own module runs it; keep only the subclass here.

if __name__ == '__main__':
    unittest.main()
