"""The uploads that workflow-editor/ writes must be ones that this uploader accepts.

workflow-editor/tests/all-uploads.yaml holds one upload of every kind, exactly as the editor writes
it (its own tests check that); a real AkôFlow server imported that file."""
from pathlib import Path

import pytest
import yaml

from akoflow_upload import config, selection
from akoflow_upload.backends import gcs
from akoflow_upload.hub_validate import ID_RE

WORKFLOW = Path(__file__).parent.parent / "workflow-editor" / "tests" / "all-uploads.yaml"
ACTIVITIES = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["spec"]["activities"]
UPLOADS = {a["name"]: a for a in ACTIVITIES if "command" in a}


@pytest.mark.parametrize("name", UPLOADS)
def test_the_uploader_accepts_what_the_editor_writes(name):
    environment = UPLOADS[name]["command"]["environment"]
    settings = config.resolve(None, environment["AKOFLOW_UPLOAD_CONFIG"], {})
    variables = {"workflow_id": settings["provenance"]["workflow_id"], "upload_id": "u", "date": "d"}
    config.render_template(settings["destination"].get("prefix", ""), variables, "prefix")
    assert ID_RE.fullmatch(variables["workflow_id"])
    assert settings["provenance"]["manifest"] in UPLOADS[name]["expectedOutputs"]
    assert not settings["destination"].get("publish")


def test_every_destination_and_both_ways_of_uploading_are_covered():
    kinds = set()
    for activity in UPLOADS.values():
        settings = yaml.safe_load(activity["command"]["environment"]["AKOFLOW_UPLOAD_CONFIG"])
        kinds.add((settings["destination"]["driver"], settings.get("packaging", {}).get("archive", "none")))
    assert kinds == {("s3", "none"), ("s3", "zip"), ("gcs", "none"), ("gcs", "zip"), ("dataverse", "none")}


def test_the_google_key_arrives_whole():
    _, key, label, _ = gcs.resolve_credentials(UPLOADS["gcs-zip"]["command"]["environment"])
    assert (label, key["client_email"]) == ("service-account-env", "a@p.iam.example")


def test_brackets_in_a_file_name_are_literal(tmp_path):
    for name in ("results[1].csv", "results1.csv"):
        (tmp_path / name).write_text("x")
    chosen = selection.select_files(str(tmp_path), include=["results[[]1].csv"])  # how the editor writes it
    assert [f.relpath for f in chosen.files] == ["results[1].csv"]
