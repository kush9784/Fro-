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
Check the IR:       python3 station.py --test-ir      (live view of the sensor)
Check everything:   python3 station.py --selftest     (LCD + IR + camera)
Check the servo:    python3 station.py --test-servo --servo-pin 12
Check the motor:    python3 station.py --test-motor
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
#  IR sensor  — raw readers (3 backends) + EWMA/hysteresis filter + auto polarity
# =====================================================================
PULL_CHOICES = ("up", "down", "none")


class GpiozeroReader:
    name = "gpiozero"

    def __init__(self, pin, pull):
        from gpiozero import DigitalInputDevice
        pu = {"up": True, "down": False, "none": None}[pull]
        if pu is None:
            self.dev, self.inv = DigitalInputDevice(pin, pull_up=None, active_state=True), False
        else:
            # with pull_up=True gpiozero reports value=1 when the pin is LOW, so invert to get the raw level
            self.dev, self.inv = DigitalInputDevice(pin, pull_up=pu), pu

    def read(self) -> int:
        v = 1 if self.dev.value else 0
        return 1 - v if self.inv else v

    def close(self):
        self.dev.close()


class LgpioReader:
    name = "lgpio"

    def __init__(self, pin, pull):
        import lgpio
        self.lg, self.pin = lgpio, pin
        flag = {"up": lgpio.SET_PULL_UP, "down": lgpio.SET_PULL_DOWN, "none": lgpio.SET_PULL_NONE}[pull]
        last = None
        for chip in (4, 0):  # Pi 5 header = gpiochip4 (older kernels) / gpiochip0 (newer); Pi 4 = gpiochip0
            try:
                h = lgpio.gpiochip_open(chip)
            except Exception as exc:
                last = exc
                continue
            try:
                lgpio.gpio_claim_input(h, pin, flag)
                self.h, self.chip = h, chip
                return
            except Exception as exc:
                last = exc
                lgpio.gpiochip_close(h)
        raise RuntimeError(f"lgpio could not claim GPIO{pin}: {last}")

    def read(self) -> int:
        return 1 if self.lg.gpio_read(self.h, self.pin) else 0

    def close(self):
        try:
            self.lg.gpio_free(self.h, self.pin)
            self.lg.gpiochip_close(self.h)
        except Exception:
            pass


class PinctrlReader:
    """Last-resort backend: Raspberry Pi's own 'pinctrl' tool (always installed on Pi OS Bookworm)."""
    name = "pinctrl"

    def __init__(self, pin, pull):
        import subprocess
        self.sp, self.pin = subprocess, str(pin)
        if not shutil.which("pinctrl"):
            raise RuntimeError("pinctrl command not found")
        subprocess.run(["pinctrl", "set", self.pin, "ip", {"up": "pu", "down": "pd", "none": "pn"}[pull]],
                       capture_output=True, timeout=2)
        self.read()  # raises if unreadable

    def read(self) -> int:
        out = self.sp.run(["pinctrl", "get", self.pin], capture_output=True, text=True, timeout=1).stdout
        m = re.search(r"\|\s*(hi|lo)\b", out)
        if not m:
            raise RuntimeError(f"unexpected pinctrl output: {out.strip()!r}")
        return 1 if m.group(1) == "hi" else 0

    def close(self):
        pass


class SimReader:
    """Simulation: idle level HIGH (like an FC-51). POST /api/sim-ir {"blocked": true} to 'block' it."""
    name = "sim"

    def __init__(self, idle_level=1):
        self.idle, self.blocked, self.noise = idle_level, False, 0.0

    def read(self) -> int:
        import random
        level = (1 - self.idle) if self.blocked else self.idle
        if self.noise and random.random() < self.noise:
            level = 1 - level
        return level

    def close(self):
        pass


def open_ir_reader(args):
    if args.sim:
        return SimReader(idle_level=0 if args.sim_ir_idle_low else 1)
    order = ["gpiozero", "lgpio", "pinctrl"] if args.ir_backend == "auto" else [args.ir_backend]
    makers = {"gpiozero": GpiozeroReader, "lgpio": LgpioReader, "pinctrl": PinctrlReader}
    errors = []
    for name in order:
        try:
            r = makers[name](args.ir_pin, args.ir_pull)
            log.info("IR reader: %s on GPIO%d (pull %s)", name, args.ir_pin, args.ir_pull)
            return r
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("IR backend %s failed: %s", name, exc)
    raise RuntimeError("no GPIO backend could read the IR pin -> " + " | ".join(errors))


class IRSensor:
    """
    Turns the noisy raw pin level into a clean 'blocked / clear' state.

    Model (see MATH.md §1):
      x_t = 1 if raw level == active level else 0
      s_t = a*x_t + (1-a)*s_(t-1)               (exponentially weighted moving average)
      state -> BLOCKED when s_t >= on_th, -> CLEAR when s_t <= off_th   (hysteresis / Schmitt trigger)
    The active level is learned at start-up: whatever level the pin sits at while nothing is in front
    of the sensor is 'idle'; the other level is 'active'. That makes FC-51 (active LOW) and PIR /
    active-HIGH modules both work without any setting.
    """

    def __init__(self, reader, polarity, rate_hz, alpha, on_th, off_th, on_change=None):
        self.reader, self.rate = reader, rate_hz
        self.alpha, self.on_th, self.off_th = alpha, on_th, off_th
        self.on_change = on_change or (lambda active: None)
        self.active_level = {"low": 0, "high": 1}.get(polarity)
        self.polarity_source = "setting" if self.active_level is not None else "auto"
        self.calibration = None
        self.ewma, self.state, self.raw = 0.0, False, None
        self.changes, self.read_errors, self.last_change = 0, 0, time.monotonic()
        self._stop = threading.Event()
        self._thread = None

    def calibrate(self, seconds):
        n = max(5, int(seconds * self.rate))
        samples = []
        for _ in range(n):
            try:
                samples.append(self.reader.read())
            except Exception:
                pass
            time.sleep(1 / self.rate)
        if not samples:
            raise RuntimeError("IR pin could not be read during calibration")
        highs = sum(samples)
        idle = 1 if highs * 2 >= len(samples) else 0
        flips = sum(1 for a, b in zip(samples, samples[1:]) if a != b)
        self.calibration = {"samples": len(samples), "high_fraction": round(highs / len(samples), 3),
                            "idle_level": idle, "flips": flips}
        if self.active_level is None:
            self.active_level = 1 - idle
        if flips > len(samples) * 0.15:
            log.warning("IR signal is unstable while idle (%d flips in %d samples) — loose wire, floating pin "
                        "or sensitivity screw too high. Try --ir-pull up, check wiring, or turn the screw.", flips, len(samples))
        if self.active_level == idle:
            log.warning("IR sensor reads its ACTIVE level while idle — something is in front of it, or the "
                        "polarity setting is wrong.")
        log.info("IR calibration: idle level %s, active level %s (%s), high %.0f%% of samples, %d flips",
                 "HIGH" if idle else "LOW", "HIGH" if self.active_level else "LOW", self.polarity_source,
                 100 * highs / len(samples), flips)
        return self.calibration

    def step(self, raw):
        """One filter update; returns True if the clean state changed."""
        self.raw = raw
        x = 1.0 if raw == self.active_level else 0.0
        self.ewma = self.alpha * x + (1 - self.alpha) * self.ewma
        if not self.state and self.ewma >= self.on_th:
            self.state = True
        elif self.state and self.ewma <= self.off_th:
            self.state = False
        else:
            return False
        self.changes += 1
        self.last_change = time.monotonic()
        return True

    def _loop(self):
        period, last_err_log = 1 / self.rate, 0.0
        while not self._stop.is_set():
            try:
                raw = self.reader.read()
            except Exception as exc:
                self.read_errors += 1
                if time.monotonic() - last_err_log > 10:
                    log.warning("IR read error: %s", exc)
                    last_err_log = time.monotonic()
                self._stop.wait(period)
                continue
            if self.step(raw):
                log.info("IR: %s", "BLOCKED (something in front)" if self.state else "clear")
                try:
                    self.on_change(self.state)
                except Exception:
                    log.exception("IR callback failed")
            self._stop.wait(period)

    def start(self):
        if self.active_level is None:
            self.active_level = 0  # FC-51 default if calibration was skipped
        self._thread = threading.Thread(target=self._loop, name="ir", daemon=True)
        self._thread.start()

    @property
    def active(self):
        return self.state

    def info(self):
        return {"backend": self.reader.name, "state": "blocked" if self.state else "clear",
                "raw_level": self.raw, "ewma": round(self.ewma, 3),
                "active_level": None if self.active_level is None else ("HIGH" if self.active_level else "LOW"),
                "polarity": self.polarity_source, "calibration": self.calibration,
                "changes": self.changes, "read_errors": self.read_errors}

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        try:
            self.reader.close()
        except Exception:
            pass


class NoSensor:
    """Used only when no backend can read the pin. The station keeps working with the Test trigger button."""
    active = False
    state = False

    def __init__(self, error):
        self.error = error

    def start(self):
        pass

    def info(self):
        return {"backend": None, "state": "unavailable", "error": self.error}

    def close(self):
        pass


def make_sensor(args, on_change):
    if args.sensor == "ultrasonic":
        try:
            reader = open_ultrasonic(args)
            s = UltrasonicSensor(reader, args.us_rate, args.us_threshold, on_change)
            s.calibrate(max(1.0, args.ir_calibrate))
            return s
        except Exception as exc:
            log.error("ULTRASONIC SENSOR NOT WORKING: %s", exc)
            return NoSensor(str(exc))
    try:
        reader = open_ir_reader(args)
    except Exception as exc:
        log.error("IR SENSOR NOT WORKING: %s", exc)
        return NoSensor(str(exc))
    s = IRSensor(reader, args.ir_polarity, args.ir_rate, args.ir_alpha, args.ir_on, args.ir_off, on_change)
    if s.active_level is None or args.ir_calibrate > 0:
        s.calibrate(max(0.5, args.ir_calibrate))
    return s


# =====================================================================
#  Ultrasonic distance sensor (HC-SR04 / HC-SR04P / RCWL-1601)
#  Model (MATH.md §1b):  d = c·Δt/2 ,  c = 331.3 + 0.606·T  m/s
#  then a median filter over the last 5 readings + distance hysteresis
# =====================================================================
def sound_speed(temp_c):
    return 331.3 + 0.606 * temp_c  # m/s, dry air


class GpiozeroUltrasonic:
    name = "gpiozero"

    def __init__(self, trig, echo, temp_c):
        from gpiozero import DistanceSensor
        self.dev = DistanceSensor(echo=echo, trigger=trig, max_distance=3.0, queue_len=1, partial=True)
        self.dev.speed_of_sound = sound_speed(temp_c)

    def read_cm(self):
        d = self.dev.distance  # metres, capped at max_distance
        return None if d is None else d * 100.0

    def close(self):
        self.dev.close()


class LgpioUltrasonic:
    """Times the echo pulse directly — works when gpiozero's DistanceSensor gives no readings."""
    name = "lgpio"

    def __init__(self, trig, echo, temp_c):
        import lgpio
        self.lg, self.trig, self.echo, self.c = lgpio, trig, echo, sound_speed(temp_c)
        last = None
        for chip in (4, 0):
            try:
                h = lgpio.gpiochip_open(chip)
            except Exception as exc:
                last = exc
                continue
            try:
                lgpio.gpio_claim_output(h, trig, 0)
                lgpio.gpio_claim_input(h, echo, lgpio.SET_PULL_DOWN)
                self.h = h
                time.sleep(0.05)
                return
            except Exception as exc:
                last = exc
                lgpio.gpiochip_close(h)
        raise RuntimeError(f"lgpio could not claim GPIO{trig}/GPIO{echo}: {last}")

    def read_cm(self):
        lg, h = self.lg, self.h
        lg.gpio_write(h, self.trig, 1)
        time.sleep(0.00001)                      # 10 µs trigger pulse
        lg.gpio_write(h, self.trig, 0)
        t0 = time.perf_counter()
        while not lg.gpio_read(h, self.echo):    # wait for echo to go HIGH
            if time.perf_counter() - t0 > 0.03:
                return None
        start = time.perf_counter()
        while lg.gpio_read(h, self.echo):        # measure how long it stays HIGH
            if time.perf_counter() - start > 0.03:
                return None
        dt = time.perf_counter() - start
        return dt * self.c / 2 * 100.0

    def close(self):
        try:
            self.lg.gpio_free(self.h, self.trig)
            self.lg.gpio_free(self.h, self.echo)
            self.lg.gpiochip_close(self.h)
        except Exception:
            pass


class SimUltrasonic:
    name = "sim"

    def __init__(self):
        self.blocked, self.noise = False, 0.0

    def read_cm(self):
        import random
        d = 12.0 if self.blocked else 90.0
        if self.noise and random.random() < self.noise:
            return random.choice([None, 5.0, 250.0])  # dropouts and spikes
        return d + random.uniform(-0.8, 0.8)


def open_ultrasonic(args):
    if args.sim:
        return SimUltrasonic()
    order = ["lgpio", "gpiozero"] if args.us_backend == "auto" else [args.us_backend]
    makers = {"gpiozero": GpiozeroUltrasonic, "lgpio": LgpioUltrasonic}
    errors = []
    for name in order:
        try:
            r = makers[name](args.us_trig, args.us_echo, args.temp_c)
            ok = []
            for _ in range(15):
                ok.append(r.read_cm())
                if any(v is not None and 2 <= v <= 400 for v in ok):
                    break
                time.sleep(0.1)
            if not any(v is not None and 2 <= v <= 400 for v in ok):
                r.close()
                raise RuntimeError("no echo received (check Trig/Echo wiring and the Echo voltage divider)")
            log.info("Ultrasonic sensor: %s, Trig GPIO%d, Echo GPIO%d", name, args.us_trig, args.us_echo)
            return r
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("Ultrasonic backend %s failed: %s", name, exc)
    raise RuntimeError(" | ".join(errors))


class UltrasonicSensor:
    """Same interface as IRSensor: .state (True = something close), start(), info(), close()."""

    def __init__(self, reader, rate_hz, on_cm, on_change=None, window=5):
        self.reader, self.rate, self.window = reader, rate_hz, window
        self.on_change = on_change or (lambda active: None)
        self.fixed_on = on_cm
        self.on_cm = on_cm or 30.0
        self.off_cm = self.on_cm * 1.25
        self.background = None
        self.calibration = None
        self.buf, self.median, self.last = [], None, None
        self.state, self.changes, self.read_errors, self.timeouts = False, 0, 0, 0
        self._stop = threading.Event()
        self._thread = None

    def calibrate(self, seconds):
        vals = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            v = self.reader.read_cm()
            if v is not None and 2 <= v <= 400:
                vals.append(v)
            time.sleep(1 / self.rate)
        if not vals:
            raise RuntimeError("ultrasonic sensor returned no valid distance during calibration")
        vals.sort()
        self.background = vals[len(vals) // 2]
        if not self.fixed_on:
            # trigger when something is clearly closer than the empty scene: 60% of background, max 35 cm
            self.on_cm = max(5.0, min(35.0, 0.6 * self.background))
        self.off_cm = min(self.on_cm * 1.25, self.background * 0.9 if self.background > self.on_cm * 1.3 else self.on_cm * 1.25)
        spread = vals[int(len(vals) * 0.9) - 1] - vals[int(len(vals) * 0.1)] if len(vals) >= 10 else 0
        self.calibration = {"samples": len(vals), "background_cm": round(self.background, 1),
                            "on_cm": round(self.on_cm, 1), "off_cm": round(self.off_cm, 1), "spread_cm": round(spread, 1)}
        log.info("Ultrasonic calibration: empty scene %.1f cm -> DETECT below %.1f cm, CLEAR above %.1f cm",
                 self.background, self.on_cm, self.off_cm)
        if self.background < self.on_cm * 1.2:
            log.warning("Something is already close to the ultrasonic sensor at start-up (%.1f cm). Point it at "
                        "open space or set --us-threshold.", self.background)
        return self.calibration

    def step(self, d):
        """Median of the last N valid readings, then hysteresis. Returns True if the state changed."""
        self.last = d
        if d is None or not (2 <= d <= 400):
            self.timeouts += 1
            return False
        self.buf = (self.buf + [d])[-self.window:]
        self.median = sorted(self.buf)[len(self.buf) // 2]
        if len(self.buf) < 3:
            return False
        if not self.state and self.median <= self.on_cm:
            self.state = True
        elif self.state and self.median >= self.off_cm:
            self.state = False
        else:
            return False
        self.changes += 1
        return True

    def _loop(self):
        period, last_log = 1 / self.rate, 0.0
        while not self._stop.is_set():
            try:
                d = self.reader.read_cm()
            except Exception as exc:
                self.read_errors += 1
                if time.monotonic() - last_log > 10:
                    log.warning("Ultrasonic read error: %s", exc)
                    last_log = time.monotonic()
                self._stop.wait(period)
                continue
            if self.step(d):
                log.info("Ultrasonic: %s (%.1f cm)", "DETECTED" if self.state else "clear", self.median)
                try:
                    self.on_change(self.state)
                except Exception:
                    log.exception("sensor callback failed")
            self._stop.wait(period)

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="ultrasonic", daemon=True)
        self._thread.start()

    @property
    def active(self):
        return self.state

    def info(self):
        return {"type": "ultrasonic", "backend": self.reader.name, "state": "blocked" if self.state else "clear",
                "distance_cm": None if self.median is None else round(self.median, 1),
                "on_cm": round(self.on_cm, 1), "off_cm": round(self.off_cm, 1),
                "background_cm": None if self.background is None else round(self.background, 1),
                "calibration": self.calibration, "changes": self.changes,
                "read_errors": self.read_errors, "timeouts": self.timeouts}

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        try:
            self.reader.close()
        except Exception:
            pass


# =====================================================================
#  Servo (SG90 / MG90S) — opens when the student is detected, closes after the photo
#  Model (MATH.md §1c):  pulse w = w_min + (θ/180)·(w_max − w_min)
#                        smooth move θ(t) = θ0 + (θ1 − θ0)·(1 − cos(π·t/T))/2
# =====================================================================
class _LgpioServoOut:
    name = "lgpio"

    def __init__(self, pin):
        import lgpio
        self.lg, self.pin = lgpio, pin
        last = None
        for chip in (4, 0):
            try:
                h = lgpio.gpiochip_open(chip)
            except Exception as exc:
                last = exc
                continue
            try:
                lgpio.gpio_claim_output(h, pin, 0)
                self.h = h
                return
            except Exception as exc:
                last = exc
                lgpio.gpiochip_close(h)
        raise RuntimeError(f"lgpio could not claim GPIO{pin}: {last}")

    def pulse(self, us):
        self.lg.tx_servo(self.h, self.pin, int(us), 50)

    def off(self):
        self.lg.tx_servo(self.h, self.pin, 0)

    def close(self):
        try:
            self.off()
            self.lg.gpio_free(self.h, self.pin)
            self.lg.gpiochip_close(self.h)
        except Exception:
            pass


class _GpiozeroServoOut:
    name = "gpiozero"

    def __init__(self, pin, min_us, max_us):
        from gpiozero import Servo as GZServo
        self.min_us, self.max_us = min_us, max_us
        self.dev = GZServo(pin, initial_value=None, min_pulse_width=min_us / 1e6, max_pulse_width=max_us / 1e6)

    def pulse(self, us):
        mid, half = (self.min_us + self.max_us) / 2, (self.max_us - self.min_us) / 2
        self.dev.value = max(-1.0, min(1.0, (us - mid) / half))

    def off(self):
        self.dev.detach()

    def close(self):
        self.dev.close()


class _SimServoOut:
    name = "sim"

    def pulse(self, us):
        pass

    def off(self):
        pass

    def close(self):
        pass


class ServoGate:
    STEP_S = 0.02  # 50 Hz, one servo frame

    def __init__(self, args):
        self.args = args
        self.enabled = args.servo_pin is not None or args.sim
        self.out, self.error = None, None
        self.angle = float(args.servo_closed)
        self.position = "closed"
        self._ver = 0
        self._lock = threading.Lock()
        self._thread = None
        if not self.enabled:
            return
        if args.sim:
            self.out = _SimServoOut()
        else:
            errs = []
            for maker in (lambda: _LgpioServoOut(args.servo_pin),
                          lambda: _GpiozeroServoOut(args.servo_pin, args.servo_min_us, args.servo_max_us)):
                try:
                    self.out = maker()
                    break
                except Exception as exc:
                    errs.append(str(exc))
            if not self.out:
                self.error = " | ".join(errs)
                log.error("SERVO NOT WORKING on GPIO%s: %s", args.servo_pin, self.error)
                return
        self._set(self.angle)
        time.sleep(0.4)
        if not args.servo_hold:
            self.out.off()
        log.info("Servo on GPIO%s via %s: closed %s°, open %s°", args.servo_pin, self.out.name,
                 args.servo_closed, args.servo_open)

    def _us(self, deg):
        a = self.args
        deg = max(0.0, min(180.0, deg))
        return a.servo_min_us + deg / 180.0 * (a.servo_max_us - a.servo_min_us)

    def _set(self, deg):
        self.angle = deg
        self.out.pulse(self._us(deg))

    def move(self, target, wait=False):
        if not self.out:
            return
        with self._lock:
            self._ver += 1
            ver = self._ver
        start = self.angle
        T = max(0.05, abs(target - start) / max(1.0, self.args.servo_speed))

        def run():
            import math
            n = max(1, int(T / self.STEP_S))
            for i in range(1, n + 1):
                if ver != self._ver:
                    return  # a newer move took over
                u = i / n
                self._set(start + (target - start) * (1 - math.cos(math.pi * u)) / 2)
                time.sleep(self.STEP_S)
            time.sleep(0.25)  # let it settle
            if ver == self._ver and not self.args.servo_hold:
                self.out.off()  # stop pulses: no jitter, no buzzing, less current

        self._thread = threading.Thread(target=run, name="servo", daemon=True)
        self._thread.start()
        if wait:
            self._thread.join()

    def open(self, wait=False):
        if self.out and self.position != "open":
            self.position = "open"
            log.info("Servo: OPEN (%s°)", self.args.servo_open)
            self.move(float(self.args.servo_open), wait)

    def close(self, wait=False):
        if self.out and self.position != "closed":
            self.position = "closed"
            log.info("Servo: CLOSED (%s°)", self.args.servo_closed)
            self.move(float(self.args.servo_closed), wait)

    def info(self):
        if not self.enabled:
            return None
        return {"position": self.position, "angle": round(self.angle, 1), "error": self.error,
                "backend": self.out.name if self.out else None}

    def shutdown(self):
        if self.out:
            self.close(wait=True)
            self.out.close()


# =====================================================================
#  DC motor through an L298N driver — runs after the food is detected, then stops
#  Model (MATH.md §1d):  duty ramp  D(t) = D_max · min(1, t / T_ramp)   (soft start)
# =====================================================================
class _LgpioMotorOut:
    name = "lgpio"

    def __init__(self, ena, in1, in2):
        import lgpio
        self.lg, self.ena, self.in1, self.in2 = lgpio, ena, in1, in2
        last = None
        for chip in (4, 0):
            try:
                h = lgpio.gpiochip_open(chip)
            except Exception as exc:
                last = exc
                continue
            try:
                for pin in (ena, in1, in2):
                    lgpio.gpio_claim_output(h, pin, 0)
                self.h = h
                return
            except Exception as exc:
                last = exc
                lgpio.gpiochip_close(h)
        raise RuntimeError(f"lgpio could not claim GPIO{ena}/{in1}/{in2}: {last}")

    PWM_HZ = 1000

    def drive(self, forward, duty):
        lg, h = self.lg, self.h
        duty = max(0.0, min(100.0, float(duty)))
        state = (forward, round(duty))
        if state == getattr(self, "_last", None):
            return  # unchanged: don't restart the PWM every loop
        self._last = state
        lg.gpio_write(h, self.in1, 1 if forward else 0)
        lg.gpio_write(h, self.in2, 0 if forward else 1)
        if getattr(self, "no_pwm", False):
            lg.gpio_write(h, self.ena, 1 if duty > 0 else 0)
            return
        try:
            # Never use frequency 0: some lgpio versions reject it ("bad PWM micros").
            lg.tx_pwm(h, self.ena, self.PWM_HZ, duty)
        except Exception as exc:
            log.warning("PWM on ENA failed (%s) — using plain on/off, no speed control", exc)
            self.no_pwm = True
            lg.gpio_write(h, self.ena, 1 if duty > 0 else 0)

    def stop(self):
        lg, h = self.lg, self.h
        self._last = None
        lg.gpio_write(h, self.in1, 0)
        lg.gpio_write(h, self.in2, 0)
        if not getattr(self, "no_pwm", False):
            try:
                lg.tx_pwm(h, self.ena, self.PWM_HZ, 0)  # 0% duty = ENA held low
                return
            except Exception:
                self.no_pwm = True
        lg.gpio_write(h, self.ena, 0)

    def close(self):
        try:
            self.stop()
            for pin in (self.ena, self.in1, self.in2):
                self.lg.gpio_free(self.h, pin)
            self.lg.gpiochip_close(self.h)
        except Exception:
            pass


class _GpiozeroMotorOut:
    name = "gpiozero"

    def __init__(self, ena, in1, in2):
        from gpiozero import Motor as GZMotor
        self.dev = GZMotor(forward=in1, backward=in2, enable=ena, pwm=True)

    def drive(self, forward, duty):
        speed = max(0.0, min(1.0, duty / 100))
        (self.dev.forward if forward else self.dev.backward)(speed)

    def stop(self):
        self.dev.stop()

    def close(self):
        self.dev.close()


class _SimMotorOut:
    name = "sim"

    def drive(self, forward, duty):
        pass

    def stop(self):
        pass

    def close(self):
        pass


class TrayMotor:
    def __init__(self, args):
        self.args = args
        self.enabled = bool(args.motor) or (args.sim and bool(args.motor))
        self.out, self.error, self.running = None, None, False
        self.runs = 0
        if not self.enabled:
            return
        if args.sim:
            self.out = _SimMotorOut()
        else:
            errs = []
            for maker in (lambda: _LgpioMotorOut(args.motor_ena, args.motor_in1, args.motor_in2),
                          lambda: _GpiozeroMotorOut(args.motor_ena, args.motor_in1, args.motor_in2)):
                try:
                    self.out = maker()
                    break
                except Exception as exc:
                    errs.append(str(exc))
            if not self.out:
                self.error = " | ".join(errs)
                log.error("MOTOR NOT WORKING (ENA GPIO%d, IN1 GPIO%d, IN2 GPIO%d): %s",
                          args.motor_ena, args.motor_in1, args.motor_in2, self.error)
                return
        self.out.stop()
        log.info("Motor via %s: ENA GPIO%d, IN1 GPIO%d, IN2 GPIO%d — runs %ss at %s%% %s after detection",
                 self.out.name, args.motor_ena, args.motor_in1, args.motor_in2, args.motor_seconds,
                 args.motor_speed, "backward" if args.motor_reverse else "forward")

    def run(self, seconds, on_tick=None, stop_event=None):
        """Soft-start ramp, run, stop. Blocks for `seconds`. Always leaves the motor stopped."""
        if not self.out:
            return False
        a = self.args
        forward = not a.motor_reverse
        self.running = True
        self.runs += 1
        log.info("Motor: ON for %.1f s", seconds)
        t0 = time.monotonic()
        last_tick = None
        try:
            while True:
                t = time.monotonic() - t0
                if t >= seconds or (stop_event is not None and stop_event.is_set()):
                    break
                ramp = 1.0 if a.motor_ramp <= 0 else min(1.0, t / a.motor_ramp)
                self.out.drive(forward, a.motor_speed * ramp)
                left = int(seconds - t + 0.999)
                if on_tick and left != last_tick:
                    on_tick(left)
                    last_tick = left
                time.sleep(0.05)
        finally:
            self.out.stop()
            self.running = False
            log.info("Motor: OFF")
        return True

    def info(self):
        if not self.enabled:
            return None
        return {"running": self.running, "error": self.error, "runs": self.runs,
                "backend": self.out.name if self.out else None}

    def shutdown(self):
        if self.out:
            self.out.stop()
            self.out.close()


# =====================================================================
#  Buzzer (optional)
# =====================================================================
class Buzzer:
    PATTERNS = {"detect": [(0.08, 0.05)], "capture": [(0.06, 0.08), (0.06, 0.0)],
                "done": [(0.35, 0.0)], "error": [(0.12, 0.08)] * 3}

    def __init__(self, pin):
        self.dev = None
        if pin is None:
            return
        try:
            from gpiozero import Buzzer as GZBuzzer
            self.dev = GZBuzzer(pin)
            log.info("Buzzer on GPIO%d", pin)
        except Exception as exc:
            log.warning("Buzzer not available: %s", exc)

    def play(self, name):
        if not self.dev:
            return

        def run():
            for on, off in self.PATTERNS.get(name, []):
                self.dev.on()
                time.sleep(on)
                self.dev.off()
                time.sleep(off)
        threading.Thread(target=run, daemon=True).start()

    def close(self):
        if self.dev:
            self.dev.close()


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

    servo_info = staticmethod(lambda: None)
    motor_info = staticmethod(lambda: None)

    def set_state(self, state, **extra):
        self.state = {"state": state, "ts": time.time(), **extra}
        sv = self.servo_info()
        if sv:
            self.state["servo"] = sv
        mi = self.motor_info()
        if mi:
            self.state["motor"] = mi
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
#  Student roster: each detection uses the next student, then starts over
# =====================================================================
class Roster:
    def __init__(self, path, state_path, fallback):
        self.path, self.state_path = Path(path).expanduser(), Path(state_path)
        self.students, self.index, self.error = [], 0, None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for row in data if isinstance(data, list) else []:
                name = str(row.get("name") or row.get("student_name") or "").strip()[:40]
                sid = str(row.get("id") or row.get("student_id") or "").strip()[:20]
                if name:
                    self.students.append({"student_name": name, "student_id": sid})
        except FileNotFoundError:
            pass
        except Exception as exc:
            self.error = f"{self.path.name}: {exc}"
            log.error("Could not read the student list %s: %s", self.path, exc)
        if not self.students:
            self.students = [fallback]
        try:
            self.index = int(json.loads(self.state_path.read_text()).get("index", 0)) % len(self.students)
        except Exception:
            self.index = 0
        log.info("Student list: %d student(s) from %s — next is #%d %s", len(self.students),
                 self.path.name if self.path.exists() else "--student-name", self.index + 1, self.current["student_name"])

    @property
    def current(self):
        return self.students[self.index]

    def _save(self):
        try:
            self.state_path.write_text(json.dumps({"index": self.index}))
        except OSError as exc:
            log.warning("Could not save roster position: %s", exc)

    def advance(self, step=1):
        self.index = (self.index + step) % len(self.students)
        if step > 0 and self.index == 0:
            log.info("Student list finished — starting over from #1")
        self._save()

    def goto(self, index):
        self.index = int(index) % len(self.students)
        self._save()

    def info(self):
        return {"position": self.index + 1, "total": len(self.students), "next": self.current,
                "students": self.students, "error": self.error}


# =====================================================================
#  Station logic
# =====================================================================
RESULT_FIELDS = ["finished_at", "capture_id", "student_name", "student_id", "ok", "coverage_pct", "ci95_low",
                 "ci95_high", "region_count", "fill_status", "items", "est_mass_g", "error"]


class Station:
    def __init__(self, args):
        self.args = args
        self.hub = Hub()
        self.lcd = make_lcd(args)
        self.lcd.show(["FoodNova", "Starting..."])
        self.buzzer = Buzzer(None if args.sim else args.buzzer_pin)
        self.servo = ServoGate(args)
        self.motor = TrayMotor(args)
        self.hub.servo_info = self.servo.info
        self.hub.motor_info = self.motor.info
        self.manual = threading.Event()
        self.ir_event = threading.Event()
        self.busy = threading.Event()
        self.stopping = threading.Event()
        self.armed = False
        self.clear_since = time.monotonic()
        self.override = None  # one-off student set from the web app
        self.stats = {"cycles": 0, "ok": 0, "failed": 0, "ir_triggers": 0, "manual_triggers": 0}
        self.last_capture = None

        self.lcd.show(["Calibrating", "Keep sensor clear"])
        self.sensor = make_sensor(args, self._on_sensor)
        self.armed = not self.sensor.state
        self.sensor.start()
        if isinstance(self.sensor, NoSensor):
            threading.Thread(target=self._retry_sensor, name="sensor-retry", daemon=True).start()
        self.camera = make_camera(args)
        self.captures = Path(args.captures_dir).expanduser().resolve()
        self.captures.mkdir(parents=True, exist_ok=True)
        self.results_csv = self.captures / "results.csv"
        self.roster = Roster(args.students, self.captures / "roster_state.json",
                             {"student_name": args.student_name, "student_id": args.student_id})

    def _retry_sensor(self):
        """The sensor failed at start-up: try again every 5 s instead of giving up (loose wire fixed, etc.)."""
        attempt = 0
        while not self.stopping.is_set() and isinstance(self.sensor, NoSensor):
            self.stopping.wait(5)
            if self.stopping.is_set() or self.busy.is_set():
                continue
            attempt += 1
            log.info("Retrying the %s sensor (attempt %d)…", self.args.sensor, attempt)
            s = make_sensor(self.args, self._on_sensor)
            if isinstance(s, NoSensor):
                self.sensor.error = f"{s.error} (retry {attempt})"
                self.hub.broadcast("sensor", self.sensor.info())
                continue
            self.sensor = s
            self.armed = not s.state
            s.start()
            log.info("Sensor is working now.")
            self.hub.broadcast("sensor", s.info())

    # ---- sensor callback (runs in the IR thread) --------------------------
    def _on_sensor(self, active):
        self.hub.broadcast("sensor", self.sensor.info())
        if active:
            if self.armed and not self.busy.is_set():
                self.armed = False
                self.ir_event.set()
        else:
            self.clear_since = time.monotonic()

    # ---- LCD screens ------------------------------------------------------
    def _student_lines(self):
        n, i = self.student["student_name"], self.student["student_id"]
        if self.lcd.rows >= 4:
            return [f"Student- {n}", f"detected  ID- {i}"]
        return ["Student detected", f"{n}  ID- {i}"]

    def screen_idle(self):
        blocked_wait = not self.armed and self.sensor.state
        no_ir = isinstance(self.sensor, NoSensor)
        line2 = "Clear the sensor" if blocked_wait else ("Sensor error" if no_ir else "Waiting student")
        # The next student is never shown in advance: the name only appears when someone arrives
        if self.lcd.rows >= 4:
            self.lcd.show(["FoodNova Ready", line2, "",
                           "App: " + ("online" if self.hub.count() else "offline")])
        else:
            self.lcd.show(["FoodNova Ready", line2])

    def screen_countdown(self, s):
        if self.lcd.rows >= 4:
            self.lcd.show(self._student_lines() + ["Please enter the", f"plate.  Photo in {s}s"])
        else:
            self.lcd.show(["Please enter the", f"plate...  {s}s"])

    @property
    def student(self):
        if self.override:
            return self.override
        roster = getattr(self, "roster", None)
        return roster.current if roster else {"student_name": self.args.student_name, "student_id": self.args.student_id}

    def _student_event(self):
        self.hub.broadcast("student", {**self.student, "override": bool(self.override), "roster": self.roster.info()})
        if not self.busy.is_set():
            self.screen_idle()

    def set_student(self, name, sid):
        """One-off student for the NEXT detection only; the list continues afterwards."""
        name, sid = str(name or "").strip()[:40], str(sid or "").strip()[:20]
        if not name:
            raise ValueError("student name missing")
        self.override = {"student_name": name, "student_id": sid}
        log.info("Next detection (one-off): %s (ID %s)", name, sid)
        self._student_event()

    def roster_action(self, action, index=None):
        if self.busy.is_set():
            raise ValueError("station busy — wait for the current cycle")
        self.override = None
        if action == "next":
            self.roster.advance(1)
        elif action == "prev":
            self.roster.advance(-1)
        elif action in ("reset", "first"):
            self.roster.goto(0)
        elif action == "goto" and index is not None:
            self.roster.goto(int(index) - 1)
        elif action != "list":
            raise ValueError("unknown action")
        log.info("Next student: #%d %s", self.roster.index + 1, self.student["student_name"])
        self._student_event()

    def _finish_student(self):
        """Called after every detection: move to the next student in the list."""
        if self.override:
            self.override = None
        else:
            self.roster.advance(1)
        log.info("Next student: #%d/%d %s (ID %s)", self.roster.index + 1, len(self.roster.students),
                 self.student["student_name"], self.student["student_id"])
        self._student_event()

    # ---- one full cycle ---------------------------------------------------
    def run_cycle(self):
        a = self.args
        cap_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        student = dict(self.student)
        self.stats["cycles"] += 1

        self.buzzer.play("detect")
        self.servo.open()
        self.hub.set_state("student_detected", **student)
        self.lcd.show(self._student_lines())
        self._sleep(a.student_seconds)

        for s in range(a.countdown, 0, -1):
            self.hub.set_state("countdown", seconds=s, **student)
            self.screen_countdown(s)
            self._sleep(1)

        self.hub.set_state("capturing", **student)
        self.lcd.show(["Capturing photo", "Hold still..."])
        path = self.captures / f"{cap_id}.jpg"
        self.camera.capture(path)
        self.buzzer.play("capture")
        self.servo.close()
        self.last_capture = cap_id
        log.info("Photo saved: %s (%d KB)", path, path.stat().st_size // 1024)
        self._prune_captures()

        msg = {"capture_id": cap_id, "image_url": f"/captures/{cap_id}.jpg",
               "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **student}
        if not self.hub.send_primary("capture", msg):
            log.warning("No web app connected — photo saved but not analysed")
            self.hub.set_state("error", error="Web app offline", **student)
            self.lcd.show(["Web app offline", "Photo saved"])
            self._log_result({"capture_id": cap_id, "ok": False, "error": "Web app offline", **student})
            self.buzzer.play("error")
            self.stats["failed"] += 1
            self._motor_phase("Web app offline", False, **student)
            return
        self.hub.set_state("detecting", capture_id=cap_id, **student)

        deadline = time.monotonic() + a.result_timeout
        result, dots = None, 0
        while time.monotonic() < deadline and not self.stopping.is_set():
            dots = dots % 3 + 1
            self.lcd.show(["Detecting food" + "." * dots, "Please wait"] + [""] * max(0, self.lcd.rows - 2))
            result = self.hub.wait_result(cap_id, timeout=1.0)
            if result is not None:
                break

        if result is None:
            result = {"ok": False, "error": "No result (timeout)"}
        result = {**result, "capture_id": cap_id, **student}
        self._log_result(result)

        if result.get("ok"):
            self.stats["ok"] += 1
            cov = result.get("coverage_pct")
            n = int(result.get("region_count") or 0)
            cov_txt = f"{float(cov):.1f}%" if isinstance(cov, (int, float)) else "--"
            lo, hi = result.get("ci95_low"), result.get("ci95_high")
            half = (float(hi) - float(lo)) / 2 if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) else None
            row2 = f"{n} items" + (f" +/-{half:.1f}%" if half is not None else " found")
            lines = [f"Food left {cov_txt}", row2]
            if self.lcd.rows >= 4:
                mass = result.get("est_mass_g")
                lines += [str(result.get("fill_status") or ""),
                          f"~{float(mass):.0f} g left (model)" if isinstance(mass, (int, float)) else ", ".join(result.get("items") or [])]
            self.hub.set_state("result", capture_id=cap_id, coverage_pct=cov, region_count=n,
                               ci95_low=lo, ci95_high=hi, **student)
            self.lcd.show(lines)
            self.buzzer.play("done")
            ci_txt = f"{float(lo):.1f}–{float(hi):.1f}%" if half is not None else "n/a"
            log.info("Result: %s left (95%% CI %s), %s regions (%s)", cov_txt, ci_txt, n, ", ".join(result.get("items") or []))
        else:
            self.stats["failed"] += 1
            err = str(result.get("error") or "Unknown error")
            self.hub.set_state("error", error=err, **student)
            self.lcd.show(["Detection failed", err])
            self.buzzer.play("error")
            log.warning("Detection failed: %s", err)
        self._motor_phase(f"Food left {cov_txt}" if result.get("ok") else "Detection failed", bool(result.get("ok")), **student)

    def _motor_phase(self, top_line, ok, **student):
        """After the result: show it briefly, run the tray motor, stop. Then the station is ready again."""
        a = self.args
        if not self.motor.out or (a.motor_when == "success" and not ok):
            self._sleep(a.result_seconds)
            return
        self._sleep(a.motor_delay)
        if self.stopping.is_set():
            return

        def tick(left):
            self.hub.set_state("motor", seconds=left, **student)
            self.lcd.show([top_line, f"Tray moving {left}s"] + [""] * max(0, self.lcd.rows - 2))
        self.motor.run(a.motor_seconds, on_tick=tick, stop_event=self.stopping)
        self.lcd.show([top_line, "Done - next!"] + [""] * max(0, self.lcd.rows - 2))
        self._sleep(max(0.0, a.result_seconds - a.motor_delay - a.motor_seconds))

    # ---- helpers ----------------------------------------------------------
    def _sleep(self, s):
        self.stopping.wait(s)

    def _log_result(self, r):
        import csv
        new = not self.results_csv.exists()
        try:
            with self.results_csv.open("a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=RESULT_FIELDS, extrasaction="ignore")
                if new:
                    w.writeheader()
                row = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()}
                row["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                if isinstance(row.get("items"), list):
                    row["items"] = "; ".join(map(str, row["items"]))
                w.writerow(row)
        except OSError as exc:
            log.warning("Could not write results.csv: %s", exc)

    def _prune_captures(self):
        files = sorted(self.captures.glob("*.jpg"))
        for f in files[: max(0, len(files) - self.args.keep)]:
            try:
                f.unlink()
            except OSError:
                pass

    def _wait_trigger(self):
        last_idle = 0.0
        while not self.stopping.is_set():
            if self.manual.is_set():
                self.manual.clear()
                self.stats["manual_triggers"] += 1
                return "manual"
            if self.ir_event.is_set():
                self.ir_event.clear()
                self.stats["ir_triggers"] += 1
                return "ir"
            now = time.monotonic()
            # Re-arm once the sensor has been clear for 1 s, so one student = one cycle
            if not self.armed and not self.sensor.state and now - self.clear_since >= 1.0:
                self.armed = True
                log.info("IR armed — waiting for next student")
            if now - last_idle > 1.0:
                self.screen_idle()
                if self.hub.count():
                    self.hub.broadcast("sensor", self.sensor.info())  # live distance / pin level in the web app
                last_idle = now
            time.sleep(0.05)
        return None

    def loop(self):
        self.hub.set_state("idle")
        self.screen_idle()
        if isinstance(self.sensor, NoSensor):
            log.error("Running WITHOUT the IR sensor — use the web app's Test trigger. Run --test-ir to diagnose.")
        log.info("Station ready. %s", "Press Enter, use Test trigger, or POST /api/sim-ir to simulate the sensor."
                 if self.args.sim else "Waiting for the IR sensor…")
        while not self.stopping.is_set():
            how = self._wait_trigger()
            if how is None:
                break
            log.info("Triggered by %s", how)
            self.busy.set()
            self.ir_event.clear()
            try:
                self.run_cycle()
            except Exception as exc:
                log.exception("Cycle failed")
                self.stats["failed"] += 1
                self.hub.set_state("error", error=str(exc))
                self.lcd.show(["Error", str(exc)])
                self.buzzer.play("error")
                self._sleep(5)
            finally:
                self.servo.close()  # always close, even if the cycle failed
                if self.motor.out:
                    self.motor.out.stop()  # never leave the motor running
                self._finish_student()
                self.armed = False  # wait for the sensor to be clear before the next student
                self.ir_event.clear()
                self.busy.clear()
            self._sleep(self.args.cooldown)
            self.hub.set_state("idle")
            self.screen_idle()

    def status(self):
        return {"station": "FoodNova Pi Station", "version": VERSION, "state": self.hub.state,
                "clients": self.hub.count(), "busy": self.busy.is_set(), "armed": self.armed,
                "last_capture": self.last_capture, **self.student, "sensor": self.sensor.info(),
                "stats": self.stats, "servo": self.servo.info(), "motor": self.motor.info(), "roster": self.roster.info(),
                "override": bool(self.override), "sim": self.args.sim}

    def close(self):
        self.stopping.set()
        self.lcd.close(["FoodNova", "Station stopped"])
        self.sensor.close()
        self.camera.close()
        self.buzzer.close()
        self.servo.shutdown()
        self.motor.shutdown()


# =====================================================================
#  HTTP server
# =====================================================================
CAPTURE_RE = re.compile(r"^/captures/([\w-]+\.jpg)$")


def make_handler(station: Station, web_dir: Path):
    hub = station.hub

    class Handler(BaseHTTPRequestHandler):
        server_version = f"FoodNovaStation/{VERSION}"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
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
                return self._json(200, station.status())
            if path == "/api/roster":
                return self._json(200, station.roster.info())
            if path == "/api/sensor":
                return self._json(200, station.sensor.info())
            if path == "/api/results.csv":
                f = station.results_csv
                return self._file(f, "text/csv") if f.is_file() else self._json(404, {"error": "no results yet"})
            m = CAPTURE_RE.match(path)
            if m:
                f = station.captures / m.group(1)
                return self._file(f, "image/jpeg") if f.is_file() else self._json(404, {"error": "not found"})
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (web_dir / rel).resolve()
            if (web_dir in target.parents or target == web_dir) and target.is_file() and target.suffix in (".html", ".md", ".css", ".js", ".png", ".svg", ".ico", ".json", ".txt"):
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
            if path == "/api/roster":
                try:
                    station.roster_action(str(data.get("action") or "list"), data.get("index"))
                except (ValueError, TypeError) as exc:
                    return self._json(409, {"error": str(exc)})
                return self._json(200, {"ok": True, **station.roster.info()})
            if path == "/api/student":
                try:
                    station.set_student(data.get("student_name"), data.get("student_id"))
                except ValueError as exc:
                    return self._json(400, {"error": str(exc)})
                return self._json(200, {"ok": True, **station.student})
            if path == "/api/sim-ir" and station.args.sim and isinstance(getattr(station.sensor, "reader", None), (SimReader, SimUltrasonic)):
                r = station.sensor.reader
                if "blocked" in data:
                    r.blocked = bool(data["blocked"])
                if "noise" in data:
                    r.noise = max(0.0, min(0.5, float(data["noise"])))
                return self._json(200, {"ok": True, "blocked": r.blocked, "noise": r.noise})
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
                self._sse("hello", {"station": "FoodNova Pi Station", "version": VERSION, **station.student,
                                    "roster": station.roster.info(), "sim": station.args.sim})
                self._sse("state", hub.state)
                self._sse("sensor", station.sensor.info())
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
#  Diagnostics:  --test-ir   and   --selftest
# =====================================================================
def run_ir_test(args):
    """Live view of the IR pin so you can see exactly what the Pi receives."""
    lcd = make_lcd(args)
    lcd.show(["IR test", "Keep clear 2s.."])
    try:
        reader = open_ir_reader(args)
    except Exception as exc:
        print("\nFAIL: the Pi could not read the IR pin at all.\n ", exc)
        print("  -> check python3-lgpio is installed (sudo apt install -y python3-lgpio python3-gpiozero)")
        print("  -> check nothing else (another station.py / service) is using GPIO%d" % args.ir_pin)
        lcd.close(["IR test FAIL", "No GPIO access"])
        return 1
    s = IRSensor(reader, args.ir_polarity, args.ir_rate, args.ir_alpha, args.ir_on, args.ir_off)
    print(f"\nReading GPIO{args.ir_pin} with {reader.name}. Keep the sensor CLEAR for 2 s…")
    cal = s.calibrate(2.0)
    print(f"Idle level: {'HIGH' if cal['idle_level'] else 'LOW'}  ->  sensor counts as BLOCKED when pin is "
          f"{'HIGH' if s.active_level else 'LOW'} ({s.polarity_source}).")
    if cal["flips"] > cal["samples"] * 0.15:
        print("WARNING: the pin keeps flipping while idle -> loose wire, floating input, or screw too sensitive.")
    print("\nNow wave your hand in front of the sensor. Ctrl+C to stop.\n")
    print(" raw  filtered(EWMA)            state")
    lows = highs = 0
    try:
        last_print = 0.0
        while True:
            raw = reader.read()
            highs += raw
            lows += 1 - raw
            changed = s.step(raw)
            now = time.monotonic()
            if changed or now - last_print > 0.25:
                bar = "#" * int(s.ewma * 20)
                state = "BLOCKED <-- detected" if s.state else "clear"
                print(f"  {'HI' if raw else 'lo'}   {s.ewma:4.2f} |{bar:<20}|  {state}")
                lcd.show([f"IR raw:{'HI' if raw else 'lo'} s:{s.ewma:.2f}", "DETECTED" if s.state else "clear"])
                last_print = now
            time.sleep(1 / args.ir_rate)
    except KeyboardInterrupt:
        pass
    print(f"\nSummary: {s.changes} state changes. Pin was HIGH {highs} / LOW {lows} samples.")
    if s.changes == 0:
        print("No detection seen. If 'raw' never changed: wiring/power/screw (see README 'IR sensor not working').")
        print("If 'raw' changed but state didn't: the movement was too short — try --ir-alpha 0.6")
    reader.close()
    lcd.close(["IR test done", f"{s.changes} changes"])
    return 0


def run_ultrasonic_test(args):
    lcd = make_lcd(args)
    lcd.show(["Ultrasonic test", "Keep area clear"])
    print(f"\nHC-SR04 on Trig GPIO{args.us_trig} (pin {BCM_TO_PIN.get(args.us_trig, '?')}), "
          f"Echo GPIO{args.us_echo} (pin {BCM_TO_PIN.get(args.us_echo, '?')}).")
    try:
        reader = open_ultrasonic(args)
    except Exception as exc:
        print("\nFAIL:", exc)
        print("  -> VCC on 3.3V (pin 1) without resistors, GND (pin 20), Trig -> pin 29, Echo -> pin 31")
        print("     (VCC on 5V only with a divider: Echo -> 1k -> pin 31, 2k from pin 31 to GND)")
        print("  -> swap Trig and Echo if unsure; make sure nothing else uses these pins")
        lcd.close(["Ultrasonic FAIL", "No echo"])
        return 1
    s = UltrasonicSensor(reader, args.us_rate, args.us_threshold)
    print("Measuring the empty scene for 2 s…")
    s.calibrate(2.0)
    print(f"Empty scene {s.background:.1f} cm -> DETECTED below {s.on_cm:.1f} cm, clear above {s.off_cm:.1f} cm")
    print("\nNow put your hand in front of the sensor. Ctrl+C to stop.\n")
    print("  raw cm   median cm                          state")
    try:
        last = 0.0
        while True:
            d = reader.read_cm()
            changed = s.step(d)
            now = time.monotonic()
            if changed or now - last > 0.3:
                med = s.median or 0
                bar = "#" * int(min(med, 100) / 100 * 30)
                print(f"  {('%6.1f' % d) if d is not None else '  ----'}   {med:7.1f} |{bar:<30}| {'DETECTED' if s.state else 'clear'}")
                lcd.show([f"Dist {med:5.1f} cm", "DETECTED" if s.state else "clear"])
                last = now
            time.sleep(1 / args.us_rate)
    except KeyboardInterrupt:
        pass
    print(f"\nSummary: {s.changes} state changes, {s.timeouts} missed echoes.")
    reader.close()
    lcd.close(["Ultrasonic done", f"{s.changes} changes"])
    return 0


BCM_TO_PIN = {2: 3, 3: 5, 4: 7, 17: 11, 27: 13, 22: 15, 10: 19, 9: 21, 11: 23, 5: 29, 6: 31, 13: 33, 19: 35, 26: 37,
              14: 8, 15: 10, 18: 12, 23: 16, 24: 18, 25: 22, 8: 24, 7: 26, 12: 32, 16: 36, 20: 38, 21: 40}


def run_motor_test(args):
    args.motor = True
    print(f"\nMotor test: ENA GPIO{args.motor_ena} (pin {BCM_TO_PIN.get(args.motor_ena, '?')}), "
          f"IN1 GPIO{args.motor_in1} (pin {BCM_TO_PIN.get(args.motor_in1, '?')}), "
          f"IN2 GPIO{args.motor_in2} (pin {BCM_TO_PIN.get(args.motor_in2, '?')}). Ctrl+C stops it at once.")
    m = TrayMotor(args)
    if not m.out:
        print("FAIL:", m.error)
        print("  -> check: battery red -> L298N 12V, black -> L298N GND, L298N GND -> Pi pin 39")
        print("  -> ENA jumper removed and ENA -> pin 33, IN1 -> pin 36, IN2 -> pin 37")
        return 1
    try:
        print("  forward 2 s");  m.run(2.0)
        time.sleep(1)
        args.motor_reverse = not args.motor_reverse
        print("  backward 2 s"); m.run(2.0)
        args.motor_reverse = not args.motor_reverse
        time.sleep(0.5)
        print(f"  the real cycle: {args.motor_seconds:g} s at {args.motor_speed:g}%"); m.run(args.motor_seconds)
    except KeyboardInterrupt:
        pass
    m.shutdown()
    print("Done. If 'forward' turned the wrong way, swap the two motor wires or use --motor-reverse.")
    return 0


def run_servo_test(args):
    if args.servo_pin is None and not args.sim:
        args.servo_pin = 12
    print(f"\nServo test on GPIO{args.servo_pin} (pin {BCM_TO_PIN.get(args.servo_pin, '?')}): "
          f"{args.servo_closed}° <-> {args.servo_open}°, 3 times. Ctrl+C to stop.")
    sv = ServoGate(args)
    if not sv.out:
        print("FAIL:", sv.error)
        print("  -> orange/yellow wire -> pin 32, red -> pin 4 (5V), brown -> pin 34 (GND)")
        print("  -> check the pin is free:  gpioinfo | grep '\"GPIO12\"'")
        return 1
    try:
        for i in range(3):
            print(f"  {i + 1}: open");  sv.open(wait=True);  time.sleep(0.8)
            print(f"  {i + 1}: close"); sv.close(wait=True); time.sleep(0.8)
        print("\nSweep 0..180 in 45° steps (find your angles):")
        for deg in (0, 45, 90, 135, 180, 0):
            print(f"  {deg}° = {sv._us(deg):.0f} µs"); sv.move(deg, wait=True); time.sleep(0.7)
    except KeyboardInterrupt:
        pass
    sv.shutdown()
    print("Done. Set your angles with --servo-open / --servo-closed.")
    return 0


def run_selftest(args):
    print("\n=== FoodNova self-test ===")
    results = {}
    lcd = make_lcd(args)
    lcd.show(["Self-test", "0123456789ABCDEF"])
    results["lcd"] = "console only" if isinstance(lcd, ConsoleLCD) else "OK (check the screen shows text)"
    try:
        if args.sensor == "ultrasonic":
            reader = open_ultrasonic(args)
            s = UltrasonicSensor(reader, args.us_rate, args.us_threshold)
            cal = s.calibrate(2.0)
            results["sensor"] = f"OK ultrasonic via {reader.name}: empty scene {cal['background_cm']} cm, detects below {cal['on_cm']} cm"
        else:
            reader = open_ir_reader(args)
            s = IRSensor(reader, args.ir_polarity, args.ir_rate, args.ir_alpha, args.ir_on, args.ir_off)
            cal = s.calibrate(2.0)
            results["sensor"] = f"OK IR via {reader.name}: idle {'HIGH' if cal['idle_level'] else 'LOW'}, {cal['flips']} flips in {cal['samples']} samples"
        reader.close()
    except Exception as exc:
        results["sensor"] = f"FAIL: {exc}"
    try:
        cam = make_camera(args)
        out = Path(args.captures_dir).expanduser()
        out.mkdir(parents=True, exist_ok=True)
        p = out / "selftest.jpg"
        cam.capture(p)
        cam.close()
        results["camera"] = f"OK: {p} ({p.stat().st_size // 1024} KB)"
    except Exception as exc:
        results["camera"] = f"FAIL: {exc}"
    for k, v in results.items():
        print(f"  {k:7s} {v}")
    ok = all(not v.startswith("FAIL") for v in results.values())
    lcd.close(["Self-test " + ("PASS" if ok else "FAIL"), " ".join(k for k, v in results.items() if v.startswith("FAIL")) or "all OK"])
    return 0 if ok else 1


# =====================================================================
#  Main
# =====================================================================
VERSION = "2.6.1"


def parse_args():
    p = argparse.ArgumentParser(description="FoodNova Pi Station: IR sensor + LCD + camera -> FoodNova web app")
    p.add_argument("--test-ir", action="store_true", help="live IR sensor diagnostic, then exit")
    p.add_argument("--test-ultrasonic", action="store_true", help="live ultrasonic distance diagnostic, then exit")
    p.add_argument("--test-servo", action="store_true", help="move the servo open/closed 3 times, then exit")
    p.add_argument("--test-motor", action="store_true", help="run the motor forward, backward, then one real cycle")
    p.add_argument("--sensor", choices=["ir", "ultrasonic"], default="ir", help="which presence sensor is connected")
    p.add_argument("--selftest", action="store_true", help="test LCD, IR and camera once, then exit")
    g = p.add_argument_group("student")
    g.add_argument("--student-name", default="Kush Kumawat")
    g.add_argument("--student-id", default="0248")
    g.add_argument("--students", default=str(HERE / "students.json"),
                   help="JSON list of students used in turn, one per detection (default students.json)")
    g = p.add_argument_group("timing")
    g.add_argument("--student-seconds", type=float, default=3.5)
    g.add_argument("--countdown", type=int, default=5)
    g.add_argument("--result-seconds", type=float, default=8)
    g.add_argument("--result-timeout", type=float, default=150)
    g.add_argument("--cooldown", type=float, default=2)
    g = p.add_argument_group("IR sensor")
    g.add_argument("--ir-pin", type=int, default=17, help="BCM GPIO number (GPIO17 = physical pin 11)")
    g.add_argument("--ir-polarity", choices=["auto", "low", "high"], default="auto",
                   help="auto = learn from the idle level at start-up (default); low = FC-51 style; high = PIR style")
    g.add_argument("--ir-active-high", dest="ir_polarity", action="store_const", const="high", help=argparse.SUPPRESS)
    g.add_argument("--ir-pull", choices=PULL_CHOICES, default="up", help="internal pull resistor")
    g.add_argument("--ir-backend", choices=["auto", "gpiozero", "lgpio", "pinctrl"], default="auto")
    g.add_argument("--ir-rate", type=float, default=20, help="samples per second")
    g.add_argument("--ir-alpha", type=float, default=0.35, help="EWMA smoothing factor (0..1, higher = faster)")
    g.add_argument("--ir-on", type=float, default=0.7, help="filtered level that counts as BLOCKED")
    g.add_argument("--ir-off", type=float, default=0.3, help="filtered level that counts as CLEAR again")
    g.add_argument("--ir-calibrate", type=float, default=2.0, help="seconds to learn the idle level at start-up")
    g.add_argument("--buzzer-pin", type=int, default=None, help="optional active buzzer GPIO (e.g. 18 = pin 12)")
    g = p.add_argument_group("DC motor via L298N")
    g.add_argument("--motor", action="store_true", help="enable the tray motor (runs after each detection)")
    g.add_argument("--motor-ena", type=int, default=13, help="L298N ENA GPIO (default GPIO13 = pin 33)")
    g.add_argument("--motor-in1", type=int, default=16, help="L298N IN1 GPIO (default GPIO16 = pin 36)")
    g.add_argument("--motor-in2", type=int, default=26, help="L298N IN2 GPIO (default GPIO26 = pin 37)")
    g.add_argument("--motor-seconds", type=float, default=5, help="how long the motor runs")
    g.add_argument("--motor-speed", type=float, default=100, help="speed in %% (PWM duty on ENA)")
    g.add_argument("--motor-ramp", type=float, default=0.4, help="soft-start time in seconds (0 = off)")
    g.add_argument("--motor-delay", type=float, default=2, help="seconds to show the result before the motor starts")
    g.add_argument("--motor-reverse", action="store_true", help="run the other way")
    g.add_argument("--motor-when", choices=["always", "success"], default="always",
                   help="always = after every photo; success = only when detection worked")
    g = p.add_argument_group("servo (SG90 / MG90S)")
    g.add_argument("--servo-pin", type=int, default=None, help="servo signal GPIO, e.g. 12 = pin 32 (off if not set)")
    g.add_argument("--servo-open", type=float, default=90, help="angle when a student is detected")
    g.add_argument("--servo-closed", type=float, default=0, help="angle after the photo / at rest")
    g.add_argument("--servo-speed", type=float, default=180, help="degrees per second")
    g.add_argument("--servo-min-us", type=float, default=500, help="pulse width at 0° (µs)")
    g.add_argument("--servo-max-us", type=float, default=2400, help="pulse width at 180° (µs)")
    g.add_argument("--servo-hold", action="store_true", help="keep sending pulses (holds against force, but may jitter)")
    g = p.add_argument_group("ultrasonic sensor (--sensor ultrasonic)")
    g.add_argument("--us-trig", type=int, default=5, help="Trig GPIO (default GPIO5 = pin 29)")
    g.add_argument("--us-echo", type=int, default=6, help="Echo GPIO (default GPIO6 = pin 31; voltage divider if VCC is 5V)")
    g.add_argument("--us-threshold", type=float, default=None, help="detect below this many cm (default: auto, 60%% of the empty scene, max 35 cm)")
    g.add_argument("--us-rate", type=float, default=10, help="readings per second")
    g.add_argument("--us-backend", choices=["auto", "lgpio", "gpiozero"], default="auto")
    g.add_argument("--temp-c", type=float, default=30, help="air temperature for the speed of sound")
    g = p.add_argument_group("LCD")
    g.add_argument("--lcd", choices=["i2c", "console"], default="i2c")
    g.add_argument("--lcd-address", type=lambda s: int(s, 0), default=0x27)
    g.add_argument("--lcd-cols", type=int, default=16)
    g.add_argument("--lcd-rows", type=int, default=2)
    g.add_argument("--lcd-expander", default="PCF8574")
    g.add_argument("--i2c-bus", type=int, default=1)
    g = p.add_argument_group("camera")
    g.add_argument("--camera", choices=["auto", "picamera2", "usb"], default="auto")
    g.add_argument("--usb-index", type=int, default=0)
    g.add_argument("--max-side", type=int, default=2048)
    g.add_argument("--hflip", action="store_true")
    g.add_argument("--vflip", action="store_true")
    g = p.add_argument_group("server")
    g.add_argument("--host", default="0.0.0.0")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--web-dir", default=str(HERE))
    g.add_argument("--captures-dir", default=str(HERE / "captures"))
    g.add_argument("--keep", type=int, default=300)
    g = p.add_argument_group("testing")
    g.add_argument("--sim", action="store_true", help="no hardware: simulated IR, console LCD, sample photo")
    g.add_argument("--sim-image")
    g.add_argument("--sim-ir-idle-low", action="store_true", help="simulate an active-HIGH (PIR-style) sensor")
    g.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    if not (0 < a.ir_alpha <= 1) or not (0 <= a.ir_off < a.ir_on <= 1):
        p.error("need 0 < --ir-alpha <= 1 and 0 <= --ir-off < --ir-on <= 1")
    return a


def main():
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if args.test_motor:
        sys.exit(run_motor_test(args))
    if args.test_servo:
        sys.exit(run_servo_test(args))
    if args.test_ultrasonic:
        args.sensor = "ultrasonic"
        sys.exit(run_ultrasonic_test(args))
    if args.test_ir:
        sys.exit(run_ir_test(args))
    if args.selftest:
        sys.exit(run_selftest(args))

    web_dir = Path(args.web_dir).expanduser().resolve()
    try:
        # Bind the port first so a second copy fails fast instead of fighting over the GPIO pin
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((args.host, args.port))
        probe.close()
    except OSError:
        log.error("Port %d is already in use — station.py is probably already running "
                  "(check: systemctl --user status foodnova-station).", args.port)
        sys.exit(1)
    try:
        station = Station(args)
    except Exception as exc:
        log.error("Startup failed: %s", exc)
        sys.exit(1)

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
