# -*- coding: utf-8 -*-
"""Remote worker for VirtualLive face swap on Colab T4 (runs as a plain script).

CLI: python fs_worker.py /content/faceswap/work/job.json

Writes progress to /content/faceswap/work/status.json so the PC can poll it.
Imports ``blending.py`` (uploaded next to this file) for the same high quality
paste-back and optional GFPGAN enhancement as local mode.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback

# Colab image ships CPU-only onnxruntime; the CUDA build lives in /content/fs_ort.
for _p in ("/content/fs_ort",):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

STATUS_PATH = "/content/faceswap/work/status.json"
JOB = {}


def write_status(done: bool = False, ok: bool = False, progress: float = 0.0,
                 message: str = "", **extra) -> None:
    data = {"done": done, "ok": ok, "progress": float(progress), "message": message,
            "ts": time.time()}
    data.update(extra)
    tmp = STATUS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, STATUS_PATH)
    # Streamed to the PC by colab-cli's exec stdout (no polling round-trips).
    try:
        print("FSSTATUS " + json.dumps(data, ensure_ascii=False), flush=True)
    except Exception:
        pass


def _cancelled() -> bool:
    return os.path.isfile("/content/faceswap/work/cancel")


def main() -> int:
    global JOB
    job_path = sys.argv[1] if len(sys.argv) > 1 else "/content/faceswap/work/job.json"
    with open(job_path, encoding="utf-8") as fh:
        JOB = json.load(fh)
    job = JOB
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
    write_status(progress=0.01, message="Colab: загрузка моделей…")
    try:
        import cv2
        import numpy as np
        import onnxruntime as ort
        try:
            ort.preload_dlls()
        except Exception:
            pass
        print("WORKER ORT", ort.__version__, ort.get_available_providers(), flush=True)
        import insightface
        from insightface.app import FaceAnalysis
        from insightface.app.common import Face
        from insightface.utils import face_align

        HERE = os.path.dirname(os.path.abspath(__file__))
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import blending

        providers = [("CUDAExecutionProvider", {}), "CPUExecutionProvider"]
        if "CUDAExecutionProvider" not in ort.get_available_providers():
            providers = ["CPUExecutionProvider"]
        models_dir = job["models"]
        root = job["root"]  # .../buffalo_l lives at root/models/buffalo_l
        swapper_path = os.path.join(models_dir, "inswapper_128.onnx")
        enhancer_path = os.path.join(models_dir, "gfpgan-1024.onnx")

        def log(msg: str, prog: float = None) -> None:
            print(msg, flush=True)
            if prog is not None:
                write_status(progress=min(0.94, max(0.0, prog)), message=msg)
            else:
                write_status(progress=0.0, message=msg)

        def get_faces(app, img, with_emb=True):
            """Detect with fallback threshold; source needs embeddings."""
            old = getattr(app.det_model, "det_thresh", 0.5)
            try:
                fs = app.get(img)
                if not fs:
                    app.det_model.det_thresh = 0.2
                    fs = app.get(img)
                return fs
            finally:
                app.det_model.det_thresh = old

        def detect_only(app, img):
            old = getattr(app.det_model, "det_thresh", 0.5)
            try:
                bb, kp = app.det_model.detect(img, max_num=0)
                if bb.shape[0] == 0:
                    app.det_model.det_thresh = 0.2
                    bb, kp = app.det_model.detect(img, max_num=0)
                return [Face(bbox=bb[i, 0:4], kps=kp[i] if kp is not None else None,
                             det_score=bb[i, 4]) for i in range(bb.shape[0])]
            finally:
                app.det_model.det_thresh = old

        def pick(faces, which):
            if not faces:
                return []
            if which == "all":
                return list(faces)
            return [max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))]

        def read_img(path):
            data = np.fromfile(path, dtype=np.uint8)
            return cv2.imdecode(data, cv2.IMREAD_COLOR)

        def write_img(path, img, q=95):
            ext = os.path.splitext(path)[1].lower() or ".jpg"
            params = [int(cv2.IMWRITE_JPEG_QUALITY), q] if ext in (".jpg", ".jpeg") else []
            ok, buf = cv2.imencode(ext, img, params)
            if ok:
                buf.tofile(path)
            return ok

        def swap_with_paste(swapper, frame, target_face, source_face):
            """High quality paste: feathered alpha + colour match (no square)."""
            bgr_fake, M = swapper.get(frame, target_face, source_face, paste_back=False)
            return blending.swap_paste(frame, bgr_fake, M, target_face,
                                       mode="feather", color_match=True)

        t0 = time.time()
        app = FaceAnalysis(name="buffalo_l", root=root, providers=providers,
                           allowed_modules=["detection", "recognition"])
        app.prepare(ctx_id=0, det_size=(640, 640))
        swapper = insightface.model_zoo.get_model(swapper_path, providers=providers)
        log("Colab: модели загружены (CUDA: %s)" % (app.det_model.session.get_providers()[0]), 0.05)
        enhancer = None
        if job.get("enhancer"):
            if not os.path.isfile(enhancer_path):
                raise RuntimeError("gfpgan-1024.onnx не найден на Colab")
            enhancer = blending.FaceEnhancer(enhancer_path, providers=providers)
            log("Colab: GFPGAN-1024 загружен", 0.08)

        face_index = int(job.get("face_index", 0) or 0)
        src_img = read_img(job["src"])
        src_faces = get_faces(app, src_img)
        if not src_faces:
            raise RuntimeError("На фото-источнике не найдено лицо")
        src_faces = sorted(src_faces, key=lambda f: -((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])))
        source_face = src_faces[max(0, min(face_index, len(src_faces) - 1))]
        which = job.get("which", "largest")

        if job["mode"] == "photo":
            target = read_img(job["dst"])
            targets = pick(get_faces(app, target), which)
            if not targets:
                raise RuntimeError("На целевом фото не найдено лицо")
            out = target
            for f in targets:
                out = swap_with_paste(swapper, out, f, source_face)
            if enhancer is not None:
                out = enhancer.enhance_frame(out, targets)
            if not write_img(job["out"], out):
                raise RuntimeError("не удалось сохранить результат")
            write_status(done=True, ok=True, progress=1.0,
                         message="Colab: фото готово", faces_swapped=len(targets),
                         providers="CUDAExecutionProvider", elapsed=time.time() - t0)
            return 0

        # ---- video ----
        cap = cv2.VideoCapture(job["target"])
        if not cap.isOpened():
            raise RuntimeError("не удалось открыть видео")
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        silent = job["out"] + ".silent.mp4"
        writer = cv2.VideoWriter(silent, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        if not writer.isOpened():
            raise RuntimeError("не удалось открыть VideoWriter")
        detect_every = max(1, int(job.get("detect_every", 2)))
        n = 0
        last_targets = []
        t_start = time.time()
        while True:
            if _cancelled():
                cap.release()
                writer.release()
                try:
                    os.remove(silent)
                except OSError:
                    pass
                write_status(done=True, ok=False, progress=1.0,
                             message="Colab: отменено", error="Отменено", cancelled=True)
                return 2
            okr, frame = cap.read()
            if not okr:
                break
            if n % detect_every == 0:
                last_targets = pick(detect_only(app, frame), which)
            out = frame
            for f in last_targets:
                out = swap_with_paste(swapper, out, f, source_face)
            if enhancer is not None and last_targets:
                out = enhancer.enhance_frame(out, last_targets)
            writer.write(out)
            n += 1
            if n % 5 == 0:
                frac = n / total if total > 0 else 0.0
                prog = 0.1 + 0.8 * frac
                write_status(progress=min(0.9, prog),
                             message=f"Colab: кадр {n}/{total or '?'} "
                                     f"({n / max(time.time() - t_start, 1e-6):.1f} fps)")
        cap.release()
        writer.release()
        if n == 0:
            raise RuntimeError("видео не содержит кадров")
        # re-encode to H.264 (audio is added back on the PC with ffmpeg)
        ffmpeg = None
        for cand in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
            if os.path.isfile(cand):
                ffmpeg = cand
                break
        final = job["out"]
        if ffmpeg:
            # Argument list (no shell): the output path comes from job.json and
            # must never be interpreted by a shell.
            import subprocess
            rc = subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", silent,
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-pix_fmt", "yuv420p", final],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ).returncode
            if rc != 0 or not os.path.isfile(final) or os.path.getsize(final) < 1024:
                os.replace(silent, final)
        else:
            os.replace(silent, final)
        elapsed = time.time() - t_start
        write_status(done=True, ok=True, progress=1.0,
                     message=f"Colab: видео готово ({n} кадров, {n/elapsed:.1f} fps)",
                     frames=n, fps=round(n / max(elapsed, 1e-6), 2),
                     providers="CUDAExecutionProvider", elapsed=elapsed)
        return 0
    except Exception as exc:
        traceback.print_exc()
        write_status(done=True, ok=False, progress=1.0,
                     message=f"Ошибка Colab: {exc}", error=f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
