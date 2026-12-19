"""Data-location pointers (``akoflow.data-locations/v1``) for the AkôFlow core and AkôHub.

AkôHub stores workflows and run metadata, not data. After a complete upload the
uploader leaves ``akoflow-data-locations.json`` at the root of the activity workspace:
one durable pointer (URI, access URL, SHA-256, size, how it was stored and verified) per
stored object. The AkôFlow core ingests the file into the run's data catalog
(``data_locations``), and Desktop publishes the catalog to AkôHub.

The format is fixed by the contract ``akoflow-data-locations-v1.md``. The file is written
only when every object was stored and verified and the manifest was stored (never on dry
runs or failures), atomically (temporary file + ``os.replace``), and it is never selected
for upload.
"""
from __future__ import annotations

import json
import os
import uuid
from typing import Optional

from .provenance import utc_now

SCHEMA = "akoflow.data-locations/v1"
DEFAULT_NAME = "akoflow-data-locations.json"
MAX_BYTES = 8 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_PATH_BYTES = 1024
MAX_URI_BYTES = 2048

# Item.role -> contract role
ROLES = {
    "original": "data",
    "derived": "derived",
    "compressed": "derived",
    "values": "derived",
    "sidecar": "metadata",       # Frictionless table resource
    "bag-tag": "metadata",
    "ro-crate": "metadata",
    "archive": "archive",
    "manifest": "manifest",
}

# Item.status -> contract "stored"
STORED = {
    "uploaded": "uploaded",
    "skipped_identical": "already-present",   # identical bytes already at this key (rerun, skip)
    "reused": "already-present",              # content-addressed hit at this exact key
    "deduplicated": "reused",                 # Dataverse already held identical bytes under another file
    "reused_released": "reused",              # identical file of a released Dataverse dataset, not uploaded
}

VERIFIED = {"verified": "checksum", "size-only": "size"}


class LocationsError(Exception):
    """The pointer document could not be produced within the contract's limits."""


def _valid_path(path: str) -> bool:
    if not path or "\0" in path or path.startswith("/") or "\\" in path:
        return False
    if any(part in ("", ".", "..") for part in path.split("/")):
        return False
    return len(path.encode("utf-8")) <= MAX_PATH_BYTES


def workspace_prefix(source_dir: str, workspace: str) -> tuple:
    """POSIX prefix that turns source_dir-relative paths into workspace-relative ones:
    ("", None) when source_dir is the workspace, ("sub/dir/", None) below it, and
    ("", warning) when it is outside the workspace (paths stay source_dir-relative)."""
    rel = os.path.relpath(os.path.abspath(source_dir), os.path.abspath(workspace))
    if rel == ".":
        return "", None
    if os.path.isabs(rel) or rel == ".." or rel.startswith(".." + os.sep):
        return "", (f"source_dir {source_dir} is outside the workspace {workspace}: data-location paths "
                    "are relative to source_dir")
    return rel.replace(os.sep, "/").strip("/") + "/", None


def entry(item, location: dict, path_prefix: str = "", path: Optional[str] = None) -> dict:
    """One ``locations[]`` entry for a stored :class:`akoflow_upload.transfer.Item`. Paths of
    source files (originals, archive members that are originals) get ``path_prefix`` so they
    are workspace-relative; derived/metadata files keep the name they were published under."""
    verification = item.verification.status if item.verification else None
    contains = []
    if item.role == "archive":
        contains = [{"path": (path_prefix if m.get("role") == "original" else "") + m["path"],
                     "sha256": m["sha256"], "size": m["size"]} for m in item.members or []]
    if path is None:
        path = (path_prefix if item.role == "original" else "") + item.relpath
    return {
        "path": path,
        "sha256": item.digests.sha256,
        "size": item.digests.size,
        "media_type": item.content_type,
        "role": ROLES.get(item.role, "data"),
        "uri": location["uri"],
        "access_url": location.get("access_url"),
        "public": location.get("public"),
        "stored": STORED[item.status],
        "verified": VERIFIED.get(verification, "none"),
        "storage": location.get("storage") or {},
        "contains": contains,
    }


def build(items: list, backend, *, upload_id: str, driver: str, context, manifest_item,
          manifest_name: Optional[str] = None, path_prefix: str = "", env: Optional[dict] = None,
          warn=lambda message: None) -> dict:
    """Pointer document for the stored ``items`` (each with ``status`` in STORED).

    Entries that would violate the contract's field rules (path or URI too long, unsafe
    path) are left out with a warning: the core would drop them anyway."""
    locations = []
    for item in items:
        if item.status not in STORED:
            raise LocationsError(f"{item.relpath} was not stored ({item.status})")
        location = backend.location(item.key, item.remote)
        record = entry(item, location, path_prefix)
        if not _valid_path(record["path"]):
            warn(f"data-locations: {item.relpath!r} is not a valid contract path; left out")
            continue
        if len(record["uri"].encode("utf-8")) > MAX_URI_BYTES:
            warn(f"data-locations: the URI of {item.relpath} exceeds {MAX_URI_BYTES} bytes; left out")
            continue
        if record["role"] == "archive":
            record["contains"] = [m for m in record["contains"] if _valid_path(m["path"])]
        locations.append(record)
    if len(locations) > MAX_ENTRIES:
        raise LocationsError(f"{len(locations)} stored objects exceed the {MAX_ENTRIES} entries a "
                             "data-locations file may hold")
    manifest_location = backend.location(manifest_item.key, manifest_item.remote)
    # the stored manifest is cataloged too (its stored bytes, under the name it was published as)
    manifest_record = entry(manifest_item, manifest_location, path=manifest_name or manifest_item.relpath)
    manifest_record["role"] = "manifest"
    if _valid_path(manifest_record["path"]):
        locations.append(manifest_record)
    else:
        warn(f"data-locations: manifest name {manifest_record['path']!r} is not a valid contract path; left out")
    if len(locations) > MAX_ENTRIES:
        raise LocationsError(f"{len(locations)} entries exceed the {MAX_ENTRIES} a data-locations file may hold")
    env = env or {}
    return {
        "schema": SCHEMA,
        "upload_id": upload_id,
        "created_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "driver": driver,
        "workflow_id": context.workflow_id,
        # the core matches these against the real run/activity: runtime-injected values win
        "run_id": env.get("AKOFLOW_RUN_ID") or context.run_id,
        "activity_id": env.get("AKOFLOW_ACTIVITY_ID") or context.activity_id,
        "manifest": {"uri": manifest_location["uri"], "sha256": manifest_item.digests.sha256},
        "locations": locations,
    }


def write_atomic(path: str, document: dict) -> tuple:
    """Write ``document`` to ``path`` through a temporary file in the same directory and
    ``os.replace``: a reader never sees a partial file. Returns (size, sha256)."""
    import hashlib

    data = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(data) > MAX_BYTES:
        raise LocationsError(f"the data-locations document is {len(data)} bytes (limit {MAX_BYTES})")
    directory = os.path.dirname(os.path.abspath(path))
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


def not_written_reason(*, enabled: Optional[str], dry_run: bool, complete: bool, manifest_stored: bool,
                       left_existing: list) -> Optional[str]:
    if not enabled:
        return "disabled (provenance.locations_file is null)"
    if dry_run:
        return "dry run"
    if not complete:
        return "upload incomplete"
    if not manifest_stored:
        return "the manifest was not stored at the destination (provenance.upload_manifest is false)"
    if left_existing:
        return ("some destination objects hold different content and were left untouched "
                "(if_exists: skip); the contract requires every object to be stored")
    return None
