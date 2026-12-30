# -*- coding: utf-8 -*-
"""Check that the microphone actually delivers sound, and record a sample.

    python mic_check.py                  # scan every capture device (2 s each)
    python mic_check.py --seconds 3
    python mic_check.py --device 1       # one device index (see --list)
    python mic_check.py --match "USB PnP@MME"    # one device by name@API
    python mic_check.py --record 8 --out sample.wav   # record 8 s from --match

Verdict per device:
   OK       - real signal detected (peak > 0.05, rms > 0.002)
   QUIET    - low-level signal (check mic gain)
   SILENT   - digital silence (muted / switched off / not connected)
"""
from __future__ import annotations

import argparse
import sys
import time

import numpy as np
import sounddevice as sd


def list_devices() -> None:
    apis = sd.query_hostapis()
    devs = sd.query_devices()
    print("%-4s %-22s %-4s %s" % ("idx", "hostapi", "ch", "name"))
    for i, d in enumerate(devs):
        if d["max_input_channels"] > 0:
            print("%-4d %-22s %-4d %s" % (i, apis[d["hostapi"]]["name"][:22],
                                          d["max_input_channels"], d["name"]))


def resolve(spec: str):
    """'name@API' or plain name or index -> (idx, name). MME is preferred on ties."""
    apis = sd.query_hostapis()
    devs = sd.query_devices()
    if spec.isdigit():
        i = int(spec)
        return i, devs[i]["name"]
    api_want = None
    name = spec
    if "@" in spec:
        name, api_want = spec.rsplit("@", 1)
        name = name.strip()
        api_want = api_want.strip().upper()
    key = name.strip().lower()
    cands = []
    for i, d in enumerate(devs):
        if d["max_input_channels"] <= 0:
            continue
        api = apis[d["hostapi"]]["name"].upper()
        dn = d["name"].lower().replace(" ", "")
        if key.replace(" ", "") in dn or dn[:24] in key.replace(" ", ""):
            cands.append((i, api, d["name"]))
    if not cands:
        raise SystemExit("no capture device matches %r (use --list)" % spec)
    if api_want:
        exact = [c for c in cands if api_want == c[1][:len(api_want)]]
        if exact:
            cands = exact
    # prefer MME (most compatible on this PC)
    cands.sort(key=lambda c: 0 if "MME" in c[1] else 1)
    return cands[0][0], cands[0][2]


def check_device(idx: int, seconds: float, record_out: str | None = None) -> bool:
    info = sd.query_devices(idx)
    name = info["name"]
    sr = int(info["default_samplerate"])
    if info["max_input_channels"] < 1:
        print("  #%d %-52s SKIP (no input channels)" % (idx, name[:52]))
        return False
    try:
        rec = sd.rec(int(seconds * sr), samplerate=sr, channels=1, device=idx,
                     dtype="int16", blocking=True)
    except Exception as e:  # noqa: BLE001
        print("  #%d %-52s ERROR: %s" % (idx, name[:52], str(e)[:70]))
        return False
    if record_out:
        import soundfile as sf
        sf.write(record_out, rec.reshape(-1).astype("float32") / 32768.0, sr)
    y = rec.reshape(-1).astype("float64") / 32768.0
    rms = float(np.sqrt((y ** 2).mean()))
    peak = float(np.abs(y).max())
    if peak > 0.05 and rms > 0.002:
        verdict, ok = "OK (signal detected)", True
    elif peak > 0.005:
        verdict, ok = "QUIET (signal very low - check mic gain)", False
    else:
        verdict, ok = "SILENT (only digital silence)", False
    print("  #%d %-52s rms=%.5f peak=%.4f  %s" % (idx, name[:52], rms, peak, verdict))
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="Check which microphone delivers real audio")
    ap.add_argument("--seconds", type=float, default=2.0)
    ap.add_argument("--device", type=int, default=None)
    ap.add_argument("--match", default=None, help="device by name@API, e.g. 'USB PnP@MME'")
    ap.add_argument("--record", type=float, default=0.0, help="record N seconds from --match/--device")
    ap.add_argument("--out", default=None)
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        list_devices()
        return 0

    if args.record > 0 or args.match or args.device is not None:
        if args.match:
            idx, _ = resolve(args.match)
        elif args.device is not None:
            idx = args.device
        else:
            idx = sd.default.device[0]
        target = args.record if args.record > 0 else args.seconds
        if args.record > 0:
            print("Recording %.1f s — SPEAK NOW!" % target, flush=True)
            time.sleep(1.0)
        ok = check_device(idx, target, args.out)
        if not ok and args.record > 0:
            print("\nMicrophone delivered NO sound. Check:")
            print("  1. the physical mute switch / microphone boom on the headset;")
            print("  2. Windows Settings -> Privacy -> Microphone -> allow desktop apps;")
            print("  3. Sound settings -> Input -> device volume > 0, not muted;")
            print("  4. unplug and re-plug the USB headset (or try another USB port).")
        return 0 if ok or args.record > 0 else 1

    ids = [i for i, d in enumerate(sd.query_devices()) if d["max_input_channels"] > 0]
    print("Recording %.1f s from each capture device. Speak or make noise during the test!" % args.seconds)
    print("(you have 2 seconds before the scan starts)\n")
    time.sleep(2.0)
    any_ok = False
    for i in ids:
        any_ok = check_device(i, args.seconds) or any_ok
        time.sleep(0.3)

    print("\nIf every microphone reports SILENT:")
    print("  1. Windows Settings -> Privacy -> Microphone -> allow desktop apps.")
    print("  2. Check the physical mute button / switch on the headset.")
    print("  3. Right-click the speaker icon -> Sound settings -> Input: pick the device")
    print("     and make sure its volume is above 0 and it is not muted.")
    print("  4. Unplug and re-plug the USB headset, or try another USB port.")
    return 0 if any_ok else 2


if __name__ == "__main__":
    sys.exit(main())
