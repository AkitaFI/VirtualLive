# -*- coding: utf-8 -*-
"""Google OAuth scope policy for VirtualLive (Colab-only).

VirtualLive only needs Google Colab.  Its own sign-in helper
(``voice/tools/login_helper.py``) therefore requests this reduced list:

* ``openid`` — standard OpenID Connect sign-in (identity only, no Google data);
* ``https://www.googleapis.com/auth/userinfo.email`` — the Colab session
  backend requires the account e-mail (without it ``colab new/exec/ssh`` get
  HTTP 401) and we show the signed-in address in the UI;
* ``https://www.googleapis.com/auth/colaboratory`` — Colab sessions, exec and
  the SSH/proxy tunnel.

Deliberately **not** requested:

* ``.../auth/drive.file`` — Google Drive is never used by VirtualLive (no
  ``drive.mount``/Drive API calls anywhere); colab-cli's own ``drivemount``
  automation is not used;
* ``.../auth/userinfo.profile`` — colab-cli never reads the profile;
* ``.../auth/cloud-platform`` — only needed for gcloud / VM-side GCP
  credentials (``colab auth``), which VirtualLive does not use.  All commands
  VirtualLive calls (new/status/exec/sessions/ssh/stop/whoami) were verified
  with a token without it.

This module is pure (no Tk, no keyring, no network) so it can be imported by
the UI, the login helper and headless tests alike.
"""
from __future__ import annotations

SCOPE_OPENID = "openid"
SCOPE_EMAIL = "https://www.googleapis.com/auth/userinfo.email"
SCOPE_PROFILE = "https://www.googleapis.com/auth/userinfo.profile"
SCOPE_CLOUD_PLATFORM = "https://www.googleapis.com/auth/cloud-platform"
SCOPE_COLABORATORY = "https://www.googleapis.com/auth/colaboratory"
SCOPE_DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
SCOPE_DRIVE = "https://www.googleapis.com/auth/drive"
SCOPE_DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"
SCOPE_DRIVE_METADATA = "https://www.googleapis.com/auth/drive.metadata.readonly"
SCOPE_DRIVE_APPDATA = "https://www.googleapis.com/auth/drive.appdata"

#: Scope list requested by VirtualLive's login helper and expected in a fresh
#: token.  Mirrored as ``login_helper.COLAB_SCOPES`` and returned by
#: ``login_helper.requested_scopes()`` (the smoke test asserts all three agree).
COLAB_SCOPES: list[str] = [SCOPE_OPENID, SCOPE_EMAIL, SCOPE_COLABORATORY]

#: Scopes that must be present for Colab sessions/exec/SSH to work.
REQUIRED_SCOPES: list[str] = [SCOPE_EMAIL, SCOPE_COLABORATORY]

#: Every Google Drive scope we know about (any of them means Drive access).
DRIVE_SCOPES: set[str] = {
    SCOPE_DRIVE_FILE,
    SCOPE_DRIVE,
    SCOPE_DRIVE_READONLY,
    SCOPE_DRIVE_METADATA,
    SCOPE_DRIVE_APPDATA,
    "https://www.googleapis.com/auth/drive.metadata",
    "https://www.googleapis.com/auth/drive.photos.readonly",
}

#: Full names for short aliases Google sometimes returns in ``scope``.
_ALIASES = {
    "email": SCOPE_EMAIL,
    "profile": SCOPE_PROFILE,
}

#: Known non-Colab scopes shown separately in the UI warning.
LEGACY_SCOPES: list[str] = [SCOPE_PROFILE, SCOPE_CLOUD_PLATFORM] + sorted(DRIVE_SCOPES)


def requested_scopes() -> list[str]:
    """Exact list of scopes VirtualLive asks Google for (copy)."""
    return list(COLAB_SCOPES)


def normalize_scopes(scopes) -> list[str]:
    """Return a deduplicated ordered list of canonical scope URLs.

    Accepts a space-separated string, an iterable of strings, or ``None``;
    maps Google's short aliases (``email`` -> userinfo.email) and drops empty
    entries.  Never raises.
    """
    if not scopes:
        return []
    if isinstance(scopes, str):
        items = scopes.split()
    else:
        try:
            items = []
            for s in scopes:
                if isinstance(s, str):
                    items.extend(s.split())
        except TypeError:
            items = []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = _ALIASES.get(raw, raw)
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def missing_required(scopes) -> list[str]:
    """Required Colab scopes that are absent from *scopes*."""
    have = set(normalize_scopes(scopes))
    return [s for s in REQUIRED_SCOPES if s not in have]


def has_colab_access(scopes) -> bool:
    """True when the token has the Colab scope (needed for all Colab calls)."""
    return SCOPE_COLABORATORY in set(normalize_scopes(scopes))


_DRIVE_PREFIX = "https://www.googleapis.com/auth/drive"


def is_drive_scope(scope: str) -> bool:
    """True for any Google Drive scope URL (``drive``, ``drive.file``, ...).

    Unknown future Drive scopes (``drive.apps.readonly`` and the like) are
    detected by prefix as well, so ``has_drive_access`` never under-reports.
    """
    s = str(scope or "").strip()
    return s in DRIVE_SCOPES or s == _DRIVE_PREFIX or s.startswith(_DRIVE_PREFIX + ".")


def has_drive_access(scopes) -> bool:
    """True when any Google Drive scope is granted (old tokens had drive.file)."""
    return any(is_drive_scope(s) for s in normalize_scopes(scopes))


def extra_scopes(scopes) -> list[str]:
    """Granted scopes outside the reduced Colab-only list (e.g. legacy grants)."""
    allowed = set(COLAB_SCOPES)
    return [s for s in normalize_scopes(scopes) if s not in allowed]


def is_colab_only(scopes) -> bool:
    """True when the token has every required scope and no extra permissions."""
    norm = normalize_scopes(scopes)
    if not norm or missing_required(norm) or extra_scopes(norm):
        return False
    return has_colab_access(norm)


def short_name(scope: str) -> str:
    """UI-friendly short name for one scope (``openid``, ``userinfo.email``,
    ``colaboratory``, ``drive.file``).  Unknown strings pass through."""
    s = _ALIASES.get(str(scope or "").strip(), str(scope or "").strip())
    marker = "/auth/"
    if marker in s:
        return s.split(marker, 1)[1] or s
    return s


def describe(scopes) -> list[str]:
    """Short, UI-friendly tokens for each granted scope.

    ``colab`` | ``email`` | ``openid`` | ``profile`` | ``cloud`` | ``drive`` |
    ``other:<scope>``.  The caller localises these tokens.
    """
    out: list[str] = []
    for s in normalize_scopes(scopes):
        if s == SCOPE_COLABORATORY:
            out.append("colab")
        elif s == SCOPE_EMAIL:
            out.append("email")
        elif s == SCOPE_OPENID:
            out.append("openid")
        elif s == SCOPE_PROFILE:
            out.append("profile")
        elif s == SCOPE_CLOUD_PLATFORM:
            out.append("cloud")
        elif is_drive_scope(s):
            out.append("drive")
        else:
            out.append("other:" + s)
    return out


def legacy_scopes(scopes) -> list[str]:
    """Extra scopes that are known non-Colab permissions (profile/cloud/drive)."""
    extra = extra_scopes(scopes)
    return [s for s in extra if s in LEGACY_SCOPES or is_drive_scope(s)]


__all__ = [
    "SCOPE_OPENID", "SCOPE_EMAIL", "SCOPE_PROFILE", "SCOPE_CLOUD_PLATFORM",
    "SCOPE_COLABORATORY", "SCOPE_DRIVE_FILE", "SCOPE_DRIVE", "SCOPE_DRIVE_READONLY",
    "SCOPE_DRIVE_METADATA", "SCOPE_DRIVE_APPDATA", "COLAB_SCOPES", "REQUIRED_SCOPES",
    "DRIVE_SCOPES", "LEGACY_SCOPES", "requested_scopes", "normalize_scopes",
    "missing_required", "has_colab_access", "is_drive_scope", "has_drive_access",
    "extra_scopes", "is_colab_only", "short_name", "describe", "legacy_scopes",
]
