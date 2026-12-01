"""Inspect installation artifacts without executing the installer or launchd."""
import ast
from pathlib import Path
import plistlib
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from agent_bridge.authority.service.release import release_digest
import tempfile


class InstalledLayoutTests(unittest.TestCase):
    def test_plist_is_a_service_account_template_with_isolated_python(self):
        value = plistlib.loads((ROOT / 'config/com.agent-bridge.authority.plist.example').read_bytes())
        self.assertEqual((value['UserName'], value['GroupName']), ('agentauthority', 'agentauthority'))
        self.assertEqual(value['ProgramArguments'][1:4], ['-I', '-S', '-B'])
        self.assertIn('current/service-entry.py', value['ProgramArguments'][-1])
        self.assertTrue(value['ProgramArguments'][0].startswith('__'))
        self.assertEqual(value['Umask'], 0o077)

    def test_installer_embedded_python_parses_and_resolves_ids(self):
        text = (ROOT / 'scripts/install-authority-service.sh').read_text()
        python = text.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        ast.parse(python)
        self.assertIn("pwd.getpwnam('agentauthority')", python)
        self.assertIn("grp.getgrnam('agentauthority')", python)
        self.assertIn("code.chmod(0o555)", python)
        self.assertIn("sockets.chmod(0o755)", python)
        self.assertIn("plist.chmod(0o644)", python)
        self.assertNotIn('launchctl ', text)

    def test_release_identity_binds_paths_and_bytes_and_refuses_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'entry.py'
            source.write_text('synthetic')
            first = release_digest(root)
            source.rename(root / 'other.py')
            second = release_digest(root)
            self.assertNotEqual(first, second)
            (root / 'other.py').write_text('changed')
            self.assertNotEqual(second, release_digest(root))
            if sys.platform != 'win32':
                (root / 'link').symlink_to('other.py')
                with self.assertRaises(ValueError):
                    release_digest(root)
