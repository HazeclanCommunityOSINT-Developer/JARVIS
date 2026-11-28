from contextlib import contextmanager, redirect_stdout
from email.message import Message
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from JARVIS_CLI_AUTHENTICATION.jarvis_auth import AuthenticationError
import jarvis_dashboard as dashboard
from jarvis_ingress import browser_site, load_origins


ORIGINS = {name: f"https://{name}.example.test" for name in ("dashboard", "account", "debug")}


@contextmanager
def listener(role):
    server = dashboard._DashboardServer(("127.0.0.1", 0), dashboard._DashboardHandler, role, ORIGINS)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def request(port, role, path, method="GET", cookie=None):
    origin = ORIGINS[role]
    headers = {"Host": origin.removeprefix("https://"), "X-Forwarded-Proto": "https"}
    if cookie:
        headers["Cookie"] = cookie
    body = None
    if method == "POST":
        headers.update({"Content-Type": "application/json", "Origin": origin})
        body = b"{}"
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheaders(), response.read()
    finally:
        connection.close()


class TunnelRoutesTests(unittest.TestCase):
    def test_forwarded_local_hosts_and_ambiguous_origins_are_rejected(self):
        headers = Message()
        headers["Host"] = "localhost:8766"
        headers["X-Forwarded-Proto"] = "https"
        self.assertIsNone(browser_site(headers, "127.0.0.1", "dashboard", ORIGINS))
        headers.replace_header("Host", "debug.example.test")
        self.assertIsNone(browser_site(headers, "127.0.0.1", "dashboard", ORIGINS))
        self.assertIsNone(browser_site(headers, "192.0.2.1", "debug", ORIGINS))
        self.assertIsNone(browser_site(headers, "127.0.0.1", "debug", ORIGINS, True))
        headers["Origin"] = ORIGINS["debug"]
        self.assertEqual(browser_site(headers, "127.0.0.1", "debug", ORIGINS, True),
                         ("debug", ORIGINS["debug"]))
        headers["Origin"] = ORIGINS["debug"]
        self.assertIsNone(browser_site(headers, "127.0.0.1", "debug", ORIGINS, True))
        del headers["Origin"]
        headers.replace_header("X-Forwarded-Proto", "http")
        self.assertIsNone(browser_site(headers, "127.0.0.1", "debug", ORIGINS))

    def test_origin_configuration_is_opt_in_and_rejects_unsafe_values(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "origins.json"
            self.assertEqual(load_origins(path), {})
            path.touch(mode=0o600)
            for contents in ('{"debug":"http://debug.test"}', '{"debug":"https://*.example.test"}',
                             '{"debug":"https://debug.test:8764"}', '{"other":"https://other.test"}',
                             '{"debug":"https://a.test","debug":"https://b.test"}',
                             '{"account":"https://a.test","debug":"https://a.test"}'):
                with self.subTest(contents=contents):
                    path.write_text(contents)
                    with self.assertRaises(ValueError):
                        load_origins(path)
            path.write_text('{"debug":"https://debug.test"}')
            self.assertEqual(load_origins(path), {"debug": "https://debug.test"})
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                load_origins(path)

    def test_camera_requires_session_and_never_accepts_a_target_from_the_browser(self):
        token = "A" * 43
        manager = Mock()
        manager.verify_login_voice.return_value = {"session_token": token}
        manager.is_authenticated.side_effect = lambda value: value == token
        with listener("dashboard") as port, patch.object(dashboard, "_auth_manager", manager), \
                patch.object(dashboard, "HTTPConnection") as upstream:
            self.assertEqual(request(port, "dashboard", "/motion/")[0], 401)
            upstream.assert_not_called()
            _, headers, _ = request(port, "dashboard", "/api/auth/login/voice", "POST")
            cookie = dict(headers)["Set-Cookie"].split(";", 1)[0]
            camera = upstream.return_value.getresponse.return_value
            camera.status = 200
            camera.getheader.return_value = "multipart/x-mixed-replace; boundary=Frame"
            camera.read1.side_effect = [b"test-frame", b""]
            status, headers, body = request(port, "dashboard", "/motion/?url=ignored", cookie=cookie)
            self.assertEqual((status, body), (200, b"test-frame"))
            self.assertIn("no-store", dict(headers)["Cache-Control"])
            upstream.assert_called_once_with("127.0.0.1", 8081, timeout=5)
            upstream.return_value.request.assert_called_once_with("GET", "/0/stream")

    def test_account_and_debug_have_separate_routes_and_host_bound_sessions(self):
        manager = Mock()
        manager.verify_login_voice.side_effect = lambda *args, local: {"session_token": "B" * 43}
        manager.is_authenticated.return_value = True
        manager.account_status.return_value = {}
        health = Mock(return_value={"checks": []})
        with listener("account") as account, listener("debug") as debug, \
                patch.object(dashboard, "_auth_manager", manager), \
                patch.object(dashboard, "_debug_snapshot_handler", health):
            self.assertEqual(request(account, "account", "/api/auth/account")[0], 401)
            self.assertEqual(request(debug, "debug", "/api/debug")[0], 401)
            for port, role in ((account, "account"), (debug, "debug")):
                self.assertEqual(request(port, role, "/api/terminals")[0], 404)
                self.assertEqual(request(port, role, "/api/debug/terminal", "POST")[0], 404)
            status, headers, _ = request(account, "account", "/api/auth/login/voice", "POST")
            cookie = dict(headers)["Set-Cookie"]
            self.assertEqual(status, 200)
            for flag in ("__Host-jarvis_session=", "HttpOnly", "Secure", "SameSite=Strict"):
                self.assertIn(flag, cookie)
            cookie = cookie.split(";", 1)[0]
            self.assertEqual(request(account, "account", "/api/auth/account", cookie=cookie)[0], 200)
            self.assertEqual(request(debug, "debug", "/api/debug", cookie=cookie)[0], 401)
            self.assertEqual(request(account, "account", "/api/debug", cookie=cookie)[0], 404)
            _, headers, _ = request(debug, "debug", "/api/auth/login/voice", "POST")
            cookie = dict(headers)["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(request(debug, "debug", "/api/debug", cookie=cookie)[0], 200)
            health.assert_called_once_with(include_private=False)


class FailureDisclosureTests(unittest.TestCase):
    TOKEN = "C" * 43
    FIXED = "JARVIS could not complete that request. See the JARVIS terminal for details."
    MASKED = "The requested change could not be saved or completed."
    VAULT_LOCKED = RuntimeError("The vault is locked; unlock it at JARVIS startup first.")
    KEEPASS = RuntimeError("Secret Service is not available. Start KeePassXC at /run/user/1000/bus.")
    INTERNAL_DETAIL = ("vault", "keepassxc", "secret service", "/home/", "/run/user", "subscriptable")

    def post(self, port, role, path, cookie=None):
        with redirect_stdout(io.StringIO()) as log:
            status, _, body = request(port, role, path, "POST", cookie)
        return status, json.loads(body)["error"], log.getvalue()

    def post_local(self, port, path):
        headers = {"Host": "127.0.0.1:8766", "Origin": "http://127.0.0.1:8766",
                   "Content-Type": "application/json"}
        with redirect_stdout(io.StringIO()) as log:
            connection = HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                connection.request("POST", path, body=b"{}", headers=headers)
                response = connection.getresponse()
                body = response.read()
            finally:
                connection.close()
        return response.status, json.loads(body)["error"], log.getvalue()

    def sign_in(self, port, role, manager):
        manager.verify_login_voice.return_value = {"session_token": self.TOKEN}
        manager.is_authenticated.side_effect = lambda value: value == self.TOKEN
        _, headers, _ = request(port, role, "/api/auth/login/voice", "POST")
        return dict(headers)["Set-Cookie"].split(";", 1)[0]

    def assertNoInternalDetail(self, message):
        for fragment in self.INTERNAL_DETAIL:
            self.assertNotIn(fragment, message.lower())

    def test_callers_who_are_not_signed_in_get_a_fixed_message_and_the_detail_is_logged(self):
        refusal = PermissionError("Terminal access is only available from this computer.")
        for failure, status, message in (
                (self.VAULT_LOCKED, 503, self.FIXED),
                (self.KEEPASS, 503, self.FIXED),
                (refusal, 503, self.FIXED),
                (TypeError("'int' object is not subscriptable"), 400,
                 "The request contained an invalid value.")):
            for role in ("dashboard", "account"):
                with self.subTest(failure=failure, role=role):
                    manager = Mock()
                    manager.begin_login_uid.side_effect = failure
                    with listener(role) as port, patch.object(dashboard, "_auth_manager", manager):
                        got_status, got_message, log = self.post(port, role, "/api/auth/login/uid")
                    self.assertEqual((got_status, got_message), (status, message))
                    self.assertNoInternalDetail(got_message)
                    self.assertIn("not signed in", log)
                    self.assertIn(repr(failure), log)

    def test_every_sign_in_step_hides_vault_failures_from_callers_who_are_not_signed_in(self):
        for path, method in (
                ("/api/auth/login/uid", "begin_login_uid"),
                ("/api/auth/login/password", "begin_login"),
                ("/api/auth/login/totp", "verify_login_totp"),
                ("/api/auth/login/resend-voice", "send_login_voice_code"),
                ("/api/auth/login/voice", "verify_login_voice")):
            with self.subTest(path=path):
                manager = Mock()
                getattr(manager, method).side_effect = self.VAULT_LOCKED
                with listener("dashboard") as port, patch.object(dashboard, "_auth_manager", manager):
                    status, message, log = self.post(port, "dashboard", path)
                self.assertEqual((status, message), (503, self.FIXED))
                self.assertIn(repr(self.VAULT_LOCKED), log)

    def test_the_local_site_also_gets_the_fixed_message_when_not_signed_in(self):
        manager = Mock()
        manager.begin_login_uid.side_effect = self.KEEPASS
        with listener("dashboard") as port, patch.object(dashboard, "_auth_manager", manager):
            status, message, log = self.post_local(port, "/api/auth/login/uid")
        self.assertEqual((status, message), (503, self.FIXED))
        self.assertIn(repr(self.KEEPASS), log)

    def test_a_signed_in_owner_still_sees_the_detail(self):
        manager = Mock()
        refusal = PermissionError("Terminal access is only available from this computer.")
        with listener("account") as port, patch.object(dashboard, "_auth_manager", manager):
            cookie = self.sign_in(port, "account", manager)
            for failure, status in (
                    (self.VAULT_LOCKED, 409), (refusal, 403),
                    (TypeError("'int' object is not subscriptable"), 400)):
                with self.subTest(failure=failure):
                    manager.begin_account_change.side_effect = failure
                    got_status, got_message, _ = self.post(
                        port, "account", "/api/auth/security/start", cookie)
                    self.assertEqual((got_status, got_message), (status, str(failure)))
            manager.begin_account_change.reset_mock()
            status, message, _ = self.post(port, "account", "/api/auth/security/start")
            self.assertEqual((status, message), (401, "Sign in to change account security."))
            manager.begin_account_change.assert_not_called()

    def test_a_failing_session_check_is_treated_as_not_signed_in(self):
        manager = Mock()
        with listener("dashboard") as port, patch.object(dashboard, "_auth_manager", manager):
            cookie = self.sign_in(port, "dashboard", manager)
            manager.is_authenticated.side_effect = RuntimeError("session store unavailable")
            manager.begin_login_uid.side_effect = self.VAULT_LOCKED
            status, message, log = self.post(port, "dashboard", "/api/auth/login/uid", cookie)
        self.assertEqual((status, message), (503, self.FIXED))
        self.assertIn(repr(self.VAULT_LOCKED), log)

    def test_file_system_failures_never_name_a_path_even_to_a_signed_in_owner(self):
        manager = Mock()
        with listener("account") as port, patch.object(dashboard, "_auth_manager", manager):
            cookie = self.sign_in(port, "account", manager)
            for failure in (
                    PermissionError(13, "Permission denied", "/home/example/.config/jarvis/vault/key"),
                    OSError(28, "No space left on device", "/home/example/.config/jarvis/account.json")):
                manager.begin_login_uid.side_effect = failure
                manager.begin_account_change.side_effect = failure
                for path, session in (("/api/auth/login/uid", None),
                                      ("/api/auth/security/start", cookie)):
                    with self.subTest(failure=failure, path=path, signed_in=bool(session)):
                        status, message, log = self.post(port, "account", path, session)
                        self.assertEqual((status, message), (500, self.MASKED))
                        self.assertNoInternalDetail(message)
                        self.assertIn(failure.filename, log)

    def test_validation_and_authentication_messages_are_unchanged(self):
        rule = "Username must be 3-32 letters, numbers, dots, dashes or underscores."
        manager = Mock()
        manager.begin_setup.side_effect = ValueError(rule)
        manager.begin_login_uid.side_effect = AuthenticationError(
            "JARVIS could not place the authentication call.", 503, "voice_unavailable")
        with listener("account") as port, patch.object(dashboard, "_auth_manager", manager):
            self.assertEqual(self.post(port, "account", "/api/auth/setup/start")[:2], (400, rule))
            with redirect_stdout(io.StringIO()):
                status, _, body = request(port, "account", "/api/auth/login/uid", "POST")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {
            "error": "JARVIS could not place the authentication call.", "code": "voice_unavailable"})
