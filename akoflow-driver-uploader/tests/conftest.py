import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from akoflow_upload import retry  # noqa: E402
from akoflow_upload.cli import main  # noqa: E402


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(retry, "SLEEP", lambda seconds: None)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """An activity workspace with a few typical scientific outputs; cwd is the workspace."""
    ws = tmp_path / "ws"
    (ws / "output" / "graphs").mkdir(parents=True)
    (ws / "output" / "temporary").mkdir()
    (ws / "output" / "simulation.csv").write_text("t,value\n0,1.5\n1,2.5\n", encoding="utf-8")
    (ws / "output" / "parameters.json").write_text('{"alpha": 0.5}\n', encoding="utf-8")
    (ws / "output" / "graphs" / "a.png").write_bytes(os.urandom(2048))
    (ws / "output" / "temporary" / "scratch.bin").write_bytes(b"x" * 100)
    monkeypatch.chdir(ws)
    return ws


class Runner:
    def __init__(self, env=None, clients=None):
        self.env = dict(env or {})
        self.clients = clients

    def __call__(self, *argv, env=None, capsys=None):
        merged = dict(self.env)
        merged.update(env or {})
        return main(list(argv), env=merged, clients=self.clients)


@pytest.fixture
def run():
    return Runner()


def load_manifest(path="akoflow-upload-manifest.json") -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def objects_by_path(document: dict) -> dict:
    return {o["path"]: o for o in document["objects"]}
