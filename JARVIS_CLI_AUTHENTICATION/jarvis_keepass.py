"""KeePassXC-backed auth records through its Secret Service D-Bus provider."""
import json
import os
import re
import shutil
import stat
import threading
import uuid


AUTH_RECORD_ATTRIBUTES = {
    "application": "JARVIS",
    "record": "dashboard-auth-account-v1",
}
AUTH_RECORD_LABEL = "JARVIS Dashboard Authentication"
DIRECTORY_ENTRY_LABEL = "JARVIS Database Directory"
MAX_AUTH_RECORD_CHARS = 16_384
KDBX_SIGNATURES = {
    b"\x03\xd9\xa2\x9a\x67\xfb\x4b\xb5",  # KDBX 3.x and 4.x
}
SECRET_SERVICE = "org.freedesktop.secrets"


def load_enrollment(path=None):
    """Load the owner's database pin and archive selection for all launch methods."""
    if path is None:
        path = os.path.expanduser("~/.config/jarvis/enrollment.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096):
            raise ValueError("Use an owner-only enrollment.json of at most 4096 bytes.")
        data = json.loads(file.read(4097))
    if not isinstance(data, dict) or set(data) != {"database", "entry_uuid", "archive"}:
        raise ValueError("enrollment.json needs database, entry_uuid and archive.")
    for name in ("database", "archive"):
        if not isinstance(data[name], str) or not os.path.isabs(data[name]) or "\0" in data[name]:
            raise ValueError(f"The enrollment {name} must be an absolute path.")
    if not isinstance(data["entry_uuid"], str):
        raise ValueError("The enrollment entry_uuid must be a UUID.")
    data["entry_uuid"] = uuid.UUID(data["entry_uuid"]).hex
    return data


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
    """Read dashboard credentials from the enrolled KeePassXC entry.

    KeePassXC owns the database key and file updates. JARVIS only receives the
    single auth record through the Secret Service API while KeePassXC is running,
    the selected database is unlocked, and its configured group is exposed.
    """

    @classmethod
    def open_at_startup(cls, database_path, collection_label=None, *, entry_uuid=None):
        """Let the operator unlock or expose the KDBX while startup waits."""
        while True:
            try:
                return cls(database_path, collection_label, entry_uuid=entry_uuid)
            except RuntimeError as exc:
                print(f"[auth] {exc}")
                choice = input("[auth] Press Enter to check KeePassXC again, or Q to quit: ")
                if choice.strip().casefold() in {"q", "quit"}:
                    raise RuntimeError("KeePassXC startup cancelled.") from None

    def __init__(self, database_path, collection_label=None, *, entry_uuid=None):
        self.database_path = self._validate_database_path(database_path)
        try:
            self.entry_uuid = uuid.UUID(entry_uuid or "").hex
        except ValueError:
            raise ValueError(
                "Set JARVIS_AUTH_KEEPASSXC_ENTRY_UUID to the UUID of the dashboard "
                "authentication entry in the intended KDBX (see README.md).") from None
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
            self._auth_item(request_access=True)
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

    def _auth_item(self, *, request_access=False):
        collection = self._get_collection()
        try:
            items = list(collection.search_items({"Uuid": self.entry_uuid}))
            if (len(items) != 1 or items[0].item_path.rsplit("/", 1)[-1] != self.entry_uuid
                    or items[0].get_label() != AUTH_RECORD_LABEL):
                raise RuntimeError("The configured KeePassXC authentication entry is unavailable.")
            # A database backup preserves entry UUIDs. KeePassXC expands the
            # directory marker in the currently open file, including in copies.
            markers = list(collection.search_items({"Title": DIRECTORY_ENTRY_LABEL}))
            if len(markers) != 1 or markers[0].get_label() != DIRECTORY_ENTRY_LABEL:
                raise RuntimeError("The KeePassXC directory marker is missing or ambiguous.")
            if request_access:
                # Only interactive startup may trigger a desktop consent prompt.
                from secretstorage.util import unlock_objects
                locked = [item.item_path for item in (markers[0], items[0]) if item.is_locked()]
                if locked and unlock_objects(collection.connection, locked):
                    raise RuntimeError("KeePassXC access was declined.")
            if markers[0].get_secret() != os.fsencode(os.path.dirname(self.database_path)):
                raise RuntimeError(
                    "The KeePassXC directory marker does not identify the configured database.")
            for existing in collection.search_items(AUTH_RECORD_ATTRIBUTES):
                if existing.item_path != items[0].item_path:
                    raise RuntimeError("A different JARVIS auth record exists in the KeePassXC group.")
            return items[0]
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError("Could not verify the KeePassXC authentication entry.") from exc

    @staticmethod
    def _username(item):
        from .jarvis_auth import USERNAME_RE
        name = item.get_attributes().get("UserName", "")
        if not USERNAME_RE.fullmatch(name):
            raise RuntimeError("Set the dashboard entry Username to 3–32 letters, numbers, dots, underscores or hyphens.")
        return name

    def read_username(self):
        with self._lock:
            return self._username(self._auth_item())

    @staticmethod
    def _legacy_record(secret):
        if not secret.lstrip().startswith(b"{"):
            return False
        try:
            parsed = json.loads(secret)
        except (ValueError, UnicodeError, RecursionError):
            return False
        return isinstance(parsed, dict) and "password_hash" in parsed and "totp_secret" in parsed

    def read_credentials(self):
        from .jarvis_auth import PASSWORD_MIN_CHARS, PASSWORD_MAX_CHARS
        with self._lock:
            item = self._auth_item()
            username = self._username(item)
            password = item.get_secret()
            if self._legacy_record(password):
                raise RuntimeError("The enrolled entry still contains the legacy dashboard account record.")
            try:
                length = len(password.decode("utf-8"))
            except UnicodeError:
                raise RuntimeError("The enrolled KeePassXC Password must be text.") from None
            if not PASSWORD_MIN_CHARS <= length <= PASSWORD_MAX_CHARS:
                raise RuntimeError("Set the enrolled KeePassXC Password to 12–1024 characters.")
            return username, password

    def import_legacy_account(self, vault):
        """Preserve MFA state before the operator replaces an old JSON secret."""
        from .jarvis_auth import ACCOUNT_SECRET_NAME, AuthenticationManager
        with self._lock:
            secret = self._auth_item().get_secret()
            if not self._legacy_record(secret):
                return
            if len(secret) > MAX_AUTH_RECORD_CHARS:
                raise RuntimeError("Legacy dashboard account record is too large.")
            raw = secret.decode("utf-8")
            account = AuthenticationManager.decode_account(raw)
            vault.put_secret_if_absent(ACCOUNT_SECRET_NAME, raw)
            if AuthenticationManager.decode_account(vault.get_secret(ACCOUNT_SECRET_NAME)) != account:
                raise RuntimeError("The archive and legacy KeePassXC account records differ. Resolve the conflict before starting.")
            raise RuntimeError(
                "Verified the legacy MFA record in the encrypted archive. In the enrolled entry, "
                "remove the old FDO_SECRETS_DATA attachment if present, set the Username and "
                "Password for dashboard login, save, and restart JARVIS.")
