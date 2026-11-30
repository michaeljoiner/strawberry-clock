#!/usr/bin/env python3
"""Strawberry screen brightness daemon. Replaces /usr/local/bin/autobright.

Echo Show / Nest Hub style:
  * Brightness follows the LTR-578 ambient light sensor (i2c-0, addr 0x53) through a lux->level
    curve, with a log-domain moving average + hysteresis so it never flickers.
  * Any activity (wake word, touch, speech, music, picture, video) wakes the screen to its
    "awake" level fast (~0.15 s). Music, pictures and video keep it awake for as long as they run.
  * After `idle_dim_seconds` with nothing happening it fades down to a dim level; after
    `idle_dark_seconds` in a dark room (night) it fades the backlight fully off.
  * Writes /run/strawberry/light.json so ui.py can pick the day/night palette from the room
    light (not from the backlight level, which now also reflects idle dimming).

Wake signals: SIGUSR1 (ui.py sends it on touch / mode change), plus state.json mode changes.
Settings: config.json "brightness" block (all optional, see DEFAULTS). Only that block is read.
"""
import ctypes
import fcntl
import json
import math
import os
import select
import signal
import time

try:
    from heartbeat import beat as hb_beat  # "I'm alive" for sv.sh's hang watcher (clock/heartbeat.py)
except Exception:
    def hb_beat(*_a, **_k):
        pass

I2C_DEV = "/dev/i2c-0"
ALS_ADDR = 0x53
I2C_SLAVE_FORCE = 0x0706
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001

BACKLIGHT = "/sys/class/leds/lcd-backlight/brightness"
CONFIG_FILE = "/data/strawberry/config.json"
CURVE_CONF = "/etc/clock/autobright.conf"
RUN_DIR = "/run/strawberry"
STATE_FILE = RUN_DIR + "/state.json"
LIGHT_FILE = RUN_DIR + "/light.json"
PID_FILE = RUN_DIR + "/brightness.pid"

DEFAULTS = {
    "idle_dim_seconds": 45,      # no activity this long -> dim
    "idle_dark_seconds": 120,    # ...and in a dark room this long -> backlight off
    "night_dark": True,          # allow backlight fully off in a dark room
    "dark_room_raw": 4,          # sensor raw below this = dark room (night)
    "bright_room_raw": 8,        # hysteresis: back to "not dark" above this
    "min": 1,                    # lowest non-off level
    "max": 255,
    "awake_min_day": 150,        # awake level floor in a lit room ("wake to full")
    "awake_min_night": 40,       # awake level floor in a dark room (no blinding at 2am)
    "dim_factor": 0.35,          # idle-dim level = ambient level * this
    "curve": None,               # e.g. "2:0 6:4 20:55 100:130 300:195 3000:255" (else autobright.conf)
}
DEFAULT_CURVE = "2:0 6:4 20:55 100:130 300:195 3000:255"
ACTIVE_MODES = ("listening", "thinking", "speaking", "music", "image", "video")

TICK = 1.0 / 30          # ramp step while changing
IDLE_TICK = 0.25         # poll period when settled
ALS_PERIOD = 0.5


class i2c_msg(ctypes.Structure):
    _fields_ = [("addr", ctypes.c_uint16), ("flags", ctypes.c_uint16),
                ("len", ctypes.c_uint16), ("buf", ctypes.POINTER(ctypes.c_uint8))]


class i2c_rdwr_ioctl_data(ctypes.Structure):
    _fields_ = [("msgs", ctypes.POINTER(i2c_msg)), ("nmsgs", ctypes.c_uint32)]


class ALS:
    def __init__(self):
        self.fd = os.open(I2C_DEV, os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE_FORCE, ALS_ADDR)
        # Same init as autobright: standby, meas rate 5, gain 4 (18x), then ALS enable.
        for reg, val in ((0x00, 0x00), (0x04, 0x05), (0x05, 0x04), (0x00, 0x02)):
            os.write(self.fd, bytes((reg, val)))
        self._wbuf = (ctypes.c_uint8 * 1)(0x0D)
        self._rbuf = (ctypes.c_uint8 * 3)()
        msgs = (i2c_msg * 2)(
            i2c_msg(ALS_ADDR, 0, 1, ctypes.cast(self._wbuf, ctypes.POINTER(ctypes.c_uint8))),
            i2c_msg(ALS_ADDR, I2C_M_RD, 3, ctypes.cast(self._rbuf, ctypes.POINTER(ctypes.c_uint8))))
        self._msgs = msgs
        self._data = i2c_rdwr_ioctl_data(msgs, 2)

    def read(self):
        fcntl.ioctl(self.fd, I2C_RDWR, self._data)
        b = self._rbuf
        return float(b[0] | (b[1] << 8) | ((b[2] & 0x0F) << 16))


def parse_curve(text):
    pts = []
    for tok in (text or "").replace('"', " ").split():
        if ":" in tok:
            try:
                x, y = tok.split(":", 1)
                pts.append((max(0.1, float(x)), float(y)))
            except ValueError:
                pass
    pts.sort()
    return pts if len(pts) >= 2 else None


def load_curve(cfg_curve):
    pts = parse_curve(cfg_curve) if cfg_curve else None
    if pts:
        return pts
    try:
        with open(CURVE_CONF) as f:
            for line in f:
                if line.strip().startswith("CURVE="):
                    pts = parse_curve(line.split("=", 1)[1])
                    if pts:
                        return pts
    except OSError:
        pass
    return parse_curve(DEFAULT_CURVE)


def curve_level(pts, raw):
    """Interpolate level vs log(raw), like autobright."""
    lr = math.log(max(0.1, raw))
    if lr <= math.log(pts[0][0]):
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        l0, l1 = math.log(x0), math.log(x1)
        if lr <= l1:
            return y0 + (y1 - y0) * (lr - l0) / (l1 - l0)
    return pts[-1][1]


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE) as f:
            b = (json.load(f) or {}).get("brightness") or {}
        for k in DEFAULTS:
            if k in b:
                s[k] = b[k]
    except Exception:
        pass
    return s


def write_backlight(level):
    try:
        with open(BACKLIGHT, "w") as f:
            f.write(str(int(level)))
    except OSError:
        pass


def write_json_atomic(path, obj):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(obj, f)
        os.replace(tmp, path)
    except OSError:
        pass


def main():
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    poke = {"t": time.monotonic()}

    def on_usr1(_sig, _frm):
        poke["t"] = time.monotonic()

    signal.signal(signal.SIGUSR1, on_usr1)
    # Self-pipe so SIGUSR1 interrupts the idle wait immediately (instant wake on touch).
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)

    als = None
    for _ in range(10):
        try:
            als = ALS()
            break
        except OSError as e:
            print(f"[BRIGHT] ALS setup failed: {e}", flush=True)
            time.sleep(1)

    settings = load_settings()
    curve = load_curve(settings.get("curve"))
    cfg_mtime = 0.0
    state_mtime = 0.0
    mode = "idle"
    last_activity = time.monotonic()
    log_avg = None           # moving average of log(raw)
    dark_room = False
    try:
        with open(BACKLIGHT) as f:
            level = float(f.read().strip() or 120)
    except Exception:
        level = 120.0
    written = int(level)
    next_als = 0.0
    last_light = None
    print(f"[BRIGHT] started, curve={curve}", flush=True)

    while True:
        now = time.monotonic()
        hb_beat("brightness", allow=60)

        # Settings (only the "brightness" block; nothing else from config.json is read or logged)
        try:
            m = os.stat(CONFIG_FILE).st_mtime
            if m != cfg_mtime:
                cfg_mtime = m
                settings = load_settings()
                curve = load_curve(settings.get("curve"))
        except OSError:
            pass

        # Activity from the assistant's state file (wake word -> listening, music, video, ...)
        try:
            m = os.stat(STATE_FILE).st_mtime
            if m != state_mtime:
                state_mtime = m
                with open(STATE_FILE) as f:
                    new_mode = (json.load(f) or {}).get("mode", "idle")
                if new_mode != mode:
                    last_activity = now
                mode = new_mode
        except (OSError, ValueError):
            pass
        if mode in ACTIVE_MODES:
            last_activity = now
        if poke["t"] > last_activity:
            last_activity = poke["t"]

        # Ambient light
        if als is not None and now >= next_als:
            next_als = now + ALS_PERIOD
            try:
                raw = als.read()
                lr = math.log(max(0.5, raw))
                log_avg = lr if log_avg is None else log_avg + (lr - log_avg) * 0.25
            except OSError:
                pass
        raw_avg = math.exp(log_avg) if log_avg is not None else 50.0
        if dark_room and raw_avg > float(settings["bright_room_raw"]):
            dark_room = False
        elif not dark_room and raw_avg < float(settings["dark_room_raw"]):
            dark_room = True

        lo, hi = float(settings["min"]), float(settings["max"])
        ambient = max(lo, min(hi, curve_level(curve, raw_avg)))
        floor = float(settings["awake_min_night"] if dark_room else settings["awake_min_day"])
        awake = max(lo, min(hi, max(ambient, floor)))
        idle_s = now - last_activity
        if idle_s < float(settings["idle_dim_seconds"]):
            target, state_name = awake, "awake"
        elif dark_room and settings.get("night_dark", True) and idle_s >= float(settings["idle_dark_seconds"]):
            target, state_name = 0.0, "off"
        else:
            target, state_name = max(lo, ambient * float(settings["dim_factor"])), "dim"

        # Ramp in log space: fast up (wake ~0.15 s), slow down (~1.5 s), no visible steps.
        if abs(target - level) < 0.5:
            level = target
        else:
            up = target > level
            k = 0.45 if up else 0.07
            if target <= 0.0:
                # fade to min, then switch off
                nl = math.exp(math.log(max(level, 1.0)) + (math.log(1.0) - math.log(max(level, 1.0))) * k)
                level = 0.0 if nl < 1.5 else nl
            else:
                cur = max(level, 1.0)
                level = math.exp(math.log(cur) + (math.log(target) - math.log(cur)) * k)
                if up and level >= target - 0.5:
                    level = target
        out = int(round(level))
        if out != written:
            write_backlight(out)
            written = out

        light = {"raw": int(round(raw_avg)), "ambient": int(round(ambient)), "dark_room": dark_room,
                 "screen": out, "state": state_name, "dimmed": state_name != "awake"}
        if light != last_light:
            write_json_atomic(LIGHT_FILE, light)
            last_light = light

        # Sleep: fast ticks while ramping, otherwise wake on SIGUSR1 / next poll.
        r, _, _ = select.select([wake_r], [], [], TICK if abs(target - level) >= 0.5 else IDLE_TICK)
        if r:
            try:
                os.read(wake_r, 64)
            except BlockingIOError:
                pass


if __name__ == "__main__":
    main()
