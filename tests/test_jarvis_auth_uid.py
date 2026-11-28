from contextlib import contextmanager
from http.client import HTTPConnection
import json
import re
import threading
import time
import unittest
from unittest.mock import Mock, patch

import jarvis_dashboard as dashboard
from jarvis_ingress import permits
from JARVIS_CLI_AUTHENTICATION.jarvis_auth import (
    ACCOUNT_SECRET_NAME, AuthenticationError, AuthenticationManager, UID_RE,
    TOTP_PERIOD_SECONDS, _hash_password, _new_totp_secret, _new_uid,
    _normalize_uid, _totp_code,
)

PASSWORD = "correct horse battery staple"
PHONE = "+15551234567"
ORIGIN = "https://dashboard.example.test"


class FakeVault:
    def __init__(self, record=None):
        self.record = record
        self.reads = 0

    def get_secret(self, name):
        assert name == ACCOUNT_SECRET_NAME
        self.reads += 1
        return self.record

    def put_secret(self, name, value):
        assert name == ACCOUNT_SECRET_NAME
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


def legacy_record(totp_secret=None, **overrides):
    account = {
        "version": 1, "username": "owner", "password_hash": _hash_password(PASSWORD),
        "phone_number": PHONE, "totp_secret": totp_secret or _new_totp_secret(),
        "totp_last_counter": -1, "recovery_code_hashes": [],
    }
    account.update(overrides)
    return json.dumps(account)


def current_totp(secret):
    return _totp_code(secret, int(time.time()) // TOTP_PERIOD_SECONDS)


class UidFormatTests(unittest.TestCase):
    def test_generated_uids_match_the_format_and_differ(self):
        uids = {_new_uid() for _ in range(50)}
        self.assertEqual(len(uids), 50)
        for uid in uids:
            self.assertRegex(uid, UID_RE)
            self.assertEqual(_normalize_uid(uid), uid)

    def test_typed_uids_are_normalized(self):
        self.assertEqual(_normalize_uid(" jv-7k2f 9qxm-3tda-8whc "), "JV-7K2F-9QXM-3TDA-8WHC")
        self.assertEqual(_normalize_uid("jv7k2f9qxm3tda8whc"), "JV-7K2F-9QXM-3TDA-8WHC")

    def test_malformed_uids_are_rejected(self):
        for value in (None, 7, "", "JV", "XX-7K2F-9QXM-3TDA-8WHC", "JV-7K2F-9QXM-3TDA",
                      "JV-7K2F-9QXM-3TDA-8WHCC", "JV-7K2I-9QXM-3TDA-8WHC",
                      "JV-7K2F-9QXM-3TDA-8WH\u00c7", "JV-" + "A" * 100):
            with self.subTest(value=value):
                self.assertIsNone(_normalize_uid(value))


class UidAccountTests(unittest.TestCase):
    def test_existing_accounts_receive_a_persistent_uid(self):
        vault = FakeVault(legacy_record())
        manager = AuthenticationManager(vault, FakeTwilio())
        uid = manager.startup_uid
        self.assertRegex(uid, UID_RE)
        self.assertEqual(json.loads(vault.record)["uid"], uid)
        self.assertEqual(AuthenticationManager(vault, FakeTwilio()).startup_uid, uid)
        self.assertEqual(manager.account_status()["uid"], uid)

    def test_account_records_with_a_malformed_uid_are_rejected(self):
        for uid in ("JV-1234", 5, "jv-7k2f-9qxm-3tda-8whc"):
            with self.subTest(uid=uid):
                with self.assertRaises(RuntimeError):
                    AuthenticationManager(FakeVault(legacy_record(uid=uid)), FakeTwilio())

    def test_public_status_reports_uid_without_reading_the_vault(self):
        vault = FakeVault(legacy_record())
        manager = AuthenticationManager(vault, FakeTwilio())
        vault.reads = 0
        status = manager.public_status()
        self.assertTrue(status["uid_required"])
        self.assertFalse(status["setup_required"])
        self.assertEqual(vault.reads, 0)

    def test_setup_issues_a_uid_with_the_recovery_codes(self):
        vault, twilio = FakeVault(), FakeTwilio()
        manager = AuthenticationManager(vault, twilio)
        self.assertFalse(manager.public_status()["uid_required"])
        self.assertIsNone(manager.startup_uid)
        started = manager.begin_setup(manager.bootstrap_token, "Owner", PASSWORD)
        secret = manager.verify_setup_voice(started["challenge_id"], twilio.codes[-1])["secret"]
        result = manager.verify_setup_totp(started["challenge_id"], current_totp(secret))
        self.assertRegex(result["uid"], UID_RE)
        self.assertEqual(json.loads(vault.record)["uid"], result["uid"])
        self.assertEqual(manager.startup_uid, result["uid"])
        self.assertTrue(manager.is_authenticated(result["session_token"]))


class UidLoginTests(unittest.TestCase):
    def setUp(self):
        self.secret = _new_totp_secret()
        self.twilio = FakeTwilio()
        self.manager = AuthenticationManager(
            FakeVault(legacy_record(self.secret)), self.twilio)
        self.uid = self.manager.startup_uid

    def test_full_sign_in_starts_with_the_uid(self):
        challenge = self.manager.begin_login_uid(self.uid.lower())["challenge_id"]
        step = self.manager.begin_login("OWNER", PASSWORD, challenge)
        self.assertEqual(step["challenge_id"], challenge)
        self.manager.verify_login_totp(challenge, current_totp(self.secret))
        session = self.manager.verify_login_voice(challenge, self.twilio.codes[-1])
        self.assertTrue(self.manager.is_authenticated(session["session_token"]))

    def test_saved_keepass_edits_apply_at_login_and_preserve_mfa(self):
        provider = Mock()
        manager = AuthenticationManager(self.manager.vault, self.twilio, credentials=provider)
        provider.read_credentials.return_value = ("Before", b"first example password")
        first = manager.begin_login_uid(self.uid)["challenge_id"]
        manager.begin_login("before", "first example password", first)
        provider.read_credentials.return_value = ("After", b"updated example password")
        challenge = manager.begin_login_uid(self.uid)["challenge_id"]
        for name, password in (("before", "first example password"), ("owner", PASSWORD)):
            with self.assertRaises(AuthenticationError):
                manager.begin_login(name, password, challenge)
        manager.begin_login("AFTER", "updated example password", challenge)
        manager.verify_login_totp(challenge, current_totp(self.secret))
        result = manager.verify_login_voice(challenge, self.twilio.codes[-1])
        self.assertTrue(manager.is_authenticated(result["session_token"]))
        provider.read_credentials.side_effect = RuntimeError("KeePassXC is locked")
        challenge = manager.begin_login_uid(self.uid)["challenge_id"]
        with self.assertRaises(RuntimeError):
            manager.begin_login("after", "updated example password", challenge)

    def test_password_step_requires_a_uid_challenge(self):
        for challenge in (None, "", "x" * 43, "A" * 43):
            with self.subTest(challenge=challenge):
                with self.assertRaises(AuthenticationError) as caught:
                    self.manager.begin_login("owner", PASSWORD, challenge)
                self.assertEqual(caught.exception.code, "uid_required")
                self.assertEqual(caught.exception.status, 401)

    def test_wrong_uid_is_rejected_and_rate_limited(self):
        for _ in range(5):
            with self.assertRaises(AuthenticationError) as caught:
                self.manager.begin_login_uid(_new_uid())
            self.assertEqual((caught.exception.status, caught.exception.code), (401, "uid_invalid"))
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login_uid(self.uid)
        self.assertEqual((caught.exception.status, caught.exception.code), (429, "login_rate_limited"))

    def test_uid_window_expires_and_leaves_other_peers_and_factors_available(self):
        with patch("time.monotonic", return_value=100):
            for _ in range(5):
                with self.assertRaises(AuthenticationError):
                    self.manager.begin_login_uid("wrong", local=False, source="peer1")
            with self.assertRaises(AuthenticationError) as caught:
                self.manager.begin_login_uid(self.uid, local=False, source="peer1")
            self.assertEqual(caught.exception.status, 429)
            challenge = self.manager.begin_login_uid(self.uid, local=False, source="peer2")
            self.manager.begin_login("owner", PASSWORD, challenge["challenge_id"], local=False)
        with patch("time.monotonic", return_value=100 + 15 * 60):
            self.assertIn("challenge_id", self.manager.begin_login_uid(self.uid, local=False, source="peer1"))

    def test_full_public_uid_table_preserves_local_access_and_reclaims_expired_entries(self):
        with patch("JARVIS_CLI_AUTHENTICATION.jarvis_auth.MAX_UID_SOURCES", 1):
            with patch("time.monotonic", return_value=100):
                with self.assertRaises(AuthenticationError):
                    self.manager.begin_login_uid("wrong", local=False, source="first")
                with self.assertRaises(AuthenticationError) as caught:
                    self.manager.begin_login_uid(self.uid, local=False, source="second")
                self.assertEqual(caught.exception.status, 429)
                self.assertIn("challenge_id", self.manager.begin_login_uid(self.uid))
            with patch("time.monotonic", return_value=100 + 15 * 60):
                self.assertIn("challenge_id", self.manager.begin_login_uid(
                    self.uid, local=False, source="second"))

    def test_public_factor_failures_leave_local_login_available(self):
        challenge = self.manager.begin_login_uid(self.uid, local=False)["challenge_id"]
        for _ in range(5):
            with self.assertRaises(AuthenticationError):
                self.manager.begin_login("owner", "wrong", challenge, local=False)
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login_uid(self.uid, local=False, source="other peer")
        self.assertEqual(caught.exception.status, 429)
        challenge = self.manager.begin_login_uid(self.uid)["challenge_id"]
        self.manager.begin_login("owner", PASSWORD, challenge)
        self.manager.verify_login_totp(challenge, current_totp(self.secret))
        self.manager.verify_login_voice(challenge, self.twilio.codes[-1])
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login_uid(self.uid, local=False)
        self.assertEqual(caught.exception.status, 429)

    def test_malformed_uid_input_counts_as_a_failure(self):
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login_uid({"uid": self.uid})
        self.assertEqual(caught.exception.code, "uid_invalid")

    def test_uid_challenge_cannot_skip_the_password_step(self):
        challenge = self.manager.begin_login_uid(self.uid)["challenge_id"]
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.verify_login_totp(challenge, current_totp(self.secret))
        self.assertEqual(caught.exception.status, 401)
        with self.assertRaises(AuthenticationError):
            self.manager.begin_login("owner", PASSWORD, challenge)

    def test_challenge_is_consumed_after_repeated_wrong_passwords(self):
        challenge = self.manager.begin_login_uid(self.uid)["challenge_id"]
        for _ in range(4):
            with self.assertRaises(AuthenticationError) as caught:
                self.manager.begin_login("owner", "wrong password here", challenge)
            self.assertIsNone(caught.exception.code)
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login("owner", "wrong password here", challenge)
        self.assertEqual(caught.exception.code, "uid_required")

    def test_password_challenge_is_single_use(self):
        challenge = self.manager.begin_login_uid(self.uid)["challenge_id"]
        self.manager.begin_login("owner", PASSWORD, challenge)
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login("owner", PASSWORD, challenge)
        self.assertEqual(caught.exception.code, "uid_required")

    def test_uid_challenges_are_capped(self):
        for _ in range(10):
            self.manager.begin_login_uid(self.uid)
        with self.assertRaises(AuthenticationError) as caught:
            self.manager.begin_login_uid(self.uid)
        self.assertEqual(caught.exception.status, 429)


class UidRouteTests(unittest.TestCase):
    def test_uid_step_is_an_unauthenticated_login_route_on_every_listener(self):
        for site in ("local", "dashboard", "account", "debug"):
            self.assertTrue(permits(site, "POST", "/api/auth/login/uid"), site)
            if site != "local":
                self.assertFalse(permits(site, "GET", "/api/auth/login/uid"), site)

    @staticmethod
    @contextmanager
    def server():
        origins = {name: f"https://{name}.example.test" for name in ("dashboard", "account", "debug")}
        server = dashboard._DashboardServer(
            ("127.0.0.1", 0), dashboard._DashboardHandler, "dashboard", origins)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    @staticmethod
    def post(port, path, payload, *, local=False):
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            origin = "http://localhost:8766" if local else ORIGIN
            headers = {"Host": origin.split("://")[1], "Origin": origin,
                       "Content-Type": "application/json"}
            if not local:
                headers["X-Forwarded-Proto"] = "https"
            connection.request("POST", path, body=json.dumps(payload).encode(), headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_http_sign_in_requires_the_uid_before_the_password(self):
        manager = AuthenticationManager(FakeVault(legacy_record()), FakeTwilio())
        with self.server() as port, patch.object(dashboard, "_auth_manager", manager):
            status, body = self.post(
                port, "/api/auth/login/password",
                {"username": "owner", "password": PASSWORD})
            self.assertEqual((status, body["code"]), (401, "uid_required"))
            status, body = self.post(port, "/api/auth/login/uid", {"uid": _new_uid()})
            self.assertEqual((status, body["code"]), (401, "uid_invalid"))
            status, body = self.post(port, "/api/auth/login/uid", {"uid": manager.startup_uid})
            self.assertEqual(status, 200)
            self.assertRegex(body["challenge_id"], r"^[A-Za-z0-9_-]{43}$")
            status, body = self.post(
                port, "/api/auth/login/password",
                {"challenge_id": body["challenge_id"], "username": "owner", "password": PASSWORD})
            self.assertEqual(status, 200)
            self.assertEqual(body["phone"], "••••" + PHONE[-4:])

    def test_public_uid_failures_leave_direct_local_login_available(self):
        manager = AuthenticationManager(FakeVault(legacy_record()), FakeTwilio())
        path = "/api/auth/login/uid"
        with self.server() as port, patch.object(dashboard, "_auth_manager", manager):
            for _ in range(5):
                self.assertEqual(self.post(port, path, {"uid": "invalid", "local": True})[0], 401)
            uid = {"uid": manager.startup_uid}
            self.assertEqual(self.post(port, path, uid)[0], 429)
            status, step = self.post(port, path, uid, local=True)
            self.assertEqual(status, 200)
            credentials = {"challenge_id": step["challenge_id"], "username": "owner",
                           "password": PASSWORD}
            self.assertEqual(self.post(port, "/api/auth/login/password", credentials, local=True)[0], 200)

    def test_sign_in_page_asks_for_the_uid_first(self):
        page = dashboard._AUTH_PAGE.decode("utf-8")
        self.assertLess(page.index('id="login-uid-form"'), page.index('id="login-password-form"'))
        self.assertIn('<form id="login-password-form" hidden>', page)
        self.assertTrue(re.search(r"/api/auth/login/uid", page))


if __name__ == "__main__":
    unittest.main()
