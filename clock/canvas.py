#!/usr/bin/env python3
"""On-device open-ended canvas renderer & zero-token toddler templates for Strawberry.

Renders bold, toddler-friendly 800x480 visuals (letters, numbers, colors, shapes, counting,
ABC, rainbow, comparisons, and arbitrary LLM-authored mini-JSON scenes) using only PIL + stdlib
at the clock's exact screen size, Strawberry palette, and font stack.

Public API:
    CANVAS_LLM_PROMPT                         # <80-token spec prompt for the LLM
    match_template(text) -> dict | None       # zero-token parser: {"spec", "say", "caption", "kind"}
    render(spec, dark=False, rotate=False)    # -> PIL.Image (800x480 RGB, or 480x800 if rotate=True)
    save_ppm(img, path) -> str                # uncompressed PPM for ui.py image mode
    render_to_ppm(spec, path, dark=False)     # render + atomic PPM write
    to_fb_bytes(img) -> bytes                 # 90-deg CW rotated RGBA bytes matching ui.py:blit_frame
"""
import json
import math
import os
import re
from PIL import Image, ImageDraw, ImageFont

# --------------------------------------------------------------------------- Constants & Palette

SCREEN_W = 800
SCREEN_H = 480
MAX_ITEMS = 96

# Same primary font path as clock/ui.py, with clean fallbacks for macOS/Linux dev runs.
FONT_PATHS_BOLD = (
    "/usr/share/fonts/inter/InterVariable.ttf",
    "/usr/share/fonts/ttf-dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/SFNSRounded.ttf",
    "/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
)
FONT_PATHS_REG = (
    "/usr/share/fonts/inter/InterVariable.ttf",
    "/usr/share/fonts/ttf-dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/SFNSRounded.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)

# Strawberry UI palette (matches clock/ui.py)
DAY_BG_TOP = (255, 244, 247)
DAY_BG_BOT = (255, 229, 212)
BERRY_RED = (242, 62, 87)
BERRY_HIGHLIGHT = (255, 122, 142)
LEAF_GREEN = (64, 192, 87)
LEAF_DARK = (43, 138, 62)
SEED_YELLOW = (255, 224, 102)
CHEEK_PINK = (255, 148, 178)
WHITE = (255, 255, 255)
INK = (45, 36, 56)

NIGHT_BG = (0, 0, 0)
NIGHT_CARD = (26, 20, 34)
NIGHT_TEXT = (182, 172, 205)

NAMED_COLORS = {
    "red": BERRY_RED,
    "strawberry": BERRY_RED,
    "berry": BERRY_RED,
    "crimson": (214, 40, 57),
    "pink": (255, 118, 165),
    "rose": CHEEK_PINK,
    "coral": (255, 107, 107),
    "orange": (255, 140, 42),
    "peach": (255, 184, 140),
    "yellow": (255, 212, 59),
    "gold": (245, 182, 35),
    "sun": (255, 204, 41),
    "green": LEAF_GREEN,
    "leaf": LEAF_DARK,
    "lime": (130, 201, 30),
    "mint": (99, 230, 190),
    "teal": (32, 185, 175),
    "cyan": (34, 184, 207),
    "sky": (116, 192, 252),
    "blue": (51, 148, 240),
    "navy": (44, 62, 128),
    "indigo": (92, 107, 192),
    "purple": (151, 104, 245),
    "violet": (132, 94, 247),
    "lavender": (196, 165, 255),
    "magenta": (230, 73, 128),
    "brown": (156, 98, 58),
    "tan": (214, 174, 128),
    "beige": (242, 224, 198),
    "cream": (255, 246, 238),
    "white": WHITE,
    "silver": (206, 212, 218),
    "gray": (134, 142, 150),
    "grey": (134, 142, 150),
    "charcoal": (66, 62, 74),
    "black": (34, 30, 42),
    "ink": INK,
    "night": (14, 12, 26),
}

CYCLE_COLORS = (
    BERRY_RED,
    (255, 140, 42),
    (245, 182, 35),
    LEAF_GREEN,
    (51, 148, 240),
    (151, 104, 245),
    (255, 118, 165),
    (32, 185, 175),
)

RAINBOW_COLORS = (
    (242, 62, 87),
    (255, 146, 43),
    (255, 212, 59),
    (64, 192, 87),
    (51, 154, 240),
    (151, 104, 245),
)

# Goes into every LLM call (assistant.py). One concrete item example, because Groq read the old
# 't: text(s,size,color)' as t=[s,size,color] and every LLM canvas rendered as circles. Keep it short.
CANVAS_LLM_PROMPT = (
    'draw_canvas: query=JSON {"bg":"cream","layout":"row|grid|split","caption":"","items":[]}. '
    'x,y,r 0..1 (omit=auto, n=count). '
    'item {"t":"text","s":"A","color":"red"}; t=text|circle|rect|rounded|triangle|star|heart|hexagon(r,fill)|'
    'line|arrow(x1,y1,x2,y2)|rainbow|icon(name/emoji).'
)

# --------------------------------------------------------------------------- Caches & Helpers

_FONT_CACHE = {}
_BG_CACHE = {}


def _load_font(size, bold=True):
    size = max(10, min(320, int(round(size))))
    key = (size, bool(bold))
    f = _FONT_CACHE.get(key)
    if f is not None:
        return f
    paths = FONT_PATHS_BOLD if bold else FONT_PATHS_REG
    for p in paths:
        if os.path.exists(p):
            try:
                f = ImageFont.truetype(p, size)
                if bold:
                    try:
                        f.set_variation_by_name("Bold")
                    except Exception:
                        try:
                            f.set_variation_by_axes([700])
                        except Exception:
                            pass
                _FONT_CACHE[key] = f
                return f
            except Exception:
                continue
    f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _fnum(v, default, lo=None, hi=None):
    try:
        x = float(v)
        if not math.isfinite(x):
            return default
    except (TypeError, ValueError):
        return default
    if lo is not None:
        x = max(lo, x)
    if hi is not None:
        x = min(hi, x)
    return x


def _inum(v, default, lo=None, hi=None):
    fx = _fnum(v, default, lo, hi)
    if fx is None:
        return None
    x = int(round(fx))
    if lo is not None:
        x = max(lo, x)
    if hi is not None:
        x = min(hi, x)
    return x


def _clamp_byte(v):
    return max(0, min(255, int(round(v))))


def _luma(rgb):
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _mix_rgb(a, b, t):
    t = max(0.0, min(1.0, float(t)))
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


def _night_color(rgb, is_bg=False):
    """Adapt a day RGB color into a gentle, low-glare night palette color."""
    if is_bg:
        # Very dark tint preserving color identity for color swatches at night
        return (int(rgb[0] * 0.20), int(rgb[1] * 0.20), int(rgb[2] * 0.20))
    lum = _luma(rgb)
    if lum < 65:
        # Dark ink/black becomes legible soft lavender-gray on black night bg
        return NIGHT_TEXT
    # Bright near-white/cream surfaces (cards, paper) become cozy dark plum cards in night mode
    if lum > 235 and (max(rgb) - min(rgb)) < 25:
        return NIGHT_CARD
    # Softly dim saturated colors to ~46% so night screens stay warm and glare-free
    return (
        _clamp_byte(rgb[0] * 0.46 + 10),
        _clamp_byte(rgb[1] * 0.46 + 8),
        _clamp_byte(rgb[2] * 0.46 + 12),
    )


def parse_color(val, default=BERRY_RED, dark=False, is_bg=False):
    if val is None:
        rgb = default
    elif isinstance(val, (list, tuple)) and len(val) >= 3:
        rgb = (
            _clamp_byte(_fnum(val[0], default[0], 0, 255)),
            _clamp_byte(_fnum(val[1], default[1], 0, 255)),
            _clamp_byte(_fnum(val[2], default[2], 0, 255)),
        )
    elif isinstance(val, str):
        s = val.strip().lower()
        if s in NAMED_COLORS:
            rgb = NAMED_COLORS[s]
        elif s.startswith("#"):
            hx = s[1:]
            try:
                if len(hx) == 3:
                    rgb = tuple(int(c * 2, 16) for c in hx)
                elif len(hx) >= 6:
                    rgb = (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
                else:
                    rgb = default
            except ValueError:
                rgb = default
        else:
            # Handle "light blue", "dark green", etc.
            parts = s.split()
            base = NAMED_COLORS.get(parts[-1]) if parts else None
            if base is not None:
                if "light" in parts or "pale" in parts or "pastel" in parts:
                    rgb = _mix_rgb(base, WHITE, 0.45)
                elif "dark" in parts or "deep" in parts:
                    rgb = _mix_rgb(base, INK, 0.38)
                else:
                    rgb = base
            else:
                rgb = default
    else:
        rgb = default
    return _night_color(rgb, is_bg=is_bg) if dark else rgb


def _contrast_ink(bg_rgb, dark=False):
    if dark:
        return (225, 220, 240)
    return INK if _luma(bg_rgb) > 152 else WHITE


def _build_bg(bg_val, dark=False):
    """Build or fetch a cached 800x480 RGB background."""
    if dark and (bg_val is None or str(bg_val).strip().lower() in ("", "default", "strawberry", "cream", "#fff", "#ffffff")):
        key = ("night_default", True)
        if key not in _BG_CACHE:
            _BG_CACHE[key] = Image.new("RGB", (SCREEN_W, SCREEN_H), NIGHT_BG)
        return _BG_CACHE[key].copy(), NIGHT_BG

    s = str(bg_val).strip().lower() if isinstance(bg_val, str) else ""
    if bg_val is None or s in ("", "default", "strawberry"):
        key = ("strawberry_grad", dark)
        if key not in _BG_CACHE:
            img = Image.new("RGB", (SCREEN_W, SCREEN_H))
            d = ImageDraw.Draw(img)
            top = _night_color(DAY_BG_TOP, is_bg=True) if dark else DAY_BG_TOP
            bot = _night_color(DAY_BG_BOT, is_bg=True) if dark else DAY_BG_BOT
            for y in range(0, SCREEN_H, 4):
                c = _mix_rgb(top, bot, y / float(SCREEN_H))
                d.rectangle((0, y, SCREEN_W, y + 4), fill=c)
            _BG_CACHE[key] = img
        return _BG_CACHE[key].copy(), (NIGHT_BG if dark else DAY_BG_TOP)

    if s == "sky":
        key = ("sky_grad", dark)
        if key not in _BG_CACHE:
            img = Image.new("RGB", (SCREEN_W, SCREEN_H))
            d = ImageDraw.Draw(img)
            top = (10, 22, 42) if dark else (150, 218, 255)
            bot = (18, 34, 58) if dark else (228, 246, 255)
            for y in range(0, SCREEN_H, 4):
                d.rectangle((0, y, SCREEN_W, y + 4), fill=_mix_rgb(top, bot, y / float(SCREEN_H)))
            _BG_CACHE[key] = img
        return _BG_CACHE[key].copy(), ((12, 26, 48) if dark else (190, 232, 255))

    if s == "space":
        key = ("space", dark)
        if key not in _BG_CACHE:
            img = Image.new("RGB", (SCREEN_W, SCREEN_H), (12, 14, 34))
            d = ImageDraw.Draw(img)
            for sx, sy, sr in ((70, 55, 3), (185, 92, 2), (340, 44, 3), (520, 76, 2),
                               (660, 58, 3), (735, 140, 2), (95, 340, 2), (690, 355, 3),
                               (240, 390, 2), (480, 385, 2), (610, 220, 2), (130, 195, 3)):
                col = (140, 138, 175) if dark else (245, 240, 215)
                d.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=col)
            _BG_CACHE[key] = img
        return _BG_CACHE[key].copy(), (12, 14, 34)

    rgb = parse_color(bg_val, default=DAY_BG_TOP, dark=dark, is_bg=True)
    return Image.new("RGB", (SCREEN_W, SCREEN_H), rgb), rgb


def _coord_x(v, default, w=SCREEN_W):
    x = _fnum(v, default)
    if x > 1.5:
        return max(-w * 0.2, min(w * 1.2, x))
    return max(-0.2, min(1.2, x)) * w


def _coord_y(v, default, h=SCREEN_H):
    y = _fnum(v, default)
    if y > 1.5:
        return max(-h * 0.2, min(h * 1.2, y))
    return max(-0.2, min(1.2, y)) * h


def _size_px(v, default, ref=SCREEN_H):
    s = _fnum(v, default)
    if s <= 0:
        return max(4.0, default * ref)
    if s > 2.0:
        return max(4.0, min(ref * 1.5, s))
    return max(4.0, min(ref * 1.5, s * ref))


# --------------------------------------------------------------------------- Vector Primitives

def _star_pts(cx, cy, r_out, r_in=None, points=5, rot_deg=0.0):
    points = max(3, min(12, int(points)))
    if r_in is None:
        r_in = r_out * 0.45
    pts = []
    start = math.radians(-90.0 + rot_deg)
    step = math.pi / points
    for i in range(points * 2):
        rad = r_out if i % 2 == 0 else r_in
        ang = start + i * step
        pts.append((cx + math.cos(ang) * rad, cy + math.sin(ang) * rad))
    return pts


def _reg_poly_pts(cx, cy, r, sides, rot_deg=0.0):
    sides = max(3, min(16, int(sides)))
    pts = []
    start = math.radians(-90.0 + rot_deg)
    for i in range(sides):
        ang = start + 2.0 * math.pi * i / sides
        pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
    return pts


def _draw_heart(draw, cx, cy, r, fill, stroke=None, sw=0):
    # Smooth parametric heart polygon for clean stroke + fill at any scale
    pts = []
    for i in range(40):
        t = 2.0 * math.pi * i / 40.0
        hx = 16.0 * (math.sin(t) ** 3)
        hy = -(13.0 * math.cos(t) - 5.0 * math.cos(2 * t) - 2.0 * math.cos(3 * t) - math.cos(4 * t))
        pts.append((cx + hx * r / 17.5, cy + hy * r / 16.5))
    draw.polygon(pts, fill=fill)
    if stroke and sw > 0:
        draw.line(pts + [pts[0]], fill=stroke, width=max(1, int(sw)), joint="curve")


def _draw_rainbow_arc(draw, cx, cy, r, dark=False):
    bands = RAINBOW_COLORS
    if dark:
        bands = tuple(_night_color(c) for c in bands)
    band_w = max(8, int(r * 0.115))
    for i, col in enumerate(bands):
        ri = r - i * band_w
        if ri <= band_w:
            break
        draw.arc(
            (cx - ri, cy - ri, cx + ri, cy + ri),
            180, 360, fill=col, width=band_w + 2,
        )
    # Fluffy clouds at both ends
    cloud_col = (145, 145, 165) if dark else WHITE
    cr = r * 0.20
    for side in (-1, 1):
        bx = cx + side * (r * 0.72)
        by = cy + cr * 0.05
        for dx, dy, rad in ((-0.75, 0.12, 0.65), (0.0, -0.18, 0.85), (0.75, 0.12, 0.65), (0.0, 0.22, 0.75)):
            draw.ellipse(
                (bx + dx * cr - rad * cr, by + dy * cr - rad * cr,
                 bx + dx * cr + rad * cr, by + dy * cr + rad * cr),
                fill=cloud_col,
            )


def _draw_arrow(draw, x1, y1, x2, y2, color, sw=8):
    sw = max(2, min(40, int(sw)))
    dx, dy = x2 - x1, y2 - y1
    ln = math.hypot(dx, dy)
    if ln < 2:
        return
    ux, uy = dx / ln, dy / ln
    head = max(sw * 2.4, min(ln * 0.4, sw * 3.8))
    bx, by = x2 - ux * head * 0.75, y2 - uy * head * 0.75
    draw.line((x1, y1, bx, by), fill=color, width=sw)
    px, py = -uy * head * 0.62, ux * head * 0.62
    draw.polygon([(x2, y2), (bx + px, by + py), (bx - px, by - py)], fill=color)


# --------------------------------------------------------------------------- Crisp Vector Icons

EMOJI_TO_ICON = {
    "🍎": "apple", "🍏": "apple", "🍓": "strawberry", "🍌": "banana", "🍊": "orange",
    "🍇": "grapes", "🍉": "watermelon", "🧁": "cupcake", "🍕": "pizza", "🍦": "icecream",
    "☀️": "sun", "☀": "sun", "🌞": "sun", "🌙": "moon", "🌛": "moon", "☁️": "cloud", "☁": "cloud",
    "🌧️": "rain", "🌈": "rainbow", "❄️": "snowflake", "❄": "snowflake", "☂️": "umbrella", "☔": "umbrella",
    "🌸": "flower", "🌼": "flower", "🌺": "flower", "🌳": "tree", "🌲": "tree", "🍃": "leaf", "🍂": "leaf",
    "🏠": "house", "🏡": "house", "🚗": "car", "🚙": "car", "🚌": "bus", "🚚": "truck", "🚒": "truck",
    "🚀": "rocket", "⛵": "boat", "⚽": "ball", "🏀": "ball", "🎈": "balloon", "🪁": "kite",
    "🐱": "cat", "🐶": "dog", "🐟": "fish", "🐠": "fish", "🦆": "duck", "🦋": "butterfly",
    "🐝": "bee", "🐋": "whale", "🦓": "zebra", "👑": "crown", "⭐": "star", "🌟": "star",
    "❤️": "heart", "❤": "heart", "😊": "smile", "😀": "smile", "🔥": "fire", "📚": "book",
    "🎵": "music", "🎶": "music", "🥚": "egg", "🎃": "pumpkin",

    "🐮": "cow", "🐄": "cow", "🐷": "pig", "🐖": "pig", "🦁": "lion", "🐘": "elephant", "🐦": "bird",
    "🐤": "bird", "🚂": "train", "🚆": "train", "✈️": "plane", "✈": "plane", "🚐": "van", "🪼": "jellyfish",
    "🪺": "nest", "🪀": "yoyo", "🥕": "carrot", "🍪": "cookie", "🧀": "cheese", "🍞": "bread", "🥛": "milk",
    "⚡": "lightning", "⛈️": "storm", "⛈": "storm", "🌬️": "wind", "💨": "wind", "⛄": "snowman", "☃️": "snowman",
    "😢": "sad", "😠": "angry", "😡": "angry", "😴": "sleepy", "😮": "surprised", "😲": "surprised",
    "happy": "smile", "airplane": "plane", "aeroplane": "plane", "yo-yo": "yoyo", "mad": "angry",
    "tired": "sleepy", "kitty": "cat", "puppy": "dog",
}


FACE_ICONS = frozenset(("sad", "angry", "sleepy", "surprised"))


def _draw_face(key, O, L, draw, cx, cy, r, col, ink, wcol, color):
    """feelings faces, drawn like the 'smile' icon so the set matches."""
    base = col("coral" if key == "angry" else "yellow", color)
    O(-0.76, -0.76, 0.76, 0.76, base)
    if key == "sleepy":
        for s in (-1, 1):
            draw.arc((cx + (s * 0.28 - 0.14) * r, cy - r * 0.30, cx + (s * 0.28 + 0.14) * r, cy - r * 0.04),
                     0, 180, fill=ink, width=max(3, int(r * 0.07)))
        O(-0.10, 0.22, 0.10, 0.44, ink)
        zc = col("blue")
        for zx, zy, zs in ((0.56, -0.70, 0.18), (0.80, -0.96, 0.13)):
            L([(zx, zy), (zx + zs, zy), (zx, zy + zs), (zx + zs, zy + zs)], zc, w=0.06)
        return
    if key == "surprised":
        for s in (-1, 1):
            O(s * 0.28 - 0.15, -0.38, s * 0.28 + 0.15, -0.04, wcol, ink, max(2, int(r * 0.04)))
            O(s * 0.28 - 0.07, -0.26, s * 0.28 + 0.07, -0.10, ink)
            L([(s * 0.40, -0.54), (s * 0.18, -0.58)], ink, w=0.06)
        O(-0.16, 0.14, 0.16, 0.54, ink)
        return
    for s in (-1, 1):
        O(s * 0.28 - 0.10, -0.24, s * 0.28 + 0.10, -0.04, ink)
    if key == "sad":
        L([(-0.42, -0.34), (-0.16, -0.44)], ink, w=0.06)
        L([(0.42, -0.34), (0.16, -0.44)], ink, w=0.06)
        draw.arc((cx - r * 0.36, cy + r * 0.22, cx + r * 0.36, cy + r * 0.62), 200, 340, fill=ink, width=max(3, int(r * 0.09)))
        O(0.30, 0.04, 0.44, 0.30, col("sky"))
        return
    # angry: brows slant down toward the nose, flat frown
    L([(-0.46, -0.46), (-0.12, -0.28)], ink, w=0.10)
    L([(0.46, -0.46), (0.12, -0.28)], ink, w=0.10)
    draw.arc((cx - r * 0.32, cy + r * 0.26, cx + r * 0.32, cy + r * 0.56), 200, 340, fill=ink, width=max(3, int(r * 0.09)))


def _draw_icon(draw, name, cx, cy, r, color=None, dark=False, bg_rgb=None):
    """Draw a bright, recognizable kid-friendly vector icon centered at (cx, cy) with radius r."""
    raw = (name or "").strip()
    key = EMOJI_TO_ICON.get(raw, raw.lower().replace(" ", "").replace("-", "").replace("_", ""))

    def col(c_name, override=None):
        return parse_color(override or c_name, dark=dark)

    ink = NIGHT_TEXT if dark else INK
    wcol = (180, 178, 198) if dark else WHITE
    feat = (40, 34, 52) if dark else INK  # features on pale bodies (cow, snowman, zebra) stay visible at night

    # Short helpers in units of r around (cx, cy), used by the icons
    def O(x0, y0, x1, y1, fill, outline=None, width=1):
        draw.ellipse((cx + x0 * r, cy + y0 * r, cx + x1 * r, cy + y1 * r), fill=fill, outline=outline, width=width)

    def P(pts, fill):
        draw.polygon([(cx + x * r, cy + y * r) for x, y in pts], fill=fill)

    def RR(x0, y0, x1, y1, fill, rad=0.08, outline=None, width=1):
        draw.rounded_rectangle((cx + x0 * r, cy + y0 * r, cx + x1 * r, cy + y1 * r),
                               radius=max(2, int(r * rad)), fill=fill, outline=outline, width=width)

    def L(pts, fill, w=0.08):
        draw.line([(cx + x * r, cy + y * r) for x, y in pts], fill=fill, width=max(2, int(r * w)), joint="curve")

    def wheels(xs, y0=0.24, y1=0.72):
        rad = (y1 - y0) / 2
        for wx in xs:
            O(wx - rad, y0, wx + rad, y1, ink)
            O(wx - rad * 0.42, y0 + rad * 0.58, wx + rad * 0.42, y1 - rad * 0.58, col("silver"))

    if key in FACE_ICONS:
        _draw_face(key, O, L, draw, cx, cy, r, col, ink, wcol, color)
        return

    if key == "star":
        draw.polygon(_star_pts(cx, cy, r), fill=col("gold", color), outline=ink)
        return
    if key == "heart":
        _draw_heart(draw, cx, cy, r * 0.95, col("red", color), stroke=ink, sw=max(2, r * 0.04))
        return
    if key == "rainbow":
        _draw_rainbow_arc(draw, cx, cy + r * 0.35, r * 0.95, dark=dark)
        return
    if key == "strawberry":
        red = col("red", color)
        grn = col("green")
        yel = col("yellow")
        draw.ellipse((cx - r * 0.72, cy - r * 0.56, cx + r * 0.72, cy + r * 0.58), fill=red)
        draw.ellipse((cx - r * 0.50, cy - r * 0.06, cx + r * 0.50, cy + r * 0.85), fill=red)
        for sx, sy in ((-0.38, 0.08), (0.38, 0.08), (-0.22, 0.44), (0.22, 0.44), (0.0, 0.62), (0.0, 0.22)):
            px, py = cx + sx * r, cy + sy * r
            draw.ellipse((px - r * 0.05, py - r * 0.07, px + r * 0.05, py + r * 0.07), fill=yel)
        for poly in (
            [(cx, cy - r * 0.48), (cx - r * 0.55, cy - r * 0.68), (cx - r * 0.20, cy - r * 0.34)],
            [(cx, cy - r * 0.48), (cx + r * 0.55, cy - r * 0.68), (cx + r * 0.20, cy - r * 0.34)],
            [(cx, cy - r * 0.52), (cx - r * 0.24, cy - r * 0.85), (cx + r * 0.24, cy - r * 0.85)],
        ):
            draw.polygon(poly, fill=grn)
        draw.line((cx, cy - r * 0.65, cx, cy - r * 0.92), fill=col("leaf"), width=max(3, int(r * 0.1)))
        return
    if key == "apple":
        red = col("red", color)
        draw.ellipse((cx - r * 0.76, cy - r * 0.52, cx + r * 0.16, cy + r * 0.76), fill=red)
        draw.ellipse((cx - r * 0.16, cy - r * 0.52, cx + r * 0.76, cy + r * 0.76), fill=red)
        draw.ellipse((cx - r * 0.52, cy - r * 0.30, cx - r * 0.26, cy + r * 0.08), fill=col("coral"))
        draw.line((cx, cy - r * 0.42, cx + r * 0.08, cy - r * 0.84), fill=col("brown"), width=max(3, int(r * 0.10)))
        draw.ellipse((cx + r * 0.08, cy - r * 0.84, cx + r * 0.52, cy - r * 0.54), fill=col("green"))
        return
    if key == "sun":
        sun_c = col("yellow", color)
        ray_c = col("orange")
        for i in range(12):
            ang = 2 * math.pi * i / 12.0
            draw.line(
                (cx + math.cos(ang) * r * 0.64, cy + math.sin(ang) * r * 0.64,
                 cx + math.cos(ang) * r * 0.96, cy + math.sin(ang) * r * 0.96),
                fill=ray_c, width=max(3, int(r * 0.10)),
            )
        draw.ellipse((cx - r * 0.56, cy - r * 0.56, cx + r * 0.56, cy + r * 0.56), fill=sun_c)
        # Cute smile
        draw.ellipse((cx - r * 0.22, cy - r * 0.16, cx - r * 0.10, cy - r * 0.04), fill=ink)
        draw.ellipse((cx + r * 0.10, cy - r * 0.16, cx + r * 0.22, cy - r * 0.04), fill=ink)
        draw.arc((cx - r * 0.22, cy - r * 0.02, cx + r * 0.22, cy + r * 0.28), 15, 165, fill=ink, width=max(2, int(r * 0.06)))
        return
    if key == "moon":
        mcol = col("yellow", color)
        draw.ellipse((cx - r * 0.72, cy - r * 0.72, cx + r * 0.72, cy + r * 0.72), fill=mcol)
        cut = bg_rgb if bg_rgb is not None else (NIGHT_BG if dark else DAY_BG_TOP)
        draw.ellipse((cx - r * 0.22, cy - r * 0.84, cx + r * 1.05, cy + r * 0.56), fill=cut)
        return
    if key in ("cloud", "rain"):
        c_col = col("sky", color) if color else (wcol if not dark else (140, 146, 170))
        c_out = col("sky") if (not dark and not color) else None
        cy0 = cy - r * 0.15 if key == "rain" else cy
        if c_out is not None:
            for dx, dy, rad in ((-0.46, 0.12, 0.45), (0.0, -0.14, 0.57), (0.48, 0.12, 0.43), (0.0, 0.22, 0.47)):
                draw.ellipse(
                    (cx + dx * r - rad * r, cy0 + dy * r - rad * r,
                     cx + dx * r + rad * r, cy0 + dy * r + rad * r),
                    fill=c_out,
                )
        for dx, dy, rad in ((-0.46, 0.12, 0.42), (0.0, -0.14, 0.54), (0.48, 0.12, 0.40), (0.0, 0.22, 0.44)):
            draw.ellipse(
                (cx + dx * r - rad * r, cy0 + dy * r - rad * r,
                 cx + dx * r + rad * r, cy0 + dy * r + rad * r),
                fill=c_col,
            )
        if key == "rain":
            dcol = col("blue")
            for dx in (-0.42, 0.0, 0.42):
                rx = cx + dx * r
                draw.line((rx, cy0 + r * 0.58, rx - r * 0.08, cy0 + r * 0.92), fill=dcol, width=max(3, int(r * 0.09)))
        return
    if key == "flower":
        pcol = col("pink", color)
        for i in range(6):
            ang = 2 * math.pi * i / 6.0
            px, py = cx + math.cos(ang) * r * 0.46, cy + math.sin(ang) * r * 0.46
            draw.ellipse((px - r * 0.34, py - r * 0.34, px + r * 0.34, py + r * 0.34), fill=pcol)
        draw.ellipse((cx - r * 0.32, cy - r * 0.32, cx + r * 0.32, cy + r * 0.32), fill=col("yellow"))
        return
    if key == "tree":
        draw.rounded_rectangle((cx - r * 0.18, cy + r * 0.05, cx + r * 0.18, cy + r * 0.88), radius=max(2, int(r * 0.06)), fill=col("brown"))
        g = col("green", color)
        for dx, dy, rad in ((0.0, -0.34, 0.50), (-0.36, 0.02, 0.42), (0.36, 0.02, 0.42)):
            draw.ellipse((cx + dx * r - rad * r, cy + dy * r - rad * r, cx + dx * r + rad * r, cy + dy * r + rad * r), fill=g)
        return
    if key == "leaf":
        g = col("green", color)
        draw.ellipse((cx - r * 0.72, cy - r * 0.48, cx + r * 0.72, cy + r * 0.48), fill=g)
        draw.line((cx - r * 0.85, cy + r * 0.15, cx + r * 0.60, cy - r * 0.10), fill=col("leaf"), width=max(3, int(r * 0.08)))
        return
    if key == "house":
        wall = col("cream") if not dark else (130, 122, 112)
        roof = col("red", color)
        draw.rectangle((cx - r * 0.62, cy - r * 0.08, cx + r * 0.62, cy + r * 0.78), fill=wall, outline=ink, width=max(2, int(r * 0.04)))
        draw.polygon([(cx - r * 0.78, cy - r * 0.04), (cx, cy - r * 0.82), (cx + r * 0.78, cy - r * 0.04)], fill=roof)
        draw.rounded_rectangle((cx - r * 0.16, cy + r * 0.24, cx + r * 0.16, cy + r * 0.78), radius=max(2, int(r * 0.05)), fill=col("brown"))
        draw.rectangle((cx - r * 0.48, cy + r * 0.12, cx - r * 0.24, cy + r * 0.36), fill=col("sky"))
        draw.rectangle((cx + r * 0.24, cy + r * 0.12, cx + r * 0.48, cy + r * 0.36), fill=col("sky"))
        return
    if key in ("car", "truck", "bus"):
        body = col("red" if key == "car" else ("yellow" if key == "bus" else "blue"), color)
        if key == "bus":
            draw.rounded_rectangle((cx - r * 0.86, cy - r * 0.46, cx + r * 0.86, cy + r * 0.46), radius=max(4, int(r * 0.14)), fill=body)
            for wx in (-0.58, -0.22, 0.14, 0.50):
                draw.rounded_rectangle((cx + wx * r, cy - r * 0.30, cx + (wx + 0.24) * r, cy + r * 0.04), radius=3, fill=col("sky"))
        elif key == "truck":
            draw.rounded_rectangle((cx - r * 0.84, cy - r * 0.42, cx + r * 0.18, cy + r * 0.42), radius=max(3, int(r * 0.08)), fill=body)
            draw.rounded_rectangle((cx + r * 0.14, cy - r * 0.18, cx + r * 0.82, cy + r * 0.42), radius=max(3, int(r * 0.10)), fill=col("orange"))
            draw.rectangle((cx + r * 0.32, cy - r * 0.08, cx + r * 0.70, cy + r * 0.14), fill=col("sky"))
        else:
            draw.rounded_rectangle((cx - r * 0.84, cy - r * 0.08, cx + r * 0.84, cy + r * 0.44), radius=max(4, int(r * 0.14)), fill=body)
            draw.polygon([(cx - r * 0.52, cy - r * 0.06), (cx - r * 0.32, cy - r * 0.48),
                          (cx + r * 0.32, cy - r * 0.48), (cx + r * 0.54, cy - r * 0.06)], fill=body)
            draw.polygon([(cx - r * 0.40, cy - r * 0.08), (cx - r * 0.25, cy - r * 0.38),
                          (cx + r * 0.25, cy - r * 0.38), (cx + r * 0.40, cy - r * 0.08)], fill=col("sky"))
        for wx in (-0.48, 0.48):
            draw.ellipse((cx + wx * r - r * 0.24, cy + r * 0.24, cx + wx * r + r * 0.24, cy + r * 0.72), fill=ink)
            draw.ellipse((cx + wx * r - r * 0.10, cy + r * 0.38, cx + wx * r + r * 0.10, cy + r * 0.58), fill=col("silver"))
        return
    if key == "rocket":
        # Flame
        draw.polygon([(cx - r * 0.20, cy + r * 0.48), (cx, cy + r * 0.94), (cx + r * 0.20, cy + r * 0.48)], fill=col("orange"))
        # Fins
        fin = col("red", color)
        draw.polygon([(cx - r * 0.30, cy + r * 0.18), (cx - r * 0.66, cy + r * 0.62), (cx - r * 0.26, cy + r * 0.52)], fill=fin)
        draw.polygon([(cx + r * 0.30, cy + r * 0.18), (cx + r * 0.66, cy + r * 0.62), (cx + r * 0.26, cy + r * 0.52)], fill=fin)
        # Body
        draw.ellipse((cx - r * 0.34, cy - r * 0.86, cx + r * 0.34, cy + r * 0.62), fill=wcol, outline=ink, width=max(2, int(r * 0.04)))
        draw.polygon([(cx - r * 0.26, cy - r * 0.46), (cx, cy - r * 0.92), (cx + r * 0.26, cy - r * 0.46)], fill=fin)
        draw.ellipse((cx - r * 0.16, cy - r * 0.22, cx + r * 0.16, cy + r * 0.10), fill=col("sky"), outline=ink, width=max(2, int(r * 0.04)))
        return
    if key == "ball":
        bcol = col("orange", color)
        draw.ellipse((cx - r * 0.76, cy - r * 0.76, cx + r * 0.76, cy + r * 0.76), fill=bcol)
        draw.arc((cx - r * 0.76, cy - r * 0.76, cx + r * 0.76, cy + r * 0.76), 210, 330, fill=col("yellow"), width=max(3, int(r * 0.12)))
        draw.line((cx - r * 0.74, cy, cx + r * 0.74, cy), fill=wcol, width=max(3, int(r * 0.09)))
        return
    if key == "balloon":
        bcol = col("red", color)
        draw.ellipse((cx - r * 0.56, cy - r * 0.86, cx + r * 0.56, cy + r * 0.34), fill=bcol)
        draw.ellipse((cx - r * 0.34, cy - r * 0.66, cx - r * 0.14, cy - r * 0.34), fill=wcol)
        draw.polygon([(cx - r * 0.10, cy + r * 0.32), (cx + r * 0.10, cy + r * 0.32), (cx, cy + r * 0.44)], fill=bcol)
        draw.line((cx, cy + r * 0.44, cx - r * 0.08, cy + r * 0.68, cx + r * 0.08, cy + r * 0.92), fill=ink, width=max(2, int(r * 0.05)))
        return
    if key == "cat":
        c = col("orange", color)
        draw.polygon([(cx - r * 0.58, cy - r * 0.16), (cx - r * 0.52, cy - r * 0.82), (cx - r * 0.08, cy - r * 0.46)], fill=c)
        draw.polygon([(cx + r * 0.58, cy - r * 0.16), (cx + r * 0.52, cy - r * 0.82), (cx + r * 0.08, cy - r * 0.46)], fill=c)
        draw.ellipse((cx - r * 0.64, cy - r * 0.50, cx + r * 0.64, cy + r * 0.68), fill=c)
        for s in (-1, 1):
            draw.ellipse((cx + s * r * 0.24 - r * 0.09, cy - r * 0.12, cx + s * r * 0.24 + r * 0.09, cy + r * 0.06), fill=ink)
            draw.line((cx + s * r * 0.30, cy + r * 0.18, cx + s * r * 0.78, cy + r * 0.12), fill=ink, width=max(2, int(r * 0.04)))
            draw.line((cx + s * r * 0.30, cy + r * 0.28, cx + s * r * 0.78, cy + r * 0.34), fill=ink, width=max(2, int(r * 0.04)))
        draw.polygon([(cx - r * 0.10, cy + r * 0.14), (cx + r * 0.10, cy + r * 0.14), (cx, cy + r * 0.26)], fill=col("pink"))
        return
    if key == "dog":
        c = col("brown", color)
        ear = _mix_rgb(c, INK, 0.32) if not dark else col("ink")
        draw.ellipse((cx - r * 0.84, cy - r * 0.42, cx - r * 0.34, cy + r * 0.46), fill=ear)
        draw.ellipse((cx + r * 0.34, cy - r * 0.42, cx + r * 0.84, cy + r * 0.46), fill=ear)
        draw.ellipse((cx - r * 0.62, cy - r * 0.56, cx + r * 0.62, cy + r * 0.64), fill=c)
        draw.ellipse((cx - r * 0.30, cy + r * 0.02, cx + r * 0.30, cy + r * 0.52), fill=col("tan"))
        for s in (-1, 1):
            draw.ellipse((cx + s * r * 0.24 - r * 0.09, cy - r * 0.18, cx + s * r * 0.24 + r * 0.09, cy), fill=ink)
        draw.ellipse((cx - r * 0.14, cy + r * 0.06, cx + r * 0.14, cy + r * 0.26), fill=ink)
        return
    if key == "fish":
        fcol = col("blue", color)
        draw.polygon([(cx + r * 0.35, cy), (cx + r * 0.88, cy - r * 0.46), (cx + r * 0.88, cy + r * 0.46)], fill=fcol)
        draw.ellipse((cx - r * 0.82, cy - r * 0.48, cx + r * 0.48, cy + r * 0.48), fill=fcol)
        draw.ellipse((cx - r * 0.52, cy - r * 0.22, cx - r * 0.30, cy), fill=wcol)
        draw.ellipse((cx - r * 0.47, cy - r * 0.17, cx - r * 0.35, cy - r * 0.05), fill=ink)
        return
    if key == "duck":
        ycol = col("yellow", color)
        draw.ellipse((cx - r * 0.72, cy - r * 0.06, cx + r * 0.64, cy + r * 0.72), fill=ycol)
        draw.ellipse((cx - r * 0.52, cy - r * 0.72, cx + r * 0.18, cy - r * 0.02), fill=ycol)
        draw.polygon([(cx - r * 0.48, cy - r * 0.42), (cx - r * 0.90, cy - r * 0.30), (cx - r * 0.46, cy - r * 0.20)], fill=col("orange"))
        draw.ellipse((cx - r * 0.34, cy - r * 0.52, cx - r * 0.20, cy - r * 0.38), fill=ink)
        return
    if key == "butterfly":
        w1 = col("purple", color)
        w2 = col("pink")
        for s in (-1, 1):
            draw.ellipse((cx + (0.04 if s > 0 else -0.86) * r, cy - r * 0.66, cx + (0.86 if s > 0 else -0.04) * r, cy + r * 0.06), fill=w1)
            draw.ellipse((cx + (0.04 if s > 0 else -0.70) * r, cy - r * 0.04, cx + (0.70 if s > 0 else -0.04) * r, cy + r * 0.64), fill=w2)
        draw.rounded_rectangle((cx - r * 0.11, cy - r * 0.52, cx + r * 0.11, cy + r * 0.58), radius=max(3, int(r * 0.09)), fill=ink)
        draw.line((cx - r * 0.06, cy - r * 0.50, cx - r * 0.26, cy - r * 0.80), fill=ink, width=max(2, int(r * 0.05)))
        draw.line((cx + r * 0.06, cy - r * 0.50, cx + r * 0.26, cy - r * 0.80), fill=ink, width=max(2, int(r * 0.05)))
        return
    if key == "bee":
        draw.ellipse((cx - r * 0.28, cy - r * 0.78, cx + r * 0.06, cy - r * 0.18), fill=col("sky"))
        draw.ellipse((cx - r * 0.06, cy - r * 0.78, cx + r * 0.28, cy - r * 0.18), fill=col("sky"))
        draw.ellipse((cx - r * 0.68, cy - r * 0.36, cx + r * 0.68, cy + r * 0.52), fill=col("yellow", color))
        for dx in (-0.20, 0.12):
            draw.rectangle((cx + dx * r, cy - r * 0.34, cx + (dx + 0.16) * r, cy + r * 0.50), fill=ink)
        draw.ellipse((cx - r * 0.48, cy - r * 0.12, cx - r * 0.34, cy + r * 0.02), fill=ink)
        return
    if key == "banana":
        b = col("yellow", color)
        hi = col("gold")
        # Plump tilted cartoon banana (bottom-left to top-right) so it never reads as a smile
        outer = [
            (cx - r * 0.66, cy + r * 0.44),
            (cx - r * 0.22, cy + r * 0.66),
            (cx + r * 0.24, cy + r * 0.56),
            (cx + r * 0.58, cy + r * 0.16),
            (cx + r * 0.66, cy - r * 0.36),
            (cx + r * 0.50, cy - r * 0.64),
            (cx + r * 0.36, cy - r * 0.50),
            (cx + r * 0.30, cy - r * 0.08),
            (cx + r * 0.02, cy + r * 0.26),
            (cx - r * 0.38, cy + r * 0.36),
        ]
        draw.polygon(outer, fill=b, outline=hi)
        # Brown stem at top-right tip + small dark nub at bottom-left tip
        draw.line((cx + r * 0.50, cy - r * 0.62, cx + r * 0.64, cy - r * 0.80),
                  fill=col("brown"), width=max(4, int(r * 0.12)))
        draw.ellipse((cx - r * 0.74, cy + r * 0.36, cx - r * 0.58, cy + r * 0.52), fill=col("brown"))
        return
    if key == "orange":
        draw.ellipse((cx - r * 0.72, cy - r * 0.64, cx + r * 0.72, cy + r * 0.78), fill=col("orange", color))
        draw.ellipse((cx + r * 0.02, cy - r * 0.86, cx + r * 0.46, cy - r * 0.54), fill=col("green"))
        return
    if key == "grapes":
        g = col("purple", color)
        gr = r * 0.24
        for row, xs in ((-0.36, (-0.34, 0.0, 0.34)), (0.04, (-0.22, 0.22)), (0.44, (0.0,))):
            for dx in xs:
                draw.ellipse((cx + dx * r - gr, cy + row * r - gr, cx + dx * r + gr, cy + row * r + gr), fill=g)
        draw.line((cx, cy - r * 0.60, cx, cy - r * 0.88), fill=col("green"), width=max(3, int(r * 0.09)))
        return
    if key == "watermelon":
        draw.chord((cx - r * 0.82, cy - r * 0.48, cx + r * 0.82, cy + r * 0.82), 0, 180, fill=col("green"))
        draw.chord((cx - r * 0.68, cy - r * 0.36, cx + r * 0.68, cy + r * 0.68), 0, 180, fill=col("red", color))
        for dx, dy in ((-0.32, 0.28), (0.0, 0.38), (0.32, 0.28)):
            draw.ellipse((cx + dx * r - r * 0.05, cy + dy * r - r * 0.07, cx + dx * r + r * 0.05, cy + dy * r + r * 0.07), fill=ink)
        return
    if key == "icecream":
        cone = col("tan")
        P([(-0.40, -0.02), (0.40, -0.02), (0.0, 0.94)], cone)
        lw = max(2, int(r * 0.04))
        for t in (0.25, 0.55):
            draw.line((cx - r * 0.40 * (1 - t), cy + r * (-0.02 + 0.96 * t), cx + r * 0.40 * (1 - t), cy + r * (-0.02 + 0.96 * t)), fill=col("brown"), width=lw)
        O(-0.50, -0.50, 0.50, 0.20, col("pink", color))
        O(-0.50, -0.06, -0.24, 0.18, col("pink", color))
        O(0.10, -0.04, 0.34, 0.24, col("pink", color))
        O(-0.12, -0.76, 0.12, -0.52, col("red"))
        return
    if key == "cupcake":
        draw.polygon([(cx - r * 0.48, cy + r * 0.08), (cx + r * 0.48, cy + r * 0.08),
                      (cx + r * 0.32, cy + r * 0.82), (cx - r * 0.32, cy + r * 0.82)], fill=col("tan"))
        draw.ellipse((cx - r * 0.56, cy - r * 0.52, cx + r * 0.56, cy + r * 0.26), fill=col("pink", color))
        draw.ellipse((cx - r * 0.14, cy - r * 0.72, cx + r * 0.14, cy - r * 0.44), fill=col("red"))
        return
    if key == "crown":
        c = col("gold", color)
        pts = [(cx - r * 0.76, cy + r * 0.52), (cx - r * 0.82, cy - r * 0.38), (cx - r * 0.36, cy + r * 0.04),
               (cx, cy - r * 0.62), (cx + r * 0.36, cy + r * 0.04), (cx + r * 0.82, cy - r * 0.38), (cx + r * 0.76, cy + r * 0.52)]
        draw.polygon(pts, fill=c)
        for dx, jc in ((-0.42, "red"), (0.0, "blue"), (0.42, "green")):
            draw.ellipse((cx + dx * r - r * 0.10, cy + r * 0.18, cx + dx * r + r * 0.10, cy + r * 0.38), fill=col(jc))
        return
    if key == "smile":
        draw.ellipse((cx - r * 0.76, cy - r * 0.76, cx + r * 0.76, cy + r * 0.76), fill=col("yellow", color))
        for s in (-1, 1):
            draw.ellipse((cx + s * r * 0.28 - r * 0.10, cy - r * 0.26, cx + s * r * 0.28 + r * 0.10, cy - r * 0.06), fill=ink)
        draw.arc((cx - r * 0.42, cy - r * 0.08, cx + r * 0.42, cy + r * 0.46), 15, 165, fill=ink, width=max(3, int(r * 0.09)))
        return
    if key == "umbrella":
        draw.chord((cx - r * 0.82, cy - r * 0.76, cx + r * 0.82, cy + r * 0.36), 180, 360, fill=col("purple", color))
        draw.line((cx, cy - r * 0.20, cx, cy + r * 0.68), fill=ink, width=max(3, int(r * 0.08)))
        draw.arc((cx - r * 0.26, cy + r * 0.50, cx + r * 0.04, cy + r * 0.82), 0, 180, fill=ink, width=max(3, int(r * 0.08)))
        return
    if key == "kite":
        pts = [(cx, cy - r * 0.84), (cx + r * 0.58, cy - r * 0.12), (cx, cy + r * 0.56), (cx - r * 0.58, cy - r * 0.12)]
        draw.polygon(pts, fill=col("teal", color))
        draw.line((cx, cy - r * 0.84, cx, cy + r * 0.56), fill=wcol, width=max(2, int(r * 0.05)))
        draw.line((cx - r * 0.58, cy - r * 0.12, cx + r * 0.58, cy - r * 0.12), fill=wcol, width=max(2, int(r * 0.05)))
        draw.line((cx, cy + r * 0.56, cx + r * 0.18, cy + r * 0.90), fill=ink, width=max(2, int(r * 0.05)))
        return
    if key == "snowflake":
        sc = col("sky", color)
        w = max(3, int(r * 0.09))
        for i in range(6):
            ang = math.pi * i / 3.0
            draw.line((cx, cy, cx + math.cos(ang) * r * 0.84, cy + math.sin(ang) * r * 0.84), fill=sc, width=w)
        draw.ellipse((cx - r * 0.18, cy - r * 0.18, cx + r * 0.18, cy + r * 0.18), fill=wcol)
        return
    if key == "music":
        mc = col("purple", color)
        draw.ellipse((cx - r * 0.56, cy + r * 0.22, cx - r * 0.14, cy + r * 0.62), fill=mc)
        draw.ellipse((cx + r * 0.10, cy + r * 0.06, cx + r * 0.52, cy + r * 0.46), fill=mc)
        sw = max(4, int(r * 0.11))
        draw.line((cx - r * 0.16, cy + r * 0.42, cx - r * 0.16, cy - r * 0.52), fill=mc, width=sw)
        draw.line((cx + r * 0.50, cy + r * 0.26, cx + r * 0.50, cy - r * 0.68), fill=mc, width=sw)
        draw.line((cx - r * 0.18, cy - r * 0.52, cx + r * 0.52, cy - r * 0.68), fill=mc, width=sw + 2)
        return
    if key == "book":
        draw.rounded_rectangle((cx - r * 0.76, cy - r * 0.56, cx, cy + r * 0.60), radius=6, fill=col("blue", color), outline=wcol, width=3)
        draw.rounded_rectangle((cx, cy - r * 0.56, cx + r * 0.76, cy + r * 0.60), radius=6, fill=col("blue", color), outline=wcol, width=3)
        return
    if key == "egg":
        draw.ellipse((cx - r * 0.56, cy - r * 0.78, cx + r * 0.56, cy + r * 0.78), fill=col("cream", color), outline=ink, width=max(2, int(r * 0.05)))
        return
    if key == "pumpkin":
        p = col("orange", color)
        draw.ellipse((cx - r * 0.78, cy - r * 0.46, cx + r * 0.78, cy + r * 0.72), fill=p)
        draw.rounded_rectangle((cx - r * 0.10, cy - r * 0.80, cx + r * 0.10, cy - r * 0.42), radius=3, fill=col("green"))
        return
    if key == "pizza":
        draw.polygon([(cx, cy - r * 0.80), (cx + r * 0.72, cy + r * 0.64), (cx - r * 0.72, cy + r * 0.64)], fill=col("yellow", color))
        draw.line((cx - r * 0.72, cy + r * 0.64, cx + r * 0.72, cy + r * 0.64), fill=col("tan"), width=max(6, int(r * 0.18)))
        for dx, dy in ((-0.16, 0.18), (0.18, 0.30), (0.0, -0.16)):
            draw.ellipse((cx + dx * r - r * 0.11, cy + dy * r - r * 0.11, cx + dx * r + r * 0.11, cy + dy * r + r * 0.11), fill=col("red"))
        return
    if key == "fire":
        draw.polygon([(cx, cy - r * 0.88), (cx + r * 0.58, cy + r * 0.24), (cx + r * 0.34, cy + r * 0.76),
                      (cx - r * 0.34, cy + r * 0.76), (cx - r * 0.58, cy + r * 0.24)], fill=col("orange", color))
        draw.polygon([(cx, cy - r * 0.36), (cx + r * 0.28, cy + r * 0.38), (cx, cy + r * 0.68), (cx - r * 0.28, cy + r * 0.38)], fill=col("yellow"))
        return
    if key == "whale":
        # big round body, pale belly, flukes raised high and a water spout, so it never reads as a fish
        w = col("blue", color)
        sky = col("sky")
        P([(0.40, 0.18), (0.66, -0.20), (0.80, -0.14), (0.58, 0.34)], w)
        P([(0.72, -0.16), (0.50, -0.56), (0.80, -0.34)], w)
        P([(0.72, -0.16), (0.98, -0.52), (0.88, -0.10)], w)
        O(-0.88, -0.30, 0.62, 0.64, w)
        draw.chord((cx - r * 0.82, cy - r * 0.06, cx + r * 0.52, cy + r * 0.62), 15, 165, fill=col("cream") if not dark else (120, 140, 170))
        sw = max(3, int(r * 0.08))
        for ex, ey in ((-0.44, -0.80), (-0.22, -0.90), (0.00, -0.80)):
            draw.line((cx - r * 0.22, cy - r * 0.34, cx + ex * r, cy + ey * r), fill=sky, width=sw)
            O(ex - 0.06, ey - 0.06, ex + 0.06, ey + 0.06, sky)
        O(-0.58, -0.02, -0.42, 0.14, ink)
        draw.arc((cx - r * 0.80, cy + r * 0.02, cx - r * 0.40, cy + r * 0.30), 20, 120, fill=ink, width=max(2, int(r * 0.05)))
        O(-0.12, 0.20, 0.20, 0.40, _mix_rgb(w, INK, 0.25))
        return
    if key == "boat":
        draw.polygon([(cx - r * 0.78, cy + r * 0.22), (cx + r * 0.78, cy + r * 0.22),
                      (cx + r * 0.52, cy + r * 0.72), (cx - r * 0.52, cy + r * 0.72)], fill=col("brown"))
        draw.polygon([(cx - r * 0.06, cy - r * 0.78), (cx - r * 0.06, cy + r * 0.14), (cx + r * 0.58, cy + r * 0.14)], fill=col("red", color))
        draw.line((cx - r * 0.08, cy - r * 0.82, cx - r * 0.08, cy + r * 0.22), fill=ink, width=max(3, int(r * 0.07)))
        return
    if key == "zebra":
        draw.ellipse((cx - r * 0.68, cy - r * 0.62, cx + r * 0.68, cy + r * 0.68), fill=wcol, outline=ink, width=max(3, int(r * 0.06)))
        for dy in (-0.36, -0.10, 0.16, 0.42):
            draw.line((cx - r * 0.52, cy + dy * r, cx + r * 0.52, cy + dy * r), fill=feat, width=max(4, int(r * 0.10)))
        return
    if key == "xylophone":
        for i, c in enumerate(RAINBOW_COLORS[:5]):
            bx = cx + (-0.64 + i * 0.32) * r
            bh = (0.76 - i * 0.08) * r
            draw.rounded_rectangle((bx - r * 0.12, cy - bh, bx + r * 0.12, cy + bh), radius=4, fill=_night_color(c) if dark else c)
        return
    # ---- farm and zoo animals, vehicles, foods, weather, and the J/N/V/Y letter pictures
    if key == "cow":
        wh = wcol
        P([(-0.40, -0.52), (-0.58, -0.86), (-0.26, -0.60)], col("tan"))
        P([(0.40, -0.52), (0.58, -0.86), (0.26, -0.60)], col("tan"))
        O(-0.94, -0.42, -0.44, -0.12, wh, ink, max(2, int(r * 0.04)))
        O(0.44, -0.42, 0.94, -0.12, wh, ink, max(2, int(r * 0.04)))
        O(-0.58, -0.66, 0.58, 0.60, wh, ink, max(2, int(r * 0.04)))
        O(0.06, -0.62, 0.50, -0.16, feat)
        O(-0.52, -0.10, -0.26, 0.20, feat)
        O(-0.48, 0.10, 0.48, 0.76, col("pink"))
        for s in (-1, 1):
            O(s * 0.20 - 0.08, 0.34, s * 0.20 + 0.08, 0.50, feat)
            O(s * 0.26 - 0.08, -0.32, s * 0.26 + 0.08, -0.14, feat)
        return
    if key == "pig":
        pk = col("pink", color)
        dk = _mix_rgb(pk, INK, 0.22)
        P([(-0.56, -0.30), (-0.58, -0.84), (-0.18, -0.58)], dk)
        P([(0.56, -0.30), (0.58, -0.84), (0.18, -0.58)], dk)
        O(-0.70, -0.62, 0.70, 0.66, pk)
        O(-0.30, 0.04, 0.30, 0.44, dk)
        for s in (-1, 1):
            O(s * 0.11 - 0.06, 0.16, s * 0.11 + 0.06, 0.32, ink)
            O(s * 0.30 - 0.08, -0.30, s * 0.30 + 0.08, -0.12, ink)
            O(s * 0.48 - 0.10, 0.08, s * 0.48 + 0.10, 0.24, col("coral"))
        return
    if key == "lion":
        mane = col("orange", color)
        for i in range(10):
            a = 2 * math.pi * i / 10.0
            mx, my = math.cos(a) * 0.62, math.sin(a) * 0.62
            O(mx - 0.30, my - 0.30, mx + 0.30, my + 0.30, mane)
        O(-0.70, -0.70, 0.70, 0.70, mane)
        O(-0.52, -0.52, 0.52, 0.56, col("yellow"))
        O(-0.50, -0.62, -0.26, -0.38, col("yellow"))
        O(0.26, -0.62, 0.50, -0.38, col("yellow"))
        O(-0.24, 0.10, 0.24, 0.46, col("cream") if not dark else col("tan"))
        P([(-0.12, 0.08), (0.12, 0.08), (0.0, 0.22)], col("brown"))
        for s in (-1, 1):
            O(s * 0.22 - 0.07, -0.20, s * 0.22 + 0.07, -0.04, ink)
        draw.arc((cx - r * 0.16, cy + r * 0.16, cx + r * 0.16, cy + r * 0.38), 20, 160, fill=ink, width=max(2, int(r * 0.05)))
        return
    if key == "elephant":
        g = col("gray", color)
        O(-0.96, -0.62, -0.20, 0.30, g)
        O(0.20, -0.62, 0.96, 0.30, g)
        O(-0.80, -0.46, -0.34, 0.14, col("pink"))
        O(0.34, -0.46, 0.80, 0.14, col("pink"))
        O(-0.50, -0.66, 0.50, 0.36, g)
        L([(0.0, 0.10), (0.0, 0.56), (0.10, 0.80), (0.30, 0.82)], g, w=0.24)
        P([(-0.24, 0.20), (-0.16, 0.22), (-0.30, 0.52)], wcol)
        P([(0.24, 0.20), (0.16, 0.22), (0.30, 0.52)], wcol)
        for s in (-1, 1):
            O(s * 0.22 - 0.07, -0.30, s * 0.22 + 0.07, -0.12, ink)
        return
    if key == "bird":
        b = col("red", color)
        L([(-0.50, 0.10), (-0.92, -0.10)], b, w=0.22)
        O(-0.62, -0.32, 0.46, 0.60, b)
        O(0.02, -0.66, 0.62, -0.06, b)
        O(-0.40, 0.08, 0.30, 0.56, col("peach"))
        O(-0.50, -0.14, 0.06, 0.34, _mix_rgb(b, INK, 0.25))
        P([(0.56, -0.42), (0.90, -0.32), (0.56, -0.24)], col("orange"))
        O(0.30, -0.48, 0.44, -0.34, ink)
        for lx in (-0.12, 0.12):
            L([(lx, 0.56), (lx, 0.86)], col("orange"), w=0.06)
        return
    if key == "train":
        body = col("red", color)
        RR(0.02, -0.80, 0.90, -0.60, ink, rad=0.06)
        RR(0.12, -0.64, 0.82, 0.42, body)
        RR(0.26, -0.50, 0.68, -0.16, col("sky"), rad=0.05)
        RR(-0.80, -0.22, 0.20, 0.42, col("blue"), rad=0.14)
        RR(-0.64, -0.64, -0.38, -0.20, ink, rad=0.04)
        O(-0.78, -0.98, -0.44, -0.72, col("silver"))
        O(-0.56, -0.92, -0.22, -0.66, col("silver"))
        P([(-0.80, 0.18), (-0.96, 0.62), (-0.70, 0.62)], col("gold"))
        wheels((-0.50, -0.06, 0.52), y0=0.30, y1=0.76)
        return
    if key == "plane":
        body = col("blue", color)
        dk = _mix_rgb(body, INK, 0.30)
        P([(0.10, 0.02), (-0.30, -0.70), (-0.08, -0.70), (0.42, 0.02)], dk)
        P([(-0.80, 0.0), (-0.86, -0.56), (-0.66, -0.56), (-0.46, -0.02)], body)
        RR(-0.88, -0.16, 0.70, 0.26, body, rad=0.20)
        O(0.42, -0.16, 0.94, 0.26, body)
        P([(0.62, -0.10), (0.84, -0.04), (0.86, 0.06), (0.62, 0.06)], col("sky"))
        for wx in (-0.56, -0.32, -0.08, 0.16, 0.40):
            O(wx - 0.07, -0.06, wx + 0.07, 0.08, wcol)
        P([(0.04, 0.14), (0.40, 0.14), (-0.10, 0.80), (-0.34, 0.80)], dk)
        return
    if key == "van":
        body = col("teal", color)
        RR(-0.88, -0.40, 0.66, 0.42, body, rad=0.12)
        P([(0.50, -0.40), (0.62, -0.40), (0.88, 0.04), (0.88, 0.42), (0.50, 0.42)], body)
        P([(0.60, -0.30), (0.66, -0.30), (0.82, 0.0), (0.60, 0.0)], col("sky"))
        RR(-0.76, -0.28, -0.40, 0.0, col("sky"), rad=0.04)
        RR(-0.30, -0.28, 0.10, 0.0, col("sky"), rad=0.04)
        draw.line((cx + r * 0.20, cy - r * 0.32, cx + r * 0.20, cy + r * 0.34), fill=_mix_rgb(body, INK, 0.35), width=max(2, int(r * 0.04)))
        RR(-0.88, 0.06, 0.88, 0.14, wcol, rad=0.02)
        wheels((-0.52, 0.52))
        return
    if key == "jellyfish":
        jc = col("pink", color)
        tc = col("purple")
        for i, dx in enumerate((-0.44, -0.22, 0.0, 0.22, 0.44)):
            s = 1 if i % 2 else -1
            L([(dx, -0.02), (dx + s * 0.10, 0.28), (dx - s * 0.08, 0.56), (dx + s * 0.06, 0.88)], tc, w=0.08)
        draw.chord((cx - r * 0.68, cy - r * 0.78, cx + r * 0.68, cy + r * 0.46), 180, 360, fill=jc)
        RR(-0.68, -0.20, 0.68, 0.0, jc, rad=0.08)
        O(-0.42, -0.58, -0.22, -0.40, col("lavender"))
        O(0.20, -0.66, 0.34, -0.52, col("lavender"))
        for s in (-1, 1):
            O(s * 0.20 - 0.06, -0.34, s * 0.20 + 0.06, -0.20, ink)
        draw.arc((cx - r * 0.12, cy - r * 0.26, cx + r * 0.12, cy - r * 0.06), 20, 160, fill=ink, width=max(2, int(r * 0.04)))
        return
    if key == "nest":
        egg = col("sky", color)
        eo = _mix_rgb(egg, INK, 0.35)
        ow = max(2, int(r * 0.04))
        O(-0.20, -0.62, 0.20, 0.20, egg, eo, ow)
        O(-0.56, -0.42, -0.16, 0.30, egg, eo, ow)
        O(0.16, -0.42, 0.56, 0.30, egg, eo, ow)
        br = col("brown")
        draw.chord((cx - r * 0.90, cy - r * 0.30, cx + r * 0.90, cy + r * 0.82), 0, 180, fill=br)
        RR(-0.92, 0.12, 0.92, 0.30, _mix_rgb(br, col("tan"), 0.4), rad=0.09)
        lw = max(2, int(r * 0.04))
        for y, x0, x1 in ((0.40, -0.70, 0.40), (0.54, -0.40, 0.62), (0.66, -0.50, 0.30)):
            draw.line((cx + x0 * r, cy + y * r, cx + x1 * r, cy + (y + 0.06) * r), fill=col("tan"), width=lw)
        return
    if key == "yoyo":
        yc = col("red", color)
        O(-0.62, -0.30, 0.62, 0.94, yc)
        O(-0.40, -0.08, 0.40, 0.72, col("coral"))
        O(-0.12, 0.20, 0.12, 0.44, ink)
        L([(0.0, 0.32), (0.04, -0.40), (0.10, -0.80)], ink, w=0.05)
        O(0.02, -0.96, 0.22, -0.76, None, ink, max(2, int(r * 0.05)))
        return
    if key == "carrot":
        g = col("green")
        for ang in (-0.5, 0.0, 0.5):
            L([(0.40, -0.40), (0.40 + math.sin(ang) * 0.40, -0.40 - math.cos(ang) * 0.46)], g, w=0.12)
        P([(0.18, -0.58), (0.64, -0.20), (-0.72, 0.84)], col("orange", color))
        lw = max(2, int(r * 0.04))
        for t in (0.25, 0.5, 0.72):
            x0, y0 = 0.18 + (-0.72 - 0.18) * t, -0.58 + (0.84 + 0.58) * t
            draw.line((cx + x0 * r, cy + y0 * r, cx + (x0 + 0.14) * r, cy + (y0 + 0.08) * r), fill=col("brown"), width=lw)
        return
    if key == "cookie":
        O(-0.76, -0.76, 0.76, 0.76, col("tan", color))
        O(-0.68, -0.68, 0.68, 0.68, _mix_rgb(col("tan", color), col("gold"), 0.25))
        for dx, dy in ((-0.34, -0.30), (0.20, -0.42), (0.36, 0.10), (-0.10, 0.08), (-0.38, 0.32), (0.12, 0.44)):
            O(dx - 0.09, dy - 0.08, dx + 0.09, dy + 0.08, col("brown"))
        return
    if key == "cheese":
        y = col("yellow", color)
        P([(-0.82, 0.62), (0.82, 0.62), (0.82, -0.10), (-0.82, 0.24)], y)
        P([(-0.82, 0.24), (0.82, -0.10), (0.40, -0.52)], _mix_rgb(y, WHITE, 0.35) if not dark else col("gold"))
        for dx, dy, rad in ((-0.40, 0.40, 0.11), (0.10, 0.22, 0.14), (0.50, 0.40, 0.09), (0.56, 0.10, 0.07)):
            O(dx - rad, dy - rad, dx + rad, dy + rad, col("gold"))
        return
    if key == "bread":
        crust = col("brown", color)
        O(-0.80, -0.70, -0.04, 0.02, crust)
        O(0.04, -0.70, 0.80, 0.02, crust)
        RR(-0.70, -0.36, 0.70, 0.74, crust, rad=0.10)
        O(-0.68, -0.58, -0.12, -0.06, col("beige"))
        O(0.12, -0.58, 0.68, -0.06, col("beige"))
        RR(-0.58, -0.32, 0.58, 0.62, col("beige"), rad=0.08)
        return
    if key == "milk":
        bl = col("blue", color)
        RR(-0.44, -0.40, 0.44, 0.86, wcol, rad=0.04, outline=ink, width=max(2, int(r * 0.04)))
        P([(-0.44, -0.40), (-0.22, -0.74), (0.22, -0.74), (0.44, -0.40)], wcol)
        draw.line((cx - r * 0.44, cy - r * 0.40, cx - r * 0.22, cy - r * 0.74, cx + r * 0.22, cy - r * 0.74, cx + r * 0.44, cy - r * 0.40),
                  fill=ink, width=max(2, int(r * 0.04)))
        RR(-0.24, -0.90, 0.24, -0.74, bl, rad=0.03)
        RR(-0.40, 0.0, 0.40, 0.56, bl, rad=0.04)
        P([(0.0, 0.08), (0.14, 0.30), (0.0, 0.44), (-0.14, 0.30)], wcol)
        O(-0.14, 0.18, 0.14, 0.44, wcol)
        return
    if key in ("lightning", "storm"):
        bolt = col("yellow", color)
        if key == "storm":
            cc = col("gray") if not dark else (110, 114, 136)
            for dx, dy, rad in ((-0.46, -0.20, 0.36), (0.0, -0.42, 0.46), (0.46, -0.20, 0.34), (0.0, -0.06, 0.38)):
                O(dx - rad, dy - rad, dx + rad, dy + rad, cc)
            P([(0.06, 0.10), (-0.26, 0.54), (-0.02, 0.54), (-0.16, 0.94), (0.30, 0.38), (0.06, 0.38), (0.22, 0.10)], bolt)
        else:
            P([(0.20, -0.90), (-0.48, 0.10), (-0.04, 0.10), (-0.24, 0.90), (0.50, -0.18), (0.06, -0.18), (0.30, -0.90)], bolt)
        return
    if key == "wind":
        wc = col("sky", color)
        for y, x1, rad in ((-0.44, 0.40, 0.20), (0.02, 0.62, 0.22), (0.46, 0.24, 0.18)):
            L([(-0.86, y), (x1, y)], wc, w=0.10)
            draw.arc((cx + (x1 - rad) * r, cy + (y - 2 * rad) * r, cx + (x1 + rad) * r, cy + y * r), 270, 90, fill=wc, width=max(3, int(r * 0.10)))
        return
    if key == "snowman":
        sn = wcol
        ow = max(2, int(r * 0.04))
        O(-0.58, 0.04, 0.58, 0.94, sn, ink, ow)
        O(-0.40, -0.48, 0.40, 0.24, sn, ink, ow)
        RR(-0.32, -0.98, 0.32, -0.62, (feat if not color else col(color)), rad=0.04)
        RR(-0.46, -0.66, 0.46, -0.56, (feat if not color else col(color)), rad=0.03)
        for s in (-1, 1):
            O(s * 0.14 - 0.06, -0.24, s * 0.14 + 0.06, -0.12, feat)
        P([(0.0, -0.10), (0.36, -0.02), (0.0, 0.02)], col("orange"))
        for dy in (0.30, 0.52, 0.74):
            O(-0.06, dy - 0.06, 0.06, dy + 0.06, feat)
        return
    # Graceful fallback badge for unknown icon names: bright star inside soft circle
    draw.ellipse((cx - r * 0.78, cy - r * 0.78, cx + r * 0.78, cy + r * 0.78), fill=col("teal", color))
    draw.polygon(_star_pts(cx, cy, r * 0.54), fill=col("yellow"))


# --------------------------------------------------------------------------- Spec Normalization & Layout

ITEM_TYPES = frozenset((
    "circle", "dot", "oval", "ellipse", "rect", "square", "box", "rounded", "roundrect", "pill", "card",
    "triangle", "tri", "star", "heart", "diamond", "rhombus", "pentagon", "hexagon", "octagon", "crescent",
    "polygon", "poly", "line", "arrow", "rainbow", "icon", "emoji", "pic", "picture",
    "text", "label", "letter", "word", "repeat", "grid",
))
ICON_NAMES = frozenset((
    "apple", "ball", "balloon", "banana", "bee", "boat", "book", "bus", "butterfly", "car", "cat", "cloud",
    "crown", "cupcake", "dog", "duck", "egg", "fire", "fish", "flower", "grapes", "heart", "house", "icecream",
    "kite", "leaf", "moon", "music", "orange", "pizza", "pumpkin", "rain", "rainbow", "rocket", "smile",
    "snowflake", "star", "strawberry", "sun", "tree", "truck", "umbrella", "watermelon", "whale",
    "xylophone", "zebra",

    "cow", "pig", "lion", "elephant", "bird", "train", "plane", "van", "jellyfish", "nest", "yoyo",
    "carrot", "cookie", "cheese", "bread", "milk", "lightning", "storm", "wind", "snowman",
    "sad", "angry", "sleepy", "surprised",
))
_TEXT_KEYS = ("s", "text", "label")


def _is_sizeish(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return True
    return isinstance(v, str) and re.fullmatch(r"\d+(?:\.\d+)?", v.strip()) is not None


def _is_colorish(v):
    return isinstance(v, str) and (v.strip().lower() in NAMED_COLORS or v.strip().startswith("#"))


def _coerce_item(it):
    """Repair the item shapes small LLMs actually write, returning a list of items.

    Real examples from the clock: {"t":["A",24,"black"]}, {"t":["1","2",...,"10"]},
    {"t":[{"text":"26","size":12}]}, and items with text but no type. Each used to draw a circle.
    """
    t = it.get("t") if "t" in it else it.get("type")
    base = {k: v for k, v in it.items() if k not in ("t", "type")}
    if isinstance(t, dict):
        t = [t]
    if isinstance(t, list):
        if not t:
            return [dict(base, t="star")]
        if all(isinstance(x, dict) for x in t):
            out = []
            for sub in t:
                merged = dict(base)
                merged.update(sub)
                out.extend(_coerce_item(merged))
            return out
        scalars = [x for x in t if isinstance(x, (str, int, float)) and not isinstance(x, bool)]
        # [text, size, color] / [text, color] / [text, size]
        if 2 <= len(scalars) <= 3 and isinstance(scalars[0], str) and not _is_sizeish(scalars[0]) \
                and all(_is_sizeish(x) or _is_colorish(x) for x in scalars[1:]):
            item = dict(base, t="text", s=scalars[0])
            for x in scalars[1:]:
                if _is_colorish(x):
                    item.setdefault("color", x)
                else:
                    item.setdefault("size", x)
            return [_fix_text_size(item)]
        if len(scalars) == 3 and _is_sizeish(scalars[1]) and _is_colorish(scalars[2]):
            return [_fix_text_size(dict(base, t="text", s=str(scalars[0]), size=scalars[1], color=scalars[2]))]
        return [_fix_text_size(dict(base, t="text", s=str(x))) for x in scalars]
    t = str(t or "").strip()
    tl = t.lower()
    if tl in ITEM_TYPES:
        item = dict(base, t=tl)
        return [_fix_text_size(item) if tl in ("text", "label", "letter", "word") else item]
    if t in EMOJI_TO_ICON or tl.replace(" ", "") in ICON_NAMES:
        return [dict(base, t="icon", name=t)]
    if not t:
        if any(base.get(k) is not None for k in _TEXT_KEYS):
            return [_fix_text_size(dict(base, t="text", s=next(base[k] for k in _TEXT_KEYS if base.get(k) is not None)))]
        if base.get("name") or base.get("emoji") or base.get("icon"):
            return [dict(base, t="icon")]
        return [dict(base, t="circle")]
    # Unknown word as a type: show the word rather than a random circle.
    if any(base.get(k) is not None for k in _TEXT_KEYS):
        return [_fix_text_size(dict(base, t="text"))]
    return [_fix_text_size(dict(base, t="text", s=t[:40]))]


def _fix_text_size(item):
    """LLMs write small pixel sizes (12, 24, 60); auto-fit to the cell reads better on a 7-inch screen."""
    if "s" not in item and item.get("text") is None and item.get("label") is not None:
        item["s"] = item["label"]
    sz = item.get("size")
    if _is_sizeish(sz) and 2.0 < float(sz) < 120:
        item.pop("size", None)
    return item


def _normalize_item(it):
    """Single-item view of _coerce_item (first result), used by tests and the replay script."""
    res = _coerce_item(dict(it)) if isinstance(it, dict) else [{"t": "text", "s": str(it)}]
    return res[0] if res else {"t": "star"}


def _expand_items(raw_items):
    """Flatten repeat/grid items and items with 'n' into a bounded list of concrete item dicts."""
    if isinstance(raw_items, dict):
        raw_items = [raw_items]
    if not isinstance(raw_items, list):
        return []
    fixed = []
    for it in raw_items[: MAX_ITEMS * 2]:
        if isinstance(it, dict):
            fixed.extend(_coerce_item(it) if not (it.get("t") in ("repeat", "grid") or it.get("type") in ("repeat", "grid")) else [it])
        else:
            fixed.append(it)
    raw_items = fixed
    out = []
    for it in raw_items:
        if len(out) >= MAX_ITEMS:
            break
        if isinstance(it, (int, float)) and not isinstance(it, bool):
            it = str(it)
        if isinstance(it, str):
            out.append({"t": "text", "s": it})
            continue
        if not isinstance(it, dict):
            continue
        t = str(it.get("t") or it.get("type") or "").strip().lower()
        if t == "repeat":
            n = _inum(it.get("n") or it.get("count"), 3, 1, min(60, MAX_ITEMS - len(out)))
            proto = _normalize_item(it["item"]) if isinstance(it.get("item"), dict) else {"t": "star", "color": it.get("color", "gold")}
            colors = it.get("colors") if isinstance(it.get("colors"), list) and it.get("colors") else None
            for i in range(n):
                cp = dict(proto)
                cp.pop("n", None)
                cp.pop("count", None)
                if colors:
                    cp["fill"] = colors[i % len(colors)]
                    cp["color"] = colors[i % len(colors)]
                out.append(cp)
            continue
        if t == "grid" and isinstance(it.get("items"), list):
            for sub in _expand_items(it["items"]):
                if len(out) >= MAX_ITEMS:
                    break
                out.append(sub)
            continue
        n = _inum(it.get("n") or it.get("count"), 1, 1, min(60, MAX_ITEMS - len(out)))
        if n > 1 and t not in ("line", "arrow", "polygon", "poly"):
            colors = it.get("colors") if isinstance(it.get("colors"), list) and it.get("colors") else None
            for i in range(n):
                cp = dict(it)
                cp.pop("n", None)
                cp.pop("count", None)
                cp.pop("x", None)
                cp.pop("y", None)
                if colors:
                    cp["fill"] = colors[i % len(colors)]
                    cp["color"] = colors[i % len(colors)]
                elif t not in ("icon", "emoji", "pic", "picture") and not cp.get("fill") and not cp.get("color"):
                    cp["fill"] = CYCLE_COLORS[i % len(CYCLE_COLORS)]
                out.append(cp)
        else:
            out.append(dict(it))
    return out[:MAX_ITEMS]


def _auto_grid_dims(n, cols=None):
    if cols is not None:
        c = max(1, min(10, int(cols)))
        r = max(1, int(math.ceil(n / float(c))))
        return r, c
    if n <= 1:
        return 1, 1
    if n <= 5:
        return 1, n
    if n <= 10:
        return 2, int(math.ceil(n / 2.0))
    if n <= 15:
        return 3, int(math.ceil(n / 3.0))
    if n <= 20:
        return 4, 5
    c = max(5, min(8, int(math.ceil(math.sqrt(n * 1.45)))))
    r = int(math.ceil(n / float(c)))
    return r, c


def _assign_layout(items, layout, cols, area):
    """Assign (cx, cy, cell_w, cell_h) for items lacking explicit coordinates."""
    ax0, ay0, ax1, ay1 = area
    aw, ah = max(40.0, ax1 - ax0), max(40.0, ay1 - ay0)
    lay = (layout or "").strip().lower()
    # Items without explicit x/y participate in auto-layout
    auto_idx = [
        i for i, it in enumerate(items)
        if it.get("x") is None and it.get("y") is None and it.get("x1") is None and it.get("pts") is None
    ]
    if not auto_idx:
        return {}
    n = len(auto_idx)
    if lay not in ("row", "col", "grid", "split"):
        lay = "row" if n <= 4 else "grid"
    if lay in ("row", "col") and n > 6:  # "1 2 ... 10" in one row came out tiny; wrap it
        lay = "grid"

    slots = {}
    if lay == "row" or (lay == "split" and n <= 2):
        cw = aw / float(n)
        for k, idx in enumerate(auto_idx):
            slots[idx] = (ax0 + (k + 0.5) * cw, ay0 + ah * 0.5, cw, ah)
    elif lay == "col":
        ch = ah / float(n)
        for k, idx in enumerate(auto_idx):
            slots[idx] = (ax0 + aw * 0.5, ay0 + (k + 0.5) * ch, aw, ch)
    elif lay == "split":
        # Left half = first item, right half = grid of remaining items (great for "5 + 5 stars"!)
        lw = aw * 0.36
        slots[auto_idx[0]] = (ax0 + lw * 0.5, ay0 + ah * 0.5, lw, ah)
        rest = auto_idx[1:]
        rw = aw - lw
        rows, rcols = _auto_grid_dims(len(rest), cols)
        cw, ch = rw / float(rcols), ah / float(rows)
        for k, idx in enumerate(rest):
            rr, cc = divmod(k, rcols)
            slots[idx] = (ax0 + lw + (cc + 0.5) * cw, ay0 + (rr + 0.5) * ch, cw, ch)
    else:  # grid
        rows, gcols = _auto_grid_dims(n, cols)
        cw, ch = aw / float(gcols), ah / float(rows)
        for k, idx in enumerate(auto_idx):
            rr, cc = divmod(k, gcols)
            # Center incomplete last row nicely
            in_row = min(gcols, n - rr * gcols)
            x_off = (gcols - in_row) * cw * 0.5
            slots[idx] = (ax0 + x_off + (cc + 0.5) * cw, ay0 + (rr + 0.5) * ch, cw, ch)
    return slots


def _draw_text_fitted(draw, text, cx, cy, max_w, max_h, font_px, color, bold=True, align="center", pill_bg=None):
    text = str(text or "")[:120]
    if not text.strip():
        return
    px = max(14, min(300, int(round(font_px))))
    font = _load_font(px, bold=bold)
    lines = text.splitlines() or [text]
    bbs = None  # the fit loop's last measurement is reused below (text measuring was half the ABC page)
    # Shrink font until text fits within max_w and max_h
    while px > 14:
        bbs = [draw.textbbox((0, 0), ln, font=font) for ln in lines]
        widths = [bb[2] - bb[0] for bb in bbs]
        heights = [max(px * 0.9, bb[3] - bb[1]) for bb in bbs]
        tw = max(widths) if widths else 0
        th = sum(heights) + max(0, len(lines) - 1) * int(px * 0.16)
        if tw <= max_w and th <= max_h:
            break
        scale = min(max_w / max(1.0, tw), max_h / max(1.0, th), 0.90)
        new_px = max(14, int(px * scale))
        if new_px == px:
            new_px = px - 2
        px = new_px
        font = _load_font(px, bold=bold)
        bbs = None

    # Measure final block
    if bbs is None:
        bbs = [draw.textbbox((0, 0), ln, font=font) for ln in lines]
    line_hs = [bb[3] - bb[1] for bb in bbs]
    gap = int(px * 0.16) if len(lines) > 1 else 0
    total_h = sum(line_hs) + gap * (len(lines) - 1)
    max_lw = max((bb[2] - bb[0] for bb in bbs), default=0)

    if pill_bg is not None:
        pad_x = max(16, int(px * 0.45))
        pad_y = max(10, int(px * 0.25))
        x0 = cx - max_lw * 0.5 - pad_x
        y0 = cy - total_h * 0.5 - pad_y
        x1 = cx + max_lw * 0.5 + pad_x
        y1 = cy + total_h * 0.5 + pad_y
        draw.rounded_rectangle((x0, y0, x1, y1), radius=min(28, int((y1 - y0) * 0.48)), fill=pill_bg)

    cur_y = cy - total_h * 0.5
    for ln, bb, lh in zip(lines, bbs, line_hs):
        lw = bb[2] - bb[0]
        if align == "left":
            tx = cx - max_w * 0.5 - bb[0]
        elif align == "right":
            tx = cx + max_w * 0.5 - lw - bb[0]
        else:
            tx = cx - lw * 0.5 - bb[0]
        draw.text((tx, cur_y - bb[1]), ln, font=font, fill=color)
        cur_y += lh + gap


def _draw_caption_pill(draw, caption, dark=False):
    cap = str(caption or "").strip()[:60]
    if not cap:
        return
    font = _load_font(28, bold=True)
    bb = draw.textbbox((0, 0), cap, font=font)
    tw = bb[2] - bb[0]
    th = bb[3] - bb[1]
    if tw > SCREEN_W - 88:
        font = _load_font(22, bold=True)
        bb = draw.textbbox((0, 0), cap, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
    pill = (34, 26, 44) if dark else WHITE
    edge = (72, 58, 88) if dark else (238, 214, 220)
    txt = NIGHT_TEXT if dark else INK
    x0 = (SCREEN_W - tw) // 2 - 26
    y0 = SCREEN_H - 60
    x1 = x0 + tw + 52
    y1 = y0 + 46
    draw.rounded_rectangle((x0, y0, x1, y1), radius=23, fill=pill, outline=edge, width=2)
    draw.text((x0 + 26 - bb[0], y0 + (46 - th) // 2 - bb[1]), cap, font=font, fill=txt)


def _draw_item(draw, item, slot, idx, bg_rgb, dark, canvas_h):
    t = str(item.get("t") or item.get("type") or "circle").strip().lower()
    if slot is not None:
        cx, cy, cw, ch = slot
        cell_ref = min(cw, ch)
    else:
        cx = _coord_x(item.get("x"), 0.5, SCREEN_W)
        cy = _coord_y(item.get("y"), 0.5, canvas_h)
        cw, ch = SCREEN_W * 0.84, canvas_h * 0.84
        cell_ref = min(SCREEN_W, canvas_h)

    default_col = CYCLE_COLORS[idx % len(CYCLE_COLORS)]
    fill_raw = item.get("fill") if item.get("fill") is not None else item.get("color")
    fill = parse_color(fill_raw, default=default_col, dark=dark) if fill_raw != "none" else None
    stroke_raw = item.get("stroke")
    stroke = parse_color(stroke_raw, default=_contrast_ink(bg_rgb, dark), dark=dark) if stroke_raw else None
    sw = _inum(item.get("sw") or item.get("width") or (4 if stroke else 0), 4 if stroke else 0, 0, 24)

    def item_r(default_frac=0.36):
        if item.get("r") is not None:
            return _size_px(item["r"], default_frac, min(SCREEN_W, canvas_h) if slot is None else cell_ref)
        if item.get("size") is not None:
            return _size_px(item["size"], default_frac, min(SCREEN_W, canvas_h) if slot is None else cell_ref) * 0.5
        return cell_ref * default_frac

    if t in ("circle", "dot", "oval", "ellipse"):
        rx = _size_px(item["rx"], 0.25, SCREEN_W) if item.get("rx") is not None else (
            _size_px(item["w"], 0.3, SCREEN_W) * 0.5 if item.get("w") is not None else item_r(0.38))
        ry = _size_px(item["ry"], 0.25, canvas_h) if item.get("ry") is not None else (
            _size_px(item["h"], 0.3, canvas_h) * 0.5 if item.get("h") is not None else (rx * 0.65 if t == "oval" else rx))
        draw.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=fill, outline=stroke, width=sw)
        if item.get("label"):
            _draw_text_fitted(draw, item["label"], cx, cy, rx * 1.6, ry * 1.4, ry * 0.9, _contrast_ink(fill or bg_rgb, dark))

    elif t in ("rect", "square", "box", "rounded", "roundrect", "pill", "card"):
        if item.get("w") is not None:
            w = _size_px(item["w"], 0.35, SCREEN_W)
        elif item.get("r") is not None or item.get("size") is not None:
            w = item_r(0.38) * 2.0
        else:
            w = cell_ref * (0.82 if t in ("rounded", "card", "pill") else 0.72)
        if item.get("h") is not None:
            h = _size_px(item["h"], 0.35, canvas_h)
        elif t in ("rect", "pill") and item.get("w") is None and item.get("r") is None:
            h = w * 0.62
        else:
            h = w if t in ("square", "box") else min(ch * 0.84, w)
        box = (cx - w * 0.5, cy - h * 0.5, cx + w * 0.5, cy + h * 0.5)
        if t in ("rounded", "roundrect", "pill", "card"):
            rad = _size_px(item["rad"], 0.12, min(w, h)) if item.get("rad") is not None else min(w, h) * (0.48 if t == "pill" else 0.22)
            draw.rounded_rectangle(box, radius=max(4, int(rad)), fill=fill, outline=stroke, width=sw)
        else:
            draw.rectangle(box, fill=fill, outline=stroke, width=sw)
        if item.get("label") or item.get("s"):
            _draw_text_fitted(draw, item.get("label") or item.get("s"), cx, cy, w * 0.86, h * 0.78, h * 0.56, _contrast_ink(fill or bg_rgb, dark))

    elif t in ("triangle", "tri"):
        r = item_r(0.40)
        rot = _fnum(item.get("rot"), 0.0, -360, 360)
        pts = _reg_poly_pts(cx, cy + r * 0.10, r, 3, rot_deg=rot)
        draw.polygon(pts, fill=fill)
        if stroke and sw > 0:
            draw.line(pts + [pts[0]], fill=stroke, width=sw, joint="curve")

    elif t == "star":
        r = item_r(0.40)
        npts = _inum(item.get("points"), 5, 4, 12)
        rot = _fnum(item.get("rot"), 0.0, -360, 360)
        pts = _star_pts(cx, cy, r, points=npts, rot_deg=rot)
        draw.polygon(pts, fill=fill)
        if stroke and sw > 0:
            draw.line(pts + [pts[0]], fill=stroke, width=sw, joint="curve")

    elif t == "heart":
        r = item_r(0.38)
        _draw_heart(draw, cx, cy, r, fill or parse_color("red", dark=dark), stroke=stroke, sw=sw)

    elif t in ("diamond", "rhombus"):
        r = item_r(0.40)
        pts = [(cx, cy - r), (cx + r * 0.76, cy), (cx, cy + r), (cx - r * 0.76, cy)]
        draw.polygon(pts, fill=fill)
        if stroke and sw > 0:
            draw.line(pts + [pts[0]], fill=stroke, width=sw, joint="curve")

    elif t in ("pentagon", "hexagon", "octagon"):
        sides = {"pentagon": 5, "hexagon": 6, "octagon": 8}[t]
        r = item_r(0.40)
        rot = _fnum(item.get("rot"), 0.0 if sides == 5 else (30.0 if sides == 6 else 22.5), -360, 360)
        pts = _reg_poly_pts(cx, cy, r, sides, rot_deg=rot)
        draw.polygon(pts, fill=fill)
        if stroke and sw > 0:
            draw.line(pts + [pts[0]], fill=stroke, width=sw, joint="curve")

    elif t == "crescent":
        r = item_r(0.40)
        c = fill or parse_color("yellow", dark=dark)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=c)
        draw.ellipse((cx - r * 0.30, cy - r * 1.15, cx + r * 1.35, cy + r * 0.85), fill=bg_rgb)

    elif t in ("polygon", "poly"):
        raw_pts = item.get("pts")
        if isinstance(raw_pts, list) and len(raw_pts) >= 3:
            pts = []
            for p in raw_pts[:32]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    pts.append((_coord_x(p[0], 0.5, SCREEN_W), _coord_y(p[1], 0.5, canvas_h)))
            if len(pts) >= 3:
                draw.polygon(pts, fill=fill)
                if stroke and sw > 0:
                    draw.line(pts + [pts[0]], fill=stroke, width=sw)
        else:
            sides = _inum(item.get("sides"), 6, 3, 12)
            r = item_r(0.38)
            pts = _reg_poly_pts(cx, cy, r, sides, rot_deg=_fnum(item.get("rot"), 0.0, -360, 360))
            draw.polygon(pts, fill=fill)
            if stroke and sw > 0:
                draw.line(pts + [pts[0]], fill=stroke, width=sw)

    elif t == "line":
        x1 = _coord_x(item.get("x1"), 0.15, SCREEN_W)
        y1 = _coord_y(item.get("y1"), 0.5, canvas_h)
        x2 = _coord_x(item.get("x2"), 0.85, SCREEN_W)
        y2 = _coord_y(item.get("y2"), 0.5, canvas_h)
        lcol = parse_color(item.get("color") or item.get("stroke") or item.get("fill"), default=_contrast_ink(bg_rgb, dark), dark=dark)
        lw = _inum(item.get("w") or item.get("sw") or item.get("width"), 8, 1, 40)
        draw.line((x1, y1, x2, y2), fill=lcol, width=lw)

    elif t == "arrow":
        if item.get("x1") is not None and item.get("x2") is not None:
            x1 = _coord_x(item.get("x1"), 0.2, SCREEN_W)
            y1 = _coord_y(item.get("y1"), 0.5, canvas_h)
            x2 = _coord_x(item.get("x2"), 0.8, SCREEN_W)
            y2 = _coord_y(item.get("y2"), 0.5, canvas_h)
        else:
            d = str(item.get("dir") or "right").lower()
            ln = _size_px(item.get("len"), 0.30, cell_ref) * 0.5
            dx, dy = {"right": (ln, 0), "left": (-ln, 0), "up": (0, -ln), "down": (0, ln)}.get(d, (ln, 0))
            x1, y1, x2, y2 = cx - dx, cy - dy, cx + dx, cy + dy
        acol = parse_color(item.get("color") or item.get("fill") or item.get("stroke"), default=BERRY_RED, dark=dark)
        aw = _inum(item.get("w") or item.get("sw") or item.get("width"), 10, 2, 36)
        _draw_arrow(draw, x1, y1, x2, y2, acol, sw=aw)

    elif t == "rainbow":
        r = item_r(0.46) if slot is not None else _size_px(item.get("r"), 0.62, canvas_h)
        _draw_rainbow_arc(draw, cx, cy + r * 0.25, r, dark=dark)

    elif t in ("icon", "emoji", "pic", "picture"):
        r = item_r(0.40)
        name = item.get("name") or item.get("s") or item.get("icon") or item.get("emoji") or "star"
        ic_bg = parse_color(item["cut_bg"], default=bg_rgb, dark=dark) if item.get("cut_bg") else bg_rgb
        _draw_icon(draw, str(name), cx, cy, r, color=fill_raw if fill_raw != "none" else None, dark=dark, bg_rgb=ic_bg)

    elif t in ("text", "label", "letter", "word"):
        txt = item.get("s") if item.get("s") is not None else (item.get("text") if item.get("text") is not None else "")
        tcol = parse_color(fill_raw, default=_contrast_ink(bg_rgb, dark), dark=dark)
        fpx = _size_px(item.get("size"), 0.42 if slot is None else 0.58, canvas_h if slot is None else cell_ref)
        pbg = parse_color(item["bg"], default=WHITE, dark=dark) if item.get("bg") else None
        max_tw = _size_px(item["w"], 0.84, SCREEN_W) if item.get("w") is not None else cw * 0.94
        max_th = _size_px(item["h"], 0.84, canvas_h) if item.get("h") is not None else ch * 0.90
        _draw_text_fitted(
            draw, str(txt), cx, cy,
            max_w=max_tw, max_h=max_th,
            font_px=fpx, color=tcol,
            bold=bool(item.get("bold", True)),
            align=str(item.get("align") or "center").lower(),
            pill_bg=pbg,
        )
    else:
        # Unknown item type: never crash, draw a friendly colored circle
        r = item_r(0.30)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill or default_col)


def render(spec, dark=False, rotate=False):
    """Render a canvas JSON spec (dict or JSON str) -> PIL.Image (800x480 RGB, or 480x800 if rotate=True).

    Never raises on malformed input: falls back to a friendly Strawberry star card.
    """
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except Exception:
            spec = {"items": [{"t": "icon", "name": "strawberry", "r": 0.34}], "caption": "Strawberry!"}
    if not isinstance(spec, dict):
        spec = {"items": [{"t": "icon", "name": "strawberry", "r": 0.34}], "caption": "Strawberry!"}

    img, bg_rgb = _build_bg(spec.get("bg"), dark=dark)
    draw = ImageDraw.Draw(img)

    caption = str(spec.get("caption") or "").strip()[:60]
    canvas_h = SCREEN_H - 72 if caption else SCREEN_H
    pad = _fnum(spec.get("pad"), 0.06, 0.0, 0.25)
    area = (SCREEN_W * pad, canvas_h * pad, SCREEN_W * (1.0 - pad), canvas_h * (1.0 - pad))

    items = _expand_items(spec.get("items"))
    if not items:
        items = [{"t": "icon", "name": "star", "color": "gold", "r": 0.34}]
        if not caption:
            caption = "Ta-da!"
            canvas_h = SCREEN_H - 72
            area = (SCREEN_W * pad, canvas_h * pad, SCREEN_W * (1.0 - pad), canvas_h * (1.0 - pad))

    cols = spec.get("cols")
    cols = _inum(cols, None, 1, 10) if cols is not None else None
    slots = _assign_layout(items, spec.get("layout"), cols, area)

    for idx, it in enumerate(items):
        try:
            _draw_item(draw, it, slots.get(idx), idx, bg_rgb, dark, canvas_h)
        except Exception:
            continue

    if caption:
        _draw_caption_pill(draw, caption, dark=dark)

    if rotate:
        return img.transpose(Image.Transpose.ROTATE_270)
    return img


def save_ppm(img, path):
    """Atomic uncompressed PPM save matching media.py:_show_image."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    img.convert("RGB").save(tmp, "PPM")
    os.replace(tmp, path)
    return path


def render_to_ppm(spec, path, dark=False):
    img = render(spec, dark=dark, rotate=False)
    return save_ppm(img, path)


def to_fb_bytes(img):
    """Exact 90-deg CW rotated RGBA bytes matching ui.py:blit_frame."""
    return img.convert("RGBA").transpose(Image.Transpose.ROTATE_270).tobytes()


# --------------------------------------------------------------------------- Zero-Token Toddler Templates

LETTER_DATA = {
    "A": ("Apple", "apple", "red"),
    "B": ("Butterfly", "butterfly", "purple"),
    "C": ("Cat", "cat", "orange"),
    "D": ("Duck", "duck", "yellow"),
    "E": ("Egg", "egg", "teal"),
    "F": ("Fish", "fish", "blue"),
    "G": ("Grapes", "grapes", "purple"),
    "H": ("House", "house", "red"),
    "I": ("Ice Cream", "icecream", "pink"),
    "J": ("Jellyfish", "jellyfish", "pink"),
    "K": ("Kite", "kite", "teal"),
    "L": ("Leaf", "leaf", "green"),
    "M": ("Moon", "moon", "indigo"),
    "N": ("Nest", "nest", "brown"),
    "O": ("Orange", "orange", "orange"),
    "P": ("Pizza", "pizza", "orange"),
    "Q": ("Queen", "crown", "gold"),
    "R": ("Rocket", "rocket", "red"),
    "S": ("Strawberry", "strawberry", "red"),
    "T": ("Tree", "tree", "green"),
    "U": ("Umbrella", "umbrella", "purple"),
    "V": ("Van", "van", "teal"),
    "W": ("Whale", "whale", "blue"),
    "X": ("Xylophone", "xylophone", "teal"),
    "Y": ("Yo-yo", "yoyo", "red"),
    "Z": ("Zebra", "zebra", "ink"),
}

COLOR_DATA = {
    "red": ("Red", [("Apple", "apple"), ("Strawberry", "strawberry"), ("Heart", "heart")]),
    "orange": ("Orange", [("Orange", "orange"), ("Pumpkin", "pumpkin"), ("Sun", "sun")]),
    "yellow": ("Yellow", [("Sun", "sun"), ("Banana", "banana"), ("Duck", "duck")]),
    "green": ("Green", [("Tree", "tree"), ("Leaf", "leaf"), ("Watermelon", "watermelon")]),
    "blue": ("Blue", [("Whale", "whale"), ("Fish", "fish"), ("Balloon", "balloon")]),
    "purple": ("Purple", [("Grapes", "grapes"), ("Butterfly", "butterfly"), ("Umbrella", "umbrella")]),
    "pink": ("Pink", [("Flower", "flower"), ("Cupcake", "cupcake"), ("Heart", "heart")]),
    "brown": ("Brown", [("Dog", "dog"), ("Boat", "boat"), ("Tree", "tree")]),
    "black": ("Black", [("Night", "moon"), ("Zebra", "zebra"), ("Star", "star")]),
    "white": ("White", [("Cloud", "cloud"), ("Snowflake", "snowflake"), ("Egg", "egg")]),
    "gray": ("Gray", [("Cloud", "cloud"), ("Rocket", "rocket"), ("Rain", "rain")]),
    "grey": ("Gray", [("Cloud", "cloud"), ("Rocket", "rocket"), ("Rain", "rain")]),
    "teal": ("Teal", [("Kite", "kite"), ("Fish", "fish"), ("Star", "star")]),
    "gold": ("Gold", [("Star", "star"), ("Crown", "crown"), ("Sun", "sun")]),
}

SHAPE_DATA = {
    "circle": ("Circle", "circle", "blue", "Round and round!"),
    "square": ("Square", "square", "red", "Four equal sides!"),
    "rectangle": ("Rectangle", "rect", "green", "Two long sides, two short sides!"),
    "triangle": ("Triangle", "triangle", "orange", "Three pointy corners!"),
    "star": ("Star", "star", "gold", "Five shiny points!"),
    "heart": ("Heart", "heart", "pink", "Full of love!"),
    "oval": ("Oval", "oval", "teal", "Like a stretched-out circle!"),
    "diamond": ("Diamond", "diamond", "purple", "Sparkly like a kite!"),
    "pentagon": ("Pentagon", "pentagon", "indigo", "Five sides!"),
    "hexagon": ("Hexagon", "hexagon", "teal", "Six sides, like a honeycomb!"),
    "octagon": ("Octagon", "octagon", "red", "Eight sides, like a stop sign!"),
    "crescent": ("Crescent", "crescent", "gold", "Like a sleepy moon!"),
}

NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
NUM_NAMES = {v: k for k, v in NUMBER_WORDS.items()}

COUNTABLE_MAP = {
    "star": ("star", "Stars", "gold"), "stars": ("star", "Stars", "gold"),
    "heart": ("heart", "Hearts", "pink"), "hearts": ("heart", "Hearts", "pink"),
    "circle": ("circle", "Circles", "blue"), "circles": ("circle", "Circles", "blue"),
    "dot": ("circle", "Dots", "red"), "dots": ("circle", "Dots", "red"),
    "square": ("square", "Squares", "green"), "squares": ("square", "Squares", "green"),
    "triangle": ("triangle", "Triangles", "orange"), "triangles": ("triangle", "Triangles", "orange"),
    "apple": ("icon:apple", "Apples", "red"), "apples": ("icon:apple", "Apples", "red"),
    "strawberry": ("icon:strawberry", "Strawberries", "red"), "strawberries": ("icon:strawberry", "Strawberries", "red"),
    "duck": ("icon:duck", "Ducks", "yellow"), "ducks": ("icon:duck", "Ducks", "yellow"),
    "fish": ("icon:fish", "Fish", "blue"), "fishes": ("icon:fish", "Fish", "blue"),
    "cat": ("icon:cat", "Cats", "orange"), "cats": ("icon:cat", "Cats", "orange"),
    "dog": ("icon:dog", "Dogs", "brown"), "dogs": ("icon:dog", "Dogs", "brown"),
    "flower": ("icon:flower", "Flowers", "pink"), "flowers": ("icon:flower", "Flowers", "pink"),
    "balloon": ("icon:balloon", "Balloons", "red"), "balloons": ("icon:balloon", "Balloons", "red"),
    "ball": ("icon:ball", "Balls", "orange"), "balls": ("icon:ball", "Balls", "orange"),
    "car": ("icon:car", "Cars", "red"), "cars": ("icon:car", "Cars", "red"),
    "rocket": ("icon:rocket", "Rockets", "red"), "rockets": ("icon:rocket", "Rockets", "red"),
    "butterfly": ("icon:butterfly", "Butterflies", "purple"), "butterflies": ("icon:butterfly", "Butterflies", "purple"),
    "sun": ("icon:sun", "Suns", "yellow"), "suns": ("icon:sun", "Suns", "yellow"),
    "tree": ("icon:tree", "Trees", "green"), "trees": ("icon:tree", "Trees", "green"),
    "cow": ("icon:cow", "Cows", "black"), "cows": ("icon:cow", "Cows", "black"),
    "pig": ("icon:pig", "Pigs", "pink"), "pigs": ("icon:pig", "Pigs", "pink"),
    "bird": ("icon:bird", "Birds", "red"), "birds": ("icon:bird", "Birds", "red"),
    "cookie": ("icon:cookie", "Cookies", "tan"), "cookies": ("icon:cookie", "Cookies", "tan"),
    "carrot": ("icon:carrot", "Carrots", "orange"), "carrots": ("icon:carrot", "Carrots", "orange"),
}


def template_letter(ch, color=None):
    L = str(ch).strip().upper()[:1]
    if not ("A" <= L <= "Z"):
        L = "A"
    word, icon_name, col = LETTER_DATA[L]
    col = color or col
    spec = {
        "bg": "strawberry",
        "caption": f"{L} is for {word}!",
        "items": [
            {"t": "rounded", "x": 0.30, "y": 0.50, "w": 0.46, "h": 0.78, "fill": "white", "stroke": col, "sw": 6},
            {"t": "text", "s": f"{L} {L.lower()}", "x": 0.30, "y": 0.50, "w": 0.40, "h": 0.68, "size": 0.54, "color": col},
            {"t": "rounded", "x": 0.74, "y": 0.50, "w": 0.34, "h": 0.78, "fill": "white", "stroke": "peach", "sw": 4},
            {"t": "icon", "name": icon_name, "x": 0.74, "y": 0.44, "r": 0.25, "cut_bg": "white"},
            {"t": "text", "s": word, "x": 0.74, "y": 0.78, "w": 0.30, "size": 0.10, "color": "ink"},
        ],
    }
    return {
        "kind": "letter",
        "spec": spec,
        "caption": spec["caption"],
        "say": f"Here is the letter {L}! Big {L}, little {L.lower()}. {L} is for {word.lower()}!",
    }


def template_number(n, thing=None, color=None):
    n = max(0, min(20, int(n)))
    name = NUM_NAMES.get(n, str(n)).capitalize()
    if thing and thing in COUNTABLE_MAP:
        kind, plural, def_col = COUNTABLE_MAP[thing]
        col = color or def_col
        label = plural[:-1] if n == 1 and plural.endswith("s") else plural
        cap = f"{n} {label}!"
        say = f"Here {'is' if n == 1 else 'are'} {n} {label.lower()}! Let's count them together!"
    else:
        kind, col = "star", color or "gold"
        cap = f"{name}: {n}!" if n > 0 else "Zero, none!"
        say = f"This is the number {n}! {'Zero means none!' if n == 0 else f'Count {n} shiny stars!'}"

    if n == 0:
        spec = {
            "bg": "strawberry",
            "caption": cap,
            "items": [
                {"t": "text", "s": "0", "x": 0.32, "y": 0.50, "size": 0.68, "color": "blue"},
                {"t": "circle", "x": 0.68, "y": 0.50, "r": 0.26, "fill": "none", "stroke": "gray", "sw": 6},
                {"t": "text", "s": "none!", "x": 0.68, "y": 0.50, "size": 0.11, "color": "gray"},
            ],
        }
        return {"kind": "number", "spec": spec, "caption": cap, "say": say}

    if kind.startswith("icon:"):
        rep = {"t": "icon", "name": kind.split(":", 1)[1], "n": n}
        if color:
            rep["color"] = col
    else:
        rep = {"t": kind, "n": n, "fill": col}
        if not color and thing is None:
            rep["colors"] = ["red", "orange", "gold", "green", "blue", "purple"]

    spec = {
        "bg": "strawberry",
        "layout": "split",
        "cols": min(5, max(2, int(math.ceil(n / 2.0)))) if n > 4 else n,
        "caption": cap,
        "items": [
            {"t": "text", "s": str(n), "size": 0.72, "color": col if color else "red"},
            rep,
        ],
    }
    return {"kind": "number", "spec": spec, "caption": cap, "say": say}


def template_count_to(n, color=None):
    n = max(1, min(20, int(n)))
    items = []
    cols = 5 if n >= 5 else n
    for i in range(1, n + 1):
        c = color or CYCLE_COLORS[(i - 1) % len(CYCLE_COLORS)]
        items.append({"t": "rounded", "fill": c, "label": str(i)})
    cap = f"Count to {n}!"
    spoken = ", ".join(NUM_NAMES.get(i, str(i)) for i in range(1, min(n, 10) + 1))
    if n > 10:
        spoken += f", all the way to {n}"
    spec = {"bg": "strawberry", "layout": "grid", "cols": cols, "caption": cap, "items": items}
    return {"kind": "count", "spec": spec, "caption": cap, "say": f"Let's count to {n}! {spoken}!"}


def template_color(color_name):
    key = color_name.strip().lower()
    if key not in COLOR_DATA:
        key = "blue"
    title, examples = COLOR_DATA[key]
    bg_rgb = NAMED_COLORS[key]
    txt_col = "ink" if _luma(bg_rgb) > 152 else "white"
    card_bg = "white" if key != "white" else "cream"
    items = [
        {"t": "text", "s": title.upper(), "x": 0.50, "y": 0.24, "size": 0.28, "color": txt_col},
    ]
    for i, (ex_label, ex_icon) in enumerate(examples):
        cx = 0.20 + i * 0.30
        items.append({"t": "rounded", "x": cx, "y": 0.67, "w": 0.25, "h": 0.44, "fill": card_bg, "stroke": "ink" if key == "white" else None, "sw": 3})
        ic_item = {"t": "icon", "name": ex_icon, "x": cx, "y": 0.60, "r": 0.14}
        if ex_icon == "balloon":
            ic_item["color"] = key
        items.append(ic_item)
        items.append({"t": "text", "s": ex_label, "x": cx, "y": 0.81, "size": 0.07, "color": "ink"})
    ex_words = ", ".join(lbl.lower() for lbl, _ in examples[:2]) + f", and {examples[2][0].lower()}"
    spec = {"bg": key, "caption": f"The color {title}!", "items": items}
    return {
        "kind": "color",
        "spec": spec,
        "caption": spec["caption"],
        "say": f"This is the color {title.lower()}! Like a {ex_words}!",
    }


def template_shape(shape_name, color=None):
    key = shape_name.strip().lower()
    if key not in SHAPE_DATA:
        key = "circle"
    title, t_type, def_col, hint = SHAPE_DATA[key]
    col = color or def_col
    label = f"{color.capitalize()} {title}" if color else title
    spec = {
        "bg": "strawberry",
        "caption": f"{label}: {hint}",
        "items": [
            {"t": t_type, "x": 0.50, "y": 0.48, "r": 0.36, "fill": col, "stroke": "ink", "sw": 6},
        ],
    }
    return {
        "kind": "shape",
        "spec": spec,
        "caption": spec["caption"],
        "say": f"Here is a {label.lower()}! {hint}",
    }


def template_abc(color=None):
    rows = ("ABCDEFG", "HIJKLMN", "OPQRST", "UVWXYZ")
    items = []
    for r_idx, row in enumerate(rows):
        y = 0.16 + r_idx * 0.22
        n = len(row)
        span = 0.86
        step = span / float(n)
        x0 = 0.5 - span * 0.5 + step * 0.5
        for c_idx, ch in enumerate(row):
            col = color or CYCLE_COLORS[(r_idx * 7 + c_idx) % len(CYCLE_COLORS)]
            cx = x0 + c_idx * step
            items.append({"t": "rounded", "x": cx, "y": y, "w": step * 0.84, "h": 0.18, "fill": col, "label": ch})
    spec = {"bg": "strawberry", "caption": "A B C: The Alphabet!", "items": items}
    return {
        "kind": "abc",
        "spec": spec,
        "caption": spec["caption"],
        "say": "Here is the whole alphabet from A to Z!" + (f" All in {color}!" if color else "") + " Let's sing our ABCs!",
    }


def template_rainbow():
    spec = {
        "bg": "sky",
        "caption": "Rainbow!",
        "items": [
            {"t": "icon", "name": "sun", "x": 0.87, "y": 0.20, "r": 0.13},
            {"t": "rainbow", "x": 0.50, "y": 0.62, "r": 0.64},
        ],
    }
    return {
        "kind": "rainbow",
        "spec": spec,
        "caption": "Rainbow!",
        "say": "Look at the bright rainbow! Red, orange, yellow, green, blue, and purple!",
    }


def template_big_small(thing="circle", color=None):
    kind = "circle"
    col = color or "blue"
    name = "circles"
    if thing in SHAPE_DATA:
        _, kind, def_col, _ = SHAPE_DATA[thing]
        col = color or def_col
        name = thing + "s"
    elif thing in COUNTABLE_MAP:
        k, plural, def_col = COUNTABLE_MAP[thing]
        kind = k
        col = color or def_col
        name = plural.lower()
    if kind.startswith("icon:"):
        iname = kind.split(":", 1)[1]
        big_it = {"t": "icon", "name": iname, "x": 0.30, "y": 0.44, "r": 0.32}
        sm_it = {"t": "icon", "name": iname, "x": 0.74, "y": 0.54, "r": 0.12}
        if color:
            big_it["color"] = sm_it["color"] = col
    else:
        big_it = {"t": kind, "x": 0.30, "y": 0.44, "r": 0.32, "fill": col, "stroke": "ink", "sw": 5}
        sm_it = {"t": kind, "x": 0.74, "y": 0.54, "r": 0.12, "fill": col, "stroke": "ink", "sw": 4}
    spec = {
        "bg": "strawberry",
        "caption": "Big and Small!",
        "items": [
            big_it,
            sm_it,
            {"t": "text", "s": "BIG", "x": 0.30, "y": 0.86, "size": 0.13, "color": "ink"},
            {"t": "text", "s": "small", "x": 0.74, "y": 0.86, "size": 0.09, "color": "ink"},
        ],
    }
    return {
        "kind": "compare",
        "spec": spec,
        "caption": "Big and Small!",
        "say": f"Look! A big one and a little tiny one!",
    }


# --------------------------------------------------------------------------- Toddler Phrasing Parser

_COLOR_NAMES_RE = "|".join(sorted(COLOR_DATA.keys(), key=len, reverse=True))
_SHAPE_NAMES_RE = "|".join(sorted(SHAPE_DATA.keys(), key=len, reverse=True))
_NUM_WORDS_RE = "|".join(sorted(NUMBER_WORDS.keys(), key=len, reverse=True))
_COUNTABLE_RE = "|".join(sorted(COUNTABLE_MAP.keys(), key=len, reverse=True))

_NORM_RE = re.compile(r"[^a-z0-9\s]")
_LEAD_FILLER_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay|please|strawberry|can you|could you|will you|let s|lets|i want to|i wanna|i want)\s+)+"
)
_ACTION_PREFIX_RE = re.compile(
    r"^(?:show me|show us|draw me|draw|make me|make|create|paint|write|give me|put up|let me see|let s see|lets see|what is|what s|whats|what does|how do you write|how do you draw|how many is|how many are)\s+"
)
_TRAIL_FILLER_RE = re.compile(r"\s+(?:look like|looks like|please|for me|on the screen|right now|strawberry)+$")
_VIDEO_MUSIC_RE = re.compile(r"\b(?:play|sing|song|songs|music|video|watch|episode|cartoon|youtube)\b")


def _parse_num_token(tok):
    tok = (tok or "").strip().lower()
    if tok.isdigit():
        v = int(tok)
        return v if 0 <= v <= 20 else None
    return NUMBER_WORDS.get(tok)


_NOT_A_LETTER_RE = re.compile(
    r"\s+(?:truck|car|dog|cat|bear|bus|picture|photo|video|song|flower|tree|star|heart|circle|square|triangle|"
    r"lot|little|bit|few|big|kid|boy|girl|baby)\b")
_MOD_COLOR_RE = re.compile(
    rf"\b(?:in|colou?r(?:ed)?|make\s+(?:it|them|(?:all\s+)?(?:the\s+)?\w+))\s+(?:all\s+)?(?:the\s+)?(?:colou?r\s+)?({_COLOR_NAMES_RE})\b"
    rf"|\b({_COLOR_NAMES_RE})\s+(?:letters?|numbers?|abcs?|alphabet)\b")


def _mod_color(norm):
    """'make all the letters the color purple', 'the letter A in blue', 'purple letters' -> 'purple'."""
    m = _MOD_COLOR_RE.search(norm)
    return (m.group(1) or m.group(2)) if m else None


def _explicit_letter(norm):
    """'letter A' / 'capital B' / 'big C' anywhere, unless the next word makes it 'a big a truck'."""
    for m in re.finditer(r"\b(letter|capital|uppercase|lowercase|big|little)\s+([a-z])\b", norm):
        cue, ch = m.group(1), m.group(2)
        rest = norm[m.end():]
        if re.match(r"\s+[a-z]\b", rest) and not re.match(r"\s+([a-z])\b", rest).group(1) == ch:
            continue  # "letter a b c" is the alphabet, not one letter
        if cue in ("big", "little"):
            # "a big a dog", "big i", "little b truck": not a letter request
            if ch == "i" or _NOT_A_LETTER_RE.match(rest) or (ch == "a" and re.match(r"\s+\w", rest)):
                continue
        if cue in ("letter", "capital", "uppercase", "lowercase") and ch == "a" and re.match(
                r"\s+(?:truck|car|dog|cat|bear|bus|flower|tree)\b", rest):
            continue
        return ch
    return None


def match_template(text, followup=False):
    """Map common toddler phrasings to a zero-token canvas template, or None for LLM/photo/draw.

    Conservative by design: never steals music/video requests or open-ended photo requests
    like "show me a blue fire truck" or "show me a red panda".
    followup=True (a reply inside a conversation): only explicit cues ("the letter A",
    "the alphabet", "count to 10"), never a bare "blue" or "five" that answers her question.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    norm = re.sub(r"\s+", " ", _NORM_RE.sub(" ", raw.lower())).strip()
    if not norm or _VIDEO_MUSIC_RE.search(norm):
        return None
    mcol = _mod_color(norm)

    # 0. An explicit "the letter A" wins, even with "from the alphabet" after it.
    ch = _explicit_letter(norm)
    if ch and re.search(r"\bletter\s+" + ch + r"\b", norm):
        return template_letter(ch, color=mcol)

    # 1. Alphabet / ABC
    if re.search(r"\b(?:abc|abcs|a b c|a b c s|alphabet|all the letters)\b", norm):
        return template_abc(color=mcol)

    # 2. Rainbow (only when rainbow is the main subject, not "a unicorn on a rainbow")
    body = _TRAIL_FILLER_RE.sub("", _ACTION_PREFIX_RE.sub("", _LEAD_FILLER_RE.sub("", norm))).strip()
    body = re.sub(r"^(?:a|an|the)\s+", "", body).strip()
    if body in ("rainbow", "picture of a rainbow", "picture of rainbow", "rainbow colors") and not followup:
        return template_rainbow()

    # 3. Count to N ("count to 10", "numbers 1 to 8", "all the numbers 1 through 10", "1 to 10")
    _to = r"(?:to|through|thru|till|until)"
    m = re.search(rf"\bcount\s+(?:from\s+(?:1|one)\s+)?{_to}\s+(\d+|{_NUM_WORDS_RE})\b", norm)
    if not m:
        m = re.search(rf"\bnumbers?\s+(?:from\s+)?(?:1|one)\s+{_to}\s+(\d+|{_NUM_WORDS_RE})\b", norm)
    if not m:
        m = re.fullmatch(rf"(?:all\s+)?(?:the\s+)?(?:numbers?\s+)?(?:1|one)\s+{_to}\s+(\d+|{_NUM_WORDS_RE})", body)
    if m:
        n = _parse_num_token(m.group(1))
        if n is not None and 1 <= n <= 20:
            return template_count_to(n, color=mcol)

    # 4. Big vs Small comparison
    m = re.search(
        rf"\bbig\s+(?:and|or|vs|versus)\s+(?:small|little)(?:\s+(?:({_COLOR_NAMES_RE})\s+)?({_SHAPE_NAMES_RE}|{_COUNTABLE_RE}))?\b",
        norm,
    )
    if m:
        return template_big_small(thing=(m.group(2) or "circle"), color=m.group(1))
    m = re.search(
        rf"\bbig\s+(?:({_COLOR_NAMES_RE})\s+)?({_SHAPE_NAMES_RE}|{_COUNTABLE_RE})\s+(?:and|vs|versus)\s+(?:a\s+)?(?:small|little)\b",
        norm,
    )
    if m:
        return template_big_small(thing=m.group(2), color=m.group(1))

    # 5. Letter X
    # Explicit "big X" / "capital X" / "what does B look like" / "how do you write M"
    if ch:
        return template_letter(ch, color=mcol)
    # "what does B look like" / "how do you write B" / "show me B" (single letter body, not "a" alone without cue unless "what does a look like")
    m = re.match(r"^(?:what does|how do you write|how do you draw|how do you make)\s+(?:the\s+)?([a-z])\b(?:\s+look like)?$", _LEAD_FILLER_RE.sub("", norm))
    if m:
        return template_letter(m.group(1), color=mcol)
    if followup:
        m = re.search(rf"\b(?:the\s+)?number\s+(\d+|{_NUM_WORDS_RE})\b", norm)
        n = _parse_num_token(m.group(1)) if m else None
        return template_number(n) if n is not None else None
    if re.fullmatch(r"[b-z]", body):
        return template_letter(body)
    if re.match(r"^(?:show me|draw|write)\s+(?:the\s+)?letter\s+([a-z])$", _LEAD_FILLER_RE.sub("", norm)):
        return template_letter(re.match(r"^(?:show me|draw|write)\s+(?:the\s+)?letter\s+([a-z])$", _LEAD_FILLER_RE.sub("", norm)).group(1))

    # 6. Number N + optional countable things ("show me 5 stars", "show me 4 blue hearts", "how many is 7", "show me five")
    m = re.match(
        rf"^(?:number\s+)?(\d+|{_NUM_WORDS_RE})(?:\s+({_COLOR_NAMES_RE}))?(?:\s+({_COUNTABLE_RE}))?$",
        body,
    )
    if m:
        n = _parse_num_token(m.group(1))
        if n is not None:
            return template_number(n, thing=m.group(3), color=m.group(2))
    m = re.search(rf"\b(?:the\s+)?number\s+(\d+|{_NUM_WORDS_RE})\b", norm)
    if m:
        n = _parse_num_token(m.group(1))
        if n is not None:
            return template_number(n)
    m = re.search(rf"\bhow many (?:is|are)\s+(\d+|{_NUM_WORDS_RE})\b", norm)
    if m:
        n = _parse_num_token(m.group(1))
        if n is not None:
            return template_number(n)

    # 7. Color C (strictly when asking for the color itself, never "a blue truck" or "red panda"!)
    m = re.match(rf"^(?:(?:the\s+)?color\s+)?({_COLOR_NAMES_RE})(?:\s+color)?$", body)
    if m:
        return template_color(m.group(1))
    m = re.match(rf"^what\s+(?:color\s+is|does\s+(?:the\s+color\s+)?)\s*({_COLOR_NAMES_RE})(?:\s+look like)?$", _LEAD_FILLER_RE.sub("", norm))
    if m:
        return template_color(m.group(1))

    # 8. Shape S (optionally with a color: "show me a blue triangle", "what does a hexagon look like")
    m = re.match(rf"^(?:shape\s+)?(?:({_COLOR_NAMES_RE})\s+)?({_SHAPE_NAMES_RE})(?:\s+shape)?$", body)
    if m:
        return template_shape(m.group(2), color=m.group(1))

    return None


# --------------------------------------------------------------------------- CLI (bench / render)

if __name__ == "__main__":
    import sys
    import time

    cmd = sys.argv[1] if len(sys.argv) > 1 else "bench"
    if cmd == "bench":
        samples = [
            ("letter_A", template_letter("A")["spec"]),
            ("number_7", template_number(7)["spec"]),
            ("stars_5", template_number(5, "stars")["spec"]),
            ("color_blue", template_color("blue")["spec"]),
            ("shape_hex", template_shape("hexagon", "teal")["spec"]),
            ("count_10", template_count_to(10)["spec"]),
            ("abc", template_abc()["spec"]),
            ("rainbow", template_rainbow()["spec"]),
            ("big_small", template_big_small("star", "gold")["spec"]),
            ("scene_llm", {
                "bg": "sky", "caption": "Sunny Day!",
                "items": [
                    {"t": "icon", "name": "sun", "x": 0.85, "y": 0.18, "r": 0.12},
                    {"t": "rect", "x": 0.5, "y": 0.90, "w": 1.0, "h": 0.24, "fill": "green"},
                    {"t": "icon", "name": "house", "x": 0.35, "y": 0.62, "r": 0.22},
                    {"t": "icon", "name": "tree", "x": 0.72, "y": 0.60, "r": 0.20},
                    {"t": "icon", "name": "car", "x": 0.55, "y": 0.82, "r": 0.12, "color": "red"},
                ],
            }),
        ]
        # Warm font/bg caches once
        render(samples[0][1])
        times = []
        for name, sp in samples:
            t0 = time.perf_counter()
            im = render(sp, dark=False)
            dt = (time.perf_counter() - t0) * 1000.0
            times.append(dt)
            print(f"  {name:12s}: {dt:6.1f} ms ({im.size} {im.mode})")
        print(f"Summary: min={min(times):.1f}ms median={sorted(times)[len(times)//2]:.1f}ms max={max(times):.1f}ms")
    else:
        print("Usage: python3 clock/canvas.py bench")
