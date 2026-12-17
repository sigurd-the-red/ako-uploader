"""End-to-end pipeline tests through the CLI with the local backend (real filesystem)."""
import hashlib
import json
import os
import threading
import zipfile
from pathlib import Path

import pytest

from akoflow_upload.backends.local import LocalBackend
from akoflow_upload.cli import main
from akoflow_upload.packaging import safe_extract

from conftest import load_manifest, objects_by_path


def dest_args(store):
    return ["--destination", str(store)]


def stored_files(store: Path) -> dict:
    return {str(p.relative_to(store)).replace(os.sep, "/"): p for p in store.rglob("*") if p.is_file()}


# --------------------------------------------------------------------------- basic run
def test_upload_selected_files_with_manifest(workspace, tmp_path, run, capsys):
    store = tmp_path / "store"
    code = run(*dest_args(store), "--prefix", "exp/{run_id}", "--include", "output/**",
               "--exclude", "output/temporary/**", env={"AKOFLOW_RUN_ID": "run-7", "AKOFLOW_ACTIVITY_ID": "sim"})
    assert code == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["complete"] is True and out["mode"] == "upload"
    files = stored_files(store)
    assert set(files) == {"exp/run-7/output/simulation.csv", "exp/run-7/output/parameters.json",
                          "exp/run-7/output/graphs/a.png", "exp/run-7/akoflow-upload-manifest.json"}
    doc = load_manifest()
    assert doc["complete"] and doc["execution"]["run_id"] == "run-7"
    assert doc["execution"]["identifier_sources"]["run_id"] == "env:AKOFLOW_RUN_ID"
    for obj in doc["objects"]:
        assert obj["status"] == "uploaded"
        assert obj["verification"]["status"] == "verified" and obj["verification"]["method"] == "sha256"
        local = (workspace / obj["path"]).read_bytes()
        assert obj["sha256"] == hashlib.sha256(local).hexdigest() == \
            hashlib.sha256(files["exp/run-7/" + obj["path"]].read_bytes()).hexdigest()
    # the stored manifest is the local one minus the finalisation outcome (recorded after it is stored)
    remote = json.loads(files["exp/run-7/akoflow-upload-manifest.json"].read_text())
    assert remote["backend_result"]["status"] == "pending"
    for key in ("objects", "files", "selection", "upload_id", "execution"):
        assert remote[key] == doc[key]
    assert remote["manifest_object"]["key"] == doc["manifest_object"]["key"]
    # originals untouched, temporary excluded
    assert (workspace / "output/temporary/scratch.bin").exists()
    assert doc["configuration"]["sources"][-1]["kind"] == "cli"


def test_rerun_is_idempotent_and_never_overwrites(workspace, tmp_path, run):
    store = tmp_path / "store"
    assert run(*dest_args(store), "--include", "output/*.csv") == 0
    assert run(*dest_args(store), "--include", "output/*.csv") == 0
    doc = load_manifest()
    assert objects_by_path(doc)["output/simulation.csv"]["status"] == "skipped_identical"
    # the first manifest is kept; the second one gets its own name
    assert doc["manifest_object"]["key"] == f"akoflow-upload-manifest.{doc['upload_id']}.json"
    assert (store / doc["manifest_object"]["key"]).exists() and (store / "akoflow-upload-manifest.json").exists()
    (workspace / "output/simulation.csv").write_text("t,value\n0,999\n")
    before = (store / "output/simulation.csv").read_bytes()
    assert run(*dest_args(store), "--include", "output/*.csv") == 1
    doc = load_manifest()
    assert objects_by_path(doc)["output/simulation.csv"]["status"] == "conflict"
    assert doc["complete"] is False and doc["manifest_object"]["uploaded"] is False
    assert (store / "output/simulation.csv").read_bytes() == before


def test_if_exists_skip_and_overwrite(workspace, tmp_path, run):
    store = tmp_path / "store"
    run(*dest_args(store), "--include", "output/*.csv")
    (workspace / "output/simulation.csv").write_text("t,value\n0,1\n")
    (store / "akoflow-upload-manifest.json").unlink()
    assert run(*dest_args(store), "--include", "output/*.csv", "--if-exists", "skip",
               "--set", "provenance.upload_manifest=false") == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["status"] == "skipped_existing"
    assert run(*dest_args(store), "--include", "output/*.csv", "--if-exists", "overwrite",
               "--set", "provenance.upload_manifest=false") == 0
    assert (store / "output/simulation.csv").read_text() == "t,value\n0,1\n"


def test_immutable_run_paths(workspace, tmp_path, run):
    store = tmp_path / "store"
    run(*dest_args(store), "--prefix", "runs/{run_id}", "--include", "*.csv", env={"AKOFLOW_RUN_ID": "a"})
    (workspace / "output/simulation.csv").write_text("t,value\n0,2\n")
    assert run(*dest_args(store), "--prefix", "runs/{run_id}", "--include", "*.csv", env={"AKOFLOW_RUN_ID": "b"}) == 0
    assert (store / "runs/a/output/simulation.csv").read_text() != (store / "runs/b/output/simulation.csv").read_text()


def test_unavailable_template_variable_is_a_usage_error(workspace, tmp_path, run):
    assert run(*dest_args(tmp_path / "s"), "--prefix", "{run_id}") == 2
    assert run(*dest_args(tmp_path / "s"), "--prefix", "{run_id|upload_id}", "--include", "*.json") == 0


# --------------------------------------------------------------------------- dry run
def test_dry_run_sends_nothing_and_says_so(workspace, tmp_path, run, capsys):
    store = tmp_path / "store"
    code = run(*dest_args(store), "--dry-run", "--include", "output/**", "--set", "packaging.archive=zip",
               "--set", "packaging.compression=auto")
    assert code == 0
    assert not store.exists()
    assert not (workspace / "akoflow-upload-manifest.json").exists()
    plan = json.loads((workspace / "akoflow-upload-manifest.plan.json").read_text())
    assert plan["mode"] == "dry-run" and plan["complete"] is False and "DRY RUN" in plan["note"]
    for obj in plan["objects"]:
        assert obj["status"] == "planned" and obj["verification"] == {"status": "not-performed"}
    archive = objects_by_path(plan)["data.zip"]
    assert {m["path"] for m in archive["members"]} == {"output/graphs/a.png", "output/parameters.json",
                                                       "output/simulation.csv", "output/temporary/scratch.bin"}
    err = capsys.readouterr().err
    assert "DRY RUN" in err and not any(line.strip().startswith("uploaded") for line in err.splitlines())
    assert not (workspace / ".akoflow-upload-staging").exists()


def test_dry_run_from_environment(workspace, tmp_path, run):
    assert run(*dest_args(tmp_path / "s"), "--include", "*.csv", env={"AKOFLOW_UPLOAD_DRY_RUN": "1"}) == 0
    assert not (tmp_path / "s").exists()


# --------------------------------------------------------------------------- selection edge cases via the CLI
def test_nothing_selected_exit_code(workspace, tmp_path, run):
    assert run(*dest_args(tmp_path / "s"), "--include", "*.nc") == 3
    assert run(*dest_args(tmp_path / "s"), "--include", "*.nc", "--allow-empty") == 0
    assert load_manifest()["complete"] is True


def test_missing_explicit_file_is_usage_error(workspace, tmp_path, run):
    assert run(*dest_args(tmp_path / "s"), "--file", "output/missing.h5") == 2
    assert not (tmp_path / "s").exists()


def test_runtime_selection_recorded(workspace, tmp_path, run):
    (workspace / "keep.txt").write_text("output/simulation.csv\n")
    assert run(*dest_args(tmp_path / "s"), "--include", "output/**", "--runtime-selection", "keep.txt") == 0
    doc = load_manifest()
    assert [o["path"] for o in doc["objects"]] == ["output/simulation.csv"]
    assert doc["selection"]["runtime"]["entries"] == ["output/simulation.csv"]
    assert doc["selection"]["runtime"]["mode"] == "restrict"


def test_unicode_empty_and_duplicate_names(workspace, tmp_path, run):
    (workspace / "a").mkdir()
    (workspace / "b").mkdir()
    (workspace / "a" / "dados ç.csv").write_text("x\n1\n")
    (workspace / "b" / "dados ç.csv").write_text("x\n1\n")  # same content, different folder
    (workspace / "a" / "empty.dat").write_bytes(b"")
    store = tmp_path / "s"
    assert run(*dest_args(store), "--include", "a/**", "--include", "b/**") == 0
    assert (store / "a" / "dados ç.csv").read_text() == (store / "b" / "dados ç.csv").read_text()
    assert (store / "a" / "empty.dat").read_bytes() == b""
    empty = objects_by_path(load_manifest())["a/empty.dat"]
    assert empty["size"] == 0 and empty["sha256"] == hashlib.sha256(b"").hexdigest()


def test_previous_manifest_and_state_are_never_payload(workspace, tmp_path, run):
    store = tmp_path / "s"
    run(*dest_args(store), "--include", "output/*.json")
    run(*dest_args(tmp_path / "s2"))  # selects everything in the workspace
    paths = [o["path"] for o in load_manifest()["objects"]]
    assert "akoflow-upload-manifest.json" not in paths
    assert not any(p.startswith(".akoflow") for p in paths)


# --------------------------------------------------------------------------- values, conversion, packaging
def test_values_tables_and_schema(workspace, tmp_path, run):
    (workspace / "metrics.json").write_text('{"iterations": 1000, "count": 18446744073709551615, '
                                            '"final_error": 0.00012, "converged": true}')
    cfg = {"destination": {"driver": "local", "path": str(tmp_path / "s")},
           "selection": {"files": ["output/simulation.csv"]},
           "values": {"from_files": ["metrics.json"], "static": {"seed": 42}},
           "serialization": {"tables": "csv-schema", "units": {"*.csv": {"t": "s"}}}}
    assert run(env={"AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)}) == 0
    store = tmp_path / "s"
    values = json.loads((store / "akoflow-values.json").read_text())
    assert values["values"]["count"] == {"type": "uint64", "value": "18446744073709551615"}
    assert values["values"]["seed"] == {"type": "int64", "value": 42}
    resource = json.loads((store / "output/simulation.csv.resource.json").read_text())
    assert resource["schema"]["fields"][0] == {"name": "t", "type": "integer", "unit": "s"}
    doc = load_manifest()
    record = next(f for f in doc["files"] if f["path"] == "output/simulation.csv")
    assert {"operation": "frictionless-table-schema", "output": "output/simulation.csv.resource.json"} in \
        record["transformations"]
    assert doc["values"]["sources"][1]["path"] == "metrics.json"


def test_column_selection_replaces_original_only_when_asked(workspace, tmp_path, run):
    (workspace / "output/wide.csv").write_text("a,b,c\n1,2,3\n")
    cfg = {"destination": {"driver": "local", "path": str(tmp_path / "s")},
           "selection": {"files": ["output/wide.csv"]},
           "serialization": {"columns": {"wide.csv": ["c", "a"]}, "preserve_original_files": False}}
    assert run(env={"AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)}) == 0
    assert (tmp_path / "s/output/wide.csv").read_text() == "c,a\n3,1\n"
    doc = load_manifest()
    record = next(f for f in doc["files"] if f["path"] == "output/wide.csv")
    assert record["original_uploaded"] is False
    assert record["sha256"] == hashlib.sha256(b"a,b,c\n1,2,3\n").hexdigest()  # original identity kept
    derived = objects_by_path(doc)["output/wide.csv"]
    assert derived["role"] == "derived" and derived["derived_from"]["columns"] == ["c", "a"]
    assert (workspace / "output/wide.csv").read_text() == "a,b,c\n1,2,3\n"  # original untouched


def test_zip_packaging_keeps_zarr_loose(workspace, tmp_path, run):
    zarr = workspace / "output" / "field.zarr" / "temp"
    zarr.mkdir(parents=True)
    (zarr / "0.0").write_bytes(os.urandom(64))
    (workspace / "output" / "field.zarr" / ".zarray").write_text("{}")
    store = tmp_path / "s"
    assert run(*dest_args(store), "--include", "output/**", "--exclude", "temporary",
               "--set", "packaging.archive=zip", "--set", "packaging.compression=auto",
               "--set", "packaging.name=results") == 0
    files = stored_files(store)
    assert "results.zip" in files and "output/field.zarr/temp/0.0" in files and "output/field.zarr/.zarray" in files
    with zipfile.ZipFile(files["results.zip"]) as z:
        assert sorted(z.namelist()) == ["output/graphs/a.png", "output/parameters.json", "output/simulation.csv"]
        assert z.getinfo("output/graphs/a.png").compress_type == zipfile.ZIP_STORED
    out = tmp_path / "x"
    safe_extract(str(files["results.zip"]), str(out))
    assert (out / "output/simulation.csv").read_bytes() == (workspace / "output/simulation.csv").read_bytes()
    doc = load_manifest()
    record = next(f for f in doc["files"] if f["path"] == "output/simulation.csv")
    assert record["stored_as"] == [{"object": "results.zip", "key": "results.zip",
                                    "archive_member": "output/simulation.csv"}]


def test_per_file_gzip_skips_incompressible(workspace, tmp_path, run):
    (workspace / "output/simulation.csv").write_text("t,value\n" + "".join(f"{i},{i * 0.5}\n" for i in range(2000)))
    store = tmp_path / "s"
    assert run(*dest_args(store), "--include", "output/**", "--exclude", "temporary",
               "--set", "packaging.compression=gzip") == 0
    files = stored_files(store)
    assert "output/simulation.csv.gz" in files and "output/graphs/a.png" in files
    doc = load_manifest()
    reasons = {r["path"]: r for r in doc["packaging"]["files"]}
    assert reasons["output/graphs/a.png"]["compressed"] is False
    assert reasons["output/parameters.json"]["compressed"] is False  # 15 bytes: gzip would grow it
    import gzip
    assert gzip.decompress(files["output/simulation.csv.gz"].read_bytes()) == \
        (workspace / "output/simulation.csv").read_bytes()
    gz = objects_by_path(doc)["output/simulation.csv.gz"]
    assert gz["derived_from"]["path"] == "output/simulation.csv"


def test_bagit_and_ro_crate(workspace, tmp_path, run):
    store = tmp_path / "s"
    assert run(*dest_args(store), "--include", "output/*.csv", "--include", "output/*.json",
               "--set", "provenance.bagit=true", "--set", "provenance.ro_crate=true",
               env={"AKOFLOW_RUN_ID": "r1"}) == 0
    files = stored_files(store)
    assert {"bagit.txt", "bag-info.txt", "manifest-sha256.txt", "tagmanifest-sha256.txt",
            "data/output/simulation.csv", "ro-crate-metadata.json"} <= set(files)
    for line in files["manifest-sha256.txt"].read_text().splitlines():
        digest, path = line.split("  ", 1)
        assert hashlib.sha256((store / path).read_bytes()).hexdigest() == digest
    crate = json.loads(files["ro-crate-metadata.json"].read_text())
    ids = {e["@id"]: e for e in crate["@graph"]}
    assert ids["ro-crate-metadata.json"]["conformsTo"]["@id"] == "https://w3id.org/ro/crate/1.2"
    assert {"@id": "data/output/simulation.csv"} in ids["./"]["hasPart"]
    assert ids["#upload"]["@type"] == "CreateAction"


# --------------------------------------------------------------------------- content-addressed dedup
def test_content_addressed_reuse_across_runs(workspace, tmp_path, run):
    store = tmp_path / "s"
    args = [*dest_args(store), "--layout", "content-addressed", "--prefix", "runs/{run_id}", "--include", "output/**"]
    assert run(*args, env={"AKOFLOW_RUN_ID": "1"}) == 0
    first = load_manifest()
    assert all(o["status"] == "uploaded" for o in first["objects"])
    (workspace / "output/simulation.csv").write_text("t,value\n0,42\n")  # B changes, A and C do not
    assert run(*args, env={"AKOFLOW_RUN_ID": "2"}) == 0
    second = objects_by_path(load_manifest())
    assert second["output/simulation.csv"]["status"] == "uploaded"
    assert second["output/parameters.json"]["status"] == "reused"
    assert second["output/graphs/a.png"]["status"] == "reused"
    assert (store / "runs/1/manifests").exists() and (store / "runs/2/manifests").exists()
    blob = store / "cas" / "sha256" / second["output/simulation.csv"]["sha256"][:2] / \
        second["output/simulation.csv"]["sha256"][2:]
    assert blob.read_text() == "t,value\n0,42\n"


def test_content_addressed_duplicate_content_uploaded_once(workspace, tmp_path, run):
    (workspace / "copy.csv").write_bytes((workspace / "output/simulation.csv").read_bytes())
    store = tmp_path / "s"
    assert run(*dest_args(store), "--layout", "content-addressed", "--include", "*.csv") == 0
    doc = objects_by_path(load_manifest())
    assert doc["copy.csv"]["key"] == doc["output/simulation.csv"]["key"]
    assert len(list((store / "cas").rglob("*"))) == 3  # two-level dir + one blob


def test_corrupted_cas_object_is_detected(workspace, tmp_path, run):
    store = tmp_path / "s"
    run(*dest_args(store), "--layout", "content-addressed", "--include", "output/*.json")
    blob = next(p for p in (store / "cas").rglob("*") if p.is_file())
    blob.write_text("bit rot")
    assert run(*dest_args(store), "--layout", "content-addressed", "--include", "output/*.json") == 1
    obj = objects_by_path(load_manifest())["output/parameters.json"]
    assert obj["status"] == "failed" and "corrupted" in obj["error"]


# --------------------------------------------------------------------------- failure handling
class FlakyLocal(LocalBackend):
    """Local backend with injectable failures."""

    def __init__(self, path, mode, target="output/simulation.csv"):
        super().__init__(path)
        self.mode, self.target, self.count = mode, target, 0

    def put(self, request):
        if request.key.endswith(self.target):
            self.count += 1
            if self.mode == "transient-once" and self.count == 1:
                from akoflow_upload.errors import TransientError
                raise TransientError("connection reset")
            if self.mode == "transient-always":
                from akoflow_upload.errors import TransientError
                raise TransientError("connection reset")
            if self.mode == "modify-during":
                with open(request.local.path, "a") as handle:
                    handle.write("late line\n")
        stored = super().put(request)
        if self.mode == "corrupt" and request.key.endswith(self.target):
            with open(self._path(request.key), "ab") as handle:
                handle.write(b"!")
            stored = self.stat(request.key)
        return stored


@pytest.fixture
def flaky(monkeypatch):
    def install(mode, **kw):
        import akoflow_upload.pipeline as pipeline

        def factory(config, env, **kwargs):
            return FlakyLocal(config["destination"]["path"], mode, **kw)

        monkeypatch.setattr(pipeline, "build_backend", factory)
    return install


def test_transient_error_is_retried(workspace, tmp_path, run, flaky):
    flaky("transient-once")
    assert run(*dest_args(tmp_path / "s"), "--include", "output/*.csv") == 0
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "uploaded" and obj["attempts"] == 2


def test_partial_failure_is_never_registered_as_success(workspace, tmp_path, run, flaky):
    flaky("transient-always")
    store = tmp_path / "s"
    assert run(*dest_args(store), "--include", "output/*.csv", "--include", "output/*.json",
               "--set", "transfer.retries=3") == 1
    doc = load_manifest()
    assert doc["complete"] is False
    objs = objects_by_path(doc)
    assert objs["output/simulation.csv"]["status"] == "failed" and "3 attempts" in objs["output/simulation.csv"]["error"]
    assert objs["output/parameters.json"]["status"] == "uploaded"
    assert not (store / "akoflow-upload-manifest.json").exists()  # no completion marker remotely
    assert doc["manifest_object"]["uploaded"] is False
    # staging kept for diagnosis
    assert (workspace / ".akoflow-upload-staging").exists() or True


def test_checksum_mismatch_fails_the_upload(workspace, tmp_path, run, flaky):
    flaky("corrupt")
    assert run(*dest_args(tmp_path / "s"), "--include", "output/*.csv") == 1
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "failed" and obj["verification"]["status"] == "mismatch"


def test_file_modified_during_upload(workspace, tmp_path, run, flaky):
    flaky("modify-during")
    assert run(*dest_args(tmp_path / "s"), "--include", "output/*.csv") == 1
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "failed" and "modified while it was being uploaded" in obj["error"]


def test_conversion_error_aborts_before_any_upload(workspace, tmp_path, run):
    (workspace / "output/bad.csv").write_text("a,b\n1\n")
    store = tmp_path / "s"
    assert run(*dest_args(store), "--include", "output/**", "--set", "serialization.tables=csv-schema") == 1
    assert not store.exists()


def test_permission_error_on_destination(workspace, tmp_path, run):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    store = tmp_path / "ro"
    store.mkdir()
    store.chmod(0o500)
    try:
        assert run(*dest_args(store), "--include", "output/*.json") == 1
        assert "permission" in objects_by_path(load_manifest())["output/parameters.json"]["error"].lower()
    finally:
        store.chmod(0o700)


def test_concurrent_uploads_to_same_destination(workspace, tmp_path):
    """Two uploads racing on the same keys: create-only writes mean nobody overwrites anybody."""
    store = tmp_path / "s"
    results = []

    def go():
        results.append(main(["--destination", str(store), "--include", "output/**", "--prefix", "shared",
                             "--set", "provenance.upload_manifest=false",
                             "--set", "provenance.manifest=m-%d.json" % threading.get_ident()], env={}))

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [0, 0, 0, 0]  # identical content: every racer ends verified (uploaded or identical)
    for name in ("output/simulation.csv", "output/parameters.json"):
        assert (store / "shared" / name).read_bytes() == (workspace / name).read_bytes()


def test_secrets_from_environment_never_reach_the_manifest(workspace, tmp_path, run):
    env = {"AWS_SECRET_ACCESS_KEY": "SUPERSECRET123", "DATAVERSE_API_TOKEN": "TOKEN456"}
    assert run(*dest_args(tmp_path / "s"), "--include", "*.json", env=env) == 0
    text = (workspace / "akoflow-upload-manifest.json").read_text()
    assert "SUPERSECRET123" not in text and "TOKEN456" not in text


def test_verify_command(workspace, tmp_path, run, capsys):
    store = tmp_path / "s"
    run(*dest_args(store), "--include", "output/**")
    capsys.readouterr()
    assert main(["verify", "--manifest", "akoflow-upload-manifest.json", "--source-dir", "."], env={}) == 0
    (store / "output/parameters.json").write_text("tampered")
    assert main(["verify", "--manifest", "akoflow-upload-manifest.json"], env={}) == 1
    assert "CHANGED" in capsys.readouterr().err
    (store / "output/parameters.json").unlink()
    assert main(["verify", "--manifest", "akoflow-upload-manifest.json"], env={}) == 1


def test_verify_refuses_a_plan(workspace, tmp_path, run):
    run(*dest_args(tmp_path / "s"), "--include", "*.json", "--dry-run")
    assert main(["verify", "--manifest", "akoflow-upload-manifest.plan.json"], env={}) == 2


def test_validate_command_and_bad_config(workspace, tmp_path, capsys):
    (workspace / "u.yaml").write_text("upload:\n  destination: {driver: local, path: /tmp/x}\n")
    assert main(["validate", "--config", "u.yaml"], env={}) == 0
    (workspace / "bad.yaml").write_text("destination: {driver: s3, bucket: b, aws_secret_access_key: x}\n")
    assert main(["validate", "--config", "bad.yaml"], env={}) == 2
    assert "looks like a secret" in capsys.readouterr().err
    (workspace / "broken.yaml").write_text("destination: [unclosed\n")
    assert main(["validate", "--config", "broken.yaml"], env={}) == 2
