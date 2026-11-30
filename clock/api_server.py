#!/usr/bin/env python3
"""Companion-app HTTP API for the clock (contract: API.md).

Stdlib only. Runs a ThreadingHTTPServer in a daemon thread inside assistant.py, so it
can call the live MusicPlayer directly. Handlers only read state or start work in a
thread; nothing here runs on the voice path.

    api_server.start(hooks)   # hooks: dict of callables/objects, see Hooks below
"""
import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TOKEN_FILE = "/data/strawberry/api_token"
VOLUME_BIN = "/usr/local/bin/clock-volume"
VOLUME_PUB = ("/run/clock/volume", "/var/lib/clock/volume")
STARTED = time.time()
API_VERSION = 1

# Hooks (filled by start()):
#   asklog        AskLog instance
#   music         MusicPlayer (stop, next_track, play_query, playing, current_title)
#   state         () -> dict copy of STATE
#   cfg           () -> config dict
#   stop_speech   () -> None
#   play_music    (query) -> (ok, title_or_None, error_code, message)   optional; default uses music.play_query
#   play_video    (query) -> (ok, title_or_None, error_code, message)   optional; 503 if missing
#   stop_video    () -> None                                              optional
#   is_blocked    (text) -> bool                                          optional kid-safe check
H = {}
_last_query = {"music": None, "video": None}


def _log(msg):
    print("[API] " + msg, flush=True)


def load_token(path=TOKEN_FILE):
    try:
        with open(path) as f:
            t = f.read().strip()
        if len(t) >= 16:
            return t
    except FileNotFoundError:
        pass
    except Exception as e:
        _log("token read failed: %s" % e)
    t = secrets.token_urlsafe(24)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(t + "\n")
        _log("generated new API token in %s" % path)
    except Exception as e:
        _log("token write failed: %s" % e)
    return t


def _lan_ok(addr):
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def read_volume():
    for p in VOLUME_PUB:
        try:
            with open(p) as f:
                v = f.read().strip()
            if v.isdigit():
                return int(v)
        except Exception:
            continue
    return None


def set_volume(direction=None, level=None):
    args = [VOLUME_BIN]
    if level is not None:
        args += ["set", str(max(0, min(100, int(level))))]
    else:
        args.append("up" if direction == "up" else "down")
    subprocess.call(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    time.sleep(0.05)
    return read_volume()


def _now_playing(st):
    mode = st.get("mode")
    music = H.get("music")
    if mode == "video":
        return {"kind": "video", "title": st.get("video_title") or st.get("caption") or None,
                "query": _last_query["video"]}
    if music is not None and getattr(music, "playing", False):
        return {"kind": "music", "title": getattr(music, "current_title", None) or st.get("song_title") or None,
                "query": _last_query["music"]}
    return None


def status():
    st = dict(H["state"]()) if H.get("state") else {}
    cfg = H["cfg"]() if H.get("cfg") else {}
    al = H.get("asklog")
    return {
        "ok": True,
        "mode": st.get("mode") or "idle",
        "mood": st.get("mood") or "happy",
        "caption": st.get("caption") or "",
        "bedtime": bool(st.get("bedtime")),
        "now_playing": _now_playing(st),
        "volume": read_volume(),
        "kid_name": st.get("kid_name") or cfg.get("kid_name") or "",
        "assistant_name": cfg.get("assistant_name") or "Strawberry",
        "last_ask_id": al.last_id() if al else None,
        "uptime_s": int(time.time() - STARTED),
    }


def _default_play_music(query):
    music = H.get("music")
    if music is None:
        return False, None, "unavailable", "Music player not ready"
    cfg = H["cfg"]() if H.get("cfg") else {}
    playlists = cfg.get("playlists", {})
    q_low = query.lower().strip()
    resolved = playlists.get(q_low)
    if not resolved:
        for k, v in playlists.items():
            if k in q_low:
                resolved = v
                break
    resolved = resolved or query
    if H.get("stop_video"):
        try:
            H["stop_video"]()
        except Exception:
            pass
    threading.Thread(target=music.play_query, args=(resolved,), daemon=True).start()
    return True, None, None, None


class Handler(BaseHTTPRequestHandler):
    server_version = "Strawberry/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet; we log our own one-liners
        pass

    # ---------------------------------------------------------- helpers
    def _send(self, code, obj=None, body=None, ctype="application/json", head=False):
        if body is None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _err(self, code, err, msg):
        self._send(code, {"ok": False, "error": err, "message": msg})

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > 16384:
            raise ValueError("body too large")
        raw = self.rfile.read(n)
        obj = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(obj, dict):
            raise ValueError("JSON object expected")
        return obj

    def _authed(self, qs):
        tok = self.server.token
        auth = self.headers.get("Authorization") or ""
        given = auth[7:].strip() if auth.lower().startswith("bearer ") else (qs.get("token") or [""])[0]
        return bool(given) and secrets.compare_digest(given, tok)

    def _route(self, method):
        t0 = time.monotonic()
        url = urlparse(self.path)
        path = url.path.rstrip("/")
        qs = parse_qs(url.query)
        if not _lan_ok(self.client_address[0]):
            return self._err(403, "lan_only", "Only devices on the home network can use this")
        if not path.startswith("/api/v1"):
            return self._err(404, "not_found", "Unknown path")
        sub = path[len("/api/v1"):] or "/"
        if sub == "/health" and method in ("GET", "HEAD"):
            return self._send(200, {"ok": True, "name": "Strawberry", "api": API_VERSION}, head=method == "HEAD")
        if not self._authed(qs):
            return self._err(401, "unauthorized", "Missing or wrong token")
        try:
            self._dispatch(method, sub, qs)
        except ValueError as e:
            self._err(400, "bad_request", str(e))
        except Exception as e:
            _log("%s %s failed: %s" % (method, sub, e))
            self._err(500, "internal", "Something went wrong")
        if sub != "/status":
            _log("%s %s (%.0fms)" % (method, sub, (time.monotonic() - t0) * 1000))

    def _dispatch(self, method, sub, qs):
        al = H.get("asklog")
        if sub == "/status" and method == "GET":
            return self._send(200, status())

        if sub == "/play" and method == "POST":
            b = self._json_body()
            query = str(b.get("query") or "").strip()[:200]
            kind = (b.get("kind") or "music").lower()
            if not query:
                raise ValueError("query is required")
            if kind not in ("music", "video"):
                raise ValueError("kind must be music or video")
            if H.get("is_blocked") and H["is_blocked"](query):
                return self._err(403, "blocked", "That's not something Strawberry can play")
            st = H["state"]() if H.get("state") else {}
            if kind == "video":
                fn = H.get("play_video")
                if not fn:
                    return self._err(503, "unavailable", "Videos aren't set up on this clock yet")
                if st.get("bedtime"):
                    return self._err(409, "busy", "No videos at bedtime")
            else:
                fn = H.get("play_music") or _default_play_music
            if H.get("stop_speech"):
                H["stop_speech"]()
            ok, title, code, msg = fn(query)
            if not ok:
                http = {"blocked": 403, "busy": 409, "unavailable": 503}.get(code, 500)
                return self._err(http, code or "internal", msg or "Couldn't play that")
            _last_query[kind] = query
            if al:
                al.add("(app) play " + query, reply="", action="play_video" if kind == "video" else "play_music",
                       query=query, source="app")
            return self._send(202, {"ok": True, "kind": kind, "query": query, "title": title})

        if sub == "/stop" and method == "POST":
            if H.get("stop_speech"):
                H["stop_speech"]()
            if H.get("stop_video"):
                H["stop_video"]()
            if H.get("music"):
                H["music"].stop()
            return self._send(200, {"ok": True})

        if sub == "/next" and method == "POST":
            music = H.get("music")
            st = H["state"]() if H.get("state") else {}
            if not music or not getattr(music, "playing", False) or st.get("mode") == "video":
                return self._err(409, "busy", "No music is playing")
            music.next_track()
            return self._send(200, {"ok": True})

        if sub == "/volume" and method == "POST":
            b = self._json_body()
            if b.get("level") is not None:
                lvl = b["level"]
                if not isinstance(lvl, (int, float)) or not 0 <= lvl <= 100:
                    raise ValueError("level must be 0-100")
                v = set_volume(level=int(lvl))
            elif b.get("direction") in ("up", "down"):
                v = set_volume(direction=b["direction"])
            else:
                raise ValueError("send direction (up|down) or level (0-100)")
            return self._send(200, {"ok": True, "volume": v})

        if sub == "/asks" and method == "GET":
            if not al:
                return self._err(503, "unavailable", "Ask log not ready")
            limit = int((qs.get("limit") or ["50"])[0])
            before = (qs.get("before") or [None])[0]
            asks, nxt = al.list(limit, before)
            return self._send(200, {"ok": True, "asks": asks, "next_before": nxt})

        m = re.match(r"^/asks/([0-9]{8}-[0-9]{6}-[0-9a-f]{4})$", sub)
        if m and al:
            if method == "GET":
                a = al.get(m.group(1))
                return self._send(200, {"ok": True, "ask": a}) if a else self._err(404, "not_found", "No such ask")
            if method == "DELETE":
                return self._send(200, {"ok": True}) if al.delete(m.group(1)) else self._err(404, "not_found", "No such ask")

        m = re.match(r"^/clips/([0-9]{8}-[0-9]{6}-[0-9a-f]{4})\.ogg$", sub)
        if m and al and method in ("GET", "HEAD"):
            p = al.clip_path(m.group(1))
            if not p:
                return self._err(404, "not_found", "No clip")
            with open(p, "rb") as f:
                data = f.read()
            return self._send(200, body=data, ctype="audio/ogg", head=method == "HEAD")

        # pictures Strawberry drew (gallery for the companion app)
        if sub == "/creations" and method == "GET":
            import draw
            limit = max(1, min(200, int((qs.get("limit") or ["50"])[0])))
            items, nxt = draw.list_creations(limit, (qs.get("before") or [None])[0])
            return self._send(200, {"ok": True, "creations": items, "next_before": nxt})

        m = re.match(r"^/creations/([0-9]{8}-[0-9]{6}-[0-9a-f]{4})(\.jpg)?$", sub)
        if m:
            import draw
            if method in ("GET", "HEAD") and m.group(2):
                cp = draw.creation_path(m.group(1))
                if not cp:
                    return self._err(404, "not_found", "No such picture")
                with open(cp, "rb") as f:
                    data = f.read()
                return self._send(200, body=data, ctype="image/jpeg", head=method == "HEAD")
            if method == "DELETE" and not m.group(2):
                return (self._send(200, {"ok": True}) if draw.delete_creation(m.group(1))
                        else self._err(404, "not_found", "No such picture"))

        if sub == "/storage" and method == "GET":
            if not al:
                return self._err(503, "unavailable", "Ask log not ready")
            d = al.storage()
            d["ok"] = True
            return self._send(200, d)

        self._err(404, "not_found", "Unknown endpoint")

    def do_GET(self):
        self._route("GET")

    def do_HEAD(self):
        self._route("HEAD")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        """a phone that drops the connection mid-request isn't worth a traceback (27 a day)."""
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


_REASON_HTTP = {"blocked": "blocked", "bedtime": "busy", "not_found": "not_found", "cancelled": "busy"}
_REASON_MSG = {"blocked": "That's not something Strawberry can play",
               "bedtime": "No videos right now", "not_found": "Couldn't find a kid-safe video",
               "cancelled": "Another request replaced it"}


def _media_hooks(media):
    """Adapt media.Media to our hooks: request() blocks until on screen."""
    def play_video(query):
        stop = H.get("music")
        if stop is not None:
            stop.stop()
        r = media.request("play_video", query, H["cfg"]() if H.get("cfg") else {}) or {}
        if r.get("ok"):
            return True, r.get("title"), None, None
        reason = r.get("reason") or "not_found"
        return False, None, _REASON_HTTP.get(reason, "internal"), _REASON_MSG.get(reason, "Couldn't play that")
    out = {"play_video": play_video, "stop_video": media.stop}
    import sys
    mod = sys.modules.get(type(media).__module__)
    fn = getattr(media, "is_blocked", None) or getattr(mod, "is_blocked", None)
    if fn:
        out["is_blocked"] = fn
    return out


def attach_media(media):
    """Called by assistant.py once its media.Media instance exists (video + kid-safe filter)."""
    try:
        H.update(_media_hooks(media))
        _log("media attached")
    except Exception as e:
        _log("attach_media failed: %s" % e)


def start(hooks, port=None, host="0.0.0.0", token_file=TOKEN_FILE):
    """Start the API in a daemon thread. Never raises; returns the server or None.
    hooks may include "media" (a media.Media instance) instead of play_video/stop_video."""
    try:
        if hooks.get("media") is not None:
            for k, v in _media_hooks(hooks["media"]).items():
                hooks.setdefault(k, v)
        H.update(hooks)
        cfg = H["cfg"]() if H.get("cfg") else {}
        port = int(port or cfg.get("api", {}).get("port", 8787))
        srv = _Server((host, port), Handler)
        srv.token = load_token(token_file)
        threading.Thread(target=srv.serve_forever, name="api", daemon=True).start()
        _log("listening on %s:%d" % (host, port))
        return srv
    except Exception as e:
        _log("failed to start: %s" % e)
        return None
