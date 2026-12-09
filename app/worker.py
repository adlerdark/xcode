"""Background engine: conversion queue, library scanner, trash purge. Runs independently of any browser."""
import asyncio
import json
import logging
import os
import re
import shutil
import signal
import time
from datetime import datetime
from pathlib import Path

import hw
import media
from db import DB, protected_by

log = logging.getLogger("xcode")

TRASH_DIR = ".xcode-trash"
# Older trash folders (from when the app was called convertui): still skipped, purged and counted.
TRASH_DIRS = [TRASH_DIR, ".convertui-trash"]


class Engine:
    def __init__(self, db: DB, cfg, roots: dict, logdir: Path):
        self.db = db
        self.cfg = cfg                  # main.Config: .settings, .presets
        self.roots = roots              # {"media": "/media", ...}
        self.jobdir = logdir / "jobs"
        self.jobdir.mkdir(parents=True, exist_ok=True)
        self.running = {}               # job id -> {"proc", "progress"...}
        self.wake = asyncio.Event()
        self.scan_state = {"active": False, "path": None, "seen": 0, "probed": 0, "errors": 0,
                           "started": None, "finished": None, "queued": 0}
        self.scan_task = None
        self.probe_sem = asyncio.Semaphore(4)
        self.bg_probing = set()
        self.tasks = []

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.loop = asyncio.get_running_loop()
        # Anything "running" when we stopped was interrupted: put it back in the queue.
        for j in self.db.q("SELECT * FROM jobs WHERE status='running'"):
            self.db.update_job(j["id"], status="queued", progress=0, started_at=None,
                               message="interrupted by restart, re-queued")
            self._cleanup_temp(j)
            self._joblog(j["id"], "Interrupted by a restart; re-queued.")
        self.hw_ready = asyncio.Event()
        self.tasks = [asyncio.create_task(self._detect_hw()), asyncio.create_task(self._loop()),
                      asyncio.create_task(self._housekeeping())]

    async def _detect_hw(self):
        try:
            await hw.detect(self.settings)
        except Exception:
            log.exception("hardware detection failed; using the CPU")
            hw.state.update(detected=[dict(hw.CPU)], active=[dict(hw.CPU)], time=time.time())
        self.hw_ready.set()
        self.kick()

    def _pick_encoder(self):
        """The active encoder with the fewest running jobs (spreads work over several GPUs)."""
        active = hw.state["active"] or [hw.CPU]
        busy = {}
        for r in self.running.values():
            if r.get("enc"):
                busy[r["enc"]["id"]] = busy.get(r["enc"]["id"], 0) + 1
        return min(active, key=lambda e: busy.get(e["id"], 0))

    def kick(self):
        """Wake the queue loop (safe from any thread)."""
        self.loop.call_soon_threadsafe(self.wake.set)

    def submit(self, coro):
        """Run a coroutine on the engine loop (safe from any thread). Returns a concurrent Future."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        for jid, r in list(self.running.items()):
            r["shutdown"] = True
            self._kill(r)
        await asyncio.sleep(0.5)

    @property
    def settings(self):
        return self.cfg.settings

    # ------------------------------------------------------------ paths
    def root_of(self, path: str):
        for name, r in self.roots.items():
            if path == r or path.startswith(r + "/"):
                return r
        return None

    def safe_path(self, p: str) -> str:
        """Resolve a user-supplied path and make sure it stays inside a media root."""
        rp = os.path.realpath(p)
        if not self.root_of(rp):
            raise ValueError(f"path outside media roots: {p}")
        return rp

    def walk_videos(self, path: str, preset: dict, recursive=True):
        """Yield video file paths under path (or path itself). Skips hidden entries and trash/output folders."""
        if os.path.isfile(path):
            if media.is_video_name(os.path.basename(path), preset):
                yield path
            return
        skip_dirs = set(TRASH_DIRS) | ({preset["replace"]["subfolder"]} if preset["replace"]["mode"] == "subfolder" else set())
        stack = [path]
        while stack:
            d = stack.pop()
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name.lower())
            except OSError as e:
                log.warning("cannot list %s: %s", d, e)
                continue
            subdirs = []
            for e in entries:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        if recursive and e.name not in skip_dirs:
                            subdirs.append(e.path)
                    elif e.is_file() and media.is_video_name(e.name, preset):
                        yield e.path
                except OSError:
                    continue
            stack.extend(reversed(subdirs))

    # ------------------------------------------------------------ probe cache
    def cached(self, path, st=None):
        r = self.db.one("SELECT * FROM files WHERE path=?", (path,))
        if not r:
            return None
        try:
            st = st or os.stat(path)
        except OSError:
            return None
        if r["size"] != st.st_size or abs(r["mtime"] - st.st_mtime) > 1:
            return None
        if (r.get("probe_version") or 0) < media.PROBE_VERSION:
            return None
        return r

    async def probe_cached(self, path, fresh=False):
        if not fresh:
            r = self.cached(path)
            if r:
                return r
        async with self.probe_sem:
            rec = await media.probe(path)
        self.db.upsert_file(rec)
        return rec

    def probe_in_background(self, paths):
        paths = [p for p in paths if p not in self.bg_probing]
        if not paths:
            return
        self.bg_probing.update(paths)

        async def go():
            async def one(p):
                try:
                    await self.probe_cached(p)
                except Exception as e:
                    log.debug("probe %s failed: %s", p, e)
                finally:
                    self.bg_probing.discard(p)
            await asyncio.gather(*(one(p) for p in paths))
        self.submit(go())

    # ------------------------------------------------------------ scanning
    def start_scan(self, path: str, auto_queue=None):
        if self.scan_task and not self.scan_task.done():
            raise RuntimeError("a scan is already running")
        self.scan_state["active"] = True
        self.scan_task = self.submit(self._scan(path, auto_queue))

    def cancel_scan(self):
        if self.scan_task and not self.scan_task.done():
            self.scan_task.cancel()

    async def _scan(self, path: str, auto_queue=None):
        preset = self.cfg.default_preset()
        s = self.scan_state
        s.update(active=True, path=path, seen=0, probed=0, errors=0, started=time.time(), finished=None, queued=0)
        log.info("Scan started: %s", path)
        try:
            pending = set()
            for p in self.walk_videos(path, preset):
                s["seen"] += 1
                if self.cached(p):
                    continue

                async def one(p=p):
                    rec = await self.probe_cached(p, fresh=True)
                    s["probed"] += 1
                    if rec.get("probe_error"):
                        s["errors"] += 1
                pending.add(asyncio.create_task(one()))
                if len(pending) >= 8:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if s["seen"] % 200 == 0:
                    await asyncio.sleep(0)
            if pending:
                await asyncio.wait(pending)
            # forget cache rows for files that no longer exist under this path
            gone = [r["path"] for r in self.db.files_under(path) if not os.path.exists(r["path"])]
            for g in gone:
                self.db.delete_file(g)
            if auto_queue:
                n = self.enqueue([path], auto_queue["preset_id"], recursive=True, force=False,
                                 only_eligible=True, batch=f"auto: {os.path.basename(path) or path}")
                s["queued"] = n["queued"]
            log.info("Scan finished: %s (%d files, %d probed, %d errors, %d removed)",
                     path, s["seen"], s["probed"], s["errors"], len(gone))
        except asyncio.CancelledError:
            log.info("Scan cancelled: %s", path)
        except Exception:
            log.exception("Scan failed: %s", path)
        finally:
            s.update(active=False, finished=time.time())

    # ------------------------------------------------------------ queueing
    def classify(self, path, preset, rec=None, force=False):
        """Plan for a path using the cache only (no probing)."""
        rec = rec if rec is not None else self.cached(path)
        if rec is None:
            return {"action": "unknown", "reason": "not probed yet"}, None
        return media.plan(preset, rec, force), rec

    def _direct_files(self, paths):
        """Files the user picked one by one (not found inside a picked folder): the only ones a protection override applies to."""
        out = set()
        for p in paths:
            try:
                f = self.safe_path(p)
            except ValueError:
                continue
            if os.path.isfile(f):
                out.add(f)
        return out

    def preview(self, paths, preset_id, recursive=True, force=False, limit=5000, override=False):
        preset = self.cfg.preset(preset_id)
        conv = {}
        active = self.db.active_paths()
        prot = self.db.protected_paths()
        direct = self._direct_files(paths)
        out = {"total": 0, "convert": 0, "skip": 0, "unknown": 0, "error": 0, "converted": 0, "active": 0, "protected": 0,
               "protected_direct": 0, "src_bytes": 0, "est_out_bytes": 0, "convert_bytes": 0, "reasons": {}, "files": []}
        files = []
        for p in paths:
            files.extend(self.walk_videos(self.safe_path(p), preset, recursive))
        conv = self.db.converted_lookup(files)
        for f in files:
            out["total"] += 1
            pl, rec = self.classify(f, preset, force=force)
            try:
                size = rec["size"] if rec else os.path.getsize(f)
            except OSError:
                size = 0
            out["src_bytes"] += size
            pby = protected_by(f, prot)
            if pby and f in direct:
                out["protected_direct"] += 1
            if f in active:
                action, reason = "active", "already queued"
            elif pby and not (override and f in direct):
                action, reason = "protected", "protected: never replaced" + ("" if pby == f else f" (folder {pby})")
            elif f in conv and not force:
                action, reason = "converted", ("tried before; not enough savings, original kept"
                                               if conv[f]["result"] == "no_gain" else "already converted")
            else:
                action, reason = pl["action"], pl["reason"]
            out[action] = out.get(action, 0) + 1
            if action == "convert":
                out["convert_bytes"] += size
                est = media.estimate_output_bytes(pl, rec, preset)
                out["est_out_bytes"] += min(est or size, size)
            if action in ("skip", "error"):
                key = ("H.265 below threshold" if "H.265 at" in reason else
                       "unreadable (ffprobe failed)" if reason.startswith("probe failed") else reason.split(" (")[0])
                out["reasons"][key] = out["reasons"].get(key, 0) + 1
            if len(out["files"]) < limit:
                out["files"].append({"path": f, "action": action, "reason": reason,
                                     "target_kbps": pl.get("target_kbps"), "size": size})
        return out

    def enqueue(self, paths, preset_id, recursive=True, force=False, only_eligible=True, batch=None, override=False):
        """override: convert protected files anyway, but only those picked one by one (never via a folder)."""
        preset = self.cfg.preset(preset_id)
        active = self.db.active_paths()
        prot = self.db.protected_paths()
        direct = self._direct_files(paths) if override else set()
        files = []
        for p in paths:
            files.extend(self.walk_videos(self.safe_path(p), preset, recursive))
        conv = self.db.converted_lookup(files)
        pos = self.db.next_position()
        rows, skipped = [], 0
        now = time.time()
        for f in files:
            if f in active:
                skipped += 1
                continue
            ovr = bool(protected_by(f, prot)) and f in direct
            if protected_by(f, prot) and not ovr:
                skipped += 1
                continue
            if not force and f in conv:
                skipped += 1
                continue
            if only_eligible and not force:
                pl, _ = self.classify(f, preset)
                if pl["action"] == "skip":
                    skipped += 1
                    continue
            rows.append((f, preset["id"], preset["name"], int(force), "queued", pos, batch, now, int(ovr)))
            pos += 1
            active.add(f)
        if rows:
            self.db.many("INSERT INTO jobs (path,preset_id,preset_name,force,status,position,batch,created_at,override_protect) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", rows)
            log.info("Queued %d file(s) with preset '%s'%s", len(rows), preset["name"], f" [{batch}]" if batch else "")
        self.kick()
        return {"queued": len(rows), "skipped": skipped, "total": len(files)}

    # ------------------------------------------------------------ scheduling
    def in_window(self):
        sch = self.settings.get("schedule") or {}
        if not sch.get("enabled"):
            return True
        try:
            now = datetime.now().strftime("%H:%M")
            a, b = sch.get("start", "00:00"), sch.get("end", "23:59")
            return a <= now < b if a <= b else (now >= a or now < b)
        except Exception:
            return True

    def status_reason(self):
        if self.settings.get("paused"):
            return "paused"
        if not self.in_window():
            sch = self.settings["schedule"]
            return f"waiting for schedule window {sch.get('start')}–{sch.get('end')}"
        return "running" if self.running else "idle"

    async def _loop(self):
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                if self.settings.get("paused") or not self.in_window() or not self.hw_ready.is_set():
                    continue
                conc = max(1, int(self.settings.get("concurrency", 1)))
                while len(self.running) < conc:
                    exclude = list(self.running) or [-1]
                    j = self.db.one(f"SELECT * FROM jobs WHERE status='queued' AND id NOT IN ({','.join('?' * len(exclude))}) "
                                    "ORDER BY priority DESC, position LIMIT 1", exclude)
                    if not j:
                        break
                    self.running[j["id"]] = {"job": j, "proc": None, "progress": {}, "cancel": False,
                                             "suspended": False, "shutdown": False}
                    self.db.update_job(j["id"], status="running", started_at=time.time(), progress=0, message="starting")
                    asyncio.create_task(self._run_job(j["id"]))
            except Exception:
                log.exception("queue loop error")

    # ------------------------------------------------------------ job control
    def _kill(self, r):
        for p in [r.get("proc")] + list(r.get("extra_procs") or []):
            if p and p.returncode is None:
                try:
                    if r.get("suspended"):
                        p.send_signal(signal.SIGCONT)
                    p.kill()
                except ProcessLookupError:
                    pass

    def cancel(self, jid):
        r = self.running.get(jid)
        if r:
            r["cancel"] = True
            self._kill(r)
            return True
        j = self.db.job(jid)
        if j and j["status"] == "queued":
            self.db.update_job(jid, status="cancelled", finished_at=time.time(), message="removed from queue")
            return True
        return False

    def suspend(self, jid, on: bool):
        r = self.running.get(jid)
        if not r or not r.get("proc") or r["proc"].returncode is not None:
            return False
        r["proc"].send_signal(signal.SIGSTOP if on else signal.SIGCONT)
        r["suspended"] = on
        self._joblog(jid, "Suspended by user." if on else "Resumed by user.")
        return True

    # ------------------------------------------------------------ logging helpers
    def joblog_path(self, jid):
        return self.jobdir / f"{jid}.log"

    def _joblog(self, jid, msg):
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        with open(self.joblog_path(jid), "a", encoding="utf-8") as f:
            f.write(line)

    def _cleanup_temp(self, j):
        try:
            preset = self.cfg.preset(j["preset_id"])
            _, tmp = media.output_paths(preset, j["path"])
            for t in (tmp, media.legacy_temp_path(tmp)):
                if os.path.exists(t):
                    os.remove(t)
                shutil.rmtree(t + ".dv", ignore_errors=True)
        except Exception:
            pass

    # ------------------------------------------------------------ the conversion
    async def _run_job(self, jid):
        r = self.running[jid]
        j = r["job"]
        src = j["path"]
        t0 = time.time()
        tmp = None
        L = lambda m: self._joblog(jid, m)

        def finish(status, message, **kw):
            self.db.update_job(jid, status=status, message=message, finished_at=time.time(), **kw)
            lvl = logging.WARNING if status == "failed" else logging.INFO
            log.log(lvl, "Job %d %s: %s — %s", jid, status, os.path.basename(src), message)
            L(f"RESULT: {status} — {message}")

        try:
            try:
                preset = self.cfg.preset(j["preset_id"])
            except KeyError:
                return finish("failed", f"preset '{j['preset_id']}' no longer exists")
            L(f"Job {jid}: {src}")
            L(f"Preset: {preset['name']} ({preset['id']}){' [force]' if j['force'] else ''}")
            pby = protected_by(src, self.db.protected_paths())
            if pby and not j.get("override_protect"):
                return finish("skipped", "protected: never replaced" + ("" if pby == src else f" (folder {pby})"))
            if pby:
                L("Protected, but converting it anyway: the user overrode protection for this file.")
            if not os.path.isfile(src):
                return finish("failed", "source file no longer exists")
            try:
                self.safe_path(src)
            except ValueError as e:
                return finish("failed", str(e))

            info = await self.probe_cached(src, fresh=True)
            if info.get("probe_error"):
                return finish("failed", "ffprobe failed: " + info["probe_error"])
            L(f"Source: {info.get('codec')} {info.get('width')}x{info.get('height')} @ {info.get('fps')} fps, "
              f"{info.get('bitrate_kbps')} kbps, {fmt_dur(info.get('duration'))}, {fmt_size(info['size'])}, "
              f"audio={info.get('audio')}, subs={info.get('subs')}")
            pl = media.plan(preset, info, bool(j["force"]))
            self.db.update_job(jid, src_size=info["size"], src_codec=info.get("codec"), src_kbps=info.get("bitrate_kbps"),
                               target_kbps=pl.get("target_kbps"))
            if pl["action"] != "convert":
                return finish("skipped" if pl["action"] == "skip" else "failed", pl["reason"])
            L(f"Plan: {pl['reason']} → target {pl['target_kbps']}k, max {pl['maxrate_kbps']}k, buf {pl['bufsize_kbps']}k")

            final, tmp = media.output_paths(preset, src)
            os.makedirs(os.path.dirname(final), exist_ok=True)
            if final != src and os.path.exists(final):
                return finish("failed", f"output already exists: {os.path.basename(final)}")
            need = (media.estimate_output_bytes(pl, info, preset) or info["size"]) * 1.15 + 200 * 1024 ** 2
            if pl.get("dv_action") == "keep":
                need *= 3   # the Dolby Vision rebuild holds raw copies of the video next to the output
            free = shutil.disk_usage(os.path.dirname(final)).free
            if free < need:
                return finish("failed", f"not enough free space ({fmt_size(free)} free, ~{fmt_size(need)} needed)")

            enc = r["enc"] = self._pick_encoder()
            L(f"Encoder: {enc['name']} [{enc['kind']}{', ' + enc['driver'] if enc.get('driver') else ''}]")
            tag = f"{preset['id']}@{datetime.now().strftime('%Y-%m-%d')}"
            ok, method, err_tail = False, None, ""
            for kind, label in media.attempts(preset, info, pl, enc):
                if r["cancel"]:
                    break
                cmd = media.build_ffmpeg(preset, info, pl, src, tmp, kind, enc, tag)
                L(f"Attempt: {label}")
                L("Command: " + " ".join(_q(c) for c in cmd))
                self.db.update_job(jid, message=label, method=kind)
                rc, err_tail = await self._ffmpeg(jid, cmd, info.get("duration"), hw.env_for(enc))
                if rc == 0 and os.path.exists(tmp):
                    ok, method = True, kind
                    break
                if os.path.exists(tmp):
                    os.remove(tmp)
                if r["cancel"] or r["shutdown"]:
                    break
                L(f"{label} failed (exit {rc}).")
            if r["shutdown"]:
                return  # restart re-queues it
            if r["cancel"]:
                return finish("cancelled", "cancelled by user")
            if not ok:
                return finish("failed", "ffmpeg failed: " + (err_tail.strip().splitlines()[-1] if err_tail.strip() else "unknown error"))

            if pl.get("dv_action") == "keep":
                err = await self._dolby_vision(jid, src, info, pl, preset, tmp, L)
                if r["shutdown"]:
                    return
                if r["cancel"]:
                    os.path.exists(tmp) and os.remove(tmp)
                    return finish("cancelled", "cancelled by user")
                if err:
                    os.path.exists(tmp) and os.remove(tmp)
                    return finish("failed", "Dolby Vision: " + err)

            # ---- verify
            out = await media.probe(tmp)
            if out.get("probe_error") or not out.get("codec"):
                os.remove(tmp)
                return finish("failed", "output did not verify: " + (out.get("probe_error") or "no video stream"))
            want_hdr = media.expected_output_hdr(info, pl)
            if out.get("hdr") != want_hdr:
                os.remove(tmp)
                return finish("failed", f"output HDR check failed: expected {want_hdr or 'SDR'}, got {out.get('hdr') or 'SDR'}")
            sd, od = info.get("duration"), out.get("duration")
            tol = max(float(preset["replace"]["duration_tolerance_s"]), (sd or 0) * 0.01)
            if sd and od and abs(sd - od) > tol:
                os.remove(tmp)
                return finish("failed", f"duration mismatch: source {sd:.1f}s, output {od:.1f}s")
            out_size = out["size"]
            saving = 100 * (1 - out_size / info["size"]) if info["size"] else 0
            L(f"Output verified: {out.get('codec')} {out.get('width')}x{out.get('height')}, {out.get('bitrate_kbps')} kbps, "
              f"{fmt_size(out_size)} (was {fmt_size(info['size'])}, {saving:+.1f}% saved)")

            hist = dict(job_id=jid, source_path=src, preset_name=preset["name"], src_size=info["size"], out_size=out_size,
                        src_codec=info.get("codec"), src_kbps=info.get("bitrate_kbps"), target_kbps=pl["target_kbps"],
                        duration=sd, elapsed=time.time() - t0, method=method)
            min_save = float(preset["replace"]["min_savings_percent"] or 0)
            if saving < min_save:
                os.remove(tmp)
                self.db.add_history(result="no_gain", output_path=None, **hist)
                return finish("no_gain", f"only {saving:.1f}% smaller (minimum {min_save:g}%), original kept",
                              out_size=out_size)

            # ---- finalize
            st = os.stat(src)
            if st.st_size != info["size"] or abs(st.st_mtime - info["mtime"]) > 1:
                os.remove(tmp)
                return finish("failed", "source changed while converting; conversion discarded")
            trashed = self._finalize(preset, src, tmp, final, st, L)
            tmp = None
            self.db.delete_file(src)
            try:
                await self.probe_cached(final, fresh=True)
            except Exception:
                pass
            self.db.add_history(result="converted", output_path=final, trashed_to=trashed, **hist)
            finish("done", f"{saving:.1f}% smaller ({fmt_size(info['size'])} → {fmt_size(out_size)})",
                   progress=100, output_path=final, out_size=out_size)
        except Exception as e:
            log.exception("job %d crashed", jid)
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            finish("failed", f"internal error: {e}")
        finally:
            self.running.pop(jid, None)
            self.wake.set()

    def _finalize(self, preset, src, tmp, final, st, L):
        """Swap the verified temp file into place. Returns the trash path of the original (if any)."""
        mode = preset["replace"]["mode"]
        if mode != "replace":
            os.replace(tmp, final)
            self._apply_attrs(preset, final, st)
            L(f"Saved alongside original: {final}")
            return None
        trash_mode = self.settings.get("trash_mode", "trash")
        root = self.root_of(src)
        if trash_mode == "trash" and root:
            rel = os.path.relpath(src, root)
            holding = os.path.join(root, TRASH_DIR, datetime.now().strftime("%Y-%m-%d"), rel)
            os.makedirs(os.path.dirname(holding), exist_ok=True)
            if os.path.exists(holding):
                holding += f".{int(time.time())}"
        else:
            holding = os.path.join(os.path.dirname(src), f".{os.path.basename(src)}.xcode.orig")
        shutil.move(src, holding)
        try:
            os.replace(tmp, final)
        except Exception:
            shutil.move(holding, src)   # put the original back
            raise
        self._apply_attrs(preset, final, st)
        if trash_mode == "trash" and root:
            L(f"Original moved to trash: {holding}")
            L(f"Replaced: {final}")
            return holding
        os.remove(holding)
        L(f"Original deleted. Replaced: {final}")
        return None

    def _apply_attrs(self, preset, path, st):
        try:
            os.chmod(path, st.st_mode & 0o7777)
        except OSError:
            pass
        if preset["replace"].get("preserve_mtime"):
            try:
                os.utime(path, (st.st_atime, st.st_mtime))
            except OSError:
                pass

    async def _ffmpeg(self, jid, cmd, duration, env=None):
        r = self.running[jid]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    env={**os.environ, **(env or {})})
        r["proc"] = proc
        tail = []
        prog = {}
        r["progress"] = {"percent": 0, "started": time.time()}

        async def read_err():
            with open(self.joblog_path(jid), "a", encoding="utf-8") as lf:
                async for raw in proc.stderr:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if not line:
                        continue
                    tail.append(line)
                    del tail[:-40]
                    lf.write("    ffmpeg: " + line + "\n")
                    lf.flush()

        async def read_out():
            last_db = 0
            async for raw in proc.stdout:
                k, _, v = raw.decode("utf-8", "replace").strip().partition("=")
                prog[k] = v
                if k != "progress":
                    continue
                t = _num(prog.get("out_time_us")) or _num(prog.get("out_time_ms"))
                t = t / 1e6 if t else 0
                speed = _num((prog.get("speed") or "").rstrip("x"))
                pct = min(99.9, 100 * t / duration) if duration else 0
                eta = (duration - t) / speed if duration and speed else None
                r["progress"] = {"percent": round(pct, 1), "time": t, "speed": speed, "fps": _num(prog.get("fps")),
                                 "size": _num(prog.get("total_size")), "eta": eta, "started": r["progress"].get("started"),
                                 "bitrate": prog.get("bitrate")}
                if time.time() - last_db > 5:
                    self.db.update_job(jid, progress=round(pct, 1))
                    last_db = time.time()

        await asyncio.gather(read_err(), read_out())
        rc = await proc.wait()
        r["proc"] = None
        return rc, "\n".join(tail)

    async def _step(self, jid, cmds, label):
        """Run a command, or a pipeline of commands (stdout of each feeds the next), logging their output
        to the job log. Cancel kills every process. Returns (exit code of the first failure or 0, output tail)."""
        r = self.running[jid]
        self._joblog(jid, f"{label}: " + " | ".join(" ".join(_q(c) for c in cmd) for cmd in cmds))
        procs, prev = [], None
        try:
            for i, cmd in enumerate(cmds):
                last = i == len(cmds) - 1
                rfd = wfd = None
                if not last:
                    rfd, wfd = os.pipe()
                p = await asyncio.create_subprocess_exec(
                    *cmd, stdin=prev if prev is not None else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE if last else wfd, stderr=asyncio.subprocess.PIPE)
                if prev is not None:
                    os.close(prev)
                if wfd is not None:
                    os.close(wfd)
                prev = rfd
                procs.append(p)
        except Exception:
            for p in procs:
                p.kill()
            raise
        r["proc"], r["extra_procs"] = procs[-1], procs[:-1]
        tail = []

        async def drain(stream, name):
            with open(self.joblog_path(jid), "a", encoding="utf-8") as lf:
                async for raw in stream:
                    line = raw.decode("utf-8", "replace").strip()
                    if line:
                        tail.append(f"{name}: {line}")
                        del tail[:-40]
                        lf.write(f"    {name}: {line}\n")
                        lf.flush()

        await asyncio.gather(*(drain(p.stderr, os.path.basename(c[0])) for p, c in zip(procs, cmds)),
                             drain(procs[-1].stdout, os.path.basename(cmds[-1][0])))
        rcs = [await p.wait() for p in procs]
        r["proc"], r["extra_procs"] = None, []
        return next((x for x in rcs if x), 0), "\n".join(tail)

    async def _dolby_vision(self, jid, src, info, pl, preset, tmp, L):
        """Put the source's Dolby Vision metadata back into a converted file (preset dolby_vision=keep).

        The GPU encoder re-encodes only the HDR10 base layer; the per-frame DV metadata (RPUs) is lost. So the
        encoded video is taken back out as a raw HEVC stream, the source's RPUs are injected into it (dovi_tool),
        and mkvmerge muxes it with the audio, subtitles, attachments and chapters of the ffmpeg output, writing
        the DV record itself. Returns None on success, else an error message."""
        work = tmp + ".dv"
        os.makedirs(work, exist_ok=True)
        enc, rpu, enc_dv = (os.path.join(work, n) for n in ("enc.hevc", "rpu.bin", "enc.dv.hevc"))
        muxed = os.path.join(work, "out.mkv")
        r = self.running[jid]
        try:
            self.db.update_job(jid, message="Dolby Vision: re-injecting metadata")
            rc, out, _ = await media.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                          "stream=r_frame_rate", "-of", "default=nw=1:nk=1", tmp])
            fps = (out.strip().splitlines() or [""])[0].strip(", ")
            if not re.fullmatch(r"\d+(/\d+)?", fps):
                return f"could not read the frame rate ({out.strip()!r})"
            rc, _ = await self._step(jid, [["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", tmp,
                                            "-map", "0:v:0", "-c", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", enc]],
                                     "Extract encoded video")
            if rc or r["cancel"]:
                return f"extracting encoded video failed (exit {rc})"
            # Profile 7 (dual layer, from discs) becomes single-layer 8.1; others keep their profile.
            mode = ["-m", "2"] if info.get("dv_profile") == 7 else []
            vsrc = info.get("vindex")
            rc, _ = await self._step(jid, [
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", src,
                 "-map", f"0:{vsrc}" if vsrc is not None else "0:v:0", "-c", "copy",
                 "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-"],
                ["dovi_tool", *mode, "extract-rpu", "-", "-o", rpu]], "Extract Dolby Vision metadata from source")
            if rc or r["cancel"]:
                return f"extracting Dolby Vision metadata failed (exit {rc})"
            rc, _ = await self._step(jid, [["dovi_tool", "inject-rpu", "-i", enc, "--rpu-in", rpu, "-o", enc_dv]],
                                     "Inject Dolby Vision metadata")
            if rc or r["cancel"]:
                return f"injecting Dolby Vision metadata failed (exit {rc})"
            rc, _ = await self._step(jid, [["mkvmerge", "-q", "-o", muxed, "--default-duration", f"0:{fps}p",
                                            enc_dv, "-D", tmp]], "Mux")
            if rc not in (0, 1) or r["cancel"]:   # mkvmerge: 1 = finished with warnings
                return f"muxing failed (exit {rc})"
            os.replace(muxed, tmp)
            L("Dolby Vision metadata re-injected.")
            return None
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------ housekeeping
    async def _housekeeping(self):
        last_scan = time.time()
        while True:
            try:
                await asyncio.sleep(60)
                self.purge_trash()
                self.prune_logs()
                hrs = float(self.settings.get("scan_interval_hours") or 0)
                if hrs > 0 and time.time() - last_scan > hrs * 3600 and not self.scan_state["active"]:
                    last_scan = time.time()
                    await self.scheduled_scan()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("housekeeping error")

    async def scheduled_scan(self):
        """Scan each root (or watch folder) in turn; watch folders auto-queue eligible files."""
        watches = [w for w in self.settings.get("watch_folders", []) if w.get("enabled") and w.get("path")]
        targets = [(w["path"], {"preset_id": w.get("preset_id") or self.cfg.default_preset()["id"]}) for w in watches]
        watched = {w["path"] for w in watches}
        targets += [(r, None) for r in self.roots.values() if r not in watched]
        for path, aq in targets:
            if not os.path.isdir(path):
                continue
            self.scan_task = asyncio.create_task(self._scan(path, aq))
            await self.scan_task

    def trash_info(self):
        out = []
        for name, root in self.roots.items():
            t = os.path.join(root, TRASH_DIR)
            size = count = 0
            for td in (os.path.join(root, d) for d in TRASH_DIRS):
                if not os.path.isdir(td):
                    continue
                for dp, _, fns in os.walk(td):
                    for fn in fns:
                        try:
                            size += os.path.getsize(os.path.join(dp, fn))
                            count += 1
                        except OSError:
                            pass
            out.append({"root": root, "path": t, "files": count, "bytes": size})
        return out

    def purge_trash(self, force_all=False):
        days = float(self.settings.get("trash_retention_days", 7))
        cutoff = time.time() - days * 86400
        removed = 0
        for t in (os.path.join(root, d) for root in self.roots.values() for d in TRASH_DIRS):
            if not os.path.isdir(t):
                continue
            for d in os.listdir(t):
                p = os.path.join(t, d)
                try:
                    dt = datetime.strptime(d, "%Y-%m-%d").timestamp() + 86400
                except ValueError:
                    continue
                if force_all or dt < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
                    log.info("Trash purged: %s", p)
        return removed

    def prune_logs(self):
        days = float(self.settings.get("job_log_retention_days", 60))
        cutoff = time.time() - days * 86400
        for f in self.jobdir.glob("*.log"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass


def _num(v):
    try:
        x = float(v)
        return x if x == x and x >= 0 else None
    except (TypeError, ValueError):
        return None


def _q(s):
    import shlex
    return shlex.quote(s)


def fmt_size(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024


def fmt_dur(s):
    if not s:
        return "?"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
