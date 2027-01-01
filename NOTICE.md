# NOTICE — license, origin and third-party code

VirtualLive is distributed under the **GNU Affero General Public License v3.0
(AGPL-3.0)**. The full license text is in [`LICENSE`](LICENSE) (a verbatim copy
of the AGPL-3.0, identical to the upstream Deep-Live-Cam `LICENSE` file).

## Why AGPL-3.0 (license transition)

VirtualLive previously (up to and including v1.1.1) was licensed under
**GPL-3.0**. Starting with the version that first vendors the Deep-Live-Cam
processing pipeline under `faceswap/dlc/`, the distributed application includes
code licensed under **AGPL-3.0** (Copyright © hacksider and Deep-Live-Cam
contributors). GPL-3.0 and AGPL-3.0 are not compatible for combining into a
single GPL-3.0 work, so the **combined work is now distributed under
AGPL-3.0**:

- **From the release that first includes `faceswap/dlc/` onward**, the whole
  combined work (VirtualLive code + vendored Deep-Live-Cam modules) is
  distributed under **AGPL-3.0**, and AGPL-3.0 obligations apply to the
  combined work. The root [`LICENSE`](LICENSE) is the AGPL-3.0 text.
- **Older releases** (v1.1.1 and earlier, which do not contain DLC code)
  remain available under GPL-3.0 as published at that time.
- The project remains **public and open source**; the source of every released
  version is this repository. If you distribute binaries or modified versions,
  you must make the corresponding source available to your users under
  AGPL-3.0. Section 13 of the AGPL also requires offering the source to users
  who interact with a modified version over a network.

## Vendored Deep-Live-Cam code

`faceswap/dlc/` contains **modified source code** from **Deep-Live-Cam 2.2**
(<https://github.com/hacksider/Deep-Live-Cam>, upstream commit
`70f36094eed3e32117eefe770290be22a226e3c6`), licensed under **AGPL-3.0**.
The upstream license is kept at [`faceswap/dlc/LICENSE`](faceswap/dlc/LICENSE)
(byte-identical to the upstream file). The list of included modules and all
VirtualLive modifications is in [`faceswap/dlc/README.md`](faceswap/dlc/README.md);
third-party components and model terms are detailed in
[`THIRD_PARTY.md`](THIRD_PARTY.md).

VirtualLive's own code is copyright its contributors and is licensed under
AGPL-3.0 as part of the combined work (it was previously published under
GPL-3.0; GPL-3.0 is compatible with AGPL-3.0 for this relicensing of the
combined distribution). Nothing in this notice removes the rights you already
have under GPL-3.0 for older releases.

## Not covered by the license

- **Models** — `inswapper_128.onnx`, `buffalo_l`, `gfpgan-1024.onnx`, RVC
  voices (`vl-base-models.zip`, `voice-demo.zip`) — are **not** part of this
  repository or of VirtualLive's AGPL-3.0 distribution. They are downloaded by
  the user from their original sources and are governed by their own terms
  (InsightFace models: non-commercial research only). See
  [`THIRD_PARTY.md`](THIRD_PARTY.md) §2.
- **Virtual audio/video drivers** (VB-Cable, BlackHole, OBS, PipeWire) are not
  bundled; see [`THIRD_PARTY.md`](THIRD_PARTY.md) §1.1.
- **Trademarks and names** — "VirtualLive", "Deep-Live-Cam", "InsightFace",
  "Google Colab", "VB-Cable", "BlackHole", "OBS", "FFmpeg", "RVC", etc. — are
  the property of their respective owners. VirtualLive is not affiliated with
  or endorsed by Deep-Live-Cam or any other third party.

## No warranty, no data collection, your responsibility

VirtualLive is provided **“as is”, without warranty of any kind** (see
[`LICENSE`](LICENSE), AGPL-3.0 §15–16). The maintainers do not collect, receive,
store or transmit user data — there is no telemetry, analytics or crash
reporting. **You are solely responsible** for how you use the app and for what
you create or process with it; the maintainers accept no liability for misuse,
account bans, data loss or third-party claims. See README.md → "License, open
source, data and responsibility" (RU: README_RU.md → "Лицензия, открытый код,
данные и ответственность") and [PRIVACY.md](PRIVACY.md).

## Regulatory / ethical notice (from Deep-Live-Cam)

Deep-Live-Cam's README asks users to use face-swap software responsibly: if
you use a real person's face, obtain their consent and clearly label any
output as a deepfake when sharing online; do not use it to process
non-consensual or unlawful content. VirtualLive repeats that request: voice
and face replacement must be lawful and consensual. You are responsible for
how you use the application.

## Contact

- Repository: <https://github.com/AkitaFI/VirtualLive>
- Security reports: see [`SECURITY.md`](SECURITY.md)
- License questions/corrections: open an issue on the repository.
