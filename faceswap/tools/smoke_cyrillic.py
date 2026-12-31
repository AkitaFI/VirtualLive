# -*- coding: utf-8 -*-
"""Cyrillic path test: source + target + output with Cyrillic names.

Copies samples/src1.jpg to a temp Cyrillic-named file, swaps onto samples/src2.jpg,
writes a Cyrillic-named output, and verifies the output exists and differs.
Temp files live under outputs/ (gitignored), so the repo stays clean.

Run: .venv\Scripts\python.exe tools\smoke_cyrillic.py [--src ...] [--dst ...]
Samples are not shipped in git: pass --src/--dst or put test photos into
faceswap/samples/ (src1.jpg, src2.jpg).
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import numpy as np  # noqa: E402

from engine import (  # noqa: E402
    OUTPUTS_DIR, SAMPLES_DIR, FaceSwapEngine, imread_unicode, imwrite_unicode,
    pick_providers, provider_label,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "src1.jpg"))
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    a = ap.parse_args()
    src_ascii, dst_ascii = a.src, a.dst
    if not (os.path.isfile(src_ascii) and os.path.isfile(dst_ascii)):
        print("FAIL: sample images missing")
        return 2
    work = os.path.join(OUTPUTS_DIR, "_cyrillic")
    os.makedirs(work, exist_ok=True)
    src_cyr = os.path.join(work, "тест лицо.jpg")
    dst_cyr = os.path.join(work, "тест цель.jpg")
    out_cyr = os.path.join(work, "результат тест.jpg")
    for old in (out_cyr,):
        if os.path.isfile(old):
            os.remove(old)
    shutil.copyfile(src_ascii, src_cyr)
    shutil.copyfile(dst_ascii, dst_cyr)
    # verify our Cyrillic-safe IO helpers
    assert imread_unicode(src_cyr) is not None, "imread_unicode failed on Cyrillic path"
    tmp = os.path.join(work, "тест запись.jpg")
    assert imwrite_unicode(tmp, imread_unicode(src_cyr)), "imwrite_unicode failed"
    assert os.path.isfile(tmp) and os.path.getsize(tmp) > 1000
    os.remove(tmp)

    print("providers:", provider_label(pick_providers()))
    print("src:", src_cyr)
    print("dst:", dst_cyr)
    print("out:", out_cyr)

    engine = FaceSwapEngine(det_size=640, log=print)
    res = engine.swap_image(src_cyr, dst_cyr, out_cyr, which="largest", det_size=640)
    print(f"result: ok={res.ok} msg={res.message!r} elapsed={res.elapsed_s:.2f}s")
    if not res.ok or not os.path.isfile(out_cyr):
        print("FAIL: Cyrillic output not created")
        return 1
    out = imread_unicode(out_cyr)
    tgt = imread_unicode(dst_cyr)
    if out is None or tgt is None or out.shape != tgt.shape:
        print("FAIL: cannot read Cyrillic output")
        return 1
    diff = float(np.abs(out.astype(np.int32) - tgt.astype(np.int32)).mean())
    print(f"output size: {os.path.getsize(out_cyr)} bytes, mean diff: {diff:.2f}")
    ok = diff > 0.2
    if ok:
        shutil.rmtree(work, ignore_errors=True)
    print("PASS" if ok else "FAIL: output looks unchanged")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
