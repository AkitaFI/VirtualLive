# -*- coding: utf-8 -*-
"""DLC-look parity smoke test (Deep-Live-Cam 2.9 equivalent look).

Runs the full DLC-style pipeline on bundled samples and prints PASS/FAIL
metrics; saves a contact sheet to ``faceswap/logs/dlc_parity.png``.

Checks (source = samples/photo_new.jpg, target = samples/src2.jpg):
  1. DLC default look: a face is detected in the output and the ArcFace
     similarity to the source face is high;
  2. forehead fade (0.5) and mouth mask (size 100) run without error and
     actually change the expected image regions;
  3. Poisson seamless blend runs and changes the face region;
  4. opacity 0.5 differs from opacity 1.0 and matches the DLC formula
     ``addWeighted(original, 0.5, swapped, 0.5, 0)``;
  5. face sharpness runs (Laplacian energy increases inside the face bbox);
  6. temporal interpolation via ``swap_frame_with_look`` / ``temporal_blend``
     behaves like DLC (weight of current frame, prev=None passthrough);
  7. optional video path: ``engine.swap_video(..., look=LookOptions(
     interpolation=True))`` on a short clip made from src2.jpg with
     ``tools/smoke_video.make_clip`` (skipped with --no-video);
  8. options without landmarks degrade gracefully;
  9. seam metric (border/inside gradient, lower=better) compared against the
     current feather+colour blend and legacy paste, plus timings.

Run from the faceswap dir:
    .venv\\Scripts\\python.exe tools\\smoke_dlc_parity.py [--no-video]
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

from blending import swap_paste  # noqa: E402
from dlc_look import (  # noqa: E402
    LookOptions, dlc_soft_alpha, ensure_landmarks, look_needs_landmarks,
    paste_with_look, swap_frame_with_look, swap_with_look, temporal_blend,
)
from engine import (  # noqa: E402
    LOGS_DIR, OUTPUTS_DIR, SAMPLES_DIR, FaceSwapEngine, imread_unicode,
    imwrite_unicode,
)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def seam_metric(img: np.ndarray, bbox) -> float:
    """Border/inside Sobel-gradient ratio around the face bbox (lower=better)."""
    x1, y1, x2, y2 = [int(v) for v in bbox]
    h, w = img.shape[:2]
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    m = 4
    bx1, by1 = max(0, x1 - m), max(0, y1 - m)
    bx2, by2 = min(w, x2 + m), min(h, y2 + m)
    parts = [
        mag[by1:by1 + m, bx1:bx2].ravel(),
        mag[max(0, by2 - m):by2, bx1:bx2].ravel(),
        mag[by1:by2, bx1:bx1 + m].ravel(),
        mag[by1:by2, max(0, bx2 - m):bx2].ravel(),
    ]
    border = np.concatenate([p for p in parts if p.size])
    inside = mag[by1 + m:by2 - m, bx1 + m:bx2 - m].ravel()
    if border.size == 0 or inside.size == 0:
        return float("nan")
    return float(border.mean() / (inside.mean() + 1e-6))


def cosine(a, b) -> float:
    a = np.asarray(a, np.float32).ravel()
    b = np.asarray(b, np.float32).ravel()
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def face_sim(face, ref_face) -> float:
    if face is None or ref_face is None:
        return float("nan")
    try:
        return cosine(face.normed_embedding, ref_face.normed_embedding)
    except Exception:
        return float("nan")


def laplacian_energy(img: np.ndarray) -> float:
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    return float(np.abs(cv2.Laplacian(g, cv2.CV_32F)).mean())


def region_diff(a: np.ndarray, b: np.ndarray, box=None) -> float:
    """Mean absolute pixel difference, optionally inside a (x1,y1,x2,y2) box."""
    if box is not None:
        x1, y1, x2, y2 = [int(v) for v in box]
        h, w = a.shape[:2]
        a = a[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
        b = b[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
    return float(np.abs(a.astype(np.int16) - b.astype(np.int16)).mean())


def diff_bbox(a: np.ndarray, b: np.ndarray, thresh: int = 8):
    d = np.abs(a.astype(np.int16) - b.astype(np.int16)).max(axis=2)
    ys, xs = np.where(d > thresh)
    if ys.size == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


# ---------------------------------------------------------------------------
# Contact sheet
# ---------------------------------------------------------------------------
def _label(tile: np.ndarray, text: str, sub: str = "") -> np.ndarray:
    tile = tile.copy()
    cv2.putText(tile, text, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.58,
                (0, 0, 0), 4, cv2.LINE_AA)
    cv2.putText(tile, text, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.58,
                (255, 255, 255), 1, cv2.LINE_AA)
    if sub:
        cv2.putText(tile, sub, (8, tile.shape[0] - 10), cv2.FONT_HERSHEY_SIMPLEX,
                    0.46, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(tile, sub, (8, tile.shape[0] - 10), cv2.FONT_HERSHEY_SIMPLEX,
                    0.46, (255, 255, 255), 1, cv2.LINE_AA)
    return tile


def contact_sheet(panels, target_bbox, out_path: str, tile: int = 400,
                  cols: int = 3) -> str:
    """Build a grid of face crops (with a bit of context around the bbox)."""
    x1, y1, x2, y2 = [int(v) for v in target_bbox]
    h, w = panels[0][1].shape[:2]
    pad = int(max(x2 - x1, y2 - y1) * 0.55)
    cx1, cy1 = max(0, x1 - pad), max(0, y1 - pad)
    cx2, cy2 = min(w, x2 + pad), min(h, y2 + pad)
    tiles = []
    for name, img, sub in panels:
        crop = img[cy1:cy2, cx1:cx2]
        crop = cv2.resize(crop, (tile, tile), interpolation=cv2.INTER_LANCZOS4)
        tiles.append(_label(crop, name, sub))
    rows = (len(tiles) + cols - 1) // cols
    grid = np.full((rows * tile, cols * tile, 3), 18, np.uint8)
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        grid[r * tile:(r + 1) * tile, c * tile:(c + 1) * tile] = t
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    ok = imwrite_unicode(out_path, grid, quality=95)
    return out_path if ok else ""


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"))
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    ap.add_argument("--out", default=os.path.join(LOGS_DIR, "dlc_parity.png"))
    ap.add_argument("--no-video", action="store_true", default=False)
    ap.add_argument("--det-size", type=int, default=640)
    args = ap.parse_args()

    t_start = time.time()
    results = []  # (name, passed, detail)

    def check(name: str, passed: bool, detail: str = "") -> None:
        results.append((name, bool(passed), detail))
        print(f"[{'PASS' if passed else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""),
              flush=True)

    print(f"providers: {FaceSwapEngine.__name__}, src={args.src}, dst={args.dst}", flush=True)
    if not os.path.isfile(args.src) or not os.path.isfile(args.dst):
        print("FAIL: sample images missing")
        return 2

    # ---- 0. Engine + faces + swap model result ---------------------------
    t0 = time.time()
    engine = FaceSwapEngine(det_size=args.det_size, log=None)
    engine._ensure_loaded()
    t_load = time.time() - t0
    src_img, src_faces = engine.detect_source_faces(args.src)
    dst_img, dst_faces = engine.detect_source_faces(args.dst)
    if not src_faces or not dst_faces:
        print(f"FAIL: no faces in samples (src={len(src_faces)}, dst={len(dst_faces)})")
        return 1
    source_face, target_face = src_faces[0].face, dst_faces[0].face
    bbox = target_face.bbox
    x1, y1, x2, y2 = [int(v) for v in bbox]
    print(f"source face: score={source_face.det_score:.2f} bbox={[int(v) for v in source_face.bbox]}")
    print(f"target face: score={target_face.det_score:.2f} bbox=[{x1},{y1},{x2},{y2}]")
    check("0. models loaded + faces detected",
          True, f"load={t_load:.1f}s, src_faces={len(src_faces)}, dst_faces={len(dst_faces)}")

    t0 = time.time()
    bgr_fake, M = engine.swapper.get(dst_img, target_face, source_face, paste_back=False)
    t_swap = time.time() - t0
    print(f"swap model: {t_swap*1000:.0f} ms (bgr_fake={bgr_fake.shape}, M={M.shape})", flush=True)

    # ---- 1. Default DLC look ---------------------------------------------
    t0 = time.time()
    dlc_default = paste_with_look(dst_img, bgr_fake, M, target_face, LookOptions())
    t_dlc_paste = time.time() - t0
    t0 = time.time()
    dlc_swap = swap_with_look(dst_img, engine.swapper, source_face, target_face,
                              LookOptions())
    t_dlc_swap = time.time() - t0
    faces_out = engine._detect_faces(dlc_default, with_embedding=True)
    f_out = faces_out[0] if faces_out else None
    sim_src = face_sim(f_out, source_face)
    sim_tgt = face_sim(f_out, target_face)
    changed = float((np.abs(dlc_default.astype(np.int16) - dst_img.astype(np.int16))
                     .max(axis=2)[y1:y2, x1:x2] > 12).mean() * 100.0)
    check("1. DLC default look: face in output + high ArcFace sim to source",
          f_out is not None and np.isfinite(sim_src) and sim_src >= 0.45,
          f"faces={len(faces_out)}, sim_src={sim_src:.3f}, sim_tgt={sim_tgt:.3f}, "
          f"changed_face_px={changed:.1f}%, paste={t_dlc_paste*1000:.0f}ms, "
          f"swap+look={t_dlc_swap*1000:.0f}ms")
    check("1b. swap_with_look matches paste_with_look (same swap result)",
          np.array_equal(dlc_swap, dlc_default),
          f"maxdiff={int(np.abs(dlc_swap.astype(np.int16)-dlc_default.astype(np.int16)).max())}")

    # alpha template properties (DLC math)
    alpha = dlc_soft_alpha(128)
    alpha_ok = (
        alpha.shape == (128, 128) and alpha.dtype == np.uint8
        and int(alpha.max()) == 255 and int(alpha[64, 64]) == 255
        and int(alpha[0, 0]) == 0 and int(alpha[0, 64]) == 0
        and int(alpha[-1].max()) == 0 and int(alpha[:, 0].max()) == 0
    )
    check("1c. dlc_soft_alpha(128): ellipse 0.44, blur 31/12, border fade to 0",
          alpha_ok,
          f"max={int(alpha.max())}, center={int(alpha[64,64])}, corner={int(alpha[0,0])}, "
          f"nonzero={int((alpha>0).sum())}, cached={dlc_soft_alpha(128) is alpha}")

    # ---- 2. Forehead + mouth masks (need landmarks) -----------------------
    import time as _time
    t0 = _time.perf_counter()
    ensure_landmarks(engine.app, dst_img, [target_face])
    t_lm = _time.perf_counter() - t0
    lm_ok = getattr(target_face, "landmark_2d_106", None) is not None
    check("2a. ensure_landmarks attaches landmark_2d_106",
          lm_ok, f"{t_lm*1000:.0f}ms, shape="
                 f"{getattr(target_face, 'landmark_2d_106', np.empty((0,0))).shape}")

    forehead = paste_with_look(dst_img, bgr_fake, M, target_face,
                               LookOptions(forehead_height=0.5))
    diff_fh = diff_bbox(dlc_default, forehead, 8)
    fh_ok = diff_fh is not None and diff_fh[1] <= y1 + 0.25 * (y2 - y1) and (
        diff_fh[3] - diff_fh[1]) < 0.5 * (y2 - y1)
    check("2b. forehead_height=0.5 runs + fades the top of the swapped ellipse",
          fh_ok, f"diff_bbox={diff_fh}, bbox=[{x1},{y1},{x2},{y2}], "
                 f"mean_diff_in_bbox={region_diff(dlc_default, forehead, (x1, y1, x2, y2)):.2f}")

    mouth = paste_with_look(dst_img, bgr_fake, M, target_face,
                            LookOptions(mouth_mask=True, mouth_mask_size=100.0))
    mouth0 = paste_with_look(dst_img, bgr_fake, M, target_face,
                             LookOptions(mouth_mask=True, mouth_mask_size=0.0))
    diff_m = diff_bbox(dlc_default, mouth, 8)
    diff_m0 = diff_bbox(dlc_default, mouth0, 8)
    mouth_ok = (
        diff_m is not None and diff_m[1] >= y1 + 0.45 * (y2 - y1)
        and diff_m0 is not None and diff_m0[1] >= y1 + 0.45 * (y2 - y1)
    )
    check("2c. mouth_mask=True (size 0 and 100) runs + preserves the lower mouth",
          mouth_ok, f"size0 diff_bbox={diff_m0}, size100 diff_bbox={diff_m}, "
                    f"mean_diff_in_bbox={region_diff(dlc_default, mouth, (x1, y1, x2, y2)):.2f}")

    # graceful degradation without landmarks: forehead falls back to the 5
    # keypoints (DLC behaviour), mouth mask is skipped (no 2d106).
    try:
        from dlc_look import lower_mouth_mask
        tf_nolm = type(target_face)(
            bbox=target_face.bbox, kps=target_face.kps,
            det_score=float(target_face.det_score),
        )
        no_lm_look = LookOptions(forehead_height=0.5, mouth_mask=True,
                                 mouth_mask_size=100.0)
        no_lm = paste_with_look(dst_img, bgr_fake, M, tf_nolm, no_lm_look)
        no_lm_forehead_only = paste_with_look(
            dst_img, bgr_fake, M, tf_nolm, LookOptions(forehead_height=0.5)
        )
        _m, cutout, _box, poly = lower_mouth_mask(tf_nolm, dst_img, 100.0)
        no_lm_ok = (
            no_lm.shape == dst_img.shape
            and cutout is None and poly is None
            and np.array_equal(no_lm, no_lm_forehead_only)
        )
        check("2d. forehead/mouth without landmarks degrade gracefully (forehead via kps, mouth skipped)",
              no_lm_ok,
              f"mouth_cutout={cutout is not None}, equals_forehead_only={np.array_equal(no_lm, no_lm_forehead_only)}, "
              f"diff_vs_brow_look={region_diff(no_lm, forehead, (x1, y1, x2, y2)):.2f}")
    except Exception as exc:  # pragma: no cover - defensive
        check("2d. forehead/mouth without landmarks degrade gracefully", False,
              f"exception: {exc}")

    # ---- 3. Poisson seamless blend ---------------------------------------
    t0 = time.time()
    poisson = paste_with_look(dst_img, bgr_fake, M, target_face,
                              LookOptions(poisson_blend=True))
    t_poisson = time.time() - t0
    diff_p = diff_bbox(dlc_default, poisson, 8)
    check("3. Poisson blend runs and changes the face region",
          diff_p is not None and region_diff(dlc_default, poisson, (x1, y1, x2, y2)) > 0.02,
          f"paste={t_poisson*1000:.0f}ms, diff_bbox={diff_p}, "
          f"mean_diff_in_bbox={region_diff(dlc_default, poisson, (x1, y1, x2, y2)):.2f}")

    # ---- 4. Opacity 0.5 ---------------------------------------------------
    opacity = paste_with_look(dst_img, bgr_fake, M, target_face,
                              LookOptions(opacity=0.5))
    expected = cv2.addWeighted(dst_img, 0.5, dlc_default, 0.5, 0)
    op_diff = region_diff(dlc_default, opacity, (x1, y1, x2, y2))
    op_formula = np.array_equal(opacity, expected)
    op_zero = paste_with_look(dst_img, bgr_fake, M, target_face,
                              LookOptions(opacity=0.0))
    check("4. opacity 0.5 differs from 1.0 + matches DLC addWeighted formula",
          op_diff > 0.5 and op_formula,
          f"mean_diff_in_bbox={op_diff:.2f}, formula_equal={op_formula}, "
          f"opacity0==target: {np.array_equal(op_zero, dst_img)}")

    # ---- 5. Sharpness -----------------------------------------------------
    sharp = paste_with_look(dst_img, bgr_fake, M, target_face,
                            LookOptions(sharpness=0.8))
    lap_base = laplacian_energy(dlc_default[y1:y2, x1:x2])
    lap_sharp = laplacian_energy(sharp[y1:y2, x1:x2])
    outside_diff = region_diff(dlc_default, sharp,
                               (0, 0, x1 - 2, dst_img.shape[0]))
    check("5. sharpness=0.8 runs + raises face detail (Laplacian energy)",
          lap_sharp > lap_base * 1.1,
          f"laplacian base={lap_base:.2f} -> sharp={lap_sharp:.2f} "
          f"(+{100.0*(lap_sharp/max(lap_base,1e-6)-1):.0f}%), outside_bbox_diff={outside_diff:.3f}")

    # ---- 6. Temporal interpolation ----------------------------------------
    t0 = time.time()
    # Two genuinely different frames (target vs swapped result) so the blend
    # weight is observable: 0.2 * prev + 0.8 * cur.
    frame_a = dst_img
    frame_b = dlc_default
    expected_tb = cv2.addWeighted(frame_a, 1.0 - 0.2, frame_b, 0.2, 0)
    tb = temporal_blend(frame_a, frame_b, 0.2)
    tb_formula = np.array_equal(tb, expected_tb)
    tb_none = temporal_blend(None, frame_b, 0.2)
    tb_w0 = temporal_blend(frame_a, frame_b, 0.0)
    tb_w1 = temporal_blend(frame_a, frame_b, 1.0)
    tb_small = temporal_blend(frame_a[:16, :16], frame_b, 0.2)
    t_look = LookOptions(interpolation=True, interpolation_weight=0.2)
    # swap_frame_with_look must blend prev into the current swap result;
    # feed a deliberately different "prev" (the untouched target) so the
    # blend is measurable: 0.8 * prev + 0.2 * cur.
    cur = swap_frame_with_look(dst_img, engine.swapper, source_face, target_face,
                               t_look, prev=dst_img)
    expected_cur = cv2.addWeighted(dst_img, 0.8, dlc_default, 0.2, 0)
    cur_ok = np.array_equal(cur, expected_cur)
    # prev=None: returns the un-blended current swap (same as dlc_swap).
    cur_noprev = swap_frame_with_look(dst_img, engine.swapper, source_face,
                                      target_face, t_look, prev=None)
    noprev_ok = np.array_equal(cur_noprev, dlc_default)
    # look.interpolation=False with prev given: no blend.
    cur_off = swap_frame_with_look(dst_img, engine.swapper, source_face, target_face,
                                   LookOptions(interpolation=False), prev=dst_img)
    off_ok = np.array_equal(cur_off, dlc_default)
    interp_ok = (
        tb_formula
        and np.array_equal(tb_none, frame_b)
        and np.array_equal(tb_w0, frame_b) and np.array_equal(tb_w1, frame_b)
        and np.array_equal(tb_small, frame_b)
        and cur_ok and noprev_ok and off_ok
    )
    check("6. temporal interpolation (temporal_blend + swap_frame_with_look)",
          interp_ok,
          f"w=0.2 formula_equal={tb_formula}, prev=None->cur, w=0/1->cur, "
          f"shape-mismatch->cur, swap_frame_with_look(prev=target) formula_equal={cur_ok}, "
          f"prev=None->cur={noprev_ok}, interpolation=False->cur={off_ok}, "
          f"{time.time()-t0:.2f}s")

    # ---- 7. Optional video path (short clip, interpolation on) ------------
    video_info = None
    if not args.no_video:
        try:
            from engine import _video_frames_and_fps

            def make_pan_clip(src_path: str, out_path: str, frames: int = 12,
                              fps: float = 12.0, amp: float = 2.0) -> int:
                """Short 640x360 clip from a still with a gentle horizontal pan.

                A slow pan (2 px) is a realistic webcam-like motion: large
                enough that frames differ, small enough that DLC-style
                temporal interpolation (0.75*prev + 0.25*cur, chained)
                does not smear the identity away.
                """
                img = imread_unicode(src_path)
                if img is None:
                    raise RuntimeError(f"cannot read {src_path}")
                h, w = img.shape[:2]
                ratio = 16 / 9
                if w / h > ratio:
                    nw = int(h * ratio)
                    img = img[:, (w - nw) // 2:(w - nw) // 2 + nw]
                else:
                    nh = int(w / ratio)
                    img = img[(h - nh) // 2:(h - nh) // 2 + nh, :]
                base = cv2.resize(img, (640, 360), interpolation=cv2.INTER_AREA)
                path_v = out_path + ".video.mp4"
                writer = cv2.VideoWriter(path_v, cv2.VideoWriter_fourcc(*"mp4v"),
                                         fps, (640, 360))
                for i in range(frames):
                    dx = int(round(amp * np.sin(np.pi * i / max(1, frames - 1))))
                    mat = np.float32([[1, 0, dx], [0, 1, 0]])
                    writer.write(cv2.warpAffine(base, mat, (640, 360),
                                                borderMode=cv2.BORDER_REPLICATE))
                writer.release()
                os.replace(path_v, out_path)
                return frames

            clip = os.path.join(OUTPUTS_DIR, "dlc_parity_clip.mp4")
            out_video = os.path.join(OUTPUTS_DIR, "dlc_parity_video.mp4")
            out_video_plain = os.path.join(OUTPUTS_DIR, "dlc_parity_video_nointerp.mp4")
            n_clip = make_pan_clip(args.dst, clip, frames=12, fps=12.0, amp=2.0)
            look_video = LookOptions(
                interpolation=True, interpolation_weight=0.25,
                sharpness=0.3, forehead_height=0.7,
            )
            t0 = time.time()
            res = engine.swap_video(
                args.src, clip, out_video, which="largest", det_size=640,
                detect_every=3, look=look_video,
            )
            t_vid = time.time() - t0
            n_frames, fps_file = _video_frames_and_fps(out_video)

            def read_frames(path):
                cap = cv2.VideoCapture(path)
                frames = []
                while True:
                    ok, fr = cap.read()
                    if not ok:
                        break
                    frames.append(fr)
                cap.release()
                return frames

            out_frames = read_frames(out_video)
            in_frames = read_frames(clip)
            # Every output frame must contain a swapped face; the last frame
            # must still match the source identity (no lost frame at the end).
            sims = []
            for fr in out_frames:
                fs = engine._detect_faces(fr, with_embedding=True)
                sims.append(face_sim(fs[0], source_face) if fs else float("nan"))
            finite = [s for s in sims if np.isfinite(s)]
            last_sim = float(sims[-1]) if sims else float("nan")
            last_diff = (
                float(np.abs(out_frames[-1].astype(np.int16)
                             - in_frames[-1].astype(np.int16)).mean())
                if out_frames and in_frames else 0.0
            )

            # Interpolation must actually be applied: compare to the same
            # clip with interpolation off (one extra short run).
            res_plain = engine.swap_video(
                args.src, clip, out_video_plain, which="largest", det_size=640,
                detect_every=3,
                look=LookOptions(interpolation=False, sharpness=0.3,
                                 forehead_height=0.7),
            )
            plain_frames = read_frames(out_video_plain)
            interp_delta = (
                float(np.abs(out_frames[-1].astype(np.int16)
                             - plain_frames[-1].astype(np.int16)).mean())
                if plain_frames and len(plain_frames) == len(out_frames) else 0.0
            )
            # The first frame has no previous output -> it is the plain swap
            # (up to H.264/mp4v codec loss, measured ~2.5 grey levels).  Check
            # both: close to the plain run's frame 0 (< 1.5) and close to a
            # fresh frame-0 swap (< 4.0, codec loss only).
            first_face = engine._detect_faces(in_frames[0], with_embedding=False)[0]
            first_swap = engine._swap_look_face(
                in_frames[0].copy(), in_frames[0], source_face, first_face,
                LookOptions(interpolation=False, sharpness=0.3,
                            forehead_height=0.7),
            )
            first_delta = float(np.abs(out_frames[0].astype(np.int16)
                                       - first_swap.astype(np.int16)).mean())
            first_vs_plain = float(np.abs(out_frames[0].astype(np.int16)
                                          - plain_frames[0].astype(np.int16)).mean())
            first_equal = first_delta < 4.0 and first_vs_plain < 1.5
            # interp_delta_last: the interpolated last frame differs from the
            # non-interpolated one; and the non-interpolated last frame still
            # matches the source face (regression guard for the last frame).
            plain_last = plain_frames[-1] if plain_frames else None
            plain_last_sim = float("nan")
            if plain_last is not None:
                pfs = engine._detect_faces(plain_last, with_embedding=True)
                plain_last_sim = face_sim(pfs[0], source_face) if pfs else float("nan")
            plain_last_ok = np.isfinite(plain_last_sim) and plain_last_sim >= 0.40

            video_ok = (
                res.ok and res_plain.ok
                and os.path.isfile(out_video) and n_frames == n_clip
                and len(out_frames) == n_clip
                and len(finite) == n_frames
                and np.isfinite(last_sim) and last_sim >= 0.40
                and min(finite) >= 0.35
                and last_diff > 0.1
                and interp_delta > 0.3 and first_equal and plain_last_ok
            )
            video_info = (
                f"clip_frames={n_clip}, out_frames={n_frames} (file fps={fps_file:.0f}), "
                f"faces_all={len(finite)}/{n_frames}, sim min/mean/last="
                f"{min(finite):.2f}/{float(np.mean(finite)):.2f}/{last_sim:.2f}, "
                f"swap={t_vid:.1f}s ({res.fps:.1f} fps), "
                f"interp_delta_last={interp_delta:.2f}, "
                f"first_frame_unblended_delta={first_delta:.2f} (vs plain {first_vs_plain:.2f}), "
                f"nointerp_last_sim={plain_last_sim:.2f}"
            )
            check("7. engine.swap_video(..., look=interpolation+sharpness+forehead): "
                  "all frames written + last frame swapped/blended",
                  video_ok,
                  video_info + ("" if res.ok and res_plain.ok else f", err={res.message} / {res_plain.message}"))
        except Exception as exc:  # pragma: no cover - optional dependency
            import traceback
            traceback.print_exc()
            check("7. engine.swap_video(..., look=...)", False, f"exception: {exc}")

    # ---- 8. Seam / similarity comparison table -----------------------------
    t0 = time.time()
    legacy = engine.swapper.get(dst_img, target_face, source_face, paste_back=True)
    t_legacy = time.time() - t0
    t0 = time.time()
    feather = swap_paste(dst_img, bgr_fake, M, target_face, mode="feather",
                         color_match=True)
    t_feather = time.time() - t0
    color_match = paste_with_look(dst_img, bgr_fake, M, target_face,
                                  LookOptions(color_match=True))
    multiband = paste_with_look(dst_img, bgr_fake, M, target_face,
                                LookOptions(mask_mode="multiband", color_match=True))
    insight = paste_with_look(dst_img, bgr_fake, M, target_face,
                              LookOptions(mask_mode="insightface"))
    panels = [
        ("target", dst_img, "original"),
        ("legacy insightface", legacy, f"seam {seam_metric(legacy, bbox):.3f}"),
        ("feather + color (current)", feather,
         f"seam {seam_metric(feather, bbox):.3f}, {t_feather*1000:.0f}ms"),
        ("DLC default (new)", dlc_default,
         f"seam {seam_metric(dlc_default, bbox):.3f}, {t_dlc_paste*1000:.0f}ms"),
        ("DLC forehead 0.5", forehead,
         f"seam {seam_metric(forehead, bbox):.3f}"),
        ("DLC mouth 100", mouth, f"seam {seam_metric(mouth, bbox):.3f}"),
        ("DLC Poisson", poisson,
         f"seam {seam_metric(poisson, bbox):.3f}, {t_poisson*1000:.0f}ms"),
        ("DLC opacity 0.5", opacity, f"seam {seam_metric(opacity, bbox):.3f}"),
        ("DLC sharpness 0.8", sharp, f"seam {seam_metric(sharp, bbox):.3f}"),
        ("DLC color_match", color_match, f"seam {seam_metric(color_match, bbox):.3f}"),
        ("DLC multiband", multiband, f"seam {seam_metric(multiband, bbox):.3f}"),
        ("DLC insightface mask", insight, f"seam {seam_metric(insight, bbox):.3f}"),
    ]
    print("\nname                      seam(border/inside, lower=better)   sim_src  sim_tgt")
    metrics = {}
    for name, img, _sub in panels:
        fs = engine._detect_faces(img, with_embedding=True) if name != "target" else [target_face]
        f = fs[0] if fs else None
        s_src = face_sim(f, source_face)
        s_tgt = face_sim(f, target_face)
        seam = seam_metric(img, bbox)
        metrics[name] = (seam, s_src, s_tgt, len(fs))
        print(f"  {name:24s} seam={seam:.3f}  src={s_src:.3f}  tgt={s_tgt:.3f}  faces={len(fs)}",
              flush=True)
    print(f"timings: swap_model={t_swap*1000:.0f}ms  legacy_paste(total)={t_legacy*1000:.0f}ms  "
          f"feather+color={t_feather*1000:.0f}ms  DLC_paste={t_dlc_paste*1000:.0f}ms  "
          f"poisson={t_poisson*1000:.0f}ms  landmark={t_lm*1000:.0f}ms")

    # ---- 9. Contact sheet --------------------------------------------------
    sheet_path = contact_sheet(panels, bbox, args.out)
    check("9. contact sheet saved",
          bool(sheet_path) and os.path.isfile(args.out),
          f"{args.out} ({os.path.getsize(args.out) if os.path.isfile(args.out) else 0} bytes)")

    # ---- Summary -----------------------------------------------------------
    total = time.time() - t_start
    failed = [name for name, ok, _ in results if not ok]
    print(f"\nsummary: {len(results) - len(failed)}/{len(results)} checks passed, "
          f"total {total:.1f}s")
    if failed:
        print("FAILED checks: " + "; ".join(failed))
    print("RESULT: " + ("PASS" if not failed else "FAIL"))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
