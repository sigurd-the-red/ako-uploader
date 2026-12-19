"""akoflow-data-locations.json (contract akoflow.data-locations/v1): pointers left in the
workspace for the AkôFlow core / AkôHub, for every driver, plus Dataverse reuse of
identical released files (mock only)."""
import json
import os
import re
import urllib.parse
from pathlib import Path

import pytest

from akoflow_upload import locations as dl
from akoflow_upload.cli import main
from conftest import load_manifest, objects_by_path
from fakes import FakeGCS, FakeS3, gcs_exceptions
from mock_dataverse import API_TOKEN, MockDataverse

POINTER = "akoflow-data-locations.json"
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
    assert len(path.encode()) <= 1024, where


def validate_pointer(doc: dict, raw: bytes) -> None:
    """The contract's field rules (both sides enforce them)."""
    assert len(raw) <= 8 * 1024 * 1024
    raw.decode("utf-8")
    assert doc["schema"] == "akoflow.data-locations/v1"
    driver = doc["driver"]
    assert driver in STORAGE_KEYS
    assert isinstance(doc["upload_id"], str) and doc["upload_id"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", doc["created_at"])
    for key in ("workflow_id", "run_id", "activity_id"):
        assert doc[key] is None or isinstance(doc[key], str)
    assert HEX64.match(doc["manifest"]["sha256"])
    _check_uri(doc["manifest"]["uri"], driver, "manifest.uri")
    assert isinstance(doc["locations"], list) and len(doc["locations"]) <= 20000
    for i, loc in enumerate(doc["locations"]):
        where = f"locations[{i}]"
        _check_path(loc["path"], where)
        assert HEX64.match(loc["sha256"]), where
        assert isinstance(loc["size"], int) and not isinstance(loc["size"], bool) and loc["size"] >= 0, where
        assert loc["role"] in ROLES, where
        _check_uri(loc["uri"], driver, where + ".uri")
        if loc.get("access_url") is not None:
            assert loc["access_url"].split(":", 1)[0] in ("https", "http"), where
            _check_query(loc["access_url"], where + ".access_url")
        assert loc["public"] in (True, False, None), where
        if driver == "local":
            assert loc["public"] is False
        assert loc["stored"] in STORED, where
        assert loc["verified"] in VERIFIED, where
        storage = loc["storage"]
        assert storage["driver"] == driver and STORAGE_KEYS[driver] <= set(storage), where
        assert not any(re.search(r"secret|password|token|credential", k, re.I) for k in storage), where
        assert isinstance(loc["contains"], list)
        if loc["role"] != "archive":
            assert loc["contains"] == [], where
        for member in loc["contains"]:
            _check_path(member["path"], where + ".contains")
            assert HEX64.match(member["sha256"]) and isinstance(member["size"], int)


def read_pointer(ws: Path = None) -> dict:
    path = (ws or Path.cwd()) / POINTER
    raw = path.read_bytes()
    doc = json.loads(raw)
    validate_pointer(doc, raw)
    return doc


def by_path(doc: dict) -> dict:
    return {loc["path"]: loc for loc in doc["locations"]}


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
    assert doc["upload_id"] == manifest["upload_id"] and doc["driver"] == "local"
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
    assert doc["manifest"] == {"uri": "file://" + str(stored_manifest), "sha256": sha(stored_manifest.read_bytes())}
    # the manifest's object URIs are the same pointers
    for path, obj in objects_by_path(manifest).items():
        assert obj["uri"] == locs[path]["uri"]
    assert manifest["data_locations"]["written"] is True and manifest["data_locations"]["entries"] == 5
    assert manifest["data_locations"]["sha256"] == sha((workspace / POINTER).read_bytes())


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
    assert {loc["stored"] for loc in again["locations"] if loc["role"] != "manifest"} == {"already-present"}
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
    stale = b'{"schema": "akoflow.data-locations/v1", "stale": true}\n'
    (workspace / POINTER).write_bytes(stale)
    before = (workspace / POINTER).stat().st_mtime_ns
    assert local(tmp_path / "dest", "--include", "output/**", "--dry-run") == 0
    assert (workspace / POINTER).read_bytes() == stale and (workspace / POINTER).stat().st_mtime_ns == before
    plan = load_manifest("akoflow-upload-manifest.plan.json")
    assert plan["data_locations"] == {"file": POINTER, "written": False, "reason": "dry run"}
    assert POINTER not in {o["path"] for o in plan["objects"]}


def test_not_written_on_failure(workspace, tmp_path):
    dest = tmp_path / "dest"
    assert local(dest, "--include", "output/*.csv") == 0
    os.unlink(workspace / POINTER)
    (workspace / "output/simulation.csv").write_text("changed\n")
    assert local(dest, "--include", "output/*.csv") == 1  # conflict
    assert not (workspace / POINTER).exists()
    assert load_manifest()["data_locations"]["reason"] == "upload incomplete"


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
    assert "if_exists: skip" in load_manifest()["data_locations"]["reason"]


def test_not_written_when_manifest_not_stored(workspace, tmp_path):
    assert local(tmp_path / "dest", "--include", "output/*.csv", "--set", "provenance.upload_manifest=false") == 0
    assert not (workspace / POINTER).exists()


def test_disabled_and_custom_name(workspace, tmp_path):
    assert local(tmp_path / "d1", "--include", "output/*.csv", "--set", "provenance.locations_file=null") == 0
    assert not (workspace / POINTER).exists()
    assert local(tmp_path / "d2", "--include", "output/*.csv", "--set", "provenance.locations_file=false") == 0
    assert not (workspace / POINTER).exists()
    (workspace / "pointers.json").write_text("{}")  # stale custom-named file must not be selected
    assert local(tmp_path / "d3", "--set", "provenance.locations_file=pointers.json") == 0
    doc = json.loads((workspace / "pointers.json").read_text())
    validate_pointer(doc, (workspace / "pointers.json").read_bytes())
    assert "pointers.json" not in by_path(doc) and not (tmp_path / "d3" / "pointers.json").exists()
    for bad in ("sub/x.json", "x.txt", "akoflow-upload-manifest.json"):
        assert local(tmp_path / "d4", "--set", f"provenance.locations_file={bad}") == 2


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
    assert doc["complete"] is True and doc["data_locations"]["written"] is False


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
    assert {p["stored"] for p in pair} == {"uploaded", "reused"}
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
                 "provenance.locations_file=pointers.json") == 0
    assert "only ingests 'akoflow-data-locations.json'" in capsys.readouterr().err
    assert local(tmp_path / "dest2", "--include", "output/*.csv") == 0
    assert "only ingests" not in capsys.readouterr().err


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
