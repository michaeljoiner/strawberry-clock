#!/usr/bin/env python3
"""On-device keyword spotting for Strawberry ("hey strawberry", "stop").

openWakeWord-style pipeline, numpy + onnxruntime only (no openwakeword pip):
  16 kHz int16 audio -> melspectrogram.onnx (10 ms frames, 32 mels)
  -> embedding_model.onnx (76 mel frames -> 96-d vector, every 80 ms)
  -> one small classifier per keyword (last N embeddings -> score 0..1).

All keyword models share the frontend, so scoring "stop" next to the wake
word costs one tiny matmul.

Usage from assistant.py (the main loop must never block on this):

    from wakeword import WakeWorker
    ww = WakeWorker(cfg)                  # loads models, starts a thread
    ww.feed(chunk_s16_16k_mono_bytes)     # every 100 ms, non-blocking
    hit = ww.poll()                       # -> None or Hit(name, score, t_audio, t_detect)
    ww.set_active({"wake"})               # or {"wake", "stop"} while media plays
    WakeWorker(cfg, on_hit=cb)            # optional: cb(Hit) runs on the worker thread right
                                          # at detection (chime from there; keep it short)

While "stop" is active (playback), the wake word uses wake_threshold_music if
config sets it, so the clock's own music/TV needs a stricter score.

A Hit is only reported for keywords in the active set, once per refractory
window. t_audio is the time.monotonic() when the chunk that crossed the
threshold was fed, and t_detect is when the model finished scoring it.

models/melspectrogram.npz (optional, see docs/WAKEWORD.md) lets numpy's FFT replace the
ONNX melspectrogram (5.5 ms less per 160 ms on the clock); it is checked against the ONNX model
at load and ignored if it doesn't match. WAKE_NO_NP=1 forces onnxruntime.

Config wake_rec_dir (+ wake_rec_max_mb, default 1500) records what the detector hears while
"stop" is active, i.e. the echo canceller's output during playback, as 60 s wavs for retraining.

CLI:
    python3 wakeword.py score file.wav [...]   per-80 ms scores
    python3 wakeword.py far file.raw|-          false accepts on s16le 16k mono
    python3 wakeword.py bench                   CPU time per 80 ms block
"""
import os
import sys
import time
import queue
import threading
from collections import deque, namedtuple

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MODEL_DIR = os.path.join(HERE, "models")
SR = 16000
BLOCK = 1280            # 80 ms, one embedding step
MEL_CTX = 160 * 3       # extra samples the melspec model needs at the left edge
EMB_WIN = 76            # mel frames per embedding

DEFAULT_KEYWORDS = {
    # name: (file, threshold)
    "wake": ("hey_strawberry.onnx", 0.5),
    "stop": ("stop.onnx", 0.5),
    # tier 2: bare "strawberry" in any pronunciation. Never chimes; a hit sends the burst to
    # Whisper. Skipped until models/name.onnx exists; set name_threshold (0.95) in config.
    "name": ("name.onnx", 0.95),
}

Hit = namedtuple("Hit", "name score t_audio t_detect")


def _session(path, threads=1):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.intra_op_num_threads = threads
    so.inter_op_num_threads = 1
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(path, sess_options=so, providers=["CPUExecutionProvider"])


class _NpMel:
    """melspectrogram.onnx in numpy: its STFT is two 512-tap convs (window x cos/sin), which ORT runs
    as a dense conv (~8 ms per 160 ms on the clock's A35); np.fft.rfft does the same in well under
    that. melspectrogram.npz (no exporter ships yet, see docs/WAKEWORD.md) holds the window, mel matrix and clip floor. The
    loader checks it against the ONNX model and falls back to ORT on any mismatch."""

    def __init__(self, path):
        z = np.load(path)
        self.win = z["win"].astype(np.float64)
        self.melW = z["melW"].astype(np.float32)
        self.lo = float(z["lo"])

    def run(self, rows):
        """rows: [B, 1760] float32 -> [B, 1, 8, 32], same as the ONNX model (top_db 80 over the batch)."""
        fr = np.lib.stride_tricks.sliding_window_view(rows, 512, axis=1)[:, ::160]
        X = np.fft.rfft(fr * self.win, axis=-1)
        db = 10.0 * np.log10(np.maximum((X.real ** 2 + X.imag ** 2).astype(np.float32) @ self.melW, self.lo))
        return np.maximum(db, db.max() - 80.0)[:, None].astype(np.float32)


class KeywordModels:
    """Synchronous streaming scorer. Feed int16 samples, get scores per 80 ms block."""

    def __init__(self, model_dir=DEFAULT_MODEL_DIR, keywords=None, threads=1, emb_file=None):
        keywords = keywords or {k: v[0] for k, v in DEFAULT_KEYWORDS.items()}
        self.mel = _session(os.path.join(model_dir, "melspectrogram.onnx"), threads)
        emb_file = emb_file or os.environ.get("WAKE_EMB") or "embedding_model.onnx"
        self.emb = _session(os.path.join(model_dir, emb_file), threads)
        self.mel_in = self.mel.get_inputs()[0].name
        self.np_mel = None
        npz = os.path.join(model_dir, "melspectrogram.npz")
        if os.path.exists(npz) and not os.environ.get("WAKE_NO_NP"):
            try:
                nm = _NpMel(npz)
                r = np.random.default_rng(0)
                for g in (1.0, 300.0, 8000.0):
                    t = (r.normal(0, 1, (2, BLOCK + MEL_CTX)) * g).astype(np.float32)
                    if np.abs(nm.run(t) - self.mel.run(None, {self.mel_in: t})[0]).max() > 0.01:
                        raise ValueError("does not match melspectrogram.onnx")
                self.np_mel = nm
            except Exception as e:
                print("[WAKE] melspectrogram.npz unusable (%s), using onnxruntime" % e, flush=True)
        self.emb_in = self.emb.get_inputs()[0].name
        self.clf = {}
        self.meta_thr = {}     # tuned threshold shipped inside each classifier, if any
        strides = []
        for name, fn in keywords.items():
            p = fn if os.path.isabs(fn) else os.path.join(model_dir, fn)
            if not os.path.exists(p):
                continue
            s = _session(p, threads)
            n_frames = s.get_inputs()[0].shape[1]
            meta = s.get_modelmeta().custom_metadata_map or {}
            st = int(meta.get("stride", 1))
            self.clf[name] = (s, s.get_inputs()[0].name, int(n_frames), st)
            if "threshold" in meta:
                self.meta_thr[name] = float(meta["threshold"])
            strides.append(st)
        # Embeddings are computed every `stride` 80 ms blocks (1 or 2). A stride-2 model was trained on
        # every other embedding, so it costs half. Mixed strides fall back to the smallest.
        self.stride = min(strides) if strides else 1
        self.n_ctx = max([v[2] * (v[3] // self.stride) for v in self.clf.values()] + [16])
        self.reset()

    def reset(self):
        self.raw = np.zeros(0, dtype=np.int16)        # samples not yet processed
        self.hist = np.zeros(MEL_CTX, dtype=np.int16)  # left context for melspec
        self.mels = np.ones((EMB_WIN, 32), dtype=np.float32)
        self.feats = np.zeros((self.n_ctx, 96), dtype=np.float32)
        self.n_blocks = 0

    def feed(self, samples, names=None):
        """samples: int16 array. Returns a list of {name: score}, one per finished unit of stride*80 ms."""
        if samples.dtype != np.int16:
            samples = samples.astype(np.int16)
        self.raw = np.concatenate((self.raw, samples))
        unit = BLOCK * self.stride
        out = []
        while len(self.raw) >= unit:
            blk, self.raw = self.raw[:unit], self.raw[unit:]
            x = np.concatenate((self.hist, blk))
            self.hist = x[-MEL_CTX:]
            # one melspec row per 80 ms block (each with its 480-sample left context), exactly as in training
            rows = np.stack([x[k * BLOCK:k * BLOCK + BLOCK + MEL_CTX] for k in range(self.stride)])
            rows = rows.astype(np.float32)
            m = self.np_mel.run(rows) if self.np_mel is not None else self.mel.run(None, {self.mel_in: rows})[0]
            m = m.reshape(-1, 32) / 10.0 + 2.0              # 8 frames per block
            self.mels = np.vstack((self.mels, m))[-EMB_WIN:]
            e = self.emb.run(None, {self.emb_in: self.mels[None, :, :, None]})[0].reshape(1, 96)
            self.feats = np.vstack((self.feats, e))[-self.n_ctx:]
            self.n_blocks += self.stride
            scores = {}
            for name, (s, inp, n, st) in self.clf.items():
                if names is not None and name not in names:
                    continue
                if self.n_blocks < 6:                       # buffers still warming up
                    scores[name] = 0.0
                    continue
                k = st // self.stride
                f = self.feats[len(self.feats) - 1 - (n - 1) * k::k]
                scores[name] = float(s.run(None, {inp: f[None, :, :]})[0].reshape(-1)[0])
            out.append(scores)
        return out


class WakeWorker:
    """Runs KeywordModels in a daemon thread so the mic read loop never waits on inference."""

    def __init__(self, cfg=None, model_dir=None, on_hit=None):
        cfg = cfg or {}
        self.on_hit = on_hit
        self.wake_thr_music = cfg.get("wake_threshold_music")
        self.model_dir = model_dir or cfg.get("wake_model_dir") or DEFAULT_MODEL_DIR
        kw = {name: cfg.get("%s_model_file" % name, fn) for name, (fn, _) in DEFAULT_KEYWORDS.items()}
        self.refractory = float(cfg.get("wake_refractory_seconds", 1.5))
        self.patience = int(cfg.get("wake_patience", 1))   # consecutive blocks above threshold
        self.models = KeywordModels(self.model_dir, kw, threads=int(cfg.get("wake_threads", 1)),
                                    emb_file=cfg.get("wake_embedding_file"))
        # Threshold: config.json wins, else the one stored in the model, else the default.
        self.thresholds = {}
        for name, (fn, thr) in DEFAULT_KEYWORDS.items():
            self.thresholds[name] = float(cfg.get("%s_threshold" % name, self.models.meta_thr.get(name, thr)))
        self.active = {"wake"}
        self._q = queue.Queue(maxsize=50)
        self._hits = queue.Queue()
        self._last_hit = {}
        self._run = {}
        self.last_scores = {}
        self._hist = {}            # name -> deque of (monotonic time, score >= 0.3), for recent_max()
        self.busy_s = 0.0          # total inference time, for CPU accounting
        self.blocks = 0
        self.dropped = 0
        # Optional: save ~2.5 s of audio around each hit (and near misses) for tuning.
        self.dump_dir = cfg.get("wake_dump_dir") or ""
        self.dump_max = int(cfg.get("wake_dump_max", 300))
        self.near_miss = float(cfg.get("wake_near_miss", 0.0))   # e.g. 0.3: also dump scores in [0.3, thr)
        self._recent = np.zeros(0, dtype=np.int16)
        self._gen = 0              # bumped by clear(); queued audio carries the generation
        self._model_gen = 0
        self._pending = []         # [samples still to collect, path] -- dumps include 1 s after the hit
        self._dumped = 0
        self._last_near = {}
        # Optional: record exactly what the detector hears while "stop" is active (playback, so
        # this is the echo canceller's output) as 60 s wavs, to retrain on. Stops at wake_rec_max_mb.
        self.rec_dir = cfg.get("wake_rec_dir") or ""
        self.rec_max_mb = float(cfg.get("wake_rec_max_mb", 1500))
        self._rec = None           # [wave writer, path, samples written, expected t_in of next chunk]
        self._rec_full = False
        self._t = threading.Thread(target=self._loop, name="wakeword", daemon=True)
        self._t.start()

    @property
    def available(self):
        return set(self.models.clf)

    def update_cfg(self, cfg):
        """Live config: thresholds, refractory, patience and the dump settings (no restart needed)."""
        for name in self.thresholds:
            v = cfg.get("%s_threshold" % name)
            if v is not None:
                self.thresholds[name] = float(v)
        # Only keys present in cfg change anything (a partial dict must not blank the dump dir).
        if "wake_threshold_music" in cfg:
            self.wake_thr_music = cfg.get("wake_threshold_music")
        self.refractory = float(cfg.get("wake_refractory_seconds", self.refractory))
        self.patience = int(cfg.get("wake_patience", self.patience))
        if "wake_dump_dir" in cfg:
            self.dump_dir = cfg.get("wake_dump_dir") or ""
        self.dump_max = int(cfg.get("wake_dump_max", self.dump_max))
        self.near_miss = float(cfg.get("wake_near_miss", self.near_miss))
        if "wake_rec_dir" in cfg:
            self.rec_dir = cfg.get("wake_rec_dir") or ""
            self._rec_full = False
        self.rec_max_mb = float(cfg.get("wake_rec_max_mb", self.rec_max_mb))

    def recent_max(self, name, secs):
        """Highest score (>= 0.3, else 0.0) the head gave in the last secs seconds; e.g. a "stop" that
        scored under its threshold can still earn a Whisper check (assistant.py stop_rescue)."""
        now = time.monotonic()
        try:
            return max([sc for t, sc in list(self._hist.get(name, ())) if now - t <= secs] or [0.0])
        except RuntimeError:
            return 0.0

    def set_active(self, names):
        self.active = set(names)

    def feed(self, chunk):
        """chunk: bytes (s16le) or int16 ndarray, 16 kHz mono. Never blocks."""
        a = np.frombuffer(chunk, dtype=np.int16) if isinstance(chunk, (bytes, bytearray)) else chunk
        try:
            self._q.put_nowait((a, time.monotonic(), self._gen))
        except queue.Full:
            self.dropped += 1

    def poll(self):
        try:
            return self._hits.get_nowait()
        except queue.Empty:
            return None

    def clear(self):
        """Forget everything heard so far (call after the chime / a request).
        Drops pending hits, and the worker drops queued audio from before this call and resets
        the model's mel/embedding window, so the old wake word can't fire again on the next
        audio. The reset happens on the worker thread; the n_blocks warm-up then gives ~0.5 s
        of silence-safe scoring."""
        self._gen += 1
        while self.poll() is not None:
            pass
        self._run = {}

    def _loop(self):
        while True:
            a, t_in, gen = self._q.get()
            if gen != self._gen:
                continue                      # audio from before clear(): stale
            if self._model_gen != gen:
                self._model_gen = gen
                self.models.reset()
                self._run = {}
                for pd in self._pending:      # clear() usually follows a hit: save its dump now
                    self._write(pd[1])
                self._recent = np.zeros(0, dtype=np.int16)
                self._pending = []
            t0 = time.monotonic()
            try:
                res = self.models.feed(a, names=self.active)
            except Exception as e:
                print("[WAKE] inference error:", e, flush=True)
                continue
            t1 = time.monotonic()
            self.busy_s += t1 - t0
            self.blocks += len(res)
            if self.rec_dir or self._rec:
                self._record(a, t_in)
            if self.dump_dir:
                self._recent = np.concatenate((self._recent, a))[-SR * 7 // 2:]
                for pd in self._pending:
                    pd[0] -= len(a)
                for pd in [pd for pd in self._pending if pd[0] <= 0]:
                    self._pending.remove(pd)
                    self._write(pd[1])
            for scores in res:
                self.last_scores = scores
                for name, sc in scores.items():
                    if sc >= 0.3:
                        self._hist.setdefault(name, deque(maxlen=32)).append((t1, sc))
                    if name not in self.active:
                        continue
                    thr = self.thresholds.get(name, 0.5)
                    if name == "wake" and self.wake_thr_music is not None and "stop" in self.active:
                        thr = float(self.wake_thr_music)
                    if sc >= thr:
                        self._run[name] = self._run.get(name, 0) + 1
                    else:
                        self._run[name] = 0
                        if self.near_miss and sc >= self.near_miss and t1 - self._last_near.get(name, -1e9) >= 2.0:
                            self._last_near[name] = t1
                            self._dump(name, sc, "near")
                    if self._run.get(name, 0) >= self.patience:
                        if t1 - self._last_hit.get(name, -1e9) >= self.refractory:
                            self._last_hit[name] = t1
                            hit = Hit(name, sc, t_in, t1)
                            self._hits.put(hit)
                            if self.on_hit is not None:
                                try:
                                    self.on_hit(hit)
                                except Exception as e:
                                    print("[WAKE] on_hit error:", e, flush=True)
                            print("[WAKE] hit %s %.3f infer %.0f ms" % (name, sc, (t1 - t0) * 1000), flush=True)
                            self._dump(name, sc, "hit")
                        self._run[name] = 0

    def _dump(self, name, score, kind):
        """Save ~2.5 s before and 1 s after a hit (or near miss) as a wav, for tuning.
        Filenames say whether playback was on ("play": the stop model was active)."""
        if not self.dump_dir:
            return
        if len(self._pending) > 4:
            return
        if self._dumped == 0 and os.path.isdir(self.dump_dir):   # cap counts files kept across restarts
            self._dumped = sum(f.endswith(".wav") for f in os.listdir(self.dump_dir))
        if self._dumped >= self.dump_max:
            # At the cap: drop the oldest near-miss files first, then the oldest hits, and keep dumping.
            try:
                fs = sorted(f for f in os.listdir(self.dump_dir) if f.endswith(".wav"))  # names start with the time
                extra = len(fs) - self.dump_max + 1
                if extra > 0:
                    order = [f for f in fs if "_near_" in f] + [f for f in fs if "_near_" not in f]
                    for f in order[:extra]:
                        os.remove(os.path.join(self.dump_dir, f))
                self._dumped = len(fs) - max(0, extra)
            except OSError as e:
                print("[WAKE] dump rotate failed:", e, flush=True)
                return
        tag = "play" if "stop" in self.active else "idle"
        name = "%s_%s_%s_%s_%.3f.wav" % (time.strftime("%Y%m%d-%H%M%S"), name, kind, tag, score)
        self._pending.append([SR, os.path.join(self.dump_dir, name)])
        self._dumped += 1

    def _record(self, a, t_in):
        """Append fed audio to rec_dir/<time>.wav while "stop" is active. A new file starts every 60 s,
        after a gap in the feed (clear() drops audio, the gate closed) or when playback stops."""
        import wave
        on = bool(self.rec_dir) and "stop" in self.active and not self._rec_full
        r = self._rec
        if r is not None and (not on or r[2] >= SR * 60 or abs(t_in - r[3]) > 0.5):
            try:
                r[0].close()
            except Exception:
                pass
            self._rec = r = None
        if not on:
            return
        try:
            if r is None:
                os.makedirs(self.rec_dir, exist_ok=True)
                used = sum(os.path.getsize(os.path.join(self.rec_dir, f)) for f in os.listdir(self.rec_dir))
                if used > self.rec_max_mb * 1e6:
                    self._rec_full = True
                    print("[WAKE] recorder: %s holds %.0f MB, stopped" % (self.rec_dir, used / 1e6), flush=True)
                    return
                now = time.time()   # name = wall time of the first chunk, to the ms (lines up with logs)
                path = os.path.join(self.rec_dir, time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "_%03d.wav" % (now % 1 * 1000))
                w = wave.open(path, "wb")
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
                self._rec = r = [w, path, 0, t_in]
            r[0].writeframes(a.tobytes())
            r[2] += len(a)
            r[3] = t_in + len(a) / SR
        except Exception as e:
            print("[WAKE] recorder failed:", e, flush=True)
            self.rec_dir = ""
            self._rec = None

    def _write(self, path):
        try:
            import wave
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with wave.open(path, "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
                w.writeframes(self._recent.tobytes())
        except Exception as e:
            print("[WAKE] dump failed:", e, flush=True)
            self.dump_dir = ""

    def stats(self):
        """Inference CPU share of one core since start, and blocks processed."""
        return {"blocks": self.blocks, "busy_s": round(self.busy_s, 2), "dropped": self.dropped,
                "core_pct": round(100 * self.busy_s / max(self.blocks * self.models.stride * BLOCK / SR, 1e-9), 1)}


# ---------------------------------------------------------------- CLI tools

def _read_wav(path):
    import wave
    with wave.open(path, "rb") as w:
        assert w.getsampwidth() == 2, "need 16-bit wav"
        sr, ch = w.getframerate(), w.getnchannels()
        a = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    if ch > 1:
        a = a.reshape(-1, ch)[:, 0]
    if sr != SR:
        idx = np.arange(0, len(a), sr / SR)
        a = np.interp(idx, np.arange(len(a)), a.astype(np.float32)).astype(np.int16)
    return a


def _main(argv):
    md = os.environ.get("WAKE_MODEL_DIR", DEFAULT_MODEL_DIR)
    if not argv or argv[0] == "bench":
        km = KeywordModels(md)
        x = (np.random.randn(SR * 30) * 800).astype(np.int16)
        t0 = time.process_time(); w0 = time.time()
        n = len(km.feed(x))
        cpu, wall = time.process_time() - t0, time.time() - w0
        u = 0.08 * km.stride
        print("models:", sorted(km.clf), "stride:", km.stride, "units:", n)
        print("per %d ms unit: %.1f ms wall, %.1f ms cpu -> %.1f%% of one core"
              % (u * 1000, wall / n * 1000, cpu / n * 1000, cpu / n / u * 100))
        return
    if argv[0] == "score":
        km = KeywordModels(md)
        for p in argv[1:]:
            km.reset()
            res = km.feed(_read_wav(p))
            best = {k: max((r.get(k, 0) for r in res), default=0) for k in km.clf}
            print(p, " ".join("%s=%.3f" % kv for kv in sorted(best.items())))
            if len(argv) == 2:
                for i, r in enumerate(res):
                    print("%6.2fs " % ((i + 1) * km.stride * BLOCK / SR) + " ".join("%s=%.3f" % kv for kv in sorted(r.items())))
        return
    if argv[0] == "far":
        thr = float(os.environ.get("THR", "0.5"))
        km = KeywordModels(md)
        f = sys.stdin.buffer if argv[1] == "-" else open(argv[1], "rb")
        hits = {k: 0 for k in km.clf}; last = {k: -99.0 for k in km.clf}; t = 0.0
        while True:
            b = f.read(BLOCK * 2 * 25)
            if not b:
                break
            for r in km.feed(np.frombuffer(b, dtype=np.int16)):
                t += km.stride * BLOCK / SR
                for k, s in r.items():
                    if s >= thr and t - last[k] > 1.5:
                        hits[k] += 1; last[k] = t
                        print("  hit %s %.3f at %.1fs" % (k, s, t))
        h = t / 3600
        print("audio %.2f h, thr %.2f: " % (h, thr) + " ".join("%s=%d (%.2f/h)" % (k, v, v / max(h, 1e-9)) for k, v in hits.items()))
        return
    print(__doc__)


if __name__ == "__main__":
    _main(sys.argv[1:])
