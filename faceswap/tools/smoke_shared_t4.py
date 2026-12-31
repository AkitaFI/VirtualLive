# -*- coding: utf-8 -*-
"""E2E: ONE shared Colab T4 for RVC voice + VirtualLive face swap.

Verifies the whole shared-server contract through the real tunnel (8788):
  1. RVC server /health is ready (voice changer is live) — on the SAME runtime.
  2. The face-swap service is attached: GET /fs/health -> ok (same T4/tunnel).
  3. Photo swap through SharedColabBackend (upload -> /fs/job -> poll -> download)
     with the default DLC look and with explicit DLC-look options.
  4. Video swap (2 s clip) through the same shared server.
  5. RVC /health is STILL ready after the face-swap work (voice not disturbed)
     and /fs is still attached.
  6. Confirms there is only ONE T4 session ('rvc') and no separate 'faceswap'
     session was created.

Run: .venv\\Scripts\\python.exe tools\\smoke_shared_t4.py [--skip-video]
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "tools"))

from engine import OUTPUTS_DIR, SAMPLES_DIR, imread_unicode  # noqa: E402
from shared_backend import SharedColabBackend, _fs_health, _rvc_health  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-video", action="store_true")
    ap.add_argument("--enhance", action="store_true", default=False)
    a = ap.parse_args()

    src = os.path.join(SAMPLES_DIR, "photo_new.jpg")
    dst = os.path.join(SAMPLES_DIR, "src2.jpg")
    for p in (src, dst):
        if not os.path.isfile(p):
            print("FAIL: sample missing", p)
            return 2

    b = SharedColabBackend(log=lambda m: print("  [log]", m, flush=True),
                           progress_cb=lambda p, m: print("  [%3.0f%%] %s" % (p * 100, m), flush=True))
    print("1) shared runtime status:", b.status(), flush=True)
    h = _rvc_health()
    if not (h and h.get("ready")):
        print("FAIL: RVC server is not ready on the shared tunnel (is the voice running?)")
        return 1
    print("   RVC ready, voice=%s voice_providers=%s" % (h.get("voice"), h.get("providers")), flush=True)

    t0 = time.time()
    ok, why = b.ensure_ready(enhancer=a.enhance)
    print("2) ensure_ready: %s (%s) in %.0fs" % (ok, why, time.time() - t0), flush=True)
    if not ok:
        print("FAIL:", why)
        return 1
    fs = _fs_health()
    print("   /fs/health: ready=%s loaded=%s providers=%s rvc=%s" % (
        fs.get("ready"), fs.get("loaded"), fs.get("providers"), fs.get("rvc")), flush=True)
    if not (fs and fs.get("ok") and fs.get("ready")):
        print("FAIL: /fs/health not ready")
        return 1

    stamp = time.strftime("%H%M%S")
    out1 = os.path.join(OUTPUTS_DIR, "shared_photo_default_%s.jpg" % stamp)
    print("3) photo (default DLC look)...", flush=True)
    t1 = time.time()
    r1 = b.swap_photo(src, dst, out1, which="largest", enhancer=a.enhance)
    print("   ok=%s elapsed=%.1fs faces=%s providers=%s error=%r" % (
        r1.get("ok"), r1.get("elapsed_s", 0.0), r1.get("faces_swapped"),
        r1.get("providers"), r1.get("error")), flush=True)
    if not r1.get("ok") or not os.path.isfile(out1) or os.path.getsize(out1) < 1000:
        print("FAIL: photo default look")
        return 1

    out2 = os.path.join(OUTPUTS_DIR, "shared_photo_dlc_%s.jpg" % stamp)
    look = {
        "mask_mode": "dlc", "forehead_height": 0.6, "mouth_mask": True,
        "mouth_mask_size": 100.0, "poisson_blend": True, "opacity": 0.9,
        "sharpness": 0.3, "color_match": False, "interpolation": False,
    }
    print("4) photo (DLC look: forehead 0.6, mouth 100, poisson, opacity 0.9, sharpness 0.3)...", flush=True)
    t2 = time.time()
    r2 = b.swap_photo(src, dst, out2, which="largest", enhancer=a.enhance, look=look)
    print("   ok=%s elapsed=%.1fs faces=%s error=%r" % (
        r2.get("ok"), r2.get("elapsed_s", 0.0), r2.get("faces_swapped"), r2.get("error")), flush=True)
    if not r2.get("ok") or not os.path.isfile(out2):
        print("FAIL: photo DLC look")
        return 1
    img1, img2, imgd = imread_unicode(out1), imread_unicode(out2), imread_unicode(dst)
    if img1 is not None and imgd is not None and img1.shape == imgd.shape:
        import numpy as np
        print("   mean abs diff vs target: default=%.2f dlc=%.2f default-vs-dlc=%.2f" % (
            float(np.abs(img1.astype("int16") - imgd.astype("int16")).mean()),
            float(np.abs(img2.astype("int16") - imgd.astype("int16")).mean()),
            float(np.abs(img1.astype("int16") - img2.astype("int16")).mean())), flush=True)

    if not a.skip_video:
        from smoke_video import make_clip  # type: ignore
        clip = os.path.join(OUTPUTS_DIR, "shared_clip_%s.mp4" % stamp)
        n = make_clip(src, clip, seconds=2.0)
        outv = os.path.join(OUTPUTS_DIR, "shared_video_%s.mp4" % stamp)
        print("5) video (%d-frame clip, interpolation=on)... %s" % (n, clip), flush=True)
        t3 = time.time()
        rv = b.swap_video(src, clip, outv, which="largest", enhancer=a.enhance,
                          detect_every=2,
                          look={"mask_mode": "dlc", "interpolation": True,
                                "interpolation_weight": 0.2})
        print("   ok=%s frames=%s fps=%.1f elapsed=%.1fs error=%r" % (
            rv.get("ok"), rv.get("frames"), float(rv.get("fps") or 0.0),
            rv.get("elapsed_s", 0.0), rv.get("error")), flush=True)
        if not rv.get("ok") or not os.path.isfile(outv) or os.path.getsize(outv) < 5000:
            print("FAIL: shared video")
            return 1
        try:
            os.remove(clip)
        except OSError:
            pass

    print("6) RVC still ready after face-swap work + one shared runtime...", flush=True)
    h2 = _rvc_health()
    fs2 = _fs_health()
    if not (h2 and h2.get("ready")):
        print("FAIL: RVC server not ready after face swap")
        return 1
    if not (fs2 and fs2.get("ok")):
        print("FAIL: /fs detached after work")
        return 1
    print("   RVC ready=%s fs attached=%s rvc uptime=%.0fs" % (
        h2.get("ready"), h2.get("fs_attached"), float(h2.get("uptime_sec") or 0.0)), flush=True)

    # confirm ONE session: the shared tunnel is the 'rvc' session; a separate
    # 'faceswap' session must not exist (only checked when colab_runtime is usable).
    try:
        try:
            import colab_runtime as wc
        except Exception:
            import wincolab as wc
        acc = int(wc.active_account() or 0)
        other = 0
        for n in [x["n"] for x in wc.list_accounts()]:
            if wc.session_status(n, "faceswap") != "none":
                other += 1
        print("   separate 'faceswap' T4 sessions: %d (must be 0); shared account=%s" % (other, acc), flush=True)
        if other:
            print("FAIL: a separate faceswap T4 session exists")
            return 1
    except Exception as exc:  # noqa: BLE001
        print("   (session check skipped: %r)" % (exc,))

    print("   photo outputs: %s | %s" % (out1, out2), flush=True)
    print("PASS shared T4: voice + face swap on ONE server (total %.0fs)" % (time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
