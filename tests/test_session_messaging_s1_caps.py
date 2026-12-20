import tempfile
import threading
import unittest
from pathlib import Path
from agent_bridge.session_messaging.audit import Audit
from agent_bridge.session_messaging.caps import Caps


class CapsTests(unittest.TestCase):
    def test_limits_and_audit(self):
        with tempfile.TemporaryDirectory() as d:
            audit = Audit(Path(d) / 'audit')
            settings = {'thread': 1, 'session_hour': 2, 'global_day': 3}
            caps = Caps(Path(d) / 'caps', audit, settings, clock=lambda: 100000)
            settings['thread'] = 99
            with self.assertRaises(TypeError):
                caps.limits['thread'] = 99
            self.assertTrue(caps.check_and_consume('a', 's'))
            self.assertFalse(caps.check_and_consume('a', 'other'))
            self.assertTrue(caps.check_and_consume('b', 's'))
            self.assertFalse(caps.check_and_consume('c', 's'))
            self.assertTrue(caps.check_and_consume('c', 'other'))
            self.assertFalse(caps.check_and_consume('d', 'third'))
            self.assertEqual([r['reason'] for r in audit.records()], ['thread', 'session_hour', 'global_day'])

    def test_last_unit_race(self):
        with tempfile.TemporaryDirectory() as d:
            audit = Audit(Path(d) / 'audit')
            caps = Caps(Path(d) / 'caps', audit, {'global_day': 1})
            barrier = threading.Barrier(2)
            results = []
            def run(i):
                barrier.wait()
                results.append(caps.check_and_consume(str(i), str(i)))
            threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
            for t in threads: t.start()
            for t in threads: t.join()
            self.assertEqual(sorted(results), [False, True])
            self.assertEqual(len(audit.records()), 1)
