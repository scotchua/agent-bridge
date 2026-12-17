import unittest
from unittest.mock import patch

from agent_bridge.session_messaging.screen import screen


class ScreenTests(unittest.TestCase):
    def test_ordinary_content(self):
        for body in ("Please review the draft.", "/tmp/room/report.txt"):
            self.assertTrue(screen(body, "internal", {"label": "Review"}).accepted)

    def test_sensitive_material(self):
        for body in ("contact person@example.invalid", "-----BEGIN PRIVATE " + "KEY-----",
                     "git SHA: a9f3c2d4b8e60123fedcba9876543210abcd1234",
                     "550e8400-e29b-41d4-a716-446655440000"):
            self.assertFalse(screen(body, "internal", {}).accepted)

    def test_metadata_and_classification(self):
        self.assertFalse(screen("ok", "client_derived", {}).accepted)
        self.assertFalse(screen("ok", "internal", {"label": "person@example.invalid"}).accepted)
        self.assertFalse(screen("ok", "internal", {str(i): "value" for i in range(17)}).accepted)

    def test_screen_error_fails_closed(self):
        with patch("agent_bridge.session_messaging.screen.identifier_classes", side_effect=RuntimeError):
            self.assertFalse(screen("ok", "internal", {}).accepted)


if __name__ == "__main__":
    unittest.main()
