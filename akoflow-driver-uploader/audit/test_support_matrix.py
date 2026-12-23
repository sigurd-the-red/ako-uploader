"""Support-matrix audit of the AkôFlow uploader (akoflow_upload).

Runs the uploader against every destination it offers and every packaging / table /
values / provenance option, and checks what actually landed at the destination:

* exit code (and, for subprocess runs, the JSON result line on stdout);
* the objects at the destination, re-hashed with SHA-256 from the *stored bytes* and
  compared with the local manifest; archive members and per-file .gz contents are
  unpacked and re-hashed too;
* the local manifest says ``complete: true`` and every object is checksum-``verified``;
* the stored manifest is at the destination with the SHA-256 recorded locally;
* ``metadata_uploads.json`` + ``.akoflow-uploads/<id>.json`` pass the contract validator
  that ships with the repo (``tests/test_metadata_uploads.py``).

How each destination is exercised (there is no network here):

* ``local``      – real filesystem, uploader started as ``python3.13 -m akoflow_upload run`` (subprocess).
* ``dataverse``  – the repo's mock Native API (``tests/mock_dataverse.py``) over real HTTP on 127.0.0.1,
                   uploader started as a subprocess; the mock is subclassed only to keep the received bytes.
* ``s3`` / ``s3-compat`` / ``gcs`` / ``gcs-emulator`` – the repo's in-memory client stand-ins
                   (``tests/fakes.py``) injected through ``akoflow_upload.cli.main(argv, env, clients=...)``,
                   i.e. the same CLI entry point, in-process (a fake object cannot cross a process boundary).

Nothing in the uploader repository is modified; scratch space goes to ``--basetemp``.
Run with ``audit/run_audit.sh`` (from the repo root or anywhere).
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

import pytest

REPO = Path(os.environ.get("AKOFLOW_REPO", Path(__file__).resolve().parent.parent)).resolve()
AUDIT = Path(__file__).resolve().parent
RESULTS = AUDIT / "results"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from akoflow_upload import retry  # noqa: E402
from akoflow_upload.cli import main  # noqa: E402
from fakes import FakeClientError, FakeGCS, FakeS3, gcs_exceptions  # noqa: E402
from mock_dataverse import API_TOKEN, MockDataverse  # noqa: E402
from test_metadata_uploads import FakeHub, read_pointer  # noqa: E402  (contract validator + fake hub)

PY = os.environ.get("AUDIT_PYTHON", "python3.13")
MB = 1024 * 1024
SUCCESS = {"uploaded", "skipped_identical", "reused", "deduplicated", "reused_hub", "reused_released"}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record(kind: str, **row) -> None:
    RESULTS.mkdir(exist_ok=True)
    with open(RESULTS / f"{kind}.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(retry, "SLEEP", lambda seconds: None)  # in-process runs only


# =========================================================================== workspace
CSV = "t,value,temperature\n" + "".join(f"{i},{i * 0.25},{280 + i % 7}\n" for i in range(2000))
TSV = "id\tlabel\n1\talpha\n2\tbeta\n3\tNA\n"


def make_workspace(root: Path, *, mtime: int | None = None) -> Path:
    ws = root / "ws"
    (ws / "output" / "graphs").mkdir(parents=True)
    (ws / "output" / "field.zarr").mkdir()
    (ws / "output" / "simulation.csv").write_text(CSV, encoding="utf-8")
    (ws / "output" / "table.tsv").write_text(TSV, encoding="utf-8")
    (ws / "output" / "parameters.json").write_text('{"alpha": 0.5, "solver": "rk4"}\n', encoding="utf-8")
    (ws / "output" / "graphs" / "a.png").write_bytes(hashlib.sha512(b"png").digest() * 64)  # incompressible
    (ws / "output" / "field.zarr" / ".zarray").write_text('{"zarr_format": 2}\n', encoding="utf-8")
    (ws / "output" / "field.zarr" / "0.0").write_bytes(b"\x01\x02" * 300)
    (ws / "output" / "metrics.json").write_text(
        '{"iterations": 1000, "seed": 9007199254740993, "huge": 123456789012345678901234567890,'
        ' "final_error": 0.00012, "precise": 0.1000000000000000055511151231257827,'
        ' "converged": true, "nan": NaN}\n', encoding="utf-8")
    if mtime is not None:
        for path in ws.rglob("*"):
            os.utime(path, (mtime, mtime))
    return ws


ORIGINALS = {"output/simulation.csv", "output/table.tsv", "output/parameters.json", "output/graphs/a.png",
             "output/field.zarr/.zarray", "output/field.zarr/0.0", "output/metrics.json"}
ZARR = {"output/field.zarr/.zarray", "output/field.zarr/0.0"}


# =========================================================================== destinations
class Destination:
    name = "?"
    driver = "?"
    prefix = "exp"
    in_process = False

    def __init__(self, tmp: Path):
        self.tmp = tmp

    def config(self, extra_dest: dict | None = None) -> dict:
        raise NotImplementedError

    def get(self, key: str) -> bytes | None:
        raise NotImplementedError

    def keys(self) -> set:
        raise NotImplementedError

    def close(self) -> None:
        pass

    # --- running the uploader
    def run(self, ws: Path, cfg: dict, env: dict | None = None, argv: tuple = ()) -> tuple:
        full = {"destination": self.config(cfg.pop("destination", None))}
        full.update(cfg)
        environment = {"AKOFLOW_UPLOAD_CONFIG": json.dumps(full)}
        environment.update(self.env())
        environment.update(env or {})
        if self.in_process:
            out, err = io.StringIO(), io.StringIO()
            cwd = os.getcwd()
            os.chdir(ws)
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["run", *argv], env=environment, clients=self.clients())
            finally:
                os.chdir(cwd)
            return code, out.getvalue(), err.getvalue()
        proc_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
                    "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1", **environment}
        proc = subprocess.run([PY, "-m", "akoflow_upload", "run", *argv], cwd=ws, env=proc_env,
                              capture_output=True, text=True, timeout=300)
        if proc.returncode == 0 and "--dry-run" not in argv:
            result = json.loads(proc.stdout.strip().splitlines()[-1])
            assert result["complete"] is True and result["mode"] == "upload", result
        return proc.returncode, proc.stdout, proc.stderr

    def env(self) -> dict:
        return {}

    def clients(self) -> dict:
        return {}


class Local(Destination):
    name = driver = "local"
    prefix = ""

    def __init__(self, tmp):
        super().__init__(tmp)
        self.root = tmp / "dest"

    def config(self, extra=None):
        return dict({"driver": "local", "path": str(self.root)}, **(extra or {}))

    def get(self, key):
        path = self.root / key
        return path.read_bytes() if path.is_file() else None

    def keys(self):
        return {str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()} if self.root.exists() else set()


class S3(Destination):
    name = driver = "s3"
    in_process = True
    endpoint = None

    def __init__(self, tmp, **kwargs):
        super().__init__(tmp)
        self.store = FakeS3(**kwargs)

    def config(self, extra=None):
        dest = {"driver": "s3", "bucket": "lab-bucket", "prefix": self.prefix, "region": "us-east-1"}
        if self.endpoint:
            dest.update(endpoint_url=self.endpoint, addressing_style="path")
        return dict(dest, **(extra or {}))

    def clients(self):
        return {"s3": self.store}

    def get(self, key):
        obj = self.store.objects.get(key)
        return obj["data"] if obj else None

    def keys(self):
        return set(self.store.objects)


class S3Compat(S3):
    """S3-compatible endpoint (MinIO / Silo style): endpoint_url + path addressing."""
    name = "s3-compat"
    endpoint = "http://silo.example.internal:9000"


class GCS(Destination):
    name = driver = "gcs"
    in_process = True
    emulator = None

    def __init__(self, tmp):
        super().__init__(tmp)
        self.store = FakeGCS()

    def config(self, extra=None):
        dest = {"driver": "gcs", "bucket": "lab-data", "prefix": self.prefix}
        if self.emulator:
            dest["emulator_host"] = self.emulator
        return dict(dest, **(extra or {}))

    def clients(self):
        return {"gcs": self.store, "gcs_exceptions": gcs_exceptions()}

    def get(self, key):
        obj = self.store.objects.get(key)
        return obj["data"] if obj else None

    def keys(self):
        return set(self.store.objects)


class GCSEmulator(GCS):
    name = "gcs-emulator"
    emulator = "http://localhost:4443"


class CapturingDataverse(MockDataverse):
    """The repo's mock, keeping the bytes it received so they can be re-hashed."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.blobs: dict = {}

    def _add_file(self, h, ds, body):
        msg = BytesParser().parsebytes(b"Content-Type: " + h.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        data = None
        for part in msg.iter_parts() if hasattr(msg, "iter_parts") else msg.get_payload():
            if part.get_param("name", header="content-disposition") == "file":
                data = part.get_payload(decode=True)
        if data is not None:  # keyed by MD5 of the received bytes (requests may run concurrently)
            self.blobs[hashlib.md5(data).hexdigest()] = data
        return super()._add_file(h, ds, body)


class Dataverse(Destination):
    name = driver = "dataverse"
    prefix = ""

    def __init__(self, tmp, checksum_type="SHA-256"):
        super().__init__(tmp)
        self.mock = CapturingDataverse(checksum_type=checksum_type)
        self.url = self.mock.start()

    def close(self):
        self.mock.stop()

    def config(self, extra=None):
        return dict({"driver": "dataverse", "base_url": self.url,
                     "create_dataset": {"dataverse": "parent", "title": "Audit outputs",
                                        "authors": [{"name": "Doe, Jane", "affiliation": "UFF"}],
                                        "contacts": [{"name": "Jane", "email": "jane@example.org"}],
                                        "description": "support-matrix audit"}}, **(extra or {}))

    def env(self):
        return {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_RUN_ID": "run-audit"}

    def _files(self):
        for ds in self.mock.datasets.values():
            for f in ds["files"]:
                key = f"{f['directoryLabel']}/{f['label']}" if f.get("directoryLabel") else f["label"]
                yield key, f

    def get(self, key):
        for k, f in self._files():
            if k == key:
                # bytes kept by CapturingDataverse, found through the MD5 the mock computed on receipt
                return self.mock.blobs[f["dataFile"]["md5"]]
        return None

    def keys(self):
        return {k for k, _ in self._files()}


DESTINATIONS = {"local": Local, "s3": S3, "s3-compat": S3Compat, "gcs": GCS, "gcs-emulator": GCSEmulator,
                "dataverse": Dataverse}
DRIVERS = ["local", "s3", "gcs", "dataverse"]


@pytest.fixture
def make_dest(tmp_path):
    made = []

    def factory(name, **kwargs):
        dest = DESTINATIONS[name](tmp_path, **kwargs)
        made.append(dest)
        return dest

    yield factory
    for dest in made:
        dest.close()


# =========================================================================== checks
def load_manifest(ws: Path) -> dict:
    return json.loads((ws / "akoflow-upload-manifest.json").read_text(encoding="utf-8"))


def archive_members(name: str, data: bytes) -> dict:
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return {i.filename: (zf.read(i), i.compress_type) for i in zf.infolist()}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        return {m.name: (tf.extractfile(m).read(), None) for m in tf if m.isfile()}


def check_complete(dest: Destination, ws: Path, *, require_checksum: bool = True) -> dict:
    """Everything the matrix asserts about a successful upload; returns the local manifest."""
    doc = load_manifest(ws)
    assert doc["complete"] is True and doc["mode"] == "upload"
    stored_keys = dest.keys()
    for obj in doc["objects"]:
        assert obj["status"] in SUCCESS, (obj["path"], obj["status"], obj.get("error"))
        if obj["status"] == "reused_hub":
            continue
        if require_checksum:
            assert obj["verification"]["status"] == "verified", (obj["path"], obj["verification"])
        assert obj["key"] in stored_keys, f"{obj['key']} not at destination ({sorted(stored_keys)})"
        assert sha(dest.get(obj["key"])) == obj["sha256"], f"stored bytes of {obj['key']} differ"
        for member in obj.get("members", []):  # archives: re-hash every member from the stored bytes
            members = archive_members(obj["path"], dest.get(obj["key"]))
            assert sha(members[member["path"]][0]) == member["sha256"], member["path"]
    mo = doc["manifest_object"]
    stored_manifest = dest.get(mo["key"])
    assert stored_manifest is not None and sha(stored_manifest) == mo["sha256"]
    assert json.loads(stored_manifest)["complete"] is True
    view = read_pointer(ws)  # repo's validator of akoflow.metadata-uploads/v1 (+ record file)
    assert view["source"]["driver"] == dest.driver
    by_sha = {f["sha256"] for f in view["files"]}
    assert {o["sha256"] for o in doc["objects"]} <= by_sha
    # originals are byte-identical to the workspace wherever they are stored (loose or archived)
    for f in doc["files"]:
        assert f["sha256"] == sha((ws / f["path"]).read_bytes())
    return doc


# =========================================================================== 1. the matrix
PACKAGING = {
    "none": {"archive": "none", "compression": "none"},
    "zip": {"archive": "zip", "compression": "none"},
    "zip-deflate": {"archive": "zip", "compression": "deflate"},
    "zip-auto": {"archive": "zip", "compression": "auto"},
    "tar": {"archive": "tar", "compression": "none"},
    "tar-gzip": {"archive": "tar", "compression": "gzip"},
    "file-gzip": {"archive": "none", "compression": "gzip"},
}
TABLES = {
    "original": ({"tables": "original"}, set()),
    "csv-schema": ({"tables": "csv-schema", "units": {"*.csv": {"temperature": "K"}}},
                   {"output/simulation.csv.resource.json", "output/table.tsv.resource.json"}),
    "columns": ({"tables": "original", "columns": {"output/simulation.csv": ["t", "temperature"]}},
                {"output/simulation.columns.csv"}),
}
EXT = {"zip": ".zip", "tar": ".tar", "tar-gzip": ".tar.gz", "zip-deflate": ".zip", "zip-auto": ".zip"}


def refused_zip_on_dataverse(dest_name, pkg_cfg, code, err, ws):
    """Dataverse unpacks uploaded .zip files, so the uploader refuses zip packaging there (exit 2)."""
    if dest_name == "dataverse" and pkg_cfg.get("archive") == "zip":
        assert code == 2 and "unpacks uploaded .zip" in err, (code, err[-2000:])
        assert not (ws / "metadata_uploads.json").exists()
        return True
    return False


@pytest.mark.parametrize("tables", list(TABLES))
@pytest.mark.parametrize("pkg", list(PACKAGING))
@pytest.mark.parametrize("dest_name", list(DESTINATIONS))
def test_matrix(tmp_path, make_dest, dest_name, pkg, tables):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    ser, derived = TABLES[tables]
    cfg = {"selection": {"include": ["output/**"]}, "packaging": dict(PACKAGING[pkg]), "serialization": dict(ser),
           "integrity": {"require_checksum": True}}
    code, out, err = dest.run(ws, cfg)
    if refused_zip_on_dataverse(dest_name, cfg["packaging"], code, err, ws):
        record("matrix", dest=dest_name, packaging=pkg, tables=tables, result="refused (Dataverse unpacks zip)")
        return
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    payload = ORIGINALS | derived
    paths = {o["path"] for o in doc["objects"]}
    if pkg in EXT:
        archive = "data" + EXT[pkg]
        assert paths == {archive} | ZARR, paths                         # Zarr kept loose
        arch = next(o for o in doc["objects"] if o["path"] == archive)
        assert {m["path"] for m in arch["members"]} == payload - ZARR
        members = archive_members(archive, dest.get(arch["key"]))
        assert set(members) == payload - ZARR
        if pkg == "tar-gzip":
            assert dest.get(arch["key"])[:2] == b"\x1f\x8b"
        if pkg == "zip-auto":  # per-entry decision: PNG stored, CSV deflated
            assert members["output/graphs/a.png"][1] == zipfile.ZIP_STORED
            assert members["output/simulation.csv"][1] == zipfile.ZIP_DEFLATED
        if pkg == "zip-deflate":
            assert members["output/graphs/a.png"][1] == zipfile.ZIP_DEFLATED
        if pkg == "zip":
            assert all(m[1] == zipfile.ZIP_STORED for m in members.values())
    elif pkg == "file-gzip":
        for p in payload:
            assert (p in paths) ^ (p + ".gz" in paths), p
            if p + ".gz" in paths:
                obj = next(o for o in doc["objects"] if o["path"] == p + ".gz")
                original = next((f for f in doc["files"] if f["path"] == p), None)
                if original:
                    assert sha(gzip.decompress(dest.get(obj["key"]))) == original["sha256"]
        assert "output/graphs/a.png" in paths and "output/simulation.csv.gz" in paths
    else:
        assert paths == payload, paths ^ payload
    # table-specific content checks (wherever the derived file ended up)
    def content(rel):
        for o in doc["objects"]:
            if o["path"] == rel:
                return dest.get(o["key"])
            if o["path"] == rel + ".gz":
                return gzip.decompress(dest.get(o["key"]))
            if o.get("members") and any(m["path"] == rel for m in o["members"]):
                return archive_members(o["path"], dest.get(o["key"]))[rel][0]
        raise KeyError(rel)
    if tables == "csv-schema":
        res = json.loads(content("output/simulation.csv.resource.json"))
        fields = {f["name"]: f for f in res["schema"]["fields"]}
        assert fields["t"]["type"] == "integer" and fields["value"]["type"] == "number"
        assert fields["temperature"].get("unit") == "K" or "K" in json.dumps(fields["temperature"])
        assert sha(CSV.encode()) in json.dumps(res)
        tsv = json.loads(content("output/table.tsv.resource.json"))
        assert "\t" in json.dumps(tsv) or tsv.get("dialect", {}).get("delimiter") == "\t"
    if tables == "columns":
        sub = content("output/simulation.columns.csv").decode()
        assert sub.splitlines()[0] == "t,temperature" and len(sub.splitlines()) == 2001
        assert content("output/simulation.csv").decode() == CSV                    # original preserved
    methods = sorted({o["verification"]["method"] for o in doc["objects"] if o["status"] != "reused_hub"})
    record("matrix", dest=dest_name, packaging=pkg, tables=tables, exit=code, objects=len(doc["objects"]),
           methods=methods, stored_keys=len(dest.keys()))


# =========================================================================== 2. values (typed JSON)
@pytest.mark.parametrize("dest_name", DRIVERS)
def test_values_typed_json(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    cfg = {"selection": {"include": ["output/*.csv"]},
           "values": {"from_files": ["output/metrics.json"], "exact_floats": True,
                      "static": {"model": "v2", "big": {"type": "uint64", "value": "18446744073709551615"},
                                 "n": {"type": "int32", "value": 7}}}}
    code, out, err = dest.run(ws, cfg)
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    obj = next(o for o in doc["objects"] if o["role"] == "values")
    values = json.loads(dest.get(obj["key"]))
    assert values["schema"] == "akoflow.values/v1"
    v = values["values"]
    assert v["seed"] == {"type": "int64", "value": "9007199254740993"}          # > 2^53 kept as string
    assert v["huge"]["type"] == "integer" and v["huge"]["value"] == "123456789012345678901234567890"
    assert v["precise"]["type"] == "decimal" and v["precise"]["value"] == "0.1000000000000000055511151231257827"
    assert v["iterations"]["value"] == 1000 and v["converged"] == {"type": "bool", "value": True}
    assert v["nan"]["value"] == "NaN" and v["final_error"]["type"] == "float64" and "hex" in json.dumps(v["final_error"])
    assert v["big"] == {"type": "uint64", "value": "18446744073709551615"} and v["n"]["type"] == "int32"
    record("values", dest=dest_name, exit=code, value_types=sorted({x["type"] for x in v.values()}))


def test_values_declared_type_out_of_range_is_refused(tmp_path, make_dest):
    ws = make_workspace(tmp_path)
    code, out, err = make_dest("local").run(ws, {"selection": {"include": ["output/*.csv"]},
                                                 "values": {"static": {"n": {"type": "int32", "value": 2 ** 40}}}})
    assert code != 0
    record("unsupported", case="values int32 out of range", exit=code, message=err.strip().splitlines()[-1])


# =========================================================================== 3. provenance formats
def check_bag(dest: Destination, prefix: str) -> int:
    """Independent BagIt check from the stored objects: payload and tag manifests, Payload-Oxum."""
    base = (prefix.strip("/") + "/") if prefix.strip("/") else ""
    assert dest.get(base + "bagit.txt").decode().startswith("BagIt-Version: 1.0")
    lines = dest.get(base + "manifest-sha256.txt").decode().splitlines()
    total = 0
    for line in lines:
        digest, path = line.split("  ", 1)
        data = dest.get(base + path)
        assert data is not None and sha(data) == digest, path
        total += len(data)
    for line in dest.get(base + "tagmanifest-sha256.txt").decode().splitlines():
        digest, path = line.split("  ", 1)
        assert sha(dest.get(base + path)) == digest, path
    info = dest.get(base + "bag-info.txt").decode()
    assert f"Payload-Oxum: {total}.{len(lines)}" in info
    return len(lines)


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_bagit(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]}, "provenance": {"bagit": True}})
    assert code == 0, err[-3000:]
    check_complete(dest, ws)
    n = check_bag(dest, dest.prefix)
    assert n == len(ORIGINALS)
    record("provenance", dest=dest_name, format="bagit", exit=code, payload_files=n)


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_bagit_with_zip_packaging(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    pkg_cfg = {"archive": "zip", "compression": "auto"}
    code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]}, "provenance": {"bagit": True},
                                   "packaging": pkg_cfg})
    if refused_zip_on_dataverse(dest_name, pkg_cfg, code, err, ws):
        record("provenance", dest=dest_name, format="bagit+zip", exit=code, result="refused")
        return
    assert code == 0, err[-3000:]
    check_complete(dest, ws)
    assert check_bag(dest, dest.prefix) == 1 + len(ZARR)
    record("provenance", dest=dest_name, format="bagit+zip", exit=code)


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_ro_crate(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]},
                                   "provenance": {"ro_crate": True, "title": "Audit", "license": "CC-BY-4.0",
                                                  "authors": [{"name": "Jane Doe"}]}})
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    crate_obj = next(o for o in doc["objects"] if o["path"] == "ro-crate-metadata.json")
    crate = json.loads(dest.get(crate_obj["key"]))
    graph = {e["@id"]: e for e in crate["@graph"]}
    assert graph["ro-crate-metadata.json"]["conformsTo"]["@id"] == "https://w3id.org/ro/crate/1.2"
    root = graph["./"]
    assert root["@type"] == "Dataset"
    parts = {p["@id"] for p in root["hasPart"]}
    assert {"output/simulation.csv", "akoflow-upload-manifest.json"} <= parts
    record("provenance", dest=dest_name, format="ro-crate", exit=code, parts=len(parts))


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_manifest_and_records_without_options(tmp_path, make_dest, dest_name):
    """The always-on formats: upload manifest (local + stored), record, run view."""
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    code, out, err = dest.run(ws, {"selection": {"include": ["output/*.csv"]}})
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    assert doc["schema"] == "akoflow.upload-manifest/v1"
    view = json.loads((ws / "metadata_uploads.json").read_text())
    assert view["schema"] == "akoflow.metadata-uploads/v1"
    assert (ws / ".akoflow-uploads" / f"{view['upload_id']}.json").is_file()
    record("provenance", dest=dest_name, format="manifest+metadata_uploads", exit=code,
           public=sorted({str(f["public"]) for f in view["files"]}))


# =========================================================================== 4. transfer features
@pytest.mark.parametrize("dest_name", DRIVERS)
@pytest.mark.parametrize("policy", ["fail", "skip", "overwrite"])
def test_if_exists(tmp_path, make_dest, dest_name, policy):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    cfg = lambda: {"selection": {"include": ["output/*.csv"]}, "transfer": {"if_exists": policy}}  # noqa: E731
    code, out, err = dest.run(ws, cfg())
    if dest_name == "dataverse" and policy == "overwrite":
        assert code == 2 and "overwrite" in err
        record("features", dest=dest_name, feature=f"if_exists={policy}", result="refused",
               message=err.strip().splitlines()[-1])
        return
    assert code == 0, err[-3000:]
    key = next(o["key"] for o in load_manifest(ws)["objects"] if o["path"] == "output/simulation.csv")
    code, out, err = dest.run(ws, cfg())                                     # identical rerun
    assert code == 0 and {o["status"] for o in load_manifest(ws)["objects"]} == {"skipped_identical"}
    (ws / "output" / "simulation.csv").write_text("t,value\n0,9\n", encoding="utf-8")
    code, out, err = dest.run(ws, cfg())                                     # changed content
    status = next(o["status"] for o in load_manifest(ws)["objects"] if o["path"] == "output/simulation.csv")
    if policy == "fail":
        assert code == 1 and status == "conflict" and dest.get(key) == CSV.encode()
    elif policy == "skip":
        assert code == 0 and status == "skipped_existing" and dest.get(key) == CSV.encode()
    else:
        assert code == 0 and status == "uploaded" and dest.get(key) == b"t,value\n0,9\n"
    record("features", dest=dest_name, feature=f"if_exists={policy}", result="ok", exit=code, status=status)


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_content_addressed(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    shutil.copy(ws / "output" / "simulation.csv", ws / "output" / "copy.csv")
    dest = make_dest(dest_name)
    cfg = lambda p: {"selection": {"include": ["output/**"]}, "transfer": {"layout": "content-addressed"},  # noqa: E731
                     "destination": {"prefix": p}}
    code, out, err = dest.run(ws, cfg("run1"))
    if dest_name == "dataverse":
        assert code == 2 and "content-addressed" in err
        record("features", dest=dest_name, feature="content-addressed", result="refused",
               message=err.strip().splitlines()[-1])
        return
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    for o in doc["objects"]:
        assert o["key"].endswith(f"sha256/{o['sha256'][:2]}/{o['sha256'][2:]}") and o.get("content_addressed")
    assert len({o["key"] for o in doc["objects"]}) == len(doc["objects"]) - 1     # duplicate stored once
    assert any(k.endswith(f"manifests/{doc['upload_id']}.json") for k in dest.keys())
    n_keys = len(dest.keys())
    code, out, err = dest.run(ws, cfg("run2"))                               # another run, same content
    assert code == 0
    doc2 = check_complete(dest, ws)
    assert {o["status"] for o in doc2["objects"]} <= {"reused", "skipped_identical"}
    assert len(dest.keys()) == n_keys + 1                                     # only the new run manifest
    record("features", dest=dest_name, feature="content-addressed", result="ok",
           second_run_status=sorted({o["status"] for o in doc2["objects"]}))


@pytest.fixture
def hub():
    server = FakeHub()
    yield server
    server.stop()


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_hub_reuse(tmp_path, make_dest, dest_name, hub):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    cfg = lambda p: {"selection": {"include": ["output/*.csv", "output/*.tsv"]}, "hub": {"url": hub.url},  # noqa: E731
                     "destination": {"prefix": p},
                     "provenance": {"workflow_id": "audit-wf"}}  # required with a hub (review alpha 2c)
    code, out, err = dest.run(ws, cfg("first"), env={"AKOFLOW_RUN_ID": "run-1"})
    assert code == 0, err[-3000:]
    assert json.loads((ws / "metadata_uploads.json").read_text())["hub"]["status"] == "registered"
    before = dest.keys()
    code, out, err = dest.run(ws, cfg("second"), env={"AKOFLOW_RUN_ID": "run-2"})
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    data = [o for o in doc["objects"] if o["role"] == "original"]
    assert data and all(o["status"] == "reused_hub" for o in data)
    new = dest.keys() - before
    assert not any(k.endswith((".csv", ".tsv")) for k in new), new          # no data bytes re-sent
    view = read_pointer(ws)
    assert all(f["stored"] == "reused" and f["reused_from"]["via"] == "hub" for f in view["files"] if f["role"] == "data")
    record("features", dest=dest_name, feature="hub-reuse", result="ok", new_keys=sorted(new))


@pytest.mark.parametrize("dest_name", DRIVERS)
@pytest.mark.parametrize("sse", ["aes256", "kms"])
def test_server_side_encryption(tmp_path, make_dest, dest_name, sse):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    kms = "arn:aws:kms:us-east-1:111122223333:key/abc" if dest_name == "s3" else \
        "projects/p/locations/l/keyRings/r/cryptoKeys/k"
    code, out, err = dest.run(ws, {"selection": {"include": ["output/*.csv"]},
                                   "encryption": {"server_side": sse, "kms_key_id": kms if sse == "kms" else None}})
    supported = dest_name == "s3" or (dest_name == "gcs" and sse == "kms")
    if not supported:
        assert code == 2, err
        record("features", dest=dest_name, feature=f"sse={sse}", result="refused", message=err.strip().splitlines()[-1])
        return
    assert code == 0, err[-3000:]
    check_complete(dest, ws)
    if dest_name == "s3":
        extra = next(c["extra"] for op, c in dest.store.calls if op == "put_object" and c["key"].endswith(".csv"))
        assert extra["ServerSideEncryption"] == ("AES256" if sse == "aes256" else "aws:kms")
        if sse == "kms":
            assert extra["SSEKMSKeyId"] == kms
    else:
        assert dest.store.objects["exp/output/simulation.csv"]["kms"] == kms
    record("features", dest=dest_name, feature=f"sse={sse}", result="ok (request parameters seen by fake)")


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_client_side_encryption_not_available(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    code, out, err = make_dest(dest_name).run(ws, {"selection": {"include": ["output/*.csv"]},
                                                   "encryption": {"client_side": "aes256-gcm"}})
    assert code == 2
    record("features", dest=dest_name, feature="client-side encryption", result="refused",
           message=err.strip().splitlines()[-1])


def big_file(ws: Path, size: int = 12 * MB) -> Path:
    path = ws / "output" / "big.h5"
    block = hashlib.sha512(b"seed").digest() * (MB // 64)
    path.write_bytes((block * (size // MB + 1))[:size])
    return path


MP = {"transfer": {"multipart_threshold_mb": 5, "part_size_mb": 5}}


def test_s3_multipart_composite_and_resume(tmp_path, make_dest):
    ws = make_workspace(tmp_path)
    big_file(ws)
    dest = make_dest("s3")
    dest.store.faults.append({"op": "upload_part", "count": 3, "error": FakeClientError("InternalError", 500),
                              "when": lambda c: c["part"] == 3})
    cfg = lambda r: {"selection": {"include": ["output/big.h5"]}, "transfer": dict(MP["transfer"], retries=r)}  # noqa: E731
    code, out, err = dest.run(ws, cfg(3))
    assert code == 1 and "exp/output/big.h5" not in dest.keys() and "exp/akoflow-upload-manifest.json" not in dest.keys()
    dest.store.calls.clear()
    code, out, err = dest.run(ws, cfg(5))                                    # rerun = resume
    assert code == 0, err[-3000:]
    sent = [c["part"] for op, c in dest.store.calls if op == "upload_part"]
    assert sent == [3]
    doc = check_complete(dest, ws)
    obj = doc["objects"][0]
    assert obj["verification"]["method"] == "sha256-composite" and obj["remote"]["extra"]["resumed"] is True
    record("features", dest="s3", feature="multipart+resume", result="ok", parts_resent=sent,
           method=obj["verification"]["method"])


def test_s3_compat_without_conditional_writes(tmp_path, make_dest):
    ws = make_workspace(tmp_path)
    dest = make_dest("s3-compat", conditional_writes=False)
    cfg = lambda: {"selection": {"include": ["output/*.csv"]}, "destination": {"conditional_writes": False}}  # noqa: E731
    code, out, err = dest.run(ws, cfg())
    assert code == 0, err[-3000:]
    check_complete(dest, ws)
    assert not any(c.get("extra", {}).get("IfNoneMatch") for op, c in dest.store.calls if op == "put_object")
    view = read_pointer(ws)
    assert view["source"]["endpoint"].startswith("http://silo.example.internal:9000")
    assert all(f["access_url"].startswith("http://silo.example.internal:9000/lab-bucket/") for f in view["files"])
    record("features", dest="s3-compat", feature="conditional_writes=false (HEAD check)", result="ok")


def test_gcs_large_file_chunked(tmp_path, make_dest):
    """Large file through GCS: only checks the upload completes and is MD5-verified; the fake does not
    model resumable chunks, so this says nothing about in-process resumption."""
    ws = make_workspace(tmp_path)
    big_file(ws)
    dest = make_dest("gcs")
    code, out, err = dest.run(ws, {"selection": {"include": ["output/big.h5"]}, **MP})
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    assert doc["objects"][0]["verification"]["method"] == "md5"
    assert doc["destination"]["chunk_size_bytes"] == 5 * MB
    record("features", dest="gcs", feature="large file (chunk size set)", result="ok")


def test_dataverse_large_file(tmp_path, make_dest):
    ws = make_workspace(tmp_path)
    big_file(ws)
    dest = make_dest("dataverse")
    code, out, err = dest.run(ws, {"selection": {"include": ["output/big.h5"]}, **MP})
    assert code == 0, err[-3000:]
    check_complete(dest, ws)
    record("features", dest="dataverse", feature="12 MiB single /add request (mock has no size limit)", result="ok")


@pytest.mark.parametrize("case", ["dataverse-md5", "dataverse-sha1", "dataverse-sha512", "gcs-composite-crc32c"])
def test_integrity_variants(tmp_path, make_dest, case):
    ws = make_workspace(tmp_path)
    if case.startswith("dataverse"):
        algo = {"md5": "MD5", "sha1": "SHA-1", "sha512": "SHA-512"}[case.split("-")[1]]
        dest = make_dest("dataverse", checksum_type=algo)
        expected = case.split("-")[1]
    else:
        dest = make_dest("gcs")
        dest.store.composite = True
        expected = "crc32c"
    code, out, err = dest.run(ws, {"selection": {"include": ["output/*.csv"]}})
    assert code == 0, err[-3000:]
    doc = check_complete(dest, ws)
    assert {o["verification"]["method"] for o in doc["objects"]} == {expected}
    record("integrity", case=case, method=expected)


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_dry_run(tmp_path, make_dest, dest_name):
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    archive = "tar" if dest_name == "dataverse" else "zip"  # zip is refused for Dataverse
    code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]},
                                   "packaging": {"archive": archive, "compression": "auto" if archive == "zip"
                                                 else "gzip"}}, argv=("--dry-run",))
    assert code == 0, err[-2000:]
    assert dest.keys() == set() and (ws / "akoflow-upload-manifest.plan.json").is_file()
    assert not (ws / "metadata_uploads.json").exists()
    record("features", dest=dest_name, feature="dry-run", result="ok")


@pytest.mark.parametrize("dest_name", DRIVERS)
def test_verify_command(tmp_path, make_dest, dest_name):
    """`akoflow-upload verify` re-checks a finished upload against its manifest."""
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    code, out, err = dest.run(ws, {"selection": {"include": ["output/*.csv"]}})
    assert code == 0
    env = dict(dest.env())
    if dest.in_process:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            vcode = main(["verify", "--manifest", str(ws / "akoflow-upload-manifest.json"), "--source-dir", str(ws)],
                         env=env, clients=dest.clients())
    else:
        proc = subprocess.run([PY, "-m", "akoflow_upload", "verify", "--manifest", "akoflow-upload-manifest.json",
                               "--source-dir", "."], cwd=ws, capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1",
                                   **env})
        vcode = proc.returncode
    assert vcode == 0
    record("features", dest=dest_name, feature="verify command", result="ok")


# =========================================================================== 5. determinism
@pytest.mark.parametrize("pkg", ["zip", "zip-auto", "tar", "tar-gzip", "file-gzip"])
def test_deterministic_packaging(tmp_path, make_dest, pkg):
    digests = []
    for i, mtime in enumerate((1_000_000_000, 1_700_000_000)):
        ws = make_workspace(tmp_path / f"w{i}", mtime=mtime)
        dest = make_dest("local")
        dest.root = tmp_path / f"dest{i}"
        code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]}, "packaging": dict(PACKAGING[pkg])})
        assert code == 0, err[-2000:]
        digests.append(sorted((o["path"], o["sha256"]) for o in load_manifest(ws)["objects"]))
    assert digests[0] == digests[1]
    record("determinism", packaging=pkg, identical=True)


# =========================================================================== 6. interpreters + optional deps
@pytest.mark.parametrize("python", ["python3.11", "python3.12", "python3.13"])
def test_interpreters_and_optional_dependencies(tmp_path, python):
    if shutil.which(python) is None:
        pytest.skip(f"{python} not installed")
    deps = {}
    for module in ("yaml", "pyarrow", "zstandard", "boto3", "google.cloud.storage", "google_crc32c"):
        deps[module] = subprocess.run([python, "-c", f"import {module}"], capture_output=True).returncode == 0
    ws = make_workspace(tmp_path)
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"}

    def cli(*args):
        return subprocess.run([python, "-m", "akoflow_upload", "run", "--destination", str(tmp_path / "d"), *args],
                              cwd=ws, env=env, capture_output=True, text=True)

    base = cli("--include", "output/**", "--set", "packaging.archive=zip", "--set", "packaging.compression=auto",
               "--set", "serialization.tables=csv-schema", "--prefix", "base")
    assert base.returncode == 0, base.stderr[-2000:]
    parquet = cli("--include", "output/*.csv", "--set", "serialization.tables=parquet", "--prefix", "pq")
    zstd = cli("--include", "output/**", "--set", "packaging.archive=tar", "--set", "packaging.compression=zstd",
               "--prefix", "zs")
    if deps["pyarrow"]:
        assert parquet.returncode == 0, parquet.stderr
        import importlib
        pq = importlib.import_module("pyarrow.parquet")
        assert pq.read_table(tmp_path / "d" / "pq" / "output" / "simulation.parquet").num_rows == 2000
    else:
        assert parquet.returncode == 2 and "pyarrow" in parquet.stderr
    if deps["zstandard"]:
        assert zstd.returncode == 0, zstd.stderr
    else:
        assert zstd.returncode == 2 and "zstandard" in zstd.stderr
    record("interpreters", python=python, version=subprocess.run([python, "--version"], capture_output=True,
                                                                 text=True).stdout.strip(),
           deps=deps, base_zip_csv_schema=base.returncode, parquet_exit=parquet.returncode,
           parquet_message=parquet.stderr.strip().splitlines()[-1], zstd_exit=zstd.returncode,
           zstd_message=zstd.stderr.strip().splitlines()[-1])


# =========================================================================== 7. unsupported requests
UNSUPPORTED = {
    "archive=rar": {"packaging": {"archive": "rar"}},
    "archive=7z": {"packaging": {"archive": "7z"}},
    "archive=tar.gz (as archive name)": {"packaging": {"archive": "tar.gz"}},
    "compression=bzip2": {"packaging": {"archive": "tar", "compression": "bzip2"}},
    "compression=xz": {"packaging": {"archive": "tar", "compression": "xz"}},
    "zip+gzip": {"packaging": {"archive": "zip", "compression": "gzip"}},
    "tar+auto": {"packaging": {"archive": "tar", "compression": "auto"}},
    "none+auto": {"packaging": {"archive": "none", "compression": "auto"}},
    "none+deflate": {"packaging": {"archive": "none", "compression": "deflate"}},
    "tables=xlsx": {"serialization": {"tables": "xlsx"}},
    "tables=netcdf": {"serialization": {"tables": "netcdf"}},
    "scalars=yaml": {"serialization": {"scalars": "yaml"}},
    "integrity.algorithm=md5": {"integrity": {"algorithm": "md5"}},
    "integrity.algorithm=blake3": {"integrity": {"algorithm": "blake3"}},
    "driver=azure": {"destination": {"driver": "azure"}},
    "local+sse aes256": {"encryption": {"server_side": "aes256"}},
}


@pytest.mark.parametrize("case", list(UNSUPPORTED))
def test_unsupported_requests(tmp_path, case):
    ws = make_workspace(tmp_path)
    cfg = {"destination": {"driver": "local", "path": str(tmp_path / "d")}, "selection": {"include": ["output/**"]}}
    for section, value in UNSUPPORTED[case].items():
        cfg[section] = dict(cfg.get(section, {}), **value)
    if cfg["destination"]["driver"] != "local":
        cfg["destination"].pop("path")
    proc = subprocess.run([PY, "-m", "akoflow_upload", "run"], cwd=ws, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1",
                               "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)})
    assert proc.returncode == 2, (proc.returncode, proc.stderr)
    assert not (tmp_path / "d").exists()
    record("unsupported", case=case, exit=proc.returncode, message=proc.stderr.strip().splitlines()[-1])


@pytest.mark.parametrize("uri", ["ftp://host/data", "https://zenodo.org/x", "azure://c/p", "sftp://h/p"])
def test_unsupported_destination_uris(tmp_path, uri):
    ws = make_workspace(tmp_path)
    proc = subprocess.run([PY, "-m", "akoflow_upload", "run", "--destination", uri, "--include", "output/**"],
                          cwd=ws, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"})
    assert proc.returncode == 2
    record("unsupported", case=f"--destination {uri}", exit=proc.returncode, message=proc.stderr.strip().splitlines()[-1])


def test_s3_and_gcs_without_client_libraries(tmp_path):
    """No fake injected: the real driver path. Documents what a user without boto3 / google-cloud-storage sees."""
    ws = make_workspace(tmp_path)
    for uri, lib in (("s3://lab-bucket/p", "boto3"), ("gs://lab-data/p", "google-cloud-storage")):
        proc = subprocess.run([PY, "-m", "akoflow_upload", "run", "--destination", uri, "--include", "output/*.csv"],
                              cwd=ws, capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"})
        installed = subprocess.run([PY, "-c", "import boto3" if lib == "boto3" else "import google.cloud.storage"],
                                   capture_output=True).returncode == 0
        if not installed:
            # fixed after this audit (was: s3 exit 1, gcs unhandled traceback): both are configuration errors
            assert proc.returncode == 2, proc.stderr
            assert lib in proc.stderr and "Traceback" not in proc.stderr, proc.stderr
        record("unsupported", case=f"{uri} with {lib} {'installed' if installed else 'missing'}", exit=proc.returncode,
               clean_message=lib in proc.stderr, traceback="Traceback" in proc.stderr,
               message=proc.stderr.strip().splitlines()[-1])


# =========================================================================== 8. controls / emulations
@pytest.mark.parametrize("dest_name", ["local", "s3", "dataverse"])
def test_negative_control_checker_detects_corruption(tmp_path, make_dest, dest_name):
    """The checker used by every cell above is not vacuous: corrupt one stored object and it must fail."""
    ws = make_workspace(tmp_path)
    dest = make_dest(dest_name)
    code, out, err = dest.run(ws, {"selection": {"include": ["output/*.csv"]}})
    assert code == 0
    key = next(o["key"] for o in load_manifest(ws)["objects"] if o["path"] == "output/simulation.csv")
    if dest_name == "local":
        (dest.root / key).write_bytes(b"corrupted")
    elif dest_name == "s3":
        dest.store.objects[key]["data"] = b"corrupted"
    else:
        md5 = next(f["dataFile"]["md5"] for k, f in dest._files() if k == key)
        dest.mock.blobs[md5] = b"corrupted"
    with pytest.raises(AssertionError):
        check_complete(dest, ws)


class UnzippingDataverse(CapturingDataverse):
    """EMULATION (not the repo's mock, not a real server): unpacks uploaded .zip files into their members,
    which is what Dataverse installations do by default with the Native API /add (the documented
    workaround is a "double-zipped" file). Used only to predict what archive: zip does on a real Dataverse."""

    def _add_file(self, h, ds, body):
        msg = BytesParser().parsebytes(b"Content-Type: " + h.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        data, filename, json_data = None, None, {}
        for part in msg.iter_parts() if hasattr(msg, "iter_parts") else msg.get_payload():
            name = part.get_param("name", header="content-disposition")
            if name == "file":
                data, filename = part.get_payload(decode=True), part.get_filename()
            elif name == "jsonData":
                json_data = json.loads(part.get_payload(decode=True) or b"{}")
        if not (filename or "").endswith(".zip"):
            return super()._add_file(h, ds, body)
        entries = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf, self.lock:
            for info in zf.infolist():
                member = zf.read(info)
                folder, label = os.path.split(info.filename)
                directory = "/".join(x for x in (json_data.get("directoryLabel"), folder) if x) or None
                fid = self._file_id()
                entry = {"label": label, "restricted": False, "version": 1, "description": "",
                         "dataFile": {"id": fid, "filename": label, "persistentId": "", "filesize": len(member),
                                      "md5": hashlib.md5(member).hexdigest(),
                                      "checksum": {"type": self.checksum_type,
                                                   "value": hashlib.new(self.checksum_type.replace("-", "").lower(),
                                                                        member).hexdigest()}}}
                if directory:
                    entry["directoryLabel"] = directory
                ds["files"].append(entry)
                self.blobs[hashlib.md5(member).hexdigest()] = member
                entries.append(entry)
        return self._send(h, 200, {"status": "OK", "data": {"files": entries}})


@pytest.mark.parametrize("pkg", ["zip", "tar-gzip"])
def test_dataverse_server_that_unzips(tmp_path, pkg):
    ws = make_workspace(tmp_path)
    dest = Dataverse(tmp_path)
    dest.mock.stop()
    dest.mock = UnzippingDataverse(checksum_type="SHA-256")
    dest.url = dest.mock.start()
    try:
        code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]}, "packaging": dict(PACKAGING[pkg])})
        doc = load_manifest(ws) if pkg != "zip" else {"objects": []}
        status = {o["path"]: o["status"] for o in doc["objects"]}
        if pkg == "zip":  # refused before anything reaches the server (was: conflict + members left in draft)
            assert code == 2 and "unpacks uploaded .zip" in err and dest.keys() == set()
            assert not (ws / "metadata_uploads.json").exists()
        else:
            assert code == 0
            check_complete(dest, ws)
        record("features", dest="dataverse (unzip emulation)", feature=f"packaging={pkg}", exit=code,
               status=status.get("data.zip") or status.get("data.tar.gz"),
               error=next((o.get("error") for o in doc["objects"] if o.get("error")), None),
               result="fails" if code else "ok")
    finally:
        dest.close()


def test_file_gzip_renames_zarr_chunks(tmp_path, make_dest):
    """Observed behaviour (documents a gap): keep_loose protects Zarr only from *archives*; per-file
    gzip (archive: none + compression: gzip) still turns a compressible chunk '0.0' into '0.0.gz',
    so the published store no longer has the key a Zarr reader asks for."""
    ws = make_workspace(tmp_path)
    dest = make_dest("local")
    code, out, err = dest.run(ws, {"selection": {"include": ["output/**"]},
                                   "packaging": {"archive": "none", "compression": "gzip"}})
    assert code == 0
    keys = dest.keys()
    assert "output/field.zarr/0.0.gz" in keys and "output/field.zarr/0.0" not in keys
    record("features", dest="local", feature="file-gzip vs Zarr keep_loose", result="chunk renamed to 0.0.gz")
