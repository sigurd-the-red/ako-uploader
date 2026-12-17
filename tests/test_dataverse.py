"""Dataverse backend over real HTTP against tests/mock_dataverse.py (reused from
akoflow-driver-dataverse-uploader; written from the Dataverse Native API guide)."""
import json

import pytest

from akoflow_upload.cli import main
from conftest import load_manifest, objects_by_path
from mock_dataverse import API_TOKEN, MockDataverse


@pytest.fixture
def dv():
    server = MockDataverse()
    server.url = server.start()
    yield server
    server.stop()


def config(dv, **dest):
    destination = {"driver": "dataverse", "base_url": dv.url,
                   "create_dataset": {"dataverse": "parent", "title": "Simulation outputs",
                                      "authors": [{"name": "Doe, Jane", "affiliation": "UFF"}],
                                      "contacts": [{"name": "Jane", "email": "jane@uff.br"}],
                                      "description": "Outputs of the AkôFlow workflow"}}
    destination.update(dest)
    return {"destination": destination, "selection": {"include": ["output/**"], "exclude": ["temporary"]},
            "transfer": {"timeout_seconds": 5}}


def upload(cfg, env=None, *extra):
    merged = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg),
              "AKOFLOW_RUN_ID": "run-42"}
    merged.update(env or {})
    return main(list(extra), env=merged)


def test_create_dataset_and_upload_with_folders(workspace, dv):
    assert upload(config(dv)) == 0
    doc = load_manifest()
    pid = doc["destination"]["dataset_pid"]
    ds = dv.datasets[pid]
    stored = {(f.get("directoryLabel"), f["label"]) for f in ds["files"]}
    assert {("output", "simulation.csv"), ("output/graphs", "a.png"), ("output", "parameters.json"),
            (None, "akoflow-upload-manifest.json")} <= stored
    sent = next(f for f in ds["files"] if f["label"] == "simulation.csv")["_sent_json"]
    assert sent["tabIngest"] == "false"  # bytes preserved: no tabular ingest
    title = next(f for f in ds["meta"]["datasetVersion"]["metadataBlocks"]["citation"]["fields"]
                 if f["typeName"] == "title")["value"]
    assert title == "Simulation outputs (run run-42)"
    for obj in doc["objects"]:
        assert obj["status"] == "uploaded" and obj["verification"]["method"] == "md5"
    assert doc["backend_result"]["state"] == "DRAFT" and not ds["published"]
    assert API_TOKEN not in (workspace / "akoflow-upload-manifest.json").read_text()


def test_sha256_fixity_installations(workspace, dv):
    dv.checksum_type = "SHA-256"
    assert upload(config(dv)) == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["verification"]["method"] == "sha256"


def test_wrong_checksum_fails_and_is_not_published(workspace, dv):
    dv.corrupt_checksum = True
    assert upload(config(dv, publish=True)) == 1
    doc = load_manifest()
    assert doc["complete"] is False and doc["backend_result"]["state"] == "DRAFT"
    assert not any(ds["published"] for ds in dv.datasets.values())


def test_publish_only_when_complete(workspace, dv):
    assert upload(config(dv, publish=True)) == 0
    doc = load_manifest()
    assert doc["backend_result"]["state"] == "RELEASED"
    assert dv.datasets[doc["destination"]["dataset_pid"]]["published"]


def test_retry_reuses_dataset_and_skips_identical(workspace, dv):
    dv.inject("POST", r"/add$", status=503, count=20)  # every upload fails for this attempt
    assert upload(config(dv), None, "--set", "transfer.retries=2") == 1
    first_pid = load_manifest()["destination"]["dataset_pid"]
    dv.faults.clear()
    assert upload(config(dv)) == 0  # AkôFlow retries the activity
    doc = load_manifest()
    assert doc["destination"]["dataset_pid"] == first_pid and len(dv.datasets) == 1
    assert upload(config(dv)) == 0  # and again: everything is already there
    statuses = {o["status"] for o in load_manifest()["objects"]}
    assert statuses == {"skipped_identical"}


def test_dropped_connection_after_server_stored_file_creates_no_duplicate(workspace, dv):
    pid_cfg = config(dv)
    dv.inject("POST", r"/add$", drop_after=True, count=1)
    assert upload(pid_cfg) == 0
    ds = next(iter(dv.datasets.values()))
    labels = [(f.get("directoryLabel"), f["label"]) for f in ds["files"]]
    assert len(labels) == len(set(labels))
    assert not any(label.endswith("-1.csv") or label.endswith("-1.json") for _, label in labels)


def test_identical_content_is_deduplicated_not_failed(workspace, dv):
    (workspace / "output" / "copy_of_parameters.json").write_bytes(
        (workspace / "output" / "parameters.json").read_bytes())
    assert upload(config(dv)) == 0
    objs = objects_by_path(load_manifest())
    statuses = {objs["output/parameters.json"]["status"], objs["output/copy_of_parameters.json"]["status"]}
    assert statuses == {"uploaded", "deduplicated"}


def test_existing_dataset_pid(workspace, dv):
    upload(config(dv))
    pid = load_manifest()["destination"]["dataset_pid"]
    (workspace / "output" / "extra.txt").write_text("new result")
    cfg = config(dv, dataset_pid=pid)
    del cfg["destination"]["create_dataset"]
    assert upload(cfg) == 0
    objs = objects_by_path(load_manifest())
    assert objs["output/extra.txt"]["status"] == "uploaded"
    assert objs["output/simulation.csv"]["status"] == "skipped_identical"
    # the first manifest stays; this upload's manifest gets its own name
    assert load_manifest()["manifest_object"]["key"].startswith("akoflow-upload-manifest.")


def test_missing_token_and_unknown_dataset(workspace, dv):
    cfg = config(dv)
    assert main([], env={"AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)}) == 2
    cfg = config(dv, dataset_pid="doi:10.5072/FK2/NOPE")
    del cfg["destination"]["create_dataset"]
    assert upload(cfg) == 2


def test_overwrite_not_supported(workspace, dv):
    assert upload(config(dv), None, "--if-exists", "overwrite") == 2


def test_dry_run_contacts_nothing(workspace, dv):
    assert upload(config(dv), None, "--dry-run") == 0
    assert dv.requests == [] and dv.datasets == {}


def test_dry_run_needs_no_token(workspace, dv):
    assert main(["--dry-run"], env={"AKOFLOW_UPLOAD_CONFIG": json.dumps(config(dv))}) == 0
    assert dv.requests == []
