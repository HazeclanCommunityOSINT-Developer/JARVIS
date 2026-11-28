from contextlib import contextmanager
from email.message import Message
from http.client import HTTPConnection
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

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
        manager.verify_login_voice.side_effect = lambda *args: {"session_token": "B" * 43}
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
