# FleetDeck

Self-hosted remote monitoring and management (RMM) hub and Windows desktop agent with live screen streaming, hardware telemetry, WASAPI loopback audio, remote mouse/keyboard input, and an interactive PowerShell console.

![FleetDeck Demo](https://github.com/user-attachments/assets/81394128-a512-4b47-9441-adad5601b497)

## Architecture

- **Central Hub (`server/server.js`):** Express + WebSocket broker (`ws`) with scrypt-hashed RBAC accounts, disk-persisted sessions (`sessions.json`), persistent enrollment tokens, `stream_demand` capture gating, OTA agent updates, ping/pong stale-socket reaping, and send-buffer backpressure protection.
- **Web Dashboard (`server/public/index.html`):** Responsive desktop/mobile fleet grid, single-slot `ImageBitmap` video decoder, optional WebRTC H.264 video + Web Audio API playback, interactive `xterm.js` console, and `/admin` management panel.
- **Windows Agent (`agent/agent.py`):** Python 3.10+ client using `mss`, `opencv-python`, `psutil`, `websockets`, Win32 ConPTY + clipboard sync, on-demand `soundcard` (WASAPI loopback), and optional `aiortc` (WebRTC).

See [CHANGELOG.md](CHANGELOG.md) for recent releases (`v2.5.0`: ConPTY shell, clipboard sync, OS macros, mobile touch controls).

## Quick Start

### 1. Run the Hub

```bash
cd server
npm install
node server.js
```

On first boot (when `server/users.json` and `server/tokens.json` do not exist):
- A default administrator account is initialized (`FLEETDECK_ADMIN_USER` / `FLEETDECK_ADMIN_EMAIL` / `FLEETDECK_ADMIN_PASS`, or a random generated password printed once to stdout).
- A unique enrollment key (`fldk_live_...`) is generated and saved to `server/tokens.json`.
- Copy `server/.env.example` to set custom values if needed.

### 2. Enroll a Windows Agent

Open the dashboard at `http://<hub-host>:3030`, sign in, open **Admin -> Deployment Tokens**, and run the generated PowerShell bootstrap command on the target Windows machine:

```powershell
irm "http://<hub-host>:3030/install.ps1?token=<enrollment-token>" | iex
```

Or run manually from `agent/`:

```powershell
pip install -r requirements.txt
python agent.py --hub ws://<hub-host>:3030 --token <enrollment-token>
```

## Security Notes

- Always terminate TLS (`https://` / `wss://`) with a reverse proxy (Nginx or Caddy) before exposing the hub outside a trusted LAN. Forward `X-Forwarded-Proto: https` so generated enrollment scripts use `https://` and `wss://`.
- `server/users.json`, `server/tokens.json`, `server/sessions.json`, `server/devices.json`, and `.env` are gitignored so live credentials, session tokens, and host inventories are never committed.
- Both viewer WebSocket sessions and agent enrollment handshakes validate active tokens server-side (`1008` close on invalid/missing auth).

## License

Source-Available (No Public Redistribution): see [LICENSE](LICENSE). Local use and private modifications are permitted; publishing or redistributing original or modified versions is prohibited.
