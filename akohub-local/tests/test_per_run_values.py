"""Values that change with every run (contract §4 ``per_run``): the uploader takes them out of the files, so equal
results are one stored file. The record holds each value once, its files hold positions; the hub answers with the
values themselves."""
from __future__ import annotations

import unittest

from akohub_local.validate import validate_record
from tests.support import HubTestCase, file_entry, record, sha

D1, D2 = "2026-12-21T11:08:13.123456+00:00", "2026-12-21T11:44:03.527418+00:00"
FIELD = "metadata.generated_at"
FROM_UP1 = {"via": "hub", "upload_id": "up-1", "run_key": "run-1"}


def per_run(own="own", **fields):
    return {"sha256": sha(own), "fields": {name.replace("__", "."): at for name, at in fields.items()}}


def dated(path, content, at, own="own", **extra):
    return file_entry(path, content, role="derived", per_run=per_run(own, metadata__generated_at=at), **extra)


def archive(at, **extra):
    members = [{"path": "zones.json", "sha256": sha("zones"), "size": 5, "per_run": per_run("own", metadata__generated_at=at)},
               {"path": "catalog.csv", "sha256": sha("catalog"), "size": 7}]
    return file_entry("data.tar", "tar", role="archive", contains=members, **extra)


class Rules(unittest.TestCase):
    def problems(self, files, values=(D1, "run-7")):
        return validate_record(record(files=files, per_run_values=list(values)))

    def test_a_record_with_values_is_valid(self):
        both = file_entry("b.json", "b", role="derived", per_run=per_run("b2", metadata__generated_at=0, run_id=1))
        self.assertEqual(self.problems([dated("a.json", "a", 0), both, archive(1)]), [])

    def test_wrong_values(self):
        for values in ([""], [5], ["x" * 2049], ["two\nlines"], "text", {"0": D1}, [None]):
            with self.subTest(values=values):
                rec = record(files=[file_entry("a", "A")], per_run_values=values)
                self.assertTrue(any(e.startswith("per_run_values") for e in validate_record(rec)), validate_record(rec))

    def test_wrong_positions_and_shapes(self):
        good = per_run("own", metadata__generated_at=0)
        for bad in (dict(good, fields={FIELD: 2}), dict(good, fields={FIELD: -1}), dict(good, fields={FIELD: True}),
                    dict(good, fields={FIELD: D1}), dict(good, fields={}), dict(good, fields=[0]), dict(good, fields={"": 0}),
                    dict(good, sha256="abc"), {"fields": {FIELD: 0}}, dict(good, date=D1), [], "x"):
            with self.subTest(per_run=bad):
                alone = self.problems([file_entry("a.json", "a", role="derived", per_run=bad)])
                self.assertTrue(alone and all(e.startswith("files[0].per_run") for e in alone), alone)
                inside = archive(0)
                inside["contains"][0]["per_run"] = bad
                errors = self.problems([inside])
                self.assertTrue(errors and all(e.startswith("files[0].contains[0].per_run") for e in errors), errors)

    def test_only_for_files_that_the_uploader_changed(self):
        """Their role is derived (contract §4)."""
        problems = self.problems([dict(dated("a.json", "a", 0), role="data")])
        self.assertEqual(len(problems), 1)
        self.assertIn("role derived", problems[0])

    def test_positions_need_a_list(self):
        rec = record(files=[dated("a.json", "a", 0)])
        self.assertTrue(any("per_run" in e for e in validate_record(rec)))


class Answers(HubTestCase):
    def setUp(self):
        super().setUp()
        self.first = record("up-1", "run-1", [dated("hazard.json", "hazard", 0, "h1"), dated("zones.json", "zones", 1, "z1"),
                                              file_entry("catalog.csv", "c")],
                            created_at="2026-12-21T11:10:00Z", per_run_values=[D1, "<b>x</b>"])
        self.second = record("up-2", "run-2", [dated("hazard.json", "hazard", 0, "h2", stored="reused", reused_from=FROM_UP1,
                                                     uri="file:///hub-test/hazard.json"), archive(0)],
                             created_at="2026-12-21T11:46:00Z", per_run_values=[D2])
        self.upload(self.first)
        self.upload(self.second)

    def test_the_record_is_returned_as_posted(self):
        self.assertEqual(self.get("/api/v1/uploads/up-1").json, self.first)
        self.assertEqual(self.get("/api/v1/runs/run-1").json["uploads"], [self.first])

    def test_the_file_list_of_a_run_has_the_values(self):
        files = {f["path"]: f for f in self.get("/api/v1/runs/run-1").json["files"]}
        self.assertEqual(files["hazard.json"]["per_run"], {"sha256": sha("h1"), "values": {FIELD: D1}})
        self.assertNotIn("per_run", files["catalog.csv"])
        members = {f["path"]: f for f in self.get("/api/v1/runs/run-2").json["files"]}["data.tar"]["contains"]
        self.assertEqual([m.get("per_run") for m in members], [{"sha256": sha("own"), "values": {FIELD: D2}}, None])

    def test_later_uploads_of_a_run_keep_their_own_lists(self):
        """Position 0 means something else in every upload."""
        self.upload(record("up-3", "run-1", [dated("gaps.json", "gaps", 0, "g3"), dated("zones.json", "zones", 1, "z3")],
                           created_at="2026-12-21T11:50:00Z", per_run_values=["third", "fourth"]))
        files = {f["path"]: f["per_run"]["values"][FIELD] for f in self.get("/api/v1/runs/run-1").json["files"] if "per_run" in f}
        self.assertEqual(files, {"hazard.json": D1, "gaps.json": "third", "zones.json": "fourth"})

    def test_a_stored_file_tells_the_values_of_every_run(self):
        references = self.get(f"/api/v1/data/{sha('hazard')}").json["references"]
        self.assertEqual([(r["run_key"], r["per_run"]) for r in references],
                         [("run-1", {"sha256": sha("h1"), "values": {FIELD: D1}}),
                          ("run-2", {"sha256": sha("h2"), "values": {FIELD: D2}})])
        self.assertNotIn("per_run", self.get(f"/api/v1/data/{sha('c')}").json["references"][0])

    def test_values_and_pointers_are_kept_once(self):
        """Only the record has them; the rows of its files do not repeat them, nor the list of an archive's members."""
        with self.server.store.reading() as conn:
            rows = [r["entry"] for r in conn.execute("SELECT entry FROM refs")]
            records = [r["record"] for r in conn.execute("SELECT record FROM uploads")]
        self.assertFalse([row for row in rows if "per_run" in row or "catalog.csv" in row and "data.tar" in row])
        self.assertEqual([text.count(D1) for text in records], [1, 0])

    def test_a_location_still_moves_to_the_next_upload_that_lists_it(self):
        """That is what the hub keeps the entries of the files for."""
        self.upload(record("up-3", "run-3", [dated("hazard.json", "hazard", 0, "h3", stored="already-present")],
                           per_run_values=["third"]))
        self.upload(dict(self.first, files=self.first["files"][1:]))
        found = self.post("/api/v1/data/lookup", {"sha256": [sha("hazard")]}).json["found"][sha("hazard")]
        self.assertEqual([(x["upload_id"], x["uri"], x["storage"]["key"]) for x in found["locations"]],
                         [("up-3", "file:///hub-test/hazard.json", "hazard.json")])

    def test_pages_show_the_values(self):
        run = self.get("/o/local/wf-test/runs/run-1").text
        self.assertIn(f"{FIELD}: <span>{D1}</span>", run)  # the span keeps a date on one line
        self.assertIn(D1, run)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", run)      # escaped like everything from a record
        self.assertNotIn("<b>x</b>", run)
        self.assertIn(D2, self.get("/o/local/wf-test/runs/run-2").text)
        self.assertIn("zones.json", self.get("/o/local/wf-test/runs/run-2").text)  # inside data.tar
        data = self.get(f"/data/{sha('hazard')}").text
        self.assertTrue(D1 in data and D2 in data)
        self.assertNotIn("Values of that run", self.get(f"/data/{sha('c')}").text)

    def test_a_repost_still_works(self):
        self.assertEqual(self.upload(self.first).status, 200)
        self.assertEqual(self.get(f"/api/v1/data/{sha('hazard')}").json["references"][0]["per_run"]["values"], {FIELD: D1})
