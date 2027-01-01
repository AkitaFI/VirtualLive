# -*- coding: utf-8 -*-
"""Unit checks for the Linux audio fixes (no real audio hardware needed).

Covers:
  * ``device_util.linux_client_device_map`` — PulseAudio/PipeWire names are
    mapped to the ALSA ``pulse`` PCM with ``PULSE_SINK`` / ``PULSE_SOURCE``,
    while ALSA PCM names (``default``, ``pulse``, ``hw:*``) pass through;
  * ``vl.drivers.PW_CONFIG_TEXT`` — PipeWire cable is a real ``Audio/Sink``
    with 2 channels, and matches ``scripts/linux_virtual_cable.sh``;
  * ``vl.drivers.virtual_cable_state()`` on Linux — ``installed`` only when a
    real device probe sees the cable, config-only gives ``configured=True``
    and ``installed=False``;
  * ``vl.drivers.install_linux_cable()`` — restarts PipeWire (systemd or direct
    daemon relaunch), does not blindly load a duplicate ``module-null-sink``;
  * ``VoiceTab._start_client`` — on Linux passes ``pulse`` + PULSE_* env to
    the Rust client; on Windows/macOS leaves device names unchanged.

Run:
    python3 voice/tools/smoke_linux_audio.py        # Linux / WSL
    python voice/tools/smoke_linux_audio.py         # Windows (mapping unit checks)
"""
from __future__ import annotations

import io
import os
import queue
import re
import sys
import tempfile
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
WS = os.path.dirname(VOICE_DIR)
for _p in (VOICE_DIR, WS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

RESULTS: list[tuple[str, bool, str]] = []


def check(name, fn):
    try:
        detail = fn()
        RESULTS.append((name, True, "" if detail is None else str(detail)))
        print("  PASS  %s%s" % (name, (" — " + str(detail)) if detail else ""))
        return True
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, "%r" % (exc,)))
        print("  FAIL  %s: %r" % (name, exc))
        print(traceback.format_exc())
        return False


def _pw_block(script_text: str) -> str:
    """Return the PipeWire config body written by linux_virtual_cable.sh."""
    m = re.search(r"cat > \"\$CONF\" <<'EOF'\n(.*?)\nEOF\n", script_text, re.S)
    assert m, "heredoc not found in linux_virtual_cable.sh"
    return m.group(1) + "\n"


def main() -> int:
    import device_util as du
    from vl import drivers

    print("== linux audio smoke ==")
    print("python:", sys.executable, sys.version.split()[0], "platform:", sys.platform)

    # ---- 1. device mapping ------------------------------------------------ #
    def t_mapping():
        cases = [
            (("VirtualLive_Cable", "VirtualLive_Cable"),
             ("pulse", "pulse", {"PULSE_SOURCE": "VirtualLive_Cable",
                                 "PULSE_SINK": "VirtualLive_Cable"})),
            (("VirtualLive_Cable.monitor", "VirtualLive_Cable"),
             ("pulse", "pulse", {"PULSE_SOURCE": "VirtualLive_Cable.monitor",
                                 "PULSE_SINK": "VirtualLive_Cable"})),
            (("USB Mic (PulseAudio)", "VirtualLive_Cable"),
             ("pulse", "pulse", {"PULSE_SOURCE": "USB Mic (PulseAudio)",
                                 "PULSE_SINK": "VirtualLive_Cable"})),
            (("pulse", "pulse"), ("pulse", "pulse", {})),
            (("default", "default"), ("default", "default", {})),
            (("hw:CARD=Generic,DEV=0", "pulse"), ("hw:CARD=Generic,DEV=0", "pulse", {})),
            (("plughw:CARD=0,DEV=0", "default"), ("plughw:CARD=0,DEV=0", "default", {})),
            (("sysdefault", "pipewire"), ("sysdefault", "pipewire", {})),
            (("Default Source", "Default Sink"), ("pulse", "pulse", {})),
            (("", "VirtualLive_Cable"), ("pulse", "pulse", {"PULSE_SINK": "VirtualLive_Cable"})),
            (("USB Audio Device@PulseAudio", "VirtualLive_Cable"),
             ("pulse", "pulse", {"PULSE_SOURCE": "USB Audio Device",
                                 "PULSE_SINK": "VirtualLive_Cable"})),
            (("My @ Mic", "VirtualLive_Cable"),
             ("pulse", "pulse", {"PULSE_SOURCE": "My @ Mic",
                                 "PULSE_SINK": "VirtualLive_Cable"})),
        ]
        for (ins, outs), want in cases:
            got = du.linux_client_device_map(ins, outs)
            assert got == want, "mapping %r -> %r, want %r" % ((ins, outs), got, want)
        # empty output falls back to the platform virtual cable
        got = du.linux_client_device_map("pulse", "")
        assert got[1] == "pulse", got
        if du.IS_LINUX:
            assert got[2].get("PULSE_SINK") == "VirtualLive_Cable", got
        return "%d device mappings ok" % (len(cases) + 1)
    check("device_util.linux_client_device_map", t_mapping)

    def t_alsa_pcm():
        for nm in ("default", "pulse", "pipewire", "hw:0,0", "hw:CARD=X,DEV=0",
                   "plughw:1", "sysdefault:CARD=X", "front:CARD=0"):
            assert du.is_alsa_pcm(nm), nm
        for nm in ("VirtualLive_Cable", "USB Mic", "Default Sink", "", "pw"):
            assert not du.is_alsa_pcm(nm), nm
        return "ALSA PCM detection ok"
    check("device_util.is_alsa_pcm", t_alsa_pcm)

    # ---- 2. PipeWire config ---------------------------------------------- #
    def t_pw_config():
        txt = drivers.PW_CONFIG_TEXT
        assert 'media.class      = "Audio/Sink"' in txt, txt
        assert "Audio/Duplex\"" not in txt.split("context.objects")[1], txt
        assert "audio.channels   = 2" in txt, txt
        assert "audio.position   = [ FL FR ]" in txt, txt
        assert "object.linger    = true" in txt, txt
        assert "monitor.channel-volumes = true" in txt, txt
        assert "factory.name     = support.null-audio-sink" in txt, txt
        assert "node.name        = \"VirtualLive_Cable\"" in txt, txt
        script = os.path.join(WS, "scripts", "linux_virtual_cable.sh")
        body = _pw_block(open(script, encoding="utf-8").read())
        assert body == txt, "script PW block differs from drivers.PW_CONFIG_TEXT"
        return "Audio/Sink + script matches PW_CONFIG_TEXT"
    check("PipeWire config uses Audio/Sink and matches the shell script", t_pw_config)

    # ---- 3. virtual_cable_state on Linux --------------------------------- #
    def t_state():
        orig_probe = drivers._linux_cable_probe
        orig_cfg = drivers._linux_cable_configured
        orig_is_linux = drivers.plat.IS_LINUX
        orig_sd = drivers._audio_devices_via_sounddevice
        try:
            drivers.plat.IS_LINUX = True
            drivers._linux_cable_probe = lambda: (True, "pactl")
            drivers._linux_cable_configured = lambda: "/tmp/50-virtuallive.conf"
            st = drivers.virtual_cable_state()
            assert st["installed"] is True and st["visible"] is True, st
            assert st["output"] == "VirtualLive_Cable", st
            assert st["input"] == "VirtualLive_Cable.monitor", st
            assert st["via"] == "pactl" and st["configured"] is True, st
            assert st["status"] == "visible", st

            drivers._linux_cable_probe = lambda: (False, "")
            st = drivers.virtual_cable_state()
            assert st["installed"] is False and st["visible"] is False, st
            assert st["configured"] is True and st["status"] == "configured", st
            assert st["output"] == "" and st["input"] == "", st
            assert st["config"] == "/tmp/50-virtuallive.conf", st

            drivers._linux_cable_configured = lambda: ""
            st = drivers.virtual_cable_state()
            assert st["installed"] is False and st["configured"] is False, st
            assert st["status"] == "missing", st
        finally:
            drivers.plat.IS_LINUX = orig_is_linux
            drivers._linux_cable_probe = orig_probe
            drivers._linux_cable_configured = orig_cfg
            drivers._audio_devices_via_sounddevice = orig_sd
        # non-Linux path still returns exactly the original three keys
        try:
            drivers.plat.IS_LINUX = False
            drivers._audio_devices_via_sounddevice = lambda: ([], [])
            st = drivers.virtual_cable_state()
            assert set(st) == {"installed", "output", "input"}, st
        finally:
            drivers.plat.IS_LINUX = orig_is_linux
            drivers._audio_devices_via_sounddevice = orig_sd
        return "visible / configured-only / missing states ok; legacy keys preserved on non-Linux"
    check("drivers.virtual_cable_state contract (probe mocked)", t_state)

    def t_wpctl_parse():
        wp_out = (
            "PipeWire 'pipewire-0' [1.6.2, user@host, cookie:1]\n"
            " └─ Clients:\n"
            "        34. WirePlumber                         [1.6.2, user@host, pid:2]\n"
            "\n"
            "Audio\n"
            " ├─ Devices:\n"
            " │  \n"
            " ├─ Sinks:\n"
            " │  *   32. VirtualLive Virtual Cable           [vol: 1.00]\n"
            " │      \n"
            " ├─ Sources:\n"
            " │      40. Built-in Audio Analog Stereo       [vol: 0.50]\n"
            " │      \n"
            " ├─ Filters:\n"
            " │  \n"
            " └─ Streams:\n"
            "\n"
            "Video\n"
            " ├─ Devices:\n"
            " │  \n"
            " ├─ Sinks:\n"
            " │  \n"
            " ├─ Sources:\n"
            " │  \n"
            " └─ Streams:\n"
            "\n"
            "Settings\n"
            " └─ Default Configured Devices:\n"
        )
        orig_run = drivers._run
        try:
            drivers._run = lambda cmd, timeout=20.0: (0, wp_out)
            sinks, sources = drivers._linux_wpctl_names()
        finally:
            drivers._run = orig_run
        assert sinks == ["VirtualLive Virtual Cable"], sinks
        assert sources == ["Built-in Audio Analog Stereo"], sources
        return "wpctl tree prefixes parsed"
    check("drivers._linux_wpctl_names parser", t_wpctl_parse)

    def t_name_match():
        hints = ("VirtualLive_Cable", "virtuallive_cable", "VirtualLive Cable")
        for nm in ("VirtualLive_Cable", "VirtualLive Virtual Cable", "VirtualLive_Cable.monitor",
                   "VirtualLive Cable", "virtuallive_cable"):
            assert drivers._name_matches_linux_cable(nm, hints), nm
        for nm in ("RDPSink", "Built-in Audio", "VirtualLive", "Other", ""):
            assert not drivers._name_matches_linux_cable(nm, hints), nm
        return "wpctl description / pactl / sounddevice names match"
    check("drivers._name_matches_linux_cable", t_name_match)

    # ---- 4. install flow -------------------------------------------------- #
    def t_install():
        orig_run = drivers._run
        orig_reload = drivers._linux_reload_pipewire
        orig_probe = drivers._linux_cable_probe
        orig_cfg = drivers._linux_cable_configured
        orig_is_linux = drivers.plat.IS_LINUX
        orig_which = drivers.shutil.which
        old_home = os.environ.get("HOME")
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        tmp = tempfile.mkdtemp(prefix="vl_linux_audio_")
        calls = {"reload": 0, "pactl": []}
        state = {"visible": False}

        def fake_run(cmd, timeout=20.0):
            calls["pactl"].append(list(cmd))
            if list(cmd[:3]) == ["pactl", "list", "short"]:
                return 0, ("32\tVirtualLive_Cable\tPipeWire\tfloat32le 2ch 48000Hz\tSUSPENDED\n"
                           if state["visible"] else "1\tRDPSink\tx\n")
            return 0, ""

        def fake_reload(log=None):
            calls["reload"] += 1
            state["visible"] = True
            return True

        def fake_cfg():
            cfg = os.path.join(tmp, "pipewire", "pipewire.conf.d", "50-virtuallive.conf")
            return cfg if os.path.isfile(cfg) else ""

        try:
            os.environ["XDG_CONFIG_HOME"] = tmp
            os.environ["HOME"] = tmp
            drivers.plat.IS_LINUX = True
            drivers._run = fake_run
            drivers._linux_reload_pipewire = fake_reload
            drivers._linux_cable_probe = lambda: (state["visible"],
                                                  "pactl" if state["visible"] else "")
            drivers._linux_cable_configured = fake_cfg
            logs = []
            res = drivers.install_linux_cable(log=logs.append)
            assert res["ok"] is True, res
            assert calls["reload"] == 1, calls
            cfg = os.path.join(tmp, "pipewire", "pipewire.conf.d", "50-virtuallive.conf")
            assert os.path.isfile(cfg), cfg
            body = open(cfg, encoding="utf-8").read()
            assert 'media.class      = "Audio/Sink"' in body, body
            # no module-null-sink loaded while PipeWire config brought the sink
            assert not any(c[:2] == ["pactl", "load-module"] for c in calls["pactl"]), calls
            # pulse default.pa + autostart fallbacks are written too
            assert os.path.isfile(os.path.join(tmp, "pulse", "default.pa"))
            assert os.path.isfile(os.path.join(tmp, "autostart", "virtuallive-cable.desktop"))
            assert any("Виртуальный кабель" in m or "virtual cable" in m.lower() for m in logs), logs

            # Second run: already visible -> no reload, no load-module
            calls["reload"] = 0
            calls["pactl"].clear()
            res2 = drivers.install_linux_cable(log=lambda m: None)
            assert res2["ok"] is True, res2
            assert calls["reload"] == 0, calls
            assert not any(c[:2] == ["pactl", "load-module"] for c in calls["pactl"]), calls

            # PulseAudio-only fallback: no config-driven sink after reload ->
            # pactl load-module is attempted once.
            state["visible"] = False
            drivers._linux_cable_configured = lambda: ""
            drivers._linux_reload_pipewire = lambda log=None: False
            calls["pactl"].clear()

            def fake_run2(cmd, timeout=20.0):
                calls["pactl"].append(list(cmd))
                if list(cmd[:3]) == ["pactl", "list", "short"]:
                    return 0, "1\tRDPSink\tx\n"
                if list(cmd[:3]) == ["pactl", "load-module", "module-null-sink"]:
                    state["visible"] = True
                    return 0, "42\n"
                return 0, ""

            drivers._run = fake_run2
            drivers.shutil.which = lambda name: "/usr/bin/" + name if name == "pactl" else None
            calls["reload"] = 0
            drivers._linux_reload_pipewire = lambda log=None: (calls.__setitem__("reload", calls["reload"] + 1) or False)
            drivers._linux_cable_probe = lambda: (state["visible"],
                                                  "pactl" if state["visible"] else "")
            res3 = drivers.install_linux_cable(log=lambda m: None)
            assert res3["ok"] is True, res3
            loads = [c for c in calls["pactl"] if c[:2] == ["pactl", "load-module"]]
            assert len(loads) == 1, calls["pactl"]
            assert loads[0][2:4] == ["module-null-sink", "sink_name=VirtualLive_Cable"], loads
        finally:
            drivers._run = orig_run
            drivers._linux_reload_pipewire = orig_reload
            drivers._linux_cable_probe = orig_probe
            drivers._linux_cable_configured = orig_cfg
            drivers.plat.IS_LINUX = orig_is_linux
            drivers.shutil.which = orig_which
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg
            import shutil as _sh
            _sh.rmtree(tmp, ignore_errors=True)
        return "config + reload once, no duplicate sink; pactl fallback only when needed"
    check("drivers.install_linux_cable reload + no duplicate sink (mocked)", t_install)

    def t_reload_pref():
        orig_run = drivers._run
        orig_which = drivers.shutil.which
        orig_popen = drivers.subprocess.Popen
        seen = []
        spawned = []

        def fake_run(cmd, timeout=20.0):
            seen.append(list(cmd))
            return (0, "") if cmd[:3] == ["systemctl", "--user", "restart"] else (0, "")

        def fake_popen(cmd, **kw):
            spawned.append(list(cmd))
            return object()

        try:
            drivers.shutil.which = lambda name: "/usr/bin/" + name if name == "systemctl" else None
            drivers._run = fake_run
            ok = drivers._linux_reload_pipewire(log=lambda m: None)
            assert ok is True
            assert seen == [["systemctl", "--user", "restart", "pipewire", "pipewire-pulse",
                             "wireplumber"]], seen
            assert spawned == [], spawned
            # systemctl absent -> stop daemons and relaunch them (no SIGHUP)
            seen.clear()
            drivers.shutil.which = lambda name: "/usr/bin/" + name if name in (
                "pipewire", "pipewire-pulse", "wireplumber") else None
            drivers._run = lambda cmd, timeout=20.0: (seen.append(list(cmd)) or (0, ""))
            drivers.subprocess.Popen = fake_popen
            ok = drivers._linux_reload_pipewire(log=lambda m: None)
            assert ok is True
            assert [c[0] for c in seen] == ["pkill", "pkill", "pkill"], seen
            for c in seen:
                assert c[1:] == ["-x", c[0]] or (c[0] == "pkill" and c[1] == "-x"), c
            assert [c[0] for c in spawned] == ["pipewire", "wireplumber", "pipewire-pulse"], spawned
            # systemctl fails -> same fallback
            seen.clear()
            spawned.clear()
            drivers.shutil.which = lambda name: "/usr/bin/" + name if name in (
                "systemctl", "pipewire", "pipewire-pulse", "wireplumber") else None
            drivers._run = lambda cmd, timeout=20.0: (seen.append(list(cmd)) or
                                                      (1 if cmd[0] == "systemctl" else 0, "fail"))
            ok = drivers._linux_reload_pipewire(log=lambda m: None)
            assert ok is True
            assert seen[0][0] == "systemctl", seen
            assert [c[0] for c in seen[1:]] == ["pkill", "pkill", "pkill"], seen
            assert [c[0] for c in spawned] == ["pipewire", "wireplumber", "pipewire-pulse"], spawned
        finally:
            drivers._run = orig_run
            drivers.shutil.which = orig_which
            drivers.subprocess.Popen = orig_popen
        return "systemctl restart preferred; fallback stops + relaunches daemons (no SIGHUP)"
    check("drivers._linux_reload_pipewire", t_reload_pref)

    # ---- 5. _start_client env construction (fake child) ------------------- #
    def t_start_client():
        try:
            import voice_tab
        except Exception as exc:  # noqa: BLE001
            return "skipped (voice_tab import unavailable: %r)" % (exc,)
        import subprocess as sp

        captured = {}

        class FakeProc:
            pass

        def fake_popen(cmd, **kw):
            captured["cmd"] = list(cmd)
            captured["env"] = dict(kw.get("env") or {})
            return FakeProc()

        obj = voice_tab.VoiceTab.__new__(voice_tab.VoiceTab)
        obj.q = queue.Queue()
        obj._log_file = io.StringIO()
        obj.control_path = os.path.join(tempfile.gettempdir(), "vl_control.json")
        obj.client_proc = None
        obj._job = {"mic": "USB Mic (PulseAudio)", "out": "VirtualLive_Cable",
                    "buf": "0.80", "sens": "низкая", "out_gain": 0.7,
                    "monitor": False, "mode": "auto"}
        obj._push_client_control = lambda s=None: None
        obj._rust_client_path = lambda: "/fake/rvc-client"
        orig_popen = sp.Popen
        saved_env = dict(os.environ)
        try:
            sp.Popen = fake_popen
            proc = obj._start_client("http://127.0.0.1:8767")
            assert isinstance(proc, FakeProc), proc
        finally:
            sp.Popen = orig_popen
            os.environ.clear()
            os.environ.update(saved_env)
        env = captured["env"]
        assert captured["cmd"] == ["/fake/rvc-client"], captured["cmd"]
        assert env["RVC_OUT_DEV"] == "pulse" or not du.IS_LINUX, env
        if sys.platform.startswith("linux"):
            assert env["RVC_IN_DEV"] == "pulse", env
            assert env["RVC_OUT_DEV"] == "pulse", env
            assert env["PULSE_SINK"] == "VirtualLive_Cable", env
            assert env["PULSE_SOURCE"] == "USB Mic (PulseAudio)", env
            assert env["RVC_URL"] == "http://127.0.0.1:8767", env
            return "Linux: RVC_IN/OUT_DEV=pulse, PULSE_SOURCE/SINK set"
        # Windows / macOS: original names are passed through untouched
        assert env["RVC_IN_DEV"] == "USB Mic (PulseAudio)", env
        assert env["RVC_OUT_DEV"] == "VirtualLive_Cable", env
        assert "PULSE_SINK" not in env and "PULSE_SOURCE" not in env, env
        return "non-Linux: device names untouched, no PULSE_* env"
    check("VoiceTab._start_client env construction (fake child)", t_start_client)

    # ---- 6. real Linux probe (informational, not a hard failure) --------- #
    def t_real_probe():
        if not drivers.plat.IS_LINUX:
            return "skipped on %s" % sys.platform
        st = drivers.virtual_cable_state()
        for key in ("installed", "output", "input", "configured", "visible", "status",
                    "via", "config"):
            assert key in st, st
        return "real probe: installed=%s status=%s via=%r config=%r" % (
            st["installed"], st["status"], st["via"], st["config"])
    check("drivers.virtual_cable_state real Linux probe (informational)", t_real_probe)

    failed = [r for r in RESULTS if not r[1]]
    print("\n== summary: %d passed, %d failed ==" % (len(RESULTS) - len(failed), len(failed)))
    for name, _ok, detail in failed:
        print("  FAILED: %s — %s" % (name, detail))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
