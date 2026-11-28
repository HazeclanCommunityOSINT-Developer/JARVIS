import os
from pathlib import Path
import stat
import tempfile
import unittest

from jarvis_twilio import MAX_CONFIG_BYTES, TwilioBridge


class TwilioConfigSecurityTests(unittest.TestCase):
    @staticmethod
    def _make_config(directory, content=b"{}", mode=0o600):
        directory = Path(directory) / "config"
        directory.mkdir()
        config_path = directory / "twilio.json"
        config_path.write_bytes(content)
        os.chmod(config_path, mode)
        return directory, config_path

    def test_config_directory_is_restricted_to_its_owner(self):
        with tempfile.TemporaryDirectory() as root:
            directory, config_path = self._make_config(root)
            os.chmod(directory, 0o775)
            TwilioBridge(str(config_path), lambda *_: None)
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_config_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "twilio"
            directory.mkdir()
            target = directory / "target.json"
            target.write_text("{}", encoding="utf-8")
            os.chmod(target, 0o600)
            config_path = directory / "twilio.json"
            config_path.symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, "unavailable or unsafe"):
                TwilioBridge(str(config_path), lambda *_: None)

    def test_config_hardlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            directory, config_path = self._make_config(root)
            os.link(config_path, directory / "alias.json")
            with self.assertRaisesRegex(RuntimeError, "hard links"):
                TwilioBridge(str(config_path), lambda *_: None)

    def test_group_or_world_readable_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            _, config_path = self._make_config(root, mode=0o644)
            with self.assertRaisesRegex(RuntimeError, "owner-only"):
                TwilioBridge(str(config_path), lambda *_: None)

    def test_oversized_config_is_rejected_before_json_parsing(self):
        with tempfile.TemporaryDirectory() as root:
            _, config_path = self._make_config(
                root, content=b" " * (MAX_CONFIG_BYTES + 1))
            with self.assertRaisesRegex(RuntimeError, "bounded"):
                TwilioBridge(str(config_path), lambda *_: None)

    def test_duplicate_config_fields_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            _, config_path = self._make_config(
                root, content=b'{"auth_token":"first","auth_token":"second"}')
            with self.assertRaisesRegex(RuntimeError, "Could not read Twilio config"):
                TwilioBridge(str(config_path), lambda *_: None)


if __name__ == "__main__":
    unittest.main()
