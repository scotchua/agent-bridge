import tempfile
from pathlib import Path
import unittest
from agent_bridge.session_messaging.branches import BranchStore


class BranchTest(unittest.TestCase):
    def test_copy_delete_and_original(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / 'record'
            source.write_text('original')
            branch = BranchStore(source, Path(d) / 'private')
            copy = branch.create()
            copy.write_text('changed')
            self.assertTrue(branch.verify_original())
            branch.delete()
            self.assertTrue(branch.verify_gone())
            source.write_text('changed')
            self.assertFalse(branch.verify_original())
