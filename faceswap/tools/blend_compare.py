# -*- coding: utf-8 -*-
"""Blending comparison: legacy insightface paste_back vs feathered+colour vs multiband.

Writes a 4-panel comparison to faceswap/logs/ (source, target, legacy, new,
new+enhancer) and prints seam metrics. Run on local (DML) or Colab.
"""
from __future__ import annotations

import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from blending import swap_paste, FaceEnhancer, enhancer_model_path  # noqa: E402
from engine import (  # noqa: E402
    FaceSwapEngine, LOGS_DIR, MODELS_DIR, SAMPLES_DIR, imread_unicode,
    imwrite_unicode, timestamp_name,
)


def seam_metric(img: np.ndarray, bbox) -> float:
    """Mean gradient magnitude on the ring just outside the face bbox vs inside.

    A visible square paste shows as a strong gradient ring at the bbox border.
    We compute the ratio of gradient energy on the bbox border to the mean
    gradient inside the face (lower is better, no hard seam ~<= 1.0).
    """
    x1, y1, x2, y2 = [int(v) for v in bbox]
    h, w = img.shape[:2]
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    m = 4
    bx1, by1 = max(0, x1 - m), max(0, y1 - m)
    bx2, by2 = min(w, x2 + m), min(h, y2 + m)
    border = np.concatenate([
        mag[by1:by1 + m, bx1:bx2].ravel(), mag[max(0, by2 - m):by2, bx1:bx2].ravel(),
        mag[by1:by2, bx1:bx1 + m].ravel(), mag[by1:by2, max(0, bx2 - m):bx2].ravel(),
    ])
    inside = mag[by1 + m:by2 - m, bx1 + m:bx2 - m].ravel()
    return float(border.mean() / (inside.mean() + 1e-6))


def face_color_stats(img: np.ndarray, bbox) -> str:
    x1, y1, x2, y2 = [int(v) for v in bbox]
    roi = img[y1:y2, x1:x2]
    lab = cv2.cvtColor(roi, cv2.COLOR_BGR2LAB)
    return "L=%.0f a=%.0f b=%.0f" % tuple(lab.reshape(-1, 3).mean(0))


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"))
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    ap.add_argument("--enhance", action="store_true", default=False)
    ap.add_argument("--tag", default="blend")
    a = ap.parse_args()

    engine = FaceSwapEngine(det_size=640, log=print)
    engine._ensure_loaded()
    src_img, src_faces = engine.detect_source_faces(a.src)
    dst_img, dst_faces = engine.detect_source_faces(a.dst)
    print(f"source faces: {len(src_faces)} | target faces: {len(dst_faces)}")
    if not src_faces or not dst_faces:
        print("FAIL: no faces")
        return 1
    source_face = src_faces[0].face
    target_face = dst_faces[0].face
    bbox = target_face.bbox

    t0 = time.time()
    legacy = engine.swapper.get(dst_img.copy(), target_face, source_face, paste_back=True)
    t_legacy = time.time() - t0

    t0 = time.time()
    bgr_fake, M = engine.swapper.get(dst_img.copy(), target_face, source_face, paste_back=False)
    t_swap = time.time() - t0
    t1 = time.time()
    feather = swap_paste(dst_img, bgr_fake, M, target_face, mode="feather", color_match=True)
    t_feather = time.time() - t1
    t2 = time.time()
    feather_nc = swap_paste(dst_img, bgr_fake, M, target_face, mode="feather", color_match=False)
    t_nc = time.time() - t2
    t3 = time.time()
    multiband = swap_paste(dst_img, bgr_fake, M, target_face, mode="multiband", color_match=True)
    t_mb = time.time() - t3

    panels = [
        ("source", src_img), ("target", dst_img),
        ("legacy (insightface)", legacy),
        ("feather+color", feather),
        ("feather no color", feather_nc),
        ("multiband+color", multiband),
    ]
    enhanced = None
    if a.enhance:
        model = enhancer_model_path(MODELS_DIR)
        if os.path.isfile(model):
            t0 = time.time()
            enh = FaceEnhancer(model, providers=engine.providers, log=print)
            # enhance all faces after the swap
            faces_out = engine._detect_faces(feather, with_embedding=False)
            enhanced = enh.enhance_frame(feather, faces_out)
            print(f"enhancer: {time.time()-t0:.2f}s providers={enh.providers}")
            panels.append(("feather+color+GFPGAN", enhanced))
        else:
            print("enhancer model missing:", model)

    # metrics
    print("\n--- seam metric (border gradient / inside gradient, lower=better) ---")
    for name, im in panels[2:]:
        print(f"  {name:24s} seam={seam_metric(im, bbox):.2f}  face {face_color_stats(im, bbox)}")
    print(f"  {'target':24s} face {face_color_stats(dst_img, bbox)}")
    print(f"\ntimings: swap_raw={t_swap*1000:.0f}ms legacy_total={t_legacy*1000:.0f}ms "
          f"feather={t_feather*1000:.0f}ms feather_nc={t_nc*1000:.0f}ms "
          f"multiband={t_mb*1000:.0f}ms")

    # build comparison grid: crop around face for the 4 variants adjustable
    x1, y1, x2, y2 = [int(v) for v in bbox]
    pad = int(max(x2 - x1, y2 - y1) * 0.55)
    h, w = dst_img.shape[:2]
    cx1, cy1 = max(0, x1 - pad), max(0, y1 - pad)
    cx2, cy2 = min(w, x2 + pad), min(h, y2 + pad)
    tiles = []
    for name, im in [("target", dst_img)] + panels[2:]:
        crop = im[cy1:cy2, cx1:cx2]
        crop = cv2.resize(crop, (420, 420), interpolation=cv2.INTER_LANCZOS4)
        cv2.putText(crop, name, (10, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(crop, name, (10, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 255, 255), 1, cv2.LINE_AA)
        tiles.append(crop)
    cols = 3
    rows = (len(tiles) + cols - 1) // cols
    grid = np.full((rows * 420, cols * 420, 3), 24, np.uint8)
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        grid[r * 420:(r + 1) * 420, c * 420:(c + 1) * 420] = t
    os.makedirs(LOGS_DIR, exist_ok=True)
    out_grid = os.path.join(LOGS_DIR, f"{a.tag}_compare_{timestamp_name('cmp', '.jpg')[4:]}")
    imwrite_unicode(out_grid, grid, quality=93)
    # also full-size best result
    best = enhanced if enhanced is not None else feather
    out_best = os.path.join(LOGS_DIR, f"{a.tag}_result_{timestamp_name('r', '.jpg')[2:]}")
    imwrite_unicode(out_best, best, quality=95)
    print("saved comparison:", out_grid)
    print("saved result:", out_best)
    return 0


if __name__ == "__main__":
    sys.exit(main())
