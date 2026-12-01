# Changelog

## v2.4.1 — Persistent Sessions & Mobile Responsive UI
- **Persistent Login (`server/sessions.json`):** Authenticated dashboard sessions now persist to disk across hub restarts, PM2 reloads, server reboots, and browser refreshes (default 30-day TTL via `FLEETDECK_SESSION_TTL_DAYS`), with automatic session revocation on logout, expiry, or user deletion.
- **Resilient Client Restore (`server/public/index.html`):** Temporary hub unavailability during restarts no longer wipes saved `localStorage` tokens; the client retries `/api/auth/me` automatically.
- **Responsive Mobile Layout:** Added off-canvas mobile navigation drawer, `100dvh` full-screen inspector modal stacking video over PowerShell, horizontally scrollable admin tables/tabs, and removed the unused workspace dropdown.

## v2.4.0 — On-Demand Stream & Audio Capture Gating
- **`stream_demand` Protocol:** Hub tracks active viewers, active console inspection, page visibility (`document.hidden`), and active view to push `idle` / `thumb` (`854x480 @ 8 FPS`) / `live` (`1920x1080 @ 60 FPS`) states.
- **Zero-Idle Capture & On-Demand Audio:** Windows agent pauses frame capture when no viewers are watching and only opens the WASAPI loopback audio recorder while a viewer has audio enabled.

## v2.3.5 — Initial Public Release
- **Hardened Auth & Token Validation:** `scrypt` salted password hashing, login brute-force rate limiting, mandatory WebSocket viewer session + agent enrollment token checks (`1008`), and HTML escaping across dashboard renders.
- **Relay Backpressure & Frame Conflation:** Viewer send-buffer caps (`512 KB` drop / `8 MB` terminate), 15s WebSocket ping/pong reaper, and per-device single-slot `ImageBitmap` decoding.
