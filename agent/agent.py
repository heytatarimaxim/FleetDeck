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
import queue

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
AGENT_VERSION = "2.5.0"
TARGET_FPS = 60
FRAME_INTERVAL = 1.0 / TARGET_FPS
SCALE_WIDTH = 1920
SCALE_HEIGHT = 1080
JPEG_QUALITY = 65
THUMB_WIDTH = 854
THUMB_HEIGHT = 480
THUMB_FPS = 8
THUMB_QUALITY = 55

# Windows Native Input, Clipboard & ConPTY Bindings
user32 = ctypes.windll.user32 if platform.system() == "Windows" else None
kernel32 = ctypes.windll.kernel32 if platform.system() == "Windows" else None

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1

if user32 and kernel32:
    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("padding", ctypes.c_ubyte * 32)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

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

MACRO_COMBOS = {
    'win_r': [0x5B, ord('R')],
    'alt_tab': [0x12, 0x09],
    'ctrl_shift_esc': [0x11, 0x10, 0x1B],
    'win_d': [0x5B, ord('D')],
    'win_e': [0x5B, ord('E')],
    'win_key': [0x5B],
    'ctrl_c': [0x11, ord('C')],
    'ctrl_v': [0x11, ord('V')],
}

def inject_macro(macro_name: str):
    """Dispatches OS-level shortcut key combinations safely."""
    global last_input_time
    if not user32:
        return
    last_input_time = time.time()

    if macro_name == 'win_l':
        user32.LockWorkStation()
        return

    combo = MACRO_COMBOS.get(macro_name)
    if not combo:
        return

    for vk in combo:
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.015)
    for vk in reversed(combo):
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.01)

def inject_text_input(text: str):
    """Types arbitrary Unicode text via SendInput KEYEVENTF_UNICODE (ideal for mobile keyboards)."""
    global last_input_time
    if not user32 or not text:
        return
    last_input_time = time.time()

    for ch in text:
        if ch == '\n':
            user32.keybd_event(0x0D, 0, 0, 0)
            user32.keybd_event(0x0D, 0, KEYEVENTF_KEYUP, 0)
            continue
        code = ord(ch)
        down = INPUT(type=INPUT_KEYBOARD)
        down.union.ki = KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
        up = INPUT(type=INPUT_KEYBOARD)
        up.union.ki = KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
        arr = (INPUT * 2)(down, up)
        user32.SendInput(2, arr, ctypes.sizeof(INPUT))

last_clipboard_seq = 0

def get_clipboard_text():
    """Reads CF_UNICODETEXT from Windows clipboard safely (capped at 64 KB)."""
    if not user32 or not kernel32:
        return None
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            text = ctypes.wstring_at(ptr)
            return text[:65536]
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()

def set_clipboard_text(text: str) -> bool:
    """Writes UTF-16LE text to Windows clipboard and advances sequence guard."""
    global last_clipboard_seq
    if not user32 or not kernel32 or text is None:
        return False
    encoded = (text[:65536] + "\x00").encode("utf-16-le")
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not hmem:
        return False
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        return False
    ctypes.memmove(ptr, encoded, len(encoded))
    kernel32.GlobalUnlock(hmem)

    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(hmem)
        return False
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        last_clipboard_seq = user32.GetClipboardSequenceNumber()
        return True
    finally:
        user32.CloseClipboard()

class InteractivePTY:
    """Windows ConPTY interactive shell with clean pipe fallback."""
    def __init__(self, ws, loop, cols=80, rows=24):
        self.ws = ws
        self.loop = loop
        self.closed = False
        self.is_conpty = False
        self.hpc = None
        self.proc = None
        self.h_in_write = None
        self.h_out_read = None
        self.h_proc = None
        self.h_thread = None
        self.write_lock = threading.Lock()
        self._start(cols, rows)

    def _emit(self, msg_dict):
        if self.loop and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.ws.send(json.dumps(msg_dict)), self.loop)

    def _start(self, cols, rows):
        if platform.system() == "Windows" and kernel32 and hasattr(kernel32, "CreatePseudoConsole"):
            try:
                self._start_conpty(cols, rows)
                self.is_conpty = True
                return
            except Exception as e:
                print(f"[FleetDeck PTY] ConPTY init fallback ({e})")
                self.close()
                self.closed = False

        # Fallback piped interactive shell (older Windows or non-Windows test host)
        cmd = ["powershell.exe", "-NoLogo", "-NoExit"] if platform.system() == "Windows" else ["/bin/sh"]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        threading.Thread(target=self._read_fallback_loop, daemon=True, name="FleetDeck-PTY-Read").start()

    def _start_conpty(self, cols, rows):
        import msvcrt
        class COORD(ctypes.Structure):
            _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

        class STARTUPINFOW(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
            ]

        class STARTUPINFOEXW(ctypes.Structure):
            _fields_ = [("StartupInfo", STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

        class PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
            ]

        kernel32.CreatePseudoConsole.argtypes = [COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        kernel32.CreatePseudoConsole.restype = ctypes.c_long
        kernel32.ResizePseudoConsole.argtypes = [ctypes.c_void_p, COORD]
        kernel32.ResizePseudoConsole.restype = ctypes.c_long
        kernel32.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
        kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
        kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]

        in_read, in_write = wintypes.HANDLE(), wintypes.HANDLE()
        out_read, out_write = wintypes.HANDLE(), wintypes.HANDLE()
        if not kernel32.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0):
            raise OSError("CreatePipe input failed")
        if not kernel32.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0):
            kernel32.CloseHandle(in_read)
            kernel32.CloseHandle(in_write)
            raise OSError("CreatePipe output failed")

        hpc = ctypes.c_void_p()
        hr = kernel32.CreatePseudoConsole(COORD(max(20, cols), max(8, rows)), in_read, out_write, 0, ctypes.byref(hpc))
        kernel32.CloseHandle(in_read)
        kernel32.CloseHandle(out_write)
        if hr != 0:
            kernel32.CloseHandle(in_write)
            kernel32.CloseHandle(out_read)
            raise OSError(f"CreatePseudoConsole HRESULT 0x{hr & 0xFFFFFFFF:08X}")

        self.hpc = hpc
        self.h_in_write = in_write
        self.h_out_read = out_read

        attr_size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = (ctypes.c_byte * attr_size.value)()
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            raise OSError("InitializeProcThreadAttributeList failed")

        PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
        EXTENDED_STARTUPINFO_PRESENT = 0x00080000
        if not kernel32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, hpc, ctypes.sizeof(ctypes.c_void_p), None, None):
            kernel32.DeleteProcThreadAttributeList(attr_buf)
            raise OSError("UpdateProcThreadAttribute failed")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
        pi = PROCESS_INFORMATION()
        cmd_buf = ctypes.create_unicode_buffer("powershell.exe -NoLogo")
        ok = kernel32.CreateProcessW(None, cmd_buf, None, None, False, EXTENDED_STARTUPINFO_PRESENT, None, None, ctypes.byref(si), ctypes.byref(pi))
        kernel32.DeleteProcThreadAttributeList(attr_buf)
        if not ok:
            raise OSError("CreateProcessW failed")

        self.h_proc = pi.hProcess
        self.h_thread = pi.hThread
        threading.Thread(target=self._read_conpty_loop, daemon=True, name="FleetDeck-ConPTY-Read").start()

    def _read_conpty_loop(self):
        buf = ctypes.create_string_buffer(4096)
        read_bytes = wintypes.DWORD(0)
        try:
            while not self.closed and self.h_out_read:
                ok = kernel32.ReadFile(self.h_out_read, buf, 4096, ctypes.byref(read_bytes), None)
                if not ok or read_bytes.value == 0:
                    break
                chunk = buf.raw[:read_bytes.value].decode("utf-8", errors="replace")
                self._emit({"type": "pty_out", "data": chunk})
        except Exception:
            pass
        if not self.closed:
            self._emit({"type": "pty_exit", "code": 0})
            self.close()

    def _read_fallback_loop(self):
        try:
            while not self.closed and self.proc and self.proc.stdout:
                data = self.proc.stdout.read(1024)
                if not data:
                    break
                self._emit({"type": "pty_out", "data": data.decode("utf-8", errors="replace")})
        except Exception:
            pass
        if not self.closed:
            code = self.proc.poll() if self.proc else 0
            self._emit({"type": "pty_exit", "code": code if code is not None else 0})
            self.close()

    def write(self, data: str):
        if self.closed or not data:
            return
        raw = data.encode("utf-8", errors="replace")
        with self.write_lock:
            if self.is_conpty and self.h_in_write and kernel32:
                written = wintypes.DWORD(0)
                kernel32.WriteFile(self.h_in_write, raw, len(raw), ctypes.byref(written), None)
            elif self.proc and self.proc.stdin:
                try:
                    self.proc.stdin.write(raw)
                    self.proc.stdin.flush()
                except Exception:
                    pass

    def resize(self, cols: int, rows: int):
        if self.closed:
            return
        if self.is_conpty and self.hpc and kernel32:
            class COORD(ctypes.Structure):
                _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]
            try:
                kernel32.ResizePseudoConsole(self.hpc, COORD(max(20, int(cols)), max(8, int(rows))))
            except Exception:
                pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.h_proc and kernel32:
            try: kernel32.TerminateProcess(self.h_proc, 0)
            except Exception: pass
        if self.hpc and kernel32:
            try: kernel32.ClosePseudoConsole(self.hpc)
            except Exception: pass
            self.hpc = None
        for h_attr in ("h_in_write", "h_out_read", "h_thread", "h_proc"):
            h = getattr(self, h_attr, None)
            if h and kernel32:
                try: kernel32.CloseHandle(h)
                except Exception: pass
                setattr(self, h_attr, None)
        if self.proc:
            try: self.proc.terminate()
            except Exception: pass
            self.proc = None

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

                pty_session = None

                async def watchdog_loop():
                    global last_clipboard_seq
                    while True:
                        await asyncio.sleep(1.0)
                        if held_keys and (time.time() - last_input_time > 2.5):
                            release_all_modifiers()
                        if stream_mode == "live" and user32:
                            try:
                                seq = user32.GetClipboardSequenceNumber()
                                if seq != last_clipboard_seq:
                                    last_clipboard_seq = seq
                                    clip_txt = get_clipboard_text()
                                    if clip_txt is not None:
                                        await ws.send(json.dumps({"type": "clipboard_update", "text": clip_txt}))
                            except Exception:
                                pass

                async def receive_loop():
                    global selected_monitor_index
                    nonlocal stream_mode, pty_session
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

                            elif msg_type == "input_macro":
                                macro_name = data.get("macro", "")
                                inject_macro(macro_name)

                            elif msg_type == "input_text":
                                inject_text_input(data.get("text", ""))

                            elif msg_type == "clipboard_set":
                                set_clipboard_text(data.get("text", ""))

                            elif msg_type == "clipboard_get":
                                clip_txt = get_clipboard_text()
                                await ws.send(json.dumps({
                                    "type": "clipboard_update",
                                    "text": clip_txt if clip_txt is not None else ""
                                }))

                            elif msg_type == "pty_start":
                                if pty_session:
                                    pty_session.close()
                                cols = int(data.get("cols", 80))
                                rows = int(data.get("rows", 24))
                                pty_session = InteractivePTY(ws, loop, cols=cols, rows=rows)

                            elif msg_type == "pty_in":
                                if pty_session and not pty_session.closed:
                                    pty_session.write(data.get("data", ""))

                            elif msg_type == "pty_resize":
                                if pty_session and not pty_session.closed:
                                    pty_session.resize(data.get("cols", 80), data.get("rows", 24))

                            elif msg_type == "pty_stop":
                                if pty_session:
                                    pty_session.close()
                                    pty_session = None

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
                    if pty_session:
                        pty_session.close()
                        pty_session = None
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
