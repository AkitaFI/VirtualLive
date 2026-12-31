#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal stdlib MCP client for the VirtualLive MCP server (demo + reusable helper).

Starts ``mcp/virtuallive_mcp.py`` as a child process, speaks MCP over stdio
(newline-delimited JSON-RPC 2.0) and runs a short scenario:

    initialize -> tools/list -> list_voices -> voice_status
               -> speak "Привет, это VirtualLive" -> convert_audio (on the result)

Usage (from the VirtualLive root):

    runtime\\python\\python.exe mcp\\example_client.py
    runtime\\python\\python.exe mcp\\example_client.py --text "Hello, this is VirtualLive" --voice man_1 --play
    C:\\Python311\\python.exe mcp\\example_client.py --python runtime\\python\\python.exe

Notes:
    * Windows SAPI TTS needs a normal (Medium integrity) user session; a
      sandboxed / Low-integrity process cannot use SAPI voices.  The script
      reports that honestly and still exercises convert_audio.
    * All work is local; nothing is uploaded.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(HERE, "virtuallive_mcp.py")


class McpError(RuntimeError):
    pass


class McpClient:
    """Tiny newline-delimited JSON-RPC 2.0 client for a stdio MCP server."""

    def __init__(self, python=None, server=None, env=None, cwd=None, stderr=None, request_timeout=600.0):
        self.python = python or sys.executable
        self.server = server or SERVER
        self.cwd = cwd or ROOT
        self.request_timeout = float(request_timeout)
        child_env = dict(os.environ)
        if env:
            child_env.update(env)
        self.proc = subprocess.Popen(
            [self.python, self.server],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=stderr if stderr is not None else subprocess.DEVNULL,
            cwd=self.cwd, env=child_env,
            creationflags=(0x08000000 if os.name == "nt" else 0),  # CREATE_NO_WINDOW
        )
        self._next_id = 0
        self._pending = {}
        self._lock = threading.Lock()
        self._stderr_tail = ""
        self._reader = threading.Thread(target=self._read_loop, name="mcp-client-reader", daemon=True)
        self._reader.start()
        self.server_info = {}
        self.protocol = ""
        self.tools = []

    # ---- transport ----
    def _read_loop(self):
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
                        waiter = self._pending.pop(msg["id"], None)
                    if waiter is not None:
                        waiter(msg)
        except Exception:
            pass

    def _write(self, obj):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=None):
        self._next_id += 1
        rid = self._next_id
        done = threading.Event()
        box = {}

        def waiter(msg):
            box["msg"] = msg
            done.set()

        with self._lock:
            self._pending[rid] = waiter
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        if not done.wait(timeout if timeout is not None else self.request_timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise McpError("timeout waiting for %s (id=%d)" % (method, rid))
        msg = box["msg"]
        if "error" in msg:
            err = msg["error"]
            raise McpError("%s failed: [%s] %s" % (method, err.get("code"), err.get("message")))
        return msg.get("result")

    def notify(self, method, params=None):
        self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # ---- MCP helpers ----
    def initialize(self, protocol="2025-03-26", client_name="virtuallive-example-client", client_version="1.1.1"):
        res = self.request("initialize", {
            "protocolVersion": protocol,
            "capabilities": {},
            "clientInfo": {"name": client_name, "version": client_version},
        })
        self.server_info = res.get("serverInfo", {})
        self.protocol = res.get("protocolVersion", "")
        self.capabilities = res.get("capabilities", {})
        self.notify("notifications/initialized")
        return res

    def list_tools(self):
        res = self.request("tools/list")
        self.tools = res.get("tools", [])
        return self.tools

    def call_tool(self, name, arguments=None, timeout=None):
        res = self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        data = None
        if len(texts) >= 2:
            try:
                data = json.loads(texts[1])
            except Exception:
                data = None
        return {"isError": bool(res.get("isError")), "texts": texts, "summary": texts[0] if texts else "", "data": data, "raw": res}

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def _print_result(label, res):
    print("[%s] %s" % ("ERROR" if res["isError"] else "ok", label))
    print("   " + (res["summary"] or "").replace("\n", "\n   "))
    return res


def main(argv=None) -> int:
    # Russian summaries + JSON are UTF-8; make the console cope with them (cp1251 otherwise).
    for stream, errors in ((sys.stdout, "replace"), (sys.stderr, "replace")):
        try:
            stream.reconfigure(encoding="utf-8", errors=errors)
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Example VirtualLive MCP client (stdlib only)")
    ap.add_argument("--python", default=sys.executable, help="Python interpreter used to run the MCP server (default: this interpreter)")
    ap.add_argument("--voice", default="", help="Voice id (default: server's default voice)")
    ap.add_argument("--text", default="Привет, это VirtualLive", help="Text to speak")
    ap.add_argument("--play", action="store_true", help="Play the result on the default output device")
    ap.add_argument("--format", default="wav", choices=["wav", "mp3"])
    ap.add_argument("--out-dir", default="", help="Directory for outputs (default: server's cache/mcp)")
    ap.add_argument("--protocol", default="2025-03-26", help="MCP protocol version to request")
    ap.add_argument("--timeout", type=float, default=600.0, help="Per-request timeout, seconds")
    args = ap.parse_args(argv)

    env = {}
    if args.out_dir:
        env["VL_MCP_OUT_DIR"] = os.path.abspath(args.out_dir)
    client = McpClient(python=args.python, env=env, request_timeout=args.timeout)
    try:
        init = client.initialize(protocol=args.protocol)
        print("server: %s %s | protocol %s" % (
            client.server_info.get("name", "?"), client.server_info.get("version", "?"), init.get("protocolVersion", "?")))
        tools = client.list_tools()
        print("tools: " + ", ".join(t["name"] for t in tools))
        _print_result("list_voices", client.call_tool("list_voices"))
        st = _print_result("voice_status", client.call_tool("voice_status", timeout=180))
        if st["isError"]:
            return 2
        speak_args = {"text": args.text, "format": args.format, "play": bool(args.play)}
        if args.voice:
            speak_args["voice"] = args.voice
        spoke = _print_result("speak", client.call_tool("speak", speak_args, timeout=args.timeout))
        if spoke["isError"]:
            print("\nNOTE: speak failed (usually Windows SAPI under a Low-integrity/sandboxed process). "
                  "Run from a normal user session, or use convert_audio on an existing file.")
            return 3
        out = (spoke["data"] or {}).get("output", "")
        print("output file: %s" % out)
        if out:
            conv = _print_result("convert_audio", client.call_tool(
                "convert_audio", {"input": out, "format": "wav"}, timeout=args.timeout))
            if conv["isError"]:
                return 4
            print("converted file: %s" % (conv["data"] or {}).get("output", ""))
        print("\nEXAMPLE CLIENT: OK")
        return 0
    except McpError as exc:
        print("EXAMPLE CLIENT: FAILED: %s" % exc, file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
