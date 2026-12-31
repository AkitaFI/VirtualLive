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

## What is in scope

- VirtualLive application code (`app.py`, `vl/`, `voice/`, `faceswap/`),
  packaging scripts, installers and CI workflows.
- The bundled runtime layout and the launcher (`packaging/launcher-rs`).
- Secrets or personal data accidentally committed to the repository.

Out of scope: vulnerabilities in third-party drivers/models/Python packages
(report them upstream), Google Colab/Google OAuth, and issues that require an
already-compromised machine or a malicious local administrator.

## Secrets and private data — repository policy

The repository and the release installers contain **no**:

- API keys, OAuth client secrets, tokens or passwords;
- Google account profiles, e-mail addresses, cookies or keyring files;
- user voices, personal photos/videos, samples, model weights;
- personal paths or machine names.

`.gitignore` excludes `voice/accounts/`, `voice/voices/*` (except the empty
`voices.json`), `voice/pycolab/`, `faceswap/models/`, `faceswap/samples/`,
`faceswap/outputs/`, `cloud-pack/`, `runtime/`, `cache/`, `logs/`,
`VBCABLE_Driver_Pack*.zip` and `BlackHole*.pkg`. **Never force-add** these
paths. If you find a secret or private file in the repository or in a release
asset, report it privately as above so it can be removed and rotated.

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
  - revoke access at any time in
    <https://myaccount.google.com/permissions> (third-party apps →
    "Colab CLI"/Google Colab);
  - use a dedicated Google account for Colab if you want to limit exposure.
- `voice/settings.json`, `voice/voices/`, `faceswap/models/`, `cloud-pack/`,
  `logs/`, `cache/` also stay on your machine only and are excluded from git.
- The SSH key created for the Colab tunnel (`~/.ssh/id_ed25519`) is a normal
  user SSH key outside the app; it is used only for the `colab ssh` tunnel.

## Network exposure

- The Colab SSH tunnel forwards remote ports to local loopback
  (`127.0.0.1`: 8765 RVC server, 8766 face-swap service, 19000 static file
  server, 19002 upload receiver). These bind to `127.0.0.1` and are not
  reachable from the network while the tunnel is up.
- The local voice server (port 8767) and the shared face-swap service (8766)
  also listen on `127.0.0.1` only. Do not expose them to untrusted networks.
- `voice/colab_runtime.py` uploads code/models to **your own** Colab runtime
  over the tunnel; nothing is sent to VirtualLive's maintainers.
- The app downloads release assets, models and drivers over HTTPS from the
  URLs listed in `vl/catalog.py` and `THIRD_PARTY.md`; the base-models and demo
  voice archives are verified by size/SHA-256 where the catalog provides it.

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
  assets. `SHA256SUMS.txt` covers the built binaries.
- Builds are not code-signed (Windows SmartScreen / macOS Gatekeeper will
  warn). Verify `SHA256SUMS.txt` before running an installer if in doubt.

## Hardening tips for users

- Keep Windows/macOS/Linux and your browser updated; use a unique password and
  2FA on the Google account used for Colab.
- Run VirtualLive as a normal user. Do not run it as administrator/root; the
  only elevated step is the official VB-Cable/BlackHole installer.
- Download installers only from
  <https://github.com/AkitaFI/VirtualLive/releases>.
- If you no longer need a Colab account profile, delete
  `voice/accounts/accountN/` and revoke the app's access in your Google
  account.
- Do not use VirtualLive to impersonate people or to process someone else's
  voice/face without consent; that may be illegal and is against platform
  rules.

## Supported versions

Security fixes are provided for the latest release (`v1.0.x`) on a best-effort
basis. Older releases are not maintained.
