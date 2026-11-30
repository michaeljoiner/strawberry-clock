#!/usr/bin/env python3
"""
Strawberry Kid Voice Assistant + On-Device Piper TTS + Redundant Free LLMs + YouTube Music.
Hardware mic format: hw:0,1 S32_LE 48kHz 2ch (TI TLV320ADC3101).
We decimate 3:1 -> 16kHz mono with +24dB gain + auto-normalization for clear toddler speech.
"""
import array
import asyncio
import http.client
import io
import json
import math
import os
import re
import signal
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import wave

try:
    from heartbeat import beat as hb_beat  # "I'm alive" for sv.sh's hang watcher (clock/heartbeat.py)
except Exception:
    def hb_beat(*_a, **_k):
        pass
try:
    import timers as timers_mod  # timers and alarms (clock/timers.py)
except Exception as _e:
    timers_mod = None
    print(f"[TIMER] timers unavailable: {_e}", flush=True)
try:
    import canvas as canvas_mod  # on-device canvas (clock/canvas.py)
except Exception as _e:
    canvas_mod = None
    print(f"[CANVAS] canvas unavailable: {_e}", flush=True)
try:
    import weblookup  # free web lookups: weather / facts (clock/weblookup.py)
except Exception as _e:
    weblookup = None
    print(f"[Lookup] weblookup unavailable: {_e}", flush=True)

try:
    import media as media_mod  # kid-safe pictures + allowlisted videos (clock/media.py)
except Exception as _e:
    media_mod = None
    print(f"[Media] media unavailable: {_e}", flush=True)
try:
    import wakeword  # on-device wake/stop keyword detector (clock/wakeword.py)
except Exception as _e:
    wakeword = None
    print(f"[WAKE] detector unavailable: {_e}", flush=True)
try:
    import aec as aec_mod  # reference echo canceller (clock/aec.py); needs numpy + libspeexdsp
except Exception as _e:
    aec_mod = None
    print(f"[AEC] canceller unavailable: {_e}", flush=True)
try:
    import asklog  # ask log + question clips for the companion app (clock/asklog.py)
    import api_server  # LAN HTTP API for the companion app (clock/api_server.py, contract in API.md)
except Exception as _e:
    asklog = api_server = None
    print(f"[API] companion API unavailable: {_e}", flush=True)

try:
    import edge_tts
except ImportError:
    edge_tts = None
try:
    import edgewarm  # pre-connected edge-tts websocket (clock/edgewarm.py)
    EDGE_WARM = edgewarm.EdgeWarm() if edge_tts is not None else None
except Exception as _e:
    EDGE_WARM = None
    print(f"[TTS] edgewarm unavailable: {_e}", flush=True)
TTS_MP3_CACHE = {}  # (voice, text) -> mp3 bytes, short phrases only
LAT_REF = {}  # "q_end": monotonic time the question ended (for the [T] first-audio log)

# Persistent keep-alive HTTPS connection to api.groq.com (saves ~250-400ms TLS handshake per call!)
GROQ_CONN_LOCK = threading.Lock()
GROQ_CONN = None


class GroqHTTPError(RuntimeError):
    def __init__(self, status, msg, body=""):
        super().__init__(msg)
        self.status = status
        self.body = body  # the whole error body


def groq_post(path, body_bytes, headers, timeout=10):
    global GROQ_CONN
    with GROQ_CONN_LOCK:
        for attempt in range(2):
            try:
                if GROQ_CONN is None:
                    GROQ_CONN = http.client.HTTPSConnection("api.groq.com", timeout=timeout, context=ssl.create_default_context())
                GROQ_CONN.request("POST", path, body=body_bytes, headers=headers)
                resp = GROQ_CONN.getresponse()
                data = resp.read()
                if resp.status >= 400:
                    txt = re.sub(r"org_[A-Za-z0-9]+", "org_…", data[:600].decode("utf-8", "replace"))
                    full = re.sub(r"org_[A-Za-z0-9]+", "org_…", data[:8000].decode("utf-8", "replace"))
                    raise GroqHTTPError(resp.status, f"HTTP {resp.status}: {txt[:400]}", full)
                return data
            except GroqHTTPError:
                raise  # the server answered; retrying a 4xx/5xx on a fresh socket only wastes quota
            except Exception:
                try:
                    if GROQ_CONN:
                        GROQ_CONN.close()
                except Exception:
                    pass
                GROQ_CONN = None
                if attempt == 1:
                    raise

CONFIG_FILE = "/data/strawberry/config.json"
STATE_FILE = "/run/strawberry/state.json"
MOUTH_FILE = "/run/strawberry/mouth"
CMD_FILE = "/run/strawberry/cmd"
MIC_SWITCH_FILE = "/run/clock/mic"

YTDLP_MOD = None
YTDLP_READY = threading.Event()


def _preload_ytdlp():
    global YTDLP_MOD
    try:
        sys.path.insert(0, "/data/bin/yt-dlp")
        import yt_dlp
        YTDLP_MOD = yt_dlp
        print("[MUSIC] yt_dlp preloaded in-process", flush=True)
    except Exception as e:
        print(f"[MUSIC] yt_dlp preload failed: {e}", flush=True)
    finally:
        YTDLP_READY.set()


def set_mouth(level):
    try:
        with open(MOUTH_FILE, "w") as f:
            f.write(f"{max(0.0, min(1.0, level)):.3f}")
    except Exception:
        pass


STOP_PLAYBACK_EV = threading.Event()
ACTIVE_SPEECH_PROCS = []
ACTIVE_SPEECH_LOCK = threading.Lock()


def stop_all_speech():
    STOP_PLAYBACK_EV.set()
    with ACTIVE_SPEECH_LOCK:
        for p in ACTIVE_SPEECH_PROCS:
            if p and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
        ACTIVE_SPEECH_PROCS.clear()
    set_mouth(0.0)


def speakable(text):
    """what the voice should say. Edge reads emoji aloud ("glowing star"), and the mic then
    heard that as a request. Drop emoji, symbols and markdown; the caption keeps the original."""
    import unicodedata
    out = []
    for ch in text or "":
        cat = unicodedata.category(ch)
        if cat in ("So", "Sk", "Cs", "Co") or ch in "‍︎️⃣*_`#~>|[]{}<>^":
            out.append(" ")
        else:
            out.append(ch)
    t = re.sub(r"\s+", " ", "".join(out)).strip()
    t = re.sub(r"\s+([,.!?;:])", r"\1", t)
    return t if re.search(r"[A-Za-z0-9]", t) else ""


def is_direct_stop_phrase(text, during_music=False, strict=False):
    low = re.sub(r"[^a-z\s]", " ", (text or "").lower()).strip()
    low = re.sub(r"\s+", " ", low)
    if not low:
        return False
    if low in ("stop", "stop it", "stop music", "stop the music", "stop song", "stop playing", "pause", "quiet", "be quiet", "shh", "shut up", "turn off"):
        return True
    if strict:  # only the plain commands above count (see heard_stop)
        return False
    # During loud music, Whisper may capture a few lyrics alongside "STOP!"; trigger immediately on any standalone "stop"!
    if during_music and re.search(r"\b(stop|pause)\b", low):
        return True
    if re.search(r"\b(stop|pause)\b", low) and len(low.split()) <= 4:
        return True
    return False


def play_pcm_with_lipsync(pcm_stream, rate=24000, channels=2):
    """Stream raw S16_LE PCM to low-latency aplay (80ms buffer) while driving live lip-sync."""
    STOP_PLAYBACK_EV.clear()
    ap = subprocess.Popen(
        ["aplay", "-q", "--buffer-time=80000", "-r", str(rate), "-f", "S16_LE", "-c", str(channels), "-t", "raw", "-"],
        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    with ACTIVE_SPEECH_LOCK:
        ACTIVE_SPEECH_PROCS.append(ap)
    # 40ms chunks for super-snappy lip-sync
    chunk_bytes = int(rate * 0.04) * channels * 2
    smooth = 0.0
    try:
        while not STOP_PLAYBACK_EV.is_set():
            raw = pcm_stream.read(chunk_bytes)
            if not raw:
                break
            ap.stdin.write(raw)
            ap.stdin.flush()
            aec_push(raw, rate, channels, "tts")
            t_q = LAT_REF.pop("q_end", None)
            if t_q is not None:
                print(f"[T] question end -> first audio {time.monotonic() - t_q:.2f}s", flush=True)
            n = len(raw) // 2
            if n > 0:
                vals = struct.unpack(f"<{n}h", raw)
                sub = vals[::4]
                rms = math.sqrt(sum(v * v for v in sub) / max(1, len(sub)))
                target = max(0.0, min(1.0, (rms - 250.0) / 5000.0))
                smooth = smooth * 0.30 + target * 0.70
                set_mouth(smooth)
    except Exception:
        pass
    finally:
        set_mouth(0.0)
        try:
            ap.stdin.close()
        except Exception:
            pass
        try:
            ap.wait(timeout=5)
        except Exception:
            ap.kill()

PIPER_LD = "/data/glibc/lib/ld-linux-aarch64.so.1"
PIPER_LIB = "/data/piper/piper:/data/glibc/lib"
PIPER_BIN = "/data/piper/piper/piper"
PIPER_MODEL = "/data/piper/en_US-kristin-medium.onnx"
YTDLP_BIN = "/data/bin/yt-dlp"
FFMPEG_BIN = "/data/bin/ffmpeg"

STATE = {
    "mode": "idle",
    "mood": "happy",
    "bedtime": False,
    "caption": "",
    "song_title": "",
    "kid_name": "",
}
STATE_LOCK = threading.Lock()


def load_config():
    try:
        with open(CONFIG_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def update_state(**kwargs):
    with STATE_LOCK:
        STATE.update(kwargs)
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(STATE, f)
        os.replace(tmp, STATE_FILE)


def mic_enabled():
    try:
        with open(MIC_SWITCH_FILE, "r") as f:
            return f.read().strip() != "off"
    except Exception:
        return True


_CHIME_CACHE = {}


def _render_chime(kind):
    """Synthesize once (pure-Python loop = ~34 ms on the A35), then cache."""
    pcm = _CHIME_CACHE.get(kind)
    if pcm is not None:
        return pcm
    rate = 16000
    if kind == "wake":
        notes = [(523.25, 0.09), (659.25, 0.09), (783.99, 0.14)]
    elif kind == "done":
        notes = [(659.25, 0.08), (523.25, 0.12)]
    elif kind == "music":
        notes = [(440.0, 0.08), (554.37, 0.08), (659.25, 0.14)]
    else:
        notes = [(392.0, 0.10), (330.0, 0.14)]
    buf = bytearray()
    for freq, dur in notes:
        n = int(rate * dur)
        for i in range(n):
            env = math.sin(math.pi * i / n)
            val = int(9500 * env * math.sin(2 * math.pi * freq * i / rate))
            buf.extend(struct.pack("<h", val))
    pcm = bytes(buf)
    _CHIME_CACHE[kind] = pcm
    return pcm


CHIME_UNTIL = [0.0]  # monotonic end of the chime now playing; mic reads echo-cancel until then
# What Strawberry is saying (or just said): the mic hears it, and STT must not treat it as a person.
# "until" is inf while speaking and a short tail after (room echo, pipe drain).
ECHO_REF = {"text": "", "until": 0.0}


def play_chime(kind="wake", t_ref=None):
    """t_ref: monotonic time the speech ended, to log wake->chime latency."""
    pcm = _render_chime(kind)
    CHIME_UNTIL[0] = time.monotonic() + len(pcm) / 32000.0 + 0.25
    try:
        p = subprocess.Popen(
            ["aplay", "-q", "-r", "16000", "-f", "S16_LE", "-c", "1", "-t", "raw", "-"],
            stdin=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        if t_ref is not None:
            print(f"[T] speech end -> chime {time.monotonic() - t_ref:.2f}s", flush=True)
        p.communicate(pcm, timeout=3)
    except Exception:
        pass


def s32_48k_stereo_to_s16_16k_mono(raw_bytes, echo_cancel=False, k_ref=1.075):
    """
    Fast C-sliced 48kHz S32_LE stereo -> 16kHz S16_LE mono (+ adaptive 14dB L-k*R echo cancel).
    Uses strided slices so CPU stays ~2% on Cortex-A35.
    """
    n_ints = len(raw_bytes) // 4
    if n_ints < 6:
        return [], 0.0, k_ref
    vals = struct.unpack(f"<{n_ints}i", raw_bytes)
    Ls = vals[0::6]
    Rs = vals[1::6]
    if not echo_cancel:
        out = [max(-32768, min(32767, (l >> 13) + (r >> 13))) for l, r in zip(Ls, Rs)]
        sq = sum(x * x for x in out[::2])
        return out, math.sqrt(sq / max(1, len(out[::2]))), k_ref

    l12 = [l >> 12 for l in Ls]
    r12 = [r >> 12 for r in Rs]
    dot_lr = sum(l * r for l, r in zip(l12[::2], r12[::2]))
    dot_rr = max(1.0, sum(r * r for r in r12[::2]))
    k_est = max(0.75, min(1.35, dot_lr / dot_rr))
    k_new = k_ref * 0.7 + k_est * 0.3
    out = [max(-32768, min(32767, int(l - k_new * r))) for l, r in zip(l12, r12)]
    sq = sum(x * x for x in out[::2])
    return out, math.sqrt(sq / max(1, len(out[::2]))), k_new


# reference echo canceller. AEC[0] is an aec.RefAEC when config "ref_aec_enabled" is true
# (set in main), else None and everything below behaves exactly as before.
AEC = [None]


def aec_push(raw, rate, channels, src):
    """Playback threads call this with the bytes they just wrote to aplay."""
    a = AEC[0]
    if a is not None:
        try:
            a.push_pcm(raw, rate, channels, src)
        except Exception as e:
            print(f"[AEC] push err: {e}", flush=True)


def aec_gap(ref=True):
    """A playback stream (ref=True) or the mic (ref=False) restarted: line them up again."""
    a = AEC[0]
    if a is not None:
        a.mark_gap(ref)


class _WavFrames:
    """A wave file as the byte stream play_pcm_with_lipsync() reads."""

    def __init__(self, w):
        self.w = w
        self.frame_bytes = w.getsampwidth() * w.getnchannels()

    def read(self, n):
        return self.w.readframes(max(1, n // self.frame_bytes))


def play_wav_file(path):
    """Fallback voices (Orpheus, piper). With the echo canceller on they go through the same tap as
    Edge speech, so the mic stream has them removed too; otherwise plain aplay, as before.
    The chimes are not fed: at 0.2-0.3 s they end before the canceller can line itself up (about
    1 s), and a second source would only make it drop its lock on a song that is still playing."""
    if AEC[0] is not None:
        try:
            import wave
            w = wave.open(path, "rb")
        except Exception as e:
            print(f"[AEC] wav open failed ({e}), plain aplay", flush=True)
            w = None
        if w is not None:
            try:
                if w.getsampwidth() == 2 and w.getnchannels() in (1, 2):
                    play_pcm_with_lipsync(_WavFrames(w), w.getframerate(), w.getnchannels())
                    return
            finally:
                w.close()
    subprocess.call(["aplay", "-q", path], stderr=subprocess.DEVNULL)


MIC_LEVEL_FILE = "/run/strawberry/mic"
_MIC_LVL_FD = [None]


def mic_convert(raw_bytes, echo_cancel=False, k_ref=1.075):
    """every mic chunk (all three readers) also publishes its echo-cancelled RMS for ui.py's
    listening glow: "<rms> <epoch>", fixed width, written in place so a reader never sees it half done."""
    r = _mic_convert(raw_bytes, echo_cancel, k_ref)
    try:
        if _MIC_LVL_FD[0] is None:
            _MIC_LVL_FD[0] = os.open(MIC_LEVEL_FILE, os.O_WRONLY | os.O_CREAT, 0o644)
        os.pwrite(_MIC_LVL_FD[0], b"%9.1f %15.3f\n" % (min(r[1], 9999999.0), time.time()), 0)
    except Exception:
        pass
    return r


def _mic_convert(raw_bytes, echo_cancel=False, k_ref=1.075):
    """48 kHz S32 stereo mic bytes -> (16 kHz int16 list, rms, k). Without the reference canceller this
    is s32_48k_stereo_to_s16_16k_mono. With it: average each three samples (instead of dropping two, so
    high notes do not fold into the voice band), L - k*R with a slowly tracked k (a jumpy k looks like a
    moving room to the canceller and costs 3 dB), then the canceller with the playback reference."""
    a = AEC[0]
    if a is None:
        return s32_48k_stereo_to_s16_16k_mono(raw_bytes, echo_cancel, k_ref)
    np = aec_mod.np
    n = len(raw_bytes) // 24
    if n < 1:
        return [], 0.0, k_ref
    lr = (np.frombuffer(raw_bytes, dtype="<i4", count=n * 6).reshape(n, 3, 2) >> 12).mean(axis=1)
    left, right = lr[:, 0], lr[:, 1]
    if echo_cancel:
        k_est = float(left[::2] @ right[::2]) / max(1.0, float(right[::2] @ right[::2]))
        k_ref = k_ref * 0.95 + max(0.75, min(1.35, k_est)) * 0.05
        mono = left - k_ref * right
    else:
        mono = (left + right) * 0.5
    try:
        out = a.process(mono, raw=left)
    except Exception as e:
        print(f"[AEC] process err: {e}", flush=True)
        out = np.clip(mono, -32768, 32767).astype(np.int16)
    sub = out[::2].astype(np.float64)
    return out.tolist(), math.sqrt(float(sub @ sub) / max(1, len(sub))), k_ref


def samples_to_normalized_wav(samples, rate=16000):
    """Peak-normalize S16_LE mono samples so soft toddler voices are crisp for Whisper."""
    if not samples:
        return b""
    peak = max(max(samples), -min(samples))  # C-speed; was a per-sample abs() generator
    if 50 < peak < 20000:
        gain = min(12.0, 24000.0 / peak)
        # |x*gain| <= 24000 by construction, so no clamping needed
        samples = [int(x * gain) for x in samples]
    pcm = array.array("h", samples).tobytes()  # little-endian on the clock (aarch64)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class PiperTTS:
    """Primary: streaming Edge AvaNeural. Lazy offline fallback: on-device Piper (0 MB RAM until needed)."""
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.orpheus_disabled_until = 0.0
        os.makedirs("/tmp/tts", exist_ok=True)

    def _start_daemon(self):
        if self.proc and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(
            [PIPER_LD, "--library-path", PIPER_LIB, PIPER_BIN,
             "--model", PIPER_MODEL,
             "--length_scale", "1.05",
             "--espeak_data", "/data/piper/piper/espeak-ng-data",
             "--output_dir", "/tmp/tts"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1
        )

    def _try_groq_orpheus(self, text, api_key):
        if not api_key or time.monotonic() < self.orpheus_disabled_until:
            return False
        body = json.dumps({
            "model": "canopylabs/orpheus-v1-english",
            "input": text,
            "voice": "autumn",
            "response_format": "wav",
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/audio/speech",
            data=body,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "StrawberryClock/1.0",
            },
            method="POST",
        )
        try:
            t0 = time.monotonic()
            with urllib.request.urlopen(req, timeout=6) as resp:
                wav = resp.read()
            if wav[:4] == b"RIFF":
                outf = "/tmp/tts/orpheus.wav"
                with open(outf, "wb") as f:
                    f.write(wav)
                print(f"[TTS] Groq Orpheus OK in {time.monotonic()-t0:.2f}s", flush=True)
                play_wav_file(outf)
                try:
                    os.remove(outf)
                except Exception:
                    pass
                return True
        except Exception as e:
            # Back off 5 minutes if terms not accepted / rate limited
            self.orpheus_disabled_until = time.monotonic() + 300
            print(f"[TTS] Orpheus unavailable ({e}), using on-device Kristin", flush=True)
        return False

    def warm_up(self):
        with self.lock:
            self._start_daemon()
            try:
                t0 = time.monotonic()
                self.proc.stdin.write("Ready.\n")
                self.proc.stdin.flush()
                wav_path = self.proc.stdout.readline().strip()
                if wav_path and os.path.exists(wav_path):
                    os.remove(wav_path)
                print(f"[TTS] warm-up complete (kristin-medium) in {time.monotonic()-t0:.2f}s", flush=True)
            except Exception as e:
                print(f"[TTS] warm-up err: {e}", flush=True)

    def _try_edge_tts(self, text, voice="en-US-AvaNeural"):
        if edge_tts is None:
            return False
        t0 = time.monotonic()
        try:
            # -b 0 (zero input buffer) + low-latency aplay = minimal time-to-first-sound!
            mp = subprocess.Popen(
                ["mpg123", "-q", "-b", "0", "-s", "-r", "24000", "--stereo", "-"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
            player_t = threading.Thread(
                target=play_pcm_with_lipsync, args=(mp.stdout, 24000, 2), daemon=True
            )
            player_t.start()
            with ACTIVE_SPEECH_LOCK:
                ACTIVE_SPEECH_PROCS.append(mp)

            async def stream_audio():
                comm = edge_tts.Communicate(text, voice, rate="+2%", pitch="+2Hz")
                got = False
                async for chunk in comm.stream():
                    if chunk["type"] == "audio" and chunk["data"]:
                        if not got:
                            print(f"[TTS] Edge {voice} first-audio in {time.monotonic()-t0:.2f}s", flush=True)
                            got = True
                        mp.stdin.write(chunk["data"])
                        mp.stdin.flush()
                return got

            ok = False
            key = (voice, text)
            cached = TTS_MP3_CACHE.get(key)
            if cached is not None:
                # Repeated short phrases ("Ooh, let me check!", "Okay, music stopped!") play instantly.
                print(f"[TTS] cached phrase ({len(cached)}B)", flush=True)
                mp.stdin.write(cached)
                mp.stdin.flush()
                ok = True
            elif EDGE_WARM is not None:
                # Pre-connected websocket: skips the ~0.5 s TLS+ws connect (see edgewarm.py).
                parts = []
                try:
                    for data in EDGE_WARM.stream(text, voice, rate="+2%", pitch="+2Hz"):
                        if not ok:
                            print(f"[TTS] Edge(warm) first-audio in {time.monotonic()-t0:.2f}s", flush=True)
                            ok = True
                        if not player_t.is_alive():  # stopped (tap / "stop"): abandon the turn
                            parts = None
                            break
                        mp.stdin.write(data)
                        mp.stdin.flush()
                        if parts is not None:
                            parts.append(data)
                    if parts and len(text) <= 80:
                        if len(TTS_MP3_CACHE) >= 40:
                            TTS_MP3_CACHE.pop(next(iter(TTS_MP3_CACHE)))
                        TTS_MP3_CACHE[key] = b"".join(parts)
                except Exception as e:
                    print(f"[TTS] Edge(warm) failed ({e}){', partial audio kept' if ok else ', using stock edge'}", flush=True)
            if not ok:
                ok = asyncio.run(stream_audio())
            try:
                mp.stdin.close()
            except Exception:
                pass
            player_t.join(timeout=25)
            if mp.poll() is None and not player_t.is_alive() and STOP_PLAYBACK_EV.is_set():
                mp.kill()  # stopped mid-reply: mpg123 is blocked on a pipe nobody reads
            mp.wait(timeout=10)
            with ACTIVE_SPEECH_LOCK:
                ACTIVE_SPEECH_PROCS[:] = [p for p in ACTIVE_SPEECH_PROCS if p.poll() is None]
            return ok
        except Exception as e:
            set_mouth(0.0)
            print(f"[TTS] Edge error ({e}), falling back to on-device Piper", flush=True)
            return False

    def speak(self, text):
        text = (text or "").strip().replace("\n", " ")
        if not text:
            return
        cfg = load_config()
        voice = cfg.get("edge_voice", "en-US-AvaNeural")
        caption, text = text, speakable(text)
        if not text:
            return
        with self.lock:
            update_state(mode="speaking", caption=caption)
            if self._try_edge_tts(text, voice):
                return
            if self._try_groq_orpheus(text, cfg.get("groq_api_key", "")):
                return
            try:
                self._start_daemon()
                t0 = time.monotonic()
                self.proc.stdin.write(text + "\n")
                self.proc.stdin.flush()
                wav_path = self.proc.stdout.readline().strip()
                synth_dt = time.monotonic() - t0
                if wav_path and os.path.exists(wav_path):
                    print(f"[TTS] kristin synth {synth_dt:.2f}s -> playing", flush=True)
                    play_wav_file(wav_path)
                    try:
                        os.remove(wav_path)
                    except Exception:
                        pass
                else:
                    print("[TTS] daemon returned empty path, restarting", flush=True)
                    self.proc = None
            except Exception as e:
                print(f"[TTS] error: {e}", flush=True)
                self.proc = None


_APLAY_48K = ["aplay", "-q", "-r", "48000", "-f", "S16_LE", "-c", "2", "-t", "raw", "-"]


class MusicPlayer:
    def __init__(self):
        self.lock = threading.Lock()
        self.ff_proc = None
        self.ap_proc = None
        self.playing = False
        self.paused_for_voice = False
        self._pipe = None      # decoder stdout, kept open so a new aplay can pick the song up again
        self._pumped = False   # we copy decoder -> aplay ourselves (echo canceller reference)
        self._duck_seq = 0     # bumped on every duck: a late resume from an older turn is ignored
        self.current_title = ""
        self._stop_flag = False
        self._thread = None
        self._cache = {}  # query -> (ts, title, stream_url)
        # Bumped on every stop/new play. A worker only touches playing/state while its gen is
        # current, so an old worker exiting late can't clear `playing` for the new song
        # (that left the mic in non-music mode, transcribing the music itself).
        self._gen = 0
        self.on_fail = None  # set by main(): says "that song won't play" instead of silence

    def stop(self):
        with self.lock:
            self._gen += 1
            self._stop_flag = True
            self.playing = False
            self.paused_for_voice = False
            self._kill_procs()
            update_state(mode="idle", song_title="")

    def _kill_procs(self):
        for p in (self.ff_proc, self.ap_proc):
            if p and p.poll() is None:
                try:
                    p.terminate()
                    os.kill(p.pid, signal.SIGCONT)  # a paused decoder only sees SIGTERM once continued
                except Exception:
                    pass
        if self._pipe is not None and not self._pumped:  # a pump thread closes its own pipe when it ends
            try:
                self._pipe.close()
            except Exception:
                pass
        self._pipe = None
        self.ff_proc = None
        self.ap_proc = None

    def _start_aplay(self):
        if self._pumped:
            return subprocess.Popen(_APLAY_48K, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        return subprocess.Popen(_APLAY_48K, stdin=self._pipe, stderr=subprocess.DEVNULL)

    def _spawn(self, src_cmd):
        """Decoder (ffmpeg or mpg123, raw 48 kHz stereo on stdout) -> aplay. Call with the lock held.
        Our copy of the pipe stays open: a pause kills only aplay, and resume starts a new one on it.
        With the echo canceller on, a thread copies the bytes across and shows them to the canceller."""
        self.ff_proc = subprocess.Popen(src_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._pipe = self.ff_proc.stdout
        self._pumped = AEC[0] is not None
        self.ap_proc = self._start_aplay()
        if self._pumped:
            aec_gap()
            threading.Thread(target=self._pump, args=(self.ff_proc,), name="music-pump", daemon=True).start()

    def _pump(self, ff):
        """decoder -> aplay by hand, 100 ms at a time. aplay's own buffer (0.5 s) rides out any
        hiccup here. While the song is paused there is no aplay: hold the block until a new one exists."""
        pipe = ff.stdout
        fd = pipe.fileno()
        try:
            while True:
                b = os.read(fd, 19200)
                if not b:
                    break
                while True:
                    with self.lock:
                        if self.ff_proc is not ff:
                            return
                        ap = self.ap_proc
                    if ap is not None and ap.poll() is None:
                        try:
                            mv = memoryview(b)
                            while mv:
                                mv = mv[os.write(ap.stdin.fileno(), mv):]
                            break
                        except Exception:
                            pass  # aplay was killed for a pause (or died): wait for the next one
                    time.sleep(0.05)
                aec_push(b, 48000, 2, "music")
        except Exception as e:
            print(f"[MUSIC] pump err: {e}", flush=True)
        finally:
            with self.lock:
                ap = self.ap_proc if self.ff_proc is ff else None
            if ap is not None:
                try:
                    ap.stdin.close()  # end of the song: aplay plays out its buffer and exits
                except Exception:
                    pass
            try:
                pipe.close()
            except Exception:
                pass

    def _wait_track(self, gen):
        """Block until the current track is over: aplay drained or died, and we are not paused.
        Returns False when this worker has been replaced or stopped."""
        while True:
            with self.lock:
                if gen != self._gen or self._stop_flag:
                    return False
                if not self.paused_for_voice and (self.ap_proc is None or self.ap_proc.poll() is not None):
                    self._kill_procs()  # reaps a decoder left blocked on the pipe if aplay died first
                    return True
            time.sleep(0.1)

    def duck_pause(self):
        """a wake word (or tap) during a song used to kill it for good, so every false
        wake ended the music. Now the decoder is frozen (SIGSTOP) and only aplay is killed, which
        silences the speaker at once; clear_duck() resumes from the same spot."""
        with self.lock:
            self._duck_seq += 1
            if self.playing and not self.paused_for_voice:
                self.paused_for_voice = True
                ff, ap = self.ff_proc, self.ap_proc
                try:
                    if ff and ff.poll() is None:
                        os.kill(ff.pid, signal.SIGSTOP)
                    if ap and ap.poll() is None:
                        ap.terminate()
                except Exception as e:
                    print(f"[MUSIC] pause err: {e}", flush=True)
                self.ap_proc = None
                print(f"[MUSIC] paused for voice: {self.current_title!r}", flush=True)
            return self._duck_seq

    def clear_duck(self, seq=None):
        """The turn is over. If the song was paused and the request did not replace or stop it
        (those go through stop(), which clears the pause), it plays on. Returns True if it resumed."""
        with self.lock:
            if not self.paused_for_voice or (seq is not None and seq != self._duck_seq):
                return False
            self.paused_for_voice = False
            ff = self.ff_proc
            if not self.playing or ff is None or self._pipe is None:
                return False
            try:
                self.ap_proc = self._start_aplay()
                aec_gap()
                if ff.poll() is None:
                    os.kill(ff.pid, signal.SIGCONT)
            except Exception as e:
                print(f"[MUSIC] resume err: {e}", flush=True)
                return False
            if STATE.get("mode") == "idle":
                update_state(mode="music", song_title=self.current_title, caption="")
            print(f"[MUSIC] resumed: {self.current_title!r}", flush=True)
            return True

    def next_track(self):
        with self.lock:
            if self.playing:
                self._kill_procs()
                return
        self.stop()

    def _play_local_folder(self, folder, gen=None):
        if gen is None:
            gen = self._gen
        try:
            files = sorted(
                os.path.join(folder, f) for f in os.listdir(folder)
                if f.lower().endswith((".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac"))
            )
        except Exception as e:
            print(f"[MUSIC] local folder err {folder}: {e}", flush=True)
            update_state(mode="idle", song_title="")
            return
        if not files:
            update_state(mode="idle", song_title="")
            return

        for fpath in files:
            with self.lock:
                if self._stop_flag or gen != self._gen:
                    break
                base = os.path.splitext(os.path.basename(fpath))[0]
                title = re.sub(r"^\d+\s*-\s*", "", base)
                self.playing = True
                self.current_title = title
                update_state(mode="music", song_title=title, caption="")
                print(f"[MUSIC] local play: {title}", flush=True)
                if fpath.lower().endswith(".mp3"):
                    # mpg123 decodes to a pipe (not straight to ALSA) so the song can be paused.
                    self._spawn(["mpg123", "-q", "-s", "-r", "48000", "--stereo", fpath])
                else:
                    self._spawn([FFMPEG_BIN, "-loglevel", "error", "-i", fpath,
                                 "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2", "-"])
            if not self._wait_track(gen):
                break

        with self.lock:
            if gen == self._gen:
                self.playing = False
                self.paused_for_voice = False
                update_state(mode="idle", song_title="")

    def _resolve_innertube(self, query):
        """Ultra-fast (~1.2s, zero CPU spike) YouTube search + ANDROID direct audio URL."""
        t0 = time.monotonic()
        q = query
        for prefix in ("ytsearch1:", "ytsearch5:", "ytsearch:"):
            if q.startswith(prefix):
                q = q[len(prefix):]
        vid = None
        m_url = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", q)
        if m_url:
            vid = m_url.group(1)
        else:
            web_ctx = {"client": {"clientName": "WEB", "clientVersion": "2.20250101.00.00", "hl": "en", "gl": "US"}}
            req1 = urllib.request.Request(
                "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
                data=json.dumps({"context": web_ctx, "query": q}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req1, timeout=6) as r:
                raw = r.read().decode("utf-8", errors="ignore")
            m = re.search(r"\"videoId\":\"([A-Za-z0-9_-]{11})\"", raw)
            if m:
                vid = m.group(1)
        if not vid:
            return None, None

        and_ctx = {"client": {"clientName": "ANDROID", "clientVersion": "20.10.38", "androidSdkVersion": 30, "hl": "en", "gl": "US"}}
        req2 = urllib.request.Request(
            "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
            data=json.dumps({"context": and_ctx, "videoId": vid, "contentCheckOk": True, "racyCheckOk": True}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "com.google.android.youtube/20.10.38 (Linux; U; Android 11) gzip"},
        )
        with urllib.request.urlopen(req2, timeout=6) as r:
            p = json.loads(r.read().decode("utf-8"))
        title = p.get("videoDetails", {}).get("title") or "Fun Song"
        sd = p.get("streamingData", {})
        fmts = sd.get("adaptiveFormats", []) + sd.get("formats", [])
        # Prefer progressive itag 18 (360p mp4, ffmpeg -vn takes the audio). Since 2026-11-23 the
        # ANDROID client's adaptive audio-only URLs return 403 (PO token); itag 18 still plays.
        audio = [f for f in fmts if f.get("url") and f.get("itag") == 18]
        if not audio:
            audio = [f for f in fmts if f.get("url") and "audio/" in f.get("mimeType", "")]
        if audio:
            print(f"[MUSIC] innertube resolved in {time.monotonic()-t0:.2f}s: {title!r}", flush=True)
            return title, audio[0]["url"]
        return None, None

    def resolve_fast(self, query):
        """Fast 1.2s direct InnerTube resolve with 3-hour cache (falls back to yt_dlp only if needed)."""
        if query.startswith("local:"):
            return "Local Playlist", query
        q_key = query.strip().lower()
        cached = self._cache.get(q_key)
        if cached and (time.monotonic() - cached[0] < 10800):
            print(f"[MUSIC] cache hit for {q_key!r}", flush=True)
            return cached[1], cached[2]

        try:
            title, url = self._resolve_innertube(query)
            if url:
                self._cache[q_key] = (time.monotonic(), title, url)
                return title, url
        except Exception as e:
            print(f"[MUSIC] innertube err ({e}), falling back to yt_dlp", flush=True)

        # Fallback: yt_dlp
        if YTDLP_MOD is None:
            _preload_ytdlp()
        target = query if query.startswith("http") else (query if query.startswith("ytsearch") else f"ytsearch1:{query}")
        if target.startswith("ytsearch5:"):
            target = "ytsearch1:" + target[len("ytsearch5:"):]
        t0 = time.monotonic()
        try:
            if YTDLP_MOD is not None:
                opts = {
                    "quiet": True, "no_warnings": True, "format": "18/bestaudio/best",
                    "noplaylist": True, "playlist_items": "1",
                    "extractor_args": {"youtube": {"player_client": ["android"]}},
                }
                with YTDLP_MOD.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(target, download=False)
                entry = info["entries"][0] if isinstance(info, dict) and info.get("entries") else info
                title = entry.get("title") or "Fun Song"
                url = entry.get("url")
                if url:
                    print(f"[MUSIC] yt_dlp resolved in {time.monotonic()-t0:.2f}s: {title!r}", flush=True)
                    self._cache[q_key] = (time.monotonic(), title, url)
                    return title, url
        except Exception as e:
            print(f"[MUSIC] yt_dlp error: {e}", flush=True)
        return None, None

    def start_prefetch(self, query):
        """Kick off YouTube resolve in background while Strawberry is speaking!"""
        res = {"done": threading.Event(), "title": None, "url": None}
        def _job():
            res["title"], res["url"] = self.resolve_fast(query)
            res["done"].set()
        threading.Thread(target=_job, daemon=True).start()
        return res

    def play_prefetched(self, prefetch, query):
        self.stop()
        with self.lock:
            self._stop_flag = False
            gen = self._gen
        self._thread = threading.Thread(target=self._play_worker, args=(prefetch, query, gen), daemon=True)
        self._thread.start()

    def play_query(self, query):
        self.play_prefetched(None, query)

    def _play_worker(self, prefetch, query, gen=None):
        if gen is None:
            gen = self._gen
        if query and query.startswith("local:"):
            self._play_local_folder(query[6:], gen)
            return
        if prefetch is not None:
            if not prefetch["done"].is_set():
                update_state(mode="thinking", caption="Starting your song...")
                prefetch["done"].wait(timeout=30)
            title, stream_url = prefetch["title"], prefetch["url"]
        else:
            update_state(mode="thinking", caption="Finding your song...")
            title, stream_url = self.resolve_fast(query)

        if not stream_url:
            if gen == self._gen:
                update_state(mode="idle", song_title="", caption="")
            return

        with self.lock:
            if self._stop_flag or gen != self._gen:
                return
            self.playing = True
            self.current_title = title
            update_state(mode="music", song_title=title, caption="")
            self._spawn([FFMPEG_BIN, "-loglevel", "error", "-reconnect", "1", "-reconnect_streamed", "1",
                         "-reconnect_delay_max", "5", "-i", stream_url,
                         "-vn", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2", "-"])
            ff = self.ff_proc

        t_play = time.monotonic()
        self._wait_track(gen)
        try:
            ff.wait(timeout=3)
        except Exception:
            pass
        failed = False
        with self.lock:
            if gen == self._gen:
                self.playing = False
                self.paused_for_voice = False
                update_state(mode="idle", song_title="")
                # A real song lasts minutes; dying within seconds means the URL was refused (403 etc).
                if time.monotonic() - t_play < 4.0 and not self._stop_flag:
                    failed = True
                    self._cache.pop(query.strip().lower(), None)
        if failed:
            print(f"[MUSIC] stream failed after {time.monotonic()-t_play:.1f}s (rc={ff.returncode}): {title!r}", flush=True)
            if self.on_fail:
                try:
                    self.on_fail()
                except Exception:
                    pass


# Stock phrases Whisper invents on silence, chimes or noise (seen on the clock: "God created the
# heavens and the earth" appended to a real question).
WHISPER_HALLUCINATIONS = (
    "god created the heavens", "thank you for watching", "thanks for watching", "please subscribe",
    "like and subscribe", "subtitles by", "amara.org", "transcribed by", "transcription by",
)


# Groq allows 20 requests/min per Whisper model (turbo and large-v3 are separate quotas).
# One 9-minute session made 134 STT calls (spec + final on every burst, a third of them on
# Strawberry's own voice) and hit 429s mid-play. So: count calls per model over the last minute and
# give each kind of call a cap, so a speculative call never takes the last slots a real question
# needs. Over budget or rate-limited -> the strawberry-stt Cloudflare Worker (same Whisper model).
STT_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")
STT_CAP = {"q": 19, "ambient": 16, "spec": 12}  # max calls per model in the last 60 s, by priority
_STT_CALLS = {m: [] for m in STT_MODELS}
_STT_COOL = {}  # model -> monotonic time it may be tried again (after a 429)
_STT_LOCK = threading.Lock()
STT_STATS = {"groq": 0, "worker": 0, "skipped": 0}


def _stt_take(prio):
    """Reserve a Groq call for this priority. Returns the model, or None if over budget."""
    now = time.monotonic()
    with _STT_LOCK:
        for m in STT_MODELS:
            if now < _STT_COOL.get(m, 0.0):
                continue
            calls = _STT_CALLS[m]
            calls[:] = [t for t in calls if now - t < 60.0]
            if len(calls) < STT_CAP.get(prio, 16):
                calls.append(now)
                return m
    return None


def stt_budget_ok(prio):
    now = time.monotonic()
    with _STT_LOCK:
        return any(now >= _STT_COOL.get(m, 0.0) and sum(1 for t in _STT_CALLS[m] if now - t < 60.0) < STT_CAP.get(prio, 16)
                   for m in STT_MODELS)


def _whisper_text(data, src):
    """Whisper JSON -> text, dropping segments Whisper itself thinks are noise or made up."""
    txt = (data.get("text") or "").strip()
    segs = data.get("segments") or []
    kept = []
    for s in segs:
        nsp = float(s.get("no_speech_prob") or 0.0)
        alp = float(s.get("avg_logprob") or 0.0)
        cr = float(s.get("compression_ratio") or 0.0)
        seg_low = (s.get("text") or "").lower()
        if ((nsp >= 0.6 and alp <= -0.5) or alp < -1.25 or cr > 2.4
                or any(h in seg_low for h in WHISPER_HALLUCINATIONS)):
            print(f"[STT] drop seg nsp={nsp:.2f} lp={alp:.2f} cr={cr:.2f} {s.get('text','')!r}", flush=True)
            continue
        kept.append((s.get("text") or "").strip())
    if segs:
        txt = " ".join(t for t in kept if t).strip()
    if txt.lower().strip(".!?, ") in ("", "you", "thank you", "thanks for watching", "bye", "mbc", "uh", "yeah", "okay",
                                      "thank you for watching", "subscribe", "please subscribe", "so", "hmm", "oh"):
        return ""
    return txt


def transcribe_worker(wav_bytes):
    """Fallback STT: Workers AI whisper-large-v3-turbo behind the strawberry-stt Worker."""
    cfg = load_config()
    url, key = cfg.get("stt_worker_url"), cfg.get("stt_worker_key")
    if not url or not key or not wav_bytes:
        return ""
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(url, data=wav_bytes, method="POST", headers={
            "X-Strawberry-Key": key, "Content-Type": "audio/wav", "User-Agent": "StrawberryClock/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        txt = _whisper_text(data, "worker")
        STT_STATS["worker"] += 1
        print(f"[STT] worker {time.monotonic()-t0:.2f}s -> {txt!r}", flush=True)
        return txt
    except Exception as e:
        print(f"[STT] worker error: {e}", flush=True)
        return ""


def transcribe_groq(wav_bytes, api_key, music_mode=False, prio="ambient"):
    """prio: "q" (a question / follow-up / tap: must be heard), "ambient" (a burst checked for the
    wake word), "spec" (speculative, only for speed). Returns None only for a skipped "spec" call,
    so callers fall back to a full STT later."""
    if not api_key or not wav_bytes:
        return ""
    model = _stt_take(prio)
    if model is None:
        if prio == "spec":
            STT_STATS["skipped"] += 1
            print("[STT] over budget, skipping speculative STT", flush=True)
            return None
        print(f"[STT] Groq over budget ({prio}), using the worker", flush=True)
        return transcribe_worker(wav_bytes)
    boundary = "----Strawberry" + uuid.uuid4().hex
    parts = []
    def add_field(name, val):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode())
    add_field("model", model)
    add_field("language", "en")
    add_field("temperature", "0")
    add_field("response_format", "verbose_json")
    # NO prompt: Whisper echoes its prompt back on noise/music. The old prompt contained the
    # wake word + "play my bedtime playlist, play Blippi", so hallucinations woke the clock
    # and started bedtime/Blippi on their own, in a loop.
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n".encode()
        + wav_bytes + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)

    t0 = time.monotonic()
    try:
        raw = groq_post(
            "/openai/v1/audio/transcriptions",
            body,
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "StrawberryClock/1.0",
            },
            timeout=10,
        )
        data = json.loads(raw.decode("utf-8"))
        txt = _whisper_text(data, model)
        STT_STATS["groq"] += 1
        print(f"[STT] {time.monotonic()-t0:.2f}s -> {txt!r}", flush=True)
        return txt
    except Exception as e:
        print(f"[STT] Groq error ({model}): {e}", flush=True)
        if getattr(e, "status", None) == 429:
            per_day = "per day" in str(e)
            with _STT_LOCK:
                _STT_COOL[model] = time.monotonic() + (1800.0 if per_day else 20.0)
            print(f"[STT] {model} rate-limited ({'per day' if per_day else 'per minute'}), resting it", flush=True)
            return transcribe_groq(wav_bytes, api_key, music_mode, prio)  # next model, or the worker
        if prio == "spec":
            return None
        return transcribe_worker(wav_bytes)  # network trouble: try the other provider once


LLM_COOLDOWN = {}  # provider name -> monotonic time it may be tried again
_LLM_LAST_T = 0.0  # monotonic time of the last successful LLM answer


_BED_MUSIC = (r"(?:(?:bed ?time|sleepy ?time|sleep(?:y|ing)?|night ?night|night ?time) "
              r"(?:music|songs?|play ?list|lullab(?:y|ies)|tunes)|lullab(?:y|ies))")
_BED_REQ = re.compile(
    r"(?:(?:hey|hi|ok|okay|um|uh|and|so|now|strawberry|please) )*"
    r"(?:(?:it's|its|it is) (?:bed ?time|time for bed)(?: now)? (?:so )?(?:please )?)?"
    r"(?P<lead>(?:can|could|will|would) (?:you|we|i) (?:please )?|i (?:want|wanna|need|would like)(?: to| you to)? "
    r"|(?:let's|lets|let us) )?"
    r"(?:(?P<verb>(?:play|put on|turn on|start|sing|hear|listen to|have|do)(?: me| us)? )?"
    r"(?:my |the |some |a |our |his |her |their )?" + _BED_MUSIC +
    r"|(?P<bare>(?:play|start|put on|turn on) (?:my |the )?bed ?time))"
    r"(?P<rest>(?: [a-z']+)*)")
_BED_POLITE = frozenset("please now strawberry time okay ok thanks thank you for me us bed".split())
_BED_NOT = frozenset("not don't dont no never stop off without isn't wasn't didn't doesn't won't can't".split())
# words that make an ask a request for music; without one the LLM's "bedtime" is not carried out
_BED_CUE = re.compile(r"\b(?:play|sing|songs?|music|lullab(?:y|ies)|play ?list|put on|turn on|start|hear|listen)\b")
_BED_QUERY = re.compile(r"(?:my |the )?(?:bed ?time|sleep|lullab\w*)(?: (?:music|songs?|play ?list|lullab\w*))?")


def is_bedtime_request(text):
    """True only when the bedtime playlist is plainly asked for: "play my bedtime music",
    "can you put on the sleep songs", "sing me a lullaby", "start bedtime", or the bare command
    "bedtime music" / "bedtime playlist" / "lullabies". The old test was the word "bedtime" (or
    "lullaby", "sleep music") anywhere, so "is it bedtime?", "after bedtime we read" and "I don't
    want bedtime" all started the playlist and put the clock in bedtime mode. Anything that is not
    a plain request goes to the LLM, which has its own rule."""
    words = " ".join(re.findall(r"[a-z']+", (text or "").lower().replace("\u2019", "'")))
    m = _BED_REQ.fullmatch(words)
    if not m:
        return False
    rest = m.group("rest").split()
    if m.group("bare") or not (m.group("lead") or m.group("verb")):
        # "start bedtime" and the bare "bedtime music": nothing but polite words may follow, so
        # "play my bedtime story" and "bedtime music is too loud" are not requests for the playlist
        return all(w in _BED_POLITE for w in rest)
    return len(rest) <= 6 and not any(w in _BED_NOT for w in rest)


def _retry_after_s(err_text, default):
    """Groq 429 text says 'Please try again in 4m42.5s' (or '7.37s'); use that, clamped to 5 s..30 min."""
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)?s", err_text or "")
    if not m:
        return default
    secs = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3) or 0)
    return max(5.0, min(1800.0, secs + 1.0))


_TOOL_ACTIONS = {"play_music", "play_video", "show_image", "draw_image", "draw_canvas", "canvas",
                 "stop_music", "next_song", "bedtime", "volume_up", "volume_down", "lookup", "none",
                 "set_timer", "set_alarm", "cancel_timer", "cancel_alarm", "timer_status"}
_TOOL_SAY = {"draw_image": "Ooh, let me draw that!", "show_image": "Here it is!", "play_music": "Here comes the music!",
             "draw_canvas": "Ta-da!", "canvas": "Ta-da!",
             "play_video": "Let's watch!", "lookup": "Ooh, let me check!", "bedtime": "Goodnight! Here's your bedtime music.",
             "next_song": "Next song!", "stop_music": "", "volume_up": "", "volume_down": "",
             "set_timer": "", "set_alarm": "", "cancel_timer": "", "cancel_alarm": "", "timer_status": ""}


def _recover_tool_call(err_body):
    """gpt-oss on Groq sometimes answers as a tool call ("Tool choice is none, but model called a
    tool", HTTP 400). The intended answer is in error.failed_generation: {"name": "assistant" | "developer" |
    "<action>", "arguments": {...}}. Returns the answer dict, or None."""
    try:
        fg = json.loads(err_body)["error"].get("failed_generation") or ""
        m = re.search(r"\{.*\}", fg, re.S)
        call = json.loads(m.group(0)) if m else None
    except Exception:
        return None
    if not isinstance(call, dict):
        return None
    args = call.get("arguments", call)
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return None
    if not isinstance(args, dict):
        return None
    name = str(call.get("name") or "")
    if "action" in args or ("say" in args and name not in _TOOL_ACTIONS):  # the whole answer, wrapped as a call to "assistant"
        out = dict(args)
    elif name in _TOOL_ACTIONS:
        qval = args.get("query", args.get("canvas", args.get("spec", args.get("seconds", args.get("time", "")))))
        out = {"action": name, "query": qval, "say": args.get("say", _TOOL_SAY.get(name, ""))}
        if args.get("canvas") is not None:
            out["canvas"] = args["canvas"]
        if args.get("type"):
            out["type"] = args["type"]
    else:
        return None
    out.setdefault("action", "none")
    out.setdefault("mood", "happy")
    if out["action"] not in _TOOL_ACTIONS or not (out.get("say") or out["action"] != "none"):
        return None
    return out


def call_llm_redundant(user_text, cfg, history, system_override=None, followup=False):
    kid = cfg.get("kid_name") or "the child"
    age = str(cfg.get("kid_age") or 4)
    playlists = ", ".join(cfg.get("playlists", {}).keys())
    now = time.localtime()
    today = time.strftime("%A, %B ", now) + str(now.tm_mday) + time.strftime(", %Y", now)
    clock_s = time.strftime("%I:%M %p", now).lstrip("0")
    # the static rules come first and the clock time last, and the wording is tight:
    # Groq's free tier allows 200K tokens/day and 8K/min per model, so every prompt token counts.
    sys_prompt = "\n".join([
        f"WHO: You are Strawberry, a friendly talking strawberry on {kid}'s bedroom display. {kid} is {age}. "
        "Expect young-child speech and mis-heard words; guess what they most likely mean.",
        "TALK: 1 or 2 short sentences, under 25 words, toddler words, warm and playful. Never scary, sad, violent or "
        "grown-up; if they ask for that, use action none and suggest something fun. No emoji. If they are scared of something, "
        "comfort them (action none); never show or draw the thing they fear.",
        "PICTURES: \"make / draw / create / do a picture of X\" = draw_image (you draw it); \"show me X\" = show_image (a real photo). "
        "If X has a potty word or a scary bit, giggle and use only the clean, safe part (\"draw daddy in the lava\" -> draw_image "
        "\"a friendly volcano\"; \"a monster that eats my teacher\" -> draw_image \"a silly monster eating a big broccoli\"). A picture "
        "request always gets a picture. If you suggest a picture, use that action with that query. Never lecture about \"happy, safe pictures\".",
        "FRAGMENTS: a single unclear word or a cut-off request (\"make\", \"can you\", \"and\") -> action none, ask what they want. "
        "Never play, show or draw a fragment.",
        "ANSWER YOURSELF (action none): everyday knowledge (animal sounds, colors, shapes, counting, simple why-questions, basic "
        "animal, space and nature facts) and well-known people, places and characters, in kid words (\"She's a singer who makes "
        "pretty songs!\"). Keep facts simple and true; never make up numbers or comparisons.",
        "ACTIONS (pick one; you have no tools, just write the JSON):",
        "- play_music: any \"play X\" or \"sing X\" that isn't a video, even if X sounds mis-heard (\"play flippy\" -> \"flippy\"). "
        f"They must say play, sing, song or music. query = X as they said it; a playlist name ({playlists}) only if they name it. Never lookup for \"play X\".",
        "- play_video: ONLY when they say watch, video, YouTube, episode, cartoon or \"show me the video\" "
        "(\"play the wheels on the bus video\"). query = the show or song name only.",
        "- show_image: they want to SEE a thing (\"show me a fire truck\", \"what does a giraffe look like\"). query = its common, "
        "singular, unambiguous name (\"Daisy Duck\", \"daisy flower\", \"Lightning McQueen\"). Never a fragment like \"s\" or \"that\"; if unclear, action none and ask.",
        "- draw_image: they want you to MAKE or DRAW a picture. query = a short, cute, kid-safe description keeping their ideas "
        "(\"a smiling puppy holding a red balloon\"). say = a quick \"Ooh, let me draw that!\".",
        ("- " + canvas_mod.CANVAS_LLM_PROMPT + " Use draw_canvas (not show_image) for concepts (letters, numbers, colors, shapes, counting, words, patterns); show_image for real things and characters.") if canvas_mod else "",
        "- stop_music, next_song, volume_up, volume_down: when they ask for exactly that.",
        "- bedtime: they ask you to play, sing or put on bedtime, sleep or night-night music, songs or lullabies, in any "
        "wording (\"play the songs for bedtime\", \"can you put on music for sleeping\"), or tell you to start bedtime. "
        "NOT for talk or questions about bedtime, bed, sleep, goodnight or being tired (\"is it bedtime?\", "
        "\"I don't want to go to bed\", \"goodnight Strawberry\", \"after bedtime we read\"): those are action none, play nothing.",
        "- set_timer (query = seconds), set_alarm (query = \"HH:MM\" 24 h, from NOW), cancel_timer, cancel_alarm, timer_status: say = \"\".",
        "- lookup: ONLY for live info (weather, news, scores, opening hours), a rare animal or thing (axolotl, pangolin, narwhal; "
        "never guess what it is), or a fact or number you truly don't know. type = weather, fact or search; query = the best "
        "Wikipedia title; say = a tiny filler like \"Ooh, let me check!\".",
        "- none: just talking or answering.",
        "EXAMPLES:",
        'what sound does a cow make -> {"say":"Moo! Cows say moo!","action":"none","mood":"silly"}',
        'who is Taylor Swift -> {"say":"She\'s a singer who makes happy, sparkly songs!","action":"none","mood":"happy"}',
        'play baby shark -> {"say":"Doo doo doo! Here comes Baby Shark!","action":"play_music","query":"baby shark","mood":"excited"}',
        'watch Bluey -> {"say":"Let\'s watch Bluey!","action":"play_video","query":"bluey","mood":"excited"}',
        'show me a fire truck -> {"say":"Here\'s a big red fire truck!","action":"show_image","query":"fire truck","mood":"excited"}',
        'make a picture of a dragon pooping in my toys -> {"say":"Hee hee, silly! Let me draw a dragon!","action":"draw_image","query":"a baby dragon playing with toys","mood":"silly"}',
        'make -> {"say":"What should I make?","action":"none","mood":"happy"}',
        'is it raining -> {"say":"Let me peek outside!","action":"lookup","query":"weather","type":"weather","mood":"happy"}',
        'OUTPUT: strict JSON only, no markdown: {"say":"...","action":"...","query":"...","type":"...","mood":"happy|excited|sleepy|silly"} (leave out empty query/type)',
    ])
    if system_override:
        sys_prompt = system_override
    if followup:  # heard without the wake word, right after an answer
        sys_prompt += (
            "\nFOLLOW-UP CHECK: heard WITHOUT the wake word, just after your answer; grown-ups often talk nearby. "
            'Add "addressed": true ONLY if it plainly continues your chat: it answers your question, asks about what you said, '
            'or is a simple child request (a song, a picture, an animal sound, "again", "why?"). '
            '"addressed": false for grown-ups talking or on the phone (pet names like honey or babe, plans, errands, shopping, '
            "work, money, schedules, him/her/he/she, TV or radio), talk ABOUT you instead of to you (\"how do we talk to it\", "
            "\"it makes music and photos\"), a grown-up talking to the child (\"you want to go potty?\", \"be careful\"), "
            "babble or fragments (\"eh eh eh\", \"and\"), or anything that "
            'isn\'t a sensible reply to you. When unsure, false. If false: say "" and action "none". '
            "If they only comment on what's showing (\"look, a pickle\", \"I don't know\"), reply in a few words, action none; "
            "never repeat the same picture or song unless they ask again. "
            'Examples: "did you remember the bread" -> false. "can you call them back at five" -> false. "wait, it listens and shows pictures" -> false. "what about a cow" -> true. "play it again" -> true.'
        )
    if not system_override:
        sys_prompt += f"\nNOW: {today}, {clock_s}."  # last, so the long prefix above stays identical between calls
    global _LLM_LAST_T
    # Only the last 2 exchanges, and none after a long gap (a new chat doesn't need the old one).
    # one exchange (2 messages) for a new request, two for a follow-up that continues the chat.
    n_hist = int(cfg.get("llm_history_followup", 4) if followup else cfg.get("llm_history_messages", 2))
    recent = (history[-n_hist:] if n_hist > 0 else []) if time.monotonic() - _LLM_LAST_T < 600 else []
    messages = [{"role": "system", "content": sys_prompt}] + recent + [{"role": "user", "content": user_text}]

    providers = []
    if cfg.get("groq_api_key"):
        # Fastest free model first (20B ~0.25s on keep-alive connection!), then 120B
        providers.append(("Groq-20B", "groq", cfg["groq_api_key"], "openai/gpt-oss-20b", {"reasoning_effort": "low"}))
        providers.append(("Groq-120B", "groq", cfg["groq_api_key"], "openai/gpt-oss-120b", {"reasoning_effort": "low"}))
    llm_url = cfg.get("llm_worker_url") or (cfg.get("stt_worker_url") or "").rsplit("/stt", 1)[0] + "/llm"
    if cfg.get("stt_worker_key") and llm_url.startswith("https://"):
        # Cloudflare Workers AI gpt-oss-20b behind the strawberry-stt Worker. ~30 neurons a turn,
        # from the 10k/day free pool shared with drawing and STT, so it only runs when Groq is resting.
        providers.append(("Workers-AI", llm_url, cfg["stt_worker_key"], "@cf/openai/gpt-oss-20b", {}))
    if cfg.get("openrouter_api_key"):
        providers.append(("OpenRouter-Free", "https://openrouter.ai/api/v1/chat/completions", cfg["openrouter_api_key"], "openrouter/free", {}))
    if cfg.get("nvidia_api_key"):
        providers.append(("NVIDIA-Nemotron", "https://integrate.api.nvidia.com/v1/chat/completions", cfg["nvidia_api_key"], "nvidia/nemotron-3.5-lightning-30b-a3b", {"chat_template_kwargs": {"enable_thinking": False}}))
        providers.append(("NVIDIA-Gemma4", "https://integrate.api.nvidia.com/v1/chat/completions", cfg["nvidia_api_key"], "google/gemma-4-31b-it", {}))

    for name, url, key, model, extra in providers:
        if time.monotonic() < LLM_COOLDOWN.get(name, 0.0):
            continue  # rate-limited recently: don't spend a round trip on it every turn
        req_obj = {
            "model": model,
            "messages": messages,
            "temperature": 0.6,
            "max_tokens": 260,
        }
        req_obj.update(extra)
        if url == "groq" and cfg.get("groq_json_mode") and not system_override:
            req_obj["response_format"] = {"type": "json_object"}  # off until 20 replayed asks pass
        payload = json.dumps(req_obj).encode("utf-8")
        hdrs = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "StrawberryClock/1.0",
        }
        if name == "Workers-AI":
            hdrs = {"X-Strawberry-Key": key, "Content-Type": "application/json", "User-Agent": "StrawberryClock/1.0"}
        t0 = time.monotonic()
        try:
            if url == "groq":
                raw = groq_post("/openai/v1/chat/completions", payload, hdrs, timeout=10)
            else:
                req = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=8 if name == "Workers-AI" else 12) as resp:
                    raw = resp.read()
            data = json.loads(raw.decode("utf-8"))
            content = (data["choices"][0]["message"].get("content") or "").strip()
            if not content:
                print(f"[LLM] {name} empty content, trying next", flush=True)
                continue
            u = data.get("usage") or {}
            m = re.search(r"\{.*\}", content, re.S)
            if m:
                parsed = json.loads(m.group(0))
                _LLM_LAST_T = time.monotonic()
                print(f"[LLM] {name} OK ({time.monotonic()-t0:.2f}s, tokens in={u.get('prompt_tokens')} out={u.get('completion_tokens')}): {parsed}", flush=True)
                return parsed
            return {"say": content[:140], "action": "none", "query": "", "mood": "happy"}
        except Exception as e:
            if getattr(e, "status", None) == 400 and "failed_generation" in getattr(e, "body", ""):
                parsed = _recover_tool_call(e.body)
                if parsed is not None:
                    _LLM_LAST_T = time.monotonic()
                    print(f"[LLM] {name} OK via failed_generation ({time.monotonic()-t0:.2f}s): {parsed}", flush=True)
                    return parsed
            print(f"[LLM] {name} failed: {e}", flush=True)
            if "429" in str(e):  # rest it for as long as the 429 says (per day: up to 30 min; per minute: seconds)
                body = ""
                try:
                    body = e.read().decode("utf-8", "replace")[:400] if hasattr(e, "read") else ""
                except Exception:
                    pass
                txt = f"{e} {body}"
                wait = _retry_after_s(txt, 1800.0 if "per day" in txt or "(TPD)" in txt or "(RPD)" in txt else 60.0)
                LLM_COOLDOWN[name] = time.monotonic() + wait
                print(f"[LLM] {name} resting {wait:.0f}s", flush=True)
            continue

    return {"say": "Oops, my brain is taking a tiny nap! Try tapping Music!", "action": "none", "query": "", "mood": "happy"}


LOOKUP_FAIL = "Hmm, I'm not sure. Let's ask a grown-up!"


def answer_with_lookup(user_text, kind, query, cfg, speak, filler=""):
    """Fetch web info, then a 2nd LLM call phrases it for a toddler. Speaks a filler meanwhile.
    If the facts are missing or don't answer it, a last LLM-only try answers from general
    knowledge (never for weather or live info). Returns (say, mood). Never raises."""
    kind = (kind or "fact").lower()
    if kind not in ("weather", "fact", "search"):
        kind = "fact"
    kid = cfg.get("kid_name") or "a child"
    age = str(cfg.get("kid_age") or 4)
    talk = (
        f"WHO: You are Strawberry, a sweet, cheerful friend talking to {kid}, who is {age} years old.\n"
        "HOW TO TALK: 1 or 2 very short sentences, under 25 words, words a young child knows. Round numbers. "
        "Never scary, sad, violent or grown-up (no blood, dying, attacks, danger); eating and hunting fish is fine said gently.\n"
    )
    out_fmt = 'OUTPUT: strict JSON only: {"say": "...", "mood": "happy|excited|sleepy|silly"}'
    t0 = time.monotonic()
    out = {}

    def _phrase(info):
        sys_p = (
            talk
            + "TASK: answer their question using ONLY the facts below. Only use numbers that appear in the facts; never invent numbers "
            "or comparisons. For weather: say the temperature, what it's like outside, and a tip like a coat or boots. "
            f"If the facts don't answer the question, say exactly: {LOOKUP_FAIL}\n"
            + out_fmt + f"\nFACTS ({info.get('type')}): {info['text'][:1800]}"
        )
        return call_llm_redundant(user_text, cfg, [], system_override=sys_p)

    def _own_knowledge():
        sys_p = (
            talk
            + "TASK: answer from what you already know if it's a well-known person, place, thing, animal or character. "
            "Do NOT guess live or changing info (weather, scores, news, today's events, opening hours) or anything you're unsure of; "
            f"for those say exactly: {LOOKUP_FAIL}\n" + out_fmt
        )
        return call_llm_redundant(user_text, cfg, [], system_override=sys_p)

    def _ok(say):
        return say and "tiny nap" not in say and "ask a grown" not in say.lower()

    def _work():
        try:
            info = weblookup.lookup(kind, query or user_text, cfg, question=user_text) if weblookup else None
            t1 = time.monotonic()
            print(f"[Lookup] {kind} {query!r} fetched ({t1-t0:.2f}s): {(info or {}).get('text', '')[:160]!r}", flush=True)
            res = _phrase(info) if info and info.get("text") else {}
            say = (res.get("say") or "").strip()
            if not _ok(say) and kind == "weather" and info:
                w = info.get("data") or {}  # LLMs down: answer from the numbers
                if w.get("temp_f") is not None:
                    say, res = f"It's {w['temp_f']} degrees and {w.get('conditions', 'cloudy')} outside!", {"mood": "happy"}
            if not _ok(say) and kind != "weather":
                res = _own_knowledge()
                say = (res.get("say") or "").strip()
                print(f"[Lookup] facts didn't answer; own-knowledge try: {say!r}", flush=True)
            if _ok(say):
                out["say"], out["mood"] = say, res.get("mood") or "happy"
            print(f"[Lookup] done ({time.monotonic()-t1:.2f}s phrasing, {time.monotonic()-t0:.2f}s total)", flush=True)
        except Exception as e:
            print(f"[Lookup] failed: {e}", flush=True)

    worker = threading.Thread(target=_work, daemon=True)
    worker.start()
    if not filler:
        filler = "Let me peek outside!" if kind == "weather" else "Ooh, let me check!"
    speak(filler)  # overlaps with the fetch so the wait feels short
    update_state(mode="thinking", caption="Let me look...")
    worker.join(14)
    if "say" not in out:
        return LOOKUP_FAIL, "happy"
    return out["say"], out["mood"]


def _stop_arecord(proc):
    """SIGKILL, not SIGTERM: if we stopped reading (during STT), arecord is blocked writing to a
    full pipe and ignores SIGTERM, so terminate()+wait(1) always cost a full second (measured)."""
    try:
        proc.kill()
        proc.wait(timeout=1)
    except Exception:
        pass


def _is_echo(txt, last_say):
    """the mic caught the tail of Strawberry's own reply."""
    a = set(re.findall(r"[a-z']+", (txt or "").lower()))
    b = set(re.findall(r"[a-z']+", (last_say or "").lower()))
    return len(a) >= 2 and len(a & b) / len(a) >= 0.6


def _self_echo(txt):
    """True if txt is Strawberry's own current/just-finished speech or the playing song title
    (no self-loops: "I'm a strawberry!" must not wake it)."""
    ref = ECHO_REF["text"] if time.monotonic() < ECHO_REF["until"] else ""
    if STATE.get("song_title"):
        ref += " " + str(STATE.get("song_title"))
    if not ref.strip():
        return False
    if _is_echo(txt, ref):
        return True
    # "Hi hi! I'm Strawberry" -> mic heard "Strawberry." -> it woke itself and cut its own
    # answer off. One or two words that all came out of its own mouth just now are echo too.
    a = set(re.findall(r"[a-z']+", (txt or "").lower()))
    b = set(re.findall(r"[a-z']+", ref.lower()))
    # Only for its own name: a one-word answer to "a dog or a cat?" must still get through.
    return 1 <= len(a) <= 2 and a <= b and bool(a & {"strawberry", "strawberries", "berry"})


def _strip_wake(txt, wake_words):
    """Drop leading wake words ("Hey Strawberry. Hey Strawberry. What..." -> "what ...")."""
    t = txt
    for n in range(3):
        low = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (t or "").lower())).strip()
        span = _wake_span(low, wake_words)
        if span is None:
            k = _fuzzy_lead(low.split())  # "hey stawbewy play bluey" -> "play bluey"
            if k:
                t = _WAKE_TAIL_RE.sub("", " ".join(low.split()[k:]))
            break
        # only a wake word at the START goes. "draw a strawberry" after "Hey Strawberry"
        # used to be stripped to nothing (the old test allowed up to 3 words before the name).
        ok_before = _WAKE_LEAD_IN if n == 0 else _WAKE_LEAD_IN - {"a", "my"}
        if any(w not in ok_before for w in low[:span[0]].split()):
            break
        t = _WAKE_TAIL_RE.sub("", low[span[1]:].strip())
    return t


# Whisper puts a period on half-thoughts ("I want.", "Tell me about the."): a sentence ending in one
# of these words isn't finished, so keep listening while the child thinks.
_DANGLING = {"a", "an", "the", "and", "or", "but", "so", "because", "to", "of", "for", "with", "about",
             "my", "your", "his", "her", "i", "i'm", "want", "wanna", "is", "are", "can", "could", "if",
             "um", "uh", "umm", "like", "in", "on", "at", "some", "more", "see", "play", "show", "tell",
             "hear", "watch", "get", "find", "sing", "read",
             # kids pause after these mid-sentence ("I don't | know", "where | is")
             "where", "when", "don't", "gonna", "going", "make", "draw", "put", "give", "need", "then"}
# A request that is only one of these verbs is cut off ("Hey Strawberry, make...").
_FRAGMENT_VERBS = {"make", "do", "draw", "can", "could", "will", "would", "let", "lets", "let's", "put", "have"}
# "Can you show me?" is a question mark on a half-thought too.
_NEEDS_OBJECT = {"show", "tell", "give", "get", "find", "play", "sing", "read", "bring"}
# Whisper's favourite inventions on noise. In the follow-up window they're dropped unless
# Strawberry just asked a question (then "yes" / "okay" is a real answer).
_FOLLOWUP_FILLERS = {"thank you", "thanks", "thank you very much", "okay", "ok", "i'm sorry", "sorry", "so",
                     "bye", "bye bye", "you", "yeah", "yes", "no", "um", "uh", "hmm", "mm", "oh", "wow", "cool"}


_COMMAND_WORDS = {"stop", "hey", "hi", "no", "pause", "quiet", "shush", "shh", "enough", "off", "wait", "turn",
                  "volume", "next", "skip", "louder", "softer", "strawberry", "strawberries", "berry"}


def _maybe_command(txt, cfg):
    """could this (start of a) burst be someone talking to Strawberry over the music?"""
    words = set(re.findall(r"[a-z']+", (txt or "").lower()))
    return bool(words & _COMMAND_WORDS) or match_wake_word(txt or "", cfg.get("wake_words", ["strawberry"]))[0]


def _is_babble(norm):
    """toddler sounds in the follow-up window ("eh eh eh", "pffft", "and", "hey") kept
    getting answers, and each answer reopened the window."""
    words = norm.split()
    if not words:
        return True
    if len(set(words)) == 1 and len(words) >= 2:
        return True  # "eh eh eh eh"
    if len(words) == 1:
        w = words[0]
        return (not re.search(r"[aeiouy]", w) or len(w) <= 2 or w in _DANGLING
                or w in {"hey", "hi", "hello", "huh", "first", "and", "then", "eh", "ah", "ooh", "oops", "boom"})
    return False


def _is_cut_off(txt, rest):
    """the request after the wake word stops mid-thought ("make...", "can you")."""
    t = (txt or "").strip()
    words = re.findall(r"[a-z']+", (rest or "").lower())
    if not words:
        return False
    if t.endswith("...") or t.endswith("\u2026") or words[-1] in _DANGLING:
        return True
    return len(words) <= 3 and words[-1] in _FRAGMENT_VERBS


def _wake_body(txt, strip_wake):
    """txt minus the wake word. strip_wake: None, the wake-word list, or a function (detector path)."""
    if not strip_wake:
        return txt
    return strip_wake(txt) if callable(strip_wake) else _strip_wake(txt, strip_wake)


_BARE_STEM = re.compile(r"^(?:show|make|draw|give|find|play|sing|tell)(?: me| us)?(?: a| an| the| some)?"
                        r" (?:picture|photo|drawing|image|video|song|story)$")


def _clock_volume(direction):
    """Step the volume with the base image's clock-volume helper; a missing helper is not a crash."""
    try:
        subprocess.call(["/usr/local/bin/clock-volume", direction], stderr=subprocess.DEVNULL)
    except OSError as e:
        print(f"[VOLUME] clock-volume failed: {e}", flush=True)


def _bare_stem(words):
    """"Show me a picture." is a finished sentence to Whisper, but the child is about to say of what."""
    return bool(_BARE_STEM.match(" ".join(words)))


def _ends_sentence(txt, strip_wake=None):
    """Whisper punctuated a finished sentence of 2+ words (not counting a leading wake word)."""
    t = (txt or "").strip()
    if t[-1:] not in (".", "?", "!") or t.endswith("..."):
        return False
    body = _wake_body(t, strip_wake)
    words = re.findall(r"[a-z']+", body.lower())
    if words and words[-1] in _DANGLING:
        return False
    if len(words) >= 2 and words[-1] == "me" and words[-2] in _NEEDS_OBJECT:
        return False
    if _bare_stem(words):
        return False
    return len(body.split()) >= 2


def _unfinished(txt, strip_wake=None):
    """the transcript so far stops mid-phrase ("picture of my daddy in the", "Can you make a",
    no closing punctuation, "..."), so this pause gets the longer question_pause_dangling_seconds.
    A bare stem ("Show me a picture.") is not unfinished: it waits the normal pause."""
    t = (txt or "").strip()
    if not t:
        return False
    words = re.findall(r"[a-z']+", _wake_body(t, strip_wake).lower())
    if not words:
        return False
    if t[-1:] not in (".", "?", "!") or t.endswith("...") or t.endswith("\u2026"):
        return True
    return words[-1] in _DANGLING


TIMERS = None  # the timers.Engine, set up in main()
CANCEL_LISTEN = threading.Event()  # the X on the screen was tapped; record_from_stream returns empty


def record_from_stream(proc, chunk_bytes, noise_floor, silence_s=0.95, max_s=8.0, pre=None, ignore_s=0.4,
                       api_key=None, spec_after_s=0.3, pre_voiced=0, strip_wake=None, start_wait_s=4.0,
                       early_s=0.7, dangling_s=2.4):
    """Record the question from the ALREADY-OPEN ambient arecord (no reopen, so no ~0.5 s deaf gap
    right after the chime). The first ignore_s doesn't count as speech: that's the chime bleeding
    into the mic. Returns (wav_bytes, text_or_None); wav is b"" if nobody spoke.

    With api_key, STT starts speculatively after spec_after_s of silence. If Whisper hands back a
    finished sentence and nobody has spoken since, we stop waiting for the full silence_s.
    wait up to start_wait_s for them to start; max_s counts from their first word.
    early accept only after early_s of silence; a transcript that stops mid-phrase stretches
    this pause to dangling_s; any speech after the snapshot makes it stale."""
    samples = list(pre) if pre else []
    spec = None
    spec_launches = 0
    thresh = max(180.0, min(noise_floor, 220.0) * 2.2)  # steady room noise up to ~480 RMS still ends
    voiced = pre_voiced  # speech already in the pre-roll ("Hey Strawberry, what...")
    heard = pre_voiced >= 2  # one stray chunk after "Hey Strawberry" isn't them starting
    silent_t = 0.0
    elapsed = 0.0
    last_voice = time.monotonic()
    first_voice_at = 0.0 if heard else None
    wait_from = 0.0
    wake_only = 0
    while first_voice_at is None or elapsed - first_voice_at < max_s:
        if CANCEL_LISTEN.is_set():
            print("[CANCEL] X tapped, dropping the question", flush=True)
            if spec is not None:
                spec["stale"] = True
            return b"", None
        raw = proc.stdout.read(chunk_bytes)
        if not raw:
            break
        chunk, rms, _ = mic_convert(raw, echo_cancel=time.monotonic() < CHIME_UNTIL[0])
        samples.extend(chunk)
        elapsed += 0.1
        if elapsed <= ignore_s:
            continue
        if rms > thresh:
            voiced += 1
            if voiced >= 2 and not heard:  # one loud chunk (chime tail, a bump) isn't them starting
                heard = True
                first_voice_at = elapsed
            silent_t = 0.0
            last_voice = time.monotonic()
            if spec is not None:  # the child spoke after the snapshot, so its text misses that part
                spec["stale"] = True
                spec = None
        elif heard:
            silent_t += 0.1
            if api_key and spec is None and spec_launches < 4 and voiced >= 2 and silent_t >= spec_after_s:
                spec_launches += 1
                spec = {"stale": False, "txt": None, "done": threading.Event(), "wav": b"", "voiced_after": 0}

                def _run(sp=spec, snap=list(samples)):
                    try:
                        sp["wav"] = samples_to_normalized_wav(snap)
                        sp["txt"] = transcribe_groq(sp["wav"], api_key, prio="q")
                    finally:
                        sp["done"].set()
                threading.Thread(target=_run, name="spec-q-stt", daemon=True).start()
            if (spec is not None and spec["done"].is_set() and silent_t >= early_s - 0.01
                    and _ends_sentence(spec["txt"], strip_wake)):
                print(f"[T] question accepted early at {silent_t:.1f}s silence", flush=True)
                break
            if (strip_wake and wake_only < 2 and spec is not None and spec["done"].is_set()
                    and spec["txt"] is not None
                    and not re.findall(r"[a-z']+", _wake_body(spec["txt"], strip_wake).lower())):
                # so far only the wake word (or its clipped tail, or the chime) was heard.
                # That isn't their question: forget it and wait the full start time for them to ask.
                wake_only += 1
                print(f"[T] only the wake word so far ({spec['txt']!r}), still listening", flush=True)
                heard, voiced, first_voice_at, silent_t, spec = False, 0, None, 0.0, None
                wait_from = elapsed
                continue
            limit = silence_s
            if spec is not None and spec["done"].is_set() and _unfinished(spec["txt"], strip_wake):
                limit = max(silence_s, dangling_s)  # "...my daddy in the" | (0.9 s) | "lava"
            if silent_t >= limit - 0.01:
                break
        elif elapsed - wait_from >= start_wait_s:
            break
    if voiced < 2:
        print(f"[REC] no speech heard (voiced={voiced}, thresh={thresh:.0f}), skipping STT", flush=True)
        return b"", None
    LAT_REF["q_end"] = last_voice
    if spec is not None:
        spec["done"].wait(6.0)
        if spec["txt"] is not None:
            return spec["wav"], spec["txt"]
    return samples_to_normalized_wav(samples), None


# tails Whisper leaves after a wake-word match: "Hey Strawberries" matched "hey straw" and
# showed a picture of "berries"; "Strawberry's not doing..." left "s" and showed a picture of "s".
_WAKE_TAIL_RE = re.compile(r"^(?:s|es|ies|ys|berries|berrys|berry|bery|beries|bewwy|bewwies|bewy|bry|ry|ries)\b\s*")
_WAKE_LEAD_IN = {"hey", "hi", "hello", "ok", "okay", "oh", "yo", "um", "uh", "and", "a", "my", "so"}


def match_wake_word(text, wake_words):
    low = re.sub(r"[^a-z0-9\s]", " ", text.lower()).strip()
    low = re.sub(r"\s+", " ", low)
    for ww in wake_words:
        if ww in low:
            idx = low.find(ww)
            rest = _WAKE_TAIL_RE.sub("", low[idx + len(ww):].strip())
            # Wake word in the middle of a sentence ("can you tell Strawberry to do that picture"):
            # the words before it are part of the request, so keep the whole sentence.
            lead = [w for w in low[:idx].split() if w not in _WAKE_LEAD_IN]
            if len(lead) >= 2 and rest:
                return True, low
            return True, rest
    return False, low


# Talk that merely mentions the fruit ("are these strawberries?", "strawberry milk") woke the
# clock and it drew a strawberry nobody asked for. The word alone isn't a call. Whisper-path wakes
# now need the name to be CALLED: greeted ("hey strawberry"), first in a sentence, or closing a request.
_WAKE_GREET = {"hey", "hi", "hello", "ok", "okay", "yo", "hay", "high"}
_WAKE_ARTICLES = {"a", "an", "the", "my", "your", "this", "that", "some", "little", "big"}
_REQ_FIRST = {"play", "show", "draw", "make", "sing", "tell", "read", "find", "stop", "turn", "put", "give",
              "please", "pause", "skip", "next", "let", "lets", "what", "whats", "who", "where", "why", "how", "do"}
_REQ_PAIRS = {("can", "you"), ("could", "you"), ("will", "you"), ("would", "you"), ("i", "want"), ("i", "wanna"),
              ("i", "need"), ("can", "i"), ("can", "we")}
_NOT_REQ_END = {"is", "are", "was", "want", "wants", "like", "likes", "have", "has", "eat", "eats", "more", "some",
                "of", "for", "and", "with", "said", "say", "says"}


def _request_like(words):
    words = list(words)
    while words and words[0] in _WAKE_LEAD_IN:
        words.pop(0)
    if not words:
        return False
    return words[0] in _REQ_FIRST or tuple(words[:2]) in _REQ_PAIRS


def _wake_span(s, wake_words):
    """(start, end) of the first wake word in normalized s (overlapping variants merged), or None."""
    hits = sorted((s.find(ww), s.find(ww) + len(ww)) for ww in wake_words if ww in s)
    if not hits:
        return None
    start, end = hits[0]
    for a, b in hits[1:]:
        if a <= end:
            end = max(end, b)
    # "Sopberry." / "Ssitrawberry.": Whisper's spellings of the name hold "berry" mid-word
    return s.rfind(" ", 0, start) + 1, end


def wake_intent(text, wake_words):
    """Whisper-path wake decision: (called, request). Looser match_wake_word stays for stripping."""
    matched, rest = match_wake_word(text, wake_words)
    if not matched:
        fz = _fuzzy_wake(text)
        return (True, fz) if fz is not None else (False, rest)
    sents = []
    for part in re.split(r"[.?!]+", text):
        n = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", part.lower())).strip()
        if n:
            sents.append(n)
    for i in range(len(sents) - 1, -1, -1):
        s = sents[i]
        span = _wake_span(s, wake_words)
        if span is None:
            continue
        before = s[:span[0]].split()
        after = _strip_wake(_WAKE_TAIL_RE.sub("", s[span[1]:].strip()), wake_words)
        later = " ".join(sents[i + 1:])
        greeted = s[span[0]:span[1]].split()[0] in _WAKE_GREET or (bool(before) and before[-1] in _WAKE_GREET)
        sw = s[span[0]:span[1]].split()
        tail_word = re.match(r"\w*", s[span[1]:]).group(0)
        if re.fullmatch(r"star(?:ry|t\w*|s|fish|light|ling)", sw[-1] + tail_word):
            continue  # "Hey, starry night." matched the "hey star" wake word
        if (not greeted and not [w for w in before if w not in _WAKE_LEAD_IN]
                and re.match(r"\s*(?:s|is|isn t|isnt|was|wasn t|has|doesn t|don t|can t)\b", s[span[1]:])
                and not re.search(r"(?:berry|berries|barry|bewy|bery|bry)\s*,", text.lower())
                and not _request_like(re.sub(r"^\s*s\b", "", s[span[1]:]).split())):
            continue  # "Strawberry's not doing that picture." is about her, not to her
        if set(sw) <= _GREETED_ONLY and not (before and before[-1] in ("hey", "hi", "hello", "hay", "high")):
            continue  # bare "berry"/"barry" needs hey/hi/hello ("Ok berry." / "Barry is coming over.")
        if not greeted and ( (len(sw) == 1 and (sw[0] in _BERRY_FRUITS or (
                re.search(r"(?:berry|berries|barry)$", sw[0]) and _edit_dist(_sound_norm(sw[0]), _NAME_N) > 4)))):
            continue  # "Barry is coming over." / "blueberry pie" alone is not a call
        lead = [w for w in before if w not in _WAKE_LEAD_IN]
        article = bool(before) and before[-1] in _WAKE_ARTICLES
        if greeted or (not lead and not article):
            req = (after + " " + later).strip()
            if not req and not greeted and i > 0:
                prev = [w for w in sents[i - 1].split() if w not in _WAKE_LEAD_IN]
                if 2 <= len(prev) <= 12:
                    return True, sents[i - 1]  # "Play my bedtime music. Strawberry."
            return True, req
        if not lead:  # "a strawberry ...": Whisper's mis-heard "hey" only if a request follows
            req = (after + " " + later).strip()
            if _request_like(req.split()):
                return True, req
            continue
        if before[-1] in ("tell", "ask") and after:
            return True, s  # "can you tell Strawberry to do that picture"
        if (not after and not article and len(lead) >= 2 and _request_like(lead)
                and lead[-1] not in _NOT_REQ_END):
            return True, " ".join(before)  # "play my bedtime music, Strawberry"
    fz = _fuzzy_wake(text)
    return (True, fz) if fz is not None else (False, rest)


# Whisper's spellings of a toddler's "hey strawberry" that no fixed list catches ("Hey
# Stawbewy", "hi strawbery", "hey dawberry", "Hey, stronger.", "He's stubby."). Rules:
# a greeting (hey/hi/hello/ok/okay) and then one or two words near
# "strawberry" after sound normalization, or a known garble; ungreeted near-forms only at the start
# and followed by a request. Ordinary English ("Stay strong, dude", "Yeah, very") is not matched.
_FUZZY_GREET = {"hey", "hi", "hello", "ok", "okay"}
_GREETED_ONLY = {"berry", "barry", "berries"}
_BERRY_FRUITS = {"blueberry", "blueberries", "raspberry", "raspberries", "cranberry", "cranberries", "gooseberry",
                 "blackberry", "blackberries", "elderberry", "mulberry", "huckleberry", "boysenberry"}
_GREETED_GARBLES = {"stubby", "stronger", "starberry", "strawbry", "berry", "barry"}


def _sound_norm(w):
    w = re.sub(r"(.)\1+", r"\1", w.replace("'", ""))
    return w.replace("w", "r").replace("ph", "f")


_NAME_N = _sound_norm("strawberry")


def _edit_dist(a, b, cap=3):
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _name_like(tokens):
    """One or two tokens that sound like "strawberry" (edit distance <= 2 after normalization)."""
    j = "".join(tokens)
    return len(j) >= 6 and _edit_dist(_sound_norm(j), _NAME_N) <= 2


def _fuzzy_lead(words):
    """Index just past a leading fuzzy call ("hey stawbewy", "the child s stubby", "strawbry"), or 0.
    words: normalized tokens (apostrophes split off, as match_wake_word does)."""
    i = 0
    while i < len(words) and words[i] in ("oh", "um", "uh", "so", "and"):
        i += 1
    w = words[i:]
    if not w:
        return 0
    g = None
    if w[0] in _FUZZY_GREET:
        g = 1
    else:  # "heystrawberry", "histawbewy"
        m = re.match(r"(hey|hi|hello)(\w{6,})$", w[0])
        if m and (_name_like([m.group(2)]) or m.group(2) in _GREETED_GARBLES):
            return i + 1
    if g is not None:
        if len(w) > 1 and w[1] in _GREETED_GARBLES and w[0] in ("hey", "hi", "hello"):
            return i + 2  # "Okay, stronger now." is not a call: ok/okay only before a near-"strawberry"
        if len(w) > 2 and _name_like(w[1:3]) and not _name_like(w[1:2]):
            return i + 3
        if len(w) > 1 and _name_like(w[1:2]):
            return i + 2
        return 0
    if w[:3] == ["he", "s", "stubby"]:
        return i + 3
    if _name_like(w[:1]):
        return i + 1
    if len(w) > 1 and _name_like(w[:2]) and len(w[0]) >= 3 and len(w[1]) >= 3:
        return i + 2
    return 0


def _fuzzy_wake(text):
    """Request text after a fuzzy call, or None. Only checked where the exact wake words found nothing."""
    for part in re.split(r"[.?!]+", text or ""):
        words = re.sub(r"[^a-z0-9\s]", " ", part.lower()).split()
        if words:
            break
    else:
        return None
    k = _fuzzy_lead(words)
    if not k:
        return None
    all_words = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower()).split()
    first = re.sub(r"[^a-z0-9\s]", " ", part.lower()).split()
    rest = " ".join(all_words[k:])
    rest = _WAKE_TAIL_RE.sub("", rest).strip()
    greeted = any(t in _FUZZY_GREET for t in first[:k]) or bool(re.match(r"(?:hey|hi|hello)\w", first[0]))
    if "stubby" in first[:k] and not greeted:
        if rest and not _request_like(rest.split()):
            return None  # "He's stubby." only alone or before a request
    elif not greeted and not _request_like(rest.split()):
        return None  # an ungreeted near-name needs a request right after it (false-wake protection)
    return rest


_WAKE_GARBLE_RE = re.compile(r"(?:err?y|arr?y|ury|awby|ubby|obby)$")


def _after_wake(txt, wake_words):
    """Detector path: the wake word was certainly said, so the request is what follows it.
    The pre-roll can also hold the tail of someone else's sentence or of Strawberry's own answer
    ("What should I... Barry, make a photo"). If Whisper garbled a clipped wake word into
    "Mary." / "I'll vary." there is no request yet."""
    low = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (txt or "").lower())).strip()
    span = _wake_span(low, wake_words)
    if span is not None:
        return _strip_wake(_WAKE_TAIL_RE.sub("", low[span[1]:].strip()), wake_words)
    words = re.findall(r"[a-z']+", (txt or "").lower())
    if 1 <= len(words) <= 2 and _WAKE_GARBLE_RE.search(words[-1]):
        return ""
    return txt or ""


def _preroll(ring_long, t_from):
    """Samples of the unbroken run of (t, chunk) pairs at the end of ring_long, not older than t_from."""
    out, prev = [], None
    for t, ch in reversed(ring_long):
        if t < t_from or (prev is not None and prev - t > 0.3):
            break
        out.append(ch)
        prev = t
    return [x for ch in reversed(out) for x in ch]


# sentences Whisper invents from room noise on this clock (23x, 10x, 17x in one evening's
# log). One landed in the follow-up window and got an answer.
# grown-ups talking near the clock right after a reply were answered as
# if they were the child ("How do we talk to it?", "...You want to go potty?").
# Talk ABOUT the clock ("it", in the third person) and long rambling sentences are
# not follow-ups; a real follow-up from a toddler is short.
_SIDE_TALK_RE = re.compile(
    r"\b(?:talk|talking|speak|listen|play|say|said) (?:to|with) it\b"
    r"|\bit (?:makes|hears|knows|does|doesn't|didn't|can|can't|won't|just|also|is listening|heard|thinks|thought)\b"
    r"|\bso it\b|\btell (?:it|him|her)\b|\byou want to go potty\b")


def _followup_side_talk(norm):
    words = norm.split()
    if _SIDE_TALK_RE.search(norm):
        return True
    return len(words) >= 18 and not _request_like(words)


_FOLLOWUP_HALLUCINATIONS = {
    "what does the difference between the two and the two", "what do you think", "what is the name",
    "what does the name mean", "i'm going to go to the next one", "i'm going to go", "what", "clip",
    "click click click",
}


def record_utterance(cfg, noise_floor=100.0):
    """Tap path: open the mic and record the question with the same rules as after the wake word. Returns (wav_bytes, text_or_None); wav is b"" if
    nobody spoke."""
    proc = subprocess.Popen(
        ["arecord", "-q", "-D", "hw:0,1", "-f", "S32_LE", "-r", "48000", "-c", "2", "-t", "raw"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    chunk_bytes = 38400  # 100 ms of 48 kHz S32_LE stereo
    try:
        proc.stdout.read(chunk_bytes * 2)  # skip the 200 ms ADC settle click
        return record_from_stream(
            proc, chunk_bytes, noise_floor,
            silence_s=float(cfg.get("question_pause_seconds", 1.6)),
            max_s=float(cfg.get("max_record_seconds", 10.0)),
            start_wait_s=float(cfg.get("question_start_wait_seconds", 7.0)),
            api_key=cfg.get("groq_api_key") or None,
            early_s=float(cfg.get("question_early_accept_seconds", 0.7)),
            dangling_s=float(cfg.get("question_pause_dangling_seconds", 2.4)),
            ignore_s=0.2,
        )
    finally:
        _stop_arecord(proc)


def main():
    tts = PiperTTS()
    music = MusicPlayer()
    music.on_fail = lambda: (tts.speak("Hmm, that song won't play right now. Let's try a different one!"),
                             update_state(mode="idle", caption=""))
    threading.Thread(target=lambda: [_render_chime(k) for k in ("wake", "done", "music", "error")], daemon=True).start()
    _raw_speak = tts.speak

    def _speak_tracked(text):
        now = time.monotonic()
        prev = ECHO_REF["text"] if now < ECHO_REF["until"] else ""
        ECHO_REF["text"], ECHO_REF["until"] = (prev + " " + (text or "")).strip(), float("inf")
        try:
            return _raw_speak(text)
        finally:
            ECHO_REF["until"] = time.monotonic() + 2.5

    tts.speak = _speak_tracked
    history = []
    followup_until = 0.0
    followup_from = 0.0
    followup_wall = 0.0  # wall-clock end of the real window (ui.py reads followup_until)
    pending_cmd = None
    cmd_lock = threading.Lock()

    hb_beat("assistant", allow=120)
    cfg = load_config()
    update_state(mode="idle", mood="happy", bedtime=False, caption="", kid_name=cfg.get("kid_name", ""))
    print("[BOOT] Strawberry assistant started (ultra-fast InnerTube + 14dB AEC + Ava lip-sync)", flush=True)

    def cmd_watcher():
        nonlocal pending_cmd
        while True:
            if os.path.exists(CMD_FILE):
                try:
                    with open(CMD_FILE, "r") as f:
                        c = f.read().strip()
                    os.remove(CMD_FILE)
                    if TIMERS is not None and TIMERS.ringing and c in ("dismiss", "stop", "talk", "cancel"):
                        TIMERS.dismiss(f"tap {c}")  # any tap stops the ringing, nothing else
                        c = ""
                    elif c == "dismiss":
                        c = ""
                    if c == "cancel":
                        # the X cancels whatever is up: the question being heard, the answer being
                        # worked out or spoken, a picture or video, the follow-up window. Then quiet idle.
                        CANCEL_LISTEN.set()
                        stop_all_speech()
                        if music.playing and not music.paused_for_voice:
                            music.stop()  # a swipe during a song ends it (a song paused for a question plays on)
                        try:
                            stop_media()
                        except NameError:
                            pass
                        update_state(mode="idle", caption="", heard="", heard_partial="")
                    if c == "stop":
                        try:
                            music.stop()  # a song stops on the tap too, not when the mic loop gets to it
                        except Exception:
                            pass
                        try:
                            stop_media()  # instant: don't wait for the mic loop to tear down
                        except NameError:
                            pass
                    if c:
                        with cmd_lock:
                            pending_cmd = c
                except Exception:
                    pass
            time.sleep(0.08)

    threading.Thread(target=cmd_watcher, daemon=True).start()

    # Companion app: ask log + LAN API. Never on the voice hot path (asklog.add only queues).
    ASKLOG = None
    ask_ctx = {"wav": None, "source": "wake"}  # set right before each handle_request call
    if asklog is not None and api_server is not None:
        try:
            ASKLOG = asklog.AskLog(load_config)
            api_server.start({"asklog": ASKLOG, "music": music, "state": lambda: dict(STATE),
                              "cfg": load_config, "stop_speech": stop_all_speech})
        except Exception as e:
            print(f"[API] start failed: {e}", flush=True)

    # Kid-safe pictures + allowlisted videos. media owns /dev/fb0 while a video plays.
    media = None
    if media_mod is not None:
        try:
            media = media_mod.Media(update_state, STATE, FFMPEG_BIN)
            if api_server is not None:
                api_server.attach_media(media)
        except Exception as e:
            print(f"[Media] init failed: {e}", flush=True)

    def stop_media():
        if media is not None and media.active:
            media.stop()

    def playing_anything():
        return music.playing or STATE.get("mode") == "speaking" or (media is not None and media.active)

    def stop_everything(why):
        """"stop" stops EVERYTHING at once (speech, music, video, picture, follow-up window)
        and goes to quiet idle with no spoken reply."""
        print(f"[STOP] {why}", flush=True)
        if TIMERS is not None:
            TIMERS.dismiss(why)
        stop_all_speech()
        music.stop()
        stop_media()
        close_followup()
        update_state(mode="idle", caption="", song_title="")

    def _ring_start(it):  # the ring pauses music and video ...
        music.duck_pause()
        if media is not None and media.video_playing:
            media.pause()

    def _ring_end(it, dismissed):  # ... and they play on afterwards
        end_duck()

    global TIMERS
    if timers_mod is not None:
        try:
            TIMERS = timers_mod.Engine(say=tts.speak, on_ring=_ring_start, on_ring_end=_ring_end,
                                       log=lambda m: print(m, flush=True)).start()
            threading.Thread(target=timers_mod.save_wav, daemon=True).start()
        except Exception as _e:
            print(f"[TIMER] engine failed: {_e}", flush=True)

    # reference echo canceller, off unless config "ref_aec_enabled" is true (needs a restart).
    if cfg.get("ref_aec_enabled", False) and aec_mod is not None:
        try:
            _a = aec_mod.RefAEC()
            if _a.available:
                AEC[0] = _a
                if media is not None:
                    media.audio_tap = lambda b: aec_push(b, 48000, 2, "video")
                print("[AEC] reference echo canceller on (speexdsp)", flush=True)
            else:
                print("[AEC] libspeexdsp not found: canceller stays off", flush=True)
        except Exception as e:
            print(f"[AEC] init failed: {e}", flush=True)

    # On-device wake/stop detector. Runs in its own thread; the mic loop only feeds it.
    # With no usable models it never fires, and the Whisper wake path below works as before.
    WW = None
    ww_cb = {"armed_until": 0.0, "t": None}

    def ww_on_hit(hit):
        """Runs on the detector thread the moment a hit is scored: chime and listening face now,
        50-100 ms before the mic loop gets to poll it (the loop then does the rest, see on_model_hit).
        Only while the mic loop is feeding and would treat the hit as a wake."""
        if hit.name != "wake" or time.monotonic() >= ww_cb["armed_until"]:
            return
        if STATE.get("mode") in ("listening", "thinking") or time.monotonic() < CHIME_UNTIL[0]:
            return  # the Whisper path already reacted to this wake word
        ww_cb["t"] = hit.t_audio
        threading.Thread(target=play_chime, args=("wake",), daemon=True).start()
        update_state(mode="listening", caption="Yes? I'm listening!", heard="", heard_partial="")

    if wakeword is not None and cfg.get("wake_model_enabled", True):
        try:
            WW = wakeword.WakeWorker(cfg, model_dir=cfg.get("wake_model_dir"), on_hit=ww_on_hit)
            print(f"[WAKE] detector loaded: models={sorted(WW.available)}", flush=True)
            if "wake" not in WW.available and "stop" not in WW.available:
                WW = None
        except Exception as e:
            WW = None
            print(f"[WAKE] detector init failed: {e}", flush=True)
    ww_stats_t = [time.monotonic()]
    ww_gate = {"until": 0.0, "fed": 0, "skipped": 0, "rms": []}  # rms: idle chunk levels since the last stats line

    def ww_feed(samples, active, rms, noise_floor, cfg, ring=None):
        """samples: list of int16 from s32_48k_stereo_to_s16_16k_mono. Returns a Hit or None.

        Idle gate (saves the detector's CPU in a quiet room): only feed while the room is louder
        than wake_gate_factor x noise floor, plus wake_gate_hang seconds after. When the gate
        opens, the ring's pre-roll (~0.4 s before this chunk) goes in first so the start of
        "Hey Strawberry" isn't lost. While "stop" is listened for (music, speech, media) it never closes."""
        if WW is None:
            return None
        now = time.monotonic()
        always = "stop" in active
        # wake_gate_min_rms (0 = off) is set from the room levels the stats line logs below.
        gate_lvl = max(noise_floor * float(cfg.get("wake_gate_factor", 1.5)), float(cfg.get("wake_gate_min_rms", 0) or 0))
        if not always and len(ww_gate["rms"]) < 6000:  # stats only print while fed: cap a long closed spell
            ww_gate["rms"].append(rms)
        if always or rms > gate_lvl:
            if not always and now >= ww_gate["until"] and ring:
                for r_c in ring[:-1]:  # ring already ends with this chunk
                    WW.feed(array.array("h", r_c).tobytes())
            ww_gate["until"] = now + float(cfg.get("wake_gate_hang", 1.0))
        if not always and now >= ww_gate["until"]:
            ww_gate["skipped"] += 1
            return WW.poll()
        ww_gate["fed"] += 1
        ww_cb["armed_until"] = now + 0.3
        WW.set_active(active)
        WW.feed(array.array("h", samples).tobytes())
        if now - ww_stats_t[0] >= 60.0:
            ww_stats_t[0] = now
            fed, sk = ww_gate["fed"], ww_gate["skipped"]
            r = sorted(ww_gate["rms"])
            ww_gate["rms"] = []
            room = (f" room_rms med={r[len(r) // 2]:.0f} p90={r[len(r) * 9 // 10]:.0f} n={len(r)}"
                    f" floor={noise_floor:.0f} gate={gate_lvl:.0f}") if r else ""
            print(f"[WAKE] stats {WW.stats()} gate_open={100 * fed / max(1, fed + sk):.0f}%{room}", flush=True)
            if AEC[0] is not None:
                print(f"[AEC] stats {AEC[0].stats}", flush=True)
        return WW.poll()

    def picture_only(is_music):
        """a picture is on the screen and nothing makes a sound (no music, video or speech)."""
        return (not is_music and STATE.get("mode") == "image" and not music.playing
                and not (media is not None and media.video_playing))

    def heard_stop(txt, is_music):
        """did Whisper hear a stop command for what is on now? Over a silent picture only a plain
        command counts ("stop", "stop it", "turn off", "be quiet" ...). Room talk that merely had the
        word in it ("How do you stop?", 4 words) ended a drawing 4 s after it came up."""
        if not (is_music or playing_anything()):
            return False
        if picture_only(is_music):
            return is_direct_stop_phrase(txt, strict=True)
        return is_direct_stop_phrase(txt, during_music=is_music)

    def ww_active(is_music):
        nm = ("name",) if WW is not None and "name" in WW.available else ()  # tier 2, see on_name_hit
        if TIMERS is not None and TIMERS.ringing:
            return ("wake", "stop") + nm  # "stop" ends the ringing
        # the stop head listens only while something plays or speaks. A picture is silent, and
        # there the head scored 1.00 on their own happy shout ("It's Bluey!") and wiped the picture a
        # second after it came up. A spoken "stop" still ends a picture through Whisper ("bare stop"),
        # and so do "Strawberry, stop" and a tap.
        if (is_music or STATE.get("mode") == "speaking" or (media is not None and media.active)) \
                and not picture_only(is_music):
            return ("wake", "stop") + nm
        return ("wake",) + nm

    def feed_while(proc, chunk_bytes, done, timeout, is_music, k_aec, noise_floor, cfg):
        """keep reading the mic and feeding the detector while the listen loop waits on Whisper.
        A blocking STT call (the worker fallback took 1-5 s once Groq was over budget) left the stop
        head with no audio, so a "stop" said during the call, or ending just as a 1.4 s music burst
        was cut, went unheard. done(): True when the wait is over. Returns (stop hit or None, k_aec)."""
        t_end = time.monotonic() + timeout
        while not done() and time.monotonic() < t_end:
            raw = proc.stdout.read(chunk_bytes)
            if not raw:
                break
            ch, rms, k_aec = mic_convert(raw, echo_cancel=is_music, k_ref=k_aec)
            hit = ww_feed(ch, ww_active(is_music), rms, noise_floor, cfg)
            if hit is not None and hit.name == "stop":
                return hit, k_aec
        return None, k_aec

    # explicit listening states, OVOS-style, published as STATE["listen"]:
    #   "wake"      needs the wake word (Whisper checks loud bursts, the detector runs too)
    #   "hybrid"    follow-up window: no wake word needed
    #   "recording" taking a question
    #   "sleep"     bedtime: with nothing playing, only the on-device wake and stop models listen and
    #               nothing goes to Whisper. While the bedtime playlist plays, the normal playback path
    #               stays on so a spoken "stop" works. No follow-ups, and the wake model needs a stricter
    #               score so stray wakes stay quiet. A real "Hey Strawberry", tap and the app still work.
    # Asleep during config sleep_start..sleep_end (default 20:00-07:00), and while the bedtime
    # playlist plays plus sleep_after_bedtime_minutes (default 45) after it stops.
    # config sleep_mode: "auto" (default), "on" or "off".
    sleep_rt = {"on": False, "why": "", "bed_t": 0.0, "in_win": False, "ignored": 0, "listen": None,
                "warned": False, "cfg": {}, "cfg_t": 0.0, "norm": None, "use_t": 0.0}

    def mark_use(on=True):
        """a tap or an answered request keeps scheduled sleep off for sleep_idle_minutes, so a
        bedtime chat isn't locked out. Bedtime / goodnight / stop pass on=False: asleep at once."""
        sleep_rt["use_t"] = time.monotonic() if on else 0.0

    def in_grace(cfg):
        u = sleep_rt["use_t"]
        return bool(u) and time.monotonic() - u < 60.0 * float(cfg.get("sleep_idle_minutes", 10))

    def _hhmm(v, default):
        try:
            h, m = str(v).split(":")
            return (int(h) % 24) * 60 + int(m) % 60
        except Exception:
            return default

    def sleep_reason(cfg, lt=None):
        """Why the clock should be asleep now ("" = awake)."""
        mode = str(cfg.get("sleep_mode", "auto")).lower()
        if mode == "off":
            return ""
        if mode == "on":
            return "sleep_mode on"
        lt = lt or time.localtime()
        cur = lt.tm_hour * 60 + lt.tm_min
        a = _hhmm(cfg.get("sleep_start", "20:00"), 20 * 60)
        b = _hhmm(cfg.get("sleep_end", "07:00"), 7 * 60)
        in_win = (a <= cur < b) if a <= b else (cur >= a or cur < b)
        grace = in_grace(cfg)
        if in_win:
            sleep_rt["in_win"] = True
            sleep_rt["bed_t"] = 0.0
            if grace:
                return ""
            return "schedule %s-%s" % (cfg.get("sleep_start", "20:00"), cfg.get("sleep_end", "07:00"))
        if sleep_rt["in_win"]:  # the night just ended: good morning, bedtime mode off
            sleep_rt["in_win"] = False
            if STATE.get("bedtime"):
                update_state(bedtime=False, mood="happy")
        if STATE.get("bedtime"):
            now = time.monotonic()
            if sleep_rt["bed_t"] == 0.0 or music.playing:
                sleep_rt["bed_t"] = now
            if now - sleep_rt["bed_t"] < 60.0 * float(cfg.get("sleep_after_bedtime_minutes", 45)) and not grace:
                return "bedtime music"
        else:
            sleep_rt["bed_t"] = 0.0
        return ""

    def _ww_sleep_cfg(on, cfg):
        """Wake settings for update_cfg. Asleep: threshold max(normal, sleep_wake_threshold 0.95) and
        patience 1. One score covers 160 ms (stride-2 model), so the old 0.995 x 2 asked for 320 ms above
        0.995 and caught 0/38 of real calls in testing. Awake: the normal values captured when sleep
        started. Returns the WHOLE config with those two keys overridden: WakeWorker.update_cfg resets
        dump_dir / wake_threshold_music from whatever dict it gets."""
        if on:
            sleep_rt["norm"] = (WW.thresholds.get("wake", 0.5), WW.patience)
            thr = max(sleep_rt["norm"][0], float(cfg.get("sleep_wake_threshold", 0.95)))
            return dict(cfg, wake_threshold=thr, wake_patience=int(cfg.get("sleep_wake_patience", 1)))
        thr, pat = sleep_rt["norm"] or (WW.thresholds.get("wake", 0.5), WW.patience)
        sleep_rt["norm"] = None
        return dict(cfg, wake_threshold=float(cfg.get("wake_threshold", thr)),
                    wake_patience=int(cfg.get("wake_patience", pat)))

    def ww_update_cfg(cfg):
        """WW.update_cfg that keeps the stricter sleep settings while asleep."""
        WW.update_cfg(cfg)
        if sleep_rt["on"] and sleep_rt["norm"] is not None:
            WW.update_cfg(dict(cfg, wake_threshold=max(sleep_rt["norm"][0], float(cfg.get("sleep_wake_threshold", 0.95))),
                               wake_patience=int(cfg.get("sleep_wake_patience", 1))))

    def sleep_tick(cfg):
        """Every mic chunk: switch sleep mode on/off and publish the listening state. True = asleep."""
        now = time.monotonic()
        if now - sleep_rt["cfg_t"] >= 5.0:  # the mic loop can run for hours on one cfg: re-read it
            sleep_rt["cfg"], sleep_rt["cfg_t"] = load_config() or cfg, now
        live = sleep_rt["cfg"] or cfg
        why = sleep_reason(live)
        if why and (WW is None or "wake" not in WW.available):
            if not sleep_rt["warned"]:
                sleep_rt["warned"] = True
                print("[SLEEP] no on-device wake model, so the clock stays awake at bedtime", flush=True)
            why = ""
        on = bool(why)
        if on != sleep_rt["on"]:
            WW.update_cfg(_ww_sleep_cfg(on, live))
            sleep_rt["on"], sleep_rt["why"] = on, why
            if on:
                close_followup()
                print(f"[SLEEP] sleep mode ON ({why}): only the wake/stop models listen, wake thr="
                      f"{WW.thresholds.get('wake', 0):.3f} patience={WW.patience}", flush=True)
            else:
                print(f"[SLEEP] sleep mode OFF (ignored {sleep_rt['ignored']} loud chunks), wake thr="
                      f"{WW.thresholds.get('wake', 0):.3f} patience={WW.patience}", flush=True)
                sleep_rt["ignored"] = 0
        st = ("sleep" if on else "recording" if STATE.get("mode") == "listening"
              else "hybrid" if followup_from <= now < followup_until else "wake")
        if st != sleep_rt["listen"]:
            sleep_rt["listen"] = st
            update_state(listen=st)
        return on

    def duck_media():
        """quiet the speaker for the question. Music and video are paused, not ended."""
        if TIMERS is not None:
            TIMERS.dismiss("wake")  # talking to her stops the ringing
        music.duck_pause()
        if media is not None and media.video_playing:
            media.pause()

    def end_duck():
        """End of a turn. Whatever was paused plays on, once the reply has been spoken, unless the
        request replaced or stopped it. A newer wake (duck) cancels this resume."""
        seq = music._duck_seq
        if not music.paused_for_voice and not (media is not None and getattr(media, "paused", False)):
            return

        def _later():
            t0 = time.monotonic()
            time.sleep(0.15)  # lets the reply thread set "speaking"
            while time.monotonic() - t0 < 45.0 and (
                    STATE.get("mode") in ("speaking", "thinking", "listening") or tts.lock.locked()):
                time.sleep(0.1)
            if seq != music._duck_seq:
                return
            music.clear_duck(seq)
            if media is not None and getattr(media, "paused", False):
                aec_gap()
                media.resume()
        threading.Thread(target=_later, name="resume-media", daemon=True).start()

    def on_model_hit(hit, proc, chunk_bytes, utt, is_music, noise_floor, cfg):
        """Act on a detector hit. Returns True when the mic stream was used up (caller breaks)."""
        WW.clear()
        wake_words = cfg.get("wake_words", ["strawberry"])
        if hit.name == "stop":
            if TIMERS is not None and TIMERS.dismiss(f"stop word {hit.score:.2f}"):
                return False
            if picture_only(is_music):
                # a hit left over from just before the picture came up. Not enough to end it.
                print(f"[STOP] detector stop ignored, only a picture is showing (score {hit.score:.2f})", flush=True)
            elif is_music or playing_anything():
                stop_everything(f"detector stop (score {hit.score:.2f})")
            return False
        chimed = ww_cb["t"] == hit.t_audio  # ww_on_hit already chimed and showed the listening face
        ww_cb["armed_until"] = 0.0
        print("[T] wake detect -> chime %.3fs (score %.2f%s)" % (
            (hit.t_detect if chimed else time.monotonic()) - hit.t_audio, hit.score, ", from detector thread" if chimed else ""), flush=True)
        if tts.lock.locked():
            stop_all_speech()  # a real wake word interrupts the current answer
        if is_music:
            duck_media()
        if not chimed:
            threading.Thread(target=play_chime, args=("wake",), daemon=True).start()
            update_state(mode="listening", caption="Yes? I'm listening!", heard="", heard_partial="")
        if EDGE_WARM is not None:
            EDGE_WARM.prewarm()
        # A song or video is on hold: don't keep it silent for the full 7 s if no question comes.
        q_wait = float(cfg.get("question_start_wait_seconds", 7.0))
        if music.paused_for_voice or (media is not None and getattr(media, "paused", False)):
            q_wait = min(q_wait, float(cfg.get("question_start_wait_media_seconds", 5.0)))
        # Same stream, no reopen. pre = audio so far (incl. the wake word, stripped from the text).
        wav2, txt2 = record_from_stream(proc, chunk_bytes, noise_floor,
                                        silence_s=float(cfg.get("question_pause_seconds", 1.6)),
                                        max_s=float(cfg.get("max_record_seconds", 10.0)),
                                        start_wait_s=q_wait,
                                        pre=utt or None, pre_voiced=0, api_key=cfg["groq_api_key"],
                                        early_s=float(cfg.get("question_early_accept_seconds", 0.7)),
                                        dangling_s=float(cfg.get("question_pause_dangling_seconds", 2.4)),
                                        strip_wake=lambda t: _after_wake(t, wake_words))
        _stop_arecord(proc)
        if not wav2:
            update_state(mode="idle", caption="")
            end_duck()
            WW.clear()
            return True
        update_state(mode="thinking", caption="...")
        if txt2 is None:
            txt2 = transcribe_groq(wav2, cfg["groq_api_key"], prio="q")
        if txt2:
            txt2 = _after_wake(txt2, wake_words)
        print(f"[FOLLOW-STT] {txt2!r} (detector)", flush=True)
        ask_ctx["wav"], ask_ctx["source"] = wav2, "wake"
        handle_request(txt2, cfg)
        end_duck()
        WW.clear()
        return True

    # covered: bursts up to here already went to Whisper. pending: a name hit waiting 0.4 s for the wake model.
    name_rt = {"sleep_checks": [], "covered": 0.0, "pending": None, "pend_t": 0.0}

    def on_name_hit(hit, proc, chunk_bytes, pre, is_music, noise_floor, cfg, sleeping):
        """tier 2: the name head heard "strawberry" (any pronunciation, with or without hey)
        outside a burst. It never chimes or acts by itself: what the child says next goes to Whisper with the
        name, and the text rules decide. A call wakes, "Strawberry, stop" stops, a mention is ignored.
        Asleep: at most name_sleep_checks_per_hour (10). Returns True when the mic stream was used up."""
        WW.clear()
        now = time.monotonic()
        if hit.t_audio < name_rt["covered"]:
            return False  # the burst it came from already went to Whisper
        if sleeping and not is_music:
            sc = name_rt["sleep_checks"] = [t for t in name_rt["sleep_checks"] if now - t < 3600.0]
            if len(sc) >= int(cfg.get("name_sleep_checks_per_hour", 10)):
                print(f"[NAME] hit {hit.score:.2f} asleep, hourly cap reached, ignored", flush=True)
                return False
            sc.append(now)
        if not stt_budget_ok("q"):
            print(f"[NAME] hit {hit.score:.2f}, STT budget tight, ignored", flush=True)
            return False
        # The rest of what the child says: up to the normal question pause; during playback 2 s at most
        # (record_from_stream doesn't cancel echo, so the song alone would hold it open).
        wav, txt = record_from_stream(proc, chunk_bytes, noise_floor,
                                      silence_s=0.5 if is_music else float(cfg.get("question_pause_seconds", 1.6)),
                                      max_s=2.0 if is_music else float(cfg.get("max_record_seconds", 10.0)),
                                      pre=pre, pre_voiced=2, ignore_s=0.0, start_wait_s=0.0,
                                      api_key=None if is_music else cfg["groq_api_key"],
                                      early_s=float(cfg.get("question_early_accept_seconds", 0.7)),
                                      dangling_s=float(cfg.get("question_pause_dangling_seconds", 2.4)))
        name_rt["covered"] = time.monotonic()
        if txt is None and wav:
            txt = transcribe_groq(wav, cfg["groq_api_key"], music_mode=is_music, prio="q")
        print(f"[NAME] hit {hit.score:.2f} -> {txt!r} (music={is_music} asleep={sleeping})", flush=True)
        WW.clear()
        if not txt or len(txt) < 3:
            return False
        if (is_music or playing_anything()) and is_direct_stop_phrase(txt, during_music=is_music):
            stop_everything(f"name + stop {txt!r}")
            return False
        if _self_echo(txt):
            print(f"[ECHO] my own speech, ignoring: {txt!r}", flush=True)
            return False
        matched, rest = wake_intent(txt, cfg.get("wake_words", ["strawberry"]))
        if not matched:
            print(f"[NAME] not a call: {txt!r}", flush=True)
            return False
        if len(rest) < 3 or _is_cut_off(txt, rest):  # bare call: chime and take the question
            return on_model_hit(hit._replace(name="wake"), proc, chunk_bytes, None, is_music, noise_floor, cfg)
        _stop_arecord(proc)
        if is_music:
            duck_media()
        if STATE.get("mode") == "speaking":
            stop_all_speech()
        print(f"[NAME] call -> {rest!r}", flush=True)
        ask_ctx["wav"], ask_ctx["source"] = wav, "wake"
        handle_request(rest, cfg)
        end_duck()
        return True

    def _ask(user_text, t_start, say="", action="none", query="", mood=""):
        if ASKLOG is None:
            return
        wav, src = ask_ctx.get("wav"), ask_ctx.get("source") or "wake"
        ask_ctx["wav"], ask_ctx["source"] = None, "wake"
        ASKLOG.add(user_text, say, action, query, mood, source=src,
                   latency_ms=(time.monotonic() - t_start) * 1000, wav=wav)

    def open_followup(cfg, asked=False):
        """listen silently for a follow-up (no wake word, no chime). ui.py draws a halo
        while mode is idle and time.time() < followup_until. asked=True (the reply ended in
        "?") opens followup_question_seconds (12) instead of the normal 6."""
        nonlocal followup_until, followup_from, followup_wall
        w = float(cfg.get("followup_window_seconds", 0) or 0)
        if w <= 0 or (sleep_rt["on"] and not in_grace(cfg)):  # asleep, so nothing without the wake word
            return
        if asked:
            w = max(w, float(cfg.get("followup_question_seconds", 12) or 0))
        followup_from = time.monotonic() + 0.3  # speaker silent 300 ms before we listen
        followup_until = time.monotonic() + w
        followup_wall = time.time() + w
        update_state(followup_until=followup_wall, followup_hearing=False)

    def close_followup():
        nonlocal followup_until, followup_wall
        followup_until = 0.0
        followup_wall = 0.0
        update_state(followup_until=0, followup_hearing=False)

    def followup_unhear():
        """a follow-up burst was dropped (too short, filler, echo...): back to the real
        window's glow. No-op once open/close_followup has moved on."""
        if STATE.get("followup_hearing"):
            update_state(followup_hearing=False,
                         followup_until=followup_wall if followup_wall > time.time() else 0)

    def _is_dark_room():
        if STATE.get("bedtime"):
            return True
        try:
            with open("/run/strawberry/light.json") as _lf:
                return bool(json.load(_lf).get("dark_room"))
        except Exception:
            return False

    def show_canvas(spec, say, cfg, user_text, t_start, action_name="draw_canvas", mood="happy",
                    log_query="", already_logged=False):
        """render an on-device canvas and show it like a held picture (25 s, same stop rules, timer badge)."""
        if canvas_mod is None or media is None:
            tts.speak("Hmm, I can't draw on my board right now.")
            update_state(mode="idle", caption="")
            return
        is_dark = _is_dark_room()
        t_ren = time.monotonic()
        img = canvas_mod.render(spec, dark=is_dark)
        print(f"[CANVAS] rendered in {(time.monotonic() - t_ren) * 1000:.0f}ms dark={is_dark}", flush=True)
        if music.playing:
            music.stop()
        stop_media()
        with media.lock:
            media.gen += 1
            my_gen = media.gen
        if not already_logged:
            history.append({"role": "user", "content": user_text})
            history.append({"role": "assistant", "content": say})
            update_state(mood=mood)
            _ask(user_text, t_start, say, action_name, log_query, mood)
        if say:
            tts.speak(say)
        if CANCEL_LISTEN.is_set() or media.gen != my_gen:
            return
        media._show_image(img, "", cfg, my_gen)
        if is_dark:
            update_state(image_dark_ts=STATE.get("image_ts"))
        open_followup(cfg, asked=(say or "").rstrip().endswith("?"))

    def handle_request(user_text, cfg, followup=False):
        """followup=True: heard without the wake word in the follow-up window. The LLM decides
        whether it was meant for Strawberry; if not, stay silent and close the window."""
        nonlocal followup_until
        hb_beat("assistant", allow=300)  # an answer with a lookup, a drawing or a video start can take long
        t_start = time.monotonic()
        if not user_text:
            update_state(mode="idle", caption="")
            return
        close_followup()
        top = timers_mod.parse(user_text) if (TIMERS is not None and not followup) else None
        if top:  # zero-token fast path for timers and alarms
            line = TIMERS.do(top)
            print(f"[TIMER] fast path {top['op']} for {user_text!r}", flush=True)
            mark_use()
            history.append({"role": "user", "content": user_text})
            history.append({"role": "assistant", "content": line})
            tts.speak(line)
            update_state(mode="idle", caption="")
            _ask(user_text, t_start, line, top["op"])
            if line.endswith("?"):
                open_followup(cfg, asked=True)
            return
        if is_direct_stop_phrase(user_text) and len(user_text.split()) <= 4:
            # "Hey Strawberry ... stop": local, instant, silent. No LLM (it once spoke "All stopped.").
            stop_everything(f"request {user_text!r}")
            mark_use(False)
            _ask(user_text, t_start, "", "stop_music")
            return
        if not followup:
            if not (media is not None and getattr(media, "paused", False)):
                stop_media()  # a new request replaces any picture/video on screen
            # else: the wake word put a video on hold. A spoken answer leaves it there and
            # end_duck() plays it on; the branches below that start or stop something end it first.
            update_state(mode="thinking", caption=user_text, heard=user_text, heard_partial="", heard_ts=time.time())

        low = user_text.lower()
        if followup:
            pass  # no keyword fast paths: "bedtime" or "what time" in grown-up talk must not fire
        elif (any(w in low for w in ("stop music", "stop the music", "turn off music", "stop song"))
              or re.search(r"\bquiet\b", low)):  # "quieter" is volume_down below, not stop
            stop_all_speech()
            music.stop()
            stop_media()
            mark_use(False)
            tts.speak("Okay, music stopped!")
            update_state(mode="idle", caption="")
            _ask(user_text, t_start, "Okay, music stopped!", "stop_music")
            return
        # "next song", "louder", "quieter" said as the whole request: no LLM round trip.
        norm_req = " ".join(re.findall(r"[a-z']+", low))
        norm_req = re.sub(r"^(?:please |can you |could you )", "", norm_req)
        norm_req = re.sub(r" please$", "", norm_req)
        local = None
        if not followup:
            if music.playing and re.fullmatch(r"(?:play )?(?:the )?(?:next|another) (?:song|one)|skip(?: this| the)?(?: song| one)?|next", norm_req):
                local = ("next_song", "Next song!")
            elif re.fullmatch(r"(?:make it |turn it |turn the music |turn the volume )(?:louder|up)|louder(?: louder)?|volume up", norm_req):
                local = ("volume_up", "Okay, louder!")
            elif re.fullmatch(r"(?:make it |turn it |turn the music |turn the volume )(?:quieter|softer|down)|quieter|softer|volume down", norm_req):
                local = ("volume_down", "Okay, quieter!")
        if local:
            act, say_l = local
            print(f"[LOCAL] {act} for {user_text!r}", flush=True)
            if act == "next_song":
                tts.speak(say_l)
                music.next_track()
            else:
                _clock_volume("up" if act == "volume_up" else "down")
                tts.speak(say_l)
            update_state(mode="idle", caption="")
            mark_use()
            _ask(user_text, t_start, say_l, act)
            return
        # Instant local fast-path for the bedtime playlist (0ms LLM wait, 100% local!)
        # only a plain request, and never in a follow-up (heard without the wake word, where
        # grown-ups talk about bedtime). Everything else goes to the LLM. See is_bedtime_request.
        if not followup and is_bedtime_request(user_text):
            print(f"[LOCAL] bedtime for {user_text!r}", flush=True)
            stop_media()
            mark_use(False)
            update_state(bedtime=True, mood="sleepy")
            _kid = (cfg.get("kid_name") or "").strip()
            _night = f"Sweet dreams, {_kid}! Playing your bedtime playlist." if _kid else "Sweet dreams! Playing your bedtime playlist."
            tts.speak(_night)
            music.play_query(cfg.get("playlists", {}).get("bedtime") or "ytsearch5:calming bedtime lullaby songs for toddlers")
            _ask(user_text, t_start, _night, "bedtime", "bedtime", "sleepy")
            return
        if not followup and "what time" in low:
            mark_use()
            tstr = time.strftime("%-I %M %p", time.localtime())
            tts.speak(f"It is {tstr}!")
            update_state(mode="idle", caption="")
            _ask(user_text, t_start, f"It is {tstr}!")
            return
        ctpl = None
        if canvas_mod is not None:  # followups too, but only explicit cues ("she wants to see the letter A")
            try:
                ctpl = canvas_mod.match_template(user_text, followup=followup)
            except TypeError:
                ctpl = None if followup else canvas_mod.match_template(user_text)
        if ctpl is not None:  # zero-token fast path (letters, numbers, colors, shapes, counting, ABC, rainbow)
            print(f"[CANVAS] fast path {ctpl['kind']} for {user_text!r}", flush=True)
            mark_use()
            show_canvas(ctpl["spec"], ctpl["say"], cfg, user_text, t_start,
                        action_name="draw_canvas", mood="excited", log_query=ctpl["caption"])
            return

        if not followup and weblookup and weblookup.is_weather_question(user_text):
            # Weather fast path: skip the first LLM call
            res = {"say": "", "action": "lookup", "type": "weather", "query": user_text, "mood": "happy"}
        else:
            res = call_llm_redundant(user_text, cfg, history, followup=followup)
        if CANCEL_LISTEN.is_set():  # the X was tapped while the answer was worked out
            print(f"[CANCEL] X tapped, dropping the answer to {user_text!r}", flush=True)
            update_state(mode="idle", caption="")
            return
        if followup:
            _empty = not (res.get("say") or "").strip() and (res.get("action") or "none") == "none"
            if _empty or str(res.get("addressed", True)).strip().lower() in ("false", "no", "0"):
                # an empty reply with no action is the model saying "not for me" too.
                print(f"[FOLLOWUP] not addressed to Strawberry, staying quiet: {user_text!r}", flush=True)
                ask_ctx["wav"], ask_ctx["source"] = None, "wake"
                update_state(mode="idle", caption="")
                return  # before history / _ask: side talk isn't logged
            stop_media()
            update_state(mode="thinking", caption=user_text, heard=user_text, heard_partial="", heard_ts=time.time())
        say = res.get("say") or ""
        action = res.get("action") or "none"
        query = res.get("query") or ""
        mood = res.get("mood") or "happy"
        # the bedtime playlist only when the child asked for music. For a bare "bedtime" or "I'm tired"
        # the LLM now and then still answers bedtime, or play_music with the bedtime playlist.
        if (action == "bedtime" or (action == "play_music" and _BED_QUERY.fullmatch(str(query).lower().strip()))) \
                and not _BED_CUE.search(low):
            print(f"[GUARD] {action} {query!r} without a request for music in {user_text!r}: just answering", flush=True)
            action, query = "none", ""
            res["action"] = "none"
        mark_use(not (action in ("bedtime", "stop_music") or re.search(r"\bgood ?night\b", low)))
        if action in ("set_timer", "set_alarm", "cancel_timer", "cancel_alarm", "timer_status"):
            op = timers_mod.op_from_llm(action, res) if TIMERS is not None else None
            say = (TIMERS.do(op) if op else "") or say or "Hmm, I can't do timers right now."
            print(f"[TIMER] LLM {action} {query!r} -> {op}", flush=True)
            action, query = "none", ""

        # "make..." (cut off) became play_music "make" and played a Make.com tutorial.
        # A fragment never starts music or a picture: ask what the child wants and keep listening.
        q_str = query if isinstance(query, str) else json.dumps(query)
        q_words = re.findall(r"[a-z0-9']+", q_str.lower())
        u_words = re.findall(r"[a-z']+", user_text.lower())
        junk_q = (not q_words or len("".join(q_words)) < 3
                  or (len(q_words) == 1 and (q_words[0] in _DANGLING or q_words[0] in _NEEDS_OBJECT
                                             or q_words[0] in _FRAGMENT_VERBS)))
        if action in ("play_music", "show_image", "draw_image") and junk_q and not (
                action == "play_music" and not q_words and {"song", "music", "sing"} & set(u_words)):
            print(f"[GUARD] {action} with fragment query {query!r} for {user_text!r}: asking instead", flush=True)
            action, query, mood = "none", "", "happy"
            verb = u_words[-1] if u_words and u_words[-1] in _FRAGMENT_VERBS | {"show", "play", "sing"} else ""
            say = f"What should I {verb}?" if verb else "What would you like?"

        if action == "lookup":
            say, mood = answer_with_lookup(user_text, res.get("type"), query, cfg, tts.speak, filler=say)
            action = "none"

        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": say})
        update_state(mood=mood)
        _ask(user_text, t_start, say, res.get("action") or action, q_str[:160], mood)

        if action in ("draw_canvas", "canvas"):  # LLM-authored on-device canvas
            spec_in = res.get("canvas") if res.get("canvas") is not None else (res.get("query") or res.get("spec"))
            show_canvas(spec_in, say or "Ta-da!", cfg, user_text, t_start,
                        action_name=action, mood=mood, log_query=q_str[:160], already_logged=True)
            return

        if action in ("show_image", "play_video", "draw_image"):
            if media is None:
                tts.speak("Hmm, I can't show pictures right now.")
                update_state(mode="idle", caption="")
                return

            def _music_instead(q):
                # play_video without an explicit "watch/video" word falls back to music
                pl = cfg.get("playlists", {})
                ql = (q or "").lower().strip()
                rq = pl.get(ql, q or pl.get("kids", "ytsearch1:super simple songs for toddlers"))
                for k, v in pl.items():
                    if k in ql:
                        rq = v
                        break
                music.play_query(rq)

            if music.playing:
                music.stop()
            stop_media()  # a video on hold is replaced by the new picture or video
            media.handle(action, query, user_text, say, tts.speak, cfg, play_music=_music_instead)
            open_followup(cfg, asked=(say or "").rstrip().endswith("?"))
            return

        if action in ("bedtime", "play_music"):
            stop_media()  # music replaces a video on hold
        # Start pre-fetching YouTube audio IN PARALLEL while Strawberry speaks!
        playlists = cfg.get("playlists", {})
        resolved_query = None
        prefetch = None
        if action == "bedtime":
            resolved_query = playlists.get("bedtime", "ytsearch1:calming bedtime lullaby songs for toddlers")
            prefetch = music.start_prefetch(resolved_query)
        elif action == "play_music":
            q_low = query.lower().strip()
            resolved_query = playlists.get(q_low, query or playlists.get("kids", "ytsearch1:super simple songs for toddlers"))
            for k, v in playlists.items():
                if k in q_low:
                    resolved_query = v
                    break
            prefetch = music.start_prefetch(resolved_query)

        if say:
            if action in ("play_music", "bedtime"):
                tts.speak(say)
            else:
                # Speak in background thread so bare "STOP" (or screen tap) interrupts mid-sentence!
                def _speak_and_idle():
                    tts.speak(say)
                    if STATE.get("mode") == "speaking":  # not stopped by tap / "stop"
                        update_state(mode="idle", caption="")
                        if action not in ("play_music", "bedtime", "stop_music"):
                            open_followup(cfg, asked=say.rstrip().endswith("?"))  # the window starts when the reply ends
                threading.Thread(target=_speak_and_idle, daemon=True).start()

        if action == "bedtime":
            update_state(bedtime=True, mood="sleepy")
            music.play_prefetched(prefetch, resolved_query)
        elif action == "play_music":
            music.play_prefetched(prefetch, resolved_query)
        elif action == "stop_music":
            stop_all_speech()
            music.stop()
            stop_media()
        elif action == "next_song":
            music.next_track()
        elif action == "volume_up":
            _clock_volume("up")
        elif action == "volume_down":
            _clock_volume("down")

        if action not in ("play_music", "bedtime") and not say:
            update_state(mode="idle", caption="")
        if action not in ("play_music", "bedtime", "stop_music") and not say:
            open_followup(cfg)

    def _launch_spec_stt(samples, n, is_music, t_ref, cfg, react=True):
        """Speculative STT on the burst so far. Runs in a thread; the main loop keeps
        reading the mic and sets spec["resumed"] if speech continues (then the result is dropped).
        On a bare wake word with no speech since, it reacts immediately: listening face + chime."""
        spec = {"n": n, "done": threading.Event(), "txt": None, "woke": False, "rest": "", "resumed": False,
                "post_voiced": 0}
        if EDGE_WARM is not None and not is_music:
            EDGE_WARM.prewarm()  # the ~0.5 s TLS connect overlaps STT/recording/LLM

        def run():
            try:
                t0 = time.monotonic()
                txt = transcribe_groq(samples_to_normalized_wav(samples), cfg["groq_api_key"], music_mode=is_music,
                                      prio="spec")
                spec["txt"] = txt
                print(f"[T] spec STT {time.monotonic() - t0:.2f}s -> {txt!r}", flush=True)
                if not txt or len(txt) < 3:
                    return
                if heard_stop(txt, is_music):
                    # don't wait for the burst to end (loud music keeps it open ~1.4 s).
                    if not _self_echo(txt):
                        spec["stopped"] = True
                        stop_everything(f"spec heard {txt!r}")
                    return
                if _self_echo(txt):
                    spec["echo"] = True  # its own voice; the final STT of this burst can be skipped
                    return
                if not react:
                    return
                matched, rest = wake_intent(txt, cfg.get("wake_words", ["strawberry"]))
                # Wake word heard (bare, or the child running straight on into their request): react NOW.
                # The main loop keeps the same mic stream going, so nothing the child says is lost.
                if matched and not spec.get("cancel"):  # cancel: the wake detector already reacted
                    spec["rest"] = rest
                    spec["woke"] = True
                    if is_music:
                        duck_media()
                    was_speaking = STATE.get("mode") == "speaking"
                    update_state(mode="listening", caption="Yes? I'm listening!", heard="", heard_partial="")
                    if was_speaking:
                        stop_all_speech()  # "Hey Strawberry ..." interrupts the current answer
                    if time.monotonic() >= CHIME_UNTIL[0]:  # not if the detector thread just chimed
                        threading.Thread(target=play_chime, args=("wake", t_ref), daemon=True).start()
            except Exception as e:
                print(f"[T] spec STT failed: {e}", flush=True)
            finally:
                spec["done"].set()

        threading.Thread(target=run, name="spec-stt", daemon=True).start()
        return spec

    noise_floor = 80.0
    chunk_bytes = 38400  # 100ms of 48kHz S32_LE stereo

    while True:
        # the main loop says it is alive. 120 s covers recording a question and Whisper;
        # handle_request allows itself more. No beat for longer than that = hung, sv.sh restarts us.
        hb_beat("assistant", allow=120)
        cfg = load_config()
        if WW is not None:
            ww_update_cfg(cfg)
        with cmd_lock:
            c = pending_cmd
            pending_cmd = None

        if c:
            print(f"[CMD] touch={c}", flush=True)
            if c == "talk":
                mark_use()  # a tap is real use, so the grace period starts now
                duck_media()
                play_chime("wake")
                update_state(mode="listening", caption="Listening...", heard="", heard_partial="")
                for tap_try in (0, 1):
                    wav, txt = record_utterance(cfg, noise_floor=noise_floor)
                    if CANCEL_LISTEN.is_set():
                        break
                    update_state(mode="thinking", caption="...")
                    if txt is None:
                        txt = transcribe_groq(wav, cfg.get("groq_api_key", ""), prio="q")
                    print(f"[TAP-STT] {txt!r}", flush=True)
                    called, cleaned = wake_intent(txt, cfg.get("wake_words", ["strawberry"])) if txt else (False, "")
                    if not (called and not cleaned and tap_try == 0):
                        break
                    # the tap caught grown-up chatter that ended in "Hey Strawberry." and the
                    # whole chatter became the request. The question comes next: listen once more.
                    print("[TAP] ended on the wake word, listening for the question", flush=True)
                    play_chime("wake")
                    update_state(mode="listening", caption="Yes? I'm listening!", heard="", heard_partial="")
                if CANCEL_LISTEN.is_set():
                    update_state(mode="idle", caption="", heard="", heard_partial="")
                elif txt and called and not cleaned:
                    update_state(mode="idle", caption="")
                elif txt:
                    ask_ctx["wav"], ask_ctx["source"] = wav, "tap"
                    if not called:  # "Bluey please, Strawberry." -> "Bluey please."
                        txt = re.sub(r"[\s,]*(?:hey |hi )?straw ?berr(?:y|ies)[\s.!?]*$", "", txt, flags=re.I) or txt
                    handle_request(cleaned if called else txt, cfg)
                else:
                    tts.speak("I didn't quite catch that! Tap me again anytime!")
                    update_state(mode="idle", caption="")
                end_duck()
            elif c == "music":
                play_chime("music")
                update_state(bedtime=False, mood="happy")
                music.play_query(cfg.get("playlists", {}).get("kids", "ytsearch5:super simple songs for toddlers"))
            elif c == "bedtime":
                play_chime("music")
                update_state(bedtime=True, mood="sleepy")
                tts.speak("Goodnight! Let's play your bedtime music.")
                music.play_query(cfg.get("playlists", {}).get("bedtime", "ytsearch5:calming bedtime lullaby songs for toddlers"))
            elif c == "next":
                music.next_track()
            elif c == "cancel":
                CANCEL_LISTEN.clear()
                close_followup()
                stop_all_speech()
                stop_media()
                update_state(mode="idle", caption="", heard="", heard_partial="")
                end_duck()  # resume the song or video that was paused for the question
            elif c == "stop":
                stop_all_speech()
                music.stop()
                stop_media()
            continue

        if not cfg.get("groq_api_key") or not mic_enabled():
            time.sleep(0.15)
            continue

        # Continuous ambient listener on hw:0,1 (works BOTH when idle AND while music is playing!)
        proc = subprocess.Popen(
            ["arecord", "-q", "-D", "hw:0,1", "-f", "S32_LE", "-r", "48000", "-c", "2", "-t", "raw"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        try:
            proc.stdout.read(chunk_bytes * 3)  # skip 300ms ADC settle click
            aec_gap(ref=False)  # new mic stream: the canceller has to find the playback delay again
            if WW is not None:
                WW.clear()  # every turn ends here; the detector must not score pre-turn audio again
            ring = []
            ring_long = []  # (t, chunk) for the last 2 s: pre-roll for detector hits outside a VAD burst
            ticks = 0
            cal_rms = []  # RMS of the first 5 chunks for the noise floor
            k_aec = 1.075
            last_music_stt = 0.0
            while True:
                with cmd_lock:
                    if pending_cmd is not None:
                        break
                if not mic_enabled():
                    break
                followup_unhear()  # every dropped burst comes back here
                raw = proc.stdout.read(chunk_bytes)
                if not raw:
                    break
                hb_beat("assistant", allow=120)  # a mic read that never returns ends the beats
                is_music = music.playing or (STATE.get("mode") == "speaking") or bool(media and media.video_playing)
                sleeping = sleep_tick(cfg)
                chunk, rms, k_aec = mic_convert(raw, echo_cancel=is_music, k_ref=k_aec)
                ring.append(chunk)
                if len(ring) > 5:  # 0.5s pre-roll
                    ring.pop(0)
                ring_long.append((time.monotonic(), chunk))
                if len(ring_long) > 20:
                    ring_long.pop(0)
                hit = ww_feed(chunk, ww_active(is_music), rms, noise_floor, cfg, ring)
                if hit is not None and hit.name == "name":
                    # tier 2: wait 0.4 s first. In "hey strawberry" the wake model may still fire,
                    # and it chimes at once; the name path would wait for silence and Whisper.
                    name_rt["pending"], name_rt["pend_t"], hit = hit, time.monotonic() + 0.4, None
                elif hit is not None:
                    name_rt["pending"] = None
                pend = name_rt["pending"]
                if pend is not None and time.monotonic() >= name_rt["pend_t"]:
                    name_rt["pending"] = None
                    if on_name_hit(pend, proc, chunk_bytes, _preroll(ring_long, pend.t_audio - 1.8),
                                   is_music, noise_floor, cfg, sleeping):
                        time.sleep(0.35)
                        break
                    ring.clear()
                    continue
                if hit is not None:
                    # 0.5 s of pre-roll held only "...berry", which Whisper returned as the
                    # request ("Mary.", "I'll vary."). Give it the whole wake word so it can be stripped.
                    pre = _preroll(ring_long, hit.t_audio - 1.8)
                    if on_model_hit(hit, proc, chunk_bytes, pre, is_music, noise_floor, cfg):
                        time.sleep(0.35)
                        break
                    ring.clear()
                    continue
                ticks += 1
                if ticks <= 5:
                    cal_rms.append(rms)
                if ticks == 5:
                    # the median of the first 5 chunks, not one chunk (one bump set floors of up to
                    # 3947 and closed the wake gate until the mic reopened). Quiet rooms measure 30-133.
                    noise_floor = max(30.0, sorted(cal_rms)[2])
                    if not is_music:
                        noise_floor = min(noise_floor, 220.0)
                    print(f"[MIC] calibrated noise_floor={noise_floor:.1f} music={is_music} k={k_aec:.3f}", flush=True)

                # Music-aware VAD on 14dB echo-cancelled signal: super responsive to "STOP!" & "Hey Strawberry!"
                if is_music:
                    thresh = max(200.0, noise_floor * 1.22)
                    can_trigger = (time.monotonic() - last_music_stt) >= 1.0
                else:
                    thresh = max(175.0, noise_floor * 2.4)
                    can_trigger = True

                if sleeping and not is_music and ticks > 5 and rms > thresh:
                    # asleep and nothing playing, so only the detector (above) can act. While the
                    # bedtime playlist plays, the normal path stays on: a plain "stop" is mostly caught by
                    # Whisper (the stop model alone caught 2 of 4 in the live test).
                    sleep_rt["ignored"] += 1
                elif ticks > 5 and can_trigger and rms > thresh:
                    print(f"[VAD] speech start rms={rms:.1f} thresh={thresh:.1f} music={is_music}", flush=True)
                    if is_music:
                        last_music_stt = time.monotonic()
                    in_followup = (not is_music) and (followup_from <= time.monotonic() < followup_until)
                    if in_followup:  # the child is talking: strong glow, held past the window's end
                        update_state(followup_hearing=True,
                                     followup_until=time.time() + float(cfg.get("max_record_seconds", 8.0)) + 2)
                    # Follow-up window: no mode change yet (side talk shouldn't flash the listening face);
                    # ui.py keeps the halo up.
                    utt = []
                    for r_c in ring:
                        utt.extend(r_c)
                    silent_t = 0.0
                    utt_t = 0.0
                    # follow-ups get followup_pause_seconds (1.3; 2.0 when the text so far stops
                    # mid-phrase); after the wake word the question pause (1.6; 2.4 when unfinished).
                    fu_sil = float(cfg.get("followup_pause_seconds", 1.3))
                    fu_dangling = float(cfg.get("followup_pause_dangling_seconds", 2.0))
                    sil_limit = fu_sil if in_followup else (0.35 if is_music else 0.48)
                    q_sil_limit = float(cfg.get("question_pause_seconds", 1.6))
                    early_s = float(cfg.get("question_early_accept_seconds", 0.7))
                    q_dangling = float(cfg.get("question_pause_dangling_seconds", 2.4))
                    ww_list = cfg.get("wake_words", ["strawberry"])
                    max_t = 1.4 if is_music else float(cfg.get("max_record_seconds", 8.0))
                    voiced = 1  # the trigger chunk
                    last_voice_t = time.monotonic()
                    # Speculative STT: after 0.2 s of silence, transcribe what we have while
                    # still listening. If it's a bare "Hey Strawberry", the spec thread shows the
                    # listening face and chimes right away instead of after the full silence + STT.
                    # Speculative STT launches (max 2 per burst to spare the Groq quota): at a 0.2 s pause,
                    # or ~0.9 s into continuous speech so a run-on "Hey Strawberry what's..." chimes too.
                    specs = []
                    woke_spec = None
                    model_hit = None
                    # tier 2: the name head fired in (or just before) this burst, so it must reach Whisper
                    name_seen, name_rt["pending"] = name_rt["pending"] is not None, None
                    while utt_t < max_t:
                        raw2 = proc.stdout.read(chunk_bytes)
                        if not raw2:
                            break
                        aec = is_music or time.monotonic() < CHIME_UNTIL[0]
                        ch2, rms2, k_aec = mic_convert(raw2, echo_cancel=aec, k_ref=k_aec)
                        utt.extend(ch2)
                        utt_t += 0.1
                        cur = specs[-1] if specs else None
                        if woke_spec is None:
                            woke_spec = next((sp for sp in specs if sp["woke"]), None)
                        model_hit = ww_feed(ch2, ww_active(is_music), rms2, noise_floor, cfg)
                        if model_hit is not None and model_hit.name == "name":
                            if not name_seen:
                                print(f"[NAME] hit {model_hit.score:.2f} in burst, Whisper decides", flush=True)
                            name_seen, model_hit = True, None
                            if is_music:
                                max_t = max(max_t, utt_t + 1.5)  # room for "..., stop" after the name
                        if model_hit is not None and woke_spec is None:
                            break  # detector heard the wake/stop word: act now, don't wait for STT
                        model_hit = None
                        if any(sp.get("stopped") for sp in specs):
                            break  # a spec already stopped everything
                        if woke_spec is not None and len(woke_spec["rest"]) < 3:
                            break  # bare wake word: already chimed; the question recorder takes the stream
                        strict = woke_spec is not None or in_followup
                        if rms2 > thresh * 0.78:
                            silent_t = 0.0
                            voiced += 1
                            last_voice_t = time.monotonic()
                            for sp in specs:
                                sp["post_voiced"] += 1
                                # in a request any speech after the snapshot makes it stale;
                                # before the wake one stray noisy chunk is still ignored.
                                if sp["post_voiced"] >= (1 if strict else 2):
                                    sp["resumed"] = True
                        else:
                            silent_t += 0.1
                        # tested after this chunk's voicing (it could fire at 0.0 s before), and only
                        # after early_s of silence.
                        if (strict and cur is not None and cur["done"].is_set() and not cur["resumed"]
                                and cur["post_voiced"] == 0 and silent_t >= early_s - 0.01
                                and _ends_sentence(cur["txt"], ww_list)):
                            print(f"[T] request accepted early at {silent_t:.1f}s silence", flush=True)
                            break  # Whisper heard a finished request and nobody has spoken since
                        fin = cur if (cur is not None and cur["done"].is_set() and not cur["resumed"]) else None
                        unfinished = fin is not None and _unfinished(fin["txt"], ww_list)
                        if in_followup:
                            cur_sil = fu_dangling if unfinished else sil_limit
                        elif woke_spec is not None:
                            cur_sil = q_dangling if unfinished else q_sil_limit
                        else:
                            cur_sil = 0.85 if utt_t > 2.0 else sil_limit
                        if cur is not None and not cur["done"].is_set() and not is_music:
                            cur_sil = max(cur_sil, 0.9)  # don't end the burst before Whisper says it was a call
                        # Before the wake: pause or run-on launches. After it: one pause launch for the request.
                        # during playback/speech only one spec per burst (enough to catch "stop" or
                        # "hey strawberry" fast), and never when the Whisper budget is getting tight.
                        max_specs = 3 if woke_spec is not None else (1 if is_music else 2)
                        if (voiced >= (2 if in_followup else 3) and len(specs) < max_specs
                                and (cur is None or (cur["done"].is_set() and cur["resumed"]))
                                and stt_budget_ok("spec")
                                and (silent_t >= (0.3 if in_followup else 0.2) or (woke_spec is None and not in_followup and silent_t == 0.0
                                                         and utt_t >= (0.6 if is_music else 0.9) + 0.6 * len(specs)))):
                            specs.append(_launch_spec_stt(list(utt), len(utt), is_music, last_voice_t, cfg,
                                                          react=woke_spec is None and not in_followup))
                        if silent_t >= cur_sil - 0.01:
                            break
                    if model_hit is not None:
                        for sp in specs:
                            sp["cancel"] = True  # a spec STT still in flight must not chime a second time
                        if any(sp["woke"] for sp in specs):
                            model_hit = None  # Whisper already chimed; fall through to its path
                    if model_hit is not None:
                        if on_model_hit(model_hit, proc, chunk_bytes, utt, is_music, noise_floor, cfg):
                            time.sleep(0.35)
                            break
                        ring.clear()
                        continue
                    # during music too: a spoken "stop" is 4+ voiced chunks, and 1-2 chunk blips
                    # of a song were each costing a Whisper call.
                    # except when the stop head just scored "stop" under its threshold: a short "stop"
                    # over loud playback can be a single voiced chunk, so it gets a Whisper check.
                    rescue = (is_music and WW is not None and hasattr(WW, "recent_max")
                              and WW.recent_max("stop", 1.5) >= float(cfg.get("stop_rescue", 0.5)))
                    if rescue and voiced < 3:
                        print(f"[VAD] short burst (voiced={voiced}) but stop scored {WW.recent_max('stop', 1.5):.2f}: STT", flush=True)
                    if not name_seen and not rescue and ((voiced < 3 and not in_followup and not specs) or (in_followup and voiced < 2)):
                        print(f"[VAD] burst too short (voiced={voiced}), skipping STT", flush=True)
                        continue
                    stop_hit = None
                    for sp in specs:
                        if is_music:  # the stop head keeps listening while the spec STT runs
                            stop_hit, k_aec = feed_while(proc, chunk_bytes, sp["done"].is_set, 4.0, is_music,
                                                         k_aec, noise_floor, cfg)
                            if stop_hit is not None:
                                break
                        else:
                            sp["done"].wait(4.0)  # never run a second STT/chime alongside a spec one
                    if stop_hit is not None:
                        for sp in specs:
                            sp["cancel"] = True
                        on_model_hit(stop_hit, proc, chunk_bytes, utt, is_music, noise_floor, cfg)
                        ring.clear()
                        continue
                    if any(sp.get("stopped") for sp in specs):
                        ring.clear()
                        continue
                    woke_spec = next((sp for sp in specs if sp["woke"]), None)
                    woke = woke_spec is not None
                    early = woke and len(woke_spec["rest"]) < 3
                    last = specs[-1] if specs else None
                    if early:
                        txt = woke_spec["txt"]
                    elif last is not None and not last["resumed"] and last["txt"] is not None:
                        txt = last["txt"]
                    elif (is_music and not in_followup and not name_seen and last is not None and last["txt"] is not None
                          and (last.get("echo") or not _maybe_command(last["txt"], cfg))
                          and (len(utt) - last["n"] < 16000
                               or not stt_budget_ok("spec"))):
                        # during music/speech the spec already heard the song or Strawberry's own
                        # voice (no stop/wake word) and the burst grew by under 1 s since, or the budget
                        # is tight: don't spend a second Whisper call on the same burst.
                        STT_STATS["skipped"] += 1
                        print(f"[STT] playback burst ({last['txt']!r}), skipping the final STT", flush=True)
                        continue
                    else:
                        wav = samples_to_normalized_wav(utt)
                        prio = "q" if (in_followup or name_seen) else "ambient"
                        if is_music:
                            # Whisper in a thread while the stop head keeps getting audio; a detector
                            # stop wins and the transcript is dropped.
                            stt_res = {}
                            stt_th = threading.Thread(target=lambda: stt_res.setdefault("txt", transcribe_groq(
                                wav, cfg["groq_api_key"], music_mode=True, prio=prio)), daemon=True)
                            stt_th.start()
                            stop_hit, k_aec = feed_while(proc, chunk_bytes, lambda: not stt_th.is_alive(), 30.0,
                                                         is_music, k_aec, noise_floor, cfg)
                            if stop_hit is not None:
                                on_model_hit(stop_hit, proc, chunk_bytes, utt, is_music, noise_floor, cfg)
                                ring.clear()
                                continue
                            stt_th.join(5.0)
                            txt = stt_res.get("txt") or ""
                        else:
                            txt = transcribe_groq(wav, cfg["groq_api_key"], music_mode=is_music, prio=prio)
                    name_rt["covered"] = time.monotonic()
                    print(f"[AMBIENT-STT] {txt!r} (music={is_music} followup={in_followup} woke={woke} early={early})", flush=True)
                    # Keep arecord OPEN if nothing matched: ZERO 800ms reopen/recalibration gap!
                    if (not txt or len(txt) < 3) and not woke:
                        continue
                    if heard_stop(txt, is_music):
                        stop_everything(f"bare stop {txt!r}")
                        ring.clear()
                        continue
                    if not woke and _self_echo(txt):
                        print(f"[ECHO] my own speech, ignoring: {txt!r}", flush=True)
                        continue
                    matched, rest = wake_intent(txt, cfg.get("wake_words", ["strawberry"]))
                    if not matched and not woke and match_wake_word(txt, cfg.get("wake_words", ["strawberry"]))[0]:
                        print(f"[WAKE] name said in passing, not a call: {txt!r}", flush=True)
                    if woke and not matched:  # we already chimed; the full-burst STT just spelled it differently
                        matched, rest = True, txt
                    if not (matched or in_followup or not cfg.get("require_wake_word", True)):
                        continue
                    # Matched wake word! Handle the request.
                    if is_music and not woke:
                        duck_media()
                    if matched and STATE.get("mode") == "speaking":
                        stop_all_speech()  # a real wake word interrupts the current answer
                    # "...hey strawberry, make..." is cut off; keep listening for the rest
                    # (re-transcribed with the start, so nothing is lost) instead of acting on "make".
                    cut_off = matched and not early and len(rest) >= 3 and _is_cut_off(txt, rest)
                    if cut_off:
                        print(f"[T] request looks cut off, listening for the rest: {txt!r}", flush=True)
                    if matched and (early or len(rest) < 3 or cut_off):
                        if not woke:
                            threading.Thread(target=play_chime, args=("wake", last_voice_t), daemon=True).start()
                            update_state(mode="listening", caption="Yes? I'm listening!", heard="", heard_partial="")
                            if EDGE_WARM is not None:
                                EDGE_WARM.prewarm()
                        # Record the question from the SAME arecord: no reopen, no deaf gap after the chime.
                        wav2, txt2 = record_from_stream(
                            proc, chunk_bytes, noise_floor,
                            silence_s=q_sil_limit, max_s=float(cfg.get("max_record_seconds", 10.0)),
                            start_wait_s=float(cfg.get("question_start_wait_seconds", 7.0)),
                            pre=utt if (early or cut_off) else None,  # whole burst incl. the wake word; stripped below
                            pre_voiced=woke_spec["post_voiced"] if early else 0,
                            api_key=cfg["groq_api_key"],
                            early_s=float(cfg.get("question_early_accept_seconds", 0.7)),
                            dangling_s=float(cfg.get("question_pause_dangling_seconds", 2.4)),
                            strip_wake=cfg.get("wake_words", ["strawberry"]) if (early or cut_off) else None,
                        )
                        _stop_arecord(proc)
                        if not wav2 and cut_off and not CANCEL_LISTEN.is_set():  # the child stopped there: ask ("What should I make?")
                            ask_ctx["wav"], ask_ctx["source"] = samples_to_normalized_wav(utt), "wake"
                            handle_request(rest, cfg)
                            end_duck()
                            time.sleep(0.2)
                            break
                        if not wav2:
                            update_state(mode="idle", caption="")
                            end_duck()
                            time.sleep(0.2)
                            break
                        update_state(mode="thinking", caption="...")
                        if txt2 is None:
                            txt2 = transcribe_groq(wav2, cfg["groq_api_key"], prio="q")
                        if (early or cut_off) and txt2:
                            txt2 = _strip_wake(txt2, cfg.get("wake_words", ["strawberry"]))
                        print(f"[FOLLOW-STT] {txt2!r}", flush=True)
                        ask_ctx["wav"], ask_ctx["source"] = wav2, "wake"
                        handle_request(txt2, cfg)
                    else:
                        silent_followup = in_followup and not matched
                        if silent_followup:
                            last_say = history[-1]["content"] if history and history[-1].get("role") == "assistant" else ""
                            if _is_echo(txt, last_say):
                                print(f"[FOLLOWUP] echo of my own reply, ignoring: {txt!r}", flush=True)
                                continue
                            norm = " ".join(re.findall(r"[a-z']+", txt.lower()))
                            # "Stop Stop" was thrown away as babble (one word repeated).
                            is_stop = is_direct_stop_phrase(txt) and len(norm.split()) <= 4
                            if not is_stop and norm in _FOLLOWUP_FILLERS and not last_say.rstrip().endswith("?"):
                                print(f"[FOLLOWUP] filler/noise, ignoring: {txt!r}", flush=True)
                                continue
                            if not is_stop and norm in _FOLLOWUP_HALLUCINATIONS:
                                print(f"[FOLLOWUP] Whisper noise sentence, ignoring: {txt!r}", flush=True)
                                continue
                            if not is_stop and _is_babble(norm):
                                print(f"[FOLLOWUP] babble, ignoring: {txt!r}", flush=True)
                                continue
                            if not is_stop and _followup_side_talk(norm):
                                print(f"[FOLLOWUP] side talk, ignoring: {txt!r}", flush=True)
                                continue
                        _stop_arecord(proc)
                        LAT_REF["q_end"] = last_voice_t
                        if not woke and not silent_followup:  # follow-ups get no chime
                            threading.Thread(target=play_chime, args=("wake", last_voice_t), daemon=True).start()
                        _utt = utt  # WAV built later on the asklog worker, not here
                        ask_ctx["wav"] = lambda: samples_to_normalized_wav(_utt)
                        ask_ctx["source"] = "followup" if silent_followup else "wake"
                        handle_request(rest or txt, cfg, followup=silent_followup)
                    end_duck()
                    time.sleep(0.35)
                    break
                else:
                    # Track music/room floor smoothly
                    alpha = 0.12 if is_music else 0.04
                    noise_floor = max(25.0, noise_floor * (1.0 - alpha) + rms * alpha)
                    if not is_music and noise_floor > 220.0:
                        noise_floor = 220.0  # same cap as calibration while nothing plays
        finally:
            followup_unhear()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except Exception:
                    proc.kill()


if __name__ == "__main__":
    main()
