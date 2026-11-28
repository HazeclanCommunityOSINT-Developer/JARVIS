"""Local dashboard authentication using the encrypted JARVIS vault."""
from collections import deque
import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import threading
import time
import urllib.parse


ACCOUNT_SECRET_NAME = "dashboard.auth.account.v1"
ACCOUNT_VERSION = 1
OTP_DIGITS = 6
OTP_TTL_SECONDS = 180
CHALLENGE_TTL_SECONDS = 300
MAX_CHALLENGE_ATTEMPTS = 5
MAX_SETUP_CHALLENGES = 5
MAX_LOGIN_CHALLENGES = 10
MAX_ACCOUNT_CHANGE_CHALLENGES = 3
MAX_PHONE_RECOVERY_CHALLENGES = 3
SESSION_TTL_SECONDS = 8 * 60 * 60
MAX_UID_SOURCES = 1024
LOGIN_FAILURE_LIMIT = 5
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
VOICE_CALL_LIMIT = 5
VOICE_CALL_WINDOW_SECONDS = 60 * 60
VOICE_CALL_COOLDOWN_SECONDS = 30
PASSWORD_MIN_CHARS = 12
PASSWORD_MAX_CHARS = 1024
PASSWORD_SCRYPT_N = 2 ** 15
PASSWORD_SCRYPT_R = 8
PASSWORD_SCRYPT_P = 3
PASSWORD_SCRYPT_LEGACY_PARAMS = (2 ** 15, 8, 1)
PASSWORD_SCRYPT_CURRENT_PARAMS = (
    PASSWORD_SCRYPT_N, PASSWORD_SCRYPT_R, PASSWORD_SCRYPT_P)
PASSWORD_SCRYPT_MAXMEM = 64 * 1024 * 1024
TOTP_PERIOD_SECONDS = 30
TOTP_ISSUER = "JARVIS"
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")
PHONE_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
UID_PREFIX = "JV"
UID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
UID_GROUPS = 4
UID_GROUP_CHARS = 4
UID_RE = re.compile(
    rf"^{UID_PREFIX}(?:-[{UID_ALPHABET}]{{{UID_GROUP_CHARS}}}){{{UID_GROUPS}}}$")


class AuthenticationError(Exception):
    """An expected authentication failure with a safe HTTP status."""

    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def _encode64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode64(value):
    if not isinstance(value, str):
        raise ValueError("Invalid authentication metadata.")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _hash_password(password):
    if (not isinstance(password, str)
            or len(password) < PASSWORD_MIN_CHARS
            or len(password) > PASSWORD_MAX_CHARS):
        raise ValueError(
            f"Passwords must be {PASSWORD_MIN_CHARS} to {PASSWORD_MAX_CHARS} characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=PASSWORD_SCRYPT_N, r=PASSWORD_SCRYPT_R, p=PASSWORD_SCRYPT_P,
        maxmem=PASSWORD_SCRYPT_MAXMEM, dklen=32,
    )
    return "$".join((
        "scrypt", str(PASSWORD_SCRYPT_N), str(PASSWORD_SCRYPT_R),
        str(PASSWORD_SCRYPT_P), _encode64(salt), _encode64(digest),
    ))


def _verify_password(encoded, password):
    try:
        if not isinstance(password, str) or len(password) > PASSWORD_MAX_CHARS:
            return False
        algorithm, n, r, p, salt_text, digest_text = encoded.split("$")
        parameters = (int(n), int(r), int(p))
        if algorithm != "scrypt" or parameters not in {
                PASSWORD_SCRYPT_LEGACY_PARAMS, PASSWORD_SCRYPT_CURRENT_PARAMS}:
            return False
        salt = _decode64(salt_text)
        expected = _decode64(digest_text)
        if len(salt) != 16 or len(expected) != 32:
            return False
        candidate = hashlib.scrypt(
            password.encode("utf-8"), salt=salt,
            n=parameters[0], r=parameters[1], p=parameters[2],
            maxmem=PASSWORD_SCRYPT_MAXMEM, dklen=32,
        )
        return hmac.compare_digest(candidate, expected)
    except (AttributeError, TypeError, ValueError, UnicodeError, OverflowError):
        return False


def _new_uid():
    """Random, non-sequential account identifier such as JV-7K2F-9QXM-3TDA-8WHC."""
    groups = (
        "".join(secrets.choice(UID_ALPHABET) for _ in range(UID_GROUP_CHARS))
        for _ in range(UID_GROUPS))
    return "-".join((UID_PREFIX, *groups))


def _normalize_uid(value):
    """Return the canonical UID for typed input, or None when it is malformed."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    compact = re.sub(r"[\s-]", "", value).upper()
    if not compact.startswith(UID_PREFIX):
        return None
    body = compact[len(UID_PREFIX):]
    if len(body) != UID_GROUPS * UID_GROUP_CHARS:
        return None
    canonical = "-".join((UID_PREFIX, *(
        body[index:index + UID_GROUP_CHARS]
        for index in range(0, len(body), UID_GROUP_CHARS))))
    return canonical if UID_RE.fullmatch(canonical) else None


def _new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_code(secret, counter):
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{value % (10 ** OTP_DIGITS):0{OTP_DIGITS}d}"


def _match_totp(secret, code, last_counter=-1):
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        return None
    current = int(time.time()) // TOTP_PERIOD_SECONDS
    matched = None
    for counter in range(max(0, current - 1), current + 1):
        if counter <= last_counter:
            continue
        if hmac.compare_digest(_totp_code(secret, counter), code):
            matched = counter
    return matched


def _totp_uri(username, secret):
    label = urllib.parse.quote(f"{TOTP_ISSUER}:{username}", safe="")
    query = urllib.parse.urlencode({
        "secret": secret,
        "issuer": TOTP_ISSUER,
        "algorithm": "SHA1",
        "digits": OTP_DIGITS,
        "period": TOTP_PERIOD_SECONDS,
    })
    return f"otpauth://totp/{label}?{query}"


class AuthenticationManager:
    """Single-owner dashboard account with password, TOTP, and voice challenges."""

    def __init__(self, vault, twilio_bridge=None, *, credentials=None):
        self.credentials = credentials
        self.vault = vault
        self.twilio_bridge = twilio_bridge
        self._lock = threading.RLock()
        account = self._load_account()
        if account is not None:
            account = self._ensure_uid(account)
        self._status_phone = account["phone_number"] if account else None
        self._startup_uid = account["uid"] if account else None
        self._bootstrap_token = secrets.token_urlsafe(32) if account is None else None
        self._bootstrap_in_use = False
        self._otp_pepper = secrets.token_bytes(32)
        self._setup_challenges = {}
        self._login_challenges = {True: {}, False: {}}
        self._account_change_challenges = {}
        self._phone_recovery_challenges = {}
        self._sessions = {}
        # Keep the direct loopback owner's retry budget independent of public ingress.
        self._login_failures = {True: deque(), False: deque()}
        self._uid_failures = {True: {}, False: {}}
        self._voice_calls = deque()

    def _load_account(self):
        raw = self.vault.get_secret(ACCOUNT_SECRET_NAME)
        return self.decode_account(raw)

    @staticmethod
    def decode_account(raw):
        if raw is None:
            return None
        try:
            account = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("The encrypted dashboard account record is damaged.") from exc
        required = {
            "version", "username", "password_hash", "phone_number",
            "totp_secret", "totp_last_counter", "recovery_code_hashes",
        }
        if (not isinstance(account, dict)
                or not required <= set(account) <= required | {"uid"}
                or type(account.get("version")) is not int
                or account.get("version") != ACCOUNT_VERSION
                or not isinstance(account.get("username"), str)
                or not isinstance(account.get("password_hash"), str)
                or len(account.get("password_hash", "")) > 128
                or not isinstance(account.get("phone_number"), str)
                or len(account.get("phone_number", "")) > 16
                or not isinstance(account.get("totp_secret"), str)
                or not re.fullmatch(r"[A-Z2-7]{32}", account.get("totp_secret", ""))
                or type(account.get("totp_last_counter")) is not int
                or not isinstance(account.get("recovery_code_hashes"), list)
                or any(not isinstance(item, str)
                       for item in account["recovery_code_hashes"])):
            raise RuntimeError("The encrypted dashboard account record has an invalid format.")
        try:
            totp_key = base64.b32decode(
                account["totp_secret"] + "=" * (-len(account["totp_secret"]) % 8),
                casefold=True,
            )
            password_parts = account["password_hash"].split("$")
            password_parameters = (
                tuple(map(int, password_parts[1:4]))
                if len(password_parts) == 6 else ())
            password_metadata_valid = (
                len(password_parts) == 6 and password_parts[0] == "scrypt"
                and password_parameters in {
                    PASSWORD_SCRYPT_LEGACY_PARAMS,
                    PASSWORD_SCRYPT_CURRENT_PARAMS,
                }
                and len(_decode64(password_parts[4])) == 16
                and len(_decode64(password_parts[5])) == 32
            )
        except (ValueError, TypeError, OverflowError):
            password_metadata_valid = False
            totp_key = b""
        if (not USERNAME_RE.fullmatch(account["username"])
                or account["username"] != account["username"].lower()
                or not PHONE_RE.fullmatch(account["phone_number"])
                or len(totp_key) != 20
                or not password_metadata_valid
                or len(account["recovery_code_hashes"]) > 10
                or any(not re.fullmatch(r"[0-9a-f]{64}", item)
                       for item in account["recovery_code_hashes"])
                or ("uid" in account and (
                    not isinstance(account["uid"], str)
                    or not UID_RE.fullmatch(account["uid"])))):
            raise RuntimeError("The encrypted dashboard account record has an invalid format.")
        return account

    def _credentials_match(self, account, username, password):
        """Passing no username checks the password for an authenticated step-up."""
        if self.credentials is None:
            expected_name = account["username"]
            password_ok = _verify_password(account["password_hash"], password)
        else:
            expected_name, expected_password = self.credentials.read_credentials()
            try:
                password_ok = (isinstance(password, str) and len(password) <= PASSWORD_MAX_CHARS
                               and hmac.compare_digest(password.encode("utf-8"), expected_password))
            except UnicodeError:
                password_ok = False
        if username is None:
            return password_ok
        return (password_ok and isinstance(username, str) and username.isascii()
                and hmac.compare_digest(username.lower(), expected_name.lower()))

    def _ensure_uid(self, account):
        """Give accounts created before UIDs existed a UID, stored with the record."""
        if "uid" not in account:
            account["uid"] = _new_uid()
            self._store_account(account)
        return account

    def _store_account(self, account):
        self.vault.put_secret(
            ACCOUNT_SECRET_NAME,
            json.dumps(account, separators=(",", ":"), ensure_ascii=True),
        )
        self._status_phone = account["phone_number"]

    @property
    def setup_required(self):
        with self._lock:
            return self._load_account() is None

    @property
    def bootstrap_token(self):
        with self._lock:
            return self._bootstrap_token

    @property
    def startup_uid(self):
        """The account UID known when JARVIS started, for the terminal banner."""
        with self._lock:
            return self._startup_uid

    def public_status(self):
        # Rendering the public login page must not read a secret or open a
        # desktop consent prompt. The actual login still reads the vault.
        with self._lock:
            phone = self._status_phone
        if phone is None:
            voice_ready = self._voice_configuration() is not None
        else:
            voice_ready = self._voice_recipient_ready(phone)
        return {
            "keepass_credentials": self.credentials is not None,
            "setup_required": phone is None,
            "uid_required": phone is not None,
            "voice_ready": voice_ready,
        }

    def _voice_recipient_ready(self, phone_number):
        if self.twilio_bridge is None:
            return False
        try:
            readiness_check = getattr(
                self.twilio_bridge, "authentication_recipient_ready", None)
            if callable(readiness_check):
                return bool(readiness_check(phone_number))
            return self._voice_configuration() == phone_number
        except Exception:
            return False

    def _voice_configuration(self):
        if self.twilio_bridge is None:
            return None
        try:
            if not self.twilio_bridge.authentication_ready():
                return None
            config = self.twilio_bridge.settings()
        except Exception:
            return None
        number = config.get("location_owner_number")
        if (not config.get("enabled") or not config.get("outbound_voice")
                or not config.get("webhook_url")
                or not isinstance(number, str) or not number
                or number not in config.get("allowed_numbers", [])
                or number in config.get("blocked_numbers", [])):
            return None
        return number

    @staticmethod
    def _mask_phone(number):
        return "••••" + number[-4:] if isinstance(number, str) and len(number) >= 4 else "Not configured"

    def account_status(self):
        account = self._load_account()
        if account is None:
            raise AuthenticationError("Dashboard account setup is not complete.", 409)
        return {
            "username": self.credentials.read_username() if self.credentials else account["username"],
            "keepass_credentials": self.credentials is not None,
            "uid": account.get("uid"),
            "voice_phone": self._mask_phone(account["phone_number"]),
            "authenticator": "TOTP enabled",
            "voice_factor": "Voice call enabled",
            "recovery_codes_remaining": len(account["recovery_code_hashes"]),
        }

    def _new_code_digest(self, challenge_id, code):
        return hmac.new(
            self._otp_pepper,
            f"{challenge_id}:{code}".encode("ascii"),
            hashlib.sha256,
        ).digest()

    def _new_voice_code(self, challenge_id):
        code = f"{secrets.randbelow(10 ** OTP_DIGITS):0{OTP_DIGITS}d}"
        return code, self._new_code_digest(challenge_id, code)

    def _check_voice_rate(self):
        now = time.monotonic()
        while self._voice_calls and now - self._voice_calls[0] >= VOICE_CALL_WINDOW_SECONDS:
            self._voice_calls.popleft()
        if (self._voice_calls
                and now - self._voice_calls[-1] < VOICE_CALL_COOLDOWN_SECONDS):
            raise AuthenticationError(
                "Wait before requesting another authentication call.", 429,
                code="voice_rate_limited")
        if len(self._voice_calls) >= VOICE_CALL_LIMIT:
            raise AuthenticationError(
                "Voice authentication call limit reached. Try again later.", 429,
                code="voice_rate_limited")

    def _send_voice_code(self, phone_number, code, purpose):
        if self.twilio_bridge is None:
            raise AuthenticationError("Voice authentication is unavailable.", 503)
        self._reserve_voice_call()
        self._deliver_voice_code(phone_number, code, purpose)

    def _reserve_voice_call(self):
        with self._lock:
            self._check_voice_rate()
            self._voice_calls.append(time.monotonic())

    def _deliver_voice_code(self, phone_number, code, purpose):
        if self.twilio_bridge is None:
            raise AuthenticationError("Voice authentication is unavailable.", 503)
        try:
            self.twilio_bridge.send_authentication_code(phone_number, code, purpose)
        except (RuntimeError, ValueError) as exc:
            raise AuthenticationError(
                "JARVIS could not place the authentication call.", 503,
                code="voice_unavailable") from exc

    @staticmethod
    def _check_failure_window(failures, now):
        while failures and now - failures[0] >= LOGIN_FAILURE_WINDOW_SECONDS:
            failures.popleft()
        if len(failures) >= LOGIN_FAILURE_LIMIT:
            raise AuthenticationError(
                "Too many attempts. Try again later.", 429,
                code="login_rate_limited")

    def _check_login_rate(self, local):
        self._check_failure_window(self._login_failures[local], time.monotonic())

    def _record_login_failure(self, local):
        self._login_failures[local].append(time.monotonic())

    def _uid_failure_window(self, local, source):
        windows = self._uid_failures[local]
        now = time.monotonic()
        if source not in windows and len(windows) >= MAX_UID_SOURCES:
            for key, failures in list(windows.items()):
                if not failures or now - failures[-1] >= LOGIN_FAILURE_WINDOW_SECONDS:
                    del windows[key]
            if len(windows) >= MAX_UID_SOURCES:
                raise AuthenticationError(
                    "Too many attempts. Try again later.", 429, code="login_rate_limited")
        failures = windows.setdefault(source, deque())
        self._check_failure_window(failures, now)
        return failures

    @staticmethod
    def _validate_username(username):
        if not isinstance(username, str) or not USERNAME_RE.fullmatch(username):
            raise ValueError("Username must be 3–32 letters, numbers, dots, underscores, or hyphens.")
        return username.lower()

    def begin_setup(self, bootstrap_token, username, password):
        with self._lock:
            if self._bootstrap_token is None:
                raise AuthenticationError("Dashboard account setup is already complete.", 409)
            if (not isinstance(bootstrap_token, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{43}", bootstrap_token)
                    or self._bootstrap_token is None
                    or not hmac.compare_digest(bootstrap_token, self._bootstrap_token)):
                raise AuthenticationError("Setup authorization is invalid or expired.", 403)
            if self._load_account() is not None:
                raise AuthenticationError("Dashboard account setup is already complete.", 409)
            if self._load_account() is not None:
                raise AuthenticationError("Dashboard account setup is already complete.", 409)
            if self._bootstrap_in_use:
                raise AuthenticationError("Account setup is already in progress.", 409)
            phone_number = self._voice_configuration()
            if phone_number is None:
                raise AuthenticationError(
                    "Configure Twilio outbound voice, its HTTPS webhook origin, and the allowlisted owner number first.",
                    503,
                )
            username = self._validate_username(username)
            now = time.monotonic()
            for stale_id, challenge in list(self._setup_challenges.items()):
                if challenge["expires"] <= now:
                    self._setup_challenges.pop(stale_id, None)
            if len(self._setup_challenges) >= MAX_SETUP_CHALLENGES:
                raise AuthenticationError("Too many account setup attempts are in progress.", 429)
            if self.credentials and not self._credentials_match(None, username, password):
                raise AuthenticationError("Enter the Username and Password from the enrolled KeePassXC entry.", 401)
            password_hash = _hash_password(secrets.token_urlsafe(32) if self.credentials else password)
            challenge_id = secrets.token_urlsafe(32)
            code, code_digest = self._new_voice_code(challenge_id)
            self._bootstrap_in_use = True
        try:
            self._send_voice_code(phone_number, code, "account setup")
        except Exception:
            with self._lock:
                self._bootstrap_in_use = False
            raise
        with self._lock:
            self._bootstrap_in_use = False
            self._setup_challenges[challenge_id] = {
                "username": username,
                "password_hash": password_hash,
                "phone_number": phone_number,
                "voice_digest": code_digest,
                "voice_expires": time.monotonic() + OTP_TTL_SECONDS,
                "expires": time.monotonic() + CHALLENGE_TTL_SECONDS,
                "attempts": 0,
                "stage": "voice",
            }
        return {"challenge_id": challenge_id, "phone": self._mask_phone(phone_number)}

    def _check_challenge(self, collection, challenge_id, expected_stage):
        if (not isinstance(challenge_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge_id)):
            raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
        challenge = collection.get(challenge_id)
        if (challenge is None or challenge["expires"] <= time.monotonic()
                or challenge["stage"] != expected_stage):
            collection.pop(challenge_id, None)
            raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
        return challenge

    def _verify_voice_code(self, challenge, challenge_id, code):
        if (challenge["voice_expires"] <= time.monotonic()
                or not isinstance(code, str)
                or not re.fullmatch(r"[0-9]{6}", code)
                or not hmac.compare_digest(
                    challenge["voice_digest"], self._new_code_digest(challenge_id, code))):
            challenge["attempts"] += 1
            if challenge["attempts"] >= MAX_CHALLENGE_ATTEMPTS:
                return False
            raise AuthenticationError("The voice code is invalid or expired.", 401)
        return True

    def verify_setup_voice(self, challenge_id, code):
        with self._lock:
            challenge = self._check_challenge(
                self._setup_challenges, challenge_id, "voice")
            valid = self._verify_voice_code(challenge, challenge_id, code)
            if not valid:
                self._setup_challenges.pop(challenge_id, None)
                raise AuthenticationError("Setup challenge expired. Restart setup from the terminal.", 401)
            secret = _new_totp_secret()
            challenge["totp_secret"] = secret
            challenge["stage"] = "totp"
            challenge["attempts"] = 0
        return {
            "secret": secret,
            "otpauth_uri": _totp_uri(challenge["username"], secret),
            "period_seconds": TOTP_PERIOD_SECONDS,
        }

    @staticmethod
    def _generate_recovery_codes(count=10):
        codes = [secrets.token_urlsafe(12) for _ in range(count)]
        digests = [hashlib.sha256(code.encode("ascii")).hexdigest() for code in codes]
        return codes, digests

    def _create_session(self, username):
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("ascii")).digest()
        now = time.monotonic()
        for session_digest, session in list(self._sessions.items()):
            if session["expires"] <= now:
                self._sessions.pop(session_digest, None)
        self._sessions[digest] = {
            "username": username,
            "created": now,
            "expires": now + SESSION_TTL_SECONDS,
        }
        return token

    def verify_setup_totp(self, challenge_id, code):
        with self._lock:
            challenge = self._check_challenge(
                self._setup_challenges, challenge_id, "totp")
            counter = _match_totp(challenge["totp_secret"], code)
            if counter is None:
                challenge["attempts"] += 1
                if challenge["attempts"] >= MAX_CHALLENGE_ATTEMPTS:
                    self._setup_challenges.pop(challenge_id, None)
                    raise AuthenticationError(
                        "Setup challenge expired. Restart setup from the terminal.", 401)
                raise AuthenticationError("Authenticator code is invalid or expired.", 401)
            if self._load_account() is not None:
                self._setup_challenges.pop(challenge_id, None)
                raise AuthenticationError("Dashboard account setup is already complete.", 409)
            recovery_codes, recovery_hashes = self._generate_recovery_codes()
            account = {
                "version": ACCOUNT_VERSION,
                "username": challenge["username"],
                "uid": _new_uid(),
                "password_hash": challenge["password_hash"],
                "phone_number": challenge["phone_number"],
                "totp_secret": challenge["totp_secret"],
                "totp_last_counter": counter,
                "recovery_code_hashes": recovery_hashes,
            }
            self._store_account(account)
            self._startup_uid = account["uid"]
            self._bootstrap_token = None
            self._setup_challenges.pop(challenge_id, None)
            session_token = self._create_session(account["username"])
        return {
            "session_token": session_token,
            "recovery_codes": recovery_codes,
            "uid": account["uid"],
        }

    def begin_login_uid(self, uid, *, local=True, source=None):
        """First sign-in step: the owner types the UID issued by this backend."""
        with self._lock:
            self._check_login_rate(local)
            failures = self._uid_failure_window(local, source)
            account = self._load_account()
            if account is None:
                raise AuthenticationError("Dashboard account setup is required.", 409)
            account = self._ensure_uid(account)
            supplied = _normalize_uid(uid)
            uid_ok = supplied is not None and hmac.compare_digest(
                supplied.encode("ascii"), account["uid"].encode("ascii"))
            if not uid_ok:
                failures.append(time.monotonic())
                raise AuthenticationError(
                    "That UID is not recognized.", 401, code="uid_invalid")
            self._uid_failures[local].pop(source, None)
            now = time.monotonic()
            for stale_id, challenge in list(self._login_challenges[local].items()):
                if challenge["expires"] <= now:
                    self._login_challenges[local].pop(stale_id, None)
            if len(self._login_challenges[local]) >= MAX_LOGIN_CHALLENGES:
                raise AuthenticationError("Too many sign-in attempts are in progress.", 429)
            challenge_id = secrets.token_urlsafe(32)
            self._login_challenges[local][challenge_id] = {
                "username": account["username"],
                "phone": self._mask_phone(account["phone_number"]),
                "expires": now + CHALLENGE_TTL_SECONDS,
                "attempts": 0,
                "stage": "password",
            }
        return {"challenge_id": challenge_id}

    def begin_login(self, username, password, challenge_id, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            account = self._load_account()
            if account is None:
                raise AuthenticationError("Dashboard account setup is required.", 409)
            try:
                challenge = self._check_challenge(
                    self._login_challenges[local], challenge_id, "password")
            except AuthenticationError as exc:
                raise AuthenticationError(
                    "Enter your UID to start signing in.", 401, code="uid_required") from exc
            if challenge["username"] != account["username"]:
                self._login_challenges[local].pop(challenge_id, None)
                raise AuthenticationError(
                    "Enter your UID to start signing in.", 401, code="uid_required")
            if not isinstance(username, str) or not self._credentials_match(account, username, password):
                self._record_login_failure(local)
                challenge["attempts"] += 1
                if challenge["attempts"] >= MAX_CHALLENGE_ATTEMPTS:
                    self._login_challenges[local].pop(challenge_id, None)
                    raise AuthenticationError(
                        "Too many incorrect attempts. Enter your UID again.", 401,
                        code="uid_required")
                raise AuthenticationError("Username or password is incorrect.", 401)
            password_parameters = tuple(
                map(int, account["password_hash"].split("$")[1:4]))
            if self.credentials is None and password_parameters != PASSWORD_SCRYPT_CURRENT_PARAMS:
                account["password_hash"] = _hash_password(password)
                self._store_account(account)
            challenge["stage"] = "totp"
            challenge["attempts"] = 0
            challenge["expires"] = time.monotonic() + CHALLENGE_TTL_SECONDS
        return {"challenge_id": challenge_id, "phone": self._mask_phone(account["phone_number"])}

    def _consume_recovery_code(self, account, code):
        if not isinstance(code, str) or not code or len(code) > 128:
            return False
        try:
            candidate = hashlib.sha256(code.encode("utf-8")).hexdigest()
        except UnicodeError:
            return False
        matched = None
        for index, digest in enumerate(account["recovery_code_hashes"]):
            if hmac.compare_digest(candidate, digest):
                matched = index
        if matched is None:
            return False
        del account["recovery_code_hashes"][matched]
        return True

    def verify_login_totp(self, challenge_id, code, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_challenge(
                self._login_challenges[local], challenge_id, "totp")
            account = self._load_account()
            if account is None or challenge["username"] != account["username"]:
                self._login_challenges[local].pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            counter = _match_totp(
                account["totp_secret"], code, account["totp_last_counter"])
            if counter is not None:
                account["totp_last_counter"] = counter
            elif self._consume_recovery_code(account, code):
                counter = account["totp_last_counter"]
            else:
                challenge["attempts"] += 1
                self._record_login_failure(local)
                if challenge["attempts"] >= MAX_CHALLENGE_ATTEMPTS:
                    self._login_challenges[local].pop(challenge_id, None)
                raise AuthenticationError("Authenticator code is invalid or expired.", 401)
            self._store_account(account)
            challenge["stage"] = "voice"
            challenge["attempts"] = 0
            challenge["totp_counter"] = counter
        return self.send_login_voice_code(challenge_id, local=local)

    def send_login_voice_code(self, challenge_id, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_challenge(
                self._login_challenges[local], challenge_id, "voice")
            account = self._load_account()
            if account is None or account["username"] != challenge["username"]:
                self._login_challenges[local].pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            if not self._voice_recipient_ready(account["phone_number"]):
                raise AuthenticationError(
                    "The verified account phone is not available in Twilio settings. Restore its allowlist and outbound voice access before signing in.",
                    409,
                )
            self._reserve_voice_call()
            code, digest = self._new_voice_code(challenge_id)
            challenge["voice_digest"] = digest
            challenge["voice_expires"] = time.monotonic() + OTP_TTL_SECONDS
            phone_number = account["phone_number"]
        self._deliver_voice_code(phone_number, code, "dashboard sign-in")
        return {"challenge_id": challenge_id, "phone": self._mask_phone(phone_number)}

    def verify_login_voice(self, challenge_id, code, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_challenge(
                self._login_challenges[local], challenge_id, "voice")
            if not challenge.get("voice_digest"):
                raise AuthenticationError("Request an authentication call first.", 409)
            try:
                valid = self._verify_voice_code(challenge, challenge_id, code)
            except AuthenticationError:
                self._record_login_failure(local)
                raise
            if not valid:
                self._login_challenges[local].pop(challenge_id, None)
                self._record_login_failure(local)
                raise AuthenticationError("Authentication challenge expired. Sign in again.", 401)
            self._login_challenges[local].pop(challenge_id, None)
            self._login_failures[local].clear()
            token = self._create_session(challenge["username"])
        return {"session_token": token}

    def is_authenticated(self, token):
        digest = self._session_token_digest(token)
        if digest is None:
            return False
        now = time.monotonic()
        with self._lock:
            session = self._sessions.get(digest)
            if not session:
                return False
            if session["expires"] <= now:
                self._sessions.pop(digest, None)
                return False
            return True

    def logout(self, token):
        digest = self._session_token_digest(token)
        if digest is None:
            return
        with self._lock:
            self._sessions.pop(digest, None)

    @staticmethod
    def _session_token_digest(token):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return None
        return hashlib.sha256(token.encode("ascii")).digest()

    def _check_account_change(self, challenge_id, session_token, expected_stage):
        session_digest = self._session_token_digest(session_token)
        if session_digest is None or not self.is_authenticated(session_token):
            raise AuthenticationError("Sign in again to continue account security changes.", 401)
        challenge = self._check_challenge(
            self._account_change_challenges, challenge_id, expected_stage)
        if not hmac.compare_digest(challenge["session_digest"], session_digest):
            self._account_change_challenges.pop(challenge_id, None)
            raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
        return challenge

    def _rotate_sessions(self, username):
        self._sessions.clear()
        return self._create_session(username)

    def _invalidate_pending_authentication(self):
        """Prevent an in-flight sign-in or recovery from outliving a factor change."""
        for challenges in self._login_challenges.values():
            challenges.clear()
        self._account_change_challenges.clear()
        self._phone_recovery_challenges.clear()

    def begin_account_change(self, session_token, change_type, password, factor_code, *, local=True):
        if self.credentials and change_type == "password":
            raise AuthenticationError("Change the dashboard password in the enrolled KeePassXC entry.", 409)
        if change_type not in {"password", "authenticator", "phone"}:
            raise ValueError("Choose a supported account security change.")
        session_digest = self._session_token_digest(session_token)
        with self._lock:
            self._check_login_rate(local)
            if session_digest is None or not self.is_authenticated(session_token):
                raise AuthenticationError("Sign in again to change account security.", 401)
            account = self._load_account()
            if account is None:
                raise AuthenticationError("Dashboard account setup is required.", 409)
            if not self._voice_recipient_ready(account["phone_number"]):
                raise AuthenticationError(
                    "The current verified phone must be allowlisted and reachable before changing account security.",
                    503,
                )
            now = time.monotonic()
            for stale_id, challenge in list(self._account_change_challenges.items()):
                if challenge["expires"] <= now:
                    self._account_change_challenges.pop(stale_id, None)
            if len(self._account_change_challenges) >= MAX_ACCOUNT_CHANGE_CHALLENGES:
                raise AuthenticationError(
                    "Too many account security changes are in progress.", 429)
            password_ok = self._credentials_match(account, None, password)
            counter = _match_totp(
                account["totp_secret"], factor_code, account["totp_last_counter"])
            factor_ok = counter is not None
            if factor_ok:
                account["totp_last_counter"] = counter
            elif self._consume_recovery_code(account, factor_code):
                factor_ok = True
            if not (password_ok and factor_ok):
                self._record_login_failure(local)
                raise AuthenticationError(
                    "The current password or authenticator code is incorrect.", 401)
            self._check_voice_rate()
            self._store_account(account)
            challenge_id = secrets.token_urlsafe(32)
            code, digest = self._new_voice_code(challenge_id)
            self._voice_calls.append(time.monotonic())
            self._account_change_challenges[challenge_id] = {
                "username": account["username"],
                "session_digest": session_digest,
                "change_type": change_type,
                "phone_number": account["phone_number"],
                "voice_digest": digest,
                "voice_expires": time.monotonic() + OTP_TTL_SECONDS,
                "expires": time.monotonic() + CHALLENGE_TTL_SECONDS,
                "attempts": 0,
                "stage": "current_voice",
            }
            phone_number = account["phone_number"]
        try:
            self._deliver_voice_code(
                phone_number, code, "account security change")
        except Exception:
            with self._lock:
                self._account_change_challenges.pop(challenge_id, None)
            raise
        return {"challenge_id": challenge_id, "phone": self._mask_phone(phone_number)}

    def verify_account_change_voice(self, session_token, challenge_id, code, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_account_change(
                challenge_id, session_token, "current_voice")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]):
                self._account_change_challenges.pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            try:
                valid = self._verify_voice_code(challenge, challenge_id, code)
            except AuthenticationError:
                self._record_login_failure(local)
                raise
            if not valid:
                self._account_change_challenges.pop(challenge_id, None)
                self._record_login_failure(local)
                raise AuthenticationError(
                    "Authentication challenge expired. Restart the security change.", 401)
            challenge.pop("voice_digest", None)
            change_type = challenge["change_type"]
            if change_type == "authenticator":
                challenge["new_totp_secret"] = _new_totp_secret()
                challenge["stage"] = "new_authenticator"
                secret = challenge["new_totp_secret"]
                return {
                    "next": change_type,
                    "secret": secret,
                    "otpauth_uri": _totp_uri(account["username"], secret),
                    "period_seconds": TOTP_PERIOD_SECONDS,
                }
            if change_type == "phone":
                challenge["stage"] = "new_phone"
            else:
                challenge["stage"] = "new_password"
            return {"next": change_type}

    def complete_password_change(self, session_token, challenge_id, new_password):
        with self._lock:
            challenge = self._check_account_change(
                challenge_id, session_token, "new_password")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]):
                self._account_change_challenges.pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            account["password_hash"] = _hash_password(new_password)
            self._store_account(account)
            self._invalidate_pending_authentication()
            session = self._rotate_sessions(account["username"])
        return {"message": "Password changed. Other dashboard sessions were signed out.",
                "session_token": session}

    def complete_authenticator_change(self, session_token, challenge_id, code, *, local=True):
        with self._lock:
            challenge = self._check_account_change(
                challenge_id, session_token, "new_authenticator")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]):
                self._account_change_challenges.pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            counter = _match_totp(challenge["new_totp_secret"], code)
            if counter is None:
                challenge["attempts"] += 1
                self._record_login_failure(local)
                if challenge["attempts"] >= MAX_CHALLENGE_ATTEMPTS:
                    self._account_change_challenges.pop(challenge_id, None)
                raise AuthenticationError("New authenticator code is invalid or expired.", 401)
            recovery_codes, recovery_hashes = self._generate_recovery_codes()
            account["totp_secret"] = challenge["new_totp_secret"]
            account["totp_last_counter"] = counter
            account["recovery_code_hashes"] = recovery_hashes
            self._store_account(account)
            self._invalidate_pending_authentication()
            session = self._rotate_sessions(account["username"])
        return {
            "message": "Authenticator changed. Save the new recovery codes; other dashboard sessions were signed out.",
            "session_token": session,
            "recovery_codes": recovery_codes,
        }

    def begin_phone_rebind(self, session_token, challenge_id, new_phone, *, local=True):
        if not isinstance(new_phone, str) or not PHONE_RE.fullmatch(new_phone):
            raise ValueError("Enter the new phone number in E.164 format.")
        with self._lock:
            challenge = self._check_account_change(
                challenge_id, session_token, "new_phone")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]):
                self._account_change_challenges.pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            if new_phone == account["phone_number"]:
                raise ValueError("The new phone number must differ from the current number.")
            if not self._voice_recipient_ready(new_phone):
                raise AuthenticationError(
                    "Add the new phone to Twilio's allowed list and make sure it is not blocked before rebinding.",
                    409,
                )
            self._check_login_rate(local)
            self._reserve_voice_call()
            code, digest = self._new_voice_code(challenge_id)
            challenge.update({
                "new_phone": new_phone,
                "voice_digest": digest,
                "voice_expires": time.monotonic() + OTP_TTL_SECONDS,
                "attempts": 0,
                "stage": "new_phone_voice",
            })
        try:
            self._deliver_voice_code(new_phone, code, "phone rebind")
        except Exception:
            with self._lock:
                current = self._account_change_challenges.get(challenge_id)
                if current is challenge:
                    current.pop("new_phone", None)
                    current.pop("voice_digest", None)
                    current.pop("voice_expires", None)
                    current["stage"] = "new_phone"
            raise
        return {"challenge_id": challenge_id, "phone": self._mask_phone(new_phone)}

    def complete_phone_rebind(self, session_token, challenge_id, code, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_account_change(
                challenge_id, session_token, "new_phone_voice")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]
                    or not self._voice_recipient_ready(challenge["new_phone"])):
                self._account_change_challenges.pop(challenge_id, None)
                raise AuthenticationError("Authentication challenge is invalid or expired.", 401)
            try:
                valid = self._verify_voice_code(challenge, challenge_id, code)
            except AuthenticationError:
                self._record_login_failure(local)
                raise
            if not valid:
                self._account_change_challenges.pop(challenge_id, None)
                self._record_login_failure(local)
                raise AuthenticationError(
                    "Phone verification expired. Restart the security change.", 401)
            account["phone_number"] = challenge["new_phone"]
            self._store_account(account)
            self._invalidate_pending_authentication()
            session = self._rotate_sessions(account["username"])
        return {"message": "Verified phone number changed. Other dashboard sessions were signed out.",
                "phone": self._mask_phone(account["phone_number"]),
                "session_token": session}

    def begin_phone_recovery(
            self, username, recovery_code_one, recovery_code_two,
            new_phone, new_password, *, local=True):
        if not isinstance(new_phone, str) or not PHONE_RE.fullmatch(new_phone):
            raise ValueError("Enter the new phone number in E.164 format.")
        with self._lock:
            self._check_login_rate(local)
            account = self._load_account()
            if account is None:
                raise AuthenticationError("Dashboard account setup is required.", 409)
            supplied_username = username.lower() if isinstance(username, str) else ""
            expected_name = self.credentials.read_username().lower() if self.credentials else account["username"]
            username_ok = supplied_username.isascii() and supplied_username == expected_name
            if not username_ok:
                self._record_login_failure(local)
                raise AuthenticationError("Phone recovery authorization failed.", 401)
            if (not isinstance(recovery_code_one, str)
                    or not isinstance(recovery_code_two, str)
                    or recovery_code_one == recovery_code_two
                    or not self._consume_recovery_code(account, recovery_code_one)
                    or not self._consume_recovery_code(account, recovery_code_two)):
                self._record_login_failure(local)
                raise AuthenticationError("Phone recovery authorization failed.", 401)
            if new_phone == account["phone_number"]:
                raise ValueError("The recovery phone must differ from the current number.")
            if not self._voice_recipient_ready(new_phone):
                raise AuthenticationError(
                    "Add the new phone to Twilio's allowed list and make sure it is not blocked before recovery.",
                    409,
                )
            now = time.monotonic()
            for stale_id, challenge in list(self._phone_recovery_challenges.items()):
                if challenge["expires"] <= now:
                    self._phone_recovery_challenges.pop(stale_id, None)
            if len(self._phone_recovery_challenges) >= MAX_PHONE_RECOVERY_CHALLENGES:
                raise AuthenticationError("Too many phone recovery attempts are in progress.", 429)
            new_password_hash = account["password_hash"] if self.credentials else _hash_password(new_password)
            new_totp_secret = _new_totp_secret()
            challenge_id = secrets.token_urlsafe(32)
            code, digest = self._new_voice_code(challenge_id)
            self._reserve_voice_call()
            self._store_account(account)
            self._phone_recovery_challenges[challenge_id] = {
                "username": account["username"],
                "phone_number": account["phone_number"],
                "new_phone": new_phone,
                "new_password_hash": new_password_hash,
                "new_totp_secret": new_totp_secret,
                "voice_digest": digest,
                "voice_expires": time.monotonic() + OTP_TTL_SECONDS,
                "expires": time.monotonic() + CHALLENGE_TTL_SECONDS,
                "attempts": 0,
                "stage": "new_phone_voice",
            }
        try:
            self._deliver_voice_code(new_phone, code, "phone recovery")
        except Exception:
            with self._lock:
                self._phone_recovery_challenges.pop(challenge_id, None)
            raise
        return {"challenge_id": challenge_id, "phone": self._mask_phone(new_phone)}

    def verify_phone_recovery(self, challenge_id, code, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_challenge(
                self._phone_recovery_challenges, challenge_id, "new_phone_voice")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]
                    or not self._voice_recipient_ready(challenge["new_phone"])):
                self._phone_recovery_challenges.pop(challenge_id, None)
                raise AuthenticationError("Phone recovery challenge is invalid or expired.", 401)
            try:
                valid = self._verify_voice_code(challenge, challenge_id, code)
            except AuthenticationError:
                self._record_login_failure(local)
                raise
            if not valid:
                self._phone_recovery_challenges.pop(challenge_id, None)
                self._record_login_failure(local)
                raise AuthenticationError("Phone recovery expired. Start recovery again.", 401)
            challenge.pop("voice_digest", None)
            challenge["attempts"] = 0
            challenge["stage"] = "new_authenticator"
            return {
                "next": "authenticator",
                "secret": challenge["new_totp_secret"],
                "otpauth_uri": _totp_uri(account["username"], challenge["new_totp_secret"]),
                "period_seconds": TOTP_PERIOD_SECONDS,
            }

    def complete_phone_recovery(self, challenge_id, code, *, local=True):
        with self._lock:
            self._check_login_rate(local)
            challenge = self._check_challenge(
                self._phone_recovery_challenges, challenge_id, "new_authenticator")
            account = self._load_account()
            if (account is None or account["username"] != challenge["username"]
                    or account["phone_number"] != challenge["phone_number"]
                    or not self._voice_recipient_ready(challenge["new_phone"])):
                self._phone_recovery_challenges.pop(challenge_id, None)
                raise AuthenticationError("Phone recovery challenge is invalid or expired.", 401)
            counter = _match_totp(challenge["new_totp_secret"], code)
            if counter is None:
                challenge["attempts"] += 1
                self._record_login_failure(local)
                if challenge["attempts"] >= MAX_CHALLENGE_ATTEMPTS:
                    self._phone_recovery_challenges.pop(challenge_id, None)
                raise AuthenticationError("New authenticator code is invalid or expired.", 401)
            recovery_codes, recovery_hashes = self._generate_recovery_codes()
            account["phone_number"] = challenge["new_phone"]
            account["password_hash"] = challenge["new_password_hash"]
            account["totp_secret"] = challenge["new_totp_secret"]
            account["totp_last_counter"] = counter
            account["recovery_code_hashes"] = recovery_hashes
            self._store_account(account)
            self._invalidate_pending_authentication()
            self._login_failures[local].clear()
            session = self._rotate_sessions(account["username"])
        return {
            "message": "Account recovery completed. Save the new recovery codes.",
            "session_token": session,
            "recovery_codes": recovery_codes,
        }
