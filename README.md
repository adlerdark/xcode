# Xcode

A web UI and background queue for batch-converting video to H.265 on the GPU (Intel, AMD or NVIDIA,
detected automatically) or the CPU, including 4K HDR10 and Dolby Vision films.

Conversions run on the server, so closing the browser doesn't stop them. Reopen the page to see live progress.
If the container restarts, the interrupted job goes back in the queue and starts again from the beginning.

## Run

```bash
docker compose up -d --build        # open http://<server>:8484
```

Set `MEDIA_DIR` (in `.env` or the shell) to your library folder, or create a `docker-compose.override.yml`
for more mounts and settings; compose merges it automatically.

Portainer: build once with `docker build -t xcode:latest .`, then paste `deploy/portainer-stack.yml`.

| Container path | Purpose |
|---|---|
| `/media`, `/media0`, … | Your libraries. Every `/media*` folder is picked up; or list them in `MEDIA_ROOTS`. |
| `/config` | `settings.json`, `presets/`, `xcode.db`, `logs/app.log`, `logs/jobs/<id>.log` |
| `/dev/dri` | Intel / AMD GPU. The entrypoint adds the device's group (render) to the runtime user. |

Optional: `AUTH_USER` / `AUTH_PASS` for HTTP basic auth.

## Hardware

Nothing to configure. Each time it starts, Xcode tests every GPU in the container with a short test encode and uses
every one that works:

| GPU | How | Pass it in |
|---|---|---|
| Intel (6th gen / Skylake and newer for H.265), Arc | VAAPI, `iHD` driver (`i965` for older) | `devices: [/dev/dri:/dev/dri]` |
| AMD Radeon | VAAPI, `radeonsi` driver | `devices: [/dev/dri:/dev/dri]` |
| NVIDIA (GTX 950 / Pascal and newer for H.265) | NVENC + CUDA decode | the NVIDIA Container Toolkit and the `deploy:` block in the compose file |
| none | software: libx265 (or libx264, SVT-AV1) | nothing; works everywhere, but 5–10× slower |

With several GPUs, each job goes to the least busy one, so set *Parallel conversions* to at least the number of GPUs.
**Settings → Hardware** lists what was found and why a GPU isn't usable, and lets you pick GPUs by hand instead.
*Detect hardware* tests again without restarting. HDR tone-mapping runs on the GPU when it supports OpenCL
(Intel); otherwise it runs on the CPU, while encoding still uses the GPU.

## How a file is converted

1. Probe it again with ffprobe and apply the preset rules. It may be skipped (already H.265, a sample file, below a threshold…).
2. Check that there is enough free disk space for the estimated output.
3. Encode to a hidden temp file `.<name>.xcode.part.mp4` beside the source. Decoding on the GPU is tried first,
   with CPU decode (still encoding on the GPU) as the fallback.
4. **Verify** the output: it must have a video stream and match the source's length within the tolerance.
5. If the result isn't at least *min savings %* smaller, discard it and keep the original ("Kept original").
6. If the source changed while it was being encoded, discard the result.
7. Move the original to `<root>/.xcode-trash/<date>/…` (or delete it, if you choose that in Settings).
   Put the new file in its place, keeping the original's permissions and modified date.
8. Tag the output `XCODE=<preset>@<date>` so it is recognised later, and record it in History.

History → **Undo** puts the original back from the trash for as long as it's still there.
Trash is emptied after 7 days by default.

## Presets

Presets are JSON files. Only the keys you want to change are needed, and everything else falls back to the
defaults (see `PRESET_DEFAULTS` in `app/media.py`; they are the **H.265 — standard** preset). Import presets in the UI (Presets → Import), or put
`.json` files in `config/presets/`.

```json
{
  "name": "1080p, 3M cap, re-encode fat HEVC",
  "match":   { "hevc_mode": "reencode_above", "hevc_min_kbps": 8000, "skip_codecs": ["av1"] },
  "bitrate": { "default_target_kbps": 3000, "default_maxrate_kbps": 4000, "default_bufsize_kbps": 6000 },
  "video":   { "max_height": 1080 },
  "replace": { "min_savings_percent": 10 }
}
```

### Movie presets (HDR and Dolby Vision)

Two built-in presets are made for large films. Both write a new file next to the original and never replace it.

| Preset | HDR10 / HLG | Dolby Vision | Output |
|---|---|---|---|
| **Movies — keep HDR & Dolby Vision** | kept (10-bit, mastering metadata kept) | kept: profile 8 as 8, 7 becomes 8.1, 5 stays 5 | `<name>.small.mkv` |
| **Movies — HDR tone-mapped to SDR** | tone-mapped on the GPU (OpenCL, BT.2390) | all profiles tone-mapped, 5 included (DV metadata applied) | `<name>.sdr.mkv` |

They use `"bitrate": {"mode": "relative"}`: target = the source's *video* bitrate (not the whole file, which
includes lossless audio) × `rel_factor_hevc` (0.6) or × `rel_factor_other` (0.4, for H.264 and older), then
clamped to a floor and cap for the output size (4K 8–20 Mbps, 1080p 3–8 Mbps, 720p 1.8–4 Mbps, SD 0.9–2 Mbps).
A file is skipped if that would not cut its video bitrate by `rel_min_reduction_percent` (15%).
All audio tracks, subtitles, fonts and chapters are copied untouched.

Dolby Vision is kept by re-encoding the HDR10 base, then re-injecting the source's per-frame DV metadata with
`dovi_tool` and muxing with `mkvmerge` (both in the image). That needs mkv output and no downscale or frame-rate
change; otherwise the DV layer is dropped and the HDR10 base kept.

ffmpeg is **jellyfin-ffmpeg 8** (Jellyfin's build, from repo.jellyfin.org), not Ubuntu's 6.1. Tone-mapping uses
`tonemap_opencl` on the GPU, the same as Jellyfin, with the SIMD `tonemapx` filter as the CPU fallback. Both apply
Dolby Vision metadata.
Every converted HDR/DV file is checked after conversion to confirm it still probes as the HDR type it should be.

## Sending files from another app

Another app (for example [lustr](https://github.com/adlerdark/lustr)) can open Xcode in a new tab with some files
ready to convert. Xcode shows its usual Convert dialog for them, and nothing is queued until you press **Queue**.

- `POST /import`, a form (`application/x-www-form-urlencoded`) or JSON:
  - `paths`: a JSON list, or one path per line (or repeat `path`, one path each)
  - `source`: the sending app's name, shown in the dialog
  - `check=1`: only report whether Xcode can see the files, without the Convert dialog
- `GET /import?path=/media/a.mkv&path=/media/b.mp4&source=myapp` does the same for a few files.

Both redirect to `/#import=<token>`. The list is kept in memory for an hour, up to 5000 files at a time.
Paths are as **Xcode** sees them (its `/media*` folders). Files Xcode can't find are listed, along with its folders.
Sending the files from a page form, not a script, means the browser handles Xcode's login (`AUTH_USER`) by itself.
