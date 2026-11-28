"""Long-polling Telegram bot daemon for JARVIS.

Reads credentials from ~/.config/jarvis/telegram.json. This module uses only
the Python standard library and never exposes shell/admin tools to Telegram.
"""
import json
import os
import re
import stat
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_VOICE_FILE_BYTES = 20 * 1024 * 1024
MAX_VOICE_DURATION_SECONDS = 120
TOKEN_PATTERN = re.compile(r"^\d+:[A-Za-z0-9_-]+$")


def _validated_config(config):
    if not isinstance(config, dict):
        raise ValueError("Telegram config must contain a JSON object.")
    token = config.get("bot_token", "")
    if not isinstance(token, str):
        raise ValueError("Telegram bot token must be text.")
    token = token.strip()
    if token and not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("Telegram bot token is malformed.")
    enabled = config.get("enabled", bool(token))
    if not isinstance(enabled, bool):
        raise ValueError("Telegram enabled must be true or false.")
    if enabled and not token:
        raise ValueError("Enter a Telegram bot token before enabling Telegram.")
    allowed_users = config.get("allowed_user_ids", [])
    if not isinstance(allowed_users, list):
        raise ValueError("Allowed Telegram user IDs must be a JSON array.")
    parsed_users = []
    for user_id in allowed_users:
        if isinstance(user_id, bool) or not isinstance(user_id, (int, str)):
            raise ValueError("Allowed Telegram user IDs must be positive numbers.")
        if isinstance(user_id, str) and not user_id.isdecimal():
            raise ValueError("Allowed Telegram user IDs must be positive numbers.")
        parsed_id = int(user_id)
        if parsed_id <= 0:
            raise ValueError("Allowed Telegram user IDs must be positive numbers.")
        parsed_users.append(parsed_id)
    if enabled and not parsed_users:
        raise ValueError("Add at least one allowed Telegram user ID before enabling Telegram.")
    return {
        "enabled": enabled,
        "bot_token": token,
        "allowed_user_ids": sorted(set(parsed_users)),
    }


def telegram_settings(config_path):
    try:
        if os.name == "posix" and os.path.exists(config_path):
            permissions = stat.S_IMODE(os.stat(config_path).st_mode)
            if permissions & 0o077:
                raise RuntimeError("Telegram config is readable by other users; run chmod 600 on it.")
        with open(config_path, encoding="utf-8") as config_file:
            config = json.load(config_file)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not read Telegram config: {exc}") from exc
    try:
        validated = _validated_config(config)
    except ValueError as exc:
        raise RuntimeError(f"Invalid Telegram config: {exc}") from exc
    return {
        "enabled": validated["enabled"],
        "allowed_user_ids": validated["allowed_user_ids"],
        "bot_token_configured": bool(validated["bot_token"]),
    }


def save_telegram_settings(config_path, values):
    if not isinstance(values, dict) or set(values) != {
            "enabled", "bot_token", "allowed_user_ids"}:
        raise ValueError("Telegram settings request must include every supported setting.")
    try:
        if os.name == "posix" and os.path.exists(config_path):
            permissions = stat.S_IMODE(os.stat(config_path).st_mode)
            if permissions & 0o077:
                raise RuntimeError("Telegram config is readable by other users; run chmod 600 on it.")
        with open(config_path, encoding="utf-8") as config_file:
            existing = json.load(config_file)
    except FileNotFoundError:
        existing = {}
    except RuntimeError:
        raise
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Could not read Telegram config: {exc}") from exc
    if not isinstance(existing, dict):
        raise RuntimeError("Telegram config must contain a JSON object.")
    candidate = dict(values)
    if not candidate["bot_token"]:
        candidate["bot_token"] = existing.get("bot_token", "")
    validated = _validated_config(candidate)
    directory = os.path.dirname(config_path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".telegram.", suffix=".tmp", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as config_file:
            json.dump(validated, config_file, indent=2)
            config_file.flush()
            os.fsync(config_file.fileno())
        os.replace(temporary, config_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {
        "enabled": validated["enabled"],
        "allowed_user_ids": validated["allowed_user_ids"],
        "bot_token_configured": bool(validated["bot_token"]),
    }


class TelegramBotDaemon:
    def __init__(self, token, allowed_user_ids, on_message, on_status=None,
                 on_event=None, on_voice=None, on_owner_reply=None):
        token = str(token or "").strip()
        if not token or ":" not in token:
            raise ValueError("Telegram bot token is missing or malformed.")
        self._token = token
        self._allowed_users = set(allowed_user_ids)
        if not self._allowed_users:
            raise ValueError("Telegram requires at least one allowed user ID.")
        self._on_message = on_message
        self._on_voice = on_voice
        self._on_owner_reply = on_owner_reply
        self._on_status = on_status or (lambda _status: None)
        self._on_event = on_event or (lambda _kind, _detail: None)
        self._stop = threading.Event()
        self._thread = None
        self._offset = None
        self._status = "configured"

    @classmethod
    def from_config(cls, config_path, on_message, on_status=None, on_event=None,
                    on_voice=None, on_owner_reply=None):
        try:
            if os.name == "posix" and os.path.exists(config_path):
                permissions = stat.S_IMODE(os.stat(config_path).st_mode)
                if permissions & 0o077:
                    raise RuntimeError("Telegram config is readable by other users; run chmod 600 on it.")
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Could not read Telegram config: {exc}") from exc
        if not isinstance(config, dict):
            raise RuntimeError("Telegram config must contain a JSON object.")
        try:
            config = _validated_config(config)
        except ValueError as exc:
            raise RuntimeError(f"Invalid Telegram config: {exc}") from exc
        if not config["enabled"]:
            return None
        try:
            return cls(config["bot_token"], config["allowed_user_ids"], on_message,
                       on_status, on_event, on_voice, on_owner_reply)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Invalid Telegram config: {exc}") from exc

    @property
    def status(self):
        return self._status

    @property
    def is_running(self):
        return bool(self._thread and self._thread.is_alive())

    @property
    def is_online(self):
        return self.is_running and self._status == "online"

    @property
    def allowed_user_ids(self):
        return frozenset(self._allowed_users)

    def send_to_users(self, user_ids, text):
        recipients = set(user_ids)
        if not recipients or not recipients.issubset(self._allowed_users):
            raise ValueError("Telegram call assistance may only message explicitly allowed user IDs.")
        if not self.is_online:
            raise RuntimeError("Telegram is not online to deliver the caller request.")
        for user_id in sorted(recipients):
            self._send_message(user_id, text)

    def _set_status(self, value):
        self._status = value
        try:
            self._on_status(value)
        except Exception as exc:
            print(f"[telegram] Status callback failed: {type(exc).__name__}")

    def _add_event(self, detail):
        try:
            self._on_event("Telegram", detail)
        except Exception as exc:
            print(f"[telegram] Event callback failed: {type(exc).__name__}")

    def _safe_error(self, exc):
        try:
            detail = str(exc)
        except Exception:
            detail = "unprintable error"
        if self._token:
            detail = detail.replace(self._token, "[redacted]")
        return f"{type(exc).__name__}: {detail[:240]}"

    def _report_error(self, stage, exc):
        detail = f"{stage}: {self._safe_error(exc)}"
        print(f"[telegram] {detail}")
        self._add_event(detail)

    def _api(self, method, payload=None, timeout=35):
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        fields = {key: value for key, value in (payload or {}).items() if value is not None}
        data = urllib.parse.urlencode(fields).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.load(response)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise RuntimeError(f"Telegram {method} request failed: {self._safe_error(exc)}") from exc
        if not isinstance(result, dict):
            raise RuntimeError(f"Telegram {method} returned an invalid response.")
        if result.get("ok") is not True:
            raise RuntimeError(f"Telegram {method} failed with error code {result.get('error_code')}.")
        return result.get("result")

    def start(self):
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._set_status("starting")
        self._thread = threading.Thread(target=self._poll, name="jarvis-telegram", daemon=True)
        try:
            self._thread.start()
        except Exception as exc:
            self._set_status("connection-error")
            self._report_error("Could not start polling thread", exc)
            return False
        return True

    def stop(self):
        self._stop.set()
        self._set_status("stopping")

    def join(self, timeout=None):
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _poll(self):
        backoff = 2
        try:
            webhook = self._api("getWebhookInfo", timeout=15) or {}
            if not isinstance(webhook, dict):
                raise RuntimeError("Telegram returned invalid webhook information.")
            if webhook.get("url"):
                self._set_status("webhook-conflict")
                self._add_event("A webhook is configured; long polling cannot receive messages.")
                print("[telegram] Webhook is configured; disable it to use long polling.")
                return
            self._set_status("online")
        except Exception as exc:
            self._set_status("connection-error")
            self._report_error("Connection check failed", exc)
        while not self._stop.is_set():
            try:
                updates = self._api("getUpdates", {
                    "offset": self._offset,
                    "timeout": 25,
                    "allowed_updates": json.dumps(["message"]),
                }) or []
                if not isinstance(updates, list):
                    raise RuntimeError("Telegram getUpdates returned an invalid update list.")
                backoff = 2
                self._set_status("online")
                for update in updates:
                    if not isinstance(update, dict):
                        self._report_error("Skipping malformed update", ValueError("Expected an object."))
                        continue
                    update_id = update.get("update_id")
                    if isinstance(update_id, bool) or not isinstance(update_id, int):
                        self._report_error("Skipping malformed update", ValueError("Invalid update ID."))
                        continue
                    self._offset = update_id + 1
                    try:
                        self._handle_update(update)
                    except Exception as exc:
                        # Isolate a failed reply so the rest of this poll batch can proceed.
                        self._report_error("Update handling failed", exc)
                    if self._stop.is_set():
                        break
            except Exception as exc:
                if not self._stop.is_set():
                    self._report_error(f"Polling failed; retrying in {backoff}s", exc)
                    self._set_status("connection-error")
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2, 60)
        self._set_status("stopped")

    def _handle_update(self, update):
        message = update.get("message") or {}
        if not isinstance(message, dict):
            return
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        text = message.get("text")
        if not isinstance(sender, dict) or not isinstance(chat, dict) or chat.get("type") != "private":
            return
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if not isinstance(user_id, int) or not isinstance(chat_id, int):
            return
        # Fail closed: only explicitly allowed users receive any response, including /id.
        if user_id not in self._allowed_users:
            return
        if isinstance(text, str):
            self._add_event("Received a private message.")
            command = text.strip().lower().split("@", 1)[0]
            if command == "/id":
                self._send_message(chat_id, f"Your Telegram user ID is {user_id}.")
                self._add_event("Sent the /id response.")
                return
        if isinstance(text, str):
            normalized = text.strip()
            answer_match = re.fullmatch(
                r"/answer(?:@\w+)?\s+([A-Fa-f0-9]{8})\s+(.+)",
                normalized, re.DOTALL)
            if normalized.lower().startswith("/answer"):
                if not answer_match:
                    self._send_message(
                        chat_id,
                        "Reply using: /answer CODE approve|deny|clarify|defer|cancel|attention [details]")
                    return
                if not self._on_owner_reply:
                    self._send_message(chat_id, "Caller assistance is unavailable right now.")
                    return
                try:
                    reply = self._on_owner_reply(
                        user_id, answer_match.group(1).upper(), answer_match.group(2).strip())
                except Exception as exc:
                    self._report_error("Caller assistance reply failed", exc)
                    reply = "I couldn't deliver that response. Please try again."
                self._send_message(chat_id, reply or "I've got nothing.")
                self._add_event("Handled a private caller-assistance reply.")
                return
            if normalized.lower() in {"/start", "/help"}:
                self._send_message(chat_id, "JARVIS Telegram is connected. Send a message or voice note to chat. For a live caller request, answer using /answer CODE approve|deny|clarify|defer|cancel|attention [details]. Local shell, desktop controls, and administrator commands are disabled here.")
                self._add_event("Sent the Telegram help response.")
                return
            try:
                reply = self._on_message(user_id, normalized)
            except Exception as exc:
                self._report_error("Message handling failed", exc)
                reply = "I couldn't process that just now."
        else:
            voice = message.get("voice")
            if not isinstance(voice, dict):
                return
            self._add_event("Received a private voice message.")
            file_id = voice.get("file_id")
            duration = voice.get("duration")
            if (not isinstance(file_id, str) or not file_id
                    or isinstance(duration, bool) or not isinstance(duration, int)
                    or duration <= 0):
                reply = "I couldn't read that voice message. Please try sending it again."
            elif duration > MAX_VOICE_DURATION_SECONDS:
                reply = "That voice message is over 2 minutes. Please send a shorter recording."
            elif self._on_voice is None:
                reply = "Voice messages aren't enabled right now. Please send text instead."
            else:
                try:
                    audio = self._download_voice(file_id)
                    reply = self._on_voice(user_id, audio)
                except Exception as exc:
                    self._report_error("Voice message handling failed", exc)
                    reply = "I couldn't process that voice message just now. Please try again or send text."
        self._send_message(chat_id, reply or "I've got nothing.")
        self._add_event("Sent a reply.")

    def _download_voice(self, file_id):
        result = self._api("getFile", {"file_id": file_id}, timeout=20)
        if not isinstance(result, dict):
            raise RuntimeError("Telegram returned invalid voice file information.")
        file_size = result.get("file_size")
        if isinstance(file_size, int) and not isinstance(file_size, bool):
            if file_size > MAX_VOICE_FILE_BYTES:
                raise ValueError("That voice message exceeds the 20 MB limit.")
        file_path = result.get("file_path")
        if not isinstance(file_path, str) or not file_path:
            raise RuntimeError("Telegram did not provide a voice file path.")
        encoded_path = urllib.parse.quote(file_path, safe="/")
        url = f"https://api.telegram.org/file/bot{self._token}/{encoded_path}"
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                audio = response.read(MAX_VOICE_FILE_BYTES + 1)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise RuntimeError(f"Telegram voice download failed: {self._safe_error(exc)}") from exc
        if len(audio) > MAX_VOICE_FILE_BYTES:
            raise ValueError("That voice message exceeds the 20 MB limit.")
        if not audio:
            raise RuntimeError("Telegram returned an empty voice message.")
        return audio

    def _send_message(self, chat_id, text):
        chunks = _split_message(str(text), 4000)
        for chunk in chunks:
            self._api("sendMessage", {"chat_id": chat_id, "text": chunk}, timeout=20)


def _split_message(text, limit):
    text = text.strip()
    if not text:
        return [" "]
    chunks = []
    while len(text) > limit:
        split = text.rfind("\n", 0, limit)
        if split < limit // 2:
            split = text.rfind(" ", 0, limit)
        if split < limit // 2:
            split = limit
        chunks.append(text[:split].strip())
        text = text[split:].strip()
    if text:
        chunks.append(text)
    return chunks
