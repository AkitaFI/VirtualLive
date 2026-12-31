#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cut a new VirtualLive release: bump version everywhere, commit, tag and push.

Run from the repository root AFTER adding the new `## [X.Y.Z] — YYYY-MM-DD`
section to CHANGELOG.md (write the user-facing "what's new" there first).

    python scripts/cut_release.py --version 1.1.1
    python scripts/cut_release.py --version 1.1.1 --commit --tag --push
    python scripts/cut_release.py --version 1.1.1 --commit --tag --push --dry-run

What it updates (the previous version is detected from vl/paths.py):
  * vl/paths.py            APP_VERSION
  * vl/catalog.py          RELEASE_TAG (data assets are attached to every release)
  * packaging/windows/VirtualLive.iss  MyAppVersion, VersionInfoVersion
  * packaging/windows/install_info_ru.txt
  * packaging/linux/build.sh, packaging/macos/build.sh  default --version
  * mcp/virtuallive_mcp.py SERVER_VERSION; mcp README / smoke / example versions
  * README_RU.md, README.md  release tag link + asset names
  * CONTRIBUTING.md, THIRD_PARTY.md, docs/DEV_SPEC.md  version examples
  * CHANGELOG.md            [Unreleased] -> stays empty; adds link ref for the new tag

Pushing the tag `vX.Y.Z` starts .github/workflows/release.yml: it builds the
Windows installer, Linux packages and macOS bundles, uploads them to a NEW
GitHub Release, writes the release notes from CHANGELOG.md and attaches the
shared data assets (vl-base-models.zip, voice-demo.zip) automatically.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def _p(*parts: str) -> str:
    return os.path.join(REPO, *parts)


def read(rel: str) -> str:
    with open(_p(rel), "r", encoding="utf-8") as f:
        return f.read()


def write(rel: str, text: str) -> None:
    with open(_p(rel), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def current_version() -> str:
    m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', read("vl/paths.py"))
    if not m:
        raise SystemExit("cannot detect current version in vl/paths.py")
    return m.group(1)


def sub_file(rel: str, patterns: list[tuple[str, str]], count: int = 0) -> bool:
    """Apply regex substitutions to a file; return True if it changed."""
    text = read(rel)
    orig = text
    for pat, repl in patterns:
        text = re.sub(pat, repl, text, count=count)
    if text != orig:
        write(rel, text)
        return True
    return False


def bump(version: str) -> list[str]:
    old = current_version()
    if old == version:
        raise SystemExit("version is already %s" % version)
    if not re.match(r"^\d+\.\d+\.\d+$", version):
        raise SystemExit("version must be X.Y.Z, got %r" % version)
    changelog = read("CHANGELOG.md")
    if ("## [%s]" % version) not in changelog:
        raise SystemExit("CHANGELOG.md has no '## [%s]' section - write release notes first" % version)
    if ("## [%s]" % old) not in changelog:
        raise SystemExit("CHANGELOG.md has no '## [%s]' section for the current version" % old)
    changed: list[str] = []

    def ch(rel: str, patterns: list[tuple[str, str]]) -> None:
        if sub_file(rel, patterns):
            changed.append(rel)

    v0 = re.escape(old)
    v1 = version
    ch("vl/paths.py", [(r'(APP_VERSION\s*=\s*")%s(")' % v0, r"\g<1>%s\g<2>" % v1)])
    ch("vl/catalog.py", [(r'(RELEASE_TAG\s*=\s*")v%s(")' % v0, r"\g<1>v%s\g<2>" % v1)])
    ch("packaging/windows/VirtualLive.iss", [
        (r'(#define MyAppVersion ")v?%s(")' % v0, r"\g<1>%s\g<2>" % v1),
        (r"(VersionInfoVersion=)%s\.0" % v0, r"\g<1>%s.0" % v1),
    ])
    ch("packaging/windows/install_info_ru.txt", [(r"VirtualLive %s" % v0, "VirtualLive %s" % v1)])
    ch("packaging/linux/build.sh", [(r'(VERSION=")%s(")' % v0, r"\g<1>%s\g<2>" % v1)])
    ch("packaging/macos/build.sh", [(r'(VERSION=")%s(")' % v0, r"\g<1>%s\g<2>" % v1)])
    ch("mcp/virtuallive_mcp.py", [(r'(SERVER_VERSION\s*=\s*")%s(")' % v0, r"\g<1>%s\g<2>" % v1)])
    ch("mcp/smoke_mcp.py", [
        (r"serverInfo \{name: virtuallive, version: %s\}" % v0, "serverInfo {name: virtuallive, version: %s}" % v1),
        (r'info\.get\("version"\) == "%s"' % v0, 'info.get("version") == "%s"' % v1),
    ])
    ch("mcp/README.md", [(r'"version": "%s"' % v0, '"version": "%s"' % v1)])
    ch("mcp/example_client.py", [(r'client_version="%s"' % v0, 'client_version="%s"' % v1)])
    # Docs: every mention of the previous release tag / asset names refers to the
    # newest release, so replace globally there (CHANGELOG is excluded on purpose).
    for rel_doc in ("README_RU.md", "README.md", "CONTRIBUTING.md", "THIRD_PARTY.md",
                    os.path.join("docs", "DEV_SPEC.md")):
        text = read(rel_doc)
        new = text.replace("v" + old, "v" + v1).replace(old, v1)
        # the "Releases:" line should always point at the latest release page
        new = new.replace("https://github.com/AkitaFI/VirtualLive/releases/tag/v%s" % v1,
                          "https://github.com/AkitaFI/VirtualLive/releases/latest")
        if new != text:
            write(rel_doc, new)
            changed.append(rel_doc)
    # CHANGELOG: keep history, ensure link reference for the new tag.
    cl = read("CHANGELOG.md")
    if ("[%s]:" % v1) not in cl:
        cl = cl.rstrip() + "\n[%s]: https://github.com/AkitaFI/VirtualLive/releases/tag/v%s\n" % (v1, v1)
        write("CHANGELOG.md", cl)
        changed.append("CHANGELOG.md")
    return changed


def git(*args: str) -> int:
    r = subprocess.run(["git", "-C", REPO, *args])
    return r.returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Bump VirtualLive version / cut a release")
    ap.add_argument("--version", required=True, help="new version, e.g. 1.1.0")
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--tag", action="store_true")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    changed = bump(a.version)
    print("updated %d files:" % len(changed))
    for f in changed:
        print("  ", f)
    if not a.commit:
        print("not committed (pass --commit --tag --push to finish the release)")
        return 0
    if a.dry_run:
        print("dry-run: skipping git commit/tag/push")
        return 0
    rc = git("add", "-A")
    rc = rc or git("commit", "-m", "Release v%s" % a.version)
    if rc:
        print("ERROR: git commit failed", file=sys.stderr)
        return rc
    if a.tag:
        rc = git("tag", "-a", "v" + a.version, "-m", "VirtualLive " + a.version)
        if rc:
            print("ERROR: git tag failed", file=sys.stderr)
            return rc
    if a.push:
        rc = git("push", "origin", "HEAD")
        if not rc and a.tag:
            rc = git("push", "origin", "v" + a.version)
        if rc:
            print("ERROR: git push failed", file=sys.stderr)
            return rc
        print("pushed v%s - CI will build and publish the release" % a.version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
