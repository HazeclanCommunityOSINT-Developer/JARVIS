import contextlib
from datetime import datetime, timedelta, timezone
from email.message import Message
from http.client import HTTPConnection, HTTPSConnection
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import jarvis_dashboard as dashboard
import jarvis_ingress
import jarvis_tls
from jarvis_ingress import browser_site, permits
from JARVIS_CLI_AUTHENTICATION.jarvis_auth import (
    AuthenticationManager, TOTP_PERIOD_SECONDS, _hash_password, _new_totp_secret, _totp_code,
)

PASSWORD = "correct horse battery staple"
PHONE = "+15551234567"
ORIGIN = "https://jarvis.example.test:8769"


class FakeVault:
    def __init__(self, record):
        self.record = record

    def get_secret(self, name):
        return self.record

    def put_secret(self, name, value):
        self.record = value


class FakeTwilio:
    def __init__(self):
        self.codes = []

    def authentication_ready(self):
        return True

    def authentication_recipient_ready(self, number):
        return number == PHONE

    def settings(self):
        return {"enabled": True, "outbound_voice": True,
                "webhook_url": "https://jarvis.example.test",
                "location_owner_number": PHONE, "allowed_numbers": [PHONE],
                "blocked_numbers": []}

    def send_authentication_code(self, number, code, purpose):
        self.codes.append(code)


def account_record(totp_secret):
    return json.dumps({
        "version": 1, "username": "owner", "password_hash": _hash_password(PASSWORD),
        "phone_number": PHONE, "totp_secret": totp_secret,
        "totp_last_counter": -1, "recovery_code_hashes": [],
    })


def write_private(path, data, mode=0o600):
    path = Path(path)
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(descriptor, "wb") as file:
        file.write(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)
    return path


def tls_files(folder, hosts=("localhost",), addresses=("127.0.0.1",), days=30, now=None,
              origin="https://localhost:8769", name="dashboard"):
    """Write a certificate and key into folder and return (settings, certificate path)."""
    certificate_pem, key_pem = jarvis_tls.generate_self_signed(hosts, addresses, days, now=now)
    certificate = write_private(Path(folder) / f"{name}.crt", certificate_pem, 0o644)
    key = write_private(Path(folder) / f"{name}.key", key_pem, 0o600)
    return {
        "origin": origin, "bind": "127.0.0.1", "port": 8769,
        "certificate": str(certificate), "private_key": str(key),
    }, str(certificate)


class TempDirectoryCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)


class TlsConfigTests(TempDirectoryCase):
    def setUp(self):
        super().setUp()
        self.path = self.folder / "dashboard-tls.json"

    def write(self, value, mode=0o600):
        write_private(
            self.path, value if isinstance(value, (str, bytes)) else json.dumps(value), mode)

    def test_missing_file_means_https_is_not_configured(self):
        self.assertIsNone(jarvis_tls.load_config(self.path))
        with patch.object(jarvis_tls, "CONFIG_PATH", str(self.path)):
            self.assertIsNone(jarvis_tls.load_config())

    def test_a_minimal_file_gets_loopback_defaults(self):
        self.write({"origin": "https://jarvis.example.org"})
        self.assertEqual(jarvis_tls.load_config(self.path), {
            "origin": "https://jarvis.example.org", "bind": "127.0.0.1",
            "port": jarvis_tls.DEFAULT_PORT,
            "certificate": jarvis_tls.DEFAULT_CERTIFICATE,
            "private_key": jarvis_tls.DEFAULT_PRIVATE_KEY,
        })

    def test_every_setting_is_accepted_in_a_valid_file(self):
        self.write({"origin": "https://192.168.1.20:9443", "bind": "192.168.1.20",
                    "port": 9443, "certificate": "~/tls/a.crt", "private_key": "/etc/jarvis/a.key"})
        self.assertEqual(jarvis_tls.load_config(self.path), {
            "origin": "https://192.168.1.20:9443", "bind": "192.168.1.20", "port": 9443,
            "certificate": os.path.expanduser("~/tls/a.crt"), "private_key": "/etc/jarvis/a.key",
        })
        for origin in ("https://localhost", "https://jarvis", "https://a-b.example.org:65535"):
            self.write({"origin": origin})
            self.assertEqual(jarvis_tls.load_config(self.path)["origin"], origin)

    def test_unsafe_or_ambiguous_settings_are_rejected(self):
        good = {"origin": "https://jarvis.example.org"}
        bad = [
            "{", "[]", "null", '"https://jarvis.example.org"', "{}", '{"port": 8769}',
            '{"origin":"https://a.test","origin":"https://b.test"}',
            {**good, "extra": 1},
            {"origin": "http://jarvis.example.org"},
            {"origin": "https://Jarvis.example.org"},
            {"origin": "https://jarvis.example.org/"},
            {"origin": "https://jarvis.example.org/login"},
            {"origin": "https://jarvis.example.org:443"},
            {"origin": "https://jarvis.example.org:0"},
            {"origin": "https://jarvis.example.org:65536"},
            {"origin": "https://*.example.org"},
            {"origin": "https://user@jarvis.example.org"},
            {"origin": "https://jarvis.example.org:08769"},
            {"origin": "https://1.2.3"},
            {"origin": "https://999.1.1.1"},
            {"origin": "https://01.2.3.4"},
            {"origin": "https://8080"},
            {"origin": "https://-bad.example.org"},
            {"origin": "https://" + "a" * 64 + ".example.org"},
            {"origin": ""}, {"origin": None}, {"origin": ["https://a.test"]},
            {**good, "bind": "localhost"}, {**good, "bind": "::1"},
            {**good, "bind": "127.1"}, {**good, "bind": "999.1.1.1"},
            {**good, "bind": "127.000.000.001"}, {**good, "bind": 5},
            {**good, "port": 0}, {**good, "port": 65536}, {**good, "port": "8769"},
            {**good, "port": True}, {**good, "port": 1.5},
            {**good, "certificate": "relative/cert.pem"}, {**good, "certificate": ""},
            {**good, "certificate": 5}, {**good, "private_key": "a\0b"},
            {**good, "private_key": "/" + "a" * 1100},
        ]
        for contents in bad:
            with self.subTest(contents=contents):
                self.write(contents)
                with self.assertRaises(ValueError):
                    jarvis_tls.load_config(self.path)

    def test_unreadable_json_gets_a_clear_message_instead_of_a_crash(self):
        cases = {
            "not valid JSON": [
                b'{"origin":"https://a.test","note":"\xff"}',
                "[" * 3000,
                '{"origin":"https://a.test"} trailing',
                '\ufeff{"origin":"https://a.test"}',
            ],
            "Duplicate": ['{"origin":"https://a.test","origin":"https://b.test"}'],
        }
        for message, contents in cases.items():
            for value in contents:
                with self.subTest(message=message, contents=value[:40]):
                    self.write(value)
                    with self.assertRaisesRegex(ValueError, message):
                        jarvis_tls.load_config(self.path)

    def test_the_settings_file_must_be_a_small_owner_only_regular_file(self):
        self.write({"origin": "https://jarvis.example.org"}, 0o644)
        with self.assertRaises(ValueError):
            jarvis_tls.load_config(self.path)
        self.write({"origin": "https://jarvis.example.org"}, 0o640)
        with self.assertRaises(ValueError):
            jarvis_tls.load_config(self.path)
        self.write('{"origin":"https://a.test"}' + " " * 5000)
        with self.assertRaises(ValueError):
            jarvis_tls.load_config(self.path)
        target = write_private(self.folder / "real.json", '{"origin":"https://a.test"}')
        self.path.unlink()
        self.path.symlink_to(target)
        with self.assertRaises(ValueError):
            jarvis_tls.load_config(self.path)
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(ValueError):
            jarvis_tls.load_config(self.path)


class CertificateTests(TempDirectoryCase):
    def test_generated_certificate_is_a_restricted_server_certificate(self):
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID
        settings, certificate_path = tls_files(
            self.folder, ("jarvis.example.org", "jarvis"), ("192.168.1.20",), days=90)
        certificate = x509.load_pem_x509_certificate(Path(certificate_path).read_bytes())
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        self.assertEqual(san.get_values_for_type(x509.DNSName), ["jarvis.example.org", "jarvis"])
        self.assertEqual([str(item) for item in san.get_values_for_type(x509.IPAddress)],
                         ["192.168.1.20"])
        constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints)
        self.assertTrue(constraints.critical)
        self.assertFalse(constraints.value.ca)
        usage = certificate.extensions.get_extension_for_class(x509.KeyUsage).value
        self.assertTrue(usage.digital_signature)
        self.assertFalse(usage.key_cert_sign or usage.crl_sign)
        self.assertEqual(
            list(certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value),
            [ExtendedKeyUsageOID.SERVER_AUTH])
        self.assertIsInstance(certificate.public_key().curve, ec.SECP256R1)
        self.assertEqual(certificate.subject, certificate.issuer)
        lifetime = certificate.not_valid_after_utc - datetime.now(timezone.utc)
        self.assertTrue(timedelta(days=89) < lifetime <= timedelta(days=90))

    def test_fingerprint_matches_what_a_browser_or_openssl_shows(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl is not installed")
        _, certificate_path = tls_files(self.folder)
        shown = subprocess.run(
            ["openssl", "x509", "-in", certificate_path, "-noout", "-fingerprint", "-sha256"],
            capture_output=True, text=True, check=True).stdout.strip().split("=", 1)[1]
        self.assertEqual(jarvis_tls.describe_certificate(certificate_path)["sha256"], shown)

    def test_generation_rejects_bad_lifetimes_and_empty_names(self):
        for days in (0, -1, jarvis_tls.MAX_CERTIFICATE_DAYS + 1):
            with self.subTest(days=days), self.assertRaises(ValueError):
                jarvis_tls.generate_self_signed(["localhost"], [], days)
        with self.assertRaises(ValueError):
            jarvis_tls.generate_self_signed([], [], 30)

    def test_context_is_hardened(self):
        settings, _ = tls_files(self.folder)
        context = jarvis_tls.build_context(settings)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        for option in (ssl.OP_NO_COMPRESSION, ssl.OP_NO_RENEGOTIATION, ssl.OP_NO_TICKET):
            self.assertTrue(context.options & option)
        legacy = [item["name"] for item in context.get_ciphers() if item["protocol"] == "TLSv1.2"]
        self.assertTrue(legacy)
        for name in legacy:
            self.assertIn("ECDHE", name)
            self.assertTrue("GCM" in name or "CHACHA20" in name, name)

    def test_key_certificate_and_folder_permissions_are_enforced(self):
        settings, _ = tls_files(self.folder)
        key, certificate = Path(settings["private_key"]), Path(settings["certificate"])
        jarvis_tls.build_context(settings)
        for mode in (0o640, 0o604, 0o644, 0o660):
            with self.subTest(key_mode=oct(mode)):
                key.chmod(mode)
                with self.assertRaisesRegex(ValueError, "private key.*chmod 600"):
                    jarvis_tls.build_context(settings)
        key.chmod(0o600)
        for mode in (0o664, 0o646):
            with self.subTest(certificate_mode=oct(mode)):
                certificate.chmod(mode)
                with self.assertRaisesRegex(ValueError, "certificate"):
                    jarvis_tls.build_context(settings)
        certificate.chmod(0o644)
        self.folder.chmod(0o775)
        try:
            with self.assertRaisesRegex(ValueError, "folder"):
                jarvis_tls.build_context(settings)
        finally:
            self.folder.chmod(0o700)
        jarvis_tls.build_context(settings)

    def test_symlinked_missing_and_oversized_files_are_rejected(self):
        settings, _ = tls_files(self.folder)
        key = Path(settings["private_key"])
        real = self.folder / "real.key"
        key.rename(real)
        key.symlink_to(real)
        with self.assertRaises(ValueError):
            jarvis_tls.build_context(settings)
        key.unlink()
        with self.assertRaises(ValueError):
            jarvis_tls.build_context(settings)
        write_private(key, b"x" * (jarvis_tls.MAX_PEM_BYTES + 1))
        with self.assertRaises(ValueError):
            jarvis_tls.build_context(settings)

    def test_mismatched_garbage_and_encrypted_keys_fail_without_prompting(self):
        from cryptography.hazmat.primitives import serialization
        settings, _ = tls_files(self.folder)
        other, _ = tls_files(self.folder, name="other")
        original = Path(settings["private_key"]).read_bytes()
        write_private(settings["private_key"], Path(other["private_key"]).read_bytes())
        with self.assertRaisesRegex(ValueError, "could not be loaded"):
            jarvis_tls.build_context(settings)
        write_private(settings["private_key"], b"not a key")
        with self.assertRaisesRegex(ValueError, "could not be loaded"):
            jarvis_tls.build_context(settings)
        encrypted = serialization.load_pem_private_key(original, None).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"passphrase"))
        write_private(settings["private_key"], encrypted)
        with self.assertRaisesRegex(ValueError, "no passphrase"):
            jarvis_tls.build_context(settings)
        write_private(settings["private_key"], original)
        jarvis_tls.build_context(settings)

    def test_startup_warnings(self):
        settings, _ = tls_files(
            self.folder, ("jarvis.example.org",), ("127.0.0.1",), days=30,
            origin="https://jarvis.example.org:8769")
        self.assertEqual(jarvis_tls.startup_warnings(settings), [])
        lan = {**settings, "bind": "0.0.0.0"}
        self.assertIn("other devices", " ".join(jarvis_tls.startup_warnings(lan)))
        soon = datetime.now(timezone.utc) + timedelta(days=27)
        self.assertIn("expires in", " ".join(jarvis_tls.startup_warnings(settings, now=soon)))
        late = datetime.now(timezone.utc) + timedelta(days=31)
        self.assertIn("expired", " ".join(jarvis_tls.startup_warnings(settings, now=late)))
        elsewhere = {**settings, "origin": "https://other.example.org"}
        self.assertIn("does not list other.example.org",
                      " ".join(jarvis_tls.startup_warnings(elsewhere)))

    def test_origins_that_share_cookies_with_other_local_services_are_flagged(self):
        settings, _ = tls_files(
            self.folder, ("localhost", "jarvis.example.org"), ("127.0.0.1", "192.168.1.20"))
        for origin, host, flagged in (
                ("https://localhost:8769", "localhost", True),
                ("https://127.0.0.1:8769", "127.0.0.1", True),
                ("https://192.168.1.20", "192.168.1.20", True),
                ("https://jarvis.example.org:8769", None, False)):
            with self.subTest(origin=origin):
                warnings = jarvis_tls.startup_warnings({**settings, "origin": origin})
                cookie = [warning for warning in warnings if "session cookie" in warning]
                self.assertEqual(bool(cookie), flagged, warnings)
                if flagged:
                    self.assertIn(f"cookie for {host} is also sent to every other web service", cookie[0])
                    self.assertIn("whatever its port", cookie[0])
                    self.assertIn("dedicated host name", cookie[0])
                    self.assertIn("init --force --host NAME", cookie[0])
        unreadable = {**settings, "origin": "https://localhost:8769",
                      "certificate": str(self.folder / "missing.crt")}
        self.assertTrue(any("session cookie" in warning
                            for warning in jarvis_tls.startup_warnings(unreadable)))

    def test_certificate_names_are_matched_like_a_browser_would(self):
        settings, _ = tls_files(
            self.folder, ("*.example.org", "jarvis.lan"), ("192.168.1.20",))
        for origin, covered in (
                ("https://a.example.org", True), ("https://a.b.example.org", False),
                ("https://example.org", False), ("https://jarvis.lan:9443", True),
                ("https://192.168.1.20:9443", True), ("https://192.168.1.21", False),
                ("https://other.lan", False)):
            with self.subTest(origin=origin):
                warnings = jarvis_tls.startup_warnings({**settings, "origin": origin})
                unlisted = [warning for warning in warnings if "does not list" in warning]
                self.assertEqual(not unlisted, covered, warnings)


class NativeTlsIngressTests(unittest.TestCase):
    ORIGINS = {"dashboard": ORIGIN}

    @staticmethod
    def headers(host="jarvis.example.test:8769", **extra):
        headers = Message()
        if host is not None:
            headers["Host"] = host
        for name, value in extra.items():
            headers[name.replace("_", "-")] = value
        return headers

    def site(self, headers, peer="192.0.2.7", **kwargs):
        return browser_site(headers, peer, "dashboard", self.ORIGINS, native_tls=True, **kwargs)

    def test_a_direct_remote_peer_is_accepted_only_by_a_native_tls_listener(self):
        self.assertEqual(self.site(self.headers()), ("dashboard", ORIGIN))
        self.assertEqual(self.site(self.headers("JARVIS.example.test:8769")),
                         ("dashboard", ORIGIN))
        self.assertIsNone(browser_site(
            self.headers(X_Forwarded_Proto="https"), "192.0.2.7", "dashboard", self.ORIGINS))
        self.assertIsNone(browser_site(self.headers(), "127.0.0.1", "dashboard", self.ORIGINS))

    def test_host_must_match_the_configured_origin_exactly(self):
        for host in (None, "jarvis.example.test", "jarvis.example.test:9999",
                     "evil.example:8769", "localhost:8766", "127.0.0.1:8766"):
            with self.subTest(host=host):
                self.assertIsNone(self.site(self.headers(host)))
        duplicate = self.headers()
        duplicate["Host"] = "jarvis.example.test:8769"
        self.assertIsNone(self.site(duplicate))
        self.assertIsNone(browser_site(
            self.headers(), "192.0.2.7", "debug", self.ORIGINS, native_tls=True))

    def test_forwarding_headers_are_rejected(self):
        for name in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host",
                     "CF-Ray", "CF-Connecting-IP"):
            with self.subTest(header=name):
                headers = self.headers()
                headers[name] = "https"
                self.assertIsNone(self.site(headers))

    def test_native_tls_never_yields_the_full_control_local_site(self):
        origins = {"dashboard": "https://localhost:8766"}
        result = browser_site(
            self.headers("localhost:8766"), "127.0.0.1", "dashboard", origins, native_tls=True)
        self.assertEqual(result, ("dashboard", "https://localhost:8766"))
        self.assertIsNone(browser_site(
            self.headers("localhost:8766"), "127.0.0.1", "dashboard", {}, native_tls=True))

    def test_post_requires_the_exact_origin_and_get_tolerates_none(self):
        self.assertEqual(self.site(self.headers()), ("dashboard", ORIGIN))
        self.assertIsNone(self.site(self.headers(), require_origin=True))
        self.assertEqual(self.site(self.headers(Origin=ORIGIN), require_origin=True),
                         ("dashboard", ORIGIN))
        for origin in ("https://evil.example", ORIGIN + ":1", "http://jarvis.example.test:8769",
                       "null"):
            with self.subTest(origin=origin):
                self.assertIsNone(self.site(self.headers(Origin=origin)))
                self.assertIsNone(self.site(self.headers(Origin=origin), require_origin=True))

    def test_the_https_site_gets_only_the_sign_in_routes(self):
        allowed = [("GET", path) for path in ("/", "/login", "/api/auth/status", "/api/state", "/motion/")]
        allowed += [("POST", f"/api/auth/login/{step}")
                    for step in ("uid", "password", "totp", "voice", "resend-voice")]
        allowed.append(("POST", "/api/auth/logout"))
        for method, path in allowed:
            self.assertTrue(permits("dashboard", method, path), (method, path))
        denied = [("GET", path) for path in (
            "/api/terminals", "/api/settings", "/api/debug", "/api/auth/account")]
        denied += [("POST", path) for path in (
            "/api/settings", "/api/twilio/settings", "/api/telegram/settings",
            "/api/debug/terminal", "/api/faces/enroll", "/api/auth/setup/start",
            "/api/auth/setup/verify-voice", "/api/auth/security/start",
            "/api/auth/recovery/phone/start")]
        for method, path in denied:
            self.assertFalse(permits("dashboard", method, path), (method, path))


class NativeTlsServerTests(TempDirectoryCase):
    def setUp(self):
        super().setUp()
        settings, self.certificate = tls_files(self.folder)
        self.secret = _new_totp_secret()
        self.twilio = FakeTwilio()
        self.manager = AuthenticationManager(FakeVault(account_record(self.secret)), self.twilio)
        patcher = patch.object(dashboard, "_auth_manager", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = dashboard._DashboardServer(
            ("127.0.0.1", 0), dashboard._DashboardHandler, "dashboard", {},
            jarvis_tls.build_context(settings))
        self.port = self.server.server_port
        self.origin = f"https://localhost:{self.port}"
        self.server.origins["dashboard"] = self.origin
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.client = ssl.create_default_context(cafile=self.certificate)
        self.client.set_alpn_protocols(["http/1.1"])

    def stop_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, path, method="GET", payload=None, headers=None, cookie=None, context=None):
        sent = dict(headers or {})
        if method == "POST":
            sent.setdefault("Content-Type", "application/json")
            sent.setdefault("Origin", self.origin)
        if cookie:
            sent["Cookie"] = cookie
        connection = HTTPSConnection(
            "localhost", self.port, timeout=5, context=context or self.client)
        try:
            body = None if payload is None else json.dumps(payload).encode()
            connection.request(method, path, body=body, headers=sent)
            response = connection.getresponse()
            return response, response.read()
        finally:
            connection.close()

    def post_json(self, path, payload, **kwargs):
        response, body = self.request(path, "POST", payload, **kwargs)
        return response, json.loads(body)

    def sign_in(self):
        _, step = self.post_json("/api/auth/login/uid", {"uid": self.manager.startup_uid})
        challenge = step["challenge_id"]
        self.post_json("/api/auth/login/password",
                       {"challenge_id": challenge, "username": "owner", "password": PASSWORD})
        counter = int(time.time()) // TOTP_PERIOD_SECONDS
        self.post_json("/api/auth/login/totp",
                       {"challenge_id": challenge, "code": _totp_code(self.secret, counter)})
        response, _ = self.post_json(
            "/api/auth/login/voice", {"challenge_id": challenge, "code": self.twilio.codes[-1]})
        return response.getheader("Set-Cookie").split(";", 1)[0]

    def wait_for_free_slots(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.server._connection_slots._value == dashboard.MAX_DASHBOARD_CONNECTIONS:
                return True
            time.sleep(0.02)
        return False

    def test_sign_in_page_is_served_over_tls_to_the_dashboard_site(self):
        connection = HTTPSConnection("localhost", self.port, timeout=5, context=self.client)
        try:
            connection.request("GET", "/login")
            # The server answers HTTP/1.0, so http.client drops the socket in getresponse().
            version = connection.sock.version()
            protocol = connection.sock.selected_alpn_protocol()
            response = connection.getresponse()
            page = response.read().decode()
        finally:
            connection.close()
        self.assertIn(version, {"TLSv1.2", "TLSv1.3"})
        self.assertEqual(protocol, "http/1.1")
        self.assertEqual(response.status, 200)
        self.assertIn('data-site="dashboard"', page)
        self.assertIn('id="login-password-form"', page)
        self.assertNotIn("__CSP_NONCE__", page)
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
        # HSTS is host-wide, not port-wide: it would also upgrade http://localhost:8766.
        self.assertIsNone(response.getheader("Strict-Transport-Security"))

    def test_tls_1_2_clients_get_a_forward_secret_aead_cipher(self):
        context = ssl.create_default_context(cafile=self.certificate)
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        connection = HTTPSConnection("localhost", self.port, timeout=5, context=context)
        try:
            connection.request("GET", "/login")
            version = connection.sock.version()
            cipher = connection.sock.cipher()[0]
            self.assertEqual(connection.getresponse().status, 200)
        finally:
            connection.close()
        self.assertEqual(version, "TLSv1.2")
        self.assertTrue(cipher.startswith("ECDHE") and ("GCM" in cipher or "CHACHA20" in cipher))

    def test_untrusted_certificates_are_refused_by_verifying_clients(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.request("/login", context=ssl.create_default_context())

    def test_full_password_sign_in_runs_through_the_authentication_manager(self):
        _, body = self.post_json("/api/auth/login/uid", {"uid": "JV-0000-0000-0000-0000"})
        self.assertEqual(body["code"], "uid_invalid")
        response, step = self.post_json("/api/auth/login/uid", {"uid": self.manager.startup_uid})
        self.assertEqual(response.status, 200)
        challenge = step["challenge_id"]
        response, body = self.post_json(
            "/api/auth/login/password",
            {"challenge_id": challenge, "username": "owner", "password": "wrong password here"})
        self.assertEqual((response.status, body["error"]), (401, "Username or password is incorrect."))
        response, body = self.post_json(
            "/api/auth/login/password",
            {"challenge_id": challenge, "username": "OWNER", "password": PASSWORD})
        self.assertEqual((response.status, body["phone"]), (200, "••••4567"))
        counter = int(time.time()) // TOTP_PERIOD_SECONDS
        response, _ = self.post_json(
            "/api/auth/login/totp", {"challenge_id": challenge, "code": _totp_code(self.secret, counter)})
        self.assertEqual(response.status, 200)
        response, _ = self.post_json(
            "/api/auth/login/voice", {"challenge_id": challenge, "code": "000000"})
        self.assertEqual(response.status, 401)
        self.assertIsNone(response.getheader("Set-Cookie"))
        response, _ = self.post_json(
            "/api/auth/login/voice", {"challenge_id": challenge, "code": self.twilio.codes[-1]})
        self.assertEqual(response.status, 200)
        cookie = response.getheader("Set-Cookie")
        self.assertTrue(cookie.startswith("__Host-jarvis_session="))
        for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/", "Max-Age=28800"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Domain", cookie)

    def test_vault_failures_are_logged_for_the_owner_and_never_sent_to_the_browser(self):
        class LockedVault:
            def get_secret(self, name):
                raise RuntimeError("The vault is locked; unlock it at JARVIS startup first.")

        healthy_vault = self.manager.vault
        self.manager.vault = LockedVault()
        with contextlib.redirect_stdout(io.StringIO()) as log:
            response, body = self.post_json("/api/auth/login/uid", {"uid": self.manager.startup_uid})
        self.assertEqual(response.status, 503)
        self.assertEqual(body, {
            "error": "JARVIS could not complete that request. See the JARVIS terminal for details."})
        self.assertIn("The vault is locked", log.getvalue())
        self.manager.vault = healthy_vault
        response, _ = self.post_json("/api/auth/login/uid", {"uid": self.manager.startup_uid})
        self.assertEqual(response.status, 200)

    def test_session_cookie_unlocks_state_and_logout_revokes_it(self):
        self.assertEqual(self.request("/api/state")[0].status, 401)
        cookie = self.sign_in()
        response, body = self.request("/api/state", cookie=cookie)
        self.assertEqual(response.status, 200)
        self.assertIn("tools", json.loads(body))
        self.assertNotIn("settings", json.loads(body))
        response, body = self.post_json("/api/auth/logout", {}, cookie=cookie)
        self.assertEqual(response.status, 200)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))
        self.assertEqual(self.request("/api/state", cookie=cookie)[0].status, 401)

    def test_an_authenticated_session_still_gets_only_the_sign_in_routes(self):
        cookie = self.sign_in()
        for path in ("/api/terminals", "/api/settings", "/api/debug", "/api/auth/account"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, cookie=cookie)[0].status, 404)
        for path in ("/api/settings", "/api/twilio/settings", "/api/debug/terminal",
                     "/api/faces/enroll", "/api/auth/setup/start", "/api/auth/security/start",
                     "/api/auth/recovery/phone/start"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, "POST", {}, cookie=cookie)[0].status, 404)

    def test_host_origin_and_forwarding_checks_still_apply(self):
        for headers in ({"Host": f"127.0.0.1:{self.port}"}, {"Host": "evil.example"},
                        {"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-Proto": "https"},
                        {"X-Forwarded-Host": "jarvis.example.test"}, {"CF-Connecting-IP": "203.0.113.9"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/login", headers=headers)[0].status, 403)
        self.assertEqual(
            self.request("/api/auth/login/uid", "POST", {}, headers={"Origin": "https://evil.example"})[0].status,
            403)
        connection = HTTPSConnection("localhost", self.port, timeout=5, context=self.client)
        try:
            connection.putrequest("POST", "/api/auth/login/uid")
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", "2")
            connection.endheaders(b"{}")
            self.assertEqual(connection.getresponse().status, 403)
        finally:
            connection.close()

    def test_session_cookies_do_not_work_on_a_tunnel_listener(self):
        cookie = self.sign_in()
        self.assertEqual(self.request("/api/state", cookie=cookie)[0].status, 200)
        origins = {"dashboard": "https://dashboard.example.test"}
        tunnel = dashboard._DashboardServer(
            ("127.0.0.1", 0), dashboard._DashboardHandler, "dashboard", origins)
        thread = threading.Thread(target=tunnel.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", tunnel.server_port, timeout=5)
            connection.request("GET", "/api/state", headers={
                "Host": "dashboard.example.test", "X-Forwarded-Proto": "https", "Cookie": cookie})
            self.assertEqual(connection.getresponse().status, 401)
            connection.close()
        finally:
            tunnel.shutdown()
            thread.join()
            tunnel.server_close()

    def test_plain_http_and_garbage_are_dropped_and_the_listener_survives(self):
        for probe in (f"GET /login HTTP/1.1\r\nHost: localhost:{self.port}\r\n\r\n".encode(),
                      b"\x16\x03\x01\x00\x05garbage", b"\x00" * 64):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as raw:
                raw.sendall(probe)
                try:
                    data = raw.recv(4096)
                except OSError:
                    data = b""
            self.assertFalse(data.startswith(b"HTTP/"), probe)
        self.assertEqual(self.request("/login")[0].status, 200)
        self.assertTrue(self.wait_for_free_slots())

    def test_stalled_handshakes_neither_block_others_nor_keep_their_slot(self):
        with patch.object(dashboard, "TLS_HANDSHAKE_TIMEOUT_SECONDS", 2):
            stalled = [socket.create_connection(("127.0.0.1", self.port), timeout=5)
                       for _ in range(3)]
            try:
                started = time.monotonic()
                self.assertEqual(self.request("/login")[0].status, 200)
                # Serial handshakes would have made this wait for every stalled client.
                self.assertLess(time.monotonic() - started, 1.5)
                for connection in stalled:
                    connection.settimeout(5)
                    try:
                        self.assertEqual(connection.recv(1), b"")
                    except ConnectionError:
                        pass
            finally:
                for connection in stalled:
                    connection.close()
            self.assertTrue(self.wait_for_free_slots())

    def test_a_trickled_handshake_gets_an_overall_deadline(self):
        with patch.object(dashboard, "TLS_HANDSHAKE_TIMEOUT_SECONDS", 2):
            started = time.monotonic()
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as raw:
                # A handshake record header promising 16 KB, then one byte every half second.
                raw.sendall(b"\x16\x03\x01\x40\x00")
                raw.settimeout(0.5)
                while time.monotonic() - started < 6:
                    try:
                        raw.sendall(b"\x01")
                        if raw.recv(1) == b"":
                            break
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                else:
                    self.fail("the server never ended the trickled handshake")
            self.assertLess(time.monotonic() - started, 4.5)
        self.assertTrue(self.wait_for_free_slots())

    def test_responses_end_with_a_clean_tls_close(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as raw:
            with self.client.wrap_socket(
                    raw, server_hostname="localhost", suppress_ragged_eofs=False) as tls:
                tls.sendall(f"GET /login HTTP/1.0\r\nHost: localhost:{self.port}\r\n\r\n".encode())
                data = b""
                while chunk := tls.recv(65536):
                    data += chunk
        self.assertTrue(data.startswith(b"HTTP/1.0 200"))

    def test_streamed_camera_frames_work_over_tls(self):
        cookie = self.sign_in()
        with patch.object(dashboard, "HTTPConnection") as upstream:
            camera = upstream.return_value.getresponse.return_value
            camera.status = 200
            camera.getheader.return_value = "multipart/x-mixed-replace; boundary=Frame"
            camera.read1.side_effect = [b"test-frame", b""]
            response, body = self.request("/motion/", cookie=cookie)
        self.assertEqual((response.status, body), (200, b"test-frame"))
        upstream.assert_called_once_with("127.0.0.1", 8081, timeout=5)

    @contextlib.contextmanager
    def full_listener(self, server):
        taken = 0
        try:
            while server._connection_slots.acquire(blocking=False):
                taken += 1
            self.assertEqual(taken, dashboard.MAX_DASHBOARD_CONNECTIONS)
            yield
        finally:
            for _ in range(taken):
                server._connection_slots.release()

    def test_a_full_tls_listener_disconnects_new_clients_without_writing_plaintext(self):
        with self.full_listener(self.server):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as raw:
                try:
                    data = raw.recv(4096)
                except ConnectionError:
                    data = b""
            self.assertEqual(data, b"")
        self.assertEqual(self.request("/login")[0].status, 200)
        self.assertTrue(self.wait_for_free_slots())

    def test_a_full_plain_listener_still_answers_503(self):
        server = dashboard._DashboardServer(
            ("127.0.0.1", 0), dashboard._DashboardHandler, "dashboard", {})
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            with self.full_listener(server):
                with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as raw:
                    data = raw.recv(4096)
            self.assertTrue(data.startswith(b"HTTP/1.1 503"))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_binding_does_not_reverse_resolve_the_address(self):
        with patch("socket.getfqdn", side_effect=AssertionError("reverse DNS lookup")):
            server = dashboard._DashboardServer(
                ("127.0.0.1", 0), dashboard._DashboardHandler, "dashboard", {})
        try:
            self.assertEqual(server.server_name, "127.0.0.1")
            self.assertEqual(server.server_port, server.socket.getsockname()[1])
            self.assertFalse(server.native_tls)
        finally:
            server.server_close()


class StartDashboardTlsTests(TempDirectoryCase):
    def setUp(self):
        super().setUp()
        for patcher in (patch.object(jarvis_ingress, "PORTS", {"dashboard": 0}),
                        patch.object(jarvis_ingress, "load_origins", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(dashboard.stop_dashboard)
        self.settings, self.certificate = tls_files(self.folder)
        self.settings["port"] = 0

    def start(self, settings):
        output = io.StringIO()
        with patch.object(jarvis_tls, "load_config", return_value=settings), \
                contextlib.redirect_stdout(output):
            dashboard.start_dashboard(open_browser=False)
        return output.getvalue()

    def test_no_tls_settings_leave_the_listeners_unchanged(self):
        output = self.start(None)
        self.assertEqual([server.native_tls for server in dashboard._servers], [False])
        self.assertNotIn("HTTPS", output)

    def test_configured_tls_adds_one_restricted_https_listener(self):
        output = self.start(self.settings)
        servers = dashboard._servers
        self.assertEqual([server.native_tls for server in servers], [False, True])
        secure = servers[1]
        self.assertEqual((secure.role, secure.server_address[0]), ("dashboard", "127.0.0.1"))
        self.assertIn("HTTPS sign-in: https://localhost:8769/", output)
        self.assertIn("[dashboard] Warning: the session cookie for localhost is also sent", output)
        secure.origins["dashboard"] = f"https://localhost:{secure.server_port}"
        connection = HTTPSConnection(
            "localhost", secure.server_port, timeout=5,
            context=ssl.create_default_context(cafile=self.certificate))
        try:
            connection.request("GET", "/login")
            self.assertEqual(connection.getresponse().status, 200)
        finally:
            connection.close()
        plain = HTTPConnection("127.0.0.1", servers[0].server_port, timeout=5)
        try:
            plain.request("GET", "/login", headers={"Host": f"localhost:{dashboard.PORT}"})
            response = plain.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b'data-site="local"', response.read())
        finally:
            plain.close()

    def test_a_dedicated_host_name_starts_without_the_shared_cookie_warning(self):
        settings, _ = tls_files(
            self.folder, ("jarvis.example.org",), (), origin="https://jarvis.example.org:8769")
        settings["port"] = 0
        output = self.start(settings)
        self.assertIn("HTTPS sign-in: https://jarvis.example.org:8769/", output)
        self.assertNotIn("session cookie", output)

    def test_tunnel_origins_stay_linked_but_the_dashboard_origin_is_the_https_one(self):
        tunnels = {"account": "https://account.example.test", "dashboard": "https://t.example.test"}
        with patch.object(jarvis_ingress, "load_origins", return_value=tunnels):
            self.start(self.settings)
        secure = dashboard._servers[-1]
        self.assertEqual(secure.origins["dashboard"], self.settings["origin"])
        self.assertEqual(secure.origins["account"], "https://account.example.test")
        self.assertEqual(tunnels["dashboard"], "https://t.example.test")

    def test_the_https_origin_may_not_reuse_a_tunnel_origin(self):
        self.settings["origin"] = "https://jarvis.example.test"
        for role in ("dashboard", "account", "debug"):
            with self.subTest(role=role), \
                    patch.object(jarvis_ingress, "load_origins",
                                 return_value={role: self.settings["origin"]}), \
                    patch.object(dashboard, "_DashboardServer") as server_class, \
                    self.assertRaisesRegex(RuntimeError, "must differ"):
                self.start(self.settings)
            server_class.assert_not_called()
            self.assertEqual(dashboard._servers, [])

    def test_a_bad_certificate_stops_everything_before_any_port_is_bound(self):
        Path(self.settings["private_key"]).chmod(0o644)
        with patch.object(dashboard, "_DashboardServer") as server_class, \
                self.assertRaisesRegex(RuntimeError, "Could not start the dashboard listeners"):
            self.start(self.settings)
        server_class.assert_not_called()
        self.assertEqual(dashboard._servers, [])

    def test_a_busy_https_port_stops_everything_and_closes_the_other_listeners(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            self.settings["port"] = busy.getsockname()[1]
            with self.assertRaisesRegex(RuntimeError, "Could not start the dashboard listeners"):
                self.start(self.settings)
        self.assertEqual(dashboard._servers, [])
        self.settings["port"] = 0
        self.start(self.settings)
        self.assertEqual(len(dashboard._servers), 2)


class TlsCommandTests(TempDirectoryCase):
    def setUp(self):
        super().setUp()
        for name, value in (
                ("CONFIG_PATH", str(self.folder / "config" / "dashboard-tls.json")),
                ("DEFAULT_CERTIFICATE", str(self.folder / "config" / "tls" / "dashboard.crt")),
                ("DEFAULT_PRIVATE_KEY", str(self.folder / "config" / "tls" / "dashboard.key"))):
            patcher = patch.object(jarvis_tls, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = jarvis_tls.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def digest(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def test_init_writes_private_material_with_strict_permissions_and_valid_settings(self):
        code, out, err = self.run_main(
            "init", "--host", "jarvis.example.org", "--ip", "192.168.1.20",
            "--port", "9443", "--bind", "192.168.1.20", "--days", "30")
        self.assertEqual((code, err), (0, ""))
        for path, mode in ((jarvis_tls.CONFIG_PATH, 0o600), (jarvis_tls.DEFAULT_PRIVATE_KEY, 0o600),
                           (jarvis_tls.DEFAULT_CERTIFICATE, 0o644)):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode, path)
        self.assertEqual(stat.S_IMODE(os.stat(Path(jarvis_tls.DEFAULT_PRIVATE_KEY).parent).st_mode), 0o700)
        settings = jarvis_tls.load_config()
        self.assertEqual((settings["origin"], settings["bind"], settings["port"]),
                         ("https://jarvis.example.org:9443", "192.168.1.20", 9443))
        jarvis_tls.build_context(settings)
        self.assertNotIn("PRIVATE KEY", out)
        self.assertIn(jarvis_tls.describe_certificate(jarvis_tls.DEFAULT_CERTIFICATE)["sha256"], out)
        self.assertEqual(self.run_main("status")[0], 0)
        self.assertIn("Origin: https://jarvis.example.org:9443", self.run_main("status")[1])

    def test_defaults_are_local_only_and_include_localhost(self):
        self.assertEqual(self.run_main("init")[0], 0)
        settings = jarvis_tls.load_config()
        self.assertEqual((settings["origin"], settings["bind"]), (f"https://localhost:{jarvis_tls.DEFAULT_PORT}", "127.0.0.1"))
        info = jarvis_tls.describe_certificate(settings["certificate"])
        self.assertEqual((info["dns_names"], info["ip_addresses"]), (["localhost"], ["127.0.0.1"]))
        self.assertNotIn('"bind"', Path(jarvis_tls.CONFIG_PATH).read_text())

    def test_init_and_status_flag_origins_that_share_cookies_with_other_local_services(self):
        code, out, err = self.run_main("init")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Warning: the session cookie for localhost is also sent", out)
        self.assertIn("init --force --host NAME", out)
        self.assertIn("Warning: the session cookie for localhost", self.run_main("status")[1])
        code, out, _ = self.run_main("init", "--force", "--ip", "192.168.1.20")
        self.assertEqual(code, 0)
        self.assertIn("Warning: the session cookie for 192.168.1.20", out)
        code, out, _ = self.run_main("init", "--force", "--host", "jarvis.example.org")
        self.assertEqual(code, 0)
        self.assertNotIn("Warning", out)
        self.assertNotIn("Warning", self.run_main("status")[1])

    def test_host_names_are_normalized_to_lowercase(self):
        self.assertEqual(self.run_main("init", "--host", "Jarvis.Example.ORG")[0], 0)
        settings = jarvis_tls.load_config()
        self.assertEqual(settings["origin"], f"https://jarvis.example.org:{jarvis_tls.DEFAULT_PORT}")
        self.assertEqual(jarvis_tls.describe_certificate(settings["certificate"])["dns_names"],
                         ["jarvis.example.org"])

    def test_port_443_is_written_without_a_port(self):
        self.assertEqual(self.run_main("init", "--host", "jarvis.example.org", "--port", "443")[0], 0)
        self.assertEqual(jarvis_tls.load_config()["origin"], "https://jarvis.example.org")

    def test_existing_files_are_never_replaced_without_force(self):
        self.assertEqual(self.run_main("init")[0], 0)
        before = [self.digest(path) for path in (
            jarvis_tls.CONFIG_PATH, jarvis_tls.DEFAULT_CERTIFICATE, jarvis_tls.DEFAULT_PRIVATE_KEY)]
        code, _, err = self.run_main("init", "--host", "other.example.org")
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        self.assertEqual(before, [self.digest(path) for path in (
            jarvis_tls.CONFIG_PATH, jarvis_tls.DEFAULT_CERTIFICATE, jarvis_tls.DEFAULT_PRIVATE_KEY)])
        self.assertEqual(self.run_main("init", "--host", "other.example.org", "--force")[0], 0)
        self.assertNotEqual(before[2], self.digest(jarvis_tls.DEFAULT_PRIVATE_KEY))
        self.assertEqual(jarvis_tls.load_config()["origin"], f"https://other.example.org:{jarvis_tls.DEFAULT_PORT}")
        self.assertEqual(stat.S_IMODE(os.stat(jarvis_tls.DEFAULT_PRIVATE_KEY).st_mode), 0o600)
        leftovers = [path for path in Path(jarvis_tls.DEFAULT_PRIVATE_KEY).parent.iterdir()
                     if path.suffix == ".tmp"]
        self.assertEqual(leftovers, [])

    def test_invalid_arguments_fail_without_writing_anything(self):
        for argv in (("--host", "Bad_Name"), ("--host", "*.example.org"), ("--ip", "300.1.1.1"),
                     ("--ip", "::1"), ("--days", "0"), ("--days", "9999"), ("--port", "0"),
                     ("--port", "70000"), ("--bind", "localhost"), ("--bind", "::1")):
            with self.subTest(argv=argv):
                code, _, err = self.run_main("init", *argv)
                self.assertEqual(code, 1)
                self.assertTrue(err.startswith("jarvis_tls:"))
        self.assertFalse(os.path.lexists(jarvis_tls.CONFIG_PATH))
        self.assertFalse(os.path.lexists(jarvis_tls.DEFAULT_PRIVATE_KEY))

    def test_init_without_the_cryptography_package_explains_the_fix_and_writes_nothing(self):
        with patch.dict("sys.modules", {"cryptography": None}):
            code, _, err = self.run_main("init")
        self.assertEqual(code, 1)
        self.assertIn("requirements-vault.txt", err)
        self.assertNotIn("Traceback", err)
        self.assertFalse(os.path.lexists(jarvis_tls.CONFIG_PATH))
        self.assertFalse(os.path.lexists(jarvis_tls.DEFAULT_PRIVATE_KEY))

    def test_status_still_validates_the_setup_without_the_cryptography_package(self):
        self.assertEqual(self.run_main("init")[0], 0)
        with patch.dict("sys.modules", {"cryptography": None}):
            code, out, err = self.run_main("status")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("requirements-vault.txt", out)
        self.assertIn("Origin: https://localhost", out)

    def test_status_reports_missing_and_broken_setups(self):
        code, out, _ = self.run_main("status")
        self.assertEqual(code, 0)
        self.assertIn("not configured", out)
        self.assertEqual(self.run_main("init")[0], 0)
        os.chmod(jarvis_tls.DEFAULT_PRIVATE_KEY, 0o644)
        code, _, err = self.run_main("status")
        self.assertEqual(code, 1)
        self.assertIn("private key", err)


if __name__ == "__main__":
    unittest.main()
