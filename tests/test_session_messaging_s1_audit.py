import tempfile
import unittest
from pathlib import Path
from agent_bridge.session_messaging.audit import Audit, is_approval_evidence


class AuditTests(unittest.TestCase):
    def test_audit(self):
        with tempfile.TemporaryDirectory() as d:
            a = Audit(Path(d)/'audit')
            a.append('message_refuse', 'a'*64, 'secret')
            self.assertNotIn('body', str(a.records()))
            self.assertFalse(is_approval_evidence(a.records()[0]))
            self.assertFalse(is_approval_evidence({'origin': 'session_restored'}))
