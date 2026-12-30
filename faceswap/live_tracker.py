# -*- coding: utf-8 -*-
"""Live face tracker for webcam mode (own implementation).

Inspired by the *approach* of Deep-Live-Cam's live tracker (optical flow between
detector runs, rigid translation/rotation/scale, smoothing of detector jumps),
but written from scratch for this project. No DLC code is copied; DLC is
AGPL-3.0, our code is independent.

How it works
------------
* The detector (SCRFD) runs only every N frames (default 5). Between runs the
  five face keypoints (eyes, nose, mouth corners) + extra anchor points around
  the cheeks are tracked with pyramidal Lucas-Kanade optical flow.
* A similarity transform (translation + rotation + uniform scale) is fitted to
  the tracked points with RANSAC; it predicts the new keypoints and bbox.
* When the detector fires again, its result is blended with the prediction
  (small residual -> smoothed, large mismatch -> take the detector at once).
* Lost-face handling: if flow fails or the face leaves the frame, the tracker
  returns None until the next detector run.
"""
from __future__ import annotations

import threading
from typing import Callable, Optional, Tuple

import cv2
import numpy as np


class TrackedFace:
    """Lightweight face description used by the swapper (duck-typed)."""

    __slots__ = ("bbox", "kps", "det_score", "tracked", "age")

    def __init__(self, bbox, kps, det_score: float = 0.0, tracked: bool = False, age: int = 0):
        self.bbox = np.asarray(bbox, dtype=np.float32).reshape(4)
        self.kps = np.asarray(kps, dtype=np.float32).reshape(5, 2)
        self.det_score = float(det_score)
        self.tracked = bool(tracked)
        self.age = int(age)

    def __repr__(self) -> str:  # pragma: no cover - debug only
        return f"TrackedFace(score={self.det_score:.2f}, tracked={self.tracked}, age={self.age})"


def _anchors(kps: np.ndarray, bbox=None) -> np.ndarray:
    """Build optical-flow anchor points around the 5 keypoints.

    A denser set than the bare landmarks: the 5 keypoints, eye corners, cheek
    points and a 3x3 grid inside the face bbox. Texture-less patches give
    status=0 from LK, so having ~15-20 anchors keeps enough valid points for a
    robust rigid fit even when the mouth blinks or the background is flat.
    """
    p = np.asarray(kps, dtype=np.float32)
    eyes = p[1] - p[0]
    span = float(np.linalg.norm(eyes)) + 1e-3
    pts = [
        p,
        p[0] - eyes * 0.28,
        p[1] + eyes * 0.28,
        p[0] + np.array([0.0, 1.0], np.float32) * span * 0.42,
        p[1] + np.array([0.0, 1.0], np.float32) * span * 0.42,
        p[2] + np.array([0.0, 1.0], np.float32) * span * 0.35,
        p[3] + np.array([0.0, 1.0], np.float32) * span * 0.35,
        p[4] + np.array([0.0, 1.0], np.float32) * span * 0.35,
    ]
    if bbox is not None:
        bx1, by1, bx2, by2 = [float(v) for v in bbox[:4]]
        # 3x3 grid inside the central 70% of the bbox (forehead/cheeks/chin)
        for gy in (0.18, 0.5, 0.82):
            for gx in (0.2, 0.5, 0.8):
                pts.append(np.float32([bx1 + (bx2 - bx1) * gx, by1 + (by2 - by1) * gy]))
    return np.vstack(pts).astype(np.float32)


def _transform_points(matrix: np.ndarray, pts: np.ndarray) -> np.ndarray:
    out = np.empty_like(pts, dtype=np.float32)
    out[:, 0] = matrix[0, 0] * pts[:, 0] + matrix[0, 1] * pts[:, 1] + matrix[0, 2]
    out[:, 1] = matrix[1, 0] * pts[:, 0] + matrix[1, 1] * pts[:, 1] + matrix[1, 2]
    return out


class LiveFaceTracker:
    """Single-face tracker with detector refresh and jump smoothing.

    Parameters
    ----------
    detect_every:
        Run the detector every N frames (>= 1). Between runs the face is
        predicted by optical flow. Default 5 (~6 detector runs/s at 30 fps).
    smoothing:
        Lower bound of the detector-blend weight (0..1). 0.15 = trust the
        optical-flow prediction, take 15% of the detector's small residual.
        A large mismatch (new target / big pose change) switches to the
        detector immediately.
    max_age:
        Frames without a valid detection or track before the face is dropped.
    """

    def __init__(self, detect_every: int = 5, smoothing: float = 0.15,
                 max_age: int = 10, flow_win: int = 21, flow_levels: int = 3) -> None:
        self.detect_every = max(1, int(detect_every))
        self.smoothing = float(np.clip(smoothing, 0.0, 1.0))
        self.max_age = max(1, int(max_age))
        self.flow_win = int(flow_win)
        self.flow_levels = int(flow_levels)
        self.reset()

    def reset(self) -> None:
        self._lock = threading.Lock()
        self.face: Optional[TrackedFace] = None
        self._gray: Optional[np.ndarray] = None
        self._anchors: Optional[np.ndarray] = None
        self._since_detect = 0
        self._misses = 0
        self._frame_idx = 0
        self.stats = {"detections": 0, "tracked": 0, "misses": 0, "jumps": 0}

    # -- prediction ---------------------------------------------------------
    def _predict(self, gray: np.ndarray) -> Optional[TrackedFace]:
        if self.face is None or self._gray is None or self._anchors is None:
            return None
        if self._gray.shape != gray.shape:
            return None
        moved, status, err = cv2.calcOpticalFlowPyrLK(
            self._gray, gray, self._anchors, None,
            winSize=(self.flow_win, self.flow_win), maxLevel=self.flow_levels,
            criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01),
        )
        if moved is None or status is None:
            return None
        ok = (status.ravel() != 0) & (err.ravel() < 28)
        if int(ok.sum()) < 4:
            return None
        src = self._anchors[ok]
        dst = moved[ok].reshape(-1, 2)
        span = float(np.linalg.norm(self.face.kps[1] - self.face.kps[0]))
        if span < 4:
            return None
        matrix, inliers = cv2.estimateAffinePartial2D(
            src, dst, method=cv2.RANSAC,
            ransacReprojThreshold=max(1.2, span * 0.03),
        )
        if matrix is None or inliers is None or int(inliers.sum()) < 3:
            # Fallback: if the rigid fit failed but at least two points were
            # tracked, use the mean displacement as a pure translation.
            if int(ok.sum()) >= 2:
                shift = (dst - src).mean(axis=0)
                if np.isfinite(shift).all() and float(np.linalg.norm(shift)) < max(12.0, span * 0.25):
                    matrix = np.float32([[1, 0, shift[0]], [0, 1, shift[1]]])
                else:
                    return None
            else:
                return None
        scale = float(np.hypot(matrix[0, 0], matrix[0, 1]))
        if not (0.82 <= scale <= 1.22):
            return None
        rotation = float(np.degrees(np.arctan2(matrix[1, 0], matrix[0, 0])))
        if abs(rotation) > 35.0:
            return None
        kps = _transform_points(matrix, self.face.kps)
        if not np.isfinite(kps).all():
            return None
        # Axis-aligned bbox: transform corners, then re-derive the box.
        x1, y1, x2, y2 = self.face.bbox
        corners = np.float32([[x1, y1], [x2, y1], [x2, y2], [x1, y2]])
        tc = _transform_points(matrix, corners)
        bbox = np.float32([tc[:, 0].min(), tc[:, 1].min(), tc[:, 0].max(), tc[:, 1].max()])
        h, w = gray.shape[:2]
        # Clamp to the frame; a face moving out of frame becomes "lost".
        if bbox[2] < 8 or bbox[3] < 8 or bbox[0] > w - 8 or bbox[1] > h - 8:
            return None
        bbox[0] = max(0.0, bbox[0]); bbox[1] = max(0.0, bbox[1])
        bbox[2] = min(float(w - 1), bbox[2]); bbox[3] = min(float(h - 1), bbox[3])
        return TrackedFace(bbox, kps, det_score=self.face.det_score,
                           tracked=True, age=self.face.age + 1)

    # -- detector blend ------------------------------------------------------
    def _blend(self, predicted: TrackedFace, detected: TrackedFace) -> TrackedFace:
        span = float(np.linalg.norm(predicted.kps[1] - predicted.kps[0])) + 1e-6
        err = float(np.linalg.norm(detected.kps - predicted.kps, axis=1).mean() / span)
        # Small residual -> smooth it; big jump (new target / far move) -> snap.
        weight = float(np.clip(self.smoothing + 8.0 * (err - 0.025), self.smoothing, 1.0))
        if weight < 0.999:
            kps = predicted.kps + weight * (detected.kps - predicted.kps)
            bbox = predicted.bbox + weight * (detected.bbox - predicted.bbox)
            self.stats["jumps"] += 0 if err < 0.12 else 1
            return TrackedFace(bbox, kps, det_score=detected.det_score, tracked=False, age=0)
        self.stats["jumps"] += 1
        return TrackedFace(detected.bbox, detected.kps, det_score=detected.det_score,
                           tracked=False, age=0)

    # -- public --------------------------------------------------------------
    def update(self, frame: np.ndarray, detect_fn: Callable[[np.ndarray], Optional[object]],
               force: bool = False) -> Optional[TrackedFace]:
        """Update the tracked face for this frame.

        ``detect_fn(frame)`` must return an insightface-like face (bbox, kps,
        det_score) or None. The detector is called on the first frame, every
        ``detect_every`` frames, after a lost track, or when ``force=True``.
        """
        with self._lock:
            self._frame_idx += 1
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            predicted: Optional[TrackedFace] = None
            if self.face is not None and not force:
                try:
                    predicted = self._predict(gray)
                except cv2.error:
                    predicted = None
            run_detect = (
                force
                or self.face is None
                or predicted is None
                or self._since_detect >= self.detect_every - 1
            )
            if run_detect:
                raw = detect_fn(frame)
                self._since_detect = 0
                if raw is not None:
                    self.stats["detections"] += 1
                    detected = TrackedFace(raw.bbox, raw.kps,
                                           det_score=getattr(raw, "det_score", 0.0))
                    if predicted is not None and not force:
                        face = self._blend(predicted, detected)
                    else:
                        face = detected
                    self.face = face
                    self._anchors = _anchors(face.kps)
                    self._gray = gray
                    self._misses = 0
                    return face
                # detector missed: fall back to the prediction if plausible
                if predicted is not None and self._misses < self.max_age:
                    self._misses += 1
                    predicted.age += 1
                    self.face = predicted
                    self._anchors = _anchors(predicted.kps)
                    self._gray = gray
                    self.stats["tracked"] += 1
                    return predicted
                self.face = None
                self._gray = None
                self._misses += 1
                self.stats["misses"] += 1
                return None

            # tracked frame (no detector run)
            self._since_detect += 1
            if predicted is None:
                self.face = None
                self._gray = None
                self._misses += 1
                self.stats["misses"] += 1
                return None
            self.face = predicted
            self._anchors = _anchors(predicted.kps)
            self._gray = gray
            self._misses = 0
            self.stats["tracked"] += 1
            return predicted

    @property
    def frames_since_detect(self) -> int:
        return self._since_detect

    @property
    def last_detection_age(self) -> int:
        return self._since_detect


__all__ = ["LiveFaceTracker", "TrackedFace"]
