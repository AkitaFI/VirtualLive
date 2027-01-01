# Privacy and data handling

This page summarizes what VirtualLive does with your data. VirtualLive is a
local desktop application: it does **not** have a server of its own, does not
require an account with the maintainers, and does **not** collect telemetry,
analytics or usage statistics.

## What stays on your computer

All user data is stored in the app folder on your machine:

- Windows: `%LOCALAPPDATA%\Programs\VirtualLive`
- macOS: `~/Applications/VirtualLive.app/Contents/Resources/app`
- Linux: `~/.local/share/VirtualLive`

That includes: installed voices (`voice/voices/`), Colab account profiles
(`voice/accounts/`), face-swap and voice models (`faceswap/models/`,
`cloud-pack/`), cache, logs, generated photos/videos (`faceswap/outputs/`) and
settings. None of this is uploaded to the maintainers.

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
- GitHub Releases — installers, base voice models (`vl-base-models.zip`), demo
  voice (`voice-demo.zip`), and updates/downloads initiated by the user;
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
  is no Drive mount, Drive API call or Drive storage anywhere in the app;
  scripts, models and voices are transferred over the Colab SSH tunnel from
  your PC;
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

## Your controls

- Delete `voice/accounts/accountN/` to remove a Colab profile, and revoke the
  app's access at <https://myaccount.google.com/permissions>.
- Delete `faceswap/outputs/`, `faceswap/logs/`, `logs/`, `cache/` to remove
  local results/logs.
- Uninstall the app and delete the app folder to remove all local data.
- Found a privacy or security problem? Report it privately as described in
  [SECURITY.md](SECURITY.md).
