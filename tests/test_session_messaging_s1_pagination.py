import json
import unittest
from types import SimpleNamespace
from agent_bridge.session_messaging.mcp_tools import tools


class PaginationTests(unittest.TestCase):
    def test_pages_and_validation(self):
        record = SimpleNamespace(session_id='s')
        rows = [{'id': i, 'sender': 'x' * 12000} for i in range(1, 13)]
        store = SimpleNamespace(inbox=lambda record: rows, dropped=lambda record: [], thread=lambda record, thread: rows)
        registry = SimpleNamespace(opted_in_as=lambda caller: caller is record)
        available = tools(registry, store, resolver=lambda: record)
        for name, extra in [('read_session_inbox', {}), ('read_session_thread', {'thread': 't'})]:
            handler = available[name]['handler']
            seen = []
            cursor = None
            pages = 0
            while True:
                args = dict(extra, limit=4)
                if cursor: args['cursor'] = cursor
                result = handler(args); self.assertTrue(result['ok'])
                self.assertLess(len(json.dumps(result).encode()) + 1, 60000)
                seen.extend(row['id'] for row in result['messages']); pages += 1
                cursor = result.get('next_cursor')
                if not cursor: break
            self.assertEqual(pages, 3); self.assertEqual(seen, list(range(1, 13)))
            for args in ({'limit': 0}, {'limit': 51}, {'limit': True}, {'cursor': 'bad'}):
                self.assertFalse(handler(dict(extra, **args))['ok'])
            result = handler(dict(extra, limit=50))
            self.assertLess(len(json.dumps(result).encode()) + 1, 60000)
            self.assertIn('next_cursor', result)
