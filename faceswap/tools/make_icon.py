# -*- coding: utf-8 -*-
"""Generate faceswap.ico (16..256 px) and faceswap_icon.png with Pillow.

Modern motif: two overlapping face silhouettes with a swap arrow on a violet
gradient rounded-square badge. Run: .venv\Scripts\python.exe tools\make_icon.py
"""
from __future__ import annotations

import os
import sys

from PIL import Image, ImageDraw, ImageFilter

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PNG = os.path.join(BASE_DIR, "faceswap_icon.png")
OUT_ICO = os.path.join(BASE_DIR, "faceswap.ico")

SIZE = 512


def _gradient(size: int, c1=(108, 92, 231), c2=(34, 211, 238)) -> Image.Image:
    img = Image.new("RGB", (size, size), c1)
    px = img.load()
    for y in range(size):
        for x in range(size):
            t = (x + y) / (2.0 * (size - 1))
            px[x, y] = (
                int(c1[0] + (c2[0] - c1[0]) * t),
                int(c1[1] + (c2[1] - c1[1]) * t),
                int(c1[2] + (c2[2] - c1[2]) * t),
            )
    return img


def _rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return mask


def _face(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int,
          fill, outline=None, width: int = 0) -> None:
    """Simple stylised head: ellipse + shoulders."""
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline, width=width)
    # shoulders
    sw = int(r * 1.9)
    sh = int(r * 1.35)
    draw.rounded_rectangle(
        [cx - sw // 2, cy + int(r * 0.75), cx + sw // 2, cy + int(r * 0.75) + sh],
        radius=int(r * 0.55), fill=fill, outline=outline, width=width,
    )


def build() -> Image.Image:
    badge = _gradient(SIZE)
    # subtle inner glow
    glow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([SIZE * 0.12, SIZE * 0.08, SIZE * 0.88, SIZE * 0.84], fill=(255, 255, 255, 28))
    glow = glow.filter(ImageFilter.GaussianBlur(40))
    badge = Image.alpha_composite(badge.convert("RGBA"), glow)

    layer = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # left face (magenta-ish white), right face (cyan-ish dark)
    _face(d, 196, 214, 86, fill=(255, 255, 255, 245))
    _face(d, 330, 262, 86, fill=(18, 22, 38, 235))

    # swap arrow: two curved arrows across the middle
    white = (255, 255, 255, 250)
    dark = (18, 22, 38, 250)
    # upper arrow left -> right
    d.arc([170, 300, 360, 420], start=200, end=340, fill=white, width=20)
    d.polygon([(352, 330), (396, 356), (346, 376)], fill=white)
    # lower arrow right -> left
    d.arc([152, 250, 342, 370], start=20, end=160, fill=dark, width=18)
    d.polygon([(160, 340), (116, 314), (166, 294)], fill=dark)

    layer = layer.filter(ImageFilter.GaussianBlur(0.6))
    badge = Image.alpha_composite(badge, layer)
    badge.putalpha(_rounded_mask(SIZE, 110))
    return badge


def main() -> int:
    img = build()
    img.save(OUT_PNG)
    sizes = [256, 128, 64, 48, 32, 24, 16]
    img.save(OUT_ICO, format="ICO", sizes=[(s, s) for s in sizes])
    print("saved", OUT_PNG, img.size)
    print("saved", OUT_ICO, os.path.getsize(OUT_ICO), "bytes; sizes:", sizes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
