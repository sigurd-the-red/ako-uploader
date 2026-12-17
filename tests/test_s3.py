"""S3 backend through the full pipeline against an in-memory S3 stand-in (tests/fakes.py)."""
import hashlib
import json
import os

import pytest

from akoflow_upload.cli import main
from conftest import load_manifest, objects_by_path
from fakes import FakeClientError, FakeS3

MB = 1024 * 1024


@pytest.fixture
def s3():
    return FakeS3()


def upload(s3, *extra, env=None):
    return main(["--destination", "s3://lab-bucket/exp", *extra], env=env or {}, clients={"s3": s3})


def test_single_part_upload_is_verified_by_sha256(workspace, s3):
    assert upload(s3, "--include", "output/*.csv") == 0
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "uploaded" and obj["key"] == "exp/output/simulation.csv"
    assert obj["verification"]["method"] == "sha256" and obj["verification"]["source"] == "head"
    assert obj["remote"]["checksums"]["sha256"]  # what S3 reported in the PUT response
    stored = s3.objects["exp/output/simulation.csv"]
    assert stored["data"] == (workspace / "output/simulation.csv").read_bytes()
    assert stored["metadata"]["akoflow-sha256"] == obj["sha256"]
    put = next(c for op, c in s3.calls if op == "put_object")
    assert put["key"] == "exp/output/simulation.csv"
    # ETag is recorded but never used as a checksum
    assert obj["remote"]["extra"]["etag"] and obj["verification"]["method"] != "etag"
    assert "exp/akoflow-upload-manifest.json" in s3.objects


def test_create_only_conflict_and_identical_skip(workspace, s3):
    upload(s3, "--include", "output/*.csv")
    assert upload(s3, "--include", "output/*.csv") == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["status"] == "skipped_identical"
    (workspace / "output/simulation.csv").write_text("changed\n")
    assert upload(s3, "--include", "output/*.csv") == 1
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "conflict"
    assert s3.objects["exp/output/simulation.csv"]["data"] != b"changed\n"


def test_endpoint_without_conditional_writes(workspace):
    s3 = FakeS3(conditional_writes=False)
    assert upload(s3, "--include", "output/*.csv") == 1  # NotImplemented -> usage error per object
    assert "conditional_writes" in objects_by_path(load_manifest())["output/simulation.csv"]["error"]
    assert upload(s3, "--include", "output/*.csv", "--set", "destination.conditional_writes=false") == 0
    assert upload(s3, "--include", "output/*.csv", "--set", "destination.conditional_writes=false") == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["status"] == "skipped_identical"


def test_bad_digest_reported_by_server_is_a_failure(workspace, s3):
    s3.corrupt_reported_checksum = True
    assert upload(s3, "--include", "output/*.csv") == 1
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "failed" and obj["verification"]["status"] == "mismatch"


def test_access_denied(workspace, s3):
    s3.faults.append({"op": "put_object", "count": 99, "error": FakeClientError("AccessDenied", 403)})
    assert upload(s3, "--include", "output/*.csv") == 1
    assert "permission denied" in objects_by_path(load_manifest())["output/simulation.csv"]["error"]


def test_throttling_is_retried(workspace, s3):
    s3.faults.append({"op": "put_object", "count": 2, "error": FakeClientError("SlowDown", 503)})
    assert upload(s3, "--include", "output/*.csv") == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["attempts"] == 3


def test_sse_kms_and_storage_class(workspace, s3):
    assert upload(s3, "--include", "output/*.csv", "--set", "encryption.server_side=kms",
                  "--set", "encryption.kms_key_id=arn:aws:kms:eu:1:key/abc",
                  "--set", "destination.storage_class=STANDARD_IA") == 0
    extra = s3.objects["exp/output/simulation.csv"]["extra"]
    assert extra["ServerSideEncryption"] == "aws:kms" and extra["SSEKMSKeyId"].endswith("key/abc")
    assert extra["StorageClass"] == "STANDARD_IA"
    assert load_manifest()["destination"]["kms_key_id"].endswith("key/abc")


# --------------------------------------------------------------------------- multipart
def big_file(workspace, size=13 * MB + 123):
    path = workspace / "output" / "big.h5"
    with open(path, "wb") as handle:
        handle.write(os.urandom(size))
    return path


MP = ["--include", "output/big.h5", "--set", "transfer.multipart_threshold_mb=5", "--set", "transfer.part_size_mb=5"]


def test_multipart_composite_checksum_verified(workspace, s3):
    path = big_file(workspace)
    assert upload(s3, *MP) == 0
    obj = objects_by_path(load_manifest())["output/big.h5"]
    assert obj["status"] == "uploaded"
    assert obj["verification"]["method"] == "sha256-composite" and obj["verification"]["actual"].endswith("-3")
    assert obj["remote"]["extra"]["parts"] == 3
    assert hashlib.sha256(s3.objects["exp/output/big.h5"]["data"]).hexdigest() == \
        hashlib.sha256(path.read_bytes()).hexdigest() == obj["sha256"]
    assert not list((workspace / ".akoflow-upload-state").glob("multipart-*.json"))


def test_interrupted_multipart_upload_resumes_in_next_run(workspace, s3):
    big_file(workspace)
    # part 3 keeps failing with a transient error: the run gives up but keeps its state
    s3.faults.append({"op": "upload_part", "count": 3, "error": FakeClientError("InternalError", 500),
                      "when": lambda c: c["part"] == 3})
    assert upload(s3, *MP, "--set", "transfer.retries=3") == 1
    doc = load_manifest()
    assert doc["complete"] is False and objects_by_path(doc)["output/big.h5"]["status"] == "failed"
    assert "exp/output/big.h5" not in s3.objects                     # nothing half-registered as an object
    assert "exp/akoflow-upload-manifest.json" not in s3.objects      # no completion marker
    states = list((workspace / ".akoflow-upload-state").glob("multipart-*.json"))
    assert len(states) == 1 and len(json.loads(states[0].read_text())["parts"]) == 2
    s3.calls.clear()
    assert upload(s3, *MP) == 0                                       # rerun of the activity
    sent = [c["part"] for op, c in s3.calls if op == "upload_part"]
    assert sent == [3]                                                # only the missing part was sent
    assert any(op == "list_parts" for op, _ in s3.calls)              # parts confirmed with S3 first
    obj = objects_by_path(load_manifest())["output/big.h5"]
    assert obj["status"] == "uploaded" and obj["remote"]["extra"]["resumed"] is True
    assert obj["verification"]["status"] == "verified"
    assert not list((workspace / ".akoflow-upload-state").glob("multipart-*.json"))


def test_stale_resume_state_starts_over(workspace, s3):
    big_file(workspace)
    s3.faults.append({"op": "upload_part", "count": 3, "error": FakeClientError("InternalError", 500),
                      "when": lambda c: c["part"] == 2})
    upload(s3, *MP, "--set", "transfer.retries=3")
    s3.uploads.clear()  # e.g. a lifecycle rule aborted the incomplete upload meanwhile
    assert upload(s3, *MP) == 0
    assert objects_by_path(load_manifest())["output/big.h5"]["status"] == "uploaded"


def test_changed_file_does_not_resume_old_parts(workspace, s3):
    path = big_file(workspace)
    s3.faults.append({"op": "upload_part", "count": 3, "error": FakeClientError("InternalError", 500),
                      "when": lambda c: c["part"] == 3})
    upload(s3, *MP, "--set", "transfer.retries=3")
    with open(path, "r+b") as handle:
        handle.write(b"NEW")
    s3.calls.clear()
    assert upload(s3, *MP) == 0
    assert [c["part"] for op, c in s3.calls if op == "upload_part"] == [1, 2, 3]
    assert hashlib.sha256(s3.objects["exp/output/big.h5"]["data"]).hexdigest() == \
        hashlib.sha256(path.read_bytes()).hexdigest()


def test_permanent_error_aborts_multipart(workspace, s3):
    big_file(workspace)
    s3.faults.append({"op": "upload_part", "count": 1, "error": FakeClientError("AccessDenied", 403),
                      "when": lambda c: c["part"] == 2})
    assert upload(s3, *MP) == 1
    assert any(op == "abort_multipart_upload" for op, _ in s3.calls)
    assert s3.uploads == {} and not list((workspace / ".akoflow-upload-state").glob("multipart-*.json"))


def test_multipart_conflict_at_completion_aborts(workspace, s3):
    big_file(workspace)
    s3.objects["exp/output/big.h5"] = {"data": b"someone else", "checksum": None, "version": "v0", "metadata": {}}
    assert upload(s3, *MP) == 1
    assert objects_by_path(load_manifest())["output/big.h5"]["status"] == "conflict"
    assert s3.objects["exp/output/big.h5"]["data"] == b"someone else"
    assert s3.uploads == {}


def test_existing_multipart_object_is_recognised_as_identical(workspace, s3):
    big_file(workspace)
    upload(s3, *MP)
    assert upload(s3, *MP) == 0
    obj = objects_by_path(load_manifest())["output/big.h5"]
    assert obj["status"] == "skipped_identical" and obj["verification"]["method"] == "sha256-composite"
