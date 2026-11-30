#!/usr/bin/env python3
"""
Strawberry kid-safe media: show a picture or play an allowlisted YouTube video.

Safety model
- Every query (the child's words + the LLM's search query) is checked against BLOCK_WORDS.
- Pictures come from Openverse (mature=false, CC licenses only), falling back to the
  Wikipedia page image for the topic. Titles/tags are checked against BLOCK_WORDS too.
- Videos: config "video_open_search" true (the default)
  lets any YouTube video play that matches the ask, with YouTube's Restricted Mode on the
  open searches and age-restricted videos refused. The kids channels (config
  "video_channels", defaults below) still come first whenever one of them matches the ask.
  Set "video_open_search" to false and videos ONLY come from those channels again.
- Either way a video must match what was asked (_relevant): nothing unrelated is played in
  its place, Strawberry says she could not find it.
- The final resolved video is re-checked: channel on the allowlist (kids-only mode), not
  live, age_limit 0, duration <= video_max_minutes, title not blocked. One video plays,
  then back to the face: no comments, no recommendations, no autoplay.
- play_video needs an explicit video word from the child ("watch", "video", ...); otherwise
  the request falls back to the music (audio-only) path.
- No videos in bedtime mode (STATE["bedtime"]). Any hour of the day is fine.

Display
- Images: composited to 800x480, saved to /run/strawberry/, state mode="image";
  ui.py draws it (dimmed in dark mode) and returns to the face after image_seconds.
- Video: one ffmpeg decodes itag-18 (360p h264) at 15 fps, scales + rotates to the
  480x800 RGBA framebuffer layout and writes frames to a pipe; audio goes to aplay.
  This module copies frames straight into /dev/fb0 while ui.py pauses drawing
  (state mode="video"). Tap -> ui sends "stop" -> stop() kills ffmpeg + aplay.
"""
import signal
import collections
import difflib
import fcntl
import json
import mmap
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

RUN_DIR = "/run/strawberry"
FB_DEV = "/dev/fb0"
FB_W, FB_H = 480, 800          # physical (rotated) framebuffer layout
SCREEN_W, SCREEN_H = 800, 480  # logical landscape screen
FRAME_BYTES = FB_W * FB_H * 4
VIDEO_FPS = 15
AV_DELAY = 0.22                # hold video frames ~ aplay buffer so picture matches sound
UA = "StrawberryKidClock/1.0 (home kids display)"

# Default allowlist. "id" (channel id) is authoritative; "handle" is used for channel search
# and as a match fallback. Override with config "video_channels".
DEFAULT_CHANNELS = [
    {"name": "Super Simple Songs", "handle": "@SuperSimpleSongs", "id": "UCLsooMJoIpl_7ux2jvdPB-Q",
     "keywords": ["song", "songs", "wheels on the bus", "nursery", "rhyme", "baby shark", "twinkle", "abc", "bus"]},
    {"name": "Bluey", "handle": "@BlueyOfficialChannel", "id": "UCVzLLZkDuFGAE2BGdBuBNBg",
     "keywords": ["bluey", "bingo"], "hint": "minisode"},
    {"name": "Sesame Street", "handle": "@SesameStreet", "id": "UCoookXUzPciGrEZEXmh4Jjg",
     "keywords": ["sesame", "elmo", "cookie monster", "big bird", "grover", "abby"]},
    {"name": "Ms Rachel", "handle": "@msrachel", "id": "UCG2CL6EUjG8TVT1Tpl9nJdg",
     "keywords": ["ms rachel", "miss rachel", "rachel"]},
    {"name": "Blippi", "handle": "@Blippi", "id": "UC5PYHgAzJ1wLEidB58SK6Xw",
     "keywords": ["blippi", "excavator", "digger", "fire truck", "garbage truck", "tractor", "truck"]},
    {"name": "Cocomelon", "handle": "@CoComelon", "id": "UCbCmjCuTUZos6Inko4u57UQ",
     "keywords": ["cocomelon", "coco melon", "jj"]},
    {"name": "Numberblocks", "handle": "@Numberblocks", "id": "UCPlwvN0w4qFSP1FllALB92w",
     "keywords": ["numberblocks", "number blocks", "numbers", "counting"]},
    {"name": "PBS KIDS", "handle": "@PBSKIDS", "id": "UCrNnk0wFBnCS1awGjq_ijGQ",
     "keywords": ["pbs", "daniel tiger", "curious george", "wild kratts", "peg", "dinosaur train", "elinor"]},
]
GENERIC_CHANNEL_HANDLES = ["@SuperSimpleSongs", "@Blippi", "@SesameStreet"]

BLOCK_WORDS = [
    # violence / weapons
    "kill", "kills", "killing", "killed", "killer", "murder", "blood", "bloody", "gore", "gun", "guns",
    "shoot", "shooting", "shooter", "rifle", "pistol", "weapon", "weapons", "knife", "stab", "war", "bomb",
    "explosion", "terror", "terrorist", "fight", "fighting", "punch", "attack", "violent", "violence",
    "crash", "accident", "injury", "hurt", "abuse", "torture", "suicide", "dead", "death", "die", "dying",
    "corpse", "execution",
    # scary
    "scary", "horror", "creepy", "creepypasta", "nightmare", "zombie", "demon", "devil", "satan", "haunted",
    "jumpscare", "jump scare", "slender", "slenderman", "huggy wuggy", "poppy playtime", "siren head",
    "momo", "five nights", "fnaf", "skibidi", "exorcist", "chucky", "killer clown",
    # grown-up
    "sex", "sexy", "porn", "nude", "naked", "nsfw", "18+", "adult", "bikini", "lingerie", "twerk",
    "strip", "stripper", "hot girl", "hot girls", "boobs", "kissing", "drug", "drugs", "weed", "cocaine",
    "beer", "alcohol", "wine", "vodka", "drunk", "cigarette", "smoking", "vape", "casino", "gamble",
    "gambling", "prank", "pranks", "fuck", "shit", "bitch", "damn", "hell", "ass", "news", "politics",
    "election", "gta",
    # "a picture of mommy" reached the poster of an adult reality show called "Mommy XXX"
    "xxx", "pornographic", "pornography", "pornstar", "porn star", "erotic", "erotica", "onlyfans", "playboy",
    "fetish", "milf", "slasher", "serial killer", "massacre",
]
_BLOCK_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(re.escape(w) for w in sorted(BLOCK_WORDS, key=len, reverse=True)) + r")(?![a-z0-9])"
)
VIDEO_WORDS_RE = re.compile(r"\b(watch|watching|video|videos|youtube|you tube|episode|episodes|cartoon|cartoons|let me see)\b")
SAFE_LICENSES = "cc0,pdm,by,by-sa"


def _norm(text):
    text = (text or "").lower().replace("’", "'")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+'\s]", " ", text)).strip()


def is_blocked(*texts):
    """True if any text contains a violent, scary or grown-up term."""
    for t in texts:
        n = _norm(t)
        if n and _BLOCK_RE.search(n):
            return True
    return False


def wants_video(user_text):
    """Only explicit video asks ("watch Bluey", "show me the video") may play video."""
    return bool(VIDEO_WORDS_RE.search(_norm(user_text)))


def clean_query(q):
    q = _norm(q)
    q = re.sub(r"\b(please|show me|can i|can we|can you|i want to|i wanna|i want|let me see|let's|lets|watch|"
               r"play|see|a video of|video of|the video|videos|video|youtube|you tube|on youtube|a picture of|"
               r"picture of|pictures of|picture|photo of|photo|image of|image|hey|strawberry)\b", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    q = re.sub(r"^((a|an|the|some|of|about)\s+)+", "", q)
    return q.strip()


def _http_get(url, timeout=8, max_bytes=None, accept="*/*"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if max_bytes is None:
            return r.read()
        data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("too big")
        return data


def _get_ytdlp():
    if "/data/bin/yt-dlp" not in sys.path:
        sys.path.insert(0, "/data/bin/yt-dlp")
    import yt_dlp
    return yt_dlp


# ----------------------------------------------------------------------------- images

def search_openverse(query, limit=20):
    params = urllib.parse.urlencode({
        "q": query, "mature": "false", "license": SAFE_LICENSES, "page_size": str(limit),
        "source": "wikimedia",  # Flickr entries were strangers' snapshots ("minions" -> a fractal)
    })
    data = json.loads(_http_get("https://api.openverse.org/v1/images/?" + params, timeout=4,
                                accept="application/json"))
    words = [w for w in _norm(query).split() if len(w) > 2]
    good = []
    for r in data.get("results", []):
        if r.get("mature"):
            continue
        tags = " ".join(t.get("name", "") for t in (r.get("tags") or []) if isinstance(t, dict))
        if is_blocked(r.get("title", ""), tags):
            continue
        w, h = r.get("width") or 0, r.get("height") or 0
        if w and h and (w < 300 or h < 200 or not (0.6 <= w / float(h) <= 2.6)):
            continue
        # every word the child asked for must be in the picture's own title. Matching on
        # tags alone returned unrelated personal photos ("blippi" -> somebody's selfie).
        title = _norm(r.get("title") or "")
        if words and not all(wd in title for wd in words):
            continue
        hay = _norm((r.get("title") or "") + " " + tags)
        score = sum(1 for wd in words if wd in hay)
        good.append((score, r))
    good.sort(key=lambda x: -x[0])
    return [r for _, r in good]


def _decode_fit(raw):
    """Decode image bytes and compose onto an 800x480 RGB canvas (letterboxed)."""
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(raw))
    try:
        im.draft("RGB", (SCREEN_W, SCREEN_H))  # fast JPEG downscale-at-decode on the A35
    except Exception:
        pass
    im = im.convert("RGB")
    im.thumbnail((SCREEN_W, SCREEN_H), Image.BILINEAR)
    if im.width < SCREEN_W and im.height < SCREEN_H:  # small thumbs: upscale to fit
        s = min(SCREEN_W / float(im.width), SCREEN_H / float(im.height))
        im = im.resize((int(im.width * s), int(im.height * s)), Image.BILINEAR)
    canvas = Image.new("RGB", (SCREEN_W, SCREEN_H), (255, 240, 244))
    canvas.paste(im, ((SCREEN_W - im.width) // 2, (SCREEN_H - im.height) // 2))
    return canvas


# Pictures come from Wikipedia: curated, recognizable lead images. Flow (few calls, since
# Wikimedia throttles per IP and the clock shares its IP with the house):
#   1. page summary for the exact name on Simple English + English Wikipedia (parallel; the
#      summary endpoint has its own budget and Simple maps "pickle" to the cucumber),
#   2. only if neither gives a usable picture: one English search call with lead images,
#      ranked by title match, kid-ness, penalties (films, bands, people...),
#   3. only if the best article's lead image is a map/flag/logo/diagram/SVG: its other photos,
#   4. Openverse (mature=false, CC only) as a last resort.
# Every host that answers 429 is skipped for 60 s. Results are cached by query.
# ("a picture of Blippi" -> "couldn't find that picture"): Wikipedia's only image for
# Blippi, Paw Patrol and many other shows is a logo, Ms Rachel's is tiny, and Wikimedia answers
# 429 after a burst of asks, which left Openverse (slow, and it returned unrelated photos for
# names) as the only fallback. The chain is now, each step only if the ones before gave nothing:
#   a. the caches, also under the singular and under the grown-up word ("kitty" -> "kitten"),
#   b. Wikipedia lead image (steps 1 above), then the same for the simplified ask,
#   c. key art for a children's TV show by that exact name (TVmaze, no key, not Wikimedia),
#   d. a thumbnail of an official video when the ask names an allowlisted channel or one of its
#      keywords (the video allowlist is the safety check, as for videos),
#   e. the article's other photos / Wikipedia search (steps 2-3 above),
#   f. a small Wikipedia lead image (under 250 px) rather than nothing,
#   g. a thumbnail of an official video from any allowlisted channel whose title has their words,
#   h. Openverse, only for things (never after a person page was refused), words in the title.

WIKI_API = "https://en.wikipedia.org/w/api.php?"
_IMG_BAD_RE = re.compile(
    r"(\.svg|map\b|_map|locator|location|range|distribution|flag|logo|wordmark|coat.of.arms|emblem|seal\b|"
    r"diagram|chart|graph|plot|icon|symbol|signature|sketch|scheme|schematic|blueprint|"
    r"stamp|banknote|coin|text|font|screenshot|sheet.music|anatomy|skeleton|skull|x-?ray|holotype|fossil|"
    r"commons-logo|question.book|edit-clear|ambox|disambig|wiktionary|portal|montage|collage)", re.I)
_TITLE_PENALTY_RE = re.compile(
    r"\((film|band|album|song|novel|book|magazine|company|surname|given name|name|ship|"
    r"comics|wrestler|footballer|politician|musician|rapper|singer|actor|actress|game|video game|tv series|miniseries)\)|"
    r"^list of|^lists of|\bin popular culture\b|\bfilmography\b|\bdiscography\b|\(marvel|\bmarvel\b", re.I)
# Real people are only shown when asked for by their exact full name; other people pages
# (actors, activists, crime articles...) are skipped. Kid things get a boost.
_PERSON_RE = re.compile(
    r"\b(born|\d{4}\s*[–-]\s*\d{4}|actor|actress|singer|rapper|musician|politician|activist|footballer|"
    r"player|athlete|businessman|businesswoman|journalist|writer|author|model|youtuber|influencer|comedian|"
    r"presenter|wrestler|criminal|murder|victim|case|trial|scandal|pornograph|cult|terror|war|battle|disaster|"
    r"drama|thriller|horror|superhero|supervillain)\b", re.I)
# Never shown, not even when asked for by the exact title ("squid game").
_DARK_RE = re.compile(r"\b(horror|thriller|slasher|dystopian|murder\w*|criminal|pornograph\w*|erotic\w*|terroris\w*|"
                      r"supervillain|serial killer|adult (film|animated|animation|comedy|sitcom|cartoon|entertainment))\b", re.I)
_FICT_RE = re.compile(r"\b(fictional|character|franchise|mascot|puppet|protagonist)\b", re.I)
# Films, shows, records...: a search hit of this kind is only shown when it is a children's one.
# "single" the record, not "single-horned": the Unicorn page was dropped as a pop single
_MEDIA_RE = re.compile(r"\b(film|movie|television|tv|series|sitcom|reality|documentary|album|song|single(?!-)|band|novel|"
                       r"episode|miniseries|podcast|magazine|newspaper|soap opera|telenovela|talk show|game show)\b", re.I)
_OLD_PERSON_RE = re.compile(r"\b(king|queen|emperor|empress|saint|pope|bishop|duke|earl|general|\d{3,4})\b", re.I)
_KID_RE = re.compile(r"(children|kids|preschool|toddler|cartoon|animated|animation|disney|pixar|sesame|"
                     r"nick jr|cbeebies|toy|picture book|nursery|mascot|muppet)", re.I)
_DESC_PENALTY_RE = re.compile(r"\b(film|movie|album|song|band|video game|novel|company|conglomerate|corporation|"
                              r"brand|manufacturer|airline|bank|retailer|franchise|politician)\b", re.I)
_IMG_CACHE = collections.OrderedDict()
IMG_DISK_CACHE = "/data/strawberry/imgcache"  # composed 800x480 JPEGs by query; survives restarts
IMG_DISK_MAX = 400
_HOST_COOL = {}  # endpoint key -> monotonic time until which it is skipped (after a 429)


def _cool(key):
    return time.monotonic() < _HOST_COOL.get(key, 0)


def _get_json(key, url, timeout=5):
    if _cool(key):
        raise RuntimeError(key + " cooling down after 429")
    try:
        return json.loads(_http_get(url, timeout=timeout, accept="application/json"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                wait = min(120.0, max(10.0, float(e.headers.get("Retry-After") or 60)))
            except (TypeError, ValueError):
                wait = 60.0
            _HOST_COOL[key] = time.monotonic() + wait
        raise


def _stem(w):
    for suf in ("ies", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _words(t):
    return {_stem(w) for w in _norm(t).split() if len(w) > 1 and w not in ("the", "a", "an", "of", "and")}


def _img_ok(name, url, w=0, h=0, small=False):
    """small: accept down to 140x100 (a cartoon character's only picture on Wikipedia is a
    low-resolution fair-use image, Lightning McQueen 250x137; blurry on the screen, but it is them)."""
    if not url or _IMG_BAD_RE.search(name or "") or _IMG_BAD_RE.search(url.rsplit("/", 1)[-1]):
        return False
    if url.lower().endswith(".svg") or ".svg/" in url.lower():
        return False
    lo_w, lo_h = (140, 100) if small else (250, 180)
    if w and h and (w < lo_w or h < lo_h or not (0.45 <= w / float(h) <= 2.6)):
        return False
    return True


def _big(url):
    return re.sub(r"/\d+px-", "/960px-", url)  # Wikimedia serves standard thumb sizes


def _page_allowed(title, desc, query, exact):
    if is_blocked(title, desc) or _DARK_RE.search(desc or "") or _DARK_RE.search(title or ""):
        return False
    if _PERSON_RE.search(desc or "") and not (exact and _words(re.sub(r"\(.*?\)", " ", title)) == _words(query)):
        return False
    return True


def _summary(host, query):
    """Exact-title summary on one wiki -> None (no page) or a dict:
    url/label (usable lead image), title, weak (a lead image that is only too small),
    kid (the page is about a children's thing), rejected (a person or blocked page: show nothing)."""
    title = urllib.parse.quote(query.strip()[:1].upper() + query.strip()[1:].replace(" ", "_"))
    d = _get_json("summary:" + host, f"https://{host}/api/rest_v1/page/summary/{title}", timeout=4)
    if d.get("type") != "standard":
        return None
    t, desc = d.get("title") or "", d.get("description") or ""
    text = desc + " " + (d.get("extract") or "")[:200]
    if not _page_allowed(t, text, query, True):
        return {"rejected": True}
    out = {"title": t, "kid": bool(_KID_RE.search(text) or _FICT_RE.search(desc)),
           "label": "%s:%s" % (host.split(".")[0], t)}
    th, orig = d.get("thumbnail") or {}, d.get("originalimage") or {}
    url = th.get("source") or orig.get("source")
    w, h = orig.get("width") or th.get("width") or 0, orig.get("height") or th.get("height") or 0
    if url and out["kid"] and _POSED_RE.search(urllib.parse.unquote(url.split("?")[0].rsplit("/", 1)[-1])):
        # Simple Wikipedia's Elmo: "Jeff_Sessions_with_Elmo_and_Rosita.jpg", a politician posing
        # with the puppet. Not their Elmo: act as if this wiki had no picture (English has Elmo.jpg).
        url = None
    if url and _img_ok("", url, w, h):
        out["url"] = _big(url)
    elif url and w and h and _img_ok("", url, w, h, small=True):
        out["weak"] = orig.get("source") or url  # real page, small picture (Ms Rachel: 219x292)
    return out  # no "url": real page, unusable lead image; the caller may try its other photos


_WORD_PAGE_RE = re.compile(r"\b(slang|term for|internet meme|meme|pejorative|insult|euphemism|catchphrase|idiom|attractive)\b", re.I)
_THING_QUAL_RE = re.compile(r"\b(animal|bird|fish|insect|mammal|reptile|dinosaur|plant|fruit|vegetable|tree|flower|food|drink|"
                            r"planet|moon|star|constellation|astronomy|vehicle|machine|tool|toy|instrument|colou?r|shape|"
                            r"weather|sport|dog|cat|horse|breed|genus|mythology|folklore|legendary creature|biology|zoology|"
                            r"botany|geology|geometry|season|letter|number)s?\b", re.I)
_POSED_RE = re.compile(r"(?:^|[\W_])(with|meets?|visits?|greets?|hugs?|senator|sen|rep|congress\w*|president|governor|"
                       r"mayor|secretary|minister|first.lady|white.house|ceremony|interview|premiere)(?:[\W_]|$)", re.I)
_GLUE_WORDS = frozenset("on in at with to is it for my me his her by up as from into over under that this are be".split())


def _search_pages(query):
    params = {"action": "query", "format": "json", "formatversion": "2", "generator": "search", "gsrsearch": query,
              "gsrlimit": "8", "gsrnamespace": "0", "prop": "pageimages|pageprops|description",
              "piprop": "thumbnail|original|name", "pithumbsize": "960", "pilicense": "any",
              "ppprop": "disambiguation", "redirects": "1"}
    pages = _get_json("api:en", WIKI_API + urllib.parse.urlencode(params)).get("query", {}).get("pages", [])
    qw = _words(query)
    ranked = []
    for p in pages:
        title, desc = p.get("title") or "", p.get("description") or ""
        if (p.get("pageprops") or {}).get("disambiguation") is not None or not _page_allowed(title, desc, query, False):
            continue
        tw, dw = _words(re.sub(r"\(.*?\)", " ", title)), _words(desc)
        kid = bool(_KID_RE.search(desc) or _KID_RE.search(title))
        if not ((qw - _GLUE_WORDS) & tw):
            # full-text hits with none of their words in the title are about something else
            # ("a zebra eating spaghetti" found the page of a claymation show, "a cat riding a
            # skateboard on the moon" matched a cartoon on the word "on"); better no photo, so
            # the ask falls through to a drawing
            continue
        # a search hit is not a page the child asked for by name. Films, shows and records
        # are only shown when they are children's ones ("mommy" found an adult reality show),
        # and a page with more in its title than the child said must not be a historical person
        # ("olaf" found a medieval king).
        fict = bool(re.search(r"\b(fictional|character)\b", desc, re.I))  # "Fictional character from the Frozen franchise"
        quals = " ".join(re.findall(r"\((.*?)\)", title))
        if re.match(r"lists? of\b", title, re.I):
            continue  # a list page's picture is whatever heads the list ("List of unicorn startup companies")
        if _WORD_PAGE_RE.search(desc):
            continue  # a page about a word or a saying, not about the thing ("Muscle mommy")
        if quals and not (kid or fict or _THING_QUAL_RE.search(quals)):
            # "unicorn" was answered with the page "Unicorn (finance)". A title with a
            # qualifier is some other meaning of the word, unless the qualifier is a kind of
            # thing a child means ("Mercury (planet)") or it is a children's character.
            continue
        if _MEDIA_RE.search(" ".join(re.findall(r"\((.*?)\)", title)) + " " + desc) and not (kid or fict):
            continue
        if (tw - qw) and not kid and (_OLD_PERSON_RE.search(desc) or not desc):
            continue
        n = float(len(qw) or 1)
        score = 3.0 * len(qw & tw) / n + 0.5 * len(qw & dw) / n + 1.0 - 0.1 * (p.get("index") or 8)
        if tw and not (tw - qw):
            score += 1.0
        if kid or fict:
            score += 1.5
        if _TITLE_PENALTY_RE.search(title) or _TITLE_PENALTY_RE.search(desc):
            score -= 2.0
        elif _DESC_PENALTY_RE.search(desc) and not fict:
            score -= 1.5
        if score > 1.5:
            ranked.append((score, p))
    ranked.sort(key=lambda x: -x[0])
    return [p for _, p in ranked]


def _article_photos(title, query, limit=2, strict=False):
    """Other photos in an article when its lead image is unusable. strict: only photos named
    after the thing (a cartoon character's article mostly has photos of its voice actors)."""
    params = {"action": "query", "format": "json", "formatversion": "2", "generator": "images", "titles": title,
              "gimlimit": "40", "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": "960"}
    try:
        pages = _get_json("api:en", WIKI_API + urllib.parse.urlencode(params)).get("query", {}).get("pages", [])
    except Exception as e:
        print(f"[MEDIA] wiki images err: {str(e)[:80]}", flush=True)
        return []
    qw = _words(query) | _words(re.sub(r"\(.*?\)", " ", title))
    good = []
    for p in pages:
        ii = (p.get("imageinfo") or [{}])[0]
        name, url = p.get("title") or "", ii.get("thumburl") or ii.get("url")
        if ii.get("mime") != "image/jpeg" or is_blocked(name) or not _img_ok(name, url, ii.get("width"), ii.get("height")):
            continue
        hits = len(qw & _words(name.replace("_", " ").rsplit(".", 1)[0]))
        good.append((hits, ii.get("width", 0) * ii.get("height", 0), url, name))
    good.sort(key=lambda x: (-x[0], -x[1]))
    hit = [(u, "en:%s/%s" % (title, n)) for h, _, u, n in good[:limit] if h > 0]
    if hit or strict:
        return hit
    return [(u, "en:%s/%s" % (title, n)) for _, _, u, n in good[:1]]  # biggest photo in the article


def _variants(query):
    q = query.strip()
    w = q.rsplit(" ", 1)
    last = w[-1].lower()
    if last.endswith("ies") and len(last) > 4:
        sing = last[:-3] + "y"
    elif last.endswith("s") and not last.endswith(("ss", "us", "is")) and len(last) > 3:
        sing = last[:-1]
    else:
        return [q]
    return [q, (w[0] + " " + sing) if len(w) > 1 else sing]


def _disk_key(key):
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:60]
    return os.path.join(IMG_DISK_CACHE, (slug or "x") + ".jpg")


def _disk_get(key):
    p = _disk_key(key)
    try:
        if os.path.exists(p):
            from PIL import Image
            im = Image.open(p)
            im.load()
            os.utime(p)  # LRU by mtime
            return im.convert("RGB")
    except Exception as e:
        print(f"[MEDIA] disk cache read err: {str(e)[:60]}", flush=True)
    return None


def _disk_put(key, img):
    try:
        os.makedirs(IMG_DISK_CACHE, exist_ok=True)
        p = _disk_key(key)
        img.save(p + ".tmp", "JPEG", quality=82)
        os.replace(p + ".tmp", p)
        files = sorted((os.path.getmtime(os.path.join(IMG_DISK_CACHE, f)), f)
                       for f in os.listdir(IMG_DISK_CACHE) if f.endswith(".jpg"))
        for _, f in files[:max(0, len(files) - IMG_DISK_MAX)]:
            os.remove(os.path.join(IMG_DISK_CACHE, f))
    except Exception as e:
        print(f"[MEDIA] disk cache write err: {str(e)[:60]}", flush=True)


_ADJ_RE = re.compile(r"\b(big|bigger|biggest|little|small|tiny|giant|huge|great|red|blue|green|yellow|orange|purple|"
                     r"pink|black|white|brown|cute|funny|silly|happy|real|cool|pretty|nice|fast|shiny|new|"
                     r"choo|my|some|another|different|more|one|two)\b")


# What a toddler calls things -> the name the picture is filed under.
_KID_ALIAS = {
    "mommy": "mother", "mama": "mother", "mom": "mother", "mummy": "mother", "daddy": "father", "dada": "father",
    "dad": "father", "grandma": "grandmother", "grandpa": "grandfather", "kitty cat": "cat", "kitty": "kitten",
    "doggy": "dog", "doggie": "dog", "puppy dog": "puppy", "horsey": "horse", "horsie": "horse", "birdie": "bird",
    "birdy": "bird", "bunny": "rabbit", "bunny rabbit": "rabbit", "piggy": "pig", "ducky": "duck", "duckie": "duck",
    "fishy": "fish", "froggy": "frog", "moo cow": "cow", "choo choo": "train", "choo choo train": "train",
    "dino": "dinosaur", "t rex": "tyrannosaurus", "trex": "tyrannosaurus", "t-rex": "tyrannosaurus",
    "teddy": "teddy bear", "santa": "santa claus", "digger": "excavator", "race car": "racing car",
}


def _simpler(q):
    """The ask without size/colour/filler words ("big red fire truck" -> "fire truck"), or None."""
    s2 = re.sub(r"^((a|an|the|of)\s+)+", "", re.sub(r"\s+", " ", _ADJ_RE.sub(" ", q)).strip())
    return s2 if s2 and s2 != q and len(s2) > 2 else None


def _lead(query):
    """Wikipedia lead image for the exact name -> (simple, en) summary dicts. Simple English
    first, English only when Simple has no usable picture: Wikimedia allows the clock few
    calls a minute (HTTP 429 after a burst), and most everyday things are on Simple."""
    res = {}
    for host in ("simple.wikipedia.org", "en.wikipedia.org"):
        for q in _variants(query):  # the singular is tried only when the plural isn't a usable page
            try:
                res[host] = _summary(host, q)
            except Exception as e:
                res[host] = None
                if "404" not in str(e):
                    print(f"[MEDIA] {host} summary err: {str(e)[:70]}", flush=True)
                    break
            if res[host] and (res[host].get("url") or res[host].get("rejected")):
                break
        if res[host] and (res[host].get("url") or res[host].get("rejected")):
            break
    return res.get("simple.wikipedia.org"), res.get("en.wikipedia.org")


_TV_BAD_GENRES = {"Horror", "Thriller", "Crime", "Adult", "War", "Drama", "Mystery", "Romance", "Western",
                  "Legal", "Medical", "Supernatural", "Espionage", "History"}
_TV_KID_NET_RE = re.compile(r"(kids|junior|\bjr\b|cbeebies|treehouse|cartoonito|sprout|noggin)", re.I)


def _show_art(query, kid_hint):
    """Key art of a children's TV show called <query> from TVmaze -> [(url, label)].
    A show qualifies when its name is the ask (or starts with it: "daniel tiger" -> "Daniel
    Tiger's Neighborhood") and TVmaze files it under Children or a kids' network. With kid_hint
    (Wikipedia calls the page a children's thing, or the ask is an allowlisted channel's name)
    an exact name match is enough. Grown-up genres never qualify."""
    shows = _get_json("tvmaze", "https://api.tvmaze.com/search/shows?q=" + urllib.parse.quote(query), timeout=4)
    qn, qw = _norm(query), _words(query)
    best = None
    for x in (shows or [])[:6]:
        sh = x.get("show") or {}
        name = sh.get("name") or ""
        nn = _norm(name)
        exact = _words(name) == qw
        if not (exact or nn.startswith(qn + " ") or nn.startswith(qn + "'")):
            continue
        genres = set(sh.get("genres") or [])
        if genres & _TV_BAD_GENRES or is_blocked(name) or not (sh.get("image") or {}).get("original"):
            continue
        net = ((sh.get("network") or sh.get("webChannel") or {}).get("name") or "")
        kid = "Children" in genres or bool(_TV_KID_NET_RE.search(net))
        if not (kid or (exact and kid_hint)):
            continue
        rank = (exact, kid, x.get("score") or 0)
        if best is None or rank > best[0]:
            best = (rank, sh)
    if not best:
        return []
    sh = best[1]
    out = []
    try:  # a landscape picture fills the 800x480 screen; posters are tall
        ims = _get_json("tvmaze", "https://api.tvmaze.com/shows/%s/images" % sh["id"], timeout=4)
        bgs = []
        for im in ims or []:
            o = ((im.get("resolutions") or {}).get("original") or {})
            if im.get("type") == "background" and o.get("url") and 800 <= (o.get("width") or 0) <= 2000:
                bgs.append((not im.get("main"), o["url"]))
        if bgs:
            out.append((sorted(bgs)[0][1], "tvmaze:%s (background)" % sh["name"]))
    except Exception as e:
        print(f"[MEDIA] tvmaze images err: {str(e)[:60]}", flush=True)
    out.append((sh["image"]["original"], "tvmaze:" + sh["name"]))
    return out


def _channel_thumbs(query, chans, named=None, whole=False):
    """Thumbnails of official videos on the allowlisted channels -> [(url, label)].
    named + whole: the ask is that channel's name, so its newest uploads; named: search for
    "<ask> <channel>" and keep only that channel; neither: search "<ask> for kids", keep any
    allowlisted channel, and the title must contain one of their words. The allowlist and the
    blocklist decide, exactly as for videos."""
    qw = _words(query)
    # the video cache already holds official videos for the shows and for what the child
    # watched lately, thumbnails included: no YouTube search needed (was 2-6 s)
    vq, pool = _vc()["q"], ([named] if named else chans)
    for key in [_norm(query)] + ([_norm(named["name"])] if named and whole else []):
        got = []
        for e in (vq.get(key) or {}).get("c") or []:
            title = e.get("title") or ""
            if e.get("thumb") and _allowed(e, pool) and not is_blocked(title) and (named or qw & _words(title)):
                got.append((e["thumb"], "yt:" + title[:48]))
        if got:
            return got[:3]
    if named and whole and named["handle"]:
        ents, info = _flat_search("https://www.youtube.com/%s/videos" % named["handle"], 8)
        if named["id"] and info.get("channel_id") and info.get("channel_id") != named["id"]:
            return []
        ok = lambda e: True
        qw = qw | _words(named["name"])
    else:
        ents = _yt_search("%s %s" % (query, named["name"] if named else "for kids"), None, 15)
        pool = [named] if named else chans
        ok = lambda e: _allowed(e, pool)
    scored = []
    for i, e in enumerate(ents):
        title = e.get("title") or ""
        if not e.get("id") or not e.get("duration") or not ok(e) or is_blocked(title):
            continue
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        th = [t for t in (e.get("thumbnails") or []) if t.get("url") and (t.get("width") or 0) >= 300]
        if not th:
            continue
        url = max(th, key=lambda t: t.get("width") or 0)["url"]
        hits = len(qw & _words(title))
        if not named and not hits:
            continue
        scored.append((-hits, i, ("https:" + url) if url.startswith("//") else url, title))
    scored.sort()
    return [(u, "yt:" + t[:48]) for _, _, u, t in scored[:3]]


def image_candidates(query, cfg=None, note=None, deadline=None):
    """Yields (url, label), best first (see the chain above). Lazy: the slower sources are only
    asked when the caller wants another candidate. note (a dict) is filled with what was learnt:
    "rejected" (a person/blocked page: do not fall back to an open image search), "named"."""
    note = note if note is not None else {}
    deadline = deadline or (time.monotonic() + 20)
    left = lambda: max(0.0, deadline - time.monotonic())
    chans = load_channels(cfg or {})
    qn, qw = _norm(query), _words(query)
    named = whole = None
    for c in chans:
        if qw and qw == _words(c["name"]):
            named, whole = c, True
            break
    if not named:
        named = next((c for c in chans if any(k and re.search(r"\b%s\b" % re.escape(k), qn) for k in c["keywords"])), None)
    note["named"], note["rejected"] = bool(named), False
    box, hint = {}, {"kid": bool(whole)}

    def tv():
        try:
            box["tv"] = _show_art(query, hint["kid"])
        except Exception as e:
            print(f"[MEDIA] tvmaze err: {str(e)[:70]}", flush=True)

    def yt():
        try:
            box["yt"] = _channel_thumbs(query, chans, named, bool(whole))
        except Exception as e:
            print(f"[MEDIA] channel thumbnails err: {str(e)[:70]}", flush=True)

    ytt = threading.Thread(target=yt, daemon=True)

    def start_yt():
        if not box.get("yt_started"):
            box["yt_started"] = True
            ytt.start()

    def shows():  # show key art, then official video thumbnails for a named show (both off Wikimedia)
        tvt = threading.Thread(target=tv, daemon=True)
        tvt.start()
        if named:
            start_yt()
        tvt.join(min(6.0, left()))
        for c in box.get("tv") or []:
            yield c
        if named:
            ytt.join(min(14.0, left()))
            for c in box.get("yt") or []:
                yield c

    if whole:  # "blippi", "ms rachel": Wikipedia only has the channel's logo
        for c in shows():
            yield c
    simple, en = _lead(query)
    leads = [r for r in (simple, en) if r]
    for r in leads:
        if r.get("url"):
            yield r["url"], r["label"]
    rejected = any(r.get("rejected") for r in leads)
    short = None if any(r.get("url") for r in leads) else _simpler(query)
    # A described scene ("a zebra eating spaghetti") has no photo anywhere: skip the slow open
    # searches so find_picture can get on with drawing it.
    note["scene"] = len(qw) >= 3
    if named and not any(r.get("url") for r in leads):
        # a show's thing ("wheels on the bus") with no lead picture on Wikipedia: the
        # official thumbnails (a 3 s search) are the likely answer, so fetch them beside the
        # remaining Wikipedia steps instead of after them
        start_yt()
    if short and not rejected and left() > 0:
        for r in _lead(short):
            if r and r.get("url"):
                yield r["url"], r["label"]
            rejected = rejected or bool(r and r.get("rejected"))
    note["rejected"] = rejected
    kid = any(r.get("kid") for r in leads)
    out = []
    if en and en.get("title") and not en.get("url") and not kid and left() > 0:
        # a real-world thing whose lead image is a map/logo/diagram: the article's other photos
        out = _article_photos(en["title"], query)
        for c in out:
            yield c
    if not whole:
        hint["kid"] = kid
        for c in shows():
            yield c
    for r in leads:  # a cartoon character: the small picture of it beats photos from its article
        if r.get("weak") and r.get("kid"):
            yield r["weak"], r["label"] + " (small)"
    if not out and left() > 0:
        if en and en.get("title") and not en.get("url") and kid:
            out = _article_photos(en["title"], query, strict=True)
        if not out:
            try:
                pages = _search_pages(query)
            except Exception as e:
                print(f"[MEDIA] wiki search err: {str(e)[:70]}", flush=True)
                pages = []
            for p in pages[:3]:
                th, orig = p.get("thumbnail") or {}, p.get("original") or {}
                url = th.get("source") or orig.get("source")
                d = p.get("description") or ""
                soft = bool(_KID_RE.search(d) or _FICT_RE.search(d))
                if url and _img_ok(p.get("pageimage", ""), url, orig.get("width") or th.get("width"),
                                   orig.get("height") or th.get("height"), small=soft):
                    out.append((url, "en-search:" + p["title"]))
                elif not out:
                    out += _article_photos(p["title"], query, strict=soft)
                if len(out) >= 2:
                    break
        for c in out:
            yield c
    for r in leads:
        if r.get("weak") and not r.get("kid"):
            yield r["weak"], r["label"] + " (small)"
    if not named and not note["scene"] and left() > 1:
        start_yt()
        ytt.join(min(12.0, left()))
        for c in box.get("yt") or []:
            yield c


def _cache_get(key):
    if key in _IMG_CACHE:
        _IMG_CACHE.move_to_end(key)
        img, src = _IMG_CACHE[key]
        print(f"[MEDIA] image cache hit {key!r} ({src})", flush=True)
        return img, src
    img = _disk_get(key)
    if img is not None:
        print(f"[MEDIA] image disk cache hit {key!r}", flush=True)
        _IMG_CACHE[key] = (img, "disk")
        return img, "disk"
    return None, None


def find_image(query, openverse_wait=4.0, cfg=None, note=None):
    """Return (PIL image 800x480, source label) or (None, None). note: see image_candidates."""
    q = clean_query(query) or query
    q = _KID_ALIAS.get(q.lower(), q)
    key = q.lower()
    keys = [key] + [v.lower() for v in _variants(key)[1:]]
    for k in keys:  # "puppies" finds the cached "puppy"
        img, src = _cache_get(k)
        if img is not None:
            return img, src
    t0 = time.monotonic()
    img = src = None
    note, fails = (note if note is not None else {}), 0
    try:
        for url, label in image_candidates(q, cfg, note, t0 + 20):
            try:
                img, src = _decode_fit(_http_get(url, timeout=6, max_bytes=6_000_000)), label
                break
            except Exception as e:
                fails += 1
                print(f"[MEDIA] image fetch failed {label} ({str(e)[:60]})", flush=True)
                if fails >= 5 or time.monotonic() - t0 > 24:
                    break
    except Exception as e:
        print(f"[MEDIA] image search err: {str(e)[:80]}", flush=True)
    # Openverse is an open photo search: only for things, never for a name a person page was refused for
    if img is None and not _cool("openverse") and not note.get("rejected") and not note.get("named") and not note.get("scene"):
        try:
            for r in search_openverse(q)[:3]:
                u = r.get("thumbnail") or r.get("url")
                try:
                    img, src = _decode_fit(_http_get(u, timeout=5, max_bytes=6_000_000)), "openverse:" + (r.get("title") or "")[:40]
                    break
                except Exception:
                    continue
        except Exception as e:
            _HOST_COOL["openverse"] = time.monotonic() + 300  # it mostly 504s; don't wait on it every time
            print(f"[MEDIA] openverse err: {str(e)[:80]}", flush=True)
    if img is not None:
        _disk_put(key, img)
        _IMG_CACHE[key] = (img, src)
        while len(_IMG_CACHE) > 24:
            _IMG_CACHE.popitem(last=False)
    print(f"[MEDIA] image {q!r} -> {src} in {time.monotonic()-t0:.2f}s", flush=True)
    return img, src


# ----------------------------------------------------------------------------- videos

def load_channels(cfg):
    chans = cfg.get("video_channels") or DEFAULT_CHANNELS
    out = []
    for c in chans:
        if isinstance(c, str):
            c = {"handle": c if c.startswith("@") else "", "id": c if c.startswith("UC") else "", "name": c}
        out.append({"name": c.get("name", ""), "handle": c.get("handle", ""), "id": c.get("id", ""),
                    "keywords": [_norm(k) for k in c.get("keywords", [])], "hint": c.get("hint", "")})
    return out


def _chan_of(entry, chans):
    """The allowlisted channel this search result or video belongs to, or None."""
    cid = entry.get("channel_id") or ""
    upl = (entry.get("uploader_id") or "").lower()
    for c in chans:
        if c["id"] and cid == c["id"]:
            return c
        if c["handle"] and upl and upl == c["handle"].lower():
            return c
    return None


def _allowed(entry, chans):
    return _chan_of(entry, chans) is not None


def _open_search(cfg):
    """True = any YouTube video that matches the ask may play (kids channels first,
    age-restricted ones refused). False = only the allowlisted channels, as before."""
    return bool((cfg or {}).get("video_open_search", True))


# The relevance gate. Words of an ask that say nothing about WHICH video is wanted.
_ASK_FILLER = frozenset(
    "a an the of on in at to for and or with about some any my me i you it is are this that those these "
    "how what why when where who do does did from by "
    "video videos clip clips episode episodes show shows movie movies youtube tube watch play see put find "
    "please want wanna can could we one ones new more another again other good best funny fun silly cool "
    "favorite favourite kids kid toddlers toddler children song songs music s t".split())


def _stem(w):
    for suf in ("ing", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[:-len(suf)]
    return w


def _ask_tokens(nq):
    """The words of a normalized ask that a video has to be about ("ada", "lovelace")."""
    out = []
    for w in nq.replace("'", "").replace("+", " ").split():
        if w not in _ASK_FILLER and w not in out and (len(w) > 1 or w.isdigit()):
            out.append(w)
    return out


def _word_hit(t, words, joined=""):
    s = _stem(t)
    for w in words:
        if w == t or _stem(w) == s or (len(s) >= 4 and w.startswith(s) and len(w) - len(s) <= 3):
            return True
    return len(t) >= 8 and t in joined      # "numberblocks" in "number blocks"


def _fuzzy(t, w):
    """A toddler's version of a show's name: "flippy" for "blippi"."""
    return len(t) >= 5 and len(w) >= 5 and abs(len(w) - len(t)) <= 1 and \
        difflib.SequenceMatcher(None, t, w).ratio() >= 0.65


def _relevant(tokens, entry, chan=None, named=()):
    """Does this search result match what was asked? tokens: _ask_tokens of the ask. chan: the
    kids channel the result is from (None for any other channel). named: the words of the ask
    that name that channel's show or one of its characters ("elmo" for Sesame Street, "flippy"
    for Blippi: see _video_plan).

    A word counts when it is in the video's title (for other channels: or in the channel's
    name), or when it named the kids channel. One or two words: all must count. More: 60% of them. A kids channel that the ask
    named needs only half, so "elmo dancing" may play any Elmo video. An ask with no telling
    word at all ("a funny video") is answered by the kids channels only.

    Before this, "Ada Lovelace" played an Elmo clip: the search "Ada Lovelace Sesame
    Street" returned Sesame Street videos, and being on the allowlist was all that was asked
    of them."""
    if not tokens:
        return chan is not None
    if chan:    # a kids channel's own name in its titles ("Sesame Street: ...") says nothing about the ask
        hay = _norm(entry.get("title") or "").replace(_norm(chan["name"]), " ")
    else:
        hay = _norm("%s %s" % (entry.get("title") or "", entry.get("channel") or ""))
    hay = hay.replace("'", "").split()
    joined = "".join(hay)
    hits = 0
    for i, t in enumerate(tokens):
        hits += bool(t in named or _word_hit(t, hay, joined) or (i + 1 < len(tokens) and t + tokens[i + 1] in hay)
                     or (i > 0 and tokens[i - 1] + t in hay))
    n = len(tokens)
    need = n if n <= 2 else -(-n * 6 // 10)
    return hits >= need or (bool(named) and hits * 2 >= n)


def _entry_ok(e, max_s):
    if e.get("live_status") in ("is_live", "is_upcoming", "post_live") or e.get("is_live"):
        return False
    d = e.get("duration")
    if not d or d < 20 or d > max_s:
        return False
    return not is_blocked(e.get("title", ""))


def _flat_search(url, n):
    yt = _get_ytdlp()
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist",
            "playlist_items": f"1-{n}", "skip_download": True}
    with yt.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=False)
    return [e for e in (info or {}).get("entries") or [] if e], info or {}


_IT_SEARCH = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
_IT_CTX = {"client": {"clientName": "WEB", "clientVersion": "2.20250101.00.00", "hl": "en", "gl": "US"}}
_IT_SHORT = "EgIYAw=="  # YouTube's "4-20 minutes" search filter
# the same search with YouTube's Restricted Mode on, for searches whose results may
# come from any channel.
_IT_CTX_SAFE = {"client": _IT_CTX["client"], "user": {"enableSafetyMode": True}}


def _clock_secs(text):
    try:
        n = 0
        for part in (text or "").split(":"):
            n = n * 60 + int(part)
        return n or None
    except ValueError:
        return None


def _fast_search(text, params=None, more=None, safe=False):
    """YouTube's own search call, the one the music player uses: one JSON answer of about 20
    results in 1 s, where yt-dlp's flat search takes 2-4 s of this CPU. Returns
    entries shaped like yt-dlp's flat ones (id, title, duration, channel_id, uploader_id,
    live_status, thumbnails, channel = the channel's name). more(entries) -> True asks for the
    second page too. safe: with YouTube's Restricted Mode. These only choose candidates: the
    allowlist and the relevance gate filter them, and resolve_video re-checks whatever is
    picked on yt-dlp's full metadata."""
    out, token = [], None
    for _page in range(2):
        body = {"context": _IT_CTX_SAFE if safe else _IT_CTX}
        if token:
            body["continuation"] = token
        else:
            body["query"] = text
            if params:
                body["params"] = params
        req = urllib.request.Request(_IT_SEARCH, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            d = json.loads(r.read(6_000_000))
        found = {"token": None}

        def walk(x):
            if isinstance(x, dict):
                v = x.get("videoRenderer")
                if isinstance(v, dict) and v.get("videoId"):
                    ow = ((v.get("ownerText") or v.get("longBylineText") or {}).get("runs") or [{}])[0]
                    be = (ow.get("navigationEndpoint") or {}).get("browseEndpoint") or {}
                    badges = " ".join(str((b.get("metadataBadgeRenderer") or {}).get("label") or "") + " " +
                                      str((b.get("metadataBadgeRenderer") or {}).get("style") or "") for b in v.get("badges") or [])
                    dur = _clock_secs((v.get("lengthText") or {}).get("simpleText"))
                    t = v.get("title") or {}
                    out.append({
                        "id": v["videoId"], "duration": dur,
                        "title": "".join(r.get("text", "") for r in t.get("runs") or []) or t.get("simpleText") or "",
                        "channel_id": be.get("browseId") or "", "uploader_id": (be.get("canonicalBaseUrl") or "").lstrip("/"),
                        "channel": ow.get("text") or "",
                        "live_status": "is_upcoming" if v.get("upcomingEventData") else
                                       "is_live" if (not dur or "LIVE" in badges.upper()) else None,
                        "thumbnails": [{"url": th.get("url"), "width": th.get("width")}
                                       for th in (v.get("thumbnail") or {}).get("thumbnails") or []]})
                    return
                tok = (x.get("continuationCommand") or {}).get("token") if "continuationCommand" in x else None
                if tok and not found["token"]:
                    found["token"] = tok
                for y in x.values():
                    walk(y)
            elif isinstance(x, list):
                for y in x:
                    walk(y)
        walk(d)
        token = found["token"]
        if not token or not more or not more(out):
            break
    return out


def _yt_search(text, params=None, n=20, more=None, safe=False):
    """Search results for text: the fast call, or yt-dlp's flat search when that fails or
    comes back empty (YouTube changes its answers now and then; yt-dlp keeps up with them)."""
    try:
        ents = _fast_search(text, params, more, safe)
        if ents:
            return ents
        print(f"[MEDIA] fast search gave nothing for {text!r}, asking yt-dlp", flush=True)
    except Exception as e:
        print(f"[MEDIA] fast search err ({str(e)[:60]}), asking yt-dlp", flush=True)
    if params == _IT_SHORT:
        return _flat_search(_SHORT_URL % urllib.parse.quote(text), n)[0]
    return _flat_search(f"ytsearch{n}:{text}", n)[0]


# -- video cache ------------------------------------------------------------------
# A cold "watch Blippi" costs two YouTube searches (5-6 s on this CPU) and one resolve (3.5 s).
# Both answers stay good for hours, so they are kept in a small file and renewed in the
# background by `media.py --warm`, a separate niced process the player starts while the clock
# is idle. Everything in the file passed the allowlist and safety checks when it was stored,
# and is checked against the current allowlist and blocklist again every time it is used.
VID_CACHE_FILE = "/data/strawberry/vidcache.json"
VID_FRESH = 3 * 3600         # the warm job renews a show's result list when it is older than this
VID_USE = 2 * 86400          # a cached list older than this is not used: search again
VID_KEEP = 7 * 86400         # asks made this recently are kept warm, besides the shows' own names
VID_STREAM_SPARE = 300       # a stream URL must stay valid this long past the end of the video
VID_STREAM_RENEW = 2.5 * 3600  # the warm job resolves again when a stream URL has less than this left
VID_HIST = 30    # played video ids remembered
VID_READY = 3    # resolved streams the warm job keeps per ask: the next episodes in line
_SHORT_URL = "https://www.youtube.com/results?search_query=%s&sp=EgIYAw%%3D%%3D"  # YouTube's "4-20 minutes" filter
_VC = {"d": None, "mtime": None}
_VC_LOCK = threading.Lock()


def _vc():
    """The cache file's content; read again when the other process rewrote it."""
    try:
        mt = os.stat(VID_CACHE_FILE).st_mtime_ns
    except OSError:
        mt = None
    with _VC_LOCK:
        if _VC["d"] is None or mt != _VC["mtime"]:
            d = {}
            if mt is not None:
                try:
                    with open(VID_CACHE_FILE) as f:
                        d = json.load(f)
                except Exception:
                    d = {}
            d = d if isinstance(d, dict) else {}
            for k in ("q", "s"):
                if not isinstance(d.get(k), dict):
                    d[k] = {}
            if not isinstance(d.get("h"), list):
                d["h"] = []
            _VC["d"], _VC["mtime"] = d, mt
        return _VC["d"]


def _vc_update(fn):
    """Read, change and rewrite the cache file under a file lock: the assistant and the warm
    job both write to it. fn(d) edits the dict in place."""
    try:
        with open(VID_CACHE_FILE + ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            with _VC_LOCK:
                _VC["d"] = None
            d = _vc()
            fn(d)
            now = time.time()
            d["s"] = {k: v for k, v in d["s"].items() if v.get("exp", 0) > now}
            last = lambda v: max(v.get("t", 0), v.get("asked", 0))
            keep = sorted((k for k, v in d["q"].items() if now - last(v) < VID_KEEP), key=lambda k: -last(d["q"][k]))[:40]
            d["q"] = {k: d["q"][k] for k in keep}
            tmp = VID_CACHE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, VID_CACHE_FILE)
            with _VC_LOCK:
                _VC["d"], _VC["mtime"] = d, os.stat(VID_CACHE_FILE).st_mtime_ns
    except Exception as e:
        print(f"[MEDIA] video cache write err: {str(e)[:70]}", flush=True)


def _slim(e):
    """What the cache keeps of a search result."""
    th = [t for t in (e.get("thumbnails") or []) if t.get("url") and (t.get("width") or 0) >= 300]
    url = max(th, key=lambda t: t.get("width") or 0)["url"] if th else (e.get("thumb") or "")
    return {"id": e.get("id"), "title": e.get("title") or "", "duration": e.get("duration"),
            "channel_id": e.get("channel_id") or "", "uploader_id": e.get("uploader_id") or "",
            "channel": e.get("channel") or "",
            "live_status": e.get("live_status"), "thumb": ("https:" + url) if url.startswith("//") else url}


def _played():
    """{video id: when it last played} from the cache file's history (newest first, VID_HIST long)."""
    return {x[0]: x[1] for x in reversed(_vc().get("h") or []) if isinstance(x, list) and len(x) == 2}


def _by_freshness(entries, played=None):
    """the ones the child has not seen lately first, in their ranked order, then the seen
    ones, the longest ago first. So asking for Bluey again plays another episode, and a show
    with only two videos takes turns."""
    played = _played() if played is None else played
    entries = list(entries)
    return [e for e in entries if e.get("id") not in played] + \
        sorted((e for e in entries if e.get("id") in played), key=lambda e: played[e["id"]])


def _cached_list(ent):
    """A cache entry's candidates in the order they should play next (see _by_freshness). The
    warm job keeps streams ready for the first VID_READY of them."""
    return _by_freshness((ent or {}).get("c") or [])


def _video_plan(query, cfg):
    """-> (search text, cache key, matched channels, generic channels, pool, ok(entry),
    kids(entry), open search?). ok: may this result play for this ask. kids: it is from the
    kids channels that answer this ask; those always go before any other channel's."""
    chans = load_channels(cfg)
    max_s = float(cfg.get("video_max_minutes", 15)) * 60
    q = clean_query(query) or query
    nq = _norm(q)
    tokens = _ask_tokens(nq)
    said = lambda c: [k for k in c["keywords"] + [_norm(c["name"])] if k and k in nq]
    matched = [c for c in chans if said(c)][:3]
    named = {}      # channel name -> the ask's words that name its show or characters
    for c in matched:
        kw = {_stem(w) for k in said(c) for w in k.replace("'", "").split()}
        named[c["name"]] = {t for t in tokens if _stem(t) in kw}
    if not matched:  # a toddler's version of a one-word show name: "flippy" -> Blippi
        for c in chans:
            nm = _norm(c["name"])
            fz = {t for t in tokens if " " not in nm and _fuzzy(t, nm)}
            if fz:
                matched.append(c)
                named[c["name"]] = fz
        matched = matched[:3]
    generic = [] if matched else [c for c in chans if c["handle"] in GENERIC_CHANNEL_HANDLES][:2]
    # the child named a show: that show's channel(s) answer first (kids-only mode: nobody else may).
    pool = matched or chans
    open_ = _open_search(cfg)

    def ok(e):
        if not _entry_ok(e, max_s):
            return False
        c = _chan_of(e, chans)
        if not open_ and (c is None or _chan_of(e, pool) is None):
            return False
        # never an unrelated video in its place
        return _relevant(tokens, e, c, named.get(c["name"], ()) if c else ())
    return q, nq, matched, generic, pool, ok, (lambda e: _chan_of(e, pool) is not None), open_


def _start_searches(q, nq, matched, generic, ok, kids=lambda e: True, open_=False):
    """Starts every YouTube search for q at once. Returns (done, results, stored): `done` is a
    queue that gets each search's key as it returns and None at the very end, results maps
    key -> entries, and `stored` is set once the ranked list is in the cache.

    The searches: for a named show, "<ask> <show>" (or the show's hint, e.g.
    Bluey "minisode", whose plain results are hour-long compilations) and the same words through
    YouTube's "4-20 minutes" filter, because a plain search for some shows returns only long
    compilations (Blippi: 21 minutes to 3 hours, nothing under video_max_minutes). For anything
    else, "<ask> for kids" and "<ask> <show>" for two general channels. The channels' own search
    tabs are gone (every one answered "This channel does not have a search tab" after 2-3 s),
    so they are no longer asked. A search with nothing playable on its first page reads the
    second. ok() decides what may play, whatever the search returns. Open search:
    one more search for the plain ask ("open"), and it and "general" run with YouTube's
    Restricted Mode, since their results may come from any channel. The stored list has the
    kids channels' results first."""
    done, results, errs, stored = queue.Queue(), {}, [], threading.Event()
    jobs = []
    for i, c in enumerate(matched):
        jobs.append((f"m{i}", "%s %s" % (q, c["hint"] or c["name"]), None, 20, False))
        jobs.append((f"s{i}", f"{q} {c['name']}", _IT_SHORT, 30, False))
    if not matched:
        for i, c in enumerate(generic):
            jobs.append((f"g{i}", "%s %s" % (q, c["name"]), None, 20, False))
        jobs.append(("general", f"{q} for kids", None, 15, open_))
    if open_:
        jobs.append(("open", q, None, 20, True))

    def run(key, text, params, n, safe=False):
        try:
            results[key] = _yt_search(text, params, n, more=lambda ents: not any(ok(e) for e in ents), safe=safe)
        except Exception as e:
            errs.append(key)
            print(f"[MEDIA] video search {key} err: {str(e)[:80]}", flush=True)
        done.put(key)

    def ranked(order):
        kid, rest, seen = [], [], set()
        # the kids channels' results first; then other channels', the plain search's before the rest
        for k in order:
            for e in results.get(k) or []:
                if e.get("id") and e["id"] not in seen and ok(e) and kids(e):
                    seen.add(e["id"])
                    kid.append(e)
        for k in sorted(order, key=lambda k: {"open": 0, "general": 1}.get(k, 2)):
            for e in results.get(k) or []:
                if e.get("id") and e["id"] not in seen and ok(e):
                    seen.add(e["id"])
                    rest.append(e)
        return kid + rest

    def collect():
        threads = [threading.Thread(target=run, args=j, daemon=True) for j in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(25)
        order = [j[0] for j in jobs]
        best = ranked(order)
        if not best and matched:  # nothing from the show's own searches: one wider try
            run("general", f"{q} for kids", None, 15, open_)
            best = ranked(order + ["general"])
        # an empty answer only replaces a stored list when every search really answered
        if best or not errs:
            now = time.time()

            def put(d):
                old = d["q"].get(nq) or {}
                d["q"][nq] = dict(old, t=now, c=[_slim(e) for e in best[:10]])
            _vc_update(put)
        stored.set()
        done.put(None)

    threading.Thread(target=collect, daemon=True).start()
    return done, results, stored


def _video_candidates(query, cfg, cancelled=lambda: False, use_cache=True):
    """Yields (entry, source) for each allowlisted, short, non-live video for query, best first:
    the cached list for this ask when there is one, then a live search, whose results are
    yielded as each search returns. Videos that played lately come after the others.
    Lazy: nothing is searched if the caller is happy with a cached candidate."""
    q, nq, matched, generic, pool, ok, kids, open_ = _video_plan(query, cfg)
    seen = set()
    ent = _vc()["q"].get(nq) if use_cache else None
    if ent and time.time() - ent.get("t", 0) < VID_USE:
        cl = [e for e in _cached_list(ent) if e.get("id") and ok(e)]
        for e in [e for e in cl if kids(e)] + [e for e in cl if not kids(e)]:   # kids channels first
            if e["id"] not in seen:
                seen.add(e["id"])
                yield e, "cache"
    if cancelled():
        return
    done, results, _stored = _start_searches(q, nq, matched, generic, ok, kids, open_)
    deadline = time.monotonic() + 18
    played, later = _played(), []
    # results from other channels wait until the kids channels' own searches are in,
    # and play only when those found nothing for this ask.
    waiting = {f"{p}{i}" for p, cs in (("m", matched), ("s", matched), ("g", generic)) for i in range(len(cs))}
    if open_:
        waiting.add("open")     # the plain search is the best source for another channel's video
    src = lambda x: {"open": 0, "general": 1}.get(x[1], 2)
    held, kid_found = [], False
    while True:
        try:
            k = done.get(timeout=max(0.05, deadline - time.monotonic()))
        except queue.Empty:
            break
        if k is None or cancelled():
            break
        waiting.discard(k)
        for e in list(results.get(k) or []):
            if e.get("id") and e["id"] not in seen and ok(e):
                seen.add(e["id"])
                if not kids(e):
                    held.append((e, k))
                elif e["id"] in played:
                    kid_found = True
                    later.append((e, k))    # seen lately: only if nothing else turns up
                else:
                    kid_found = True
                    yield e, k
        if held and not waiting and not kid_found:
            keep = []
            for e, k2 in sorted(held, key=src):
                if e["id"] in played:
                    keep.append((e, k2))
                elif cancelled():
                    return
                else:
                    yield e, k2
            held = keep
    for e, k in sorted(later, key=lambda x: played[x[0]["id"]]):
        if cancelled():
            return
        yield e, k
    held.sort(key=src)
    for e, k in [x for x in held if x[0]["id"] not in played] + \
            sorted((x for x in held if x[0]["id"] in played), key=lambda x: played[x[0]["id"]]):
        if cancelled():
            return
        yield e, k


def search_video(query, cfg, cancelled=lambda: False):
    """Find one allowlisted, short, non-live video for query. Returns entry dict or None."""
    for e, k in _video_candidates(query, cfg, cancelled):
        print(f"[MEDIA] picked {e.get('title')!r} from {k}", flush=True)
        return e
    return None


def _cached_stream(entry, cfg):
    """A stream URL the warm job (or an earlier play) resolved for this video -> (title, url,
    duration) or None. It went through resolve_video's full safety re-check when it was stored;
    here the channel, length and title are checked against today's settings, the URL must
    outlive the video, and it must still answer (0.2 s), since the URL is tied to our address."""
    s = _vc()["s"].get(entry.get("id") or "")
    if not s or not s.get("url"):
        return None
    dur = float(s.get("dur") or 0)
    if s.get("exp", 0) - time.time() < dur + VID_STREAM_SPARE:
        return None
    max_s = float(cfg.get("video_max_minutes", 15)) * 60
    if not (_open_search(cfg) or _allowed(s, load_channels(cfg))) \
            or not _entry_ok({"duration": dur, "title": s.get("title", "")}, max_s):
        return None
    try:
        req = urllib.request.Request(s["url"], headers={"User-Agent": UA, "Range": "bytes=0-1"})
        with urllib.request.urlopen(req, timeout=3) as r:
            if r.status not in (200, 206):
                return None
    except Exception as e:
        print(f"[MEDIA] cached stream for {entry.get('id')} no longer answers ({str(e)[:50]})", flush=True)
        return None
    return s.get("title") or entry.get("title") or "Video", s["url"], dur


def find_video(query, cfg, cancelled=lambda: False, budget=26.0, tries=3):
    """Search, then resolve the candidates in rank order until one is playable. No new attempt starts after `budget`
    seconds. Returns (entry, title, url, duration) or None."""
    t0 = time.monotonic()
    nq = _norm(clean_query(query) or query)
    now = time.time()

    def asked(d):  # what the child asks for is kept warm for a week
        x = d["q"].setdefault(nq, {"t": 0, "c": []})
        x["asked"], x["n"] = now, x.get("n", 0) + 1
    threading.Thread(target=_vc_update, args=(asked,), daemon=True).start()
    failed = 0
    for e, k in _video_candidates(query, cfg, cancelled):
        if cancelled():
            return None
        print(f"[MEDIA] picked {e.get('title')!r} from {k} at {time.monotonic()-t0:.1f}s", flush=True)
        try:
            got = _cached_stream(e, cfg)
            how = "stream ready"
            if not got:
                got, how = resolve_video(e, cfg), "resolved now"
            print(f"[MEDIA] {how} at {time.monotonic()-t0:.1f}s", flush=True)
            def played(d, vid=e.get("id")):     # the next ask gets another episode
                d["h"] = ([[vid, time.time()]] + [x for x in d.get("h") or [] if x and x[0] != vid])[:VID_HIST]
                for x in d["q"].values():       # the old marker is no longer used
                    x.pop("last", None)
            threading.Thread(target=_vc_update, args=(played,), daemon=True).start()
            return (e,) + tuple(got)
        except Exception as ex:
            failed += 1
            print(f"[MEDIA] {e.get('id')} would not resolve ({str(ex)[:80]}), trying the next result", flush=True)
            if failed >= tries or time.monotonic() - t0 > budget:
                break
    if not failed and not cancelled():
        print(f"[MEDIA] no matching video under {cfg.get('video_max_minutes', 15)} min for {query!r}"
              f"{'' if _open_search(cfg) else ' on the kids channels'}", flush=True)
    return None


def resolve_video(entry, cfg):
    """Resolve the stream URL and re-verify safety on the full metadata."""
    yt = _get_ytdlp()
    chans = load_channels(cfg)
    max_s = float(cfg.get("video_max_minutes", 15)) * 60
    vid = entry.get("id")
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "format": "18/best[height<=360][vcodec^=avc1][acodec!=none]/worst[vcodec!=none][acodec!=none]",
            "extractor_args": {"youtube": {"player_client": ["android"]}}}
    with yt.YoutubeDL(opts) as y:
        full = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    if not _open_search(cfg) and not _allowed(full, chans):
        raise ValueError("channel not on allowlist")
    if (full.get("age_limit") or 0) > 0 or not _entry_ok(full, max_s):
        raise ValueError("failed safety re-check")
    url = full.get("url")
    if not url:
        raise ValueError("no stream url")
    title, dur = full.get("title") or entry.get("title") or "Video", float(full.get("duration") or 0)
    m = re.search(r"[?&/]expire[=/](\d{9,11})", url)
    rec = {"t": time.time(), "exp": int(m.group(1)) if m else time.time() + 3 * 3600, "title": title, "url": url,
           "dur": dur, "channel_id": full.get("channel_id") or "", "uploader_id": full.get("uploader_id") or ""}
    _vc_update(lambda d: d["s"].__setitem__(vid, rec))  # the next ask for it starts at once
    return title, url, dur


def video_allowed_now(cfg, state):
    """Videos play at any hour. Only
    bedtime mode, which the child or a grown-up switches on, says no."""
    return not state.get("bedtime")


# -- keeping the video cache warm ---------------------------------------------------

def _video_cfg():
    """The video_* settings straight from config.json (the warm job has no assistant to ask)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")) as f:
            return {k: v for k, v in json.load(f).items() if k.startswith("video_")}
    except Exception:
        return {}


def _warm_due(cfg):
    """What the warm job would do now -> [(ask, renew the result list?, resolve a stream?)].
    Kept warm: the allowlisted shows' own names ("blippi", "bluey"...) and what the child asked for in
    the last week, each with streams for the next VID_READY videos in line."""
    now, d = time.time(), _vc()
    names = [_norm(c["name"]) for c in load_channels(cfg) if c["name"]]
    asked = sorted((k for k, v in d["q"].items() if k not in names and v.get("c") and now - v.get("asked", 0) < VID_KEEP),
                   key=lambda k: -d["q"][k].get("asked", 0))[:10]
    out = []
    for k in names + asked:
        ent = d["q"].get(k) or {}
        search = now - ent.get("t", 0) > VID_FRESH
        nxt = _cached_list(ent)[:VID_READY]
        stale = lambda e: d["s"].get(e["id"], {}).get("exp", 0) - now < VID_STREAM_RENEW
        stream = any(stale(e) for e in nxt) and now - ent.get("sfail", 0) > 3600
        if search or stream:
            out.append((k, search, stream))
    return out


def _online():
    try:
        urllib.request.urlopen(urllib.request.Request("https://www.youtube.com/generate_204", headers={"User-Agent": UA}), timeout=5).close()
        return True
    except Exception:
        return False


def warm(cfg=None, pause=3.0):
    """Renews the cached result lists and stream URLs that are due (see _warm_due). Run as
    `python3 media.py --warm`, a separate low-priority process, so the assistant never waits
    on it; one copy at a time. Every stream goes through resolve_video's full safety re-check.
    A result that will not resolve is taken off its list; nothing is changed while the network
    is down."""
    cfg = cfg if cfg is not None else _video_cfg()
    lk = open(VID_CACHE_FILE + ".warm", "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    due = _warm_due(cfg)
    if not due or not _online():
        return 0
    n = 0
    for k, search, stream in due:
        t0 = time.monotonic()
        q, nq, matched, generic, _pool, ok, kids, open_ = _video_plan(k, cfg)
        if search:
            _start_searches(q, nq, matched, generic, ok, kids, open_)[2].wait(60)
        cands = [e for e in _cached_list(_vc()["q"].get(nq)) if ok(e)]
        cands = [e for e in cands if kids(e)] + [e for e in cands if not kids(e)]
        ready, new, dead = 0, 0, []
        for e in cands:
            if ready >= VID_READY or new + len(dead) >= VID_READY + 2:
                break
            s = _vc()["s"].get(e["id"])
            if s and s.get("exp", 0) - time.time() > VID_STREAM_RENEW:
                ready += 1
                continue
            try:
                resolve_video(e, cfg)
                ready, new = ready + 1, new + 1
            except Exception as ex:
                if not _online():
                    print(f"[MEDIA] warm stopped: network down ({str(ex)[:50]})", flush=True)
                    return n
                dead.append(e["id"])
                print(f"[MEDIA] warm: {e['id']} will not play ({str(ex)[:70]}), dropped from {k!r}", flush=True)

        def note(d):
            x = d["q"].get(nq)
            if x is None:
                return
            x["c"] = [c for c in x.get("c") or [] if c.get("id") not in dead]
            if ready or not cands:
                x.pop("sfail", None)
            else:
                x["sfail"] = time.time()
        if dead or not ready:
            _vc_update(note)
        n += 1
        print(f"[MEDIA] warm {k!r}: list {'renewed' if search else 'kept'} ({len(cands)}), streams ready {ready} ({new} new), {time.monotonic()-t0:.1f}s", flush=True)
        time.sleep(pause)
    return n


# ----------------------------------------------------------------------------- player

_DRAW_SORRY = {
    "quota": "My crayons are tired! Let's draw more tomorrow.",
    "blocked": "Hmm, let's draw something happy instead! How about a puppy or a rainbow?",
}


def _draw_job(box, prompt, user_text, cfg):
    """generate with the strawberry-draw Worker; on a network failure show a photo instead."""
    import draw
    try:
        raw, cid = draw.make_picture(prompt, cfg, user_text)
        box["img"], box["src"], box["caption"] = _decode_fit(raw), "draw:" + cid, ""
    except draw.DrawError as e:
        box["sorry"] = _DRAW_SORRY.get(e.reason)
        if e.reason in ("failed", "unavailable"):
            q = clean_query(prompt)
            if q:
                box["img"], box["src"] = find_image(q, cfg=cfg)
                box["caption"] = q


def find_picture(query, cfg, user_text="", cancelled=lambda: False, on_draw=None, budget=16.0):
    """find_image, and when no photo exists anywhere, a drawing of it. Never for a name a person page was refused for, never for an allowlisted
    show (a drawn "Blippi" would be a stranger), and only while there is time left to draw.
    The drawing Worker has its own safety screen and daily limit; config image_draw_fallback
    false turns this off. Drawn fallbacks are not written to the picture cache."""
    t0 = time.monotonic()
    note = {}
    img, src = find_image(query, cfg=cfg, note=note)
    q = clean_query(query)
    if img is not None or not q or not cfg.get("image_draw_fallback", True) or note.get("rejected") or note.get("named"):
        return img, src
    if cancelled() or time.monotonic() - t0 > budget:
        return img, src
    print(f"[MEDIA] no photo for {q!r}, drawing one instead", flush=True)
    if on_draw:
        on_draw()
    try:
        import draw
        dcfg = dict(cfg, draw_timeout=min(float(cfg.get("draw_timeout", 25)), 16.0))
        raw, cid = draw.make_picture("a " + q, dcfg, user_text)
        return _decode_fit(raw), "draw:" + cid
    except Exception as e:
        print(f"[MEDIA] drawing fallback failed ({getattr(e, 'reason', '')} {str(e)[:60]})", flush=True)
        return None, None


class Media:
    def __init__(self, update_state, state, ffmpeg_bin="/data/bin/ffmpeg"):
        self.update_state = update_state
        self.state = state
        self.ffmpeg = ffmpeg_bin
        self.lock = threading.Lock()
        self.gen = 0
        self.ff_proc = None
        self.ap_proc = None
        self.video_playing = False
        self.paused = False
        self._title = ""
        self._img_n = 0
        self.audio_tap = None  # assistant.py sets this to feed the echo canceller the video sound
        self._t_req = 0.0
        self._warm_proc = None
        self._warm_kick = threading.Event()
        threading.Thread(target=self._warm_loop, name="video-warm", daemon=True).start()

    def _warm_loop(self):
        """while the clock sits idle, run `media.py --warm` (a separate niced process)
        whenever a cached result list or stream URL is due, from an hour before videos are
        allowed until the cutoff. From 20 s after a video it looks again every 20 s until the clock is
        idle, so the next episodes are ready soon. Config video_prewarm false turns
        it off."""
        time.sleep(90)
        try:
            # The first use of yt-dlp after a restart costs 8 s of imports: pay it now, not
            # while the child waits for the first video or thumbnail.
            if _video_cfg().get("video_prewarm", True):
                _get_ytdlp().YoutubeDL({"quiet": True, "no_warnings": True}).close()
        except Exception as e:
            print(f"[MEDIA] yt-dlp preload err: {str(e)[:80]}", flush=True)
        soon = False
        while True:
            wait = 300
            try:
                p = self._warm_proc
                if p is not None and p.poll() is None:
                    wait = 30
                else:
                    cfg = _video_cfg()
                    if not (cfg.get("video_prewarm", True) and not self.state.get("bedtime")):
                        soon = False
                    elif self.state.get("mode") == "idle" and not self.active:
                        soon = False
                        if _warm_due(cfg):
                            self._warm_proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--warm"],
                                                               stdin=subprocess.DEVNULL)
                            wait = 30
                    elif soon:
                        wait = 20
            except Exception as e:
                print(f"[MEDIA] warm loop err: {str(e)[:80]}", flush=True)
            if self._warm_kick.wait(wait):
                self._warm_kick.clear()
                soon = True
                time.sleep(20)      # not at once: the child may be asking for the next one right now

    @property
    def active(self):
        return self.video_playing or self.state.get("mode") in ("image", "video")

    # -- public ---------------------------------------------------------------
    def stop(self):
        """Stop video/image now and return to the face if we own the screen."""
        with self.lock:
            was_playing = self.video_playing
            self.gen += 1
            self._kill()
            self.video_playing = False
            was_paused, self.paused = self.paused, False
        mode = self.state.get("mode")
        if mode in ("image", "video") or (was_playing and mode == "idle"):
            # another stop path (music.stop) may already have set idle; still clear our title caption
            self.update_state(mode="idle", caption="", image_path="", video_paused=False)
        elif was_paused:
            self.update_state(video_paused=False)

    def _signal(self, sig):
        for p in (self.ff_proc, self.ap_proc):
            if p and p.poll() is None:
                try:
                    os.kill(p.pid, sig)
                except Exception:
                    pass

    def pause(self):
        """freeze the video while Strawberry listens (wake word or tap). The picture
        holds its frame and the speaker goes quiet once aplay's 0.2 s buffer runs out."""
        with self.lock:
            if self.video_playing and not self.paused:
                self.paused = True
                self._signal(signal.SIGSTOP)
                # ui.py reads video_paused: it keeps the frozen frame and draws its listening glow on it
                self.update_state(video_paused=True)
                print("[MEDIA] video paused for voice", flush=True)

    def resume(self):
        """Nothing replaced the video (false wake, or a question that was only answered): play on."""
        with self.lock:
            if self.paused:
                self.paused = False
                if self.video_playing:
                    self._signal(signal.SIGCONT)
                    # the listening face took the screen; frames are only drawn in "video" mode
                    self.update_state(mode="video", caption=self._title, song_title="", video_paused=False)
                    print("[MEDIA] video resumed", flush=True)
                else:
                    self.update_state(video_paused=False)

    def handle(self, action, query, user_text, say, speak, cfg, play_music=None):
        """Run a show_image / play_video request end to end (blocks until it is on screen)."""
        query = (query or "").strip() or clean_query(user_text)
        if action == "play_video" and not wants_video(user_text):
            print(f"[MEDIA] no explicit video word in {user_text!r}; playing as music", flush=True)
            if say:
                speak(say)
            if play_music:
                play_music(query)
            return
        if action == "draw_image":
            query = re.sub(r"\s+", " ", query).strip()[:200]  # keep the whole cute description
        # Drawings screen only the LLM's cleaned-up prompt: it already kept just the safe part of their words.
        if (is_blocked(query) if action == "draw_image" else is_blocked(user_text, query)) or \
                not (query if action == "draw_image" else clean_query(query)):
            print(f"[MEDIA] refused {action} for {user_text!r} / {query!r}", flush=True)
            speak(_DRAW_SORRY["blocked"] if action == "draw_image" else
                  "Hmm, let's find something else! How about a fire truck or a puppy?")
            self.update_state(mode="idle", caption="")
            return
        if action == "play_video" and not video_allowed_now(cfg, self.state):
            speak("It's sleepy time, so no videos right now. Want me to show you a picture instead?")
            self.update_state(mode="idle", caption="")
            return

        with self.lock:
            self.gen += 1
            my_gen = self.gen
        self._t_req = time.monotonic()
        cancelled = lambda: self.gen != my_gen
        box = {"done": threading.Event()}

        def job():
            try:
                if action == "show_image":
                    def drawing():
                        box["drawing"] = True
                        if self.state.get("mode") == "thinking" and not cancelled():
                            self.update_state(caption="Drawing your picture...")
                    box["img"], box["src"] = find_picture(query, cfg, user_text, cancelled, drawing)
                elif action == "draw_image":
                    _draw_job(box, query, user_text, cfg)
                else:
                    r = find_video(query, cfg, cancelled)
                    if r and not cancelled():
                        _e, box["title"], box["url"], box["dur"] = r
            except Exception as ex:
                print(f"[MEDIA] {action} error: {str(ex)[:120]}", flush=True)
            finally:
                box["done"].set()

        t0 = time.monotonic()
        threading.Thread(target=job, daemon=True).start()
        if say:
            speak(say)
        if cancelled():
            return
        if not box["done"].is_set():
            self.update_state(mode="thinking", caption={"show_image": "Drawing your picture..." if box.get("drawing") else "Finding your picture...",
                                                        "draw_image": "Drawing your picture..."}.get(action, "Finding your video..."))
        box["done"].wait(timeout=35)
        if cancelled():
            return
        print(f"[MEDIA] {action} {query!r} ready in {time.monotonic()-t0:.1f}s", flush=True)

        if action == "draw_image":
            if box.get("img") is None:
                speak(box.get("sorry") or "Oops, my crayons slipped! Let's try again.")
                self.update_state(mode="idle", caption="")
                return
            self._show_image(box["img"], box.get("caption", ""), cfg, my_gen)
        elif action == "show_image":
            if box.get("img") is None:
                speak("Hmm, I couldn't find that picture. Let's find something else!")
                self.update_state(mode="idle", caption="")
                return
            self._show_image(box["img"], clean_query(query), cfg, my_gen)
        else:
            if not box.get("url"):
                speak("Hmm, I couldn't find that video. Let's find something else!")
                self.update_state(mode="idle", caption="")
                return
            self._start_video(box["url"], box.get("title", ""), box.get("dur", 0), cfg, my_gen)

    # -- non-voice API (companion app / HTTP) ---------------------------------
    def request(self, action, query, cfg):
        """Show a picture or start a video without speaking. Blocks ~1-15 s until it is on
        screen or refused. Same safety rules as voice (blocklist, allowlist, bedtime).

        action: "show_image" | "play_video". Returns
          {"ok": True, "title": str, "video_id": str|None}  or
          {"ok": False, "reason": "blocked" | "bedtime" | "not_found" | "cancelled"}
        """
        q = clean_query(query)
        if not q or is_blocked(query):
            return {"ok": False, "reason": "blocked"}
        if action == "play_video" and not video_allowed_now(cfg, self.state):
            return {"ok": False, "reason": "bedtime"}
        with self.lock:
            self.gen += 1
            self._kill()
            self.video_playing = False
            my_gen = self.gen
        self._t_req = time.monotonic()
        try:
            if action == "show_image":
                img, _src = find_image(q, cfg=cfg)
                if self.gen != my_gen:
                    return {"ok": False, "reason": "cancelled"}
                if img is None:
                    return {"ok": False, "reason": "not_found"}
                self._show_image(img, q, cfg, my_gen)
                return {"ok": True, "title": q, "video_id": None}
            r = find_video(q, cfg, lambda: self.gen != my_gen)
            if not r:
                return {"ok": False, "reason": "cancelled" if self.gen != my_gen else "not_found"}
            e, title, url, dur = r
            if self.gen != my_gen:
                return {"ok": False, "reason": "cancelled"}
            self._start_video(url, title, dur, cfg, my_gen)
            return {"ok": True, "title": title, "video_id": e.get("id")}
        except Exception as ex:
            print(f"[MEDIA] request {action} error: {str(ex)[:120]}", flush=True)
            return {"ok": False, "reason": "not_found"}

    # -- images ---------------------------------------------------------------
    def _show_image(self, img, caption, cfg, my_gen):
        os.makedirs(RUN_DIR, exist_ok=True)
        self._img_n += 1
        path = os.path.join(RUN_DIR, f"media_image_{self._img_n % 2}.ppm")
        img.save(path, "PPM")  # uncompressed: fastest save/load on the A35
        secs = float(cfg.get("image_seconds", 25))
        self.update_state(mode="image", image_path=path, image_caption=caption[:40],
                          image_ts=time.time(), caption="")

        def expire():
            end = time.monotonic() + secs
            while time.monotonic() < end:
                if self.gen != my_gen:
                    return
                time.sleep(0.25)
            if self.gen == my_gen and self.state.get("mode") == "image" and self.state.get("image_path") == path:
                self.update_state(mode="idle", image_path="", caption="")
        threading.Thread(target=expire, daemon=True).start()

    # -- video ----------------------------------------------------------------
    def _kill(self):
        procs = [p for p in (self.ff_proc, self.ap_proc) if p]
        for p in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:
                    pass
        self.ff_proc = self.ap_proc = None
        if procs:
            # Reap off-thread so stop() stays instant and no zombie ffmpeg/aplay is left behind.
            def _reap():
                for p in procs:
                    try:
                        p.wait(timeout=5)
                    except Exception:
                        pass
            threading.Thread(target=_reap, daemon=True).start()

    def _start_video(self, url, title, dur, cfg, my_gen):
        max_s = int(float(cfg.get("video_max_minutes", 15)) * 60)
        vf = (f"fps={VIDEO_FPS},scale={SCREEN_W}:{SCREEN_H}:force_original_aspect_ratio=decrease:flags=fast_bilinear,"
              f"pad={SCREEN_W}:{SCREEN_H}:(ow-iw)/2:(oh-ih)/2:color=black,transpose=1,format=rgba")
        r_fd, w_fd = os.pipe()
        with self.lock:
            if self.gen != my_gen:
                os.close(r_fd)
                os.close(w_fd)
                return
            self.ff_proc = subprocess.Popen(
                [self.ffmpeg, "-loglevel", "error", "-nostdin", "-re",
                 "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "4",
                 "-i", url, "-t", str(max_s), "-sn", "-dn",
                 "-map", "0:v:0", "-vf", vf, "-f", "rawvideo", f"pipe:{w_fd}",
                 "-map", "0:a:0", "-f", "s16le", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=(w_fd,))
            os.close(w_fd)
            ap_cmd = ["aplay", "-q", "--buffer-time=200000", "-r", "48000", "-f", "S16_LE", "-c", "2", "-t", "raw", "-"]
            if self.audio_tap is None:
                self.ap_proc = subprocess.Popen(ap_cmd, stdin=self.ff_proc.stdout, stderr=subprocess.DEVNULL)
                self.ff_proc.stdout.close()
            else:
                # copy ffmpeg -> aplay by hand so the echo canceller sees what the speaker gets
                self.ap_proc = subprocess.Popen(ap_cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                threading.Thread(target=self._audio_pump, args=(self.ff_proc.stdout, self.ap_proc, self.audio_tap),
                                 name="video-audio", daemon=True).start()
            self.video_playing = True
            self.paused = False
            self._title = title[:60]
        print(f"[MEDIA] playing video {title!r} ({dur:.0f}s)", flush=True)
        self.update_state(mode="video", caption=title[:60], song_title="")
        threading.Thread(target=self._frame_pump, args=(r_fd, my_gen), daemon=True).start()

    @staticmethod
    def _audio_pump(src, ap, tap):
        """ffmpeg audio -> aplay, 100 ms at a time, each block also handed to `tap`. A paused video
        (SIGSTOP on both) just blocks here. Ends when either side goes away."""
        try:
            fd_in, fd_out = src.fileno(), ap.stdin.fileno()
            while True:
                b = os.read(fd_in, 19200)
                if not b:
                    break
                mv = memoryview(b)
                while mv:
                    mv = mv[os.write(fd_out, mv):]
                try:
                    tap(b)
                except Exception:
                    pass
        except Exception:
            pass  # aplay or ffmpeg was killed: normal at stop
        finally:
            for f in (ap.stdin, src):
                try:
                    f.close()
                except Exception:
                    pass

    def _frame_pump(self, r_fd, my_gen):
        fd = mm = None
        frames = 0
        t_start = time.monotonic()
        try:
            fd = os.open(FB_DEV, os.O_RDWR)
            vinfo = bytearray(160)
            fcntl.ioctl(fd, 0x4600, vinfo)  # FBIOGET_VSCREENINFO
            vxres, vyres = struct.unpack_from("<2I", vinfo, 8)
            bpp = struct.unpack_from("<I", vinfo, 24)[0]
            if vxres != FB_W or bpp != 32:
                raise RuntimeError(f"unexpected fb {vxres}x{vyres}@{bpp}")
            mm = mmap.mmap(fd, vxres * vyres * 4, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
            struct.pack_into("<I", vinfo, 20, 0)  # yoffset 0, the same page ui.py draws to
            try:
                fcntl.ioctl(fd, 0x4606, vinfo)  # FBIOPAN_DISPLAY
            except OSError:
                pass
            src = os.fdopen(r_fd, "rb", buffering=0)
            r_fd = None
            pending = collections.deque()
            while self.gen == my_gen:
                buf = bytearray(FRAME_BYTES)
                view = memoryview(buf)
                got = 0
                while got < FRAME_BYTES:
                    n = src.readinto(view[got:])
                    if not n:
                        break
                    got += n
                if got < FRAME_BYTES:
                    break
                now = time.monotonic()
                pending.append((now + AV_DELAY, buf))
                due = None
                while pending and pending[0][0] <= now:
                    due = pending.popleft()[1]
                if due is not None and self.gen == my_gen and self.state.get("mode") == "video":
                    mm[0:FRAME_BYTES] = due
                    frames += 1
                    if frames == 1:
                        print(f"[MEDIA] first frame on screen {now-self._t_req:.1f}s after the request "
                              f"({now-t_start:.1f}s after ffmpeg started)", flush=True)
            src.close()
        except Exception as e:
            print(f"[MEDIA] frame pump error: {e}", flush=True)
        finally:
            if r_fd is not None:
                os.close(r_fd)
            if mm is not None:
                mm.close()
            if fd is not None:
                os.close(fd)
            dt = max(0.001, time.monotonic() - t_start)
            print(f"[MEDIA] video ended: {frames} frames in {dt:.1f}s ({frames/dt:.1f} fps)", flush=True)
            self._warm_kick.set()   # get the next episodes' streams ready
            with self.lock:
                if self.gen == my_gen:
                    self._kill()
                    self.video_playing = False
            if self.gen == my_gen and self.state.get("mode") == "video":
                self.update_state(mode="idle", caption="", video_paused=False)


if __name__ == "__main__":
    if "--warm" in sys.argv[1:]:
        try:
            os.nice(15)
        except Exception:
            pass
        warm()
