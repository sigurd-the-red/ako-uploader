"""Regression tests for the alpha review (hub token, hub-valid records, run-view size,
self-describing destinations with hub reuse, stale upload records)."""
import json
import os
import zipfile
from pathlib import Path

import pytest

from akoflow_upload import hub as hub_module
from akoflow_upload import records as rec
from akoflow_upload.cli import main
from akoflow_upload.hub import HubClient, HubError
from conftest import load_manifest, objects_by_path
from fakes import FakeS3
from test_metadata_uploads import (CSV_ONLY, POINTER, RECORDS, FakeHub, _loc, by_path, local, read_pointer,
                                   sha, with_hub)

HUB_VALIDATE = Path(os.environ.get("AKOHUB_LOCAL_DIR", Path(__file__).resolve().parents[2] / "akohub-local")) \
    / "akohub_local" / "validate.py"  # sibling checkout, as shipped in the delivery zip


@pytest.fixture
def hub():
    server = FakeHub()
    yield server
    server.stop()


# --------------------------------------------------------------------------- 1. token hygiene
def test_token_with_trailing_newline_is_stripped(workspace, tmp_path):
    server = FakeHub(token="hub-s3cret")
    try:
        assert local(tmp_path / "d", *CSV_ONLY, *with_hub(server.url), env={"AKOHUB_TOKEN": "hub-s3cret\n"}) == 0
        assert {r["headers"]["Authorization"] for r in server.requests} == {"Bearer hub-s3cret"}
        assert read_pointer()["hub"]["status"] == "registered"
    finally:
        server.stop()


def test_token_with_inner_control_characters_is_refused_without_echo(workspace, tmp_path, capsys):
    assert local(tmp_path / "d", *CSV_ONLY, *with_hub("http://127.0.0.1:9"),
                 env={"AKOHUB_TOKEN": "hub-s3\ncret"}) == 2
    out = capsys.readouterr()
    assert "control characters" in out.err and "AKOHUB_TOKEN" in out.err
    assert "cret" not in out.err + out.out


def test_request_value_errors_become_hub_errors_without_header_values(monkeypatch):
    def broken(request, timeout):
        raise ValueError("Invalid header value b'Bearer hub-s3cret\\n'")

    monkeypatch.setattr(hub_module.urllib.request, "urlopen", broken)
    client = HubClient("http://127.0.0.1:9", token="hub-s3cret")
    with pytest.raises(HubError) as info:
        client.lookup(["0" * 64])
    assert "s3cret" not in str(info.value) and "Bearer" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_request_value_error_is_a_warning_not_a_crash(workspace, tmp_path, monkeypatch, hub, capsys):
    def broken(request, timeout):
        raise ValueError("Invalid header value b'Bearer hub-s3cret'")

    monkeypatch.setattr(hub_module.urllib.request, "urlopen", broken)
    assert local(tmp_path / "d", *CSV_ONLY, *with_hub(hub.url), env={"AKOHUB_TOKEN": "hub-s3cret"}) == 0
    assert read_pointer()["hub"]["status"] == "failed"
    assert "s3cret" not in capsys.readouterr().err


# --------------------------------------------------------------------------- 2. records the hub accepts
def test_unicode_whitespace_in_names_is_percent_encoded_and_registered(workspace, hub):
    name = "a\u00a0b\u2009c\u200bd.csv"
    (workspace / "output" / name).write_text("x\n1\n")
    s3 = FakeS3()
    assert main(["--destination", "s3://lab-bucket/exp", "--include", f"output/{name}", *with_hub(hub.url)],
                env={}, clients={"s3": s3}) == 0
    doc = read_pointer()
    assert doc["hub"]["status"] == "registered", doc["hub"]
    loc = by_path(doc)[f"output/{name}"]  # the path keeps the real name (the hub accepts it)
    assert "%C2%A0" in loc["uri"] and "%E2%80%89" in loc["uri"] and "%E2%80%8B" in loc["uri"]
    posted = hub.calls("/api/v1/uploads")[0]["body"]
    assert f"output/{name}" in {f["path"] for f in posted["files"]}


def test_entry_the_hub_would_reject_is_dropped_from_the_post_only(workspace, tmp_path, hub, capsys):
    bad = "output/tab\there.csv"
    (workspace / bad).write_text("x\n2\n")
    assert local(tmp_path / "d", "--include", "output/*.csv", *with_hub(hub.url)) == 0
    assert (tmp_path / "d" / bad).exists()  # still uploaded
    doc = read_pointer()
    assert bad in by_path(doc)  # still in the local record
    assert doc["hub"]["status"] == "registered"
    posted = hub.calls("/api/v1/uploads")[0]["body"]
    assert bad not in {f["path"] for f in posted["files"]}
    assert "output/simulation.csv" in {f["path"] for f in posted["files"]}
    assert "not registered with AkôHub" in capsys.readouterr().err


def test_record_level_problem_is_not_posted(workspace, tmp_path, hub):
    assert local(tmp_path / "d", *CSV_ONLY, *with_hub(hub.url), env={"AKOFLOW_RUN_ID": "bad/run id"}) == 0
    assert hub.calls("/api/v1/uploads") == []
    doc = read_pointer()
    assert doc["hub"]["status"] == "failed" and "run_key" in doc["hub"]["error"]


class _StubBackend:
    def location(self, key, remote):
        return {"uri": f"s3://b/{key}", "access_url": None, "public": None,
                "storage": {"driver": "s3", "bucket": "b", "key": key, "endpoint": None, "region": None,
                            "version": None}}


def test_contains_is_capped(tmp_path):
    from akoflow_upload.integrity import LocalDigests
    from akoflow_upload.selection import FileIdentity
    from akoflow_upload.transfer import Item

    f = tmp_path / "x"
    f.write_bytes(b"x")
    ident = FileIdentity.of(str(f))
    digests = LocalDigests(str(f), 1, "a" * 64)
    members = [{"path": f"m/{i}", "sha256": "b" * 64, "size": 1, "role": "original"} for i in range(10_001)]
    archive = Item("data.zip", str(f), "archive", digests, ident, "zip", "application/zip", key="data.zip",
                   status="uploaded", members=members)
    manifest = Item("m.json", str(f), "manifest", digests, ident, "json", "application/json", key="m.json",
                    status="uploaded")
    warnings = []
    files = rec.build_files([archive], _StubBackend(), manifest_item=manifest, manifest_name="m.json",
                            path_prefix="", driver="s3", warn=warnings.append)
    assert len(files[0]["contains"]) == 10_000 and "10001 archive members" in warnings[0]
    from akoflow_upload.hub_validate import check_record

    record = rec.build_record(workflow_id="wf", run_id=None, run_key="run-1", upload_id="u1", activity_id=None,
                              activity_name=None, source={"driver": "s3", "bucket": "b", "endpoint": None,
                                                          "region": None, "prefix": "", "layout": "path"},
                              manifest={"uri": "s3://b/m.json", "sha256": "a" * 64, "size": 1}, files=files)
    check_record(record)


@pytest.mark.parametrize("args,env", [((), {}), (("--set", "provenance.workflow_id=wf/1"), {}),
                                      ((), {"AKOFLOW_WORKFLOW_ID": "-starts-with-dash"})])
def test_hub_requires_a_valid_workflow_id(workspace, tmp_path, args, env, capsys):
    hub_args = ("--set", "hub.url=http://127.0.0.1:9")
    assert local(tmp_path / "d", *CSV_ONLY, *hub_args, *args, env=env) == 2
    assert main(["validate", "--destination", str(tmp_path / "d"), *hub_args, *args], env=env) == 2
    assert "workflow id" in capsys.readouterr().err
    assert not (tmp_path / "d").exists()


def test_workflow_id_from_env_is_enough(workspace, tmp_path, hub):
    assert local(tmp_path / "d", *CSV_ONLY, "--set", f"hub.url={hub.url}", env={"AKOFLOW_WORKFLOW_ID": "wf-env"}) == 0
    assert read_pointer()["workflow_id"] == "wf-env" and read_pointer()["hub"]["status"] == "registered"


@pytest.mark.skipif(not HUB_VALIDATE.exists(), reason="akohub-local checkout not present")
def test_validator_mirrors_the_hub_exactly():
    ours = Path(__file__).resolve().parent.parent / "akoflow_upload" / "hub_validate.py"
    body = ours.read_text().split("from __future__ import annotations", 1)[1]
    body = body.split("# --------------------------------------------------------------------------- uploader side")[0]
    hub_body = HUB_VALIDATE.read_text().split("from __future__ import annotations", 1)[1]
    assert body.rstrip() == hub_body.rstrip()


# --------------------------------------------------------------------------- 3. run view size
def test_limits():
    assert rec.MAX_BYTES == 8 * 1024 * 1024 and rec.MAX_VIEW_BYTES == 64 * 1024 * 1024


def test_large_run_view_falls_back_to_references(workspace, tmp_path, monkeypatch, capsys):
    assert local(tmp_path / "a", *CSV_ONLY) == 0
    first = read_pointer()
    size = len((workspace / POINTER).read_bytes())
    monkeypatch.setattr(rec, "MAX_VIEW_BYTES", size + 1500)  # fits one record, not two
    assert local(tmp_path / "b", *CSV_ONLY) == 0
    view = json.loads((workspace / POINTER).read_text())
    assert view["earlier_uploads"] == [{"upload_id": first["upload_id"], "activity_name": None,
                                        "created_at": first["created_at"], "file_count": len(first["files"]),
                                        "record": f"{RECORDS}/{first['upload_id']}.json"}]
    assert view["run_key"] == first["run_key"] and view["hub"]["status"] == "disabled"
    assert "earlier uploads are listed as references" in capsys.readouterr().err


# --------------------------------------------------------------------------- 4. self-describing destination with hub reuse
def test_reused_files_are_described_by_absolute_urls(workspace, tmp_path, hub):
    url = "https://lab.s3.us-east-1.amazonaws.com/old/simulation.csv"
    location = dict(_loc("s3", "s3://lab/old/simulation.csv", "u-old"), access_url=url)
    hub.seed((workspace / "output/simulation.csv").read_bytes(), location)
    dest = tmp_path / "dest"
    assert local(dest, *CSV_ONLY, "--set", "serialization.tables=csv-schema", "--set", "provenance.ro_crate=true",
                 *with_hub(hub.url)) == 0
    assert not (dest / "output" / "simulation.csv").exists()
    resource = json.loads((dest / "output" / "simulation.csv.resource.json").read_text())
    assert resource["path"] == url and resource["hash"] == "sha256:" + sha((workspace / "output/simulation.csv").read_bytes())
    crate = json.loads((dest / "ro-crate-metadata.json").read_text())
    entity = next(e for e in crate["@graph"] if e.get("@id") == url)
    assert entity["@type"] == "File" and entity["sha256"] == resource["hash"][7:]
    assert entity["contentSize"] == str((workspace / "output/simulation.csv").stat().st_size)
    root = next(e for e in crate["@graph"] if e["@id"] == "./")
    assert {"@id": url} in root["hasPart"]
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["key"] is None and obj["external"] is True and obj["uri"] == "s3://lab/old/simulation.csv"
    stored = json.loads((dest / "akoflow-upload-manifest.json").read_text())
    assert objects_by_path(stored)["output/simulation.csv"]["external"] is True
    side = by_path(read_pointer())["output/simulation.csv.resource.json"]
    assert side["stored"] == "uploaded" and side["sha256"] == sha((dest / "output/simulation.csv.resource.json").read_bytes())


def test_dry_run_plan_marks_reused_objects_external(workspace, tmp_path, hub):
    hub.seed((workspace / "output/simulation.csv").read_bytes(), _loc("s3", "s3://b/k", "u"))
    assert local(tmp_path / "d", *CSV_ONLY, *with_hub(hub.url), "--dry-run") == 0
    obj = objects_by_path(load_manifest("akoflow-upload-manifest.plan.json"))["output/simulation.csv"]
    assert obj["key"] is None and obj["external"] is True


# --------------------------------------------------------------------------- 5. stale records
def test_records_of_another_run_are_ignored(workspace, tmp_path, capsys):
    assert local(tmp_path / "a", *CSV_ONLY, env={"AKOFLOW_RUN_ID": "run-a"}) == 0
    assert local(tmp_path / "b", *CSV_ONLY, env={"AKOFLOW_RUN_ID": "run-b"}) == 0
    doc = read_pointer()
    assert doc["run_key"] == "run-b" and doc["earlier_uploads"] == []
    assert "belongs to run run-a" in capsys.readouterr().err
    assert local(tmp_path / "c", *CSV_ONLY, env={"AKOFLOW_RUN_ID": "run-b"}) == 0
    assert [r["run_id"] for r in read_pointer()["earlier_uploads"]] == ["run-b"]


def test_inherit_earlier_uploads_false(workspace, tmp_path):
    assert local(tmp_path / "a", *CSV_ONLY) == 0
    first = read_pointer()
    assert local(tmp_path / "b", *CSV_ONLY, "--set", "provenance.inherit_earlier_uploads=false") == 0
    doc = read_pointer()
    assert doc["earlier_uploads"] == [] and doc["run_key"] != first["run_key"]
    assert local(tmp_path / "c", *CSV_ONLY, "--set", "provenance.inherit_earlier_uploads=maybe") == 2
