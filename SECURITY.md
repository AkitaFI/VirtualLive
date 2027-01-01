# Security policy

## Reporting a vulnerability

Please **do not** open a public issue for security problems.
Report privately to the maintainers via GitHub Security Advisories
(**Security → Report a vulnerability** on
<https://github.com/AkitaFI/VirtualLive>) or by e-mail to the maintainers
listed on the repository profile.

Include: affected version/commit, OS, steps to reproduce, and impact. We aim
to acknowledge within 72 hours and to release a fix or mitigation as soon as
practical. Please give us a reasonable window before public disclosure.

## Bugs, accounts and your responsibility

- **Non-security bugs** (crashes, hangs, timeouts, install/download failures,
  UI problems) go to **GitHub Issues** using the templates in
  `.github/ISSUE_TEMPLATE/` (`bug_report.yml`, `feature_request.yml`). Never
  paste tokens, `voice/accounts/**`, keyring files, e-mails or personal media
  into a public issue — redact them first.
- **Security vulnerabilities** go here, privately, as described above — never
  as a public issue.
- VirtualLive is open source and collects no telemetry. **You are responsible
  for your own Google accounts and for how you use the app**: keep your tokens
  private, revoke or remove accounts you no longer need, and follow Google's
  terms and local law. See README.md → "License, open source, data and
  responsibility" and [PRIVACY.md](PRIVACY.md).

## What is in scope

- VirtualLive application code (`app.py`, `vl/`, `voice/`, `faceswap/`),
  packaging scripts, installers and CI workflows.
- The **vendored Deep-Live-Cam modules** in `faceswap/dlc/` **as integrated
  and modified by VirtualLive** (package rename, model paths,
  `dlc_bridge.py`, engine/webcam/service wiring). We will fix or mitigate
  integration-level issues and backport relevant upstream fixes where
  practical; please also report confirmed upstream bugs to
  <https://github.com/hacksider/Deep-Live-Cam> (AGPL-3.0 project).
- The bundled runtime layout and the launcher (`packaging/launcher-rs`).
- Secrets or personal data accidentally committed to the repository.

Out of scope: vulnerabilities in third-party drivers/models/Python packages
(report them upstream), Google Colab/Google OAuth, the unmodified upstream
Deep-Live-Cam project itself, and issues that require an already-compromised
machine or a malicious local administrator.

## Vendored third-party code (Deep-Live-Cam, AGPL-3.0)

- `faceswap/dlc/` is **vendored upstream code**, not code maintained by this
  project: Deep-Live-Cam 2.2, commit
  `70f36094eed3e32117eefe770290be22a226e3c6`, AGPL-3.0, modified for
  VirtualLive. Upstream license: `faceswap/dlc/LICENSE`; modifications:
  `faceswap/dlc/README.md`.
- **Security fixes from upstream may need to be backported manually.** We track
  Deep-Live-Cam releases/security-relevant commits and re-vendor or patch the
  affected modules when needed, but there is no automatic upstream sync. When
  reporting a vulnerability in `faceswap/dlc/`, say whether it exists in
  upstream Deep-Live-Cam; we will coordinate disclosure with upstream where
  appropriate.
- **No telemetry added.** The vendored code makes no analytics/usage/telemetry
  calls. Its only outbound HTTP is the upstream model downloader
  (`modules/model_downloader.py`, `utilities.conditional_download`), which
  fetches from HuggingFace `hacksider/deep-live-cam` **only when a model file
  is missing locally**; in VirtualLive models are normally installed into
  `faceswap/models` by the Install tab / Colab bootstrap. TLS verification for
  that downloader uses certifi (upstream fix for #1890).
- The vendored code runs in-process (locally, or in the user's own Colab T4
  service). It is not sandboxed; a malicious model file or crafted media is
  processed by the same ONNX Runtime/OpenCV/FFmpeg stack as the rest of the
  face-swap engine. Only use models from the sources listed in
  [THIRD_PARTY.md](THIRD_PARTY.md).
- VirtualLive **does not expose** the upstream NSFW content filter, GPEN
  models or face-mapping UI; dead upstream branches remain in the vendored
  files. Any content is processed as given — lawful, consensual use is the
  user's responsibility.
- The vendored code is distributed under AGPL-3.0; see [NOTICE.md](NOTICE.md)
  and [THIRD_PARTY.md](THIRD_PARTY.md) §1.4/§5 for obligations.
- The Colab bundle (`faceswap/dlc_bundle.zip`, built on demand by
  `voice/colab_runtime.py::ensure_fs_bundle()` and uploaded to the user's own
  Colab runtime) contains copies of `faceswap/dlc_bridge.py`, `faceswap/dlc/`
  (`__init__.py`, `LICENSE`, `README.md`, `modules/**/*.py`); it does **not**
  contain models (`faceswap/models/` is not packaged), accounts or personal
  data. `voice/fs_bootstrap.py` extracts it into `/content/faceswap/` with a
  zip-slip guard (only `dlc_bridge.py` and `dlc/**` entries are accepted) and
  falls back to the legacy `dlc_look` path if the bundle is unavailable.

## Secrets and private data — repository policy

The repository and the release installers contain **no**:

- API keys, OAuth client secrets, tokens or passwords;
- Google account profiles, e-mail addresses, cookies or keyring files;
- user voices, personal photos/videos, samples, model weights;
- personal paths or machine names.

`.gitignore` excludes `voice/accounts/`, `voice/voices/*` (except the empty
`voices.json`), `voice/pycolab/`, `faceswap/models/`, `faceswap/samples/`,
`faceswap/outputs/`, `faceswap/dlc_bundle.zip`, `cloud-pack/`, `runtime/`,
`cache/`, `logs/`, `VBCABLE_Driver_Pack*.zip` and `BlackHole*.pkg`. **Never
force-add** these paths. If you find a secret or private file in the repository
or in a release asset, report it privately as above so it can be removed and
rotated.

## How credentials are stored (user-facing warning)

- Google OAuth tokens for Colab are stored **locally, in plaintext**, inside
  each account profile under `voice/accounts/accountN/` (a
  `keyring_pass.cfg` file written by `keyrings.alt.file.PlaintextKeyring`).
  This is intentional: it makes multi-account Colab work without a system
  secret service.
- Therefore:
  - the token is readable by any process/malware running as your user;
  - **do not** share, sync, back up to public cloud or commit the
    `voice/accounts/` folder;
  - revoke access at any time in the Install tab → **Manage Google account** →
    **"Revoke Google access"** (or **"Remove account"** to also delete the local
    profile), or manually at <https://myaccount.google.com/permissions>
    (third-party apps → "Colab CLI"/Google Colab);
  - use a dedicated Google account for Colab if you want to limit exposure.
- `voice/settings.json`, `voice/voices/`, `faceswap/models/`, `cloud-pack/`,
  `logs/`, `cache/` also stay on your machine only and are excluded from git.
- The SSH key created for the Colab tunnel (`~/.ssh/id_ed25519`) is a normal
  user SSH key outside the app; it is used only for the `colab ssh` tunnel.

## Google OAuth permissions (Colab only)

- VirtualLive's sign-in helper (`voice/tools/login_helper.py`) requests
  **only** `openid`, `https://www.googleapis.com/auth/userinfo.email` and
  `https://www.googleapis.com/auth/colaboratory` (defined once in
  `voice/tools/oauth_scopes.py`, mirrored as `login_helper.COLAB_SCOPES`).
  There is **no** fallback scope list and `colab_cli.auth.PUBLIC_SCOPES` is not
  imported: that upstream list still includes `drive.file`, `userinfo.profile`
  and `cloud-platform`.
- No Google Drive scope (`drive.file` or any other `drive*` scope),
  `userinfo.profile` or `cloud-platform` is requested, and VirtualLive has no
  Drive mount/Drive API calls; `colab drivemount` is never invoked. With no
  `include_granted_scopes` parameter, a fresh sign-in does not merge previously
  granted scopes back into the request.
- The OAuth **client** and flow stay `colab-cli`'s installed-app client
  (`colab_cli/oauth_config.json`); VirtualLive only narrows the requested scope
  list and uses a loopback redirect (`http://localhost:<port>/`) with PKCE and
  `prompt=consent`. The token is written to the account's own plaintext keyring
  after sign-in.
- **Old tokens still carry the wider grant.** Tokens from earlier VirtualLive
  versions (or any earlier `colab-cli` sign-in) include `drive.file`,
  `userinfo.profile` and `cloud-platform`. Narrowing the request does not
  retroactively change a grant Google already issued; existing accounts keep
  working (colab-cli still authenticates with them). The Install tab
  read-only inspection parses the stored token (`keyring_pass.cfg`, or legacy
  `token.json`) and flags any Drive/profile/cloud-platform scopes.
- **Reconnect** (`--revoke-old`): the old grant is revoked at
  `https://oauth2.googleapis.com/revoke` first, then the reduced-scope flow
  runs. If revocation fails, the old local token is kept and the reconnect is
  aborted. If the token already has only the Colab-only scopes, revocation is
  skipped so a working token is not invalidated (the new sign-in replaces it on
  success). A pending-reconnect marker (`.oauth_reconnect_pending.json` inside
  the account profile) is written after a successful revoke and cleared only
  after the new token is saved, so an interrupted reconnect is visible in the
  UI. Without the button, revoke manually at
  <https://myaccount.google.com/permissions> and sign in again.
- **Manage Google account** (same card): **"Revoke Google access"** revokes the
  grant at the same endpoint and clears the local token, keeping the profile
  folder so the account can be reconnected; **"Remove account"** (confirmation
  required) revokes best-effort and deletes `voice/accounts/accountN`, moving
  the active account to the next remaining profile (voices, models and settings
  are not touched).
- `voice/tools/smoke_oauth_scopes.py` is the headless regression test for this
  policy (requested list, flow/auth URL, helpers, fake-token inspection, UI
  section). Fresh browser consent itself cannot be automated and requires a
  manual login.

## Network exposure

- The Colab SSH tunnel forwards remote ports to local loopback
  (`127.0.0.1`: 8765 RVC server, 8766 face-swap service, 19000 file server,
  19002 upload receiver). These bind to `127.0.0.1` and are not reachable from
  the network while the tunnel is up.
- **Port 19000 is a restricted read-only file server**
  (`voice/pc_file_server.py`), not a directory listing: it serves only an
  allowlist of runtime files (server scripts, `voices.json`, the five voice
  files per voice id, base models, the DLC bundle, training datasets/checkpoints
  and face-swap models). OAuth account profiles, keyrings, logs, caches and
  arbitrary files under the app directory are refused with 404. Earlier builds
  used `python -m http.server --directory <app>`, which exposed
  `voice/accounts/**` (tokens, e-mails) to local processes and to the tunnel;
  this is fixed.
- The RVC streaming server (`voice/server_streaming.py`) binds to `127.0.0.1`
  by default. On the Colab runtime it is started with `--host 127.0.0.1`
  (`colab_bootstrap.py`); a deliberate LAN server can opt in with
  `--host 0.0.0.0` or `RVC_HOST`. It has no authentication, so never expose it
  to untrusted networks.
- The local voice server (port 8767) and the shared face-swap service (8766)
  also listen on `127.0.0.1` only. Do not expose them to untrusted networks.
- `voice/colab_runtime.py` uploads code/models to **your own** Colab runtime
  over the tunnel; nothing is sent to VirtualLive's maintainers.
- The app downloads release assets, models and drivers over HTTPS from the
  URLs listed in `vl/catalog.py` and `THIRD_PARTY.md`; the base-models and demo
  voice archives are verified by size/SHA-256 where the catalog provides it.
- **Update checks** (`vl/updater.py`) send a single GET to
  `https://api.github.com/repos/AkitaFI/VirtualLive/releases/latest` (generic
  User-Agent, no user data) at most once per 24 h when enabled, or on "Check
  now"; the response is cached locally in `cache/ui_settings.json`. The Windows
  installer is downloaded only when you click "Download & install", verified by
  size and by SHA-256 against the release `SHA256SUMS.txt` when present (a
  mismatch deletes the file), and is never run silently without your click.
  Linux/macOS only save the file to `cache/updates/` and show its path.

## Supply chain

- Python dependencies are pinned in `packaging/requirements/*.txt` and
  installed from PyPI wheels during the build; Rust crates are pinned by
  `Cargo.lock` files. CI builds the runtime from those files and from the
  official python-build-standalone archive.
- `google-colab-cli==0.8.1` declares `Requires-Python >= 3.12`; it is installed
  into the Python 3.11 runtime with `--ignore-requires-python` after being
  verified to be pure Python and importable on 3.11. This is a deliberate,
  documented exception — review it when upgrading the runtime.
- Release artifacts are built by GitHub Actions from the tagged commit; the
  workflow only adds its own files to the release and never deletes existing
  assets. `SHA256SUMS.txt` covers the built binaries. The in-app updater
  verifies a downloaded installer against that file (SHA-256) before offering
  to run it, and rejects/removes a mismatch.
- Vendored Deep-Live-Cam source under `faceswap/dlc/` is committed to this
  repository (not downloaded at build time) and is covered by the same tagged
  source; the upstream license is kept at `faceswap/dlc/LICENSE`. Changes to
  it are reviewed like any other code, and the upstream commit is recorded in
  `faceswap/dlc/README.md` so security fixes can be backported.
- Builds are not code-signed (Windows SmartScreen / macOS Gatekeeper will
  warn). Verify `SHA256SUMS.txt` before running an installer if in doubt.

## Hardening tips for users

- Keep Windows/macOS/Linux and your browser updated; use a unique password and
  2FA on the Google account used for Colab.
- Run VirtualLive as a normal user. Do not run it as administrator/root; the
  only elevated step is the official VB-Cable/BlackHole installer.
- Download installers only from
  <https://github.com/AkitaFI/VirtualLive/releases>.
- If you no longer need a Colab account profile, use Install tab → **Manage
  Google account** → **"Revoke Google access"** or **"Remove account"** (or
  delete `voice/accounts/accountN/` yourself and revoke the app's access in your
  Google account).
- Do not use VirtualLive to impersonate people or to process someone else's
  voice/face without consent; that may be illegal and is against platform
  rules.

## Supported versions

Security fixes are provided for the latest release on a best-effort basis.
Older releases are not maintained.
