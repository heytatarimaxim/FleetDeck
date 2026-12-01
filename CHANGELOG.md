# Changelog

## v2.6.0: UAC & Lock-Screen Elevation Bridge (LocalSystem Service)
- **LocalSystem Windows Service (`agent/agent.py`, `FleetDeckElevation`):** Added native Win32 SCM service (`StartServiceCtrlDispatcherW` / `RegisterServiceCtrlHandlerExW`) using `WTSGetActiveConsoleSessionId`, `DuplicateTokenEx(..., TokenSessionId)`, and `CreateProcessAsUserW` to host an interactive `SYSTEM` worker directly inside the active console session across logouts, user switches, and boot sign-in screens.
- **Secure Desktop Switching (`Winlogon` / UAC):** Moved capture onto a dedicated windowless `capture_worker` thread and input injection onto `start_input_worker`, calling `OpenInputDesktop` + `SetThreadDesktop` cleanly so both video capture and `SendInput` continue working inside elevated UAC prompts and Windows Lock/Sign-in screens.
- **Real `Ctrl+Alt+Del` (`SendSAS`) & Status Indicator:** Added `sas.dll` `SendSAS(False)` (`SoftwareSASGeneration=3` configured by `install.ps1` when elevated), a **Ctrl+Alt+Del** (`Security Screen`) entry in the **Keys** menu, live `#modal-elevation-badge` desktop/privilege reporting, and interactive Secure Desktop simulation on `DEMO-WORKSTATION-01`.

## v2.5.0: Interactive ConPTY Terminal, Clipboard Sync, OS Macros & Mobile Touch Controls
- **Interactive PTY Shell (`agent/agent.py`, `server/public/index.html`):** Replaced the stateless single-command box with a live `xterm.js` + `FitAddon` terminal backed by Windows `CreatePseudoConsole` (`ConPTY`) with `subprocess.Popen` fallback, supporting persistent working directory (`cd`), tab completion, `Ctrl+C` (`^C`), terminal resize (`pty_resize`), process restart, and quick action shortcuts (`ps`, `ip`, `cls`).
- **Bi-Directional Clipboard Sync (`agent/agent.py`, `server/server.js`, `server/public/index.html`):** Added Win32 `CF_UNICODETEXT` clipboard get/set and sequence-number change polling during live inspection, paired with a dashboard Clipboard popover (`Send to PC`, `Pull from PC`, `Auto-sync`) that works over both HTTP and HTTPS.
- **OS Shortcut Macros & Mobile Input Controls (`agent/agent.py`, `server/public/index.html`):** Added the `Keys` dropdown (`Win`, `Win+R`, `Alt+Tab`, `Ctrl+Shift+Esc`, `Win+D`, `Win+E`, `Ctrl+C`, `Ctrl+V`, `Win+L`) injected via Win32 `SendInput`, single-finger touch gestures on the live stream (drag to move, tap to left-click, 500ms hold to right-click), and a soft-keyboard bridge (`Keyboard` button -> `input_text`).

## v2.4.1: Persistent Sessions & Mobile Responsive UI
- **Persistent Login (`server/sessions.json`):** Authenticated dashboard sessions now persist to disk across hub restarts, PM2 reloads, server reboots, and browser refreshes (default 30-day TTL via `FLEETDECK_SESSION_TTL_DAYS`), with automatic session revocation on logout, expiry, or user deletion.
- **Resilient Client Restore (`server/public/index.html`):** Temporary hub unavailability during restarts no longer wipes saved `localStorage` tokens; the client retries `/api/auth/me` automatically.
- **Responsive Mobile Layout:** Added off-canvas mobile navigation drawer, `100dvh` full-screen inspector modal stacking video over PowerShell, horizontally scrollable admin tables/tabs, and removed the unused workspace dropdown.

## v2.4.0: On-Demand Stream & Audio Capture Gating
- **`stream_demand` Protocol:** Hub tracks active viewers, active console inspection, page visibility (`document.hidden`), and active view to push `idle` / `thumb` (`854x480 @ 8 FPS`) / `live` (`1920x1080 @ 60 FPS`) states.
- **Zero-Idle Capture & On-Demand Audio:** Windows agent pauses frame capture when no viewers are watching and only opens the WASAPI loopback audio recorder while a viewer has audio enabled.

## v2.3.5: Initial Public Release
- **Hardened Auth & Token Validation:** `scrypt` salted password hashing, login brute-force rate limiting, mandatory WebSocket viewer session + agent enrollment token checks (`1008`), and HTML escaping across dashboard renders.
- **Relay Backpressure & Frame Conflation:** Viewer send-buffer caps (`512 KB` drop / `8 MB` terminate), 15s WebSocket ping/pong reaper, and per-device single-slot `ImageBitmap` decoding.
