import unittest

from agent_bridge.chat.policy import RoomPolicy
from agent_bridge.chat.storage import LABELS


class PolicyConfig:
    def __init__(self, routes=()):
        self.client_derived_routes = frozenset(routes)
        self.allowed_classifications = ('public', 'synthetic')

    def peer_allowed_classifications(self, target):
        allowed = ('public',) if target in ('hermes', 'grok') else self.allowed_classifications
        return (*allowed, 'client_derived') if 'peer' in self.client_derived_routes else allowed


class AllowedTests(unittest.TestCase):
    def test_unconfigured_policy_uses_all_room_labels(self):
        self.assertEqual(RoomPolicy(False)._allowed('claude'), LABELS)

    def test_per_peer_policy_applies_to_hermes_and_grok(self):
        policy = RoomPolicy(PolicyConfig())
        for target in ('hermes', 'grok'):
            with self.subTest(target=target):
                self.assertEqual(policy._allowed(target), ('public',))
                with self.assertRaisesRegex(ValueError, 'refuses this classification'):
                    policy.authorize(target, 'synthetic')


class EffectiveClassificationTests(unittest.TestCase):
    def test_opted_in_client_derived_label_stays_client_derived(self):
        policy = RoomPolicy(PolicyConfig(('peer',)))
        self.assertEqual(policy.effective_classification(['public', 'client-derived']),
                         'client-derived')

    def test_revoking_the_peer_route_takes_effect_without_a_restart(self):
        cfg = PolicyConfig(('peer',))
        policy = RoomPolicy(cfg)
        cfg.client_derived_routes = frozenset()
        with self.assertRaisesRegex(ValueError, 'refuses this classification'):
            policy.effective_classification(['client-derived'])

    def test_a_settings_error_refuses_client_derived(self):
        class Broken(PolicyConfig):
            @property
            def client_derived_routes(self):
                raise ValueError('client_derived_routes must be a list')

            @client_derived_routes.setter
            def client_derived_routes(self, value):
                pass

        self.assertFalse(RoomPolicy(Broken()).allow_client)


class AuthorizeTests(unittest.TestCase):
    def test_configured_policy_rejects_unknown_peer(self):
        policy = RoomPolicy(PolicyConfig())
        with self.assertRaisesRegex(ValueError, '^Unknown peer$'):
            policy.authorize('invented-peer', 'public')

    def test_public_does_not_need_client_opt_in(self):
        RoomPolicy(False).authorize('claude', 'public')


if __name__ == '__main__':
    unittest.main()
