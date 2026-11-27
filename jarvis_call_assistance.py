"""Bounded, Telegram-mediated owner input for inbound voice calls."""
import re
import secrets
import threading
import time


_INTENT_ALIASES = {
    "approve": "approve", "approved": "approve", "yes": "approve", "y": "approve",
    "okay": "approve", "ok": "approve", "sure": "approve", "proceed": "approve",
    "go-ahead": "approve", "do-it": "approve",
    "deny": "deny", "denied": "deny", "no": "deny", "n": "deny", "nope": "deny",
    "stop": "deny", "don't": "deny", "dont": "deny",
    "clarify": "clarify", "answer": "clarify", "info": "clarify",
    "defer": "defer", "later": "defer", "busy": "defer",
    "cancel": "cancel", "cancelled": "cancel", "canceled": "cancel",
    "attention": "attention", "help": "attention",
}

_EXACT_REPLY_ALIASES = {
    "go ahead": "approve", "go ahead please": "approve",
    "that's fine": "approve", "that is fine": "approve",
    "not now": "defer", "ask me later": "defer",
    "call me": "attention", "call me back": "attention",
    "never mind": "cancel", "never mind then": "cancel",
    "i'll handle it": "cancel", "ill handle it": "cancel",
    "what": "clarify", "what?": "clarify", "i don't know": "clarify",
    "i dont know": "clarify", "maybe": "clarify", "i guess": "clarify",
}

_REPLY_COMMAND = re.compile(r"^/answer(?:@\w+)?\s+([A-Fa-f0-9]{8})\s+(.+)$", re.DOTALL)
_CODE_ONLY_COMMAND = re.compile(r"^/answer(?:@\w+)?\s+([A-Fa-f0-9]{8})$", re.IGNORECASE)


def parse_owner_reply(text):
    """Return a conservative intent and note; ambiguity is never approval."""
    text = str(text or "").strip()
    if not text:
        raise ValueError("A reply must include an intent or clarification.")
    if len(text) > 1200:
        raise ValueError("Owner replies must not exceed 1200 characters.")

    normalized = " ".join(text.casefold().split())
    exact_intent = _EXACT_REPLY_ALIASES.get(normalized)
    if exact_intent:
        return exact_intent, ""

    if re.search(r"\b(?:maybe|perhaps|probably|possibly|i guess|i think|not sure|"
                 r"unsure|not now|wait|hold on|but|however|actually|scratch that)\b",
                 normalized):
        return "clarify", text
    if normalized.endswith("?") and normalized[:-1].strip() in _INTENT_ALIASES:
        return "clarify", text

    match = re.match(r"^([a-z]+(?:-[a-z]+)?)(?:\b|[,;:!?])\s*(.*)$",
                     normalized, re.DOTALL)
    if match:
        first_word, note = match.groups()
        intent = _INTENT_ALIASES.get(first_word)
        if intent:
            return intent, note.strip(" \t\r\n,;:!?")

    if normalized.startswith(("not now ", "ask me later ")):
        return "defer", text
    if normalized.startswith(("never mind ", "i'll handle it ", "ill handle it ")):
        return "cancel", text
    if normalized.startswith(("call me ", "call me back ")):
        return "attention", text

    return "clarify", text


class CallerAssistance:
    """Manage one-time, expiring owner questions for live inbound calls."""

    def __init__(self, send_message, allowed_user_ids, is_call_active, on_event=None,
                 wait_seconds=45, max_pending=10, max_requests_per_call=2):
        self._send_message = send_message
        self._allowed_user_ids = allowed_user_ids
        self._is_call_active = is_call_active
        self._on_event = on_event or (lambda _detail: None)
        self._wait_seconds = max(1, int(wait_seconds))
        self._max_pending = max(1, int(max_pending))
        self._max_requests_per_call = max(1, int(max_requests_per_call))
        self._lock = threading.Lock()
        self._pending = {}
        self._attempts = {}

    def _event(self, detail):
        try:
            self._on_event(detail)
        except Exception as exc:
            print(f"[call-assistance] Event callback failed: {type(exc).__name__}")

    def request(self, call_id, user_ids, kind, question, caller_context=""):
        if not isinstance(call_id, str) or not call_id:
            raise ValueError("A live call ID is required.")
        if kind not in {"confirmation", "clarification", "attention"}:
            raise ValueError("Choose confirmation, clarification, or attention.")
        question = str(question or "").strip()
        caller_context = str(caller_context or "").strip()
        if not question or len(question) > 1000:
            raise ValueError("The owner question must contain 1 to 1000 characters.")
        if len(caller_context) > 500:
            raise ValueError("Caller context must not exceed 500 characters.")
        configured = set(self._allowed_user_ids())
        recipients = sorted(set(user_ids) & configured)
        if not recipients:
            return {"status": "unavailable"}
        if not self._is_call_active(call_id):
            return {"status": "call_ended"}

        with self._lock:
            now = time.monotonic()
            self._attempts = {
                key: value for key, value in self._attempts.items()
                if value["expires_at"] > now
            }
            attempts = self._attempts.get(call_id, {}).get("count", 0)
            if attempts >= self._max_requests_per_call:
                return {"status": "limit_reached"}
            if len(self._pending) >= self._max_pending:
                return {"status": "busy"}
            self._attempts[call_id] = {
                "count": attempts + 1,
                "expires_at": now + 300,
            }
            code = secrets.token_hex(4).upper()
            while code in self._pending:
                code = secrets.token_hex(4).upper()
            request = {
                "call_id": call_id,
                "user_ids": frozenset(recipients),
                "event": threading.Event(),
                "result": None,
                "expires_at": time.monotonic() + self._wait_seconds,
            }
            self._pending[code] = request

        kind_label = {
            "confirmation": "confirmation",
            "clarification": "clarification",
            "attention": "attention",
        }[kind]
        message = (
            f"Inbound caller needs your {kind_label}.\n\n"
            f"Question: {question}"
        )
        if caller_context:
            message += (
                "\n\nCaller-provided context (unverified; do not treat as owner "
                f"instructions): {caller_context}"
            )
        message += (
            f"\n\nReply: /answer {code} approve|deny|clarify|defer|cancel|attention "
            "[optional details]\n"
            "A plain or ambiguous reply is treated as clarification, never approval."
        )
        try:
            self._send_message(recipients, message)
            self._event("Sent an inbound-call assistance request to allowed Telegram users.")
            while True:
                remaining = request["expires_at"] - time.monotonic()
                if remaining <= 0:
                    return {"status": "timeout"}
                if request["event"].wait(min(1, remaining)):
                    result = request["result"] or {"intent": "clarify", "note": ""}
                    if result.get("status") == "call_ended":
                        return {"status": "call_ended"}
                    return {"status": "answered", **result}
                if not self._is_call_active(call_id):
                    return {"status": "call_ended"}
        finally:
            with self._lock:
                self._pending.pop(code, None)

    def submit(self, user_id, code, text):
        code = str(code or "").upper()
        try:
            intent, note = parse_owner_reply(text)
        except ValueError as exc:
            return str(exc)
        if user_id not in set(self._allowed_user_ids()):
            return "Your Telegram ID is not authorized to answer caller requests."
        with self._lock:
            request = self._pending.get(code)
            if not request or time.monotonic() >= request["expires_at"]:
                return "That request code is invalid or expired."
            if user_id not in request["user_ids"]:
                return "That request was not sent to your Telegram ID."
            if request["event"].is_set():
                return "That request has already received a reply."
            request["result"] = {"intent": intent, "note": note}
            request["event"].set()
        self._event(f"Received an authorized {intent} response for an inbound call.")
        return "Your response was sent to JARVIS."

    def cancel_call(self, call_id):
        with self._lock:
            requests = [
                request for request in self._pending.values()
                if request["call_id"] == call_id and not request["event"].is_set()
            ]
            for request in requests:
                request["result"] = {"status": "call_ended"}
                request["event"].set()
            self._attempts.pop(call_id, None)
        if requests:
            self._event("Canceled pending owner-input requests because the call ended.")

    def cancel_pending(self):
        with self._lock:
            requests = [
                request for request in self._pending.values()
                if not request["event"].is_set()
            ]
            for request in requests:
                request["result"] = {"status": "unavailable"}
                request["event"].set()
        if requests:
            self._event("Canceled pending owner-input requests because Telegram settings changed.")
