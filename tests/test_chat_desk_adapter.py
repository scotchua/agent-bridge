from pathlib import Path
import unittest
from unittest.mock import patch

from test_easy_setup import Computer
from agent_bridge import broker, config, health, setup_cmd, store


class GuidedEvidenceTests(unittest.TestCase):
    def test_guided_evidence_matches_active_config_after_apply(self):
        computer = Computer(self)
        computer.go()
        folder = Path(computer.home) / '.agent-bridge' / 'canary-results'
        [result] = folder.glob('*.json')
        evidence = store.read_json(str(result))
        self.assertEqual(evidence['verification_profile'], setup_cmd.SHORT_CANARY_PROFILE)
        active = config.load()
        setup_cmd.validate_promotion(active, evidence, accept_short=True)

        from agent_bridge.chat.adapters import DeskAdapter
        (folder / 'broken.json').write_bytes(b'\xff')
        with patch.object(health, 'inspect_peer', return_value={
            'preflight': 'ok', 'auth': {'state': 'signed_in'}
        }), patch.object(broker, 'start', return_value={'ok': True, 'job_id': 'job'}) as start:
            adapter = DeskAdapter('codex')
            self.assertEqual(adapter.status()['state'], 'ready')
            with patch.object(health, 'inspect_peer', return_value={
                'preflight': 'ok', 'auth': {'state': 'not_signed_in'}
            }):
                self.assertEqual(adapter.status()['state'], 'signed_out')
            with patch.object(health, 'inspect_peer', return_value={'preflight': 'failed'}):
                self.assertEqual(adapter.status()['state'], 'failed')
            with patch.object(active, 'peer_allowed_classifications', return_value=('public',)), \
                 patch.object(config, 'load', return_value=active):
                self.assertEqual(adapter.status()['state'], 'not_allowed')
            with patch.object(active, 'local_first_enabled', return_value=True), \
                 patch.object(active, 'local_first_min_bytes', return_value=4), \
                 patch.object(config, 'load', return_value=active):
                adapter.ask('éé')
                start.assert_called_once_with(active, 'claude', {
                    'prompt': 'éé', 'source_classification': 'internal', 'label': 'review-desk',
                    'local_first': {'bypass': 'needs_judgment'},
                })
            result.unlink()
            self.assertEqual(adapter.status()['state'], 'not_checked')
