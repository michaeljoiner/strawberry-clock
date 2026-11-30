#!/usr/bin/env python3
"""Render the screenshots in docs/images/ on a desktop computer, no clock needed.

    python3 tools/render_screenshots.py --font /path/to/InterVariable.ttf

Needs Pillow and numpy. The clock uses the Inter font (SIL Open Font License) at
/usr/share/fonts/inter/InterVariable.ttf; pass its path here, or the renders fall back to
whatever canvas.py finds and ui.py's default PIL font.

Writes docs/images/ui_*.png (the face in several states) and docs/images/canvas_*.png plus a
contact sheet of the zero-token canvas templates. Everything shown is made-up sample content.
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "docs", "images")
CLOCK_FONT = "/usr/share/fonts/inter/InterVariable.ttf"


def patch_font(path):
    from PIL import ImageFont
    real = ImageFont.truetype

    def truetype(font=None, *a, **k):
        if font == CLOCK_FONT and path:
            font = path
        return real(font, *a, **k)

    ImageFont.truetype = truetype


def ui_shots():
    import ui
    tm_empty = {"v": 1, "items": []}
    tm_timer = {"v": 1, "items": [{"id": "t1", "kind": "timer", "label": "", "total": 300,
                                   "ends": time.time() + 184}]}
    base = {"mode": "idle", "mood": "happy", "caption": "", "song_title": "", "kid_name": ""}
    shots = [
        ("ui_idle_day", dict(base), False, tm_empty, 0.0),
        ("ui_idle_night", dict(base, mood="sleepy"), True, tm_empty, 0.0),
        ("ui_listening", dict(base, mode="listening"), False, tm_empty, 0.8),
        ("ui_speaking", dict(base, mode="speaking", mood="excited",
                             caption="Octopuses have three hearts and blue blood!"), False, tm_empty, 0.0),
        ("ui_timer", dict(base), False, tm_timer, 0.0),
        ("ui_music", dict(base, mode="music", song_title="Twinkle Twinkle Little Star"), False, tm_empty, 0.0),
    ]
    for name, state, dark, tm, mic in shots:
        ui.load_timers = lambda tm=tm: tm
        ui.mic_envelope = lambda mic=mic: mic
        img = ui.render_frame(state, 1.7, dark, 0.0)
        img.convert("RGB").save(os.path.join(OUT, name + ".png"), optimize=True)
        print("wrote", name)


def canvas_shots():
    from PIL import Image
    import canvas
    samples = [
        ("letter_A", canvas.template_letter("A")["spec"]),
        ("number_7", canvas.template_number(7)["spec"]),
        ("color_blue", canvas.template_color("blue")["spec"]),
        ("shape_hexagon", canvas.template_shape("hexagon", "teal")["spec"]),
        ("count_10", canvas.template_count_to(10)["spec"]),
        ("abc", canvas.template_abc()["spec"]),
        ("rainbow", canvas.template_rainbow()["spec"]),
        ("big_small", canvas.template_big_small("star", "gold")["spec"]),
        ("scene", {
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
    tiles = []
    for name, spec in samples:
        im = canvas.render(spec, dark=False).convert("RGB")
        tiles.append(im)
        if name in ("letter_A", "count_10", "scene"):
            im.save(os.path.join(OUT, "canvas_%s.png" % name), optimize=True)
            print("wrote canvas_" + name)
    w, h = 400, 240
    cols = 3
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w + (cols + 1) * 8, rows * h + (rows + 1) * 8), (40, 40, 48))
    for i, im in enumerate(tiles):
        r, c = divmod(i, cols)
        sheet.paste(im.resize((w, h), Image.LANCZOS), (8 + c * (w + 8), 8 + r * (h + 8)))
    sheet.save(os.path.join(OUT, "canvas_contact_sheet.png"), optimize=True)
    print("wrote canvas_contact_sheet")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--font", default="", help="path to InterVariable.ttf")
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    patch_font(a.font)
    sys.path.insert(0, os.path.join(ROOT, "clock"))
    sys.dont_write_bytecode = True
    ui_shots()
    canvas_shots()


if __name__ == "__main__":
    main()
