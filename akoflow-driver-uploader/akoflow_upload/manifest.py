"""Upload manifest (``akoflow.upload-manifest/v1``) and optional standard packagings.

The manifest is the scientific record of an upload: what was selected and why, how each
file was represented (original, derived, archived, compressed), its SHA-256 and size,
where it went, how the copy at the destination was verified, and in which workflow /
run / activity it was produced.

It is always written into the activity workspace (so AkôFlow's artifact observation
checksums it) and, when every object was stored and verified, uploaded **last** to the
destination. A manifest present at the destination therefore means a complete upload.

Optional standard representations, generated from the same data:

* BagIt (RFC 8493): payload under ``data/``, ``bagit.txt``, ``bag-info.txt``,
  ``manifest-sha256.txt`` and ``tagmanifest-sha256.txt`` at the destination prefix;
* RO-Crate 1.2: ``ro-crate-metadata.json`` with a root ``Dataset``, one ``File`` entity
  per stored object and a ``CreateAction`` describing the upload (Process Run Crate style).
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
from typing import Optional

SCHEMA = "akoflow.upload-manifest/v1"

FORMATS = {
    ".csv": "csv", ".tsv": "tsv", ".json": "json", ".jsonl": "jsonl", ".parquet": "parquet",
    ".h5": "hdf5", ".hdf5": "hdf5", ".he5": "hdf5", ".nc": "netcdf", ".nc4": "netcdf", ".cdf": "netcdf",
    ".npy": "npy", ".npz": "npz", ".txt": "text", ".log": "text", ".md": "markdown", ".yaml": "yaml",
    ".yml": "yaml", ".xml": "xml", ".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".tif": "tiff",
    ".tiff": "tiff", ".pdf": "pdf", ".zip": "zip", ".tar": "tar", ".gz": "gzip", ".zst": "zstd",
    ".fits": "fits", ".root": "root", ".mat": "matlab", ".feather": "arrow-ipc", ".arrow": "arrow-ipc",
}


def detect_format(relpath: str) -> str:
    parts = relpath.split("/")
    for part in parts[:-1]:
        if part.endswith(".zarr"):
            return "zarr"
    lower = relpath.lower()
    if lower.endswith(".tar.gz") or lower.endswith(".tgz"):
        return "tar+gzip"
    if lower.endswith(".tar.zst"):
        return "tar+zstd"
    ext = os.path.splitext(lower)[1]
    return FORMATS.get(ext, ext.lstrip(".") or "binary")


def content_type(relpath: str) -> Optional[str]:
    guessed = mimetypes.guess_type(relpath)[0]
    if guessed:
        return guessed
    return {"parquet": "application/vnd.apache.parquet", "hdf5": "application/x-hdf5",
            "netcdf": "application/x-netcdf", "zstd": "application/zstd",
            "tar+zstd": "application/zstd"}.get(detect_format(relpath))


def write_json(path: str, document: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, ensure_ascii=False, allow_nan=False)
        handle.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- BagIt
def bagit_tag_files(payload: list, info: dict) -> dict:
    """payload: [(relpath_under_data, sha256)] -> {tag file name: text}."""
    files = {
        "bagit.txt": "BagIt-Version: 1.0\nTag-File-Character-Encoding: UTF-8\n",
        "manifest-sha256.txt": "".join(f"{sha}  data/{_bag_path(rel)}\n" for rel, sha in sorted(payload)),
    }
    lines = []
    for key, value in info.items():
        if value is None or value == "":
            continue
        for item in value if isinstance(value, list) else [value]:
            text = str(item).replace("\r", " ").replace("\n", " ")
            lines.append(f"{key}: {text}\n")
    files["bag-info.txt"] = "".join(lines)
    tag_manifest = "".join(
        f"{hashlib.sha256(files[name].encode('utf-8')).hexdigest()}  {name}\n"
        for name in ("bag-info.txt", "bagit.txt", "manifest-sha256.txt"))
    files["tagmanifest-sha256.txt"] = tag_manifest
    return files


def _bag_path(relpath: str) -> str:
    # RFC 8493 §2.1.3: CR, LF and '%' in file names are percent-encoded in manifests
    return relpath.replace("%", "%25").replace("\n", "%0A").replace("\r", "%0D")


# --------------------------------------------------------------------------- RO-Crate
def ro_crate(objects: list, *, title: str, description: str, context: dict, started: str, ended: str,
             software: dict, license_id: Optional[str], authors: list, manifest_name: str) -> dict:
    """objects: [{"relpath", "size", "format", "content_type"}] relative to the crate root."""
    files = []
    for obj in sorted(objects, key=lambda o: o["relpath"]):
        entity = {"@id": _crate_id(obj["relpath"]), "@type": "File", "name": os.path.basename(obj["relpath"]),
                  "contentSize": str(obj["size"])}
        if obj.get("url"):
            # not stored at this destination: a data entity identified by its absolute URL (web-based
            # data entity), with the checksum that ties it to the bytes this upload described
            entity["@id"] = obj["url"]
            entity["sha256"] = obj["sha256"]
            entity["description"] = f"Not stored here: identical bytes already published (reused); path {obj['relpath']}"
        if obj.get("content_type"):
            entity["encodingFormat"] = obj["content_type"]
        files.append(entity)
    files.append({"@id": manifest_name, "@type": "File", "name": "AkôFlow upload manifest",
                  "encodingFormat": "application/json",
                  "description": "SHA-256, size, verification and provenance of every file in this crate"})
    root = {"@id": "./", "@type": "Dataset", "name": title, "description": description,
            "datePublished": ended[:10], "hasPart": [{"@id": f["@id"]} for f in files]}
    if license_id:
        root["license"] = {"@id": license_id}
    graph = [{"@id": "ro-crate-metadata.json", "@type": "CreativeWork",
              "conformsTo": {"@id": "https://w3id.org/ro/crate/1.2"}, "about": {"@id": "./"}}, root]
    people = []
    for i, author in enumerate(authors):
        pid = author.get("identifier") or f"#author-{i + 1}"
        people.append({"@id": pid, "@type": "Person", "name": author.get("name", "")})
    if people:
        root["author"] = [{"@id": p["@id"]} for p in people]
    tool = {"@id": "#akoflow-uploader", "@type": "SoftwareApplication", "name": software.get("tool"),
            "version": software.get("version")}
    action = {"@id": "#upload", "@type": "CreateAction", "name": "AkôFlow upload",
              "instrument": {"@id": tool["@id"]}, "startTime": started, "endTime": ended,
              "result": [{"@id": f["@id"]} for f in files]}
    run_desc = ", ".join(f"{k}={v}" for k, v in context.items() if v)
    if run_desc:
        action["description"] = f"AkôFlow execution: {run_desc}"
    root["mentions"] = [{"@id": "#upload"}]
    if license_id:
        graph.append({"@id": license_id, "@type": "CreativeWork", "name": license_id})
    return {"@context": "https://w3id.org/ro/crate/1.2/context", "@graph": graph + files + people + [tool, action]}


def _crate_id(relpath: str) -> str:
    from urllib.parse import quote

    return quote(relpath, safe="/")
