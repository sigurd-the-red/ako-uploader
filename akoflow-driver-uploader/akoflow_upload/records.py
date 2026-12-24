"""Upload records and the run view (contract ``akoflow.metadata-uploads/v1``).

AkôHub stores workflows, metadata and, for every uploaded file, its SHA-256 with a pointer
to where the bytes live. After a complete upload the activity leaves, at the workspace
root (next to the local manifest):

* ``.akoflow-uploads/<upload_id>.json`` – this upload's **record**
  (``akoflow.upload-record/v1``). AkôFlow copies a producer's workspace into its consumers,
  so the directory accumulates every upload ("checkpoint") upstream in the DAG; distinct
  names mean fan-in branches never overwrite each other.
* ``metadata_uploads.json`` – the **run view** (``akoflow.metadata-uploads/v1``): this
  record at top level, the hub outcome, and every earlier record found in
  ``.akoflow-uploads/``, oldest first.

Both are written only when the upload completed (never on dry runs or failures),
atomically (temporary file + ``os.replace``), and are never selected for upload.
"""
from __future__ import annotations

import glob
import json
import os
import re
import secrets
import urllib.parse
import uuid
from typing import Callable, Optional

from .provenance import utc_now

RECORD_SCHEMA = "akoflow.upload-record/v1"
VIEW_SCHEMA = "akoflow.metadata-uploads/v1"
DEFAULT_NAME = "metadata_uploads.json"
RECORDS_DIR = ".akoflow-uploads"
MAX_BYTES = 8 * 1024 * 1024          # one upload record
MAX_VIEW_BYTES = 64 * 1024 * 1024    # the run view (record + earlier records); the core reads up to 64 MiB
MAX_ENTRIES = 20_000
MAX_CONTAINS = 10_000                # archive members per entry (hub and core limit)
MAX_PATH_BYTES = 1024
MAX_URI_BYTES = 2048

# Item.role -> contract role
ROLES = {
    "original": "data",
    "blanked": "derived",        # a source file with its per-run fields blank (serialization.per_run_fields)
    "derived": "derived",
    "compressed": "derived",
    "values": "derived",
    "sidecar": "metadata",       # Frictionless table resource
    "bag-tag": "metadata",
    "ro-crate": "metadata",
    "archive": "archive",
    "manifest": "manifest",
}
SOURCE_ROLES = {"original", "blanked"}  # published under the path the file has in the workspace
HUB_LOOKUP_ROLES = {"data", "derived", "archive"}
# metadata items that do not depend on the run (same table -> same bytes), so AkôHub may know them too.
# Manifests, RO-Crates and BagIt tag files name the upload and are never looked up.
HUB_LOOKUP_EXTRA_ITEM_ROLES = {"sidecar"}

# Item.status -> contract "stored"
STORED = {
    "uploaded": "uploaded",
    "skipped_identical": "already-present",   # identical bytes already at this key (rerun, skip)
    "reused": "already-present",              # content-addressed hit at this exact key
    "deduplicated": "already-present",        # Dataverse: identical bytes already in this dataset (other file)
    "reused_released": "reused",              # identical file of a released Dataverse dataset, not uploaded
    "reused_hub": "reused",                   # AkôHub already knew the SHA-256, not uploaded
}

VERIFIED = {"verified": "checksum", "size-only": "size"}

URI_SCHEMES = {"s3", "gs", "https", "http", "doi"}
QUERY_KEYS = {"persistentId", "fileId", "versionId", "generation", "version"}
SIGNED_RE = re.compile(r"(x-amz-|x-goog-|signature|token)", re.IGNORECASE)
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class RecordError(Exception):
    """A record could not be produced within the contract's limits."""


# --------------------------------------------------------------------------- field rules
def valid_path(path) -> bool:
    if not isinstance(path, str) or not path or "\0" in path or path.startswith("/") or "\\" in path:
        return False
    if any(part in ("", ".", "..") for part in path.split("/")):
        return False
    return len(path.encode("utf-8")) <= MAX_PATH_BYTES


def _valid_query_and_userinfo(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if "@" in parts.netloc:
        return False
    for key, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if key not in QUERY_KEYS or SIGNED_RE.search(key):
            return False
    return True


def valid_uri(uri, driver: str) -> bool:
    """Contract rule for ``uri``: scheme s3|gs|https|http|doi, ``file`` only for the local
    driver; no userinfo; query keys only from QUERY_KEYS; at most 2048 bytes."""
    if not isinstance(uri, str) or not uri or len(uri.encode("utf-8")) > MAX_URI_BYTES:
        return False
    scheme = uri.split(":", 1)[0].lower()
    if scheme == "file":
        return driver == "local" and _valid_query_and_userinfo(uri)
    if scheme not in URI_SCHEMES:
        return False
    if scheme == "doi":
        return "?" not in uri and "@" not in uri
    return _valid_query_and_userinfo(uri)


def valid_access_url(url) -> bool:
    if url is None:
        return True
    return (isinstance(url, str) and url.split(":", 1)[0].lower() in ("http", "https")
            and len(url.encode("utf-8")) <= MAX_URI_BYTES and _valid_query_and_userinfo(url))


def record_problems(record) -> list:
    """Structural check of an upload record read from disk (earlier uploads)."""
    problems = []
    if not isinstance(record, dict):
        return ["not a JSON object"]
    if record.get("schema") != RECORD_SCHEMA:
        problems.append(f"schema is not {RECORD_SCHEMA}")
    for key in ("upload_id", "run_key", "created_at"):
        if not isinstance(record.get(key), str) or not record.get(key):
            problems.append(f"{key} missing")
    if not isinstance(record.get("source"), dict) or not record["source"].get("driver"):
        problems.append("source missing")
    files = record.get("files")
    if not isinstance(files, list):
        problems.append("files missing")
    else:
        for i, entry in enumerate(files):
            if not isinstance(entry, dict) or not valid_path(entry.get("path")) \
                    or not HEX64.match(str(entry.get("sha256", ""))):
                problems.append(f"files[{i}] invalid")
                break
    return problems


# --------------------------------------------------------------------------- paths
def workspace_prefix(source_dir: str, workspace: str) -> tuple:
    """POSIX prefix that turns source_dir-relative paths into workspace-relative ones:
    ("", None) when source_dir is the workspace, ("sub/dir/", None) below it, and
    ("", warning) when it is outside the workspace (paths stay source_dir-relative)."""
    rel = os.path.relpath(os.path.abspath(source_dir), os.path.abspath(workspace))
    if rel == ".":
        return "", None
    if os.path.isabs(rel) or rel == ".." or rel.startswith(".." + os.sep):
        return "", (f"source_dir {source_dir} is outside the workspace {workspace}: upload-record paths "
                    "are relative to source_dir")
    return rel.replace(os.sep, "/").strip("/") + "/", None


# --------------------------------------------------------------------------- entries
def _per_run(taken: Optional[dict], values: dict) -> dict:
    """``{"per_run": {"sha256": ..., "fields": {field: position in per_run_values}}}``, or nothing. ``values``
    (``{characters: position}``) collects the values of the whole record, so that a date or run id that many
    files share is stored once and each file only holds its position."""
    if not taken:
        return {}
    return {"per_run": {"sha256": taken["sha256"],
                        "fields": {field: values.setdefault(text, len(values))
                                   for field, text in taken["values"].items()}}}


def entry(item, location: dict, path_prefix: str = "", path: Optional[str] = None,
          per_run_values: Optional[dict] = None) -> dict:
    """One ``files[]`` entry for a stored :class:`akoflow_upload.transfer.Item`. Paths of
    source files (alone or as archive members) get ``path_prefix`` so they are workspace-relative;
    derived/metadata files keep the name they were published under."""
    values = {} if per_run_values is None else per_run_values
    verification = item.verification.status if item.verification else None
    contains = []
    if item.role == "archive":
        contains = [{"path": (path_prefix if m.get("role") in SOURCE_ROLES else "") + m["path"],
                     "sha256": m["sha256"], "size": m["size"], **_per_run(m.get("per_run"), values)}
                    for m in item.members or []]
        contains = [m for m in contains if valid_path(m["path"])]
    if path is None:
        path = (path_prefix if item.role in SOURCE_ROLES else "") + item.relpath
    record = {
        "path": path,
        "sha256": item.digests.sha256,
        "size": item.digests.size,
        "media_type": item.content_type,
        "role": ROLES.get(item.role, "data"),
        "uri": location["uri"],
        "access_url": location.get("access_url"),
        "public": location.get("public"),
        "stored": STORED[item.status],
        "verified": "none" if item.status == "reused_hub" else VERIFIED.get(verification, "none"),
        "storage": location.get("storage") or {},
        "contains": contains,
        **_per_run(item.per_run, values),
    }
    if record["stored"] == "reused":
        record["reused_from"] = item.reused_from or {"via": "dataverse-search", "upload_id": None, "run_key": None}
    return record


def item_location(item, backend) -> dict:
    """Where the item's bytes live: the hub's location for hub-reused items, else the backend's."""
    if item.status == "reused_hub" and item.hub_location:
        loc = item.hub_location
        return {"uri": loc["uri"], "access_url": loc.get("access_url"), "public": loc.get("public"),
                "storage": loc.get("storage") or {}}
    return backend.location(item.key, item.remote)


def build_files(items: list, backend, *, manifest_item, manifest_name: str, path_prefix: str,
                driver: str, warn: Callable[[str], None], per_run_values: Optional[dict] = None) -> list:
    """The record's ``files``; ``per_run_values`` is filled with ``{characters: position}`` (see :func:`_per_run`)."""
    files = []
    for item in items:
        if item.status not in STORED:
            raise RecordError(f"{item.relpath} was not stored ({item.status})")
        record = entry(item, item_location(item, backend), path_prefix, per_run_values=per_run_values)
        if len(record["contains"]) > MAX_CONTAINS:
            warn(f"upload record: {item.relpath} has {len(record['contains'])} archive members; only the first "
                 f"{MAX_CONTAINS} are listed in contains (hub and core limit), the manifest lists all")
            record["contains"] = record["contains"][:MAX_CONTAINS]
        if not valid_path(record["path"]):
            warn(f"upload record: {item.relpath!r} is not a valid contract path; left out")
            continue
        if not valid_uri(record["uri"], driver) or not valid_access_url(record["access_url"]):
            warn(f"upload record: the URI of {item.relpath} breaks the contract's rules; left out")
            continue
        files.append(record)
    # the stored manifest is cataloged too (its stored bytes, under the name it was published as)
    manifest_record = entry(manifest_item, backend.location(manifest_item.key, manifest_item.remote),
                            path=manifest_name)
    manifest_record["role"] = "manifest"
    if valid_path(manifest_record["path"]):
        files.append(manifest_record)
    else:
        warn(f"upload record: manifest name {manifest_record['path']!r} is not a valid contract path; left out")
    if len(files) > MAX_ENTRIES:
        raise RecordError(f"{len(files)} entries exceed the {MAX_ENTRIES} an upload record may hold")
    return files


# --------------------------------------------------------------------------- earlier records / run key
def read_earlier(workspace: str, own_upload_id: str, warn: Callable[[str], None],
                 run_id: Optional[str] = None) -> list:
    """Valid records in ``<workspace>/.akoflow-uploads/`` other than ours, oldest first
    (created_at, then upload_id). Unreadable or invalid files are skipped with a warning.
    With a ``run_id``, records of *another* known run (non-null, different run_id) are
    ignored: a folder reused for a new run must not merge the two runs."""
    found = []
    for path in sorted(glob.glob(os.path.join(workspace, RECORDS_DIR, "*.json"))):
        name = os.path.basename(path)
        try:
            with open(path, encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            warn(f"skipping unreadable upload record {RECORDS_DIR}/{name}: {exc}")
            continue
        problems = record_problems(record)
        if problems:
            warn(f"skipping invalid upload record {RECORDS_DIR}/{name}: {'; '.join(problems)}")
            continue
        if record["upload_id"] == own_upload_id:
            continue
        if run_id and record.get("run_id") and record["run_id"] != run_id:
            warn(f"ignoring upload record {RECORDS_DIR}/{name}: it belongs to run {record['run_id']}, "
                 f"not {run_id}")
            continue
        found.append(record)
    found.sort(key=lambda r: (r["created_at"], r["upload_id"]))
    return found


def derive_run_key(run_id: Optional[str], earlier: list) -> str:
    if run_id:
        return run_id
    if earlier:
        return earlier[0]["run_key"]
    return "run-" + secrets.token_hex(6)


def build_record(*, workflow_id, run_id, run_key, upload_id, activity_id, activity_name, source: dict,
                 manifest: dict, files: list, per_run_values: Optional[list] = None) -> dict:
    return {
        "schema": RECORD_SCHEMA,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "run_key": run_key,
        "upload_id": upload_id,
        "activity_id": activity_id,
        "activity_name": activity_name,
        "created_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "manifest": manifest,
        **({"per_run_values": per_run_values} if per_run_values else {}),
        "files": files,
    }


def build_view(record: dict, hub: dict, earlier: list) -> dict:
    view = dict(record)
    view["schema"] = VIEW_SCHEMA
    view["hub"] = hub
    view["earlier_uploads"] = [{k: v for k, v in r.items() if k != "schema"} for r in earlier]
    return view


# --------------------------------------------------------------------------- writing
def earlier_reference(record: dict) -> dict:
    """Compact stand-in for an earlier record when the run view would be too large."""
    return {"upload_id": record["upload_id"], "activity_name": record.get("activity_name"),
            "created_at": record["created_at"], "file_count": len(record.get("files") or []),
            "record": f"{RECORDS_DIR}/{record['upload_id']}.json"}


def encode(document: dict) -> bytes:
    return (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def write_atomic(path: str, document: dict, limit: int = MAX_BYTES) -> tuple:
    """Write ``document`` to ``path`` through a temporary file in the same directory and
    ``os.replace``: a reader never sees a partial file. Returns (size, sha256)."""
    import hashlib

    data = encode(document)
    if len(data) > limit:
        raise RecordError(f"{os.path.basename(path)} would be {len(data)} bytes (limit {limit})")
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f".{os.path.basename(path)}.tmp-{os.getpid()}-{uuid.uuid4().hex[:12]}")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return len(data), hashlib.sha256(data).hexdigest()


def not_written_reason(*, enabled, complete: bool, manifest_stored: bool, left_existing: list) -> Optional[str]:
    if not enabled:
        return "disabled (provenance.metadata_uploads is null)"
    if not complete:
        return "upload incomplete"
    if not manifest_stored:
        return "the manifest was not stored at the destination (provenance.upload_manifest is false)"
    if left_existing:
        return ("some destination objects hold different content and were left untouched "
                "(if_exists: skip); the contract requires every object to be stored")
    return None
