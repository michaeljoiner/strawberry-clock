#!/usr/bin/env python3
"""Free web lookups for Strawberry: weather, facts, general search.

Stdlib only (urllib), short timeouts, small in-memory cache. No paid APIs, no
API keys. Every public function returns a dict or None and never raises.

    weather(cfg)           -> {"place","temp_f","conditions","high_f","low_f","rain_chance","precip_now"}
    fact(query, question)  -> {"title","extract","details","source"}
    search(query)          -> {"snippets": [...], "source": ...}  (DDG Instant Answer API, then Wikipedia full-text search)
    lookup(type, query, cfg) -> {"type", "text", ...}  (text = compact summary for the LLM)
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from html import unescape as _unescape
except ImportError:  # very old Python
    def _unescape(s):
        return s

UA = "StrawberryClock/1.0 (home voice assistant; python-urllib)"
TIMEOUT = 4.0
_cache = {}          # key -> (expires_at, value)
_CACHE_MAX = 64


def _log(msg):
    print("[weblookup] " + msg, flush=True)


def _cache_get(key):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    if hit:
        _cache.pop(key, None)
    return None


def _cache_put(key, value, ttl):
    if len(_cache) >= _CACHE_MAX:
        oldest = min(_cache, key=lambda k: _cache[k][0])
        _cache.pop(oldest, None)
    _cache[key] = (time.time() + ttl, value)


def _get(url, timeout=TIMEOUT, as_json=True, data=None):
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA,
        "Accept": "application/json" if as_json else "text/html",
        "Accept-Language": "en-US,en;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read(400000).decode("utf-8", "replace")
    return json.loads(body) if as_json else body


# ---------------------------------------------------------------- location

def get_location(cfg=None):
    """Location from config["location"] {name, lat, lon}, else IP geolocation (cached)."""
    loc = (cfg or {}).get("location") or {}
    try:
        if loc.get("lat") is not None and loc.get("lon") is not None:
            return {"name": loc.get("name") or "", "lat": float(loc["lat"]), "lon": float(loc["lon"])}
    except (TypeError, ValueError):
        pass
    cached = _cache_get("ipgeo")
    if cached:
        return cached
    # Free, keyless IP geolocation services; try in order.
    for url, parse in (
        ("http://ip-api.com/json/?fields=status,city,regionName,lat,lon",
         lambda j: j.get("status") == "success" and (j.get("city"), j.get("lat"), j.get("lon"))),
        ("https://ipapi.co/json/",
         lambda j: (j.get("city"), j.get("latitude"), j.get("longitude"))),
        ("https://ipwho.is/",
         lambda j: j.get("success", True) and (j.get("city"), j.get("latitude"), j.get("longitude"))),
    ):
        try:
            res = parse(_get(url, timeout=3.0))
            if res and res[1] is not None and res[2] is not None:
                val = {"name": res[0] or "", "lat": float(res[1]), "lon": float(res[2])}
                _cache_put("ipgeo", val, 24 * 3600)
                return val
        except Exception as e:
            _log("ipgeo %s failed: %s" % (url.split("/")[2], e))
    return None


# ---------------------------------------------------------------- weather

_WMO = {
    0: "clear and sunny", 1: "mostly sunny", 2: "partly cloudy", 3: "cloudy",
    45: "foggy", 48: "foggy", 51: "drizzly", 53: "drizzly", 55: "drizzly",
    56: "icy drizzle", 57: "icy drizzle", 61: "a little rainy", 63: "rainy",
    65: "very rainy", 66: "icy rain", 67: "icy rain", 71: "a little snowy",
    73: "snowy", 75: "very snowy", 77: "snowy", 80: "rain showers",
    81: "rain showers", 82: "big rain showers", 85: "snow showers",
    86: "snow showers", 95: "thunderstorms", 96: "thunderstorms with hail",
    99: "thunderstorms with hail",
}


_dead = {}  # host -> skip-until time, so one stalled service doesn't cost a timeout every ask


def _alive(host):
    return _dead.get(host, 0) < time.time()


def _mark_dead(host, secs=600):
    _dead[host] = time.time() + secs


def _wx_open_meteo(loc):
    q = urllib.parse.urlencode({
        "latitude": "%.4f" % loc["lat"], "longitude": "%.4f" % loc["lon"],
        "current": "temperature_2m,weather_code,precipitation,is_day",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        "temperature_unit": "fahrenheit", "precipitation_unit": "inch",
        "timezone": "auto", "forecast_days": "2",
    })
    j = _get("https://api.open-meteo.com/v1/forecast?" + q, timeout=3.0)
    cur, day = j.get("current") or {}, j.get("daily") or {}

    def first(name, i=0):
        v = day.get(name) or []
        return v[i] if len(v) > i else None

    def rnd(v):
        return None if v is None else int(round(v))
    return {
        "temp_f": rnd(cur.get("temperature_2m")),
        "conditions": _WMO.get(cur.get("weather_code"), "cloudy"),
        "is_day": bool(cur.get("is_day", 1)),
        "precip_now": (cur.get("precipitation") or 0) > 0,
        "high_f": rnd(first("temperature_2m_max")),
        "low_f": rnd(first("temperature_2m_min")),
        "rain_chance": first("precipitation_probability_max"),
        "today": _WMO.get(first("weather_code"), ""),
        "tomorrow": {"high_f": rnd(first("temperature_2m_max", 1)), "low_f": rnd(first("temperature_2m_min", 1)),
                     "rain_chance": first("precipitation_probability_max", 1),
                     "conditions": _WMO.get(first("weather_code", 1), "")},
        "source": "open-meteo",
    }


def _wttr_day(d):
    hourly = d.get("hourly") or []
    ch = [max(int(h.get("chanceofrain") or 0), int(h.get("chanceofsnow") or 0)) for h in hourly]
    desc = ""
    if len(hourly) > 4:
        desc = ((hourly[4].get("weatherDesc") or [{}])[0].get("value") or "").strip().lower()
    return {"high_f": int(d["maxtempF"]), "low_f": int(d["mintempF"]),
            "rain_chance": max(ch) if ch else None, "conditions": desc}


def _wx_wttr(loc):
    j = _get("https://wttr.in/%.3f,%.3f?format=j1" % (loc["lat"], loc["lon"]), timeout=4.0)
    c = j["current_condition"][0]
    d = j["weather"][0]
    hourly = d.get("hourly") or []
    desc = (c.get("weatherDesc") or [{}])[0].get("value", "").strip().lower()
    chance = [max(int(h.get("chanceofrain") or 0), int(h.get("chanceofsnow") or 0)) for h in hourly]
    now_h = time.localtime().tm_hour
    is_day = 6 <= now_h < 19
    return {
        "temp_f": int(c["temp_F"]),
        "conditions": desc or "cloudy",
        "is_day": is_day,
        "precip_now": float(c.get("precip_inches") or c.get("precipMM") or 0) > 0,
        "high_f": int(d["maxtempF"]),
        "low_f": int(d["mintempF"]),
        "rain_chance": max(chance) if chance else None,
        "today": "",
        "tomorrow": _wttr_day(j["weather"][1]) if len(j.get("weather") or []) > 1 else None,
        "source": "wttr.in",
    }


def weather(cfg=None):
    t0 = time.time()
    loc = get_location(cfg)
    if not loc:
        return None
    key = "wx:%.2f,%.2f" % (loc["lat"], loc["lon"])
    cached = _cache_get(key)
    if cached:
        return cached
    for host, fn in (("api.open-meteo.com", _wx_open_meteo), ("wttr.in", _wx_wttr)):
        if not _alive(host):
            continue
        try:
            out = fn(loc)
            out["place"] = loc.get("name") or ""
            _cache_put(key, out, 600)
            _log("weather ok via %s in %.2fs" % (host, time.time() - t0))
            return out
        except Exception as e:
            _mark_dead(host)
            _log("weather %s failed (%.2fs): %s" % (host, time.time() - t0, e))
    return None


def weather_text(w):
    if not w:
        return ""
    parts = []
    if w.get("place"):
        parts.append("Place: %s." % w["place"])
    parts.append("Right now: %s and %s degrees F%s." % (
        w["conditions"], w["temp_f"], "" if w.get("is_day") else " (it is nighttime)"))
    parts.append("It IS raining or snowing right now." if w.get("precip_now")
                 else "It is NOT raining or snowing right now.")
    if w.get("high_f") is not None:
        parts.append("Today: high %s F, low %s F%s." % (
            w["high_f"], w["low_f"], (", " + w["today"]) if w.get("today") else ""))
    if w.get("rain_chance") is not None:
        parts.append("Chance of rain or snow today: %s%%." % w["rain_chance"])
    tm = w.get("tomorrow") or {}
    if tm.get("high_f") is not None:
        parts.append("Tomorrow: %s, high %s F, low %s F, chance of rain or snow %s%%." % (
            tm.get("conditions") or "", tm["high_f"], tm["low_f"], tm.get("rain_chance")))
    return " ".join(parts)


# ---------------------------------------------------------------- facts

_STOP = re.compile(r"^(what|who|where|when|why|how|is|are|do|does|did|can|tell me about|tell me|"
                   r"what's|whats|what is|what are|who is|who was)\b\s*", re.I)


def _topic_candidates(query):
    """Turn 'what do sharks eat' into ['what do sharks eat', 'sharks', 'shark'] etc."""
    q = re.sub(r"[?!.,]", "", query or "").strip()
    cands = []
    if q:
        cands.append(q)
    words = [w for w in re.split(r"\s+", q.lower()) if w]
    filler = {"what", "who", "where", "when", "why", "how", "is", "are", "do", "does", "did",
              "can", "the", "a", "an", "of", "tell", "me", "about", "big", "far", "many", "much",
              "eat", "eats", "live", "lives", "a", "kind", "kinds", "make", "made", "old", "fast",
              "tall", "long", "heavy", "hot", "cold", "color", "colour", "sound", "sounds",
              "say", "says", "come", "from", "you", "there", "in", "on", "it", "they", "does",
              "mean", "why's", "what's", "whats", "really", "like", "go", "work", "works",
              "size", "shape", "weight", "height", "length", "speed", "age"}
    core = [w for w in words if w not in filler]
    if core:
        phrase = " ".join(core)
        cands.append(phrase)
        if len(core) > 1:
            cands.append(core[-1])
            cands.append(core[0])
        for c in list(cands[1:]):
            if c.endswith("s") and not c.endswith("ss") and len(c) > 3:
                cands.append(c[:-1])
    seen, out = set(), []
    for c in cands:
        k = c.lower()
        if k and k not in seen:
            seen.add(k)
            out.append(c)
    return out[:5]


def _wiki_best(host, query, exact=False):
    """One request: relevance search + full plain text of the top article. Returns (title, text) or None."""
    if not _alive(host):
        return None
    params = {"action": "query", "prop": "extracts", "explaintext": "1", "redirects": "1", "format": "json"}
    if exact:
        params["titles"] = query[:1].upper() + query[1:]
    else:
        params.update({"generator": "search", "gsrsearch": query, "gsrlimit": "1"})
    q = urllib.parse.urlencode(params)
    try:
        j = _get("https://%s/w/api.php?%s" % (host, q), timeout=3.5)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _mark_dead(host, 60)
        raise
    pages = list(((j.get("query") or {}).get("pages") or {}).values())
    if not pages or "missing" in pages[0] or not pages[0].get("extract"):
        return None
    title, text = pages[0].get("title") or query, pages[0]["extract"]
    if "may refer to" in text[:300] or title.lower().startswith(("list of", "lists of", "index of")):
        return None
    if not exact and not _related(title, query):
        _log("skip unrelated %r for %r" % (title, query))
        return None
    return title, text


def _stem(w):
    w = w.lower()
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def _related(title, query):
    """A search hit must share a real word with what was asked ('Shark' ok for 'sharks eat')."""
    tw = {_stem(w) for w in re.findall(r"[A-Za-z0-9]+", title) if len(w) > 2}
    qw = {_stem(w) for w in re.findall(r"[A-Za-z0-9]+", query) if len(w) > 2}
    return bool(tw & qw)


def _lead(text, n=600):
    lead = re.split(r"\n\s*\n|\n=", text.strip(), 1)[0]
    return _trim(lead, n)


# question word -> words likely to appear in the sentence that answers it
_HINTS = {
    "eat": "eat eats ate food foods prey diet feed feeds hunt",
    "eats": "eat eats food prey diet feed",
    "big": "big large size diameter wide width km kilometres kilometers miles across mass weigh",
    "large": "big large size diameter km miles",
    "far": "far distance away km kilometres kilometers miles",
    "fast": "fast speed km/h mph quickly run",
    "old": "old age years million billion",
    "live": "live lives living habitat found ocean forest home",
    "tall": "tall height metres meters feet high",
    "long": "long length metres meters feet years",
    "heavy": "heavy weigh weight kg kilograms pounds tonnes",
    "hot": "hot temperature degrees heat",
    "cold": "cold temperature degrees freezing",
    "color": "color colour colored coloured",
    "sound": "sound sounds call noise roar sing",
    "sleep": "sleep sleeps rest night",
    "baby": "baby babies young egg eggs born",
    "babies": "baby babies young egg eggs born",
    "why": "because so that reason",
    "made": "made of consists rock gas",
    "many": "number many there are",
}


def _answer_sentences(text, query, title, limit=3):
    words = set(re.findall(r"[a-z']+", (query or "").lower()))
    hints = set()
    for w in words:
        hints.update(_HINTS.get(w, "").split())
    tw = set(re.findall(r"[a-z]+", (title or "").lower()))
    core = {w for w in words if len(w) > 3 and w not in tw and w.rstrip("s") not in tw and
            w not in ("what", "does", "where", "when", "which", "there", "about", "tell")}
    want = hints | core
    if not want:
        return []
    # skip headings and reference-y sections
    text = text.split("\n== References")[0].split("\n== Related pages")[0]
    sents = re.split(r"(?<=[.!?])\s+", re.sub(r"\n+=+[^=]+=+\n+", "\n", text))
    scored = []
    for i, s in enumerate(sents):
        s = s.strip()
        if not (25 <= len(s) <= 300):
            continue
        sw = set(re.findall(r"[a-z/']+", s.lower()))
        score = len(sw & want) * 2 + len(sw & hints)
        if re.search(r"\d", s) and hints & {"km", "miles", "kg", "years", "degrees", "metres"}:
            score += 1
        if score:
            scored.append((-score, i, s))
    scored.sort()
    best = sorted(scored[:limit], key=lambda x: x[1])
    return [s for _, _, s in best]


def fact(query, question=None):
    """query = topic (e.g. from the LLM), question = the child's words (used to pick answer sentences)."""
    t0 = time.time()
    key = "fact:" + (query or "").lower().strip() + "|" + (question or "").lower().strip()
    cached = _cache_get(key)
    if cached:
        return cached
    cands = _topic_candidates(query)
    # prefer the cleaned core phrase ("size moon"), then the raw query
    order = (cands[1:2] + cands[:1]) if len(cands) > 1 else cands
    # exact article title first (the LLM is asked to give one), then relevance search
    attempts = []
    words = (query or "").split()
    if query and len(words) <= 4:
        attempts.append((query.strip(), True))
        if len(words) > 1:  # "Giraffe diet" -> "Giraffe"
            attempts += [(w, True) for w in words if len(w) > 2][:2]
        attempts.append((query.strip(), False))
    qc = _topic_candidates(question)[1:2] if question else []
    attempts += [(c, False) for c in qc + order]
    seen, uniq = set(), []
    for a in attempts:
        if (a[0].lower(), a[1]) not in seen:
            seen.add((a[0].lower(), a[1]))
            uniq.append(a)
    attempts = uniq[:5]
    for host in ("simple.wikipedia.org", "en.wikipedia.org"):
        for c, exact in attempts:
            try:
                best = _wiki_best(host, c, exact)
            except Exception as e:
                _log("fact %s failed: %s" % (host, e))
                break
            if not best:
                continue
            title, text = best
            found = {"title": title, "extract": _lead(text), "source": host,
                     "details": _answer_sentences(text, " ".join([query or "", question or ""]), title)}
            _cache_put(key, found, 3600)
            _log("fact ok (%s %r -> %s, %d details) in %.2fs" % (
                host, c, title, len(found["details"]), time.time() - t0))
            return found
        if time.time() - t0 > 6:
            break
    _log("fact: nothing for %r (%.2fs)" % (query, time.time() - t0))
    return None


def _trim(text, n=900):
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= n:
        return text
    cut = text[:n]
    dot = cut.rfind(". ")
    return cut[:dot + 1] if dot > n // 2 else cut


# ---------------------------------------------------------------- search

def _strip_tags(s):
    return _unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def _ddg_instant(query):
    """DuckDuckGo's official keyless Instant Answer API (no scraping; safe search on)."""
    q = urllib.parse.urlencode({"q": query, "format": "json", "no_html": "1", "kp": "1",
                                "no_redirect": "1", "skip_disambig": "1", "t": "strawberryclock"})
    j = _get("https://api.duckduckgo.com/?" + q, timeout=3.0)
    out = [j.get(k) for k in ("Answer", "AbstractText", "Definition") if j.get(k)]
    for rt in (j.get("RelatedTopics") or [])[:2]:
        if isinstance(rt, dict) and rt.get("Text"):
            out.append(rt["Text"])
    return [str(s) for s in out]


def _wiki_fulltext(host, query, n):
    q = urllib.parse.urlencode({"action": "query", "list": "search", "srsearch": query,
                                "srlimit": str(n), "format": "json", "srprop": "snippet"})
    j = _get("https://%s/w/api.php?%s" % (host, q), timeout=3.0)
    hits = (j.get("query") or {}).get("search") or []
    return ["%s: %s" % (h.get("title"), _strip_tags(h.get("snippet"))) for h in hits]


def search(query, max_results=3):
    t0 = time.time()
    key = "search:" + (query or "").lower().strip()
    cached = _cache_get(key)
    if cached:
        return cached
    snippets, source = [], ""
    for name, fn in (("duckduckgo", lambda: _ddg_instant(query)),
                     ("simple.wikipedia.org", lambda: _wiki_fulltext("simple.wikipedia.org", query, max_results)),
                     ("en.wikipedia.org", lambda: _wiki_fulltext("en.wikipedia.org", query, max_results))):
        try:
            snippets = [s for s in fn() if s][:max_results]
        except Exception as e:
            _log("search %s failed: %s" % (name, e))
            snippets = []
        if snippets:
            source = name
            break
    if not snippets:
        _log("search: nothing for %r (%.2fs)" % (query, time.time() - t0))
        return None
    out = {"snippets": snippets, "source": source}
    _cache_put(key, out, 1800)
    _log("search ok via %s (%d) in %.2fs" % (source, len(snippets), time.time() - t0))
    return out


# ---------------------------------------------------------------- dispatcher

def lookup(kind, query, cfg=None, question=None):
    """Return {"type", "text"} with a compact summary for the LLM, or None."""
    kind = (kind or "").lower()
    both = "%s %s" % (query or "", question or "")
    if kind != "weather" and re.search(r"\b(date|what day|which day|today's date|day is it|day today|what month|what year)\b", both, re.I):
        lt = time.localtime()
        return {"type": "date", "text": time.strftime("Today is %A, %B ", lt) + str(lt.tm_mday) + time.strftime(", %Y. ", lt)
                + "Season: " + ("winter", "winter", "spring", "spring", "spring", "summer", "summer", "summer",
                                "fall", "fall", "fall", "winter")[lt.tm_mon - 1] + "."}
    if kind == "weather":
        w = weather(cfg)
        return {"type": "weather", "text": weather_text(w), "data": w} if w else None
    # Wikipedia first for both fact and search: it gives answer sentences picked for the question
    f = fact(query or question, question)
    if f:
        text = ""
        if f.get("details"):
            text = "Most relevant: " + " ".join(f["details"]) + " "
        text += "About %s: %s" % (f["title"], _trim(f["extract"], 500))
        return {"type": "fact", "text": text}
    s = search(query or question)
    if s:
        return {"type": "search", "text": " | ".join(_trim(x, 300) for x in s["snippets"])}
    return None


WEATHER_STRONG = re.compile(
    r"\b(weather|raining|snowing|temperature|forecast|umbrella|"
    r"(cold|hot|warm|chilly|nice|sunny|windy|rainy|snowy) (outside|out there|today|tomorrow))\b", re.I)
WEATHER_WEAK = re.compile(r"\b(rain|rainy|snow|snowy|sunny|windy|cloudy|stormy|storm|cold|hot|warm|coat|jacket|boots)\b", re.I)
WEATHER_CONTEXT = re.compile(r"\b(outside|today|tonight|tomorrow|right now|is it|will it|gonna|going to|need)\b", re.I)


def is_weather_question(text):
    t = (text or "").lower()
    # avoid "tell me a story about snow" / "play the rain song"
    if re.search(r"\b(story|stories|song|songs|sing|draw|picture|video|show me|play|music|watch|movie|book)\b", t):
        return False
    return bool(WEATHER_STRONG.search(t) or (WEATHER_WEAK.search(t) and WEATHER_CONTEXT.search(t)))


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3:
        print(json.dumps(lookup(sys.argv[1], " ".join(sys.argv[2:])), indent=2))
    else:
        for k, q in (("weather", ""), ("fact", "what do sharks eat"),
                     ("fact", "how big is the moon"), ("search", "why is the sky blue")):
            t = time.time()
            print(k, q, "->", json.dumps(lookup(k, q))[:300], "(%.2fs)" % (time.time() - t))
