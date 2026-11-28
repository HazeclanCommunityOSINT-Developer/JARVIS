import json
import os
from pathlib import Path
import tempfile
import unittest

from jarvis_telegram import TelegramBotDaemon, _validated_config, save_telegram_settings

TOKEN = "123456:ABCdef_ghi-JKL"


def _update(user_id, text="hello", chat_type="private"):
    return {"message": {"from": {"id": user_id}, "chat": {"id": user_id, "type": chat_type},
                        "text": text}}


class TelegramAllowlistTests(unittest.TestCase):
    def _daemon(self, allowed):
        received, sent = [], []
        daemon = TelegramBotDaemon(
            TOKEN, allowed, lambda user_id, text: received.append((user_id, text)) or "reply")
        daemon._send_message = lambda chat_id, text: sent.append((chat_id, text))
        return daemon, received, sent

    def test_enabling_without_allowed_users_is_rejected(self):
        for config in ({"enabled": True, "bot_token": TOKEN},
                       {"enabled": True, "bot_token": TOKEN, "allowed_user_ids": []},
                       {"bot_token": TOKEN}):
            with self.assertRaises(ValueError):
                _validated_config(config)

    def test_disabled_config_may_have_empty_allowlist(self):
        validated = _validated_config({"enabled": False, "bot_token": TOKEN})
        self.assertEqual(validated["allowed_user_ids"], [])

    def test_saving_enabled_settings_without_allowed_users_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "telegram.json")
            with self.assertRaises(ValueError):
                save_telegram_settings(
                    path, {"enabled": True, "bot_token": TOKEN, "allowed_user_ids": []})
            self.assertFalse(Path(path).exists())
            save_telegram_settings(
                path, {"enabled": True, "bot_token": TOKEN, "allowed_user_ids": ["42"]})
            self.assertEqual(json.loads(Path(path).read_text())["allowed_user_ids"], [42])

    def test_daemon_refuses_an_empty_allowlist(self):
        with self.assertRaises(ValueError):
            TelegramBotDaemon(TOKEN, [], lambda *_: "reply")

    def test_legacy_enabled_config_with_empty_allowlist_does_not_start(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "telegram.json"
            path.write_text(json.dumps({"enabled": True, "bot_token": TOKEN}))
            os.chmod(path, 0o600)
            with self.assertRaises(RuntimeError):
                TelegramBotDaemon.from_config(str(path), lambda *_: "reply")

    def test_unlisted_users_get_no_response(self):
        daemon, received, sent = self._daemon([42])
        daemon._handle_update(_update(7, "hello"))
        daemon._handle_update(_update(7, "/id"))
        self.assertEqual(received, [])
        self.assertEqual(sent, [])

    def test_listed_users_are_served(self):
        daemon, received, sent = self._daemon([42])
        daemon._handle_update(_update(42, "hello"))
        self.assertEqual(received, [(42, "hello")])
        self.assertEqual(sent, [(42, "reply")])


if __name__ == "__main__":
    unittest.main()
