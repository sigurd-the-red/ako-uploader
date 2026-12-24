"""SQLite storage for the local AkôHub (WAL mode, one connection per operation, writes serialized).

Tables
------
workflows  (org, workflow_id)            created on first sight of an upload record
uploads    one row per upload_id         the stored record (JSON, as received) + summary columns
refs       one row per file of a record  (upload_id, path, sha256, size, role, stored, uri, entry);
           entry = the file entry without per_run and contains, which only the record keeps
objects    one row per known SHA-256     its size (a SHA-256 has exactly one size)
locations  UNIQUE(sha256, uri)           where the bytes live; attributed to the upload that
                                         registered it first ("oldest first" = upload order)
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import sqlite3
import threading
from contextlib import contextmanager

from .validate import parse_timestamp

DB_NAME = "akohub.sqlite3"
DEDUP_ROLES = ("data", "derived", "archive")   # roles the uploader looks up (§5.1)
REGISTERING = ("uploaded", "already-present")  # stored values that add a location (§6)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workflows (
    org TEXT NOT NULL, workflow_id TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (org, workflow_id));
CREATE TABLE IF NOT EXISTS uploads (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    upload_id TEXT NOT NULL UNIQUE,
    org TEXT NOT NULL, workflow_id TEXT NOT NULL, run_key TEXT NOT NULL,
    run_id TEXT, activity_id TEXT, activity_name TEXT,
    created_at TEXT NOT NULL, received_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    driver TEXT NOT NULL, record TEXT NOT NULL,
    files INTEGER NOT NULL, uploaded INTEGER NOT NULL, reused INTEGER NOT NULL,
    already INTEGER NOT NULL, bytes INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS uploads_run ON uploads (run_key, created_at, seq);
CREATE INDEX IF NOT EXISTS uploads_workflow ON uploads (org, workflow_id, seq);
CREATE TABLE IF NOT EXISTS refs (
    upload_id TEXT NOT NULL, idx INTEGER NOT NULL,
    path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
    role TEXT NOT NULL, stored TEXT NOT NULL, uri TEXT NOT NULL, entry TEXT NOT NULL,
    PRIMARY KEY (upload_id, idx));
CREATE INDEX IF NOT EXISTS refs_sha ON refs (sha256, uri);
CREATE TABLE IF NOT EXISTS objects (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL, uri TEXT NOT NULL, access_url TEXT, driver TEXT,
    public TEXT NOT NULL, storage TEXT NOT NULL, source TEXT NOT NULL,
    upload_id TEXT NOT NULL, upload_seq INTEGER NOT NULL, run_key TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE (sha256, uri));
CREATE INDEX IF NOT EXISTS locations_order ON locations (sha256, upload_seq, id);
CREATE INDEX IF NOT EXISTS locations_upload ON locations (upload_id);
"""


class Conflict(Exception):
    """The record is valid but contradicts what the hub already stores (HTTP 409)."""


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def with_values(entry: dict, values: list) -> dict:
    """A file entry of a record whose ``per_run_values`` are ``values``, with the values themselves
    (``per_run.values``) instead of their positions (``per_run.fields``), also in an archive's members (§4)."""
    def resolve(node):
        per_run = node.get("per_run")
        if not per_run:
            return node
        return dict(node, per_run={"sha256": per_run["sha256"],
                                   "values": {name: values[at] for name, at in per_run["fields"].items()}})

    if not values:
        return entry
    entry = resolve(entry)
    if entry.get("contains"):
        entry = dict(entry, contains=[resolve(member) for member in entry["contains"]])
    return entry


class Store:
    def __init__(self, data_dir: str):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(os.path.abspath(data_dir), DB_NAME)
        self._write_lock = threading.Lock()
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA_SQL)
            conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', '1')")
            conn.commit()

    # ------------------------------------------------------------------ connections
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def reading(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            try:
                conn.execute("ROLLBACK")
            finally:
                conn.close()

    @contextmanager
    def writing(self):
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                conn.close()

    # ------------------------------------------------------------------ writes
    def ingest(self, record: dict, org: str) -> tuple:
        """Store a validated upload record. Returns (http_status, response_body).

        Idempotent by upload_id: a re-POST replaces the stored record, keeps its place in the
        upload order (so "oldest first" does not change) and returns the same body."""
        upload_id = record["upload_id"]
        run_key = record["run_key"]
        workflow_id = record["workflow_id"]
        source = record["source"]
        files = record["files"]
        now = utc_now()
        with self.writing() as conn:
            other = conn.execute(
                "SELECT org, workflow_id FROM uploads WHERE run_key = ? AND upload_id != ? LIMIT 1",
                (run_key, upload_id)).fetchone()
            if other is not None and (other["org"], other["workflow_id"]) != (org, workflow_id):
                raise Conflict(f"run_key {run_key!r} already belongs to workflow "
                               f"{other['org']}/{other['workflow_id']}")

            existing = conn.execute("SELECT seq, received_at FROM uploads WHERE upload_id = ?",
                                    (upload_id,)).fetchone()
            old_pairs, old_shas = [], set()
            if existing is not None:
                old_pairs = [(r["sha256"], r["uri"]) for r in conn.execute(
                    "SELECT sha256, uri FROM locations WHERE upload_id = ?", (upload_id,))]
                old_shas = {r["sha256"] for r in conn.execute(
                    "SELECT DISTINCT sha256 FROM refs WHERE upload_id = ?", (upload_id,))}
                conn.execute("DELETE FROM locations WHERE upload_id = ?", (upload_id,))
                conn.execute("DELETE FROM refs WHERE upload_id = ?", (upload_id,))
                self._drop_orphan_objects(conn, old_shas)

            counts = {s: 0 for s in ("uploaded", "reused", "already-present")}
            for entry in files:
                counts[entry["stored"]] += 1
            summary = (org, workflow_id, run_key, record.get("run_id"), record.get("activity_id"),
                       record.get("activity_name"), parse_timestamp(record["created_at"]),
                       source["driver"], _dumps(record), len(files), counts["uploaded"],
                       counts["reused"], counts["already-present"], sum(e["size"] for e in files))
            if existing is None:
                cur = conn.execute(
                    "INSERT INTO uploads (org, workflow_id, run_key, run_id, activity_id, activity_name,"
                    " created_at, driver, record, files, uploaded, reused, already, bytes,"
                    " upload_id, received_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    summary + (upload_id, now, now))
                seq, received_at, status = cur.lastrowid, now, 201
            else:
                conn.execute(
                    "UPDATE uploads SET org=?, workflow_id=?, run_key=?, run_id=?, activity_id=?,"
                    " activity_name=?, created_at=?, driver=?, record=?, files=?, uploaded=?, reused=?,"
                    " already=?, bytes=?, updated_at=? WHERE upload_id=?",
                    summary + (now, upload_id))
                seq, received_at, status = existing["seq"], existing["received_at"], 200
            conn.execute("INSERT OR IGNORE INTO workflows (org, workflow_id, created_at) VALUES (?,?,?)",
                         (org, workflow_id, now))

            for idx, entry in enumerate(files):
                sha, size = entry["sha256"], entry["size"]
                known = conn.execute("SELECT size FROM objects WHERE sha256 = ?", (sha,)).fetchone()
                if known is None:
                    conn.execute("INSERT INTO objects (sha256, size) VALUES (?, ?)", (sha, size))
                elif known["size"] != size:
                    raise Conflict(f"{entry['path']}: sha256 {sha} is known with size {known['size']}, "
                                   f"not {size}")
                conn.execute(
                    "INSERT INTO refs (upload_id, idx, path, sha256, size, role, stored, uri, entry)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (upload_id, idx, entry["path"], sha, size, entry["role"], entry["stored"],
                     entry["uri"], _dumps({k: v for k, v in entry.items() if k not in ("per_run", "contains")})))
                if entry["stored"] in REGISTERING:
                    self._add_location(conn, entry, source, upload_id, seq, run_key, received_at)

            # locations this upload used to own and no longer lists: hand them to the oldest other
            # upload that still lists them, or drop them
            for sha, uri in old_pairs:
                if conn.execute("SELECT 1 FROM locations WHERE sha256=? AND uri=?", (sha, uri)).fetchone():
                    continue
                heir = conn.execute(
                    "SELECT r.entry, u.upload_id, u.seq, u.run_key, u.received_at, u.record"
                    " FROM refs r JOIN uploads u ON u.upload_id = r.upload_id"
                    " WHERE r.sha256=? AND r.uri=? AND r.stored IN ('uploaded','already-present')"
                    " ORDER BY u.seq LIMIT 1", (sha, uri)).fetchone()
                if heir is not None:
                    self._add_location(conn, json.loads(heir["entry"]), json.loads(heir["record"])["source"],
                                       heir["upload_id"], heir["seq"], heir["run_key"], heir["received_at"])
            self._drop_orphan_objects(conn, old_shas)

            registered = conn.execute("SELECT COUNT(*) FROM locations WHERE upload_id = ?",
                                      (upload_id,)).fetchone()[0]
        return status, {"upload_id": upload_id, "run_key": run_key, "registered": registered,
                        "referenced": len(files)}

    @staticmethod
    def _add_location(conn, entry, source, upload_id, seq, run_key, registered_at):
        storage = entry.get("storage") or {}
        driver = storage.get("driver") or source.get("driver")
        conn.execute(
            "INSERT OR IGNORE INTO locations (sha256, uri, access_url, driver, public, storage, source,"
            " upload_id, upload_seq, run_key, registered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (entry["sha256"], entry["uri"], entry.get("access_url"), driver, _dumps(entry.get("public")),
             _dumps(storage), _dumps(source), upload_id, seq, run_key, registered_at))

    @staticmethod
    def _drop_orphan_objects(conn, shas):
        for sha in shas:
            conn.execute("DELETE FROM objects WHERE sha256 = ? AND NOT EXISTS"
                         " (SELECT 1 FROM refs WHERE sha256 = ?)", (sha, sha))

    # ------------------------------------------------------------------ API reads
    @staticmethod
    def _location(row) -> dict:
        return {"uri": row["uri"], "access_url": row["access_url"], "driver": row["driver"],
                "public": json.loads(row["public"]), "storage": json.loads(row["storage"]),
                "source": json.loads(row["source"]), "upload_id": row["upload_id"],
                "run_key": row["run_key"], "registered_at": row["registered_at"]}

    def lookup(self, hashes: list) -> dict:
        found = {}
        with self.reading() as conn:
            for start in range(0, len(hashes), 500):
                chunk = hashes[start:start + 500]
                marks = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT l.*, o.size FROM locations l JOIN objects o ON o.sha256 = l.sha256"
                    f" WHERE l.sha256 IN ({marks}) ORDER BY l.sha256, l.upload_seq, l.id", chunk)
                for row in rows:
                    item = found.setdefault(row["sha256"], {"sha256": row["sha256"], "size": row["size"],
                                                            "locations": []})
                    item["locations"].append(self._location(row))
        return {sha: found[sha] for sha in hashes if sha in found}

    def get_object(self, sha: str, *, with_context=False, ref_limit=None):
        with self.reading() as conn:
            obj = conn.execute("SELECT sha256, size FROM objects WHERE sha256 = ?", (sha,)).fetchone()
            if obj is None:
                return None
            locations = [self._location(r) for r in conn.execute(
                "SELECT * FROM locations WHERE sha256 = ? ORDER BY upload_seq, id", (sha,))]
            sql = ("SELECT u.run_key, r.upload_id, r.path, r.stored, u.org, u.workflow_id, u.created_at,"
                   " r.role, CASE WHEN r.role = 'derived' THEN json_extract(u.record,"
                   "  '$.files[' || r.idx || '].per_run', '$.per_run_values') END AS per_run"
                   " FROM refs r JOIN uploads u ON u.upload_id = r.upload_id WHERE r.sha256 = ?"
                   " ORDER BY u.seq, r.idx")
            params = [sha]
            if ref_limit is not None:
                sql += " LIMIT ?"
                params.append(ref_limit)
            references = []
            for r in conn.execute(sql, params):
                ref = {"run_key": r["run_key"], "upload_id": r["upload_id"], "path": r["path"],
                       "stored": r["stored"]}
                per_run, values = json.loads(r["per_run"] or "[null, null]")
                if per_run:
                    ref = with_values(dict(ref, per_run=per_run), values)
                if with_context:
                    ref.update(org=r["org"], workflow_id=r["workflow_id"], created_at=r["created_at"],
                               role=r["role"])
                references.append(ref)
            result = {"sha256": obj["sha256"], "size": obj["size"], "locations": locations,
                      "references": references}
            if with_context:
                result["reference_count"] = conn.execute(
                    "SELECT COUNT(*) FROM refs WHERE sha256 = ?", (sha,)).fetchone()[0]
            return result

    def get_upload(self, upload_id: str):
        with self.reading() as conn:
            row = conn.execute("SELECT record FROM uploads WHERE upload_id = ?", (upload_id,)).fetchone()
        return None if row is None else json.loads(row["record"])

    def get_run(self, run_key: str, *, with_meta=False):
        with self.reading() as conn:
            rows = conn.execute(
                "SELECT * FROM uploads WHERE run_key = ? ORDER BY created_at, seq", (run_key,)).fetchall()
        if not rows:
            return None
        records = [json.loads(r["record"]) for r in rows]
        merged = {}
        for record in records:
            for entry in record["files"]:
                merged.pop(entry["path"], None)  # latest per path, in the order it was last seen
                merged[entry["path"]] = with_values(entry, record.get("per_run_values"))
        result = {"run_key": run_key, "workflow_id": rows[-1]["workflow_id"], "uploads": records,
                  "files": list(merged.values())}
        if with_meta:
            result["org"] = rows[-1]["org"]
            result["meta"] = [dict(r) for r in rows]
        return result

    def stats(self) -> dict:
        with self.reading() as conn:
            return self._stats(conn)

    @staticmethod
    def _stats(conn, where="", params=()):
        one = lambda sql, p=(): conn.execute(sql, p).fetchone()[0]  # noqa: E731
        return {
            "workflows": one("SELECT COUNT(*) FROM workflows"),
            "runs": one("SELECT COUNT(DISTINCT run_key) FROM uploads"),
            "uploads": one("SELECT COUNT(*) FROM uploads"),
            "file_references": one("SELECT COUNT(*) FROM refs"),
            "unique_files": one("SELECT COUNT(DISTINCT sha256) FROM locations"),
            "bytes_referenced": one("SELECT COALESCE(SUM(size), 0) FROM refs"),
            "bytes_stored": one("SELECT COALESCE(SUM(size), 0) FROM objects o WHERE EXISTS"
                                " (SELECT 1 FROM locations l WHERE l.sha256 = o.sha256)"),
        }

    # ------------------------------------------------------------------ page reads
    def dashboard(self, recent=15) -> dict:
        marks = ",".join("?" * len(DEDUP_ROLES))
        with self.reading() as conn:
            stats = self._stats(conn)
            dedup = conn.execute(
                f"SELECT COUNT(*) AS refs, COALESCE(SUM(size),0) AS bytes,"
                f" SUM(stored='reused') AS reused FROM refs WHERE role IN ({marks})", DEDUP_ROLES).fetchone()
            stored = conn.execute(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(o.size),0) AS bytes FROM objects o"
                f" WHERE EXISTS (SELECT 1 FROM locations l WHERE l.sha256 = o.sha256)"
                f" AND EXISTS (SELECT 1 FROM refs r WHERE r.sha256 = o.sha256 AND r.role IN ({marks}))",
                DEDUP_ROLES).fetchone()
            other = conn.execute(
                f"SELECT COUNT(*) FROM refs WHERE role NOT IN ({marks})", DEDUP_ROLES).fetchone()[0]
            # position = place of the upload in its run, in the order of get_run (created_at, seq)
            uploads = [dict(r) for r in conn.execute(
                "SELECT upload_id, org, workflow_id, run_key, activity_name, activity_id, created_at,"
                " received_at, driver, files, uploaded, reused, already,"
                " (SELECT COUNT(*) FROM uploads p WHERE p.run_key = u.run_key AND (p.created_at < u.created_at"
                "  OR (p.created_at = u.created_at AND p.seq <= u.seq))) AS position"
                " FROM uploads u ORDER BY seq DESC LIMIT ?", (recent,))]
            workflows = [dict(r) for r in conn.execute(
                "SELECT w.org, w.workflow_id, w.created_at, COUNT(DISTINCT u.run_key) AS runs,"
                " COUNT(u.seq) AS uploads, MAX(u.received_at) AS last FROM workflows w"
                " LEFT JOIN uploads u ON u.org = w.org AND u.workflow_id = w.workflow_id"
                " GROUP BY w.org, w.workflow_id ORDER BY last DESC")]
        return {"stats": stats,
                "dedup": {"references": dedup["refs"], "bytes_referenced": dedup["bytes"],
                          "reused": dedup["reused"] or 0, "stored": stored["n"],
                          "bytes_stored": stored["bytes"], "other_references": other},
                "recent": uploads, "workflows": workflows}

    def workflow(self, org: str, workflow_id: str, *, offset=0, limit=100):
        with self.reading() as conn:
            wf = conn.execute("SELECT * FROM workflows WHERE org = ? AND workflow_id = ?",
                              (org, workflow_id)).fetchone()
            if wf is None:
                return None
            totals = conn.execute(
                "SELECT COUNT(DISTINCT run_key) AS runs, COUNT(*) AS uploads, COALESCE(SUM(files),0) AS files,"
                " COALESCE(SUM(uploaded),0) AS uploaded, COALESCE(SUM(reused),0) AS reused,"
                " COALESCE(SUM(already),0) AS already, COALESCE(SUM(bytes),0) AS bytes"
                " FROM uploads WHERE org = ? AND workflow_id = ?", (org, workflow_id)).fetchone()
            runs = [dict(r) for r in conn.execute(
                "SELECT run_key, MAX(run_id) AS run_id, COUNT(*) AS uploads, SUM(files) AS files,"
                " SUM(uploaded) AS uploaded, SUM(reused) AS reused, SUM(already) AS already,"
                " SUM(bytes) AS bytes, MIN(created_at) AS first, MAX(created_at) AS last, MAX(seq) AS s"
                " FROM uploads WHERE org = ? AND workflow_id = ? GROUP BY run_key"
                " ORDER BY s DESC LIMIT ? OFFSET ?", (org, workflow_id, limit, offset))]
        return {"org": org, "workflow_id": workflow_id, "created_at": wf["created_at"],
                "totals": dict(totals), "runs": runs}

    def upload_locator(self, upload_id: str):
        with self.reading() as conn:
            row = conn.execute("SELECT org, workflow_id, run_key FROM uploads WHERE upload_id = ?",
                               (upload_id,)).fetchone()
        return None if row is None else dict(row)

    def search(self, query: str, limit=50) -> dict:
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.reading() as conn:
            workflows = [dict(r) for r in conn.execute(
                "SELECT org, workflow_id FROM workflows WHERE workflow_id LIKE ? ESCAPE '\\'"
                " OR org LIKE ? ESCAPE '\\' ORDER BY workflow_id LIMIT ?", (like, like, limit))]
            runs = [dict(r) for r in conn.execute(
                "SELECT DISTINCT org, workflow_id, run_key FROM uploads WHERE run_key LIKE ? ESCAPE '\\'"
                " OR upload_id LIKE ? ESCAPE '\\' OR run_id LIKE ? ESCAPE '\\' LIMIT ?",
                (like, like, like, limit))]
            files = [dict(r) for r in conn.execute(
                "SELECT r.path, r.sha256, r.size, r.stored, u.org, u.workflow_id, u.run_key, r.upload_id"
                " FROM refs r JOIN uploads u ON u.upload_id = r.upload_id"
                " WHERE r.path LIKE ? ESCAPE '\\' OR r.sha256 LIKE ? ESCAPE '\\' ORDER BY u.seq DESC LIMIT ?",
                (like, like, limit))]
        return {"workflows": workflows, "runs": runs, "files": files}
