import copy
from pathlib import Path
from unittest.mock import patch
from test_chat_storage import StorageTests
from agent_bridge import broker, config
from agent_bridge.errors import BrokerError
from agent_bridge.chat.policy import RoomPolicy, room_config


class PolicyTests(StorageTests):
    def test_room_never_relaxes_bridge_client_policy(self):
        cfg = config.load()
        cfg.raw = copy.deepcopy(cfg.raw)
        cfg.raw['state_root'] = str(Path(self.temp.name) / 'bridge')
        with patch('agent_bridge.chat.policy.verify_private_directory'):
            scoped = room_config(cfg, RoomPolicy(False))
        for candidate in (cfg, scoped):
            with self.assertRaises(BrokerError):
                broker._validate_common(candidate, {'prompt': 'fixture', 'source_classification': 'client-derived'}, broker.START_FIELDS, 'claude')
        for peer in ('claude', 'codex'):
            with self.assertRaises(ValueError):
                RoomPolicy(False).authorize(peer, 'client-derived')
        with self.assertRaises(ValueError): RoomPolicy(True)

    def test_classifications_are_not_downgraded(self):
        policy = RoomPolicy(False)
        self.assertEqual(policy.effective_classification(['internal', 'public']), 'internal')
        for label in ('client-derived', 'secret'):
            with self.assertRaises(ValueError): policy.effective_classification([label, 'public'])
        with self.assertRaises(ValueError): policy.authorize('unknown', 'public')

    def test_insecure_storage_refuses_room(self):
        with patch('agent_bridge.chat.policy.verify_private_directory', side_effect=ValueError('ACL failed')):
            with self.assertRaises(ValueError): room_config(config.load(), RoomPolicy(False))

    def test_a_later_no_counts_in_a_room_that_is_already_open(self):
        def settings(**changes):
            cfg = config.load()
            return config.Config({**copy.deepcopy(cfg.raw), 'allowed_source_classifications': ['public', 'synthetic', 'internal'],
                                  'refused_source_classifications': [], **changes}, cfg.path)
        now = [settings()]
        policy = RoomPolicy(settings(), current=lambda: now[0])
        for peer in ('claude', 'codex', 'grok'):
            policy.authorize(peer, 'internal')
        for no in ({'allowed_source_classifications': ['public', 'synthetic']}, {'refused_source_classifications': ['Internal']}):
            now[0] = settings(**no)
            for peer in ('claude', 'codex', 'grok'):
                with self.assertRaises(ValueError): policy.authorize(peer, 'internal')
                policy.authorize(peer, 'public')
        with patch.object(policy, 'current', side_effect=ValueError('unreadable')):
            with self.assertRaises(ValueError): policy.authorize('claude', 'public')
        # A yes given later never widens an open room.
        narrow = RoomPolicy(settings(allowed_source_classifications=['public']), current=settings)
        with self.assertRaises(ValueError): narrow.authorize('claude', 'internal')

    def test_global_classification_policy_applies_to_grok(self):
        cfg = config.load()
        cfg.raw = copy.deepcopy(cfg.raw)
        cfg.raw['allowed_source_classifications'] = ['public', 'synthetic']
        policy = RoomPolicy(cfg)
        with self.assertRaises(ValueError):
            policy.authorize('grok', 'internal')
