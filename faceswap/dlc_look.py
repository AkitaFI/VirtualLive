# -*- coding: utf-8 -*-
"""DLC-style face swap "look": masks, forehead fade, mouth mask, Poisson,
opacity, sharpness and temporal interpolation.

Independent implementation of the visual pipeline used by Deep-Live-Cam 2.9
(AGPL-3.0).  No DLC source code is copied: this module implements the same
*algorithms* (math) from scratch so that our Face Swap app produces a similar
result while staying a separate codebase.

Pipeline (same order as DLC's ``paste_swapped_face`` + post-processing):

    1. swap model runs with ``paste_back=False`` -> (bgr_fake 128x128, M)
       (or the caller passes a pre-computed ``bgr_fake``/``M`` to
       :func:`paste_with_look` for the async webcam path);
    2. paste-back:
         * ``mask_mode="dlc"``          - DLC "fast paste": cached feathered
           elliptical alpha template (``dlc_soft_alpha``), warped with the
           inverse affine inside the face crop, optional forehead fade, base
           alpha blend;
         * ``mask_mode="feather"`` / ``"multiband"`` - our ``blending.swap_paste``
           (feathered elliptical mask / Laplacian pyramid blend);
         * ``mask_mode="insightface"``  - classic insightface ``paste_back``
           math (affine white mask, erode + blur, blend) re-derived from
           ``bgr_fake``/``M`` without running the model twice;
    3. optional mouth mask: preserve the original lower mouth / lips from the
       pre-swap frame (needs ``landmark_2d_106``; skipped when unavailable);
    4. optional Poisson seamless blend (``cv2.seamlessClone``) using a fixed
       elliptical mask derived from the swap's own affine (no landmark
       jitter), falling back to a bbox ellipse;
    5. optional opacity blend between the original and the swapped frame;
    6. optional face sharpening (unsharp mask, sigma 3, DLC math);
    7. optional GFPGAN face enhancer (``look.enhance`` or caller-side).

Temporal interpolation is *not* global state here: :func:`temporal_blend` is a
pure helper and the caller owns the previous-frame variable.  The convenience
wrapper :func:`swap_frame_with_look` performs swap + interpolation in one call
(feed its return value back as ``prev`` on the next frame).

Landmarks: mouth mask / forehead fade / enhancer need ``landmark_2d_106``.
``FaceAnalysis`` should be created with
``allowed_modules=["detection", "recognition", "landmark_2d_106"]`` (or call
:func:`ensure_landmarks` to load ``2d106det.onnx`` lazily).  Every optional
step degrades gracefully (is skipped) when landmarks are missing.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

_LOG = logging.getLogger("faceswap.dlc_look")

# Mask modes accepted by LookOptions.mask_mode.
MASK_MODES = ("dlc", "feather", "multiband", "insightface")

# DLC defaults (see their globals.py): the soft-alpha template, mouth-mask
# blur, face-mask blur, sharpening sigma and the mouth slider range.
_SOFT_ALPHA_BLUR = (31, 31)
_SOFT_ALPHA_SIGMA = 12.0
_MOUTH_MASK_BLUR = (15, 15)
_POISSON_MASK_BLUR = (31, 31)
_POISSON_MASK_SIGMA = 12.0
_SHARPEN_SIGMA = 3.0
_ENHANCER_BLEND = 0.85


def _to_float(value, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return out if np.isfinite(out) else float(default)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------
@dataclass
class LookOptions:
    """Settings for the DLC-style look.

    All fields have DLC-like defaults: by default the swap is fully applied
    (opacity 1.0) with the DLC soft elliptical mask, no forehead/mouth mask,
    no Poisson blend, no sharpening, no colour matching, no enhancer and no
    temporal interpolation.

    ``mask_mode``
        ``"dlc"`` (default) DLC feathered ellipse; ``"feather"`` / ``"multiband"``
        our higher-quality paste from ``blending.swap_paste``; ``"insightface"``
        classic insightface paste-back math.
    ``forehead_height``
        1.0 = off.  0.0..1.0 fades the top of the swapped ellipse so the
        original hairline/forehead is kept (0.0 keeps the whole forehead).
        Needs brow landmarks (106 / 68 / 5 kps fallback).
    ``mouth_mask`` / ``mouth_mask_size``
        Preserve the original lower mouth.  Size is the DLC slider range
        0..100: 0 = tight lip outline, 100 = expanded down to the chin.
        Needs ``landmark_2d_106``; ignored when landmarks are absent.
    ``poisson_blend``
        Blend the swapped face with ``cv2.seamlessClone`` (affine-ellipse mask).
    ``opacity``
        0.0 = original frame, 1.0 = fully swapped.  When 0 the swap model is
        not even called (same early exit as DLC's ``process_frame``).
    ``sharpness``
        Unsharp-mask strength on the swapped face bbox (0 = off, DLC range 0..5).
    ``color_match``
        Match LAB colour statistics of the swap crop to the target (our
        ``blending.color_match_crop``); DLC has no per-face colour match
        (its "Fix Blueish Cam" is a capture-level correction), so this is off
        by default and opt-in.
    ``enhance``
        Run GFPGAN-1024 on the swapped face (lazy load, silently skipped if
        the model is missing).  When False, GFPGAN is never loaded here.
    ``interpolation`` / ``interpolation_weight``
        Temporal blend of consecutive output frames (0..1, weight of the
        current frame; DLC default 0.2).  Used by :func:`swap_frame_with_look`
        and by the video/webcam integrations.
    """

    mask_mode: str = "dlc"
    forehead_height: float = 1.0
    mouth_mask: bool = False
    mouth_mask_size: float = 0.0
    poisson_blend: bool = False
    opacity: float = 1.0
    sharpness: float = 0.0
    color_match: bool = False
    enhance: bool = False
    interpolation: bool = False
    interpolation_weight: float = 0.2

    def __post_init__(self) -> None:
        mode = str(self.mask_mode or "dlc").strip().lower()
        aliases = {
            "dlc": "dlc",
            "soft": "dlc",
            "feather": "feather",
            "multiband": "multiband",
            "insightface": "insightface",
            "legacy": "insightface",
        }
        self.mask_mode = aliases.get(mode, "dlc")
        self.forehead_height = _to_float(self.forehead_height, 1.0)
        self.mouth_mask = bool(self.mouth_mask)
        self.mouth_mask_size = _to_float(self.mouth_mask_size, 0.0)
        self.poisson_blend = bool(self.poisson_blend)
        self.opacity = _to_float(self.opacity, 1.0)
        self.sharpness = _to_float(self.sharpness, 0.0)
        self.color_match = bool(self.color_match)
        self.enhance = bool(self.enhance)
        self.interpolation = bool(self.interpolation)
        self.interpolation_weight = _to_float(self.interpolation_weight, 0.2)

    def needs_landmarks(self) -> bool:
        """True when forehead fade or mouth mask are active."""
        return look_needs_landmarks(self)


def look_needs_landmarks(look: Optional[LookOptions]) -> bool:
    """Whether a look needs 2d106 landmarks (DLC: mouth mask or forehead)."""
    if look is None:
        return False
    return bool(look.mouth_mask) or float(look.forehead_height) < 1.0


# DLC name for the same predicate.
masking_needs_landmarks = look_needs_landmarks


# ---------------------------------------------------------------------------
# Frame normalisation
# ---------------------------------------------------------------------------
def _normalize_frame(frame) -> Optional[np.ndarray]:
    if frame is None:
        return None
    if not isinstance(frame, np.ndarray):
        frame = np.asarray(frame)
    if frame.ndim == 2:
        frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError(f"expected BGR frame, got shape {frame.shape}")
    if frame.dtype != np.uint8:
        frame = np.clip(frame, 0, 255).astype(np.uint8)
    if not frame.flags["C_CONTIGUOUS"]:
        frame = np.ascontiguousarray(frame)
    return frame


def _same_shape(a: Optional[np.ndarray], b: np.ndarray) -> bool:
    return (
        isinstance(a, np.ndarray)
        and a.ndim == 3
        and a.shape == b.shape
        and a.dtype == b.dtype
    )


# ---------------------------------------------------------------------------
# DLC soft alpha template
# ---------------------------------------------------------------------------
_SOFT_ALPHA_CACHE: Dict[int, np.ndarray] = {}
_SOFT_ALPHA_LOCK = threading.Lock()


def dlc_soft_alpha(size: int = 128) -> np.ndarray:
    """Feathered elliptical alpha in aligned-face space, uint8 [0, 255].

    Equivalent math to DLC's ``_get_soft_alpha``:

    * ellipse at the square centre with axes ``0.44 * size``;
    * ``GaussianBlur(kernel=(31, 31), sigma=12)``;
    * fade to zero over the outer ``size / 16`` pixels (8 px at 128) with a
      smoothstep so the inverse warp has no square-edge seam.

    The template is cached per size (do not modify the returned array in
    place; warp a copy).  ``size`` is expected to be the aligned model size
    (128 for inswapper).
    """
    size = int(size)
    if size <= 0:
        raise ValueError("size must be positive")
    cached = _SOFT_ALPHA_CACHE.get(size)
    if cached is not None:
        return cached
    with _SOFT_ALPHA_LOCK:
        cached = _SOFT_ALPHA_CACHE.get(size)
        if cached is not None:
            return cached
        mask = np.zeros((size, size), dtype=np.uint8)
        center = (size // 2, size // 2)
        axes = (int(size * 0.44), int(size * 0.44))
        cv2.ellipse(mask, center, axes, 0, 0, 360, 255, -1)
        mask = cv2.GaussianBlur(mask, _SOFT_ALPHA_BLUR, _SOFT_ALPHA_SIGMA)
        coords = np.arange(size, dtype=np.float32)
        distance = np.minimum(coords, coords[::-1])
        edge = float(size) / 16.0
        t = np.minimum(np.minimum.outer(distance, distance) / edge, 1.0)
        mask = np.rint(mask.astype(np.float32) * (t * t * (3.0 - 2.0 * t))).astype(np.uint8)
        _SOFT_ALPHA_CACHE[size] = mask
        return mask


# ---------------------------------------------------------------------------
# Forehead fade (brow landmarks)
# ---------------------------------------------------------------------------
def _forehead_gradient(face, height: float) -> Optional[Tuple[int, int]]:
    """Rows (start, end) of the forehead fade in target-frame coordinates.

    ``height >= 1`` disables the fade.  The fade starts at the bbox top and
    ends at ``top + (1 - height) * (brow_y - top)`` where ``brow_y`` is the
    upper brow arc (106-point indices 43..51 / 97..105, or 68-point 17..26,
    or the eye-centre keypoints as a last resort).
    """
    try:
        height = float(height)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(height) or height >= 1.0:
        return None
    height = max(0.0, height)
    bbox = getattr(face, "bbox", None) if face is not None else None
    if bbox is None:
        return None
    try:
        bbox = np.asarray(bbox, dtype=np.float32).reshape(-1)
    except Exception:
        return None
    if bbox.size < 4 or not np.isfinite(bbox[1]):
        return None
    top = max(0, int(bbox[1]))
    candidates = (
        ("landmark_2d_106", list(range(43, 52)) + list(range(97, 106))),
        ("landmark_2d_68", list(range(17, 27))),
        ("landmark_3d_68", list(range(17, 27))),
        ("kps", [0, 1]),
    )
    for field_name, indices in candidates:
        points = getattr(face, field_name, None)
        if not isinstance(points, np.ndarray) or points.ndim != 2 or points.shape[1] < 2:
            continue
        if len(points) <= indices[-1]:
            continue
        brow = float(np.min(points[indices, 1]))
        if not np.isfinite(brow) or brow <= top:
            continue
        end = int(top + (1.0 - height) * (brow - top))
        # DLC keeps a 10 px ramp for height==0 and a 20 px ramp otherwise.
        start = max(0, end - (10 if height <= 0.0 else 20))
        return start, end
    return None


def _fade_forehead(alpha: np.ndarray, origin_y: int, gradient: Optional[Tuple[int, int]]) -> np.ndarray:
    """Multiply the rows of a warped alpha mask in place (never the template)."""
    if gradient is None:
        return alpha
    start, end = int(gradient[0]), int(gradient[1])
    rows_total = int(alpha.shape[0])
    first = max(0, start - int(origin_y))
    stop = min(rows_total, end - int(origin_y))
    if first > 0:
        alpha[: min(first, rows_total)] = 0
    if 0 <= first < stop:
        rows = np.arange(first, stop, dtype=np.float32) + float(origin_y)
        if end > start:
            weights = (rows - float(start)) / float(end - start)
        else:
            weights = np.ones(rows.shape, dtype=np.float32)
        weights = np.clip(weights, 0.0, 1.0)
        block = alpha[first:stop].astype(np.float32)
        block = block * (weights[:, None] if alpha.ndim == 2 else weights)
        alpha[first:stop] = block.astype(alpha.dtype)
    return alpha


# ---------------------------------------------------------------------------
# Mouth mask (original lower mouth preserved)
# ---------------------------------------------------------------------------
def _valid_landmarks(face, min_points: int = 64) -> Optional[np.ndarray]:
    landmarks = getattr(face, "landmark_2d_106", None) if face is not None else None
    if not isinstance(landmarks, np.ndarray):
        return None
    if landmarks.ndim != 2 or landmarks.shape[0] < min_points or landmarks.shape[1] < 2:
        return None
    points = np.asarray(landmarks, dtype=np.float32)
    if not np.isfinite(points[:min_points, :2]).all():
        return None
    return points


def lower_mouth_mask(
    face,
    frame: np.ndarray,
    mouth_mask_size: float = 0.0,
) -> Tuple[np.ndarray, Optional[np.ndarray], Tuple[int, int, int, int], Optional[np.ndarray]]:
    """Build the lower-mouth mask / cutout from the *original* frame.

    Returns ``(mask, mouth_cutout, mouth_box, polygon)`` like DLC's
    ``create_lower_mouth_mask``:

    * polygon = outer mouth landmarks 52..63 (insightface 2d106 layout used by
      DLC's shipped version), expanded about its centroid by
      ``1 + 2*s`` and stretched downwards by the same factor for points below
      the centroid, where ``s = clamp(mouth_mask_size / 100, 0, 1)``;
    * 10 % bbox padding, fillPoly, GaussianBlur(15, 15, 0);
    * cutout = the same bbox copied from the pre-swap frame.

    If landmarks are missing/invalid the result is
    ``(zeros, None, (0,0,0,0), None)`` and callers skip the mouth mask.
    """
    if frame is None:
        return np.zeros((0, 0), dtype=np.uint8), None, (0, 0, 0, 0), None
    frame_h, frame_w = frame.shape[:2]
    mask = np.zeros((frame_h, frame_w), dtype=np.uint8)
    landmarks = _valid_landmarks(face)
    if landmarks is None:
        return mask, None, (0, 0, 0, 0), None
    try:
        order = list(range(52, 64))
        points = landmarks[order, :2].astype(np.float32)
        if not np.isfinite(points).all():
            return mask, None, (0, 0, 0, 0), None
        center = points.mean(axis=0)
        if not np.isfinite(center).all():
            return mask, None, (0, 0, 0, 0), None
        s = _clamp(_to_float(mouth_mask_size, 0.0) / 100.0, 0.0, 1.0)
        expansion = 1.0 + s * 2.0       # 1x .. 3x
        chin_bias = 1.0 + s * 2.0       # extra downward stretch
        offsets = points - center
        scale_y = np.where(offsets[:, 1] > 0.0, expansion * chin_bias, expansion)
        expanded = points.copy()
        expanded[:, 0] = center[0] + offsets[:, 0] * expansion
        expanded[:, 1] = center[1] + offsets[:, 1] * scale_y
        if not np.isfinite(expanded).all():
            return mask, None, (0, 0, 0, 0), None
        poly = expanded.astype(np.int32)

        min_x, min_y = int(poly[:, 0].min()), int(poly[:, 1].min())
        max_x, max_y = int(poly[:, 0].max()), int(poly[:, 1].max())
        pad_x = int((max_x - min_x) * 0.1)
        pad_y = int((max_y - min_y) * 0.1)
        min_x = max(0, min_x - pad_x)
        min_y = max(0, min_y - pad_y)
        max_x = min(frame_w, max_x + pad_x)
        max_y = min(frame_h, max_y + pad_y)
        if max_x <= min_x or max_y <= min_y:
            return mask, None, (0, 0, 0, 0), None

        mask_roi = np.zeros((max_y - min_y, max_x - min_x), dtype=np.uint8)
        rel = poly - np.array([min_x, min_y], dtype=np.int32)
        cv2.fillPoly(mask_roi, [rel], 255)
        mask_roi = cv2.GaussianBlur(mask_roi, _MOUTH_MASK_BLUR, 0)
        mask[min_y:max_y, min_x:max_x] = mask_roi
        cutout = frame[min_y:max_y, min_x:max_x].copy()
        return mask, cutout, (min_x, min_y, max_x, max_y), poly
    except Exception as exc:  # pragma: no cover - defensive
        _LOG.debug("lower_mouth_mask failed: %s", exc)
        return mask, None, (0, 0, 0, 0), None


def apply_mouth_area(
    frame: np.ndarray,
    mouth_cutout: Optional[np.ndarray],
    mouth_box: Tuple[int, int, int, int],
    mouth_polygon: Optional[np.ndarray],
) -> np.ndarray:
    """Paste the original mouth back onto the swapped frame (DLC math).

    The polygon is re-rasterised in the ROI, feathered with a Gaussian blur
    (kernel = 2 * clamp(min(box_w, box_h) // 8, 1, 30) + 1), normalised to
    0..1 and used to lerp original cutout over the swapped ROI.
    """
    if (
        frame is None
        or mouth_cutout is None
        or mouth_box is None
        or mouth_polygon is None
        or mouth_cutout.size == 0
        or len(mouth_polygon) < 3
    ):
        return frame
    try:
        min_x, min_y, max_x, max_y = [int(v) for v in mouth_box]
        frame_h, frame_w = frame.shape[:2]
        min_x, max_x = max(0, min_x), min(frame_w, max_x)
        min_y, max_y = max(0, min_y), min(frame_h, max_y)
        box_w, box_h = max_x - min_x, max_y - min_y
        if box_w <= 0 or box_h <= 0:
            return frame
        roi = frame[min_y:max_y, min_x:max_x]
        cutout = mouth_cutout
        if cutout.shape[:2] != (box_h, box_w):
            cutout = cv2.resize(cutout, (box_w, box_h), interpolation=cv2.INTER_LINEAR)
        poly_roi = np.zeros((box_h, box_w), dtype=np.uint8)
        rel = np.asarray(mouth_polygon, dtype=np.float32) - np.array([min_x, min_y], dtype=np.float32)
        cv2.fillPoly(poly_roi, [rel.astype(np.int32)], 255)
        feather = max(1, min(30, min(box_w, box_h) // 8))
        kernel = 2 * feather + 1
        soft = cv2.GaussianBlur(poly_roi.astype(np.float32), (kernel, kernel), 0)
        max_val = float(soft.max())
        if max_val > 1e-6:
            soft = soft / max_val
        else:
            soft.fill(0.0)
        mask = soft[..., None]
        blended = cutout.astype(np.float32) * mask + roi.astype(np.float32) * (1.0 - mask)
        out = frame.copy()
        out[min_y:max_y, min_x:max_x] = np.clip(blended, 0, 255).astype(np.uint8)
        return out
    except Exception as exc:  # pragma: no cover - defensive
        _LOG.debug("apply_mouth_area failed: %s", exc)
        return frame


def _apply_mouth_look(
    swapped: np.ndarray,
    face,
    original: np.ndarray,
    mouth_mask_size: float,
) -> np.ndarray:
    _mask, cutout, box, polygon = lower_mouth_mask(face, original, mouth_mask_size)
    if cutout is None or tuple(box) == (0, 0, 0, 0) or polygon is None:
        return swapped
    return apply_mouth_area(swapped, cutout, box, polygon)


# ---------------------------------------------------------------------------
# Paste-back: DLC soft-alpha fast paste
# ---------------------------------------------------------------------------
def _dlc_fast_paste(
    frame: np.ndarray,
    bgr_fake: np.ndarray,
    M: np.ndarray,
    forehead: Optional[Tuple[int, int]] = None,
    color_match: bool = False,
) -> np.ndarray:
    """DLC-equivalent "fast paste": warp fake + cached alpha template, blend.

    Only the face crop is touched; cost is O(crop area).  Same geometry as
    DLC's ``_fast_paste_back``: inverse-affine corners give the crop (+2 px
    interpolation pad), fake is warped with BORDER_REPLICATE, the soft alpha
    template with zero border, optional forehead rows faded, optional colour
    match on the crop, then a uint8 alpha blend.
    """
    h, w = frame.shape[:2]
    fake = bgr_fake
    face_h, face_w = fake.shape[:2]
    if face_h != face_w:
        fake = cv2.resize(fake, (128, 128), interpolation=cv2.INTER_AREA)
        face_h = face_w = 128
    IM = cv2.invertAffineTransform(M)
    corners = np.float32([[0, 0], [face_w, 0], [face_w, face_h], [0, face_h]])
    transformed = (IM[:, :2] @ corners.T).T + IM[:, 2]
    x1 = int(np.floor(transformed[:, 0].min()))
    x2 = int(np.ceil(transformed[:, 0].max()))
    y1 = int(np.floor(transformed[:, 1].min()))
    y2 = int(np.ceil(transformed[:, 1].max()))
    if x1 >= x2 or y1 >= y2:
        return frame.copy()

    pad = 2
    y1p, y2p = max(0, y1 - pad), min(h, y2 + pad + 1)
    x1p, x2p = max(0, x1 - pad), min(w, x2 + pad + 1)
    if x2p <= x1p or y2p <= y1p:
        return frame.copy()
    IM_crop = IM.copy()
    IM_crop[0, 2] -= x1p
    IM_crop[1, 2] -= y1p
    crop_w, crop_h = x2p - x1p, y2p - y1p

    soft_alpha = dlc_soft_alpha(face_h)
    fake_crop = cv2.warpAffine(
        fake, IM_crop, (crop_w, crop_h), flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )
    alpha_crop = cv2.warpAffine(
        soft_alpha, IM_crop, (crop_w, crop_h), flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT, borderValue=0,
    )
    if forehead is not None:
        _fade_forehead(alpha_crop, y1p, forehead)

    target_crop = frame[y1p:y2p, x1p:x2p]
    if color_match:
        try:
            from blending import color_match_crop

            alpha_f = alpha_crop.astype(np.float32) / 255.0
            fake_crop = color_match_crop(fake_crop, target_crop, mask=alpha_f, strength=0.45)
        except Exception as exc:  # pragma: no cover - optional
            _LOG.debug("color_match_crop unavailable/failed: %s", exc)

    # Fused uint8 blend (DLC's CPU/SIMD path): no float32 round-trip.
    alpha_3c = cv2.merge([alpha_crop, alpha_crop, alpha_crop])
    inv_alpha = 255 - alpha_3c
    a_fake = cv2.multiply(fake_crop, alpha_3c, scale=1.0 / 255.0)
    a_tgt = cv2.multiply(target_crop, inv_alpha, scale=1.0 / 255.0)
    blended = cv2.add(a_fake, a_tgt)
    out = frame.copy()
    out[y1p:y2p, x1p:x2p] = blended
    return out


# ---------------------------------------------------------------------------
# Paste-back: insightface legacy math (re-derived, no second model call)
# ---------------------------------------------------------------------------
def _insightface_legacy_paste(
    frame: np.ndarray,
    bgr_fake: np.ndarray,
    M: np.ndarray,
    target_face,
) -> Optional[np.ndarray]:
    """insightface ``INSwapper.get(paste_back=True)`` math from fake + M.

    The released insightface code computes the aligned target crop, a white
    aligned mask and a difference mask, warps them with the inverse affine,
    erodes the white mask, blurs it and alpha-blends the warped fake (the
    difference mask is computed but not used in the final blend).  We
    reproduce that path so ``mask_mode="insightface"`` matches the legacy
    paste without running the swap model twice.
    """
    try:
        from insightface.utils import face_align

        kps = np.asarray(getattr(target_face, "kps", None), dtype=np.float32)
        if kps.shape != (5, 2) or not np.isfinite(kps).all():
            return None
        size = int(bgr_fake.shape[0])
        # Re-derive the aligned target only to reproduce insightface's mask
        # geometry (the white aligned square warped into frame space).
        _aimg, _M2 = face_align.norm_crop2(frame, kps, size)
        IM = cv2.invertAffineTransform(M)
        h, w = frame.shape[:2]
        white = cv2.warpAffine(
            np.full((size, size), 255.0, dtype=np.float32), IM, (w, h), borderValue=0.0
        )
        fake_w = cv2.warpAffine(bgr_fake, IM, (w, h), borderValue=0.0)
        white[white > 20.0] = 255.0
        ys, xs = np.where(white == 255.0)
        if ys.size == 0 or xs.size == 0:
            return None
        mask_h = int(ys.max() - ys.min())
        mask_w = int(xs.max() - xs.min())
        mask_size = int(np.sqrt(max(1, mask_h * mask_w)))
        k = max(mask_size // 10, 10)
        mask = cv2.erode(white, np.ones((k, k), np.uint8), iterations=1)
        k2 = max(mask_size // 20, 5)
        blur_size = (2 * k2 + 1, 2 * k2 + 1)
        mask = cv2.GaussianBlur(mask, blur_size, 0)
        alpha = (mask / 255.0).reshape(h, w, 1)
        merged = alpha * fake_w + (1.0 - alpha) * frame.astype(np.float32)
        return np.clip(merged, 0, 255).astype(np.uint8)
    except Exception as exc:  # pragma: no cover - fallback path
        _LOG.debug("insightface legacy paste failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Paste-back: our blending.swap_paste (feather / multiband)
# ---------------------------------------------------------------------------
def _blending_paste(
    frame: np.ndarray,
    bgr_fake: np.ndarray,
    M: np.ndarray,
    target_face,
    mode: str,
    color_match: bool,
) -> np.ndarray:
    try:
        from blending import swap_paste
    except Exception:  # pragma: no cover - import path fallback
        import sys

        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        from blending import swap_paste

    try:
        return swap_paste(
            frame, bgr_fake, M, target_face, mode=mode, color_match=bool(color_match)
        )
    except Exception as exc:  # pragma: no cover - defensive
        _LOG.debug("blending.swap_paste failed (%s): %s", mode, exc)
        return _dlc_fast_paste(frame, bgr_fake, M, None, color_match=color_match)


# ---------------------------------------------------------------------------
# Poisson seamless blend
# ---------------------------------------------------------------------------
_ELLIPSE_CACHE: Dict[Tuple[int, int], np.ndarray] = {}
_ELLIPSE_LOCK = threading.Lock()
_POISSON_FALLBACK: Dict[str, object] = {"key": None, "mask": None}


def _poisson_ellipse_mask(size: Tuple[int, int]) -> np.ndarray:
    """Fixed blurred ellipse (axes 0.44 * size) in aligned-face space."""
    key = (int(size[0]), int(size[1]))
    cached = _ELLIPSE_CACHE.get(key)
    if cached is not None:
        return cached
    with _ELLIPSE_LOCK:
        cached = _ELLIPSE_CACHE.get(key)
        if cached is not None:
            return cached
        h, w = key
        mask = np.zeros((h, w), dtype=np.float32)
        center = (w // 2, h // 2)
        axes = (int(w * 0.44), int(h * 0.44))
        cv2.ellipse(mask, center, axes, 0, 0, 360, 1.0, -1)
        mask = cv2.GaussianBlur(mask, _POISSON_MASK_BLUR, _POISSON_MASK_SIGMA)
        _ELLIPSE_CACHE[key] = mask
        return mask


def _bounded_box(mask: np.ndarray) -> Optional[Tuple[int, int, int, int]]:
    ys, xs = np.where(mask > 0)
    if ys.size == 0 or xs.size == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _poisson_blend(
    swapped_frame: np.ndarray,
    original_frame: np.ndarray,
    target_face,
    M: Optional[np.ndarray],
    bgr_fake: Optional[np.ndarray],
    forehead: Optional[Tuple[int, int]],
) -> np.ndarray:
    """Poisson-blend the swapped face onto the original frame (DLC math).

    Preferred path derives the blend mask from the swap's own inverse affine
    + the blurred ellipse template, eroded so the Poisson seam sits on
    solidly-swapped pixels; it writes only the masked region back.  Falls back
    to a cached bbox ellipse when the affine/fake is unavailable; when a
    forehead fade is active the fallback is skipped so the protected hairline
    is not blended over.
    """
    try:
        # ---- Preferred: mask from the swap's own affine -------------------
        if M is not None and bgr_fake is not None:
            try:
                h, w = swapped_frame.shape[:2]
                fh, fw = bgr_fake.shape[:2]
                inv = cv2.invertAffineTransform(M)
                corners = np.array(
                    [[0, 0, 1], [fw, 0, 1], [fw, fh, 1], [0, fh, 1]], dtype=np.float32
                )
                t = corners @ inv.T
                px1 = max(0, int(np.floor(t[:, 0].min())))
                py1 = max(0, int(np.floor(t[:, 1].min())))
                px2 = min(w, int(np.ceil(t[:, 0].max())))
                py2 = min(h, int(np.ceil(t[:, 1].max())))
                rw, rh = px2 - px1, py2 - py1
                if rw > 8 and rh > 8:
                    roi_aff = inv.copy()
                    roi_aff[0, 2] -= px1
                    roi_aff[1, 2] -= py1
                    fm = _poisson_ellipse_mask((fh, fw))
                    mroi = cv2.warpAffine(
                        fm, roi_aff, (rw, rh), flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT, borderValue=0,
                    )
                    if forehead is not None:
                        _fade_forehead(mroi, py1, forehead)
                    bin_roi = np.where(mroi > 0.5, np.uint8(255), np.uint8(0))
                    k = max(3, (min(rw, rh) // 20) | 1)
                    bin_roi = cv2.erode(
                        bin_roi, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
                    )
                    bx, by, bw, bh = cv2.boundingRect(bin_roi)
                    if bw > 0 and bh > 0:
                        mx1, my1 = px1 + bx, py1 + by
                        mx2, my2 = mx1 + bw - 1, my1 + bh - 1
                        # seamlessClone needs the cloned region off the border.
                        if mx1 > 0 and my1 > 0 and mx2 < w - 1 and my2 < h - 1:
                            mask = np.zeros((h, w), dtype=np.uint8)
                            mask[py1:py2, px1:px2] = bin_roi
                            center = (mx1 + bw // 2, my1 + bh // 2)
                            blended = cv2.seamlessClone(
                                swapped_frame, original_frame, mask, center, cv2.NORMAL_CLONE
                            )
                            out = swapped_frame.copy()
                            np.copyto(
                                out[my1:my2 + 1, mx1:mx2 + 1],
                                blended[my1:my2 + 1, mx1:mx2 + 1],
                                where=mask[my1:my2 + 1, mx1:mx2 + 1, None].astype(bool),
                            )
                            return out
            except Exception as exc:  # pragma: no cover - fall through
                _LOG.debug("poisson affine path failed: %s", exc)

        # The fallback ellipse would blend over the protected hairline.
        if forehead is not None:
            return swapped_frame

        # ---- Fallback: bbox ellipse (cached when still) -------------------
        if target_face is None or getattr(target_face, "bbox", None) is None:
            return swapped_frame
        bbox = np.asarray(target_face.bbox, dtype=np.float32).reshape(-1)
        if bbox.size < 4 or not np.isfinite(bbox[:4]).all():
            return swapped_frame
        x1, y1, x2, y2 = [int(v) for v in bbox[:4]]
        h, w = swapped_frame.shape[:2]
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(w, x2), min(h, y2)
        if x2 <= x1 or y2 <= y1 or x2 - x1 <= 10 or y2 - y1 <= 10:
            return swapped_frame
        padding = int(min(x2 - x1, y2 - y1) * 0.1)
        x1p, y1p = max(0, x1 - padding), max(0, y1 - padding)
        x2p, y2p = min(w, x2 + padding), min(h, y2 + padding)
        center_x = int(round((x1 + x2) / 2.0))
        center_y = int(round((y1 + y2) / 2.0))
        radius_x = max(1, int(round((x2p - x1p) / 2.0)))
        radius_y = max(1, int(round((y2p - y1p) / 2.0)))
        if not (0 <= center_x < w and 0 <= center_y < h):
            return swapped_frame
        # seamlessClone fails/clips if the ellipse is not strictly inside.
        if (
            center_x - radius_x < 0
            or center_x + radius_x >= w
            or center_y - radius_y < 0
            or center_y + radius_y >= h
        ):
            return swapped_frame
        center = (center_x, center_y)
        key = (center_x, center_y, radius_x, radius_y, h, w)
        mask = None
        if _POISSON_FALLBACK.get("key") == key:
            mask = _POISSON_FALLBACK.get("mask")  # type: ignore[assignment]
        if mask is None:
            mask = np.zeros((h, w), dtype=np.uint8)
            cv2.ellipse(mask, center, (radius_x, radius_y), 0, 0, 360, 255, -1)
            if int(mask.sum()) == 0:
                return swapped_frame
            _POISSON_FALLBACK["key"] = key
            _POISSON_FALLBACK["mask"] = mask
        blended = cv2.seamlessClone(
            swapped_frame, original_frame, mask, center, cv2.NORMAL_CLONE
        )
        rx0 = max(0, center_x - radius_x)
        rx1 = min(w, center_x + radius_x + 1)
        ry0 = max(0, center_y - radius_y)
        ry1 = min(h, center_y + radius_y + 1)
        roi_mask = mask[ry0:ry1, rx0:rx1]
        out = swapped_frame.copy()
        np.copyto(
            out[ry0:ry1, rx0:rx1],
            blended[ry0:ry1, rx0:rx1],
            where=roi_mask[:, :, None].astype(bool),
        )
        return out
    except Exception as exc:  # pragma: no cover - never break the swap
        _LOG.debug("poisson blend failed: %s", exc)
        return swapped_frame


# ---------------------------------------------------------------------------
# Post-processing: sharpening + enhancer
# ---------------------------------------------------------------------------
def _sharpen_face(frame: np.ndarray, face, strength: float, sigma: float = _SHARPEN_SIGMA) -> np.ndarray:
    """Unsharp-mask the swapped face bbox in place (DLC ``gpu_sharpen`` math)."""
    try:
        strength = float(strength)
    except (TypeError, ValueError):
        return frame
    if not np.isfinite(strength) or strength <= 0.0:
        return frame
    if face is None or getattr(face, "bbox", None) is None:
        return frame
    try:
        bbox = np.asarray(face.bbox, dtype=np.float32).reshape(-1)
        if bbox.size < 4 or not np.isfinite(bbox[:4]).all():
            return frame
        x1, y1, x2, y2 = [int(v) for v in bbox[:4]]
    except Exception:
        return frame
    h, w = frame.shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return frame
    region = frame[y1:y2, x1:x2]
    if region.size == 0:
        return frame
    blurred = cv2.GaussianBlur(region, (0, 0), float(sigma))
    sharpened = cv2.addWeighted(region, 1.0 + strength, blurred, -strength, 0.0)
    frame[y1:y2, x1:x2] = np.clip(sharpened, 0, 255).astype(np.uint8)
    return frame


_ENHANCER_CACHE: Dict[str, object] = {"path": None, "obj": None, "failed": False}
_ENHANCER_LOCK = threading.Lock()
_ENHANCER_RUN_LOCK = threading.Lock()


def _default_providers() -> List[object]:
    """Execution providers for the optional GFPGAN session."""
    try:
        from engine import pick_providers  # local project; lazy to avoid cycles

        return list(pick_providers())
    except Exception:
        pass
    try:
        import onnxruntime as ort

        avail = ort.get_available_providers()
        for name in ("DmlExecutionProvider", "CUDAExecutionProvider"):
            if name in avail:
                return [(name, {}), "CPUExecutionProvider"]
    except Exception:
        pass
    return ["CPUExecutionProvider"]


def _get_enhancer():
    """Lazily load GFPGAN-1024 through ``blending.FaceEnhancer`` (or None)."""
    cache = _ENHANCER_CACHE
    if cache.get("failed"):
        return None
    if cache.get("obj") is not None:
        return cache["obj"]
    with _ENHANCER_LOCK:
        if cache.get("failed"):
            return None
        if cache.get("obj") is not None:
            return cache["obj"]
        try:
            from blending import FaceEnhancer, enhancer_model_path

            here = os.path.dirname(os.path.abspath(__file__))
            path = enhancer_model_path(os.path.join(here, "models"))
            if not os.path.isfile(path):
                _LOG.debug("GFPGAN model not found: %s", path)
                cache["failed"] = True
                return None
            enh = FaceEnhancer(path, providers=_default_providers())
            cache["path"] = path
            cache["obj"] = enh
            return enh
        except Exception as exc:
            _LOG.debug("GFPGAN unavailable: %s", exc)
            cache["failed"] = True
            return None


def _enhance_face(frame: np.ndarray, face) -> np.ndarray:
    """Apply GFPGAN on the swapped face (silently skipped if unavailable)."""
    if face is None or getattr(face, "kps", None) is None:
        return frame
    enh = _get_enhancer()
    if enh is None:
        return frame
    try:
        with _ENHANCER_RUN_LOCK:
            return enh.enhance_frame(frame, [face], blend=_ENHANCER_BLEND)
    except Exception as exc:  # pragma: no cover - optional
        _LOG.debug("GFPGAN enhancement failed: %s", exc)
        return frame


# ---------------------------------------------------------------------------
# Public paste / swap entry points
# ---------------------------------------------------------------------------
def paste_with_look(
    frame_bgr: np.ndarray,
    bgr_fake: np.ndarray,
    M: np.ndarray,
    target_face,
    opts: Optional[LookOptions] = None,
    original_frame: Optional[np.ndarray] = None,
) -> np.ndarray:
    """Paste a pre-computed swap result using the DLC-style look.

    Useful for the async webcam path (the worker only runs the swap model)
    and for servers that split inference from paste-back.  ``bgr_fake`` is
    the 128x128 aligned output of inswapper and ``M`` its 2x3 alignment to
    ``frame_bgr``.  ``original_frame`` is the untouched pre-swap frame (for
    the mouth cutout, Poisson destination and opacity); when omitted it is
    captured from ``frame_bgr`` before any modification.
    """
    opts = opts if isinstance(opts, LookOptions) else LookOptions()
    frame = _normalize_frame(frame_bgr)
    if frame is None:
        return None  # type: ignore[return-value]
    if target_face is None or bgr_fake is None or M is None:
        return frame.copy()

    opacity = _clamp(opts.opacity, 0.0, 1.0)
    orig = _normalize_frame(original_frame) if original_frame is not None else None
    if orig is not None and not _same_shape(orig, frame):
        orig = None
    if opacity <= 0.0:
        return (orig if orig is not None else frame).copy()

    needs_original = opacity < 1.0 or bool(opts.mouth_mask) or bool(opts.poisson_blend)
    if orig is None:
        orig = frame.copy() if needs_original else frame

    forehead = _forehead_gradient(target_face, opts.forehead_height)
    mode = opts.mask_mode
    if mode == "insightface":
        swapped = _insightface_legacy_paste(frame, bgr_fake, M, target_face)
        if swapped is None:
            swapped = _dlc_fast_paste(
                frame, bgr_fake, M, forehead, color_match=bool(opts.color_match)
            )
    elif mode in ("feather", "multiband"):
        swapped = _blending_paste(
            frame, bgr_fake, M, target_face, mode, bool(opts.color_match)
        )
    else:
        swapped = _dlc_fast_paste(
            frame, bgr_fake, M, forehead, color_match=bool(opts.color_match)
        )

    if opts.mouth_mask:
        try:
            swapped = _apply_mouth_look(
                swapped, target_face, orig, float(opts.mouth_mask_size)
            )
        except Exception as exc:  # pragma: no cover - optional
            _LOG.debug("mouth mask skipped: %s", exc)

    if opts.poisson_blend:
        try:
            swapped = _poisson_blend(swapped, orig, target_face, M, bgr_fake, forehead)
        except Exception as exc:  # pragma: no cover - optional
            _LOG.debug("poisson blend skipped: %s", exc)

    if opacity < 1.0:
        swapped = cv2.addWeighted(orig, 1.0 - opacity, swapped, opacity, 0)

    if float(opts.sharpness) > 0.0:
        try:
            swapped = _sharpen_face(swapped, target_face, float(opts.sharpness))
        except Exception as exc:  # pragma: no cover - optional
            _LOG.debug("sharpening skipped: %s", exc)

    if opts.enhance:
        try:
            swapped = _enhance_face(swapped, target_face)
        except Exception as exc:  # pragma: no cover - optional
            _LOG.debug("enhancer skipped: %s", exc)

    return swapped


def swap_with_look(
    frame_bgr: np.ndarray,
    swapper,
    source_face,
    target_face,
    opts: Optional[LookOptions] = None,
    original_frame: Optional[np.ndarray] = None,
    dml_lock=None,
) -> np.ndarray:
    """Swap ``source_face`` onto ``target_face`` with the DLC-style look.

    Runs ``swapper.get(frame, target_face, source_face, paste_back=False)``
    and delegates the paste + optional forehead/mouth/Poisson/opacity/
    sharpness/enhance steps to :func:`paste_with_look`.

    Parameters
    ----------
    swapper:
        insightface inswapper model (``model_zoo.get_model("inswapper_128.onnx")``).
    source_face, target_face:
        insightface ``Face`` objects (target needs ``kps``; ``bbox`` is used
        for sharpening/enhancer; ``landmark_2d_106`` is optional and only
        needed for forehead fade / mouth mask).
    original_frame:
        Untouched pre-swap frame.  Defaults to ``frame_bgr`` captured before
        the paste; pass it explicitly when calling for several faces so each
        face's mouth/Poisson/opacity uses the true pre-swap frame.
    dml_lock:
        Optional context-manager lock (e.g. ``engine._dml_lock``) held around
        the model call.  DirectML sessions crash when two threads infer at
        the same time; pass a shared lock when swapping from several threads.
    """
    opts = opts if isinstance(opts, LookOptions) else LookOptions()
    frame = _normalize_frame(frame_bgr)
    if frame is None:
        return None  # type: ignore[return-value]
    if target_face is None:
        return frame.copy()
    orig = _normalize_frame(original_frame) if original_frame is not None else None
    if orig is not None and not _same_shape(orig, frame):
        orig = None
    opacity = _clamp(opts.opacity, 0.0, 1.0)
    if opacity <= 0.0:
        return (orig if orig is not None else frame).copy()
    if swapper is None or source_face is None:
        return frame.copy()
    if getattr(source_face, "normed_embedding", None) is None:
        return frame.copy()
    try:
        if dml_lock is not None:
            with dml_lock:
                bgr_fake, M = swapper.get(frame, target_face, source_face, paste_back=False)
        else:
            bgr_fake, M = swapper.get(frame, target_face, source_face, paste_back=False)
    except Exception as exc:
        _LOG.warning("swap model failed, frame left unchanged: %s", exc)
        return frame.copy()
    if bgr_fake is None or M is None:
        return frame.copy()
    return paste_with_look(frame, bgr_fake, M, target_face, opts, original_frame=orig)


# ---------------------------------------------------------------------------
# Temporal interpolation (DLC "frame interpolation")
# ---------------------------------------------------------------------------
def temporal_blend(
    prev_frame: Optional[np.ndarray],
    cur_frame: Optional[np.ndarray],
    weight: float,
) -> Optional[np.ndarray]:
    """Blend the previous output with the current one (DLC interpolation).

    ``weight`` is the weight of the *current* frame, clamped to 0..1
    (DLC default 0.2 -> smoother, laggier output).  Stateless: the caller
    keeps the returned frame as ``prev_frame`` for the next call.

    * ``cur_frame is None`` -> ``None``;
    * ``prev_frame is None``, shape/dtype mismatch, or weight outside
      (0, 1) -> ``cur_frame.copy()`` (no blending);
    * otherwise ``addWeighted(prev, 1 - weight, cur, weight, 0)``.
    """
    if cur_frame is None:
        return None
    if prev_frame is None:
        return cur_frame.copy()
    try:
        if prev_frame.shape != cur_frame.shape or prev_frame.dtype != cur_frame.dtype:
            return cur_frame.copy()
        w = float(weight)
    except (TypeError, ValueError, AttributeError):
        return cur_frame.copy()
    if not np.isfinite(w) or not (0.0 < w < 1.0):
        return cur_frame.copy()
    return cv2.addWeighted(prev_frame, 1.0 - w, cur_frame, w, 0)


def swap_frame_with_look(
    frame_bgr: np.ndarray,
    swapper,
    source_face,
    target_face,
    look: Optional[LookOptions] = None,
    prev: Optional[np.ndarray] = None,
    dml_lock=None,
) -> np.ndarray:
    """One-call helper for servers/video: swap + look + temporal interpolation.

    ``look=None`` uses default :class:`LookOptions` (DLC mask).  When
    ``look.interpolation`` is True and ``prev`` is not None the result is
    ``temporal_blend(prev, swapped, look.interpolation_weight)``; feed the
    return value back as ``prev`` for the next frame.  If ``look.opacity`` is
    0 the frame is returned unchanged without interpolation (DLC resets its
    interpolation state when opacity is 0).
    """
    opts = look if isinstance(look, LookOptions) else LookOptions()
    if _clamp(opts.opacity, 0.0, 1.0) <= 0.0:
        frame = _normalize_frame(frame_bgr)
        return frame.copy() if frame is not None else frame_bgr  # type: ignore[return-value]
    out = swap_with_look(frame_bgr, swapper, source_face, target_face, opts,
                         dml_lock=dml_lock)
    if opts.interpolation and prev is not None and out is not None:
        out = temporal_blend(prev, out, opts.interpolation_weight)
    return out


# ---------------------------------------------------------------------------
# Helpers shared with the video / webcam integrations
# ---------------------------------------------------------------------------
def alignment_for(
    frame_bgr: np.ndarray,
    target_face,
    face_size: int = 128,
) -> Optional[np.ndarray]:
    """Current-frame alignment matrix ``M`` for a face (insightface norm_crop2).

    The async webcam worker computes the aligned swap from a slightly older
    frame; pasting it back with the *current* face alignment keeps the face
    aligned with the moving head (same idea as DLC's AsyncLiveSwapper).
    """
    try:
        from insightface.utils import face_align

        kps = np.asarray(getattr(target_face, "kps", None), dtype=np.float32)
        if kps.shape != (5, 2) or not np.isfinite(kps).all():
            return None
        frame = _normalize_frame(frame_bgr)
        if frame is None:
            return None
        _aimg, M = face_align.norm_crop2(frame, kps, int(face_size))
        return M
    except Exception as exc:  # pragma: no cover - defensive
        _LOG.debug("alignment_for failed: %s", exc)
        return None


def is_same_target(
    prev_face,
    cur_face,
    max_jump: float = 2.0,
    max_scale: float = 1.5,
) -> bool:
    """Whether two detections track the same face (DLC AsyncLiveSwapper test).

    Compares eye-centre movement in inter-ocular distances and the ratio of
    inter-ocular distances.  A large jump / scale change means the detector
    switched people, so a stale async swap result must not be pasted.
    """
    try:
        if prev_face is None or cur_face is None:
            return True
        a = np.asarray(getattr(prev_face, "kps", None), dtype=np.float32)[:2]
        b = np.asarray(getattr(cur_face, "kps", None), dtype=np.float32)[:2]
        if a.shape != (2, 2) or b.shape != (2, 2):
            return True
        if not (np.isfinite(a).all() and np.isfinite(b).all()):
            return True
        ca, cb = a.mean(axis=0), b.mean(axis=0)
        da = float(np.linalg.norm(a[0] - a[1]))
        db = float(np.linalg.norm(b[0] - b[1]))
        if da <= 0.0 or db <= 0.0:
            return True
        scale = db / da
        if float(np.linalg.norm(cb - ca)) > max_jump * da:
            return False
        if not (1.0 / max_scale <= scale <= max_scale):
            return False
        return True
    except Exception:  # pragma: no cover - defensive
        return True


# ---------------------------------------------------------------------------
# Landmark model helper (2d106det.onnx)
# ---------------------------------------------------------------------------
_LANDMARK_LOCK = threading.Lock()


def _candidate_landmark_paths(app) -> List[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    paths: List[str] = []
    env = os.environ.get("FSWAP_LANDMARK_MODEL")
    if env:
        paths.append(env)
    model_dir = getattr(app, "model_dir", None)
    if model_dir:
        paths.append(os.path.join(str(model_dir), "2d106det.onnx"))
        paths.append(os.path.join(str(model_dir), "models", "buffalo_l", "2d106det.onnx"))
    paths.extend(
        [
            os.path.join(here, "models", "insightface", "models", "buffalo_l", "2d106det.onnx"),
            os.path.join(here, "models", "buffalo_l", "2d106det.onnx"),
            os.path.join(here, "models", "2d106det.onnx"),
        ]
    )
    seen = set()
    uniq = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _app_providers(app) -> Optional[List[object]]:
    models = getattr(app, "models", None) or {}
    ordered = []
    det = getattr(app, "det_model", None)
    if det is not None:
        ordered.append(det)
    ordered.extend(list(models.values()))
    for model in ordered:
        session = getattr(model, "session", None)
        if session is None:
            continue
        try:
            provs = list(session.get_providers())
        except Exception:
            continue
        if provs:
            return provs
    return None


def ensure_landmarks(app, frame: Optional[np.ndarray] = None, faces=None, force: bool = False):
    """Make sure ``app`` has the 2d106 landmark model and attach landmarks.

    Use this when the ``FaceAnalysis`` was created without
    ``"landmark_2d_106"`` in ``allowed_modules`` (our default engine, to keep
    the non-look path fast).  The model (``2d106det.onnx``) is loaded lazily
    once into ``app.models["landmark_2d_106"]`` (so subsequent
    ``app.get(...)`` calls include landmarks) and located via
    ``$FSWAP_LANDMARK_MODEL``, ``<app.model_dir>/2d106det.onnx`` or our
    bundled ``models/insightface/models/buffalo_l/``.

    If ``frame`` and ``faces`` are given, runs the model on every face that
    lacks ``landmark_2d_106`` (or on all faces when ``force=True``) and
    returns ``faces`` (a single face or list); otherwise returns the landmark
    model (or ``None`` if unavailable).  Never raises: on any problem the
    faces are returned unchanged and the optional mask steps are skipped.
    """
    model = None
    try:
        if app is None:
            return faces if faces is not None else None
        models = getattr(app, "models", None)
        if not isinstance(models, dict):
            return faces if faces is not None else None
        model = models.get("landmark_2d_106")
        if model is None:
            with _LANDMARK_LOCK:
                model = models.get("landmark_2d_106")
                if model is None:
                    path = next(
                        (p for p in _candidate_landmark_paths(app) if os.path.isfile(p)),
                        None,
                    )
                    if path is not None:
                        from insightface import model_zoo

                        provs = _app_providers(app)
                        kwargs = {"providers": provs} if provs else {}
                        model = model_zoo.get_model(path, **kwargs)
                        if model is not None:
                            models["landmark_2d_106"] = model
        if model is not None and frame is not None and faces is not None:
            face_list = list(faces) if isinstance(faces, (list, tuple)) else [faces]
            for face in face_list:
                if face is None:
                    continue
                if not force and getattr(face, "landmark_2d_106", None) is not None:
                    continue
                try:
                    model.get(frame, face)
                except Exception as exc:  # pragma: no cover - never break swap
                    _LOG.debug("2d106 landmark failed for face: %s", exc)
    except Exception as exc:  # pragma: no cover - defensive
        _LOG.debug("ensure_landmarks failed: %s", exc)
    return faces if faces is not None else model


def to_look_options(value) -> LookOptions:
    """Coerce ``None`` / dict / LookOptions to LookOptions (server helper)."""
    if isinstance(value, LookOptions):
        return value
    if isinstance(value, dict):
        known = {f for f in LookOptions.__dataclass_fields__}  # type: ignore[attr-defined]
        return LookOptions(**{k: v for k, v in value.items() if k in known})
    return LookOptions()


__all__ = [
    "LookOptions",
    "MASK_MODES",
    "dlc_soft_alpha",
    "swap_with_look",
    "paste_with_look",
    "swap_frame_with_look",
    "temporal_blend",
    "alignment_for",
    "is_same_target",
    "ensure_landmarks",
    "look_needs_landmarks",
    "masking_needs_landmarks",
    "lower_mouth_mask",
    "apply_mouth_area",
    "to_look_options",
]
