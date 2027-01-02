# Contributing to VirtualLive

Thanks for your interest! VirtualLive is an **AGPL-3.0** project (it includes
vendored Deep-Live-Cam 2.2 code under `faceswap/dlc/`; older releases up to
v1.1.1 were GPL-3.0; from v1.2.0 the combined work is AGPL-3.0 — see
[NOTICE.md](NOTICE.md)): voice conversion (RVC v2),
face swap (InsightFace + Deep-Live-Cam pipeline), a shared Colab T4 runtime,
installers for Windows/macOS/Linux and a unified UI.

## Ground rules

- **Be lawful and respectful.** Do not contribute code or assets whose purpose
  is impersonation, fraud, harassment or non-consensual use of someone's
  voice/face. Do not add real people's photos, voices, accounts, tokens,
  emails or personal paths.
- **No secrets or private data in git.** See [SECURITY.md](SECURITY.md) and
  `.gitignore`. Never commit `voice/accounts/`, `voice/voices/*`,
  `faceswap/models/`, `faceswap/samples/`, `faceswap/outputs/`,
  `faceswap/dlc_bundle.zip`, `cloud-pack/`, `runtime/`, `cache/`, `logs/`,
  archives or personal data.
- **Licensing.** By contributing you agree that your contribution is licensed
  under **AGPL-3.0** (the project license; your contribution may also be
  distributed under GPL-3.0 for the older GPL releases). Do not add code or
  assets that are incompatible with AGPL-3.0 (e.g. proprietary or
  non-commercial-only code, GPL-2.0-only code without compatibility review,
  or any code whose license forbids AGPL redistribution). For new third-party
  components or models, update [THIRD_PARTY.md](THIRD_PARTY.md) and record
  origin, license and attribution.
- **Vendored Deep-Live-Cam (`faceswap/dlc/`).** Treat it as upstream code:
  keep `faceswap/dlc/LICENSE` and upstream copyright/attribution intact, record
  the upstream commit, and list every local change in
  `faceswap/dlc/README.md` (AGPL-3.0 §5 requires marking modified files).
  Prefer minimal, documented patches so upstream fixes can be backported.
  Do **not** reimplement or copy additional upstream DLC files (UI, CLI,
  models, tests) without updating the licensing/docs and consulting
  maintainers. Independent implementations of similar algorithms remain
  welcome in VirtualLive's own files (e.g. `faceswap/dlc_look.py` legacy mask
  modes) as long as they are authored from scratch, not copied from AGPL code.
- **Language.** The UI is Russian-first; docs exist in Russian
  (`README_RU.md`) and English (`README.md`). Code comments/docstrings may be
  Russian or English. Keep user-facing strings consistent with the existing
  style.

## Development setup

Requirements: Python 3.11 with the dependencies from
`packaging/requirements/*.txt`, Rust (for `voice/rvc-client-rs`), and — for
packaging — Inno Setup 6 (Windows), `dpkg-deb` (Linux) or Xcode tools +
`hdiutil` (macOS).

Fastest path (Windows, no system Python setup):

```powershell
pwsh -File packaging\windows\stage-runtime.ps1   # creates .\runtime with Python 3.11 + deps + rvc-client
.\runtime\python\python.exe app.py               # run from source against the bundled runtime
```

Linux/macOS:

```bash
sudo apt-get install -y build-essential pkg-config libasound2-dev libssl-dev \
  libportaudio2 libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 libxcb1 \
  libxkbcommon0 libdbus-1-3 libegl1 libfontconfig1 libfreetype6 dpkg-dev fakeroot
bash packaging/stage-runtime-unix.sh
runtime/python/bin/python3 app.py
```

For a small dev-only environment you can instead `pip install -r
packaging/requirements/base.txt -r packaging/requirements/win.txt` (or
`linux.txt` / `mac.txt`), then `--ignore-requires-python -r colab.txt`, then
`--no-deps insightface==2.2`; on Windows uninstall plain `onnxruntime` and
install `onnxruntime-directml`. See `packaging/requirements/README.md`.

The architecture and module contracts are in [docs/DEV_SPEC.md](docs/DEV_SPEC.md)
(Russian). Key points:

- Application root = the folder containing `app.py`; all user data (voices,
  accounts, models, cache, logs) lives under it; override with `VL_ROOT`.
- Tabs are embeddable frames: `VoiceTab(master)` / `FaceSwapTab(master)` /
  `InstallTab(master)` with `shutdown()`; the shell owns the window.
- Engines (`voice/rvc_onnx.py`, `voice/colab_runtime.py`,
  `faceswap/engine.py`, …) must work both inside the app and standalone on
  Colab, so they read the same env vars and do not import `vl.*`.
- `vl/catalog.py` is the single source of download URLs/sizes/hashes.

## Tests and smoke checks

Before opening a PR, run what is relevant to your change (all from the repo
root, with the bundled runtime or a dev venv):

```bash
# shell + Install tab (headless-friendly; needs a display on Windows)
<python> vl/smoke_shell.py

# updates + account management UI
<python> -m vl.smoke_updater

# voice switch / settings / watchdog / lifecycle (headless + real local server)
<python> voice/tools/smoke_voice_switch.py

# account revoke/remove backend (temp VL_ACCOUNTS_DIR only)
<python> voice/tools/smoke_accounts_admin.py

# byte-compile everything
<python> -m compileall -q app.py vl voice faceswap

# voice tab + watchdog logic (no Colab needed)
<python> -m voice.tools.smoke_voice_tab

# face swap: pure-blending / DLC-look smoke (needs faceswap models for full runs)
cd faceswap && <python> tools/smoke_dlc_parity.py
cd faceswap && <python> tools/smoke_webcam_fake.py
```

Packaging changes should be verified with:

```powershell
pwsh -File packaging\windows\stage-runtime.ps1 -SkipRvcClient    # if runtime already staged
pwsh -File packaging\windows\build.ps1 -Clean                     # Windows installer
bash packaging/linux/build.sh --version 1.3.1 --outdir dist       # Linux
bash packaging/macos/build.sh --version 1.3.1 --outdir dist       # macOS
```

If your change touches requirements, re-verify at least the import self-check
from the build scripts and update `packaging/requirements/README.md`.

## Pull requests

- Keep PRs focused; describe **what**, **why** and **how you tested** it
  (exact commands + results). Screenshots are welcome for UI changes.
- Do not commit build artifacts (`dist/`, `runtime/`, installers, archives),
  logs, models, voices or accounts.
- Do not bump the version or edit `CHANGELOG.md` release sections without
  maintainer agreement; add an "Unreleased" note instead.
- Update docs when behaviour changes: `README_RU.md`, `README.md`,
  `THIRD_PARTY.md` (new component/model/license), `SECURITY.md` (privacy
  changes).
- CI (`Release` workflow) is triggered by tags and manual dispatch; normal PRs
  are not built automatically. A maintainer will run the packaging checks
  before a release.

## Reporting bugs / feature requests

Open a GitHub issue using the templates in `.github/ISSUE_TEMPLATE/`
(`bug_report.yml`, `feature_request.yml` — both English/Russian): OS + version,
what you did, what you expected, what happened, and relevant logs (`logs/`,
`voice/logs/launcher.log`, `faceswap/logs/`, installer log
`%TEMP%\Setup Log*.txt`). **Never paste tokens, `voice/accounts/**`, keyring
files, e-mails or personal media into an issue** — redact them first. For
security issues use private reporting — see [SECURITY.md](SECURITY.md); the
issue chooser (`.github/ISSUE_TEMPLATE/config.yml`) links to GitHub Security
Advisories and does not offer a public security template.

Pull requests: describe **what**, **why** and **how you tested** it using
`.github/PULL_REQUEST_TEMPLATE.md`; no secrets or personal data in the diff;
keep AGPL-3.0 notices intact; update docs (README/README_RU, PRIVACY, SECURITY,
THIRD_PARTY, this file or `docs/DEV_SPEC.md`) when behaviour, settings, Google
permissions, updates or account management change.

## Code of conduct

Be kind and constructive. Harassment, discrimination, doxxing, or sharing
non-consensual voice/face material is not tolerated. Maintainers may remove
content or block contributors who violate this.

## Cutting a release

Every version gets its own GitHub Release with prebuilt installers for Windows,
Linux and macOS, plus the shared data assets.  The flow is automated:

1. Add a `## [X.Y.Z] — YYYY-MM-DD` section to [CHANGELOG.md](CHANGELOG.md) —
   this text becomes the release notes (generated by
   `scripts/release_notes.py`).
2. Run the version bump and publish:

   ```bash
   python scripts/cut_release.py --version X.Y.Z --commit --tag --push
   ```

   (`scripts/cut_release.py` updates `vl/paths.py`, `vl/catalog.py`, the Inno
   Setup script, platform build scripts, MCP version and docs, commits, creates
   the annotated tag `vX.Y.Z` and pushes it.)
3. Pushing the tag starts `.github/workflows/release.yml`: it builds the
   Windows installer, Linux `.tar.gz`/`.deb`, macOS `.dmg`/`.zip` (arm64 + x64),
   publishes them to a **new** GitHub Release, merges `SHA256SUMS.txt`, writes
   the release notes from the changelog and attaches `vl-base-models.zip` and
   `voice-demo.zip` from the previous release.
4. Verify the release page: all platform assets present, `SHA256SUMS.txt`
   matches, release notes rendered.

Manual run (`Actions → Release → Run workflow`) builds from `main` using
`APP_VERSION`; it does not create the git tag.  Never delete or overwrite
existing release assets: `vl-base-models.zip` and `voice-demo.zip` are
version-independent and reused by every release.
