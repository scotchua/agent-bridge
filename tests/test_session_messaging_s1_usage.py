import json
import tempfile
import unittest
from pathlib import Path

from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.switches import Switches
from agent_bridge.session_messaging.usage import UsageLedger, anthropic, openai, bound_input
from test_session_messaging_s1_wake import WakeTests


def stream(*events):
    return ''.join('data: ' + json.dumps(event) + '\n\n' for event in events).encode()


class UsageTests(unittest.TestCase):
    def test_parsers(self):
        self.assertEqual(anthropic('{"usage":{"input_tokens":2,"output_tokens":3,"cache_read_input_tokens":4}}'), (6, 3))
        self.assertEqual(openai('{"usage":{"input_tokens":2,"output_tokens":3}}'), (2, 3))
        start = {'type': 'message_start', 'message': {'usage': {'input_tokens': 2}}}
        delta = {'type': 'message_delta', 'usage': {'output_tokens': 3}}
        stop = {'type': 'message_stop'}
        self.assertEqual(anthropic(stream(start, delta, stop), True), (2, 3))
        self.assertIsNone(anthropic(stream(start, delta), True))
        created = {'type': 'response.created', 'response': {'id': 'r1'}}
        completed = {'type': 'response.completed', 'response': {'id': 'r1', 'usage': {'input_tokens': 2, 'output_tokens': 3}}}
        self.assertEqual(openai(stream(created, completed), True), (2, 3))
        self.assertIsNone(openai(stream(completed), True))
        self.assertIsNone(openai(stream({'type': 'response.created'}), True))
        for parser in (anthropic, openai):
            for value in (-1, True, '2', None):
                self.assertIsNone(parser(json.dumps({'usage': {'input_tokens': value, 'output_tokens': 3}})))
            self.assertIsNone(parser(b'bad'))

    def test_input_counts_that_grow_during_a_stream_are_counted(self):
        start = {'type': 'message_start', 'message': {'usage': {'input_tokens': 2, 'cache_read_input_tokens': 5}}}
        stop = {'type': 'message_stop'}

        def total(*usages):
            return anthropic(stream(start, *({'type': 'message_delta', 'usage': usage} for usage in usages), stop), True)

        self.assertEqual(total({'input_tokens': 20, 'cache_read_input_tokens': 30, 'output_tokens': 1}), (50, 1))
        self.assertEqual(total({'input_tokens': 20, 'cache_creation_input_tokens': 4, 'output_tokens': 1},
                               {'input_tokens': None, 'output_tokens': 3}), (29, 3))
        self.assertEqual(total({'input_tokens': 0, 'output_tokens': 1}), (7, 1))  # never below the start
        for bad in (-1, True, '20', 1.5):
            self.assertIsNone(total({'input_tokens': bad, 'output_tokens': 1}))

    def test_reviewer_invalid_sequences(self):
        bad = {'type': 'message_start', 'message': {'usage': None}}
        start = {'type': 'message_start', 'message': {'usage': {'input_tokens': 1}}}
        delta = {'type': 'message_delta', 'usage': {'output_tokens': 2}}
        self.assertIsNone(anthropic(stream(bad, start, delta, {'type': 'message_stop'}), True))
        done = {'type': 'response.completed', 'response': {'usage': {'input_tokens': 1, 'output_tokens': 2}}}
        self.assertIsNone(openai(stream(done, {'type': 'response.created'}), True))

    def test_openai_response_lifecycle(self):
        """S1R-31 normal phases parse; S1R-10 mismatched or failed responses do not."""
        def ev(kind, rid, **extra):
            return {'type': kind, 'response': {'id': rid, **extra}}
        usage = {'input_tokens': 1, 'output_tokens': 2}
        text = {'type': 'response.output_text.delta', 'delta': 'hi'}
        self.assertEqual(openai(stream(ev('response.created', 'a'), ev('response.in_progress', 'a'), text,
                                       ev('response.completed', 'a', usage=usage)), True), (1, 2))
        conflicting = {'type': 'response.completed', 'response_id': 'b', 'response': {'id': 'a', 'usage': usage}}
        null_nested = {'type': 'response.completed', 'response_id': 'a', 'response': {'id': None, 'usage': usage}}
        for events in ((ev('response.created', 'a'), conflicting),
                       (ev('response.created', 'a'), null_nested),
                       (ev('response.created', 'a'), ev('response.completed', 'b', usage=usage)),
                       (ev('response.created', 'a'), ev('response.failed', 'a'), ev('response.completed', 'a', usage=usage)),
                       (ev('response.created', 'a'), ev('response.in_progress', 'b'), ev('response.completed', 'a', usage=usage)),
                       (ev('response.created', 'a'), ev('response.created', 'a'), ev('response.completed', 'a', usage=usage)),
                       (ev('response.created', 'a'), ev('response.incomplete', 'a', usage=usage)),
                       (ev('response.created', 'a'), ev('response.completed', 'a', usage=usage), text)):
            with self.subTest(events=events):
                self.assertIsNone(openai(stream(*events), True))

    def test_bounds(self):
        self.assertEqual(bound_input(['é', 'a'], 2, True), 7)
        for parts, allowance, flag in [([None], 0, True), (['a'], None, True), (['a'], 0, False)]:
            self.assertIsNone(bound_input(parts, allowance, flag))

    def test_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp); audit = Audit(p/'audit')
            switches = Switches(p/'switch', audit, approval_verifier=lambda ref: ref == 'verified')
            switches.set_global(True, 'verified'); switches.set_session('s', True, 'verified')
            ledger = UsageLedger(p/'usage', cap_tokens=10, switches=switches, audit=audit)
            ledger.record_call('a', 'codex', (1, 1), cost=1000000)
            self.assertIsNone(ledger.finish_wake('a', 's'))
            ledger.record_call('b', 'codex', (6, 5))
            self.assertEqual(ledger.finish_wake('b', 's'), 'usage_cap')
            self.assertFalse(switches.is_enabled('s'))
            with self.assertRaises(ValueError): switches.set_session('s', True, 'bad')
            switches.set_session('s', True, 'verified')
            ledger.record_call('c', 'codex', None)
            self.assertEqual(ledger.finish_wake('c', 's'), 'usage_missing')
            self.assertEqual(ledger.shutoff_reason('s'), 'usage_missing')


class CoordinatorUsageTests(WakeTests):
    def test_usage_shutoff(self):
        self.adapter.usages = [(300001, 0)]
        self.assertEqual(self.deliver().outcome, 'reply_posted')
        self.assertFalse(self.switches.is_enabled('target'))
        self.assertEqual(self.coordinator.ledger.shutoff_reason('target'), 'usage_cap')

    def test_failure_shutoff(self):
        self.adapter.usages = [None]
        self.adapter.exception = RuntimeError()
        self.assertEqual(self.deliver().outcome, 'reply_failed')
        self.assertFalse(self.switches.is_enabled('target'))

    def test_no_reported_calls_is_missing(self):
        self.adapter.usages = []
        self.deliver()
        self.assertEqual(self.coordinator.ledger.shutoff_reason('target'), 'usage_missing')

    def test_failure_ignores_adapter_attribute(self):
        self.adapter.usages = [(1, 1)]
        self.adapter.exception = RuntimeError()
        self.assertEqual(self.deliver().outcome, 'reply_failed')
        self.assertEqual(self.coordinator.ledger.shutoff_reason('target'), 'usage_missing')

    def test_bound_refusals(self):
        self.coordinator.ledger.input_cap = 1
        self.assertEqual(self.deliver().outcome, 'refused')
        self.assertIsNone(self.adapter.prompt)

class RouteSourceTests(WakeTests):
    def test_config_route_mismatch_refuses(self):
        self.coordinator.provider_routes = {'codex': 'other_route', 'claude': 'claude_resume'}
        self.assertEqual(self.deliver().outcome, 'refused')
        self.assertEqual(self.audit.records()[-1]['reason'], 'provenance_unverified')

    def test_config_route_match_allows(self):
        self.coordinator.provider_routes = {'codex': 'codex_resume', 'claude': 'claude_resume'}
        self.assertEqual(self.deliver().outcome, 'reply_posted')


class StreamFramingTests(unittest.TestCase):
    def test_rejects_anthropic_sequence_and_usage_violations(self):
        start = {'type': 'message_start', 'message': {'usage': {'input_tokens': 1}}}
        delta = lambda n: {'type': 'message_delta', 'usage': {'output_tokens': n}}
        stop = {'type': 'message_stop'}
        for events in (({'type': 'ping'}, start, delta(1), stop),
                       (start, {'type': 'unknown'}, delta(1), stop),
                       (start, delta(2), delta(1), stop),
                       (start, delta(True), stop), (start, delta(1), stop, {'type': 'ping'}),
                       (start, start, delta(1), stop), (start, delta(1))):
            with self.subTest(events=events): self.assertIsNone(anthropic(stream(*events), True))
        for bad in (None, [], {}, {'type': 1}):
            self.assertIsNone(anthropic(stream(start, delta(1), stop, bad), True))

    def test_rejects_openai_bad_records_and_late_usage(self):
        done = {'type': 'response.completed', 'response': {'usage': {'input_tokens': 1, 'output_tokens': 2}}}
        for events in ((done, done), (done, {'type': 'response.other', 'usage': {}}),
                       (done, {'type': 'response.other', 'response': {'usage': {}}}),
                       (done, {}), (done, []), (done, {'type': 1})):
            with self.subTest(events=events): self.assertIsNone(openai(stream(*events), True))
        self.assertIsNone(openai(stream(done) + b'data: {bad}\n\n', True))
