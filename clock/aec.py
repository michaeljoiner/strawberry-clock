"""Reference echo canceller for the clock.

The mic hears the clock's own music, video sound and voice. assistant.py already
subtracts one mic from the other (L - k*R), which takes about 12 dB off. This module
removes another 10-17 dB by using what was actually sent to the speaker:

    aec = RefAEC()
    aec.push_pcm(raw, 48000, 2, src="music")   # bytes on their way to aplay, in order
    clean = aec.process(mic_chunk, raw=left)   # int16 array, same length as mic_chunk

How it works
  * The echo is the played signal after a long, constant delay (aplay + dmix + amp,
    0.3-1.2 s) and a short filter (the speaker and the case, about 40 ms).
  * The delay is found by cross-correlating the last 1.5 s of mic with the last 3 s
    of reference at 4 kHz. Reference and mic are then lined up by sample counts.
  * The short filter is modelled by speexdsp's echo canceller (libspeexdsp, already on
    the clock; called through ctypes). It adapts on its own and handles a child
    talking over the music.
  * A playback stream that starts, stops or resumes breaks the count alignment, so the
    delay is searched again: after mark_gap(), when the source name changes, or after
    a pause in the pushes. While locked, the delay is re-checked every 2 s, which also
    catches samples dropped by arecord or aplay.

Measured offline on a real clock recording (music at normal volume, mic after L - k*R):
12 dB less echo in the first seconds, 17 dB after 5 s; wake model hits with a voice as
loud as the music 38% -> 84%. Cost on the Mac: 2 ms per second of audio.

Without libspeexdsp or numpy the class still works and returns the input unchanged
(self.available is False).
"""
import ctypes
import ctypes.util
import threading
import time

import numpy as np

RATE = 16000
_SPEEX_ECHO_SET_SAMPLING_RATE = 24


def _load_speex():
    for name in ("libspeexdsp.so.1", ctypes.util.find_library("speexdsp"), "/opt/homebrew/lib/libspeexdsp.dylib"):
        if not name:
            continue
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        lib.speex_echo_state_init.restype = ctypes.c_void_p
        lib.speex_echo_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_echo_cancellation.argtypes = [ctypes.c_void_p] * 4
        lib.speex_echo_cancellation.restype = None
        lib.speex_echo_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_echo_state_reset.argtypes = [ctypes.c_void_p]
        lib.speex_echo_state_reset.restype = None
        return lib
    return None


def pcm_to_16k_mono(raw, rate, channels):
    """Interleaved S16_LE bytes -> float array at 16 kHz mono. 48 kHz is averaged in threes, the
    same way the mic path is downsampled, so both sides fold high frequencies alike."""
    a = np.frombuffer(raw[:len(raw) // (2 * channels) * 2 * channels], dtype="<i2").astype(np.float64)
    if channels > 1:
        a = a.reshape(-1, channels).mean(axis=1)
    if rate == 48000:
        n = len(a) // 3 * 3
        return a[:n].reshape(-1, 3).mean(axis=1)
    if rate == RATE:
        return a
    n_out = int(len(a) * RATE / rate)
    return np.interp(np.arange(n_out) * (rate / RATE), np.arange(len(a)), a)


class RefAEC:
    def __init__(self, frame=160, tail=1024, max_delay_s=2.0, pre=128, recheck_s=2.0):
        self.frame = frame
        self.tail = tail
        self.pre = pre                      # the reference is handed over this many samples early, so
                                            # the echo always comes after it even if the delay estimate is a bit off
        self.max_delay = int(max_delay_s * RATE)
        self.recheck = int(recheck_s * RATE)
        self.lock = threading.Lock()        # guards the reference ring (pushed from playback threads)
        self.ref = np.zeros(self.max_delay + 4 * RATE)   # circular: timeline index i lives at i % len
        self.ref_n = 0                      # total reference samples pushed
        self.ref_gap_n = 0                  # reference index where the current stream started
        self.ref_src = None
        self.ref_t = 0.0                    # time of the last push
        self.ref_rem = {}                   # src -> leftover bytes that did not fill a 16 kHz sample
        self.mic_hist = np.zeros(int(1.5 * RATE))
        self.mic_n = 0                      # total mic samples processed
        self.srch_n = 0                     # mic samples since the last gap (usable for the search)
        self.offset = None                  # ref index = mic index + offset (None: unknown)
        self.since_search = 0
        self.cand = None                    # a delay seen once; it counts when the next search agrees
        self.ein = self.eout = 0.0          # energy in/out while the reference plays (for the stats)
        self.stats = {"searches": 0, "locks": 0, "relocks": 0, "frames": 0, "erle_db": 0.0, "lead_ms": 0}
        self._lib = _load_speex()
        self._st = None
        if self._lib is not None:
            self._st = self._lib.speex_echo_state_init(frame, tail)
            r = ctypes.c_int(RATE)
            self._lib.speex_echo_ctl(self._st, _SPEEX_ECHO_SET_SAMPLING_RATE, ctypes.byref(r))
        self.available = self._st is not None
        self._out = np.zeros(frame, dtype=np.int16)

    # -- reference side (any thread) -------------------------------------------
    def push_ref(self, samples, src=None):
        """16 kHz mono samples on their way to the speaker, in playback order."""
        x = np.asarray(samples, dtype=np.float64)
        n = len(x)
        if n == 0:
            return
        now = time.monotonic()
        with self.lock:
            if src != self.ref_src or now - self.ref_t > 1.0:
                self._gap_locked(ref=True)          # another stream, or the same one after a pause
            self.ref_src, self.ref_t = src, now
            size = len(self.ref)
            if n > size:
                self.ref_n += n - size
                x, n = x[-size:], size
            p = self.ref_n % size
            first = min(n, size - p)
            self.ref[p:p + first] = x[:first]
            if first < n:
                self.ref[:n - first] = x[first:]
            self.ref_n += n

    def push_pcm(self, raw, rate=48000, channels=2, src=None):
        """Raw S16_LE bytes exactly as written to aplay."""
        step = 2 * channels * (3 if rate == 48000 else 1)
        buf = self.ref_rem.pop(src, b"") + raw
        cut = len(buf) // step * step
        if cut < len(buf):
            self.ref_rem[src] = buf[cut:]
        if cut:
            self.push_ref(pcm_to_16k_mono(buf[:cut], rate, channels), src)

    def mark_gap(self, ref=True):
        """A stream restarted. ref=True: playback (new song, resume, new sentence). ref=False: the mic
        was reopened. Either way the alignment has to be found again."""
        with self.lock:
            self._gap_locked(ref)

    def _gap_locked(self, ref):
        self.offset = None
        self.cand = None
        self.since_search = 0
        self.srch_n = 0
        if ref:
            self.ref_gap_n = self.ref_n

    def _ref_slice(self, a, b, since=None):
        """Reference samples with timeline index [a, b); zeros where there are none (call with the lock)."""
        out = np.zeros(b - a)
        size = len(self.ref)
        lo, hi = max(a, self.ref_n - size, 0 if since is None else since), min(b, self.ref_n)
        if hi > lo:
            p, m = lo % size, hi - lo
            first = min(m, size - p)
            out[lo - a:lo - a + first] = self.ref[p:p + first]
            if first < m:
                out[lo - a + first:hi - a] = self.ref[:m - first]
        return out

    # -- delay search ------------------------------------------------------------
    def _search(self):
        """Where does the last 0.75-1.5 s of mic sit in the reference? Returns the offset or None."""
        self.stats["searches"] += 1
        n_mic = min(self.srch_n, len(self.mic_hist)) // 4 * 4
        if n_mic < RATE * 3 // 4:
            return None
        span = n_mic + self.max_delay // 4 * 4
        with self.lock:
            ref_end = self.ref_n
            x = self._ref_slice(ref_end - span, ref_end, since=self.ref_gap_n)
        y = self.mic_hist[-n_mic:]
        if np.abs(x).max() < 30 or y.std() < 1:
            return None
        x = x.reshape(-1, 4).mean(axis=1)                       # 4 kHz is plenty for a +-4 sample answer
        y = y.reshape(-1, 4).mean(axis=1)
        nfft = 1 << int(np.ceil(np.log2(len(x) + len(y))))
        C = np.fft.rfft(x, nfft) * np.conj(np.fft.rfft(y, nfft))  # c[k] = sum x[n+k] y[n]: y sits at x[k:]
        C /= np.abs(C) + 1e-2 * np.abs(C).mean() + 1e-9          # phase transform: sharp peak on music
        fr = np.fft.rfftfreq(nfft, 4.0 / RATE)
        C[(fr < 250) | (fr > 1800)] = 0                          # where the little speaker is loud and clean
        c = np.abs(np.fft.irfft(C, nfft)[:len(x) - len(y) + 1])
        k = int(np.argmax(c))
        peak = c[k]
        rest = c.copy()
        rest[max(0, k - 20):k + 20] = 0
        # On the clock a true peak is 13-50x the floor and 1.6-5x the next highest peak.
        if peak < 9.0 * np.sqrt((rest ** 2).mean()) or peak < 1.4 * rest.max():
            return None
        frac = 0.0
        if 0 < k < len(c) - 1:                                   # parabola through the peak: finer than 4 samples
            den = c[k - 1] - 2 * c[k] + c[k + 1]
            if den < 0:
                frac = 0.5 * (c[k - 1] - c[k + 1]) / den
        self.stats["lead_ms"] = int((span - 4 * (k + frac) - n_mic) * 1000 / RATE)
        # x[4k] lines up with y[0]: ref index (ref_end - span + 4k) <-> mic index (mic_n - n_mic)
        return (ref_end - span + int(round(4 * (k + frac)))) - (self.mic_n - n_mic) + self.pre

    def _maybe_search(self, n):
        self.since_search += n
        if self.offset is None:
            # every 0.25 s at first; after 4 s without a lock (very quiet playback) once a second,
            # because a search costs about 35 ms on the clock
            every = RATE // 4 if self.srch_n < 4 * RATE else RATE
            if self.since_search < every or self.srch_n < RATE * 3 // 4:
                return
            self.since_search = 0
            off = self._search()
            if off is not None and self.cand is not None and abs(off - self.cand) <= 16:
                self.offset = off                   # two searches 0.25 s apart agree: locked
                self.cand = None
                self.stats["locks"] += 1
            else:
                self.cand = off                     # a single answer can be a fluke (seen on a quiet mic)
        elif self.since_search >= (RATE // 2 if self.cand is not None else self.recheck):
            self.since_search = 0
            off = self._search()
            if off is None or abs(off - self.offset) <= 48:
                self.cand = None
            elif self.cand is not None and abs(off - self.cand) <= 16:
                self.offset = off                   # two searches agree: samples were dropped somewhere, follow
                self.cand = None
                self.stats["relocks"] += 1
                self._lib.speex_echo_state_reset(self._st)
            else:
                self.cand = off                     # one odd answer is not enough to move

    # -- mic side (one thread) ---------------------------------------------------
    def process(self, mic, raw=None):
        """mic: 16 kHz mono samples (after L - k*R). raw: one plain mic channel for the same span; the
        echo is louder there, so the delay search uses it. Returns an int16 array of the same length."""
        d = np.clip(np.asarray(mic, dtype=np.float64), -32768, 32767).astype(np.int16)
        n = len(d)
        if not self.available or n == 0:
            return d
        h = d if raw is None else np.asarray(raw, dtype=np.float64)
        if n >= len(self.mic_hist):
            self.mic_hist[:] = h[-len(self.mic_hist):]
        else:
            self.mic_hist[:-n] = self.mic_hist[n:]
            self.mic_hist[-n:] = h
        start = self.mic_n
        self.mic_n += n
        self.srch_n += n
        if time.monotonic() - self.ref_t < 3.0 or self.offset is not None:
            self._maybe_search(n)
        with self.lock:
            off = self.offset                       # a playback thread may clear it at any moment
            if off is None:
                return d
            x = self._ref_slice(start + off, start + off + n)
            if start + off > self.ref_n + RATE:
                self.offset = None                  # playback ended a while ago: forget the alignment
        if not x.any():
            return d                                # nothing was playing for this chunk
        xi = np.clip(x, -32768, 32767).astype(np.int16)
        out = d.copy()
        f, lib, st, ob = self.frame, self._lib, self._st, self._out
        for i in range(0, n - f + 1, f):
            a = np.ascontiguousarray(d[i:i + f])
            b = np.ascontiguousarray(xi[i:i + f])
            lib.speex_echo_cancellation(st, a.ctypes.data, b.ctypes.data, ob.ctypes.data)
            out[i:i + f] = ob
        self.stats["frames"] += n // f
        e_in = float(np.dot(d.astype(np.float64), d))
        e_out = float(np.dot(out.astype(np.float64), out))
        self.ein = 0.9 * self.ein + e_in
        self.eout = 0.9 * self.eout + e_out
        self.stats["erle_db"] = round(10 * np.log10((self.ein + 1.0) / (self.eout + 1.0)), 1)
        return out


def _bench(seconds=30):
    """CPU cost on this machine: python3 aec.py bench"""
    rng = np.random.default_rng(1)
    x = rng.normal(0, 3000, RATE * seconds)
    h = rng.normal(0, 0.05, 300) * np.exp(-np.arange(300) / 60.0)
    y = np.convolve(x, h)[:len(x)]
    y = np.concatenate((np.zeros(6000), y))[:len(x)] + rng.normal(0, 20, len(x))
    a = RefAEC()
    if not a.available:
        print("libspeexdsp not found: canceller is a pass-through")
        return
    t0 = time.process_time()
    out = []
    for i in range(0, len(x) - 1599, 1600):
        a.push_ref(x[i:i + 1600], "bench")
        out.append(a.process(y[i:i + 1600]))
    cpu = time.process_time() - t0
    o = np.concatenate(out).astype(np.float64)
    m = len(o) // 2
    erle = 10 * np.log10((y[m:len(o)] ** 2).mean() / max(1e-9, (o[m:] ** 2).mean()))
    print("%d s of audio: %.2f s cpu = %.1f%% of one core; ERLE second half %.1f dB; %s"
          % (seconds, cpu, 100 * cpu / seconds, erle, a.stats))


if __name__ == "__main__":
    import sys
    if sys.argv[1:2] == ["bench"]:
        _bench()
    else:
        print(__doc__)
