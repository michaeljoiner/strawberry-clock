"""Kid-safe picture drawing for Strawberry.

"make / draw me a picture of X" -> POST to our own Cloudflare Worker (cloudflare/strawberry-draw,
Workers AI flux-1-schnell). The clock only holds draw_url + draw_secret (config.json), never an
account API token. Every drawing is saved to /data/strawberry/creations/ with its prompt so the
companion app can show a gallery (api_server: /api/v1/creations).

Safety: the LLM already turns their words into a cute subject; here we screen it again (media's
blocklist plus a drawing-specific one), and the Worker screens a third time and adds a fixed
toddler-cartoon style prefix.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

CREATIONS_DIR = "/data/strawberry/creations"
MAX_KEEP = 300
QUOTA_FILE = os.path.join(CREATIONS_DIR, "quota.json")
_lock = threading.Lock()

_DRAW_BLOCK = re.compile(
    r"\b(blood\w*|gore|gory|kill\w*|murder\w*|dead|death|die|dying|corpse|guns?|rifle|pistol|weapons?|knife|knives|sword|"
    r"bombs?|explod\w*|war|soldiers?|fight\w*|punch\w*|violen\w*|scary|horror|creepy|zombies?|demons?|devil|"
    r"skulls?|skeletons?|ghosts?|witch\w*|evil|nude|naked|sex\w*|kiss\w*|underwear|bikini|breasts?|"
    r"drugs?|beer|wine|alcohol|cigarettes?|smok\w*|vape|nazi\w*|terror\w*|injur\w*|hurt\w*)\b", re.I)


class DrawError(Exception):
    """reason: blocked | quota | unavailable | failed"""
    def __init__(self, reason, msg=""):
        super().__init__(msg or reason)
        self.reason = reason


def _log(m):
    print("[DRAW] " + m, flush=True)


def blocked(text):
    try:
        import media
        if media.is_blocked(text):
            return True
    except Exception:
        pass
    return bool(_DRAW_BLOCK.search(text or ""))


def _today():
    return time.strftime("%Y-%m-%d")


def _read_quota():
    try:
        with open(QUOTA_FILE) as f:
            q = json.load(f)
    except Exception:
        q = {}
    return q if q.get("date") == _today() else {"date": _today(), "n": 0}


def quota_left(cfg):
    return max(0, int(cfg.get("draw_daily_limit", 40)) - _read_quota()["n"])


def _count():
    os.makedirs(CREATIONS_DIR, exist_ok=True)
    q = _read_quota()
    q["n"] += 1
    tmp = QUOTA_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(q, f)
    os.replace(tmp, QUOTA_FILE)


def _save(raw, prompt, user_text, ms):
    os.makedirs(CREATIONS_DIR, exist_ok=True)
    cid = time.strftime("%Y%m%d-%H%M%S") + "-%04x" % (int(time.time() * 1000) & 0xFFFF)
    with open(os.path.join(CREATIONS_DIR, cid + ".jpg"), "wb") as f:
        f.write(raw)
    meta = {"id": cid, "prompt": prompt, "asked": user_text or "", "ts": time.time(), "gen_ms": ms}
    with open(os.path.join(CREATIONS_DIR, cid + ".json"), "w") as f:
        json.dump(meta, f)
    jpgs = sorted(n for n in os.listdir(CREATIONS_DIR) if n.endswith(".jpg"))
    for n in jpgs[:-MAX_KEEP]:
        for ext in (".jpg", ".json"):
            try:
                os.remove(os.path.join(CREATIONS_DIR, n[:-4] + ext))
            except OSError:
                pass
    return cid


def make_picture(prompt, cfg, user_text=""):
    """Draw `prompt`. Returns (jpeg_bytes, creation_id). Raises DrawError."""
    prompt = re.sub(r"\s+", " ", (prompt or "")).strip()[:200]
    url, secret = cfg.get("draw_url"), cfg.get("draw_secret")
    if not prompt or blocked(prompt):
        raise DrawError("blocked")
    if not url or not secret:
        raise DrawError("unavailable", "draw_url/draw_secret not configured")
    with _lock:
        if quota_left(cfg) <= 0:
            raise DrawError("quota")
        _count()
    body = json.dumps({"prompt": prompt, "steps": int(cfg.get("draw_steps", 4))}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "content-type": "application/json", "x-strawberry-key": secret, "user-agent": "StrawberryClock/1.0"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=float(cfg.get("draw_timeout", 25))) as r:
            raw = r.read(8_000_000)
    except urllib.error.HTTPError as e:
        reason = {422: "blocked", 429: "quota"}.get(e.code, "failed")
        _log("worker HTTP %d for %r" % (e.code, prompt))
        raise DrawError(reason)
    except Exception as e:
        _log("worker error %s" % str(e)[:80])
        raise DrawError("failed")
    ms = int((time.monotonic() - t0) * 1000)
    cid = _save(raw, prompt, user_text, ms)
    _log("drew %r in %.1fs -> %s" % (prompt, ms / 1000.0, cid))
    return raw, cid


# ---- gallery (api_server) ------------------------------------------------------------
_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")


def list_creations(limit=50, before=None):
    try:
        names = sorted((n[:-5] for n in os.listdir(CREATIONS_DIR) if n.endswith(".json") and _ID_RE.match(n[:-5])),
                       reverse=True)
    except OSError:
        return [], None
    if before:
        names = [n for n in names if n < before]
    out = []
    for n in names[:limit]:
        try:
            with open(os.path.join(CREATIONS_DIR, n + ".json")) as f:
                m = json.load(f)
        except Exception:
            continue
        m["image_url"] = "/api/v1/creations/%s.jpg" % n
        out.append(m)
    nxt = names[limit - 1] if len(names) > limit else None
    return out, nxt


def creation_path(cid):
    if not _ID_RE.match(cid or ""):
        return None
    p = os.path.join(CREATIONS_DIR, cid + ".jpg")
    return p if os.path.exists(p) else None


def delete_creation(cid):
    p = creation_path(cid)
    if not p:
        return False
    for ext in (".jpg", ".json"):
        try:
            os.remove(p[:-4] + ext)
        except OSError:
            pass
    return True
