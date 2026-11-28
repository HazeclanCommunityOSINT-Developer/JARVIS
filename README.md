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
activity, and the Motion camera at `/motion/` after sign-in. JARVIS reads
the feed from `127.0.0.1:8081/0/stream`. It also reports live CPU, memory, disk usage,
system load, and uptime. Its Terminal Windows page displays read-only Konsole
session scrollback locally; terminal output can contain secrets. The dashboard's
HTTP listeners bind to localhost only; see "Optional HTTPS sign-in listener"
below for built-in TLS.

For tunnel access, put the public HTTPS origins in
`~/.config/jarvis/dashboard-origins.json` (mode `0600`) before starting JARVIS.
Replace the example hostnames with your own.

```json
{
  "dashboard": "https://dashboard.example.org",
  "account": "https://account.example.org",
  "debug": "https://debug.example.org"
}
```

Point each tunnel at its HTTP listener on `127.0.0.1`. The dashboard uses
`8766`, account control uses `8765`, and debug health checks use `8764`. Open the HTTPS hostname
in your browser. The tunnel must preserve the public Host header and set
`X-Forwarded-Proto` to `https`. Each hostname requires its own sign-in.
The dashboard serves the camera through the same session. A tunnel directly
to Motion on `8081` would bypass that login. The local dashboard provides the
terminal, transcript previews, and integration settings. The optional standalone
Motion event receiver uses `127.0.0.1:8768/motion-event`.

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
Telegram fails closed: enabling the bot requires at least one numeric ID in
`allowed_user_ids`, and the bot ignores every other user (including `/id`). Look up
your numeric ID with a Telegram ID bot such as `@userinfobot`. A saved config that
is enabled with an empty list is rejected at startup. Telegram access is limited to normal
conversation, time, weather, web search, and local audio playback controls for
files in Downloads. Telegram can list/search tracks, play a matching track in
VLC, and control basic media playback. These commands control playback on the
JARVIS computer; they do not send audio through Telegram. Shell, other desktop
controls, saved personal memory, and Admin commands are not exposed over
Telegram. Telegram users can place Twilio calls only when their numeric ID is
explicitly listed in `allowed_user_ids`. Calls also require Twilio outbound voice to be
enabled and the destination to be on the Twilio allowlist. Each call requires
a stated reason, which JARVIS speaks at the start of the call. Keep the bot
token out of this repository.

## Optional HTTPS sign-in listener

JARVIS can terminate TLS itself instead of relying on a tunnel. The listener is
off until `~/.config/jarvis/dashboard-tls.json` exists. It serves the same
sign-in page and calls the same authentication backend as the local and tunnel
listeners: UID, username and password, authenticator code, then voice code.
There is no second password path and no weaker factor.

Create a self-signed certificate and the settings file. This needs the
`cryptography` package from `requirements-vault.txt` and writes only under
`~/.config/jarvis`, never into the repository:

```bash
./bin/python jarvis_tls.py init --host jarvis.example.org
./bin/python jarvis_tls.py status
```

Choose a host name that only JARVIS uses and make it resolve to this computer;
for a name that is not in DNS, add `127.0.0.1 jarvis.example.org` to
`/etc/hosts`. Without `--host`, `init` uses `localhost`. That works, but `init`,
`status`, and JARVIS startup then warn that other web services on `localhost`
share the session cookie (see the limits below).

Restart JARVIS and open `https://jarvis.example.org:8769/`. A self-signed
certificate makes the browser warn: compare the SHA-256 fingerprint it shows
with the one `init` printed before you accept it. `init` takes `--host` and
`--ip` (repeatable; they become the certificate names), `--port` (default
`8769`), `--bind` and `--days` (default 365, at most 825). It never replaces
existing files unless you pass `--force`; use that, then restart, to renew.

`dashboard-tls.json` must be owned by you with mode `0600` and is at most 4096
bytes:

| Key | Meaning |
| --- | --- |
| `origin` | Required. The lowercase `https://host[:port]` browsers use (leave the port off for 443). Requests with any other `Host` are refused. |
| `bind` | IPv4 address to listen on. Default `127.0.0.1`, this computer only. |
| `port` | Listener port. Default `8769`. |
| `certificate`, `private_key` | PEM files. Default `~/.config/jarvis/tls/dashboard.crt` and `dashboard.key`. |

To use your own certificate, point `certificate` and `private_key` at it. At
startup JARVIS requires an unencrypted key that you own with mode `0600`, a
certificate that others cannot modify, and a folder for each that only you can
write to. It accepts TLS 1.2 or newer with forward-secret AEAD ciphers only. If
anything is wrong it prints the reason and starts no dashboard listeners.

This site serves only the sign-in page, `/api/state`, and the Motion camera
after sign-in. The terminal, settings, debug, and account setup or recovery
pages stay on the local listener and your tunnels. A session is bound to its
origin, so a cookie from this listener does not work on a tunnel hostname.

Keep these limits in mind:

- With the default loopback `bind` only this computer can connect. If you bind
  a LAN address, anyone who can reach the port can attempt to sign in. Failed
  attempts are rate-limited per account, not per address, so a stranger can lock
  you out. The listener serves 16 connections at a time and allows each TLS
  handshake 10 seconds in total, but a client that sends its HTTP request very
  slowly can keep a connection, and its slot, open for as long as it keeps
  sending. Restrict the port with a firewall.
- Browsers share cookies between ports on the same host name. If the origin is
  `localhost` or an IP address, any other web service on that host receives the
  HttpOnly session cookie and could replay it to this listener until it expires
  after 8 hours. It could then reach only what this listener serves (`/api/state`
  and the camera). A cookie cannot be limited to one port, so the fix is a
  dedicated host name: `init`, `status`, and JARVIS startup warn for
  `localhost` and IP-address origins. To switch, add the name to `/etc/hosts`,
  run `./bin/python jarvis_tls.py init --force --host NAME`, and restart JARVIS.
- The listener does not send `Strict-Transport-Security`. HSTS covers a host
  name on every port and would also upgrade `http://localhost:8766`.
- Its origin must differ from every origin in `dashboard-origins.json`.
- It listens on IPv4 only. Back up and protect `~/.config/jarvis/tls`; `.gitignore`
  excludes common key and certificate names, but never commit that folder.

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
proxy it to the dedicated Twilio HTTP listener on port 8767. Forward the
`/twilio/authentication/*` callback path too if using
dashboard voice authentication; those callbacks require a valid Twilio
signature. The default Loopback binding is for a reverse proxy or tunnel on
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

The private data vault lives under `~/.local/share/jarvis/vault`. It stores
voice archives and encrypted dashboard account security data. The directory is owner-only (`0700`); transcript records, WAV
contents, and stored secrets are protected with authenticated encryption. JARVIS
asks for the vault passphrase in a terminal before starting services. Its
passphrase prompt must be able to disable terminal echo; non-interactive starts
stop without unlocking. On first startup, choose a long, unique passphrase of
at least 12 characters (several randomly chosen words are a good choice).
JARVIS does not store it, and losing it makes the vault
unrecoverable. The vault key is wrapped with scrypt (128 MiB per unlock) and the
passphrase. Keep a separate encrypted backup for disaster recovery.

On first setup, legacy plaintext transcripts and WAVs are encrypted and WAV
filenames are randomized. Replacing plaintext files cannot guarantee that old
disk blocks, filesystem snapshots, or prior backups were erased. Review those
copies separately if the archive previously held sensitive data.
This passphrase protects data stored in this vault; JARVIS history, memory,
settings, and integration configuration remain in their separate files.
Individual recordings are limited to two minutes and the vault to 1 GB; there
is no automatic retention cleanup, so remove old files from this directory
yourself when appropriate. The dashboard Debug tab displays recent transcript
text and vault health but never serves audio files. Telegram audio is archived
only when local `ffmpeg` conversion succeeds. Twilio turns are transcript-only
because Twilio does not provide raw call audio to JARVIS.

Install the vault and authenticator QR dependencies in JARVIS's Python environment with
`./bin/python -m pip install -r requirements-vault.txt`.

The local dashboard requires an account after the vault unlocks. On first
setup, JARVIS prints a temporary setup token in the terminal. Enter it in the
local dashboard, choose a username and password, verify the configured
`location_owner_number` by Twilio voice call, then scan the displayed standard
TOTP QR code in Proton Authenticator or another compatible app. The voice call
asks for a keypad press before it reads the code; this depends on the configured
public HTTPS webhook origin forwarding Twilio callbacks to JARVIS. Save the
one-time recovery codes offline. Setup also issues the account's sign-in UID
(`JV-XXXX-XXXX-XXXX-XXXX`, 80 random bits), shown with the recovery codes, on the
Account security page, and in the terminal at each JARVIS startup. Accounts
created before UIDs existed are assigned one automatically on the next start.
The UID is an identifier, not a secret factor. Each new dashboard login starts
on the sign-in page by typing the UID; only then does it ask for the username and
password, an authenticator code (or one unused recovery code), and a separate
Twilio voice code to the account's verified phone. JARVIS limits incorrect UIDs by the validated origin and socket peer.
Clients behind one tunnel share that origin’s UID limit. Later factors have a
separate retry limit, and direct local access has its own retry budget and
sign-in challenge slots. Phone recovery does not require the UID. The verified phone is initially the
configured `location_owner_number`; after setup it is stored independently in
the encrypted account record. At each password check JARVIS reads the **Username** and **Password**
fields of the enrolled KeePassXC entry. Saved edits take effect on the next
dashboard login. UID, TOTP, voice verification and recovery codes are managed
by JARVIS in its encrypted archive. Dashboard sessions
are held in memory and expire after eight hours or a JARVIS restart. Voice OTP
uses Programmable Voice and waits for a keypad press before speaking the code.
Phone-number takeover or call interception can still defeat this factor; protect
the verified account phone and its voicemail. PSTN verification is a restricted method in
current NIST guidance, so this design should not be treated as phishing-resistant
or equivalent to a hardware security key. The dashboard remains bound to localhost.

When a sign-in request fails because of this computer's state, such as a locked
vault or an unavailable KeePassXC Secret Service, anyone who has not signed in
sees only "JARVIS could not complete that request. See the JARVIS terminal for
details." and the reason is printed in the JARVIS terminal. Signed-in sessions
still see the reason, except for file-system errors, which never show a path in
the browser. Rejections such as a wrong password or UID are unchanged.

In Account security, changing the password or authenticator requires the current
password, a current TOTP or recovery code, and a voice code to the current
verified phone. Rebinding that phone requires the same checks, then a second
voice code to the new number. Add the new number to Twilio's allowed list and
ensure it is not blocked first. Each completed change signs out other dashboard
sessions; authenticator replacement also invalidates old recovery codes and
shows new ones once.

If the current phone or authenticator is lost, the sign-in page offers account
recovery. It requires the username, two different unused recovery codes, a new
password, voice verification on a new phone number, and enrollment of a
replacement authenticator. The new number must already be allowed and not
blocked in Twilio settings. The two recovery codes are consumed when JARVIS
accepts the recovery request, even if the voice call is not answered or recovery
is not completed. Successful recovery replaces the password, verified phone,
and authenticator, rotates the recovery codes, and signs out all other sessions.
The new codes are shown once. Keep recovery codes offline and maintain more than
two unused codes for a recovery attempt.

To use KeePassXC dashboard credentials, install the updated
`requirements-vault.txt`, open and unlock the intended KDBX in KeePassXC, enable
Tools → Settings → Secret Service Integration, and expose a dedicated group in
that database's Secret Service settings. JARVIS uses
`~/JARVIS_ENCRYPTED_VAULT-RUNTIME-V1.2.1.kdbx` by default; override it with
`JARVIS_AUTH_KEEPASSXC_DATABASE` if you move the file. You can also require a specific
database title with `JARVIS_AUTH_KEEPASSXC_COLLECTION`.

Enroll the auth entry once, including when upgrading an existing installation.

1. Open the configured KDBX by its full path. In its exposed group, locate the
   existing **JARVIS Dashboard Authentication** entry. For a fresh installation,
   create an entry with that exact title. Set its Username to 3–32 letters, digits,
   dots, underscores, or hyphens and its Password to 12–1024 characters.
2. Copy that entry’s UUID from the entry’s **Properties** tab. Set
   `JARVIS_AUTH_KEEPASSXC_ENTRY_UUID` to the UUID in the environment that
   launches JARVIS.
   For a persistent per-user selection, an owner-only
   `~/.config/jarvis/enrollment.json` (mode `0600`) can hold `database` (absolute
   KDBX path), `entry_uuid`, and `archive` (absolute JARVIS vault directory).
   The launcher and direct starts read this file. Selecting an empty archive
   starts a separate archive with its own passphrase and dashboard MFA state.
3. In the same group, create an entry named **JARVIS Database Directory**. Set
   its password to the literal placeholder `{DB_DIR}` and save the database.
   KeePassXC expands the placeholder to the open file’s directory. JARVIS checks
   it along with the filename and auth entry UUID before using the record.

KeePassXC must be running, unlocked, and the active Secret Service provider in
the same desktop session. JARVIS refuses to fall back to another secret store
when this integration is configured. The KDBX file must be a regular file owned
by the JARVIS user with mode `0600`, in directories that are not group/world
writable.

If Linux process protection hides the KeePassXC executable from JARVIS,
use the included `systemd/keepassxc-secret-service.service` as a systemd
user service. On systems with KeePassXC installed at `/usr/bin/keepassxc`,
this lets JARVIS verify the provider against systemd's executable and main PID.
After unlocking your KDBX in KeePassXC, open **Database → Database Settings →
Secret Service Integration**, enable **Expose entries under this group**,
select the dedicated JARVIS group, and save the database.
If the connection was unavailable during startup, return to the JARVIS
terminal and press Enter to retry. The archive stays unlocked while you do this.

The Python files in `JARVIS_CLI_AUTHENTICATION/` are part of the JARVIS module.
They do not include a KeePassXC key file. If the KDBX requires one, each
installation must supply its own private copy at
`JARVIS_CLI_AUTHENTICATION/.config/jarvis_vault_keyfile.keyx` and select it in
KeePassXC. KeePassXC reads this file; JARVIS accesses the database through
KeePassXC's Secret Service and does not read the key file directly. Keep the
`.config` directory owner-only (`0700`) and the key file owner-readable
(`0400`). Git ignores the entire `.config` directory; never commit the key file.

When upgrading an older installation with a structured JARVIS account in the
enrolled entry, startup copies and verifies its MFA state in the encrypted
archive. If the archive already has a conflicting record, startup stops.
After JARVIS confirms the copy, set the entry’s Username and Password and remove
the legacy `FDO_SECRETS_DATA` attachment if present. Save and restart. JARVIS
reads the enrolled entry and leaves edits to KeePassXC. The directory marker
must retain its literal `{DB_DIR}` placeholder.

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
