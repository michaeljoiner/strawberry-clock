#!/usr/bin/env python3
"""
Strawberry kid smart display: 30 FPS Full-Screen Animated UI (No Buttons)
with Google Nest–style light-sensitive Day / Night / Dark-Room Auto-Dimming.

Optimizations for buttery 25-30 FPS on MT8167S Cortex-A35:
- Pre-rendered Day/Night background surfaces (0ms/frame gradient).
- Pre-rendered Day/Night Strawberry body sprites (body, seeds, leaves, stem, cheeks)
  pasted via fast C-level alpha paste; only eyes, mouth, and effects draw per frame.
- Image.Transpose.ROTATE_270 (exact C transpose, ~10x faster than img.rotate(-90)).
- Smoothly eased audio-driven lip sync reading /run/strawberry/mouth.
"""
import fcntl
import json
import math
import mmap
import os
import select
import signal
import struct
import subprocess
import time
from PIL import Image, ImageDraw, ImageFont

try:
    from heartbeat import beat as hb_beat  # "I'm alive" for sv.sh's hang watcher (clock/heartbeat.py)
except Exception:
    def hb_beat(*_a, **_k):
        pass

SCREEN_W = 800
SCREEN_H = 480
FB_DEV = "/dev/fb0"
TOUCH_DEV = "/dev/input/event1"
STATE_FILE = "/run/strawberry/state.json"
MOUTH_FILE = "/run/strawberry/mouth"
CMD_FILE = "/run/strawberry/cmd"
BACKLIGHT_FILE = "/sys/class/leds/lcd-backlight/brightness"
FONT_PATH = "/usr/share/fonts/inter/InterVariable.ttf"

FBIOGET_VSCREENINFO = 0x4600
FBIOPAN_DISPLAY = 0x4606

# Day palette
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

# Night palette (ultra-dark, zero glare)
NIGHT_BG = (0, 0, 0)
NIGHT_BERRY = (115, 28, 42)
NIGHT_HIGHLIGHT = (145, 45, 62)
NIGHT_LEAF = (34, 92, 48)
NIGHT_LEAF_DARK = (24, 64, 34)
NIGHT_SEED = (135, 112, 48)
NIGHT_CHEEK = (138, 62, 82)
NIGHT_INK = (16, 12, 22)
NIGHT_TEXT = (140, 128, 165)
NIGHT_CLOCK = (175, 140, 115)


def load_font(size):
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except Exception:
        return ImageFont.load_default()


FONT_CLOCK_CORNER = load_font(54)
FONT_CLOCK_NIGHT = load_font(64)
FONT_SMALL = load_font(24)
FONT_CAPTION = load_font(28)
FONT_SONG = load_font(30)
FONT_Z = load_font(28)


def open_fb():
    fd = os.open(FB_DEV, os.O_RDWR)
    vinfo = bytearray(160)
    fcntl.ioctl(fd, FBIOGET_VSCREENINFO, vinfo)
    xres, yres, vxres, vyres, xoff, yoff, bpp = struct.unpack_from("<7I", vinfo, 0)
    fb_size = vxres * vyres * (bpp // 8)
    mm = mmap.mmap(fd, fb_size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
    return fd, mm, vinfo


def blit_frame(fd, mm, vinfo, img):
    # Exact C-level 90 deg CW transpose (~10x faster than affine rotate!)
    rot = img.transpose(Image.Transpose.ROTATE_270)
    mm.seek(0)
    mm.write(rot.tobytes())
    pan_display(fd, vinfo)


def pan_display(fd, vinfo):
    """Push fb0 to the panel. mtkfb is in decouple mode: writes to fb0 show only after a pan."""
    struct.pack_into("<I", vinfo, 20, 0)
    try:
        fcntl.ioctl(fd, FBIOPAN_DISPLAY, vinfo)
    except OSError:
        pass


def grab_fb_frame(mm):
    """The frame media.py left on screen (a paused video), back in 800x480 RGBA for a glow."""
    try:
        n = SCREEN_W * SCREEN_H * 4
        return Image.frombytes("RGBA", (SCREEN_H, SCREEN_W), bytes(mm[0:n])).transpose(Image.Transpose.ROTATE_90)
    except Exception:
        return None


def read_backlight():
    try:
        with open(BACKLIGHT_FILE, "r") as f:
            return int(f.read().strip())
    except Exception:
        return 120


def read_mouth():
    try:
        with open(MOUTH_FILE, "r") as f:
            return max(0.0, min(1.0, float(f.read().strip())))
    except Exception:
        return 0.0


BRIGHT_PID_FILE = "/run/strawberry/brightness.pid"
LIGHT_FILE = "/run/strawberry/light.json"
_LIGHT = {"t": 0.0, "v": None}


def read_light():
    """Room light from brightness.py: {"dark_room", "dimmed", "state", ...} or None. Cached ~0.5 s."""
    now = time.monotonic()
    if now - _LIGHT["t"] > 0.5:
        _LIGHT["t"] = now
        try:
            with open(LIGHT_FILE) as f:
                _LIGHT["v"] = json.load(f)
        except Exception:
            _LIGHT["v"] = None
    return _LIGHT["v"]


def wake_screen():
    """Instant wake: SIGUSR1 to brightness.py (falls back to the old autobright daemon)."""
    try:
        with open(BRIGHT_PID_FILE) as f:
            os.kill(int(f.read().strip()), signal.SIGUSR1)
        _LIGHT["t"] = 0.0
        return
    except Exception:
        pass
    try:
        subprocess.call(["killall", "-USR1", "autobright"], stderr=subprocess.DEVNULL)
    except Exception:
        pass


def send_cmd(cmd_str):
    try:
        os.makedirs(os.path.dirname(CMD_FILE), exist_ok=True)
        tmp = CMD_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(cmd_str + "\n")
        os.replace(tmp, CMD_FILE)
    except Exception:
        pass


def load_state():
    default = {
        "mode": "idle",
        "mood": "happy",
        "bedtime": False,
        "caption": "",
        "song_title": "",
        "kid_name": "",
    }
    try:
        with open(STATE_FILE, "r") as f:
            default.update(json.load(f))
    except Exception:
        pass
    return default


def build_day_bg():
    img = Image.new("RGBA", (SCREEN_W, SCREEN_H))
    draw = ImageDraw.Draw(img)
    for y in range(0, SCREEN_H, 2):
        t = y / float(SCREEN_H)
        c = tuple(int(DAY_BG_TOP[i] + (DAY_BG_BOT[i] - DAY_BG_TOP[i]) * t) for i in range(3)) + (255,)
        draw.rectangle((0, y, SCREEN_W, y + 2), fill=c)
    return img


def build_berry_sprite(scale, dark=False):
    """Pre-render static Strawberry body (berry, highlight, seeds, crown, stem, cheeks)."""
    w = int(220 * scale)
    h = int(250 * scale)
    cx = w // 2
    cy = int(128 * scale)
    spr = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(spr)

    berry_col = NIGHT_BERRY if dark else BERRY_RED
    hi_col = NIGHT_HIGHLIGHT if dark else BERRY_HIGHLIGHT
    leaf_col = NIGHT_LEAF if dark else LEAF_GREEN
    leaf_dk = NIGHT_LEAF_DARK if dark else LEAF_DARK
    seed_col = NIGHT_SEED if dark else SEED_YELLOW
    cheek_col = NIGHT_CHEEK if dark else CHEEK_PINK

    r_top = int(90 * scale)
    r_bot = int(60 * scale)
    draw.ellipse((cx - r_top, cy - int(76 * scale), cx + r_top, cy + int(68 * scale)), fill=berry_col + (255,))
    draw.ellipse((cx - r_bot, cy - int(10 * scale), cx + r_bot, cy + int(98 * scale)), fill=berry_col + (255,))
    draw.ellipse(
        (cx - int(65 * scale), cy - int(55 * scale), cx - int(34 * scale), cy - int(14 * scale)),
        fill=hi_col + (255,)
    )

    for sx, sy in [(-64, 14), (-48, 56), (62, 16), (48, 56), (0, 78), (-25, 72), (25, 72)]:
        px, py = cx + int(sx * scale), cy + int(sy * scale)
        draw.ellipse((px - int(4 * scale), py - int(6 * scale), px + int(4 * scale), py + int(6 * scale)), fill=seed_col + (255,))

    leaves = [
        [(cx, cy - int(64 * scale)), (cx - int(58 * scale), cy - int(86 * scale)), (cx - int(22 * scale), cy - int(50 * scale))],
        [(cx, cy - int(64 * scale)), (cx + int(58 * scale), cy - int(86 * scale)), (cx + int(22 * scale), cy - int(50 * scale))],
        [(cx, cy - int(70 * scale)), (cx - int(26 * scale), cy - int(104 * scale)), (cx + int(26 * scale), cy - int(104 * scale))],
        [(cx - int(38 * scale), cy - int(58 * scale)), (cx - int(75 * scale), cy - int(52 * scale)), (cx - int(34 * scale), cy - int(34 * scale))],
        [(cx + int(38 * scale), cy - int(58 * scale)), (cx + int(75 * scale), cy - int(52 * scale)), (cx + int(34 * scale), cy - int(34 * scale))],
    ]
    for poly in leaves:
        draw.polygon(poly, fill=leaf_col + (255,))
    draw.rounded_rectangle(
        (cx - int(6 * scale), cy - int(116 * scale), cx + int(6 * scale), cy - int(78 * scale)),
        radius=5, fill=leaf_dk + (255,)
    )

    for side in (-1, 1):
        chx = cx + int(side * 47 * scale)
        chy = cy + int(20 * scale)
        draw.ellipse((chx - int(15 * scale), chy - int(9 * scale), chx + int(15 * scale), chy + int(9 * scale)), fill=cheek_col + (255,))

    return spr, cx, cy


def draw_star(draw, cx, cy, r, color):
    pts = [
        (cx, cy - r), (cx + r * 0.32, cy - r * 0.32),
        (cx + r, cy), (cx + r * 0.32, cy + r * 0.32),
        (cx, cy + r), (cx - r * 0.32, cy + r * 0.32),
        (cx - r, cy), (cx - r * 0.32, cy - r * 0.32),
    ]
    draw.polygon(pts, fill=color)


def draw_heart(draw, cx, cy, s, color):
    draw.ellipse((cx - s, cy - s * 0.6, cx, cy + s * 0.4), fill=color)
    draw.ellipse((cx, cy - s * 0.6, cx + s, cy + s * 0.4), fill=color)
    draw.polygon([(cx - s, cy), (cx + s, cy), (cx, cy + s * 1.15)], fill=color)


def wrap_text(draw, text, font, max_w, max_lines=2):
    words = text.split()
    lines = []
    cur = ""
    for w in words:
        test = (cur + " " + w).strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
        if len(lines) >= max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines


# Pre-rendered assets (computed once at startup!)
DAY_BG_IMG = build_day_bg()
NIGHT_BG_IMG = Image.new("RGBA", (SCREEN_W, SCREEN_H), NIGHT_BG + (255,))
SPRITES = {
    (1.88, False): build_berry_sprite(1.88, False),
    (1.88, True): build_berry_sprite(1.88, True),
    (1.62, False): build_berry_sprite(1.62, False),
    (1.62, True): build_berry_sprite(1.62, True),
}


def render_frame(state, t, dark, mouth_smooth):
    mode = state["mode"]
    mood = state["mood"]
    caption = (state.get("caption") or "").strip()
    song = (state.get("song_title") or "").strip()
    kid = (state.get("kid_name") or "").strip()

    img = (NIGHT_BG_IMG if dark else DAY_BG_IMG).copy()
    draw = ImageDraw.Draw(img)

    if dark:
        for idx, (sx, sy, sr) in enumerate([(70, 55, 4), (180, 95, 3), (620, 62, 4), (725, 130, 3), (110, 390, 3), (690, 370, 4)]):
            pulse = 0.5 + 0.5 * math.sin(t * 1.8 + idx * 1.3)
            c = int(70 + 60 * pulse)
            draw.ellipse((sx - sr, sy - sr, sx + sr, sy + sr), fill=(c, c, int(c * 0.8), 255))
        clock_col = NIGHT_CLOCK
        sub_col = NIGHT_TEXT
    else:
        clock_col = INK
        sub_col = (145, 108, 128)

    # Top-right clock (no top-left greeting)
    now = time.localtime()
    hour = now.tm_hour % 12 or 12
    time_str = f"{hour}:{now.tm_min:02d}"
    cfont = FONT_CLOCK_NIGHT if dark else FONT_CLOCK_CORNER
    tb = draw.textbbox((0, 0), time_str, font=cfont)
    draw.text((SCREEN_W - (tb[2] - tb[0]) - 28, 16), time_str, font=cfont, fill=clock_col + (255,))
    _TM["clock_x"] = SCREEN_W - (tb[2] - tb[0]) - 28

    fu_a, fu_frac = followup_cue(state, mode)   # follow-up window cue
    fu_on = fu_a > 0.01 and FOLLOWUP_CUE == "ring"
    halo_on = fu_a > 0.01 and FOLLOWUP_CUE != "ring"
    has_bottom_text = ((mode in ("speaking", "listening", "thinking", "music")) and bool(caption or song or mode in ("listening", "thinking")))
    scale = 1.62 if has_bottom_text else 1.88
    base_cy = 216 if has_bottom_text else 256
    cx = SCREEN_W // 2
    cy = base_cy

    # Idle micro-reactions
    reaction = "normal"
    if mode == "idle" and not dark:
        slot = int(t // 9) % 6
        if (t % 9) < 2.2:
            reaction = ["normal", "wink", "look_left", "giggle", "look_right", "silly"][slot]

    dx = 0
    if mode == "listening":
        cy += int(math.sin(t * 7.5) * 9 * scale)
    elif mode == "speaking":
        # Subtle bounce coupled to speech amplitude + rhythm!
        if mood == "excited":
            cy += int((-10 * mouth_smooth + math.sin(t * 8.0) * 6) * scale)
        elif mood == "silly":
            dx = int(math.sin(t * 8.5) * 10 * scale)
            cy += int((-6 * mouth_smooth + math.sin(t * 6.0) * 4) * scale)
        else:
            cy += int((-7 * mouth_smooth + math.sin(t * 5.0) * 3) * scale)
    elif mode == "music":
        dx = int(math.sin(t * 5.2) * 14 * scale)
        cy += int(abs(math.sin(t * 5.2)) * -12 * scale)
    elif mode == "thinking":
        cy += int(math.sin(t * 3.5) * 5 * scale)
    elif reaction == "giggle":
        cy += int(math.sin(t * 16.0) * 6 * scale)
    elif dark:
        cy += int(math.sin(t * 1.1) * 3 * scale)
    else:
        cy += int(math.sin(t * 2.0) * 4 * scale)

    # "What I heard" bubble: slide Strawberry left while the bubble is up
    heard_txt, heard_a = heard_bubble_state(state, t)
    target_off = HEARD_SHIFT if heard_a > 0.05 else 0.0
    _HEARD["off"] += (target_off - _HEARD["off"]) * 0.3
    if abs(_HEARD["off"] - target_off) < 1.0:
        _HEARD["off"] = target_off
    _HEARD["slide"] = (1.0 - abs(_HEARD["off"] - HEARD_SHIFT) / abs(HEARD_SHIFT)) if heard_a > 0.05 else _HEARD["slide"]
    cx += dx + int(_HEARD["off"])

    # Effects behind Strawberry
    # follow-up window: teal ring + mic badge + draining bar (distinct from the pink/yellow
    # wake-word ripples). Fades in/out; hidden at once if a follow-up is accepted (mode changes).
    if halo_on:
        # Approved cue: soft, slowly breathing pink halo (no text, no chime)
        pulse = 0.5 + 0.5 * math.sin(t * 2.0)
        rad = int((104 + pulse * 6) * scale)
        halo = (255, 196, 212, 255) if not dark else (92, 48, 64, 255)
        draw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), outline=halo, width=max(3, int(3 * scale)))
    # no pink/yellow ripples in listening mode any more; the edge glow is the one cue.
    if mode == "music":
        note_cols = [(255, 200, 50, 255), (86, 196, 255, 255), (105, 224, 125, 255), (255, 125, 180, 255)]
        if dark:
            note_cols = [(130, 105, 40, 255), (50, 100, 130, 255), (55, 115, 65, 255)]
        for i, (ndx, ndy) in enumerate([(-138, -62), (138, -72), (-150, 32), (146, 28)]):
            ny = cy + int((ndy + math.sin(t * 5.0 + i * 1.7) * 16) * scale)
            nx = cx + int(ndx * scale)
            c = note_cols[i % len(note_cols)]
            draw.ellipse((nx - 11, ny + 8, nx + 7, ny + 24), fill=c)
            draw.line((nx + 6, ny + 15, nx + 6, ny - 18), fill=c, width=5)
            draw.line((nx + 6, ny - 18, nx + 24, ny - 11), fill=c, width=6)

    if not dark:
        sh_w, sh_h = int(84 * scale), int(16 * scale)
        draw.ellipse((cx - sh_w, base_cy + int(102 * scale), cx + sh_w, base_cy + int(102 * scale) + sh_h), fill=(235, 200, 190, 255))

    # Fast C-level sprite paste for Strawberry body!
    spr, scx, scy = SPRITES[(scale, dark)]
    img.paste(spr, (cx - scx, cy - scy), spr)

    ink_col = NIGHT_INK if dark else INK
    cheek_col = NIGHT_CHEEK if dark else CHEEK_PINK
    white_col = (150, 145, 165) if dark else WHITE

    # Eyes
    eye_y = cy - int(8 * scale)
    eye_dx = int(33 * scale)
    blink = (int(t * 10) % 42) in (0, 1)

    if (dark and mode == "idle" and not fu_on) or mood == "sleepy":
        for side in (-1, 1):
            ex = cx + side * eye_dx
            draw.arc((ex - int(18 * scale), eye_y - int(8 * scale), ex + int(18 * scale), eye_y + int(16 * scale)),
                     15, 165, fill=ink_col + (255,), width=max(4, int(5 * scale)))
    elif mode == "music" or reaction == "giggle":
        for side in (-1, 1):
            ex = cx + side * eye_dx
            draw.arc((ex - int(18 * scale), eye_y - int(14 * scale), ex + int(18 * scale), eye_y + int(14 * scale)),
                     195, 345, fill=ink_col + (255,), width=max(5, int(6 * scale)))
    elif blink and mode == "idle":
        for side in (-1, 1):
            ex = cx + side * eye_dx
            draw.line((ex - int(15 * scale), eye_y, ex + int(15 * scale), eye_y), fill=ink_col + (255,), width=max(4, int(5 * scale)))
    else:
        er = int((17 if mode in ("listening", "speaking") and mood == "excited" else 15) * scale)
        px_off = int(-5 * scale) if mode == "thinking" else (int(-6 * scale) if reaction == "look_left" else (int(6 * scale) if reaction == "look_right" else 0))
        py_off = int(-5 * scale) if mode == "thinking" else 0
        for side in (-1, 1):
            ex = cx + side * eye_dx
            if (reaction == "wink" or (mood == "silly" and mode == "speaking")) and side == 1:
                draw.arc((ex - int(17 * scale), eye_y - int(10 * scale), ex + int(17 * scale), eye_y + int(14 * scale)),
                         195, 345, fill=ink_col + (255,), width=max(5, int(6 * scale)))
                continue
            draw.ellipse((ex - er, eye_y - er, ex + er, eye_y + er), fill=ink_col + (255,))
            draw.ellipse(
                (ex - er // 2 + px_off, eye_y - er // 2 - 2 + py_off,
                 ex - er // 2 + int(9 * scale) + px_off, eye_y - er // 2 + int(7 * scale) + py_off),
                fill=white_col + (255,)
            )
            draw.ellipse(
                (ex + int(3 * scale) + px_off, eye_y + int(3 * scale) + py_off,
                 ex + int(8 * scale) + px_off, eye_y + int(8 * scale) + py_off),
                fill=white_col + (255,)
            )

    # Smooth continuous lip-synced mouth
    my = cy + int(22 * scale)
    if mode == "speaking":
        m = mouth_smooth
        if m < 0.06:
            draw.arc((cx - int(22 * scale), my - int(7 * scale), cx + int(22 * scale), my + int(18 * scale)),
                     15, 165, fill=ink_col + (255,), width=max(5, int(6 * scale)))
        else:
            # Continuous smooth opening height & width
            w = int((16 + m * 14) * scale)
            h = int((8 + m * 28) * scale)
            draw.chord((cx - w, my - int(6 * scale), cx + w, my + h), 0, 180, fill=ink_col + (255,))
            if h > int(12 * scale):
                draw.chord((cx - int(w * 0.62), my + int(h * 0.34), cx + int(w * 0.62), my + h), 0, 180, fill=cheek_col + (255,))
    elif mode == "listening":
        draw.ellipse((cx - int(12 * scale), my, cx + int(12 * scale), my + int(18 * scale)), fill=ink_col + (255,))
    elif mode == "thinking":
        # a small smile set a little to one side reads as a curious "hmm!". The old 200-340
        # degree arc was the top of an ellipse, i.e. a frown.
        mx = cx + int(6 * scale)
        draw.arc((mx - int(15 * scale), my - int(4 * scale), mx + int(15 * scale), my + int(14 * scale)),
                 25, 155, fill=ink_col + (255,), width=max(4, int(5 * scale)))
    elif reaction == "silly" or (mood == "silly" and mode != "idle"):
        draw.arc((cx - int(24 * scale), my - int(8 * scale), cx + int(24 * scale), my + int(20 * scale)),
                 10, 170, fill=ink_col + (255,), width=max(5, int(6 * scale)))
        draw.chord((cx + int(2 * scale), my + int(6 * scale), cx + int(20 * scale), my + int(28 * scale)),
                   0, 180, fill=(255, 120, 150, 255))
        draw.arc((cx + int(2 * scale), my + int(6 * scale), cx + int(20 * scale), my + int(28 * scale)),
                 0, 180, fill=ink_col + (255,), width=3)
    elif dark and mode == "idle":
        draw.arc((cx - int(16 * scale), my - int(4 * scale), cx + int(16 * scale), my + int(14 * scale)),
                 20, 160, fill=ink_col + (255,), width=max(4, int(4 * scale)))
    else:
        draw.arc((cx - int(25 * scale), my - int(10 * scale), cx + int(25 * scale), my + int(24 * scale)),
                 15, 165, fill=ink_col + (255,), width=max(5, int(6 * scale)))

    # Floating fun extras
    if mode == "thinking":
        for i in range(3):
            ang = t * 3.0 + i * 2.1
            sx = cx + int(math.cos(ang) * 130 * scale)
            sy = cy - int(35 * scale) + int(math.sin(ang) * 30 * scale)
            draw_star(draw, sx, sy, int(12 * scale), (255, 215, 70, 255) if not dark else (140, 115, 45, 255))
    elif (mode == "speaking" and mood == "excited") or reaction == "giggle":
        draw_heart(draw, cx + int(108 * scale), cy - int(65 * scale) + int(math.sin(t * 6) * 8), int(13 * scale), (255, 100, 140, 255))
        draw_star(draw, cx - int(112 * scale), cy - int(52 * scale) + int(math.cos(t * 6) * 8), int(11 * scale), (255, 215, 70, 255))
    elif dark and mode == "idle" and not fu_on:
        for i, ch in enumerate(("z", "z", "Z")):
            ph = (t * 0.45 + i * 0.33) % 1.0
            zx = cx + int((68 + ph * 42 + i * 10) * scale)
            zy = cy - int((40 + ph * 60) * scale)
            draw.text((zx, zy), ch, font=FONT_Z, fill=NIGHT_TEXT + (255,))

    # Clean floating bottom caption / song title
    if mode == "listening":
        msg = "I'm listening!"
        bb = draw.textbbox((0, 0), msg, font=FONT_SONG)
        draw.text(((SCREEN_W - (bb[2] - bb[0])) // 2, 418), msg, font=FONT_SONG,
                  fill=((235, 58, 88) if not dark else (200, 120, 145)) + (255,))
    elif mode == "thinking":
        dots = "." * (int(t * 3) % 4)
        msg = f"Thinking{dots}"
        bb = draw.textbbox((0, 0), msg, font=FONT_SONG)
        draw.text(((SCREEN_W - (bb[2] - bb[0])) // 2, 418), msg, font=FONT_SONG,
                  fill=((130, 90, 220) if not dark else (170, 150, 220)) + (255,))
    elif mode == "speaking" and caption:
        lines = wrap_text(draw, caption, FONT_CAPTION, 730, 2)
        y0 = 412 if len(lines) == 1 else 396
        for idx, ln in enumerate(lines):
            bb = draw.textbbox((0, 0), ln, font=FONT_CAPTION)
            draw.text(((SCREEN_W - (bb[2] - bb[0])) // 2, y0 + idx * 34), ln, font=FONT_CAPTION,
                      fill=(INK if not dark else (200, 190, 220)) + (255,))
    elif mode == "music":
        msg = song or "Music Time!"
        lines = wrap_text(draw, msg, FONT_SONG, 730, 2)
        y0 = 412 if len(lines) == 1 else 396
        for idx, ln in enumerate(lines):
            bb = draw.textbbox((0, 0), ln, font=FONT_SONG)
            draw.text(((SCREEN_W - (bb[2] - bb[0])) // 2, y0 + idx * 36), ln, font=FONT_SONG,
                      fill=(INK if not dark else (205, 195, 225)) + (255,))

    # the teal screen edges are THE listening cue, the same in every mode.
    draw_timers(img, draw, dark, mode, t, load_timers())
    sd = swipe_drag()
    if sd:
        draw_swipe_bar(img, dark, *sd)
    draw_listen_glow(img, dark, t, mode, fu_a if fu_on else 0.0, fu_frac, followup_hearing(state))
    if cancel_shown(state, mode):
        draw_cancel_x(img, dark)
    if heard_txt and heard_a > 0.02:
        draw_heard_bubble(draw, heard_txt, heard_a, dark, kid, _HEARD["slide"])

    return img


# ---- "What I heard" speech bubble ---------------------------------------------
# assistant.py writes state "heard" (final transcript), optional "heard_partial", and
# "heard_ts" (epoch seconds). The bubble shows while listening/thinking, then fades
# HEARD_FADE_AFTER s after Strawberry starts speaking, or HEARD_MAX_AGE s after heard_ts.
HEARD_SHIFT = -170          # px Strawberry slides left to make room
HEARD_FADE_AFTER = 2.5      # s of speaking before the bubble starts fading
HEARD_FADE_LEN = 0.8
HEARD_MAX_AGE = 12.0
HEARD_BOX = (410, 96, 770, 380)   # bubble area (right side, under the corner clock, tail to bottom-right)
FONT_HEARD = load_font(36)
FONT_HEARD_SM = load_font(29)
_HEARD = {"off": 0.0, "speak_t0": None, "slide": 0.0}


def heard_bubble_state(state, t):
    """Return (text, alpha 0..1) for the heard bubble this frame."""
    mode = state.get("mode")
    if mode == "speaking":
        if _HEARD["speak_t0"] is None:
            _HEARD["speak_t0"] = t
    else:
        _HEARD["speak_t0"] = None
    if mode not in ("listening", "thinking", "speaking"):
        return "", 0.0
    txt = (state.get("heard") or state.get("heard_partial") or "").strip()
    if not txt:
        return "", 0.0
    try:
        age = time.time() - float(state.get("heard_ts") or 0)
    except (TypeError, ValueError):
        age = 0.0
    a = 1.0
    if age > HEARD_MAX_AGE:
        a = max(0.0, 1.0 - (age - HEARD_MAX_AGE) / HEARD_FADE_LEN)
    if _HEARD["speak_t0"] is not None:
        sp = t - _HEARD["speak_t0"] - HEARD_FADE_AFTER
        if sp > 0:
            a = min(a, max(0.0, 1.0 - sp / HEARD_FADE_LEN))
    return txt, a


# follow-up ("still listening") cue. assistant.py writes followup_until (epoch secs) after an
# answer; 0 closes it early. Window start is when we first see a new value.
# "halo" = the shipped pink halo. "ring" = the new teal ring + mic pill + draining bar (the default).
FOLLOWUP_CUE = "ring"
FU_TEAL_DAY = (38, 170, 160)
FU_TEAL_NIGHT = (40, 120, 112)
FU_FADE_IN = 0.3
FU_FADE_OUT = 0.6
_FU = {"until": 0.0, "start": 0.0, "end_t": None, "visible": False}


def followup_cue(state, mode):
    """-> (alpha 0..1, fraction of the window left 0..1)."""
    now = time.time()
    fu = float(state.get("followup_until") or 0)
    if mode not in ("idle", "image"):
        _FU.update(until=0.0, end_t=None, visible=False)
        return 0.0, 0.0
    if fu > now:
        if fu != _FU["until"]:
            if _FU["until"] <= now or _FU["end_t"] is not None:
                _FU["start"] = now
            _FU["until"] = fu
        _FU["end_t"] = None
        span = max(0.5, fu - _FU["start"])
        a = min(1.0, (now - _FU["start"]) / FU_FADE_IN)
        _FU["visible"] = True
        return a, max(0.0, min(1.0, (fu - now) / span))
    if _FU["until"] > 0.0:
        if _FU["end_t"] is None:
            _FU["end_t"] = now
        a = 1.0 - (now - _FU["end_t"]) / FU_FADE_OUT
        if a > 0:
            _FU["visible"] = True
            return a, 0.0
        _FU.update(until=0.0, end_t=None)
    _FU["visible"] = False
    return 0.0, 0.0


FU_GLOW_W = 72         # px the edge glow reaches into the screen at its loudest (the held-frame border)
FU_GLOW_LEVELS = 12
_FU_GLOW = {}
# strawberry pink. The old teal (60, 215, 200) was about 1.6:1 against the cream day background;
# this pink is about 3.6:1 and reads as "Strawberry", the same family as the "I'm listening!" caption.
GLOW_DAY, GLOW_NIGHT = (240, 38, 128), (225, 60, 140)


def _edge_glow_strips(dark, level):
    """Four cached RGBA strips (top, bottom, left, right) of a pink glow that is brightest at the
    screen edge and fades inward. Louder = more opaque and wider (36 to 72 px). Only the strips are
    composited, so it stays cheap per frame; at most 2 x 12 strip sets are ever built."""
    key = (dark, level)
    if key in _FU_GLOW:
        return _FU_GLOW[key]
    W = FU_GLOW_W
    w = int(36 + 36 * level / FU_GLOW_LEVELS)
    col = GLOW_DAY if not dark else GLOW_NIGHT
    amax = (250 if not dark else 205) * (0.35 + 0.65 * level / FU_GLOW_LEVELS)
    mask = Image.new("L", (SCREEN_W, SCREEN_H), 0)
    md = ImageDraw.Draw(mask)
    for i in range(w):  # concentric rectangles, alpha falls off with distance from the edge
        md.rectangle((i, i, SCREEN_W - 1 - i, SCREEN_H - 1 - i), outline=int(amax * (1 - i / w) ** 1.3))
    full = Image.new("RGBA", (SCREEN_W, SCREEN_H), col + (0,))
    full.putalpha(mask)
    strips = [(full.crop((0, 0, SCREEN_W, W)), (0, 0)),
              (full.crop((0, SCREEN_H - W, SCREEN_W, SCREEN_H)), (0, SCREEN_H - W)),
              (full.crop((0, W, W, SCREEN_H - W)), (0, W)),
              (full.crop((SCREEN_W - W, W, SCREEN_W, SCREEN_H - W)), (SCREEN_W - W, W))]
    _FU_GLOW[key] = strips
    return strips


def draw_edge_glow(img, dark, intensity):
    level = max(0, min(FU_GLOW_LEVELS, int(round(intensity * FU_GLOW_LEVELS))))
    if level == 0:
        return
    for strip, dest in _edge_glow_strips(dark, level):
        img.alpha_composite(strip, dest=dest)


def followup_hearing(state):
    """assistant.py is recording a follow-up burst (followup_hearing, window stretched)."""
    return bool(state.get("followup_hearing")) and float(state.get("followup_until") or 0) > time.time()


def draw_listen_glow(img, dark, t, mode, fu_a, fu_frac, hearing=False):
    """One "I'm listening" cue for every screen, readable across the room the
    whole time the mic is open, and it follows their voice: brighter and wider the louder the child talks
    (fast attack, slow release), never below a clearly visible base while the mic is open.
    Rest of the follow-up window: a slightly lower base that fades as the window runs out."""
    v = mic_envelope()
    if mode == "listening" or hearing:
        draw_edge_glow(img, dark, 0.5 + 0.5 * v)
    elif fu_a > 0.01:
        draw_edge_glow(img, dark, fu_a * (0.38 + 0.12 * fu_frac + 0.5 * v))


MIC_LEVEL_FILE = "/run/strawberry/mic"   # "<rms> <epoch>" from assistant.py, one per 100 ms mic chunk
MIC_LO, MIC_HI = 60.0, 1500.0            # room tone .. loud speech near the clock (16-bit RMS)
_MIC = {"env": 0.0, "t": 0.0}


def mic_level():
    """0..1 on a log scale between MIC_LO and MIC_HI; 0 when the value is stale (mic closed)."""
    try:
        with open(MIC_LEVEL_FILE, "rb") as f:
            rms, ts = f.read(32).split()[:2]
        rms, ts = float(rms), float(ts)
    except Exception:
        return 0.0
    if time.time() - ts > 0.4 or rms <= MIC_LO:
        return 0.0
    return min(1.0, math.log(rms / MIC_LO) / math.log(MIC_HI / MIC_LO))


def mic_envelope():
    """Smoothed mic level for the glow: rises within ~0.1 s, falls over ~0.6 s."""
    now = time.monotonic()
    dt = min(0.25, max(0.0, now - _MIC["t"]))
    _MIC["t"] = now
    x, e = mic_level(), _MIC["env"]
    k = 1.0 - math.exp(-dt / (0.05 if x > e else 0.35))
    _MIC["env"] = e + (x - e) * k
    return _MIC["env"]



# a big X in the top-left corner while the mic is open (wake listening, follow-up window).
# Tapping it sends "cancel": assistant.py drops the question and resumes whatever was paused.
CANCEL_C = (92, 92)       # centre, landscape px (the clock sits top-right, nothing else is top-left)
CANCEL_R = 52             # drawn radius
CANCEL_HIT = 130          # tap radius: generous, small fingers
_CANCEL = {}


def _cancel_sprite(dark):
    if dark in _CANCEL:
        return _CANCEL[dark]
    d = 2 * CANCEL_R + 8
    sp = Image.new("RGBA", (d, d), (0, 0, 0, 0))
    g = ImageDraw.Draw(sp)
    c = d // 2
    disc = (255, 255, 255, 235) if not dark else (70, 62, 88, 235)
    ring = (225, 70, 95, 255) if not dark else (200, 80, 110, 255)
    g.ellipse((c - CANCEL_R, c - CANCEL_R, c + CANCEL_R, c + CANCEL_R), fill=disc, outline=ring, width=5)
    k = int(CANCEL_R * 0.46)
    for a, b in (((c - k, c - k), (c + k, c + k)), ((c - k, c + k), (c + k, c - k))):
        g.line((a, b), fill=ring, width=13)
        for x, y in (a, b):
            g.ellipse((x - 6, y - 6, x + 6, y + 6), fill=ring)  # round line ends
    _CANCEL[dark] = (sp, (CANCEL_C[0] - c, CANCEL_C[1] - c))
    return _CANCEL[dark]


def cancel_shown(state, mode):
    if not CANCEL_X:
        return False  # the edge swipe replaced the X
    """The X is up while the mic is open for them (wake listening, the follow-up window) and while an answer
    is worked out, spoken or shown."""
    return mode in ("listening", "thinking", "speaking", "image") or _FU["visible"] or followup_hearing(state)


def draw_cancel_x(img, dark):
    sp, dest = _cancel_sprite(dark)
    img.alpha_composite(sp, dest=dest)


def touch_to_screen(tx, ty):
    """Touch reports portrait panel px (0..480, 0..800), like fb0; blit_frame turns the landscape
    image 90 degrees clockwise, so landscape x = panel y and landscape y = 479 - panel x."""
    return ty, SCREEN_H - 1 - tx


def in_cancel(lx, ly):
    return (lx - CANCEL_C[0]) ** 2 + (ly - CANCEL_C[1]) ** 2 <= CANCEL_HIT ** 2


# ---------------------------------------------------------------------------------------------
# timers and alarms on screen. timers.py rewrites TIMERS_FILE only when something changes,
# so the file is stat'ed at most 4 times a second and parsed only when its mtime moves.
# ---------------------------------------------------------------------------------------------
TIMERS_FILE = "/run/strawberry/timers"
_TM = {"t": 0.0, "mtime": None, "data": {"items": [], "ringing": None}, "clock_x": 640}
FONT_TIMER = load_font(50)
FONT_RING = load_font(52)
TM_RING_C = (125, 252)    # big countdown ring, left of Strawberry in the idle face
TM_RING_R = 92
TM_RING_W = 13


def load_timers():
    now = time.monotonic()
    if now - _TM["t"] < 0.25:
        return _TM["data"]
    _TM["t"] = now
    try:
        mt = os.stat(TIMERS_FILE).st_mtime
    except OSError:
        _TM["mtime"], _TM["data"] = None, {"items": [], "ringing": None}
        return _TM["data"]
    if mt != _TM["mtime"]:
        try:
            with open(TIMERS_FILE) as f:
                d = json.load(f)
            _TM["data"] = {"items": d.get("items") or [], "ringing": d.get("ringing")}
            _TM["mtime"] = mt
        except Exception:
            pass
    return _TM["data"]


def next_timer(tm):
    """-> (seconds left, total) of the timer that ends first, or None."""
    ts = [i for i in tm["items"] if i.get("kind") == "timer" and i.get("ends")]
    if not ts:
        return None
    it = min(ts, key=lambda i: i["ends"])
    return max(0.0, it["ends"] - time.time()), max(1, int(it.get("total") or 1))


def next_alarm(tm):
    al = [i for i in tm["items"] if i.get("kind") == "alarm" and i.get("at")]
    return min(al, key=lambda i: i["at"]) if al else None


def fmt_left(s):
    s = int(math.ceil(s))
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_hhmm(hhmm):
    try:
        h, m = (int(x) for x in hhmm.split(":"))
    except Exception:
        return hhmm or ""
    return f"{h % 12 or 12}:{m:02d}"


def _tm_cols(dark):
    if dark:
        return (58, 40, 58), (170, 72, 96), NIGHT_CLOCK, (40, 30, 46)
    return (255, 214, 224), BERRY_RED, INK, (255, 255, 255)


_TM_TRACK = {}


def _tm_track(dark):
    """The ring's static grey track and inner disc, drawn once per palette."""
    if dark not in _TM_TRACK:
        track, _, _, disc = _tm_cols(dark)
        n = 2 * (TM_RING_R + 4)
        spr = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        d = ImageDraw.Draw(spr)
        c = n // 2
        d.ellipse((c - TM_RING_R + TM_RING_W, c - TM_RING_R + TM_RING_W, c + TM_RING_R - TM_RING_W, c + TM_RING_R - TM_RING_W),
                  fill=disc + ((150,) if not dark else (255,)))
        d.ellipse((c - TM_RING_R, c - TM_RING_R, c + TM_RING_R, c + TM_RING_R), outline=track + (255,), width=TM_RING_W)
        _TM_TRACK[dark] = spr
    return _TM_TRACK[dark]


def _bell(draw, x, y, s, col, ink):
    """A small bell, top at (x, y), s = height in px."""
    w = s * 0.9
    draw.ellipse((x - s * 0.09, y, x + s * 0.09, y + s * 0.16), fill=col + (255,))
    draw.chord((x - w * 0.36, y + s * 0.1, x + w * 0.36, y + s * 0.7), 180, 360, fill=col + (255,))
    draw.polygon([(x - w * 0.36, y + s * 0.39), (x - w * 0.5, y + s * 0.8), (x + w * 0.5, y + s * 0.8),
                  (x + w * 0.36, y + s * 0.39)], fill=col + (255,))
    draw.rounded_rectangle((x - w * 0.52, y + s * 0.74, x + w * 0.52, y + s * 0.86), radius=max(1, int(s * 0.05)),
                           fill=col + (255,))
    draw.ellipse((x - s * 0.11, y + s * 0.8, x + s * 0.11, y + s * 1.0), fill=ink + (255,))


def _badge(draw, right, top, text, dark, bell=False):
    """A small pill with text (and a bell for alarms), right-aligned at `right`."""
    track, arc, ink, disc = _tm_cols(dark)
    tw = int(draw.textlength(text, font=FONT_SONG))
    w = tw + 32 + (30 if bell else 0)
    x0 = right - w
    draw.rounded_rectangle((x0, top, right, top + 44), radius=22, fill=(disc if dark else (255, 236, 240)) + (235,),
                           outline=arc + (255,), width=3)
    tx = x0 + 16
    if bell:
        _bell(draw, tx + 11, top + 9, 24, arc, ink)
        tx += 30
    draw.text((tx, top + 4), text, font=FONT_SONG, fill=ink + (255,))


def draw_timers(img, draw, dark, mode, t, tm):
    """Idle: the big countdown ring left of Strawberry and the alarm bell bottom-left. Other face modes
    (speaking, listening, thinking, music): a small badge left of the corner clock."""
    nt, al = next_timer(tm), next_alarm(tm)
    if nt is None and al is None:
        return
    if mode == "idle":
        if nt is not None:
            left, total = nt
            track, arc, ink, _ = _tm_cols(dark)
            spr = _tm_track(dark)
            cx, cy = TM_RING_C
            img.alpha_composite(spr, (cx - spr.width // 2, cy - spr.height // 2))
            frac = max(0.0, min(1.0, left / total))
            w = TM_RING_W
            if left <= 10.5:  # gentle pulse in the last 10 s
                p = 0.5 + 0.5 * math.sin(t * 2 * math.pi * 1.2)
                w = int(TM_RING_W + 7 * p)
            if frac > 0.003:
                r = TM_RING_R
                draw.arc((cx - r, cy - r, cx + r, cy + r), -90, -90 + 360 * frac, fill=arc + (255,), width=w)
            txt = fmt_left(left)
            f = FONT_TIMER if len(txt) <= 5 else FONT_SONG
            bb = draw.textbbox((0, 0), txt, font=f)
            draw.text((cx - (bb[2] - bb[0]) // 2 - bb[0], cy - (bb[3] - bb[1]) // 2 - bb[1]), txt, font=f, fill=ink + (255,))
        if al is not None:
            _badge(draw, 24 + 170, SCREEN_H - 66, fmt_hhmm(al.get("hhmm", "")), dark, bell=True)
        return
    txt = fmt_left(nt[0]) if nt is not None else fmt_hhmm(al.get("hhmm", ""))
    _badge(draw, _TM["clock_x"] - 16, 20, txt, dark, bell=nt is None)


def picture_badge_text(tm):
    nt = next_timer(tm)
    return fmt_left(nt[0]) if nt is not None else ""


def draw_picture_badge(img, dark, text):
    _badge(ImageDraw.Draw(img), SCREEN_W - 20, 20, text, dark)


_RING_BG = {}
_RING_BELL = {}


def render_ring_screen(ring, dark, t):
    """Something is ringing: Strawberry bounces next to a swinging bell. Tap anywhere to stop."""
    kind = ring.get("kind", "timer")
    title = "Timer's done!" if kind == "timer" else f"It's {fmt_hhmm(ring.get('hhmm', ''))}!"
    key = (title, dark)
    if key not in _RING_BG:
        _RING_BG.clear()
        bg = (NIGHT_BG_IMG if dark else DAY_BG_IMG).copy()
        d = ImageDraw.Draw(bg)
        _, arc, ink, _ = _tm_cols(dark)
        bb = d.textbbox((0, 0), title, font=FONT_RING)
        d.text(((SCREEN_W - (bb[2] - bb[0])) // 2, 360), title, font=FONT_RING, fill=ink + (255,))
        hint = "Tap to stop"
        hw = d.textlength(hint, font=FONT_SMALL)
        d.text(((SCREEN_W - hw) // 2, 428), hint, font=FONT_SMALL, fill=(NIGHT_TEXT if dark else (145, 108, 128)) + (255,))
        _RING_BG[key] = bg
    if dark not in _RING_BELL:
        spr = Image.new("RGBA", (240, 240), (0, 0, 0, 0))
        _bell(ImageDraw.Draw(spr), 120, 20, 170, (255, 196, 64) if not dark else (150, 118, 50),
              _tm_cols(dark)[2])
        _RING_BELL[dark] = spr
        _RING_BELL[("berry", dark)] = build_berry_sprite(1.3, dark)
    img = _RING_BG[key].copy()
    spr, scx, scy = _RING_BELL[("berry", dark)]
    hop = abs(math.sin(t * 4.2))
    bx, by = 300, 196 - int(22 * hop)
    img.alpha_composite(spr, (bx - scx, by - scy))
    d = ImageDraw.Draw(img)
    ink = NIGHT_INK if dark else INK
    s = 1.3
    for side in (-1, 1):  # happy closed eyes and a big open smile
        ex, ey = bx + side * int(33 * s), by - int(8 * s)
        d.arc((ex - int(17 * s), ey - int(8 * s), ex + int(17 * s), ey + int(16 * s)), 200, 340, fill=ink + (255,), width=7)
    d.chord((bx - int(26 * s), by + int(14 * s), bx + int(26 * s), by + int(50 * s)), 0, 180, fill=ink + (255,))
    ang = 22 * math.sin(t * 7.0)
    bell = _RING_BELL[dark].rotate(ang, resample=Image.BICUBIC, center=(120, 20))
    img.alpha_composite(bell, (470, 50))
    return img


# ---------------------------------------------------------------------------------------------
# a swipe in from the left or right edge cancels (replaces the X, which was in the way).
# Starts within SWIPE_EDGE px of an edge, travels SWIPE_MIN px inward within SWIPE_MAX_T s, mostly
# sideways. Fires the moment it qualifies; the finger's lift is then not a tap.
# ---------------------------------------------------------------------------------------------
CANCEL_X = False          # the X button, replaced by the edge swipe
SWIPE_EDGE = 60
SWIPE_MIN = 150
SWIPE_MAX_T = 0.6
SWIPE_SLOPE = 0.8         # |dy| may be at most 0.8 x the inward travel
SWIPE_NOTAP = 60          # an edge drag this far in is a drag, not a tap, even when it doesn't fire
_SW = {"down_t": None, "x0": 0, "y0": 0, "x": 0, "edge": 0, "fired": False}
_SW_BAR = {}


def swipe_down_reset():
    _SW.update(down_t=None, fired=False, edge=0)


def swipe_track(lx, ly, now):
    """Called on every touch report while the finger is down. True once, when the swipe qualifies."""
    if _SW["down_t"] is None:
        edge = -1 if lx <= SWIPE_EDGE else (1 if lx >= SCREEN_W - 1 - SWIPE_EDGE else 0)
        _SW.update(down_t=now, x0=lx, y0=ly, x=lx, edge=edge, fired=False)
        return False
    _SW["x"] = lx
    if _SW["fired"] or not _SW["edge"]:
        return False
    travel = (lx - _SW["x0"]) * -_SW["edge"]
    if travel >= SWIPE_MIN and now - _SW["down_t"] <= SWIPE_MAX_T and abs(ly - _SW["y0"]) <= travel * SWIPE_SLOPE:
        _SW["fired"] = True
        return True
    return False


def swipe_depth():
    return (_SW["x"] - _SW["x0"]) * -_SW["edge"] if _SW["down_t"] is not None and _SW["edge"] else 0


def swipe_drag():
    """-> (edge -1 | 1, depth px) while a finger drags in from an edge, else None."""
    d = swipe_depth()
    if d < 10 or _SW["fired"] or time.monotonic() - _SW["down_t"] > SWIPE_MAX_T + 0.5:
        return None
    return _SW["edge"], int(d)


def draw_swipe_bar(img, dark, edge, depth):
    """Soft strawberry-pink glow, brightest at the edge, fading out at the finger."""
    d = max(16, min(SWIPE_MIN + 60, depth + 30)) // 16 * 16
    key = (dark, edge, d)
    if key not in _SW_BAR:
        if len(_SW_BAR) > 40:
            _SW_BAR.clear()
        col = (255, 122, 142) if not dark else (150, 60, 82)
        strip = Image.new("RGBA", (d, SCREEN_H), col + (0,))
        ramp = Image.linear_gradient("L").rotate(-90).resize((d, SCREEN_H))  # 255 at x=0 -> 0 at x=d
        strip.putalpha(ramp.point(lambda v: int(v * 0.75)))
        _SW_BAR[key] = strip if edge < 0 else strip.transpose(Image.FLIP_LEFT_RIGHT)
    strip = _SW_BAR[key]
    img.alpha_composite(strip, (0, 0) if edge < 0 else (SCREEN_W - d, 0))


def _mix(c, bg, a):
    return tuple(int(bg[i] + (c[i] - bg[i]) * a) for i in range(3)) + (255,)


def _draw_mic(draw, x, y, col):
    """Small microphone glyph, top-left at (x, y), about 18x26 px."""
    draw.rounded_rectangle((x + 4, y, x + 14, y + 15), radius=5, fill=col)
    draw.arc((x, y + 5, x + 18, y + 21), 0, 180, fill=col, width=3)
    draw.line((x + 9, y + 21, x + 9, y + 26), fill=col, width=3)
    draw.line((x + 4, y + 26, x + 14, y + 26), fill=col, width=3)


def draw_heard_bubble(draw, text, a, dark, kid="", slide=1.0):
    """the child's side of the chat: cream bubble on the right, tail toward the viewer
    (bottom-right corner), mic icon + "<kid> said". Slides in from the right edge."""
    x0, y0, x1, y1 = HEARD_BOX
    pad = 24
    body = "\u201c" + text[:1].upper() + text[1:] + "\u201d"
    font = FONT_HEARD
    lines = wrap_text(draw, body, font, x1 - x0 - 2 * pad, 4)
    if len(lines) > 3:
        font = FONT_HEARD_SM
        lines = wrap_text(draw, body, font, x1 - x0 - 2 * pad, 4)
    lh = int(font.size * 1.22) if hasattr(font, "size") else 34
    label_h = 34
    box_h = label_h + len(lines) * lh + 2 * pad - 8
    by1 = y1
    by0 = max(y0, by1 - box_h)
    # Ease-out slide from the right screen edge
    sx = int((1.0 - slide) ** 2 * (SCREEN_W - x0 + 30))
    x0s, x1s = x0 + sx, x1 + sx
    if dark:
        bg, fill, ink, edge, lab = (8, 6, 12), (58, 52, 44), (205, 196, 178), (92, 82, 66), (150, 140, 120)
    else:
        bg, fill, ink, edge, lab = (255, 236, 226), (255, 250, 238), INK, (226, 210, 186), (150, 128, 110)
    f, e, k, lc = _mix(fill, bg, a), _mix(edge, bg, a), _mix(ink, bg, a), _mix(lab, bg, a)
    # Tail from the bottom-right corner pointing down-right, off screen toward the person
    tail = [(x1s - 70, by1 - 4), (x1s + 12, by1 + 46), (x1s - 26, by1 - 4)]
    draw.polygon(tail, fill=f, outline=e)
    draw.rounded_rectangle((x0s, by0, x1s, by1), radius=26, fill=f, outline=e, width=2)
    draw.line((x1s - 67, by1 - 1, x1s - 29, by1 - 1), fill=f, width=4)  # merge tail into the bubble
    _draw_mic(draw, x0s + pad, by0 + pad - 6, lc)
    draw.text((x0s + pad + 28, by0 + pad - 6), "I heard", font=FONT_SMALL, fill=lc)
    for i, ln in enumerate(lines):
        draw.text((x0s + pad, by0 + pad + label_h - 8 + i * lh), ln, font=font, fill=k)


_PIC_CACHE = {"key": None, "img": None}


def render_image_screen(state, dark_mode):
    """Full-screen picture from media.py with its caption (no badge).

    Built once per (picture, dark_mode) and cached, so the frame loop just reuses it.
    Returns None if the picture can't be read (the caller then draws the face).
    """
    path = state.get("image_path") or ""
    dark_native = bool(state.get("image_dark_ts") and state.get("image_dark_ts") == state.get("image_ts"))
    key = (path, state.get("image_ts"), dark_mode, dark_native)
    if _PIC_CACHE["key"] == key:
        return _PIC_CACHE["img"]
    img = None
    try:
        base = Image.open(path).convert("RGB")
        if base.size != (SCREEN_W, SCREEN_H):
            base = base.resize((SCREEN_W, SCREEN_H), Image.BILINEAR)
        if dark_mode and not dark_native:
            base = base.point(lambda v: int(v * 0.35))  # dim for the dark room / bedtime
        img = base.convert("RGBA")
        d = ImageDraw.Draw(img)
        cap = (state.get("image_caption") or "").strip()
        if cap:
            cap = cap[:1].upper() + cap[1:] + "!"
            tw = int(d.textlength(cap, font=FONT_CAPTION))
            x0 = (SCREEN_W - tw) // 2 - 22
            y0 = SCREEN_H - 62
            pill = (40, 30, 50, 255) if dark_mode else (255, 255, 255, 255)
            txt = NIGHT_TEXT if dark_mode else INK
            d.rounded_rectangle((x0, y0, x0 + tw + 44, y0 + 46), radius=23, fill=pill)
            d.text((x0 + 22, y0 + 6), cap, font=FONT_CAPTION, fill=txt)
    except Exception:
        img = None
    _PIC_CACHE["key"], _PIC_CACHE["img"] = key, img
    return img


def main():
    fd, mm, vinfo = open_fb()
    touch_fd = os.open(TOUCH_DEV, os.O_RDONLY | os.O_NONBLOCK)
    was_down = False
    last_tap = 0.0
    touch_xy = [0, 0]  # last reported finger position, portrait panel px
    dark_mode = False
    last_active_wake = 0.0
    prev_mode = "idle"
    mouth_smooth = 0.0
    last_pic = None
    blank_shown = False
    held_video, was_paused = False, False
    held_pic = None  # the picture stays up while the child talks to Strawberry over it
    last_badge = None

    try:
        while True:
            frame_t0 = time.monotonic()
            hb_beat("ui", allow=45)  # a frozen frame loop is restarted by sv.sh
            state = load_state()
            mode = state["mode"]
            tm = load_timers()
            ringing = tm.get("ringing")

            bl = read_backlight()
            light = read_light()
            if state.get("bedtime"):
                dark_mode = True
            elif light is not None:
                # Palette follows the room light (brightness.py has the hysteresis), not the
                # backlight, which also dips for idle dimming.
                dark_mode = bool(light.get("dark_room"))
            elif not dark_mode and bl <= 32:
                dark_mode = True
            elif dark_mode and bl >= 48:
                dark_mode = False
            screen_dimmed = bool(light and light.get("dimmed"))

            if mode != "idle" and (prev_mode == "idle" or (frame_t0 - last_active_wake > 7.5)):
                wake_screen()
                last_active_wake = frame_t0
            was_mode, prev_mode = prev_mode, mode

            if mode == "speaking":
                raw_m = read_mouth()
                mouth_smooth = mouth_smooth * 0.35 + raw_m * 0.65
            else:
                mouth_smooth = 0.0

            pic = render_image_screen(state, dark_mode) if mode == "image" else None
            if mode == "image":
                held_pic = pic
            elif mode == "listening" and was_mode == "video":
                held_pic = grab_fb_frame(mm)  # wake word paused the video: glow over the frozen frame
                held_video = True
            elif (mode == "listening" and held_video and held_pic is not None
                  and state.get("video_paused") and not was_paused):
                # the pump may have drawn one more frame before SIGSTOP. Take the frozen frame
                # again, inside the glow border only (our own glow frames may be on screen already).
                fr = grab_fb_frame(mm)
                b = FU_GLOW_W
                if fr is not None:
                    held_pic.paste(fr.crop((b, b, SCREEN_W - b, SCREEN_H - b)), (b, b))
                pic = held_pic
            elif mode != "listening":
                held_pic = None
                held_video = False
            elif held_pic is not None:
                pic = held_pic  # wake word over a picture: keep it, glow the edges
            was_paused = bool(state.get("video_paused"))
            fu_a, fu_frac = followup_cue(state, mode) if pic is not None else (0.0, 0.0)
            glow = pic is not None and (mode == "listening" or fu_a > 0.01)
            if not (bl == 0 and mode == "idle"):
                blank_shown = False
            if mode != "image":
                last_pic = None
            if ringing:  # the ring screen covers everything until it is dismissed
                if frame_t0 - last_active_wake > 7.5:
                    wake_screen()
                    last_active_wake = frame_t0
                rimg = render_ring_screen(ringing, dark_mode, frame_t0)
                sd = swipe_drag()
                if sd:
                    draw_swipe_bar(rimg, dark_mode, *sd)
                blit_frame(fd, mm, vinfo, rimg)
                last_pic, blank_shown, last_badge = None, False, None
                target_dt = 0.07
            elif mode == "video":
                # media.py owns the framebuffer and writes video frames itself; we only watch for taps.
                # mtkfb runs in decouple mode, so the panel only shows what fb0 holds after a pan
                # (the trigger that copies fb0 to the scan-out buffer). media.py never pans, so without
                # this the "Finding your video..." face stayed up while the video's sound played.
                # 20 Hz is above the video's 10-15 fps.
                pan_display(fd, vinfo)
                target_dt = 0.05
            elif glow:
                frame = pic.copy()
                draw_listen_glow(frame, dark_mode, frame_t0, mode, fu_a, fu_frac, followup_hearing(state))
                if cancel_shown(state, mode):
                    draw_cancel_x(frame, dark_mode)
                sd = swipe_drag()
                if sd:
                    draw_swipe_bar(frame, dark_mode, *sd)
                blit_frame(fd, mm, vinfo, frame)
                last_pic = None  # re-blit the clean picture once the glow ends
                target_dt = 0.05 if mode == "listening" else 0.08
            elif pic is not None:
                badge = picture_badge_text(tm)  # a running timer shows in the corner
                sd = swipe_drag()
                badge_key = (badge, sd and (sd[0], sd[1] // 16))
                if pic is not last_pic or badge_key != last_badge:  # static picture: blit when it changes
                    xshow = cancel_shown(state, mode)
                    if xshow or badge or sd:
                        xf = pic.copy()
                        if xshow:  # the X closes the picture too
                            draw_cancel_x(xf, dark_mode)
                        if badge:
                            draw_picture_badge(xf, dark_mode, badge)
                        if sd:
                            draw_swipe_bar(xf, dark_mode, *sd)
                        blit_frame(fd, mm, vinfo, xf)
                    else:
                        blit_frame(fd, mm, vinfo, pic)
                    last_pic, last_badge = pic, badge_key
                target_dt = 0.1
            elif bl == 0 and mode == "idle":
                if not blank_shown:  # backlight is off: blit black once, then just wait for touch
                    blit_frame(fd, mm, vinfo, NIGHT_BG_IMG)
                    blank_shown = True
                target_dt = 0.5
            else:
                img = render_frame(state, frame_t0, dark_mode, mouth_smooth)
                blit_frame(fd, mm, vinfo, img)
                # Silky ~25 FPS while active, calm 10 FPS when idle so CPU stays wide open!
                if mode in ("speaking", "listening", "music", "thinking"):
                    target_dt = 0.04   # ~25 FPS!
                elif _FU["visible"]:
                    target_dt = 0.06   # ~16 FPS so the bar drains smoothly
                elif screen_dimmed:
                    target_dt = 0.25   # ~4 FPS while the screen is idle-dimmed
                elif not dark_mode:
                    target_dt = 0.14   # ~7 FPS gentle breathing & reactions (keeps idle CPU down)
                else:
                    target_dt = 0.25   # ~4 FPS ultra-light night breathing
                nt = next_timer(tm)
                if nt is not None and nt[0] <= 11 and mode == "idle":
                    target_dt = min(target_dt, 0.08)  # smooth pulse in the last 10 s

            end_t = frame_t0 + target_dt
            polled = False
            while True:
                rem = end_t - time.monotonic()
                # always look at the touch fd at least once per frame. At 25 FPS (music, speaking)
                # a busy clock overran the 40 ms frame, rem was <= 0 before the first select, and taps
                # sat unread in the kernel queue until the mode went idle (then sent "talk").
                if rem <= 0 and polled:
                    break
                polled = True
                r, _, _ = select.select([touch_fd], [], [], max(0.0, rem))
                if not r:
                    break
                try:
                    data = os.read(touch_fd, 24 * 16)
                except BlockingIOError:
                    break
                for off in range(0, len(data) - 23, 24):
                    _, _, ev_type, ev_code, ev_val = struct.unpack_from("<QQHHi", data, off)
                    if ev_type == 3 and ev_code in (0, 53):      # ABS_X / ABS_MT_POSITION_X
                        touch_xy[0] = ev_val
                    elif ev_type == 3 and ev_code in (1, 54):    # ABS_Y / ABS_MT_POSITION_Y
                        touch_xy[1] = ev_val
                    if ev_type == 0 and ev_code == 0 and was_down:  # SYN_REPORT: one finger position
                        now_m = time.monotonic()
                        slx, sly = touch_to_screen(*touch_xy)
                        if swipe_track(slx, sly, now_m):  # edge swipe = cancel
                            wake_screen()
                            print(f"[SWIPE] {time.strftime('%H:%M:%S')} from {'left' if _SW['edge'] < 0 else 'right'} "
                                  f"x {_SW['x0']}->{slx} in {now_m - _SW['down_t']:.2f}s mode={mode} "
                                  f"-> {'dismiss' if ringing else 'cancel'}", flush=True)
                            send_cmd("dismiss" if ringing else "cancel")
                            end_t = 0
                        elif swipe_drag() and end_t > now_m + 0.05:
                            end_t = now_m + 0.05  # redraw the drag bar soon
                    if ev_type == 1 and ev_code == 330:
                        if ev_val == 1 and not was_down:
                            was_down = True
                            swipe_down_reset()
                        elif ev_val == 0 and was_down:
                            was_down = False
                            now_m = time.monotonic()
                            swiped = _SW["fired"] or swipe_depth() >= SWIPE_NOTAP
                            swipe_down_reset()
                            if swiped:  # a swipe (or a long edge drag) is not a tap
                                last_tap = now_m
                                end_t = 0
                                continue
                            if now_m - last_tap < 0.4:
                                continue
                            last_tap = now_m
                            wake_screen()
                            if ringing:  # any tap stops the ringing, nothing else
                                print(f"[TAP] {time.strftime('%H:%M:%S')} ringing -> dismiss", flush=True)
                                send_cmd("dismiss")
                                end_t = 0
                                continue
                            if mode == "idle" and screen_dimmed:
                                # Echo Show style: a tap on a dimmed/dark screen just wakes it.
                                screen_dimmed = False
                                end_t = 0
                                continue
                            lx, ly = touch_to_screen(*touch_xy)
                            if cancel_shown(state, mode) and in_cancel(lx, ly):
                                cmd = "cancel"
                            else:
                                cmd = "stop" if mode in ("music", "speaking", "image", "video") else "talk"
                            print(f"[TAP] {time.strftime('%H:%M:%S')} panel={touch_xy[0]},{touch_xy[1]} "
                                  f"screen={lx},{ly} mode={mode} -> {cmd}", flush=True)
                            send_cmd(cmd)
                            end_t = 0
    finally:
        os.close(touch_fd)
        mm.close()
        os.close(fd)


if __name__ == "__main__":
    main()
