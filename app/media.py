"""Probing, preset rules (what to convert and at what bitrate) and ffmpeg command building."""
import asyncio
import copy
import json
import os
import re
import time
from pathlib import Path

TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
TAG_KEY = "XCODE"
LEGACY_TAG_KEYS = ["CONVERTUI"]   # written by the app under its old name; still recognised
PROBE_VERSION = 2   # bump when probe() learns new fields, so cached rows get re-probed

# Size classes for the "relative" bitrate mode, chosen by output width so scope films
# (e.g. 3840x1600, 1920x800) land in the right class.
SIZE_CLASSES = [("2160", 3000), ("1080", 1700), ("720", 1100), ("sd", 0)]

# HDR -> SDR tone-mapping with jellyfin-ffmpeg, using Jellyfin's own settings. Both filters apply Dolby Vision
# metadata, so DV profile 5 (no HDR10 base) is tone-mapped correctly too.
#   GPU: VAAPI frames mapped to OpenCL, tone-mapped there, mapped back for the VAAPI encoder.
#   CPU (fallback): tonemapx, a SIMD-optimised filter about as fast as the GPU encoder on this machine.
TONEMAP_ARGS = "p=bt709:t=bt709:m=bt709:tonemap={algo}:peak=100:desat=0"
GPU_TONEMAP = ("hwmap=derive_device=opencl,tonemap_opencl=format=nv12:" + TONEMAP_ARGS +
               ",hwmap=derive_device=vaapi:reverse=1")
# tonemapx asserts on Dolby Vision with nv12 output (jellyfin-ffmpeg 8.1.3), so it works yuv420p10le -> yuv420p.
CPU_TONEMAP = "format=yuv420p10le,tonemapx=format=yuv420p:" + TONEMAP_ARGS
# Software encoder speed: "fast" x265 is still ~5-10x slower than a GPU; SVT-AV1 preset 8 is similar.
SOFTWARE_PRESETS = {"libx265": "fast", "libx264": "medium", "libsvtav1": "8"}
TONEMAP_ALGOS = ["bt2390", "hable", "mobius", "reinhard", "clip"]

# Every preset is merged over this, so presets only need the keys they change.
# These defaults are the "standard" preset.
PRESET_DEFAULTS = {
    "id": "",
    "name": "",
    "description": "",
    "match": {
        "extensions": ["mp4", "m4a", "m4v", "mkv", "wmv", "avi", "mpeg", "ts", "mov"],
        "skip_name_regex": r"sample\.(mp4|m4v|mkv|wmv|avi|mpeg|m4a|ts|mov)$",
        "skip_codecs": [],            # source video codecs never touched (e.g. "av1")
        "min_source_kbps": 0,         # skip sources at/below this bitrate (0 = off)
        "hevc_mode": "skip",          # skip | reencode_above
        "hevc_min_kbps": 6000,        # HEVC_MIN_KBPS
    },
    "bitrate": {
        "mode": "tiers",              # tiers (fixed rules below) | relative (target = source video bitrate × factor)
        # ---- relative mode: factor by source codec, clamped to a floor/cap by output size class
        "rel_factor_hevc": 0.6,       # HEVC/AV1/VP9 sources: already efficient, so a gentler cut
        "rel_factor_other": 0.4,      # H.264, MPEG-2, VC-1...: HEVC needs roughly half the bits
        "rel_floor_2160": 8000, "rel_cap_2160": 20000,
        "rel_floor_1080": 3000, "rel_cap_1080": 8000,
        "rel_floor_720": 1800, "rel_cap_720": 4000,
        "rel_floor_sd": 900, "rel_cap_sd": 2000,
        "rel_round_kbps": 100,
        "rel_min_reduction_percent": 15,  # skip when the target would not cut the video bitrate by at least this
        # ---- tiers mode
        "low_threshold_kbps": 5000,   # sources at/below this get scaled by low_factor
        "low_factor": 0.7,
        "low_round_kbps": 100,        # round the scaled target to this step
        "low_min_kbps": 250,
        "maxrate_factor": 1.25,
        "bufsize_factor": 2.0,
        "default_target_kbps": 4000,  # everything above the threshold (or unknown bitrate)
        "default_maxrate_kbps": 5000,
        "default_bufsize_kbps": 9000,
        "hevc_target_kbps": 4000,     # HEVC sources re-encoded because they are above hevc_min_kbps
        "hevc_maxrate_kbps": 5000,
        "hevc_bufsize_kbps": 9000,
    },
    "video": {
        "encoder": "hevc_vaapi",
        "compression_level": 3,
        "bf": 0,
        "max_fps": 30,                # 0 = keep source frame rate
        "max_height": 0,              # 0 = keep resolution, e.g. 1080 downscales 4K
        "hw_decode": True,
        "hw_decode_codecs": ["h264", "hevc", "vp8", "vp9", "av1", "mpeg2video"],
        "cpu_fallback": True,
        "bit_depth": "8",             # 8 | auto (10-bit output for 10-bit sources). HDR kept = always 10-bit.
        "hdr": "keep",                # HDR sources: keep (10-bit, HDR metadata kept) | tonemap (to SDR) | skip
        "tonemap_algo": "bt2390",     # bt2390 (Jellyfin default) | hable | mobius | reinhard | clip
        "dolby_vision": "keep",       # DV sources (when hdr=keep): keep (re-inject DV metadata, mkv only)
                                      #   | drop (HDR10 base only) | skip
        "extra_args": "",             # appended before the output file
    },
    "audio": {
        "streams": "first",           # first | all
        "copy_codecs": ["aac", "ac3", "eac3"],   # "*" = copy every codec
        "fallback_codec": "aac",
        "fallback_bitrate": "192k",
    },
    "subtitles": "text",              # drop | text (text subs kept; mp4 -> mov_text) | all (mkv only)
    "output": {
        "container": "mp4",           # mp4 | mkv
        "faststart": True,
        "keep_metadata": True,
        "tag": True,                  # write a CONVERTUI tag so outputs are recognised later
    },
    "replace": {
        "mode": "replace",            # replace | sidecar | subfolder
        "sidecar_suffix": ".h265",
        "subfolder": "h265",
        "min_savings_percent": 5,     # keep the original if the result saves less than this
        "duration_tolerance_s": 2.0,  # output duration must match the source within this (or 1%)
        "preserve_mtime": True,
    },
}


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def normalize_preset(p: dict) -> dict:
    p = deep_merge(PRESET_DEFAULTS, p)
    p["match"]["extensions"] = [e.lower().lstrip(".") for e in p["match"]["extensions"] if e]
    if p["output"]["container"] not in ("mp4", "mkv"):
        raise ValueError("output.container must be mp4 or mkv")
    if p["replace"]["mode"] not in ("replace", "sidecar", "subfolder"):
        raise ValueError("replace.mode must be replace, sidecar or subfolder")
    if p["match"]["hevc_mode"] not in ("skip", "reencode_above"):
        raise ValueError("match.hevc_mode must be skip or reencode_above")
    if p["audio"]["streams"] not in ("first", "all"):
        raise ValueError("audio.streams must be first or all")
    if p["subtitles"] not in ("drop", "text", "all"):
        raise ValueError("subtitles must be drop, text or all")
    if p["bitrate"]["mode"] not in ("tiers", "relative"):
        raise ValueError("bitrate.mode must be tiers or relative")
    if str(p["video"]["bit_depth"]) not in ("8", "auto"):
        raise ValueError("video.bit_depth must be 8 or auto")
    p["video"]["bit_depth"] = str(p["video"]["bit_depth"])
    if p["video"]["hdr"] not in ("keep", "tonemap", "skip"):
        raise ValueError("video.hdr must be keep, tonemap or skip")
    if p["video"]["dolby_vision"] not in ("keep", "drop", "skip"):
        raise ValueError("video.dolby_vision must be keep, drop or skip")
    if p["video"]["tonemap_algo"] not in TONEMAP_ALGOS:
        raise ValueError("video.tonemap_algo must be one of " + ", ".join(TONEMAP_ALGOS))
    if p["match"]["skip_name_regex"]:
        re.compile(p["match"]["skip_name_regex"])
    return p


# ---------------------------------------------------------------- probing
async def run(cmd, timeout=120):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"timed out after {timeout}s")
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _num(v, cast=float):
    try:
        x = cast(v)
        return x if x == x else None  # NaN
    except (TypeError, ValueError):
        return None


def _rate(s):
    if not s or "/" not in s:
        return _num(s)
    a, b = s.split("/", 1)
    a, b = _num(a), _num(b)
    return a / b if a and b else None


def _stream_kbps(s):
    """A stream's bitrate in kbps: ffprobe's bit_rate, else mkvmerge's BPS statistics tag."""
    b = _num(s.get("bit_rate"), int)
    if not b:
        tags = {k.upper(): v for k, v in (s.get("tags") or {}).items()}
        b = _num(tags.get("BPS") or tags.get("BPS-ENG"), int)
    return b // 1000 if b and b > 0 else None


def _video_kbps(v, others, total_kbps):
    """Bitrate of the video stream alone. Movies often carry several lossless audio tracks, so the
    file's total bitrate overstates the video by several Mbps."""
    k = _stream_kbps(v)
    if k:
        return k
    if not total_kbps:
        return None
    rest = sum(_stream_kbps(s) or 0 for s in others)
    return total_kbps - rest if 0 < rest < total_kbps else total_kbps


async def _first_frame_has_dovi(path):
    try:
        rc, out, _ = await run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                                "-show_entries", "frame_side_data=side_data_type", "-of", "compact", path], timeout=60)
    except Exception:
        return False
    return rc == 0 and "Dolby Vision" in out


async def probe(path: str) -> dict:
    """ffprobe a file once and return the fields we care about (plus file stat)."""
    st = os.stat(path)
    rec = {"path": path, "dir": os.path.dirname(path), "name": os.path.basename(path), "size": st.st_size,
           "mtime": st.st_mtime, "probed_at": time.time(), "probe_error": None, "tagged": 0}
    try:
        rc, out, err = await run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
                                  "-show_streams", path], timeout=90)
        if rc != 0:
            raise RuntimeError(err.strip().splitlines()[-1] if err.strip() else f"ffprobe exit {rc}")
        data = json.loads(out or "{}")
    except Exception as e:
        rec["probe_error"] = str(e)[:500]
        return rec
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    video = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    dur = _num(fmt.get("duration"))
    if video:
        v = video[0]
        fps = _rate(v.get("r_frame_rate"))
        if not fps or fps > 500:
            fps = _rate(v.get("avg_frame_rate"))
        rec.update(codec=v.get("codec_name"), width=v.get("width"), height=v.get("height"),
                   fps=round(fps, 3) if fps else None, vindex=v.get("index"), pix_fmt=v.get("pix_fmt"))
        dur = dur or _num(v.get("duration"))
    br = _num(fmt.get("bit_rate"), int)
    if br and br > 0:
        rec["bitrate_kbps"] = br // 1000
    elif dur and dur > 0:
        rec["bitrate_kbps"] = int(st.st_size * 8 / dur / 1000)
    rec["duration"] = dur
    rec["probe_version"] = PROBE_VERSION
    if video:
        v = video[0]
        rec["video_kbps"] = _video_kbps(v, audio + subs, rec.get("bitrate_kbps"))
        prim, trc, space = v.get("color_primaries"), v.get("color_transfer"), v.get("color_space")
        rec.update(color_primaries=prim, color_transfer=trc, color_space=space)
        dv = next((sd for sd in v.get("side_data_list") or [] if "DOVI" in (sd.get("side_data_type") or "")), None)
        if dv:
            rec["dv_profile"] = _num(dv.get("dv_profile"), int)
        elif v.get("codec_name") == "hevc" and "10" in (v.get("pix_fmt") or "") and trc in (None, "smpte2084", "unknown"):
            # Some remuxes carry Dolby Vision RPUs without the container-level DV record: check the first frame.
            if await _first_frame_has_dovi(path):
                dv = True
                # Profile 8 keeps an HDR10-compatible base (PQ transfer); profile 5 does not signal one.
                rec["dv_profile"] = 8 if trc == "smpte2084" else 5
        rec["hdr"] = "dv" if dv else "hdr10" if trc == "smpte2084" else "hlg" if trc == "arib-std-b67" else None
    rec["audio"] = json.dumps([a.get("codec_name") for a in audio])
    rec["subs"] = json.dumps([s.get("codec_name") for s in subs])
    tags = {k.upper(): v for k, v in (fmt.get("tags") or {}).items()}
    comment = str(tags.get("COMMENT", "")).lower()
    if any(k in tags for k in [TAG_KEY] + LEGACY_TAG_KEYS) or "xcode" in comment or "convertui" in comment:
        rec["tagged"] = 1
    return rec


# ---------------------------------------------------------------- planning
def is_video_name(name: str, preset: dict) -> bool:
    return name.rsplit(".", 1)[-1].lower() in preset["match"]["extensions"] if "." in name else False


def plan(preset: dict, info: dict, force: bool = False) -> dict:
    """Decide what to do with a probed file. Returns {action: convert|skip|unknown, reason, target...}."""
    m, b = preset["match"], preset["bitrate"]
    name = info.get("name") or os.path.basename(info.get("path", ""))
    if not is_video_name(name, preset):
        return {"action": "skip", "reason": "extension not in preset"}
    if not force and m["skip_name_regex"] and re.search(m["skip_name_regex"], name, re.I):
        return {"action": "skip", "reason": "matches skip pattern (sample)"}
    if info.get("probe_error"):
        return {"action": "error", "reason": "probe failed: " + info["probe_error"]}
    if not info.get("probed_at"):
        return {"action": "unknown", "reason": "not probed yet"}
    codec, kbps = info.get("codec"), info.get("bitrate_kbps")
    if not codec:
        return {"action": "skip", "reason": "no video stream"}
    if not force and info.get("tagged"):
        return {"action": "skip", "reason": "already converted (tagged)"}
    if not force and codec in m["skip_codecs"]:
        return {"action": "skip", "reason": f"{codec} is in skip list"}

    if preset["bitrate"]["mode"] == "relative":
        pl = _relative_plan(preset, info, force)
    else:
        pl = _tier_plan(preset, info, force)
    if pl["action"] != "convert":
        return pl
    hp = hdr_plan(preset, info)
    if "skip" in hp:
        return {"action": "skip", "reason": hp["skip"]}
    if hp:
        pl.update({k: v for k, v in hp.items() if k != "note"})
        pl["reason"] += f"; {hp['note']}"
    return pl


def _tier(t, mx, bf, why):
    return {"action": "convert", "reason": why, "target_kbps": int(t), "maxrate_kbps": int(mx), "bufsize_kbps": int(bf)}


def _tier_plan(preset, info, force):
    """Tier rules: fixed caps, scaled-down low bitrates, optional HEVC re-encode."""
    m, b = preset["match"], preset["bitrate"]
    codec, kbps = info.get("codec"), info.get("bitrate_kbps")
    if codec == "hevc":
        if not force:
            if m["hevc_mode"] == "skip":
                return {"action": "skip", "reason": "already H.265"}
            if kbps is None:
                return {"action": "skip", "reason": "H.265, bitrate unknown"}
            if kbps <= m["hevc_min_kbps"]:
                return {"action": "skip", "reason": f"H.265 at {kbps} kbps (≤ {m['hevc_min_kbps']})"}
        return _tier(b["hevc_target_kbps"], b["hevc_maxrate_kbps"], b["hevc_bufsize_kbps"],
                     f"H.265 at {kbps} kbps → re-encode")
    if not force and m["min_source_kbps"] and kbps is not None and kbps <= m["min_source_kbps"]:
        return {"action": "skip", "reason": f"{kbps} kbps ≤ minimum {m['min_source_kbps']}"}
    if kbps is not None and kbps <= b["low_threshold_kbps"]:
        step = max(1, int(b["low_round_kbps"] or 1))
        t = round(kbps * b["low_factor"] / step) * step
        t = max(t, b["low_min_kbps"])
        return _tier(t, t * b["maxrate_factor"], t * b["bufsize_factor"],
                     f"{codec} {kbps} kbps ≤ {b['low_threshold_kbps']} → ×{b['low_factor']}")
    return _tier(b["default_target_kbps"], b["default_maxrate_kbps"], b["default_bufsize_kbps"],
                 f"{codec} {kbps if kbps is not None else '?'} kbps → standard cap")


def size_class(preset, info):
    """Size class of the output (after any downscale), by width."""
    w, h = info.get("width") or 0, info.get("height") or 0
    max_h = int(preset["video"].get("max_height") or 0)
    if max_h and h > max_h:
        w = w * max_h / h
    return next(name for name, min_w in SIZE_CLASSES if w >= min_w)


def _relative_plan(preset, info, force):
    """Target = video bitrate × a factor for the source codec, kept within the size class's floor and cap."""
    m, b = preset["match"], preset["bitrate"]
    codec = info.get("codec")
    vk = info.get("video_kbps") or info.get("bitrate_kbps")
    if codec == "hevc" and not force and m["hevc_mode"] == "skip":
        return {"action": "skip", "reason": "already H.265"}
    cls = size_class(preset, info)
    floor, cap = b[f"rel_floor_{cls}"], b[f"rel_cap_{cls}"]
    label = "4K" if cls == "2160" else cls.upper() if cls == "sd" else cls + "p"

    def out(t, why):
        step = max(1, int(b["rel_round_kbps"] or 1))
        t = max(step, round(t / step) * step)
        return _tier(t, t * b["maxrate_factor"], t * b["bufsize_factor"], why)

    if vk is None:
        return out(cap, f"{codec}, bitrate unknown → {label} cap")
    if not force and m["min_source_kbps"] and vk <= m["min_source_kbps"]:
        return {"action": "skip", "reason": f"{vk} kbps ≤ minimum {m['min_source_kbps']}"}
    factor = b["rel_factor_hevc"] if codec in ("hevc", "av1", "vp9") else b["rel_factor_other"]
    t = min(max(vk * factor, floor), cap)
    min_red = float(b["rel_min_reduction_percent"] or 0)
    if not force and t > vk * (1 - min_red / 100):
        return {"action": "skip",
                "reason": f"{codec} video {vk} kbps is already near the {label} target ({int(t)} kbps; < {min_red:g}% saving)"}
    clamp = " (floor)" if t == floor and vk * factor < floor else " (cap)" if t == cap and vk * factor > cap else ""
    return out(t, f"{codec} video {vk} kbps × {factor:g} → {label}{clamp}")


def expected_output_hdr(info, pl):
    """The HDR kind the converted file should probe as (None = SDR)."""
    if pl.get("hdr_action") != "keep":
        return None
    if pl.get("dv_action") == "keep":
        return "dv"
    if info.get("hdr") != "dv":
        return info.get("hdr")
    return "hlg" if info.get("color_transfer") == "arib-std-b67" else "hdr10"


def hdr_plan(preset, info):
    """What happens to HDR / Dolby Vision. {} for SDR; {"skip": reason}; or
    {"hdr": kind, "hdr_action": keep|tonemap, "dv_action": keep|drop|None, "note": text}."""
    kind = info.get("hdr")
    if not kind:
        return {}
    v, o = preset["video"], preset["output"]
    mode = v["hdr"]
    names = {"dv": "Dolby Vision", "hdr10": "HDR10", "hlg": "HLG"}
    if mode == "skip":
        return {"skip": f"{names[kind]} source (preset skips HDR)"}
    prof = info.get("dv_profile")
    dvname = f"Dolby Vision profile {prof}" if prof else "Dolby Vision"
    if mode == "tonemap":
        return {"hdr": kind, "hdr_action": "tonemap", "dv_action": "drop" if kind == "dv" else None,
                "note": f"{names[kind]} → SDR (tone-mapped)"}
    if kind != "dv":
        return {"hdr": kind, "hdr_action": "keep", "dv_action": None, "note": f"{names[kind]} kept"}
    dvm = v["dolby_vision"]
    if dvm == "skip":
        return {"skip": f"{dvname} (preset skips Dolby Vision)"}
    if dvm == "keep":
        why = []
        if o["container"] != "mkv":
            why.append("needs mkv output")
        max_h = int(v.get("max_height") or 0)
        if max_h and (info.get("height") or 0) > max_h:
            why.append("downscaling")
        if v.get("max_fps") and info.get("fps") and info["fps"] > v["max_fps"] + 0.01:
            why.append("frame-rate change")
        if not why:
            return {"hdr": kind, "hdr_action": "keep", "dv_action": "keep", "note": f"{dvname} kept"}
        if prof == 5:
            return {"skip": f"{dvname} can't be kept ({', '.join(why)}) and has no HDR10 base"}
        return {"hdr": kind, "hdr_action": "keep", "dv_action": "drop",
                "note": f"{dvname} dropped ({', '.join(why)}); HDR10 base kept"}
    if prof == 5:
        return {"skip": f"{dvname} has no HDR10 base; it can only be kept, not dropped"}
    return {"hdr": kind, "hdr_action": "keep", "dv_action": "drop", "note": f"{dvname} dropped; HDR10 base kept"}


def estimate_output_bytes(p: dict, info: dict, preset: dict = None):
    if p.get("action") != "convert" or not info.get("duration"):
        return None
    audio_kbps = 192
    a = (preset or {}).get("audio") or {}
    if a.get("streams") == "all" and "*" in (a.get("copy_codecs") or []):
        # everything but the video is copied: keep its share of the source bitrate
        total, vk = info.get("bitrate_kbps"), info.get("video_kbps")
        if total and vk and total > vk:
            audio_kbps = total - vk
    return int((p["target_kbps"] + audio_kbps) * 1000 / 8 * info["duration"])


# ---------------------------------------------------------------- paths
def output_paths(preset: dict, src: str):
    """Return (final_path, temp_path) for a source file."""
    d, name = os.path.split(src)
    stem = name.rsplit(".", 1)[0]
    ext = preset["output"]["container"]
    r = preset["replace"]
    if r["mode"] == "replace":
        final = os.path.join(d, f"{stem}.{ext}")
    elif r["mode"] == "sidecar":
        final = os.path.join(d, f"{stem}{r['sidecar_suffix']}.{ext}")
    else:
        final = os.path.join(d, r["subfolder"] or "h265", f"{stem}.{ext}")
    tmp = os.path.join(os.path.dirname(final), f".{stem}.xcode.part.{ext}")
    return final, tmp


def legacy_temp_path(tmp):
    """Temp name used before the rename to Xcode (for cleaning up jobs interrupted across the switch)."""
    return tmp.replace(".xcode.part.", ".convertui.part.")


# ---------------------------------------------------------------- ffmpeg
def output_is_10bit(preset, info, pl):
    if pl.get("hdr_action") == "keep":
        return True
    if pl.get("hdr_action") == "tonemap":
        return False
    return preset["video"]["bit_depth"] == "auto" and "10" in (info.get("pix_fmt") or "")


def build_ffmpeg(preset: dict, info: dict, pl: dict, src: str, dst: str, mode: str, enc: dict, tag: str):
    """mode: "hw" (decode on the GPU too) or "cpu" (decode in software). enc: an encoder from hw.state["active"]."""
    import hw
    v, a, o = preset["video"], preset["audio"], preset["output"]
    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "warning", "-progress", "pipe:1", "-nostats"]
    max_h = int(v.get("max_height") or 0)
    scale = max_h and info.get("height") and info["height"] > max_h
    ten = output_is_10bit(preset, info, pl)
    tonemap = pl.get("hdr_action") == "tonemap"
    algo = v.get("tonemap_algo") or "bt2390"
    kind, device = enc["kind"], enc.get("device")
    hwdec = mode == "hw" and kind != "cpu"
    sw_chain = (f"scale=-2:{max_h}," if scale else "") + (CPU_TONEMAP.format(algo=algo) + "," if tonemap else "")
    if kind == "vaapi":
        fmt = "p010" if ten else "nv12"
        if hwdec and tonemap:
            cmd += ["-init_hw_device", f"vaapi=va:{device}", "-init_hw_device", "opencl=ocl@va", "-filter_hw_device", "ocl",
                    "-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi", "-i", src]
            vf = (f"scale_vaapi=w=-2:h={max_h}:format=p010," if scale else "") + GPU_TONEMAP.format(algo=algo)
        elif hwdec:
            cmd += ["-hwaccel", "vaapi", "-hwaccel_device", device, "-hwaccel_output_format", "vaapi", "-i", src]
            vf = f"scale_vaapi=w=-2:h={max_h}:format={fmt}" if scale else f"scale_vaapi=format={fmt}"
        else:
            cmd += ["-vaapi_device", device, "-i", src]
            vf = sw_chain + f"format={fmt},hwupload"
    elif kind == "nvenc":
        fmt = "p010le" if ten else "nv12"
        if hwdec:   # tone-mapping always takes the software-decode path on NVIDIA
            cmd += ["-hwaccel", "cuda", "-hwaccel_device", str(enc.get("index", 0)), "-hwaccel_output_format", "cuda", "-i", src]
            vf = f"scale_cuda=w=-2:h={max_h}:format={fmt}" if scale else f"scale_cuda=format={fmt}"
        else:
            cmd += ["-i", src]
            vf = sw_chain + f"format={fmt}"
    else:
        cmd += ["-i", src]
        vf = sw_chain + ("format=yuv420p10le" if ten else "format=yuv420p")
    vidx = info.get("vindex")
    cmd += ["-map", f"0:{vidx}" if vidx is not None else "0:v:0"]

    acodecs = json.loads(info.get("audio") or "[]")
    copy_set = set(a["copy_codecs"])
    if acodecs:
        if a["streams"] == "first":
            cmd += ["-map", "0:a:0"]
            chosen = acodecs[:1]
        else:
            cmd += ["-map", "0:a"]
            chosen = acodecs
        for i, c in enumerate(chosen):
            if "*" in copy_set or c in copy_set:
                cmd += [f"-c:a:{i}", "copy"]
            else:
                cmd += [f"-c:a:{i}", a["fallback_codec"], f"-b:a:{i}", a["fallback_bitrate"]]

    scodecs = json.loads(info.get("subs") or "[]")
    mode = preset["subtitles"]
    if mode != "drop" and scodecs:
        if mode == "all" and o["container"] == "mkv":
            cmd += ["-map", "0:s", "-c:s", "copy"]
        else:
            for i, c in enumerate(scodecs):
                if c in TEXT_SUBS:
                    cmd += ["-map", f"0:s:{i}"]
            if any(c in TEXT_SUBS for c in scodecs):
                cmd += ["-c:s", "mov_text" if o["container"] == "mp4" else "copy"]
    if o["container"] == "mkv" and mode != "drop":
        cmd += ["-map", "0:t?", "-c:t", "copy"]   # fonts for ASS subtitles

    encoder = hw.encoder_name(preset, enc)
    cmd += ["-vf", vf, "-c:v", encoder,
            "-b:v", f"{pl['target_kbps']}k", "-maxrate", f"{pl['maxrate_kbps']}k", "-bufsize", f"{pl['bufsize_kbps']}k"]
    if ten and encoder in ("hevc_vaapi", "hevc_nvenc"):
        cmd += ["-profile:v", "main10"]
    if kind == "vaapi" and enc.get("low_power"):
        cmd += ["-low_power", "1"]
    if kind == "nvenc":
        cmd += ["-gpu", str(enc.get("index", 0)), "-rc", "vbr", "-preset", "p5"]
    if kind == "cpu":
        cmd += ["-preset", SOFTWARE_PRESETS.get(encoder, "medium")]
        if encoder == "libx265":
            cmd += ["-x265-params", "log-level=error"]
    if pl.get("hdr_action") == "keep":
        for opt, key in (("-color_primaries", "color_primaries"), ("-color_trc", "color_transfer"),
                         ("-colorspace", "color_space")):
            if info.get(key) and info[key] != "unknown":
                cmd += [opt, info[key]]
    elif tonemap:
        cmd += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    if not pl.get("hdr_action") == "keep" and encoder == "hevc_vaapi":
        cmd += ["-sei", "a53_cc"]   # no HDR mastering/light-level SEI in SDR output
    if kind == "vaapi" and v.get("compression_level") not in (None, ""):   # VAAPI-specific speed/quality knob
        cmd += ["-compression_level", str(v["compression_level"])]
    if kind != "cpu" and v.get("bf") not in (None, ""):   # software encoders keep their own B-frame choice
        cmd += ["-bf", str(v["bf"])]
    if v.get("max_fps") and info.get("fps") and info["fps"] > v["max_fps"] + 0.01:
        cmd += ["-r", str(v["max_fps"])]
    if o["keep_metadata"]:
        cmd += ["-map_metadata", "0", "-map_chapters", "0"]
    else:
        cmd += ["-map_metadata", "-1"]
    if o["container"] == "mp4":
        flags = ["+faststart"] if o["faststart"] else []
        if o["tag"]:
            flags.append("+use_metadata_tags")
        if flags:
            cmd += ["-movflags", "".join(flags)]
        cmd += ["-tag:v", "hvc1"]   # Apple/Plex friendly HEVC tag
    if o["tag"]:
        cmd += ["-metadata", f"{TAG_KEY}={tag}"]
    if v.get("extra_args"):
        import shlex
        cmd += shlex.split(v["extra_args"])
    cmd += ["-f", "mp4" if o["container"] == "mp4" else "matroska", dst]
    return cmd


def hw_eligible(preset, info, enc=None, pl=None):
    """Whether to try decoding on the GPU first with this encoder."""
    v = preset["video"]
    if not (v.get("hw_decode") and info.get("codec") in set(v["hw_decode_codecs"])):
        return False
    if enc is None:
        return True
    if enc["kind"] == "cpu":
        return False
    if pl and pl.get("hdr_action") == "tonemap":   # GPU tone-mapping is VAAPI + OpenCL only
        return enc["kind"] == "vaapi" and bool(enc.get("opencl"))
    return True


def attempts(preset, info, pl, enc):
    """The ffmpeg tries for one job, in order: [(mode, label)]."""
    if enc["kind"] == "cpu":
        return [("sw", "software encode on the CPU")]
    out = []
    if hw_eligible(preset, info, enc, pl):
        out.append(("hw", f"GPU decode + encode on {enc['name']}"))
    if not out or preset["video"].get("cpu_fallback", True):
        out.append(("cpu", f"CPU decode, encode on {enc['name']}"))
    return out
