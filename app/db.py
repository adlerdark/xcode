"""SQLite storage: probe cache, jobs and conversion history."""
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    dir TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    probed_at REAL,
    codec TEXT,
    width INTEGER,
    height INTEGER,
    fps REAL,
    bitrate_kbps INTEGER,
    duration REAL,
    audio TEXT,          -- JSON list of audio codecs
    subs TEXT,           -- JSON list of subtitle codecs
    vindex INTEGER,      -- stream index of the main video stream
    pix_fmt TEXT,
    tagged INTEGER DEFAULT 0,
    probe_error TEXT,
    video_kbps INTEGER,  -- video stream alone (bitrate_kbps is the whole file)
    hdr TEXT,            -- NULL (SDR) | hdr10 | hlg | dv
    dv_profile INTEGER,
    color_primaries TEXT,
    color_transfer TEXT,
    color_space TEXT,
    probe_version INTEGER  -- media.PROBE_VERSION that produced the row; older rows are re-probed
);
CREATE INDEX IF NOT EXISTS files_dir ON files(dir);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    preset_id TEXT NOT NULL,
    preset_name TEXT,
    force INTEGER DEFAULT 0,
    status TEXT NOT NULL,       -- queued|running|done|failed|skipped|cancelled|no_gain
    priority INTEGER DEFAULT 0,
    position REAL NOT NULL,
    batch TEXT,
    created_at REAL,
    started_at REAL,
    finished_at REAL,
    progress REAL DEFAULT 0,
    message TEXT,
    output_path TEXT,
    src_size INTEGER,
    out_size INTEGER,
    src_codec TEXT,
    src_kbps INTEGER,
    target_kbps INTEGER,
    method TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, position);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    result TEXT NOT NULL,       -- converted|no_gain
    source_path TEXT NOT NULL,
    output_path TEXT,
    preset_name TEXT,
    src_size INTEGER,
    out_size INTEGER,
    src_codec TEXT,
    src_kbps INTEGER,
    target_kbps INTEGER,
    duration REAL,
    elapsed REAL,
    method TEXT,
    trashed_to TEXT,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS history_src ON history(source_path);
CREATE INDEX IF NOT EXISTS history_out ON history(output_path);
"""


# Columns added after the first release; created on older databases at startup.
FILE_COLUMNS_ADDED = [("video_kbps", "INTEGER"), ("hdr", "TEXT"), ("dv_profile", "INTEGER"),
                      ("color_primaries", "TEXT"), ("color_transfer", "TEXT"), ("color_space", "TEXT"),
                      ("probe_version", "INTEGER")]


class DB:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            have = {r[1] for r in self.conn.execute("PRAGMA table_info(files)")}
            for col, typ in FILE_COLUMNS_ADDED:
                if col not in have:
                    self.conn.execute(f"ALTER TABLE files ADD COLUMN {col} {typ}")

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        with self.lock:
            r = self.conn.execute(sql, args).fetchone()
            return dict(r) if r else None

    def x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.lastrowid

    def many(self, sql, rows):
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    # ---- files cache -------------------------------------------------
    def upsert_file(self, rec: dict):
        cols = ["path", "dir", "name", "size", "mtime", "probed_at", "codec", "width", "height", "fps",
                "bitrate_kbps", "duration", "audio", "subs", "vindex", "pix_fmt", "tagged", "probe_error"] + \
               [c for c, _ in FILE_COLUMNS_ADDED]
        vals = [rec.get(c) for c in cols]
        self.x(f"INSERT OR REPLACE INTO files ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)

    def files_in_dir(self, d: str):
        return {r["path"]: r for r in self.q("SELECT * FROM files WHERE dir=?", (d,))}

    def files_under(self, d: str):
        d = d.rstrip("/")
        return self.q("SELECT * FROM files WHERE path LIKE ? ESCAPE '\\'", (_like_prefix(d) + "/%",))

    def delete_file(self, path: str):
        self.x("DELETE FROM files WHERE path=?", (path,))

    # ---- jobs ----------------------------------------------------------
    def next_position(self):
        r = self.one("SELECT MAX(position) AS m FROM jobs")
        return (r["m"] or 0) + 1

    def active_paths(self):
        return {r["path"] for r in self.q("SELECT path FROM jobs WHERE status IN ('queued','running')")}

    def update_job(self, jid, **kw):
        if not kw:
            return
        sets = ",".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE jobs SET {sets} WHERE id=?", (*kw.values(), jid))

    def job(self, jid):
        return self.one("SELECT * FROM jobs WHERE id=?", (jid,))

    def add_history(self, **kw):
        kw.setdefault("finished_at", time.time())
        cols = list(kw)
        self.x(f"INSERT INTO history ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(kw.values()))

    def converted_lookup(self, paths):
        """Return {path: history row} for paths that are a conversion output or a converted/no-gain source."""
        out = {}
        paths = list(paths)
        for i in range(0, len(paths), 400):
            chunk = paths[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for r in self.q(f"SELECT * FROM history WHERE output_path IN ({marks}) OR source_path IN ({marks}) "
                            f"ORDER BY finished_at", chunk + chunk):
                if r["output_path"] in chunk and r["result"] == "converted":
                    out[r["output_path"]] = r
                if r["source_path"] in chunk:
                    out.setdefault(r["source_path"], r)
        return out


def _like_prefix(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
