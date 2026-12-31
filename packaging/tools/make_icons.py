# -*- coding: utf-8 -*-
"""Generate the VirtualLive logo assets (PNG / ICO / ICNS).

Design: a dark rounded-square app icon with a violet -> cyan gradient ring,
a stylized face/head silhouette merged with a voice waveform, and a subtle
play triangle.  Rendered at 4x (2048 px) and downsampled with LANCZOS so that
the 16-48 px icons stay crisp.

Usage (system Python 3.11 with Pillow 13):
    python packaging/tools/make_icons.py
Outputs to assets/:
    virtuallive.png        (1024x1024 master, RGBA)
    virtuallive_256.png    (256x256)
    virtuallive.ico        (16, 24, 32, 48, 64, 128, 256)
    virtuallive.icns       (16, 32, 64, 128, 256, 512, 1024)
"""
from __future__ import annotations

import math
import os
import sys

from PIL import Image, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
ASSETS = os.path.join(ROOT, "assets")
S = 2048  # render size (4x the 512 logical grid)
L = 512  # logical design grid


def sc(v: float) -> int:
    return int(round(v * S / L))


def rgba(hex_color: str, a: int = 255) -> tuple[int, int, int, int]:
    hex_color = hex_color.lstrip("#")
    return (int(hex_color[0:2], 16), int(hex_color[2:4], 16), int(hex_color[4:6], 16), a)


def lerp_color(c1, c2, t):
    return tuple(int(round(c1[i] + (c2[i] - c1[i]) * t)) for i in range(4))


def make_background() -> Image.Image:
    """Rounded dark square with a violet->cyan gradient glow."""
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # --- base gradient (violet top-left -> cyan bottom-right, dark) ---
    grad = Image.new("RGBA", (S, S))
    px = grad.load()
    c_tl = rgba("#1b1035")
    c_tr = rgba("#0d1a33")
    c_bl = rgba("#17102e")
    c_br = rgba("#082a33")
    for y in range(S):
        ty = y / (S - 1)
        for x in range(0, S, 4):
            tx = x / (S - 1)
            top = lerp_color(c_tl, c_tr, tx)
            bot = lerp_color(c_bl, c_br, tx)
            c = lerp_color(top, bot, ty)
            for dx in range(4):
                if x + dx < S:
                    px[x + dx, y] = c

    # --- rounded-square mask ---
    mask = Image.new("L", (S, S), 0)
    md = ImageDraw.Draw(mask)
    radius = int(sc(112))
    md.rounded_rectangle([0, 0, S - 1, S - 1], radius=radius, fill=255)

    # subtle inner edge highlight
    img.paste(grad, (0, 0), mask)

    # --- radial glow blobs (top-left violet, bottom-right cyan) ---
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([sc(-140), sc(-170), sc(330), sc(300)], fill=rgba("#7c3aed", 150))
    gd.ellipse([sc(210), sc(220), sc(660), sc(660)], fill=rgba("#06b6d4", 120))
    glow = glow.filter(ImageFilter.GaussianBlur(sc(90)))

    # clip glow to the rounded square
    glow_clipped = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    glow_clipped.paste(glow, (0, 0), mask)
    img = Image.alpha_composite(img, glow_clipped)

    # --- glossy top highlight ---
    hi = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hi)
    hd.ellipse([sc(-60), sc(-260), sc(572), sc(210)], fill=(255, 255, 255, 26))
    hi = hi.filter(ImageFilter.GaussianBlur(sc(40)))
    hi_clipped = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    hi_clipped.paste(hi, (0, 0), mask)
    img = Image.alpha_composite(img, hi_clipped)

    # thin gradient border
    border = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(border)
    bd.rounded_rectangle(
        [sc(6), sc(6), S - sc(6) - 1, S - sc(6) - 1],
        radius=radius - sc(6),
        outline=(255, 255, 255, 46),
        width=sc(5),
    )
    img = Image.alpha_composite(img, border)
    return img


def gradient_stroke(draw_img: Image.Image, points, width, c1, c2, blur=0):
    """Draw a polyline with a gradient along its bounding box."""
    layer = Image.new("RGBA", draw_img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.line(points, fill=(255, 255, 255, 255), width=width, joint="curve")
    # gradient fill
    g = Image.new("RGBA", draw_img.size)
    gpx = g.load()
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    # gradient direction: top-left -> bottom-right across the whole icon
    for y in range(0, draw_img.size[1]):
        for x in range(0, draw_img.size[0], 4):
            t = max(0.0, min(1.0, ((x - x0) / max(1, (x1 - x0)) + (y - y0) / max(1, (y1 - y0))) / 2.0))
            c = lerp_color(c1, c2, t)
            for dx in range(4):
                if x + dx < draw_img.size[0]:
                    gpx[x + dx, y] = c
    layer.putalpha(Image.composite(layer.getchannel("A"), Image.new("L", draw_img.size, 0), layer.getchannel("A")))
    grad_layer = Image.new("RGBA", draw_img.size, (0, 0, 0, 0))
    grad_layer.paste(g, (0, 0), layer.getchannel("A"))
    if blur:
        grad_layer = grad_layer.filter(ImageFilter.GaussianBlur(blur))
    draw_img.alpha_composite(grad_layer)


def make_waveform(draw_img: Image.Image, cx, cy, total_w, color=(255, 255, 255, 255), max_h=None):
    """Symmetric rounded waveform bars (voice)."""
    layer = Image.new("RGBA", draw_img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    # relative heights (fraction of max) — a pleasant speech-like envelope
    hs = [0.26, 0.42, 0.68, 0.95, 0.62, 0.86, 0.50, 0.74, 1.0, 0.58, 0.40, 0.30]
    n = len(hs)
    gap = sc(8)
    bar_w = (total_w - gap * (n - 1)) / n
    if max_h is None:
        max_h = sc(150)
    for i, h in enumerate(hs):
        x0 = cx - total_w / 2 + i * (bar_w + gap)
        hh = max(sc(10), max_h * h)
        r = min(bar_w / 2, sc(9))
        d.rounded_rectangle(
            [x0, cy - hh / 2, x0 + bar_w, cy + hh / 2],
            radius=r,
            fill=color,
        )
    # soft glow
    glow = layer.filter(ImageFilter.GaussianBlur(sc(10)))
    glow.putalpha(glow.getchannel("A").point(lambda v: int(v * 0.55)))
    draw_img.alpha_composite(glow)
    draw_img.alpha_composite(layer)


def make_play(draw_img: Image.Image, cx, cy, size, color=(255, 255, 255, 255)):
    """Rounded play triangle inside a translucent ring."""
    layer = Image.new("RGBA", draw_img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    r = size / 2
    # translucent disc
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255, 30))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 255, 255, 110), width=sc(5))
    # triangle (slightly optically centered to the right)
    h = size * 0.40
    w = size * 0.36
    ox = cx + size * 0.035
    pts = [
        (ox - w * 0.55, cy - h),
        (ox - w * 0.55, cy + h),
        (ox + w * 0.72, cy),
    ]
    d.polygon(pts, fill=color)
    layer = layer.filter(ImageFilter.GaussianBlur(sc(0.6)))
    draw_img.alpha_composite(layer)


def make_icon() -> Image.Image:
    img = make_background()

    # ---- central "face + voice" glyph -------------------------------------
    # A soft head silhouette: circle (face) + shoulders arc, drawn with a
    # violet->cyan gradient stroke and a glass fill.
    cx, cy = sc(256), sc(238)
    face_r = sc(104)

    glyph = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glyph)
    # glass face fill
    gd.ellipse([cx - face_r, cy - face_r, cx + face_r, cy + face_r], fill=(255, 255, 255, 20))
    # shoulders (open arc under the face)
    sh = sc(74)
    gd.arc(
        [cx - sc(178), cy + face_r - sc(40), cx + sc(178), cy + face_r + sc(250)],
        start=200,
        end=340,
        fill=(255, 255, 255, 235),
        width=sc(26),
    )
    img.alpha_composite(glyph.filter(ImageFilter.GaussianBlur(sc(0.8))))

    # face ring: gradient stroke
    ring = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    rd.ellipse(
        [cx - face_r, cy - face_r, cx + face_r, cy + face_r],
        outline=(255, 255, 255, 255),
        width=sc(26),
    )
    # gradient-fill the ring
    grad = Image.new("RGBA", (S, S))
    gpx = grad.load()
    c1, c2 = rgba("#c084fc"), rgba("#22d3ee")
    for y in range(S):
        for x in range(0, S, 4):
            t = max(0.0, min(1.0, ((x - (cx - face_r)) / (2 * face_r) + (y - (cy - face_r)) / (2 * face_r)) / 2))
            c = lerp_color(c1, c2, t)
            for dx in range(4):
                if x + dx < S:
                    gpx[x + dx, y] = c
    ring_grad = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ring_grad.paste(grad, (0, 0), ring.getchannel("A"))
    # glow + crisp ring
    glow = ring_grad.filter(ImageFilter.GaussianBlur(sc(16)))
    glow.putalpha(glow.getchannel("A").point(lambda v: int(v * 0.65)))
    img.alpha_composite(glow)
    img.alpha_composite(ring_grad)

    # eyes: two small rounded dots inside the face
    eyes = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ed = ImageDraw.Draw(eyes)
    ey = cy - sc(26)
    for dx in (-sc(36), sc(36)):
        ed.rounded_rectangle(
            [cx + dx - sc(11), ey - sc(15), cx + dx + sc(11), ey + sc(15)],
            radius=sc(11),
            fill=(255, 255, 255, 245),
        )
    img.alpha_composite(eyes.filter(ImageFilter.GaussianBlur(sc(0.7))))

    # waveform across the lower face (speech), white
    make_waveform(img, cx, cy + sc(30), sc(124), max_h=sc(112))

    # play badge bottom-right (live/stream)
    make_play(img, sc(386), sc(392), sc(112))

    return img


def resize(img: Image.Image, size: int) -> Image.Image:
    return img.resize((size, size), Image.LANCZOS)


def main() -> int:
    os.makedirs(ASSETS, exist_ok=True)
    master = make_icon()
    master.save(os.path.join(ASSETS, "virtuallive.png"), "PNG")
    resize(master, 1024).save(os.path.join(ASSETS, "virtuallive.png"), "PNG")
    resize(master, 256).save(os.path.join(ASSETS, "virtuallive_256.png"), "PNG")

    ico_sizes = [16, 24, 32, 48, 64, 128, 256]
    icons = [resize(master, s) for s in ico_sizes]
    icons[-1].save(
        os.path.join(ASSETS, "virtuallive.ico"),
        format="ICO",
        sizes=[(s, s) for s in ico_sizes],
        append_images=icons[:-1],
    )

    # ICNS: Pillow writes the ICNS container on any platform.
    icns_sizes = [16, 32, 64, 128, 256, 512, 1024]
    big = [resize(master, s) for s in icns_sizes]
    try:
        big[-1].save(
            os.path.join(ASSETS, "virtuallive.icns"),
            format="ICNS",
            append_images=big[:-1],
        )
        icns_ok = True
    except Exception as exc:  # noqa: BLE001
        print("ICNS save failed:", exc)
        icns_ok = False

    for name in ("virtuallive.png", "virtuallive_256.png", "virtuallive.ico", "virtuallive.icns"):
        p = os.path.join(ASSETS, name)
        if os.path.isfile(p):
            print(f"{name:22} {os.path.getsize(p):9d} bytes")
    print("ICNS ok:", icns_ok)
    return 0


if __name__ == "__main__":
    sys.exit(main())
