# -*- coding: utf-8 -*-
"""Pure (Tk-free) recovery/backoff decisions for the voice watchdog.

The Colab T4 runtime can die from inactivity (~10–30 min) or just drop; the
voice tab must recover on its own without the user clicking anything.  These
small functions hold the state-transition logic so it can be unit-tested
without a real Colab account, a Tk window or a network.

Used by voice_tab.VoiceTab._watch_cloud / _run.
"""
from __future__ import annotations

# Decisions returned by ``watchdog_decide``:
DEC_OK = "ok"                 # server + tunnel healthy
DEC_WAIT = "wait"             # one bad probe, retry next tick
DEC_FAILOVER = "failover"     # server/tunnel is gone -> new T4 / another account
DEC_CLIENT_DEAD = "client_dead"  # client process exited (handled by _wait_client)
DEC_STOP = "stop"             # user stopped / shutting down -> never reconnect

# Decisions returned by ``client_restart_decide``:
RESTART = "restart"
FAIL = "fail"
STOP = "stop"


def watchdog_decide(health_ok: bool, tunnel_ok: bool, client_alive: bool,
                    fails: int, stopped: bool, fail_threshold: int = 2) -> str:
    """One watchdog tick.

    ``fails`` is the number of consecutive unhealthy probes *before* this one.
    A stopped voice (user pressed Stop / window closed) must never reconnect:
    ``stopped`` wins over everything.  A dead client is left to the caller's
    client-restart logic (the watchdog just reports it).  A single failed probe
    is tolerated (WAIT) so a transient network hiccup does not kill a working
    T4; ``fail_threshold`` consecutive failures mean the runtime/tunnel is
    really gone (FAILOVER).
    """
    if stopped:
        return DEC_STOP
    if not client_alive:
        return DEC_CLIENT_DEAD
    if health_ok and tunnel_ok:
        return DEC_OK
    if int(fails) + 1 >= max(1, int(fail_threshold)):
        return DEC_FAILOVER
    return DEC_WAIT


def client_restart_decide(ran_seconds: float, restarts: int, stopped: bool,
                          max_restarts: int = 8, min_uptime: float = 20.0) -> str:
    """What to do when the streaming client process exited unexpectedly.

    A client that ran for a healthy while resets the restart counter (so a
    long-running voice that loses its client hours later is restarted again).
    Too many quick restarts in a row -> FAIL (do not spin forever); a user stop
    -> STOP.
    """
    if stopped:
        return STOP
    if float(ran_seconds) >= float(min_uptime):
        return RESTART
    if int(restarts) < int(max_restarts):
        return RESTART
    return FAIL


def backoff_delay(round_index: int, base: float = 4.0, cap: float = 45.0) -> float:
    """Exponential backoff: base, 2*base, 4*base, ... capped at ``cap`` seconds."""
    try:
        i = max(0, int(round_index))
    except Exception:  # noqa: BLE001
        i = 0
    return float(min(float(cap), float(base) * (2 ** min(i, 5))))


def cloud_retry_decide(stage: str, cloud_attempts: int, auto_mode: bool,
                       local_available: bool, stopped: bool,
                       max_transport_retries: int = 2, max_cloud_rounds: int = 3) -> str:
    """Decide what to do after a failed Colab bring-up.

    Returns one of:
      ``"stop"``          user stopped -> abort;
      ``"retry_cloud"``   retry the same bring-up (transport stage or capacity);
      ``"fallback_local"`` auto mode with a local GPU available -> local server;
      ``"fail"``          give up (cloud-only mode, or retries exhausted).
    """
    if stopped:
        return "stop"
    stage = (stage or "").strip()
    transport_fail = bool(stage) and stage not in ("t4",)
    if transport_fail and int(cloud_attempts) < int(max_transport_retries):
        return "retry_cloud"
    if int(cloud_attempts) < int(max_cloud_rounds) and not stage:
        # capacity/503 on every account: try again after a pause, then fall back
        return "retry_cloud"
    if auto_mode and local_available:
        return "fallback_local"
    return "fail"
