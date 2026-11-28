import json
from types import SimpleNamespace
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from jeepney import HeaderFields
from JARVIS_CLI_AUTHENTICATION.jarvis_auth import AuthenticationError, AuthenticationManager
from JARVIS_CLI_AUTHENTICATION.jarvis_keepass import KeePassXCSecretStore, SECRET_SERVICE, load_enrollment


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

    def test_persistent_enrollment_requires_private_file_and_absolute_paths(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "enrollment.json"
            self.assertEqual(load_enrollment(path), {})
            data = {"database": "/example.kdbx", "entry_uuid": "a" * 32, "archive": "/archive"}
            path.write_text(json.dumps(data))
            path.chmod(0o600)
            self.assertEqual(load_enrollment(path), data)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_enrollment(path)
            path.chmod(0o600)
            path.write_text(json.dumps(dict(data, archive="relative")))
            with self.assertRaises(ValueError):
                load_enrollment(path)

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

    def test_missing_or_invalid_entry_pin_stops_before_connecting(self):
        with patch.object(KeePassXCSecretStore, "_validate_database_path"), \
                patch.object(KeePassXCSecretStore, "_load_secretstorage") as load:
            for pin in (None, "", "wrong"):
                with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, "ENTRY_UUID"):
                    KeePassXCSecretStore("/example.kdbx", entry_uuid=pin)
            load.assert_not_called()

    def test_only_the_enrolled_item_in_the_configured_directory_can_be_used(self):
        self.store._lock = threading.RLock()
        self.store.entry_uuid = "a" * 32
        coll = Mock()
        self.store._get_collection = Mock(return_value=coll)
        record = Mock(item_path="/collection/vault/" + self.store.entry_uuid)
        record.get_label.return_value = "JARVIS Dashboard Authentication"
        marker = Mock()
        marker.get_label.return_value = "JARVIS Database Directory"
        marker.get_secret.return_value = b"/home/example"
        matches = [record]

        def search(attrs):
            if attrs == {"Uuid": self.store.entry_uuid}:
                return matches
            if attrs == {"Title": "JARVIS Database Directory"}:
                return [marker]
            return []

        coll.search_items.side_effect = search
        record.is_locked.return_value = marker.is_locked.return_value = True
        marker.item_path = "/collection/vault/marker"
        with patch("secretstorage.util.unlock_objects", return_value=True) as unlock:
            with self.assertRaisesRegex(RuntimeError, "declined"):
                self.store._auth_item(request_access=True)
            unlock.assert_called_once_with(coll.connection, [marker.item_path, record.item_path])
            marker.get_secret.assert_not_called()
        with patch("secretstorage.util.unlock_objects", return_value=False) as unlock:
            self.assertIs(self.store._auth_item(request_access=True), record)
            self.assertIs(self.store._auth_item(), record)
            unlock.assert_called_once()
        record.get_attributes.return_value = {"UserName": "Owner"}
        record.get_secret.return_value = b"first example password"
        self.assertEqual(self.store.read_credentials(), ("Owner", b"first example password"))
        record.get_secret.return_value = b"changed example password"
        self.assertEqual(self.store.read_credentials()[1], b"changed example password")
        self.store.import_legacy_account(Mock())
        record.set_secret.assert_not_called()

        for directory, items in [(b"/other", [record]), (b"/home/example", [])]:
            marker.get_secret.return_value = directory
            matches[:] = items
            record.reset_mock()
            with self.assertRaises(RuntimeError):
                self.store.read_credentials()
            with self.assertRaises(RuntimeError):
                self.store.import_legacy_account(Mock())
            record.get_secret.assert_not_called()
            record.set_secret.assert_not_called()
            coll.create_item.assert_not_called()

    def test_legacy_mfa_record_is_imported_once_and_never_replaces_a_conflict(self):
        from JARVIS_CLI_AUTHENTICATION.jarvis_auth import _hash_password, _new_totp_secret
        from jarvis_vault import ConversationVault
        from tempfile import TemporaryDirectory

        data = {"version": 1, "username": "owner", "password_hash": _hash_password("example old password"),
                "phone_number": "+15551234567", "totp_secret": _new_totp_secret(),
                "totp_last_counter": -1, "recovery_code_hashes": []}
        item = Mock()
        item.get_secret.return_value = json.dumps(data).encode()
        self.store._lock = threading.RLock()
        self.store._auth_item = Mock(return_value=item)
        with TemporaryDirectory() as directory:
            vault = ConversationVault(directory)
            vault.initialize("example archive passphrase")
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "Verified the legacy MFA record"):
                    self.store.import_legacy_account(vault)
            key = "dashboard.auth.account.v1"
            self.assertEqual(json.loads(vault.get_secret(key)), data)
            modified = dict(data, totp_last_counter=42)
            vault.put_secret(key, json.dumps(modified))
            with self.assertRaisesRegex(RuntimeError, "differ"):
                self.store.import_legacy_account(vault)
            self.assertEqual(json.loads(vault.get_secret(key)), modified)
        item.set_secret.assert_not_called()

    def test_public_status_and_invalid_setup_never_open_a_desktop_secret_prompt(self):
        vault = Mock()
        vault.get_secret.return_value = None
        manager = AuthenticationManager(vault)
        vault.get_secret.reset_mock()
        self.assertTrue(manager.public_status()["setup_required"])
        with self.assertRaisesRegex(AuthenticationError, "authorization"):
            manager.begin_setup("incorrect", "operator", "example password")
        vault.get_secret.assert_not_called()
