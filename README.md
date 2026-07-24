# HeroTek_WebRTC
Cast your Windows desktop (or just a specific window) to multiple browsers on the same network at once — TVs, laptops, phones, whatever's on the LAN — complete with live audio, cursor visibility, and a simple password-protected control panel to manage it all. No client software needed on the viewing end; just a browser.

Built to work around Windows' native wireless display feature only supporting a single connected screen at a time.

## Features

- **Multi-viewer casting** — any number of devices can watch the same stream concurrently, just by opening a URL.
- **Share the whole screen or one specific window** — picks up and follows a window live if it's moved or resized.
- **Live cursor overlay** — the actual mouse pointer is captured and drawn onto the stream (screen-capture libraries normally omit it).
- **System audio streaming** — captures and streams your desktop's audio alongside the video, with low-latency playback via the Web Audio API.
- **Browser-based control panel** — pick a source, start/stop sharing, and see a live preview, all from a page on your own machine. No desktop GUI framework or extra install required.
- **First-visitor password claim** — the first person to open the control panel sets a password on the spot, locking control access for everyone else on the network for that session. Viewers never need a password.
- **Keeps the display awake** — the screen won't sleep or dim while the program is running.
- **Zero extra Windows dependencies** — all Windows API interaction (window listing, cursor capture, sleep prevention) uses Python's built-in `ctypes`, no `pywin32` required.

## Requirements

- Windows (uses Win32 APIs for window detection, cursor capture, and sleep prevention)
- Python 3.9+

```
pip install flask mss opencv-python numpy soundcard
```

## Usage

```
python screen_cast_web_gui.py
```

Your browser opens automatically to the control panel. From there:
1. Set a control password (first run only).
2. Pick "Entire screen" or a specific open window.
3. Click **Start Sharing**.
4. Share the printed viewer link with any device on the network — they just open it in a browser.

## How it works

A Flask server captures the screen (via `mss`), draws the live cursor onto each frame (via raw Win32 GDI calls), and streams it as MJPEG over HTTP. System audio is captured once via WASAPI loopback and fanned out to all connected viewers as a raw PCM stream, played back with the Web Audio API for low added latency. The control panel is just another page on the same server, gated behind a session password.

## Limitations

- Windows-only.
- Designed for trusted local networks — the control password is a convenience lock, not hardened security (plain HTTP, no rate limiting).
- Video and audio are separate streams with no shared timestamps, so very tight lip-sync isn't guaranteed (typically within a few hundred ms).
- Window capture is region-based: if another window overlaps the shared one, that overlap gets captured too.

## License

See [LICENSE](LICENSE).
