"""Regression tests for the issues found in the code review (one test per finding)."""
import json
import os

import pytest

from akoflow_upload.cli import main
from conftest import load_manifest, objects_by_path
from fakes import FakeS3
from mock_dataverse import API_TOKEN, MockDataverse
from test_dataverse import config as dv_config

MB = 1024 * 1024


@pytest.fixture
def dv():
    server = MockDataverse()
    server.url = server.start()
    yield server
    server.stop()


# Critical 1: publish must happen only after the manifest is stored
def test_dataverse_publishes_only_after_manifest_is_stored(workspace, dv, capsys):
    dv.inject("POST", r"/add$", status=400, count=1,
              body={"status": "ERROR", "message": "manifest rejected"})
    cfg = dv_config(dv, publish=True)
    cfg["selection"] = {"files": ["output/parameters.json"]}
    # first /add (the data file) is rejected -> nothing published; second attempt below
    dv.faults.clear()
    calls = []
    original = dv._handle

    def spy(h, method):
        calls.append((method, h.path.split("?")[0]))
        return original(h, method)

    dv._handle = spy
    # make the manifest upload (the 2nd /add) fail permanently
    dv.inject("POST", r"/add$", status=400, count=0)
    env = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg), "AKOFLOW_RUN_ID": "r"}

    import akoflow_upload.backends.dataverse as dvmod
    real_put = dvmod.DataverseBackend.put

    def put(self, request):
        if request.key.startswith("akoflow-upload-manifest"):
            from akoflow_upload.errors import BackendError
            raise BackendError("manifest refused")
        return real_put(self, request)

    dvmod.DataverseBackend.put = put
    try:
        assert main([], env=env) == 1
    finally:
        dvmod.DataverseBackend.put = real_put
    assert not any(ds["published"] for ds in dv.datasets.values())
    assert not any(p.endswith(":publish") for _, p in calls)
    # often the only line that says why: with every file known to AkôHub, only the manifest is stored
    assert "akoflow-upload-manifest.json (manifest) - BackendError: manifest refused" in capsys.readouterr().err


def test_dataverse_published_version_contains_manifest(workspace, dv):
    cfg = dv_config(dv, publish=True)
    env = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg), "AKOFLOW_RUN_ID": "r"}
    order = []
    original = dv._handle

    def spy(h, method):
        order.append(h.path.split("?")[0])
        return original(h, method)

    dv._handle = spy
    assert main([], env=env) == 0
    publish_at = next(i for i, p in enumerate(order) if p.endswith(":publish"))
    assert all(not p.endswith("/add") for p in order[publish_at + 1:])
    assert load_manifest()["backend_result"]["state"] == "RELEASED"


# Important 2: composite verification must not depend on the current part size; CAS needs a checksum
def _big(workspace, size=14 * MB):
    path = workspace / "output" / "big.h5"
    path.write_bytes(os.urandom(size))
    return path


@pytest.mark.parametrize("second_part_mb", [6, 7])
@pytest.mark.parametrize("layout", ["path", "content-addressed"])
def test_s3_rerun_with_other_part_size(workspace, second_part_mb, layout):
    s3 = FakeS3()
    _big(workspace)

    def go(part):
        return main(["--destination", "s3://b/p", "--include", "output/big.h5", "--layout", layout,
                     "--set", "transfer.multipart_threshold_mb=5", "--set", f"transfer.part_size_mb={part}"],
                    env={}, clients={"s3": s3})

    assert go(5) == 0
    assert go(second_part_mb) == 0
    obj = objects_by_path(load_manifest())["output/big.h5"]
    assert obj["status"] in ("skipped_identical", "reused")
    assert obj["verification"]["status"] == "verified"
    assert obj["verification"]["method"] == "sha256-composite"


# Important 3: explicit files must not escape through symlinked directories
def test_explicit_file_through_symlinked_parent_is_refused(workspace, tmp_path):
    secret = tmp_path / "outside"
    secret.mkdir()
    (secret / "key.txt").write_text("TOPSECRET")
    os.symlink(secret, workspace / "linkdir")
    assert main(["--destination", str(tmp_path / "s"), "--file", "linkdir/key.txt"], env={}) == 2
    assert not (tmp_path / "s").exists()


def test_explicit_fifo_is_refused(workspace, tmp_path):
    os.mkfifo(workspace / "pipe")
    assert main(["--destination", str(tmp_path / "s"), "--file", "pipe"], env={}) == 2


# Important 4: column subsets keep the original when preserve_original_files is true
def test_column_subset_preserves_original_by_default(workspace, tmp_path):
    cfg = {"destination": {"driver": "local", "path": str(tmp_path / "s")},
           "selection": {"files": ["output/simulation.csv"]},
           "serialization": {"columns": {"output/simulation.csv": ["t"]}}}
    assert main([], env={"AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)}) == 0
    assert (tmp_path / "s/output/simulation.csv").read_bytes() == (workspace / "output/simulation.csv").read_bytes()
    assert (tmp_path / "s/output/simulation.columns.csv").read_text() == "t\n0\n1\n"
    objs = objects_by_path(load_manifest())
    assert objs["output/simulation.csv"]["role"] == "original"
    assert objs["output/simulation.columns.csv"]["role"] == "derived"


# Important 5: retried Dataverse activity without AKOFLOW_RUN_ID reuses its dataset
def test_dataverse_retry_without_run_id_reuses_dataset(workspace, dv):
    cfg = dv_config(dv)
    env = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)}
    dv.inject("POST", r"/add$", status=503, count=50)
    assert main(["--set", "transfer.retries=1"], env=env) == 1
    dv.faults.clear()
    assert main([], env=env) == 0
    assert len(dv.datasets) == 1


# Important 6: a rerun must not re-send large objects that are already stored
def test_rerun_does_not_retransfer_large_identical_objects(workspace):
    s3 = FakeS3()
    _big(workspace, 11 * MB)
    args = ["--destination", "s3://b/p", "--include", "output/big.h5",
            "--set", "transfer.multipart_threshold_mb=5", "--set", "transfer.part_size_mb=5"]
    assert main(args, env={}, clients={"s3": s3}) == 0
    s3.calls.clear()
    assert main(args, env={}, clients={"s3": s3}) == 0
    assert not any(op in ("upload_part", "create_multipart_upload") for op, _ in s3.calls)
    assert objects_by_path(load_manifest())["output/big.h5"]["status"] == "skipped_identical"


def test_dataverse_never_extends_a_published_dataset(workspace, dv):
    cfg = dv_config(dv, publish=True)
    env = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)}
    assert main([], env=env) == 0
    # simulate a crash between the publish response and recording it in the state file
    state_file = workspace / ".akoflow-upload-state" / "dataverse-dataset.json"
    state = json.loads(state_file.read_text())
    state.pop("published")
    state_file.write_text(json.dumps(state))
    (workspace / "output" / "new.txt").write_text("later result")
    assert main([], env=env) == 0
    assert len(dv.datasets) == 2  # the released dataset was not extended
    first = next(ds for ds in dv.datasets.values() if ds["published"])
    assert not any(f["label"] == "new.txt" for f in first["files"])


# ---------------------------------------------------------------- minor findings
def test_auto_compression_without_zip_is_refused(workspace, tmp_path):
    for archive in ("tar", "none"):
        assert main(["--destination", str(tmp_path / "s"), "--set", f"packaging.archive={archive}",
                     "--set", "packaging.compression=auto"], env={}) == 2


def test_dead_deduplicate_option_is_gone(workspace, tmp_path):
    assert main(["validate", "--destination", str(tmp_path), "--set", "transfer.deduplicate=true"], env={}) == 2


def test_units_on_token_columns_are_not_secrets(workspace, tmp_path):
    (workspace / "output/t.csv").write_text("n_tokens\n3\n")
    assert main(["--destination", str(tmp_path / "s"), "--file", "output/t.csv",
                 "--set", 'serialization.units={"*.csv": {"n_tokens": "count"}}'], env={}) == 0


@pytest.mark.parametrize("key,value", [("values.output", "../../../../pwn.json"),
                                       ("values.from_files", '["../outside.json"]')])
def test_values_paths_cannot_escape(workspace, tmp_path, key, value):
    (tmp_path / "outside.json").write_text('{"a": 1}')
    args = ["--destination", str(tmp_path / "s"), "--set", f"{key}={value}"]
    if key == "values.output":
        args += ["--set", 'values.static={"a": 1}']
    assert main(args, env={}) == 2
    assert not list(tmp_path.parent.glob("pwn.json"))


def test_unreadable_file_is_a_clean_preparation_error(workspace, tmp_path, monkeypatch):
    import akoflow_upload.pipeline as pipeline
    real = pipeline.hash_file

    def deny(path, extra=()):
        if path.endswith("parameters.json"):
            raise PermissionError(13, "Permission denied", path)
        return real(path, extra)

    monkeypatch.setattr(pipeline, "hash_file", deny)
    assert main(["--destination", str(tmp_path / "s"), "--include", "output/*.json"], env={}) == 1
    assert not (tmp_path / "s").exists()


def test_non_utf8_file_name_is_skipped_with_reason(workspace, tmp_path):
    raw = os.path.join(os.fsencode(str(workspace / "output")), b"bad\xff.bin")
    with open(raw, "wb") as handle:
        handle.write(b"x")
    assert main(["--destination", str(tmp_path / "s"), "--include", "output/**"], env={}) == 0
    skipped = load_manifest()["selection"]["skipped"]
    assert any("not valid UTF-8" in s["reason"] for s in skipped)


def test_non_resumable_multipart_aborts_on_transient_failure(workspace):
    from fakes import FakeClientError
    s3 = FakeS3()
    _big(workspace, 11 * MB)
    s3.faults.append({"op": "upload_part", "count": 99, "error": FakeClientError("InternalError", 500),
                      "when": lambda c: c["part"] == 2})
    assert main(["--destination", "s3://b/p", "--include", "output/big.h5", "--set", "transfer.resumable=false",
                 "--set", "transfer.retries=2", "--set", "transfer.multipart_threshold_mb=5",
                 "--set", "transfer.part_size_mb=5"], env={}, clients={"s3": s3}) == 1
    assert s3.uploads == {}  # no orphaned parts


def test_skip_existing_is_flagged_at_top_level(workspace, tmp_path):
    store = tmp_path / "s"
    main(["--destination", str(store), "--include", "output/*.csv"], env={})
    (workspace / "output/simulation.csv").write_text("different\n")
    assert main(["--destination", str(store), "--include", "output/*.csv", "--if-exists", "skip"], env={}) == 0
    assert any("DIFFERENT content" in w for w in load_manifest()["warnings"])


def test_zip_compression_level_is_honoured(tmp_path):
    from akoflow_upload import packaging
    src = tmp_path / "a.txt"
    src.write_text("abcdefgh" * 20000 + "".join(str(i) for i in range(20000)))
    import zipfile
    import zlib
    data = src.read_bytes()
    sizes = {}
    for level in (1, 9):
        packaging.build_zip([("a.txt", str(src))], str(tmp_path / f"l{level}.zip"), "deflate", level=level)
        expected = zlib.compressobj(level, zlib.DEFLATED, -15)  # raw deflate, as stored in ZIP
        expected_size = len(expected.compress(data) + expected.flush())
        with zipfile.ZipFile(tmp_path / f"l{level}.zip") as z:
            info = z.getinfo("a.txt")
            assert z.read("a.txt") == data
        # the member was compressed with exactly the requested level (whatever zlib build is in use;
        # which level gives the smaller file is NOT guaranteed and differs between zlib and zlib-ng)
        assert info.compress_size == expected_size
        sizes[level] = info.compress_size
    assert sizes[1] != sizes[9]


def test_concurrent_uploads_racing_for_the_manifest_name(workspace, tmp_path):
    """Four activities (separate working dirs) publish the same files and the same manifest
    name to one prefix at the same time: nobody may fail just because of the manifest."""
    import threading
    from akoflow_upload import config as cfg
    from akoflow_upload.pipeline import run

    store, results, barrier = tmp_path / "s", [], threading.Barrier(4)
    conf = cfg.resolve({"destination": {"driver": "local", "path": str(store), "prefix": "shared"},
                        "source_dir": str(workspace), "selection": {"include": ["output/**"]}}, None, {})

    def go(i):
        cwd = tmp_path / f"act{i}"
        cwd.mkdir()
        barrier.wait()
        results.append(run(conf, {}, config_sources=[], cwd=str(cwd), log=lambda m: None).exit_code)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [0, 0, 0, 0]
    manifests = list((store / "shared").glob("akoflow-upload-manifest*.json"))
    assert len(manifests) == 4


# ---------------------------------------------------------------- re-review findings
def test_N1_large_upload_with_write_only_role(workspace):
    from fakes import FakeGCS, gcs_exceptions
    gcs = FakeGCS()
    gcs.stat_forbidden = True
    (workspace / "output" / "big.bin").write_bytes(os.urandom(6 * MB))
    code = main(["--destination", "gs://lab-data/r", "--include", "output/big.bin",
                 "--set", "transfer.multipart_threshold_mb=5", "--set", "integrity.verify_after_upload=false",
                 "--set", "provenance.upload_manifest=false"],
                env={}, clients={"gcs": gcs, "gcs_exceptions": gcs_exceptions()})
    assert code == 0
    assert objects_by_path(load_manifest())["output/big.bin"]["status"] == "uploaded"


def test_N3_transient_error_in_draft_check_does_not_duplicate_dataset(workspace, dv):
    env = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(dv_config(dv))}
    dv.inject("POST", r"/add$", status=503, count=50)
    assert main(["--set", "transfer.retries=1"], env=env) == 1
    dv.faults.clear()
    dv.inject("GET", r"/datasets/:persistentId", status=503, count=1)
    assert main([], env=env) == 0
    assert len(dv.datasets) == 1


def test_N4_non_utf8_directory_and_link_names(workspace, tmp_path):
    base = os.fsencode(str(workspace / "output"))
    os.mkdir(os.path.join(base, b"empty\xff"))
    os.symlink(b"/etc/hostname", os.path.join(base, b"ln\xfe"))
    assert main(["--destination", str(tmp_path / "s"), "--include", "output/**"], env={}) == 0
    doc = load_manifest()
    assert doc["complete"] is True
    text = json.dumps(doc["selection"])
    assert "empty" in text and "ln" in text


def test_N5_local_manifest_records_hash_of_stored_copy(workspace, tmp_path):
    import hashlib
    store = tmp_path / "s"
    assert main(["--destination", str(store), "--include", "output/*.json"], env={}) == 0
    record = load_manifest()["manifest_object"]
    stored = (store / "akoflow-upload-manifest.json").read_bytes()
    assert record["sha256"] == hashlib.sha256(stored).hexdigest() and record["size"] == len(stored)


def test_N6_second_uploader_activity_gets_its_own_dataset(workspace, dv):
    base = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(dv_config(dv)),
            "AKOFLOW_RUN_ID": "r1"}
    assert main([], env=dict(base, AKOFLOW_ACTIVITY_ID="upload-a")) == 0
    (workspace / "output" / "more.txt").write_text("x")
    assert main([], env=dict(base, AKOFLOW_ACTIVITY_ID="upload-b")) == 0
    assert len(dv.datasets) == 2


def test_N7_published_attempt_is_not_republished_as_new_dataset(workspace, dv):
    env = {"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(dv_config(dv, publish=True))}
    assert main([], env=env) == 0
    assert main([], env=env) == 2  # same upload already published: refuse instead of a second DOI
    assert len(dv.datasets) == 1
