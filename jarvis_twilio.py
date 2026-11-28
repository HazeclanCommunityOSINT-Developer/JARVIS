"""Optional Twilio SMS and voice bridge using the Python standard library."""
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape


PHONE_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
MAX_BODY_BYTES = 16 * 1024
MAX_CONFIG_BYTES = 64 * 1024
WEBHOOK_SOCKET_TIMEOUT_SECONDS = 10
MAX_WEBHOOK_CONNECTIONS = 32
MAX_LOCATION_ENTRIES = 200
MAP_URL_RE = re.compile(r"https://[^\s<>]+", re.IGNORECASE)
WEBHOOK_BIND_HOSTS = {
    "loopback": "127.0.0.1",
    "all_interfaces": "0.0.0.0",
}


class _WebhookServer(ThreadingHTTPServer):
    """Keep slow or excessive webhook clients from creating unbounded threads."""
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._connection_slots = threading.BoundedSemaphore(MAX_WEBHOOK_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()
WEBHOOK_PORT = 8767
TWILIO_SAY_VOICE = "Polly.Brian"
VOICE_WAIT_INTERVAL_SECONDS = 10
VOICE_MAX_WAIT_SECONDS = 180
AUTH_VOICE_TICKET_TTL_SECONDS = 180
AUTH_VOICE_TICKET_RE = re.compile(r"/twilio/authentication/([A-Za-z0-9_-]{43})")


def _phone(value):
    return isinstance(value, str) and PHONE_RE.fullmatch(value) is not None


def _validated_content_length(headers, maximum):
    """Reject ambiguous or unsupported webhook request-body framing."""
    if headers.get_all("Transfer-Encoding", []):
        return None
    values = headers.get_all("Content-Length", [])
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,5}", values[0]):
        return None
    length = int(values[0])
    return length if 1 <= length <= maximum else None


def _json_object_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON fields are not accepted.")
        result[key] = value
    return result


class TwilioBridge:
    def __init__(self, config_path, on_message, on_event=None, on_call_end=None):
        self.config_path = os.path.abspath(os.path.expanduser(config_path))
        self.on_message = on_message
        self.on_event = on_event or (lambda _kind, _detail: None)
        self.on_call_end = on_call_end or (lambda _call_id: None)
        self._lock = threading.RLock()
        self._config = self._load_config()
        self._locations_path = os.path.join(
            os.path.dirname(self.config_path) or ".", "twilio_locations.json")
        self._locations_lock = threading.Lock()
        self._server = None
        self._thread = None
        self._voice_histories = {}
        self._voice_jobs = {}
        self._auth_voice_tickets = {}
        self._message_lock = threading.Lock()
        self._seen_messages = set()
        self._seen_message_order = []

    @staticmethod
    def _ensure_private_directory(directory, create=False):
        path = os.path.abspath(os.path.expanduser(directory))
        if create:
            os.makedirs(path, mode=0o700, exist_ok=True)
        flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                 | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise RuntimeError("Twilio config directory is unavailable or unsafe.") from exc
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise RuntimeError("Twilio config directory must be owned by this user.")
            os.fchmod(descriptor, 0o700)
            return descriptor
        except Exception:
            os.close(descriptor)
            raise

    def _load_config(self):
        directory = os.path.dirname(os.path.abspath(self.config_path)) or "."
        directory_fd = self._ensure_private_directory(directory)
        if directory_fd is None:
            return self._defaults()
        try:
            flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                     | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            try:
                descriptor = os.open(self.config_path, flags)
            except FileNotFoundError:
                return self._defaults()
            except OSError as exc:
                raise RuntimeError("Twilio config is unavailable or unsafe.") from exc
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.geteuid()
                        or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) & 0o077
                        or info.st_size > MAX_CONFIG_BYTES):
                    raise RuntimeError(
                        "Twilio config must be a bounded, owner-only regular file with no hard links.")
                with os.fdopen(descriptor, "r", encoding="utf-8") as config_file:
                    descriptor = -1
                    config = json.load(
                        config_file, object_pairs_hook=_json_object_no_duplicates)
            except (OSError, ValueError, UnicodeError) as exc:
                raise RuntimeError("Could not read Twilio config.") from exc
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        finally:
            os.close(directory_fd)
        if not isinstance(config, dict):
            raise RuntimeError("Twilio config must contain a JSON object.")
        try:
            return self._validate(config)
        except ValueError as exc:
            raise RuntimeError(f"Invalid Twilio config: {exc}") from exc

    @staticmethod
    def _defaults():
        return {
            "enabled": False, "account_sid": "", "auth_token": "",
            "phone_number": "", "webhook_url": "", "allowed_numbers": [],
            "blocked_numbers": [], "secretary_mode": False,
            "location_owner_number": "",
            "webhook_bind": "loopback",
            "connection_alert_number": "",
            "inbound_sms": True, "inbound_voice": True,
            "outbound_sms": True, "outbound_voice": True,
        }

    @staticmethod
    def _validate(config):
        validated = TwilioBridge._defaults()
        for key in ("enabled", "inbound_sms", "inbound_voice", "secretary_mode",
                    "outbound_sms", "outbound_voice"):
            value = config.get(key, False)
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false.")
            validated[key] = value
        for key in ("account_sid", "auth_token", "phone_number", "webhook_url",
                    "connection_alert_number", "location_owner_number"):
            value = config.get(key, "")
            if not isinstance(value, str):
                raise ValueError(f"{key} must be text.")
            validated[key] = value.strip()
        webhook_bind = config.get("webhook_bind", "loopback")
        if webhook_bind not in WEBHOOK_BIND_HOSTS:
            raise ValueError("Webhook bind must be loopback or all_interfaces.")
        validated["webhook_bind"] = webhook_bind
        if validated["account_sid"] and not re.fullmatch(r"AC[0-9a-fA-F]{32}", validated["account_sid"]):
            raise ValueError("Twilio Account SID must start with AC and contain 32 hexadecimal characters.")
        if validated["phone_number"] and not _phone(validated["phone_number"]):
            raise ValueError("Twilio phone number must use E.164 format, such as +15551234567.")
        if validated["webhook_url"]:
            parsed = urllib.parse.urlsplit(validated["webhook_url"])
            try:
                parsed.port
            except ValueError as exc:
                raise ValueError("Public webhook URL has an invalid port.") from exc
            valid_host = (parsed.hostname and all(
                char.isalnum() or char in ".-:[]" for char in parsed.netloc))
            if (parsed.scheme != "https" or not parsed.netloc or not valid_host or parsed.path
                    or parsed.query or parsed.fragment or parsed.username or parsed.password):
                raise ValueError("Public webhook URL must be an HTTPS origin with no path, query, or credentials.")
        numbers = config.get("allowed_numbers", [])
        if not isinstance(numbers, list) or any(not _phone(number) for number in numbers):
            raise ValueError("Allowed numbers must be a list of E.164 phone numbers.")
        validated["allowed_numbers"] = sorted(set(numbers))
        blocked_numbers = config.get("blocked_numbers", [])
        if not isinstance(blocked_numbers, list) or any(
                not _phone(number) for number in blocked_numbers):
            raise ValueError("Blocked numbers must be a list of E.164 phone numbers.")
        validated["blocked_numbers"] = sorted(set(blocked_numbers))
        if (validated["location_owner_number"]
                and (not _phone(validated["location_owner_number"])
                     or validated["location_owner_number"] not in validated["allowed_numbers"]
                     or validated["location_owner_number"] in validated["blocked_numbers"])):
            raise ValueError("Location updates must come from an allowlisted E.164 phone number.")
        if (validated["connection_alert_number"]
                and (not _phone(validated["connection_alert_number"])
                     or validated["connection_alert_number"] not in validated["allowed_numbers"]
                     or validated["connection_alert_number"] in validated["blocked_numbers"])):
            raise ValueError("Connection alert number must be an allowlisted E.164 phone number.")
        if validated["enabled"]:
            if not validated["account_sid"] or not validated["auth_token"]:
                raise ValueError("Enter both a Twilio Account SID and Auth Token to enable Twilio.")
            if not validated["phone_number"]:
                raise ValueError("Enter the Twilio phone number in E.164 format.")
            if not validated["allowed_numbers"]:
                raise ValueError("Add at least one allowed phone number before enabling Twilio.")
            if (validated["inbound_sms"] or validated["inbound_voice"]) and not validated["webhook_url"]:
                raise ValueError("Set the public HTTPS webhook URL to enable inbound SMS or voice.")
        return validated

    def settings(self):
        with self._lock:
            config = dict(self._config)
        config["auth_token_configured"] = bool(config.get("auth_token"))
        config["auth_token"] = ""
        config["webhook_port"] = WEBHOOK_PORT
        config["voice_status_callback_url"] = (
            config["webhook_url"].rstrip("/") + "/twilio/voice/status"
            if config["webhook_url"] else "")
        return config

    def update_settings(self, values):
        if not isinstance(values, dict):
            raise ValueError("Twilio settings must be an object.")
        allowed = {"enabled", "account_sid", "auth_token", "phone_number",
                   "webhook_url", "allowed_numbers", "blocked_numbers",
                   "secretary_mode", "location_owner_number", "inbound_sms",
                   "inbound_voice", "outbound_sms", "outbound_voice",
                   "connection_alert_number", "webhook_bind"}
        if set(values) != allowed:
            raise ValueError("Twilio settings request must include every supported setting.")
        candidate = dict(values)
        if not candidate["auth_token"]:
            candidate["auth_token"] = self._config.get("auth_token", "")
        candidate = self._validate(candidate)
        directory = os.path.dirname(self.config_path) or "."
        directory_fd = self._ensure_private_directory(directory, create=True)
        if directory_fd is None:
            raise RuntimeError("Twilio config directory could not be secured.")
        try:
            fd, temporary = tempfile.mkstemp(
                prefix=".twilio.", suffix=".tmp", dir=directory)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as config_file:
                    json.dump(candidate, config_file, indent=2)
                    config_file.flush()
                    os.fsync(config_file.fileno())
                os.replace(temporary, self.config_path)
                temporary = None
                os.fsync(directory_fd)
            finally:
                if temporary and os.path.exists(temporary):
                    os.unlink(temporary)
        finally:
            os.close(directory_fd)
        with self._lock:
            previous = self._config
            self._config = candidate
            if (previous["account_sid"] != candidate["account_sid"]
                    or previous["auth_token"] != candidate["auth_token"]
                    or previous["phone_number"] != candidate["phone_number"]
                    or previous["location_owner_number"] != candidate["location_owner_number"]
                    or previous["webhook_url"] != candidate["webhook_url"]
                    or not candidate["enabled"] or not candidate["outbound_voice"]):
                self._auth_voice_tickets.clear()
        self._set_webhook_running(
            self._needs_webhook_listener(candidate),
            candidate["webhook_bind"])
        return self.settings()

    def start(self):
        with self._lock:
            should_listen = self._needs_webhook_listener(self._config)
            bind_host = self._config["webhook_bind"]
        self._set_webhook_running(should_listen, bind_host)

    def authentication_ready(self):
        with self._lock:
            owner_number = self._config["location_owner_number"]
        return self.authentication_recipient_ready(owner_number)

    def authentication_recipient_ready(self, recipient):
        with self._lock:
            config = dict(self._config)
            listener_running = bool(self._server and self._thread and self._thread.is_alive())
        return bool(
            listener_running and config["enabled"] and config["outbound_voice"]
            and config["webhook_url"] and _phone(recipient)
            and recipient in config["allowed_numbers"]
            and recipient not in config["blocked_numbers"]
        )

    @staticmethod
    def _needs_webhook_listener(config):
        inbound_enabled = config["inbound_sms"] or config["inbound_voice"]
        authentication_callback_enabled = (
            config["outbound_voice"] and config["allowed_numbers"]
            and config["webhook_url"])
        return bool(config["enabled"] and (inbound_enabled or authentication_callback_enabled))

    def stop(self):
        with self._lock:
            server = self._server
            self._server = None
            self._thread = None
            self._auth_voice_tickets.clear()
        if server:
            server.shutdown()
            server.server_close()

    def _set_webhook_running(self, enabled, bind_host="loopback"):
        address = WEBHOOK_BIND_HOSTS[bind_host]
        with self._lock:
            current = self._server
            current_thread = self._thread
        if (enabled and current and current.server_address[0] == address
                and current_thread and current_thread.is_alive()):
            return
        if current:
            with self._lock:
                self._server = None
                self._thread = None
            if current_thread and current_thread.is_alive():
                current.shutdown()
            current.server_close()
        if not enabled:
            return
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(WEBHOOK_SOCKET_TIMEOUT_SECONDS)

            def do_POST(self):
                bridge._handle_webhook(self)

            def log_message(self, _format, *_args):
                return

        try:
            server = _WebhookServer((address, WEBHOOK_PORT), Handler)
        except OSError as exc:
            raise RuntimeError(
                f"Could not start Twilio webhook listener on {address}:{WEBHOOK_PORT}: {exc}") from exc
        thread = threading.Thread(target=server.serve_forever,
                                  name="jarvis-twilio-webhook", daemon=True)
        with self._lock:
            self._server = server
            self._thread = thread
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._server = None
                self._thread = None
            server.server_close()
            raise

    def _event(self, detail):
        try:
            self.on_event("Twilio", detail)
        except Exception as exc:
            print(f"[twilio] Event callback failed: {type(exc).__name__}")

    @staticmethod
    def _respond(handler, status, content_type, body):
        encoded = body.encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(encoded)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(encoded)

    def _handle_webhook(self, handler):
        with self._lock:
            config = dict(self._config)
        endpoint = urllib.parse.urlsplit(handler.path).path
        auth_ticket_match = AUTH_VOICE_TICKET_RE.fullmatch(endpoint)
        if endpoint not in {
                "/twilio/sms", "/twilio/voice", "/twilio/voice/response",
                "/twilio/voice/wait", "/twilio/voice/status"} and not auth_ticket_match:
            self._respond(handler, 404, "text/plain; charset=utf-8", "Not found.")
            return
        content_types = handler.headers.get_all("Content-Type", [])
        if (len(content_types) != 1
                or handler.headers.get_content_type() != "application/x-www-form-urlencoded"):
            self._respond(handler, 415, "text/plain; charset=utf-8", "Unsupported media type.")
            return
        length = _validated_content_length(handler.headers, MAX_BODY_BYTES)
        if length is None:
            self._respond(handler, 400, "text/plain; charset=utf-8", "Invalid request.")
            return
        raw_body = handler.rfile.read(length)
        try:
            fields = urllib.parse.parse_qs(raw_body.decode("utf-8"), keep_blank_values=True,
                                           strict_parsing=True, max_num_fields=64)
        except (UnicodeError, ValueError):
            self._respond(handler, 400, "text/plain; charset=utf-8", "Invalid request.")
            return
        if any(len(values) != 1 for values in fields.values()):
            self._respond(handler, 400, "text/plain; charset=utf-8", "Invalid request.")
            return
        if not self._valid_signature(config, handler.path, fields,
                                     handler.headers.get("X-Twilio-Signature", "")):
            self._respond(handler, 403, "text/plain; charset=utf-8", "Forbidden.")
            return
        if endpoint == "/twilio/voice/status":
            call_id = fields.get("CallSid", [""])[0]
            call_status = fields.get("CallStatus", [""])[0].casefold()
            direction = fields.get("Direction", [""])[0].casefold()
            if (not re.fullmatch(r"CA[0-9a-fA-F]{32}", call_id)
                    or call_status not in {
                        "initiated", "ringing", "answered", "in-progress",
                        "completed", "busy", "failed", "no-answer", "canceled",
                    }):
                self._respond(handler, 400, "text/plain; charset=utf-8", "Invalid status callback.")
                return
            if call_status in {"completed", "busy", "failed", "no-answer", "canceled"}:
                with self._lock:
                    self._voice_jobs.pop(call_id, None)
                    self._voice_histories.pop(call_id, None)
                try:
                    self.on_call_end(call_id)
                except Exception as exc:
                    print(f"[twilio] Call cleanup callback failed: {type(exc).__name__}")
            self._event(
                f"Twilio voice call status {call_status} ({direction or 'unknown direction'}).")
            self._respond(handler, 204, "text/plain; charset=utf-8", "")
            return
        if auth_ticket_match:
            ticket = auth_ticket_match.group(1)
            with self._lock:
                auth_ticket = self._auth_voice_tickets.pop(ticket, None)
            call_id = fields.get("CallSid", [""])[0]
            recipient = fields.get("To", [""])[0]
            digits = fields.get("Digits", [""])[0]
            if (auth_ticket and auth_ticket["expires"] > time.monotonic()
                    and config["enabled"] and config["outbound_voice"]
                    and fields.get("AccountSid", [""])[0] == config["account_sid"]
                    and fields.get("From", [""])[0] == config["phone_number"]
                    and recipient == auth_ticket["recipient"]
                    and recipient in config["allowed_numbers"]
                    and recipient not in config["blocked_numbers"]
                    and digits == "1"
                    and call_id == auth_ticket.get("call_sid")
                    and re.fullmatch(r"CA[0-9a-fA-F]{32}", call_id)):
                spoken_code = " ".join(auth_ticket["code"])
                response = (
                    "<Response>" + _say(
                        f"Your JARVIS verification code is {spoken_code}. "
                        "Enter it in the local dashboard now.") + "<Hangup/></Response>"
                )
                self._event("Delivered a voice authentication code after keypad confirmation.")
            else:
                response = (
                    "<Response>" + _say(
                        "No verification code was delivered. Please request another call.")
                    + "<Hangup/></Response>"
                )
                self._event("Ended a voice authentication call without delivering its code.")
            self._respond(handler, 200, "text/xml; charset=utf-8", response)
            return
        sender = fields.get("From", [""])[0]
        if not config["enabled"] or not _phone(sender):
            self._respond(handler, 403, "text/plain; charset=utf-8", "Forbidden.")
            return
        is_voice = endpoint in {
            "/twilio/voice", "/twilio/voice/response", "/twilio/voice/wait"}
        if sender in config["blocked_numbers"]:
            if is_voice:
                self._event("Rejected a blocked inbound voice call.")
                self._respond(
                    handler, 200, "text/xml; charset=utf-8",
                    f"<Response>{_say('This number is unavailable. Goodbye.')}"
                    "<Hangup/></Response>")
            else:
                self._event("Ignored a blocked inbound SMS.")
                self._respond(handler, 200, "text/xml; charset=utf-8", "<Response/>")
            return
        if (endpoint == "/twilio/sms" and sender not in config["allowed_numbers"]
                or is_voice and sender not in config["allowed_numbers"]
                and not config["secretary_mode"]):
            self._respond(handler, 403, "text/plain; charset=utf-8", "Forbidden.")
            return
        try:
            if endpoint == "/twilio/sms" and config["inbound_sms"]:
                text = fields.get("Body", [""])[0].strip()
                if text:
                    message_id = fields.get("MessageSid", [""])[0]
                    if message_id and self._claim_message(message_id):
                        thread = threading.Thread(
                            target=self._process_sms, args=(sender, text),
                            name="jarvis-twilio-sms", daemon=True)
                        thread.start()
                    elif message_id:
                        self._event("Ignored a duplicate inbound SMS webhook.")
                self._respond(handler, 200, "text/xml; charset=utf-8", "<Response/>")
            elif endpoint == "/twilio/voice" and config["inbound_voice"]:
                self._event("Inbound voice call connected; greeting the caller.")
                twiml = self._voice_prompt()
                self._respond(handler, 200, "text/xml; charset=utf-8", twiml)
            elif endpoint == "/twilio/voice/response" and config["inbound_voice"]:
                speech = fields.get("SpeechResult", [""])[0].strip()
                if not speech:
                    self._event("Inbound voice call is listening for speech.")
                    self._respond(handler, 200, "text/xml; charset=utf-8",
                                   self._voice_prompt("I didn't catch that."))
                    return
                call_id = fields.get("CallSid", [""])[0]
                if not call_id:
                    self._respond(handler, 200, "text/xml; charset=utf-8",
                                  self._voice_prompt("I couldn't identify this call. Please try again."))
                    return
                self._event("Inbound voice call is processing caller speech.")
                with self._lock:
                    job = self._voice_jobs.get(call_id)
                    if not job or job["state"] != "running":
                        job = {"state": "running", "started_at": time.monotonic()}
                        self._voice_jobs[call_id] = job
                        history = list(self._voice_histories.get(call_id, []))
                        thread = threading.Thread(
                            target=self._process_voice, args=(
                                call_id, sender, speech, history, job),
                            name="jarvis-twilio-voice", daemon=True)
                        thread.start()
                self._respond(handler, 200, "text/xml; charset=utf-8",
                              self._voice_wait_response(announce=True))
            elif endpoint == "/twilio/voice/wait" and config["inbound_voice"]:
                call_id = fields.get("CallSid", [""])[0]
                timed_out = False
                with self._lock:
                    job = self._voice_jobs.get(call_id)
                    if (job and job["state"] == "running"
                            and time.monotonic() - job["started_at"]
                            >= VOICE_MAX_WAIT_SECONDS):
                        self._voice_jobs.pop(call_id, None)
                        job = None
                        self._event(
                            "Inbound voice call failed because the AI response exceeded the time limit.")
                        timed_out = True
                    if job and job["state"] == "running":
                        response = self._voice_wait_response()
                    elif job and job["state"] == "done":
                        self._voice_jobs.pop(call_id, None)
                        response = self._voice_prompt(job["reply"])
                    elif job and job["state"] == "failed":
                        self._voice_jobs.pop(call_id, None)
                        response = self._voice_prompt(
                            "I'm sorry, I couldn't finish that response. Please try again.")
                    elif timed_out:
                        response = self._voice_prompt(
                            "I'm sorry, I'm taking longer than usual. Please try again.")
                    else:
                        response = self._voice_prompt(
                            "I'm sorry, I lost track of that response. What can I help you with?")
                if job and job["state"] == "done":
                    self._event("Inbound voice call response is speaking.")
                    self._event("Processed an inbound voice turn.")
                self._respond(handler, 200, "text/xml; charset=utf-8", response)
            else:
                self._respond(handler, 403, "text/plain; charset=utf-8", "Disabled.")
        except Exception as exc:
            print(f"[twilio] Webhook handling failed: {type(exc).__name__}: {exc}")
            self._event("Inbound voice call failed." if is_voice
                        else "Webhook processing failed.")
            unavailable = _say("I'm unable to help right now.")
            self._respond(handler, 200, "text/xml; charset=utf-8",
                          f"<Response>{unavailable}<Hangup/></Response>")

    def _process_voice(self, call_id, sender, speech, history, job):
        try:
            reply = self.on_message(f"{sender}:voice", speech, history, call_id=call_id)
            with self._lock:
                if self._voice_jobs.get(call_id) is job:
                    self._voice_histories[call_id] = history[-8:]
                    if len(self._voice_histories) > 100:
                        self._voice_histories.pop(next(iter(self._voice_histories)))
                    job.update(state="done", reply=reply)
        except Exception as exc:
            print(f"[twilio] Voice response failed: {type(exc).__name__}: {exc}")
            with self._lock:
                if self._voice_jobs.get(call_id) is job:
                    job["state"] = "failed"
            self._event("Inbound voice call failed.")

    def is_voice_call_active(self, call_id):
        with self._lock:
            job = self._voice_jobs.get(call_id)
            return bool(job and job.get("state") == "running")

    def _claim_message(self, message_id):
        with self._message_lock:
            if message_id in self._seen_messages:
                return False
            self._seen_messages.add(message_id)
            self._seen_message_order.append(message_id)
            if len(self._seen_message_order) > 500:
                expired = self._seen_message_order.pop(0)
                self._seen_messages.discard(expired)
            return True

    def _process_sms(self, sender, text):
        self._event("Received an allowlisted inbound SMS.")
        try:
            config = self.settings()
            if sender == config["location_owner_number"]:
                location = self._parse_location_update(text)
                if location:
                    self._save_location(sender, location)
                    self._send_sms(
                        sender,
                        "Location update saved privately on JARVIS. It is self-reported; "
                        "JARVIS does not verify that you visited the place.",
                        permission="inbound_sms")
                    self._event("Saved a private, user-submitted location update.")
                    return
            reply = self.on_message(sender, text)
            self._send_sms(sender, reply, permission="inbound_sms")
        except Exception as exc:
            print(f"[twilio] Inbound SMS processing failed: {type(exc).__name__}: {exc}")
            self._event("Inbound SMS processing failed.")

    @staticmethod
    def _parse_location_update(text):
        for match in MAP_URL_RE.finditer(text):
            candidate = match.group(0).rstrip(".,!?;:)")
            parsed = urllib.parse.urlsplit(candidate)
            host = (parsed.hostname or "").lower()
            allowed = (
                host == "maps.app.goo.gl"
                or host in {"google.com", "www.google.com", "maps.google.com"}
                and parsed.path.startswith("/maps")
                or host == "goo.gl" and parsed.path.startswith("/maps/")
            )
            if parsed.scheme == "https" and allowed and not parsed.username and not parsed.password:
                label = (text[:match.start()] + text[match.end():]).strip(" \t\r\n-:;,.")
                return {"url": candidate, "label": label[:200]}
        return None

    def _save_location(self, sender, location):
        with self._locations_lock:
            entries = []
            try:
                if os.path.exists(self._locations_path):
                    if stat.S_IMODE(os.stat(self._locations_path).st_mode) & 0o077:
                        raise RuntimeError("Location history is readable by other users; run chmod 600 on it.")
                    with open(self._locations_path, encoding="utf-8") as location_file:
                        entries = json.load(location_file)
                if not isinstance(entries, list):
                    raise RuntimeError("Location history must contain a JSON array.")
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"Could not read location history: {exc}") from exc
            entries.append({
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "sender": sender,
                "label": location["label"],
                "url": location["url"],
            })
            entries = entries[-MAX_LOCATION_ENTRIES:]
            directory = os.path.dirname(self._locations_path) or "."
            os.makedirs(directory, mode=0o700, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=".twilio-locations.", suffix=".tmp", dir=directory)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as location_file:
                    json.dump(entries, location_file, ensure_ascii=False, indent=2)
                    location_file.flush()
                    os.fsync(location_file.fileno())
                os.replace(temporary, self._locations_path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

    def recent_locations(self, limit=10):
        with self._locations_lock:
            try:
                if not os.path.exists(self._locations_path):
                    return []
                if stat.S_IMODE(os.stat(self._locations_path).st_mode) & 0o077:
                    raise RuntimeError("Location history is readable by other users; run chmod 600 on it.")
                with open(self._locations_path, encoding="utf-8") as location_file:
                    entries = json.load(location_file)
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"Could not read location history: {exc}") from exc
            if not isinstance(entries, list):
                raise RuntimeError("Location history must contain a JSON array.")
            entries = [
                entry for entry in entries
                if isinstance(entry, dict)
                and isinstance(entry.get("timestamp"), str)
                and isinstance(entry.get("label", ""), str)
                and isinstance(entry.get("url"), str)
            ]
            return entries[-max(1, min(int(limit), 20)):]

    def _voice_prompt(self, message="Hello. This is JARVIS. What can I help you with?"):
        action = _xml_text(message)
        if len(action) > 1200:
            action = action[:1200]
        with self._lock:
            webhook_url = self._config["webhook_url"].rstrip("/")
        callback = escape(f"{webhook_url}/twilio/voice/response",
                          {'"': "&quot;", "'": "&apos;"})
        return (
            '<?xml version="1.0" encoding="UTF-8"?><Response><Gather input="speech" '
            'language="en-GB" method="POST" speechTimeout="auto" timeout="8" '
            f'action="{callback}">{_say(action)}</Gather>{_say("Goodbye.")}'
            "<Hangup/></Response>"
        )

    def _voice_wait_response(self, announce=False):
        with self._lock:
            webhook_url = self._config["webhook_url"].rstrip("/")
        callback = escape(f"{webhook_url}/twilio/voice/wait",
                          {'"': "&quot;", "'": "&apos;"})
        message = _say("One moment while I think.") if announce else ""
        return (
            '<?xml version="1.0" encoding="UTF-8"?><Response>'
            f'{message}<Pause length="{VOICE_WAIT_INTERVAL_SECONDS}"/>'
            f'<Redirect method="POST">{callback}</Redirect></Response>'
        )

    def _valid_signature(self, config, request_path, fields, signature):
        if not signature or not config["auth_token"] or not config["webhook_url"]:
            return False
        url = config["webhook_url"].rstrip("/") + request_path
        parsed_url = urllib.parse.urlsplit(url)
        urls = {url}
        try:
            port = parsed_url.port
        except ValueError:
            return False
        if port is None:
            default_port = 443 if parsed_url.scheme == "https" else 80
            urls.add(urllib.parse.urlunsplit(parsed_url._replace(
                netloc=f"{parsed_url.netloc}:{default_port}")))
        else:
            hostname = parsed_url.hostname
            if hostname is None:
                return False
            hostname = f"[{hostname}]" if ":" in hostname else hostname
            urls.add(urllib.parse.urlunsplit(parsed_url._replace(netloc=hostname)))

        valid = False
        for candidate_url in urls:
            material = [candidate_url]
            for key in sorted(fields):
                for value in sorted(fields[key]):
                    material.extend((key, value))
            expected = base64.b64encode(hmac.new(
                config["auth_token"].encode("utf-8"),
                "".join(material).encode("utf-8"), hashlib.sha1).digest()).decode("ascii")
            valid |= hmac.compare_digest(expected, signature)
        return valid

    def _api(self, endpoint, fields, notify_errors=True):
        with self._lock:
            config = dict(self._config)
        if not config["enabled"] or not config["account_sid"] or not config["auth_token"]:
            raise RuntimeError("Twilio is not enabled or configured.")
        url = f"https://api.twilio.com/2010-04-01/Accounts/{config['account_sid']}/{endpoint}"
        credentials = base64.b64encode(
            f"{config['account_sid']}:{config['auth_token']}".encode("utf-8")).decode("ascii")
        request = urllib.request.Request(
            url, data=urllib.parse.urlencode(fields, doseq=True).encode("utf-8"),
            headers={"Authorization": f"Basic {credentials}",
                     "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            if notify_errors and exc.code >= 500:
                self._event(f"Twilio API connection failed: HTTP {exc.code}.")
            raise RuntimeError(f"Twilio request failed: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if notify_errors:
                self._event(f"Twilio API connection failed: {type(exc).__name__}.")
            raise RuntimeError(f"Twilio request failed: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise RuntimeError("Twilio returned an invalid response.") from exc
        return result

    def send_connection_alert(self, message):
        with self._lock:
            config = dict(self._config)
        recipient = config["connection_alert_number"]
        if not config["enabled"] or not recipient:
            raise RuntimeError("Twilio connection alerts are not configured.")
        message = str(message or "").strip()
        if not message or len(message) > 1500:
            raise ValueError("Connection alert text must contain 1 to 1500 characters.")
        self._api("Messages.json", {
            "From": config["phone_number"], "To": recipient, "Body": message,
        }, notify_errors=False)

    def send_sms(self, recipient, message):
        with self._lock:
            config = dict(self._config)
        if not config["enabled"] or not config["outbound_sms"]:
            raise RuntimeError("Outbound SMS is disabled in Twilio settings.")
        return self._send_sms(recipient, message, permission="outbound_sms")

    def _send_sms(self, recipient, message, permission):
        with self._lock:
            config = dict(self._config)
        if not config["enabled"] or not config[permission]:
            raise RuntimeError(f"Twilio {permission.replace('_', ' ')} is disabled.")
        if recipient not in config["allowed_numbers"] or recipient in config["blocked_numbers"]:
            raise ValueError("That number is not on the Twilio allowlist.")
        message = str(message or "").strip()
        if not message or len(message) > 1500:
            raise ValueError("SMS text must contain 1 to 1500 characters.")
        self._api("Messages.json", {
            "From": config["phone_number"], "To": recipient, "Body": message,
        })
        self._event("Sent an outbound SMS to an allowlisted number.")
        return "Text message sent."

    def place_call(self, recipient, message, reason=None):
        with self._lock:
            config = dict(self._config)
        if not config["enabled"] or not config["outbound_voice"]:
            raise RuntimeError("Outbound voice calls are disabled in Twilio settings.")
        if recipient not in config["allowed_numbers"] or recipient in config["blocked_numbers"]:
            raise ValueError("That number is not on the Twilio allowlist.")
        reason = str(reason or "").strip()
        if not reason or len(reason) > 400:
            raise ValueError("Call reason must contain 1 to 400 characters.")
        message = str(message or "").strip()
        if not message:
            raise ValueError("Call message must not be empty.")
        spoken_message = (
            "Hello, this is JARVIS calling on behalf of the user. "
            f"The reason for this call is: {reason}. {message}")
        if len(spoken_message) > 1200:
            raise ValueError("The reason and call message must total no more than 1200 characters.")
        fields = {
            "From": config["phone_number"], "To": recipient,
            "Twiml": f"<Response>{_say(spoken_message)}</Response>",
        }
        if config["webhook_url"]:
            fields.update({
                "StatusCallback": (
                    config["webhook_url"].rstrip("/") + "/twilio/voice/status"),
                "StatusCallbackMethod": "POST",
                "StatusCallbackEvent": [
                    "initiated", "ringing", "answered", "completed"],
            })
        self._api("Calls.json", fields)
        self._event("Started an outbound voice call to an allowlisted number.")
        return "Voice call started."

    def send_authentication_code(self, recipient, code, purpose):
        """Place a fixed-content OTP call to an explicitly allowed account number."""
        with self._lock:
            config = dict(self._config)
        if not config["enabled"] or not config["outbound_voice"]:
            raise RuntimeError("Outbound voice calls are disabled in Twilio settings.")
        if not config["webhook_url"]:
            raise RuntimeError("Set a public HTTPS Twilio webhook origin for authentication calls.")
        if not _phone(recipient):
            raise ValueError("Authentication calls require a valid E.164 number.")
        prompts = {
            "account setup": "JARVIS account setup",
            "dashboard sign-in": "JARVIS dashboard sign-in",
            "account security change": "JARVIS account security change",
            "phone rebind": "JARVIS security phone verification",
            "phone recovery": "JARVIS account recovery",
        }
        if purpose not in prompts:
            raise ValueError("Choose a supported authentication call purpose.")
        if (recipient not in config["allowed_numbers"]
                or recipient in config["blocked_numbers"]
                or (purpose == "account setup"
                    and recipient != config["location_owner_number"])):
            raise ValueError("Authentication calls require an allowlisted, unblocked number.")
        if not re.fullmatch(r"[0-9]{6}", str(code or "")):
            raise ValueError("Authentication code must contain six digits.")
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            now = time.monotonic()
            self._auth_voice_tickets = {
                key: value for key, value in self._auth_voice_tickets.items()
                if value["expires"] > now
            }
            if len(self._auth_voice_tickets) >= 32:
                raise RuntimeError("Too many pending authentication calls.")
            self._auth_voice_tickets[ticket] = {
                "code": code, "recipient": recipient, "call_sid": None,
                "expires": now + AUTH_VOICE_TICKET_TTL_SECONDS,
            }
        callback = escape(
            f"{config['webhook_url'].rstrip('/')}/twilio/authentication/{ticket}",
            {'"': "&quot;", "'": "&apos;"},
        )
        intro = _say(
            f"This is a {prompts[purpose]} verification call. "
            "To hear your one-time code, press 1 now."
        )
        twiml = (
            '<Response><Gather input="dtmf" numDigits="1" timeout="8" '
            'actionOnEmptyResult="true" method="POST" '
            f'action="{callback}">{intro}</Gather><Hangup/></Response>'
        )
        try:
            call = self._api("Calls.json", {
                "From": config["phone_number"], "To": recipient,
                "Twiml": twiml,
            }, notify_errors=False)
            call_sid = call.get("sid") if isinstance(call, dict) else None
            if not isinstance(call_sid, str) or not re.fullmatch(r"CA[0-9a-fA-F]{32}", call_sid):
                raise RuntimeError("Twilio returned an invalid authentication call reference.")
            with self._lock:
                pending = self._auth_voice_tickets.get(ticket)
                if pending is None:
                    raise RuntimeError("Authentication call expired before it could be verified.")
                pending["call_sid"] = call_sid
        except Exception:
            with self._lock:
                self._auth_voice_tickets.pop(ticket, None)
            raise
        self._event(f"Started a keypad-gated {purpose} voice authentication call.")
        return "Authentication call started."


def _xml_text(value):
    value = str(value or "")
    valid = "".join(
        char for char in value
        if char in "\t\n\r"
        or "\u0020" <= char <= "\ud7ff"
        or "\ue000" <= char <= "\ufffd"
        or "\U00010000" <= char <= "\U0010ffff"
    )
    return escape(valid)


def _say(value):
    return (f'<Say voice="{TWILIO_SAY_VOICE}" language="en-GB">'
            f'{_xml_text(value)}</Say>')
