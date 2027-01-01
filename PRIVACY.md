# Privacy and data handling

This page summarizes what VirtualLive does with your data. VirtualLive is a
local desktop application: it does **not** have a server of its own, does not
require an account with the maintainers, and does **not** collect telemetry,
analytics or usage statistics.

## No data collection / no telemetry

- The maintainers **do not collect, receive, store or transmit** any user data.
  There is no telemetry, no analytics, no crash reporting, no usage statistics
  and no account or identifier with us.
- There is **no VirtualLive server** and no cloud run by the project.
- The only outbound connections are listed under
  [Network connections](#network-connections): your own Google Colab runtime
  (over an encrypted SSH tunnel), the services you explicitly download from,
  and update checks (a plain GitHub API GET that sends no user data; like any
  web request, GitHub sees your IP address).
- Voices, faces, photos, videos, models, accounts and settings are never sent
  anywhere except to your own Google Colab runtime when you choose Colab mode.

## What stays on your computer

All user data is stored in the app folder on your machine:

- Windows: `%LOCALAPPDATA%\Programs\VirtualLive`
- macOS: `~/Applications/VirtualLive.app/Contents/Resources/app`
- Linux: `~/.local/share/VirtualLive`

That includes: installed voices (`voice/voices/`), Colab account profiles
(`voice/accounts/`), face-swap and voice models (`faceswap/models/`,
`cloud-pack/`), cache, logs, generated photos/videos (`faceswap/outputs/`) and
settings. None of this is uploaded to the maintainers. The cache also holds the
UI settings (`cache/ui_settings.json` — language and the auto-update
preference) and any update installers you downloaded (`cache/updates/`).

- **No voices, photos, videos, models, accounts or tokens** are in the
  repository or in the release installers. The demo voice "Amelia" is a
  separate release asset; user voices live only on the user's machine.
- **No personal data** (names, e-mail addresses, machine paths, keys, tokens)
  is committed to the repository.
- **Local mode** does not send audio/video anywhere; models are only downloaded
  (at your action) from the original sources listed in
  [THIRD_PARTY.md](THIRD_PARTY.md). The face swap runs entirely on your PC.
- **Colab T4 mode** works with **your own** Google account: your PC connects to
  a Colab runtime through an SSH tunnel, uploads the scripts, models and the
  selected voice/photo/video to *that* runtime, and processes them there.
  Nothing goes to the maintainers or any VirtualLive server. The tunnel ports
  (8765/8766/19000/19002) bind to `127.0.0.1` only. See [SECURITY.md](SECURITY.md).

## Network connections

VirtualLive only talks to services it needs:

- Google Colab / Google OAuth (colab-cli) — for the Colab T4 runtime and
  sign-in with the user's own account; the OAuth token is stored locally in a
  plaintext keyring inside the account profile;
- GitHub Releases (github.com, release asset URLs) — installers, base voice
  models (`vl-base-models.zip`), demo voice (`voice-demo.zip`), and downloads
  initiated by the user;
- GitHub Releases API (`api.github.com/repos/AkitaFI/VirtualLive/releases/latest`)
  — update checks: automatically at most once per 24 h while the Install tab →
  Updates switch "Check for updates automatically" is on (default on), or when
  you press "Check now". It is a plain GET with a generic User-Agent; no user
  data is sent (like any web request, GitHub sees your IP address). A
  downloaded update is verified against the release `SHA256SUMS.txt` when
  present; see README → "Updates";
- HuggingFace (`hacksider/deep-live-cam`) and GitHub InsightFace — face-swap
  models, downloaded at the user's action;
- vb-audio.com and existential.audio — official virtual audio driver
  installers, downloaded at the user's action;
- PyPI / crates.io — only at build time, not by the app.

## Vendored Deep-Live-Cam code (AGPL) — network and telemetry

`faceswap/dlc/` contains modified source from **Deep-Live-Cam 2.2**
(AGPL-3.0). The vendored code adds **no telemetry and no analytics**:

- The only outbound HTTP calls in `faceswap/dlc/` are in
  `modules/model_downloader.py` (and the unused
  `utilities.conditional_download`): they download a model file from
  **HuggingFace `hacksider/deep-live-cam`** **only when that model is missing
  locally** (TLS verified with certifi). In VirtualLive, models are normally
  installed into `faceswap/models` by the Install tab / Colab bootstrap (pulled
  from your PC or the user's Colab runtime), so the downloader is only a
  fallback. `faceswap/dlc_bridge.py` makes no network calls.
- The vendored code does not connect to any Deep-Live-Cam server, does not
  report usage, images, faces or model files, and does not phone home.
- It runs locally (or on your own Colab runtime) exactly like the rest of the
  face-swap engine.
- The upstream best-effort content check (NSFW filter from Deep-Live-Cam) is
  **not exposed or used** by VirtualLive; VirtualLive does not add an
  automatic content classifier. Lawful, consensual use is your responsibility.

## Google permissions (Colab only)

VirtualLive signs in to Google only to use **Google Colab**. The OAuth request
made by `voice/tools/login_helper.py` asks for exactly three scopes:

| Scope | Why it is needed |
|---|---|
| `https://www.googleapis.com/auth/colaboratory` | create, run and stop Colab runtimes; the SSH/proxy tunnel (`colab ssh --proxy-mode`) |
| `https://www.googleapis.com/auth/userinfo.email` | Colab's session backend requires the account e-mail (without it sessions get HTTP 401); it is also shown in the app |
| `openid` | standard sign-in / account identity |

VirtualLive does **not** request and does not use:

- **Google Drive** (`.../auth/drive.file` and any other `drive*` scope) — there
  is no Drive mount, Drive API call or Drive storage anywhere in the current
  app; scripts, models and voices are transferred over the Colab SSH tunnel
  from your PC. A legacy training notebook from the first import did mount
  Drive for checkpoint backups, but it was removed before v1.0.0 and is not
  part of any release (see [README.md](README.md#why-google-drive-is-not-used));
- `.../auth/userinfo.profile` (name/avatar) or `.../auth/cloud-platform`
  (gcloud / VM-side GCP credentials) — neither is used by VirtualLive.

`colab-cli`'s own `PUBLIC_SCOPES` (used only by its interactive `colab login`,
which VirtualLive never invokes) still lists Drive, profile and cloud scopes.
VirtualLive's own sign-in helper overrides that list with the reduced set
above; it does not import `PUBLIC_SCOPES` and has no fallback list. The OAuth
client (`oauth_config.json`, installed-app type) and token/consent flow are
still `colab-cli`'s, with a loopback redirect (`http://localhost:<port>/`),
PKCE and `prompt=consent`; `include_granted_scopes` is not sent, so a new
sign-in does not merge previously granted scopes back into the request.

**Existing accounts:** tokens issued by earlier VirtualLive versions already
contain `drive.file` (plus profile/cloud). Saving a reduced list in the app
does not change what Google has already granted to the OAuth client — old
tokens keep their old permissions until the old grant is replaced. To drop
Google Drive access, open the Install tab → **"Reconnect Google (Colab only)"**
for that account: the app first revokes the old grant
(`oauth2.googleapis.com/revoke`), then requests only the three Colab scopes
above (if revocation fails, the old token is kept and the reconnect is
aborted; if the token is already Colab-only the revoke step is skipped so a
working token is not invalidated). You can also revoke access manually at
<https://myaccount.google.com/permissions> (third-party apps → "Colab
CLI"/Google Colab) and sign in again. The Install tab shows the scopes stored
in each account token and flags any account that still has Drive/legacy
permissions.

In the same card, the **Manage Google account** row can **"Revoke Google
access"** (revokes the grant at `oauth2.googleapis.com/revoke` and clears the
local token; the profile folder stays until you remove the account) or
**"Remove account"** (with confirmation; revokes best-effort and deletes the
local profile `voice/accounts/accountN`; voices, models and settings are not
touched).

A saved token is never sent to the maintainers; it is stored locally in the
plaintext keyring inside the account profile (see [SECURITY.md](SECURITY.md)).

## Third-party services and models

- Third-party components, models and their terms are listed in
  [THIRD_PARTY.md](THIRD_PARTY.md). The InsightFace face models
  (`inswapper_128.onnx`, `buffalo_l`, `gfpgan-1024.onnx`) are downloaded from
  their original sources and are for non-commercial research use; they are not
  distributed by VirtualLive.
- Use of Google Colab is governed by Google's terms and free-tier limits.
- Deep-Live-Cam's upstream ethical-use request applies to the vendored code:
  obtain consent before using a real person's face and label deepfake output
  when sharing it (see [NOTICE.md](NOTICE.md)).

## Responsibility for use

VirtualLive is free and open-source software (AGPL-3.0), provided **"as is",
without warranty** of any kind (see [LICENSE](LICENSE), AGPL-3.0 §15–16). The
maintainers do not collect your data and accept **no liability** for misuse,
account bans, data loss, damage or third-party claims.

**You are solely responsible** for how you use the app and for the content you
create or process: voice cloning/impersonation, face swap and deepfakes, other
people's personal data, copyright, privacy, platform rules and local law. Do
not use VirtualLive for fraud, impersonation, non-consensual content,
harassment or anything illegal; do not imitate real people without consent;
label synthetic media where required (some platforms prohibit such content).
See [README.md](README.md#license-open-source-data-and-responsibility) →
"License, open source, data and responsibility" and
[README_RU.md](README_RU.md#лицензия-открытый-код-данные-и-ответственность) →
"Лицензия, открытый код, данные и ответственность".

## Your controls

- Install tab → **Manage Google account**: **"Revoke Google access"** revokes
  the Google grant and clears the local token; **"Remove account"** deletes the
  local profile `voice/accounts/accountN` (voices, models and settings are not
  touched). You can also delete `voice/accounts/accountN/` yourself and revoke
  the app's access at <https://myaccount.google.com/permissions>.
- Delete `faceswap/outputs/`, `faceswap/logs/`, `logs/`, `cache/` to remove
  local results/logs (this includes `cache/ui_settings.json` and downloaded
  installers in `cache/updates/`).
- Turn the automatic update check off in the Install tab → Updates; it only
  performs a plain GitHub API request (see
  [Network connections](#network-connections)).
- Uninstall the app and delete the app folder to remove all local data.
- Found a privacy or security problem? Report it privately as described in
  [SECURITY.md](SECURITY.md). Ordinary bugs and feature requests go to GitHub
  Issues via the templates (see README → "Reporting bugs").
