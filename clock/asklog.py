#!/usr/bin/env python3
"""Ask log + question audio clips for the companion app.

add() is called from the voice path and only puts a job on a queue (microseconds).
One background worker thread does all disk I/O and the Opus encode (nice 19, one at a
time), then applies retention. Entries live in memory for fast reads and in
/data/strawberry/asks/asks.jsonl (one JSON object per line, latest record per id wins).
"""
import json
import os
import queue
import random
import shutil
import subprocess
import threading
import time

BASE_DIR = "/data/strawberry/asks"
FFMPEG = "/data/bin/ffmpeg"
MAX_ENTRIES = 3000


def _log(msg):
    print("[AskLog] " + msg, flush=True)


class AskLog:
    def __init__(self, cfg_getter=lambda: {}, base_dir=BASE_DIR, ffmpeg=FFMPEG):
        self.cfg_getter = cfg_getter
        self.base = base_dir
        self.clips = os.path.join(base_dir, "clips")
        self.path = os.path.join(base_dir, "asks.jsonl")
        self.ffmpeg = ffmpeg
        self.lock = threading.Lock()
        self.entries = []          # oldest first
        self.by_id = {}
        self.q = queue.Queue(maxsize=50)
        self.saving = True
        self._last_retention = 0
        try:
            os.makedirs(self.clips, exist_ok=True)
        except Exception as e:
            _log("mkdir failed: %s" % e)
        self._load()
        threading.Thread(target=self._worker, name="asklog", daemon=True).start()

    # ------------------------------------------------------------ settings
    def _opt(self, key, default):
        try:
            return (self.cfg_getter() or {}).get("api", {}).get(key, default)
        except Exception:
            return default

    # ------------------------------------------------------------ public (cheap)
    @staticmethod
    def new_id(ts=None):
        ts = ts or time.time()
        return time.strftime("%Y%m%d-%H%M%S", time.localtime(ts)) + "-%04x" % random.getrandbits(16)

    def add(self, transcript, reply="", action="none", query="", mood="", source="wake",
            latency_ms=None, wav=None, ts=None):
        """Record one ask. Never blocks, never raises. Returns the entry id."""
        try:
            ts = ts or time.time()
            e = {
                "id": self.new_id(ts),
                "ts": round(ts, 3),
                "ts_iso": _iso(ts),
                "source": source or "wake",
                "transcript": transcript or "",
                "reply": reply or "",
                "action": action or "none",
                "query": query or "",
                "mood": mood or "",
                "latency_ms": None if latency_ms is None else int(latency_ms),
                "clip": None,
                "clip_ms": None,
            }
            with self.lock:
                self.entries.append(e)
                self.by_id[e["id"]] = e
                if len(self.entries) > MAX_ENTRIES:
                    old = self.entries.pop(0)
                    self.by_id.pop(old["id"], None)
            self.q.put_nowait(("add", e, wav))
            return e["id"]
        except queue.Full:
            _log("queue full, dropping disk write")
            return None
        except Exception as ex:
            _log("add failed: %s" % ex)
            return None

    def last_id(self):
        with self.lock:
            return self.entries[-1]["id"] if self.entries else None

    def list(self, limit=50, before=None):
        limit = max(1, min(int(limit or 50), 200))
        with self.lock:
            items = list(reversed(self.entries))
        if before:
            items = [e for e in items if e["id"] < before]
        page = items[:limit]
        nxt = page[-1]["id"] if len(items) > limit else None
        return [self.public(e) for e in page], nxt

    def get(self, ask_id):
        with self.lock:
            e = self.by_id.get(ask_id)
        return self.public(e) if e else None

    def delete(self, ask_id):
        with self.lock:
            e = self.by_id.pop(ask_id, None)
            if e:
                self.entries = [x for x in self.entries if x["id"] != ask_id]
        if not e:
            return False
        try:
            self.q.put_nowait(("delete", e, None))
        except queue.Full:
            pass
        return True

    def clip_path(self, ask_id):
        with self.lock:
            e = self.by_id.get(ask_id)
        if not e or not e.get("clip"):
            return None
        p = os.path.join(self.clips, e["clip"])
        return p if os.path.exists(p) else None

    def storage(self):
        n, total = 0, 0
        try:
            for f in os.listdir(self.clips):
                if f.endswith(".ogg"):
                    n += 1
                    total += os.path.getsize(os.path.join(self.clips, f))
        except Exception:
            pass
        with self.lock:
            asks = len(self.entries)
        return {
            "asks": asks, "clips": n, "clip_bytes": total,
            "cap_bytes": int(float(self._opt("clip_cap_mb", 200)) * 1024 * 1024),
            "max_age_days": float(self._opt("max_age_days", 30)),
            "free_bytes": _free_bytes(self.base),
            "saving": bool(self.saving and self._opt("save_clips", True)),
        }

    @staticmethod
    def public(e):
        out = {k: v for k, v in e.items() if k != "clip"}
        out["clip_url"] = ("/api/v1/clips/%s.ogg" % e["id"]) if e.get("clip") else None
        return out

    # ------------------------------------------------------------ worker
    def _load(self):
        try:
            if not os.path.exists(self.path):
                return
            seen = {}
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get("_deleted"):
                        seen.pop(e.get("id"), None)
                    elif e.get("id"):
                        seen[e["id"]] = e
            items = sorted(seen.values(), key=lambda x: x["id"])[-MAX_ENTRIES:]
            with self.lock:
                self.entries = items
                self.by_id = {e["id"]: e for e in items}
            _log("loaded %d entries" % len(items))
        except Exception as ex:
            _log("load failed: %s" % ex)

    def _append(self, obj):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def _worker(self):
        try:
            os.nice(10)
        except Exception:
            pass
        while True:
            try:
                kind, e, wav = self.q.get(timeout=600)
            except queue.Empty:
                self._retention()
                continue
            try:
                if kind == "add":
                    self._append(e)
                    if callable(wav):  # deferred WAV build (keeps the voice path free of the work)
                        try:
                            wav = wav()
                        except Exception as ex:
                            _log("wav build failed: %s" % ex)
                            wav = None
                    if wav and self._should_save():
                        # let the spoken answer go first: TTS/LLM are busy right after an ask
                        time.sleep(1.5)
                        self._encode(e, wav)
                elif kind == "delete":
                    self._append({"id": e["id"], "_deleted": True})
                    if e.get("clip"):
                        _rm(os.path.join(self.clips, e["clip"]))
                self._retention()
            except Exception as ex:
                _log("worker error: %s" % ex)

    def _should_save(self):
        if not self._opt("save_clips", True):
            return False
        floor = float(self._opt("min_free_mb", 300)) * 1024 * 1024
        self.saving = _free_bytes(self.base) > floor
        if not self.saving:
            _log("low disk space, not saving clip")
        return self.saving

    def _encode(self, e, wav):
        t0 = time.monotonic()
        name = e["id"] + ".ogg"
        tmp_wav = os.path.join(self.clips, e["id"] + ".wav")
        out = os.path.join(self.clips, name)
        try:
            with open(tmp_wav, "wb") as f:
                f.write(wav)
            rc = subprocess.call(
                ["nice", "-n", "19", self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", tmp_wav, "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "16k",
                 "-application", "voip", out],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            if rc != 0 or not os.path.exists(out):
                _log("encode failed rc=%s" % rc)
                _rm(out)
                return
            ms = _wav_ms(wav)
            with self.lock:
                live = self.by_id.get(e["id"])
                if live is not None:
                    live["clip"], live["clip_ms"] = name, ms
            if live is None:  # deleted while encoding
                _rm(out)
                return
            self._append(live)
            _log("clip %s %d bytes in %.2fs" % (name, os.path.getsize(out), time.monotonic() - t0))
        except Exception as ex:
            _log("encode error: %s" % ex)
            _rm(out)
        finally:
            _rm(tmp_wav)

    def _retention(self, force=False):
        now = time.time()
        if not force and now - self._last_retention < 300:
            return
        self._last_retention = now
        try:
            max_age = float(self._opt("max_age_days", 30)) * 86400
            cap = float(self._opt("clip_cap_mb", 200)) * 1024 * 1024
            cutoff = now - max_age
            with self.lock:
                old = [e for e in self.entries if e["ts"] < cutoff]
                if old:
                    self.entries = [e for e in self.entries if e["ts"] >= cutoff]
                    for e in old:
                        self.by_id.pop(e["id"], None)
                live_clips = {e["clip"] for e in self.entries if e.get("clip")}
            for e in old:
                if e.get("clip"):
                    _rm(os.path.join(self.clips, e["clip"]))
            # clips over the cap (oldest first), and orphans
            files = []
            for f in os.listdir(self.clips):
                p = os.path.join(self.clips, f)
                if f.endswith(".wav") and now - os.path.getmtime(p) > 120:
                    _rm(p)
                elif f.endswith(".ogg"):
                    if f not in live_clips:
                        _rm(p)
                    else:
                        files.append((f, os.path.getsize(p)))
            files.sort()
            total = sum(s for _, s in files)
            dropped = []
            while files and total > cap:
                f, s = files.pop(0)
                _rm(os.path.join(self.clips, f))
                total -= s
                dropped.append(f)
            if dropped:
                with self.lock:
                    for e in self.entries:
                        if e.get("clip") in dropped:
                            e["clip"], e["clip_ms"] = None, None
            if old or dropped:
                self._compact()
                _log("retention: %d old entries, %d clips over cap" % (len(old), len(dropped)))
        except Exception as ex:
            _log("retention error: %s" % ex)

    def _compact(self):
        with self.lock:
            items = list(self.entries)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for e in items:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp, self.path)


def _iso(ts):
    lt = time.localtime(ts)
    off = lt.tm_gmtoff if hasattr(lt, "tm_gmtoff") and lt.tm_gmtoff is not None else 0
    sign = "+" if off >= 0 else "-"
    off = abs(off)
    return time.strftime("%Y-%m-%dT%H:%M:%S", lt) + "%s%02d:%02d" % (sign, off // 3600, (off % 3600) // 60)


def _free_bytes(path):
    try:
        return shutil.disk_usage(path).free
    except Exception:
        return 0


def _wav_ms(wav):
    try:
        # standard 44-byte header: byte rate at offset 28
        import struct
        byte_rate = struct.unpack("<I", wav[28:32])[0]
        return int((len(wav) - 44) * 1000 / byte_rate) if byte_rate else None
    except Exception:
        return None


def _rm(p):
    try:
        os.remove(p)
    except Exception:
        pass
