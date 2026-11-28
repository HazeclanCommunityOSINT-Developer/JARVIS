# Changelog

## Unreleased — 2026-11-27

### Added

- Added an optional native HTTPS sign-in listener (`jarvis_tls.py`, default
  `https://localhost:8769/`) for use without a tunnel. It terminates TLS 1.2+
  with forward-secret AEAD ciphers, serves the existing UID, password,
  authenticator, and voice-code sign-in through the same authentication
  backend, and exposes only the restricted dashboard routes. Enable it with
  `./bin/python jarvis_tls.py init`; certificate and key stay under
  `~/.config/jarvis` with strict ownership and permission checks. `init`,
  `status`, and startup warn when the origin is `localhost` or an IP address,
  because browsers share cookies between ports on the same host name; a dedicated
  host name avoids that.
- Added a UID step to dashboard sign-in. The authentication backend now issues
  each account a random UID at setup (existing accounts receive one on the next
  start), and the sign-in page asks for it before the password, authenticator,
  and voice-code steps. The UID is shown with the recovery codes, on the Account
  security page, and in the terminal at startup.
- Added Telegram-mediated assistance for inbound Twilio calls, including
  one-time expiring owner codes and conservative approve, deny, clarify,
  defer, cancel, and attention responses.
- Added a dedicated inbound-call model setting and concise, four-round tool
  handling for Twilio voice calls.
- Added local audio and transcript archiving through a private voice vault,
  including Telegram voice-note conversion and 2-minute/1 GB limits.
- Added a Debug dashboard page with runtime, disk, memory, dependency, vault,
  transcript, and recent-error diagnostics.
- Added a short-lived browser terminal using a locally built, network-disabled
  Podman/Docker container with no capabilities and only the JARVIS workspace
  mounted.
- Added Twilio call-status callbacks and live dashboard call-state reporting.
- Added downloaded-audio playback controls for Telegram and allowlisted inbound
  Twilio SMS.

### Changed

- Dashboard sign-in reads the enrolled KeePassXC entry’s Username and Password
  on each password check. The encrypted JARVIS archive holds MFA and recovery
  state. Upgrading a legacy KeePassXC account record verifies the archive copy
  before requesting any manual entry edits.
- Outbound Twilio calls now require a clear reason that is spoken at the start
  of the call.
- Telegram settings can now be enabled and restarted from the dashboard.
- Twilio webhook and dashboard settings now support the inbound-call model,
  connection-alert number, status callbacks, and caller-assistance state.
- Remote Telegram and Twilio conversations now use explicit, restricted tool
  allowlists and remain separate from saved personal conversation history.
- Dashboard controls now verify loopback origin and restrict diagnostics and
  terminal operations to the local interface.

### Fixed

- Public sign-in failures and pending login challenges have separate limits
  from direct local sign-in. Incorrect UIDs are counted per origin and socket peer.
- KeePassXC auth storage checks the enrolled entry UUID and open database
  directory before reading, updating, or migrating a dashboard account.
  Existing installations must complete the enrollment steps in the README.
- Dashboard requests from callers who are not signed in no longer return
  internal error text, such as "The vault is locked" or a KeePassXC Secret
  Service message. They receive a fixed message and the reason is printed in the
  JARVIS terminal; signed-in sessions and validation messages are unchanged.
- File-system permission errors raised while handling a dashboard request no
  longer put a path in the response, even for a signed-in session.
- Hardened local recording storage and JSON configuration writes with private
  permissions, atomic replacements, symlink checks, and size validation.
- Added stricter validation for remote owner replies so ambiguous or contradictory
  responses are never treated as approval.
- Telegram now fails closed: enabling the bot requires at least one allowed
  user ID, and messages from unlisted users (including `/id`) are ignored.
  Existing enabled configs with an empty allowlist will not start until IDs
  are added.

## v1.2.1 — 2026-11-26

### Added

- Added a local dashboard page showing read-only Konsole session contents, with
  a per-session display limit and a warning that terminal output may contain
  sensitive information.
- Added optional Twilio secretary mode to route non-blocked inbound callers to
  JARVIS, plus a configurable phone-number blocklist.
- Added private location check-ins by Google Maps SMS link from a configured,
  allowlisted owner number. Location history is stored locally with restrictive
  permissions and may be discussed only with allowlisted callers who ask.
- The startup greeting now begins with the local time and current weather.
- Twilio voice prompts use a British English male voice to better match JARVIS's
  local speech.

### Changed

- Twilio settings now expose the blocklist, secretary mode, and location-update
  owner in the dashboard.
- Updated Twilio and terminal-dashboard setup and privacy documentation.

## v1.2.0 — 2026-11-26

### Added

- Added live computer performance metrics to the dashboard: CPU and memory
  utilization, root filesystem usage, system load averages, and uptime.

### Fixed

- Keep pending facial-recognition profile permission changes selected while
  dashboard polling waits for the updated profile state.

## v1.1.02 — 2026-11-25

### Added

- Reorganized the local dashboard into menu pages for overview, conversation,
  activity, camera, face recognition, and settings. Navigation follows the URL
  fragment and adapts to narrow screens.
- Telegram private chats can now use voice notes as spoken requests. JARVIS
  transcribes notes up to 2 minutes and 20 MB locally, then replies with text.
- Voice requests display a `[thinking...]` status in the console and dashboard
  while JARVIS routes or generates a response.
- After a spoken reply, JARVIS listens for a follow-up for 10 seconds, so you can
  continue the conversation without repeating the wake phrase.
- Presence greetings include the active model, speech model, wake settings, VLC
  availability, and downloaded-audio index count, delivered as a dry systems report.
- JARVIS indexes supported audio files under the system Downloads folder and can
  search for and play matching tracks with VLC.

### Fixed

- Added deadlines to microphone reads and shared STT/Ollama lock waits, plus a
  five-minute Ollama request timeout, so stalled capture or concurrent requests
  surface as errors instead of blocking the voice loop indefinitely.
- Stop face-recognition and motion-watcher threads before JARVIS exits, avoiding
  abrupt interpreter shutdown while native camera code is running.
- Defer the first Ctrl+C during native speech transcription for a clean shutdown;
  a second Ctrl+C forces exit if the native call does not return.
- Hardened settings, memory, and conversation-history loading against malformed
  or inaccessible files, and made JSON writes safer and atomic.
- Improved Ollama fallback and failure reporting for weather, web search, system
  commands, and speech output. Speech recording now shuts down more reliably,
  and text-to-speech cleans up temporary audio and falls back when playback fails.
- Made Telegram polling and message handling more resilient to invalid updates,
  API failures, and callback errors; diagnostics redact the bot token.
- Improved dashboard response handling and server recovery, plus face profile
  validation, enrollment cleanup, model rebuilding, and recognition recovery.

## v1.1 — 2026-11-25

### Added

- Added a local dashboard for runtime status, conversations, tool activity,
  camera streaming, and runtime settings.
- Added optional facial recognition with profile enrollment and Guest, User,
  and Admin tool permissions. Admin commands require typed confirmation and
  fresh system authentication.
- Added an optional Telegram bot using Bot API long polling. Telegram access is
  limited to private chats and normal conversation, time, weather, and web
  search; shell, desktop controls, personal memory, and Admin commands are not
  exposed.

### Changed

- An empty Telegram `allowed_user_ids` list now allows private users to chat;
  a populated list restricts access to those IDs.
- Telegram configuration is read from `~/.config/jarvis/telegram.json` and
  kept outside the project repository.
- Added Telegram connection status, received-message activity, and webhook
  conflict diagnostics to the dashboard and terminal.
- Bundled the Python runtime dependencies for the supported Linux/Python 3.13
  setup.
