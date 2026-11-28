import os
import stat
import tempfile
import unittest

from jarvis_vault import ConversationVault


class ConversationVaultTests(unittest.TestCase):
    def test_audio_and_transcripts_are_private_and_retrievable(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "vault")
            vault = ConversationVault(path)
            vault.initialize("test vault passphrase")
            item = vault.record("User", "test", "hello", b"\x00\x00" * 160, 16000)
            self.assertTrue(item["has_audio"])
            self.assertEqual(vault.recent(1)[0]["text"], "hello")
            self.assertEqual(vault.stats()["wav_count"], 1)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o700)
            audio_path = next(
                os.path.join(path, name) for name in os.listdir(path)
                if name.endswith(".wav")
            )
            self.assertEqual(stat.S_IMODE(os.stat(audio_path).st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(os.stat(vault.index_path).st_mode), 0o600
            )

    def test_transcript_only_record_does_not_create_audio(self):
        with tempfile.TemporaryDirectory() as root:
            vault = ConversationVault(root)
            vault.initialize("test vault passphrase")
            item = vault.record("JARVIS", "twilio", "audio unavailable")
            self.assertFalse(item["has_audio"])
            self.assertEqual(vault.stats()["wav_count"], 0)

    def test_rejects_malformed_pcm(self):
        with tempfile.TemporaryDirectory() as root:
            vault = ConversationVault(root)
            vault.initialize("test vault passphrase")
            with self.assertRaises(ValueError):
                vault.record("User", "test", "invalid", b"\x00", 16000)


if __name__ == "__main__":
    unittest.main()
