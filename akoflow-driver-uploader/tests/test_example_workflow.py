"""Runs activity/example-workflow.yaml the way AkôFlow's local runtime would: one workspace per
activity, each predecessor's workspace copied in (workspaceProducers), the activity's command
executed in its workspace. AkôFlow itself is not involved – this checks that the example
and the placement rules (middle / end of a workflow) behave as documented."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from akoflow_upload.cli import main

ROOT = Path(__file__).resolve().parent.parent


def test_example_workflow(tmp_path, monkeypatch):
    workflow = yaml.safe_load((ROOT / "activity" / "example-workflow.yaml").read_text())
    published = tmp_path / "published"
    workspaces = {}
    for activity in workflow["spec"]["activities"]:
        ws = tmp_path / activity["name"].replace(" ", "-")
        ws.mkdir()
        for producer in activity.get("dependsOn", []):  # control edge carries the producer workspace
            shutil.copytree(workspaces[producer], ws, dirs_exist_ok=True)
        before = {p for p in ws.rglob("*") if p.is_file()}
        command = activity["command"]
        env = {}
        for key, value in (command.get("environment") or {}).items():
            env[key] = value.replace("/srv/akoflow-published", str(published))
        monkeypatch.chdir(ws)
        if command["entrypoint"] == "akoflow-upload":
            assert main(list(command.get("arguments", [])), env=env) == 0, activity["name"]
        else:
            subprocess.run([sys.executable, *command["arguments"]], cwd=ws, check=True)
        for expected in activity.get("expectedOutputs", []):
            assert (ws / expected).is_file(), f"{activity['name']}: {expected} missing"
        # inputs are never modified or deleted by any activity here
        assert before <= {p for p in ws.rglob("*") if p.is_file()}
        workspaces[activity["name"]] = ws

    plan = json.loads((workspaces["checkpoint upload"] / "akoflow-upload-manifest.plan.json").read_text())
    assert [o["path"] for o in plan["objects"]] == ["output/simulation.csv"]  # runtime selection applied
    assert plan["mode"] == "dry-run"

    manifest = json.loads((workspaces["publish"] / "akoflow-upload-manifest.json").read_text())
    assert manifest["complete"] is True
    stored = {str(p.relative_to(published)) for p in published.rglob("*") if p.is_file()}
    prefix = f"upload-demo/{manifest['upload_id']}"
    assert f"{prefix}/data/output/simulation.csv" in stored
    assert f"{prefix}/data/output/summary.json" in stored
    assert f"{prefix}/data/output/simulation.csv.resource.json" in stored
    assert not any("temporary" in s or "keep.txt" in s for s in stored)
    values = json.loads((published / prefix / "data" / "akoflow-values.json").read_text())["values"]
    assert values["checksum_seed"] == {"type": "int64", "value": "9007199254740993"}
    assert os.path.exists(published / prefix / "ro-crate-metadata.json")
