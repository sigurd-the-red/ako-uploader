"""serialization.per_run_fields: values that change with every run although the result does not (a date
such as metadata.generated_at) are blank in the uploaded copy and kept in the upload record, hence in
AkôHub. Equal results are then one stored file, and each run still knows its own values."""
import gzip
import hashlib
import itertools
import json
import random
import subprocess
import sys
import tarfile
import zipfile

import pytest
import yaml

from akoflow_upload import per_run, pipeline
from akoflow_upload.cli import main
from conftest import ROOT, load_manifest, objects_by_path
from fakes import FakeGCS, FakeS3, gcs_exceptions
from mock_dataverse import API_TOKEN
from test_metadata_uploads import (by_path, dv, dv_config, hub, local, read_pointer,  # noqa: F401 - dv and hub
                                   with_hub)                                          # are fixtures

DATE = "2026-12-21T11:08:13.123456+00:00"
FIELD = "metadata.generated_at"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def blank(tmp_path, data, fields=(FIELD,)):
    """per_run.blank on `data` -> (result, bytes of the copy or None when nothing was taken out)."""
    source, target = tmp_path / "source.json", tmp_path / "copy" / "source.json"
    source.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    if target.exists():
        target.unlink()
    result = per_run.blank(str(source), str(target), list(fields))
    copy = target.read_bytes() if target.exists() else None
    assert (copy is not None) == bool(result.taken), "a copy is written exactly when something was taken out"
    if copy is not None:
        assert per_run.restored_sha256(str(target), result.taken) == sha(source.read_bytes())
    return result, copy


# --------------------------------------------------------------------------- one value, nothing else
@pytest.mark.parametrize("style", [{"indent": 2}, {}, {"separators": (",", ":")}, {"indent": "\t"}])
def test_only_the_characters_of_the_value_are_taken_out(tmp_path, style):
    text = json.dumps({"metadata": {"generated_at": DATE, "version": "1.0"}, "cells": [{"risk": 0.1}]}, **style)
    result, copy = blank(tmp_path, text)
    assert result.taken == {FIELD: DATE} and result.problems == []
    assert copy == text.replace(DATE, "").encode()          # the quotes stay: "generated_at": ""


def test_two_runs_that_differ_only_in_the_date_give_one_file(tmp_path):
    make = lambda date: json.dumps({"metadata": {"generated_at": date}, "zones": [1, 2.50, 3e-7]}, indent=2)  # noqa: E731
    _, first = blank(tmp_path, make("2026-12-21T11:08:13.123456+00:00"))
    _, second = blank(tmp_path, make("2027-01-02T03:04:05Z"))
    assert first == second


@pytest.mark.parametrize("value", ["1766315293.120000", "-7", "1E+3", "true", "false"])
def test_a_number_or_boolean_becomes_null_and_comes_back_exactly(tmp_path, value):
    result, copy = blank(tmp_path, '{"metadata": {"generated_at": %s, "n": 1}}' % value)
    assert result.taken == {FIELD: value}
    assert copy == b'{"metadata": {"generated_at": null, "n": 1}}'


def test_several_fields_in_one_pass(tmp_path):
    text = ('{"run_id": "run-1", "metadata": {"host": {"name": "node-7"}, "generated_at": "%s"}, "run_ids": 5}' % DATE)
    result, copy = blank(tmp_path, text, ["metadata.generated_at", "run_id", "metadata.host.name"])
    assert result.taken == {"metadata.generated_at": DATE, "run_id": "run-1", "metadata.host.name": "node-7"}
    assert json.loads(copy) == {"run_id": "", "metadata": {"host": {"name": ""}, "generated_at": ""}, "run_ids": 5}


def test_the_same_name_elsewhere_is_left_alone(tmp_path):
    """Real dates in the results are data: only the named place is touched."""
    text = json.dumps({"generated_at": "keep-1", "events": [{"metadata": {"generated_at": "keep-2"}}],
                       "metadata": {"generated_at": DATE, "nested": {"generated_at": "keep-3"}},
                       "note": '"metadata": {"generated_at": "keep-4"}'})
    _, copy = blank(tmp_path, text)
    assert copy == text.replace(DATE, "").encode()


def test_escapes_and_other_alphabets_come_back_byte_for_byte(tmp_path):
    raw = r'{"meta\u0064ata": {"generated_at": "S\u00e3o Paulo \"21/12\" \\ é ü", "é": "\\"}}'
    result, copy = blank(tmp_path, raw)
    assert result.taken == {FIELD: r'S\u00e3o Paulo \"21/12\" \\ é ü'}
    assert copy == r'{"meta\u0064ata": {"generated_at": "", "é": "\\"}}'.encode()


def test_byte_order_mark_and_spaces_around(tmp_path):
    raw = b"\xef\xbb\xbf\r\n {\r\n \"metadata\" :\t{ \"generated_at\" : \"" + DATE.encode() + b"\" }\r\n}\r\n\n"
    _, copy = blank(tmp_path, raw)
    assert copy == raw.replace(DATE.encode(), b"")


# --------------------------------------------------------------------------- nothing to take out
@pytest.mark.parametrize("text", ['{"metadata": {"version": 1}}', "{}", '{"metadata": 5}', '{"metadata": ["generated_at"]}',
                                  '{"metadata": {"Generated_At": "x"}}'])
def test_a_file_without_the_field_is_left_alone(tmp_path, text):
    result, _ = blank(tmp_path, text)
    assert (result.taken, result.present, result.problems) == ({}, set(), [])


@pytest.mark.parametrize("value", ['""', "null"])
def test_a_field_that_is_already_blank_needs_nothing(tmp_path, value):
    result, _ = blank(tmp_path, '{"metadata": {"generated_at": %s}}' % value)
    assert (result.taken, result.present, result.problems) == ({}, {FIELD}, [])


# --------------------------------------------------------------------------- refuse to guess
@pytest.mark.parametrize("data", [
    b"", b"   ", b"not json", b"[1, 2]", b'"text"', b"{", b'{"metadata"', b'{"metadata": {"generated_at": "2026',
    b'{"metadata": {"generated_at": "a"}} {"metadata": {"generated_at": "b"}}',            # JSON Lines
    b'{"metadata": {"generated_at": "a"}}\n{"metadata": {"generated_at": "b"}}\n',
    b'{"metadata": {"generated_at": "a"},}', b'{"metadata": {"generated_at" "a"}}', b'{metadata: {"generated_at": "a"}}',
    b'{"metadata": {"generated_at": "a"}, "x": [1, 2}', b'{"metadata": {"generated_at": "a"}, "x": "open}',
    b'{"metadata": {"generated_at": }}', b'{"metadata": {"generated_at": "\xff\xfe"}}',
    '{"metadata": {"generated_at": "a"}}'.encode("utf-16"), b"generated_at,mag\n2026-12-21,3.4\n",
])
def test_a_file_that_is_not_one_json_object_is_left_alone(tmp_path, data):
    result, _ = blank(tmp_path, data)
    assert result.taken == {} and len(result.problems) == 1 and "JSON object" in result.problems[0]


def test_an_object_or_list_is_not_one_value(tmp_path):
    result, _ = blank(tmp_path, '{"metadata": {"generated_at": {"day": 21}}, "ids": [1]}', [FIELD, "ids"])
    assert result.taken == {} and result.present == {FIELD, "ids"}
    assert len(result.problems) == 2 and all("single value" in p for p in result.problems)


def test_a_field_that_appears_twice_is_left_alone(tmp_path):
    result, _ = blank(tmp_path, '{"metadata": {"generated_at": "a", "generated_at": "b"}}')
    assert result.taken == {} and "more than once" in result.problems[0]
    result, _ = blank(tmp_path, '{"metadata": {"generated_at": "a"}, "metadata": {"generated_at": "b"}}')
    assert result.taken == {} and "more than once" in result.problems[0]


def test_a_problem_with_one_field_does_not_stop_the_others(tmp_path):
    result, copy = blank(tmp_path, '{"metadata": {"generated_at": "a"}, "ids": [1]}', [FIELD, "ids"])
    assert result.taken == {FIELD: "a"} and len(result.problems) == 1
    assert copy == b'{"metadata": {"generated_at": ""}, "ids": [1]}'


def test_a_long_text_is_not_a_date_or_an_id(tmp_path):
    ok, _ = blank(tmp_path, '{"metadata": {"generated_at": "%s"}}' % ("x" * 2048))
    assert ok.taken
    result, _ = blank(tmp_path, '{"metadata": {"generated_at": "%s"}}' % ("x" * 2049))
    assert result.taken == {} and "2048" in result.problems[0]


def test_a_large_file_needs_little_memory(tmp_path):
    """Uploads run in containers with a small memory limit: neither the size of the file nor a text full
    of escapes (JSON inside JSON) may need memory of its own."""
    source = tmp_path / "big.json"
    with open(source, "wb") as handle:
        handle.write(b'{"metadata": {"generated_at": "2026-12-21"}, "rows": [' + b'{"a": "b", "c": [1, 2]}, ' * 200_000)
        handle.write(b'0], "embedded": "' + b'\\"' * 4_000_000 + b'"}')
    script = ("import resource, sys; from akoflow_upload import per_run; "
              "peak = lambda: resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024; before = peak(); "
              "taken = per_run.blank(sys.argv[1], sys.argv[2], ['metadata.generated_at']).taken; "
              "print(len(taken), peak() - before)")
    done = subprocess.run([sys.executable, "-c", script, str(source), str(tmp_path / "copy" / "big.json")],
                          capture_output=True, text=True, cwd=ROOT, check=True)
    taken, megabytes = map(int, done.stdout.split())
    size = source.stat().st_size // 2 ** 20
    assert taken == 1 and megabytes < size + 20, f"{megabytes} MB for a file of {size} MB"


# --------------------------------------------------------------------------- against the json module
def random_value(rng, depth):
    kind = rng.randrange(8 if depth else 5)
    if kind == 0:
        return "".join(rng.choice('ab"\\/{}[]:, é\n\t\u2028😀') for _ in range(rng.randrange(9)))
    if kind == 1:
        return rng.choice([0, -1, 10 ** 20, 1.5, -2.5e-9, float("inf"), 1e22])
    if kind in (2, 3):
        return rng.choice([True, False, None])
    if kind == 4:
        return DATE
    if kind == 5:
        return [random_value(rng, depth - 1) for _ in range(rng.randrange(4))]
    keys = rng.sample(["a", "b", "metadata", 'q"', "é", "", "generated_at", "x y"], rng.randrange(5))
    return {key: random_value(rng, depth - 1) for key in keys}


def places(node, path=()):
    for key, value in node.items():
        if key and "." not in key:
            if isinstance(value, dict):
                yield from places(value, path + (key,))
            elif not isinstance(value, list):
                yield path + (key,), value


def test_random_documents_agree_with_the_json_module(tmp_path):
    rng, checked = random.Random(20261224), 0
    for _ in range(1500):
        document = random_value(rng, 4)
        if not isinstance(document, dict):
            continue
        style = rng.choice([{"indent": 2}, {}, {"separators": (",", ":")}, {"indent": 1, "separators": (" ,", " : ")}])
        text = json.dumps(document, ensure_ascii=rng.random() < 0.5, **style)
        options = list(places(document))
        if not options:
            continue
        picked = rng.sample(options, min(len(options), rng.randrange(1, 4)))
        result, copy = blank(tmp_path, text, [".".join(path) for path, _ in picked])
        expected = json.loads(text)
        for path, value in picked:
            node = expected
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = "" if isinstance(value, str) else None
        assert json.loads(copy if copy is not None else text) == expected and result.problems == []
        checked += 1
    assert checked > 200


# --------------------------------------------------------------------------- whole uploads
D1, D2 = "2026-12-21T11:08:13.123456+00:00", "2026-12-21T11:44:03.527418+00:00"


def results(date, risk=0.25, **metadata):
    return json.dumps({"metadata": {"generated_at": date, **metadata}, "cells": [{"risk": risk}]}, indent=2)


@pytest.fixture
def upload(tmp_path, monkeypatch):
    """upload(files, *options) -> the run view. Every call is one run with its own workspace and destination."""
    count = itertools.count(1)

    def run(files, *options, fields=(FIELD,), config=None, code=0, view=True):
        run.dest = tmp_path / f"dest-{next(count)}"
        run.workspace = tmp_path / run.dest.name.replace("dest", "run")
        for name, text in files.items():
            path = run.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        monkeypatch.chdir(run.workspace)
        settings = {"serialization": {"per_run_fields": {"*.json": list(fields)}}, **(config or {})}
        assert local(run.dest, *options, env={"AKOFLOW_UPLOAD_CONFIG": yaml.safe_dump(settings)}) == code
        return read_pointer(run.workspace) if code == 0 and view else None

    return run


def test_the_second_run_points_to_the_first_file_and_keeps_its_own_date(upload, hub):  # noqa: F811
    first, first_dest = upload({"hazard.json": results(D1)}, *with_hub(hub.url)), upload.dest
    second = upload({"hazard.json": results(D2)}, *with_hub(hub.url))
    one, two = by_path(first)["hazard.json"], by_path(second)["hazard.json"]
    stored = results(D1).replace(D1, "").encode()
    assert (first_dest / "hazard.json").read_bytes() == stored
    assert one["sha256"] == two["sha256"] == sha(stored) and one["size"] == two["size"] == len(stored)
    assert (one["stored"], two["stored"]) == ("uploaded", "reused") and two["uri"] == one["uri"]
    assert not (upload.dest / "hazard.json").exists()
    # what was taken out is in each run's own record, with the SHA-256 of that run's own file
    assert (first["per_run_values"], second["per_run_values"]) == ([D1], [D2])
    assert one["per_run"] == {"sha256": sha(results(D1).encode()), "fields": {FIELD: 0}}
    assert two["per_run"] == {"sha256": sha(results(D2).encode()), "fields": {FIELD: 0}}
    assert (one["role"], two["role"]) == ("derived", "derived")
    assert hub.uploads[second["upload_id"]]["per_run_values"] == [D2]
    # the workspace is left alone: later activities read the file with its date
    assert (upload.workspace / "hazard.json").read_text(encoding="utf-8") == results(D2)


@pytest.mark.parametrize("driver", ["local", "s3", "gcs", "dataverse"])
def test_every_destination_gets_one_blank_copy(tmp_path, monkeypatch, hub, dv, driver):  # noqa: F811
    s3, gcs, dest = FakeS3(), FakeGCS(), tmp_path / "dest"

    def run(name, date):
        (tmp_path / name).mkdir()
        (tmp_path / name / "hazard.json").write_text(results(date), encoding="utf-8")
        monkeypatch.chdir(tmp_path / name)
        config = {**(dv_config(dv) if driver == "dataverse" else {}), "selection": {"include": ["hazard.json"]},
                  "serialization": {"per_run_fields": {"*.json": [FIELD]}}, "hub": {"url": hub.url},
                  "provenance": {"workflow_id": "wf-test"}}
        where = {"local": dest / name, "s3": f"s3://lab-bucket/{name}", "gcs": f"gs://lab-data/{name}"}.get(driver)
        assert main(["--destination", str(where)] if where else [],
                    env={"DATAVERSE_API_TOKEN": API_TOKEN, "AKOFLOW_UPLOAD_CONFIG": json.dumps(config)},
                    clients={"s3": s3, "gcs": gcs, "gcs_exceptions": gcs_exceptions()}) == 0
        return by_path(read_pointer(tmp_path / name))["hazard.json"]

    one, two = run("run-1", D1), run("run-2", D2)
    if driver == "dataverse":
        stored = [f["dataFile"]["md5"] for d in dv.datasets.values() for f in d["files"] if f["label"] == "hazard.json"]
    else:
        copies = ([path.read_bytes() for path in dest.rglob("hazard.json")] if driver == "local" else
                  [o["data"] for key, o in {"s3": s3, "gcs": gcs}[driver].objects.items() if key.endswith("hazard.json")])
        stored = [hashlib.md5(data).hexdigest() for data in copies]
    assert stored == [hashlib.md5(results("").encode()).hexdigest()]
    assert (one["stored"], two["stored"], two["uri"]) == ("uploaded", "reused", one["uri"])


def test_a_different_result_is_still_a_different_file(upload, hub):  # noqa: F811
    upload({"hazard.json": results(D1)}, *with_hub(hub.url))
    second = upload({"hazard.json": results(D2, risk=0.26)}, *with_hub(hub.url))
    assert by_path(second)["hazard.json"]["stored"] == "uploaded"


def test_without_the_option_every_byte_is_uploaded(upload, hub):  # noqa: F811
    for date in (D1, D2):
        view = upload({"hazard.json": results(date)}, *with_hub(hub.url), config={"serialization": {}})
        entry = by_path(view)["hazard.json"]
        assert (entry["stored"], entry["role"]) == ("uploaded", "data")
        assert "per_run" not in entry and "per_run_values" not in view
        assert (upload.dest / "hazard.json").read_text(encoding="utf-8") == results(date)


def test_each_different_value_is_listed_once(upload):
    """Dates and run ids are stored once per upload; files hold their position in the list."""
    view = upload({"a.json": results(D1, run="run-42"), "b.json": results(D2, run="run-42"),
                   "c.json": results(D1, run="run-42", risk=1), "d.txt": D1},
                  fields=[FIELD, "metadata.run"])
    values, files = view["per_run_values"], by_path(view)
    assert sorted(values) == sorted([D1, D2, "run-42"])
    assert {name: {f: values[at] for f, at in files[name]["per_run"]["fields"].items()} for name in ("a.json", "b.json", "c.json")} \
        == {"a.json": {FIELD: D1, "metadata.run": "run-42"}, "b.json": {FIELD: D2, "metadata.run": "run-42"},
            "c.json": {FIELD: D1, "metadata.run": "run-42"}}
    assert "per_run" not in files["d.txt"]


@pytest.mark.parametrize("archive", ["zip", "tar"])
def test_archives_hold_the_blank_copies_so_they_are_reused_too(upload, hub, archive):  # noqa: F811
    options = ["--set", f"packaging.archive={archive}", *with_hub(hub.url)]
    files = {"hazard.json": results(D1), "catalog.csv": "a,b\n1,2\n"}
    first, name = upload(files, *options), f"data.{archive}"
    opened = zipfile.ZipFile(upload.dest / name) if archive == "zip" else tarfile.open(upload.dest / name)
    read = opened.read if archive == "zip" else lambda member: opened.extractfile(member).read()
    assert read("hazard.json") == results(D1).replace(D1, "").encode() and read("catalog.csv") == b"a,b\n1,2\n"
    second = upload(dict(files, **{"hazard.json": results(D2)}), *options)
    entry = by_path(second)[name]
    assert entry["stored"] == "reused" and entry["sha256"] == by_path(first)[name]["sha256"]
    members = {m["path"]: m for m in entry["contains"]}
    assert members["hazard.json"]["per_run"] == {"sha256": sha(results(D2).encode()), "fields": {FIELD: 0}}
    assert second["per_run_values"] == [D2] and "per_run" not in members["catalog.csv"]


def test_files_compressed_one_by_one_keep_their_values(upload, hub):  # noqa: F811
    options = ["--set", "packaging.compression=gzip", *with_hub(hub.url)]
    upload({"hazard.json": results(D1) + " " * 5000}, *options)
    assert gzip.decompress((upload.dest / "hazard.json.gz").read_bytes()).strip() == results(D1).replace(D1, "").encode()
    second = upload({"hazard.json": results(D2) + " " * 5000}, *options)
    entry = by_path(second)["hazard.json.gz"]
    assert entry["stored"] == "reused" and second["per_run_values"] == [D2]
    assert entry["per_run"]["fields"] == {FIELD: 0}


def test_the_entry_keeps_the_path_of_the_workspace_file(upload):
    view = upload({"out/hazard.json": results(D1)}, "--source-dir", "out")
    assert "out/hazard.json" in by_path(view)
    view = upload({"out/hazard.json": results(D1)}, "--source-dir", "out", "--set", "packaging.archive=tar")
    assert [m["path"] for m in by_path(view)["data.tar"]["contains"]] == ["out/hazard.json"]


def test_content_addressed_storage_deduplicates_without_a_hub(upload, tmp_path):
    options = ["--layout", "content-addressed", "--destination", str(tmp_path / "shared")]
    upload({"hazard.json": results(D1)}, *options)
    second = upload({"hazard.json": results(D2)}, *options)
    assert by_path(second)["hazard.json"]["stored"] == "already-present" and second["per_run_values"] == [D2]


def test_the_manifest_tells_what_was_taken_out(upload):
    upload({"hazard.json": results(D1), "notes.txt": "x"})
    manifest = load_manifest()
    original = {"path": "hazard.json", "sha256": sha(results(D1).encode())}
    item = objects_by_path(manifest)["hazard.json"]
    assert item["role"] == "blanked" and item["derived_from"] == {**original, "operation": "blank-per-run-fields"}
    assert item["per_run"] == {"sha256": original["sha256"], "values": {FIELD: D1}}
    source = {f["path"]: f for f in manifest["files"]}["hazard.json"]
    assert (source["sha256"], source["size"]) == (original["sha256"], len(results(D1).encode()))
    assert source["original_uploaded"] is False and [s["object"] for s in source["stored_as"]] == ["hazard.json"]
    assert source["transformations"] == [{"operation": "blank-per-run-fields", "output": "hazard.json", "fields": [FIELD]}]


def test_the_date_is_not_lost_when_the_hub_cannot_be_reached(upload):
    """AkôFlow clears the workspace after the run, so the manifest beside the data must know it too."""
    view = upload({"hazard.json": results(D1)}, *with_hub("http://127.0.0.1:9"))
    assert view["hub"]["status"] == "failed"
    stored = json.loads((upload.dest / "akoflow-upload-manifest.json").read_text(encoding="utf-8"))
    assert objects_by_path(stored)["hazard.json"]["per_run"] == {"sha256": sha(results(D1).encode()), "values": {FIELD: D1}}


def test_every_matching_pattern_counts(upload):
    config = {"serialization": {"per_run_fields": {"*.json": [FIELD], "gaps.json": ["metadata.run"], "maps": ["x"]}}}
    view = upload({"gaps.json": results(D1, run="run-1"), "zones.json": results(D2, run="run-1")}, config=config)
    files = by_path(view)
    assert set(files["gaps.json"]["per_run"]["fields"]) == {FIELD, "metadata.run"}
    assert set(files["zones.json"]["per_run"]["fields"]) == {FIELD}


def test_later_settings_replace_the_whole_mapping(upload):
    """Like columns and units: an activity's own setting is not mixed with that of a shared file."""
    config = {"serialization": {"per_run_fields": {"*.json": ["metadata.run"]}}}
    view = upload({"a.json": results(D1, run="run-1")}, "--set", 'serialization.per_run_fields={"*.json": ["%s"]}' % FIELD,
                  config=config)
    assert set(by_path(view)["a.json"]["per_run"]["fields"]) == {FIELD}


# --------------------------------------------------------------------------- nothing gets lost silently
def test_files_it_cannot_change_are_uploaded_as_they_are_with_a_warning(upload, capsys):
    odd = {"lines.json": '{"a": 1}\n{"a": 2}\n', "object.json": '{"metadata": {"generated_at": {"day": 1}}}'}
    view = upload({**odd, "ok.json": results(D1)})
    for name, text in odd.items():
        assert (upload.dest / name).read_text(encoding="utf-8") == text
        assert by_path(view)[name]["role"] == "data"
    warnings = [w for w in load_manifest()["warnings"] if "per_run_fields" in w]
    assert len(warnings) == 2 and any("lines.json" in w for w in warnings) and any("object.json" in w for w in warnings)
    log = capsys.readouterr().err
    assert all(w in log for w in warnings) and "1 value taken out of 1 file" in log


def test_a_field_that_no_file_has_is_reported_once(upload):
    upload({"a.json": results(D1), "b.json": '{"x": 1}', "c.json": '{"metadata": {"generated_at": ""}}'},
           fields=[FIELD, "metadata.generatedAt"])
    warnings = [w for w in load_manifest()["warnings"] if "per_run_fields" in w]
    assert len(warnings) == 1 and "metadata.generatedAt" in warnings[0] and "*.json" in warnings[0]


def test_nothing_is_uploaded_when_the_file_could_not_be_rebuilt(upload, monkeypatch, capsys):
    monkeypatch.setattr(pipeline.per_run, "restored_sha256", lambda path, taken: "0" * 64)
    upload({"hazard.json": results(D1)}, code=1)
    assert not upload.dest.exists() or not any(upload.dest.iterdir())
    assert "hazard.json" in capsys.readouterr().err


def test_dry_run_shows_what_would_be_taken_out(upload, capsys):
    upload({"hazard.json": results(D1)}, "--dry-run", view=False)
    plan = load_manifest("akoflow-upload-manifest.plan.json")
    assert objects_by_path(plan)["hazard.json"]["per_run"]["values"] == {FIELD: D1}
    assert not upload.dest.exists() and "1 value taken out of 1 file" in capsys.readouterr().err


@pytest.mark.parametrize("fields, message", [
    (["*.json"], "must be dict"), ({5: [FIELD]}, "must be str"), ({"*.json": FIELD}, "must be list"), ({"*.json": []}, "names no field"),
    ({"*.json": [""]}, "not a field name"), ({"*.json": ["metadata..x"]}, "not a field name"), ({"*.json": [5]}, "must be str"),
    ({"*.json": ["login.api_key"]}, "looks like a secret"), ({"/etc/*.json": [FIELD]}, "inside the source directory"),
])
def test_wrong_settings_are_refused_before_anything_runs(upload, capsys, fields, message):
    upload({"hazard.json": results(D1)}, config={"serialization": {"per_run_fields": fields}}, code=2)  # YAML: 5 stays a number
    assert message in capsys.readouterr().err and not upload.dest.exists()


def test_a_file_name_may_look_like_a_secret(upload):
    view = upload({"token_counts.json": results(D1)}, config={"serialization": {"per_run_fields": {"token_*.json": [FIELD]}}})
    assert view["per_run_values"] == [D1]


def test_the_values_need_a_record_so_the_manifest_must_be_stored(upload, capsys):
    """Without the stored manifest there is no upload record either: the dates would be nowhere."""
    upload({"hazard.json": results(D1)}, "--set", "provenance.upload_manifest=false", code=2)
    assert "upload_manifest" in capsys.readouterr().err


def test_verify_compares_the_workspace_file_with_the_original(upload):
    upload({"hazard.json": results(D1)})
    check = ["verify", "--manifest", "akoflow-upload-manifest.json", "--source-dir", "."]
    assert main(check, env={}) == 0
    (upload.workspace / "hazard.json").write_text(results(D2), encoding="utf-8")
    assert main(check, env={}) == 1
