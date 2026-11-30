"""Pre-connected edge-tts websocket.

edge_tts.Communicate opens a new TLS websocket for every utterance: ~480 ms on the A35 before
synthesis even starts. On an already-open socket, first audio arrives ~130-150 ms after the
SSML is sent, and one socket serves many turns. So the assistant calls prewarm() as soon as it
hears speech (the connect overlaps recording + STT + LLM) and stream() reuses that socket.

Any failure raises, and the caller falls back to the stock edge_tts path.
"""
import asyncio
import queue
import threading
import time
from xml.sax.saxutils import escape

import aiohttp
from edge_tts import communicate as C
from edge_tts.data_classes import TTSConfig

_CFG_MSG = (
    "X-Timestamp:{ts}\r\nContent-Type:application/json; charset=utf-8\r\nPath:speech.config\r\n\r\n"
    '{{"context":{{"synthesis":{{"audio":{{"metadataoptions":{{'
    '"sentenceBoundaryEnabled":"false","wordBoundaryEnabled":"false"}},'
    '"outputFormat":"audio-24khz-48kbitrate-mono-mp3"}}}}}}}}\r\n'
)


class EdgeWarm:
    # Measured on the clock: the server keeps an idle socket for at least 30 s and
    # drops it by 45 s; websocket pings don't extend that. So:
    #  - stream() reuses a socket idle under REUSE_S;
    #  - prewarm() (speech start / wake) reconnects if it has been idle PREWARM_FRESH_S or more, so
    #    the socket still has >= 10 s of life when the answer is spoken after STT + LLM. Before, a
    #    socket idle 12 s passed the prewarm check, then aged past the limit during STT + LLM and
    #    reconnected at speak time (first audio 1.0-1.8 s);
    #  - for KEEP_WARM_S after each turn, a keeper reconnects in the background at KEEPER_AT_S idle,
    #    so follow-ups and the next question within a couple of minutes find a fresh socket.
    REUSE_S = 25.0
    PREWARM_FRESH_S = 15.0
    KEEPER_AT_S = 20.0
    KEEP_WARM_S = 120.0

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="edgewarm", daemon=True).start()
        self._session = None
        self._ws = None
        self._last_used = 0.0
        self._last_turn = 0.0
        self._busy = 0
        self._alock = None
        self.connects = {"prewarm": 0, "speak": 0, "keepwarm": 0}
        asyncio.run_coroutine_threadsafe(self._keeper(), self.loop)

    # ---- loop-side helpers -------------------------------------------------
    async def _close(self):
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _ensure(self, fresh_s=None, why="speak"):
        if self._alock is None:
            self._alock = asyncio.Lock()
        async with self._alock:
            ws = self._ws
            if ws is not None and not ws.closed and time.monotonic() - self._last_used < (fresh_s or self.REUSE_S):
                return ws
            await self._close()
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=5))
            t0 = time.monotonic()
            self._ws = await self._session.ws_connect(
                f"{C.WSS_URL}&ConnectionId={C.connect_id()}"
                f"&Sec-MS-GEC={C.DRM.generate_sec_ms_gec()}&Sec-MS-GEC-Version={C.SEC_MS_GEC_VERSION}",
                compress=15,
                headers=C.DRM.headers_with_muid(C.WSS_HEADERS),
                ssl=C._SSL_CTX,
            )
            self._last_used = time.monotonic()
            self.connects[why] = self.connects.get(why, 0) + 1
            print(f"[TTS] edge ws connected in {time.monotonic() - t0:.2f}s ({why})", flush=True)
            return self._ws

    async def _keeper(self):
        """Background refresh for KEEP_WARM_S after each turn (never while a turn is streaming)."""
        while True:
            await asyncio.sleep(2.0)
            now = time.monotonic()
            if (self._busy == 0 and self._ws is not None and now - self._last_turn < self.KEEP_WARM_S
                    and now - self._last_used >= self.KEEPER_AT_S):
                try:
                    await self._ensure(fresh_s=self.KEEPER_AT_S, why="keepwarm")
                except Exception as e:
                    print(f"[TTS] edge keepwarm failed: {e}", flush=True)

    async def _turn(self, text, voice, rate, pitch, q):
        clean = True
        self._busy += 1
        try:
            tc = TTSConfig(voice, rate, "+0%", pitch, "SentenceBoundary")
            ssml = C.mkssml(tc, escape(C.remove_incompatible_characters(text)))
            for attempt in range(2):
                ws = await self._ensure()
                try:
                    await ws.send_str(_CFG_MSG.format(ts=C.date_to_string()))
                    await ws.send_str(C.ssml_headers_plus_data(C.connect_id(), C.date_to_string(), ssml))
                    break
                except Exception as e:
                    # Server dropped the idle socket ("Cannot write to closing transport"); nothing
                    # was sent or received yet, so reconnect once and resend.
                    await self._close()
                    if attempt == 1:
                        raise
                    print(f"[TTS] edge ws was stale ({e}), reconnecting", flush=True)
            clean = False
            got = False
            async for m in ws:
                if m.type == aiohttp.WSMsgType.BINARY:
                    hl = int.from_bytes(m.data[:2], "big")
                    params, data = C.get_headers_and_data(m.data, hl)
                    if params.get(b"Path") == b"audio" and data:
                        got = True
                        q.put(data)
                elif m.type == aiohttp.WSMsgType.TEXT:
                    if "Path:turn.end" in m.data:
                        clean = True
                        break
                else:  # CLOSE / CLOSED / ERROR
                    break
            self._last_used = time.monotonic()
            if not clean:
                raise RuntimeError("edge socket closed mid-turn")
            if not got:
                raise RuntimeError("no audio")
            q.put(None)
        except BaseException as e:  # incl. CancelledError: never leave a half-read turn on the socket
            if not clean:
                await self._close()
            q.put(e if isinstance(e, Exception) else RuntimeError("cancelled"))
            if not isinstance(e, Exception):
                raise
        finally:
            self._busy -= 1
            self._last_turn = time.monotonic()

    # ---- thread-safe API -----------------------------------------------------
    def prewarm(self):
        """Non-blocking: open the socket now so the next stream() skips the ~0.5 s connect."""
        fut = asyncio.run_coroutine_threadsafe(self._ensure(fresh_s=self.PREWARM_FRESH_S, why="prewarm"), self.loop)
        fut.add_done_callback(lambda f: f.exception() and print(f"[TTS] edge prewarm failed: {f.exception()}", flush=True))

    def stream(self, text, voice, rate="+0%", pitch="+0Hz", first_timeout=4.0, gap_timeout=6.0):
        """Yields MP3 chunks. Raises on any failure (caller falls back)."""
        q = queue.Queue()
        fut = asyncio.run_coroutine_threadsafe(self._turn(text, voice, rate, pitch, q), self.loop)
        done = False
        try:
            timeout = first_timeout
            while True:
                item = q.get(timeout=timeout)
                if item is None:
                    done = True
                    return
                if isinstance(item, Exception):
                    done = True
                    raise item
                timeout = gap_timeout
                yield item
        except queue.Empty:
            raise RuntimeError("edge warm stream timed out")
        finally:
            if not done:
                fut.cancel()  # _turn closes the socket so leftovers can't leak into the next turn
