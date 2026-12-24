"""metadata_uploads.json + .akoflow-uploads/<upload_id>.json (contract akoflow.metadata-uploads/v1):
upload records and the run view for every driver, the AkôHub client against an in-test fake hub,
checkpoint chains / fan-in, and Dataverse reuse of identical released files (mock only)."""
import json
import os
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from akoflow_upload import hub_validate as hub_rules
from akoflow_upload import records as dl
from akoflow_upload.cli import main
from conftest import load_manifest, objects_by_path
from fakes import FakeGCS, FakeS3, gcs_exceptions
from mock_dataverse import API_TOKEN, MockDataverse

POINTER = "metadata_uploads.json"
RECORDS = ".akoflow-uploads"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ROLES = {"data", "metadata", "archive", "derived", "manifest"}
STORED = {"uploaded", "already-present", "reused"}
VERIFIED = {"checksum", "size", "none"}
URI_SCHEMES = {"s3", "gs", "https", "http", "doi"}
QUERY_KEYS = {"persistentId", "fileId", "versionId", "generation", "version"}
SIGNED = re.compile(r"(^x-amz-|^x-goog-|^signature$|token)", re.IGNORECASE)
STORAGE_KEYS = {"s3": {"bucket", "key", "endpoint", "region", "version"},
                "gcs": {"bucket", "key", "generation"},
                "dataverse": {"base_url", "dataset_pid", "file_id", "dataset_state", "file_pid"},
                "local": {"root", "key"}}
SOURCE_KEYS = {"s3": {"bucket", "endpoint", "region", "prefix", "layout"},
               "gcs": {"bucket", "endpoint", "prefix", "layout"},
               "dataverse": {"base_url", "dataset_pid", "dataset_state", "prefix"},
               "local": {"root", "prefix", "layout"}}
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


# --------------------------------------------------------------------------- contract validator
def _check_query(url: str, where: str) -> None:
    parts = urllib.parse.urlsplit(url)
    assert "@" not in parts.netloc, f"{where}: userinfo in {url}"
    for key, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        assert key in QUERY_KEYS, f"{where}: query key {key!r} not allowed in {url}"
        assert not SIGNED.search(key), f"{where}: signed parameter in {url}"
    assert not re.search(r"X-Amz-|X-Goog-|Signature=|token=", url, re.IGNORECASE), f"{where}: signed URL {url}"


def _check_uri(uri: str, driver: str, where: str) -> None:
    assert isinstance(uri, str) and uri and len(uri.encode()) <= 2048, where
    scheme = uri.split(":", 1)[0]
    if scheme == "file":
        assert driver == "local", f"{where}: file: URI only for the local driver"
    else:
        assert scheme in URI_SCHEMES, f"{where}: scheme {scheme}"
    if scheme == "doi":
        assert "?" not in uri and "@" not in uri, where
        return
    _check_query(uri, where)


def _check_path(path, where: str) -> None:
    assert isinstance(path, str) and path, where
    assert not path.startswith("/") and "\0" not in path and ".." not in path.split("/"), f"{where}: {path!r}"
    assert os.path.normpath(path).replace(os.sep, "/") == path, f"{where}: not normalized {path!r}"
    assert len(path.encode()) <= 1024, where


def _no_secrets(node, where: str) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            assert not re.search(r"secret|password|token|credential", str(key), re.I), f"{where}.{key}"
            _no_secrets(value, f"{where}.{key}")


def validate_file(loc: dict, driver: str, where: str) -> None:
    _check_path(loc["path"], where)
    assert HEX64.match(loc["sha256"]), where
    assert isinstance(loc["size"], int) and not isinstance(loc["size"], bool) and loc["size"] >= 0, where
    assert loc["role"] in ROLES, where
    assert "media_type" in loc
    _check_uri(loc["uri"], driver, where + ".uri")
    if loc.get("access_url") is not None:
        assert loc["access_url"].split(":", 1)[0] in ("https", "http"), where
        _check_query(loc["access_url"], where + ".access_url")
    assert loc["public"] in (True, False, None), where
    if loc["uri"].startswith("file:"):
        assert loc["public"] is False
    assert loc["stored"] in STORED, where
    assert loc["verified"] in VERIFIED, where
    storage = loc["storage"]
    assert storage["driver"] in STORAGE_KEYS and STORAGE_KEYS[storage["driver"]] <= set(storage), where
    _no_secrets(storage, where + ".storage")
    assert isinstance(loc["contains"], list)
    if loc["role"] != "archive":
        assert loc["contains"] == [], where
    for member in loc["contains"]:
        _check_path(member["path"], where + ".contains")
        assert HEX64.match(member["sha256"]) and isinstance(member["size"], int)
    if loc["stored"] == "reused":
        rf = loc["reused_from"]
        assert rf["via"] in ("hub", "dataverse-search") and set(rf) == {"via", "upload_id", "run_key"}, where
        if rf["via"] == "hub":
            assert loc["verified"] == "none", where
    else:
        assert "reused_from" not in loc, where


def validate_record(doc: dict, *, schema="akoflow.upload-record/v1") -> None:
    """§2 + §4 field rules (both sides enforce them)."""
    if schema:
        assert doc["schema"] == schema
    else:
        assert "schema" not in doc
    for key in ("workflow_id", "run_id", "activity_id", "activity_name"):
        assert doc[key] is None or isinstance(doc[key], str), key
    assert isinstance(doc["run_key"], str) and doc["run_key"]
    if doc["run_id"]:
        assert doc["run_key"] == doc["run_id"]
    assert isinstance(doc["upload_id"], str) and doc["upload_id"]
    assert TS.fullmatch(doc["created_at"])
    source = doc["source"]
    driver = source["driver"]
    assert set(source) == SOURCE_KEYS[driver] | {"driver"}, source
    if driver == "dataverse":
        assert source["dataset_state"] in ("draft", "released")
    else:
        assert source["layout"] in ("path", "content-addressed")
    for key in ("endpoint", "base_url"):
        if source.get(key):
            assert "@" not in urllib.parse.urlsplit(source[key]).netloc and "?" not in source[key]
    _no_secrets(source, "source")
    assert HEX64.match(doc["manifest"]["sha256"]) and isinstance(doc["manifest"]["size"], int)
    _check_uri(doc["manifest"]["uri"], driver, "manifest.uri")
    assert isinstance(doc["files"], list) and len(doc["files"]) <= 20000
    for i, loc in enumerate(doc["files"]):
        validate_file(loc, driver, f"files[{i}]")
    # per-run values: each one is listed once, and files point to it by position
    values, used = doc.get("per_run_values", []), set()
    assert all(isinstance(v, str) and v for v in values) and len(set(values)) == len(values), values
    for holder in [h for loc in doc["files"] for h in (loc, *loc["contains"]) if "per_run" in h]:
        assert set(holder["per_run"]) == {"sha256", "fields"} and HEX64.match(holder["per_run"]["sha256"])
        assert holder["per_run"]["sha256"] != holder["sha256"] and holder["per_run"]["fields"]
        used.update(holder["per_run"]["fields"].values())
    assert used == set(range(len(values))) and ("per_run_values" in doc) == bool(used)


def validate_view(doc: dict, raw: bytes) -> None:
    assert len(raw) <= 8 * 1024 * 1024
    raw.decode("utf-8")
    assert doc["schema"] == "akoflow.metadata-uploads/v1"
    validate_record(dict({k: v for k, v in doc.items() if k not in ("hub", "earlier_uploads")},
                         schema="akoflow.upload-record/v1"))
    hub = doc["hub"]
    assert set(hub) == {"url", "status", "reused", "registered", "error"}
    assert hub["status"] in ("registered", "failed", "disabled")
    assert isinstance(hub["reused"], int) and isinstance(hub["registered"], int)
    earlier = doc["earlier_uploads"]
    for record in earlier:
        validate_record(record, schema=None)
        assert record["upload_id"] != doc["upload_id"]
    keys = [(r["created_at"], r["upload_id"]) for r in earlier]
    assert keys == sorted(keys)


def read_pointer(ws: Path = None) -> dict:
    """The run view, validated, and checked against this upload's record file."""
    ws = ws or Path.cwd()
    raw = (ws / POINTER).read_bytes()
    doc = json.loads(raw)
    validate_view(doc, raw)
    record = json.loads((ws / RECORDS / f"{doc['upload_id']}.json").read_text(encoding="utf-8"))
    validate_record(record)
    assert {k: v for k, v in doc.items() if k not in ("hub", "earlier_uploads", "schema")} == \
        {k: v for k, v in record.items() if k != "schema"}
    return doc


def by_path(doc: dict) -> dict:
    return {loc["path"]: loc for loc in doc["files"]}


def sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- local
def local(dest, *extra, env=None):
    return main(["--destination", str(dest), *extra], env=env or {})


def test_local_pointer_contents(workspace, tmp_path):
    dest = tmp_path / "dest"
    env = {"AKOFLOW_RUN_ID": "run-7", "AKOFLOW_ACTIVITY_ID": "publish", "AKOFLOW_WORKFLOW_ID": "wf"}
    assert local(dest, "--include", "output/**", "--exclude", "temporary", "--set",
                 "serialization.tables=csv-schema", env=env) == 0
    doc = read_pointer(workspace)
    manifest = load_manifest()
    assert doc["upload_id"] == manifest["upload_id"] and doc["source"]["driver"] == "local"
    assert (doc["workflow_id"], doc["run_id"], doc["activity_id"]) == ("wf", "run-7", "publish")
    locs = by_path(doc)
    assert set(locs) == {"output/simulation.csv", "output/parameters.json", "output/graphs/a.png",
                         "output/simulation.csv.resource.json", "akoflow-upload-manifest.json"}
    csv = locs["output/simulation.csv"]
    assert csv["sha256"] == sha((workspace / "output/simulation.csv").read_bytes())
    assert csv["size"] == (workspace / "output/simulation.csv").stat().st_size
    assert csv["role"] == "data" and csv["media_type"] == "text/csv"
    assert csv["stored"] == "uploaded" and csv["verified"] == "checksum" and csv["public"] is False
    assert csv["uri"] == "file://" + str(dest / "output/simulation.csv") and csv["access_url"] is None
    assert csv["storage"] == {"driver": "local", "root": str(dest), "key": "output/simulation.csv"}
    assert locs["output/simulation.csv.resource.json"]["role"] == "metadata"
    # the manifest: top-level field only, with the SHA-256 of the copy that was stored
    stored_manifest = dest / "akoflow-upload-manifest.json"
    assert doc["manifest"] == {"uri": "file://" + str(stored_manifest), "sha256": sha(stored_manifest.read_bytes()),
                               "size": stored_manifest.stat().st_size}
    assert doc["source"] == {"driver": "local", "root": str(dest), "prefix": "", "layout": "path"}
    assert doc["hub"] == {"url": None, "status": "disabled", "reused": 0, "registered": 0, "error": None}
    assert doc["earlier_uploads"] == [] and re.fullmatch(r"run-7", doc["run_key"])
    # the manifest's object URIs are the same pointers
    for path, obj in objects_by_path(manifest).items():
        assert obj["uri"] == locs[path]["uri"]
    assert manifest["metadata_uploads"]["written"] is True and manifest["metadata_uploads"]["files"] == 5
    assert manifest["metadata_uploads"]["sha256"] == sha((workspace / POINTER).read_bytes())


def test_rerun_is_already_present_and_archive_contains(workspace, tmp_path):
    dest = tmp_path / "dest"
    args = ("--include", "output/**", "--exclude", "temporary", "--set", "packaging.archive=zip",
            "--set", "packaging.keep_loose=[\"*.png\"]")
    assert local(dest, *args) == 0
    doc = read_pointer()
    archive = by_path(doc)["data.zip"]
    assert archive["role"] == "archive" and archive["media_type"] == "application/zip"
    members = {m["path"]: m for m in archive["contains"]}
    assert set(members) == {"output/simulation.csv", "output/parameters.json"}
    assert members["output/parameters.json"]["sha256"] == sha((workspace / "output/parameters.json").read_bytes())
    assert by_path(doc)["output/graphs/a.png"]["contains"] == []
    assert local(dest, *args) == 0  # rerun: identical objects already there
    again = read_pointer()
    assert again["upload_id"] != doc["upload_id"]
    assert {loc["stored"] for loc in again["files"] if loc["role"] != "manifest"} == {"already-present"}
    # the rerun's manifest is a new object, published under its own name
    manifest_loc = by_path(again)[f"akoflow-upload-manifest.{again['upload_id']}.json"]
    assert manifest_loc["role"] == "manifest" and manifest_loc["stored"] == "uploaded"


def test_content_addressed_hit_is_already_present(workspace, tmp_path):
    dest = tmp_path / "dest"
    args = ("--include", "output/*.csv", "--set", "transfer.layout=content-addressed")
    assert local(dest, *args) == 0
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"
    assert local(dest, *args) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["stored"] == "already-present" and loc["storage"]["key"].startswith("cas/sha256/")


def test_bagit_and_ro_crate_are_metadata(workspace, tmp_path):
    assert local(tmp_path / "dest", "--include", "output/*.csv", "--set", "provenance.bagit=true",
                 "--set", "provenance.ro_crate=true") == 0
    locs = by_path(read_pointer())
    for name in ("bagit.txt", "bag-info.txt", "manifest-sha256.txt", "tagmanifest-sha256.txt",
                 "ro-crate-metadata.json"):
        assert locs[name]["role"] == "metadata", name
    assert locs["output/simulation.csv"]["storage"]["key"] == "data/output/simulation.csv"


def test_values_file_is_listed(workspace, tmp_path):
    (workspace / "output" / "metrics.json").write_text('{"n": 9007199254740993}')
    assert local(tmp_path / "dest", "--include", "output/*.csv", "--set",
                 'values.from_files=["output/metrics.json"]') == 0
    assert by_path(read_pointer())["akoflow-values.json"]["role"] == "derived"


def test_not_written_on_dry_run_and_stale_file_untouched(workspace, tmp_path):
    stale = b'{"schema": "akoflow.metadata-uploads/v1", "stale": true}\n'
    (workspace / POINTER).write_bytes(stale)
    before = (workspace / POINTER).stat().st_mtime_ns
    assert local(tmp_path / "dest", "--include", "output/**", "--dry-run") == 0
    assert (workspace / POINTER).read_bytes() == stale and (workspace / POINTER).stat().st_mtime_ns == before
    plan = load_manifest("akoflow-upload-manifest.plan.json")
    assert plan["metadata_uploads"] == {"file": POINTER, "written": False, "reason": "dry run"}
    assert POINTER not in {o["path"] for o in plan["objects"]}


def test_not_written_on_failure(workspace, tmp_path):
    dest = tmp_path / "dest"
    assert local(dest, "--include", "output/*.csv") == 0
    os.unlink(workspace / POINTER)
    (workspace / "output/simulation.csv").write_text("changed\n")
    assert local(dest, "--include", "output/*.csv") == 1  # conflict
    assert not (workspace / POINTER).exists()
    assert load_manifest()["metadata_uploads"]["reason"] == "upload incomplete"


def test_stale_file_untouched_on_failure(workspace, tmp_path):
    stale = b'{"stale": true}\n'
    (workspace / POINTER).write_bytes(stale)
    dest = tmp_path / "dest"
    (dest / "output").mkdir(parents=True)
    (dest / "output" / "simulation.csv").write_text("other content\n")
    assert local(dest, "--include", "output/*.csv") == 1
    assert (workspace / POINTER).read_bytes() == stale


def test_skip_existing_different_content_writes_no_pointer(workspace, tmp_path):
    dest = tmp_path / "dest"
    (dest / "output").mkdir(parents=True)
    (dest / "output" / "simulation.csv").write_text("other content\n")
    assert local(dest, "--include", "output/*.csv", "--if-exists", "skip") == 0
    assert not (workspace / POINTER).exists()
    assert "if_exists: skip" in load_manifest()["metadata_uploads"]["reason"]


def test_not_written_when_manifest_not_stored(workspace, tmp_path):
    assert local(tmp_path / "dest", "--include", "output/*.csv", "--set", "provenance.upload_manifest=false") == 0
    assert not (workspace / POINTER).exists()


def test_disabled_and_custom_name(workspace, tmp_path):
    assert local(tmp_path / "d1", "--include", "output/*.csv", "--set", "provenance.metadata_uploads=null") == 0
    assert not (workspace / POINTER).exists() and not (workspace / RECORDS).exists()
    assert local(tmp_path / "d2", "--include", "output/*.csv", "--set", "provenance.metadata_uploads=false") == 0
    assert not (workspace / POINTER).exists()
    (workspace / "pointers.json").write_text("{}")  # stale custom-named file must not be selected
    assert local(tmp_path / "d3", "--set", "provenance.metadata_uploads=pointers.json") == 0
    doc = json.loads((workspace / "pointers.json").read_text())
    validate_view(doc, (workspace / "pointers.json").read_bytes())
    assert "pointers.json" not in by_path(doc) and not (tmp_path / "d3" / "pointers.json").exists()
    for bad in ("sub/x.json", "x.txt", "akoflow-upload-manifest.json"):
        assert local(tmp_path / "d4", "--set", f"provenance.metadata_uploads={bad}") == 2


def test_excluded_from_selection(workspace, tmp_path):
    (workspace / POINTER).write_text('{"from": "an earlier activity"}')
    (workspace / "output" / POINTER).write_text("{}")
    dest = tmp_path / "dest"
    assert local(dest) == 0  # no include: everything not excluded
    paths = {o["path"] for o in load_manifest()["objects"]}
    assert POINTER not in paths and f"output/{POINTER}" not in paths
    assert not (dest / POINTER).exists()
    assert POINTER not in by_path(read_pointer())
    assert local(tmp_path / "d2", "--include", POINTER) == 3  # cannot be selected explicitly either


def test_written_atomically(workspace, tmp_path, monkeypatch):
    replaced = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(dl.os, "replace", spy)
    assert local(tmp_path / "dest", "--include", "output/*.csv") == 0
    pointer_moves = [(s, d) for s, d in replaced if d.endswith(POINTER)]
    assert len(pointer_moves) == 1
    src, dst = pointer_moves[0]
    assert os.path.dirname(src) == os.path.dirname(dst) == str(workspace) and src != dst
    assert not [p for p in os.listdir(workspace) if ".tmp" in p]


def test_write_failure_keeps_old_file_and_fails(workspace, tmp_path, monkeypatch):
    stale = b'{"stale": true}\n'
    (workspace / POINTER).write_bytes(stale)

    real_replace = os.replace

    def broken(src, dst):
        if str(dst).endswith(POINTER):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst)

    monkeypatch.setattr(dl.os, "replace", broken)
    assert local(tmp_path / "dest", "--include", "output/*.csv") == 1
    assert (workspace / POINTER).read_bytes() == stale
    assert not [p for p in os.listdir(workspace) if ".tmp" in p]
    doc = load_manifest()
    assert doc["complete"] is True and doc["metadata_uploads"]["written"] is False


def test_odd_keys_make_valid_uris(workspace, tmp_path):
    odd = workspace / "output" / "a b?c#d%e é.txt"
    odd.write_text("odd")
    s3 = FakeS3()
    assert main(["--destination", "s3://lab-bucket/exp", "--include", "output/*.txt"], env={},
                clients={"s3": s3}) == 0
    loc = by_path(read_pointer())["output/a b?c#d%e é.txt"]
    assert loc["storage"]["key"] == "exp/output/a b?c#d%e é.txt"
    parts = urllib.parse.urlsplit(loc["uri"])
    assert urllib.parse.unquote(parts.path) == "/exp/output/a b?c#d%e é.txt" and parts.fragment == ""
    assert urllib.parse.parse_qs(parts.query) == {"versionId": [s3.objects["exp/output/a b?c#d%e é.txt"]["version"]]}


# --------------------------------------------------------------------------- s3
def test_s3_pointer(workspace):
    s3 = FakeS3()
    assert main(["--destination", "s3://lab-bucket/exp", "--include", "output/*.csv"],
                env={"AWS_REGION": "us-east-1", "AWS_SECRET_ACCESS_KEY": "s3cr3t"}, clients={"s3": s3}) == 0
    doc = read_pointer()
    loc = by_path(doc)["output/simulation.csv"]
    version = s3.objects["exp/output/simulation.csv"]["version"]
    assert loc["uri"] == f"s3://lab-bucket/exp/output/simulation.csv?versionId={version}"
    assert loc["access_url"] == "https://lab-bucket.s3.us-east-1.amazonaws.com/exp/output/simulation.csv"
    assert loc["public"] is None and loc["verified"] == "checksum" and loc["stored"] == "uploaded"
    assert loc["storage"] == {"driver": "s3", "bucket": "lab-bucket", "key": "exp/output/simulation.csv",
                              "endpoint": None, "region": "us-east-1", "version": version}
    assert doc["manifest"]["uri"].startswith("s3://lab-bucket/exp/akoflow-upload-manifest.json?versionId=")
    assert objects_by_path(load_manifest())["output/simulation.csv"]["uri"] == loc["uri"]
    assert "s3cr3t" not in (workspace / POINTER).read_text()


def test_s3_compatible_endpoint_without_credentials_in_urls(workspace):
    s3 = FakeS3()
    env = {"AWS_ENDPOINT_URL": "https://user:pass@minio.example.org:9000/?X-Amz-Signature=abc"}
    assert main(["--destination", "s3://lab-bucket/exp", "--include", "output/*.csv"], env=env,
                clients={"s3": s3}) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["storage"]["endpoint"] == "https://minio.example.org:9000"
    assert loc["access_url"] == "https://minio.example.org:9000/lab-bucket/exp/output/simulation.csv"
    assert "pass" not in (workspace / POINTER).read_text()


def test_s3_without_versioning(workspace):
    s3 = FakeS3()
    s3._version = lambda: None
    assert main(["--destination", "s3://lab-bucket/exp", "--include", "output/*.csv"], env={},
                clients={"s3": s3}) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["uri"] == "s3://lab-bucket/exp/output/simulation.csv" and loc["storage"]["version"] is None
    assert loc["access_url"] == "https://lab-bucket.s3.amazonaws.com/exp/output/simulation.csv"


# --------------------------------------------------------------------------- gcs
def gcs_upload(gcs, *extra, env=None):
    return main(["--destination", "gs://lab-data/runs", *extra], env=env or {},
                clients={"gcs": gcs, "gcs_exceptions": gcs_exceptions()})


def test_gcs_pointer(workspace):
    gcs = FakeGCS()
    assert gcs_upload(gcs, "--include", "output/**", "--exclude", "temporary") == 0
    loc = by_path(read_pointer())["output/graphs/a.png"]
    generation = gcs.objects["runs/output/graphs/a.png"]["generation"]
    assert loc["uri"] == f"gs://lab-data/runs/output/graphs/a.png?generation={generation}"
    assert loc["access_url"] == "https://storage.googleapis.com/lab-data/runs/output/graphs/a.png"
    assert loc["storage"] == {"driver": "gcs", "bucket": "lab-data", "key": "runs/output/graphs/a.png",
                              "generation": str(generation)}
    assert loc["public"] is None and loc["verified"] == "checksum"


def test_gcs_emulator_access_url(workspace):
    gcs = FakeGCS()
    assert gcs_upload(gcs, "--include", "output/*.csv", env={"GCS_EMULATOR_HOST": "localhost:4443"}) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["access_url"] == "http://localhost:4443/lab-data/runs/output/simulation.csv"


# --------------------------------------------------------------------------- dataverse
@pytest.fixture
def dv():
    server = MockDataverse()
    server.url = server.start()
    yield server
    server.stop()


def dv_config(dv, **dest):
    destination = {"driver": "dataverse", "base_url": dv.url,
                   "create_dataset": {"dataverse": "parent", "title": "Outputs",
                                      "authors": [{"name": "Doe, Jane"}],
                                      "contacts": [{"name": "Jane", "email": "jane@uff.br"}],
                                      "description": "Outputs"}}
    destination.update(dest)
    return {"destination": destination, "selection": {"include": ["output/**"], "exclude": ["temporary"]},
            "transfer": {"timeout_seconds": 5}}


def dv_upload(cfg, *extra):
    return main(list(extra), env={"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg),
                                  "AKOFLOW_RUN_ID": "run-42"})


def _file(dv, pid, label):
    return next(f for f in dv.datasets[pid]["files"] if f["label"] == label)


def test_dataverse_draft_pointer(workspace, dv):
    assert dv_upload(dv_config(dv)) == 0
    doc = read_pointer()
    pid = load_manifest()["destination"]["dataset_pid"]
    loc = by_path(doc)["output/simulation.csv"]
    file_id = _file(dv, pid, "simulation.csv")["dataFile"]["id"]
    assert doc["source"] == {"driver": "dataverse", "base_url": dv.url, "dataset_pid": pid, "dataset_state": "draft",
                             "prefix": ""}
    assert loc["uri"] == loc["access_url"] == f"{dv.url}/api/access/datafile/{file_id}"
    assert loc["public"] is False and loc["verified"] == "checksum" and loc["stored"] == "uploaded"
    assert loc["storage"] == {"driver": "dataverse", "base_url": dv.url, "dataset_pid": pid, "file_id": file_id,
                              "dataset_state": "draft", "file_pid": None}
    manifest_id = _file(dv, pid, "akoflow-upload-manifest.json")["dataFile"]["id"]
    assert doc["manifest"]["uri"] == f"{dv.url}/api/access/datafile/{manifest_id}"
    # the manifest records the same per-file pointer (no more <dataset_url>#<key>)
    for obj in load_manifest()["objects"]:
        assert "#" not in obj["uri"] and obj["uri"] == by_path(doc)[obj["path"]]["uri"]
    assert API_TOKEN not in (workspace / POINTER).read_text()


def test_dataverse_published_pointer_uses_file_doi(workspace, dv):
    dv.file_pids = True
    assert dv_upload(dv_config(dv, publish=True)) == 0
    pid = load_manifest()["destination"]["dataset_pid"]
    loc = by_path(read_pointer())["output/parameters.json"]
    data_file = _file(dv, pid, "parameters.json")["dataFile"]
    assert loc["uri"] == data_file["persistentId"] == f"{pid}/F{data_file['id']}"
    assert loc["access_url"] == f"{dv.url}/api/access/datafile/{data_file['id']}"
    assert loc["public"] is True
    assert loc["storage"]["dataset_state"] == "released" and loc["storage"]["file_pid"] == data_file["persistentId"]
    assert objects_by_path(load_manifest())["output/parameters.json"]["uri"] == loc["uri"]


def test_dataverse_publish_failure_writes_no_pointer(workspace, dv):
    dv.inject("POST", r"/actions/:publish$", status=403, count=1)
    assert dv_upload(dv_config(dv, publish=True)) == 1
    assert not (workspace / POINTER).exists()


def test_dataverse_dry_run_writes_no_pointer(workspace, dv):
    assert dv_upload(dv_config(dv), "--dry-run") == 0
    assert not (workspace / POINTER).exists() and dv.requests == []


def test_dataverse_deduplicated_points_at_existing_file(workspace, dv):
    (workspace / "output" / "copy.json").write_bytes((workspace / "output" / "parameters.json").read_bytes())
    assert dv_upload(dv_config(dv)) == 0
    locs = by_path(read_pointer())
    pair = [locs["output/parameters.json"], locs["output/copy.json"]]
    assert {p["stored"] for p in pair} == {"uploaded", "already-present"}
    assert pair[0]["uri"] == pair[1]["uri"]


# --------------------------------------------------------------------------- dataverse: reuse released files
def _seed_released(dv, workspace, published=True):
    return dv.seed_dataset({"simulation.csv": (workspace / "output/simulation.csv").read_bytes()},
                           published=published)


def test_reuse_released_file(workspace, dv):
    dv.file_pids, dv.checksum_type = True, "SHA-256"
    released = _seed_released(dv, workspace)
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    doc = read_pointer()
    loc = by_path(doc)["output/simulation.csv"]
    seeded = _file(dv, released, "simulation.csv")["dataFile"]
    assert loc["stored"] == "reused" and loc["verified"] == "checksum"
    assert loc["reused_from"] == {"via": "dataverse-search", "upload_id": None, "run_key": None}
    assert loc["uri"] == seeded["persistentId"]
    assert loc["access_url"] == f"{dv.url}/api/access/datafile/{seeded['id']}"
    assert loc["storage"]["dataset_pid"] == released and loc["storage"]["dataset_state"] == "released"
    assert loc["storage"]["file_id"] == seeded["id"] and loc["public"] is True
    new_pid = load_manifest()["destination"]["dataset_pid"]
    assert "simulation.csv" not in {f["label"] for f in dv.datasets[new_pid]["files"]}  # not uploaded
    assert by_path(doc)["output/parameters.json"]["stored"] == "uploaded"
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "reused_released" and obj["uri"] == seeded["persistentId"]
    searches = dv.calls("GET", r"/api/search$")
    assert searches and all(r["token"] == API_TOKEN and r["query"]["type"] == "file" for r in searches)
    assert f'fileChecksumValue:"{loc["sha256"]}"' in {r["query"]["q"] for r in searches}


def test_reuse_is_opt_in(workspace, dv):
    _seed_released(dv, workspace)
    dv.checksum_type = "SHA-256"
    assert dv_upload(dv_config(dv)) == 0
    assert dv.calls("GET", r"/api/search$") == []
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"


def test_reuse_rejects_draft(workspace, dv):
    dv.checksum_type = "SHA-256"
    _seed_released(dv, workspace, published=False)
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    assert dv.calls("GET", r"/api/search$")
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"


def _hit(workspace, **overrides):
    import hashlib

    data = (workspace / "output/simulation.csv").read_bytes()
    hit = {"name": "x.csv", "type": "file", "file_id": "77", "size_in_bytes": len(data),
           "md5": hashlib.md5(data).hexdigest(),
           "checksum": {"type": "SHA-256", "value": hashlib.sha256(data).hexdigest()},
           "file_persistent_id": "", "dataset_persistent_id": "doi:10.5072/FK2/OTHER",
           "publicationStatuses": ["Published"], "restricted": False}
    hit.update(overrides)
    return hit


@pytest.mark.parametrize("overrides", [
    {"checksum": {"type": "SHA-256", "value": "0" * 64}},                        # SHA-256 mismatch
    {"md5": "0" * 32},                                                           # one of two mismatches
    {"checksum": {"type": "MD5", "value": "%MD5%"}},                             # MD5 only: no SHA-256 identity
    {"checksum": None},                                                          # md5 field only
    {"restricted": True},
    {"restricted": None},                                                        # restriction unknown
    {"size_in_bytes": 1},                                                        # size mismatch
    {"publicationStatuses": ["Published", "Draft"]},                             # draft version
    {"publicationStatuses": None},                                               # unknown state
    {"versionState": "DRAFT"},
    {"is_draft": True},
    {"dataset_persistent_id": None},
    {"file_id": None},
    {"md5": None, "checksum": None},                                             # nothing to compare
])
def test_reuse_rejects_unsafe_hits(workspace, dv, overrides):
    hit = _hit(workspace, **overrides)
    for key in ("publicationStatuses", "restricted", "checksum", "md5"):
        if key in hit and hit[key] is None:
            del hit[key]
    if (hit.get("checksum") or {}).get("value") == "%MD5%":
        hit["checksum"]["value"] = hit["md5"]
    dv.search_extra.append(hit)
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["stored"] == "uploaded"


def test_reuse_accepts_external_sha256_hit(workspace, dv):
    dv.search_extra.append(_hit(workspace))
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["stored"] == "reused" and loc["uri"] == f"{dv.url}/api/access/datafile/77"
    assert loc["storage"]["file_id"] == 77 and loc["storage"]["file_pid"] is None
    assert loc["public"] is True  # released and explicitly not restricted


def test_reuse_never_on_md5_installations(workspace, dv):
    _seed_released(dv, workspace)  # MD5 installation: released identical file, but no SHA-256 to prove identity
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"


def test_reuse_search_failure_falls_back_to_upload(workspace, dv, capsys):
    _seed_released(dv, workspace)
    dv.inject("GET", r"/api/search$", status=500, count=1000)
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"
    assert "search for an identical released file failed" in capsys.readouterr().err


def test_reuse_option_validation(workspace, dv):
    assert dv_upload(dv_config(dv, reuse_released_files="yes")) == 2


def test_verify_command_skips_reused_files(workspace, dv):
    dv.checksum_type = "SHA-256"
    _seed_released(dv, workspace)
    assert dv_upload(dv_config(dv, reuse_released_files=True)) == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["status"] == "reused_released"
    assert main(["verify", "--manifest", "akoflow-upload-manifest.json"],
                env={"DATAVERSE_API_TOKEN": API_TOKEN}) == 0


# --------------------------------------------------------------------------- review fixes
def test_pointer_at_workspace_root_with_source_dir_paths_workspace_relative(workspace, tmp_path):
    assert local(tmp_path / "dest", "--source-dir", "output", "--include", "*.csv", "--set",
                 "packaging.archive=zip") == 0
    assert (workspace / POINTER).exists() and not (workspace / "output" / POINTER).exists()
    doc = read_pointer(workspace)
    archive = by_path(doc)["data.zip"]  # published name, no prefix
    assert [m["path"] for m in archive["contains"]] == ["output/simulation.csv"]
    assert archive["contains"][0]["sha256"] == sha((workspace / "output/simulation.csv").read_bytes())
    assert local(tmp_path / "dest2", "--source-dir", "output", "--include", "*.csv") == 0
    loc = by_path(read_pointer(workspace))["output/simulation.csv"]
    assert loc["storage"]["key"] == "simulation.csv"  # destination layout unchanged


def test_source_dir_outside_workspace_warns(workspace, tmp_path, capsys):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "r.csv").write_text("a\n1\n")
    assert local(tmp_path / "dest", "--source-dir", str(outside)) == 0
    assert "r.csv" in by_path(read_pointer(workspace))
    assert "outside the workspace" in capsys.readouterr().err


def test_renamed_pointer_file_warns(workspace, tmp_path, capsys):
    assert local(tmp_path / "dest", "--include", "output/*.csv", "--set",
                 "provenance.metadata_uploads=pointers.json") == 0
    assert "look for 'metadata_uploads.json'" in capsys.readouterr().err
    assert local(tmp_path / "dest2", "--include", "output/*.csv") == 0
    assert "look for" not in capsys.readouterr().err


def test_runtime_ids_win_in_pointer_only(workspace, tmp_path):
    env = {"AKOFLOW_RUN_ID": "real-run", "AKOFLOW_ACTIVITY_ID": "real-act"}
    assert local(tmp_path / "dest", "--include", "output/*.csv", "--set", "provenance.run_id=cfg-run",
                 "--set", "provenance.activity_id=cfg-act", env=env) == 0
    doc = read_pointer()
    assert (doc["run_id"], doc["activity_id"]) == ("real-run", "real-act")
    execution = load_manifest()["execution"]
    assert (execution["run_id"], execution["activity_id"]) == ("cfg-run", "cfg-act")
    assert local(tmp_path / "dest2", "--include", "output/*.csv", "--set", "provenance.run_id=cfg-run") == 0
    assert read_pointer()["run_id"] == "cfg-run"  # no runtime value: configured one


@pytest.mark.parametrize("driver", ["local", "s3", "gcs", "dataverse"])
def test_manifest_is_a_location_entry(workspace, tmp_path, driver, dv):
    if driver == "local":
        assert local(tmp_path / "dest", "--include", "output/*.csv") == 0
    elif driver == "s3":
        assert main(["--destination", "s3://lab-bucket/exp", "--include", "output/*.csv"], env={},
                    clients={"s3": FakeS3()}) == 0
    elif driver == "gcs":
        assert gcs_upload(FakeGCS(), "--include", "output/*.csv") == 0
    else:
        assert dv_upload(dv_config(dv)) == 0
    doc = read_pointer()
    entry = by_path(doc)["akoflow-upload-manifest.json"]
    stored = load_manifest()["manifest_object"]
    assert entry["role"] == "manifest" and entry["stored"] == "uploaded" and entry["verified"] == "checksum"
    assert entry["sha256"] == doc["manifest"]["sha256"] == stored["sha256"] and entry["size"] == stored["size"]
    assert entry["uri"] == doc["manifest"]["uri"] and entry["media_type"] == "application/json"
    assert entry["storage"]["driver"] == driver and entry["contains"] == []


# =========================================================================== AkôHub (fake hub, §6)
class FakeHub:
    """Just enough of the local AkôHub API (§6) for the uploader's client."""

    def __init__(self, token=None):
        self.token = token
        self.index: dict = {}          # sha256 -> {"sha256", "size", "locations": [...]}
        self.uploads: dict = {}
        self.requests: list = []
        self.fail: dict = {}           # path -> HTTP status to answer with
        self.lock = threading.Lock()
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, payload):
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/v1/health":
                    return self._send(200, {"status": "ok", "version": "0.1.0"})
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with hub.lock:
                    hub.requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
                if hub.token and self.headers.get("Authorization") != f"Bearer {hub.token}":
                    return self._send(401, {"error": "unauthorized"})
                if self.path in hub.fail:
                    return self._send(hub.fail[self.path], {"error": "injected"})
                if self.path == "/api/v1/data/lookup":
                    hashes = body.get("sha256")
                    if not isinstance(hashes, list) or not 1 <= len(hashes) <= 1000 or \
                            not all(isinstance(h, str) and HEX64.match(h) for h in hashes):
                        return self._send(400, {"error": "bad lookup"})
                    return self._send(200, {"found": {h: hub.index[h] for h in hashes if h in hub.index}})
                if self.path == "/api/v1/uploads":
                    try:
                        validate_record(body)
                        hub_rules.check_record(body)  # the real hub's rules (mirrored copy)
                    except (AssertionError, KeyError, TypeError, hub_rules.ValidationError) as exc:
                        return self._send(400, {"error": f"invalid record: {exc!r}"})
                    registered = 0
                    with hub.lock:
                        created = body["upload_id"] not in hub.uploads
                        hub.uploads[body["upload_id"]] = body
                        for f in body["files"]:
                            if f["stored"] not in ("uploaded", "already-present"):
                                continue
                            obj = hub.index.setdefault(f["sha256"], {"sha256": f["sha256"], "size": f["size"],
                                                                     "locations": []})
                            if any(loc["uri"] == f["uri"] for loc in obj["locations"]):
                                continue
                            obj["locations"].append({
                                "uri": f["uri"], "access_url": f["access_url"], "driver": f["storage"]["driver"],
                                "public": f["public"], "storage": f["storage"], "source": body["source"],
                                "upload_id": body["upload_id"], "run_key": body["run_key"],
                                "registered_at": body["created_at"]})
                            registered += 1
                    return self._send(201 if created else 200, {
                        "upload_id": body["upload_id"], "run_key": body["run_key"], "registered": registered,
                        "referenced": len(body["files"])})
                return self._send(404, {"error": "not found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def forget(self, sha256):
        """Drop one SHA-256 from the index (simulates content the hub has never seen)."""
        self.index.pop(sha256, None)

    def calls(self, path):
        return [r for r in self.requests if r["path"] == path]

    def seed(self, data: bytes, *locations):
        h = sha(data)
        self.index[h] = {"sha256": h, "size": len(data), "locations": list(locations)}
        return h


@pytest.fixture
def hub():
    server = FakeHub()
    yield server
    server.stop()


def dead_url():
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def with_hub(url, *extra):
    return ("--set", f"hub.url={url}", "--set", "provenance.workflow_id=wf-test", *extra)


CSV_ONLY = ("--include", "output/*.csv")


def test_hub_miss_uploads_and_registers_record(workspace, tmp_path, hub):
    assert local(tmp_path / "dest", *CSV_ONLY, "--set", "serialization.tables=csv-schema",
                 *with_hub(hub.url)) == 0
    lookups = hub.calls("/api/v1/data/lookup")
    # first the data (data/derived/archive), then the table schema with its final content;
    # never the manifest, the RO-Crate or BagIt tag files (they name the upload)
    assert len(lookups) == 2
    assert lookups[0]["body"] == {"sha256": [sha((workspace / "output/simulation.csv").read_bytes())]}
    assert lookups[1]["body"] == {"sha256": [sha((tmp_path / "dest" / "output" / "simulation.csv.resource.json")
                                                 .read_bytes())]}
    assert (tmp_path / "dest" / "output" / "simulation.csv").exists()
    doc = read_pointer()
    posts = hub.calls("/api/v1/uploads")
    assert len(posts) == 1
    record = json.loads((workspace / RECORDS / f"{doc['upload_id']}.json").read_text())
    assert posts[0]["body"] == record  # the POST body is exactly the upload record (§2)
    assert posts[0]["headers"]["Content-Type"] == "application/json"
    assert "Authorization" not in posts[0]["headers"]
    assert doc["hub"] == {"url": hub.url, "status": "registered", "reused": 0, "registered": 3, "error": None}
    assert {f["stored"] for f in doc["files"]} == {"uploaded"}


def test_hub_hit_transfers_nothing_and_points_to_known_copy(workspace, tmp_path, hub):
    first = tmp_path / "first"
    assert local(first, *CSV_ONLY, *with_hub(hub.url)) == 0
    first_doc = read_pointer()
    second = tmp_path / "second"
    assert local(second, *CSV_ONLY, *with_hub(hub.url)) == 0
    assert not (second / "output").exists()  # nothing transferred, only the manifest
    assert (second / "akoflow-upload-manifest.json").exists()
    doc = read_pointer()
    loc = by_path(doc)["output/simulation.csv"]
    old = by_path(first_doc)["output/simulation.csv"]
    assert loc["stored"] == "reused" and loc["verified"] == "none"
    assert loc["reused_from"] == {"via": "hub", "upload_id": first_doc["upload_id"], "run_key": first_doc["run_key"]}
    assert (loc["uri"], loc["access_url"], loc["public"], loc["storage"]) == \
        (old["uri"], old["access_url"], old["public"], old["storage"])
    assert doc["hub"]["status"] == "registered" and doc["hub"]["reused"] == 1
    manifest = load_manifest()
    obj = objects_by_path(manifest)["output/simulation.csv"]
    assert manifest["complete"] is True and obj["status"] == "reused_hub" and obj["uri"] == old["uri"]
    assert obj["reused_from"]["via"] == "hub"
    assert manifest["summary"]["bytes_transferred"] == 0
    # the stored manifest lists the reused object as satisfied, and verify does not report it missing
    assert main(["verify", "--manifest", "akoflow-upload-manifest.json"], env={}) == 0


def test_hub_lookup_skips_metadata_and_bagit(workspace, tmp_path, hub):
    hub.seed((workspace / "output/simulation.csv").read_bytes(),
             {"uri": "s3://b/k", "access_url": None, "driver": "s3", "public": None,
              "storage": {"driver": "s3", "bucket": "b", "key": "k", "endpoint": None, "region": None,
                          "version": None}, "upload_id": "u0", "run_key": "r0"})
    assert local(tmp_path / "dest", *CSV_ONLY, "--set", "provenance.bagit=true", *with_hub(hub.url)) == 0
    assert hub.calls("/api/v1/data/lookup") == []  # a bag needs its payload at the destination
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"


def _loc(driver, uri, upload_id):
    storage = {"s3": {"driver": "s3", "bucket": "b", "key": "k", "endpoint": None, "region": None, "version": None},
               "gcs": {"driver": "gcs", "bucket": "g", "key": "k", "generation": "7"},
               "local": {"driver": "local", "root": "/r", "key": "k"}}[driver]
    return {"uri": uri, "access_url": None, "driver": driver, "public": None if driver != "local" else False,
            "storage": storage, "source": {}, "upload_id": upload_id, "run_key": "r-old",
            "registered_at": "2026-12-01T00:00:00Z"}


@pytest.mark.parametrize("prefer,expected", [("same-driver", "s3://b/k"), ("any", "gs://g/k?generation=7")])
def test_hub_prefer(workspace, hub, prefer, expected):
    hub.seed((workspace / "output/simulation.csv").read_bytes(),
             _loc("gcs", "gs://g/k?generation=7", "u-gcs"), _loc("s3", "s3://b/k", "u-s3"))
    s3 = FakeS3()
    assert main(["--destination", "s3://lab-bucket/exp", *CSV_ONLY, *with_hub(hub.url),
                 "--set", f"hub.prefer={prefer}"], env={}, clients={"s3": s3}) == 0
    loc = by_path(read_pointer())["output/simulation.csv"]
    assert loc["uri"] == expected and loc["stored"] == "reused"
    assert "exp/output/simulation.csv" not in s3.objects


def test_hub_same_driver_falls_back_to_first(workspace, hub):
    hub.seed((workspace / "output/simulation.csv").read_bytes(), _loc("gcs", "gs://g/k?generation=7", "u-gcs"))
    assert main(["--destination", "s3://lab-bucket/exp", *CSV_ONLY, *with_hub(hub.url)], env={},
                clients={"s3": FakeS3()}) == 0
    assert by_path(read_pointer())["output/simulation.csv"]["uri"] == "gs://g/k?generation=7"


def test_hub_location_unusable_for_this_record_is_a_miss(workspace, hub):
    # a file: location may only appear in a local upload's record; a size mismatch is never trusted
    hub.seed((workspace / "output/simulation.csv").read_bytes(), _loc("local", "file:///r/k", "u-local"))
    s3 = FakeS3()
    assert main(["--destination", "s3://lab-bucket/exp", *CSV_ONLY, *with_hub(hub.url)], env={},
                clients={"s3": s3}) == 0
    assert by_path(read_pointer())["output/simulation.csv"]["stored"] == "uploaded"
    h = sha((workspace / "output/parameters.json").read_bytes())
    hub.index[h] = {"sha256": h, "size": 1, "locations": [_loc("s3", "s3://b/p", "u")]}
    assert main(["--destination", "s3://lab-bucket/exp2", "--include", "output/parameters.json",
                 *with_hub(hub.url)], env={}, clients={"s3": s3}) == 0
    assert by_path(read_pointer())["output/parameters.json"]["stored"] == "uploaded"


def test_hub_down_uploads_normally_with_warning(workspace, tmp_path, capsys):
    url = dead_url()
    assert local(tmp_path / "dest", *CSV_ONLY, *with_hub(url)) == 0
    err = capsys.readouterr().err
    assert "AkôHub lookup failed; uploading everything normally" in err
    assert "AkôHub registration failed" in err
    doc = read_pointer()
    assert by_path(doc)["output/simulation.csv"]["stored"] == "uploaded"
    assert doc["hub"]["status"] == "failed" and doc["hub"]["error"] and doc["hub"]["url"] == url


def test_hub_down_with_required_fails_before_transfer(workspace, tmp_path):
    assert local(tmp_path / "dest", *CSV_ONLY, *with_hub(dead_url(), "--set", "hub.required=true")) == 1
    assert not (tmp_path / "dest").exists() and not (workspace / POINTER).exists()
    assert not (workspace / RECORDS).exists()


def test_register_failure(workspace, tmp_path, hub):
    hub.fail["/api/v1/uploads"] = 500
    assert local(tmp_path / "d1", *CSV_ONLY, *with_hub(hub.url)) == 0
    assert len(hub.calls("/api/v1/uploads")) == 3  # retried on 5xx
    doc = read_pointer()
    assert doc["hub"]["status"] == "failed" and "500" in doc["hub"]["error"]
    hub.fail["/api/v1/uploads"] = 400  # not retried
    assert local(tmp_path / "d2", *CSV_ONLY, *with_hub(hub.url, "--set", "hub.required=true")) == 1
    assert len(hub.calls("/api/v1/uploads")) == 4
    doc = read_pointer()  # the files are still written, with the failure recorded
    assert doc["hub"]["status"] == "failed"
    assert load_manifest()["hub"]["status"] == "failed"


def test_hub_register_false_and_reuse_false(workspace, tmp_path, hub):
    assert local(tmp_path / "d", *CSV_ONLY, *with_hub(hub.url, "--set", "hub.register=false",
                                                      "--set", "hub.reuse=false")) == 0
    assert hub.requests == []
    assert read_pointer()["hub"]["status"] == "disabled"


def test_token_from_env_only(workspace, tmp_path):
    hub = FakeHub(token="hub-s3cret")
    try:
        assert local(tmp_path / "d1", *CSV_ONLY, *with_hub(hub.url), env={"AKOHUB_TOKEN": "hub-s3cret"}) == 0
        assert {r["headers"]["Authorization"] for r in hub.requests} == {"Bearer hub-s3cret"}
        assert read_pointer()["hub"]["status"] == "registered"
        assert local(tmp_path / "d2", *CSV_ONLY, *with_hub(hub.url, "--set", "hub.token_env=MY_HUB"),
                     env={"MY_HUB": "hub-s3cret"}) == 0
        assert read_pointer()["hub"]["status"] == "registered"
        for path in [workspace / POINTER, workspace / "akoflow-upload-manifest.json",
                     *(workspace / RECORDS).iterdir()]:
            assert "hub-s3cret" not in path.read_text()
        assert local(tmp_path / "d3", *CSV_ONLY, *with_hub(hub.url)) == 0  # no token: 401 -> warning
        assert read_pointer()["hub"]["status"] == "failed"
    finally:
        hub.stop()
    # configuration never carries the token
    assert local(tmp_path / "d4", *CSV_ONLY, "--set", "hub.token=abc") == 2
    assert local(tmp_path / "d4", *CSV_ONLY, "--set", "hub.token_env=abc-def") == 2
    assert local(tmp_path / "d4", *CSV_ONLY, "--set", "hub.url=http://u:p@127.0.0.1:1") == 2
    assert local(tmp_path / "d4", *CSV_ONLY, "--set", "hub.prefer=cheapest") == 2


def test_dry_run_looks_up_but_registers_and_writes_nothing(workspace, tmp_path, hub):
    hub.seed((workspace / "output/simulation.csv").read_bytes(), _loc("s3", "s3://b/k", "u-s3"))
    assert local(tmp_path / "dest", "--include", "output/**", *with_hub(hub.url), "--dry-run") == 0
    assert len(hub.calls("/api/v1/data/lookup")) == 1 and hub.calls("/api/v1/uploads") == []
    assert not (workspace / POINTER).exists() and not (workspace / RECORDS).exists()
    plan = load_manifest("akoflow-upload-manifest.plan.json")
    assert plan["summary"]["hub_would_reuse"] == 1
    assert objects_by_path(plan)["output/simulation.csv"]["reused_from"]["via"] == "hub"
    assert plan["hub"]["status"] == "lookup-only"


# =========================================================================== checkpoints along the DAG
def test_checkpoint_chain_shares_run_key(workspace, tmp_path):
    assert local(tmp_path / "c1", *CSV_ONLY) == 0
    first = read_pointer()
    assert first["run_id"] is None and re.fullmatch(r"run-[0-9a-f]{12}", first["run_key"])
    assert first["earlier_uploads"] == []
    assert local(tmp_path / "c2", "--include", "output/*.json") == 0
    second = read_pointer()
    first_record = json.loads((workspace / RECORDS / f"{first['upload_id']}.json").read_text())
    assert second["earlier_uploads"] == [{k: v for k, v in first_record.items() if k != "schema"}]
    assert second["run_key"] == first["run_key"]
    assert sorted(p.name for p in (workspace / RECORDS).iterdir()) == \
        sorted([f"{first['upload_id']}.json", f"{second['upload_id']}.json"])


def test_run_key_is_run_id_when_set(workspace, tmp_path):
    assert local(tmp_path / "c1", *CSV_ONLY) == 0
    assert local(tmp_path / "c2", *CSV_ONLY, env={"AKOFLOW_RUN_ID": "run-real", "AKOFLOW_ACTIVITY_NAME": "ckpt"}) == 0
    doc = read_pointer()
    assert doc["run_key"] == "run-real" and doc["run_id"] == "run-real" and doc["activity_name"] == "ckpt"
    assert local(tmp_path / "c3", *CSV_ONLY, "--set", "provenance.activity_name=configured") == 0
    assert read_pointer()["activity_name"] == "configured"


def test_fan_in_lists_both_branches_and_skips_invalid(workspace, tmp_path, capsys):
    assert local(tmp_path / "a", *CSV_ONLY) == 0
    a = json.loads((workspace / RECORDS / f"{read_pointer()['upload_id']}.json").read_text())
    b = dict(a, upload_id="20261219T000000Z-bbbbbbbb", run_key="run-bbbbbbbbbbbb", created_at="2000-01-01T00:00:00Z")
    (workspace / RECORDS / f"{b['upload_id']}.json").write_text(json.dumps(b))
    (workspace / RECORDS / "broken.json").write_text("{not json")
    (workspace / RECORDS / "other.json").write_text(json.dumps({"schema": "something/else"}))
    assert local(tmp_path / "c", *CSV_ONLY) == 0
    doc = read_pointer()
    assert [r["upload_id"] for r in doc["earlier_uploads"]] == [b["upload_id"], a["upload_id"]]  # oldest first
    assert doc["run_key"] == b["run_key"]  # the oldest record's key
    err = capsys.readouterr().err
    assert "skipping unreadable upload record .akoflow-uploads/broken.json" in err
    assert "skipping invalid upload record .akoflow-uploads/other.json" in err


def test_records_never_selected(workspace, tmp_path):
    assert local(tmp_path / "a", *CSV_ONLY) == 0
    (workspace / "output" / RECORDS).mkdir()
    (workspace / "output" / RECORDS / "x.json").write_text("{}")
    (workspace / "output" / POINTER).write_text("{}")
    assert local(tmp_path / "b") == 0  # everything not excluded
    paths = {o["path"] for o in load_manifest()["objects"]}
    assert not any(RECORDS in p or p.endswith(POINTER) for p in paths)
    assert local(tmp_path / "c", "--include", f"{RECORDS}/**") == 3


@pytest.mark.parametrize("driver", ["local", "s3", "gcs", "dataverse"])
def test_every_driver_registers_a_valid_record(workspace, tmp_path, driver, dv, hub):
    hub_args = with_hub(hub.url)
    if driver == "local":
        assert local(tmp_path / "dest", *CSV_ONLY, *hub_args) == 0
    elif driver == "s3":
        assert main(["--destination", "s3://lab-bucket/exp", *CSV_ONLY, *hub_args],
                    env={"AWS_ENDPOINT_URL": "http://minio:9000", "AWS_REGION": "us-east-1"},
                    clients={"s3": FakeS3()}) == 0
    elif driver == "gcs":
        assert gcs_upload(FakeGCS(), *CSV_ONLY, *hub_args) == 0
    else:
        cfg = dv_config(dv, publish=True)
        cfg["hub"] = {"url": hub.url}
        cfg["provenance"] = {"workflow_id": "earthquake-dataverse"}
        assert dv_upload(cfg) == 0
    doc = read_pointer()
    assert doc["hub"]["status"] == "registered", doc["hub"]  # the fake hub validated the record (§4 rules)
    assert doc["source"]["driver"] == driver
    if driver == "s3":
        assert doc["source"] == {"driver": "s3", "bucket": "lab-bucket", "endpoint": "http://minio:9000",
                                 "region": "us-east-1", "prefix": "exp", "layout": "path"}
    if driver == "dataverse":
        assert doc["source"]["dataset_state"] == "released" and doc["source"]["prefix"] == ""
    if driver == "gcs":
        assert doc["source"]["endpoint"] is None


# ---------------------------------------------------------------- schema descriptions are deduplicated too

def test_repeated_runs_reuse_identical_table_schema(workspace, tmp_path, hub):
    # run 1 uploads the table, so its schema points to it by relative path; from run 2 on the table is
    # reused and the schema points to run 1's copy by URL: run 2 stores that schema once, run 3 reuses it
    schema = ("--set", "serialization.tables=csv-schema", "--set", "provenance.ro_crate=true")
    assert local(tmp_path / "first", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    assert local(tmp_path / "second", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    assert by_path(read_pointer())["output/simulation.csv.resource.json"]["stored"] == "uploaded"
    assert local(tmp_path / "third", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    second = tmp_path / "third"
    # neither the table nor its schema is stored again; only the run's own description files are
    assert not (second / "output").exists()
    assert sorted(p.name for p in second.iterdir()) == ["akoflow-upload-manifest.json", "ro-crate-metadata.json"]
    files = by_path(read_pointer())
    side = files["output/simulation.csv.resource.json"]
    assert side["stored"] == "reused" and side["reused_from"]["via"] == "hub" and side["role"] == "metadata"
    assert side["uri"].startswith("file://") and "/second/" in side["uri"]
    assert files["ro-crate-metadata.json"]["stored"] == "uploaded"
    assert files["akoflow-upload-manifest.json"]["stored"] == "uploaded"
    # the crate stored with the second run points to the known copy of the schema
    crate = json.loads((second / "ro-crate-metadata.json").read_text())
    ids = {e["@id"] for e in crate["@graph"]}
    assert any(i.startswith("file://") and i.endswith("/second/output/simulation.csv.resource.json") for i in ids)
    assert "output/simulation.csv.resource.json" not in ids
    # the hub was never asked about run-specific files
    asked = {h for call in hub.calls("/api/v1/data/lookup") for h in call["body"]["sha256"]}
    assert sha((second / "ro-crate-metadata.json").read_bytes()) not in asked
    assert sha((second / "akoflow-upload-manifest.json").read_bytes()) not in asked


def test_changed_table_gets_a_new_schema(workspace, tmp_path, hub):
    schema = ("--set", "serialization.tables=csv-schema")
    assert local(tmp_path / "first", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    csv = workspace / "output" / "simulation.csv"
    csv.write_text(csv.read_text() + "99,1.5\n")
    assert local(tmp_path / "second", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    files = by_path(read_pointer())
    assert files["output/simulation.csv"]["stored"] == "uploaded"
    assert files["output/simulation.csv.resource.json"]["stored"] == "uploaded"
    assert (tmp_path / "second" / "output" / "simulation.csv.resource.json").exists()


def test_schema_reused_alone_when_only_the_schema_is_known(workspace, tmp_path, hub):
    # the table is new to the hub but its schema bytes are not: e.g. the table was renamed back
    schema = ("--set", "serialization.tables=csv-schema")
    assert local(tmp_path / "first", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    first_schema = sha((tmp_path / "first" / "output" / "simulation.csv.resource.json").read_bytes())
    hub.forget(sha((workspace / "output" / "simulation.csv").read_bytes()))
    assert local(tmp_path / "second", *CSV_ONLY, *schema, *with_hub(hub.url)) == 0
    files = by_path(read_pointer())
    assert files["output/simulation.csv"]["stored"] == "uploaded"
    assert files["output/simulation.csv.resource.json"]["stored"] == "reused"
    assert files["output/simulation.csv.resource.json"]["sha256"] == first_schema


def test_bagit_still_disables_all_hub_reuse(workspace, tmp_path, hub):
    bag = ("--set", "serialization.tables=csv-schema", "--set", "provenance.bagit=true")
    assert local(tmp_path / "first", *CSV_ONLY, *bag, *with_hub(hub.url)) == 0
    assert local(tmp_path / "second", *CSV_ONLY, *bag, *with_hub(hub.url)) == 0
    assert {f["stored"] for f in read_pointer()["files"]} == {"uploaded"}
    assert not hub.calls("/api/v1/data/lookup")
