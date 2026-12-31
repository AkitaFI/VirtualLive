#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Attach the shared data assets (vl-base-models.zip, voice-demo.zip) to a release.

Big model/voice archives are version-independent and live outside git.  Every
release must contain them because the in-app Install tab downloads them from
the current release tag (`vl/catalog.py` -> RELEASE_TAG).  This script copies
them from a source release (default: v1.0.0) to the target release, skipping
assets that already exist on the target, and verifies SHA-256.

Usage:
    # attach missing data assets to the release of TAG (token from env)
    GITHUB_TOKEN=... python scripts/upload_data_assets.py --tag v1.1.0

    # use local archives instead of downloading from the source release
    VL_DATA_DIR=cache GITHUB_TOKEN=... python scripts/upload_data_assets.py --tag v1.1.0

Environment:
    GITHUB_TOKEN        required
    GITHUB_REPOSITORY   default AkitaFI/VirtualLive
    VL_DATA_DIR         optional directory containing the archives
    DATA_SOURCE_TAG     default v1.0.0 (release that hosts the canonical archives)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import urllib.parse
import urllib.request

DATA_ASSETS = {
    "vl-base-models.zip": {
        "size": 262389731,
        "sha256": "fd13cc547448bed90782969da0844d5644f0f95f1620744c34790c860111727f",
    },
    "voice-demo.zip": {
        "size": 127382500,
        "sha256": "11ab424d5488a449b27b46ad743ccbc10d7c950b1c675a3f8031923e25885188",
    },
}


def _api(path: str, token: str, method: str = "GET", payload: dict | None = None):
    headers = {"Authorization": "Bearer " + token, "User-Agent": "virtuallive-release",
               "Accept": "application/vnd.github+json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request("https://api.github.com" + path, data=data, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=90) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def _release(repo: str, tag: str, token: str, create: bool = False, version: str = "") -> dict:
    try:
        return _api("/repos/%s/releases/tags/%s" % (repo, tag), token)
    except urllib.error.HTTPError as e:
        if e.code != 404 or not create:
            raise
    rel = _api("/repos/%s/releases" % repo, token, method="POST",
               payload={"tag_name": tag, "name": "VirtualLive " + (version or tag.lstrip("v")),
                        "draft": False, "prerelease": False})
    print("created release", tag)
    return rel


def _hash(path: str) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
            n += len(b)
    return h.hexdigest(), n


def _download(url: str, dst: str, token: str) -> None:
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                               "User-Agent": "virtuallive-release"})
    with urllib.request.urlopen(req, timeout=600) as r, open(dst, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)


def _upload(repo: str, rel_id: int, name: str, path: str, token: str) -> dict:
    url = "https://uploads.github.com/repos/%s/releases/%d/assets?name=%s" % (
        repo, rel_id, urllib.parse.quote(name))
    size = os.path.getsize(path)
    headers = {"Authorization": "Bearer " + token, "User-Agent": "virtuallive-release",
               "Content-Type": "application/octet-stream", "Content-Length": str(size)}
    with open(path, "rb") as f:
        req = urllib.request.Request(url, data=f, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=1800) as r:
            return json.loads(r.read().decode("utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Ensure data assets exist on a release")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "AkitaFI/VirtualLive"))
    ap.add_argument("--tag", required=True, help="target release tag, e.g. v1.1.0")
    ap.add_argument("--version", default="", help="version string for release name (default: tag without v)")
    ap.add_argument("--source-tag", default=os.environ.get("DATA_SOURCE_TAG", "v1.0.0"))
    ap.add_argument("--data-dir", default=os.environ.get("VL_DATA_DIR", ""))
    ap.add_argument("--force", action="store_true", help="re-upload even if the asset exists")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("ERROR: GITHUB_TOKEN is required", file=sys.stderr)
        return 2
    version = a.version or a.tag.lstrip("v")
    try:
        tgt = _release(a.repo, a.tag, token, create=not a.dry_run, version=version)
    except urllib.error.HTTPError as e:
        if a.dry_run and e.code == 404:
            print("dry-run: release %s does not exist yet; assets would be created with it" % a.tag)
            return 0
        raise
    have = {x["name"]: x for x in tgt.get("assets", [])}
    src = None
    todo = []
    for name, want in DATA_ASSETS.items():
        cur = have.get(name)
        if cur and not a.force:
            ok = cur.get("size") == want["size"]
            print("present: %s (%d bytes) size_ok=%s" % (name, cur.get("size", 0), ok))
            continue
        todo.append(name)
    if not todo:
        print("all data assets already on", a.tag)
        return 0
    src = _release(a.repo, a.source_tag, token)
    src_assets = {x["name"]: x for x in src.get("assets", [])}
    rc = 0
    with tempfile.TemporaryDirectory(prefix="vl_data_") as tmp:
        for name in todo:
            want = DATA_ASSETS[name]
            local = os.path.join(a.data_dir, name) if a.data_dir else ""
            if local and os.path.isfile(local):
                path = local
            else:
                sa = src_assets.get(name)
                if not sa:
                    print("ERROR: %s not found in source release %s" % (name, a.source_tag), file=sys.stderr)
                    rc = 1
                    continue
                path = os.path.join(tmp, name)
                print("downloading %s from %s ..." % (name, a.source_tag))
                _download(sa["browser_download_url"], path, token)
            digest, size = _hash(path)
            if size != want["size"] or digest != want["sha256"]:
                print("ERROR: %s checksum mismatch (size=%d sha=%s)" % (name, size, digest), file=sys.stderr)
                rc = 1
                continue
            print("verified %s: %d bytes, sha256=%s" % (name, size, digest))
            if a.dry_run:
                print("dry-run: would upload", name)
                continue
            print("uploading %s to %s ..." % (name, a.tag))
            res = _upload(a.repo, tgt["id"], name, path, token)
            print("uploaded:", res.get("name"), res.get("size"), res.get("digest"))
    return rc


if __name__ == "__main__":
    import urllib.error  # noqa: F401  (used in _release)
    sys.exit(main())
