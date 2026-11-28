"""Opt-in browser origins for the JARVIS loopback listeners."""

import ipaddress
import json
import os
import re
import stat


PORTS = {"dashboard": 8766, "account": 8765, "debug": 8764}
CONFIG_PATH = os.path.expanduser("~/.config/jarvis/dashboard-origins.json")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ORIGIN = re.compile(rf"https://{_LABEL}(?:\.{_LABEL})+")
_LOGIN_PATHS = {
    "/api/auth/login/uid", "/api/auth/login/password", "/api/auth/login/totp",
    "/api/auth/login/voice", "/api/auth/login/resend-voice", "/api/auth/logout",
}
_PROXY_HEADERS = (
    "Forwarded", "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host",
    "CF-Ray", "CF-Connecting-IP",
)


def load_origins(path=CONFIG_PATH):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(descriptor, "rb") as file:
        meta = os.fstat(file.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or meta.st_size > 4096):
            raise ValueError("Use an owner-only dashboard-origins.json file of at most 4096 bytes.")
        def unique(pairs):
            if len(pairs) != len(dict(pairs)):
                raise ValueError("Duplicate dashboard origin setting.")
            return dict(pairs)
        origins = json.loads(file.read(4097).decode("utf-8"), object_pairs_hook=unique)
    if (not isinstance(origins, dict) or origins.keys() - PORTS.keys()
            or any(not isinstance(url, str) or len(url) > 261 or not _ORIGIN.fullmatch(url)
                   for url in origins.values())
            or len(set(origins.values())) != len(origins)):
        raise ValueError("Each public listener needs a distinct HTTPS origin with a hostname only.")
    return origins


def browser_site(headers, peer, listener, origins, require_origin=False, native_tls=False):
    """Return (site, canonical origin) only for the configured listener and host.

    A native TLS listener is its own proof of HTTPS, so it neither needs a
    loopback proxy peer nor an X-Forwarded-Proto header. It must be reached
    directly, and it can never resolve to the full-control local site.
    """
    if not native_tls:
        try:
            if not ipaddress.ip_address(peer).is_loopback:
                return None
        except ValueError:
            return None
    hosts = headers.get_all("Host", [])
    if len(hosts) != 1:
        return None
    host = hosts[0].lower()
    if native_tls:
        site, origin = listener, origins.get(listener)
        if (origin != "https://" + host
                or any(name in headers for name in _PROXY_HEADERS)):
            return None
    elif listener == "dashboard" and host in ("localhost:8766", "127.0.0.1:8766", "[::1]:8766"):
        if any(name in headers for name in _PROXY_HEADERS):
            return None
        site, origin = "local", "http://" + host
    else:
        site, origin = listener, origins.get(listener)
        if (origin != "https://" + host
                or headers.get_all("X-Forwarded-Proto", []) != ["https"]):
            return None
    supplied = headers.get_all("Origin", [])
    if supplied != [origin] and (require_origin or supplied):
        return None
    return site, origin


def permits(site, method, path):
    if site == "local":
        return True
    if method == "GET":
        return (path in {"/", "/login", "/api/auth/status"}
                or (site == "dashboard" and path in {"/api/state", "/motion/"})
                or (site == "account" and path == "/api/auth/account")
                or (site == "debug" and path == "/api/debug"))
    return (method == "POST" and (path in _LOGIN_PATHS or
            (site == "account" and path.startswith(("/api/auth/setup/", "/api/auth/security/",
                                                    "/api/auth/recovery/")))))
