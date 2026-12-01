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
import base64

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
parser.add_argument("--service", action="store_true", help="Run as LocalSystem Windows Service orchestrator")
parser.add_argument("--elevated", action="store_true", help="Launched in active console session under SYSTEM token")
args, _ = parser.parse_known_args()

HUB_URL = args.hub
AGENT_TOKEN = args.token
AGENT_VERSION = "2.10.5"
TARGET_FPS = 60
FRAME_INTERVAL = 1.0 / TARGET_FPS
SCALE_WIDTH = 1920
SCALE_HEIGHT = 1080
JPEG_QUALITY = 65
THUMB_WIDTH = 854
THUMB_HEIGHT = 480
THUMB_FPS = 8
THUMB_QUALITY = 55

# Windows Native Input, Clipboard, Secure Desktop & ConPTY Bindings
user32 = ctypes.windll.user32 if platform.system() == "Windows" else None
kernel32 = ctypes.windll.kernel32 if platform.system() == "Windows" else None
advapi32 = ctypes.windll.advapi32 if platform.system() == "Windows" else None

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1
DESKTOP_ALL_ACCESS = 0x01FF
UOI_NAME = 2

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
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    user32.SetThreadDesktop.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL

def is_process_elevated() -> bool:
    """Returns True when running with LocalSystem/Admin privileges on Windows."""
    if args.elevated or args.service:
        return True
    if platform.system() != "Windows":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False

def get_desktop_name(hdesk) -> str:
    if not user32 or not hdesk:
        return "Default"
    buf = ctypes.create_unicode_buffer(128)
    needed = wintypes.DWORD(0)
    if user32.GetUserObjectInformationW(hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return buf.value or "Default"
    return "Default"

def get_active_input_desktop_name() -> str:
    if not user32:
        return "Default"
    hdesk = user32.OpenInputDesktop(0, False, 0x0001)
    if not hdesk:
        return current_desktop_name
    try:
        return get_desktop_name(hdesk)
    finally:
        user32.CloseDesktop(hdesk)

def switch_thread_to_input_desktop():
    """Attaches the calling worker thread to whichever input desktop is active (Default, Winlogon, UAC).
    Returns (desktop_name, changed_bool). Gracefully degrades if non-SYSTEM user lacks Winlogon rights."""
    if not user32 or not kernel32:
        return ("Default", False)
    cur_h = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    cur_name = get_desktop_name(cur_h)
    h_in = user32.OpenInputDesktop(0, False, DESKTOP_ALL_ACCESS)
    if not h_in:
        h_in = user32.OpenInputDesktop(0, False, 0x0001 | 0x0002 | 0x0100)
    if not h_in:
        return (cur_name, False)
    try:
        in_name = get_desktop_name(h_in)
        if in_name != cur_name:
            if user32.SetThreadDesktop(h_in):
                return (in_name, True)
        return (cur_name, False)
    finally:
        user32.CloseDesktop(h_in)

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
held_mouse_buttons = set()
last_input_time = time.time()
last_cursor_pos = [-1, -1]
latest_frame_bgr = None
latest_frame_lock = threading.Lock()
selected_monitor_index = 1
current_monitor_bounds = {"left": 0, "top": 0, "width": 1920, "height": 1080}
current_desktop_name = "Default"
input_task_queue = queue.Queue(maxsize=256)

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

    for btn_flag in list(held_mouse_buttons):
        try:
            user32.mouse_event(btn_flag, 0, 0, 0, 0)
        except Exception:
            pass
    held_mouse_buttons.clear()

def inject_mouse_event(action, norm_x, norm_y, button=0, delta_y=0):
    global last_input_time, last_cursor_pos, current_monitor_bounds
    if not user32:
        return
    last_input_time = time.time()

    # Map normalized coordinates to active monitor bounds or full virtual desktop
    nx = max(0.0, min(1.0, float(norm_x)))
    ny = max(0.0, min(1.0, float(norm_y)))
    v_left = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    v_top = user32.GetSystemMetrics(77)    # SM_YVIRTUALSCREEN
    v_w = user32.GetSystemMetrics(78) or user32.GetSystemMetrics(0)  # SM_CXVIRTUALSCREEN
    v_h = user32.GetSystemMetrics(79) or user32.GetSystemMetrics(1)  # SM_CYVIRTUALSCREEN

    m_left = current_monitor_bounds.get("left", v_left)
    m_top = current_monitor_bounds.get("top", v_top)
    m_w = current_monitor_bounds.get("width", v_w)
    m_h = current_monitor_bounds.get("height", v_h)

    target_x = m_left + int(nx * m_w)
    target_y = m_top + int(ny * m_h)

    displacement = abs(target_x - last_cursor_pos[0]) + abs(target_y - last_cursor_pos[1])
    if action in ('down', 'up') or displacement > 4 or last_cursor_pos[0] < 0:
        user32.SetCursorPos(target_x, target_y)
        last_cursor_pos = [target_x, target_y]

    if action == 'down':
        if button == 0:
            held_mouse_buttons.add(MOUSEEVENTF_LEFTUP)
            user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        elif button == 2:
            held_mouse_buttons.add(MOUSEEVENTF_RIGHTUP)
            user32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        elif button == 1:
            held_mouse_buttons.add(MOUSEEVENTF_MIDDLEUP)
            user32.mouse_event(MOUSEEVENTF_MIDDLEDOWN, 0, 0, 0, 0)
    elif action == 'up':
        if button == 0:
            held_mouse_buttons.discard(MOUSEEVENTF_LEFTUP)
            user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        elif button == 2:
            held_mouse_buttons.discard(MOUSEEVENTF_RIGHTUP)
            user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
        elif button == 1:
            held_mouse_buttons.discard(MOUSEEVENTF_MIDDLEUP)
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

def inject_sas():
    """Sends Secure Attention Sequence (Ctrl+Alt+Del) using sas.dll when running as LocalSystem."""
    if platform.system() != "Windows":
        return False
    try:
        sas = ctypes.WinDLL("sas.dll")
        sas.SendSAS.argtypes = [wintypes.BOOL]
        sas.SendSAS.restype = None
        sas.SendSAS(False)
        return True
    except Exception as e:
        print(f"[FleetDeck SAS] SendSAS unavailable ({e})")
        return False

def inject_macro(macro_name: str):
    """Dispatches OS-level shortcut key combinations safely."""
    global last_input_time
    if not user32:
        return
    last_input_time = time.time()

    if macro_name == 'ctrl_alt_del':
        inject_sas()
        return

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

def start_input_worker():
    """Dedicated windowless thread attaching to Default or Winlogon desktop before input dispatch."""
    def _worker():
        while True:
            item = input_task_queue.get()
            if item is None:
                break
            try:
                switch_thread_to_input_desktop()
                kind, payload = item
                if kind == "mouse":
                    inject_mouse_event(*payload)
                elif kind == "key":
                    inject_key_event(*payload)
                elif kind == "macro":
                    inject_macro(payload)
                elif kind == "text":
                    inject_text_input(payload)
                elif kind == "reset":
                    release_all_modifiers()
            except Exception as e:
                print(f"[FleetDeck Input] Dispatch error: {e}")
    threading.Thread(target=_worker, daemon=True, name="FleetDeck-InputWorker").start()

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

def execute_script_job(command: str, timeout_sec: int = 30) -> dict:
    """Execute a saved multi-line PowerShell script without disturbing interactive PTY sessions."""
    started = time.monotonic()
    timeout_val = max(5, min(300, int(timeout_sec or 30)))
    cmd_text = str(command or "").strip()
    if not cmd_text:
        return {"ok": False, "exitCode": 1, "output": "[Empty script command]", "durationMs": 0}
    try:
        if platform.system() == "Windows":
            ps_script = "$ProgressPreference = 'SilentlyContinue'\n" + cmd_text
            encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
            args_list = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        else:
            args_list = ["/bin/sh", "-c", cmd_text]
            flags = 0

        proc = subprocess.run(
            args_list,
            capture_output=True,
            text=True,
            timeout=timeout_val,
            creationflags=flags
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        combined = proc.stdout or ""
        if proc.stderr:
            combined = (combined + "\n" + proc.stderr).strip() if combined else proc.stderr.strip()
        output = combined.strip() or f"[Completed cleanly with exit code {proc.returncode}]"
        if len(output) > 60000:
            output = output[:60000] + "\n...[truncated at 60000 chars]"
        return {
            "ok": proc.returncode == 0,
            "exitCode": proc.returncode,
            "output": output,
            "durationMs": duration_ms
        }
    except subprocess.TimeoutExpired:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "exitCode": 124,
            "output": f"[Timed out after {timeout_val}s]",
            "durationMs": duration_ms
        }
    except Exception as e:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "exitCode": 1,
            "output": f"[ERROR: {e}]",
            "durationMs": duration_ms
        }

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

        print("[FleetDeck Agent OTA] Staged new payload. Restarting agent...")
        if not args.elevated:
            cmd = [sys.executable, current_script] + sys.argv[1:]
            flags = 0
            if sys.platform == "win32":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.Popen(cmd, creationflags=flags)

        await asyncio.sleep(0.5)
        os._exit(0)
    except Exception as e:
        print(f"[FleetDeck Agent OTA] Error during self-update: {e}")

def enqueue_input(kind, payload):
    try:
        input_task_queue.put_nowait((kind, payload))
    except queue.Full:
        try:
            input_task_queue.get_nowait()
            input_task_queue.put_nowait((kind, payload))
        except Exception:
            pass

_FD_UI = {
    "page": "#F8FAFC",
    "card": "#FFFFFF",
    "subtle": "#F1F5F9",
    "border": "#E2E8F0",
    "border_strong": "#CBD5E1",
    "text": "#0F172A",
    "secondary": "#475569",
    "muted": "#64748B",
    "blue": "#2563EB",
    "blue_hover": "#1D4ED8",
    "blue_soft": "#EFF6FF",
    "blue_soft_fg": "#1D4ED8",
    "emerald_bg": "#ECFDF5",
    "emerald_fg": "#047857",
}

def _get_win_work_area(tk_root):
    """Returns usable Windows desktop bounds excluding the taskbar."""
    if platform.system() == "Windows" and user32:
        try:
            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
            rc = _RECT()
            if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
                return rc.left, rc.top, rc.right, rc.bottom
        except Exception:
            pass
    sw = tk_root.winfo_screenwidth()
    sh = tk_root.winfo_screenheight()
    return 0, 0, sw, max(120, sh - 48)

def _apply_win_rounded_corners(tk_root, radius: int = 14):
    """Applies Windows 11 DWM rounded corners & shadow with Win10 GDI clip fallback."""
    if platform.system() != "Windows" or not user32:
        return
    try:
        tk_root.update_idletasks()
        raw_hwnd = tk_root.winfo_id()
        hwnd = raw_hwnd
        try:
            root_hwnd = user32.GetAncestor(raw_hwnd, 2)
            if root_hwnd:
                hwnd = root_hwnd
        except Exception:
            pass

        win_build = 0
        try:
            win_build = sys.getwindowsversion().build
        except Exception:
            pass

        # Windows 11 (build >= 22000): hardware anti-aliased DWM rounding + light border + native drop shadow
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        if dwmapi:
            try:
                pref = ctypes.c_int(2)  # DWMWCP_ROUND
                dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
                border_col = ctypes.c_uint32(0x00F0E8E2)  # COLORREF 0x00BBGGRR for #E2E8F0
                dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_col), ctypes.sizeof(border_col))
            except Exception:
                pass

        # Windows 10 and earlier: GDI rounded region clip using physical HWND dimensions (DPI safe)
        if win_build < 22000:
            gdi32 = getattr(ctypes.windll, "gdi32", None)
            if gdi32:
                class _RECT(ctypes.Structure):
                    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
                rc = _RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    phys_w = max(1, rc.right - rc.left)
                    phys_h = max(1, rc.bottom - rc.top)
                    scale = max(1.0, phys_w / max(1, tk_root.winfo_width()))
                    d = int(radius * 2 * scale)
                    rgn = gdi32.CreateRoundRectRgn(0, 0, phys_w + 1, phys_h + 1, d, d)
                    if rgn:
                        user32.SetWindowRgn(hwnd, rgn, True)
    except Exception:
        pass

def _draw_rounded_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1
    ]
    return canvas.create_polygon(pts, smooth=True, **kwargs)

def _make_rounded_button(tk, parent, text: str, command, primary: bool = True, width: int = 112, height: int = 34):
    bg_parent = parent.cget("bg")
    fill = _FD_UI["blue"] if primary else _FD_UI["card"]
    hover = _FD_UI["blue_hover"] if primary else _FD_UI["subtle"]
    fg = "#FFFFFF" if primary else _FD_UI["text"]
    outline = "" if primary else _FD_UI["border_strong"]
    c = tk.Canvas(parent, width=width, height=height, bg=bg_parent, highlightthickness=0, bd=0, cursor="hand2")
    rect_id = _draw_rounded_rect(c, 1, 1, width - 2, height - 2, 16, fill=fill, outline=outline)
    c.create_text(width // 2, height // 2, text=text, fill=fg, font=("Segoe UI", 9, "bold"))
    c.bind("<Enter>", lambda _e: c.itemconfig(rect_id, fill=hover))
    c.bind("<Leave>", lambda _e: c.itemconfig(rect_id, fill=fill))
    c.bind("<Button-1>", lambda _e: command())
    return c

def _make_rounded_input(tk, parent, textvariable=None, height: int = 1, multiline: bool = False):
    bg_parent = parent.cget("bg")
    wrap = tk.Frame(parent, bg=bg_parent)
    border_c = tk.Canvas(wrap, bg=bg_parent, highlightthickness=0, bd=0)
    border_c.place(x=0, y=0, relwidth=1, relheight=1)

    inner = tk.Frame(wrap, bg=_FD_UI["card"], padx=10, pady=7)
    inner.pack(fill="both", expand=True, padx=2, pady=2)
    if multiline:
        w = tk.Text(inner, height=height, bg=_FD_UI["card"], fg=_FD_UI["text"], insertbackground=_FD_UI["blue"], font=("Segoe UI", 10), bd=0, wrap="word", relief="flat")
    else:
        kw = {"textvariable": textvariable} if textvariable is not None else {}
        w = tk.Entry(inner, bg=_FD_UI["card"], fg=_FD_UI["text"], insertbackground=_FD_UI["blue"], font=("Segoe UI", 10), bd=0, relief="flat", **kw)
    w.pack(fill="both", expand=True)

    state = {"focused": False}
    def _redraw(_ev=None):
        cw = max(12, border_c.winfo_width())
        ch = max(12, border_c.winfo_height())
        border_c.delete("all")
        bdr = _FD_UI["blue"] if state["focused"] else _FD_UI["border_strong"]
        _draw_rounded_rect(border_c, 1, 1, cw - 2, ch - 2, 12, fill=_FD_UI["card"], outline=bdr, width=2 if state["focused"] else 1)

    def _on_focus_in(_ev):
        state["focused"] = True
        _redraw()
    def _on_focus_out(_ev):
        state["focused"] = False
        _redraw()

    border_c.bind("<Configure>", _redraw)
    w.bind("<FocusIn>", _on_focus_in)
    w.bind("<FocusOut>", _on_focus_out)
    return wrap, w

def _make_rounded_checkbox(tk, parent, text: str, variable):
    bg_parent = parent.cget("bg")
    row = tk.Frame(parent, bg=bg_parent, cursor="hand2")
    box = tk.Canvas(row, width=20, height=20, bg=bg_parent, highlightthickness=0, bd=0, cursor="hand2")
    box.pack(side="left", padx=(0, 8))
    lbl = tk.Label(row, text=text, bg=bg_parent, fg=_FD_UI["secondary"], font=("Segoe UI", 9, "bold"), cursor="hand2")
    lbl.pack(side="left")

    def _redraw(hover=False):
        box.delete("all")
        checked = bool(variable.get())
        fill = _FD_UI["blue_hover"] if (checked and hover) else (_FD_UI["blue"] if checked else _FD_UI["card"])
        outline = _FD_UI["blue"] if checked else (_FD_UI["blue"] if hover else _FD_UI["border_strong"])
        _draw_rounded_rect(box, 1, 1, 18, 18, 8, fill=fill, outline=outline, width=1)
        if checked:
            box.create_line(5, 10, 8.5, 13.5, 15, 6.5, fill="#FFFFFF", width=2.2, capstyle="round", joinstyle="round")

    def _toggle(_ev=None):
        variable.set(not bool(variable.get()))
        _redraw(hover=True)

    for w in (row, box, lbl):
        w.bind("<Button-1>", _toggle)
        w.bind("<Enter>", lambda _e: _redraw(hover=True))
        w.bind("<Leave>", lambda _e: _redraw(hover=False))
    _redraw(hover=False)
    return row

def _make_bubble_chat_log(tk, parent, bubble_wrap: int = 265):
    outer = tk.Frame(parent, bg=_FD_UI["page"], highlightthickness=1, highlightbackground=_FD_UI["border"])
    canvas = tk.Canvas(outer, bg=_FD_UI["page"], highlightthickness=0, bd=0)
    canvas.pack(side="left", fill="both", expand=True)
    inner = tk.Frame(canvas, bg=_FD_UI["page"], padx=10, pady=10)
    win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

    def _sync_width(ev):
        canvas.itemconfig(win_id, width=ev.width)
    canvas.bind("<Configure>", _sync_width)
    inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<MouseWheel>", lambda ev: canvas.yview_scroll(int(-1 * (ev.delta / 120)), "units"))

    def append_bubble(sender: str, body_txt: str, is_self: bool = False):
        row = tk.Frame(inner, bg=_FD_UI["page"])
        row.pack(fill="x", pady=(0, 8))
        b_bg = _FD_UI["blue"] if is_self else _FD_UI["card"]
        b_fg = "#FFFFFF" if is_self else _FD_UI["text"]
        m_fg = "#DBEAFE" if is_self else _FD_UI["muted"]
        b_border = _FD_UI["blue"] if is_self else _FD_UI["border"]
        ts = time.strftime("%H:%M")
        card = tk.Frame(row, bg=b_bg, highlightthickness=1, highlightbackground=b_border, padx=10, pady=7)
        card.pack(anchor="e" if is_self else "w")
        tk.Label(card, text=f"{sender}  {ts}", bg=b_bg, fg=m_fg, font=("Segoe UI", 8, "bold"), anchor="w").pack(anchor="w")
        tk.Label(card, text=body_txt, bg=b_bg, fg=b_fg, font=("Segoe UI", 9), justify="left", wraplength=bubble_wrap, anchor="w").pack(anchor="w", pady=(2, 0))
        inner.update_idletasks()
        canvas.configure(scrollregion=canvas.bbox("all"))
        canvas.yview_moveto(1.0)

    return outer, append_bubble

def _create_fleetdeck_window(tk, width: int, height: int, title_text: str, subtitle_text: str = "", pill_text: str = "", pill_bg: str = None, pill_fg: str = None, pos: str = "bottom_right", on_close=None):
    root = tk.Tk()
    root.title(title_text)
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=_FD_UI["card"])

    wl, wt, wr, wb = _get_win_work_area(root)
    if pos == "center":
        x = max(wl + 12, wl + (wr - wl - width) // 2)
        y = max(wt + 12, wt + (wb - wt - height) // 2)
    else:
        x = max(wl + 12, wr - width - 18)
        y = max(wt + 12, wb - height - 18)
    root.geometry(f"{width}x{height}+{x}+{y}")

    shell = tk.Frame(root, bg=_FD_UI["card"], highlightthickness=1, highlightbackground=_FD_UI["border"])
    shell.pack(fill="both", expand=True)

    hdr = tk.Frame(shell, bg=_FD_UI["card"], padx=14, pady=11)
    hdr.pack(fill="x")

    drag = {"x": 0, "y": 0}
    def _start_drag(ev):
        drag["x"], drag["y"] = ev.x_root - root.winfo_x(), ev.y_root - root.winfo_y()
    def _do_drag(ev):
        root.geometry(f"+{ev.x_root - drag['x']}+{ev.y_root - drag['y']}")

    badge = tk.Canvas(hdr, width=28, height=28, bg=_FD_UI["card"], highlightthickness=0, bd=0)
    badge.pack(side="left", padx=(0, 10))
    _draw_rounded_rect(badge, 0, 0, 27, 27, 12, fill=_FD_UI["blue"], outline="")
    badge.create_text(14, 14, text="FD", fill="#FFFFFF", font=("Segoe UI", 9, "bold"))

    title_col = tk.Frame(hdr, bg=_FD_UI["card"])
    title_col.pack(side="left", fill="x", expand=True)
    title_lbl = tk.Label(title_col, text=title_text, bg=_FD_UI["card"], fg=_FD_UI["text"], font=("Segoe UI", 10, "bold"), anchor="w")
    title_lbl.pack(anchor="w")
    sub_lbl = None
    if subtitle_text is not None:
        sub_lbl = tk.Label(title_col, text=subtitle_text, bg=_FD_UI["card"], fg=_FD_UI["muted"], font=("Segoe UI", 8), anchor="w")
        sub_lbl.pack(anchor="w")

    if pill_text:
        p_bg = pill_bg or _FD_UI["blue_soft"]
        p_fg = pill_fg or _FD_UI["blue_soft_fg"]
        pill_lbl = tk.Label(hdr, text=pill_text, bg=p_bg, fg=p_fg, font=("Segoe UI", 8, "bold"), padx=8, pady=2)
        pill_lbl.pack(side="left", padx=(6, 6))
    else:
        pill_lbl = None

    close_fn = on_close or root.destroy
    close_btn = tk.Label(hdr, text="×", bg=_FD_UI["card"], fg=_FD_UI["muted"], font=("Segoe UI", 13, "bold"), padx=6, pady=1, cursor="hand2")
    close_btn.pack(side="right")
    close_btn.bind("<Enter>", lambda _e: close_btn.config(bg=_FD_UI["subtle"], fg=_FD_UI["text"]))
    close_btn.bind("<Leave>", lambda _e: close_btn.config(bg=_FD_UI["card"], fg=_FD_UI["muted"]))
    close_btn.bind("<Button-1>", lambda _e: close_fn())

    for drag_w in (hdr, badge, title_col, title_lbl) + ((sub_lbl,) if sub_lbl else ()):
        drag_w.bind("<ButtonPress-1>", _start_drag)
        drag_w.bind("<B1-Motion>", _do_drag)

    tk.Frame(shell, bg=_FD_UI["border"], height=1).pack(fill="x")
    body = tk.Frame(shell, bg=_FD_UI["page"])
    body.pack(fill="both", expand=True)

    root.after(20, lambda: _apply_win_rounded_corners(root, radius=14))
    return root, body, title_lbl, sub_lbl, pill_lbl

support_chat_queue = queue.Queue(maxsize=64)
support_chat_started = False
support_chat_lock = threading.Lock()

def show_support_message(ws, loop, author: str, text: str, force_popup: bool = True):
    """Displays a rounded website-styled desktop support chat window with two-way reply."""
    global support_chat_started
    if platform.system() != "Windows":
        print(f"[Support Chat] {author}: {text}")
        return

    def _run_chat_ui():
        try:
            import tkinter as tk
            root, body, _tl, _sl, _pl = _create_fleetdeck_window(
                tk, 390, 390,
                title_text="FleetDeck Support",
                subtitle_text="Live Technician Chat",
                pill_text="LIVE",
                pill_bg=_FD_UI["blue_soft"],
                pill_fg=_FD_UI["blue_soft_fg"],
                pos="bottom_right"
            )

            bottom = tk.Frame(body, bg=_FD_UI["card"], highlightthickness=1, highlightbackground=_FD_UI["border"], padx=10, pady=9)
            bottom.pack(side="bottom", fill="x", padx=12, pady=(0, 12))

            chat_frame, append_bubble = _make_bubble_chat_log(tk, body, bubble_wrap=250)
            chat_frame.pack(side="top", fill="both", expand=True, padx=12, pady=(12, 8))

            row = tk.Frame(bottom, bg=_FD_UI["card"])
            row.pack(fill="x")
            in_wrap, entry = _make_rounded_input(tk, row, multiline=False)

            def send_reply(event=None):
                reply = entry.get().strip()
                if not reply:
                    return
                entry.delete(0, "end")
                local_user = os.environ.get("USERNAME", "Desktop User")
                append_bubble("You", reply, is_self=True)
                if ws and loop and not loop.is_closed():
                    asyncio.run_coroutine_threadsafe(
                        ws.send(json.dumps({
                            "type": "support_chat",
                            "author": local_user,
                            "text": reply
                        })),
                        loop
                    )

            btn = _make_rounded_button(tk, row, "Send", send_reply, primary=True, width=74, height=34)
            btn.pack(side="right")
            in_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8))
            entry.bind("<Return>", send_reply)

            def poll_queue():
                try:
                    while True:
                        msg_author, msg_txt, is_pop = support_chat_queue.get_nowait()
                        append_bubble(msg_author, msg_txt, is_self=False)
                        if is_pop:
                            root.deiconify()
                            root.lift()
                            root.attributes("-topmost", True)
                            root.focus_force()
                            entry.focus_set()
                except queue.Empty:
                    pass
                root.after(150, poll_queue)

            root.after(80, poll_queue)
            root.mainloop()
        except Exception:
            if user32:
                try:
                    user32.MessageBoxW(0, f"{author}:\n\n{text}", "FleetDeck Support", 0x00040040)
                except Exception:
                    pass

    try:
        support_chat_queue.put_nowait((author or "Support", text, force_popup))
    except queue.Full:
        pass

    with support_chat_lock:
        if not support_chat_started:
            support_chat_started = True
            def _runner():
                global support_chat_started
                try:
                    _run_chat_ui()
                finally:
                    support_chat_started = False
            threading.Thread(target=_runner, daemon=True, name="FleetDeck-SupportChat").start()

# ----------------------------------------------------
# Help Desk: Ctrl+H Request Help Popup & Tech Reply Notifications
# ----------------------------------------------------
active_help_ws_ref = [None, None]
help_dialog_lock = threading.Lock()
help_dialog_open = False
ticket_reply_queue = queue.Queue(maxsize=32)
ticket_reply_started = False
ticket_reply_lock = threading.Lock()

def capture_ticket_snapshot_data_url() -> str:
    """Captures a lightweight JPEG snapshot (max 800x450) for attached help tickets."""
    try:
        frame = None
        with latest_frame_lock:
            if latest_frame_bgr is not None:
                frame = latest_frame_bgr.copy()
        if frame is None:
            with mss.mss() as temp_sct:
                mon = temp_sct.monitors[1] if len(temp_sct.monitors) > 1 else temp_sct.monitors[0]
                raw = temp_sct.grab(mon)
                img = np.array(raw)
                if img.shape[2] == 4:
                    img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                frame = img
        if frame is not None:
            h, w = frame.shape[:2]
            if w > 800:
                scale = 800.0 / w
                frame = cv2.resize(frame, (800, max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
            ok, jpg = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 60])
            if ok:
                return "data:image/jpeg;base64," + base64.b64encode(jpg.tobytes()).decode("ascii")
    except Exception:
        pass
    return ""

def build_ticket_submit_payload(requester: str, subject: str, priority: str, description: str, include_snapshot: bool = True) -> dict:
    """Constructs a structured ticket_submit packet with local machine metadata."""
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except Exception:
        local_ip = "127.0.0.1"
    win_user = os.environ.get("USERNAME") or os.environ.get("USER") or "User"
    cpu_pct = 0.0
    ram_pct = 0.0
    try:
        cpu_pct = round(psutil.cpu_percent(interval=0.2), 1)
        ram_pct = round(psutil.virtual_memory().percent, 1)
    except Exception:
        pass
    snap = capture_ticket_snapshot_data_url() if include_snapshot else ""
    return {
        "type": "ticket_submit",
        "requester": (requester or win_user).strip()[:64],
        "subject": (subject or "").strip()[:120],
        "priority": priority if priority in ("low", "normal", "high", "urgent") else "normal",
        "description": (description or "").strip()[:3000],
        "hostname": hostname,
        "ip": local_ip,
        "os": f"{platform.system()} {platform.release()}",
        "windowsUser": win_user,
        "cpu": cpu_pct,
        "ram": ram_pct,
        "snapshot": snap,
    }

def open_request_help_dialog():
    """Opens the 'Request Help' dialog on the user's Windows desktop (triggered by Ctrl+H)."""
    global help_dialog_open
    if platform.system() != "Windows":
        print("[FleetDeck HelpDesk] Request Help triggered (non-Windows host).")
        return
    with help_dialog_lock:
        if help_dialog_open:
            return
        help_dialog_open = True

    def _run():
        global help_dialog_open
        try:
            import tkinter as tk
            from tkinter import messagebox
            hostname = socket.gethostname()
            win_user = os.environ.get("USERNAME", "Employee")
            local_ip = "127.0.0.1"
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(0.05)
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
                s.close()
            except Exception:
                pass

            root, body, _tl, _sl, _pl = _create_fleetdeck_window(
                tk, 448, 515,
                title_text="Request IT Help",
                subtitle_text=f"{hostname} ({local_ip}) • {win_user}",
                pill_text="Ctrl+H",
                pill_bg=_FD_UI["blue_soft"],
                pill_fg=_FD_UI["blue_soft_fg"],
                pos="center"
            )
            root.bind("<Escape>", lambda _e: root.destroy())

            pad = tk.Frame(body, bg=_FD_UI["page"], padx=16, pady=14)
            pad.pack(fill="both", expand=True)

            tk.Label(pad, text="Your Name", bg=_FD_UI["page"], fg=_FD_UI["secondary"], font=("Segoe UI", 9, "bold")).pack(anchor="w")
            name_var = tk.StringVar(value=win_user)
            name_wrap, _name_entry = _make_rounded_input(tk, pad, textvariable=name_var)
            name_wrap.pack(fill="x", pady=(4, 10))

            tk.Label(pad, text="Subject", bg=_FD_UI["page"], fg=_FD_UI["secondary"], font=("Segoe UI", 9, "bold")).pack(anchor="w")
            subj_wrap, subj_entry = _make_rounded_input(tk, pad)
            subj_wrap.pack(fill="x", pady=(4, 10))
            root.after(60, lambda: (root.focus_force(), subj_entry.focus_set()))

            tk.Label(pad, text="Priority", bg=_FD_UI["page"], fg=_FD_UI["secondary"], font=("Segoe UI", 9, "bold")).pack(anchor="w")
            prio_var = tk.StringVar(value="normal")
            prio_frame = tk.Frame(pad, bg=_FD_UI["page"])
            prio_frame.pack(fill="x", pady=(4, 10))
            prio_styles = {
                "low": (_FD_UI["subtle"], _FD_UI["muted"], "#94A3B8"),
                "normal": (_FD_UI["blue_soft"], _FD_UI["blue_soft_fg"], _FD_UI["blue"]),
                "high": ("#FFEDD5", "#C2410C", "#EA580C"),
                "urgent": ("#FFE4E6", "#BE123C", "#E11D48"),
            }
            prio_btns = {}

            def refresh_prio_pills():
                cur = prio_var.get()
                for val, btn_lbl in prio_btns.items():
                    if val == cur:
                        s_bg, s_fg, s_bdr = prio_styles[val]
                        btn_lbl.config(bg=s_bg, fg=s_fg, highlightbackground=s_bdr)
                    else:
                        btn_lbl.config(bg=_FD_UI["card"], fg=_FD_UI["secondary"], highlightbackground=_FD_UI["border"])

            for label, val in (("Low", "low"), ("Normal", "normal"), ("High", "high"), ("Urgent", "urgent")):
                lbl = tk.Label(prio_frame, text=label, font=("Segoe UI", 9, "bold"), padx=12, pady=5, highlightthickness=1, cursor="hand2")
                lbl.pack(side="left", padx=(0, 7))
                lbl.bind("<Button-1>", lambda _e, v=val: (prio_var.set(v), refresh_prio_pills()))
                prio_btns[val] = lbl
            refresh_prio_pills()

            tk.Label(pad, text="What do you need help with?", bg=_FD_UI["page"], fg=_FD_UI["secondary"], font=("Segoe UI", 9, "bold")).pack(anchor="w")
            desc_wrap, desc_box = _make_rounded_input(tk, pad, height=5, multiline=True)
            desc_wrap.pack(fill="both", expand=True, pady=(4, 10))

            snap_var = tk.BooleanVar(value=True)
            _make_rounded_checkbox(tk, pad, "Include current screen snapshot with ticket", snap_var).pack(anchor="w", pady=(0, 12))

            def on_submit():
                subj = subj_entry.get().strip()
                desc = desc_box.get("1.0", "end").strip()
                if not subj:
                    messagebox.showwarning("Missing Subject", "Please enter a brief subject for your request.", parent=root)
                    return
                ws_conn, ws_loop = active_help_ws_ref
                if not ws_conn or not ws_loop or ws_loop.is_closed():
                    messagebox.showerror("Offline", "Agent is not connected to FleetDeck Hub yet. Try again in a moment.", parent=root)
                    return
                payload = build_ticket_submit_payload(name_var.get(), subj, prio_var.get(), desc or subj, snap_var.get())
                asyncio.run_coroutine_threadsafe(ws_conn.send(json.dumps(payload)), ws_loop)
                root.destroy()

            btns = tk.Frame(pad, bg=_FD_UI["page"])
            btns.pack(fill="x")
            _make_rounded_button(tk, btns, "Submit Request", on_submit, primary=True, width=132, height=36).pack(side="right", padx=(8, 0))
            _make_rounded_button(tk, btns, "Cancel", root.destroy, primary=False, width=88, height=36).pack(side="right")

            root.mainloop()
        except Exception as e:
            print(f"[FleetDeck HelpDesk] Dialog error: {e}")
        finally:
            with help_dialog_lock:
                help_dialog_open = False

    threading.Thread(target=_run, daemon=True, name="FleetDeck-HelpDialog").start()

def show_ticket_created_toast(ticket_id: str, subject: str = ""):
    """Displays a brief rounded confirmation card above the Windows taskbar."""
    if platform.system() != "Windows":
        print(f"[FleetDeck HelpDesk] Ticket {ticket_id} submitted.")
        return

    def _run_toast():
        try:
            import tkinter as tk
            root, body, _tl, _sl, _pl = _create_fleetdeck_window(
                tk, 360, 114,
                title_text=f"Ticket {ticket_id} Sent",
                subtitle_text="IT team has been notified",
                pill_text="SENT",
                pill_bg=_FD_UI["emerald_bg"],
                pill_fg=_FD_UI["emerald_fg"],
                pos="bottom_right"
            )
            msg = tk.Label(body, text=(subject or "A technician will review your request shortly.")[:84],
                           bg=_FD_UI["page"], fg=_FD_UI["secondary"], font=("Segoe UI", 9),
                           anchor="w", justify="left", wraplength=324, padx=14, pady=10)
            msg.pack(fill="both", expand=True)
            root.bind("<Escape>", lambda _e: root.destroy())
            root.after(4800, lambda: root.destroy())
            root.mainloop()
        except Exception:
            if user32:
                try:
                    user32.MessageBoxW(0, f"Ticket {ticket_id} submitted!\nA technician will review your request shortly.", "FleetDeck Help Desk", 0x00040040)
                except Exception:
                    pass

    threading.Thread(target=_run_toast, daemon=True, name="FleetDeck-TicketToast").start()

def show_ticket_reply_notification(ws, loop, ticket_id: str, subject: str, author: str, text: str, status: str = "in_progress"):
    """Displays a rounded FleetDeck-styled interactive popup above the taskbar when IT replies."""
    global ticket_reply_started
    if platform.system() != "Windows":
        print(f"[Ticket {ticket_id}] {author}: {text}")
        return
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass

    def _run_popup():
        try:
            import tkinter as tk
            root, body, title_lbl, subj_lbl, pill_lbl = _create_fleetdeck_window(
                tk, 400, 340,
                title_text=f"IT Support • {ticket_id}",
                subtitle_text=subject[:54],
                pill_text="UPDATE",
                pill_bg=_FD_UI["blue_soft"],
                pill_fg=_FD_UI["blue_soft_fg"],
                pos="bottom_right"
            )

            bottom = tk.Frame(body, bg=_FD_UI["card"], highlightthickness=1, highlightbackground=_FD_UI["border"], padx=10, pady=8)
            bottom.pack(side="bottom", fill="x", padx=12, pady=(0, 12))

            chat_frame, append_msg = _make_bubble_chat_log(tk, body, bubble_wrap=260)
            chat_frame.pack(side="top", fill="both", expand=True, padx=12, pady=(10, 8))

            row = tk.Frame(bottom, bg=_FD_UI["card"])
            row.pack(fill="x")
            in_wrap, entry = _make_rounded_input(tk, row, multiline=False)

            current_tid = [ticket_id]

            def send_user_reply(event=None):
                reply = entry.get().strip()
                if not reply:
                    return
                entry.delete(0, "end")
                local_user = os.environ.get("USERNAME", "Employee")
                append_msg("You", reply, is_self=True)
                if ws and loop and not loop.is_closed():
                    asyncio.run_coroutine_threadsafe(
                        ws.send(json.dumps({
                            "type": "ticket_user_reply",
                            "ticketId": current_tid[0],
                            "author": local_user,
                            "text": reply
                        })),
                        loop
                    )

            btn = _make_rounded_button(tk, row, "Reply", send_user_reply, primary=True, width=78, height=34)
            btn.pack(side="right")
            in_wrap.pack(side="left", fill="x", expand=True, padx=(0, 8))
            entry.bind("<Return>", send_user_reply)
            root.bind("<Escape>", lambda _e: root.destroy())

            def poll():
                try:
                    while True:
                        tid, subj, who, body_txt = ticket_reply_queue.get_nowait()
                        current_tid[0] = tid
                        title_lbl.config(text=f"IT Support • {tid}")
                        if subj_lbl:
                            subj_lbl.config(text=subj[:54])
                        append_msg(who, body_txt, is_self=False)
                        root.deiconify()
                        root.lift()
                        root.attributes("-topmost", True)
                        root.focus_force()
                        entry.focus_set()
                except queue.Empty:
                    pass
                root.after(150, poll)

            root.after(80, poll)
            root.mainloop()
        except Exception:
            if user32:
                try:
                    user32.MessageBoxW(0, f"[{ticket_id}] {subject}\n\n{author}: {text}", "FleetDeck IT Support", 0x00040040)
                except Exception:
                    pass

    try:
        ticket_reply_queue.put_nowait((ticket_id, subject or "Support Ticket", author or "Technician", text))
    except queue.Full:
        pass

    with ticket_reply_lock:
        if not ticket_reply_started:
            ticket_reply_started = True
            def _runner():
                global ticket_reply_started
                try:
                    _run_popup()
                finally:
                    ticket_reply_started = False
            threading.Thread(target=_runner, daemon=True, name="FleetDeck-TicketPopup").start()

def start_help_hotkey_listener():
    """Registers global Windows hotkey Ctrl+H to launch the Request Help popup."""
    if platform.system() != "Windows" or not user32:
        return
    MOD_CONTROL = 0x0002
    MOD_NOREPEAT = 0x4000
    VK_H = 0x48
    WM_HOTKEY = 0x0312
    HOTKEY_ID = 0x4852

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD), ("pt", POINT)
        ]

    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    user32.PeekMessageW.restype = wintypes.BOOL

    def _loop():
        try:
            import tkinter  # Pre-warm tkinter so Ctrl+H opens immediately
        except Exception:
            pass
        switch_thread_to_input_desktop()
        registered = bool(user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_NOREPEAT, VK_H))
        msg = MSG()
        tick = 0
        while True:
            tick += 1
            if tick % 25 == 0 or not registered:
                desk, changed = switch_thread_to_input_desktop()
                if changed or (not registered and desk == "Default"):
                    try: user32.UnregisterHotKey(None, HOTKEY_ID)
                    except Exception: pass
                    registered = bool(user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_NOREPEAT, VK_H))

            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    open_request_help_dialog()
            time.sleep(0.08)

    threading.Thread(target=_loop, daemon=True, name="FleetDeck-CtrlH-Hotkey").start()

async def agent_main():
    global latest_frame_bgr, current_desktop_name
    hostname = socket.gethostname()
    host_hash = hashlib.sha256(hostname.lower().encode('utf-8')).hexdigest()[:6]
    device_id = f"win-{hostname.lower()}-{host_hash}"
    total_ram_gb = round(psutil.virtual_memory().total / (1024**3), 1)
    elevated_flag = is_process_elevated()

    print(f"[FleetDeck Agent] ID: {device_id} | Host: {hostname} | Version: {AGENT_VERSION} | Elevated: {elevated_flag} | WebRTC: {HAVE_WEBRTC} | Audio: {HAVE_SOUNDCARD}")
    print(f"[FleetDeck Agent] Connecting to Hub at {HUB_URL}...")

    # Single Instance Assurance: Terminate stale non-service agent siblings
    my_pid = os.getpid()
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            if proc.info['pid'] != my_pid and proc.info['cmdline']:
                line = " ".join(proc.info['cmdline'])
                if 'agent.py' in line and '--service' not in line:
                    print(f"[FleetDeck Agent] Terminating sibling agent process PID {proc.info['pid']}")
                    proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    start_input_worker()
    start_help_hotkey_listener()
    enqueue_input("reset", None)

    encode_params_live = [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY]
    encode_params_thumb = [int(cv2.IMWRITE_JPEG_QUALITY), THUMB_QUALITY]

    dev_id_bytes = device_id.encode('utf-8')
    prefix_byte = bytes([len(dev_id_bytes)])
    header_bytes = prefix_byte + dev_id_bytes

    webrtc_pcs = set()

    while True:
        try:
            async with websockets.connect(HUB_URL, max_size=10*1024*1024, open_timeout=10, close_timeout=5, ping_interval=10, ping_timeout=10) as ws:
                print("[FleetDeck Agent] Connected to Hub successfully!")
                release_all_modifiers()
                loop = asyncio.get_running_loop()
                active_help_ws_ref[0] = ws
                active_help_ws_ref[1] = loop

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
                    "elevated": elevated_flag,
                    "desktop": current_desktop_name,
                    "token": AGENT_TOKEN
                }))

                # 2. Spawn On-Demand Audio & Stream Control State
                audio_stop_event = threading.Event()
                audio_enabled_event = threading.Event()
                stream_wake_event = asyncio.Event()
                stream_mode = "idle"
                start_audio_capture(dev_id_bytes, ws, loop, audio_stop_event, audio_enabled_event)

                # Tasks: Secure-Desktop Screen Capture Worker + Telemetry + Watchdog + Receiver
                async def stream_loop():
                    global latest_frame_bgr, current_desktop_name
                    stop_cap = threading.Event()
                    frame_q = queue.Queue(maxsize=2)

                    last_cap_heartbeat = time.time()

                    def capture_worker():
                        nonlocal frame_q, last_cap_heartbeat
                        global current_desktop_name, latest_frame_bgr
                        local_sct = None
                        dxgi_cam = None
                        dxgi_tried = False
                        last_desk = None
                        frame_counter = 0
                        prev_sample = None
                        last_sent_time = 0.0
                        last_motion_time = time.time()
                        encode_params_static = [int(cv2.IMWRITE_JPEG_QUALITY), max(45, JPEG_QUALITY - 15)]

                        while not stop_cap.is_set() and not loop.is_closed():
                            last_cap_heartbeat = time.time()
                            mode_snapshot = stream_mode
                            if mode_snapshot == "idle":
                                with latest_frame_lock:
                                    latest_frame_bgr = None
                                prev_sample = None
                                time.sleep(0.08)
                                continue

                            t_start = time.perf_counter()
                            is_live = mode_snapshot == "live"
                            target_w = SCALE_WIDTH if is_live else THUMB_WIDTH
                            target_h = SCALE_HEIGHT if is_live else THUMB_HEIGHT

                            try:
                                desk_name, switched = switch_thread_to_input_desktop()
                                if desk_name != current_desktop_name:
                                    current_desktop_name = desk_name

                                # Lazy-init DXGI (dxcam / bettercam) on Default desktop, fallback to mss
                                if not dxgi_tried and desk_name == "Default":
                                    dxgi_tried = True
                                    for mod_name in ("dxcam", "bettercam"):
                                        try:
                                            dx_mod = __import__(mod_name)
                                            dxgi_cam = dx_mod.create(output_color="BGR")
                                            break
                                        except Exception:
                                            dxgi_cam = None

                                img = None
                                if dxgi_cam is not None and desk_name == "Default":
                                    try:
                                        img = dxgi_cam.grab()
                                    except Exception:
                                        dxgi_cam = None
                                        img = None

                                if img is None:
                                    if local_sct is None or switched or desk_name != last_desk:
                                        if local_sct is not None:
                                            try: local_sct.close()
                                            except Exception: pass
                                        local_sct = mss.mss()
                                        last_desk = desk_name
                                    target_mon = get_target_monitor(local_sct)
                                    raw_shot = local_sct.grab(target_mon)
                                    img = np.array(raw_shot)
                                    del raw_shot
                                    if img.shape[2] == 4:
                                        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

                                if img.shape[1] != target_w or img.shape[0] != target_h:
                                    frame = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_LINEAR)
                                else:
                                    frame = img

                                # Dirty-rect / frame diffing + adaptive FPS & JPEG quality
                                sample = frame[::8, ::8]
                                now_ts = time.time()
                                changed = prev_sample is None or sample.shape != prev_sample.shape or not np.array_equal(sample, prev_sample)
                                if changed:
                                    prev_sample = sample.copy()
                                    last_motion_time = now_ts

                                recent_input = (now_ts - last_input_time) < 1.5
                                is_static = is_live and not recent_input and (now_ts - last_motion_time) > 1.5
                                interval = (0.25 if is_static else FRAME_INTERVAL) if is_live else (1.0 / THUMB_FPS)
                                enc_params = (encode_params_static if is_static else encode_params_live) if is_live else encode_params_thumb

                                if is_live or webrtc_pcs:
                                    with latest_frame_lock:
                                        latest_frame_bgr = frame

                                # Skip sending identical frames (keepalive every 2.0s)
                                if changed or (now_ts - last_sent_time) >= 2.0:
                                    _, jpeg = cv2.imencode('.jpg', frame, enc_params)
                                    packet = header_bytes + jpeg.tobytes()
                                    last_sent_time = now_ts
                                    try:
                                        frame_q.put_nowait(packet)
                                    except queue.Full:
                                        try: frame_q.get_nowait()
                                        except Exception: pass
                                        try: frame_q.put_nowait(packet)
                                        except Exception: pass

                                frame_counter += 1
                                if frame_counter >= 600:
                                    frame_counter = 0
                                    gc.collect()
                            except Exception:
                                if local_sct is not None:
                                    try: local_sct.close()
                                    except Exception: pass
                                    local_sct = None
                                auto_attach_console()
                                time.sleep(0.35)
                                continue

                            elapsed = time.perf_counter() - t_start
                            sleep_time = max(0.001, interval - elapsed)
                            time.sleep(sleep_time)

                        if local_sct is not None:
                            try: local_sct.close()
                            except Exception: pass

                    cap_thread = threading.Thread(target=capture_worker, daemon=True, name="FleetDeck-Capture")
                    cap_thread.start()
                    try:
                        while True:
                            if stream_mode == "idle":
                                await stream_wake_event.wait()
                                continue
                            # Self-healing watchdog: respawn capture thread if stalled
                            if not cap_thread.is_alive() or (time.time() - last_cap_heartbeat) > 6.0:
                                last_cap_heartbeat = time.time()
                                cap_thread = threading.Thread(target=capture_worker, daemon=True, name="FleetDeck-Capture")
                                cap_thread.start()
                            try:
                                pkt = await asyncio.wait_for(loop.run_in_executor(None, frame_q.get, True, 1.0), timeout=1.5)
                                if pkt:
                                    await ws.send(pkt)
                            except (queue.Empty, asyncio.TimeoutError):
                                continue
                    finally:
                        stop_cap.set()
                        try: frame_q.put_nowait(None)
                        except Exception: pass

                async def telemetry_loop():
                    global current_desktop_name
                    disk_root = (os.environ.get("SystemDrive", "C:") + "\\") if platform.system() == "Windows" else "/"
                    while True:
                        await asyncio.sleep(1.5)
                        cpu = psutil.cpu_percent()
                        ram = psutil.virtual_memory().percent
                        disk_pct = None
                        disk_free_gb = None
                        try:
                            du = psutil.disk_usage(disk_root)
                            disk_pct = round(du.percent, 1)
                            disk_free_gb = round(du.free / (1024 ** 3), 1)
                        except Exception:
                            pass
                        if user32:
                            current_desktop_name = get_active_input_desktop_name()
                        payload = {
                            "type": "telemetry",
                            "cpu": cpu,
                            "ram": ram,
                            "elevated": elevated_flag,
                            "desktop": current_desktop_name
                        }
                        if disk_pct is not None:
                            payload["disk"] = disk_pct
                            payload["diskFreeGb"] = disk_free_gb
                        await ws.send(json.dumps(payload))

                pty_session = None

                async def watchdog_loop():
                    global last_clipboard_seq
                    while True:
                        await asyncio.sleep(1.0)
                        if held_keys and (time.time() - last_input_time > 2.5):
                            enqueue_input("reset", None)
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
                                enqueue_input("mouse", (
                                    data.get("action", "move"),
                                    data.get("x", 0),
                                    data.get("y", 0),
                                    data.get("button", 0),
                                    data.get("deltaY", 0)
                                ))

                            elif msg_type == "input_key":
                                enqueue_input("key", (
                                    data.get("action", "down"),
                                    data.get("key", ""),
                                    data.get("code", "")
                                ))

                            elif msg_type == "input_reset":
                                enqueue_input("reset", None)

                            elif msg_type == "input_macro":
                                enqueue_input("macro", data.get("macro", ""))

                            elif msg_type == "input_text":
                                enqueue_input("text", data.get("text", ""))

                            elif msg_type == "support_chat":
                                show_support_message(
                                    ws,
                                    loop,
                                    data.get("author", "Technician"),
                                    data.get("text", ""),
                                    bool(data.get("prompt", True))
                                )

                            elif msg_type == "ticket_created":
                                t_obj = data.get("ticket", {})
                                t_id = t_obj.get("id", "TCK")
                                show_ticket_created_toast(t_id, t_obj.get("subject", ""))

                            elif msg_type == "ticket_reply":
                                show_ticket_reply_notification(
                                    ws,
                                    loop,
                                    data.get("ticketId", ""),
                                    data.get("subject", "Support Request"),
                                    data.get("author", "Technician"),
                                    data.get("text", ""),
                                    data.get("status", "in_progress")
                                )

                            elif msg_type == "clipboard_set":
                                set_clipboard_text(data.get("text", ""))

                            elif msg_type == "clipboard_get":
                                clip_txt = get_clipboard_text()
                                await ws.send(json.dumps({
                                    "type": "clipboard_update",
                                    "text": clip_txt if clip_txt is not None else ""
                                }))

                            elif msg_type == "file_list":
                                req_id = data.get("reqId", "")
                                req_path = str(data.get("path") or "").strip()
                                if not req_path:
                                    req_path = os.path.expanduser("~")
                                try:
                                    norm_p = os.path.abspath(req_path)
                                    entries = []
                                    with os.scandir(norm_p) as it:
                                        for entry in it:
                                            try:
                                                st = entry.stat(follow_symlinks=False)
                                                entries.append({
                                                    "name": entry.name,
                                                    "isDir": entry.is_dir(follow_symlinks=False),
                                                    "size": 0 if entry.is_dir(follow_symlinks=False) else st.st_size,
                                                    "mtime": int(st.st_mtime * 1000)
                                                })
                                            except Exception:
                                                pass
                                    entries.sort(key=lambda e: (not e["isDir"], e["name"].lower()))
                                    await ws.send(json.dumps({
                                        "type": "file_list_res",
                                        "reqId": req_id,
                                        "path": norm_p,
                                        "entries": entries[:400]
                                    }))
                                except Exception as fe:
                                    await ws.send(json.dumps({
                                        "type": "file_list_res",
                                        "reqId": req_id,
                                        "path": req_path,
                                        "entries": [],
                                        "error": str(fe)
                                    }))

                            elif msg_type == "file_upload":
                                req_id = data.get("reqId", "")
                                dest_dir = str(data.get("path") or os.path.expanduser("~")).strip()
                                fname = os.path.basename(str(data.get("name") or "upload.bin"))
                                raw_b64 = data.get("dataB64") or ""
                                try:
                                    dest_path = os.path.join(os.path.abspath(dest_dir), fname)
                                    with open(dest_path, "wb") as f:
                                        f.write(base64.b64decode(raw_b64))
                                    await ws.send(json.dumps({
                                        "type": "file_upload_res",
                                        "reqId": req_id,
                                        "ok": True,
                                        "path": dest_path
                                    }))
                                except Exception as fe:
                                    await ws.send(json.dumps({
                                        "type": "file_upload_res",
                                        "reqId": req_id,
                                        "ok": False,
                                        "error": str(fe)
                                    }))

                            elif msg_type == "file_download":
                                req_id = data.get("reqId", "")
                                fpath = str(data.get("path") or "").strip()
                                try:
                                    abs_p = os.path.abspath(fpath)
                                    fsize = os.path.getsize(abs_p)
                                    if fsize > 8 * 1024 * 1024:
                                        raise ValueError("File exceeds 8 MB WebSocket transfer limit")
                                    with open(abs_p, "rb") as f:
                                        b64_data = base64.b64encode(f.read()).decode("ascii")
                                    await ws.send(json.dumps({
                                        "type": "file_download_res",
                                        "reqId": req_id,
                                        "ok": True,
                                        "name": os.path.basename(abs_p),
                                        "dataB64": b64_data
                                    }))
                                except Exception as fe:
                                    await ws.send(json.dumps({
                                        "type": "file_download_res",
                                        "reqId": req_id,
                                        "ok": False,
                                        "error": str(fe)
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
                                try:
                                    from aiortc import RTCRtpSender
                                    caps = RTCRtpSender.getCapabilities("video")
                                    if caps and caps.codecs:
                                        h264 = [c for c in caps.codecs if "H264" in c.mimeType.upper()]
                                        vp8 = [c for c in caps.codecs if "VP8" in c.mimeType.upper()]
                                        rest = [c for c in caps.codecs if c not in h264 and c not in vp8]
                                        pref = h264 + vp8 + rest
                                        for t in pc.getTransceivers():
                                            if t.kind == "video" and pref:
                                                t.setCodecPreferences(pref)
                                except Exception:
                                    pass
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

                            elif msg_type == "script_run":
                                job_id = str(data.get("jobId") or "")
                                cmd_text = str(data.get("command") or "")
                                timeout_sec = int(data.get("timeoutSec", 30) or 30)

                                async def run_and_reply(j_id: str, cmd_body: str, t_sec: int):
                                    res = await asyncio.to_thread(execute_script_job, cmd_body, t_sec)
                                    try:
                                        await ws.send(json.dumps({
                                            "type": "script_result",
                                            "jobId": j_id,
                                            "ok": bool(res.get("ok")),
                                            "exitCode": int(res.get("exitCode", 0)),
                                            "output": str(res.get("output", "")),
                                            "durationMs": int(res.get("durationMs", 0))
                                        }))
                                    except Exception:
                                        pass

                                if job_id and cmd_text.strip():
                                    asyncio.create_task(run_and_reply(job_id, cmd_text, timeout_sec))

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
            enqueue_input("reset", None)
            print(f"[FleetDeck Agent] Connection state ({e}). Reconnecting in 3s...")
            await asyncio.sleep(3)

# ----------------------------------------------------
# LocalSystem SCM Service Orchestrator (Session-Aware Worker Spawner)
# ----------------------------------------------------
SERVICE_NAME = "FleetDeckElevation"

def _spawn_elevated_worker_in_session(session_id: int):
    """Duplicates the LocalSystem primary token for session_id and launches interactive agent worker."""
    if not advapi32 or not kernel32:
        return None
    TOKEN_ALL_ACCESS = 0xF01FF
    SecurityImpersonation = 2
    TokenPrimary = 1
    TokenSessionId = 12
    CREATE_NO_WINDOW = 0x08000000
    CREATE_UNICODE_ENVIRONMENT = 0x0400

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

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
        ]

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.DuplicateTokenEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    advapi32.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPWSTR,
        ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION)
    ]

    h_token = wintypes.HANDLE()
    h_dup = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_ALL_ACCESS, ctypes.byref(h_token)):
        return None
    try:
        if not advapi32.DuplicateTokenEx(h_token, TOKEN_ALL_ACCESS, None, SecurityImpersonation, TokenPrimary, ctypes.byref(h_dup)):
            return None
        sid = wintypes.DWORD(session_id)
        if not advapi32.SetTokenInformation(h_dup, TokenSessionId, ctypes.byref(sid), ctypes.sizeof(sid)):
            kernel32.CloseHandle(h_dup)
            return None

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.lpDesktop = "winsta0\\default"
        si.dwFlags = 0x00000001
        si.wShowWindow = 0
        pi = PROCESS_INFORMATION()

        script_path = os.path.abspath(__file__)
        cmd = f'"{sys.executable}" "{script_path}" --elevated --hub "{HUB_URL}" --token "{AGENT_TOKEN}"'
        cmd_buf = ctypes.create_unicode_buffer(cmd)
        flags = CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
        ok = advapi32.CreateProcessAsUserW(
            h_dup, None, cmd_buf, None, None, False, flags, None, os.path.dirname(script_path),
            ctypes.byref(si), ctypes.byref(pi)
        )
        kernel32.CloseHandle(h_dup)
        if not ok:
            return None
        kernel32.CloseHandle(pi.hThread)
        return pi.hProcess
    finally:
        kernel32.CloseHandle(h_token)

def _service_worker_loop(stop_event: threading.Event):
    """Keeps one elevated interactive agent alive inside the active console session."""
    if not kernel32:
        return
    kernel32.WTSGetActiveConsoleSessionId.argtypes = []
    kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    # Enable SoftwareSASGeneration policy so SendSAS(False) is permitted for Ctrl+Alt+Del
    try:
        subprocess.run(
            ["reg", "add", r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System",
             "/v", "SoftwareSASGeneration", "/t", "REG_DWORD", "/d", "3", "/f"],
            capture_output=True, timeout=5
        )
    except Exception:
        pass

    child_proc = None
    active_sid = None

    while not stop_event.is_set():
        sid = kernel32.WTSGetActiveConsoleSessionId()
        child_alive = False
        if child_proc:
            if kernel32.WaitForSingleObject(child_proc, 0) == 0x00000102:  # WAIT_TIMEOUT
                child_alive = True
            else:
                kernel32.CloseHandle(child_proc)
                child_proc = None

        if sid != 0xFFFFFFFF:
            if child_proc and sid != active_sid:
                try: kernel32.TerminateProcess(child_proc, 0)
                except Exception: pass
                kernel32.CloseHandle(child_proc)
                child_proc = None
                child_alive = False

            if not child_alive:
                child_proc = _spawn_elevated_worker_in_session(sid)
                active_sid = sid

        stop_event.wait(1.5)

    if child_proc:
        try: kernel32.TerminateProcess(child_proc, 0)
        except Exception: pass
        kernel32.CloseHandle(child_proc)

def run_windows_service():
    """Registers and drives the native Windows SCM control dispatcher as LocalSystem."""
    if platform.system() != "Windows" or not advapi32:
        print("[FleetDeck Service] Only supported on Windows; starting agent directly.")
        asyncio.run(agent_main())
        return

    SERVICE_WIN32_OWN_PROCESS = 0x10
    SERVICE_START_PENDING = 0x02
    SERVICE_RUNNING = 0x04
    SERVICE_STOP_PENDING = 0x03
    SERVICE_STOPPED = 0x01
    SERVICE_ACCEPT_STOP = 0x01
    SERVICE_ACCEPT_SHUTDOWN = 0x04
    SERVICE_CONTROL_STOP = 0x01
    SERVICE_CONTROL_SHUTDOWN = 0x05
    NO_ERROR = 0

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", wintypes.DWORD), ("dwCurrentState", wintypes.DWORD),
            ("dwControlsAccepted", wintypes.DWORD), ("dwWin32ExitCode", wintypes.DWORD),
            ("dwServiceSpecificExitCode", wintypes.DWORD), ("dwCheckPoint", wintypes.DWORD),
            ("dwWaitHint", wintypes.DWORD),
        ]

    class SERVICE_TABLE_ENTRYW(ctypes.Structure):
        _fields_ = [("lpServiceName", wintypes.LPWSTR), ("lpServiceProc", ctypes.c_void_p)]

    SERVICE_MAIN_FN = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))
    HANDLER_EX_FN = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p)

    advapi32.RegisterServiceCtrlHandlerExW.argtypes = [wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p]
    advapi32.RegisterServiceCtrlHandlerExW.restype = wintypes.HANDLE
    advapi32.SetServiceStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(SERVICE_STATUS)]
    advapi32.SetServiceStatus.restype = wintypes.BOOL
    advapi32.StartServiceCtrlDispatcherW.argtypes = [ctypes.POINTER(SERVICE_TABLE_ENTRYW)]
    advapi32.StartServiceCtrlDispatcherW.restype = wintypes.BOOL

    stop_event = threading.Event()
    status = SERVICE_STATUS(SERVICE_WIN32_OWN_PROCESS, SERVICE_START_PENDING, 0, 0, 0, 0, 3000)
    h_status_ref = [None]

    def set_state(state, accepted=0, wait_hint=0):
        status.dwCurrentState = state
        status.dwControlsAccepted = accepted
        status.dwWaitHint = wait_hint
        if h_status_ref[0]:
            advapi32.SetServiceStatus(h_status_ref[0], ctypes.byref(status))

    @HANDLER_EX_FN
    def ctrl_handler(control, event_type, event_data, context):
        if control in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
            set_state(SERVICE_STOP_PENDING, 0, 3000)
            stop_event.set()
            return NO_ERROR
        return NO_ERROR

    @SERVICE_MAIN_FN
    def service_main(argc, argv):
        h_status_ref[0] = advapi32.RegisterServiceCtrlHandlerExW(SERVICE_NAME, ctypes.cast(ctrl_handler, ctypes.c_void_p), None)
        if not h_status_ref[0]:
            return
        set_state(SERVICE_RUNNING, SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN)
        _service_worker_loop(stop_event)
        set_state(SERVICE_STOPPED)

    table = (SERVICE_TABLE_ENTRYW * 2)(
        SERVICE_TABLE_ENTRYW(SERVICE_NAME, ctypes.cast(service_main, ctypes.c_void_p)),
        SERVICE_TABLE_ENTRYW(None, None),
    )
    if not advapi32.StartServiceCtrlDispatcherW(table):
        print("[FleetDeck Service] Not invoked by SCM; falling back to agent_main.")
        asyncio.run(agent_main())

if __name__ == "__main__":
    try:
        if args.service:
            run_windows_service()
        else:
            asyncio.run(agent_main())
    except KeyboardInterrupt:
        print("\n[FleetDeck Agent] Stopped by user.")
