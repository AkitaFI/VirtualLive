# -*- coding: utf-8 -*-
"""Blending + enhancer roadmap.

This module will hold:
  * ``swap_paste`` - a high quality, colour-matched, feathered paste-back of an
    inswapper 128x128 result (no square edges, no visible box);
  * ``FaceEnhancer`` - optional GFPGAN-1024 ONNX face restoration, GPU on Colab
    (512 -> 1024) or CUDA locally; disabled by default locally.

Colab worker (``colab_worker.py``) imports this module on the remote VM, so the
two paths (local and Colab) produce identical pixels.
"""
from __future__ import annotations

import os
import threading
from typing import Optional, Sequence, Tuple

import cv2
import numpy as np

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _as_float(img: np.ndarray) -> np.ndarray:
    return img.astype(np.float32)


def _laplacian_blend(
    base: np.ndarray,
    overlay: np.ndarray,
    alpha: np.ndarray,
    levels: int = 5,
) -> np.ndarray:
    """Multi-band (Laplacian pyramid) blend of overlay into base using float alpha."""
    a = np.clip(alpha, 0.0, 1.0).astype(np.float32)
    base_f = base.astype(np.float32)
    over_f = overlay.astype(np.float32)
    if levels <= 1 or min(base.shape[:2]) < 64:
        return np.clip(a * over_f + (1 - a) * base_f, 0, 255)

    gp_base = [base_f]
    gp_over = [over_f]
    gp_mask = [a]
    for _ in range(levels - 1):
        if min(gp_base[-1].shape[:2]) < 8:
            break
        gp_base.append(cv2.pyrDown(gp_base[-1]))
        gp_over.append(cv2.pyrDown(gp_over[-1]))
        gp_mask.append(cv2.pyrDown(gp_mask[-1]))

    lp_base, lp_over, lp_mask = [], [], []
    for i in range(len(gp_base) - 1):
        lp_base.append(gp_base[i] - cv2.pyrUp(gp_base[i + 1], dstsize=(gp_base[i].shape[1], gp_base[i].shape[0])))
        lp_over.append(gp_over[i] - cv2.pyrUp(gp_over[i + 1], dstsize=(gp_over[i].shape[1], gp_over[i].shape[0])))
    lp_base.append(gp_base[-1])
    lp_over.append(gp_over[-1])

    # Blend each band: low frequencies follow mask smoothly, high frequencies keep detail
    out_bands = []
    for i, (lb, lo) in enumerate(zip(lp_base, lp_over)):
        m = gp_mask[i] if i < len(gp_mask) else gp_mask[-1]
        m = np.clip(m, 0, 1)
        m3 = m if m.ndim == 2 else m[..., None]
        m3 = m3[..., None] if m3.ndim == 2 else m3
        out_bands.append(lo * m3 + lb * (1 - m3))
    out = out_bands[-1]
    for i in range(len(out_bands) - 2, -1, -1):
        out = cv2.pyrUp(out, dstsize=(out_bands[i].shape[1], out_bands[i].shape[0])) + out_bands[i]
    return np.clip(out, 0, 255).astype(np.uint8)


def color_match_crop(fake_bgr: np.ndarray, target_bgr: np.ndarray,
                     mask: Optional[np.ndarray] = None, strength: float = 0.7) -> np.ndarray:
    """Match colour statistics (LAB) and local tone of a swapped crop to target.

    ``fake_bgr`` and ``target_bgr`` must be the same size; ``mask`` is an
    optional float mask where >0.5 means "inside the face". Only the low
    frequencies are matched (histogram/mean/std in LAB + a blurred low-pass
    correction), so identity detail from the swap is preserved.
    """
    if fake_bgr.shape != target_bgr.shape:
        return fake_bgr
    if mask is None or float(mask.max()) <= 0:
        mask = np.ones(fake_bgr.shape[:2], np.float32)
    m = (mask > 0.5).astype(np.uint8)
    if m.sum() < 50:
        return fake_bgr

    fake_lab = cv2.cvtColor(fake_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    tgt_lab = cv2.cvtColor(target_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)

    for c in range(3):
        f = fake_lab[..., c][m > 0]
        t = tgt_lab[..., c][m > 0]
        f_mean, f_std = float(f.mean()), float(f.std()) + 1e-3
        t_mean, t_std = float(t.mean()), float(t.std()) + 1e-3
        # Limit gain so a very different exposure does not crush the swap
        gain = float(np.clip(t_std / f_std, 0.75, 1.35))
        matched = (fake_lab[..., c] - f_mean) * gain + t_mean
        fake_lab[..., c] = fake_lab[..., c] * (1.0 - strength) + matched * strength

    # Local low-frequency correction: compare heavily blurred luminance and
    # add the difference (keeps skin lighting consistent across the face).
    f_l = cv2.GaussianBlur(fake_lab[..., 0], (0, 0), 18)
    t_l = cv2.GaussianBlur(tgt_lab[..., 0], (0, 0), 18)
    diff = (t_l - f_l) * strength * 0.55
    fake_lab[..., 0] = np.clip(fake_lab[..., 0] + diff, 0, 255)

    out = cv2.cvtColor(np.clip(fake_lab, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)
    # Keep the result close to the original swap outside the mask
    alpha = cv2.GaussianBlur(m.astype(np.float32), (0, 0), 6)[..., None]
    out = np.clip(out * alpha + fake_bgr * (1 - alpha), 0, 255).astype(np.uint8)
    return out


def face_alpha_mask(size: int, feather: float = 0.16, shape: float = 0.44) -> np.ndarray:
    """Elliptical face alpha in aligned-square space (0..1, 0 at borders)."""
    mask = np.zeros((size, size), np.float32)
    cx = cy = size / 2.0
    axes = (int(size * shape), int(size * shape * 1.12))
    cv2.ellipse(mask, (int(cx), int(cy)), axes, 0, 0, 360, 1.0, -1)
    k = max(3, int(size * feather) * 2 + 1)
    mask = cv2.GaussianBlur(mask, (k, k), size * feather * 0.55)
    # Fade to zero in the outer 6% so the square never shows
    coords = np.arange(size, dtype=np.float32)
    d = np.minimum(coords, coords[::-1]) / (size * 0.06)
    t = np.clip(np.minimum.outer(d, d), 0, 1)
    t = t * t * (3 - 2 * t)
    return np.clip(mask * t, 0.0, 1.0)


# ---------------------------------------------------------------------------
# High-quality paste-back for inswapper
# ---------------------------------------------------------------------------
def swap_paste(
    frame_bgr: np.ndarray,
    bgr_fake: np.ndarray,
    affine_M: np.ndarray,
    target_face=None,
    *,
    mode: str = "feather",
    color_match: bool = True,
    feather: float = 0.16,
    color_strength: float = 0.45,
    alpha_boost: float = 1.0,
    content_mask: bool = False,
    content_thresh: float = 14.0,
) -> np.ndarray:
    """Paste an inswapper aligned result back onto the frame.

    Parameters
    ----------
    frame_bgr : original target frame (uint8 BGR)
    bgr_fake : 128x128 aligned swap result (uint8 BGR) or larger
    affine_M : 2x3 matrix from the aligned crop to the frame (face_align.norm_crop2)
    target_face : optional insightface Face (used for a bounding-box guard and
        for the optional skin-region mask)
    mode : "feather" (default; feathered elliptical mask + colour match),
           "multiband" (Laplacian pyramid blend, softer for large faces),
           "insightface" (legacy paste_back for comparison)
    content_mask : additionally derive the alpha from the actual swap
        difference (|fake - aligned target|). This follows hair/ears/jaw and
        avoids painting a cleaned-up face over the forehead and background,
        which is what makes big faces look pasted.
    """
    frame = frame_bgr
    h, w = frame.shape[:2]
    crop_size = int(bgr_fake.shape[0])
    IM = cv2.invertAffineTransform(affine_M)
    corners = np.float32([[0, 0], [crop_size, 0], [crop_size, crop_size], [0, crop_size]])
    tr = (IM[:, :2] @ corners.T).T + IM[:, 2]
    pad = 3
    x1 = max(0, int(np.floor(tr[:, 0].min())) - pad)
    y1 = max(0, int(np.floor(tr[:, 1].min())) - pad)
    x2 = min(w, int(np.ceil(tr[:, 0].max())) + pad)
    y2 = min(h, int(np.ceil(tr[:, 1].max())) + pad)
    if x2 - x1 < 8 or y2 - y1 < 8:
        return frame

    im_local = IM.copy()
    im_local[0, 2] -= x1
    im_local[1, 2] -= y1
    rw, rh = x2 - x1, y2 - y1

    # Resize the aligned fake to the crop size if needed
    if crop_size != 128:
        bgr_fake = cv2.resize(bgr_fake, (128, 128), interpolation=cv2.INTER_AREA)
        crop_size = 128

    alpha_align = face_alpha_mask(crop_size, feather=feather)
    # Content-aware mask: only take pixels the swap actually changed. The
    # aligned target crop is re-derived from the frame, so no extra model call.
    if content_mask:
        try:
            from insightface.utils import face_align
            kps = getattr(target_face, "kps", None)
            if kps is not None and len(kps) >= 5:
                aligned_target, _ = face_align.norm_crop2(
                    frame_bgr, np.asarray(kps, np.float32)[:5], crop_size
                )
                diff = np.abs(
                    bgr_fake.astype(np.float32) - aligned_target.astype(np.float32)
                ).mean(axis=2)
                # Normalised to 0..1; soft ramp around the threshold so the mask
                # follows the swap footprint without a hard edge.
                soft = np.clip((diff - content_thresh * 0.55) / (content_thresh * 0.9), 0.0, 1.0)
                soft = cv2.GaussianBlur(soft, (0, 0), 2.2)
                # Keep a floor so the central face is always fully swapped.
                yy, xx = np.mgrid[0:crop_size, 0:crop_size].astype(np.float32)
                cx = cy = crop_size / 2.0
                r = np.sqrt(((xx - cx) / (crop_size * 0.30)) ** 2 + ((yy - cy) / (crop_size * 0.34)) ** 2)
                centre = np.clip(1.35 - r, 0.0, 1.0)
                soft = np.maximum(soft, centre)
                # Fade to zero at the square border.
                border = np.minimum.reduce([
                    np.clip(xx / (crop_size * 0.05), 0, 1),
                    np.clip((crop_size - 1 - xx) / (crop_size * 0.05), 0, 1),
                    np.clip(yy / (crop_size * 0.05), 0, 1),
                    np.clip((crop_size - 1 - yy) / (crop_size * 0.05), 0, 1),
                ])
                alpha_align = alpha_align * soft * border
        except Exception:
            pass
    alpha = cv2.warpAffine(alpha_align, im_local, (rw, rh), flags=cv2.INTER_LINEAR,
                           borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    # Extra guard: fade out anything outside the detected face's bbox (with 12% margin)
    if target_face is not None and hasattr(target_face, "bbox") and target_face.bbox is not None:
        bx1, by1, bx2, by2 = [float(v) for v in target_face.bbox[:4]]
        bw, bh = max(1.0, bx2 - bx1), max(1.0, by2 - by1)
        gx1, gy1 = bx1 - 0.10 * bw, by1 - 0.16 * bh
        gx2, gy2 = bx2 + 0.10 * bw, by2 + 0.10 * bh
        xs = np.arange(x1, x2, dtype=np.float32)
        ys = np.arange(y1, y2, dtype=np.float32)
        fx = np.clip(np.minimum(xs - gx1, gx2 - xs) / (0.12 * bw), 0, 1)
        fy = np.clip(np.minimum(ys - gy1, gy2 - ys) / (0.10 * bh), 0, 1)
        fade = np.minimum.outer(fy, fx)
        fade = fade * fade * (3 - 2 * fade)
        alpha = np.minimum(alpha, fade)
    alpha = np.clip(alpha * alpha_boost, 0, 1)

    fake_crop = cv2.warpAffine(bgr_fake, im_local, (rw, rh), flags=cv2.INTER_LANCZOS4,
                               borderMode=cv2.BORDER_REPLICATE)
    target_crop = frame[y1:y2, x1:x2]
    work = fake_crop
    if color_match:
        work = color_match_crop(fake_crop, target_crop, mask=alpha, strength=color_strength)

    if mode == "multiband":
        blended = _laplacian_blend(target_crop, work, alpha, levels=5)
    else:
        a = alpha[..., None]
        blended = np.clip(a * work.astype(np.float32) + (1 - a) * target_crop.astype(np.float32), 0, 255).astype(np.uint8)
    out = frame.copy()
    out[y1:y2, x1:x2] = blended
    return out


# ---------------------------------------------------------------------------
# Optional face enhancer (GFPGAN-1024 / CodeFormer ONNX)
# ---------------------------------------------------------------------------
FFHQ_TEMPLATE = np.float32([
    [192.98138, 239.94708],
    [318.90277, 240.19366],
    [256.63416, 314.01935],
    [201.26117, 371.41043],
    [313.08905, 371.15118],
]) / 512.0


class FaceEnhancer:
    """GFPGAN-1024 ONNX face restoration (512 -> 1024), optional.

    Runs on the active ORT providers (CUDA on Colab T4 / local CUDA, DML or CPU
    locally; slow on CPU). Model: ``gfpgan-1024.onnx`` (365 MB), input
    [1,3,512,512] RGB in [-1,1], output [1,3,1024,1024].
    """

    def __init__(self, model_path: str, providers: Optional[Sequence[object]] = None,
                 log=None) -> None:
        import onnxruntime as ort
        self.model_path = model_path
        self.log = log or (lambda m: None)
        if not os.path.isfile(model_path):
            raise RuntimeError(f"GFPGAN модель не найдена: {model_path}")
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            model_path, sess_options=so, providers=providers or ["CPUExecutionProvider"]
        )
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.input_size = 512
        self.providers = self.session.get_providers()

    @staticmethod
    def _preprocess(aligned_bgr: np.ndarray) -> np.ndarray:
        rgb = aligned_bgr[:, :, ::-1]
        chw = np.transpose(rgb, (2, 0, 1)).astype(np.float32)
        chw *= (1.0 / 127.5)
        chw -= 1.0
        return chw[np.newaxis, ...]

    @staticmethod
    def _postprocess(output: np.ndarray, size: int) -> np.ndarray:
        face = output[0].astype(np.float32)
        face = (face + 1.0) * 127.5
        np.clip(face, 0, 255, out=face)
        face = face.astype(np.uint8).transpose(1, 2, 0)
        face = face[:, :, ::-1].copy()
        if face.shape[0] != size or face.shape[1] != size:
            face = cv2.resize(face, (size, size), interpolation=cv2.INTER_LANCZOS4)
        return face

    def enhance_frame(self, frame: np.ndarray, faces, blend: float = 0.85,
                      feather: float = 0.18) -> np.ndarray:
        """Enhance each detected face in the frame (in place on a copy)."""
        if not faces:
            return frame
        out = frame.copy()
        for face in faces:
            kps = getattr(face, "kps", None)
            if kps is None:
                continue
            kps = np.asarray(kps, dtype=np.float32)[:5]
            if kps.shape != (5, 2) or not np.isfinite(kps).all():
                continue
            try:
                M, _ = cv2.estimateAffinePartial2D(
                    kps, FFHQ_TEMPLATE * 512, method=cv2.LMEDS
                )
                if M is None or not np.isfinite(M).all():
                    continue
                aligned = cv2.warpAffine(out, M, (512, 512), flags=cv2.INTER_LINEAR,
                                         borderMode=cv2.BORDER_REPLICATE)
                blob = self._preprocess(aligned)
                result = self.session.run(None, {self.input_name: blob})[0]
                enhanced = self._postprocess(result, 512)
                inv = cv2.invertAffineTransform(M)
                # bbox guard mask in frame coordinates
                bx1, by1, bx2, by2 = [float(v) for v in face.bbox[:4]]
                h, w = out.shape[:2]
                fx1 = max(0, int(np.floor(bx1)))
                fy1 = max(0, int(np.floor(by1)))
                fx2 = min(w, int(np.ceil(bx2)))
                fy2 = min(h, int(np.ceil(by2)))
                if fx2 <= fx1 or fy2 <= fy1:
                    continue
                local = inv.copy()
                local[0, 2] -= fx1
                local[1, 2] -= fy1
                rw, rh = fx2 - fx1, fy2 - fy1
                a = face_alpha_mask(512, feather=feather, shape=0.42)
                alpha = cv2.warpAffine(a, local, (rw, rh), flags=cv2.INTER_LINEAR,
                                       borderValue=0)
                # oval guard so the crop edges never bleed outside the face
                xs = np.arange(fx1, fx2, dtype=np.float32)
                ys = np.arange(fy1, fy2, dtype=np.float32)
                dx = (2 * xs - bx1 - bx2) / max(1.0, (bx2 - bx1))
                dy = (2 * ys - by1 - by2) / max(1.0, (by2 - by1))
                fade = np.clip((1 - dx ** 2 - dy[:, None] ** 2) / 0.32, 0, 1)
                fade = fade * fade * (3 - 2 * fade)
                alpha = np.minimum(alpha, fade) * blend
                restored = cv2.warpAffine(enhanced, local, (rw, rh), flags=cv2.INTER_LANCZOS4,
                                          borderMode=cv2.BORDER_REPLICATE)
                target = out[fy1:fy2, fx1:fx2]
                aa = alpha[..., None]
                blended = np.clip(aa * restored.astype(np.float32) + (1 - aa) * target.astype(np.float32),
                                  0, 255).astype(np.uint8)
                out[fy1:fy2, fx1:fx2] = blended
            except Exception as exc:  # keep frame usable even if enhancer fails
                self.log(f"Энхансер: пропуск лица ({exc})")
                continue
        return out


def enhancer_model_path(models_dir: str) -> str:
    return os.path.join(models_dir, "gfpgan-1024.onnx")


__all__ = [
    "swap_paste", "color_match_crop", "face_alpha_mask", "FaceEnhancer",
    "FFHQ_TEMPLATE", "enhancer_model_path",
]
