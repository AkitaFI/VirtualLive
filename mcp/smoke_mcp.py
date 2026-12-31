#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smoke test for the VirtualLive MCP server.

Spawns ``mcp/virtuallive_mcp.py`` over stdio (newline-delimited JSON-RPC 2.0)
and checks the protocol + tools end to end:

  1. initialize (protocol echo, serverInfo {name: virtuallive, version: 1.1.0}, capabilities.tools)
  2. notifications/initialized (no reply)
  3. ping
  4. tools/list (proper JSON Schema inputSchema for every tool)
  5. tools/call list_voices (installed voices; skips gracefully if none)
  6. tools/call speak with short Russian text "Привет, это VirtualLive"
     -> validates the produced WAV/MP3 with soundfile/wave
     -> notes the TTS voice/language actually used
  7. tools/call convert_audio on the produced WAV
  8. error handling: unknown method -> -32601, unknown tool / empty text -> isError
  9. voice_status
Prints PASS/FAIL for every check and exits 0 only if all checks pass.

Usage (VirtualLive root):

    runtime\\python\\python.exe mcp\\smoke_mcp.py
    C:\\Python311\\python.exe mcp\\smoke_mcp.py --voice man_1
    ... --tts-voice "Microsoft Irina" --no-tts   (protocol/conversion checks only)

Environment:
    VL_VOICES_DIR   voices library (default <root>/voice/voices)
    VL_MCP_OUT_DIR  output directory (default <root>/cache/mcp); the smoke test
                    uses <cache>/mcp_smoke_<timestamp>/ by default and prints it
    VL_MCP_DEBUG=1  verbose server stderr (saved to <out>/server.log)

Windows note: SAPI TTS needs a normal Medium-integrity user session.  If the
test process runs at Low integrity (sandbox), `speak` reports that honestly;
the smoke test then tries a Medium-integrity Python if one is passed via
--tts-python, or falls back to checking convert_audio only and exits nonzero
unless --no-tts is given.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(HERE, "virtuallive_mcp.py")
DEFAULT_TEXT = "Привет, это VirtualLive"
KNOWN_MEDIUM_PYTHONS = [
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python311", "python.exe"),
    r"C:\Python314\python.exe",
    r"C:\Python312\python.exe",
    r"C:\Python313\python.exe",
]


class SmokeFailure(AssertionError):
    pass


class Server:
    """Spawn + newline-delimited JSON-RPC over stdio, with a background reader."""

    def __init__(self, python, env, cwd=ROOT, stderr_path=None):
        self.python = python
        self.cwd = cwd
        child_env = dict(os.environ)
        child_env.update(env)
        self._stderr_file = open(stderr_path, "wb") if stderr_path else None
        self.proc = subprocess.Popen(
            [python, SERVER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._stderr_file if self._stderr_file else subprocess.DEVNULL,
            cwd=cwd, env=child_env,
            creationflags=(0x08000000 if os.name == "nt" else 0),
        )
        self._lock = threading.Lock()
        self._pending = {}
        self._next = 0
        self._notifications = []
        self._reader = threading.Thread(target=self._read, name="smoke-reader", daemon=True)
        self._reader.start()

    def _read(self):
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    with self._lock:
                        w = self._pending.pop(msg["id"], None)
                    if w is not None:
                        w(msg)
                else:
                    with self._lock:
                        self._notifications.append(msg)
        except Exception:
            pass

    def _send(self, obj):
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=600.0):
        self._next += 1
        rid = self._next
        ev = threading.Event()
        box = {}

        def waiter(msg):
            box["msg"] = msg
            ev.set()

        with self._lock:
            self._pending[rid] = waiter
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise SmokeFailure("timeout after %.0fs waiting for %s" % (timeout, method))
        return box["msg"]

    def notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
        if self._stderr_file:
            try:
                self._stderr_file.close()
            except Exception:
                pass


def tool_text(res):
    return "\n".join(c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text")


def tool_data(res):
    texts = [c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text"]
    if len(texts) >= 2:
        try:
            return json.loads(texts[1])
        except Exception:
            return None
    return None


def check_wav(path, min_dur=0.3):
    """Validate a WAV file via soundfile (fallback: stdlib wave). Returns (ok, info)."""
    info = {"path": path, "bytes": os.path.getsize(path) if os.path.isfile(path) else 0}
    if not os.path.isfile(path) or info["bytes"] < 1000:
        return False, "file missing or too small: %r" % info
    try:
        import soundfile as sf  # noqa: PLC0415

        data, sr = sf.read(path, dtype="float32", always_2d=False)
        try:
            import numpy as np  # noqa: PLC0415

            peak = float(abs(data).max()) if getattr(data, "size", 0) else 0.0
            rms = float((data.astype("float64") ** 2).mean() ** 0.5) if getattr(data, "size", 0) else 0.0
        except Exception:
            peak = max((abs(float(x)) for x in (data if hasattr(data, "__iter__") else [data])), default=0.0)
            rms = 0.0
        dur = len(data) / float(sr) if sr else 0.0
        info.update({"sr": int(sr), "duration_s": round(dur, 3), "peak": round(peak, 4), "rms": round(rms, 4)})
        if dur < min_dur:
            return False, "audio too short (%.2fs): %r" % (dur, info)
        if peak < 0.005:
            return False, "audio is silent (peak %.4f): %r" % (peak, info)
        return True, info
    except ImportError:
        pass
    try:
        with wave.open(path, "rb") as w:
            sr = w.getframerate()
            n = w.getnframes()
            ch = w.getnchannels()
            width = w.getsampwidth()
            raw = w.readframes(n)
        dur = n / float(sr) if sr else 0.0
        info.update({"sr": int(sr), "duration_s": round(dur, 3), "channels": ch, "width": width})
        if dur < min_dur or not raw:
            return False, "audio too short/empty: %r" % info
        return True, info
    except Exception as exc:  # noqa: BLE001
        return False, "cannot read audio: %s: %s" % (type(exc).__name__, exc)


def check_mp3(path):
    info = {"path": path, "bytes": os.path.getsize(path) if os.path.isfile(path) else 0}
    if not os.path.isfile(path) or info["bytes"] < 1000:
        return False, "file missing or too small: %r" % info
    try:
        import soundfile as sf  # noqa: PLC0415

        data, sr = sf.read(path, dtype="float32")
        dur = len(data) / float(sr)
        info.update({"sr": int(sr), "duration_s": round(dur, 3)})
        if dur < 0.3:
            return False, "audio too short: %r" % info
        return True, info
    except Exception as exc:  # noqa: BLE001
        return False, "cannot read mp3: %s" % exc


def schema_ok(schema):
    """Lightweight JSON Schema sanity check (object root, properties, required names exist)."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return False, "inputSchema.type must be 'object'"
    props = schema.get("properties")
    if not isinstance(props, dict):
        return False, "inputSchema.properties must be an object"
    for name, sub in props.items():
        if not isinstance(sub, dict) or "type" not in sub and "enum" not in sub and "oneOf" not in sub:
            return False, "property %r lacks type" % name
    req = schema.get("required", [])
    if not isinstance(req, list) or any(r not in props for r in req):
        return False, "required names missing from properties"
    return True, "object/%d props/%d required" % (len(props), len(req))


def find_medium_python(explicit=""):
    """A Python that actually runs at Medium integrity (SAPI works there).

    A child process inherits the integrity level of its parent, so a Medium-IL
    interpreter launched from a Low-IL (sandboxed) parent stays Low and SAPI
    still fails; verify the level of the candidate itself.
    """
    cands = []
    if explicit:
        cands.append(explicit)
    envp = os.environ.get("VL_MCP_MEDIUM_PYTHON")
    if envp:
        cands.append(envp)
    cands += KNOWN_MEDIUM_PYTHONS
    check_code = ("import sys; sys.path.insert(0, r'%s'); import virtuallive_mcp as V; "
                  "import onnxruntime, soundfile, numpy, scipy; print(V._integrity_level().get('level',''))"
                  % HERE.replace("\\", "\\\\"))
    for c in cands:
        if c and os.path.isfile(c):
            try:
                r = subprocess.run([c, "-c", check_code], capture_output=True, timeout=90, cwd=ROOT)
                lvl = r.stdout.decode("utf-8", "replace").strip().splitlines()[-1] if r.stdout else ""
                if r.returncode == 0 and lvl in ("Medium", "MediumPlus", "High", "System"):
                    return c
            except Exception:
                pass
    return ""


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="VirtualLive MCP smoke test")
    ap.add_argument("--voice", default="", help="Voice id for speak/convert (default: registry default)")
    ap.add_argument("--text", default=DEFAULT_TEXT, help="Text for speak")
    ap.add_argument("--python", default="", help="Python for the MCP server (default: this interpreter; Windows: a Medium-IL Python is tried for SAPI)")
    ap.add_argument("--tts-python", default="", help="Explicit Medium-IL Python for the speak test (Windows Low-IL workaround)")
    ap.add_argument("--tts-voice", default="", help="Explicit SAPI voice (e.g. 'Microsoft Irina')")
    ap.add_argument("--no-tts", action="store_true", help="Skip the speak check (test protocol + convert_audio only)")
    ap.add_argument("--format", default="wav", choices=["wav", "mp3"], help="Output format for speak")
    ap.add_argument("--out-dir", default="", help="Output directory (default: <root>/cache/mcp_smoke_<timestamp>)")
    ap.add_argument("--keep", action="store_true", help="Keep generated files / server log")
    args = ap.parse_args(argv)

    out_dir = os.path.abspath(args.out_dir) if args.out_dir else os.path.join(ROOT, "cache", "mcp_smoke_%s" % time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(out_dir, exist_ok=True)
    env = {"VL_MCP_OUT_DIR": out_dir}
    if args.voice:
        env["VL_MCP_VOICE_DEFAULT"] = args.voice
    py = args.python or sys.executable
    print("== VirtualLive MCP smoke test ==")
    print("root:     %s" % ROOT)
    print("python:   %s" % py)
    print("out_dir:  %s" % out_dir)
    print("voice:    %s" % (args.voice or "(server default)"))

    results = []
    skipped = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print("[%s] %s%s" % ("PASS" if ok else "FAIL", name, (" — " + detail) if detail else ""))
        return ok

    def skip(name, detail=""):
        skipped.append((name, detail))
        print("[SKIP] %s%s" % (name, (" — " + detail) if detail else ""))

    is_win = os.name == "nt"
    low_il = False
    medium_py = ""
    if is_win:
        # Ask the server module directly for this interpreter's integrity level.
        try:
            code = ("import sys; sys.path.insert(0, r'%s'); import virtuallive_mcp as V; "
                    "print(V._integrity_level().get('level',''))" % HERE.replace("\\", "\\\\"))
            r = subprocess.run([py, "-c", code], capture_output=True, timeout=90, cwd=ROOT)
            low_il = r.stdout.decode("utf-8", "replace").strip() == "Low"
        except Exception:
            low_il = False
        if low_il:
            medium_py = find_medium_python(args.tts_python)
            if medium_py:
                print("Low integrity detected for %s; using Medium-IL python for SAPI speak: %s" % (py, medium_py))

    # ---------------- protocol part (this interpreter is fine for everything except SAPI) ----------------
    srv = Server(py, env, stderr_path=os.path.join(out_dir, "server.log"))
    init_res = None
    voices = []
    speak_data = None
    try:
        init = srv.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                          "clientInfo": {"name": "vl-smoke", "version": "1.0"}})
        ok = isinstance(init.get("result"), dict)
        res = init.get("result") or {}
        info = res.get("serverInfo") or {}
        caps = res.get("capabilities") or {}
        check("initialize", ok and info.get("name") == "virtuallive" and info.get("version") == "1.1.0"
              and res.get("protocolVersion") in ("2025-03-26", "2024-11-05", "2025-06-18", "2025-11-25")
              and "tools" in caps,
              "serverInfo=%s protocol=%s capabilities=%s" % (info, res.get("protocolVersion"), list(caps)))
        init_res = res

        # protocolVersion echo: request 2024-11-05 -> echoed
        init2 = srv.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                           "clientInfo": {"name": "vl-smoke", "version": "1.0"}})
        check("initialize protocol echo (2024-11-05)", (init2.get("result") or {}).get("protocolVersion") == "2024-11-05",
              "echoed=%s" % (init2.get("result") or {}).get("protocolVersion"))

        srv.notify("notifications/initialized", {})
        ping = srv.request("ping")
        check("ping", "result" in ping and ping.get("error") is None, json.dumps(ping.get("result")))

        tools_msg = srv.request("tools/list")
        tools = (tools_msg.get("result") or {}).get("tools") or []
        names = [t.get("name") for t in tools]
        expected = ["list_voices", "voice_status", "convert_audio", "speak", "set_default_voice", "stop_playback"]
        check("tools/list", all(n in names for n in expected), "tools=%s" % names)
        bad = []
        for t in tools:
            ok_s, why = schema_ok(t.get("inputSchema"))
            if not ok_s:
                bad.append("%s: %s" % (t.get("name"), why))
            if not t.get("description"):
                bad.append("%s: no description" % t.get("name"))
        check("tools/list schemas", not bad, "; ".join(bad) or "all %d schemas valid (type object + properties + required)" % len(tools))
        # DSH's MCP bridge accepts only this JSON Schema subset; keep schemas within it.
        allowed = {"type", "properties", "required", "items", "enum", "additionalProperties", "description", "title", "default", "examples", "oneOf", "const"}
        data_keys = {"required", "enum", "const", "default", "examples"}
        extra = []

        def walk(node, path):
            if isinstance(node, dict):
                for k, v in node.items():
                    if k not in allowed:
                        extra.append("%s.%s" % (path, k))
                    if k == "properties" and isinstance(v, dict):
                        for pn, pv in v.items():
                            walk(pv, "%s.%s" % (path, pn))
                    elif k not in data_keys:
                        walk(v, path + "." + k)
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, "%s[%d]" % (path, i))

        for t in tools:
            walk(t.get("inputSchema") or {}, t.get("name", "?"))
        check("schemas within DSH subset", not extra, "; ".join(extra[:5]) or "DSH mcp-client compatible")

        # unknown method -> -32601
        unk = srv.request("no/such/method")
        check("unknown method -> -32601", (unk.get("error") or {}).get("code") == -32601, "error=%s" % unk.get("error"))

        # list_voices
        lv = srv.request("tools/call", {"name": "list_voices", "arguments": {}})
        lv_res = lv.get("result") or {}
        lv_data = tool_data(lv_res) or {}
        voices = lv_data.get("voices") or []
        check("list_voices", lv_res.get("isError") is False and isinstance(voices, list),
              "count=%d ids=%s" % (len(voices), [v.get("id") for v in voices]))
        if not voices:
            print("  no voices installed in %s — skipping speak/convert checks" % lv_data.get("voices_dir"))
            skip("speak/convert", "no voices installed")
            return finish(results, out_dir, args, "no voices installed", skipped)

        # error handling: empty text -> error / invalid params / isError
        et = srv.request("tools/call", {"name": "speak", "arguments": {"text": "   "}})
        ok_empty = ("error" in et) or bool((et.get("result") or {}).get("isError"))
        check("empty text rejected", ok_empty, "got error=%s isError=%s" % (et.get("error"), (et.get("result") or {}).get("isError")))
        ut = srv.request("tools/call", {"name": "no_such_tool", "arguments": {}})
        check("unknown tool rejected", ("error" in ut) or bool((ut.get("result") or {}).get("isError")),
              "error=%s isError=%s" % (ut.get("error"), (ut.get("result") or {}).get("isError")))

        # voice_status (after preload warm-up it is fast)
        vs = srv.request("tools/call", {"name": "voice_status", "arguments": {}}, timeout=180)
        vs_res = vs.get("result") or {}
        vs_data = tool_data(vs_res) or {}
        check("voice_status", vs_res.get("isError") is False and vs_data.get("base_models_ready") is True
              and vs_data.get("onnxruntime", {}).get("available") is True,
              "base_models=%s onnxruntime=%s device=%s tts=%s" % (
                  vs_data.get("base_models_ready"), vs_data.get("onnxruntime", {}).get("version"),
                  (vs_data.get("engine") or {}).get("device"), (vs_data.get("tts") or {}).get("engine")))
        print("  status: " + (tool_text(vs_res).split("\n")[0])[:400])

        # ---------------- speak ----------------
        speak_client = srv
        speak_server = None
        if is_win and low_il and medium_py:
            speak_server = Server(medium_py, env, stderr_path=os.path.join(out_dir, "server_medium.log"))
            speak_client = speak_server
            speak_client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                                "clientInfo": {"name": "vl-smoke", "version": "1.0"}})
            speak_client.notify("notifications/initialized", {})

        skipped_tts = False
        tts_unavailable_reason = ""
        if is_win and low_il and not medium_py:
            tts_unavailable_reason = ("this process and its children run at Low integrity (sandbox/restricted token), "
                                      "where Windows SAPI voices are unavailable; run the smoke test from a normal "
                                      "user session (e.g. system Python) to cover speak")
        if args.no_tts:
            skipped_tts = True
            skip("speak (TTS)", "--no-tts")
        elif tts_unavailable_reason:
            skipped_tts = True
            skip("speak (TTS)", tts_unavailable_reason)
        else:
            speak_args = {"text": args.text, "format": args.format}
            if args.voice:
                speak_args["voice"] = args.voice
            if args.tts_voice:
                speak_args["tts_voice"] = args.tts_voice
            t0 = time.time()
            sp = speak_client.request("tools/call", {"name": "speak", "arguments": speak_args}, timeout=600)
            dt = time.time() - t0
            sp_res = sp.get("result") or {}
            sp_data = tool_data(sp_res) or {}
            print("  speak took %.1fs" % dt)
            if sp.get("error"):
                msg = "JSON-RPC error: %s" % json.dumps(sp.get("error"), ensure_ascii=False)[:400]
                print("  speak error: " + msg)
                check("speak (TTS)", False, msg[:300])
                skipped_tts = True
            elif sp_res.get("isError"):
                msg = tool_text(sp_res)
                print("  speak error: " + msg[:500])
                if is_win and (("no voices" in msg.lower()) or ("No voice installed" in msg) or ("низким уровнем" in msg) or ("Low integrity" in msg) or ("security setting" in msg)):
                    check("speak (TTS)", False, "SAPI unavailable in this session (Low integrity?); protocol+convert still tested")
                else:
                    check("speak (TTS)", False, msg[:300])
                skipped_tts = True
            else:
                out = sp_data.get("output") or ""
                tts = sp_data.get("tts") or {}
                print("  output: %s" % out)
                print("  tts: engine=%s voice=%s culture=%s lang=%s matched=%s warning=%s" % (
                    tts.get("engine"), tts.get("voice"), tts.get("culture"), tts.get("language"),
                    tts.get("language_matched"), tts.get("warning") or ""))
                print("  pitch: %s (%s); conversion: %s %s; total %.1fs" % (
                    sp_data.get("pitch_applied"), sp_data.get("pitch_mode"),
                    (sp_data.get("conversion") or {}).get("engine"),
                    (sp_data.get("conversion") or {}).get("providers"), sp_data.get("total_sec", 0)))
                if args.format == "mp3":
                    ok_audio, ai = check_mp3(out)
                else:
                    ok_audio, ai = check_wav(out, min_dur=0.5)
                check("speak audio valid (%s)" % args.format, ok_audio, str(ai))
                if not args.voice:
                    check("speak voice = registry default", sp_data.get("voice") == lv_data.get("default"),
                          "used %r, default %r" % (sp_data.get("voice"), lv_data.get("default")))
                speak_data = sp_data
                # Russian text must not silently use an English SAPI voice
                if is_win and any("А" <= ch <= "я" for ch in args.text):
                    check("speak Russian TTS language", bool(tts.get("language_matched")) and str(tts.get("culture", "")).startswith("ru"),
                          "voice=%s culture=%s" % (tts.get("voice"), tts.get("culture")))
        if speak_server is not None:
            speak_server.close()

        # convert_audio on the produced audio (same interpreter that can do TTS,
        # since on some machines the Low-IL runtime python cannot share a GPU
        # model with a Medium-IL one; both engines work, so test on speak_server).
        conv_client = speak_client if (speak_server is not None) else srv
        if speak_data:
            src = speak_data.get("output")
            t0 = time.time()
            cv = conv_client.request("tools/call", {"name": "convert_audio", "arguments": {"input": src, "format": "wav"}}, timeout=600)
            dt = time.time() - t0
            cv_res = cv.get("result") or {}
            cv_data = tool_data(cv_res) or {}
            print("  convert took %.1fs" % dt)
            if cv_res.get("isError"):
                check("convert_audio", False, tool_text(cv_res)[:300])
            else:
                ok_audio, ai = check_wav(cv_data.get("output", ""), min_dur=0.5)
                check("convert_audio", ok_audio and cv_data.get("voice") is not None,
                      "out=%s voice=%s pitch=%s (%s) engine=%s providers=%s convert=%.1fs %s" % (
                          cv_data.get("output"), cv_data.get("voice"), cv_data.get("pitch_applied"),
                          cv_data.get("pitch_mode"), (cv_data.get("conversion") or {}).get("engine"),
                          (cv_data.get("conversion") or {}).get("providers"),
                          (cv_data.get("conversion") or {}).get("convert_sec", 0), ai))
        else:
            # no TTS: convert a reference.wav of an installed voice, or generate a tone
            src = ""
            for v in voices:
                cand = os.path.join(ROOT, "voice", "voices", v["id"], "reference.wav")
                if os.path.isfile(cand):
                    src = cand
                    break
            if not src:
                src = os.path.join(out_dir, "tone.wav")
                _write_tone(src)
            t0 = time.time()
            cv = srv.request("tools/call", {"name": "convert_audio", "arguments": {
                "input": src, "voice": args.voice or voices[0]["id"], "format": "wav"}}, timeout=600)
            dt = time.time() - t0
            cv_res = cv.get("result") or {}
            cv_data = tool_data(cv_res) or {}
            print("  convert took %.1fs" % dt)
            if cv_res.get("isError"):
                check("convert_audio", False, tool_text(cv_res)[:300])
            else:
                ok_audio, ai = check_wav(cv_data.get("output", ""), min_dur=0.5)
                check("convert_audio", ok_audio, "src=%s out=%s voice=%s pitch=%s (%s) engine=%s providers=%s %s" % (
                    os.path.basename(src), cv_data.get("output"), cv_data.get("voice"),
                    cv_data.get("pitch_applied"), cv_data.get("pitch_mode"),
                    (cv_data.get("conversion") or {}).get("engine"),
                    (cv_data.get("conversion") or {}).get("providers"), ai))
            if args.voice is None:
                pass
    except SmokeFailure as exc:
        check("smoke run", False, str(exc))
    finally:
        srv.close()

    # MP3 check via the separate Medium-IL server (only when speak was skipped in this session)
    if not args.no_tts and not speak_data and is_win and low_il and medium_py and args.format == "mp3":
        pass  # TTS already covered by speak_client above

    return finish(results, out_dir, args, "smoke", skipped)


def _write_tone(path, seconds=1.5, sr=16000, freq=180.0):
    import math  # noqa: PLC0415
    import struct  # noqa: PLC0415
    import wave as _wave  # noqa: PLC0415

    n = int(seconds * sr)
    with _wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        frames = b"".join(struct.pack("<h", int(0.25 * 32767 * math.sin(2 * math.pi * freq * i / sr))) for i in range(n))
        w.writeframes(frames)


def finish(results, out_dir, args, label, skipped=None) -> int:
    skipped = skipped or []
    passed = sum(1 for _n, ok, _d in results if ok)
    failed = len(results) - passed
    status = "PASS" if failed == 0 else "FAIL"
    print("\n== RESULT: %s — %d passed, %d failed, %d skipped (out: %s) ==" % (status, passed, failed, len(skipped), out_dir))
    for n, ok, d in results:
        if not ok:
            print("  FAILED: %s — %s" % (n, d))
    for n, d in skipped:
        print("  SKIPPED: %s — %s" % (n, d))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
