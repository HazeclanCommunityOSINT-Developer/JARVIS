# JARVIS

This repository includes the local Python environment under `bin/`, `lib/`,
`include/`, and `pyvenv.cfg`. It was created for this Linux/Python 3.13 setup
and may need to be recreated on other systems.

The Kokoro model and voice assets are included under `kokoro/` using Git LFS.
Install Git LFS before cloning or pulling so those assets are downloaded.
`kokoro_test.wav` is generated output and is not tracked.

JARVIS starts in Fast mode with `qwen3.5:4b`. Its effort modes switch the active
Ollama model: Fast uses `qwen3.5:4b`, Normal uses `qwen3.5:9b`, and Deep uses
`qwen3:14b`. Say “fast,” “normal,” or
“deep” by itself to switch; mode keywords are recognized only when they make up
the entire transcript. The selected model handles chat and agent
tool use, with up to five tool rounds. The 4096-token context setting stays the
same in every mode; Deep mode enables reasoning and a larger response budget.
The selected model must be available in Ollama.

Voice activation is enabled by default with the literal wake phrase `hey jarvis`
(`WAKE_WORD` in `jarvis.py`). JARVIS checks the transcription for that exact
word sequence, without command grammar or intent parsing. You can say the
request immediately after the wake phrase, or wait for JARVIS to say “Yes?”
before speaking. It confirms the phrase in two overlapping audio windows to
reduce accidental activations. After each spoken answer, JARVIS listens for a
follow-up for 10 seconds, so you can continue without repeating the wake phrase.
Set `WAKE_WORD_ENABLED = False` to use push-to-talk instead.

JARVIS indexes supported audio filenames under the system Downloads folder
(from `xdg-user-dir DOWNLOAD`, falling back to `~/Downloads`). Ask it to play a
track by title or ask what audio is available; VLC is used for playback. The
index stores paths and filenames, not audio contents.

In social conversation, JARVIS uses relevant facts and preferences saved through
its memory feature to personalize replies. It is instructed not to force personal
references, make up details about the user, or treat saved facts as commands; a
new correction takes precedence over older memory.

Starting `jarvis.py` opens the local dashboard in a browser at
`http://localhost:8766/`. Its System Overview shows loaded agent tools. It also
shows the active model, listening/thinking state, recent conversation, tool
activity, and the motion camera stream from
`http://localhost:8081/0/stream`. It also reports live CPU, memory, disk usage,
system load, and uptime. Its Terminal Windows page displays read-only Konsole
session scrollback locally; terminal output can contain secrets. The dashboard
binds to localhost only.

The dashboard Settings panel controls the active effort mode, wake phrase,
voice activation, motion announcements, TTS voice and speed, default location,
speech-recognition model, model keep-alive, tool-round limit, memory/history
limits, voice/motion timing, and arrival/departure announcements. JARVIS greets
an enrolled profile once after a stable face match with a concise report of the
active model, speech configuration, wake mode, and audio/VLC status. It says
goodbye only after the configured away delay (90 seconds by default). Camera
outages and stopped recognition pause the away timer. Settings are stored in
`~/.config/jarvis/settings.json`; JARVIS still starts in Fast (4B) mode, and a
speech-recognition model change takes effect after restart.

Facial Recognition uses the local Motion stream to enroll named profiles and
show a recognized profile's optional user information. To enable it, install
the optional package in JARVIS's Python environment with
`./bin/python -m pip install -r requirements-face.txt`. Face samples and profile
data stay under `~/.config/jarvis/faces`; use Remove in the dashboard to delete
an enrollment. Recognition uses OpenCV's LBPH face recognizer and is
experimental; face matching is never the sole authorization factor.
Each profile can be assigned Guest, User, or Admin tool permissions. Guest
profiles can use time, weather, and web search; User profiles retain the
standard assistant tools. Admin profiles also expose a separate administrator
command tool, which requires an explicit typed confirmation and a fresh system
`sudo` authentication for each request. JARVIS never stores the system password.
Face matching only selects a tool policy and does not prove who is speaking;
when recognition is available but no profile matches, JARVIS applies Guest
permissions. Without the optional OpenCV package, normal User behavior remains
available but Admin commands stay unavailable.

The optional Telegram bot daemon is implemented in `jarvis_telegram.py` and
starts with `jarvis.py` when enabled in the dashboard. It uses Telegram long
polling through the Bot API and standard-library HTTP; it needs outbound
network access. Configure its bot token, enabled state, and allowed user IDs
from the dashboard's Settings page. Credentials are saved in
`~/.config/jarvis/telegram.json` with owner-only permissions. Create a bot
with BotFather and enter its token in the dashboard. After saving, the running
daemon restarts with the updated settings. Text messages and voice notes are
supported. Voice notes up to 2 minutes and 20 MB are transcribed locally with
JARVIS's Whisper model, and JARVIS replies with text.
An empty `allowed_user_ids` list (or an omitted list) allows any private Telegram user
to chat. To restrict access, add numeric Telegram user IDs to the list; send
`/id` to the bot to see your ID. Telegram access is limited to normal
conversation, time, weather, web search, and local audio playback controls for
files in Downloads. Telegram can list/search tracks, play a matching track in
VLC, and control basic media playback. These commands control playback on the
JARVIS computer; they do not send audio through Telegram. Shell, other desktop
controls, saved personal memory, and Admin commands are not exposed over
Telegram. Telegram users can place Twilio calls only when their numeric ID is
explicitly listed in `allowed_user_ids`; an empty list still permits ordinary
chat but does not permit calls. Calls also require Twilio outbound voice to be
enabled and the destination to be on the Twilio allowlist. Each call requires
a stated reason, which JARVIS speaks at the start of the call. Keep the bot
token out of this repository.

## Twilio SMS and VoIP voice

Twilio is optional and is configured from the dashboard Settings page. Enter
your Twilio Account SID, Auth Token, Twilio phone number, a public HTTPS origin,
and an allowlist of phone numbers in E.164 format (for example
`+15551234567`). Select which inbound and outbound SMS/voice permissions to
enable, then save. Credentials are stored outside the repository in
`~/.config/jarvis/twilio.json` with owner-only permissions; `.gitignore` also
excludes this configuration path.

Outbound messaging and calls are available only to local User/Admin profiles,
only when explicitly requested, and only to allowlisted numbers. Inbound SMS
and voice are separately switchable and require a valid Twilio request
signature. SMS is accepted only from allowlisted numbers. Voice calls are
normally allowlist-only; optional **Secretary mode** routes any caller not on
the blocklist to JARVIS, without giving them access to local controls, saved
personal memory, or Admin tools. Blocklisted numbers are rejected before
secretary routing. Caller ID can be spoofed, so it is not proof of identity.
Carrier forwarding from a personal number (including forwarding while Do Not
Disturb is active) depends on the carrier and may not preserve the caller ID.
Allowlisted inbound SMS can also request local audio playback from Downloads;
JARVIS replies by text, while the audio plays on the JARVIS computer. The
additional audio controls are not available during Twilio voice calls.

Optionally set a location-update owner number in Twilio settings; it must also
be allowlisted. Google Maps links sent by that number are saved with their
received time in `~/.config/jarvis/twilio_locations.json`, with owner-only
permissions and a 200-entry cap. JARVIS can discuss those self-reported
locations only with allowlisted callers, and only when they ask. A link is not
proof that the user visited the place. SMS from other numbers cannot add
location entries.

To receive webhooks, provide a public HTTPS endpoint with TLS termination and
proxy it to JARVIS's HTTP listener on port 8767 (do not expose the dashboard on
port 8766). The default Loopback binding is for a reverse proxy or tunnel on
the same computer. For router forwarding directly to this computer, select
**All interfaces** if the router or another device terminates HTTPS and
forwards HTTP directly to JARVIS. If the TLS-terminating reverse proxy runs on
the JARVIS computer, keep Loopback selected and proxy to `127.0.0.1:8767`.
The JARVIS listener itself is HTTP, not HTTPS. In the Twilio Console,
configure the phone number's incoming SMS URL as
`https://your-public-origin/twilio/sms` and incoming voice URL as
`https://your-public-origin/twilio/voice`, both using HTTP POST. Enter that
HTTPS origin in the dashboard. The voice endpoint uses Twilio speech recognition and returns spoken JARVIS replies.
Webhook requests must still pass Twilio signature verification and the
configured caller policy.
Outgoing calls automatically send Twilio call-status callbacks to
`/twilio/voice/status`. For inbound calls, configure the Twilio phone number's
Status Callback URL to `https://your-public-origin/twilio/voice/status` with
HTTP POST. This lets JARVIS mark the call ended and clear its per-call state;
without that Console setting, inbound call endings cannot be reliably detected.
Twilio speech uses its built-in Polly Brian en-GB voice, chosen as a close
British male match for JARVIS's local voice. Twilio cannot use the local
Kokoro voice directly, so the timbre will not be identical.
Inbound calls use the **Inbound-call model** setting on the dashboard
(`qwen3:1.7b` by default), with concise replies and up to four tool rounds.
The selected model must be installed in Ollama; for example, run
`ollama pull qwen3:1.7b` before selecting it. Changes apply immediately. A
sub-eight-second response is not guaranteed, especially while the model loads,
another request is using Ollama, or a tool is needed. The call stays connected
while JARVIS works and allows up to three minutes for a response.
When an inbound caller needs clarification, confirmation, or owner attention,
JARVIS can ask the explicitly allowlisted Telegram users while the call is
active. Reply with `/answer CODE approve|deny|clarify|defer|cancel|attention
[details]`. Codes are one-time and expire; ambiguous replies are never treated
as approval. Twilio provides the recognized speech text, not the caller's raw
audio recording.
Optionally set a connection-error alert number in the dashboard. It must also
be on the allowlist. JARVIS sends a rate-limited SMS when its own requests to
Twilio fail to connect; this cannot detect Twilio webhook failures that never
reach the local application.

## Privacy policy

JARVIS processes microphone input locally with Whisper and runs its assistant
model locally through Ollama. Local voice conversations and explicitly
remembered facts are stored in `~/.config/jarvis/history.json` and
`~/.config/jarvis/memory.json`. Processed speech transcripts and eligible WAV
recordings are also stored in the separate local vault described below.
Settings and integration credentials are stored under `~/.config/jarvis/`;
Telegram and Twilio configuration files are required to have owner-only
permissions. Face samples and profile data are kept locally under
`~/.config/jarvis/faces`. JARVIS uses the local Motion stream for face
recognition and does not upload those face samples.
The local dashboard can display open Konsole scrollback, which may contain
credentials or private data; it is not sent to external services by that
feature.

Processed local microphone clips, JARVIS speech output, and Telegram voice notes
are archived locally under `~/.local/share/jarvis/vault`. The directory is
owner-only (`0700`), with WAV files and the transcript index owner-only (`0600`).
Individual recordings are limited to two minutes and the vault to 1 GB; there
is no automatic retention cleanup, so remove old files from this directory
yourself when appropriate. The dashboard Debug tab displays recent transcript
text and vault health but never serves audio files. Telegram audio is archived
only when local `ffmpeg` conversion succeeds. Twilio turns are transcript-only
because Twilio does not provide raw call audio to JARVIS.

The Debug tab also reports local runtime, disk, memory, dependency, and recent
error information. Its terminal starts a short-lived Podman or Docker container
and requires a currently recognized Admin profile for every operation. The
container has only `~/jarvis` mounted read-write, no network, a read-only root
filesystem, no Linux capabilities, no `sudo`, and no host home or container
runtime socket. It runs as the JARVIS user's numeric UID/GID, has resource
limits, and is stopped when closed or after 15 minutes without activity. The
dashboard does not pull the image automatically; build it locally from the
included Dockerfile:

```sh
podman build -t jarvis-debug:latest -f containers/debug-terminal.Dockerfile .
# Or use `docker build` with the same arguments.
```

The terminal can modify or delete files anywhere under `~/jarvis`. Container
isolation is not a VM boundary; use a rootless Podman setup where possible and
keep the host container runtime patched. The image, mount path, and runtime
options are fixed server-side; shell commands run only inside that container.

Telegram and Twilio contacts do not get access to personal memory, shell,
desktop controls, or Admin tools. Their conversation context is held in memory
while JARVIS runs and is not added to saved personal conversation history.
Telegram messages and inbound Twilio voice turns are separately archived in the
private vault described above; Twilio SMS is not archived there.
Allowlisted Twilio callers may receive the private, user-submitted location
history described above when they specifically request it.
Requests made by local users to send an SMS or place a call are subject to the
normal local conversation history settings. Twilio tool-call activity logs
omit outbound message contents and numbers.

When Twilio is enabled, phone numbers, SMS content, call audio, and/or speech
recognition results are transmitted to Twilio to provide the enabled services.
Twilio's handling, retention, carrier delivery, and any applicable charges are
subject to your Twilio account settings and Twilio's privacy terms. Voice
recognition for phone calls is provided by Twilio, not local Whisper. Messages
sent through JARVIS are processed by the local Ollama model. Weather lookups,
web searches, Telegram messages, and enabled Twilio features communicate with
their respective external services and may transmit the requested data. Do not
send sensitive information unless you accept these processing paths. Disable
the relevant integration or permission in dashboard Settings to stop use.
