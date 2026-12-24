#!/usr/bin/env python3
"""
FoodNova Pi Station  —  Raspberry Pi 5

Flow:
  IR sensor detects someone
    -> LCD: "Student detected / Kush Kumawat  ID- 0248"
    -> LCD: "Please enter the plate ... 5s" countdown
    -> camera takes a photo
    -> photo is pushed to the FoodNova web app (index.html), which runs Gemini detection
    -> web app sends the result back -> LCD shows "Food left 23.7%"

The web app connects to this station over a small local HTTP server (Server-Sent Events).
Open  http://localhost:8765/  on the Pi (this script serves index.html from its own folder),
or connect from the GitHub Pages copy using the "Raspberry Pi station" box.

Run on the Pi:      python3 station.py
Test without Pi:    python3 station.py --sim          (press Enter to trigger)
All options:        python3 station.py --help
"""
from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import queue
import re
import shutil
import signal
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote

log = logging.getLogger("foodnova")
HERE = Path(__file__).resolve().parent


# =====================================================================
#  LCD  (16x2 or 20x4 character LCD with I2C backpack, or console)
# =====================================================================
class LCDBase:
    """Keeps the text to show; a background thread draws it and scrolls lines that are too long."""

    HOLD_S = 1.2      # pause before a long line starts scrolling
    STEP_S = 0.35     # seconds per scrolled character

    def __init__(self, cols: int, rows: int):
        self.cols, self.rows = cols, rows
        self._lines = [""] * rows
        self._changed_at = time.monotonic()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="lcd", daemon=True)
        self._thread.start()

    @staticmethod
    def _clean(text) -> str:
        return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in str(text))

    def show(self, lines):
        lines = [self._clean(x) for x in list(lines)[: self.rows]]
        lines += [""] * (self.rows - len(lines))
        with self._lock:
            if lines == self._lines:
                return
            self._lines = lines
            self._changed_at = time.monotonic()
        self._on_new_text(lines)

    def _frame(self, now: float):
        with self._lock:
            lines, t0 = list(self._lines), self._changed_at
        frame = []
        for text in lines:
            if len(text) <= self.cols:
                frame.append(text.ljust(self.cols))
                continue
            loop = text + "    "
            steps = int(max(0.0, now - t0 - self.HOLD_S) / self.STEP_S)
            off = steps % len(loop)
            frame.append((loop + loop)[off: off + self.cols])
        return frame

    def _loop(self):
        last = None
        while not self._stop.is_set():
            frame = self._frame(time.monotonic())
            if frame != last:
                try:
                    self._write(frame, last)
                    last = frame
                except Exception as exc:  # I2C glitch (loose wire, noise) -> try to recover
                    log.warning("LCD write failed: %s", exc)
                    self._recover()
                    last = None
            self._stop.wait(0.1)

    def _on_new_text(self, lines):
        border = "+" + "-" * self.cols + "+"
        body = "\n".join("|" + (l[: self.cols]).ljust(self.cols) + "|" + ("  >" if len(l) > self.cols else "") for l in lines)
        log.info("LCD\n%s\n%s\n%s", border, body, border)

    def _write(self, frame, last):
        pass

    def _recover(self):
        time.sleep(1)

    def close(self, lines=None):
        if lines:
            self.show(lines)
            time.sleep(0.3)
        self._stop.set()
        self._thread.join(timeout=1)


class ConsoleLCD(LCDBase):
    """Prints the LCD text to the terminal (simulation mode or when no LCD is found)."""


class I2CLCD(LCDBase):
    def __init__(self, cols, rows, address, expander, bus):
        self._args = dict(cols=cols, rows=rows, address=address, expander=expander, bus=bus)
        self._dev = self._open()
        super().__init__(cols, rows)

    def _open(self):
        from RPLCD.i2c import CharLCD  # pip install RPLCD smbus2
        a = self._args
        dev = CharLCD(i2c_expander=a["expander"], address=a["address"], port=a["bus"],
                      cols=a["cols"], rows=a["rows"], dotsize=8, charmap="A02",
                      auto_linebreaks=False, backlight_enabled=True)
        dev.clear()
        return dev

    def _write(self, frame, last):
        for r, row in enumerate(frame):
            if last is None or last[r] != row:
                self._dev.cursor_pos = (r, 0)
                self._dev.write_string(row)

    def _recover(self):
        time.sleep(1)
        try:
            self._dev.close(clear=False)
        except Exception:
            pass
        try:
            self._dev = self._open()
        except Exception as exc:
            log.warning("LCD re-init failed: %s", exc)

    def close(self, lines=None):
        super().close(lines)
        try:
            self._write(self._frame(time.monotonic()), None)
            self._dev.close(clear=False)
        except Exception:
            pass


def make_lcd(args) -> LCDBase:
    if args.sim or args.lcd == "console":
        return ConsoleLCD(args.lcd_cols, args.lcd_rows)
    try:
        lcd = I2CLCD(args.lcd_cols, args.lcd_rows, args.lcd_address, args.lcd_expander, args.i2c_bus)
        log.info("LCD ready: %dx%d at 0x%02X (%s)", args.lcd_cols, args.lcd_rows, args.lcd_address, args.lcd_expander)
        return lcd
    except Exception as exc:
        log.error("LCD not available (%s). Check wiring, enable I2C, and run 'i2cdetect -y 1'. "
                  "Falling back to console output.", exc)
        return ConsoleLCD(args.lcd_cols, args.lcd_rows)


# =====================================================================
#  IR sensor
# =====================================================================
class IRSensor:
    """Digital IR obstacle sensor (FC-51 / TCRT5000 style). Most modules pull OUT low when they see something."""

    def __init__(self, pin: int, active_low: bool):
        from gpiozero import DigitalInputDevice  # works on Pi 5 (lgpio backend)
        # pull_up=True -> pin is "active" when LOW; pull_up=False -> active when HIGH
        self._dev = DigitalInputDevice(pin, pull_up=active_low)
        log.info("IR sensor on GPIO%d (active %s)", pin, "LOW" if active_low else "HIGH")

    @property
    def active(self) -> bool:
        return bool(self._dev.is_active)

    def close(self):
        try:
            self._dev.close()
        except Exception:
            pass


class NoSensor:
    active = False

    def close(self):
        pass


def make_sensor(args):
    if args.sim:
        return NoSensor()
    try:
        return IRSensor(args.ir_pin, not args.ir_active_high)
    except Exception as exc:
        log.error("IR sensor not available (%s). Use the 'Test trigger' button in the web app.", exc)
        return NoSensor()


# =====================================================================
#  Camera
# =====================================================================
class PiCamera:
    """Raspberry Pi Camera Module (CSI ribbon) via Picamera2."""

    def __init__(self, max_side, hflip, vflip):
        from picamera2 import Picamera2
        from libcamera import Transform
        self.cam = Picamera2()
        sw, sh = self.cam.sensor_resolution
        scale = min(1.0, max_side / max(sw, sh))
        size = (int(sw * scale) // 2 * 2, int(sh * scale) // 2 * 2)
        cfg = self.cam.create_still_configuration(main={"size": size}, transform=Transform(hflip=hflip, vflip=vflip))
        self.cam.configure(cfg)
        self.cam.options["quality"] = 92
        self.cam.start()
        time.sleep(1.5)  # let auto-exposure / white balance settle
        self.has_af = "AfMode" in self.cam.camera_controls  # Camera Module 3 has autofocus
        if self.has_af:
            self.cam.set_controls({"AfMode": 1})  # 1 = Auto (focus on request)
        log.info("Pi camera ready: %dx%d%s", size[0], size[1], " with autofocus" if self.has_af else "")

    def capture(self, path: Path):
        if self.has_af:
            try:
                self.cam.autofocus_cycle()
            except Exception as exc:
                log.warning("Autofocus failed: %s", exc)
        self.cam.capture_file(str(path))

    def close(self):
        try:
            self.cam.stop()
            self.cam.close()
        except Exception:
            pass


class USBCamera:
    """USB webcam via OpenCV (sudo apt install python3-opencv)."""

    def __init__(self, index, max_side, hflip, vflip):
        import cv2
        self.cv2 = cv2
        self.cap = cv2.VideoCapture(index)
        if not self.cap.isOpened():
            raise RuntimeError(f"USB camera {index} could not be opened")
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        self.max_side, self.hflip, self.vflip = max_side, hflip, vflip
        log.info("USB camera %d ready", index)

    def capture(self, path: Path):
        cv2 = self.cv2
        frame = None
        for _ in range(6):  # drop stale buffered frames so the photo is current
            ok, f = self.cap.read()
            if ok:
                frame = f
        if frame is None:
            raise RuntimeError("USB camera returned no frame")
        if self.hflip and self.vflip:
            frame = cv2.flip(frame, -1)
        elif self.hflip:
            frame = cv2.flip(frame, 1)
        elif self.vflip:
            frame = cv2.flip(frame, 0)
        h, w = frame.shape[:2]
        s = min(1.0, self.max_side / max(w, h))
        if s < 1.0:
            frame = cv2.resize(frame, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
        cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, 92])

    def close(self):
        self.cap.release()


class SimCamera:
    """Simulation: copies --sim-image, or draws a simple test plate (needs Pillow)."""

    def __init__(self, image: str | None):
        self.image = Path(image).expanduser() if image else None
        if self.image and not self.image.is_file():
            raise RuntimeError(f"--sim-image not found: {self.image}")

    def capture(self, path: Path):
        if self.image:
            shutil.copyfile(self.image, path)
            return
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            raise RuntimeError("Simulation needs --sim-image photo.jpg (or Pillow installed)")
        img = Image.new("RGB", (1200, 900), (42, 36, 31))
        d = ImageDraw.Draw(img)
        d.ellipse((240, 90, 960, 810), fill=(205, 212, 218))
        d.ellipse((330, 330, 560, 560), fill=(244, 240, 226))
        d.ellipse((600, 250, 800, 450), fill=(216, 142, 40))
        img.save(path, "JPEG", quality=90)

    def close(self):
        pass


def make_camera(args):
    if args.sim:
        return SimCamera(args.sim_image)
    errors = []
    if args.camera in ("auto", "picamera2"):
        try:
            return PiCamera(args.max_side, args.hflip, args.vflip)
        except Exception as exc:
            errors.append(f"picamera2: {exc}")
    if args.camera in ("auto", "usb"):
        try:
            return USBCamera(args.usb_index, args.max_side, args.hflip, args.vflip)
        except Exception as exc:
            errors.append(f"usb: {exc}")
    raise RuntimeError("No camera found -> " + " | ".join(errors))


# =====================================================================
#  Event hub  (web app clients over Server-Sent Events)
# =====================================================================
class Hub:
    def __init__(self):
        self._clients: list[tuple[str, queue.Queue, float]] = []
        self._lock = threading.Lock()
        self.state = {"state": "starting", "ts": time.time()}
        self._results: dict[str, dict] = {}
        self._cond = threading.Condition()

    def add(self):
        cid, q = uuid.uuid4().hex[:8], queue.Queue(maxsize=200)
        with self._lock:
            self._clients.append((cid, q, time.time()))
        log.info("Web app connected (%d open)", self.count())
        return cid, q

    def remove(self, cid):
        with self._lock:
            self._clients = [c for c in self._clients if c[0] != cid]
        log.info("Web app disconnected (%d open)", self.count())

    def count(self):
        with self._lock:
            return len(self._clients)

    @staticmethod
    def _put(q, item):
        try:
            q.put_nowait(item)
        except queue.Full:
            pass

    def broadcast(self, event, data):
        with self._lock:
            clients = list(self._clients)
        for _, q, _ in clients:
            self._put(q, (event, data))

    def send_primary(self, event, data) -> bool:
        """Send to the most recently opened web app only, so two open tabs don't both run detection."""
        with self._lock:
            if not self._clients:
                return False
            _, q, _ = max(self._clients, key=lambda c: c[2])
        self._put(q, (event, data))
        return True

    def set_state(self, state, **extra):
        self.state = {"state": state, "ts": time.time(), **extra}
        self.broadcast("state", self.state)

    def post_result(self, data: dict):
        with self._cond:
            self._results[str(data.get("capture_id"))] = data
            self._cond.notify_all()

    def wait_result(self, capture_id, timeout):
        with self._cond:
            self._cond.wait_for(lambda: capture_id in self._results, timeout=timeout)
            return self._results.pop(capture_id, None)


# =====================================================================
#  Station logic
# =====================================================================
class Station:
    def __init__(self, args):
        self.args = args
        self.hub = Hub()
        self.lcd = make_lcd(args)
        self.lcd.show(["FoodNova", "Starting..."])
        self.sensor = make_sensor(args)
        self.camera = make_camera(args)
        self.captures = Path(args.captures_dir).expanduser().resolve()
        self.captures.mkdir(parents=True, exist_ok=True)
        self.manual = threading.Event()
        self.busy = threading.Event()
        self.stopping = threading.Event()
        self.last_capture = None

    # ---- LCD screens ----------------------------------------------------
    def _student_lines(self):
        a = self.args
        if self.lcd.rows >= 4:
            return [f"Student- {a.student_name}", f"detected  ID- {a.student_id}"]
        return ["Student detected", f"{a.student_name}  ID- {a.student_id}"]

    def screen_idle(self):
        if self.lcd.rows >= 4:
            self.lcd.show(["FoodNova Ready", "Waiting for student", "", "App: " + ("online" if self.hub.count() else "offline")])
        else:
            self.lcd.show(["FoodNova Ready", "Waiting student"])

    def screen_countdown(self, s):
        if self.lcd.rows >= 4:
            self.lcd.show(self._student_lines() + ["Please enter the", f"plate.  Photo in {s}s"])
        else:
            self.lcd.show(["Please enter the", f"plate...  {s}s"])

    # ---- one full cycle -------------------------------------------------
    def run_cycle(self):
        a = self.args
        cap_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        student = {"student_name": a.student_name, "student_id": a.student_id}

        # 1. Student detected
        self.hub.set_state("student_detected", **student)
        self.lcd.show(self._student_lines())
        self._sleep(a.student_seconds)

        # 2. Please enter the plate (countdown)
        for s in range(a.countdown, 0, -1):
            self.hub.set_state("countdown", seconds=s, **student)
            self.screen_countdown(s)
            self._sleep(1)

        # 3. Take the photo
        self.hub.set_state("capturing", **student)
        self.lcd.show(["Capturing photo", "Hold still..."])
        path = self.captures / f"{cap_id}.jpg"
        self.camera.capture(path)
        self.last_capture = cap_id
        log.info("Photo saved: %s (%d KB)", path, path.stat().st_size // 1024)
        self._prune_captures()

        # 4. Upload to the web app
        msg = {"capture_id": cap_id, "image_url": f"/captures/{cap_id}.jpg",
               "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **student}
        if not self.hub.send_primary("capture", msg):
            log.warning("No web app connected — photo saved but not analysed")
            self.hub.set_state("error", error="Web app offline", **student)
            self.lcd.show(["Web app offline", "Photo saved"])
            self._sleep(a.result_seconds)
            return
        self.hub.set_state("detecting", capture_id=cap_id, **student)

        # 5. Wait for the web app's detection result
        deadline = time.monotonic() + a.result_timeout
        result, dots = None, 0
        while time.monotonic() < deadline and not self.stopping.is_set():
            dots = dots % 3 + 1
            self.lcd.show(["Detecting food" + "." * dots, "Please wait"] + ([""] * max(0, self.lcd.rows - 2)))
            result = self.hub.wait_result(cap_id, timeout=1.0)
            if result is not None:
                break

        # 6. Show result
        if result is None:
            self.hub.set_state("error", error="No result (timeout)", **student)
            self.lcd.show(["No result", "Check web app"])
        elif result.get("ok"):
            cov = result.get("coverage_pct")
            n = result.get("region_count", 0)
            cov_txt = f"{float(cov):.1f}%" if isinstance(cov, (int, float)) else "--"
            items = ", ".join(result.get("items") or [])
            lines = [f"Food left {cov_txt}", f"{n} item{'s' if n != 1 else ''} found"]
            if self.lcd.rows >= 4:
                lines += [str(result.get("fill_status") or ""), items]
            self.hub.set_state("result", capture_id=cap_id, coverage_pct=cov, region_count=n, **student)
            self.lcd.show(lines)
            log.info("Result: %s left, %s regions (%s)", cov_txt, n, items)
        else:
            err = str(result.get("error") or "Unknown error")
            self.hub.set_state("error", error=err, **student)
            self.lcd.show(["Detection failed", err])
            log.warning("Detection failed: %s", err)
        self._sleep(a.result_seconds)

    # ---- helpers --------------------------------------------------------
    def _sleep(self, s):
        self.stopping.wait(s)

    def _prune_captures(self):
        files = sorted(self.captures.glob("*.jpg"))
        for f in files[: max(0, len(files) - self.args.keep)]:
            try:
                f.unlink()
            except OSError:
                pass

    def _wait_trigger(self):
        """Wait until the IR sensor stays active for --ir-hold seconds, or a manual/test trigger."""
        active_since = None
        last_idle_refresh = 0.0
        while not self.stopping.is_set():
            if self.manual.is_set():
                self.manual.clear()
                return "manual"
            now = time.monotonic()
            if self.sensor.active:
                active_since = active_since or now
                if now - active_since >= self.args.ir_hold:
                    return "ir"
            else:
                active_since = None
            if now - last_idle_refresh > 2:  # keeps "App: online/offline" current on 20x4
                self.screen_idle()
                last_idle_refresh = now
            time.sleep(0.05)
        return None

    def _wait_clear(self):
        """Don't re-trigger until the student/tray has moved away from the sensor."""
        start = time.monotonic()
        clear_since = None
        while not self.stopping.is_set() and time.monotonic() - start < self.args.clear_timeout:
            if self.manual.is_set():
                return
            if not self.sensor.active:
                clear_since = clear_since or time.monotonic()
                if time.monotonic() - clear_since >= 1.0:
                    return
            else:
                clear_since = None
            time.sleep(0.05)

    def loop(self):
        self.hub.set_state("idle")
        self.screen_idle()
        log.info("Station ready. %s", "Press Enter (or the web app's Test trigger) to simulate the IR sensor."
                 if self.args.sim else "Waiting for the IR sensor…")
        while not self.stopping.is_set():
            how = self._wait_trigger()
            if how is None:
                break
            log.info("Triggered by %s", how)
            self.busy.set()
            try:
                self.run_cycle()
            except Exception as exc:
                log.exception("Cycle failed")
                self.hub.set_state("error", error=str(exc))
                self.lcd.show(["Error", str(exc)])
                self._sleep(5)
            finally:
                self.busy.clear()
            self.lcd.show(["FoodNova", "Next student..."])
            self._wait_clear()
            self._sleep(self.args.cooldown)
            self.hub.set_state("idle")
            self.screen_idle()

    def close(self):
        self.stopping.set()
        self.lcd.close(["FoodNova", "Station stopped"])
        self.sensor.close()
        self.camera.close()


# =====================================================================
#  HTTP server
# =====================================================================
CAPTURE_RE = re.compile(r"^/captures/([\w-]+\.jpg)$")


def make_handler(station: Station, web_dir: Path):
    hub = station.hub

    class Handler(BaseHTTPRequestHandler):
        server_version = "FoodNovaStation/1.0"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            # Lets an HTTPS page (e.g. GitHub Pages) reach this local server in Chrome
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: Path, ctype=None):
            data = path.read_bytes()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()

        def do_GET(self):
            path = unquote(urlparse(self.path).path)
            if path == "/events":
                return self._events()
            if path == "/api/status":
                return self._json(200, {
                    "station": "FoodNova Pi Station", "state": hub.state, "clients": hub.count(),
                    "busy": station.busy.is_set(), "last_capture": station.last_capture,
                    "student_name": station.args.student_name, "student_id": station.args.student_id,
                    "sim": station.args.sim})
            m = CAPTURE_RE.match(path)
            if m:
                f = station.captures / m.group(1)
                return self._file(f, "image/jpeg") if f.is_file() else self._json(404, {"error": "not found"})
            # static files (index.html) from the web folder
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (web_dir / rel).resolve()
            if web_dir in target.parents or target == web_dir:
                if target.is_file():
                    return self._file(target)
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
                data = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._json(400, {"error": "bad json"})
            if path == "/api/result":
                if not data.get("capture_id"):
                    return self._json(400, {"error": "capture_id missing"})
                hub.post_result(data)
                return self._json(200, {"ok": True})
            if path == "/api/trigger":
                if station.busy.is_set():
                    return self._json(409, {"error": "station busy"})
                station.manual.set()
                return self._json(200, {"ok": True})
            return self._json(404, {"error": "not found"})

        def _sse(self, event, data):
            self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        def _events(self):
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            cid, q = hub.add()
            try:
                self.wfile.write(b"retry: 3000\n\n")
                self._sse("hello", {"station": "FoodNova Pi Station", "student_name": station.args.student_name,
                                    "student_id": station.args.student_id, "sim": station.args.sim})
                self._sse("state", hub.state)
                while not station.stopping.is_set():
                    try:
                        event, data = q.get(timeout=15)
                        self._sse(event, data)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.remove(cid)

    return Handler


def local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


# =====================================================================
#  Main
# =====================================================================
def parse_args():
    p = argparse.ArgumentParser(description="FoodNova Pi Station: IR sensor + LCD + camera -> FoodNova web app")
    g = p.add_argument_group("student")
    g.add_argument("--student-name", default="Kush Kumawat")
    g.add_argument("--student-id", default="0248")
    g = p.add_argument_group("timing")
    g.add_argument("--student-seconds", type=float, default=3.5, help="how long the student screen shows")
    g.add_argument("--countdown", type=int, default=5, help="'Please enter the plate' countdown before the photo")
    g.add_argument("--result-seconds", type=float, default=8, help="how long the result stays on the LCD")
    g.add_argument("--result-timeout", type=float, default=150, help="max seconds to wait for detection")
    g.add_argument("--cooldown", type=float, default=2, help="pause before the next student")
    g = p.add_argument_group("IR sensor")
    g.add_argument("--ir-pin", type=int, default=17, help="BCM GPIO number (default GPIO17 = physical pin 11)")
    g.add_argument("--ir-active-high", action="store_true", help="use if your sensor outputs HIGH when it detects")
    g.add_argument("--ir-hold", type=float, default=0.3, help="sensor must stay active this long (filters noise)")
    g.add_argument("--clear-timeout", type=float, default=60, help="max wait for the sensor to clear")
    g = p.add_argument_group("LCD")
    g.add_argument("--lcd", choices=["i2c", "console"], default="i2c")
    g.add_argument("--lcd-address", type=lambda s: int(s, 0), default=0x27, help="I2C address, usually 0x27 or 0x3F")
    g.add_argument("--lcd-cols", type=int, default=16)
    g.add_argument("--lcd-rows", type=int, default=2)
    g.add_argument("--lcd-expander", default="PCF8574", help="PCF8574 (most backpacks) or MCP23008")
    g.add_argument("--i2c-bus", type=int, default=1)
    g = p.add_argument_group("camera")
    g.add_argument("--camera", choices=["auto", "picamera2", "usb"], default="auto")
    g.add_argument("--usb-index", type=int, default=0)
    g.add_argument("--max-side", type=int, default=2048, help="photo long side in pixels")
    g.add_argument("--hflip", action="store_true")
    g.add_argument("--vflip", action="store_true")
    g = p.add_argument_group("server")
    g.add_argument("--host", default="0.0.0.0")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--web-dir", default=str(HERE), help="folder containing index.html")
    g.add_argument("--captures-dir", default=str(HERE / "captures"))
    g.add_argument("--keep", type=int, default=300, help="number of photos to keep")
    g = p.add_argument_group("testing")
    g.add_argument("--sim", action="store_true", help="no GPIO/LCD/camera; press Enter to trigger")
    g.add_argument("--sim-image", help="photo to use as the 'camera' in --sim mode")
    g.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()


def main():
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    try:
        station = Station(args)
    except Exception as exc:
        log.error("Startup failed: %s", exc)
        sys.exit(1)

    web_dir = Path(args.web_dir).expanduser().resolve()
    if not (web_dir / "index.html").is_file():
        log.warning("index.html not found in %s — copy the FoodNova index.html next to station.py", web_dir)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(station, web_dir))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    log.info("Web app:  http://localhost:%d/   (other devices: http://%s:%d/)", args.port, local_ip(), args.port)

    def stop(*_):
        station.stopping.set()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    if args.sim and sys.stdin and sys.stdin.isatty():
        def keyboard():
            for _ in sys.stdin:
                if not station.busy.is_set():
                    station.manual.set()
        threading.Thread(target=keyboard, name="kbd", daemon=True).start()

    try:
        station.loop()
    finally:
        server.shutdown()
        station.close()
        log.info("Stopped.")


if __name__ == "__main__":
    main()
