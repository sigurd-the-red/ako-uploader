"""GCS backend through the full pipeline against an in-memory GCS stand-in (tests/fakes.py)."""
import base64
import json

import pytest

from akoflow_upload.backends.gcs import resolve_credentials
from akoflow_upload.cli import main
from akoflow_upload.errors import UsageError
from conftest import load_manifest, objects_by_path
from fakes import FakeGCS, GDataCorruption, GServiceUnavailable, gcs_exceptions


@pytest.fixture
def gcs():
    return FakeGCS()


def upload(gcs, *extra, env=None, bucket="lab-data"):
    return main([f"--destination", f"gs://{bucket}/runs", *extra], env=env or {},
                clients={"gcs": gcs, "gcs_exceptions": gcs_exceptions()})


def test_upload_create_only_md5_verified(workspace, gcs):
    assert upload(gcs, "--include", "output/**", "--exclude", "temporary") == 0
    doc = load_manifest()
    obj = objects_by_path(doc)["output/simulation.csv"]
    assert obj["status"] == "uploaded" and obj["verification"]["method"] == "md5"
    assert obj["remote"]["version"]  # generation recorded
    uploads = [c for c in gcs.calls if c[0] == "upload"]
    assert all(c[2] == 0 and c[3] == "md5" for c in uploads)  # if_generation_match=0, client hash check on
    assert gcs.objects["runs/output/simulation.csv"]["metadata"]["akoflow-sha256"] == obj["sha256"]
    assert doc["destination"]["credentials"] == "application-default-credentials"


def test_rerun_identical_and_conflict(workspace, gcs):
    upload(gcs, "--include", "output/*.csv")
    assert upload(gcs, "--include", "output/*.csv") == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["status"] == "skipped_identical"
    (workspace / "output/simulation.csv").write_text("other\n")
    assert upload(gcs, "--include", "output/*.csv") == 1
    assert objects_by_path(load_manifest())["output/simulation.csv"]["status"] == "conflict"


def test_composite_objects_verified_with_crc32c(workspace, gcs):
    gcs.composite = True  # no MD5 on the stored object
    assert upload(gcs, "--include", "output/*.csv") == 0
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["verification"]["method"] == "crc32c"


def test_wrong_md5_reported_fails(workspace, gcs):
    gcs.corrupt = True
    assert upload(gcs, "--include", "output/*.csv") == 1
    assert objects_by_path(load_manifest())["output/simulation.csv"]["verification"]["status"] == "mismatch"


def test_client_side_data_corruption_translated(workspace, gcs):
    gcs.faults.append({"op": "upload", "count": 1, "error": GDataCorruption("md5 mismatch")})
    assert upload(gcs, "--include", "output/*.csv") == 1
    assert "checksum rejected" in objects_by_path(load_manifest())["output/simulation.csv"]["error"]


def test_transient_retried(workspace, gcs):
    gcs.faults.append({"op": "upload", "count": 2, "error": GServiceUnavailable("503")})
    assert upload(gcs, "--include", "output/*.csv") == 0
    assert objects_by_path(load_manifest())["output/simulation.csv"]["attempts"] == 3


def test_write_only_role_reports_conflict_without_comparison(workspace, gcs):
    upload(gcs, "--include", "output/*.csv")
    gcs.stat_forbidden = True  # e.g. Storage Object Creator: can write, cannot read
    assert upload(gcs, "--include", "output/*.csv", "--set", "integrity.verify_after_upload=false") == 1
    obj = objects_by_path(load_manifest())["output/simulation.csv"]
    assert obj["status"] == "conflict" and any("no permission" in w for w in obj.get("warnings", []))


def test_missing_bucket_is_usage_error(workspace, gcs):
    assert upload(gcs, "--include", "output/*.csv", bucket="nope-bucket") == 2


def test_kms_key_passed(workspace, gcs):
    key = "projects/p/locations/l/keyRings/r/cryptoKeys/k"
    assert upload(gcs, "--include", "output/*.csv", "--set", "encryption.server_side=kms",
                  "--set", f"encryption.kms_key_id={key}") == 0
    assert gcs.objects["runs/output/simulation.csv"]["kms"] == key


def test_credentials_resolution_and_exclusion(workspace, gcs, tmp_path):
    key = {"type": "service_account", "client_email": "u@p.iam.gserviceaccount.com"}
    b64 = base64.b64encode(json.dumps(key).encode()).decode()
    assert resolve_credentials({"GCS_CREDENTIALS_B64": b64})[2] == "service-account-env"
    with pytest.raises(UsageError):
        resolve_credentials({"GCS_CREDENTIALS_JSON": '{"type": "authorized_user"}'})
    # a key file inside the workspace is never uploaded
    (workspace / "key.json").write_text(json.dumps(key))
    assert upload(gcs, env={"GCS_CREDENTIALS_FILE": str(workspace / "key.json")}) == 0
    assert "key.json" not in objects_by_path(load_manifest())
    text = (workspace / "akoflow-upload-manifest.json").read_text()
    assert "client_email" not in text
