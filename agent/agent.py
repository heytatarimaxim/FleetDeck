#!/usr/bin/env python3
"""
FleetDeck Windows Agent v2.3.0
- High-Performance 60 FPS Screen Capture via MSS & OpenCV
- WebRTC & H.264 Hardware/Software Video Pipeline (Sub-25ms glass-to-glass)
- WASAPI Audio Loopback Ingestion (24kHz Mono PCM streaming to Web Audio API)
- Remote PowerShell Subsystem Execution
- Remote Mouse & Keyboard Hardware Injection via Windows user32 API
- Anti-Thrash Jitter Filtering & Auto-Release Watchdog for Stasis Keys
- Interactive Desktop Attacher for Windows Service / NSSM Daemon Compatibility
"""

import sys
import os
import gc
import time
import json
import socket
import asyncio
import platform
import subprocess
import threading
import hashlib
import ctypes
from ctypes import wintypes

# Dependencies: mss, opencv-python, psutil, websockets, numpy, soundcard, cffi, aiortc, av
try:
    import mss
    import cv2
    import numpy as np
    import psutil
    import websockets
except ImportError:
    print("[FleetDeck Agent] Installing core dependencies...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "mss", "opencv-python", "psutil", "websockets", "numpy"])
    import mss
    import cv2
    import numpy as np
    import psutil
    import websockets

# Optional WebRTC Stack (aiortc + av)
try:
    from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack, RTCIceCandidate
    import av
    HAVE_WEBRTC = True
except ImportError:
    HAVE_WEBRTC = False

# Optional Audio Stack (soundcard / WASAPI)
try:
    import soundcard as sc
    HAVE_SOUNDCARD = True
except ImportError:
    sc = None
    HAVE_SOUNDCARD = False

# Configuration
import argparse
parser = argparse.ArgumentParser(description="FleetDeck Windows Agent")
parser.add_argument("--hub", default=os.environ.get("FLEETDECK_HUB", "ws://192.168.1.50:3030"), help="Hub WebSocket URL")
parser.add_argument("--token", default=os.environ.get("FLEETDECK_TOKEN", "fldk_live_default"), help="Enrollment Token")
args, _ = parser.parse_known_args()

HUB_URL = args.hub
AGENT_TOKEN = args.token
AGENT_VERSION = "2.4.0"
TARGET_FPS = 60
FRAME_INTERVAL = 1.0 / TARGET_FPS
SCALE_WIDTH = 1920
SCALE_HEIGHT = 1080
JPEG_QUALITY = 65
THUMB_WIDTH = 854
THUMB_HEIGHT = 480
THUMB_FPS = 8
THUMB_QUALITY = 55

# Windows Native Input Injection Structures & Constants
user32 = ctypes.windll.user32 if platform.system() == "Windows" else None
kernel32 = ctypes.windll.kernel32 if platform.system() == "Windows" else None

# Mouse Event Flags
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000

# Virtual Key Mapping for Common Browser Key Codes
VK_MAP = {
    'Enter': 0x0D, 'Backspace': 0x08, 'Tab': 0x09, 'Escape': 0x1B, 'Space': 0x20,
    'ArrowLeft': 0x25, 'ArrowUp': 0x26, 'ArrowRight': 0x27, 'ArrowDown': 0x28,
    'Delete': 0x2E, 'Home': 0x24, 'End': 0x23, 'PageUp': 0x21, 'PageDown': 0x22,
    'Control': 0x11, 'Shift': 0x10, 'Alt': 0x12, 'Meta': 0x5B,
    'ControlLeft': 0x11, 'ControlRight': 0x11,
    'AltLeft': 0x12, 'AltRight': 0x12,
    'ShiftLeft': 0x10, 'ShiftRight': 0x10,
    'MetaLeft': 0x5B, 'MetaRight': 0x5C, 'OSLeft': 0x5B, 'OSRight': 0x5C,
    'F1': 0x70, 'F2': 0x71, 'F3': 0x72, 'F4': 0x73, 'F5': 0x74, 'F6': 0x75,
    'F7': 0x76, 'F8': 0x77, 'F9': 0x78, 'F10': 0x79, 'F11': 0x7A, 'F12': 0x7B
}

held_keys = set()
last_input_time = time.time()
last_cursor_pos = [-1, -1]
latest_frame_bgr = None
latest_frame_lock = threading.Lock()
selected_monitor_index = 1
current_monitor_bounds = {"left": 0, "top": 0, "width": 1920, "height": 1080}

def get_target_monitor(sct_inst):
    """Resolves target display, strictly pinning to Primary/Main Display (Monitor 1)."""
    global current_monitor_bounds
    monitors = sct_inst.monitors
    if len(monitors) > 1:
        if 0 < selected_monitor_index < len(monitors):
            target = monitors[selected_monitor_index]
        else:
            target = monitors[1]
            for m in monitors[1:]:
                if m.get('is_primary') or (m.get('left') == 0 and m.get('top') == 0):
                    target = m
                    break
    else:
        target = monitors[0]
    current_monitor_bounds = target
    return target

def auto_attach_console():
    """Auto-heals headless/minimized RDP sessions by re-attaching to physical console."""
    if platform.system() == "Windows":
        try:
            res = subprocess.run(["qwinsta"], capture_output=True, text=True, timeout=2)
            for line in res.stdout.splitlines():
                if "Active" in line or "Disc" in line:
                    parts = line.split()
                    for p in parts:
                        if p.isdigit() and int(p) > 0:
                            subprocess.run(["tscon", str(int(p)), "/dest:console"], capture_output=True, timeout=2)
                            return
        except Exception:
            pass

def release_all_modifiers():
    """Emergency Input Flush: Releases stuck virtual modifiers & mouse buttons cleanly."""
    global held_keys
    if not user32:
        return
    for vk in [0x5B, 0x5C, 0x11, 0x12, 0x10]:
        user32.keybd_event(vk, 0, 2, 0)
    for vk in list(held_keys):
        try:
            user32.keybd_event(vk, 0, 2, 0)
        except Exception:
            pass
    held_keys.clear()

    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
    user32.mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)

def inject_mouse_event(action, norm_x, norm_y, button=0, delta_y=0):
    global last_input_time, last_cursor_pos, current_monitor_bounds
    if not user32:
        return
    last_input_time = time.time()

    # Map normalized coordinates strictly to the active target monitor's bounding box
    m_left = current_monitor_bounds.get("left", 0)
    m_top = current_monitor_bounds.get("top", 0)
    m_w = current_monitor_bounds.get("width", user32.GetSystemMetrics(0))
    m_h = current_monitor_bounds.get("height", user32.GetSystemMetrics(1))

    target_x = m_left + int(norm_x * m_w)
    target_y = m_top + int(norm_y * m_h)

    displacement = abs(target_x - last_cursor_pos[0]) + abs(target_y - last_cursor_pos[1])
    if action in ('down', 'up') or displacement > 4 or last_cursor_pos[0] < 0:
        user32.SetCursorPos(target_x, target_y)
        last_cursor_pos = [target_x, target_y]

    if action == 'down':
        if button == 0:
            user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        elif button == 2:
            user32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        elif button == 1:
            user32.mouse_event(MOUSEEVENTF_MIDDLEDOWN, 0, 0, 0, 0)
    elif action == 'up':
        if button == 0:
            user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        elif button == 2:
            user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
        elif button == 1:
            user32.mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)
    elif action == 'wheel':
        scroll_val = -int(delta_y)
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, scroll_val, 0)

def inject_key_event(action, key, code):
    global last_input_time, held_keys
    if not user32:
        return
    last_input_time = time.time()

    if key == 'Meta' or code in ('MetaLeft', 'MetaRight', 'OSLeft', 'OSRight'):
        if action == 'down':
            user32.keybd_event(0x5B, 0, 0, 0)
            user32.keybd_event(0x5B, 0, 2, 0)
        else:
            user32.keybd_event(0x5B, 0, 2, 0)
        return

    vk = VK_MAP.get(code) or VK_MAP.get(key)
    if not vk and len(key) == 1:
        vk = user32.VkKeyScanW(ord(key)) & 0xFF

    if vk:
        if action == 'down':
            held_keys.add(vk)
            user32.keybd_event(vk, 0, 0, 0)
        else:
            held_keys.discard(vk)
            user32.keybd_event(vk, 0, 2, 0)

def execute_powershell(command: str) -> str:
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            text=True,
            timeout=15
        )
        out = proc.stdout
        if proc.stderr:
            out += "\n" + proc.stderr
        return out.strip() or "[Command executed with 0 output]"
    except subprocess.TimeoutExpired:
        return "[ERROR: Command timed out after 15s]"
    except Exception as e:
        return f"[ERROR: {str(e)}]"

def execute_system_action(action: str, param: str = ""):
    if action == 'lock':
        if user32:
            user32.LockWorkStation()
        else:
            os.system("rundll32.exe user32.dll,LockWorkStation")
    elif action == 'reboot':
        os.system("shutdown /r /t 2 /f")
    elif action == 'shutdown':
        os.system("shutdown /s /t 2 /f")

# ----------------------------------------------------
# WebRTC H.264 Video Stream Track
# ----------------------------------------------------
if HAVE_WEBRTC:
    class ScreenVideoStreamTrack(VideoStreamTrack):
        kind = "video"

        def __init__(self):
            super().__init__()
            self._timestamp = 0

        async def recv(self):
            pts, time_base = await self.next_timestamp()
            with latest_frame_lock:
                if latest_frame_bgr is not None:
                    img = latest_frame_bgr.copy()
                else:
                    img = np.zeros((SCALE_HEIGHT, SCALE_WIDTH, 3), dtype=np.uint8)

            frame = av.VideoFrame.from_ndarray(img, format="bgr24")
            frame.pts = pts
            frame.time_base = time_base
            return frame

# ----------------------------------------------------
# Audio Ingestion Subsystem (WASAPI Loopback Capture)
# ----------------------------------------------------
def start_audio_capture(dev_id_bytes, ws, loop, stop_event, audio_enabled_event):
    """Captures WASAPI loopback audio on demand (24kHz 16-bit PCM) when requested by a viewer."""
    def audio_worker():
        global sc, HAVE_SOUNDCARD
        audio_prefix = bytes([0xAA, len(dev_id_bytes)]) + dev_id_bytes

        while not stop_event.is_set() and not loop.is_closed():
            if not audio_enabled_event.wait(0.25):
                continue

            if not HAVE_SOUNDCARD:
                try:
                    import soundcard as sc_dyn
                    sc = sc_dyn
                    HAVE_SOUNDCARD = True
                except ImportError:
                    return

            try:
                default_spk = sc.default_speaker()
                if not default_spk:
                    time.sleep(0.5)
                    continue
                mic = sc.get_microphone(id=default_spk.id, include_loopback=True)
                sample_rate = 24000
                chunk_size = 960 # 40ms audio slice
                pending_future = None

                with mic.recorder(samplerate=sample_rate, channels=1) as rec:
                    print(f"[FleetDeck Audio] WASAPI Loopback active on '{default_spk.name}' @ 24kHz")
                    while audio_enabled_event.is_set() and not stop_event.is_set() and not loop.is_closed():
                        data = rec.record(numframes=chunk_size)
                        if pending_future is not None and not pending_future.done():
                            continue
                        # Convert Float32 [-1.0, 1.0] to Signed Int16 PCM
                        pcm16 = (np.clip(data[:, 0], -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                        packet = audio_prefix + pcm16
                        pending_future = asyncio.run_coroutine_threadsafe(ws.send(packet), loop)
                print("[FleetDeck Audio] WASAPI Loopback paused (idle)")
            except Exception as e:
                print(f"[FleetDeck Audio] Loopback capture idle: {e}")
                time.sleep(0.5)

    t = threading.Thread(target=audio_worker, daemon=True, name="FleetDeck-Audio")
    t.start()
    return t

async def perform_self_update(url: str):
    """Zero-Touch OTA Self-Updater: downloads payload, validates, hot-swaps, and respawns."""
    try:
        import urllib.request
        current_script = os.path.abspath(__file__)
        staging_script = current_script + ".new"

        print(f"[FleetDeck Agent OTA] Fetching update payload from {url}...")
        req = urllib.request.Request(url, headers={"User-Agent": "FleetDeck-Agent-OTA"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            content = resp.read()

        if len(content) < 1000 or b"def agent_main" not in content:
            print("[FleetDeck Agent OTA] Validation error: payload corrupted or truncated.")
            return

        with open(staging_script, "wb") as f:
            f.write(content)

        old_script = current_script + ".bak"
        if os.path.exists(old_script):
            try: os.remove(old_script)
            except: pass

        try:
            os.replace(staging_script, current_script)
        except OSError:
            os.rename(current_script, old_script)
            os.rename(staging_script, current_script)

        print("[FleetDeck Agent OTA] Staged new payload. Spawning updated agent...")

        cmd = [sys.executable, current_script] + sys.argv[1:]
        flags = 0
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.Popen(cmd, creationflags=flags)

        await asyncio.sleep(0.5)
        os._exit(0)
    except Exception as e:
        print(f"[FleetDeck Agent OTA] Error during self-update: {e}")

async def agent_main():
    global latest_frame_bgr
    hostname = socket.gethostname()
    host_hash = hashlib.sha256(hostname.lower().encode('utf-8')).hexdigest()[:6]
    device_id = f"win-{hostname.lower()}-{host_hash}"
    total_ram_gb = round(psutil.virtual_memory().total / (1024**3), 1)

    print(f"[FleetDeck Agent] ID: {device_id} | Host: {hostname} | Version: {AGENT_VERSION} | WebRTC: {HAVE_WEBRTC} | Audio: {HAVE_SOUNDCARD}")
    print(f"[FleetDeck Agent] Connecting to Hub at {HUB_URL}...")

    # Single Instance Assurance: Terminate any stale agent siblings
    my_pid = os.getpid()
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            if proc.info['pid'] != my_pid and proc.info['cmdline']:
                line = " ".join(proc.info['cmdline'])
                if 'agent.py' in line:
                    print(f"[FleetDeck Agent] Terminating sibling agent process PID {proc.info['pid']}")
                    proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    release_all_modifiers()

    sct = mss.mss()
    monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
    encode_params_live = [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY]
    encode_params_thumb = [int(cv2.IMWRITE_JPEG_QUALITY), THUMB_QUALITY]

    dev_id_bytes = device_id.encode('utf-8')
    prefix_byte = bytes([len(dev_id_bytes)])
    header_bytes = prefix_byte + dev_id_bytes

    webrtc_pcs = set()

    while True:
        try:
            async with websockets.connect(HUB_URL, max_size=10*1024*1024, ping_interval=20, ping_timeout=20) as ws:
                print("[FleetDeck Agent] Connected to Hub successfully!")
                release_all_modifiers()
                loop = asyncio.get_running_loop()

                # 1. Register with Hub
                await ws.send(json.dumps({
                    "type": "register_agent",
                    "id": device_id,
                    "hostname": hostname,
                    "version": AGENT_VERSION,
                    "os": f"Windows {platform.release()}",
                    "cpu": psutil.cpu_percent(),
                    "ram": psutil.virtual_memory().percent,
                    "totalRam": f"{total_ram_gb} GB",
                    "fps": TARGET_FPS,
                    "webrtc": HAVE_WEBRTC,
                    "audio": HAVE_SOUNDCARD,
                    "token": AGENT_TOKEN
                }))

                # 2. Spawn On-Demand Audio & Stream Control State
                audio_stop_event = threading.Event()
                audio_enabled_event = threading.Event()
                stream_wake_event = asyncio.Event()
                stream_mode = "idle"
                start_audio_capture(dev_id_bytes, ws, loop, audio_stop_event, audio_enabled_event)

                # Tasks: Stream Sender + Telemetry Sender + Watchdog + Receiver
                async def stream_loop():
                    global latest_frame_bgr
                    current_sct = sct
                    consecutive_errs = 0
                    frame_counter = 0
                    while True:
                        try:
                            if stream_mode == "idle":
                                with latest_frame_lock:
                                    latest_frame_bgr = None
                                await stream_wake_event.wait()
                                continue

                            t_start = time.perf_counter()
                            is_live = stream_mode == "live"
                            target_w = SCALE_WIDTH if is_live else THUMB_WIDTH
                            target_h = SCALE_HEIGHT if is_live else THUMB_HEIGHT
                            interval = FRAME_INTERVAL if is_live else (1.0 / THUMB_FPS)
                            enc_params = encode_params_live if is_live else encode_params_thumb

                            target_mon = get_target_monitor(current_sct)
                            raw_shot = current_sct.grab(target_mon)
                            img = np.array(raw_shot)
                            del raw_shot
                            if img.shape[2] == 4:
                                img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                            if img.shape[1] != target_w or img.shape[0] != target_h:
                                frame = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
                            else:
                                frame = img

                            if is_live or webrtc_pcs:
                                with latest_frame_lock:
                                    latest_frame_bgr = frame

                            _, jpeg = cv2.imencode('.jpg', frame, enc_params)
                            packet = header_bytes + jpeg.tobytes()

                            await ws.send(packet)
                            consecutive_errs = 0
                            frame_counter += 1
                            if frame_counter >= 600:
                                frame_counter = 0
                                gc.collect()

                            elapsed = time.perf_counter() - t_start
                            sleep_time = max(0.001, interval - elapsed)
                            await asyncio.sleep(sleep_time)
                        except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed):
                            raise
                        except Exception as e:
                            consecutive_errs += 1
                            if consecutive_errs == 1 or consecutive_errs % 10 == 0:
                                auto_attach_console()
                            try:
                                current_sct.close()
                            except Exception:
                                pass
                            await asyncio.sleep(0.5)
                            try:
                                current_sct = mss.mss()
                            except Exception:
                                pass

                async def telemetry_loop():
                    while True:
                        await asyncio.sleep(1.5)
                        cpu = psutil.cpu_percent()
                        ram = psutil.virtual_memory().percent
                        await ws.send(json.dumps({
                            "type": "telemetry",
                            "cpu": cpu,
                            "ram": ram
                        }))

                async def watchdog_loop():
                    while True:
                        await asyncio.sleep(1.0)
                        if held_keys and (time.time() - last_input_time > 2.5):
                            release_all_modifiers()

                async def receive_loop():
                    global selected_monitor_index
                    nonlocal stream_mode
                    while True:
                        msg = await ws.recv()
                        try:
                            data = json.loads(msg)
                            msg_type = data.get("type")

                            if msg_type == "exec":
                                cmd = data.get("command", "")
                                res = execute_powershell(cmd)
                                await ws.send(json.dumps({
                                    "type": "cmd_res",
                                    "output": res
                                }))

                            elif msg_type == "action":
                                action = data.get("action")
                                param = data.get("param", "")
                                execute_system_action(action, param)

                            elif msg_type == "input_mouse":
                                inject_mouse_event(
                                    action=data.get("action", "move"),
                                    norm_x=data.get("x", 0),
                                    norm_y=data.get("y", 0),
                                    button=data.get("button", 0),
                                    delta_y=data.get("deltaY", 0)
                                )

                            elif msg_type == "input_key":
                                inject_key_event(
                                    action=data.get("action", "down"),
                                    key=data.get("key", ""),
                                    code=data.get("code", "")
                                )

                            elif msg_type == "input_reset":
                                release_all_modifiers()

                            elif msg_type == "select_monitor":
                                selected_monitor_index = int(data.get("index", 1))
                                print(f"[FleetDeck Agent] Switched active display capture to Monitor {selected_monitor_index}")

                            elif msg_type == "stream_demand":
                                new_mode = data.get("mode", "thumb")
                                if new_mode not in ("idle", "thumb", "live"):
                                    new_mode = "thumb"
                                wants_audio = bool(data.get("audio", False))
                                if new_mode != stream_mode:
                                    stream_mode = new_mode
                                    print(f"[FleetDeck Agent] Stream demand -> {stream_mode}")
                                if stream_mode == "idle":
                                    stream_wake_event.clear()
                                else:
                                    stream_wake_event.set()
                                if wants_audio:
                                    audio_enabled_event.set()
                                else:
                                    audio_enabled_event.clear()

                            elif msg_type == "webrtc_offer" and HAVE_WEBRTC:
                                offer_sdp = data.get("sdp")
                                pc = RTCPeerConnection()
                                webrtc_pcs.add(pc)

                                @pc.on("iceconnectionstatechange")
                                async def on_ice():
                                    if pc.iceConnectionState in ["failed", "closed"]:
                                        await pc.close()
                                        webrtc_pcs.discard(pc)

                                video_track = ScreenVideoStreamTrack()
                                pc.addTrack(video_track)

                                offer = RTCSessionDescription(sdp=offer_sdp, type="offer")
                                await pc.setRemoteDescription(offer)
                                answer = await pc.createAnswer()
                                await pc.setLocalDescription(answer)

                                await ws.send(json.dumps({
                                    "type": "webrtc_answer",
                                    "sdp": pc.localDescription.sdp
                                }))

                            elif msg_type == "webrtc_ice" and HAVE_WEBRTC:
                                cand_dict = data.get("candidate")
                                if cand_dict:
                                    try:
                                        candidate = RTCIceCandidate(
                                            sdpMid=cand_dict.get("sdpMid"),
                                            sdpMLineIndex=cand_dict.get("sdpMLineIndex"),
                                            candidate=cand_dict.get("candidate")
                                        )
                                        for p in list(webrtc_pcs):
                                            await p.addIceCandidate(candidate)
                                    except Exception:
                                        pass

                            elif msg_type == "self_update":
                                update_url = data.get("url")
                                new_ver = data.get("version", "latest")
                                print(f"[FleetDeck Agent OTA] Received update order to {new_ver} from {update_url}")
                                if update_url:
                                    asyncio.create_task(perform_self_update(update_url))

                        except Exception as e:
                            print(f"[Agent Rx Error] {e}")

                try:
                    await asyncio.gather(stream_loop(), telemetry_loop(), watchdog_loop(), receive_loop())
                finally:
                    audio_stop_event.set()
                    audio_enabled_event.clear()
                    stream_wake_event.set()
                    with latest_frame_lock:
                        latest_frame_bgr = None
                    for pc in list(webrtc_pcs):
                        try:
                            await pc.close()
                        except Exception:
                            pass
                    webrtc_pcs.clear()

        except Exception as e:
            release_all_modifiers()
            print(f"[FleetDeck Agent] Connection state ({e}). Reconnecting in 3s...")
            await asyncio.sleep(3)

if __name__ == "__main__":
    try:
        asyncio.run(agent_main())
    except KeyboardInterrupt:
        print("\n[FleetDeck Agent] Stopped by user.")
