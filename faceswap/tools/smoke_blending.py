# -*- coding: utf-8 -*-
"""Blending + enhancer smoke test.

Compares the legacy insightface paste_back with the new feathered+colour-matched
paste (and the optional GFPGAN enhancer), verifies the seam metric improved and
that the face still looks like the source (ArcFace similarity in the output),
and saves a before/after grid to faceswap/logs/.

Run: .venv\\Scripts\\python.exe tools\\smoke_blending.py [--enhance] [--colab]
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from blending import swap_paste, FaceEnhancer, enhancer_model_path  # noqa: E402
from engine import (  # noqa: E402
    LOGS_DIR, MODELS_DIR, OUTPUTS_DIR, SAMPLES_DIR, FaceSwapEngine,
    imread_unicode, imwrite_unicode, timestamp_name,
)


def seam_metric(img: np.ndarray, bbox) -> float:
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


def sim(face_a, face_b) -> float:
    a = np.asarray(face_a.normed_embedding, np.float32)
    b = np.asarray(face_b.normed_embedding, np.float32)
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def main() -> int:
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
    if not src_faces or not dst_faces:
        print("FAIL: no faces in samples")
        return 1
    source_face, target_face = src_faces[0].face, dst_faces[0].face
    bbox = target_face.bbox

    legacy = engine.swapper.get(dst_img.copy(), target_face, source_face, paste_back=True)
    t0 = time.time()
    bgr_fake, M = engine.swapper.get(dst_img.copy(), target_face, source_face, paste_back=False)
    t_swap = time.time() - t0
    t0 = time.time()
    feather = swap_paste(dst_img, bgr_fake, M, target_face, mode="feather", color_match=True)
    t_feather = time.time() - t0
    t0 = time.time()
    multiband = swap_paste(dst_img, bgr_fake, M, target_face, mode="multiband", color_match=True)
    t_mb = time.time() - t0

    panels = [("target", dst_img), ("legacy", legacy),
              ("feather+color", feather), ("multiband+color", multiband)]
    best = feather
    if a.enhance:
        path = enhancer_model_path(MODELS_DIR)
        if not os.path.isfile(path):
            print("FAIL: gfpgan-1024.onnx missing")
            return 1
        t0 = time.time()
        enh = FaceEnhancer(path, providers=engine.providers, log=print)
        faces_out = engine._detect_faces(feather, with_embedding=False)
        enhanced = enh.enhance_frame(feather, faces_out)
        print(f"enhancer load+run: {time.time()-t0:.1f}s providers={enh.providers}")
        panels.insert(2, ("feather+color+GFPGAN", enhanced))
        best = enhanced

    print("\nseam (border/inside gradient, lower=better) | similarity to source | similarity to target")
    src_emb = source_face
    tgt_emb = target_face
    for name, im in panels:
        fs = engine._detect_faces(im, with_embedding=True)
        f = fs[0] if fs else None
        s_src = sim(f, src_emb) if f else float("nan")
        s_tgt = sim(f, tgt_emb) if f else float("nan")
        print(f"  {name:24s} seam={seam_metric(im, bbox):.2f} | "
              f"src={s_src:.2f} tgt={s_tgt:.2f} | faces={len(fs)}")
    print(f"timings: swap_raw={t_swap*1000:.0f}ms feather={t_feather*1000:.0f}ms "
          f"multiband={t_mb*1000:.0f}ms")

    x1, y1, x2, y2 = [int(v) for v in bbox]
    pad = int(max(x2 - x1, y2 - y1) * 0.55)
    h, w = dst_img.shape[:2]
    cx1, cy1 = max(0, x1 - pad), max(0, y1 - pad)
    cx2, cy2 = min(w, x2 + pad), min(h, y2 + pad)
    tiles = []
    for name, im in panels:
        crop = im[cy1:cy2, cx1:cx2]
        crop = cv2.resize(crop, (400, 400), interpolation=cv2.INTER_LANCZOS4)
        cv2.putText(crop, name, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(crop, name, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)
        tiles.append(crop)
    cols = 2 if len(tiles) <= 4 else 3
    rows = (len(tiles) + cols - 1) // cols
    grid = np.full((rows * 400, cols * 400, 3), 20, np.uint8)
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        grid[r * 400:(r + 1) * 400, c * 400:(c + 1) * 400] = t
    out_grid = os.path.join(LOGS_DIR, f"{a.tag}_compare_{timestamp_name('cmp', '.jpg')[4:]}")
    imwrite_unicode(out_grid, grid, quality=93)
    out_best = os.path.join(LOGS_DIR, f"{a.tag}_result_{timestamp_name('r', '.jpg')[2:]}")
    imwrite_unicode(out_best, best, quality=95)
    print("saved:", out_grid)
    print("saved:", out_best)
    return 0


if __name__ == "__main__":
    sys.exit(main())
