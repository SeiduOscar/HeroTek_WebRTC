"""
Multi-viewer screen casting server with a browser-based control panel
------------------------------------------------------------------------
Instead of a desktop GUI, this uses a small web control panel (for you,
the host) to pick "entire screen" or a specific open window. Viewers on
any device just open the viewer URL and watch -- no install needed on
their end, and no dependency on tkinter/Tcl being set up correctly on
your machine.

Install dependencies:
    pip install flask mss opencv-python numpy soundcard

Run:
    python screen_cast_web_gui.py

Then, on THIS machine, open the control panel to choose a source:
    http://127.0.0.1:5000/

The FIRST person to open that link sets the control password on the
spot -- after that, anyone else needs it to get into the control panel
(viewers are unaffected; /view never requires a password). The password
only lives in memory, so restarting the program clears it.

Viewers on other devices open (also printed in the console at startup):
    http://<this machine's IP>:5000/view
"""

import ctypes
from ctypes import wintypes
import atexit
from functools import wraps
import os
import queue
import socket
import struct
import threading
import time
import webbrowser

import cv2
import mss
import numpy as np
import soundcard as sc
from flask import Flask, Response, jsonify, request, session, redirect, url_for
from werkzeug.security import generate_password_hash, check_password_hash

# ---- Tune these for your bandwidth / quality needs --------------------
JPEG_QUALITY = 70      # 0-100, lower = smaller/faster
TARGET_FPS = 15
PORT = 5000
# ------------------------------------------------------------------

# ---- Minimal ctypes bindings for the Win32 window APIs we need -------
user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

CURSOR_SHOWING = 0x00000001
DIB_RGB_COLORS = 0

# Flags for SetThreadExecutionState -- used to keep the display and
# system awake for as long as this program is running.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

kernel32.SetThreadExecutionState.restype = ctypes.c_uint
kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint]


def prevent_sleep():
    """Tells Windows to keep the display and system awake while this
    process is running (like presentation mode). Stays in effect until
    allow_sleep() is called or the process exits."""
    kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)


def allow_sleep():
    """Restores normal sleep/display-timeout behavior."""
    kernel32.SetThreadExecutionState(ES_CONTINUOUS)


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenPos", POINT),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", ctypes.c_int),
        ("xHotspot", ctypes.c_uint32),
        ("yHotspot", ctypes.c_uint32),
        ("hbmMask", ctypes.c_void_p),
        ("hbmColor", ctypes.c_void_p),
    ]


class BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", ctypes.c_long),
        ("bmWidth", ctypes.c_long),
        ("bmHeight", ctypes.c_long),
        ("bmWidthBytes", ctypes.c_long),
        ("bmPlanes", ctypes.c_ushort),
        ("bmBitsPixel", ctypes.c_ushort),
        ("bmBits", ctypes.c_void_p),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_ushort),
        ("biBitCount", ctypes.c_ushort),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]


# Explicit signatures for every Win32 call we use. This matters a lot on
# 64-bit Windows: handles/pointers (HWND, HDC, HBITMAP, HCURSOR, ...) are
# 64-bit values, but without an explicit argtypes/restype, ctypes falls
# back to guessing based on the Python int's size -- which can silently
# misinterpret a large handle and crash deep inside the DLL call. This
# was the cause of the /stream 500 error once cursor capture was added.
user32.GetCursorInfo.restype = ctypes.c_int
user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]

user32.GetIconInfo.restype = ctypes.c_int
user32.GetIconInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(ICONINFO)]

user32.GetDC.restype = ctypes.c_void_p
user32.GetDC.argtypes = [ctypes.c_void_p]

user32.ReleaseDC.restype = ctypes.c_int
user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]

gdi32.GetObjectW.restype = ctypes.c_int
gdi32.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

gdi32.GetDIBits.restype = ctypes.c_int
gdi32.GetDIBits.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
    ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), ctypes.c_uint32,
]

gdi32.DeleteDC.restype = ctypes.c_int
gdi32.DeleteDC.argtypes = [ctypes.c_void_p]

gdi32.DeleteObject.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [ctypes.c_void_p]

user32.GetWindowRect.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]

user32.IsWindow.restype = ctypes.c_int
user32.IsWindow.argtypes = [ctypes.c_void_p]

user32.IsWindowVisible.restype = ctypes.c_int
user32.IsWindowVisible.argtypes = [ctypes.c_void_p]

user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]

user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]

user32.EnumWindows.restype = ctypes.c_int
user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]


def win32_is_window(hwnd):
    return bool(user32.IsWindow(hwnd))


def win32_get_window_rect(hwnd):
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise OSError("GetWindowRect failed")
    return rect.left, rect.top, rect.right, rect.bottom


def win32_list_visible_titled_windows():
    """Returns [(hwnd, title), ...] for visible, titled top-level windows."""
    windows = []

    def enum_handler(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if title:
                    windows.append((hwnd, title))
        return True  # continue enumeration

    user32.EnumWindows(EnumWindowsProc(enum_handler), 0)
    return windows


def get_cursor_overlay():
    """
    Grabs the current mouse cursor as a BGRA image, plus its hotspot and
    screen position. mss's screen capture doesn't include the cursor at
    all (it reads the raw framebuffer), so this is a separate step.

    Returns (bgra_array, hotspot_x, hotspot_y, screen_x, screen_y) or None
    if the cursor is hidden or unavailable. Only handles modern 32-bit
    color cursors (the vast majority on current Windows); legacy
    monochrome cursors are skipped rather than reconstructed from their
    AND/XOR masks, which is out of scope here.
    """
    cursor_info = CURSORINFO()
    cursor_info.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(cursor_info)):
        return None
    if not (cursor_info.flags & CURSOR_SHOWING):
        return None

    hcursor = cursor_info.hCursor
    if not hcursor:
        return None

    icon_info = ICONINFO()
    if not user32.GetIconInfo(hcursor, ctypes.byref(icon_info)):
        return None

    hbm_color = icon_info.hbmColor
    hbm_mask = icon_info.hbmMask

    try:
        if not hbm_color:
            return None  # monochrome cursor -- skip

        bmp = BITMAP()
        gdi32.GetObjectW(hbm_color, ctypes.sizeof(BITMAP), ctypes.byref(bmp))
        width, height = bmp.bmWidth, bmp.bmHeight
        if width <= 0 or height <= 0:
            return None

        hdc = user32.GetDC(None)
        mem_dc = gdi32.CreateCompatibleDC(hdc)

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # negative = top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = (ctypes.c_uint8 * (width * height * 4))()
        gdi32.GetDIBits(mem_dc, hbm_color, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)

        arr = np.frombuffer(buf, dtype=np.uint8).reshape(height, width, 4).copy()  # BGRA

        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, hdc)

        return (
            arr,
            icon_info.xHotspot,
            icon_info.yHotspot,
            cursor_info.ptScreenPos.x,
            cursor_info.ptScreenPos.y,
        )
    finally:
        gdi32.DeleteObject(hbm_color)
        gdi32.DeleteObject(hbm_mask)


def overlay_cursor(frame_bgr, region):
    """Alpha-blends the current mouse cursor onto frame_bgr (a BGR numpy
    array for the captured region), if the cursor is currently positioned
    within that region. Never lets a cursor-capture problem break the
    video stream itself -- worst case, that frame just has no cursor."""
    try:
        result = get_cursor_overlay()
    except Exception:
        return frame_bgr

    if result is None:
        return frame_bgr

    cursor_bgra, hot_x, hot_y, screen_x, screen_y = result

    # Convert absolute screen coordinates to coordinates within our
    # captured region (region["left"]/["top"] are in the same screen
    # coordinate space that GetCursorPos/GetCursorInfo use).
    x = screen_x - region["left"] - hot_x
    y = screen_y - region["top"] - hot_y

    ch, cw = cursor_bgra.shape[:2]
    fh, fw = frame_bgr.shape[:2]

    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + cw, fw), min(y + ch, fh)
    if x0 >= x1 or y0 >= y1:
        return frame_bgr  # cursor is fully outside the captured area

    src_x0, src_y0 = x0 - x, y0 - y
    src_x1, src_y1 = src_x0 + (x1 - x0), src_y0 + (y1 - y0)

    cursor_slice = cursor_bgra[src_y0:src_y1, src_x0:src_x1]
    alpha = cursor_slice[:, :, 3:4].astype(np.float32) / 255.0
    cursor_rgb = cursor_slice[:, :, :3].astype(np.float32)

    frame_region = frame_bgr[y0:y1, x0:x1].astype(np.float32)
    blended = cursor_rgb * alpha + frame_region * (1 - alpha)
    frame_bgr[y0:y1, x0:x1] = blended.astype(np.uint8)

    return frame_bgr


def get_local_ip():
    """Detects this machine's LAN IP without sending any real traffic."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ------------------------------------------------------------------
# Shared capture state -- written by the control panel (via /api/select),
# read by the streaming generator on every frame.
# ------------------------------------------------------------------
capture_lock = threading.Lock()
capture_target = {"type": None}
sharing_active = False


def set_capture_monitor(region, label):
    global sharing_active
    with capture_lock:
        capture_target.clear()
        capture_target["type"] = "monitor"
        capture_target["region"] = region
        capture_target["label"] = label
        sharing_active = True


def set_capture_window(hwnd, title):
    global sharing_active
    with capture_lock:
        capture_target.clear()
        capture_target["type"] = "window"
        capture_target["hwnd"] = hwnd
        capture_target["label"] = title
        sharing_active = True


def stop_sharing():
    global sharing_active
    with capture_lock:
        sharing_active = False


def is_sharing_active():
    with capture_lock:
        return sharing_active


def get_current_label():
    with capture_lock:
        label = capture_target.get("label")
        if not label:
            return "Nothing selected yet"
        return label if sharing_active else f"{label}  (paused)"


def get_current_region(last_good_region):
    """Resolves the active target to an mss-style {left,top,width,height} box.
    For window mode this is re-read every call so the capture follows the
    window if it's moved or resized."""
    with capture_lock:
        target = dict(capture_target)

    if target.get("type") == "monitor":
        return target["region"]

    if target.get("type") == "window":
        hwnd = target.get("hwnd")
        if hwnd is None or not win32_is_window(hwnd):
            return last_good_region  # window closed -- hold last known area
        try:
            left, top, right, bottom = win32_get_window_rect(hwnd)
            return {
                "left": left,
                "top": top,
                "width": max(right - left, 1),
                "height": max(bottom - top, 1),
            }
        except Exception:
            return last_good_region

    return last_good_region  # nothing selected yet


# ------------------------------------------------------------------
# Flask app
# ------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = os.urandom(24)  # new random key each run -- fine for a single local session

# The control password isn't set at startup. The first person to open the
# control panel is prompted to CREATE it -- from that point on, everyone
# else (including that same browser, after logging out) needs it to get
# in. It lives only in memory, so restarting the program clears it and
# the next person to visit becomes the one who sets it again.
password_lock = threading.Lock()
control_password_hash = None


def login_required(view_func):
    """Protects a route so it needs a valid control-panel session first.
    Redirects HTML page requests to /login; returns 401 JSON for API calls."""
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "not authenticated"}), 401
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)
    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    global control_password_hash
    error = None

    with password_lock:
        password_already_set = control_password_hash is not None

    if request.method == "POST":
        if not password_already_set:
            # First visitor: they create the password right now.
            new_password = request.form.get("password", "")
            confirm = request.form.get("confirm", "")

            if len(new_password) < 4:
                error = "Password must be at least 4 characters."
            elif new_password != confirm:
                error = "Passwords didn't match."
            else:
                with password_lock:
                    if control_password_hash is None:
                        # Re-checked inside the lock in case two people
                        # hit submit at nearly the same instant.
                        control_password_hash = generate_password_hash(new_password)
                        session["authenticated"] = True
                        return redirect(url_for("control_panel"))
                    else:
                        error = "Someone else just set the password a moment ago -- please log in instead."
                        password_already_set = True
        else:
            submitted = request.form.get("password", "")
            with password_lock:
                valid_hash = control_password_hash
            if valid_hash and check_password_hash(valid_hash, submitted):
                session["authenticated"] = True
                return redirect(url_for("control_panel"))
            error = "Incorrect password."

    if not password_already_set:
        heading = "Set the control panel password"
        intro = "<p>You're the first to open this -- choose a password now to lock control access for everyone else.</p>"
        fields = """
          <label>New password<input type="password" name="password" autofocus></label>
          <label>Confirm password<input type="password" name="confirm"></label>
        """
        submit_label = "Set password &amp; continue"
    else:
        heading = "Control Panel Login"
        intro = ""
        fields = '<label>Password<input type="password" name="password" autofocus></label>'
        submit_label = "Log in"

    error_html = f'<p style="color:#c62828;">{error}</p>' if error else ""

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
      <title>Screen Cast - Login</title>
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <style>
        body {{ font-family: Segoe UI, Arial, sans-serif; max-width: 360px; margin: 80px auto; padding: 0 16px; }}
        input {{ width: 100%; padding: 8px; margin-top: 6px; box-sizing: border-box; }}
        label {{ display: block; margin-top: 12px; }}
        button {{ margin-top: 18px; padding: 10px 18px; background: #2e7d32; color: white; border: none; border-radius: 4px; cursor: pointer; }}
      </style>
    </head>
    <body>
      <h2>{heading}</h2>
      {intro}
      {error_html}
      <form method="POST">
        {fields}
        <button type="submit">{submit_label}</button>
      </form>
    </body>
    </html>
    """


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


AUDIO_SAMPLE_RATE = 44100
AUDIO_CHANNELS = 2
AUDIO_BLOCKSIZE = 1024


class AudioBroadcaster:
    """
    Captures system audio (WASAPI loopback) ONCE in a dedicated background
    thread and fans it out to any number of listeners -- same pattern as
    the screen capture, so multiple viewers don't each try to open their
    own loopback recorder (which loopback devices generally don't like).

    Audio is only forwarded to listeners while sharing is active (Stop
    Sharing pauses audio too), but the mic itself is drained continuously
    regardless, since pausing the *read* calls to a loopback device is
    what causes "data discontinuity" glitches when it resumes.
    """

    def __init__(self, samplerate=AUDIO_SAMPLE_RATE, channels=AUDIO_CHANNELS, blocksize=AUDIO_BLOCKSIZE):
        self.samplerate = samplerate
        self.channels = channels
        self.blocksize = blocksize
        self._subscribers = []
        self._sub_lock = threading.Lock()
        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()

    def _capture_loop(self):
        speaker = sc.default_speaker()
        mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
        with mic.recorder(samplerate=self.samplerate, channels=self.channels, blocksize=self.blocksize) as recorder:
            while True:
                data = recorder.record(self.blocksize)

                if not is_sharing_active():
                    continue  # drain the mic, but don't send silence-free audio to viewers while paused

                pcm16 = (data * 32767).astype(np.int16).tobytes()
                with self._sub_lock:
                    subs = list(self._subscribers)
                for q in subs:
                    try:
                        q.put_nowait(pcm16)
                    except queue.Full:
                        # Listener is falling behind -- drop the oldest
                        # chunk to stay close to real-time.
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            q.put_nowait(pcm16)
                        except queue.Full:
                            pass

    def subscribe(self):
        q = queue.Queue(maxsize=50)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


try:
    audio_broadcaster = AudioBroadcaster()
    AUDIO_AVAILABLE = True
except Exception as e:
    print(f"Audio capture unavailable ({e}) -- continuing with video-only casting.")
    audio_broadcaster = None
    AUDIO_AVAILABLE = False


def make_wav_header(sample_rate, channels, bits_per_sample=16):
    """
    A WAV header with the RIFF/data chunk sizes set to the maximum value
    instead of a real length -- the standard trick for streaming
    indefinite-length PCM audio as a WAV, since we don't know the total
    size in advance (the stream never ends). Most browsers treat this as
    "play until the connection closes" rather than erroring out.
    """
    byte_rate = sample_rate * channels * bits_per_sample // 8
    block_align = channels * bits_per_sample // 8
    header = b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, channels, sample_rate, byte_rate, block_align, bits_per_sample)
    header += b"data" + struct.pack("<I", 0xFFFFFFFF)
    return header


@app.route("/audio")
def audio_stream():
    if not AUDIO_AVAILABLE:
        return "Audio capture is not available on this machine.", 503

    def generate():
        q = audio_broadcaster.subscribe()
        try:
            yield make_wav_header(audio_broadcaster.samplerate, audio_broadcaster.channels)
            while True:
                yield q.get()
        finally:
            audio_broadcaster.unsubscribe(q)

    return Response(generate(), mimetype="audio/wav")


def make_paused_frame(width=1280, height=720):
    """A simple placeholder frame shown to viewers while sharing is stopped."""
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    text = "Sharing paused"
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = 1.6
    thickness = 3
    (tw, th), _ = cv2.getTextSize(text, font, scale, thickness)
    x = (width - tw) // 2
    y = (height + th) // 2
    cv2.putText(frame, text, (x, y), font, scale, (180, 180, 180), thickness, cv2.LINE_AA)
    return frame


def generate_frames():
    with mss.MSS() as sct:
        frame_interval = 1.0 / TARGET_FPS
        last_good_region = sct.monitors[1]

        while True:
            start = time.time()

            if not is_sharing_active():
                frame = make_paused_frame()
                ok, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
                if ok:
                    jpg_bytes = buffer.tobytes()
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n\r\n" + jpg_bytes + b"\r\n"
                    )
                time.sleep(0.5)  # lighter refresh rate while paused -- no need for full FPS
                continue

            region = get_current_region(last_good_region)
            last_good_region = region

            frame = np.array(sct.grab(region))  # BGRA
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
            frame = overlay_cursor(frame, region)

            ok, buffer = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]
            )
            if not ok:
                continue

            jpg_bytes = buffer.tobytes()
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + jpg_bytes + b"\r\n"
            )

            elapsed = time.time() - start
            sleep_time = frame_interval - elapsed
            if sleep_time > 0:
                time.sleep(sleep_time)


@app.route("/stream")
def stream():
    return Response(
        generate_frames(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


@app.route("/view")
def view():
    return """
    <!DOCTYPE html>
    <html>
      <head>
        <title>Live Screen Cast</title>
        <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
        <style>
          html, body { margin: 0; padding: 0; height: 100%; background: #000; overflow: hidden; }
          img {
            display: block;
            width: 100vw;
            height: 100vh;
            object-fit: contain;   /* fills the screen without distorting aspect ratio */
            background: #000;
          }
          #soundBtn {
            position: fixed;
            bottom: 24px;
            right: 24px;
            padding: 12px 20px;
            font-size: 15px;
            font-family: Segoe UI, Arial, sans-serif;
            border: none;
            border-radius: 6px;
            background: #2e7d32;
            color: white;
            cursor: pointer;
            z-index: 10;
          }
        </style>
      </head>
      <body>
        <img src="/stream" alt="Live screen cast">
        <button id="soundBtn">&#128266; Enable Sound</button>

        <script>
          // Low-latency audio playback using the Web Audio API instead of
          // a plain <audio> tag. A standard <audio> element buffers
          // several hundred ms to a few seconds ahead to avoid stutter,
          // which is where most of the audio/video drift was coming
          // from. Here we decode and schedule raw PCM samples ourselves,
          // snapping forward instead of queuing up delay if a chunk
          // arrives late, which keeps added latency bounded.

          const AUDIO_SAMPLE_RATE = 44100;
          const AUDIO_CHANNELS = 2;
          const BYTES_PER_FRAME = AUDIO_CHANNELS * 2; // 16-bit samples

          const soundBtn = document.getElementById('soundBtn');
          let audioCtx = null;
          let nextStartTime = 0;
          let headerSkipped = false;
          let leftover = new Uint8Array(0);
          let started = false;

          function scheduleChunk(uint8Chunk) {
            let combined = new Uint8Array(leftover.length + uint8Chunk.length);
            combined.set(leftover, 0);
            combined.set(uint8Chunk, leftover.length);

            if (!headerSkipped) {
              if (combined.length < 44) { leftover = combined; return; }
              combined = combined.slice(44); // skip the streaming WAV header once
              headerSkipped = true;
            }

            const usableLength = combined.length - (combined.length % BYTES_PER_FRAME);
            leftover = combined.slice(usableLength);
            const usable = combined.slice(0, usableLength);
            if (usable.length === 0) return;

            const int16 = new Int16Array(usable.buffer, usable.byteOffset, usable.length / 2);
            const numFrames = int16.length / AUDIO_CHANNELS;

            const audioBuffer = audioCtx.createBuffer(AUDIO_CHANNELS, numFrames, AUDIO_SAMPLE_RATE);
            for (let ch = 0; ch < AUDIO_CHANNELS; ch++) {
              const channelData = audioBuffer.getChannelData(ch);
              for (let i = 0; i < numFrames; i++) {
                channelData[i] = int16[i * AUDIO_CHANNELS + ch] / 32768;
              }
            }

            const source = audioCtx.createBufferSource();
            source.buffer = audioBuffer;
            source.connect(audioCtx.destination);

            const now = audioCtx.currentTime;
            if (nextStartTime < now) {
              nextStartTime = now; // fell behind -- snap to now rather than building up delay
            }
            source.start(nextStartTime);
            nextStartTime += audioBuffer.duration;
          }

          async function startAudio() {
            audioCtx = new (window.AudioContext || window.webkitAudioContext)();
            await audioCtx.resume(); // requires the user gesture we're already inside of
            nextStartTime = audioCtx.currentTime;

            const response = await fetch('/audio');
            const reader = response.body.getReader();

            function pump() {
              reader.read().then(({done, value}) => {
                if (done) return;
                scheduleChunk(value);
                pump();
              }).catch(() => {});
            }
            pump();
          }

          soundBtn.addEventListener('click', () => {
            if (started) return;
            started = true;
            startAudio()
              .then(() => { soundBtn.style.display = 'none'; })
              .catch(err => { alert('Could not start audio: ' + err); started = false; });
          });
        </script>
      </body>
    </html>
    """


@app.route("/api/sources")
@login_required
def api_sources():
    with mss.MSS() as sct:
        monitors = sct.monitors[1:]  # skip index 0, "all monitors combined"
    monitor_list = [
        {"index": i, "label": f"Monitor {i + 1} ({m['width']}x{m['height']})"}
        for i, m in enumerate(monitors)
    ]

    windows = win32_list_visible_titled_windows()
    window_list = [{"index": i, "title": title} for i, (_, title) in enumerate(windows)]

    return jsonify({
        "monitors": monitor_list,
        "windows": window_list,
        "current": get_current_label(),
    })


@app.route("/api/select", methods=["POST"])
@login_required
def api_select():
    data = request.get_json(force=True)
    kind = data.get("type")
    index = data.get("index")

    if kind == "monitor":
        with mss.MSS() as sct:
            monitors = sct.monitors[1:]
        if index is None or not (0 <= index < len(monitors)):
            return jsonify({"error": "invalid monitor index"}), 400
        region = monitors[index]
        set_capture_monitor(region, f"Monitor {index + 1} ({region['width']}x{region['height']})")

    elif kind == "window":
        windows = win32_list_visible_titled_windows()
        if index is None or not (0 <= index < len(windows)):
            return jsonify({"error": "invalid window index"}), 400
        hwnd, title = windows[index]
        set_capture_window(hwnd, title)

    else:
        return jsonify({"error": "type must be 'monitor' or 'window'"}), 400

    return jsonify({"status": "ok", "current": get_current_label()})


@app.route("/api/stop", methods=["POST"])
@login_required
def api_stop():
    stop_sharing()
    return jsonify({"status": "ok", "current": get_current_label()})


@app.route("/")
@login_required
def control_panel():
    return """
<!DOCTYPE html>
<html>
<head>
<title>Screen Cast - Control Panel</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body { font-family: Segoe UI, Arial, sans-serif; max-width: 480px; margin: 40px auto; padding: 0 16px; }
  h1 { font-size: 20px; }
  fieldset { margin-bottom: 16px; padding: 12px; }
  select { width: 100%; padding: 6px; margin-top: 6px; }
  button { padding: 10px 18px; font-size: 14px; cursor: pointer; }
  #startBtn { background: #2e7d32; color: white; border: none; border-radius: 4px; }
  #stopBtn { background: #c62828; color: white; border: none; border-radius: 4px; }
  #status { margin-top: 20px; padding: 12px; border-radius: 4px; background: #f0f0f0; }
  #viewerUrl { font-weight: bold; word-break: break-all; }
  label { display: block; margin-bottom: 6px; }
  #preview {
    width: 100%;
    aspect-ratio: 16 / 9;
    object-fit: contain;
    background: #000;
    border-radius: 4px;
    margin-top: 20px;
    display: block;
  }
  #previewLabel { font-size: 13px; color: #666; margin-top: 6px; }
</style>
</head>
<body>
  <h1>Screen Cast Control Panel
    <a href="/logout" style="font-size:13px; font-weight:normal; float:right;">Log out</a>
  </h1>

  <fieldset>
    <label><input type="radio" name="mode" value="monitor" checked> Entire screen</label>
    <label><input type="radio" name="mode" value="window"> Specific window</label>

    <select id="monitorSelect"></select>
    <select id="windowSelect" style="display:none;"></select>
  </fieldset>

  <button id="startBtn">Start Sharing This</button>
  <button id="stopBtn">Stop Sharing</button>
  <button id="refreshBtn">Refresh list</button>

  <div id="status">Currently sharing: <span id="currentLabel">loading...</span></div>

  <img id="preview" src="/stream" alt="Live preview">
  <div id="previewLabel">Live preview -- this is exactly what viewers see.</div>

  <div id="viewerBox" style="margin-top:16px; padding:12px; border-radius:4px; background:#f0f0f0;">
    Viewer link for TVs / other devices:<br>
    <span id="viewerUrl"></span>
  </div>

  <script>
    const monitorSelect = document.getElementById('monitorSelect');
    const windowSelect = document.getElementById('windowSelect');
    const currentLabel = document.getElementById('currentLabel');

    document.getElementById('viewerUrl').textContent =
      window.location.protocol + '//' + window.location.hostname + ':' + window.location.port + '/view';

    function onModeChange() {
      const mode = document.querySelector('input[name=mode]:checked').value;
      monitorSelect.style.display = mode === 'monitor' ? 'block' : 'none';
      windowSelect.style.display = mode === 'window' ? 'block' : 'none';
    }
    document.querySelectorAll('input[name=mode]').forEach(r => r.addEventListener('change', onModeChange));

    async function loadSources() {
      const res = await fetch('/api/sources');
      const data = await res.json();

      monitorSelect.innerHTML = '';
      data.monitors.forEach(m => {
        const opt = document.createElement('option');
        opt.value = m.index;
        opt.textContent = m.label;
        monitorSelect.appendChild(opt);
      });

      windowSelect.innerHTML = '';
      data.windows.forEach(w => {
        const opt = document.createElement('option');
        opt.value = w.index;
        opt.textContent = w.title;
        windowSelect.appendChild(opt);
      });

      currentLabel.textContent = data.current;
    }

    document.getElementById('refreshBtn').addEventListener('click', loadSources);

    document.getElementById('startBtn').addEventListener('click', async () => {
      const mode = document.querySelector('input[name=mode]:checked').value;
      const index = mode === 'monitor' ? parseInt(monitorSelect.value) : parseInt(windowSelect.value);

      const res = await fetch('/api/select', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({type: mode, index: index})
      });
      const data = await res.json();
      if (data.error) {
        alert(data.error);
        return;
      }
      currentLabel.textContent = data.current;
    });

    document.getElementById('stopBtn').addEventListener('click', async () => {
      const res = await fetch('/api/stop', { method: 'POST' });
      const data = await res.json();
      currentLabel.textContent = data.current;
    });

    onModeChange();
    loadSources();
  </script>
</body>
</html>
    """


if __name__ == "__main__":
    prevent_sleep()
    atexit.register(allow_sleep)
    print("Display/system sleep is disabled while this is running.")

    ip = get_local_ip()
    control_url = f"http://{ip}:{PORT}/"

    print("\nControl panel (open this on THIS machine to choose a source):")
    print(f"  {control_url}")
    print("  -> the first person to open this sets the control password.\n")
    print("Viewer link (open this on TVs / other devices, no password needed):")
    print(f"  http://{ip}:{PORT}/view\n")

    # Open the control panel automatically, shortly after the server
    # starts listening (a short delay so the browser isn't trying to
    # connect before Flask is actually up).
    threading.Timer(1.0, lambda: webbrowser.open(control_url)).start()

    app.run(host="0.0.0.0", port=PORT, threaded=True)