"""Xcode: a web UI and background queue for batch H.265 transcoding (VAAPI, NVENC or software)."""
import asyncio
import base64
import csv
import io
import json
import logging
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

import hw
import media
from db import DB, _like_prefix, protected_by
from worker import Engine, fmt_size

APP_DIR = Path(__file__).parent
CONFIG = Path(os.environ.get("CONFIG_DIR", "/config"))
LOGDIR = CONFIG / "logs"
PRESET_DIR = CONFIG / "presets"
BUILTIN_PRESETS = APP_DIR / "presets"
SETTINGS_FILE = CONFIG / "settings.json"
AUTH_USER = os.environ.get("AUTH_USER", "")
AUTH_PASS = os.environ.get("AUTH_PASS", "")

for d in (CONFIG, LOGDIR, PRESET_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- logging
log = logging.getLogger("xcode")
log.setLevel(logging.INFO)
_fh = RotatingFileHandler(LOGDIR / "app.log", maxBytes=5 * 1024 ** 2, backupCount=5, encoding="utf-8")
_fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
_sh = logging.StreamHandler()
_sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
log.addHandler(_fh)
log.addHandler(_sh)


def parse_roots():
    """MEDIA_ROOTS="/media,/media0" (default: every /media* directory that exists)."""
    env = os.environ.get("MEDIA_ROOTS", "")
    paths = [p.strip().rstrip("/") for p in env.split(",") if p.strip()] if env else \
        sorted(str(p) for p in Path("/").glob("media*") if p.is_dir())
    return {os.path.basename(p) or p: os.path.realpath(p) for p in paths if os.path.isdir(p)}


DEFAULT_SETTINGS = {
    "default_preset": "standard",
    "concurrency": 1,
    "paused": False,
    "schedule": {"enabled": False, "start": "01:00", "end": "08:00"},
    "trash_mode": "trash",            # trash | delete
    "trash_retention_days": 7,
    "scan_interval_hours": 0,         # 0 = only scan on demand
    "watch_folders": [],              # [{path, preset_id, enabled}]
    "encoders": "auto",               # auto (every working GPU, else the CPU) | list of hw ids
    "job_log_retention_days": 60,
}


# Built-in presets that were renamed: old ids saved in settings, watch folders and queued jobs still work.
PRESET_RENAMES = {"script-default": "standard", "script-include-h265": "standard-hevc"}


class Config:
    def __init__(self):
        self.settings = media.deep_merge(DEFAULT_SETTINGS, self._read(SETTINGS_FILE) or {})
        s = self.settings
        renamed = s["default_preset"] in PRESET_RENAMES or any(w.get("preset_id") in PRESET_RENAMES for w in s["watch_folders"])
        s["default_preset"] = PRESET_RENAMES.get(s["default_preset"], s["default_preset"])
        for w in s["watch_folders"]:
            w["preset_id"] = PRESET_RENAMES.get(w.get("preset_id"), w.get("preset_id"))
        # Before hardware detection there was one fixed VAAPI device; detection replaces both settings.
        legacy = [k for k in ("vaapi_device", "libva_driver") if s.pop(k, None) is not None]
        if renamed or legacy:
            self.save_settings()
        self.presets = {}
        self.reload_presets()

    @staticmethod
    def _read(p: Path):
        try:
            return json.loads(p.read_text())
        except FileNotFoundError:
            return None
        except Exception as e:
            log.error("cannot read %s: %s", p, e)
            return None

    def save_settings(self):
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.settings, indent=2))
        tmp.replace(SETTINGS_FILE)

    def reload_presets(self):
        out = {}
        for src, builtin in ((BUILTIN_PRESETS, True), (PRESET_DIR, False)):
            for f in sorted(src.glob("*.json")):
                raw = self._read(f)
                if not raw:
                    continue
                try:
                    p = media.normalize_preset(raw)
                except Exception as e:
                    log.error("invalid preset %s: %s", f.name, e)
                    continue
                p["id"] = p["id"] or f.stem
                prev = out.get(p["id"])
                p["builtin"] = builtin or bool(prev and prev.get("builtin"))
                p["modified"] = not builtin and bool(prev and prev.get("builtin"))
                out[p["id"]] = p
        self.presets = out

    def preset(self, pid):
        pid = PRESET_RENAMES.get(pid, pid)
        if pid not in self.presets:
            raise KeyError(pid)
        return self.presets[pid]

    def default_preset(self):
        return self.presets.get(self.settings.get("default_preset")) or next(iter(self.presets.values()))


cfg = Config()
# The database was called convertui.db before the app was renamed: move it (and its WAL files) over once.
if not (CONFIG / "xcode.db").exists() and (CONFIG / "convertui.db").exists():
    for suffix in ("", "-wal", "-shm"):
        if (CONFIG / f"convertui.db{suffix}").exists():
            (CONFIG / f"convertui.db{suffix}").rename(CONFIG / f"xcode.db{suffix}")
db = DB(CONFIG / "xcode.db")
for _old, _new in PRESET_RENAMES.items():
    db.x("UPDATE jobs SET preset_id=? WHERE preset_id=?", (_new, _old))
ROOTS = parse_roots()
engine = Engine(db, cfg, ROOTS, LOGDIR)


@asynccontextmanager
async def lifespan(app):
    log.info("Xcode starting. Media roots: %s", ", ".join(f"{k}={v}" for k, v in ROOTS.items()) or "NONE")
    if not ROOTS:
        log.error("No media roots found. Mount folders at /media, /media0 ... or set MEDIA_ROOTS.")
    engine.start()
    yield
    await engine.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def auth(request: Request, call_next):
    if AUTH_USER and AUTH_PASS and request.url.path != "/healthz":
        ok = False
        h = request.headers.get("authorization", "")
        if h.lower().startswith("basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                ok = secrets.compare_digest(u, AUTH_USER) and secrets.compare_digest(p, AUTH_PASS)
            except Exception:
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Xcode"'})
    return await call_next(request)


@app.middleware("http")
async def static_revalidate(request: Request, call_next):
    """The page's scripts and styles: the browser asks each time whether they changed (a cheap 304 when not),
    so an updated Xcode isn't run with a copy of app.js cached from the version before."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(ValueError)
async def value_error(_, e):
    return JSONResponse({"detail": str(e)}, status_code=400)


@app.exception_handler(KeyError)
async def key_error(_, e):
    return JSONResponse({"detail": f"not found: {e}"}, status_code=404)


def preset_or_default(pid):
    return cfg.preset(pid) if pid else cfg.default_preset()


# ---------------------------------------------------------------- library
@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/roots")
def roots():
    out = []
    for name, p in ROOTS.items():
        try:
            du = shutil.disk_usage(p)
            out.append({"name": name, "path": p, "free": du.free, "total": du.total})
        except OSError as e:
            out.append({"name": name, "path": p, "error": str(e)})
    return out


def _job_index(paths):
    """Latest job per path for status badges."""
    res = {}
    paths = list(paths)
    for i in range(0, len(paths), 400):
        chunk = paths[i:i + 400]
        for r in db.q(f"SELECT id,path,status,message,progress FROM jobs WHERE path IN ({','.join('?' * len(chunk))}) "
                      "ORDER BY id", chunk):
            res[r["path"]] = r
    return res


def file_status(path, rec, preset, job, conv, prot=None):
    """One status for the UI: running|queued|protected|failed|converted|no_gain|convert|skip|unknown|error."""
    if job and job["status"] in ("running", "queued"):
        return job["status"], job.get("message") or ""
    pby = protected_by(path, prot or set())
    if pby:
        return "protected", "protected: never replaced" + ("" if pby == path else f" (folder {pby})")
    if conv:
        if conv["result"] == "converted" and conv.get("output_path") == path:
            saved = 100 * (1 - conv["out_size"] / conv["src_size"]) if conv["src_size"] else 0
            return "converted", f"converted {time.strftime('%Y-%m-%d', time.localtime(conv['finished_at']))}, {saved:.0f}% smaller"
        if conv["result"] == "no_gain":
            return "no_gain", "tried; not enough savings, original kept"
        if conv["result"] == "converted":
            return "converted", "converted (kept alongside)"
    if rec and rec.get("tagged"):
        return "converted", "converted (tagged)"
    if job and job["status"] == "failed":
        return "failed", job.get("message") or "failed"
    pl = media.plan(preset, rec or {"path": path, "name": os.path.basename(path)})
    return pl["action"], pl["reason"]


@app.get("/api/browse")
def browse(path: str, preset: str = ""):
    p = preset_or_default(preset)
    d = engine.safe_path(path)
    if not os.path.isdir(d):
        raise HTTPException(404, "not a directory")
    try:
        entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
    except OSError as e:
        raise HTTPException(500, f"cannot list {d}: {e}")
    cache = db.files_in_dir(d)
    dirs, files, stale = [], [], []
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                dirs.append({"name": e.name, "path": e.path, "type": "dir"})
            elif e.is_file() and media.is_video_name(e.name, p):
                st = e.stat()
                rec = cache.get(e.path)
                if (not rec or rec["size"] != st.st_size or abs(rec["mtime"] - st.st_mtime) > 1
                        or (rec.get("probe_version") or 0) < media.PROBE_VERSION):
                    rec = None
                    stale.append(e.path)
                files.append({"name": e.name, "path": e.path, "type": "file", "size": st.st_size, "mtime": st.st_mtime,
                              "_rec": rec})
        except OSError:
            continue
    jobs = _job_index(f["path"] for f in files)
    conv = db.converted_lookup(f["path"] for f in files)
    prot = db.protected_paths()
    for f in files:
        rec = f.pop("_rec")
        st, why = file_status(f["path"], rec, p, jobs.get(f["path"]), conv.get(f["path"]), prot)
        f.update(status=st, reason=why)
        if rec:
            f.update({k: rec.get(k) for k in ("codec", "width", "height", "fps", "bitrate_kbps", "duration", "probe_error")})
            f["audio"] = json.loads(rec.get("audio") or "[]")
            f["subs"] = json.loads(rec.get("subs") or "[]")
            pl = media.plan(p, rec)
            if pl["action"] == "convert":
                f["target_kbps"] = pl["target_kbps"]
                f["est_bytes"] = media.estimate_output_bytes(pl, rec, p)
        j = jobs.get(f["path"])
        if j:
            f["job"] = {"id": j["id"], "status": j["status"]}
    # Summaries for sub-folders from the probe cache
    if dirs:
        agg = {x["path"]: {"files": 0, "bytes": 0, "todo": 0, "todo_bytes": 0, "hevc": 0, "unprobed": None} for x in dirs}
        pre = d.rstrip("/") + "/"
        for r in db.files_under(d):
            rest = r["path"][len(pre):]
            if "/" not in rest:
                continue
            key = pre + rest.split("/", 1)[0]
            a = agg.get(key)
            if not a:
                continue
            a["files"] += 1
            a["bytes"] += r["size"] or 0
            if r.get("codec") == "hevc":
                a["hevc"] += 1
            if media.plan(p, r)["action"] == "convert" and not r.get("tagged") and not protected_by(r["path"], prot):
                a["todo"] += 1
                a["todo_bytes"] += r["size"] or 0
        for x in dirs:
            x.update(agg[x["path"]])
    for x in dirs:
        x["protected"] = bool(protected_by(x["path"], prot))
    if stale:
        engine.probe_in_background(stale[:500])
    root = engine.root_of(d)
    return {"path": d, "root": root, "protected": protected_by(d, prot), "parent": None if d == root else os.path.dirname(d),
            "dirs": dirs, "files": files, "probing": len(stale)}


@app.post("/api/probe")
async def reprobe(body: dict):
    paths = [engine.safe_path(p) for p in body.get("paths", [])]
    p = cfg.default_preset()
    # Folders are probed in full: every video in every sub-folder, with no cap.
    def collect():
        files = [f for x in paths for f in engine.walk_videos(x, p, recursive=True)]
        for f in files:
            db.delete_file(f)
        return files
    files = await asyncio.to_thread(collect)
    engine.probe_in_background(files)
    return {"probing": len(files)}


@app.get("/api/file")
async def file_detail(path: str, preset: str = ""):
    p = preset_or_default(preset)
    f = engine.safe_path(path)
    rec = await engine.probe_cached(f)
    pl = media.plan(p, rec)
    out = {"info": {**rec, "audio": json.loads(rec.get("audio") or "[]"), "subs": json.loads(rec.get("subs") or "[]")},
           "plan": pl}
    if pl["action"] == "convert":
        final, tmp = media.output_paths(p, f)
        enc = (hw.state["active"] or [hw.CPU])[0]
        out["output"] = final
        out["est_bytes"] = media.estimate_output_bytes(pl, rec, p)
        out["encoder"] = enc["name"]
        out["cmds"] = [{"label": label, "cmd": " ".join(_shq(c) for c in media.build_ffmpeg(p, rec, pl, f, tmp, mode, enc, "preview"))}
                       for mode, label in media.attempts(p, rec, pl, enc)]
    out["protected"] = protected_by(f, db.protected_paths())
    out["history"] = db.q("SELECT * FROM history WHERE source_path=? OR output_path=? ORDER BY id DESC", (f, f))
    out["jobs"] = db.q("SELECT id,status,message,created_at,finished_at FROM jobs WHERE path=? ORDER BY id DESC LIMIT 10", (f,))
    return out


def _shq(s):
    import shlex
    return shlex.quote(s)


@app.post("/api/preview")
async def preview(body: dict):
    return await asyncio.to_thread(engine.preview, body.get("paths", []), body.get("preset_id") or cfg.default_preset()["id"],
                                   bool(body.get("recursive", True)), bool(body.get("force")), 5000, bool(body.get("override")))


@app.post("/api/enqueue")
async def enqueue(body: dict):
    paths = body.get("paths", [])
    if not paths:
        raise HTTPException(400, "nothing selected")
    res = engine.enqueue(paths, body.get("preset_id") or cfg.default_preset()["id"], bool(body.get("recursive", True)),
                         bool(body.get("force")), only_eligible=True, batch=body.get("batch"), override=bool(body.get("override")))
    return res


@app.get("/api/protected")
def protected_list():
    return [{"path": r["path"], "created_at": r["created_at"], "exists": os.path.exists(r["path"]),
             "dir": os.path.isdir(r["path"])} for r in db.q("SELECT * FROM protected ORDER BY path")]


@app.post("/api/protect")
def protect(body: dict):
    """{paths: [...], protect: true|false}. Files or folders; a folder covers everything under it."""
    on = bool(body.get("protect", True))
    paths = [p.rstrip("/") for p in body.get("paths", [])]
    # Unprotecting matches the stored path as given too, so entries whose file has gone can still be removed.
    paths = [engine.safe_path(p) for p in paths] if on else list({*paths, *map(os.path.realpath, paths)})
    db.set_protected(paths, on)
    if on:   # anything already waiting in the queue is taken out
        for p in paths:
            pre = _like_prefix(p) + "/%"
            db.x("UPDATE jobs SET status='cancelled', message='protected', finished_at=? WHERE status='queued' "
                 "AND override_protect=0 AND (path=? OR path LIKE ? ESCAPE '\\')", (time.time(), p, pre))
    log.info("%s %d path(s)", "Protected" if on else "Unprotected", len(paths))
    _stats_cache["t"] = 0
    return {"ok": True, "count": len(paths)}


# ---------------------------------------------------------------- import (files sent from another app, e.g. lustr)
# Another app opens Xcode in a new tab with a form POST to /import (or a GET with ?path=...). The paths are kept
# here for a while under a random token, and the page opens the usual Convert dialog for them: nothing is queued
# until you press Queue there, so a page elsewhere can only suggest files, never start a conversion.
IMPORT_TTL = 3600
IMPORT_MAX_FILES = 5000
IMPORT_MAX_BODY = 4 * 1024 ** 2
_imports = {}                                   # token -> {"paths", "source", "check", "at"}


def _import_clean_paths(raw):
    out, seen = [], set()
    for p in raw:
        p = str(p or "").strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    if len(out) > IMPORT_MAX_FILES:
        raise ValueError(f"too many files (at most {IMPORT_MAX_FILES} at a time)")
    return out


def _import_store(paths, source="", check=False):
    now = time.time()
    for k in [k for k, v in _imports.items() if now - v["at"] > IMPORT_TTL]:
        del _imports[k]
    while len(_imports) >= 50:                  # the oldest go first
        del _imports[min(_imports, key=lambda k: _imports[k]["at"])]
    token = secrets.token_urlsafe(12)
    _imports[token] = {"paths": paths, "source": re.sub(r"[^\w .-]", "", str(source or ""))[:40],
                       "check": bool(check), "at": now}
    return token


def _import_redirect(paths, source, check):
    if not paths:
        raise HTTPException(400, "no files were sent")
    token = _import_store(paths, source, check)
    log.info("Import from %s: %d file(s)%s", source or "a link", len(paths), " (check)" if check else "")
    return Response(status_code=303, headers={"Location": f"/#import={token}"})


def _truthy(v):
    return str(v or "").lower() in ("1", "true", "yes", "on")


@app.get("/import")
def import_get(request: Request):
    """/import?path=/media/a.mkv&path=/media/b.mp4&source=lustr[&check=1]"""
    q = request.query_params
    return _import_redirect(_import_clean_paths(q.getlist("path")), q.get("source"), _truthy(q.get("check")))


@app.post("/import")
async def import_post(request: Request):
    """A form POST (application/x-www-form-urlencoded) or JSON. paths: a JSON list, or one path per line;
    path: repeated, one each. Also source (the sending app's name) and check (only say whether the files are found)."""
    body = await request.body()
    if len(body) > IMPORT_MAX_BODY:
        raise HTTPException(413, "too much sent at once")
    ct = request.headers.get("content-type", "")
    if "json" in ct:
        data = json.loads(body or b"{}")
        raw, source, check = data.get("paths") or [], data.get("source"), data.get("check")
    else:
        from urllib.parse import parse_qs
        form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=False)
        raw = list(form.get("path", []))
        for v in form.get("paths", []):
            v = v.strip()
            if v.startswith("["):
                raw.extend(json.loads(v))
            else:
                raw.extend(v.splitlines())
        source, check = (form.get("source") or [""])[0], (form.get("check") or [""])[0]
    if not isinstance(raw, list):
        raise ValueError("paths must be a list")
    return _import_redirect(_import_clean_paths(raw), source, _truthy(check))


@app.get("/api/import/{token}")
def import_get_files(token: str):
    """What was sent: which files Xcode can see (inside a media folder, a file that exists) and which it can't."""
    item = _imports.get(token)
    if not item or time.time() - item["at"] > IMPORT_TTL:
        raise HTTPException(404, "This list has expired (they last an hour). Send the files again.")
    found, missing = [], []
    for p in item["paths"]:
        try:
            rp = engine.safe_path(p)
            if os.path.isfile(rp):
                found.append(rp)
                continue
        except ValueError:
            pass
        missing.append(p)
    return {"source": item["source"], "check": item["check"], "found": found, "missing": missing,
            "roots": [{"name": n, "path": r} for n, r in ROOTS.items()]}


@app.post("/api/scan")
def scan(body: dict):
    path = engine.safe_path(body.get("path") or "")
    try:
        engine.start_scan(path)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"ok": True}


@app.post("/api/scan/cancel")
def scan_cancel():
    engine.cancel_scan()
    return {"ok": True}


# ---------------------------------------------------------------- queue / status
@app.get("/api/status")
def status():
    running = []
    for jid, r in list(engine.running.items()):
        j = db.job(jid) or r["job"]
        running.append({**j, "live": r["progress"], "suspended": r["suspended"],
                        "encoder": (r.get("enc") or {}).get("name")})
    counts = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
    qb = db.one("SELECT COALESCE(SUM(f.size),0) b FROM jobs j LEFT JOIN files f ON f.path=j.path WHERE j.status='queued'")
    return {"state": engine.status_reason(), "paused": cfg.settings.get("paused"), "in_window": engine.in_window(),
            "running": running, "counts": counts, "queued_bytes": qb["b"], "scan": engine.scan_state,
            "probing": len(engine.bg_probing), "concurrency": cfg.settings.get("concurrency"), "time": time.time()}


@app.post("/api/queue/{action}")
def queue_action(action: str):
    if action in ("pause", "resume"):
        cfg.settings["paused"] = action == "pause"
        cfg.save_settings()
        log.info("Queue %s", "paused" if action == "pause" else "resumed")
        engine.kick()
    elif action == "clear_finished":
        db.x("DELETE FROM jobs WHERE status IN ('done','skipped','cancelled','no_gain')")
    elif action == "clear_failed":
        db.x("DELETE FROM jobs WHERE status='failed'")
    elif action == "clear_queued":
        db.x("UPDATE jobs SET status='cancelled', message='queue cleared', finished_at=? WHERE status='queued'", (time.time(),))
    elif action == "retry_failed":
        pos = db.next_position()
        db.x("UPDATE jobs SET status='queued', message='retry', progress=0, position=?+id WHERE status='failed'", (pos,))
        engine.kick()
    else:
        raise HTTPException(404, "unknown action")
    return {"ok": True}


@app.get("/api/jobs")
def jobs(status: str = "", q: str = "", limit: int = 200, offset: int = 0):
    where, args = [], []
    if status:
        sts = status.split(",")
        where.append(f"status IN ({','.join('?' * len(sts))})")
        args += sts
    if q:
        where.append("path LIKE ?")
        args.append(f"%{q}%")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    order = "priority DESC, position" if status == "queued" else "COALESCE(finished_at, started_at, created_at) DESC"
    total = db.one(f"SELECT COUNT(*) n FROM jobs {w}", args)["n"]
    rows = db.q(f"SELECT j.*, f.size AS cur_size, f.codec AS cur_codec, f.bitrate_kbps AS cur_kbps FROM jobs j "
                f"LEFT JOIN files f ON f.path=j.path {w.replace('status', 'j.status').replace('path LIKE', 'j.path LIKE')} "
                f"ORDER BY {order} LIMIT ? OFFSET ?", args + [limit, offset])
    return {"total": total, "jobs": rows}


@app.post("/api/jobs/{jid}/{action}")
async def job_action(jid: int, action: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = None
    j = db.job(jid)
    if not j:
        raise HTTPException(404, "no such job")
    if action == "cancel":
        if not engine.cancel(jid):
            raise HTTPException(409, "job is not queued or running")
    elif action in ("suspend", "resume"):
        if not engine.suspend(jid, action == "suspend"):
            raise HTTPException(409, "job is not running")
    elif action == "retry":
        if j["status"] in ("queued", "running"):
            raise HTTPException(409, "job is already active")
        if j["path"] in db.active_paths():
            raise HTTPException(409, "file is already queued")
        db.update_job(jid, status="queued", progress=0, message="retry", position=db.next_position(),
                      force=int(bool((body or {}).get("force", j["force"]))), started_at=None, finished_at=None)
        engine.kick()
    elif action == "move":
        to = (body or {}).get("to")
        q = db.q("SELECT id, position FROM jobs WHERE status='queued' ORDER BY priority DESC, position")
        ids = [r["id"] for r in q]
        if jid not in ids:
            raise HTTPException(409, "job is not queued")
        i = ids.index(jid)
        ids.pop(i)
        ni = {"top": 0, "bottom": len(ids), "up": max(0, i - 1), "down": min(len(ids), i + 1)}.get(to, i)
        ids.insert(ni, jid)
        db.many("UPDATE jobs SET position=?, priority=0 WHERE id=?", [(n + 1, x) for n, x in enumerate(ids)])
    elif action == "delete":
        if j["status"] in ("queued", "running"):
            raise HTTPException(409, "cancel it first")
        db.x("DELETE FROM jobs WHERE id=?", (jid,))
    else:
        raise HTTPException(404, "unknown action")
    return {"ok": True}


@app.get("/api/jobs/{jid}/log", response_class=PlainTextResponse)
def job_log(jid: int, tail: int = 400):
    p = engine.joblog_path(jid)
    if not p.exists():
        return ""
    return "".join(_tail(p, tail))


def _tail(p: Path, n: int):
    with open(p, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 256 * 1024))
        lines = f.read().decode("utf-8", "replace").splitlines(keepends=True)
    return lines[-n:]


@app.get("/api/logs/app", response_class=PlainTextResponse)
def app_log(tail: int = 500, level: str = ""):
    lines = _tail(LOGDIR / "app.log", 5000)
    if level:
        lv = level.upper().split(",")
        lines = [l for l in lines if any(f" {x}" in l[:40] for x in lv)]
    return "".join(lines[-tail:])


# ---------------------------------------------------------------- history & stats
def _history_by_root(where: str = "", args=()):
    """Per media root totals of history rows: {name: {n, converted, s, o}} (o counts kept originals at full size)."""
    roots = sorted(ROOTS.items(), key=lambda kv: -len(kv[1]))  # longest first so nested roots win
    case = "CASE " + " ".join("WHEN source_path LIKE ? ESCAPE '\\' THEN ?" for _ in roots) + " ELSE '' END" if roots else "''"
    cargs = [v for name, path in roots for v in (_like_prefix(path.rstrip("/")) + "/%", name)]
    rows = db.q(f"SELECT {case} root, COUNT(*) n, SUM(result='converted') converted, COALESCE(SUM(src_size),0) s, "
                f"COALESCE(SUM(CASE WHEN result='converted' THEN out_size ELSE src_size END),0) o "
                f"FROM history {where} GROUP BY root", list(cargs) + list(args))
    return {r.pop("root"): r for r in rows}


@app.get("/api/history")
def history(q: str = "", result: str = "", limit: int = 200, offset: int = 0):
    where, args = [], []
    if q:
        where.append("(source_path LIKE ? OR output_path LIKE ?)")
        args += [f"%{q}%"] * 2
    if result:
        where.append("result=?")
        args.append(result)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    tot = db.one(f"SELECT COUNT(*) n, COALESCE(SUM(src_size),0) s, COALESCE(SUM(CASE WHEN result='converted' THEN out_size ELSE src_size END),0) o "
                 f"FROM history {w}", args)
    rows = db.q(f"SELECT * FROM history {w} ORDER BY id DESC LIMIT ? OFFSET ?", args + [limit, offset])
    for r in rows:
        r["can_undo"] = bool(r.get("trashed_to") and os.path.exists(r["trashed_to"]))
    per = _history_by_root(w, args)
    by_root = [{"name": name, "path": path, **per[name]} for name, path in ROOTS.items() if name in per]
    if "" in per:
        by_root.append({"name": "other", "path": "", **per[""]})
    return {"total": tot["n"], "src_bytes": tot["s"], "out_bytes": tot["o"], "rows": rows, "by_root": by_root}


@app.get("/api/history.csv")
def history_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ["finished_at", "result", "source_path", "output_path", "preset_name", "src_codec", "src_kbps", "target_kbps",
            "src_size", "out_size", "duration", "elapsed", "method"]
    w.writerow(cols)
    for r in db.q("SELECT * FROM history ORDER BY id"):
        r["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["finished_at"]))
        w.writerow([r.get(c) for c in cols])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="xcode-history.csv"'})


@app.post("/api/history/{hid}/undo")
def history_undo(hid: int):
    """Restore the original from trash and remove the converted file."""
    h = db.one("SELECT * FROM history WHERE id=?", (hid,))
    if not h or h["result"] != "converted":
        raise HTTPException(404, "nothing to undo")
    t = h.get("trashed_to")
    if not t or not os.path.exists(t):
        raise HTTPException(409, "original is no longer in the trash")
    src, out = h["source_path"], h["output_path"]
    if os.path.exists(src) and src != out:
        raise HTTPException(409, "a file already exists at the original path")
    engine.safe_path(t)
    if out and os.path.exists(out):
        engine.safe_path(out)
        os.remove(out)
        db.delete_file(out)
    shutil.move(t, src)
    db.x("DELETE FROM history WHERE id=?", (hid,))
    log.info("Undo: restored %s from trash (removed %s)", src, out)
    return {"ok": True}


_stats_cache = {"t": 0, "key": None, "v": None}


@app.get("/api/stats")
def stats(preset: str = "", refresh: int = 0):
    p = preset_or_default(preset)
    if not refresh and _stats_cache["key"] == p["id"] and time.time() - _stats_cache["t"] < 30:
        return _stats_cache["v"]
    conv = {r["output_path"] for r in db.q("SELECT output_path FROM history WHERE result='converted'")}
    nogain = {r["source_path"] for r in db.q("SELECT source_path FROM history WHERE result='no_gain'")}
    prot = db.protected_paths()
    per = _history_by_root("WHERE result='converted'")
    roots_out = []
    for name, root in ROOTS.items():
        s = {"name": name, "path": root, "files": 0, "bytes": 0, "hevc": 0, "hevc_bytes": 0, "todo": 0, "todo_bytes": 0,
             "est_out": 0, "errors": 0, "codecs": {}, "converted": 0}
        for r in db.files_under(root):
            s["files"] += 1
            s["bytes"] += r["size"] or 0
            c = r.get("codec") or ("error" if r.get("probe_error") else "unknown")
            s["codecs"][c] = s["codecs"].get(c, 0) + 1
            if c == "hevc":
                s["hevc"] += 1
                s["hevc_bytes"] += r["size"] or 0
            if r.get("probe_error"):
                s["errors"] += 1
            if r["path"] in conv or r.get("tagged"):
                s["converted"] += 1
                continue
            if r["path"] in nogain or protected_by(r["path"], prot):
                continue
            pl = media.plan(p, r)
            if pl["action"] == "convert":
                s["todo"] += 1
                s["todo_bytes"] += r["size"] or 0
                s["est_out"] += min(media.estimate_output_bytes(pl, r, p) or r["size"], r["size"])
        try:
            du = shutil.disk_usage(root)
            s.update(free=du.free, total=du.total)
        except OSError:
            pass
        hr = per.get(name) or {}
        s.update(saved_n=hr.get("n", 0), saved_src=hr.get("s", 0), saved_out=hr.get("o", 0))
        roots_out.append(s)
    h = db.one("SELECT COUNT(*) n, COALESCE(SUM(src_size),0) s, COALESCE(SUM(out_size),0) o, COALESCE(SUM(elapsed),0) e, "
               "COALESCE(SUM(duration),0) d FROM history WHERE result='converted'")
    daily = db.q("SELECT date(finished_at,'unixepoch','localtime') day, COUNT(*) n, SUM(src_size-out_size) saved "
                 "FROM history WHERE result='converted' AND finished_at > ? GROUP BY day ORDER BY day", (time.time() - 30 * 86400,))
    v = {"preset": p["id"], "roots": roots_out, "converted": h, "daily": daily,
         "failed": db.one("SELECT COUNT(*) n FROM jobs WHERE status='failed'")["n"], "time": time.time()}
    _stats_cache.update(t=time.time(), key=p["id"], v=v)
    return v


# ---------------------------------------------------------------- presets
@app.get("/api/presets")
def presets():
    return {"default": cfg.default_preset()["id"], "presets": list(cfg.presets.values()), "defaults": media.PRESET_DEFAULTS}


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60] or f"preset-{int(time.time())}"


def _save_preset(raw: dict, pid: str | None = None):
    raw = {k: v for k, v in raw.items() if k not in ("builtin", "modified")}
    raw["id"] = _slug(pid or raw.get("id") or raw.get("name") or "")
    raw["name"] = raw.get("name") or raw["id"]
    p = media.normalize_preset(raw)  # validates
    (PRESET_DIR / f"{p['id']}.json").write_text(json.dumps(p, indent=2))
    cfg.reload_presets()
    log.info("Preset saved: %s", p["id"])
    return cfg.presets[p["id"]]


@app.put("/api/presets/{pid}")
def preset_put(pid: str, body: dict, create: int = 0):
    if create and _slug(pid) in cfg.presets:
        raise HTTPException(409, f"a preset called {_slug(pid)} already exists")
    return _save_preset(body, pid)


@app.post("/api/presets/import")
async def preset_import(request: Request):
    body = await request.json()
    items = body if isinstance(body, list) else body.get("presets", [body]) if isinstance(body, dict) else []
    saved = []
    for raw in items:
        if raw.get("id") in cfg.presets and cfg.presets[raw["id"]].get("builtin") and not raw.get("overwrite"):
            raw["id"] = raw["id"] + "-imported"
        saved.append(_save_preset(raw)["id"])
    return {"imported": saved}


@app.post("/api/presets/test")
def preset_test(body: dict):
    """Run an (unsaved) preset against sample sources so the editor can show what the rules do."""
    raw = {k: v for k, v in (body.get("preset") or {}).items() if k not in ("builtin", "modified")}
    p = media.normalize_preset(raw)
    plans = []
    for s in body.get("samples", []):
        h = s.get("height") or 0
        info = {"name": "sample-source.mkv", "probed_at": 1, "codec": s.get("codec"), "bitrate_kbps": s.get("bitrate_kbps"),
                "video_kbps": s.get("bitrate_kbps"), "height": h, "width": round(h * 16 / 9), "duration": 3600,
                "hdr": s.get("hdr"), "dv_profile": s.get("dv_profile"),
                "color_transfer": "smpte2084" if s.get("hdr") in ("hdr10", "dv") and s.get("dv_profile") != 5 else None,
                "fps": 23.976}
        plans.append(media.plan(p, info))
    return {"plans": plans}


@app.delete("/api/presets/{pid}")
def preset_delete(pid: str):
    f = PRESET_DIR / f"{_slug(pid)}.json"
    if not f.exists():
        raise HTTPException(409, "built-in presets cannot be deleted")
    f.unlink()
    cfg.reload_presets()
    if cfg.settings.get("default_preset") not in cfg.presets:
        cfg.settings["default_preset"] = next(iter(cfg.presets))
        cfg.save_settings()
    return {"ok": True}


@app.get("/api/presets/{pid}/export")
def preset_export(pid: str):
    p = {k: v for k, v in cfg.preset(pid).items() if k not in ("builtin", "modified")}
    return Response(json.dumps(p, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{pid}.json"'})


# ---------------------------------------------------------------- settings & system
@app.get("/api/settings")
def settings_get():
    return cfg.settings


@app.put("/api/settings")
def settings_put(body: dict):
    s = media.deep_merge(cfg.settings, body)
    s["concurrency"] = max(1, min(4, int(s.get("concurrency", 1))))
    if s["trash_mode"] not in ("trash", "delete"):
        raise HTTPException(400, "trash_mode must be trash or delete")
    if s.get("encoders") != "auto" and not (isinstance(s.get("encoders"), list) and all(isinstance(x, str) for x in s["encoders"])):
        raise HTTPException(400, "encoders must be auto or a list of encoder ids")
    if s["default_preset"] not in cfg.presets:
        raise HTTPException(400, "unknown default preset")
    for w in s.get("watch_folders", []):
        w["path"] = engine.safe_path(w["path"])
        if w.get("preset_id") and w["preset_id"] not in cfg.presets:
            raise HTTPException(400, f"unknown preset {w['preset_id']}")
    for k in ("start", "end"):
        try:
            time.strptime(s["schedule"].get(k, ""), "%H:%M")
        except ValueError:
            raise HTTPException(400, "schedule times must be HH:MM (00:00–23:59)")
    cfg.settings = s
    cfg.save_settings()
    hw.apply(s)
    engine.kick()
    return s


@app.get("/api/trash")
def trash():
    return {"mode": cfg.settings["trash_mode"], "retention_days": cfg.settings["trash_retention_days"],
            "roots": engine.trash_info()}


@app.post("/api/trash/empty")
def trash_empty():
    n = engine.purge_trash(force_all=True)
    return {"removed": n}


_sys_cache = {}


@app.get("/api/system")
async def system():
    if not _sys_cache:
        out = {}
        try:
            _, o, _ = await media.run(["ffmpeg", "-hide_banner", "-version"], 10)
            out["ffmpeg"] = o.splitlines()[0] if o else "?"
        except Exception as e:
            out["ffmpeg"] = f"error: {e}"
        out["uid"] = os.getuid()
        out["groups"] = os.getgroups()
        _sys_cache.update(out)
    return {**_sys_cache, "roots": ROOTS, "hardware": hw.public()}


@app.get("/api/hardware")
def hardware():
    return hw.public()


@app.post("/api/hardware/detect")
async def hardware_detect():
    await hw.detect(cfg.settings)
    return hw.public()


# ---------------------------------------------------------------- static
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(APP_DIR / "static" / "index.html", headers={"Cache-Control": "no-cache"})
