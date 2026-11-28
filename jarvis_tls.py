"""Opt-in native HTTPS listener for the JARVIS dashboard sign-in site.

The listener serves the same sign-in flow and the same restricted routes as a
tunnelled dashboard, but terminates TLS itself. Certificate and key material
live under ~/.config/jarvis and are never part of the repository. This module
validates that material strictly, builds the server TLS context, and can
create a self-signed certificate for personal use.
"""

import argparse
import contextlib
import datetime
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import sys


CONFIG_DIR = os.path.expanduser("~/.config/jarvis")
CONFIG_PATH = os.path.join(CONFIG_DIR, "dashboard-tls.json")
TLS_DIR = os.path.join(CONFIG_DIR, "tls")
DEFAULT_CERTIFICATE = os.path.join(TLS_DIR, "dashboard.crt")
DEFAULT_PRIVATE_KEY = os.path.join(TLS_DIR, "dashboard.key")
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8769
MAX_CONFIG_BYTES = 4096
MAX_PEM_BYTES = 64 * 1024
MAX_CERTIFICATE_DAYS = 825
EXPIRY_WARNING_DAYS = 14

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ORIGIN = re.compile(rf"https://({_LABEL}(?:\.{_LABEL})*)(?::([1-9][0-9]{{0,4}}))?")
_SETTINGS = {"origin", "bind", "port", "certificate", "private_key"}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate HTTPS listener setting.")
        result[key] = value
    return result


def _canonical_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        return None
    return str(address) if str(address) == value else None


def _origin_host(origin):
    return _ORIGIN.fullmatch(origin).group(1)


def _validate_origin(value):
    match = _ORIGIN.fullmatch(value) if isinstance(value, str) and len(value) <= 261 else None
    problem = ValueError(
        "origin must be a lowercase https:// hostname or IPv4 address with an optional "
        "port (not 443), for example https://jarvis.example.org:8769.")
    if match is None:
        raise problem
    host, port = match.groups()
    if len(host) > 253 or (port is not None and (int(port) > 65535 or port == "443")):
        raise problem
    # A name ending in digits is only valid as a canonical dotted-quad address.
    if host.rsplit(".", 1)[-1].isdigit() and _canonical_ipv4(host) is None:
        raise problem
    return value


def _validate_bind(value):
    if not isinstance(value, str) or _canonical_ipv4(value) is None:
        raise ValueError("bind must be an IPv4 address such as 127.0.0.1.")
    return value


def _validate_port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("port must be a whole number from 1 to 65535.")
    return value


def _validate_path(value, name):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or "\0" in value:
        raise ValueError(f"{name} must be a file path.")
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        raise ValueError(f"{name} must be an absolute path (a leading ~ is allowed).")
    return expanded


def load_config(path=None):
    """Return validated HTTPS listener settings, or None when HTTPS is not configured."""
    path = CONFIG_PATH if path is None else path
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Could not open dashboard-tls.json: {exc.strerror}.") from exc
    try:
        meta = os.fstat(descriptor)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or meta.st_size > MAX_CONFIG_BYTES):
            raise ValueError("Use an owner-only dashboard-tls.json file of at most 4096 bytes.")
        with os.fdopen(descriptor, "rb") as file:
            descriptor = None
            raw = file.read(MAX_CONFIG_BYTES + 1)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    try:
        settings = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("dashboard-tls.json is not valid JSON.") from exc
    if (not isinstance(settings, dict) or "origin" not in settings
            or settings.keys() - _SETTINGS):
        raise ValueError(
            "dashboard-tls.json needs an origin and may only set origin, bind, port, "
            "certificate and private_key.")
    return {
        "origin": _validate_origin(settings["origin"]),
        "bind": _validate_bind(settings.get("bind", DEFAULT_BIND)),
        "port": _validate_port(settings.get("port", DEFAULT_PORT)),
        "certificate": _validate_path(
            settings.get("certificate", DEFAULT_CERTIFICATE), "certificate"),
        "private_key": _validate_path(
            settings.get("private_key", DEFAULT_PRIVATE_KEY), "private_key"),
    }


def _check_file(path, name, private):
    """Reject files that another account could have read or replaced."""
    try:
        directory = os.stat(os.path.dirname(path))
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"Cannot read the TLS {name}: {exc.strerror}.") from exc
    try:
        meta = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    forbidden = 0o077 if private else 0o022
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
            or meta.st_mode & forbidden or meta.st_size > MAX_PEM_BYTES):
        raise ValueError(
            f"The TLS {name} must be a regular file you own"
            + (" that only you can read (chmod 600)." if private
               else " that others cannot modify."))
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() \
            or directory.st_mode & 0o022:
        raise ValueError(
            f"The folder holding the TLS {name} must be owned by you and not writable by others.")


def build_context(config):
    """Return the server TLS context for validated settings, or raise ValueError."""
    _check_file(config["certificate"], "certificate", private=False)
    _check_file(config["private_key"], "private key", private=True)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")
    context.options |= ssl.OP_NO_RENEGOTIATION | ssl.OP_NO_TICKET
    context.set_alpn_protocols(["http/1.1"])
    try:
        # An empty passphrase makes an encrypted key fail instead of prompting a terminal.
        context.load_cert_chain(
            config["certificate"], config["private_key"], password=lambda: b"")
    except (ssl.SSLError, OSError) as exc:
        raise ValueError(
            "The TLS certificate and private key could not be loaded together. Check that "
            "they match and that the key has no passphrase.") from exc
    return context


def describe_certificate(path):
    """Summarize a PEM certificate. Needs the optional `cryptography` package."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    with open(path, "rb") as file:
        certificate = x509.load_pem_x509_certificate(file.read(MAX_PEM_BYTES + 1))
    try:
        names = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        dns_names = names.get_values_for_type(x509.DNSName)
        addresses = [str(item) for item in names.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        dns_names, addresses = [], []
    return {
        "subject": certificate.subject.rfc4514_string(),
        "dns_names": dns_names,
        "ip_addresses": addresses,
        "not_after": certificate.not_valid_after_utc,
        "sha256": certificate.fingerprint(hashes.SHA256()).hex(":").upper(),
    }


def _dns_match(pattern, host):
    pattern = pattern.lower()
    if pattern == host:
        return True
    return (pattern.startswith("*.") and host.endswith(pattern[1:])
            and host.count(".") == pattern.count("."))


def _shared_host_warning(host):
    """Browsers scope cookies to a host name, not a port, so these origins share them."""
    if host != "localhost" and _canonical_ipv4(host) is None:
        return None
    return (
        f"the session cookie for {host} is also sent to every other web service on {host}, "
        "whatever its port, so one of them could reuse a signed-in session. Use a dedicated "
        "host name instead (add it to /etc/hosts, then run "
        "./bin/python jarvis_tls.py init --force --host NAME).")


def startup_warnings(config, now=None):
    """Non-fatal problems worth printing when the listener starts."""
    warnings = []
    host = _origin_host(config["origin"])
    if not ipaddress.IPv4Address(config["bind"]).is_loopback:
        warnings.append(
            f"the HTTPS sign-in listener accepts connections from other devices "
            f"({config['bind']}:{config['port']}). Restrict it with a firewall.")
    shared = _shared_host_warning(host)
    if shared:
        warnings.append(shared)
    try:
        info = describe_certificate(config["certificate"])
    except Exception:  # Advisory only: a certificate we cannot summarize must not block startup.
        return warnings
    now = now or datetime.datetime.now(datetime.timezone.utc)
    remaining = info["not_after"] - now
    if remaining <= datetime.timedelta(0):
        warnings.append(f"the TLS certificate expired on {info['not_after']:%Y-%m-%d}.")
    elif remaining < datetime.timedelta(days=EXPIRY_WARNING_DAYS):
        warnings.append(f"the TLS certificate expires in {remaining.days + 1} day(s).")
    covered = (host in info["ip_addresses"] if _canonical_ipv4(host)
               else any(_dns_match(name, host) for name in info["dns_names"]))
    if not covered:
        warnings.append(f"the TLS certificate does not list {host}; browsers will reject it.")
    return warnings


def generate_self_signed(hosts, addresses, days=365, now=None):
    """Return (certificate PEM, private key PEM) for a personal self-signed server certificate."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    if not 1 <= days <= MAX_CERTIFICATE_DAYS:
        raise ValueError(f"--days must be from 1 to {MAX_CERTIFICATE_DAYS}.")
    names = [x509.DNSName(host) for host in hosts]
    names += [x509.IPAddress(ipaddress.IPv4Address(address)) for address in addresses]
    if not names:
        raise ValueError("Give at least one host name or IPv4 address.")
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "JARVIS dashboard")])
    now = now or datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return (
        certificate.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()),
    )


def _ensure_directory(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    meta = os.stat(path)
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o022:
        raise ValueError(f"{path} must be a folder that only you can write to.")


def _write_file(path, data, mode):
    """Write a new file with the given mode and atomically replace any existing one."""
    temporary = f"{path}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def _origin_for(host, port):
    return f"https://{host}" + ("" if port == 443 else f":{port}")


def _init(args):
    hosts = [host.lower() for host in args.host]
    addresses = list(args.ip)
    if not hosts and not addresses:
        hosts = ["localhost"]
    if "localhost" in hosts and "127.0.0.1" not in addresses:
        addresses.append("127.0.0.1")
    for host in hosts:
        if not re.fullmatch(_LABEL + rf"(?:\.{_LABEL})*", host) or len(host) > 253:
            raise ValueError(f"{host!r} is not a valid lowercase host name.")
    for address in addresses:
        if _canonical_ipv4(address) is None:
            raise ValueError(f"{address!r} is not an IPv4 address.")
    origin = _origin_for((hosts or addresses)[0], args.port)
    settings = {"origin": _validate_origin(origin), "port": _validate_port(args.port)}
    if _validate_bind(args.bind) != DEFAULT_BIND:
        settings["bind"] = args.bind
    targets = (CONFIG_PATH, DEFAULT_CERTIFICATE, DEFAULT_PRIVATE_KEY)
    existing = [path for path in targets if os.path.lexists(path)]
    if existing and not args.force:
        raise ValueError(
            "Refusing to overwrite existing files (use --force to replace them): "
            + ", ".join(existing))
    certificate_pem, key_pem = generate_self_signed(hosts, addresses, args.days)
    _ensure_directory(os.path.dirname(CONFIG_PATH))
    _ensure_directory(os.path.dirname(DEFAULT_PRIVATE_KEY))
    _write_file(DEFAULT_PRIVATE_KEY, key_pem, 0o600)
    _write_file(DEFAULT_CERTIFICATE, certificate_pem, 0o644)
    _write_file(CONFIG_PATH, (json.dumps(settings, indent=2) + "\n").encode("utf-8"), 0o600)
    info = describe_certificate(DEFAULT_CERTIFICATE)
    print(f"Wrote {DEFAULT_PRIVATE_KEY} (owner-only) and {DEFAULT_CERTIFICATE}.")
    print(f"Wrote {CONFIG_PATH}.")
    print(f"Names: {', '.join(info['dns_names'] + info['ip_addresses'])}")
    print(f"Expires: {info['not_after']:%Y-%m-%d}")
    print(f"SHA-256 fingerprint: {info['sha256']}")
    print(f"Restart JARVIS, open {origin}/ and check that the browser shows this "
          "fingerprint before you trust the certificate.")
    shared = _shared_host_warning(_origin_host(origin))
    if shared:
        print(f"Warning: {shared}")
    return 0


def _status(args):
    config = load_config()
    if config is None:
        print("The HTTPS sign-in listener is not configured (no dashboard-tls.json).")
        return 0
    build_context(config)
    print(f"Origin: {config['origin']}")
    print(f"Listening on: {config['bind']}:{config['port']}")
    try:
        info = describe_certificate(config["certificate"])
    except ImportError:
        print("Install requirements-vault.txt to see certificate details.")
    else:
        print(f"Names: {', '.join(info['dns_names'] + info['ip_addresses'])}")
        print(f"Expires: {info['not_after']:%Y-%m-%d}")
        print(f"SHA-256 fingerprint: {info['sha256']}")
    for warning in startup_warnings(config):
        print(f"Warning: {warning}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="jarvis_tls.py", description="Manage the optional HTTPS sign-in listener.")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser(
        "init", help="create a self-signed certificate and the listener settings")
    init.add_argument("--host", action="append", default=[], metavar="NAME",
                      help="lowercase DNS name for the certificate and origin (repeatable; "
                           "default localhost)")
    init.add_argument("--ip", action="append", default=[], metavar="ADDRESS",
                      help="IPv4 address for the certificate (repeatable)")
    init.add_argument("--port", type=int, default=DEFAULT_PORT,
                      help=f"listener and browser port (default {DEFAULT_PORT})")
    init.add_argument("--bind", default=DEFAULT_BIND,
                      help=f"IPv4 address to listen on (default {DEFAULT_BIND}, this computer only)")
    init.add_argument("--days", type=int, default=365,
                      help=f"certificate lifetime, up to {MAX_CERTIFICATE_DAYS} (default 365)")
    init.add_argument("--force", action="store_true",
                      help="replace existing certificate, key and settings")
    init.set_defaults(handler=_init)
    status = commands.add_parser("status", help="validate the settings and show the certificate")
    status.set_defaults(handler=_status)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except ImportError:
        print("jarvis_tls: this needs the cryptography package. Install it with "
              "./bin/python -m pip install -r requirements-vault.txt", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"jarvis_tls: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
