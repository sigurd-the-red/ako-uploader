"""Re-verify a finished upload against its manifest (``akoflow-upload verify``).

For each object the manifest says was stored, the backend is asked what it holds now:

* missing objects and size changes are reported;
* checksums the backend reported at upload time are compared with the current ones
  (detects replacement or corruption of the stored object);
* with ``--source-dir`` local files that still exist are re-hashed and compared with
  both the manifest SHA-256 and the backend.
"""
from __future__ import annotations

import json
import os
from typing import Optional

from .backends import build_backend
from .errors import UsageError
from .integrity import hash_file, normalize, verify_remote
from .pipeline import EXIT_FAILED, EXIT_OK, default_log
from .records import SOURCE_ROLES
from .transfer import EXTERNAL_STATUSES, SUCCESS


def verify_manifest(path: str, env: dict, *, source_dir: Optional[str] = None, clients: Optional[dict] = None,
                    log=default_log) -> int:
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read manifest {path}: {exc}") from exc
    if not isinstance(document, dict) or document.get("schema") != "akoflow.upload-manifest/v1":
        raise UsageError(f"{path} is not an akoflow.upload-manifest/v1 document")
    if document.get("mode") != "upload":
        raise UsageError("this is a dry-run plan: nothing was uploaded, there is nothing to verify")
    config = document["configuration"]["effective"]
    execution = document.get("execution") or {}
    backend = build_backend(config, env, context_vars={k: execution.get(k) for k in
                                                       ("workflow_id", "run_id", "activity_id")},
                            log=log, clients=clients)
    if hasattr(backend, "prepare") and config["destination"]["driver"] == "dataverse":
        backend.dataset_pid = (document.get("destination") or {}).get("dataset_pid") or backend.dataset_pid
        backend.refresh()
    problems, checked = 0, 0
    for obj in document.get("objects", []):
        if obj.get("status") not in SUCCESS:
            continue
        if obj.get("status") in EXTERNAL_STATUSES:
            # not stored under this upload's key: it references an existing copy elsewhere
            log(f"  EXTERNAL  {obj['path']}: reused {obj.get('uri')} (not re-checked)")
            continue
        checked += 1
        remote = backend.stat(obj["key"])
        if remote is None:
            problems += 1
            log(f"  MISSING   {obj['path']} ({obj['key']})")
            continue
        if remote.size is not None and remote.size != obj["size"]:
            problems += 1
            log(f"  CHANGED   {obj['path']}: size {remote.size} != {obj['size']}")
            continue
        recorded = (obj.get("remote") or {}).get("checksums") or {}
        changed = [m for m, v in remote.checksums.items()
                   if m in recorded and normalize(m, v) != normalize(m, recorded[m])]
        if changed:
            problems += 1
            log(f"  CHANGED   {obj['path']}: {', '.join(changed)} differ from the values recorded at upload")
            continue
        if remote.checksums.get("sha256") and normalize("sha256", remote.checksums["sha256"]) != obj["sha256"]:
            problems += 1
            log(f"  CHANGED   {obj['path']}: stored SHA-256 differs from the manifest")
            continue
        status = "unchanged"
        if source_dir and obj.get("role") in SOURCE_ROLES:
            local_path = os.path.join(source_dir, *obj["path"].split("/"))
            if os.path.isfile(local_path):
                local = hash_file(local_path, ())
                # stored with its per-run fields blank: the workspace still has the file as this run wrote it
                if local.sha256 != (obj.get("per_run") or obj)["sha256"]:
                    problems += 1
                    log(f"  LOCAL≠    {obj['path']}: local file no longer matches the manifest")
                    continue
                if obj.get("per_run"):
                    log(f"  OK        {obj['path']} {status} (stored with its per-run fields blank)")
                    continue
                result = verify_remote(local, remote.size, remote.checksums,
                                       composite_part_size=remote.composite_part_size, source="verify")
                if result.status == "mismatch":
                    problems += 1
                    log(f"  MISMATCH  {obj['path']}: {result.detail}")
                    continue
                status = f"verified ({result.method})"
        log(f"  OK        {obj['path']} {status}")
    log(f"Verified {checked} object(s): {problems} problem(s).")
    print(json.dumps({"checked": checked, "problems": problems}))
    return EXIT_OK if problems == 0 else EXIT_FAILED
