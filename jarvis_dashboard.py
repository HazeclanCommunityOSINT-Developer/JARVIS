"""Local read-only web dashboard for JARVIS runtime state."""
from datetime import datetime
import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
import webbrowser


HOST = "localhost"
PORT = 8766
URL = f"http://{HOST}:{PORT}/"
_lock = threading.Lock()
_server = None
_settings_handler = None
_face_service = None
_twilio_service = None
_telegram_settings_handler = None
_debug_snapshot_handler = None
_debug_terminal_handler = None
_transcriptions = []
_connection_alert_lock = threading.Lock()
_last_connection_alert = None
_CONNECTION_ALERT_COOLDOWN = 600
_performance_lock = threading.Lock()
_previous_cpu_times = None
MAX_TERMINAL_TEXT_CHARS = 500_000
_state = {
    "status": "starting",
    "activity": "Starting JARVIS",
    "model": "qwen3.5:4b",
    "mode": "FAST",
    "tools": [],
    "telegram": "not-configured",
    "telegram_settings": {},
    "twilio": {},
    "voice_call": None,
    "settings": {},
    "facial": {"status": "unavailable", "identity": None, "profile_info": "",
                "profiles": [], "message": "Face recognition is not configured."},
    "messages": [],
    "events": [],
}


def set_state(**values):
    with _lock:
        _state.update(values)


def add_message(role, content):
    item = {
        "time": datetime.now().astimezone().strftime("%H:%M:%S"),
        "role": str(role)[:24],
        "content": str(content)[:1200],
    }
    with _lock:
        _state["messages"].append(item)
        del _state["messages"][:-40]


def add_event(kind, detail):
    item = {
        "time": datetime.now().astimezone().strftime("%H:%M:%S"),
        "kind": str(kind)[:40],
        "detail": str(detail)[:400],
    }
    with _lock:
        _state["events"].append(item)
        del _state["events"][:-30]


def add_transcription(speaker, source, text, has_audio=False, timestamp=None):
    item = {
        "time": str(timestamp or datetime.now().astimezone().isoformat(timespec="seconds"))[:40],
        "speaker": str(speaker)[:24],
        "source": str(source)[:40],
        "text": str(text)[:4000],
        "has_audio": bool(has_audio),
    }
    with _lock:
        _transcriptions.append(item)
        del _transcriptions[:-50]


def recent_transcriptions(limit=50):
    with _lock:
        return list(_transcriptions[-max(1, min(int(limit), 50)):])


def alert_connection_error(detail):
    """Text a rate-limited Twilio connection alert to the configured recipient."""
    global _last_connection_alert
    with _connection_alert_lock:
        service = _twilio_service
        if not service:
            return
        settings = service.settings()
        recipient = settings.get("connection_alert_number")
        if not settings.get("enabled") or not recipient:
            return
        now = time.monotonic()
        if (_last_connection_alert is not None
                and now - _last_connection_alert < _CONNECTION_ALERT_COOLDOWN):
            return
        _last_connection_alert = now

    message = f"JARVIS Twilio connection error: {str(detail)[:220]}"

    def send():
        try:
            service.send_connection_alert(message)
            add_event("Twilio alert", "Sent a connection-error SMS alert.")
        except (RuntimeError, ValueError, OSError) as exc:
            add_event("Twilio alert error", f"Could not send connection alert: {type(exc).__name__}.")

    threading.Thread(target=send, name="jarvis-twilio-alert", daemon=True).start()


def twilio_event(kind, detail):
    add_event(kind, detail)
    normalized = str(detail).casefold()
    call_states = (
        ("started an outbound voice call", "calling", "Outbound Twilio call started"),
        ("twilio voice call status initiated", "calling", "Twilio call · initiated"),
        ("twilio voice call status ringing", "calling", "Twilio call · ringing"),
        ("twilio voice call status answered", "connected", "Twilio call · answered"),
        ("twilio voice call status in-progress", "connected", "Twilio call · in progress"),
        ("twilio voice call status completed", "ended", "Twilio call · ended"),
        ("twilio voice call status busy", "ended", "Twilio call · busy"),
        ("twilio voice call status failed", "ended", "Twilio call · failed"),
        ("twilio voice call status no-answer", "ended", "Twilio call · unanswered"),
        ("twilio voice call status canceled", "ended", "Twilio call · canceled"),
        ("inbound voice call connected", "connected", "Incoming Twilio call · voice prompt active"),
        ("inbound voice call is listening", "listening", "Twilio call · listening"),
        ("inbound voice call is processing", "thinking", "Twilio call · processing speech"),
        ("inbound voice call response is speaking", "listening", "Twilio call · reply sent, listening"),
        ("inbound voice call failed", "error", "Twilio call · processing failed"),
    )
    for event_text, status, activity in call_states:
        if event_text in normalized:
            with _lock:
                _state["voice_call"] = {
                    "status": status, "activity": activity,
                    "updated_at": time.monotonic(),
                }
            break
    if "connection failed" in normalized:
        alert_connection_error(detail)


def snapshot():
    with _lock:
        state = json.loads(json.dumps(_state))
        voice_call = state.get("voice_call")
        expiry = 6 if voice_call and voice_call["status"] == "ended" else 90
        if (voice_call
                and time.monotonic() - voice_call["updated_at"] >= expiry):
            state["voice_call"] = None
        elif voice_call:
            state["voice_call"].pop("updated_at", None)
        return state


def _gdbus_call(service, path, method, *args):
    result = subprocess.run(
        ["gdbus", "call", "--session", "--dest", service,
         "--object-path", path, "--method", method, *map(str, args)],
        capture_output=True, text=True, timeout=3, check=True,
    )
    return ast.literal_eval(result.stdout.strip())


def terminal_snapshot():
    if not shutil.which("gdbus"):
        return {"available": False, "message": "Terminal inspection requires the gdbus utility.",
                "terminals": []}
    try:
        names = _gdbus_call(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus.ListNames")[0]
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError):
        return {"available": False, "message": "Could not connect to the desktop session bus.",
                "terminals": []}

    terminals = []
    errors = 0
    for service in sorted(name for name in names
                          if name.startswith("org.kde.konsole-")
                          and name.rsplit("-", 1)[-1].isdecimal()):
        try:
            introspection = subprocess.run(
                ["gdbus", "introspect", "--session", "--dest", service,
                 "--object-path", "/Windows"],
                capture_output=True, text=True, timeout=3, check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            errors += 1
            continue
        window_ids = re.findall(r"^\s+node ([0-9]+) \{$", introspection, re.MULTILINE)
        for window_id in window_ids:
            window_path = f"/Windows/{window_id}"
            try:
                session_ids = _gdbus_call(
                    service, window_path, "org.kde.konsole.Window.sessionList")[0]
            except (OSError, subprocess.SubprocessError, ValueError, SyntaxError):
                errors += 1
                continue
            for session_id in session_ids:
                session_path = f"/Sessions/{session_id}"
                try:
                    title = _gdbus_call(
                        service, session_path, "org.kde.konsole.Session.title", 1)[0]
                    process_id = _gdbus_call(
                        service, session_path, "org.kde.konsole.Session.processId")[0]
                    foreground_pid = _gdbus_call(
                        service, session_path,
                        "org.kde.konsole.Session.foregroundProcessId")[0]
                    displayed_text = _gdbus_call(
                        service, session_path,
                        "org.kde.konsole.Session.getAllDisplayedText")[0]
                    text = (displayed_text if isinstance(displayed_text, str)
                            else "\n".join(displayed_text))
                    truncated = len(text) > MAX_TERMINAL_TEXT_CHARS
                    if truncated:
                        text = text[-MAX_TERMINAL_TEXT_CHARS:]
                    terminals.append({
                        "id": f"{service}:{session_id}",
                        "title": title or f"Konsole session {session_id}",
                        "process_id": process_id,
                        "foreground_pid": foreground_pid,
                        "text": text,
                        "truncated": truncated,
                    })
                except (OSError, subprocess.SubprocessError, ValueError, SyntaxError):
                    errors += 1
                    terminals.append({
                        "id": f"{service}:{session_id}",
                        "title": f"Konsole session {session_id}",
                        "process_id": None,
                        "foreground_pid": None,
                        "text": "Could not read this terminal session.",
                        "truncated": False,
                    })
    message = (f"{errors} terminal session(s) could not be read."
               if errors else "Terminal display text is read-only and stays on this computer.")
    return {"available": True, "message": message, "terminals": terminals}


def performance_snapshot():
    global _previous_cpu_times
    result = {"cpu_percent": None, "memory_percent": None, "memory_used": None,
              "memory_total": None, "disk_percent": None, "disk_used": None,
              "disk_total": None, "load_average": None, "uptime_seconds": None}
    try:
        with open("/proc/stat", encoding="ascii") as stat_file:
            cpu_line = stat_file.readline().split()
        if cpu_line[0] == "cpu" and len(cpu_line) >= 8:
            cpu_times = [int(value) for value in cpu_line[1:9]]
            with _performance_lock:
                previous = _previous_cpu_times
                _previous_cpu_times = cpu_times
            if previous is not None:
                total_delta = sum(cpu_times) - sum(previous)
                idle_delta = sum(cpu_times[3:5]) - sum(previous[3:5])
                if total_delta > 0:
                    result["cpu_percent"] = round(
                        100 * (total_delta - idle_delta) / total_delta, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        memory = {}
        with open("/proc/meminfo", encoding="ascii") as mem_file:
            for line in mem_file:
                key, value = line.split(":", 1)
                if key in {"MemTotal", "MemAvailable"}:
                    memory[key] = int(value.split()[0]) * 1024
        total = memory["MemTotal"]
        available = memory["MemAvailable"]
        result.update(memory_total=total, memory_used=total - available,
                      memory_percent=round(100 * (total - available) / total, 1))
    except (OSError, ValueError, KeyError, ZeroDivisionError):
        pass
    try:
        disk = shutil.disk_usage("/")
        result.update(disk_total=disk.total, disk_used=disk.used,
                      disk_percent=round(100 * disk.used / disk.total, 1))
    except (OSError, ZeroDivisionError):
        pass
    try:
        result["load_average"] = [round(value, 2) for value in os.getloadavg()]
    except (OSError, AttributeError):
        pass
    try:
        with open("/proc/uptime", encoding="ascii") as uptime_file:
            result["uptime_seconds"] = int(float(uptime_file.read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    return result


_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; img-src 'self' http://localhost:8081">
  <title>JARVIS Dashboard</title>
  <style>
    :root { color-scheme:dark; --bg:#0b1018; --sidebar:#0c141f; --panel:#121b28; --line:#243247; --ink:#e8f0fa; --muted:#8da2bb; --cyan:#64d5e7; --gold:#f2c879; }
    * { box-sizing:border-box }
    body { margin:0; min-height:100vh; background:radial-gradient(ellipse at top,#17273b,var(--bg) 58%); color:var(--ink); font:15px/1.5 system-ui,sans-serif }
    .app-shell { min-height:100vh; display:grid; grid-template-columns:244px minmax(0,1fr) }
    .sidebar { position:sticky; top:0; height:100vh; display:flex; flex-direction:column; gap:28px; padding:24px 15px 18px; background:var(--sidebar); border-right:1px solid var(--line) }
    .brand { display:flex; align-items:center; gap:11px; padding:0 8px }
    .brand-mark { display:grid; place-items:center; width:39px; height:39px; border:1px solid #3b6b7b; border-radius:12px; background:#102733; color:var(--cyan); font-weight:800; font-size:21px }
    .brand-name { font-size:17px; font-weight:750; letter-spacing:.14em }
    .brand-caption,.eyebrow { color:var(--muted); font-size:10px; letter-spacing:.14em; text-transform:uppercase }
    .nav-menu { display:grid; gap:6px }
    .nav-link { display:flex; align-items:center; gap:12px; padding:10px 11px; border:0; border-radius:10px; color:#b6c4d5; text-decoration:none; transition:background .15s,color .15s }
    .nav-link:hover { color:var(--ink); background:#131f2c }
    .nav-link[aria-current="page"] { color:var(--cyan); background:#10242e; border-color:#24414d }
    .nav-icon { width:24px; color:#8094aa; font-size:10px; font-weight:700; letter-spacing:.06em }
    .nav-link[aria-current="page"] .nav-icon { color:var(--cyan) }
    .sidebar-foot { display:flex; align-items:center; gap:9px; margin-top:auto; padding:12px 9px 0; border-top:1px solid var(--line); color:var(--muted); font-size:12px }
    .local-dot { width:8px; height:8px; border-radius:50%; background:#64d5a4; box-shadow:0 0 10px #64d5a466 }
    .content { width:min(1380px,100%); margin:0 auto; padding:30px clamp(18px,3.3vw,46px) 20px }
    .topbar { display:flex; align-items:center; justify-content:space-between; gap:20px; margin-bottom:25px; padding-bottom:20px; border-bottom:1px solid #243247aa }
    .topbar h1 { margin:3px 0 2px; font-size:clamp(25px,3vw,34px); letter-spacing:.01em }
    .subtitle,.muted { color:var(--muted) }
    .subtitle { margin:0; font-size:13px }
    .runtime { display:grid; justify-items:end; gap:5px }
    .runtime-label { color:var(--muted); font-size:10px; letter-spacing:.12em; text-transform:uppercase }
    .badge { border:1px solid #2c5260; border-radius:999px; padding:6px 12px; color:var(--cyan); background:#0e1824; text-transform:uppercase; font-size:11px; letter-spacing:.1em }
    .theme-toggle { border:1px solid #3c627d; border-radius:999px; padding:6px 11px; color:var(--ink); background:#132536; cursor:pointer; font:inherit; font-size:11px; letter-spacing:.04em; transition:background .2s,border-color .2s,box-shadow .2s }
    .theme-toggle:hover { background:#1b3b55; border-color:#64d5e7; box-shadow:0 0 14px #64d5e733 }
    .page[hidden] { display:none }
    .page { animation:page-in .18s ease-out }
    @keyframes page-in { from { opacity:.55; transform:translateY(3px) } to { opacity:1; transform:translateY(0) } }
    .page-intro { margin:-7px 0 16px; color:var(--muted); font-size:13px }
    .grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:9px; margin-top:10px }
    .performance-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:8px }
    .performance-card { min-width:0; padding:10px; border:1px solid var(--line); border-radius:10px; background:#0e1722 }
    .performance-card .label { font-size:10px; letter-spacing:.08em }
    .performance-card .value { margin-top:4px; font-size:clamp(14px,1.4vw,17px); white-space:nowrap }
    .performance-detail { color:var(--muted); font-size:10px; margin-top:3px; overflow-wrap:anywhere }
    .performance-panel { margin-top:14px }
    .voice-panel { display:flex; align-items:center; justify-content:center; gap:clamp(20px,5vw,58px); min-height:210px; margin-bottom:14px; overflow:hidden; background:radial-gradient(ellipse at 34% 50%,#12303b 0,#111d2a 42%,#101722 100%) }
    .voice-core { --voice-glow:var(--cyan); position:relative; display:grid; place-items:center; width:124px; height:124px; flex:none; color:var(--voice-glow) }
    .voice-orb { position:relative; z-index:1; display:grid; place-items:center; width:60px; height:60px; border:1px solid color-mix(in srgb,var(--voice-glow) 75%,transparent); border-radius:50%; background:radial-gradient(circle at 50% 45%,color-mix(in srgb,var(--voice-glow) 35%,transparent),#0b141f 72%); box-shadow:0 0 18px color-mix(in srgb,var(--voice-glow) 35%,transparent),inset 0 0 16px color-mix(in srgb,var(--voice-glow) 24%,transparent); transition:box-shadow .3s,border-color .3s }
    .voice-orb::before,.voice-orb::after { position:absolute; content:""; border:1px solid color-mix(in srgb,var(--voice-glow) 35%,transparent); border-radius:50%; inset:-13px; opacity:.65 }
    .voice-orb::after { inset:-25px; opacity:.32 }
    .voice-sigil { font-size:23px; font-weight:700; letter-spacing:.08em; text-shadow:0 0 12px currentColor }
    .voice-ring { position:absolute; inset:6px; border:1px solid color-mix(in srgb,var(--voice-glow) 45%,transparent); border-right-color:transparent; border-radius:50%; transform:rotate(-30deg) }
    .voice-ring.ring-two { inset:0; border-color:color-mix(in srgb,var(--voice-glow) 22%,transparent); border-left-color:transparent; transform:rotate(25deg) }
    .voice-core.is-active .voice-ring { animation:voice-orbit 5s linear infinite }
    .voice-core.is-active .ring-two { animation:voice-orbit 8s linear infinite reverse }
    .voice-core.is-active .voice-orb { animation:voice-pulse 1.8s ease-in-out infinite }
    .voice-core.is-listening { --voice-glow:#64d5e7 }
    .voice-core.is-thinking { --voice-glow:#a99bff }
    .voice-core.is-speaking { --voice-glow:#f2c879 }
    .voice-readout { min-width:0; max-width:480px }
    .voice-kicker { color:var(--muted); font-size:10px; letter-spacing:.2em; text-transform:uppercase }
    .voice-state { margin:3px 0 2px; color:var(--ink); font-size:clamp(20px,2.4vw,27px); font-weight:650; letter-spacing:.04em }
    .voice-activity { min-height:22px; color:var(--muted); font-size:13px; overflow-wrap:anywhere }
    .voice-wave { display:flex; align-items:center; gap:4px; height:24px; margin-top:14px; color:var(--voice-glow,var(--cyan)) }
    .voice-wave.is-thinking { color:#a99bff }
    .voice-wave.is-speaking { color:#f2c879 }
    .voice-wave span { width:3px; height:5px; border-radius:4px; background:currentColor; opacity:.55; transform:scaleY(.5); transform-origin:center; transition:transform .2s,opacity .2s }
    .voice-wave.is-active span { animation:voice-wave 900ms ease-in-out infinite alternate; opacity:.9 }
    .voice-wave span:nth-child(3n+1) { animation-delay:-500ms }
    .voice-wave span:nth-child(3n+2) { animation-delay:-250ms }
    @keyframes voice-orbit { to { transform:rotate(330deg) } }
    @keyframes voice-pulse { 50% { box-shadow:0 0 30px color-mix(in srgb,var(--voice-glow) 55%,transparent),inset 0 0 22px color-mix(in srgb,var(--voice-glow) 40%,transparent) } }
    @keyframes voice-wave { to { transform:scaleY(2.8); opacity:.45 } }
    @media(prefers-reduced-motion:reduce) {
      .voice-core.is-active .voice-ring,.voice-core.is-active .voice-orb,.voice-wave.is-active span { animation:none }
      .voice-wave.is-active span { transform:scaleY(1.7) }
    }
    .card,.panel { background:linear-gradient(145deg,#162333,var(--panel)); border:1px solid var(--line); border-radius:15px; box-shadow:0 12px 30px #0003 }
    .panel { padding:20px; min-height:0 }
    .overview-head { display:flex; align-items:center; justify-content:space-between; gap:12px; margin-bottom:12px }
    .overview-head h2 { margin:0 }
    .tool-count { color:var(--muted); font-size:12px }
    .tools { display:flex; flex-wrap:wrap; gap:8px }
    .tool { border:1px solid #2c4359; border-radius:999px; background:#0e1824; color:var(--cyan); padding:5px 10px; font-size:12px }
    .card { padding:12px 14px; min-height:82px }
    .label { color:var(--muted); font-size:10px; text-transform:uppercase; letter-spacing:.1em }
    .value { margin-top:4px; font-size:18px; font-weight:650; overflow-wrap:anywhere }
    .settings-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px }
    .setting { display:grid; gap:5px; color:var(--muted); font-size:12px }
    .setting input,.setting select,.setting textarea { width:100%; border:1px solid var(--line); border-radius:8px; padding:9px; background:#0b141f; color:var(--ink); font:inherit }
    .setting input:focus,.setting select:focus,.setting textarea:focus,.control-button:focus-visible,.nav-link:focus-visible { outline:2px solid var(--cyan); outline-offset:2px }
    .setting.check { display:flex; align-items:center; gap:8px; padding-top:22px }
    .setting.check input { width:auto }
    .control-button { border:1px solid #3c627d; border-radius:8px; padding:9px 13px; color:var(--ink); background:#173048; cursor:pointer; font:inherit }
    .control-button:hover { background:#1c3a54 }
    .control-button.danger { border-color:#74434b; background:#351c24 }
    .control-row { display:flex; align-items:center; flex-wrap:wrap; gap:10px; margin-top:14px }
    .control-message { color:var(--muted); font-size:12px }
    .face-summary { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; margin-bottom:12px }
    .face-value { border:1px solid var(--line); background:#0e1722; padding:10px; border-radius:9px; overflow-wrap:anywhere }
    .profiles { display:grid; gap:8px; margin-top:12px }
    .profile { display:flex; justify-content:space-between; gap:12px; align-items:center; padding:9px 11px; background:#0e1722; border-radius:9px }
    .profile-info { color:var(--muted); font-size:12px; white-space:pre-wrap }
    .terminal-list { display:grid; gap:14px; margin-top:14px }
    .terminal-card { overflow:hidden; border:1px solid var(--line); border-radius:10px; background:#080d14 }
    .terminal-head { display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; padding:10px 12px; color:var(--muted); font-size:12px; border-bottom:1px solid var(--line) }
    .terminal-output { max-height:60vh; overflow:auto; margin:0; padding:12px; color:#d5e0ed; font:12px/1.45 ui-monospace,monospace; white-space:pre; tab-size:8 }
    .stream-frame { width:100%; aspect-ratio:16/9; display:grid; place-items:center; overflow:hidden; border-radius:10px; background:#080d14; border:1px solid var(--line) }
    .stream-frame img { display:block; width:100%; height:100%; object-fit:contain }
    .stream-note { color:var(--muted); font-size:12px; margin-top:8px }
    h2 { font-size:13px; text-transform:uppercase; letter-spacing:.13em; margin:0 0 14px; color:var(--gold) }
    .list { display:grid; gap:10px; max-height:calc(100vh - 260px); min-height:180px; overflow:auto }
    .entry { border-left:2px solid var(--cyan); padding:8px 11px; background:#0e1722; border-radius:0 9px 9px 0; overflow-wrap:anywhere }
    .entry.assistant { border-color:var(--gold) }
    .meta { color:var(--muted); font-size:11px; margin-bottom:3px; text-transform:uppercase; letter-spacing:.08em }
    .empty { color:var(--muted); padding:10px 0 }
    footer { color:var(--muted); font-size:11px; text-align:right; margin-top:24px }
    @media(min-width:851px) and (max-width:1100px) {
      .app-shell { grid-template-columns:198px minmax(0,1fr) }
      .sidebar { padding:20px 10px 16px; gap:22px }
      .nav-menu { gap:4px }
      .nav-link { gap:9px; padding:8px 9px; font-size:13px }
      .content { padding:20px 16px 16px }
      .topbar { margin-bottom:16px; padding-bottom:14px }
      .grid { gap:8px; margin-top:9px }
      .performance-grid { gap:6px }
      .performance-panel { padding:14px }
      .performance-card { padding:8px }
      .voice-panel { min-height:170px; margin-bottom:10px }
      .voice-core { transform:scale(.88) }
    }
    @media(max-width:850px) {
      .app-shell { display:block }
      .sidebar { position:static; height:auto; gap:14px; padding:14px 16px 10px; border-right:0; border-bottom:1px solid var(--line) }
      .brand { padding:0 2px }
      .nav-menu { display:flex; gap:6px; overflow-x:auto; padding:2px 0 5px }
      .nav-link { flex:0 0 auto; padding:8px 10px }
      .sidebar-foot { display:none }
      .content { padding-top:22px }
    }
    @media(max-width:650px) {
      .content { padding:18px 14px }
      .topbar { align-items:flex-start; margin-bottom:18px }
      .runtime { padding-top:4px }
      .grid,.face-summary,.settings-grid { grid-template-columns:1fr }
      .performance-grid { grid-template-columns:repeat(2,minmax(0,1fr)) }
      .profile { align-items:flex-start; flex-direction:column }
      .profile .control-row { margin-top:4px }
      .list { max-height:none }
      .overview-head { align-items:flex-start; flex-direction:column }
    }
    @media(max-width:420px) {
      .performance-grid { grid-template-columns:1fr }
      .voice-panel { gap:14px; padding:16px }
      .voice-core { width:100px; height:100px }
      .voice-orb { width:52px; height:52px }
      .voice-wave { gap:3px }
    }
    body.aero-theme { background:radial-gradient(ellipse at 18% 0%,#397ca3 0,transparent 42%),radial-gradient(ellipse at 88% 18%,#284b78 0,transparent 40%),linear-gradient(145deg,#142c48,#0a1729 62%,#111f35); background-attachment:fixed }
    body.aero-theme .sidebar { background:linear-gradient(180deg,rgba(36,91,129,.86),rgba(12,30,51,.88)); border-right-color:#a9eaff55; box-shadow:8px 0 30px #02091655; backdrop-filter:blur(22px) saturate(145%) }
    body.aero-theme .brand-mark { border-color:#b8f1ff99; background:linear-gradient(150deg,#87d8f177,#12395fbb); box-shadow:inset 0 1px #ffffff99,0 0 18px #65d8ff44 }
    body.aero-theme .brand-name { text-shadow:0 1px 9px #79dfff88 }
    body.aero-theme .nav-link { border-color:#b7eaff18; background:linear-gradient(180deg,#c7f1ff0b,#62baff08); color:#d5edff }
    body.aero-theme .nav-link:hover { border-color:#a5eaff66; background:linear-gradient(180deg,#c5f3ff2a,#57aaff20); box-shadow:inset 0 1px #ffffff66,0 0 16px #63c8ff22 }
    body.aero-theme .nav-link[aria-current="page"] { border-color:#a9ecff99; background:linear-gradient(180deg,#98e4ff52,#2582c244); color:#fff; box-shadow:inset 0 1px #ffffffbb,0 0 18px #58cfff44 }
    body.aero-theme .sidebar-foot { border-top-color:#b9eaff44 }
    body.aero-theme .topbar { border-bottom-color:#b3e8ff55 }
    body.aero-theme .badge { border-color:#91e7ff99; color:#e4fbff; background:linear-gradient(180deg,#75d7ff44,#11609277); box-shadow:inset 0 1px #ffffffaa,0 0 16px #56cfff44 }
    body.aero-theme .theme-toggle { border-color:#a9eaffaa; color:#f1fbff; background:linear-gradient(180deg,#b7efff66,#2877a977); box-shadow:inset 0 1px #ffffffcc,0 2px 12px #020b1a66 }
    body.aero-theme .theme-toggle:hover { background:linear-gradient(180deg,#d5f8ff99,#349bd099); box-shadow:inset 0 1px #fff,0 0 20px #6ddcff77 }
    body.aero-theme .card,body.aero-theme .panel { border-color:#b8eaff55; background:linear-gradient(180deg,#bdeeff18 0%,#7dc9f40b 24%,#06182bb8 100%),linear-gradient(135deg,#174169aa,#0b1c32cc); box-shadow:inset 0 1px #ffffff77,0 12px 32px #02091666,0 0 22px #55bfff13; backdrop-filter:blur(18px) saturate(145%) }
    body.aero-theme .voice-panel { background:radial-gradient(ellipse at 30% 42%,#37c8e52d,transparent 38%),linear-gradient(180deg,#c6f4ff20,#0c2036bb),linear-gradient(135deg,#17476aaa,#0b1b31dd) }
    body.aero-theme .voice-orb { background:radial-gradient(circle at 38% 25%,#e0fbff99 0,#73d8f855 15%,#0a385dcc 68%,#071426 100%); box-shadow:inset 0 2px 5px #fff9,inset 0 -7px 15px #020916bb,0 0 26px color-mix(in srgb,var(--voice-glow) 52%,transparent) }
    body.aero-theme .voice-orb::before { border-color:#b4f1ff88; box-shadow:0 0 14px #74dcff44 }
    body.aero-theme .voice-orb::after { border-color:#d4f7ff44 }
    body.aero-theme .voice-ring { filter:drop-shadow(0 0 5px var(--voice-glow)) }
    body.aero-theme .performance-card,body.aero-theme .face-value,body.aero-theme .profile,body.aero-theme .entry { border:1px solid #b5e9ff44; background:linear-gradient(180deg,#c8f2ff13,#0a1a2e99); box-shadow:inset 0 1px #ffffff44,0 5px 16px #02091633; backdrop-filter:blur(12px) }
    body.aero-theme .entry { border-left:2px solid var(--cyan) }
    body.aero-theme .tool { border-color:#9de7ff77; background:linear-gradient(180deg,#94e5ff38,#1a557788); color:#e7faff; box-shadow:inset 0 1px #ffffff77 }
    body.aero-theme .setting input,body.aero-theme .setting select,body.aero-theme .setting textarea { border-color:#9fdfff66; background:linear-gradient(180deg,#06192b99,#15344f99); box-shadow:inset 0 2px 6px #02091677,0 1px #ffffff22 }
    body.aero-theme .setting input:focus,body.aero-theme .setting select:focus,body.aero-theme .setting textarea:focus,body.aero-theme .control-button:focus-visible,body.aero-theme .theme-toggle:focus-visible { outline-color:#b8f2ff; box-shadow:0 0 0 3px #68d6ff44 }
    body.aero-theme .control-button { border-color:#a1e5ff77; background:linear-gradient(180deg,#72c8ed55,#174b7488); box-shadow:inset 0 1px #ffffff88,0 3px 9px #02091655 }
    body.aero-theme .control-button:hover { background:linear-gradient(180deg,#a4eaff77,#287bb2aa); box-shadow:inset 0 1px #ffffffbb,0 0 16px #5bcfff44 }
    body.aero-theme .control-button.danger { border-color:#ff9b9b77; background:linear-gradient(180deg,#f58b8b55,#762a3a99) }
    body.aero-theme .terminal-card { border-color:#b8eaff55; background:#061426bb; box-shadow:inset 0 1px #ffffff55,0 8px 24px #02091655; backdrop-filter:blur(14px) }
    body.aero-theme .terminal-output { color:#e1f4ff }
    body.aero-theme { --aero-glass:rgba(116,203,255,.14); --aero-edge:rgba(198,246,255,.72); --aero-prism:linear-gradient(118deg,#c8fbffcc 0%,#77e4ffc2 20%,#b4a5ff9c 43%,#ffd1f28c 62%,#7ceaffbb 82%,#d9fcffcc 100%); background-image:radial-gradient(ellipse at 42% -12%,#8deaff45,transparent 38%),radial-gradient(ellipse at 5% 48%,#3679c833,transparent 36%),radial-gradient(ellipse at 95% 58%,#8b76e526,transparent 34%),linear-gradient(145deg,#173552,#0a1729 60%,#111f35) }
    body.aero-theme .sidebar { background:linear-gradient(165deg,#b8f1ff26 0%,#3b86ba62 14%,#153657a8 54%,#0b1c31c2 100%); box-shadow:inset -1px 0 #e3fbff66,8px 0 36px #02091677,0 0 34px #58cfff16; backdrop-filter:blur(30px) saturate(180%) }
    body.aero-theme .brand-mark { position:relative; overflow:hidden; background:linear-gradient(155deg,#efffffbd 0%,#75dafa88 18%,#19527ccf 58%,#10273fee 100%); box-shadow:inset 0 1px 2px #fff, inset 0 -7px 12px #04132799,0 0 22px #65d8ff66 }
    body.aero-theme .brand-mark::after { content:""; position:absolute; inset:1px 2px 52%; border-radius:10px 10px 50% 50%; background:linear-gradient(180deg,#fff9,transparent); pointer-events:none }
    body.aero-theme .brand-name { color:#f1fcff; text-shadow:0 0 2px #fff,0 0 12px #72dfffaa,0 0 28px #5dbdff66 }
    body.aero-theme .nav-link { border:0; background:linear-gradient(180deg,#e4faff18,#66c5ff0a 48%,#07182c45); box-shadow:none }
    body.aero-theme .nav-link:hover { border:0; background:linear-gradient(180deg,#c5f3ff2a,#57aaff20); box-shadow:0 0 16px #63c8ff22 }
    body.aero-theme .nav-link[aria-current="page"] { border:0; background:linear-gradient(180deg,#e9fcff55 0%,#72d9ff38 8%,#2388c94d 52%,#12446d88 100%); box-shadow:0 0 24px #68dfff44 }
    body.aero-theme .topbar { border-image:linear-gradient(90deg,#84e9ff14,#d7faff99,#8aaaff55,transparent) 1 }
    body.aero-theme .badge { background:linear-gradient(180deg,#e6fcff66 0%,#62cfff44 15%,#155c8cbb 100%); box-shadow:inset 0 1px 2px #fff, inset 0 -1px #7ee8ff99,0 0 20px #56cfff55,0 0 2px #fff }
    body.aero-theme .card,body.aero-theme .panel { position:relative; isolation:isolate; overflow:hidden; border-color:#c3f1ff68; background:linear-gradient(180deg,#d9faff20 0%,#83d8ff08 18%,#0d28435c 100%),linear-gradient(135deg,#22578168,#10264288 52%,#0b1b31a6); box-shadow:inset 0 1px 0 #ffffffa6,inset 0 -1px 0 #78dcff38,inset 1px 0 #c0f1ff22,0 16px 38px #02091677,0 0 28px #55bfff24; backdrop-filter:blur(30px) saturate(185%) }
    body.aero-theme .card::before,body.aero-theme .panel::before { content:""; position:absolute; z-index:0; inset:0; border-radius:inherit; padding:1px; background:var(--aero-prism); -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0); -webkit-mask-composite:xor; mask-composite:exclude; opacity:.43; pointer-events:none }
    body.aero-theme .card::after,body.aero-theme .panel::after { content:""; position:absolute; z-index:0; inset:0; border-radius:inherit; background:linear-gradient(112deg,transparent 8%,#e7fcff0a 22%,#b9efff20 34%,transparent 48%),radial-gradient(ellipse at 48% -15%,#d7faff30,transparent 58%); opacity:.8; pointer-events:none }
    body.aero-theme .card>*,body.aero-theme .panel>* { position:relative; z-index:1 }
    body.aero-theme .card { transition:transform .22s ease,border-color .22s ease,box-shadow .22s ease }
    body.aero-theme .card:hover { transform:translateY(-2px); border-color:#d9f8ffbb; box-shadow:inset 0 1px #fff,0 18px 42px #02091688,0 0 32px #60d9ff38 }
    body.aero-theme .voice-panel { background:radial-gradient(ellipse at 31% 45%,#53e4ff39,transparent 32%),radial-gradient(ellipse at 74% 44%,#9f8cff24,transparent 39%),linear-gradient(180deg,#e1fbff2d,#0c2036ca),linear-gradient(135deg,#1d5680d9,#0b1b31f2) }
    body.aero-theme .voice-orb { background:radial-gradient(ellipse at 38% 19%,#f4ffff 0%,#baf4ffb8 7%,#67d8ff78 18%,transparent 38%),radial-gradient(circle at 50% 50%,#2ba5d6dd 0%,#12527ecf 45%,#08172deF 78%); box-shadow:inset 0 2px 3px #fff,inset 0 -9px 18px #020916dd,0 0 8px #fff,0 0 25px color-mix(in srgb,var(--voice-glow) 72%,transparent),0 0 48px #69dfff55 }
    body.aero-theme .voice-sigil { color:#f6feff; text-shadow:0 0 4px #fff,0 0 14px #9becff,0 0 25px var(--voice-glow) }
    body.aero-theme .voice-orb::before { border-color:#e4fcffcc; box-shadow:0 0 8px #fff8,0 0 20px #74dcff88 }
    body.aero-theme .voice-orb::after { border-color:#c5f4ff80; box-shadow:0 0 24px #60cfff44 }
    body.aero-theme .voice-ring { border-top-color:#f5ffff; border-bottom-color:#94eaffbb; filter:drop-shadow(0 0 3px #d9fbff) drop-shadow(0 0 8px var(--voice-glow)) }
    body.aero-theme .voice-ring.ring-two { border-top-color:#a6eaffaa; border-bottom-color:#d7baff77 }
    body.aero-theme .performance-card,body.aero-theme .face-value,body.aero-theme .profile,body.aero-theme .entry { border-color:#bdefff69; background:linear-gradient(180deg,#dcfaff18,#17375578 45%,#0a1a2e9c); box-shadow:inset 0 1px #ffffff80,inset 0 -1px #7edfff24,0 7px 20px #02091655; backdrop-filter:blur(22px) saturate(175%) }
    body.aero-theme .tool { background:linear-gradient(180deg,#e7fcff62 0%,#69d6ff40 14%,#15537fbf 100%); box-shadow:inset 0 1px #fff, inset 0 -1px #89e8ff80,0 0 12px #4fcfff24 }
    body.aero-theme .setting input,body.aero-theme .setting select,body.aero-theme .setting textarea { border-color:#afeaff88; background:linear-gradient(180deg,#06192bcc,#1b4568d9); box-shadow:inset 0 2px 7px #02091699,inset 0 1px #ffffff40,0 1px #ffffff20 }
    body.aero-theme .setting input:focus,body.aero-theme .setting select:focus,body.aero-theme .setting textarea:focus { border-color:#d4f8ff; box-shadow:inset 0 2px 7px #02091699,0 0 0 3px #68d6ff44,0 0 18px #67dfff44 }
    body.aero-theme .control-button,body.aero-theme .theme-toggle { position:relative; overflow:hidden; background:linear-gradient(180deg,#f0fdff9c 0%,#78dcff70 9%,#277cabcc 56%,#16446dcc 100%); box-shadow:inset 0 1px 1px #fff,inset 0 -1px #86e5ff99,0 4px 12px #02091666,0 0 14px #58cfff2b }
    body.aero-theme .control-button::before,body.aero-theme .theme-toggle::before { content:""; position:absolute; inset:1px 3px 55%; border-radius:inherit; background:linear-gradient(180deg,#fff8,transparent); pointer-events:none }
    body.aero-theme .control-button:hover,body.aero-theme .theme-toggle:hover { border-color:#e1fbff; background:linear-gradient(180deg,#ffffffbb 0%,#9bebff88 12%,#3198cddd 60%,#1b5482ee 100%); box-shadow:inset 0 1px #fff,0 0 21px #63dfff77 }
    body.aero-theme .control-button.danger { background:linear-gradient(180deg,#fff0f088,#f58b8b66 12%,#762a3acc 100%); box-shadow:inset 0 1px #fff9,0 3px 10px #02091666 }
    body.aero-theme .terminal-card { border-color:#c3f1ff68; background:linear-gradient(180deg,#081a2bd0,#061426dc); box-shadow:inset 0 1px #ffffff77,0 10px 28px #02091677,0 0 20px #58cfff20; backdrop-filter:blur(22px) saturate(165%) }
    body.aero-theme .terminal-head { background:linear-gradient(180deg,#bbf2ff20,#0c203650); border-bottom-color:#b8eaff55 }
    body.aero-theme .terminal-output { color:#e8f8ff; text-shadow:0 0 8px #8bdfff20 }
    body.aero-theme { background-image:linear-gradient(#8be5ff08 1px,transparent 1px),linear-gradient(90deg,#8be5ff08 1px,transparent 1px),radial-gradient(ellipse at 42% -12%,#8deaff45,transparent 38%),radial-gradient(ellipse at 5% 48%,#3679c833,transparent 36%),radial-gradient(ellipse at 95% 58%,#8b76e526,transparent 34%),linear-gradient(145deg,#173552,#0a1729 60%,#111f35); background-size:48px 48px,48px 48px,auto,auto,auto,auto }
    body.aero-theme .topbar { position:relative }
    body.aero-theme .eyebrow,.aero-theme .voice-kicker { color:#a5ecff; text-shadow:0 0 12px #61d9ff55 }
    body.aero-theme .eyebrow::before { content:"//"; margin-right:8px; color:#7be4ff; font-weight:800; letter-spacing:.08em }
    body.aero-theme h2 { color:#a8edff; text-shadow:0 0 12px #50d5ff44 }
    body.aero-theme .panel h2::after { content:""; display:block; width:min(190px,42%); height:1px; margin-top:8px; background:linear-gradient(90deg,#75e4ffbb,#9cbdff66,transparent); box-shadow:0 0 8px #68dcff55 }
    body.aero-theme .voice-panel::after { background-image:linear-gradient(112deg,transparent 8%,#e7fcff0a 22%,#b9efff20 34%,transparent 48%),repeating-linear-gradient(0deg,transparent 0 23px,#73deff0a 24px),repeating-linear-gradient(90deg,transparent 0 23px,#73deff0a 24px),radial-gradient(ellipse at 48% -15%,#d7faff30,transparent 58%); opacity:.58 }
    body.aero-theme .voice-core::before { content:""; position:absolute; inset:-10px; border-radius:50%; background:repeating-conic-gradient(from 0deg,#a6f1ffbb 0deg 1deg,transparent 1deg 15deg); -webkit-mask:radial-gradient(farthest-side,transparent calc(100% - 2px),#000 calc(100% - 1.5px)); mask:radial-gradient(farthest-side,transparent calc(100% - 2px),#000 calc(100% - 1.5px)); filter:drop-shadow(0 0 5px #55dfff88); opacity:.66 }
    body.aero-theme .voice-core::after { content:""; position:absolute; inset:17px; border:1px solid #85e7ff42; border-radius:50%; background:linear-gradient(90deg,transparent calc(50% - .5px),#99eaff32 50%,transparent calc(50% + .5px)),linear-gradient(0deg,transparent calc(50% - .5px),#99eaff32 50%,transparent calc(50% + .5px)); box-shadow:0 0 16px #59d8ff22,inset 0 0 16px #59d8ff18; pointer-events:none }
    body.aero-theme .voice-core.is-active::before { animation:hud-reticle 18s linear infinite }
    body.aero-theme .voice-core.is-active::after { border-color:#a9efff88; box-shadow:0 0 22px #59d8ff44,inset 0 0 20px #59d8ff28 }
    body.aero-theme .voice-state { text-shadow:0 0 18px #76ddff33; letter-spacing:.09em }
    body.aero-theme .voice-activity { color:#add2e9 }
    body.aero-theme .performance-card { position:relative; overflow:hidden }
    body.aero-theme .performance-card::after { content:""; position:absolute; top:0; right:12px; width:24px; height:2px; background:#a8f3ff; box-shadow:0 0 8px #5ddcff,0 0 18px #5ddcff88; opacity:.72 }
    body.aero-theme .value { text-shadow:0 0 16px #77deff2b }
    body.aero-theme .nav-icon { font-variant-numeric:tabular-nums }
    @keyframes hud-reticle { to { transform:rotate(360deg) } }
    @media(prefers-reduced-motion:reduce) {
      body.aero-theme .card { transition:none }
      body.aero-theme .card:hover { transform:none }
      body.aero-theme .voice-core.is-active::before { animation:none }
    }
    @media(prefers-reduced-transparency:reduce) {
      body.aero-theme .sidebar { background:linear-gradient(180deg,#205278,#0b1c31) }
      body.aero-theme .card,body.aero-theme .panel,body.aero-theme .performance-card,body.aero-theme .face-value,body.aero-theme .profile,body.aero-theme .entry,body.aero-theme .terminal-card { backdrop-filter:none; background-color:#102640 }
      body.aero-theme .card::after,body.aero-theme .panel::after { opacity:.35 }
    }
    body .sidebar,body .brand-mark,body .nav-link,body .sidebar-foot,body .topbar,
    body .badge,body .theme-toggle,body .card,body .panel,body .performance-card,
    body .tool,body .setting input,body .setting select,body .setting textarea,
    body .control-button,body .face-value,body .profile,body .terminal-card,
    body .terminal-head,body .stream-frame,body .entry {
      border:0 !important;
    }
    body .sidebar { box-shadow:inset -12px 0 24px -24px #70dcff66 }
    body .sidebar-foot { background:linear-gradient(90deg,transparent,#79ddff22,transparent) top/100% 1px no-repeat }
    body .topbar { box-shadow:0 1px 0 #72dfff24 }
    body .badge { box-shadow:0 0 18px #56cfff38 }
    body .card,body .panel { box-shadow:inset 0 1px #d9faff26,0 12px 32px #02091666,0 0 20px #55bfff17 }
    body .performance-card,body .face-value,body .profile,body .terminal-card {
      box-shadow:inset 0 1px #d9faff20,0 6px 18px #02091644;
    }
    body .setting input,body .setting select,body .setting textarea {
      box-shadow:inset 0 2px 7px #02091677,inset 0 1px #ffffff20;
    }
    body .setting input:focus,body .setting select:focus,body .setting textarea:focus,
    body .control-button:focus-visible,body .theme-toggle:focus-visible,
    body .nav-link:focus-visible {
      outline:0;
      box-shadow:0 0 0 2px #8ceaffaa,0 0 18px #5ad8ff55;
    }
    body .entry { box-shadow:inset 3px 0 var(--cyan),0 4px 14px #02091633 }
    body .entry.assistant { box-shadow:inset 3px 0 var(--gold),0 4px 14px #02091633 }
    body .stream-frame { box-shadow:0 0 24px #54cfff24 }
    body .brand-name,body h1,body h2,body .nav-icon,body .runtime-label,
    body .badge,body .label,body .value,body .voice-kicker,body .voice-state,
    body .meta,body .tool-count {
      font-family:"Hack","Liberation Mono",monospace;
      font-variant-numeric:tabular-nums;
    }
    body .brand-name,body h1,body h2,body .voice-kicker,body .label,body .meta {
      text-transform:uppercase;
      letter-spacing:.12em;
    }
    body .brand-name { letter-spacing:.16em }
    body h2 { letter-spacing:.15em }
    body .nav-link { letter-spacing:.025em }
    body .value { letter-spacing:.015em }
    body.aero-theme .sidebar { box-shadow:inset -14px 0 28px -26px #8ceaff99,0 0 32px #58cfff12 }
    body.aero-theme .card,body.aero-theme .panel {
      box-shadow:inset 0 1px #e8fcff35,0 16px 38px #02091677,0 0 26px #55bfff20;
    }
    body.aero-theme .card::before,body.aero-theme .panel::before { opacity:0 }
    body.aero-theme .performance-card,body.aero-theme .face-value,
    body.aero-theme .profile,body.aero-theme .terminal-card {
      box-shadow:inset 0 1px #e8fcff2b,0 7px 20px #02091655;
    }
    body.aero-theme .nav-link[aria-current="page"] {
      box-shadow:inset 3px 0 #9cf0ff,0 0 22px #68dfff35;
    }
    body {
      font-family:"Liberation Sans Narrow","Arial Narrow",sans-serif;
      font-size:13px;
      line-height:1.4;
    }
    body button,body input,body select,body textarea {
      font-family:"Liberation Sans Narrow","Arial Narrow",sans-serif;
    }
    body .brand-name,body h1,body h2,body .nav-icon,body .runtime-label,
    body .badge,body .label,body .value,body .voice-kicker,body .voice-state,
    body .meta,body .tool-count {
      font-family:"Hack","Liberation Sans Narrow",sans-serif;
    }
    body .app-shell { display:block; min-height:100vh }
    body .sidebar {
      position:sticky; z-index:5; top:0; height:auto; min-height:60px;
      flex-direction:row; align-items:center; justify-content:space-between;
      gap:14px; padding:8px clamp(12px,2vw,24px);
      background:linear-gradient(90deg,#0c141ff2,#102238ed);
      backdrop-filter:blur(16px);
    }
    body .brand { flex:none; gap:8px; padding:0 }
    body .brand-mark { width:32px; height:32px; border-radius:9px; font-size:17px }
    body .brand-name { font-size:14px; letter-spacing:.12em }
    body .brand-caption { font-size:9px }
    body .nav-menu {
      display:flex; flex:1; justify-content:center; gap:6px; min-width:0;
      margin:0 clamp(8px,2vw,26px);
    }
    body .nav-link {
      min-width:clamp(115px,15vw,190px); justify-content:center; gap:7px;
      padding:7px 12px; border-radius:8px; font-size:12px;
      text-transform:uppercase; letter-spacing:.08em;
    }
    body .nav-icon { width:auto; font-size:9px }
    body .sidebar-foot { display:none }
    body .content { width:min(1600px,100%); padding:14px clamp(12px,2vw,28px) 16px }
    body .topbar { gap:12px; margin-bottom:12px; padding-bottom:10px }
    body .topbar h1 { font-size:clamp(20px,2vw,27px); letter-spacing:.04em }
    body .subtitle { font-size:11px }
    body .runtime { display:flex; align-items:center; gap:7px }
    body .runtime-label { font-size:9px }
    body .badge,body .theme-toggle { padding:5px 9px; font-size:10px }
    body .page[hidden] { display:none }
    body .page {
      display:grid;
      grid-template-columns:repeat(2,minmax(0,1fr));
      align-items:start; gap:8px;
    }
    body #page-command {
      grid-template-areas:"overview voice conversation" "stats voice conversation" "performance voice activity";
      grid-template-columns:minmax(0,1fr) minmax(260px,.9fr) minmax(0,1.05fr);
      grid-template-rows:76px 58px minmax(105px,.7fr);
      align-items:stretch;
      height:calc(100vh - 166px);
      min-height:0;
      overflow:hidden;
    }
    body #page-debug {
      grid-template-areas:"health health" "konsole konsole" "debug-terminal vault" "errors errors";
      grid-template-columns:minmax(0,1.15fr) minmax(0,.85fr);
      grid-template-rows:auto minmax(0,.8fr) minmax(0,1fr) minmax(65px,.35fr);
      height:calc(100vh - 166px);
      min-height:0;
      align-items:stretch;
      overflow:hidden;
    }
    body #page-debug > .debug-health-panel { grid-area:health }
    body #page-debug > .debug-konsole-panel { grid-area:konsole; min-height:0; display:flex; flex-direction:column }
    body #page-debug > .debug-terminal-panel { grid-area:debug-terminal; min-height:0; display:flex; flex-direction:column }
    body #page-debug > .debug-vault-panel { grid-area:vault; min-height:0; display:flex; flex-direction:column }
    body #page-debug > .debug-errors-panel { grid-area:errors; min-height:0; display:flex; flex-direction:column }
    body .debug-health {
      display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr));
      gap:6px;
    }
    body .debug-check,body .debug-transcript,body .debug-request {
      min-width:0; padding:8px; border:1px solid var(--line); border-radius:8px;
      background:#0e1722; overflow-wrap:anywhere;
    }
    body .debug-check strong { display:block; color:var(--cyan); font-size:11px }
    body .debug-check span,body .debug-request span {
      display:block; margin-top:3px; color:var(--muted); font-size:10px;
    }
    body .debug-list { display:grid; gap:5px; max-height:40vh; overflow:auto }
    body .debug-transcript p { margin:5px 0 0; white-space:pre-wrap; font-size:11px }
    body .debug-terminal-input { display:flex; align-items:end; gap:6px; margin-top:7px }
    body .debug-terminal-input .setting { flex:1; min-width:0 }
    body .debug-terminal { display:flex; flex:1; flex-direction:column; min-height:0; margin-top:7px }
    body .debug-terminal .terminal-output { flex:1; min-height:0; max-height:none; overflow:auto; white-space:pre-wrap; overflow-wrap:anywhere }
    body #debug-transcriptions,body #debug-errors { flex:1; min-height:0; max-height:none }
    body #page-overview { display:contents }
    body #page-overview > section.panel { grid-area:overview }
    body #page-overview > .grid { grid-area:stats }
    body #page-overview > .performance-panel { grid-area:performance }
    body #page-command > .voice-panel { grid-area:voice }
    body #page-conversation { grid-area:conversation }
    body #page-activity { grid-area:activity }
    body .page-section { min-width:0 }
    body #page-overview > section.panel,
    body #page-overview > .grid,
    body #page-overview > .performance-panel { min-width:0; margin:0 }
    body #page-overview .overview-head h2 { flex:none; white-space:nowrap }
    body #page-overview .overview-head > div { min-width:0; text-align:right }
    body #page-command > #page-conversation,body #page-command > #page-activity {
      display:flex; flex-direction:column; min-height:0;
    }
    body #page-command .list { flex:1; max-height:calc(50vh - 106px); min-height:120px }
    body #page-command > .voice-panel {
      display:flex; flex-direction:column; align-self:stretch; justify-content:center;
      gap:8px; min-height:0; margin:0; padding:20px 12px; text-align:center;
      background:radial-gradient(ellipse at 50% 42%,#12303b 0,#111d2a 45%,#101722 100%);
    }
    body #page-command > .voice-panel .voice-core {
      width:150px; height:150px; transform:none; margin:0 auto;
    }
    body #page-command > .voice-panel .voice-orb { width:68px; height:68px }
    body #page-command > .voice-panel .voice-readout { width:100%; max-width:100% }
    body #page-command > .voice-panel .voice-state { font-size:clamp(20px,2vw,27px) }
    body #page-command > .voice-panel .voice-wave { justify-content:center }
    body #page-command > #page-conversation .panel,
    body #page-command > #page-activity .panel { flex:1 }
    body #page-debug .debug-konsole-panel > .panel {
      display:flex; flex:1; flex-direction:column; min-height:0; padding:8px;
    }
    body #page-debug .debug-konsole-panel .stream-note { display:none }
    body #page-debug .terminal-list {
      grid-template-columns:repeat(2,minmax(0,1fr));
      grid-auto-rows:minmax(90px,1fr); flex:1; min-height:0;
      gap:4px; margin-top:4px; max-height:none; overflow:auto;
    }
    body #page-debug .terminal-card { display:flex; flex-direction:column; min-height:0 }
    body #page-debug .terminal-head { gap:3px 6px; padding:3px 5px; font-size:8px }
    body #page-debug .terminal-output {
      flex:1; max-height:none; min-height:0; padding:4px;
      font-size:8px; line-height:1.2;
    }
    body #page-systems {
      grid-template-areas:"settings";
      grid-template-columns:minmax(0,1fr);
      grid-template-rows:minmax(0,1fr);
    }
    body #page-systems > #page-settings {
      display:grid; grid-area:settings; grid-template-columns:repeat(2,minmax(0,1fr));
      align-items:start; gap:8px;
    }
    body #page-settings > article.panel { min-width:0; margin-top:0 !important }
    body #page-settings > article.panel:first-child { grid-column:1/-1 }
    body #page-settings > article.panel:first-child .settings-grid { grid-template-columns:repeat(5,minmax(0,1fr)) }
    body #page-settings > article.panel:last-child .settings-grid { grid-template-columns:repeat(3,minmax(0,1fr)) }
    body .page-intro { margin:-2px 0 8px; font-size:11px }
    body .panel { padding:10px; border-radius:10px }
    body h2 { margin-bottom:7px; font-size:10px; letter-spacing:.1em }
    body .voice-panel { min-height:96px; margin-bottom:0; gap:18px }
    body .voice-core { transform:scale(.65) }
    body .voice-state { font-size:20px }
    body .voice-activity { font-size:11px; min-height:18px }
    body .voice-wave { margin-top:4px; height:14px }
    body .overview-head { gap:6px; margin-bottom:6px }
    body .tool-count { font-size:9px }
    body .tools { gap:4px }
    body .tool { padding:2px 6px; font-size:9px }
    body .grid { gap:5px; margin-top:0 }
    body .card { min-height:50px; padding:6px 8px }
    body .label,body .performance-card .label { font-size:9px }
    body .value { margin-top:1px; font-size:13px }
    body .performance-panel { margin-top:0 }
    body .performance-grid { gap:5px }
    body .performance-card { padding:5px }
    body .performance-card .value { font-size:12px }
    body .performance-detail { font-size:8px }
    body .settings-grid { gap:6px }
    body .setting { gap:2px; font-size:9px; line-height:1.25 }
    body .setting input,body .setting select,body .setting textarea {
      min-height:27px; padding:4px 6px; border-radius:5px; font-size:10px;
    }
    body .setting textarea { min-height:36px }
    body .setting.check { gap:5px; padding-top:10px }
    body #twilio-form .setting-options {
      display:flex; grid-column:1/-1; flex-wrap:wrap; align-items:center;
      gap:3px 12px;
    }
    body #twilio-form .setting-options .setting.check { padding:2px 0; white-space:nowrap }
    body #page-settings details { margin:0 0 6px; color:var(--muted); font-size:9px; line-height:1.3 }
    body #page-settings details summary { cursor:pointer; color:#a9c5dd }
    body #page-settings details p { margin:4px 0 0 }
    body .control-row { gap:5px; margin-top:7px }
    body .control-button { padding:5px 7px; border-radius:5px; font-size:9px }
    body .control-message,body .stream-note { font-size:9px; line-height:1.3 }
    body .face-summary { gap:5px; margin-bottom:6px }
    body .face-value { padding:5px; border-radius:6px }
    body .profiles { gap:4px; margin-top:6px }
    body .profile { gap:6px; padding:5px 6px }
    body .profile-info { font-size:10px }
    body .list { gap:5px; max-height:calc(100vh - 180px); min-height:100px }
    body .entry { padding:5px 7px; font-size:10px }
    body .meta { font-size:9px }
    body .terminal-list { gap:6px; margin-top:6px }
    body .terminal-head { gap:5px; padding:5px 7px; font-size:9px }
    body .terminal-output { max-height:34vh; padding:6px; font-size:9px }
    body .stream-frame { max-height:42vh }
    body footer { margin-top:6px; font-size:8px }
    body.aero-theme .nav-link[aria-current="page"] {
      box-shadow:inset 0 -2px #9cf0ff,0 0 18px #68dfff30;
    }
    @media(max-width:850px) {
      body .sidebar { position:sticky; gap:8px; padding:7px 10px }
      body .brand-caption { display:none }
      body .nav-menu { justify-content:flex-end; margin:0; gap:4px }
      body .nav-link { min-width:0; padding:7px 9px; font-size:10px }
      body .content { padding:12px 10px }
      body #page-debug {
        grid-template-areas:"health" "konsole" "debug-terminal" "vault" "errors";
        grid-template-columns:minmax(0,1fr);
        grid-template-rows:auto minmax(220px,40vh) minmax(260px,45vh) auto auto;
        height:auto;
        min-height:0;
        overflow:visible;
      }
      body #page-debug > .debug-health-panel,
      body #page-debug > .debug-konsole-panel,
      body #page-debug > .debug-terminal-panel,
      body #page-debug > .debug-vault-panel,
      body #page-debug > .debug-errors-panel { grid-column:auto }
    }
    @media(max-width:600px) {
      body .sidebar { flex-wrap:wrap }
      body .brand { flex:1 }
      body .nav-menu { order:2; flex:1 0 100%; justify-content:stretch }
      body .nav-link { flex:1; gap:4px; padding:7px 4px; font-size:9px; letter-spacing:.04em }
      body .nav-icon { font-size:8px }
      body .runtime-label { display:none }
      body .page { grid-template-columns:minmax(0,1fr) }
      body #page-command {
        grid-template-areas:"voice" "overview" "conversation" "activity";
        grid-template-columns:minmax(0,1fr);
        grid-template-rows:auto;
        height:auto;
        min-height:0;
        overflow:visible;
      }
      body .debug-terminal-input { align-items:stretch; flex-direction:column }
      body .debug-terminal { min-height:220px }
      body #page-command > #page-overview {
        display:flex; flex-direction:column; gap:8px; grid-area:auto;
      }
      body #page-command > .voice-panel { min-height:220px }
      body #page-command > .voice-panel .voice-core { width:124px; height:124px }
      body #page-command > .voice-panel .voice-orb { width:60px; height:60px }
      body #page-debug .terminal-list {
        grid-template-columns:minmax(0,1fr); max-height:28vh;
      }
      body #page-debug .terminal-output { max-height:18vh }
      body #page-systems > #page-settings { grid-template-columns:minmax(0,1fr) }
      body #page-systems {
        grid-template-areas:"settings";
        grid-template-columns:minmax(0,1fr);
        grid-template-rows:auto;
      }
      body #page-settings > article.panel:first-child { grid-column:auto }
      body #page-settings > article.panel:first-child .settings-grid { grid-template-columns:repeat(2,minmax(0,1fr)) }
      body #page-settings > article.panel:first-child .settings-grid,
      body #page-settings > article.panel:last-child .settings-grid { grid-template-columns:repeat(2,minmax(0,1fr)) }
      body .performance-grid { grid-template-columns:repeat(2,minmax(0,1fr)) }
    }
    @media(max-width:1050px) and (min-width:601px) {
      body #page-settings > article.panel:first-child .settings-grid { grid-template-columns:repeat(4,minmax(0,1fr)) }
      body #page-settings > article.panel:last-child .settings-grid { grid-template-columns:repeat(3,minmax(0,1fr)) }
    }
    @media(max-height:800px) and (min-width:851px) {
      body .content { padding-top:9px; padding-bottom:8px }
      body .topbar { margin-bottom:7px; padding-bottom:6px }
      body .topbar h1 { font-size:20px }
      body .voice-panel { min-height:82px }
      body .voice-core { transform:scale(.55) }
      body .page { gap:6px }
      body #page-command .list { max-height:calc(50vh - 82px); min-height:90px }
      body #page-debug .terminal-list { max-height:none }
      body #page-debug .terminal-output { max-height:none; min-height:0 }
      body #page-command > .voice-panel { min-height:0; padding:10px 8px }
      body #page-command > .voice-panel .voice-core { width:116px; height:116px; transform:none }
      body #page-command > .voice-panel .voice-orb { width:52px; height:52px }
      body .terminal-output { max-height:28vh }
      body #page-settings > article.panel { padding:8px }
      body #page-settings .settings-grid { gap:4px }
      body #page-settings .setting { line-height:1.15 }
      body #page-settings textarea { height:29px; min-height:29px; padding-block:2px }
      body #twilio-form .setting-options { gap:1px 8px }
    }
    @media(max-height:620px) and (min-width:851px) {
      body .brand-caption,body .runtime-label { display:none }
      body .sidebar { min-height:48px; padding-block:5px }
      body .content { padding-top:6px }
      body .topbar { margin-bottom:5px; padding-bottom:4px }
      body .voice-panel { min-height:68px }
      body .voice-core { transform:scale(.45) }
      body #page-command > .voice-panel .voice-core { width:96px; height:96px; transform:none }
      body #page-command > .voice-panel .voice-orb { width:44px; height:44px }
      body .performance-detail { display:none }
      body #page-command .list { max-height:calc(50vh - 65px); min-height:70px }
      body #page-debug .terminal-list { max-height:none }
      body #page-debug .terminal-output { max-height:none; min-height:0 }
    }
    @media(max-width:380px) {
      body .settings-grid { grid-template-columns:minmax(0,1fr) }
      body .topbar { align-items:flex-start }
      body .runtime { flex-wrap:wrap; justify-content:flex-end }
    }
    body:not(.aero-theme) {
      background:
        radial-gradient(ellipse at 50% 36%,#1b49604d,transparent 42%),
        radial-gradient(ellipse at 8% 82%,#16406b35,transparent 38%),
        radial-gradient(ellipse at 94% 76%,#41336c2e,transparent 34%),
        linear-gradient(145deg,#101d2d,#080e18 62%,#111b2b);
      background-attachment:fixed;
    }
    body .panel,body.aero-theme .panel,
    body .card,body.aero-theme .card {
      background:linear-gradient(145deg,rgba(147,210,255,.085),rgba(20,39,60,.44));
      backdrop-filter:blur(16px) saturate(145%);
      box-shadow:inset 0 1px rgba(224,247,255,.16),0 12px 30px rgba(0,6,16,.22);
    }
    body .performance-card,body.aero-theme .performance-card,
    body .face-value,body.aero-theme .face-value,
    body .profile,body.aero-theme .profile,
    body .entry,body.aero-theme .entry,
    body .terminal-card,body.aero-theme .terminal-card {
      background:linear-gradient(145deg,rgba(132,202,249,.075),rgba(7,20,34,.43));
      backdrop-filter:blur(12px) saturate(140%);
      box-shadow:inset 0 1px rgba(224,247,255,.12),0 6px 18px rgba(0,6,16,.18);
    }
    body .setting input,body.aero-theme .setting input,
    body .setting select,body.aero-theme .setting select,
    body .setting textarea,body.aero-theme .setting textarea {
      background:rgba(5,16,29,.48);
      backdrop-filter:blur(8px);
    }
    body .tool,body.aero-theme .tool {
      background:rgba(15,48,70,.46);
      backdrop-filter:blur(8px);
    }
    body .terminal-head,body.aero-theme .terminal-head {
      background:rgba(87,151,192,.1);
    }
    body.aero-theme .panel,body.aero-theme .card,
    body.aero-theme .performance-card,body.aero-theme .face-value,
    body.aero-theme .profile,body.aero-theme .entry,
    body.aero-theme .terminal-card,body.aero-theme .stream-frame {
      background-color:rgba(9,24,41,.2);
      background-image:
        linear-gradient(180deg,rgba(177,231,255,.055),rgba(8,21,36,.12)),
        radial-gradient(ellipse at 50% 0,rgba(71,181,223,.11),transparent 72%);
      backdrop-filter:blur(7px) saturate(135%);
      box-shadow:inset 0 1px rgba(220,247,255,.13),0 8px 26px rgba(0,7,18,.16);
    }
    body.aero-theme .panel::after,body.aero-theme .card::after {
      background-image:
        linear-gradient(112deg,transparent 8%,rgba(231,252,255,.035) 22%,rgba(185,239,255,.09) 34%,transparent 48%),
        repeating-linear-gradient(0deg,transparent 0 23px,rgba(115,222,255,.045) 24px),
        repeating-linear-gradient(90deg,transparent 0 23px,rgba(115,222,255,.045) 24px),
        radial-gradient(ellipse at 48% -15%,rgba(215,250,255,.1),transparent 58%);
      opacity:.8;
    }
    body.aero-theme .performance-card,body.aero-theme .face-value,
    body.aero-theme .profile,body.aero-theme .entry,
    body.aero-theme .terminal-card,body.aero-theme .stream-frame {
      background-image:
        linear-gradient(180deg,rgba(177,231,255,.045),rgba(8,21,36,.1)),
        radial-gradient(ellipse at 50% 0,rgba(71,181,223,.08),transparent 72%);
      backdrop-filter:blur(5px) saturate(130%);
    }
    body.aero-theme .setting input,body.aero-theme .setting select,
    body.aero-theme .setting textarea {
      background:rgba(5,16,29,.34);
      backdrop-filter:blur(5px);
      box-shadow:inset 0 1px rgba(220,247,255,.14),inset 0 2px 7px rgba(2,9,22,.55);
    }
    body.aero-theme .tool {
      background:rgba(13,50,73,.34);
      backdrop-filter:blur(5px);
      box-shadow:inset 0 1px rgba(220,247,255,.2),0 0 12px rgba(79,207,255,.14);
    }
    body.aero-theme .terminal-head {
      background:rgba(87,151,192,.07);
      backdrop-filter:blur(5px);
    }
    body.aero-theme .sidebar {
      background:linear-gradient(180deg,rgba(17,48,68,.82),rgba(7,23,38,.78));
      backdrop-filter:blur(16px) saturate(135%);
      box-shadow:inset 0 -1px rgba(168,224,242,.12),0 8px 28px rgba(0,8,18,.18);
    }
    body.aero-theme .nav-link {
      background:linear-gradient(180deg,rgba(72,152,184,.16),rgba(8,27,45,.28));
      box-shadow:inset 0 1px rgba(201,240,250,.1);
    }
    body.aero-theme .panel,body.aero-theme .card {
      background-color:rgba(16,23,34,.55);
      background-image:
        linear-gradient(145deg,rgba(17,29,42,.68),rgba(16,23,34,.74));
      backdrop-filter:blur(8px) brightness(.78) saturate(118%);
      box-shadow:inset 0 1px rgba(207,239,250,.12),0 8px 26px rgba(0,7,18,.16);
    }
    body.aero-theme .performance-card,body.aero-theme .face-value,
    body.aero-theme .profile,body.aero-theme .entry,
    body.aero-theme .terminal-card,body.aero-theme .stream-frame {
      background-color:rgba(16,23,34,.48);
      background-image:
        linear-gradient(145deg,rgba(17,29,42,.58),rgba(16,23,34,.64));
      backdrop-filter:blur(6px) brightness(.78) saturate(115%);
      box-shadow:inset 0 1px rgba(207,239,250,.11),0 6px 18px rgba(0,7,18,.14);
    }
    body.aero-theme .setting input,body.aero-theme .setting select,
    body.aero-theme .setting textarea {
      background:rgba(5,16,29,.5);
      backdrop-filter:blur(5px);
      box-shadow:inset 0 1px rgba(207,239,250,.12),inset 0 2px 7px rgba(2,9,22,.48);
    }
    body.aero-theme .tool {
      background:linear-gradient(180deg,rgba(72,164,194,.19),rgba(7,28,46,.34));
      box-shadow:inset 0 1px rgba(207,239,250,.14),0 0 10px rgba(79,207,255,.1);
    }
    body.aero-theme .panel::after,body.aero-theme .card::after {
      background-image:
        linear-gradient(112deg,transparent 8%,rgba(231,252,255,.025) 22%,rgba(185,239,255,.055) 34%,transparent 48%),
        repeating-linear-gradient(0deg,transparent 0 23px,rgba(115,222,255,.045) 24px),
        repeating-linear-gradient(90deg,transparent 0 23px,rgba(115,222,255,.045) 24px),
        radial-gradient(ellipse at 48% -15%,rgba(215,250,255,.06),transparent 58%);
      opacity:.5;
    }
    @media(prefers-reduced-transparency:reduce) {
      body:not(.aero-theme) .panel,body:not(.aero-theme) .card,
      body:not(.aero-theme) .performance-card,body:not(.aero-theme) .face-value,
      body:not(.aero-theme) .profile,body:not(.aero-theme) .entry,
      body:not(.aero-theme) .terminal-card {
        backdrop-filter:none;
        background:#132237;
      }
      body:not(.aero-theme) .setting input,body:not(.aero-theme) .setting select,
      body:not(.aero-theme) .setting textarea { backdrop-filter:none; background:#0b141f }
    }
    @media(prefers-reduced-transparency:reduce) {
      body.aero-theme .panel,body.aero-theme .card,
      body.aero-theme .performance-card,body.aero-theme .face-value,
      body.aero-theme .profile,body.aero-theme .entry,
      body.aero-theme .terminal-card,body.aero-theme .stream-frame {
        backdrop-filter:none;
        background-color:#102640;
      }
      body.aero-theme .setting input,body.aero-theme .setting select,
      body.aero-theme .setting textarea { backdrop-filter:none; background:#0b1b2d }
    }
  </style>
</head>
<body>
  <div class="app-shell">
    <aside class="sidebar">
      <div class="brand"><div class="brand-mark" aria-hidden="true">J</div><div><div class="brand-name">JARVIS</div><div class="brand-caption">Local assistant</div></div></div>
      <nav class="nav-menu" aria-label="Dashboard pages">
        <a class="nav-link" href="#command" data-page="command" aria-current="page"><span class="nav-icon" aria-hidden="true">01</span><span>Command</span></a>
        <a class="nav-link" href="#vision" data-page="vision"><span class="nav-icon" aria-hidden="true">02</span><span>Vision</span></a>
        <a class="nav-link" href="#systems" data-page="systems"><span class="nav-icon" aria-hidden="true">03</span><span>Systems</span></a>
        <a class="nav-link" href="#debug" data-page="debug"><span class="nav-icon" aria-hidden="true">04</span><span>Debug</span></a>
      </nav>
      <div class="sidebar-foot"><span class="local-dot" aria-hidden="true"></span><span>Running on this computer</span></div>
    </aside>
    <main class="content" id="main-content">
      <header class="topbar">
        <div><div class="eyebrow">JARVIS control center</div><h1 id="page-title">Overview</h1><p id="page-subtitle" class="subtitle">Live runtime status and available capabilities.</p></div>
        <div class="runtime"><span class="runtime-label">Runtime status</span><div id="status" class="badge">Starting</div><button class="theme-toggle" id="theme-toggle" type="button" aria-pressed="false">Aero · Off</button></div>
      </header>

      <section class="page" id="page-command" data-title="Command" data-subtitle="JARVIS status, conversation, and runtime activity.">
       <section class="page-section" id="page-overview">
        <section class="panel">
          <div class="overview-head"><h2>System overview</h2><div><span id="tool-count" class="tool-count">Loading tools…</span><span id="telegram-status" class="tool-count"> · Telegram: not configured</span></div></div>
          <div id="tools" class="tools"><span class="muted">Waiting for JARVIS startup…</span></div>
        </section>
        <section class="grid">
          <article class="card"><div class="label">Active model</div><div id="model" class="value">qwen3.5:4b</div></article>
          <article class="card"><div class="label">Effort mode</div><div id="mode" class="value">FAST</div></article>
          <article class="card"><div class="label">Current activity</div><div id="activity" class="value">Starting JARVIS</div></article>
        </section>
        <article class="panel performance-panel">
          <div class="overview-head"><h2>Computer performance</h2><span class="tool-count">Live · refreshes every 1.2 seconds</span></div>
          <div class="performance-grid">
            <div class="performance-card"><div class="label">CPU usage</div><div id="perf-cpu" class="value">Sampling…</div><div class="performance-detail">Overall processor utilization</div></div>
            <div class="performance-card"><div class="label">Memory usage</div><div id="perf-memory" class="value">Loading…</div><div id="perf-memory-detail" class="performance-detail"></div></div>
            <div class="performance-card"><div class="label">Disk usage · /</div><div id="perf-disk" class="value">Loading…</div><div id="perf-disk-detail" class="performance-detail"></div></div>
            <div class="performance-card"><div class="label">System load · 1/5/15 min</div><div id="perf-load" class="value">Loading…</div><div id="perf-uptime" class="performance-detail"></div></div>
          </div>
        </article>
       </section>

      <article class="panel voice-panel" aria-live="polite">
        <div class="voice-core" id="voice-core" aria-hidden="true">
          <div class="voice-ring"></div><div class="voice-ring ring-two"></div>
          <div class="voice-orb"><span class="voice-sigil">J</span></div>
        </div>
        <div class="voice-readout">
          <div class="voice-kicker">Neural voice interface</div>
          <div class="voice-state" id="voice-state">Standby</div>
          <div class="voice-activity" id="voice-activity">Waiting for JARVIS status…</div>
          <div class="voice-wave" id="voice-wave" aria-hidden="true"></div>
        </div>
      </article>

      <section class="page-section" id="page-conversation">
        <article class="panel"><h2>Recent conversation</h2><div id="messages" class="list"><div class="empty">Waiting for conversation…</div></div></article>
      </section>

      <section class="page-section" id="page-activity">
        <article class="panel"><h2>Recent activity</h2><div id="events" class="list"><div class="empty">No activity yet.</div></div></article>
      </section>

      </section>

      <section class="page" id="page-vision" data-title="Vision" data-subtitle="Local camera stream and face recognition.">
      <section class="page-section" id="page-camera">
        <article class="panel">
          <h2>Motion camera</h2>
          <div class="stream-frame"><img src="http://localhost:8081/0/stream" alt="Live motion camera stream" onerror="document.getElementById('stream-status').textContent='Stream unavailable at localhost:8081/0/stream'"></div>
          <div id="stream-status" class="stream-note">Live stream: localhost:8081/0/stream</div>
        </article>
      </section>

      <section class="page-section" id="page-recognition">
        <article class="panel">
          <h2>Facial recognition · Local</h2>
          <div class="face-summary">
            <div class="face-value"><div class="label">Status</div><div id="face-status" class="value">Unavailable</div></div>
            <div class="face-value"><div class="label">Recognized user</div><div id="face-identity" class="value">None</div></div>
            <div class="face-value"><div class="label">Enrolled profiles</div><div id="face-count" class="value">0</div></div>
          </div>
          <div id="face-message" class="muted">Face recognition is not configured.</div>
          <div id="face-profile-info" class="profile-info"></div>
          <form id="enroll-form">
            <div class="settings-grid">
              <label class="setting">Name<input name="name" maxlength="80" required placeholder="Profile name"></label>
              <label class="setting">Profile details<input name="info" maxlength="500" placeholder="Optional user information"></label>
              <label class="setting">Permissions<select name="role"><option value="guest">Guest · limited tools</option><option value="user" selected>User · standard tools</option><option value="admin">Admin · elevated tools require terminal confirmation and sudo</option></select></label>
            </div>
            <div class="control-row"><button class="control-button" type="submit">Enroll from camera</button><button class="control-button danger" id="cancel-enrollment" type="button">Cancel enrollment</button><span id="enroll-message" class="control-message"></span></div>
          </form>
          <div class="control-row"><button class="control-button" id="face-start" type="button">Start recognition</button><button class="control-button danger" id="face-stop" type="button">Stop recognition</button></div>
          <div id="profiles" class="profiles"></div>
          <div class="stream-note">Profiles and samples stay under ~/.config/jarvis/faces. Face matches only select a permissions profile; they do not prove who spoke. Admin commands still require typed approval and OS sudo authentication.</div>
        </article>
      </section>
      </section>

      <section class="page" id="page-systems" data-title="Systems" data-subtitle="Configuration, messaging integrations, and runtime settings.">
      <section class="page-section" id="page-settings">
        <article class="panel">
          <h2>Assistant settings</h2>
          <form id="settings-form">
            <div class="settings-grid">
              <label class="setting">Active model mode<select name="mode"><option value="fast">Fast · 4B</option><option value="normal">Normal · 9B</option><option value="deep">Deep · 14B</option></select></label>
              <label class="setting">Wake phrase<input name="wake_word" maxlength="50" required></label>
              <label class="setting">TTS voice<select name="tts_voice"><option>bm_george</option><option>bm_fable</option><option>bm_lewis</option><option>bm_daniel</option></select></label>
              <label class="setting">Speech speed<input name="tts_speed" type="number" min="0.5" max="1.5" step="0.05"></label>
              <label class="setting">Motion announcement cooldown (seconds)<input name="motion_cooldown" type="number" min="10" max="3600" step="10"></label>
              <label class="setting">Default weather location<input name="default_location" maxlength="100"></label>
              <label class="setting">Speech recognition model (restart to apply)<select name="whisper_model"><option>tiny.en</option><option>base.en</option><option>small.en</option></select></label>
              <label class="setting">Model keep-alive<select name="keep_alive"><option>30s</option><option>1m</option><option>5m</option><option>10m</option><option>30m</option><option>1h</option></select></label>
              <label class="setting">Inbound-call model (Ollama tag)<input name="twilio_voice_model" maxlength="100" required pattern="[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}" title="Enter an Ollama model tag, for example qwen3:1.7b"><span>Model must already be installed in Ollama. Changes apply immediately.</span></label>
              <label class="setting">Maximum agent tool rounds<input name="max_agent_steps" type="number" min="1" max="10" step="1"></label>
              <label class="setting">Conversation history turns<input name="max_history" type="number" min="2" max="20" step="1"></label>
              <label class="setting">Remembered fact limit<input name="max_facts" type="number" min="10" max="200" step="10"></label>
              <label class="setting">Motion event polling (seconds)<input name="motion_poll" type="number" min="1" max="30" step="1"></label>
              <label class="setting">Silence before command ends (seconds)<input name="command_silence_seconds" type="number" min="0.5" max="5" step="0.25"></label>
              <label class="setting">Maximum voice command duration (seconds)<input name="command_max_seconds" type="number" min="5" max="60" step="1"></label>
              <label class="setting">Away time before goodbye (seconds)<input name="presence_leave_seconds" type="number" min="30" max="600" step="10"></label>
              <label class="setting check"><input name="wake_word_enabled" type="checkbox"> Voice activation enabled</label>
              <label class="setting check"><input name="motion_announce" type="checkbox"> Motion announcements enabled</label>
              <label class="setting check"><input name="presence_announce" type="checkbox"> Arrival and departure announcements enabled</label>
            </div>
            <div class="control-row"><button class="control-button" type="submit">Save settings</button><span id="settings-message" class="control-message"></span></div>
          </form>
        </article>
        <article class="panel" style="margin-top:14px">
          <h2>Telegram bot</h2>
          <details><summary>Token storage and access details</summary><p>The bot token is stored in ~/.config/jarvis/telegram.json with owner-only permissions. Leave the token blank to keep the saved token. An empty allowed-user list permits any private Telegram user; add numeric user IDs to restrict access.</p></details>
          <form id="telegram-form">
            <div class="settings-grid">
              <label class="setting">Bot token<input name="bot_token" type="password" autocomplete="new-password" placeholder="Enter Telegram bot token"></label>
              <label class="setting">Allowed Telegram user IDs · one per line<textarea name="allowed_user_ids" rows="3" placeholder="123456789"></textarea></label>
              <label class="setting check"><input name="enabled" type="checkbox"> Enable Telegram bot</label>
            </div>
            <div class="control-row"><button class="control-button" type="submit">Save Telegram settings</button><span id="telegram-message" class="control-message"></span></div>
          </form>
        </article>
        <article class="panel" style="margin-top:14px">
          <h2>Twilio SMS and VoIP voice</h2>
          <details><summary>Connection and call-routing details</summary><p>Credentials stay in ~/.config/jarvis/twilio.json. The listener speaks HTTP; use a TLS-terminating HTTPS proxy/tunnel. Keep Loopback for a proxy on this computer; select All interfaces when another device/router forwards HTTP to this computer.</p><p>Secretary mode routes calls from any non-blocked number to JARVIS; SMS stays allowlist-only, and the blocklist takes precedence. Google Maps location links are saved only from the configured, allowlisted owner number.</p></details>
          <form id="twilio-form">
            <div class="settings-grid">
              <label class="setting">Account SID<input name="account_sid" autocomplete="off" placeholder="AC…"></label>
              <label class="setting">Auth Token<input name="auth_token" type="password" autocomplete="new-password" placeholder="Leave blank to keep saved token"></label>
              <label class="setting">Twilio phone number<input name="phone_number" placeholder="+15551234567"></label>
              <label class="setting">Public HTTPS webhook origin<input name="webhook_url" placeholder="https://your-public-host.example"></label>
              <label class="setting">Webhook network binding<select name="webhook_bind"><option value="loopback">Loopback only · local reverse proxy</option><option value="all_interfaces">All interfaces · router forwarding</option></select></label>
              <label class="setting">Allowed phone numbers · E.164<textarea name="allowed_numbers" rows="3" placeholder="+15551234567, one number per line"></textarea></label>
              <label class="setting">Blocked phone numbers · E.164<textarea name="blocked_numbers" rows="3" placeholder="+15551234567, one number per line"></textarea></label>
              <label class="setting">Location-update owner number · must be allowlisted<input name="location_owner_number" placeholder="+15551234567"></label>
              <label class="setting">Connection-error alert number · must be allowlisted<input name="connection_alert_number" placeholder="+15551234567"></label>
              <div class="setting-options">
                <label class="setting check"><input name="enabled" type="checkbox"> Enable Twilio</label>
                <label class="setting check"><input name="inbound_sms" type="checkbox"> Allow inbound SMS</label>
                <label class="setting check"><input name="inbound_voice" type="checkbox"> Allow inbound voice</label>
                <label class="setting check"><input name="secretary_mode" type="checkbox"> Secretary mode</label>
                <label class="setting check"><input name="outbound_sms" type="checkbox"> Allow outbound SMS</label>
                <label class="setting check"><input name="outbound_voice" type="checkbox"> Allow outbound voice calls</label>
              </div>
            </div>
            <div id="twilio-webhook-paths" class="stream-note"></div>
            <div class="control-row"><button class="control-button" type="submit">Save Twilio settings</button><span id="twilio-message" class="control-message"></span></div>
          </form>
        </article>
      </section>
      </section>

      <section class="page" id="page-debug" data-title="Debug" data-subtitle="Local health checks, private voice transcripts, and an isolated workspace terminal.">
        <article class="panel debug-health-panel">
          <div class="overview-head"><h2>System health</h2><div class="control-row"><span id="debug-updated" class="control-message">Not checked yet</span><button class="control-button" id="debug-refresh" type="button">Refresh checks</button></div></div>
          <div id="debug-health" class="debug-health"><div class="empty">Loading diagnostic checks…</div></div>
        </article>
        <section class="page-section debug-konsole-panel" id="page-terminals">
          <article class="panel">
            <div class="overview-head"><h2>JARVIS Terminal · Konsole sessions</h2><span id="terminal-status" class="muted">Loading terminal sessions…</span></div>
            <p class="stream-note">Read-only view of open Konsole sessions. This panel displays existing terminal output but does not send commands or keystrokes.</p>
            <div id="terminal-list" class="terminal-list"></div>
          </article>
        </section>
        <article class="panel debug-terminal-panel">
          <div class="overview-head"><h2>Isolated workspace terminal</h2><span id="debug-admin-status" class="control-message">Stopped</span></div>
          <p class="stream-note">Runs in a short-lived container with only <code>~/jarvis</code> mounted read-write. The container has no network, host home, sudo, or host control socket; closing it or 15 minutes of inactivity stops it. Requires Podman or Docker and the local <code>jarvis-debug:latest</code> image.</p>
          <div class="control-row">
            <button class="control-button" id="debug-terminal-start" type="button">Start isolated terminal</button>
            <button class="control-button danger" id="debug-terminal-close" type="button" disabled>Stop container</button>
            <button class="control-button" id="debug-terminal-interrupt" type="button" disabled>Ctrl+C</button>
          </div>
          <form id="debug-terminal-input" class="debug-terminal-input">
            <label class="setting">Command
              <input name="command" type="text" maxlength="4096" autocomplete="off" spellcheck="false" placeholder="Start the isolated terminal first" required disabled>
            </label>
            <button class="control-button" type="submit" disabled>Send</button>
          </form>
          <div class="terminal-card debug-terminal">
            <div class="terminal-head"><strong id="debug-terminal-title">Container shell · ~/jarvis</strong><span id="debug-terminal-time">Waiting</span></div>
            <pre id="debug-terminal-output" class="terminal-output">Start an isolated container to open a terminal in ~/jarvis.</pre>
          </div>
        </article>
        <article class="panel debug-vault-panel">
          <div class="overview-head"><h2>Private voice vault</h2><span id="vault-status" class="tool-count">Loading…</span></div>
          <p class="stream-note">Audio and transcript files remain on this computer under owner-only permissions; audio files are never served by the dashboard.</p>
          <div id="debug-transcriptions" class="debug-list"><div class="empty">Loading transcripts…</div></div>
        </article>
        <article class="panel debug-errors-panel">
          <div class="overview-head"><h2>Recent errors</h2></div>
          <div id="debug-errors" class="debug-list"><div class="empty">No errors recorded.</div></div>
        </article>
      </section>
      <footer>Served locally at localhost:8766 · refreshes automatically</footer>
    </main>
  </div>
  <script>
    let terminalRefreshPending=false;
    let debugTerminalToken="";
    let debugTerminalCursor=0;
    let debugTerminalPolling=false;
    let debugTerminalFinished=false;
    function selectPage(id){
      const groups={overview:"command",conversation:"command",activity:"command",
        camera:"vision",recognition:"vision",terminals:"debug",settings:"systems"};
      const pageId=groups[id]||id;
      const page=document.getElementById(`page-${pageId}`)||document.getElementById("page-command");
      for(const item of document.querySelectorAll(".page"))item.hidden=item!==page;
      for(const link of document.querySelectorAll(".nav-link")){
        if(link.dataset.page===page.id.slice(5))link.setAttribute("aria-current","page");
        else link.removeAttribute("aria-current");
      }
      document.getElementById("page-title").textContent=page.dataset.title;
      document.getElementById("page-subtitle").textContent=page.dataset.subtitle;
      document.title=`${page.dataset.title} · JARVIS`;
      if(pageId==="debug"){refreshTerminals();refreshDebug();}
    }
    function syncPageFromHash(){selectPage(window.location.hash.slice(1)||"overview");}
    window.addEventListener("hashchange",syncPageFromHash);
    syncPageFromHash();
    const put=(id,value)=>document.getElementById(id).textContent=value||"—";
    const themeToggle=document.getElementById("theme-toggle");
    function setAeroTheme(enabled,persist=false){
      document.body.classList.toggle("aero-theme",enabled);
      themeToggle.setAttribute("aria-pressed",String(enabled));
      themeToggle.textContent=enabled?"Aero · On":"Aero · Off";
      if(persist){
        try{localStorage.setItem("jarvis-dashboard-theme",enabled?"aero":"default");}
        catch(error){console.warn("Could not save dashboard theme preference:",error.name);}
      }
    }
    try{setAeroTheme(localStorage.getItem("jarvis-dashboard-theme")==="aero");}
    catch(error){setAeroTheme(false);}
    themeToggle.addEventListener("click",()=>setAeroTheme(!document.body.classList.contains("aero-theme"),true));
    function renderDebug(data){
      const health=document.getElementById("debug-health");health.replaceChildren();
      for(const check of data.checks||[]){
        const card=document.createElement("div");card.className="debug-check";
        const title=document.createElement("strong");title.textContent=check.name||"Check";
        const detail=document.createElement("span");detail.textContent=check.detail||"No details";
        card.append(title,detail);health.append(card);
      }
      const vault=data.vault||{};
      const size=Number(vault.size_bytes)||0;
      document.getElementById("vault-status").textContent=
        `${vault.wav_count||0} WAV · ${(size/1048576).toFixed(1)} MB · permissions ${vault.directory_mode||"unknown"}`;
      const transcripts=document.getElementById("debug-transcriptions");transcripts.replaceChildren();
      for(const item of [...(data.transcriptions||[])].reverse()){
        const card=document.createElement("div");card.className="debug-transcript";
        const meta=document.createElement("div");meta.className="meta";
        meta.textContent=`${item.speaker||"Unknown"} · ${item.source||"source"} · ${item.time||""}${item.has_audio?" · WAV saved":" · transcript only"}`;
        const text=document.createElement("p");text.textContent=item.text||"";
        card.append(meta,text);transcripts.append(card);
      }
      if(!transcripts.childElementCount){
        const empty=document.createElement("div");empty.className="empty";
        empty.textContent="No saved transcripts yet.";transcripts.append(empty);
      }
      const errors=document.getElementById("debug-errors");errors.replaceChildren();
      for(const item of [...(data.recent_errors||[])].reverse()){
        const card=document.createElement("div");card.className="debug-request";
        const title=document.createElement("strong");title.textContent=`${item.kind||"Error"} · ${item.time||""}`;
        const detail=document.createElement("span");detail.textContent=item.detail||"";
        card.append(title,detail);errors.append(card);
      }
      if(!errors.childElementCount){
        const empty=document.createElement("div");empty.className="empty";
        empty.textContent="No recent errors.";errors.append(empty);
      }
      document.getElementById("debug-updated").textContent=`Updated ${data.collected_at||"just now"}`;
    }
    async function refreshDebug(){
      try{
        const response=await fetch("/api/debug",{cache:"no-store"});
        const data=await response.json();
        if(!response.ok)throw new Error(data.error||"Diagnostic request failed.");
        renderDebug(data);
      }catch(error){
        document.getElementById("debug-updated").textContent=`Diagnostics unavailable: ${error.message}`;
      }
    }
    document.getElementById("debug-refresh").addEventListener("click",refreshDebug);
    const debugOutput=document.getElementById("debug-terminal-output");
    const debugStatus=document.getElementById("debug-admin-status");
    const debugInputForm=document.getElementById("debug-terminal-input");
    const debugSendButton=debugInputForm.querySelector('button[type="submit"]');
    const debugCommandInput=debugInputForm.elements.command;
    const debugStartButton=document.getElementById("debug-terminal-start");
    const debugCloseButton=document.getElementById("debug-terminal-close");
    const debugInterruptButton=document.getElementById("debug-terminal-interrupt");
    async function terminalRequest(action,fields={}){
      const response=await fetch("/api/debug/terminal",{
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({action,token:debugTerminalToken,...fields}),
      });
      const data=await response.json();
      if(!response.ok)throw new Error(data.error||"Terminal request failed.");
      return data;
    }
    async function pollDebugTerminal(){
      if(!debugTerminalToken||debugTerminalFinished||debugTerminalPolling||document.getElementById("page-debug").hidden)return;
      debugTerminalPolling=true;
      try{
        const data=await terminalRequest("read",{cursor:debugTerminalCursor});
        debugTerminalCursor=data.cursor;
        if(data.output){
          debugOutput.textContent+=data.output;
          if(debugOutput.textContent.length>200000)debugOutput.textContent=debugOutput.textContent.slice(-200000);
          debugOutput.scrollTop=debugOutput.scrollHeight;
        }
        document.getElementById("debug-terminal-time").textContent=data.running?"Connected":`Exited (${data.exit_code??"unknown"})`;
        debugStatus.textContent=data.running?"Isolated container running":"Container shell exited";
        if(!data.running){
          debugSendButton.disabled=true;debugCommandInput.disabled=true;
          debugInterruptButton.disabled=true;debugTerminalFinished=true;
        }
      }catch(error){
        debugStatus.textContent=error.message;
        debugSendButton.disabled=true;debugCommandInput.disabled=true;
        if(/session is missing or expired|expired after inactivity/i.test(error.message)){
          debugTerminalToken="";debugCloseButton.disabled=true;
          debugStartButton.disabled=false;
        }else{
          debugCloseButton.disabled=false;
        }
        debugInterruptButton.disabled=true;
        debugTerminalFinished=true;
      }finally{debugTerminalPolling=false;}
    }
    debugStartButton.addEventListener("click",async()=>{
      if(!window.confirm("Start a local container with ~/jarvis as its only writable host mount? The container has no network access or sudo."))return;
      debugStartButton.disabled=true;debugStatus.textContent="Starting isolated container…";
      debugOutput.textContent="";
      try{
        const data=await terminalRequest("start");
        debugTerminalToken=data.token;debugTerminalCursor=0;debugTerminalFinished=false;
        debugOutput.textContent=`Starting container in ${data.directory}\n`;
        document.getElementById("debug-terminal-time").textContent="Starting";
        debugStatus.textContent=data.message;
        debugCloseButton.disabled=false;debugInterruptButton.disabled=false;
        debugCommandInput.disabled=false;debugSendButton.disabled=false;
        debugCommandInput.focus();
        await pollDebugTerminal();
      }catch(error){
        debugStatus.textContent=error.message;debugOutput.textContent=error.message;
        debugStartButton.disabled=false;
      }
    });
    debugInputForm.addEventListener("submit",async event=>{
      event.preventDefault();
      if(!debugTerminalToken||debugTerminalFinished)return;
      const command=debugCommandInput.value;
      debugCommandInput.value="";debugSendButton.disabled=true;
      try{await terminalRequest("write",{text:command});}
      catch(error){debugStatus.textContent=error.message;}
      finally{
        if(debugTerminalToken&&!debugTerminalFinished){
          debugSendButton.disabled=false;debugCommandInput.focus();
        }
      }
    });
    debugInterruptButton.addEventListener("click",async()=>{
      if(!debugTerminalToken)return;
      try{await terminalRequest("interrupt");}
      catch(error){debugStatus.textContent=error.message;}
    });
    document.getElementById("debug-terminal-close").addEventListener("click",async()=>{
      if(!debugTerminalToken)return;
      debugCloseButton.disabled=true;debugInterruptButton.disabled=true;
      try{await terminalRequest("close");}
      catch(error){
        debugStatus.textContent=error.message;
        debugCloseButton.disabled=false;debugInterruptButton.disabled=false;
        return;
      }
      debugTerminalToken="";debugTerminalCursor=0;debugTerminalFinished=true;
      debugOutput.textContent+=String.fromCharCode(10)+"[Container stopped]"+String.fromCharCode(10);
      debugStatus.textContent="Stopped";
      document.getElementById("debug-terminal-time").textContent="Stopped";
      debugStartButton.disabled=false;debugCommandInput.disabled=true;
      debugSendButton.disabled=true;
    });
    setInterval(pollDebugTerminal,500);
    const voiceWave=document.getElementById("voice-wave");
    for(let i=0;i<31;i++)voiceWave.append(document.createElement("span"));
    function renderVoiceState(status,activity,voiceCall){
      if(voiceCall){
        status=voiceCall.status;
        activity=voiceCall.activity;
      }
      const core=document.getElementById("voice-core");
      const wave=document.getElementById("voice-wave");
      const pushToTalkReady=status==="waiting"&&/^Ready for push-to-talk/i.test(activity||"");
      const active=["calling","connected","listening","transcribing","thinking","working","speaking"].includes(status)
        ||(status==="waiting"&&!pushToTalkReady);
      const mode=["calling","connected","listening"].includes(status)||(status==="waiting"&&!pushToTalkReady)?"listening":
        status==="speaking"?"speaking":
        ["thinking","working","transcribing"].includes(status)?"thinking":"";
      core.className=`voice-core${active?" is-active":""}${mode?` is-${mode}`:""}`;
      wave.className=`voice-wave${active?" is-active":""}${mode?` is-${mode}`:""}`;
      const labels={calling:"Calling",connected:"Call active",listening:"Listening",
        waiting:pushToTalkReady?"Standby":"Listening",transcribing:"Processing voice",
        thinking:"Thinking",working:"Working",speaking:"Speaking",ended:"Call ended",error:"Attention required",
        starting:"Starting up",stopped:"Offline"};
      put("voice-state",labels[status]||"Standby");
      put("voice-activity",activity||"Voice interface standing by");
    }
    function renderList(id,items,kind){
      const root=document.getElementById(id); root.replaceChildren();
      if(!items||!items.length){const e=document.createElement("div");e.className="empty";e.textContent=id==="messages"?"Waiting for conversation…":"No activity yet.";root.append(e);return;}
      for(const item of [...items].reverse()){
        const row=document.createElement("div");row.className="entry"+(item.role==="assistant"?" assistant":"");
        const meta=document.createElement("div");meta.className="meta";meta.textContent=kind==="message"?`${item.time} · ${item.role}`:`${item.time} · ${item.kind}`;
        const body=document.createElement("div");body.textContent=kind==="message"?item.content:item.detail;
        row.append(meta,body);root.append(row);
      }
    }
    function renderTools(items){
      const root=document.getElementById("tools");root.replaceChildren();
      const tools=Array.isArray(items)?items:[];
      document.getElementById("tool-count").textContent=`${tools.length} agent tool${tools.length===1?"":"s"} loaded`;
      if(!tools.length){const e=document.createElement("span");e.className="muted";e.textContent="No agent tools reported.";root.append(e);return;}
      for(const name of tools){const badge=document.createElement("span");badge.className="tool";badge.textContent=name;root.append(badge);}
    }
    function formatBytes(value){
      if(value===null||value===undefined)return "Unavailable";
      const units=["B","KB","MB","GB","TB"];let size=value,index=0;
      while(size>=1024&&index<units.length-1){size/=1024;index++;}
      return `${size.toFixed(index===0?0:1)} ${units[index]}`;
    }
    function formatUptime(seconds){
      if(seconds===null||seconds===undefined)return "Uptime unavailable";
      const days=Math.floor(seconds/86400),hours=Math.floor(seconds%86400/3600),minutes=Math.floor(seconds%3600/60);
      return `Uptime ${days}d ${hours}h ${minutes}m`;
    }
    function renderPerformance(p){
      if(!p)return;
      put("perf-cpu",p.cpu_percent===null?"Sampling…":`${p.cpu_percent}%`);
      put("perf-memory",p.memory_percent===null?"Unavailable":`${p.memory_percent}%`);
      put("perf-memory-detail",`${formatBytes(p.memory_used)} of ${formatBytes(p.memory_total)}`);
      put("perf-disk",p.disk_percent===null?"Unavailable":`${p.disk_percent}%`);
      put("perf-disk-detail",`${formatBytes(p.disk_used)} of ${formatBytes(p.disk_total)}`);
      put("perf-load",p.load_average?p.load_average.join(" · "):"Unavailable");
      put("perf-uptime",formatUptime(p.uptime_seconds));
    }
    function renderTerminals(data){
      put("terminal-status",data.message||"");
      const root=document.getElementById("terminal-list");
      const scrollPositions=new Map([...root.querySelectorAll(".terminal-output")].map(
        output=>[output.dataset.terminalId,output.scrollTop]));
      root.replaceChildren();
      if(!data.terminals||!data.terminals.length){
        const empty=document.createElement("div");empty.className="empty";
        empty.textContent=data.available?"No open Konsole sessions found.":data.message;
        root.append(empty);return;
      }
      for(const terminal of data.terminals){
        const card=document.createElement("article");card.className="terminal-card";
        const head=document.createElement("div");head.className="terminal-head";
        const title=document.createElement("strong");title.textContent=terminal.title;
        const pids=document.createElement("span");
        pids.textContent=`Shell PID ${terminal.process_id??"?"} · Foreground PID ${terminal.foreground_pid??"?"}`;
        head.append(title,pids);
        const output=document.createElement("pre");output.className="terminal-output";
        output.dataset.terminalId=terminal.id;
        output.textContent=terminal.text||"(No terminal output.)";
        output.scrollTop=scrollPositions.get(terminal.id)??output.scrollHeight;
        card.append(head,output);
        if(terminal.truncated){
          const note=document.createElement("div");note.className="stream-note";
          note.textContent="Older scrollback omitted after the 500,000-character display limit.";
          card.append(note);
        }
        root.append(card);
      }
    }
    async function refreshTerminals(){
      if(terminalRefreshPending)return;
      terminalRefreshPending=true;
      try{
        const response=await fetch("/api/terminals",{cache:"no-store"});
        if(!response.ok)throw new Error(`Terminal request failed (${response.status}).`);
        renderTerminals(await response.json());
      }catch(error){put("terminal-status",error.message);}
      finally{terminalRefreshPending=false;}
    }
    function renderSettings(s){
      if(!s||settingsDirty)return;const form=document.getElementById("settings-form");
      for(const key of ["mode","wake_word","tts_voice","tts_speed","motion_cooldown","default_location","whisper_model","keep_alive","twilio_voice_model","max_agent_steps","max_history","max_facts","motion_poll","command_silence_seconds","command_max_seconds","presence_leave_seconds"]){if(s[key]!==undefined)form.elements[key].value=s[key];}
      for(const key of ["wake_word_enabled","motion_announce","presence_announce"]){if(s[key]!==undefined)form.elements[key].checked=!!s[key];}
    }
    let settingsDirty=false;
    document.getElementById("settings-form").addEventListener("input",()=>settingsDirty=true);
    document.getElementById("settings-form").addEventListener("change",()=>settingsDirty=true);
    let twilioDirty=false;
    let telegramDirty=false;
    function renderTelegram(t){
      if(!t||telegramDirty)return;
      const form=document.getElementById("telegram-form");
      form.elements.bot_token.value="";
      form.elements.bot_token.placeholder=t.bot_token_configured?"Saved · leave blank to keep":"Enter Telegram bot token";
      form.elements.allowed_user_ids.value=(t.allowed_user_ids||[]).join("\\n");
      form.elements.enabled.checked=!!t.enabled;
    }
    document.getElementById("telegram-form").addEventListener("input",()=>telegramDirty=true);
    document.getElementById("telegram-form").addEventListener("change",()=>telegramDirty=true);
    function renderTwilio(t){
      if(!t||twilioDirty)return;
      const form=document.getElementById("twilio-form");
      for(const key of ["account_sid","phone_number","webhook_url"]){form.elements[key].value=t[key]||"";}
      form.elements.webhook_bind.value=t.webhook_bind||"loopback";
      form.elements.auth_token.value="";
      form.elements.auth_token.placeholder=t.auth_token_configured?"Saved · leave blank to keep":"Enter Twilio Auth Token";
      form.elements.allowed_numbers.value=(t.allowed_numbers||[]).join("\\n");
      form.elements.blocked_numbers.value=(t.blocked_numbers||[]).join("\\n");
      form.elements.location_owner_number.value=t.location_owner_number||"";
      form.elements.connection_alert_number.value=t.connection_alert_number||"";
      for(const key of ["enabled","inbound_sms","inbound_voice","secretary_mode","outbound_sms","outbound_voice"]){form.elements[key].checked=!!t[key];}
      put("twilio-webhook-paths",`Webhook endpoints: ${t.webhook_url||"set a public HTTPS origin"}/twilio/sms · /twilio/voice · /twilio/voice/response (local listener port ${t.webhook_port||8767}). To detect inbound call endings, set your Twilio phone number's Status Callback URL to ${t.voice_status_callback_url||"your public HTTPS origin/twilio/voice/status"} and method to POST.`);
    }
    document.getElementById("twilio-form").addEventListener("input",()=>twilioDirty=true);
    document.getElementById("twilio-form").addEventListener("change",()=>twilioDirty=true);
    const changedProfileRoles=new Map();
    function renderFace(f){
      if(!f)return;put("face-status",f.status);put("face-identity",f.identity||"None");
      document.getElementById("face-count").textContent=String((f.profiles||[]).length);put("face-message",f.message);
      put("face-profile-info",f.profile_info||"");
      const root=document.getElementById("profiles");root.replaceChildren();
      for(const profile of (f.profiles||[])){
        const row=document.createElement("div");row.className="profile";
        const details=document.createElement("div");const name=document.createElement("strong");name.textContent=profile.name;
        const info=document.createElement("div");info.className="profile-info";info.textContent=`${profile.role||"user"} · ${profile.info||"No extra profile details."}`;
        details.append(name,info);const actions=document.createElement("div");actions.className="control-row";
        const role=document.createElement("select");role.className="control-button";
        const savedRole=profile.role||"user";
        const pendingRole=changedProfileRoles.get(profile.id);
        if(pendingRole===savedRole)changedProfileRoles.delete(profile.id);
        const selectedRole=changedProfileRoles.get(profile.id)||savedRole;
        for(const [value,label] of [["guest","Guest"],["user","User"],["admin","Admin"]]){const option=document.createElement("option");option.value=value;option.textContent=label;option.selected=selectedRole===value;role.append(option);}
        role.onchange=async()=>{
          const nextRole=role.value;changedProfileRoles.set(profile.id,nextRole);
          if(nextRole==="admin"&&!confirm(`Grant ${profile.name} Admin tool permissions? Elevated commands still require terminal confirmation and the OS sudo credential.`)){
            changedProfileRoles.delete(profile.id);role.value=profile.role||"user";return;
          }
          const saved=await postControl("/api/faces/permissions",{profile_id:profile.id,role:nextRole},"enroll-message");
          if(!saved){changedProfileRoles.delete(profile.id);role.value=profile.role||"user";}
        };
        const remove=document.createElement("button");remove.className="control-button danger";remove.textContent="Remove";
        remove.onclick=async()=>{if(!confirm(`Remove the local face profile for ${profile.name}?`))return;await postControl("/api/faces/delete",{profile_id:profile.id},"enroll-message");};
        actions.append(role,remove);row.append(details,actions);root.append(row);
      }
    }
    async function postControl(path,data,messageId){
      const target=document.getElementById(messageId);target.textContent="Saving…";
      try{const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});const body=await r.json();if(!r.ok)throw new Error(body.error||"Request failed");target.textContent=body.message||"Done.";}
      catch(e){target.textContent=e.message;return false;}
      return true;
    }
    document.getElementById("settings-form").addEventListener("submit",async e=>{
      e.preventDefault();const f=e.currentTarget;const saved=await postControl("/api/settings",{
        mode:f.elements.mode.value,wake_word:f.elements.wake_word.value,
        tts_voice:f.elements.tts_voice.value,tts_speed:Number(f.elements.tts_speed.value),
        motion_cooldown:Number(f.elements.motion_cooldown.value),default_location:f.elements.default_location.value,
        whisper_model:f.elements.whisper_model.value,keep_alive:f.elements.keep_alive.value,
        twilio_voice_model:f.elements.twilio_voice_model.value,
        max_agent_steps:Number(f.elements.max_agent_steps.value),max_history:Number(f.elements.max_history.value),
        max_facts:Number(f.elements.max_facts.value),motion_poll:Number(f.elements.motion_poll.value),
        command_silence_seconds:Number(f.elements.command_silence_seconds.value),
        command_max_seconds:Number(f.elements.command_max_seconds.value),
        presence_leave_seconds:Number(f.elements.presence_leave_seconds.value),
        wake_word_enabled:f.elements.wake_word_enabled.checked,motion_announce:f.elements.motion_announce.checked,
        presence_announce:f.elements.presence_announce.checked
      },"settings-message");if(saved)settingsDirty=false;
    });
    document.getElementById("twilio-form").addEventListener("submit",async e=>{
      e.preventDefault();const f=e.currentTarget;
      const saved=await postControl("/api/twilio/settings",{
        enabled:f.elements.enabled.checked,account_sid:f.elements.account_sid.value,
        auth_token:f.elements.auth_token.value,phone_number:f.elements.phone_number.value,
        webhook_url:f.elements.webhook_url.value,webhook_bind:f.elements.webhook_bind.value,
        allowed_numbers:f.elements.allowed_numbers.value.split(/[ ,\\t\\r\\n]+/).filter(Boolean),
        blocked_numbers:f.elements.blocked_numbers.value.split(/[ ,\\t\\r\\n]+/).filter(Boolean),
        location_owner_number:f.elements.location_owner_number.value,
        connection_alert_number:f.elements.connection_alert_number.value,
        secretary_mode:f.elements.secretary_mode.checked,
        inbound_sms:f.elements.inbound_sms.checked,inbound_voice:f.elements.inbound_voice.checked,
        outbound_sms:f.elements.outbound_sms.checked,outbound_voice:f.elements.outbound_voice.checked
      },"twilio-message");
      if(saved){twilioDirty=false;f.elements.auth_token.value="";}
    });
    document.getElementById("telegram-form").addEventListener("submit",async e=>{
      e.preventDefault();const f=e.currentTarget;
      const saved=await postControl("/api/telegram/settings",{
        enabled:f.elements.enabled.checked,bot_token:f.elements.bot_token.value,
        allowed_user_ids:f.elements.allowed_user_ids.value.split(/[ ,\\t\\r\\n]+/).filter(Boolean)
      },"telegram-message");
      if(saved){telegramDirty=false;f.elements.bot_token.value="";}
    });
    document.getElementById("enroll-form").addEventListener("submit",async e=>{
      e.preventDefault();const f=e.currentTarget;if(f.elements.role.value==="admin"&&!confirm("Grant this profile Admin tool permissions? Elevated commands still require terminal confirmation and the OS sudo credential."))return;await postControl("/api/faces/enroll",{name:f.elements.name.value,info:f.elements.info.value,role:f.elements.role.value},"enroll-message");
    });
    document.getElementById("cancel-enrollment").onclick=()=>postControl("/api/faces/cancel",{},"enroll-message");
    document.getElementById("face-start").onclick=()=>postControl("/api/faces/start",{},"enroll-message");
    document.getElementById("face-stop").onclick=()=>postControl("/api/faces/stop",{},"enroll-message");
    async function refresh(){
      try{const response=await fetch("/api/state",{cache:"no-store"});if(!response.ok)throw new Error("offline");const s=await response.json();
        put("status",s.status);put("model",s.model);put("mode",s.mode);put("activity",s.activity);
        renderVoiceState(s.status,s.activity,s.voice_call);
        put("telegram-status",` · Telegram: ${s.telegram||"not-configured"}`);
        renderPerformance(s.performance);
        renderTools(s.tools);
        renderSettings(s.settings);renderFace(s.facial);
        renderTelegram(s.telegram_settings);
        renderTwilio(s.twilio);
        renderList("messages",s.messages,"message");renderList("events",s.events,"event");
      }catch(_){put("status","Disconnected");}
    }
    refresh();setInterval(refresh,1200);
    setInterval(()=>{if(!document.getElementById("page-debug").hidden)refreshTerminals();},5000);
    setInterval(()=>{if(!document.getElementById("page-debug").hidden)refreshDebug();},5000);
  </script>
</body>
</html>""".encode("utf-8")


class _DashboardHandler(BaseHTTPRequestHandler):
    def _send_body(self, status, body, content_type):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            print("[dashboard] Client disconnected before the response was sent.")
        except OSError as exc:
            print(f"[dashboard] Response write failed: {type(exc).__name__}: {exc}")

    def _json_response(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_body(status, body, "application/json; charset=utf-8")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            body = _PAGE
            content_type = "text/html; charset=utf-8"
        elif path == "/api/state":
            state = snapshot()
            state["performance"] = performance_snapshot()
            body = json.dumps(state, ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif path == "/api/terminals":
            body = json.dumps(terminal_snapshot(), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif path == "/api/settings":
            body = json.dumps(snapshot().get("settings", {}), ensure_ascii=False).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        elif path == "/api/debug":
            try:
                client = ipaddress.ip_address(self.client_address[0])
                local_hosts = {f"{host}:{PORT}" for host in (HOST, "127.0.0.1", "[::1]")}
                request_host = self.headers.get("Host", "").casefold()
                origin = self.headers.get("Origin")
                if (not client.is_loopback or request_host not in local_hosts
                        or (origin and origin.casefold() not in {
                            f"http://{host}" for host in local_hosts})):
                    self._json_response(403, {"error": "Local dashboard requests only."})
                    return
                if not _debug_snapshot_handler:
                    self._json_response(503, {"error": "Debug diagnostics are unavailable."})
                    return
                self._json_response(200, _debug_snapshot_handler())
            except Exception as exc:
                print(f"[dashboard] Debug snapshot failed: {type(exc).__name__}: {exc}")
                self._json_response(500, {"error": "Debug diagnostics could not be collected."})
            return
        else:
            self._json_response(404, {"error": "Not found."})
            return

        self._send_body(200, body, content_type)

    def do_POST(self):
        try:
            client = ipaddress.ip_address(self.client_address[0])
            local_hosts = {f"{host}:{PORT}" for host in
                           (HOST, "127.0.0.1", "[::1]")}
            request_host = self.headers.get("Host", "").casefold()
            if not client.is_loopback or request_host not in local_hosts:
                self._json_response(403, {"error": "Local dashboard requests only."})
                return
            origin = self.headers.get("Origin")
            if origin and origin.casefold() not in {
                    f"http://{host}" for host in local_hosts}:
                self._json_response(403, {"error": "Cross-origin dashboard requests are blocked."})
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 8192:
                self._json_response(400, {"error": "Invalid request size."})
                return
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object.")
            path = self.path.split("?", 1)[0]
            if path == "/api/settings" and _settings_handler:
                updated = _settings_handler(payload)
                self._json_response(200, {
                    "message": "Settings saved. Speech model changes require restart; startup mode remains Fast (4B).",
                    "settings": updated,
                })
            elif path == "/api/twilio/settings" and _twilio_service:
                updated = _twilio_service.update_settings(payload)
                set_state(twilio=updated)
                self._json_response(200, {"message": "Twilio settings saved locally.", "settings": updated})
            elif path == "/api/telegram/settings" and _telegram_settings_handler:
                updated = _telegram_settings_handler(payload)
                self._json_response(200, {
                    "message": "Telegram settings saved; the bot daemon was restarted.",
                    "settings": updated,
                })
            elif path == "/api/debug/terminal" and _debug_terminal_handler:
                action = payload.get("action")
                if action not in {"start", "read", "write", "interrupt", "resize", "close"}:
                    raise ValueError("Choose a valid isolated terminal operation.")
                result = _debug_terminal_handler(action, payload)
                self._json_response(200, result)
            elif path == "/api/faces/enroll" and _face_service:
                _face_service.start_enrollment(payload.get("name"), payload.get("info", ""))
                self._json_response(200, {"message": "Enrollment started. Look at the camera and move your head slightly."})
            elif path == "/api/faces/cancel" and _face_service:
                _face_service.cancel_enrollment()
                self._json_response(200, {"message": "Enrollment cancelled."})
            elif path == "/api/faces/start" and _face_service:
                if not _face_service.start():
                    raise RuntimeError("Install opencv-contrib-python-headless to enable facial recognition.")
                self._json_response(200, {"message": "Local face recognition started."})
            elif path == "/api/faces/stop" and _face_service:
                _face_service.stop()
                self._json_response(200, {"message": "Local face recognition stopped."})
            elif path == "/api/faces/delete" and _face_service:
                message = _face_service.delete_profile(payload.get("profile_id", ""))
                self._json_response(200, {"message": message or "Face profile removed from local storage."})
            elif path == "/api/faces/permissions" and _face_service:
                updated_profile = _face_service.set_profile_role(
                    payload.get("profile_id", ""), payload.get("role", ""))
                self._json_response(200, {
                    "message": (
                        f"Updated {updated_profile['name']} permissions to "
                        f"{updated_profile['role']}."),
                    "profile": updated_profile,
                })
            else:
                self._json_response(404, {"error": "Control endpoint unavailable."})
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self._json_response(400, {"error": str(exc)})
        except RuntimeError as exc:
            self._json_response(409, {"error": str(exc)})
        except PermissionError as exc:
            self._json_response(403, {"error": str(exc)})
        except OSError as exc:
            print(f"[dashboard] Control operation failed: {type(exc).__name__}: {exc}")
            self._json_response(500, {"error": "The requested change could not be saved or completed."})
        except Exception as exc:
            print(f"[dashboard] Control operation failed: {type(exc).__name__}: {exc}")
            self._json_response(500, {"error": "The dashboard could not complete that request."})

    def log_message(self, fmt, *args):
        return


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_dashboard(open_browser=True):
    """Start a local-only dashboard server and optionally open its browser UI."""
    global _server
    if _server is None:
        try:
            server = _DashboardServer((HOST, PORT), _DashboardHandler)
        except OSError as exc:
            raise RuntimeError(f"Could not start dashboard at {URL}: {exc}") from exc
        thread = threading.Thread(target=_serve_dashboard, args=(server,),
                                  name="jarvis-dashboard", daemon=True)
        _server = server
        try:
            thread.start()
        except Exception as exc:
            _server = None
            server.server_close()
            raise RuntimeError(f"Could not start dashboard server: {type(exc).__name__}: {exc}") from exc
    if open_browser:
        opened = False
        for name in ("firefox", "chromium", "chromium-browser", "google-chrome", "brave-browser"):
            browser = shutil.which(name)
            if not browser:
                continue
            try:
                subprocess.Popen(
                    [browser, URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                opened = True
                break
            except OSError as exc:
                print(f"[dashboard] Could not start {name}: {exc}")
        if not opened:
            try:
                opened = webbrowser.open(URL, new=2)
            except Exception as exc:
                print(f"[dashboard] Browser launch failed: {exc}")
        if not opened:
            print(f"[dashboard] Open {URL} in a browser.")
    return URL


def _serve_dashboard(server):
    global _server
    try:
        server.serve_forever()
    except Exception as exc:
        print(f"[dashboard] Server stopped unexpectedly: {type(exc).__name__}: {exc}")
    finally:
        try:
            server.server_close()
        except OSError as exc:
            print(f"[dashboard] Server cleanup failed: {type(exc).__name__}: {exc}")
        if _server is server:
            _server = None


def configure_controls(settings_handler=None, face_service=None, twilio_service=None):
    """Register local control handlers before serving the dashboard."""
    global _settings_handler, _face_service, _twilio_service
    _settings_handler = settings_handler
    _face_service = face_service
    _twilio_service = twilio_service


def configure_telegram_controls(settings_handler=None):
    """Register Telegram configuration handling for the local dashboard."""
    global _telegram_settings_handler
    _telegram_settings_handler = settings_handler


def configure_debug_controls(snapshot_handler=None, terminal_handler=None):
    """Register local diagnostics and isolated terminal controls."""
    global _debug_snapshot_handler, _debug_terminal_handler
    _debug_snapshot_handler = snapshot_handler
    _debug_terminal_handler = terminal_handler
