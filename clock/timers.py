"""Timers and alarms for Strawberry.

Three parts, all used from assistant.py:
  parse(text, now)  -> an op dict or None. Zero-token fast path for the common phrasings.
  op_from_llm(action, res) -> an op dict from the LLM's JSON action (set_timer / set_alarm / ...).
  Engine            -> keeps the timers and alarms, rings them, persists them, publishes them for ui.py.

Interface with ui.py: PUBLISH_FILE is rewritten atomically on every change (never on a timer tick;
ui.py works the countdown out from the wall-clock end time):
  {"v": 1,
   "items": [{"id": "t3", "kind": "timer", "ends": <epoch>, "total": <seconds>},
             {"id": "a1", "kind": "alarm", "at": <epoch>, "hhmm": "07:30"}],
   "ringing": null | {"id": "t3", "kind": "timer" | "alarm", "since": <epoch>, "hhmm": "07:30" | ""}}
A tap while something rings sends "dismiss" to /run/strawberry/cmd; assistant.py calls Engine.dismiss().
"""
import json
import math
import os
import re
import subprocess
import threading
import time

PUBLISH_FILE = "/run/strawberry/timers"
STORE_FILE = "/data/strawberry/timers.json"
SOUND_FILE = "/data/strawberry/sounds/ring.wav"

TIMER_MIN, TIMER_MAX = 5, 3 * 3600
MAX_TIMERS, MAX_ALARMS = 3, 3
LATE_GRACE = 300          # rang during downtime less than 5 min ago: still ring
RING_MAX_S = 60.0         # ring for up to a minute unless dismissed
ACTIONS = ("set_timer", "set_alarm", "cancel_timer", "cancel_alarm", "timer_status")

# ---------------------------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------------------------
_UNITS = {"zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
          "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}
_SECS = {"h": 3600, "m": 60, "s": 1}


def _unit(u):
    u = u.lower()
    if u.startswith("h"):
        return "h"
    if u.startswith("m"):
        return "m"
    return "s"


def _words_to_digits(t):
    """'twenty five' -> '25', 'a hundred' -> '100'. Leaves 'oh' alone (clock times handle it)."""
    toks = t.split()
    out, i = [], 0
    while i < len(toks):
        w = toks[i]
        if w in _TENS or (w in _UNITS and w != "oh") or (w == "hundred" and out and out[-1].isdigit()):
            val = 0
            if w == "hundred":
                val = int(out.pop()) * 100
                i += 1
            while i < len(toks):
                w = toks[i]
                if w in _TENS and val % 100 == 0:
                    val += _TENS[w]
                elif w in _UNITS and w != "oh" and val % 10 == 0 and (val % 100 == 0 or val % 100 >= 20):
                    val += _UNITS[w]
                elif w == "hundred" and 0 < val < 10:
                    val *= 100
                else:
                    break
                i += 1
            out.append(str(val))
            continue
        out.append(w)
        i += 1
    return " ".join(out)


def _normalize(text):
    t = (text or "").lower()
    t = t.replace("a.m.", " am ").replace("p.m.", " pm ").replace("o'clock", " ").replace("oclock", " ")
    t = re.sub(r"(\d)(am|pm)\b", r"\1 \2", t)
    t = re.sub(r"[^a-z0-9:.' ]+", " ", t)
    t = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", t)
    t = t.replace("-", " ")
    t = re.sub(r"\b(a couple of|a couple)\b", "2", t)
    t = re.sub(r"\b(a few)\b", "3", t)
    t = _words_to_digits(re.sub(r"\s+", " ", t).strip())
    # "a minute", "an hour" -> 1; "half an hour", "a quarter of an hour"
    t = re.sub(r"\bhalf (an|a) hour\b", "30 minutes", t)
    t = re.sub(r"\b(a )?quarter (of )?(an|a) hour\b", "15 minutes", t)
    t = re.sub(r"\b(a|an|one) (hour|minute|second|min|sec)\b", r"1 \2", t)
    t = re.sub(r"\b(\d+) and (a|one) half\b", r"\1.5", t)          # "2 and a half minutes"
    t = re.sub(r"\b(\d+(?:\.\d+)?) (hours?|minutes?|mins?|seconds?|secs?) and (a|one) half\b",
               lambda m: f"{float(m.group(1)) + 0.5:g} {m.group(2)}", t)  # "a minute and a half"
    return re.sub(r"\s+", " ", t).strip()


_DUR = re.compile(r"\b(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b")


def _duration(t):
    """Sum of every '<n> <unit>' in normalized text -> seconds, or None."""
    total, found = 0.0, False
    for m in _DUR.finditer(t):
        u = m.group(2)
        if len(u) == 1 and " " in m.group(0):  # "5 m" with a space is too ambiguous ("5 m and m's")
            continue
        total += float(m.group(1)) * _SECS[_unit(u)]
        found = True
    return int(round(total)) if found else None


_TIMER_W = re.compile(r"\b(timers?|count ?down|countdown)\b")
_ALARM_W = re.compile(r"\b(alarms?|wake me|wake us|get me up)\b")
_CANCEL_W = re.compile(r"\b(cancel|stop|turn off|switch off|delete|remove|clear|end|no more|never ?mind|get rid of|don't want)\b")
_STATUS_W = re.compile(r"\b(how (long|much time|many minutes|many seconds)|time left|left on|remaining|when is|when's|"
                       r"what time is (my|the)|is there (a|an)|do i have (a|an)|is my)\b")
_PM_W = re.compile(r"\b(pm|afternoon|evening|tonight|at night)\b")
_AM_W = re.compile(r"\b(am|morning)\b")


def _clock_time(t):
    """Normalized text -> (hour, minute, meridian 'am' | 'pm' | None) or None."""
    if re.search(r"\bnoon\b|\bmidday\b", t):
        return 12, 0, "pm"
    if re.search(r"\bmidnight\b", t):
        return 0, 0, "am"
    mer = "pm" if _PM_W.search(t) else ("am" if _AM_W.search(t) else None)
    m = re.search(r"\b(half|quarter|\d{1,2}) (past|after|to|till|before) (\d{1,2})\b", t)
    if m:
        a = {"half": 30, "quarter": 15}.get(m.group(1)) or int(m.group(1))
        h = int(m.group(3))
        if m.group(2) in ("to", "till", "before"):
            h, mi = (h - 1) % 24, 60 - a
        else:
            mi = a
        if 0 <= h <= 23 and 0 <= mi < 60:
            return h, mi, mer
    m = re.search(r"\b(\d{1,2}) oh (\d)\b", t)  # "seven oh five"
    if m and int(m.group(1)) <= 23:
        return int(m.group(1)), int(m.group(2)), mer
    m = re.search(r"\b(?:at|for|by|to)?\s*(\d{1,2})(?::(\d{2})|\s(\d{2}))?\b(?!\s*(?:hours?|hrs?|minutes?|mins?|seconds?|secs?)\b)",
                  re.sub(r"\b(in|for) \d+(\.\d+)? (hours?|minutes?|mins?|seconds?|secs?)\b", " ", t))
    if m:
        h = int(m.group(1))
        mi = int(m.group(2) or m.group(3) or 0)
        if 0 <= h <= 23 and 0 <= mi < 60:
            return h, mi, mer
    return None


def resolve_alarm(h, mi, mer, now):
    """-> epoch of the next HH:MM within 24 h. Without am/pm, the sooner of the two 12-hour readings."""
    lt = time.localtime(now)
    if mer == "llm24":      # the LLM was told HH:MM is 24 h
        hours = [h]
    elif mer == "am":
        hours = [h % 12]
    elif mer == "pm":
        hours = [h % 12 + 12]
    elif h > 12 or h == 0:
        hours = [h]
    else:
        hours = [h % 12, h % 12 + 12]
    best = None
    for hh in hours:
        for day in (0, 1):
            # mktime with tm_mday+day handles month ends and DST
            t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, hh, mi, 0, 0, 0, -1))
            if t > now + 1 and (best is None or t < best):
                best = t
                break
    return best


def parse(text, now=None):
    """Zero-token fast path. Returns an op dict or None (None = not a clear timer/alarm request: ask the LLM).
    ops: {"op": "set_timer", "seconds": n} | {"op": "set_alarm", "at": epoch} | {"op": "cancel_timer"} |
         {"op": "cancel_alarm"} | {"op": "cancel_all"} | {"op": "status"} | {"op": "ask_timer"} | {"op": "ask_alarm"}"""
    now = time.time() if now is None else now
    t = _normalize(text)
    if not t:
        return None
    is_timer, is_alarm = bool(_TIMER_W.search(t)), bool(_ALARM_W.search(t))
    if not (is_timer or is_alarm):
        return None
    if is_timer and is_alarm:
        if _CANCEL_W.search(t):
            return {"op": "cancel_all"}
        return None  # "set a timer and an alarm": let the LLM sort it out
    if _CANCEL_W.search(t) and not re.search(r"\b(set|make|start)\b", t):
        return {"op": "cancel_timer" if is_timer else "cancel_alarm"}
    if _STATUS_W.search(t) and not re.search(r"\b(set|make|start|put)\b", t):
        return {"op": "status"}
    if is_timer:
        secs = _duration(t)
        if secs is None:
            # "timer 5" / "five minute timer" said without a clear unit: minutes is what people mean
            m = re.search(r"\b(?:for|of|timer)\s+(\d+(?:\.\d+)?)\b(?!\s*:)", t) or re.search(r"\b(\d+(?:\.\d+)?) timer\b", t)
            if m:
                secs = int(round(float(m.group(1)) * 60))
        if secs is None:
            return {"op": "ask_timer"}
        return {"op": "set_timer", "seconds": secs}
    # alarm
    rel = re.search(r"\bin (\d+(?:\.\d+)?) ?(hours?|minutes?|mins?|seconds?|secs?)\b", t)
    if rel:
        secs = _duration(rel.group(0)[3:])
        return {"op": "set_alarm", "at": now + secs, "rel": True} if secs else {"op": "ask_alarm"}
    ct = _clock_time(t)
    if not ct:
        return {"op": "ask_alarm"}
    if ct[2] is None and re.search(r"\b(wake|get) (me|us)\b", t) and 1 <= ct[0] <= 11:
        ct = (ct[0], ct[1], "am")   # "wake me up at 7" is a morning

    at = resolve_alarm(*ct, now)
    return {"op": "set_alarm", "at": at} if at else {"op": "ask_alarm"}


def op_from_llm(action, res, now=None):
    """The LLM's JSON action -> an op dict (validated by Engine.do)."""
    now = time.time() if now is None else now
    if action == "set_timer":
        try:
            return {"op": "set_timer", "seconds": int(round(float(res.get("seconds") or res.get("query") or 0)))}
        except (TypeError, ValueError):
            return {"op": "ask_timer"}
    if action == "set_alarm":
        m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(res.get("time") or res.get("query") or ""))
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            return {"op": "ask_alarm"}
        at = resolve_alarm(int(m.group(1)), int(m.group(2)), "llm24", now)
        return {"op": "set_alarm", "at": at}
    return {"cancel_timer": {"op": "cancel_timer"}, "cancel_alarm": {"op": "cancel_alarm"},
            "timer_status": {"op": "status"}}.get(action)


# ---------------------------------------------------------------------------------------------
# Speech helpers
# ---------------------------------------------------------------------------------------------
def say_duration(secs):
    secs = int(secs)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour" + ("s" if h != 1 else ""))
    if m:
        parts.append(f"{m} minute" + ("s" if m != 1 else ""))
    if s and not h:
        parts.append(f"{s} second" + ("s" if s != 1 else ""))
    if not parts:
        return "0 seconds"
    return " and ".join(parts) if len(parts) <= 2 else f"{parts[0]}, {parts[1]} and {parts[2]}"


def say_clock(at):
    lt = time.localtime(at)
    h12 = lt.tm_hour % 12 or 12
    tstr = f"{h12}:{lt.tm_min:02d}" if lt.tm_min else f"{h12} o'clock"
    if lt.tm_hour < 12:
        part = "in the morning"
    elif lt.tm_hour < 17:
        part = "in the afternoon"
    elif lt.tm_hour < 21:
        part = "in the evening"
    else:
        part = "at night"
    if lt.tm_hour == 0 and lt.tm_min == 0:
        return "midnight"
    if lt.tm_hour == 12 and lt.tm_min == 0:
        return "noon"
    return f"{tstr} {part}"


# ---------------------------------------------------------------------------------------------
# The ring sound: a soft marimba arpeggio, generated once
# ---------------------------------------------------------------------------------------------
RATE = 24000


def ring_pcm():
    """-> int16 mono PCM bytes at RATE: C6 E6 G6 C7, then G6 E6, marimba-like (fundamental + 4th partial,
    fast decay, soft attack). Peak at half scale: the engine ramps it from soft."""
    notes = [(1046.5, 0.0), (1318.5, 0.16), (1568.0, 0.32), (2093.0, 0.48), (1568.0, 0.80), (1318.5, 0.96)]
    dur = 1.7
    n = int(RATE * dur)
    try:
        import numpy as np
        t = np.arange(n) / RATE
        out = np.zeros(n)
        for f, t0 in notes:
            tt = t - t0
            on = tt >= 0
            tt = np.where(on, tt, 0)
            env = np.where(on, (1 - np.exp(-tt / 0.004)) * np.exp(-tt / 0.32), 0)
            out += env * (np.sin(2 * np.pi * f * tt) + 0.25 * np.exp(-tt / 0.05) * np.sin(2 * np.pi * 4 * f * tt))
        out = out / np.max(np.abs(out)) * 0.5 * 32767
        return out.astype("<i2").tobytes()
    except ImportError:
        import array
        buf = [0.0] * n
        for f, t0 in notes:
            s0 = int(t0 * RATE)
            for i in range(s0, n):
                tt = (i - s0) / RATE
                env = (1 - math.exp(-tt / 0.004)) * math.exp(-tt / 0.32)
                buf[i] += env * (math.sin(2 * math.pi * f * tt) + 0.25 * math.exp(-tt / 0.05) * math.sin(2 * math.pi * 4 * f * tt))
        peak = max(abs(v) for v in buf) or 1.0
        return array.array("h", (int(v / peak * 0.5 * 32767) for v in buf)).tobytes()


def _scale(pcm, gain):
    try:
        import numpy as np
        a = np.frombuffer(pcm, dtype="<i2").astype(np.float32) * gain
        return a.astype("<i2").tobytes()
    except ImportError:
        import array
        a = array.array("h", pcm)
        return array.array("h", (int(v * gain) for v in a)).tobytes()


def save_wav(path=SOUND_FILE):
    """Writes the ring as a WAV once (for the record and for testing by hand with aplay)."""
    import wave
    try:
        if os.path.exists(path):
            return path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with wave.open(path + ".tmp", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(ring_pcm())
        os.replace(path + ".tmp", path)
        return path
    except Exception:
        return None


class AplayPlayer:
    """Plays raw PCM; stop() cuts it off at once."""

    def __init__(self):
        self._p = None
        self._lock = threading.Lock()

    def play(self, pcm):
        with self._lock:
            self._p = subprocess.Popen(["aplay", "-q", "-r", str(RATE), "-f", "S16_LE", "-c", "1", "-t", "raw", "-"],
                                       stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            p = self._p
        try:
            p.communicate(pcm, timeout=10)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    def stop(self):
        with self._lock:
            p = self._p
        if p is not None:
            try:
                p.kill()
            except Exception:
                pass


# ---------------------------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------------------------
class Engine:
    """Timers count on the monotonic clock (a wall-clock jump can't make them early or late); alarms on the
    wall clock. Both are saved as wall-clock times so a restart or reboot keeps them.

    Callbacks (all optional, called from the ring thread):
      on_ring(item)        before the sound starts: pause/duck music and video.
      say(text)            speak a short line (blocking).
      on_ring_end(item, dismissed)  after: resume what was paused.
    """

    def __init__(self, store=STORE_FILE, publish=PUBLISH_FILE, player=None, say=None, on_ring=None, on_ring_end=None,
                 wall=time.time, mono=time.monotonic, log=print, ring_max_s=RING_MAX_S, gap_s=0.9):
        self.store, self.publish_path = store, publish
        self.player = player or AplayPlayer()
        self.say_cb, self.on_ring, self.on_ring_end = say, on_ring, on_ring_end
        self.wall, self.mono, self.log = wall, mono, log
        self.ring_max_s, self.gap_s = ring_max_s, gap_s
        self.items = []          # dicts: id, kind, total, ends_wall, ends_mono (timers) | at, hhmm (alarms)
        self.ringing = None      # the item now ringing
        self._ring_stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self._seq = 0
        self._pcm = None
        self._thread = None
        self._load()

    # --- persistence -------------------------------------------------------------------------
    def _load(self):
        try:
            data = json.load(open(self.store))
        except Exception:
            data = {}
        now_w, now_m = self.wall(), self.mono()
        for it in data.get("items", []):
            try:
                due = float(it["ends"] if it["kind"] == "timer" else it["at"])
            except (KeyError, TypeError, ValueError):
                continue
            if due < now_w - LATE_GRACE:
                self.log(f"[TIMER] dropped {it.get('kind')} {it.get('id')}: due {int(now_w - due)} s ago, while off")
                continue
            self._seq = max(self._seq, int(re.sub(r"\D", "", str(it.get("id"))) or 0))
            if it["kind"] == "timer":
                self.items.append({"id": it["id"], "kind": "timer", "total": int(it.get("total") or 0),
                                   "ends_wall": due, "ends_mono": now_m + (due - now_w)})
            else:
                self.items.append({"id": it["id"], "kind": "alarm", "at": due, "hhmm": it.get("hhmm", "")})
        if self.items:
            self.log(f"[TIMER] restored {len(self.items)}: {[i['id'] for i in self.items]}")

    def _snapshot(self):
        items = []
        for it in self.items:
            if it["kind"] == "timer":
                items.append({"id": it["id"], "kind": "timer", "ends": round(it["ends_wall"], 2), "total": it["total"]})
            else:
                items.append({"id": it["id"], "kind": "alarm", "at": round(it["at"], 2), "hhmm": it["hhmm"]})
        ring = None
        if self.ringing:
            r = self.ringing
            ring = {"id": r["id"], "kind": r["kind"], "since": round(r.get("since", self.wall()), 2),
                    "hhmm": r.get("hhmm", "")}
        return {"v": 1, "items": items, "ringing": ring}

    @staticmethod
    def _atomic_write(path, text):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                f.write(text)
            os.replace(tmp, path)
        except Exception:
            pass

    def _changed(self):
        snap = self._snapshot()
        self._atomic_write(self.publish_path, json.dumps(snap))
        self._atomic_write(self.store, json.dumps({"items": snap["items"]}))
        self._wake.set()

    # --- commands ------------------------------------------------------------------------------
    def do(self, op):
        """Run an op from parse() / op_from_llm(). Returns the line to say."""
        if not op:
            return ""
        kind = op.get("op")
        with self._lock:
            if kind == "set_timer":
                secs = op.get("seconds")
                if not isinstance(secs, int) or secs < TIMER_MIN or secs > TIMER_MAX:
                    return "Timers can be from 5 seconds up to 3 hours. How long should it be?"
                timers = [i for i in self.items if i["kind"] == "timer"]
                if len(timers) >= MAX_TIMERS:
                    return "I already have 3 timers going!"
                self._seq += 1
                now_w, now_m = self.wall(), self.mono()
                self.items.append({"id": f"t{self._seq}", "kind": "timer", "total": secs,
                                   "ends_wall": now_w + secs, "ends_mono": now_m + secs})
                self._changed()
                self.log(f"[TIMER] set t{self._seq} for {secs}s")
                return f"Okay! Timer for {say_duration(secs)}. Starting now!"
            if kind == "set_alarm":
                at = op.get("at")
                now = self.wall()
                if not at or at <= now or at > now + 24 * 3600 + 60:
                    return "What time should the alarm be?"
                alarms = [i for i in self.items if i["kind"] == "alarm"]
                if len(alarms) >= MAX_ALARMS:
                    return "I already have 3 alarms set!"
                lt = time.localtime(at)
                hhmm = f"{lt.tm_hour:02d}:{lt.tm_min:02d}"
                if any(i["kind"] == "alarm" and abs(i["at"] - at) < 60 for i in self.items):
                    return f"Your alarm is already set for {say_clock(at)}."
                self._seq += 1
                self.items.append({"id": f"a{self._seq}", "kind": "alarm", "at": float(at), "hhmm": hhmm})
                self._changed()
                self.log(f"[TIMER] set alarm a{self._seq} for {hhmm}")
                # Toddler guard: every alarm is said back with its time (night ones included) and shown on screen.
                return f"Okay! Alarm set for {say_clock(at)}."
            if kind == "ask_timer":
                return "How long should the timer be?"
            if kind == "ask_alarm":
                return "What time should the alarm be?"
            if kind in ("cancel_timer", "cancel_alarm", "cancel_all"):
                want = {"cancel_timer": ("timer",), "cancel_alarm": ("alarm",), "cancel_all": ("timer", "alarm")}[kind]
                rang = self.ringing is not None and self.ringing["kind"] in want
                n = len([i for i in self.items if i["kind"] in want])
                self.items = [i for i in self.items if i["kind"] not in want]
                if rang:
                    self.dismiss("cancel")
                self._changed()
                self.log(f"[TIMER] {kind}: {n} removed")
                what = "timer" if want == ("timer",) else ("alarm" if want == ("alarm",) else "timers and alarms")
                if not n and not rang:
                    return f"There's no {what} right now." if what != "timers and alarms" else "There's nothing set right now."
                return f"Okay, {what} off!" if n <= 1 else f"Okay, all {what}s off!"
            if kind == "status":
                return self.status_line()
        return ""

    def status_line(self):
        with self._lock:
            now_m, now_w = self.mono(), self.wall()
            timers = sorted((i for i in self.items if i["kind"] == "timer"), key=lambda i: i["ends_mono"])
            alarms = sorted((i for i in self.items if i["kind"] == "alarm"), key=lambda i: i["at"])
            parts = []
            if timers:
                left = max(1, int(math.ceil(timers[0]["ends_mono"] - now_m)))
                parts.append(f"{say_duration(left)} left on your timer")
            if alarms:
                parts.append(f"your alarm is at {say_clock(alarms[0]['at'])}")
            if not parts:
                return "There's no timer or alarm right now."
            line = " and ".join(parts)
            return line[0].upper() + line[1:] + "!"

    # --- ringing -------------------------------------------------------------------------------
    def dismiss(self, why="tap"):
        """Stop the ringing now. Returns True if something was ringing."""
        r = self.ringing
        if r is None:
            return False
        self.log(f"[TIMER] dismissed {r['id']} ({why})")
        self._ring_stop.set()
        self.player.stop()
        return True

    def _ring(self, it):
        it = dict(it, since=self.wall())
        self._ring_stop.clear()
        with self._lock:
            self.ringing = it
            self._changed()
        self.log(f"[TIMER] ringing {it['id']} ({it['kind']})")
        dismissed = False
        try:
            if self.on_ring:
                try:
                    self.on_ring(it)
                except Exception as e:
                    self.log(f"[TIMER] on_ring failed: {e}")
            if self._pcm is None:
                self._pcm = ring_pcm()
            t0 = self.mono()
            k = 0
            while not self._ring_stop.is_set() and self.mono() - t0 < self.ring_max_s:
                gain = min(1.0, 0.3 + 0.12 * k)   # soft first, rising over ~6 rounds
                self.player.play(_scale(self._pcm, gain))
                if self._ring_stop.is_set():
                    break
                if k == 0 and self.say_cb:
                    line = "Timer's done!" if it["kind"] == "timer" else f"Ring ring! It's {say_clock(it['at'])}!"
                    try:
                        self.say_cb(line)
                    except Exception:
                        pass
                k += 1
                self._ring_stop.wait(self.gap_s)
            dismissed = self._ring_stop.is_set()
        finally:
            with self._lock:
                self.ringing = None
                self._changed()
            self.log(f"[TIMER] ring over {it['id']} ({'dismissed' if dismissed else 'timed out'})")
            if self.on_ring_end:
                try:
                    self.on_ring_end(it, dismissed)
                except Exception as e:
                    self.log(f"[TIMER] on_ring_end failed: {e}")

    def _due(self):
        """Pops the items that are due now, earliest first."""
        now_m, now_w = self.mono(), self.wall()
        due = [i for i in self.items if (i["ends_mono"] <= now_m if i["kind"] == "timer" else i["at"] <= now_w)]
        if due:
            self.items = [i for i in self.items if i not in due]
            self._changed()
        return sorted(due, key=lambda i: i.get("ends_wall", i.get("at", 0)))

    def _next_wait(self):
        now_m, now_w = self.mono(), self.wall()
        waits = [(i["ends_mono"] - now_m) if i["kind"] == "timer" else (i["at"] - now_w) for i in self.items]
        return max(0.05, min([1.0] + waits))  # alarms re-check the wall clock at least once a second

    def tick(self):
        """One pass: ring whatever is due (blocking while it rings). Used by the thread and the tests."""
        with self._lock:
            due = self._due()
        for it in due:
            self._ring(it)

    def _run(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self.log(f"[TIMER] tick failed: {e}")
            with self._lock:
                w = self._next_wait()
            self._wake.wait(w)
            self._wake.clear()

    def start(self):
        if self._thread is None:
            with self._lock:
                self._atomic_write(self.publish_path, json.dumps(self._snapshot()))
            self._thread = threading.Thread(target=self._run, name="timers", daemon=True)
            self._thread.start()
        return self
