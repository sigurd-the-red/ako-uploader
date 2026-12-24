"""Fixes for findings of the destination/format audit (docs/SUPPORT-MATRIX.md)."""

import builtins
import json

import pytest

from akoflow_upload.backends import gcs as gcs_backend
from akoflow_upload.cli import main
from akoflow_upload.errors import UsageError
from mock_dataverse import API_TOKEN, MockDataverse


@pytest.fixture
def dv():
    server = MockDataverse()
    server.url = server.start()
    yield server
    server.stop()


def _dv_cfg(dv, **extra):
    cfg = {"destination": {"driver": "dataverse", "base_url": dv.url,
                           "create_dataset": {"dataverse": "parent", "title": "Outputs",
                                              "authors": [{"name": "Doe, Jane"}],
                                              "contacts": [{"name": "Jane", "email": "jane@uff.br"}],
                                              "description": "Outputs"}},
           "selection": {"include": ["output/**"], "exclude": ["temporary"]},
           "transfer": {"timeout_seconds": 5}}
    cfg.update(extra)
    return cfg


def _run(cfg):
    return main([], env={"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(cfg)})


def test_dataverse_refuses_zip_packaging(workspace, dv, capsys):
    code = _run(_dv_cfg(dv, packaging={"archive": "zip"}))
    assert code == 2
    assert "unpacks uploaded .zip" in capsys.readouterr().err
    assert not dv.datasets  # refused before anything was created


def test_dataverse_tar_packaging_still_allowed(workspace, dv):
    assert _run(_dv_cfg(dv, packaging={"archive": "tar", "compression": "gzip"})) == 0


def test_dataverse_refuses_loose_zip_outputs(workspace, dv, capsys):
    (workspace / "output" / "bundle.zip").write_bytes(b"PK\x05\x06" + b"\0" * 18)
    code = _run(_dv_cfg(dv))
    assert code == 2
    err = capsys.readouterr().err
    assert "output/bundle.zip" in err and "unpacks" in err
    assert not dv.datasets


def test_dataverse_loose_zip_refused_in_dry_run_too(workspace, dv, capsys):
    (workspace / "output" / "bundle.zip").write_bytes(b"PK\x05\x06" + b"\0" * 18)
    assert _run(dict(_dv_cfg(dv), dry_run=True)) == 2


def test_zip_is_fine_for_other_drivers(workspace, tmp_path):
    (workspace / "output" / "bundle.zip").write_bytes(b"PK\x05\x06" + b"\0" * 18)
    assert main(["--destination", str(tmp_path / "dest"), "--include", "output/**"], env={}) == 0


def test_gcs_without_library_is_a_clean_usage_error(monkeypatch):
    real_import = builtins.__import__

    def no_google(name, *args, **kwargs):
        if name.startswith("google"):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_google)
    with pytest.raises(UsageError, match="google-cloud-storage"):
        gcs_backend.load_google_exceptions()


def test_s3_without_boto3_exits_2(workspace, monkeypatch, capsys):
    real_import = builtins.__import__

    def no_boto(name, *args, **kwargs):
        if name.startswith(("boto3", "botocore")):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_boto)
    code = main(["--destination", "s3://test-bucket/p", "--include", "output/**"], env={})
    assert code == 2
    assert "needs boto3" in capsys.readouterr().err
