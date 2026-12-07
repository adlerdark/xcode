"""Hardware detection: find every GPU that can encode video, so Xcode works on any machine without setup.

Each usable encoder is a dict:
  {"id", "kind": vaapi|nvenc|cpu, "name", "detail", "ok", "error",
   "device" (vaapi render node), "driver" (LIBVA driver), "index" (NVIDIA GPU number),
   "codecs": [hevc, h264, av1], "hevc10", "low_power" (VAAPI encodes only via the low-power entrypoint),
   "opencl" (VAAPI frames can be tone-mapped on the GPU with OpenCL)}
Every candidate is confirmed with a real test encode, not just listed.
"""
import asyncio
import glob
import logging
import os
import re
import shutil
import time


log = logging.getLogger("xcode")

JF = "/usr/lib/jellyfin-ffmpeg"
VAINFO = f"{JF}/vainfo" if os.path.exists(f"{JF}/vainfo") else "vainfo"   # sees jellyfin-ffmpeg's bundled drivers
VENDORS = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA"}
DRIVERS = {"Intel": ["iHD", "i965"], "AMD": ["radeonsi"]}
SOFTWARE = {"hevc": "libx265", "h264": "libx264", "av1": "libsvtav1"}
CPU = {"id": "cpu", "kind": "cpu", "name": "Software (CPU)", "detail": "libx265 / libx264 / SVT-AV1 — works everywhere, much slower",
       "ok": True, "error": None, "codecs": ["hevc", "h264", "av1"], "hevc10": True}

state = {"detected": [], "active": [], "time": None, "running": False}
_lock = asyncio.Lock()


async def _run(cmd, env=None, timeout=30):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                env={**os.environ, **(env or {})})
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"timed out after {timeout}s"
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _last_line(txt):
    lines = [l for l in txt.strip().splitlines() if l.strip()]
    return lines[-1].strip() if lines else ""


async def _test_encode(args, env=None, pre=()):
    """Encode a fraction of a second of test pattern; returns None on success, else the error."""
    rc, _, err = await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", *pre, "-f", "lavfi", "-i",
                             "testsrc2=s=320x240:d=0.2", *args, "-f", "null", "-"], env)
    return None if rc == 0 else (_last_line(err) or f"exit {rc}")


def _sysfs(node, f):
    try:
        return open(f"/sys/class/drm/{os.path.basename(node)}/device/{f}").read().strip()
    except OSError:
        return ""


async def _vaapi(node):
    vendor = VENDORS.get(_sysfs(node, "vendor"), "")
    if vendor == "NVIDIA":
        return None   # NVIDIA is driven through NVENC, not VAAPI
    base = os.path.basename(node)
    e = {"id": f"vaapi:{node}", "kind": "vaapi", "device": node, "driver": None, "ok": False, "error": None,
         "name": f"{vendor or 'GPU'} ({base})", "detail": "", "codecs": [], "hevc10": False,
         "low_power": False, "opencl": False}
    errors = []
    for drv in DRIVERS.get(vendor, ["iHD", "radeonsi", "i965"]):
        rc, out, err = await _run([VAINFO, "--display", "drm", "--device", node], {"LIBVA_DRIVER_NAME": drv}, 20)
        txt = out + err
        if rc != 0:
            errors.append(f"{drv}: {_last_line(txt)}")
            continue
        found = re.findall(r"VAProfile(\w+)\s*:\s*VAEntrypointEncSlice(LP)?\b", txt)
        has = lambda prof: any(p == prof for p, _ in found)
        full = lambda prof: any(p == prof and not lp for p, lp in found)
        e["driver"] = drv
        m = re.search(r"Driver version: (.*)", txt)
        e["detail"] = m.group(1).strip() if m else drv
        amd = re.search(r"for (AMD [^(]+)", e["detail"])
        if amd:
            e["name"] = f"{amd.group(1).strip()} ({base})"
        elif vendor == "Intel":
            e["name"] = f"Intel GPU ({base})"
        e["codecs"] = [c for c, prof in (("hevc", "HEVCMain"), ("h264", "H264High"), ("av1", "AV1Profile0")) if has(prof)
                       or (c == "h264" and has("H264Main"))]
        e["hevc10"] = has("HEVCMain10")
        e["low_power"] = has("HEVCMain") and not full("HEVCMain")
        break
    if not e["driver"]:
        e["error"] = "; ".join(errors) or "no VAAPI driver loads"
        return e
    if "hevc" not in e["codecs"]:
        e["error"] = "this GPU cannot encode H.265"
        return e
    env = {"LIBVA_DRIVER_NAME": e["driver"]}
    err = await _test_encode(["-vf", "format=nv12,hwupload", "-c:v", "hevc_vaapi",
                              *(["-low_power", "1"] if e["low_power"] else [])], env, ["-vaapi_device", node])
    if err:
        e["error"] = f"test encode failed: {err}"
        return e
    e["ok"] = True
    rc, _, _ = await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-init_hw_device", f"vaapi=va:{node}",
                           "-init_hw_device", "opencl=ocl@va", "-f", "lavfi", "-i", "color=s=64x64:d=0.04",
                           "-f", "null", "-"], env)
    e["opencl"] = rc == 0
    return e


async def _nvidia():
    names = []
    if shutil.which("nvidia-smi"):
        rc, out, _ = await _run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], timeout=15)
        if rc == 0:
            names = [l.strip() for l in out.splitlines() if l.strip()]
    if not names:
        names = ["NVIDIA GPU"] * len([d for d in glob.glob("/dev/nvidia[0-9]*") if re.fullmatch(r"/dev/nvidia\d+", d)])
    out = []
    for i, name in enumerate(names):
        e = {"id": f"nvenc:{i}", "kind": "nvenc", "index": i, "name": f"{name} (GPU {i})", "detail": "NVENC",
             "ok": False, "error": None, "codecs": ["hevc", "h264"], "hevc10": True}
        e["error"] = await _test_encode(["-pix_fmt", "nv12", "-c:v", "hevc_nvenc", "-gpu", str(i)])
        if e["error"]:
            e["error"] = "test encode failed: " + e["error"]
        else:
            e["ok"] = True
            if not await _test_encode(["-pix_fmt", "nv12", "-c:v", "av1_nvenc", "-gpu", str(i)]):
                e["codecs"].append("av1")
        out.append(e)
    return out


async def detect(settings):
    """Probe every GPU in the container. Safe to call again (Settings → Detect hardware)."""
    async with _lock:
        state["running"] = True
        try:
            nodes = sorted(glob.glob("/dev/dri/renderD*"))
            found = [e for e in await asyncio.gather(*(_vaapi(n) for n in nodes)) if e]
            found += await _nvidia()
            found.append(dict(CPU))
            state.update(detected=found, time=time.time())
            apply(settings)
            for e in found:
                log.info("Hardware: %-28s %s", e["name"], "OK" + (" (in use)" if e in state["active"] else "")
                         if e["ok"] else f"not usable: {e['error']}")
        finally:
            state["running"] = False
    return state


def apply(settings):
    """Choose the encoders to use. settings['encoders'] is 'auto' (every working GPU, else the CPU) or a list of ids."""
    ok = [e for e in state["detected"] if e["ok"]]
    want = settings.get("encoders", "auto")
    chosen = [e for e in ok if e["id"] in want] if isinstance(want, list) else []
    if not chosen:
        chosen = [e for e in ok if e["kind"] != "cpu"] or [e for e in ok if e["kind"] == "cpu"]
    state["active"] = chosen
    return chosen


def encoder_name(preset, enc):
    codec = (preset["video"].get("encoder") or "hevc_vaapi").split("_")[0]
    if enc["kind"] == "cpu":
        return SOFTWARE.get(codec, "libx265")
    return f"{codec}_{enc['kind']}"


def env_for(enc):
    return {"LIBVA_DRIVER_NAME": enc["driver"]} if enc.get("driver") else {}


def public():
    return {k: state[k] for k in ("detected", "time", "running")} | {"active": [e["id"] for e in state["active"]]}
