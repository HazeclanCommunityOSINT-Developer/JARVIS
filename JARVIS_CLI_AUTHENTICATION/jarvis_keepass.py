"""KeePassXC-backed auth records through its Secret Service D-Bus provider."""
import hmac
import os
import re
import shutil
import stat
import threading


AUTH_RECORD_ATTRIBUTES = {
    "application": "JARVIS",
    "record": "dashboard-auth-account-v1",
}
AUTH_RECORD_LABEL = "JARVIS Dashboard Authentication"
MAX_AUTH_RECORD_CHARS = 16_384
KDBX_SIGNATURES = {
    b"\x03\xd9\xa2\x9a\x67\xfb\x4b\xb5",  # KDBX 3.x and 4.x
}
SECRET_SERVICE = "org.freedesktop.secrets"


class _ProviderConnection:
    """Keep SecretStorage requests and consent prompts on one verified D-Bus owner."""

    def __init__(self, connection, owner):
        self.connection = connection
        self.owner = owner

    def send_and_get_reply(self, message):
        from jeepney import HeaderFields

        if message.header.fields.get(HeaderFields.destination) != SECRET_SERVICE:
            raise RuntimeError("Unexpected KeePassXC D-Bus destination.")
        message.header.fields[HeaderFields.destination] = self.owner
        reply = self.connection.send_and_get_reply(message, timeout=120)
        if reply.header.fields.get(HeaderFields.sender) != self.owner:
            raise RuntimeError("The KeePassXC provider changed during this request.")
        return reply

    def filter(self, rule):
        rule.header_fields["sender"] = self.owner
        return self.connection.filter(rule)

    def recv_until_filtered(self, signals, *, timeout=None):
        return self.connection.recv_until_filtered(signals, timeout=120 if timeout is None else timeout)


class KeePassXCSecretStore:
    """Implement the vault secret-store interface using an exposed KDBX collection.

    KeePassXC owns the database key and file updates. JARVIS only receives the
    single auth record through the Secret Service API while KeePassXC is running,
    the selected database is unlocked, and its configured group is exposed.
    """

    @classmethod
    def open_at_startup(cls, database_path, collection_label=None):
        """Let the operator unlock or expose the KDBX while startup waits."""
        while True:
            try:
                return cls(database_path, collection_label)
            except RuntimeError as exc:
                print(f"[auth] {exc}")
                choice = input("[auth] Press Enter to check KeePassXC again, or Q to quit: ")
                if choice.strip().casefold() in {"q", "quit"}:
                    raise RuntimeError("KeePassXC startup cancelled.") from None

    def __init__(self, database_path, collection_label=None):
        self.database_path = self._validate_database_path(database_path)
        self.collection_label = collection_label
        if collection_label is not None and (
                not isinstance(collection_label, str) or not collection_label
                or len(collection_label) > 128 or any(ord(char) < 32 for char in collection_label)):
            raise ValueError("The KeePassXC database collection label is invalid.")
        self._lock = threading.RLock()
        self._secretstorage = self._load_secretstorage()
        self._connection = None
        try:
            self._connection = self._secretstorage.dbus_init()
            if not self._secretstorage.check_service_availability(self._connection):
                raise RuntimeError("KeePassXC Secret Service is not available.")
            self._get_collection()
        except Exception as exc:
            if self._connection is not None:
                self._connection.close()
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(
                "Could not connect to KeePassXC Secret Service. Open and unlock the configured database, enable Secret Service integration, and expose its auth group.") from exc

    @staticmethod
    def _load_secretstorage():
        try:
            import secretstorage
        except ImportError as exc:
            raise RuntimeError(
                "KeePassXC auth storage requires the secretstorage package; install requirements-vault.txt.") from exc
        return secretstorage

    @staticmethod
    def _validate_database_path(database_path):
        if not isinstance(database_path, str) or not database_path.strip():
            raise ValueError("Set the path to the KeePassXC KDBX database.")
        path = os.path.abspath(os.path.expanduser(database_path))
        if not path.casefold().endswith(".kdbx"):
            raise ValueError("The KeePassXC auth database must use the .kdbx format.")

        directory = os.path.dirname(path)
        current = directory
        while True:
            try:
                directory_stat = os.stat(current, follow_symlinks=False)
            except OSError as exc:
                raise RuntimeError(
                    "The KeePassXC database directory is unavailable or unsafe.") from exc
            if (not stat.S_ISDIR(directory_stat.st_mode)
                    or directory_stat.st_mode & 0o022):
                raise RuntimeError(
                    "KeePassXC database directories must be real and not group/world writable.")
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent

        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags)
        except PermissionError as exc:
            raise RuntimeError(
                "The JARVIS user cannot read the configured KDBX. Check its ownership, mode 0600, and directory access.") from exc
        except OSError as exc:
            raise RuntimeError(
                "The KeePassXC database file is missing or cannot be opened safely.") from exc
        try:
            metadata = os.fstat(descriptor)
            if (not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600
                    or os.read(descriptor, 8) not in KDBX_SIGNATURES):
                raise RuntimeError(
                    "The KeePassXC database must be a KDBX regular file owned by the JARVIS user with mode 0600.")
        finally:
            os.close(descriptor)
        return path

    def _verified_connection(self):
        from jeepney import DBusAddress, Properties, message_bus
        from jeepney.io.blocking import Proxy

        bus = Proxy(message_bus, self._connection, timeout=3)
        if not bus.NameHasOwner(SECRET_SERVICE)[0]:
            bus.StartServiceByName(SECRET_SERVICE)
        owner, = bus.GetNameOwner(SECRET_SERVICE)
        uid, = bus.GetConnectionUnixUser(owner)
        pid, = bus.GetConnectionUnixProcessID(owner)
        binary = shutil.which("keepassxc")
        if uid != os.getuid() or not binary:
            raise RuntimeError("KeePassXC must run as the JARVIS user.")
        try:
            matches = os.path.samefile(f"/proc/{pid}/exe", binary)
        except PermissionError:
            # KeePassXC's process protection can hide /proc/PID/exe. systemd
            # can still attest to the exact executable it started and its PID.
            unit = DBusAddress(
                "/org/freedesktop/systemd1/unit/keepassxc_2dsecret_2dservice_2eservice",
                "org.freedesktop.systemd1", "org.freedesktop.systemd1.Service")
            service = Proxy(Properties(unit), self._connection, timeout=3)
            try:
                (_, main_pid), = service.get("MainPID")
                (_, commands), = service.get("ExecStart")
                matches = (main_pid == pid and len(commands) == 1
                           and os.path.samefile(commands[0][0], binary))
            except Exception as exc:
                raise RuntimeError(
                    "Start KeePassXC with the keepassxc-secret-service user unit so JARVIS can verify its protected process.") from exc
        if not matches:
            raise RuntimeError("The active Secret Service provider is not the verified KeePassXC process.")
        return _ProviderConnection(self._connection, owner)

    def _get_collection(self):
        try:
            connection = self._verified_connection()
            # KeePassXC encodes the filename in the object path. The label
            # is the editable database title and can be empty after unlock.
            stem = os.path.splitext(os.path.basename(self.database_path))[0]
            name = "".join(chr(b) if b < 128 and chr(b).isalnum()
                           else f"_{b:02X}" for b in stem.encode("utf-8"))
            pattern = re.compile(rf"{re.escape(name)}(?:_[a-fA-F0-9]{{4}})?")
            matches = [
                collection for collection in self._secretstorage.get_all_collections(connection)
                if pattern.fullmatch(collection.collection_path.rsplit("/", 1)[-1])
            ]
            if not matches:
                raise RuntimeError(
                    "KeePassXC has no exposed collection for this KDBX. Unlock it, create a JARVIS group if needed, then open Database → Database Settings → Secret Service Integration. Enable 'Expose entries under this group', select JARVIS, and save.")
            if len(matches) != 1:
                raise RuntimeError("Close other KeePassXC databases with the same filename.")
            collection = matches[0]
            if collection.is_locked():
                raise RuntimeError(
                    "Unlock the configured KeePassXC database before starting JARVIS.")
            if self.collection_label is not None and collection.get_label() != self.collection_label:
                raise RuntimeError("The KeePassXC database title differs from JARVIS_AUTH_KEEPASSXC_COLLECTION.")
            return collection
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(
                "Could not access the configured KeePassXC database collection.") from exc

    @staticmethod
    def _validate_secret(name, value):
        if (name != "dashboard.auth.account.v1"
                or not isinstance(value, str)
                or len(value) > MAX_AUTH_RECORD_CHARS):
            raise ValueError("KeePassXC accepts only the bounded JARVIS auth record.")

    def _find_item(self, collection):
        items = list(collection.search_items(AUTH_RECORD_ATTRIBUTES))
        if len(items) > 1:
            raise RuntimeError(
                "The KeePassXC auth group contains duplicate JARVIS auth records.")
        return items[0] if items else None

    def get_secret(self, name):
        if name != "dashboard.auth.account.v1":
            return None
        with self._lock:
            collection = self._get_collection()
            try:
                item = self._find_item(collection)
                if item is None:
                    return None
                value = item.get_secret().decode("utf-8")
            except RuntimeError:
                raise
            except Exception as exc:
                raise RuntimeError("Could not read the JARVIS auth record from KeePassXC.") from exc
        if len(value) > MAX_AUTH_RECORD_CHARS:
            raise RuntimeError("The KeePassXC JARVIS auth record exceeds its size limit.")
        return value

    def put_secret(self, name, value):
        self._validate_secret(name, value)
        secret = value.encode("utf-8")
        with self._lock:
            collection = self._get_collection()
            try:
                item = self._find_item(collection)
                if item is None:
                    collection.create_item(
                        AUTH_RECORD_LABEL, AUTH_RECORD_ATTRIBUTES, secret,
                        replace=False, content_type="application/json",
                    )
                else:
                    item.set_secret(secret, content_type="application/json")
                saved = self._find_item(collection)
                if saved is None or not hmac.compare_digest(
                        saved.get_secret(), secret):
                    raise RuntimeError("KeePassXC did not confirm the auth-record update.")
            except RuntimeError:
                raise
            except Exception as exc:
                raise RuntimeError("Could not write the JARVIS auth record to KeePassXC.") from exc

    def delete_secret(self, name):
        if name != "dashboard.auth.account.v1":
            return False
        with self._lock:
            collection = self._get_collection()
            try:
                item = self._find_item(collection)
                if item is None:
                    return False
                item.delete()
                if self._find_item(collection) is not None:
                    raise RuntimeError("KeePassXC did not confirm auth-record removal.")
                return True
            except RuntimeError:
                raise
            except Exception as exc:
                raise RuntimeError("Could not remove the migrated auth record from the JARVIS vault.") from exc

    def migrate_secret_from(self, source, name):
        """Copy, verify, and only then remove an older encrypted-vault record."""
        old_value = source.get_secret(name)
        new_value = self.get_secret(name)
        if old_value is None:
            return False
        if new_value is not None and not hmac.compare_digest(
                old_value.encode("utf-8"), new_value.encode("utf-8")):
            raise RuntimeError(
                "JARVIS auth records differ between KeePassXC and the encrypted vault; refusing automatic migration.")
        if new_value is None:
            self.put_secret(name, old_value)
            new_value = self.get_secret(name)
            if (new_value is None or not hmac.compare_digest(
                    old_value.encode("utf-8"), new_value.encode("utf-8"))):
                raise RuntimeError(
                    "KeePassXC auth-record migration did not verify; the original vault record was preserved.")
        if not source.delete_secret(name) or source.get_secret(name) is not None:
            raise RuntimeError(
                "KeePassXC holds the verified auth record, but the old vault copy could not be removed.")
        return True
