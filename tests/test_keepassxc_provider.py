from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jeepney import HeaderFields
from JARVIS_CLI_AUTHENTICATION.jarvis_auth import AuthenticationError, AuthenticationManager
from JARVIS_CLI_AUTHENTICATION.jarvis_keepass import KeePassXCSecretStore, SECRET_SERVICE


class KeePassXCProviderTests(unittest.TestCase):
    def setUp(self):
        self.store = object.__new__(KeePassXCSecretStore)
        self.store._connection = Mock()
        self.store.database_path = "/home/example/JARVIS-v1.2.kdbx"
        self.store.collection_label = None
        self.store._secretstorage = Mock()
        self.bus = Mock()
        self.bus.NameHasOwner.return_value = (True,)
        self.bus.GetNameOwner.return_value = (":1.42",)
        self.bus.GetConnectionUnixProcessID.return_value = (321,)
        self.bus.GetConnectionUnixUser.return_value = (1000,)
        self.systemd = Mock()
        self.systemd.get.side_effect = lambda prop: {
            "MainPID": (("u", 321),),
            "ExecStart": (("a(sasbttttuii)", [("/usr/bin/keepassxc",)]),),
        }[prop]

    def protected_provider(self):
        with patch("jeepney.io.blocking.Proxy", side_effect=[self.bus, self.systemd]), \
                patch("os.getuid", return_value=1000), \
                patch("shutil.which", return_value="/usr/bin/keepassxc"), \
                patch("os.path.samefile", side_effect=[PermissionError(), True]):
            return self.store._verified_connection()

    def test_startup_retries_after_operator_exposes_the_group(self):
        with patch.object(KeePassXCSecretStore, "__init__", side_effect=[RuntimeError("No group"), None]) as init, \
                patch("builtins.input", return_value=""), patch("builtins.print"):
            store = KeePassXCSecretStore.open_at_startup("/example.kdbx")
        self.assertIsInstance(store, KeePassXCSecretStore)
        self.assertEqual(init.call_count, 2)

    def test_startup_can_quit_with_the_database_locked(self):
        with patch.object(KeePassXCSecretStore, "__init__", side_effect=RuntimeError("Locked")), \
                patch("builtins.input", return_value="q"), patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                KeePassXCSecretStore.open_at_startup("/example.kdbx")

    def test_protected_process_uses_systemd_pid_and_pins_secret_requests(self):
        pinned = self.protected_provider()
        message = SimpleNamespace(header=SimpleNamespace(fields={HeaderFields.destination: SECRET_SERVICE}))
        reply = SimpleNamespace(header=SimpleNamespace(fields={HeaderFields.sender: ":1.42"}))
        self.store._connection.send_and_get_reply.return_value = reply
        self.assertIs(pinned.send_and_get_reply(message), reply)
        self.assertEqual(message.header.fields[HeaderFields.destination], ":1.42")
        reply.header.fields[HeaderFields.sender] = ":1.99"
        message.header.fields[HeaderFields.destination] = SECRET_SERVICE
        with self.assertRaises(RuntimeError):
            pinned.send_and_get_reply(message)

    def test_wrong_systemd_pid_is_rejected_even_when_proc_is_protected(self):
        self.bus.GetConnectionUnixProcessID.return_value = (999,)
        with self.assertRaises(RuntimeError):
            self.protected_provider()

    def test_stem_matches_an_untitled_database_and_rejects_ambiguous_or_locked_databases(self):
        self.store._verified_connection = Mock()
        path = "/org/freedesktop/secrets/collection/JARVIS_2Dv1_2E2"
        target = Mock(collection_path=path)
        target.get_label.return_value = ""
        target.is_locked.return_value = False
        collections = self.store._secretstorage.get_all_collections
        collections.return_value = [Mock(collection_path=path+"other"), target]
        self.assertIs(self.store._get_collection(), target)
        target.is_locked.return_value = True
        with self.assertRaisesRegex(RuntimeError, "Unlock"):
            self.store._get_collection()
        collections.return_value = [target, Mock(collection_path=path+"_1234")]
        with self.assertRaisesRegex(RuntimeError, "same filename"):
            self.store._get_collection()

    def test_public_status_and_invalid_setup_never_open_a_desktop_secret_prompt(self):
        vault = Mock()
        vault.get_secret.return_value = None
        manager = AuthenticationManager(vault)
        vault.get_secret.reset_mock()
        self.assertTrue(manager.public_status()["setup_required"])
        with self.assertRaisesRegex(AuthenticationError, "authorization"):
            manager.begin_setup("incorrect", "operator", "example password")
        vault.get_secret.assert_not_called()
