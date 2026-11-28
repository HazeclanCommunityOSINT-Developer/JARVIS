"""Encrypted local storage for private JARVIS records and secrets."""
from contextlib import contextmanager
from datetime import datetime
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import wave
from io import BytesIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


DEFAULT_VAULT_DIR = os.path.expanduser("~/.local/share/jarvis/vault")
MAX_AUDIO_SECONDS = 120
MAX_VAULT_BYTES = 1024 * 1024 * 1024
MAX_TRANSCRIPT_CHARS = 4000
KEY_FILE = ".vault-key"
LOCK_FILE = ".vault.lock"
KEY_FILE_VERSION = 1
ENVELOPE_VERSION = 1
KEY_AAD = b"jarvis-vault-wrapping-key-v1"
AUDIO_MAGIC = b"JARVIS-AESGCM-AUDIO\x01"
SCRYPT_N = 2 ** 17
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 256 * 1024 * 1024
MIN_PASSPHRASE_CHARS = 12
MAX_PASSPHRASE_CHARS = 1024


class VaultUnlockError(RuntimeError):
    """The operator can try another archive passphrase."""


def _b64encode(value):
    return base64.b64encode(value).decode("ascii")


def _b64decode(value):
    if not isinstance(value, str):
        raise ValueError("Invalid encrypted vault metadata.")
    return base64.b64decode(value.encode("ascii"), validate=True)


class ConversationVault:
    """Encrypted local archive. Records are private data, not identity assertions."""

    def __init__(self, path=DEFAULT_VAULT_DIR):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.RLock()
        self._key = None

    @property
    def index_path(self):
        return os.path.join(self.path, "transcripts.jsonl")

    @property
    def key_path(self):
        return os.path.join(self.path, KEY_FILE)

    @property
    def secrets_path(self):
        return os.path.join(self.path, "secrets.enc")

    def _ensure_directory(self):
        os.makedirs(self.path, mode=0o700, exist_ok=True)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            directory_fd = os.open(self.path, flags)
        except OSError as exc:
            raise RuntimeError(
                "The vault path must be a real directory, not a symlink.") from exc
        try:
            info = os.fstat(directory_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise RuntimeError("The vault directory must be owned by this user.")
            os.fchmod(directory_fd, 0o700)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _open_owned_regular_file(path, flags, purpose):
        flags |= getattr(os, "O_NONBLOCK", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise RuntimeError(f"The {purpose} must be a regular file owned by this user.")
            if info.st_nlink != 1:
                raise RuntimeError(f"The {purpose} must not have hard links.")
            os.fchmod(fd, 0o600)
            return fd
        except Exception:
            os.close(fd)
            raise

    @contextmanager
    def _exclusive_lock(self):
        """Serialize vault operations between threads and separate JARVIS processes."""
        with self._lock:
            self._ensure_directory()
            lock_path = os.path.join(self.path, LOCK_FILE)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NONBLOCK", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(lock_path, flags, 0o600)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_nlink != 1):
                    raise RuntimeError("The vault lock must be a regular file owned by this user.")
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def is_initialized(self):
        with self._exclusive_lock():
            return os.path.lexists(self.key_path)

    @staticmethod
    def _derive_wrapping_key(passphrase, salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P):
        if (not isinstance(passphrase, str)
                or len(passphrase) < MIN_PASSPHRASE_CHARS
                or len(passphrase) > MAX_PASSPHRASE_CHARS):
            raise ValueError(
                f"Vault passphrases must be {MIN_PASSPHRASE_CHARS} to "
                f"{MAX_PASSPHRASE_CHARS} characters.")
        return hashlib.scrypt(
            passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p,
            maxmem=SCRYPT_MAXMEM, dklen=32,
        )

    def _atomic_write(self, path, data, mode=0o600):
        fd, temporary = tempfile.mkstemp(prefix=".vault-write-", dir=self.path)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "wb") as output:
                fd = -1
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            temporary = None
            directory_fd = os.open(
                self.path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def initialize(self, passphrase):
        """Create the vault key and encrypt any existing plaintext archive."""
        if (not isinstance(passphrase, str)
                or len(passphrase) < MIN_PASSPHRASE_CHARS
                or len(passphrase) > MAX_PASSPHRASE_CHARS):
            raise ValueError(
                f"Vault passphrases must be {MIN_PASSPHRASE_CHARS} to "
                f"{MAX_PASSPHRASE_CHARS} characters.")
        with self._exclusive_lock():
            if os.path.lexists(self.key_path):
                raise RuntimeError("The vault is already initialized.")
            self._validate_archive_entries()
            if self._has_encrypted_data_without_key():
                raise RuntimeError(
                    "Encrypted vault data exists but its key file is missing; refusing to replace it.")
            vault_key = secrets.token_bytes(32)
            salt = secrets.token_bytes(16)
            nonce = secrets.token_bytes(12)
            wrapping_key = self._derive_wrapping_key(passphrase, salt)
            wrapped_key = AESGCM(wrapping_key).encrypt(nonce, vault_key, KEY_AAD)
            metadata = {
                "version": KEY_FILE_VERSION,
                "kdf": "scrypt",
                "salt": _b64encode(salt),
                "n": SCRYPT_N,
                "r": SCRYPT_R,
                "p": SCRYPT_P,
                "nonce": _b64encode(nonce),
                "wrapped_key": _b64encode(wrapped_key),
            }
            self._atomic_write(
                self.key_path,
                (json.dumps(metadata, separators=(",", ":")) + "\n").encode("ascii"),
            )
            self._key = bytearray(vault_key)
            try:
                self._migrate_plaintext_archive()
            except Exception:
                self.lock()
                raise

    def unlock(self, passphrase):
        """Unlock an initialized vault. Wrong passphrases never change vault data."""
        with self._exclusive_lock():
            self.lock()
            if not isinstance(passphrase, str) or not MIN_PASSPHRASE_CHARS <= len(passphrase) <= MAX_PASSPHRASE_CHARS:
                raise VaultUnlockError(
                    f"Enter the archive passphrase ({MIN_PASSPHRASE_CHARS} to {MAX_PASSPHRASE_CHARS} characters).")
            metadata = self._read_key_metadata()
            kdf_parameters = (metadata.get("n"), metadata.get("r"), metadata.get("p"))
            if any(type(value) is not int for value in kdf_parameters):
                raise RuntimeError("Unsupported or invalid vault key metadata.")
            supported_parameters = {(2 ** 15, 8, 1), (SCRYPT_N, SCRYPT_R, SCRYPT_P)}
            if (type(metadata.get("version")) is not int
                    or metadata.get("version") != KEY_FILE_VERSION
                    or metadata.get("kdf") != "scrypt"
                    or kdf_parameters not in supported_parameters):
                raise RuntimeError("Unsupported or invalid vault key metadata.")
            try:
                salt = _b64decode(metadata["salt"])
                nonce = _b64decode(metadata["nonce"])
                wrapped_key = _b64decode(metadata["wrapped_key"])
                if len(salt) != 16 or len(nonce) != 12 or len(wrapped_key) != 48:
                    raise ValueError("Invalid vault key metadata.")
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("Damaged vault key metadata.") from exc
            wrapping_key = self._derive_wrapping_key(passphrase, salt, *kdf_parameters)
            try:
                vault_key = AESGCM(wrapping_key).decrypt(nonce, wrapped_key, KEY_AAD)
            except InvalidTag as exc:
                raise VaultUnlockError("Incorrect archive passphrase or damaged vault key.") from exc
            self._key = bytearray(vault_key)
            try:
                if kdf_parameters != (SCRYPT_N, SCRYPT_R, SCRYPT_P):
                    self._rewrap_key_with_current_parameters(vault_key, passphrase)
                self._migrate_plaintext_archive()
            except Exception:
                self.lock()
                raise

    def _rewrap_key_with_current_parameters(self, vault_key, passphrase):
        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(12)
        wrapping_key = self._derive_wrapping_key(passphrase, salt)
        wrapped_key = AESGCM(wrapping_key).encrypt(nonce, vault_key, KEY_AAD)
        metadata = {
            "version": KEY_FILE_VERSION,
            "kdf": "scrypt",
            "salt": _b64encode(salt),
            "n": SCRYPT_N,
            "r": SCRYPT_R,
            "p": SCRYPT_P,
            "nonce": _b64encode(nonce),
            "wrapped_key": _b64encode(wrapped_key),
        }
        self._atomic_write(
            self.key_path,
            (json.dumps(metadata, separators=(",", ":")) + "\n").encode("ascii"),
        )

    def _read_key_metadata(self):
        try:
            fd = self._open_owned_regular_file(
                self.key_path, os.O_RDONLY, "vault key file")
        except FileNotFoundError as exc:
            raise RuntimeError("The vault has not been initialized.") from exc
        with os.fdopen(fd, "rb") as key_file:
            info = os.fstat(key_file.fileno())
            if info.st_size > 16_384:
                raise RuntimeError("The vault key file is too large.")
            try:
                metadata = json.loads(key_file.read(16_385).decode("ascii"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("The vault key file is damaged.") from exc
        if not isinstance(metadata, dict):
            raise RuntimeError("The vault key file is damaged.")
        return metadata

    def _has_encrypted_data_without_key(self):
        if os.path.lexists(self.secrets_path):
            return True
        try:
            fd = self._open_owned_regular_file(
                self.index_path, os.O_RDONLY, "transcript index")
        except FileNotFoundError:
            fd = None
        if fd is not None:
            with os.fdopen(fd, "rb") as index_file:
                first_line = index_file.readline(32_768)
            if first_line:
                try:
                    envelope = json.loads(first_line.decode("ascii"))
                except (UnicodeError, json.JSONDecodeError):
                    return True
                if (isinstance(envelope, dict)
                        and ("v" in envelope or "data" in envelope)):
                    return True
        with os.scandir(self.path) as entries:
            for entry in entries:
                if not entry.name.endswith(".wav") or not entry.is_file(follow_symlinks=False):
                    continue
                fd = self._open_owned_regular_file(
                    entry.path, os.O_RDONLY, "audio file")
                with os.fdopen(fd, "rb") as audio_file:
                    if audio_file.read(len(AUDIO_MAGIC)) == AUDIO_MAGIC:
                        return True
        return False

    def _validate_archive_entries(self):
        """Reject paths that would make first-run encryption ambiguous or unsafe."""
        known_files = {KEY_FILE, LOCK_FILE, "transcripts.jsonl", "secrets.enc"}
        stale_temporary_files = []
        with os.scandir(self.path) as entries:
            for entry in entries:
                if (entry.name.startswith(".vault-write-")
                        or (entry.name.startswith(".transcripts.")
                            and entry.name.endswith(".tmp"))):
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        raise RuntimeError(
                            f"Could not inspect stale vault temporary file {entry.name!r}.") from exc
                    if (not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.geteuid()
                            or info.st_nlink != 1):
                        raise RuntimeError(
                            f"Stale vault temporary file {entry.name!r} is unsafe to remove.")
                    stale_temporary_files.append(entry.path)
                    continue
                if entry.name in known_files or entry.name.endswith(".wav"):
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        raise RuntimeError(
                            f"Could not inspect vault entry {entry.name!r}.") from exc
                    if (not stat.S_ISREG(info.st_mode)
                            or info.st_uid != os.geteuid()
                            or info.st_nlink != 1):
                        raise RuntimeError(
                            f"Vault entry {entry.name!r} must be a regular, single-link file owned by this user.")
                    if (entry.name.endswith(".wav")
                            and info.st_size > 48_000 * 2 * MAX_AUDIO_SECONDS + 65_536):
                        raise RuntimeError(
                            f"Audio file {entry.name!r} exceeds the vault's audio limit.")
                    continue
                raise RuntimeError(
                    f"Unrecognized vault entry {entry.name!r}; move it out of the vault before startup.")
        for path in stale_temporary_files:
            os.unlink(path)

    def _require_key(self):
        if self._key is None:
            raise RuntimeError("The vault is locked; unlock it at JARVIS startup first.")
        return bytes(self._key)

    def lock(self):
        """Best-effort clearing of the in-memory vault key."""
        with self._lock:
            if self._key is not None:
                for index in range(len(self._key)):
                    self._key[index] = 0
                self._key = None

    def _encrypt_payload(self, plaintext, purpose):
        key = self._require_key()
        nonce = secrets.token_bytes(12)
        aad = f"jarvis-vault:{purpose}:v1".encode("ascii")
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
        return nonce + ciphertext

    def _decrypt_payload(self, encrypted, purpose):
        key = self._require_key()
        if len(encrypted) < 12 + 16:
            raise ValueError("Encrypted vault record is truncated.")
        aad = f"jarvis-vault:{purpose}:v1".encode("ascii")
        return AESGCM(key).decrypt(encrypted[:12], encrypted[12:], aad)

    def _encrypt_audio(self, wav_data):
        return AUDIO_MAGIC + self._encrypt_payload(wav_data, "audio")

    def _decrypt_audio(self, encrypted):
        if not encrypted.startswith(AUDIO_MAGIC):
            raise ValueError("Audio file is not encrypted with this vault format.")
        return self._decrypt_payload(encrypted[len(AUDIO_MAGIC):], "audio")

    def _encode_transcript(self, record):
        plaintext = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = self._encrypt_payload(plaintext, "transcript")
        envelope = {"v": ENVELOPE_VERSION, "data": _b64encode(encrypted)}
        return (json.dumps(envelope, separators=(",", ":")) + "\n").encode("ascii")

    def _decode_transcript(self, line):
        envelope = json.loads(line.decode("ascii"))
        if not isinstance(envelope, dict) or envelope.get("v") != ENVELOPE_VERSION:
            raise ValueError("Unsupported encrypted transcript record.")
        plaintext = self._decrypt_payload(_b64decode(envelope.get("data")), "transcript")
        record = json.loads(plaintext.decode("utf-8"))
        if not isinstance(record, dict):
            raise ValueError("Malformed encrypted transcript record.")
        return record

    def _migrate_plaintext_archive(self):
        """Encrypt legacy recordings and transcript lines in place, one atomic file at a time."""
        self._require_key()
        self._validate_archive_entries()
        if os.path.exists(self.index_path):
            self._migrate_transcript_index()
        with os.scandir(self.path) as entries:
            audio_paths = []
            for entry in entries:
                if entry.name in {KEY_FILE, LOCK_FILE, "transcripts.jsonl", "secrets.enc"}:
                    continue
                if entry.is_file(follow_symlinks=False) and entry.name.endswith(".wav"):
                    if entry.stat(follow_symlinks=False).st_size > 48_000 * 2 * MAX_AUDIO_SECONDS + 65_536:
                        raise RuntimeError(
                            f"Legacy audio file {entry.name!r} exceeds the vault's audio limit.")
                    audio_paths.append(entry.path)
        for path in audio_paths:
            fd = self._open_owned_regular_file(path, os.O_RDONLY, "audio file")
            with os.fdopen(fd, "rb") as audio_file:
                original = audio_file.read()
            if not original.startswith(AUDIO_MAGIC):
                encrypted = self._encrypt_audio(original)
                self._atomic_write(path, encrypted)
            filename = os.path.basename(path)
            if not re.fullmatch(r"audio-[0-9a-f]{32}\.wav", filename):
                randomized_path = os.path.join(
                    self.path, f"audio-{secrets.token_hex(16)}.wav")
                os.replace(path, randomized_path)
        if os.path.lexists(self.secrets_path):
            self._read_secrets()

    def _migrate_transcript_index(self):
        try:
            fd = self._open_owned_regular_file(
                self.index_path, os.O_RDONLY, "transcript index")
            with os.fdopen(fd, "rb") as source:
                already_encrypted = True
                for line in source:
                    if not line.strip():
                        continue
                    try:
                        envelope = json.loads(line.decode("ascii"))
                    except (UnicodeError, json.JSONDecodeError):
                        already_encrypted = False
                        break
                    if (not isinstance(envelope, dict)
                            or envelope.get("v") != ENVELOPE_VERSION
                            or not isinstance(envelope.get("data"), str)):
                        already_encrypted = False
                        break
                if already_encrypted:
                    return
                source.seek(0)
                fd, temporary = tempfile.mkstemp(prefix=".transcripts.", suffix=".tmp",
                                                   dir=self.path)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "wb") as output:
                        fd = -1
                        for line in source:
                            if not line.strip():
                                continue
                            try:
                                parsed_line = json.loads(line.decode("utf-8"))
                            except (UnicodeError, json.JSONDecodeError):
                                record = {"legacy_raw_b64": _b64encode(line.rstrip(b"\r\n"))}
                            else:
                                if (isinstance(parsed_line, dict)
                                        and "v" in parsed_line and "data" in parsed_line):
                                    if parsed_line.get("v") != ENVELOPE_VERSION:
                                        raise RuntimeError(
                                            "The transcript archive uses an unsupported encrypted format.")
                                    try:
                                        record = self._decode_transcript(line)
                                    except (InvalidTag, UnicodeError, json.JSONDecodeError,
                                            TypeError, ValueError) as exc:
                                        raise RuntimeError(
                                            "An encrypted transcript record is damaged.") from exc
                                elif isinstance(parsed_line, dict):
                                    record = parsed_line
                                else:
                                    record = {
                                        "legacy_raw_b64": _b64encode(line.rstrip(b"\r\n"))
                                    }
                            if "audio_file" in record:
                                record["has_audio"] = bool(
                                    record.get("has_audio") or record.get("audio_file"))
                                record.pop("audio_file", None)
                            output.write(self._encode_transcript(record))
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temporary, self.index_path)
                    temporary = None
                finally:
                    if fd >= 0:
                        os.close(fd)
                    if temporary and os.path.exists(temporary):
                        os.unlink(temporary)
        except OSError as exc:
            raise RuntimeError(f"Could not encrypt the transcript archive: {exc}") from exc

    def _vault_size(self):
        total = 0
        with os.scandir(self.path) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
        return total

    def _write_wav(self, pcm16, sample_rate):
        if (isinstance(sample_rate, bool) or not isinstance(sample_rate, int)
                or not 8000 <= sample_rate <= 48000):
            raise ValueError("WAV sample rate must be between 8000 and 48000 Hz.")
        if not isinstance(pcm16, bytes) or len(pcm16) < 2 or len(pcm16) % 2:
            raise ValueError("WAV data must contain signed 16-bit PCM samples.")
        if len(pcm16) > sample_rate * 2 * MAX_AUDIO_SECONDS:
            raise ValueError("WAV recording exceeds the 2-minute vault limit.")
        filename = f"audio-{secrets.token_hex(16)}.wav"
        path = os.path.join(self.path, filename)
        wav_buffer = BytesIO()
        with wave.open(wav_buffer, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)
            wav_file.writeframes(pcm16)
        encrypted = self._encrypt_audio(wav_buffer.getvalue())
        if self._vault_size() + len(encrypted) > MAX_VAULT_BYTES:
            raise RuntimeError("The vault has reached its 1 GB storage limit.")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as file_obj:
                file_obj.write(encrypted)
                file_obj.flush()
                os.fsync(file_obj.fileno())
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        return filename

    def record(self, speaker, source, text, pcm16=None, sample_rate=16000):
        speaker = str(speaker or "unknown")[:24]
        source = str(source or "unknown")[:40]
        text = str(text or "").strip()[:MAX_TRANSCRIPT_CHARS]
        if not text:
            return None
        with self._exclusive_lock():
            self._require_key()
            audio_file = (self._write_wav(pcm16, sample_rate)
                          if pcm16 is not None else None)
            record = {
                "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                "speaker": speaker,
                "source": source,
                "text": text,
                "has_audio": bool(audio_file),
            }
            line = self._encode_transcript(record)
            if self._vault_size() + len(line) > MAX_VAULT_BYTES:
                if audio_file:
                    os.unlink(os.path.join(self.path, audio_file))
                raise RuntimeError("The vault has reached its 1 GB storage limit.")
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            fd = self._open_owned_regular_file(
                self.index_path, flags, "transcript index")
            try:
                with os.fdopen(fd, "ab") as index_file:
                    fd = -1
                    index_file.write(line)
                    index_file.flush()
                    os.fsync(index_file.fileno())
            finally:
                if fd >= 0:
                    os.close(fd)
            return {
                "time": record["time"],
                "speaker": speaker,
                "source": source,
                "text": text,
                "has_audio": bool(audio_file),
            }

    def recent(self, limit=50):
        limit = max(1, min(int(limit), 100))
        with self._exclusive_lock():
            self._require_key()
            try:
                fd = self._open_owned_regular_file(
                    self.index_path, os.O_RDONLY, "transcript index")
            except FileNotFoundError:
                return []
            with os.fdopen(fd, "rb") as index_file:
                position = index_file.seek(0, os.SEEK_END)
                tail = b""
                while position and tail.count(b"\n") <= limit:
                    size = min(8192, position)
                    position -= size
                    index_file.seek(position)
                    tail = index_file.read(size) + tail
                lines = tail.splitlines()[-limit:]
            records = []
            for line in lines:
                if not line.strip():
                    continue
                try:
                    item = self._decode_transcript(line)
                except (UnicodeError, json.JSONDecodeError, TypeError, ValueError,
                        InvalidTag) as exc:
                    raise RuntimeError(
                        "A transcript record failed vault integrity validation.") from exc
                if "legacy_raw_b64" in item:
                    continue
                records.append({
                    "time": str(item.get("time", ""))[:40],
                    "speaker": str(item.get("speaker", ""))[:24],
                    "source": str(item.get("source", ""))[:40],
                    "text": str(item.get("text", ""))[:MAX_TRANSCRIPT_CHARS],
                    "has_audio": bool(item.get("has_audio") or item.get("audio_file")),
                })
            return records

    def _read_secrets(self):
        try:
            fd = self._open_owned_regular_file(
                self.secrets_path, os.O_RDONLY, "encrypted secret store")
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, "rb") as secret_file:
            encrypted = secret_file.read(MAX_VAULT_BYTES + 1)
        if len(encrypted) > MAX_VAULT_BYTES:
            raise RuntimeError("The encrypted secret store exceeds the vault limit.")
        try:
            value = json.loads(self._decrypt_payload(encrypted, "secrets").decode("utf-8"))
        except (InvalidTag, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            raise RuntimeError("The encrypted secret store is damaged.") from exc
        if not isinstance(value, dict) or any(not isinstance(v, str) for v in value.values()):
            raise RuntimeError("The encrypted secret store has an invalid format.")
        return value

    def _write_secrets(self, secrets_map):
        plaintext = json.dumps(secrets_map, ensure_ascii=False,
                               separators=(",", ":")).encode("utf-8")
        if len(plaintext) > MAX_VAULT_BYTES:
            raise RuntimeError("The encrypted secret store exceeds the vault limit.")
        encrypted = self._encrypt_payload(plaintext, "secrets")
        previous_size = 0
        try:
            previous_size = os.stat(self.secrets_path, follow_symlinks=False).st_size
        except FileNotFoundError:
            pass
        if self._vault_size() - previous_size + len(encrypted) > MAX_VAULT_BYTES:
            raise RuntimeError("The vault has reached its 1 GB storage limit.")
        self._atomic_write(self.secrets_path, encrypted)

    def put_secret(self, name, value):
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", name)
                or not isinstance(value, str) or len(value) > 16_384):
            raise ValueError("Secret names or values are invalid or too long.")
        with self._exclusive_lock():
            self._require_key()
            secrets_map = self._read_secrets()
            secrets_map[name] = value
            self._write_secrets(secrets_map)

    def put_secret_if_absent(self, name, value):
        """Import a legacy account without replacing an existing record."""
        if name != "dashboard.auth.account.v1" or not isinstance(value, str) or len(value) > 16_384:
            raise ValueError("Invalid legacy dashboard account.")
        with self._exclusive_lock():
            self._require_key()
            secrets_map = self._read_secrets()
            if name not in secrets_map:
                secrets_map[name] = value
                self._write_secrets(secrets_map)

    def get_secret(self, name):
        if not isinstance(name, str):
            raise ValueError("Secret name must be text.")
        with self._exclusive_lock():
            self._require_key()
            return self._read_secrets().get(name)

    def delete_secret(self, name):
        if not isinstance(name, str):
            raise ValueError("Secret name must be text.")
        with self._exclusive_lock():
            self._require_key()
            secrets_map = self._read_secrets()
            if name not in secrets_map:
                return False
            del secrets_map[name]
            self._write_secrets(secrets_map)
            return True

    def stats(self):
        with self._exclusive_lock():
            self._require_key()
            wav_count = 0
            with os.scandir(self.path) as entries:
                for entry in entries:
                    if (entry.is_file(follow_symlinks=False)
                            and entry.name.endswith(".wav")):
                        wav_count += 1
            return {
                "wav_count": wav_count,
                "size_bytes": self._vault_size(),
                "max_bytes": MAX_VAULT_BYTES,
                "directory_mode": oct(stat.S_IMODE(os.stat(self.path).st_mode)),
                "encrypted": True,
                "unlocked": self._key is not None,
            }
