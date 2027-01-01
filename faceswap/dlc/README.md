# Deep-Live-Cam processing modules vendored in VirtualLive

`faceswap/dlc/` contains **modified source code copied from Deep-Live-Cam**
(DLC) — not an independent reimplementation. This directory is third-party
code under the **GNU Affero General Public License v3.0 (AGPL-3.0)**; it is
*not* covered by VirtualLive's own copyright, and VirtualLive as a whole is
distributed under AGPL-3.0 because it includes this code.

## Upstream attribution

| | |
|---|---|
| Project | **Deep-Live-Cam** — <https://github.com/hacksider/Deep-Live-Cam> |
| Upstream version | **2.2** (README title "Deep-Live-Cam 2.2") |
| Upstream commit | **`70f36094eed3e32117eefe770290be22a226e3c6`** ("Fix frame extraction on FFmpeg 9, which removed -vsync (#2017)") |
| Upstream license | **AGPL-3.0**, Copyright © hacksider and Deep-Live-Cam contributors |
| License copy | [`LICENSE`](LICENSE) in this directory — verbatim copy of the upstream `LICENSE` file (byte-identical, same SHA-256 as upstream) |
| Upstream README | <https://github.com/hacksider/Deep-Live-Cam/blob/70f36094eed3e32117eefe770290be22a226e3c6/README.md> |

VirtualLive's own root [`LICENSE`](../../LICENSE) is also the verbatim
AGPL-3.0 text; see [`NOTICE.md`](../../NOTICE.md) and
[`THIRD_PARTY.md`](../../THIRD_PARTY.md) for the combined-work notice.

## What is included

Only the *processing* half of Deep-Live-Cam is vendored: the code that
detects, swaps and enhances faces and tracks them in a live stream. The
upstream GUI, CLI entry point, metadata and tests are **not** included.

```
faceswap/dlc/
├── LICENSE                       # upstream AGPL-3.0 (verbatim)
├── README.md                     # this file
├── __init__.py                   # package docstring (VirtualLive)
└── modules/                      # upstream: modules/*
    ├── __init__.py               # imread_unicode / imwrite_unicode helpers
    ├── cluster_analysis.py       # face-embedding clustering (KMeans, optional sklearn)
    ├── core.py                   # minimal VirtualLive shim: update_status() + listener
    ├── face_analyser.py          # InsightFace FaceAnalysis wrapper + fallback detection threshold
    ├── globals.py                # processing options (execution providers, masks, ...)
    ├── gpu_processing.py         # GPU/CPU image ops (blur, resize, sharpen, blend)
    ├── live_face_tracker.py      # optical-flow face tracker for webcam mode
    ├── model_downloader.py       # model presence check + HuggingFace download fallback
    ├── onnx_optimize.py          # CoreML/ONNX graph optimisation helpers
    ├── paths.py                  # model/temp/ffmpeg path resolution (modified)
    ├── platform_info.py          # OS/CPU/GPU capability probing
    ├── typing.py                 # Face / Frame type aliases
    ├── utilities.py              # FFmpeg probing/muxing, OpenCV fallbacks, temp frames
    └── processors/
        ├── __init__.py
        └── frame/
            ├── __init__.py
            ├── core.py           # frame-processor dispatch + in-memory FFmpeg-pipe video pipeline
            ├── face_swapper.py   # inswapper inference + paste-back (masks, forehead, mouth, Poisson, ...)
            ├── face_masking.py   # mouth / eyes / eyebrows / forehead mask builders
            ├── face_enhancer.py  # GFPGAN-1024 ONNX face enhancer processor
            ├── _face_blend.py    # feathered compositing for the enhancers
            └── _onnx_enhancer.py # ONNX Runtime session helpers + GPEN/GFPGAN alignment
```

**Not vendored** (upstream files intentionally left out): the PySide6 UI
(`modules/ui.py`, `modules/ui.json`, `modules/gettext.py`,
`modules/ui_tooltip.py`, `run.py`, `tkinter_fix.py`, `benchmark_pipeline.py`,
`modules/capturer.py`, `modules/video_capture.py`, `modules/predicter.py`),
upstream `modules/core.py` (CLI/UI glue), `modules/metadata.py`, `modules/run.py`,
the `tests/` directory, `locales/`, `media/`, the prebuilt `models/` and the
PyInstaller/packaging files.

## VirtualLive modifications

All changes relative to upstream commit `70f36094…` are listed here (as
required by AGPL-3.0 §5). Nothing else was changed: the swap/enhance/track
algorithms are upstream Deep-Live-Cam 2.2 code.

1. **Package rename.** Upstream `modules.*` imports were rewritten to
   `dlc.modules.*` (`import modules.globals` → `import dlc.modules.globals`,
   `from modules.processors.frame…` → `from dlc.modules.processors.frame…`,
   `importlib.import_module('modules.processors.frame.{name}')` →
   `'dlc.modules.processors.frame.{name}'`). `faceswap/` must be on `sys.path`
   so that `import dlc.modules…` resolves; `faceswap/dlc_bridge.py` is the
   integration point that does this and drives the modules.
2. **Models resolve to `faceswap/models`.**
   - `modules/paths.py` was rewritten: `MODELS_DIR` defaults to
     `<faceswap>/models` (the directory VirtualLive already uses for
     `inswapper_128.onnx`, `buffalo_l/`, `gfpgan-1024.onnx`) and honours
     `VL_FS_MODELS` / `FS_MODELS`; `set_models_dir()` overrides it at runtime
     (used by `dlc_bridge.py`).
   - `face_swapper.py` and `face_enhancer.py` resolve `models_dir` through
     `dlc.modules.paths.MODELS_DIR` instead of upstream's relative path.
   - `face_analyser.py` uses the bundled flat `<models>/buffalo_l/` directory
     directly (`FaceAnalysis(name=<dir>, root=<models>, ...)`, with a
     `<models>/insightface/models/buffalo_l` fallback); it never downloads a
     pack into `~/.insightface`; `model_downloader.ensure_insightface_pack()`
     targets `<models>/buffalo_l` instead of the user profile.
3. **FFmpeg / ffprobe replaced by VirtualLive's bundled FFmpeg + OpenCV
   probing.** VirtualLive ships `ffmpeg` inside `imageio-ffmpeg` and no
   `ffprobe` on Windows/macOS installs.
   - `modules/paths.py`: `ffmpeg_exe()` returns the `imageio-ffmpeg` binary
     (then `PATH`, then `"ffmpeg"`); `ffprobe_exe()` returns system `ffprobe` or
     `None`. `set_temp_root()` lets VirtualLive keep DLC's scratch files in its
     own work directory instead of next to the user's video.
   - `utilities.py`: `_ffmpeg()` / `_ffprobe()` wrappers; `run_ffmpeg` (with a
     retry without `-hwaccel` flags when a build rejects them),
     `_probe_ffmpeg_passthrough_args`, `create_video`, `finalize_output` use
     the bundled binary; `detect_fps`, `detect_fps_ratio`,
     `get_video_duration`, `get_video_dimensions`/`get_video_size`,
     `estimate_frame_count`, `get_start_times` use `ffprobe` only when it is
     available and otherwise fall back to OpenCV (`cv2.VideoCapture`) or
     neutral defaults.
   - `processors/frame/core.py` (`_run_pipeline`): the FFmpeg-pipe reader and
     writer commands use `ffmpeg_exe()`.
4. **Minimal `core.py` shim.** Upstream `modules/core.py` is the CLI/GUI entry
   point (argparse, PySide6 UI, torch/tensorflow probing). VirtualLive vendors
   only the processing modules and drives them from `dlc_bridge.py` /
   `engine.py` / `fs_service.py`, so `dlc/modules/core.py` is a small shim
   that keeps the upstream `update_status(message, scope='DLC.CORE')` signature
   and forwards messages to an optional listener (installed by
   `dlc_bridge.configure(log=...)`) or prints them. Upstream UI calls in
   `modules/core.py` are not vendored.
5. **Lazy sklearn import in `cluster_analysis.py`.** Upstream imports
   `from sklearn.cluster import KMeans` at module import time. VirtualLive does
   not ship scikit-learn, so the import is optional/lazy: when sklearn is
   absent, `find_cluster_centroids()` (only used for multi-face mapping, which
   VirtualLive does not expose) raises a clear error while the rest of the DLC
   pipeline loads and runs without sklearn. `find_closest_centroid()` still
   works with numpy only.
6. **Options mapped from the VirtualLive UI.**
   - `modules/globals.py` keeps upstream option names (`execution_providers`,
     `execution_threads`, `many_faces`, `map_faces`, `opacity`, `sharpness`,
     `forehead_height`, `mouth_mask`, `mouth_mask_size`, `poisson_blend`,
     `color_correction`, `enable_interpolation`, `interpolation_weight`,
     `det_size`, ...) and adds the attributes the vendored mask code reads
     (`mask_blur_kernel`, `face_mask_blur`, `eyes_mask_size`,
     `eyebrows_mask_size`) plus `det_thresh` / `fallback_det_thresh`.
   - `faceswap/dlc_bridge.py` is the only writer of `dlc.modules.globals`: it
     maps `LookOptions` from the VirtualLive UI onto these switches
     (`apply_options`), configures execution providers / models dir / det size
     and turns off upstream-only modes.
   - `face_analyser.py`: upstream calls the detector at InsightFace's default
     threshold (0.5) only; VirtualLive retries at a lower fallback threshold
     (`fallback_det_thresh`, default 0.2) when nothing is found at the primary
     threshold, matching the legacy engine (dim/small faces, older photos).
7. **Largest-face target selection.** VirtualLive swaps the **largest target
   face** by default, or all faces when "all faces" is enabled. This is done
   by `dlc_bridge.py` (`_sort_largest` / `target_faces` / `prepare_for_source`,
   and `target_picker` / `source_face` arguments passed to DLC's
   `process_video_in_memory`) — not DLC's left-most `get_one_face` picker and
   not DLC's interactive "face mapping" UI. `processors/frame/core.py` gained
   the optional `source_face`, `target_picker`, `progress_cb`, `cancel_event`
   and `pipeline_detect` parameters (the last disables the detector worker
   thread on DirectML) for this.
8. **GPEN / NSFW / `map_faces` not exposed or used.** The vendored source still
   contains upstream GPEN-BFR code (`_onnx_enhancer.py`, `model_downloader.py`
   size table, `fp_ui` keys) and the NSFW / `map_faces` option definitions as
   **unreachable dead code**; VirtualLive's bridge/UI never selects GPEN
   processors, never enables the NSFW filter and does not present face mapping
   in the UI — only inswapper swapping + GFPGAN-1024 enhancement are used.
   `dlc_bridge.configure()` explicitly forces `map_faces = False`,
   `nsfw_filter = False` and clears the GPEN `fp_ui` flags. Keeping the dead
   upstream branches makes future upstream backports simpler.
9. **Webcam / live path helpers.** `AsyncLiveSwapper` and the paste-back /
   post-processing helpers are used through `dlc_bridge.py` (`create_async_swapper`,
   `live_swap`, `async_live_swap`, `paste_result`, `post_process`,
   `enhance_live`, `reset_live_state`); `PREVIOUS_FRAME_RESULT` (temporal
   interpolation) is reset by the bridge at the start of each job/stream.
10. **Logging.** Upstream `print(...)`/status messages remain; `update_status`
    goes through the shim listener into VirtualLive's logger.
11. **Comment/documentation updates.** Docstrings and inline comments in the
    modified modules (`paths.py`, `globals.py`, `utilities.py`, `core.py`,
    `cluster_analysis.py`, `face_analyser.py`, `processors/frame/core.py`, ...)
    note the VirtualLive changes with "Local modification (VirtualLive)".

## Licensing obligations (AGPL-3.0)

Because VirtualLive links and distributes this code together with its own
GPL-3.0 code:

- The **combined work is distributed under AGPL-3.0** (see root
  [`LICENSE`](../../LICENSE) and [`NOTICE.md`](../../NOTICE.md)). The old
  GPL-3.0-only license does not apply to distributions that include
  `faceswap/dlc/`.
- The repository stays **public** and the full corresponding source (including
  these modifications) is available from the same place as the binaries; if
  you distribute modified builds, you must provide the source to your users.
  Section 13 of the AGPL also requires offering the source to users who
  interact with a modified version over a network.
- `faceswap/dlc/LICENSE` is kept next to the vendored code; keep it and the
  upstream copyright/attribution notices intact if you move or modify these
  files.
- The **models** (`inswapper_128.onnx`, `buffalo_l`, `gfpgan-1024.onnx`) are
  **not** part of the repository or of VirtualLive's license, and are **not
  covered by AGPL-3.0**. They are downloaded by the user from their original
  sources and remain under InsightFace's non-commercial research terms (see
  [`THIRD_PARTY.md`](../../THIRD_PARTY.md) §2.1).
- No warranty is provided; see AGPL-3.0 §§15–17.

## Updating from upstream

When pulling a newer Deep-Live-Cam release:

1. Copy the changed `modules/` files from the chosen upstream commit (never
   the UI/metadata/CLI files).
2. Re-apply the modifications above (`modules.*` → `dlc.modules.*`, `paths.py`,
   model-path changes, ffmpeg/ffprobe wiring, `core.py` shim, lazy sklearn,
   `globals.py` extras, detection-threshold fallback, `processors/frame/core.py`
   parameters).
3. Keep `faceswap/dlc/LICENSE` in sync with the upstream `LICENSE`, update the
   commit/version in this README, `THIRD_PARTY.md` and `CHANGELOG.md`.
4. Re-run the face-swap smoke tests (`faceswap/tools/`).
