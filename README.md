# FleetDeck

Self-hosted remote desktop and fleet controller for Windows machines, built on Node.js and Python.

![FleetDeck Demo](https://github.com/user-attachments/assets/994b8799-0683-4820-bd1a-f19ba5df7f52)

## What's in here

- `server/server.js`: Node/Express hub and WebSocket relay (`ws`). Handles user accounts (`users.json`), technician On-Duty / Off-Duty state, persistent sessions (`sessions.json`), enrollment tokens (`tokens.json`), device notes/tags (`device_meta.json`), help desk tickets (`tickets.json`), saved PowerShell playbooks (`scripts.json`, `script_runs.json`), telemetry threshold alerts + SMTP delivery (`alerts_config.json`, `alerts_log.json`), audit logs, and an optional demo machine (`DEMO-WORKSTATION-01`).
- `server/public/index.html`: Web UI with live screen view (JPEG / optional WebRTC + audio), remote mouse/keyboard + mobile touch, ConPTY PowerShell + inline Scripts tab, clipboard sync, device aliases/tags/notes, `/tickets` help desk queue, `/scripts` runner, and `/admin/*` pages (`/admin/alerts`).
- `agent/agent.py`: Windows Python agent (`mss`, `opencv-python`, `psutil`, `websockets`, optional `soundcard`/`aiortc`). Includes a `LocalSystem` service mode (`--service`) for UAC prompts and lock screens, CPU/RAM/disk telemetry, a global `Ctrl+H` hotkey dialog for help desk tickets, and non-blocking bulk PowerShell execution (`script_run`).

See [CHANGELOG.md](CHANGELOG.md) for release history.

## Running it

Start the hub:

```bash
cd server
npm install
node server.js
```

On first start it prints a generated admin password (unless you set `FLEETDECK_ADMIN_USER` / `FLEETDECK_ADMIN_PASS` via `server/.env`) and writes an enrollment key to `server/tokens.json`.

Open `http://<hub-ip>:3030`, sign in, go to **Admin -> Enrollment Keys**, and run the generated PowerShell command on the Windows PC you want to add:

```powershell
irm "http://<hub-ip>:3030/install.ps1?token=<enrollment-token>" | iex
```

Run PowerShell as Administrator if you want the `FleetDeckElevation` Windows service installed for UAC, `Ctrl+Alt+Del`, and lock-screen control.

Manual agent launch without the installer:

```powershell
cd agent
pip install -r requirements.txt
python agent.py --hub ws://<hub-ip>:3030 --token <enrollment-token>
```

## Reverse proxy

If exposing FleetDeck outside a local network, put Nginx or Caddy in front of it for HTTPS/WSS and forward `X-Forwarded-Proto: https` so generated install commands use `https://` and `wss://`. Runtime files (`users.json`, `tokens.json`, `sessions.json`, `devices.json`, `device_meta.json`, `tickets.json`, `scripts.json`, `script_runs.json`, `alerts_config.json`, `alerts_log.json`, `.env`) are gitignored.

## License

Source-available, no public redistribution. See [LICENSE](LICENSE).
