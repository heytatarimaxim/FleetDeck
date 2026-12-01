# Changelog

## v2.10.4
- Added DXGI Desktop Duplication capture (`dxcam` / `bettercam` with `mss` fallback) on `Default` desktop.
- Added frame diffing (skip identical frames with 2s keepalive) and adaptive FPS/JPEG quality (drops to 4 FPS / lower quality when static, snaps back on motion or input).
- Added WebRTC `H264` / `VP8` codec preference, self-healing capture thread watchdog, and virtual-desktop multi-monitor mouse coordinate mapping.
- Disabled remote-to-local clipboard sync (`clipboard_update` / `Pull from PC`) so only local-to-remote clipboard sync remains.

## v2.10.3
- Eliminated `Ctrl+H` dialog startup lag by pre-warming `tkinter` and replacing blocking `gethostbyname()` with a fast UDP socket lookup.
- Throttled input-desktop polling in the `Ctrl+H` hotkey loop and suppressed PowerShell CLIXML progress output (`$ProgressPreference = 'SilentlyContinue'`) in `/scripts`.
- Tightened WebSocket open/close/ping timeouts in `agent/agent.py` for faster auto-reconnect after hub restarts.

## v2.10.2
- Added per-profile SMTP purposes (`Onboarding`, `Health Alerts`, `Tickets`) in `/admin/alerts` and `getSmtpProfileForTask()`.
- Implemented `deleteUser()` with `showCustomConfirm()` and `cache: 'no-store'` refresh in `/admin/users`.
- Cleared `/scripts` execution output on page refresh while keeping run history selectable.

## v2.10.1
- Redesigned Windows desktop popups (`Ctrl+H` Help Request, ticket confirmation toast, ticket reply notifications, and live support chat) to match FleetDeck's light card theme with Win11 DWM / Win10 rounded corners, bubble threads, priority pills, and taskbar work-area anchoring.

## v2.10.0
- Added script categories and `Single PC` device list targeting to `/scripts`, plus a new `Scripts` tab directly inside the Live Console modal.
- Added a technician/admin Duty system (`Enter Duty` / `Leave Duty`, `POST /api/duty`, `/admin/team` duty toggle) that routes live Help Desk tickets and notification emails only to On-Duty staff.
- Added Low Disk, High CPU, and High RAM telemetry threshold alerts (`agent.py` disk metrics + `/admin/alerts` config UI + built-in SMTP client) delivered only to On-Duty staff emails (excluding offline events).

## v2.9.0
- Added saved PowerShell playbook library and persistent run history (`server/scripts.json`, `server/script_runs.json`, `/scripts` view, `/api/scripts*`).
- Added bulk fleet execution targeting devices by tag, manual selection, or all online endpoints with non-blocking `-EncodedCommand` workers (`script_run` -> `script_result`) and live streaming output cards.

## v2.8.0
- Added Windows `Ctrl+H` global hotkey in `agent/agent.py` launching a Request Help dialog that auto-collects hostname, IP, OS, logged-in user, CPU/RAM, and an optional screen snapshot (`ticket_submit`).
- Added Help Desk tickets (`server/tickets.json`, `/tickets` view, `/api/tickets*` APIs restricted to authenticated technicians and admins) with status/priority filters, one-click console launch, and persistent threads.
- Added two-way Windows notification popups (`ticket_reply` -> `ticket_user_reply`) when technicians respond from `/tickets`.

## v2.7.0
- Added device aliases, color tags (`blue`, `emerald`, `amber`, `rose`, `violet`, `indigo`, `slate`), shared technician notes (`server/device_meta.json`), and `/fleet` tag filter pills + search matching.
- Added two-way on-screen support chat between the Live Console (`Chat` tab) and Windows hosts (`tkinter` topmost chat popup + `MessageBoxW` fallback in `agent/agent.py`), with live popup banner and simulated replies on `DEMO-WORKSTATION-01`.

## v2.6.0
- Added `FleetDeckElevation` Windows `LocalSystem` service (`--service` / `--elevated`) that spawns the agent worker inside the active console session.
- Switched screen capture and input workers to follow `OpenInputDesktop` / `SetThreadDesktop` across `Default` and `Winlogon` (UAC prompts and lock/login screens).
- Added real `Ctrl+Alt+Del` (`SendSAS`), `SoftwareSASGeneration` setup in `install.ps1`, elevation badge in the console header, and `Winlogon` demo mode.

## v2.5.0
- Replaced the one-shot command box with an interactive ConPTY PowerShell terminal using `xterm.js`.
- Added Windows text clipboard sync (`Send to PC` / `Pull from PC`) over both HTTP and HTTPS.
- Added OS shortcut combos (`Win`, `Win+R`, `Alt+Tab`, `Ctrl+Shift+Esc`, `Win+D`, `Win+E`, `Win+L`, `Ctrl+C`, `Ctrl+V`), touch gestures, and mobile soft-keyboard input.
- Added `DEMO-WORKSTATION-01` demo node, URL routes per view (`/fleet`, `/admin/team`, `/admin/devices`, `/admin/keys`, `/admin/audit`), collapsible admin sidebar submenu, and 6-per-page audit pagination.

## v2.4.1
- Saved sessions to `server/sessions.json` so logins survive restarts and refreshes.
- Reworked layout for phones (drawer nav, stacked console view, native pull-to-refresh).

## v2.4.0
- Added `stream_demand` gating so agents pause video and WASAPI audio capture when nobody is watching.

## v2.3.5
- Initial release with scrypt auth, token-checked WebSockets, ping/pong reaper, and frame backpressure.
