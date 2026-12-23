"""Validation of untrusted upload records (contract §2 and §4)."""
from __future__ import annotations

import unittest

from akohub_local.validate import (MAX_CONTAINS, MAX_ERRORS, MAX_FILES, ValidationError, check_record,
                                   parse_timestamp, valid_path, validate_lookup, validate_record)
from tests.support import HubTestCase, file_entry, record, sha


def bad(test, rec, fragment):
    errors = validate_record(rec)
    test.assertTrue(any(fragment in message for message in errors), f"{fragment!r} not in {errors}")
    with test.assertRaises(ValidationError):
        check_record(rec)


def with_file(**changes):
    entry = file_entry("out/a.txt", "A")
    entry.update(changes)
    return record(files=[entry])


class RecordRules(unittest.TestCase):
    def test_valid_records(self):
        self.assertEqual(validate_record(record()), [])
        self.assertEqual(validate_record(record(driver="s3", files=[file_entry("a", "A", driver="s3")])), [])
        self.assertEqual(validate_record(record(run_id="42", run_key="42", activity_id="7")), [])
        archive = file_entry("bundle.zip", "zip", role="archive",
                             contains=[{"path": "out/a.txt", "sha256": sha("A"), "size": 1}])
        self.assertEqual(validate_record(record(files=[archive])), [])
        dv = file_entry("t.csv", "T", driver="s3", uri="doi:10.5072/FK2/ABCDEF",
                        access_url="https://dv.example.org/api/access/datafile/12",
                        storage={"driver": "dataverse", "file_id": 12, "dataset_state": "released"})
        self.assertEqual(validate_record(record(driver="s3", files=[dv])), [])
        q = file_entry("q", "Q", driver="s3", uri="s3://bucket/k%20ey?versionId=abc")
        self.assertEqual(validate_record(record(driver="s3", files=[q])), [])
        self.assertEqual(validate_record(record(files=[])), [])

    def test_schema(self):
        bad(self, record(schema="akoflow.upload-record/v2"), "schema must be exactly")
        bad(self, record(schema="akoflow.metadata-uploads/v1"), "run view")
        self.assertEqual(len(validate_record([record()])), 1)

    def test_ids(self):
        bad(self, record(upload_id="../etc/passwd"), "upload_id")
        bad(self, record(run_key=""), "run_key")
        bad(self, record(workflow_id="a" * 201), "workflow_id")
        bad(self, record(workflow_id=None), "workflow_id")
        bad(self, record(run_id="r1", run_key="r2"), "run_key must equal run_id")
        bad(self, record(activity_id="<x>"), "activity_id")
        bad(self, record(activity_name="a\x00b"), "activity_name")
        bad(self, record(created_at="2026-12-19T10:15:02"), "created_at")
        bad(self, record(created_at="yesterday"), "created_at")

    def test_hex(self):
        bad(self, with_file(sha256="A" * 64), "sha256")
        bad(self, with_file(sha256="a" * 63), "sha256")
        bad(self, with_file(sha256="g" * 64), "sha256")
        rec = record()
        rec["manifest"]["sha256"] = "XYZ"
        bad(self, rec, "manifest.sha256")

    def test_paths(self):
        for path in ("../x", "a/../b", "/abs", "a//b", "./a", "a/.", "a\\b", "a\x00b", "a\nb", "", "C:/x",
                     "a/" * 600):
            bad(self, with_file(path=path), "path")
        self.assertTrue(valid_path("out/sub dir/ünï.txt"))

    def test_duplicate_path_and_size_mismatch(self):
        bad(self, record(files=[file_entry("a", "A"), file_entry("a", "B")]), "appears twice")
        bad(self, record(files=[file_entry("a", "A"), file_entry("b", "A", size=5)]), "two different sizes")

    def test_size_role_stored_verified(self):
        bad(self, with_file(size=-1), "size")
        bad(self, with_file(size=True), "size")
        bad(self, with_file(size="1"), "size")
        bad(self, with_file(role="code"), "role")
        bad(self, with_file(stored="copied"), "stored")
        bad(self, with_file(verified="maybe"), "verified")
        bad(self, with_file(public="yes"), "public")
        bad(self, with_file(media_type="<b>"), "media_type")
        entry = file_entry("a", "A")
        del entry["uri"]
        bad(self, record(files=[entry]), "missing uri")

    def test_uris(self):
        bad(self, with_file(uri="ftp://host/x"), "scheme")
        bad(self, with_file(uri="S3://bucket/x"), "scheme")
        bad(self, with_file(uri="javascript:alert(1)"), "scheme")
        bad(self, with_file(uri="https://user:pw@host/x"), "userinfo")
        bad(self, with_file(uri="s3://bucket/a b"), "whitespace")
        bad(self, with_file(uri="s3://bucket/a%zz"), "percent")
        bad(self, with_file(uri="s3://bucket/a#frag"), "fragment")
        bad(self, with_file(uri="https://host/x?foo=1"), "query keys")
        bad(self, with_file(uri="s3:///nobucket"), "no host")
        bad(self, with_file(uri="doi:not-a-doi"), "DOI")
        bad(self, with_file(uri="file://remote-host/x"), "remote host")
        bad(self, with_file(uri="https://h/" + "x" * 2050), "2048")

    def test_file_uri_only_for_local_driver(self):
        s3_file = file_entry("a", "A", driver="s3", uri="file:///data/a")
        bad(self, record(driver="s3", files=[s3_file]), "local driver")
        # a file reused through the hub from a local location keeps that location's storage.driver
        reused = file_entry("a", "A", stored="reused", uri="file:///data/a")
        self.assertEqual(validate_record(record(driver="s3", files=[reused])), [])
        rec = record(driver="s3")
        rec["manifest"]["uri"] = "file:///x/manifest.json"
        bad(self, rec, "manifest.uri")

    def test_access_url(self):
        signed = ("https://b.s3.amazonaws.com/k?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=abc",
                  "https://storage.googleapis.com/b/k?X-Goog-Signature=abc",
                  "https://h/k?Signature=abc", "https://h/k?token=abc", "https://h/k?versionId=1&TOKEN=x")
        for url in signed:
            bad(self, with_file(access_url=url), "signed")
        bad(self, with_file(access_url="s3://bucket/k"), "scheme")
        bad(self, with_file(access_url="javascript:alert(1)"), "scheme")
        bad(self, with_file(access_url="https://u@h/k"), "userinfo")
        self.assertEqual(validate_record(with_file(access_url="https://h/api/access/datafile/1?version=2")), [])

    def test_secrets(self):
        bad(self, with_file(storage={"driver": "local", "secret_access_key": "x"}), "secret")
        bad(self, with_file(storage={"driver": "local", "password": "x"}), "secret")
        bad(self, with_file(storage={"driver": "local", "nested": {"a": 1}}), "scalar")
        rec = record()
        rec["source"]["access_key"] = "AKIA"
        bad(self, rec, "secret")
        rec = record()
        rec["source"]["bucket"] = "b"   # not a local key
        bad(self, rec, "not a known key")
        rec = record(driver="s3")
        rec["source"]["endpoint"] = "http://user:pw@minio:9000"
        bad(self, rec, "userinfo")
        rec = record()
        rec["source"]["driver"] = "ftp"
        bad(self, rec, "source.driver")

    def test_reused_from(self):
        bad(self, with_file(reused_from={"via": "hub", "upload_id": None, "run_key": None}), "only allowed")
        entry = file_entry("a", "A", stored="reused")
        entry["verified"] = "checksum"
        bad(self, record(files=[entry]), "must be none")
        entry = file_entry("a", "A", stored="reused", reused_from={"via": "magic", "upload_id": None, "run_key": None})
        bad(self, record(files=[entry]), "via")
        entry = file_entry("a", "A", stored="reused", reused_from={"via": "hub", "upload_id": "<x>", "run_key": None})
        bad(self, record(files=[entry]), "upload_id")

    def test_contains(self):
        bad(self, with_file(contains=[{"path": "x", "sha256": sha("x"), "size": 1}]), "only allowed for role archive")
        bad(self, with_file(role="archive", contains=[{"path": "../x", "sha256": sha("x"), "size": 1}]), "path")
        bad(self, with_file(role="archive", contains=[{"path": "x", "sha256": "bad", "size": 1}]), "sha256")

    def test_too_many_files(self):
        files = [file_entry(f"f{i}", "A") for i in range(MAX_FILES + 1)]
        bad(self, record(files=files), str(MAX_FILES))

    def test_error_list_is_capped(self):
        files = [file_entry(f"../f{i}", "A") for i in range(200)]
        self.assertEqual(len(validate_record(record(files=files))), 200)   # the function: all of them
        with self.assertRaises(ValidationError) as ctx:
            check_record(record(files=files))                              # the server: capped
        self.assertEqual(len(ctx.exception.errors), MAX_ERRORS)
        self.assertIn("150 more errors not shown", ctx.exception.errors[-1])

    def test_lookup_rules(self):
        self.assertEqual(validate_lookup({"sha256": [sha("a"), sha("a")]}), [sha("a")])

    def test_timestamps_sort(self):
        self.assertLess(parse_timestamp("2026-12-19T10:15:02Z"), parse_timestamp("2026-12-19T10:15:02.5Z"))
        self.assertEqual(parse_timestamp("2026-12-19T12:15:02+02:00"), "2026-12-19T10:15:02.000000Z")


class RejectedOverHttp(HubTestCase):
    def test_400_with_details_and_nothing_stored(self):
        cases = [with_file(sha256="A" * 64), with_file(path="../../etc/passwd"),
                 with_file(uri="https://user:pw@host/x"), with_file(access_url="https://h/k?X-Amz-Signature=1"),
                 record(driver="s3", files=[file_entry("a", "A", driver="s3", uri="file:///etc/passwd")]),
                 record(schema="nope"), {"not": "a record"}, []]
        for rec in cases:
            resp = self.post("/api/v1/uploads", rec)
            self.assertEqual(resp.status, 400, rec)
            self.assertIn("error", resp.json)
        resp = self.post("/api/v1/uploads", with_file(path="../x"))
        self.assertTrue(any("path" in d for d in resp.json["details"]))
        self.assertEqual(self.get("/api/v1/stats").json["uploads"], 0)

    def test_20000_files_accepted_20001_rejected(self):
        files = [file_entry(f"d/f{i}", f"c{i}") for i in range(MAX_FILES)]
        resp = self.upload(record(files=files), expect=(201,))
        self.assertEqual(resp.json["referenced"], MAX_FILES)
        files.append(file_entry("d/extra", "extra"))
        resp = self.post("/api/v1/uploads", record("up-2", "run-2", files))
        self.assertEqual(resp.status, 400)
        self.assertIn(str(MAX_FILES), resp.json["details"][0])


class ExportedFunction(unittest.TestCase):
    """``validate_record(record) -> list[str]`` is the uploader's parity-check entry point."""

    def test_errors_carry_the_entry_index_and_dropping_them_makes_the_record_valid(self):
        files = [file_entry("ok/0", "0"), file_entry("../bad1", "1"), file_entry("ok/2", "2"),
                 file_entry("ok/3", "3", access_url="https://h/k?X-Amz-Signature=x"), file_entry("ok/4", "4")]
        errors = validate_record(record(files=files))
        bad_indexes = {int(m.group(1)) for m in (__import__("re").match(r"files\[(\d+)\]", e) for e in errors) if m}
        self.assertEqual(bad_indexes, {1, 3})
        self.assertTrue(all(e.startswith("files[") for e in errors), errors)
        kept = [f for i, f in enumerate(files) if i not in bad_indexes]
        self.assertEqual(validate_record(record(files=kept)), [])

    def test_contains_cap_is_10000(self):
        self.assertEqual(MAX_CONTAINS, 10_000)
        members = [{"path": f"m/{i}", "sha256": sha(str(i)), "size": 1} for i in range(MAX_CONTAINS)]
        archive = file_entry("a.zip", "zip", role="archive", contains=members)
        self.assertEqual(validate_record(record(files=[archive])), [])
        archive["contains"].append({"path": "m/extra", "sha256": sha("x"), "size": 1})
        self.assertEqual(validate_record(record(files=[archive])),
                         [f"files[0].contains has more than {MAX_CONTAINS} members"])

    def test_never_raises_on_arbitrary_json(self):
        import random
        rng = random.Random(5)
        junk = [None, True, 0, -1, 1.5, "", "x", [], {}, [None], {"a": {"b": []}}, "A" * 3000, "\u0000", 2**70]
        base = record(files=[file_entry("a", "A"), file_entry("z.zip", "Z", role="archive",
                                                                contains=[{"path": "m", "sha256": sha("m"), "size": 1}])])
        for value in junk:
            self.assertIsInstance(validate_record(value), list)
        for _ in range(3000):
            rec = record(files=[dict(f) for f in base["files"]])
            target = rng.choice([rec, rec["source"], rec["manifest"], rec["files"][0], rec["files"][1],
                                 rec["files"][1]["contains"][0]])
            target[rng.choice(list(target) + ["extra"])] = rng.choice(junk)
            result = validate_record(rec)
            self.assertIsInstance(result, list)
            self.assertTrue(all(isinstance(m, str) for m in result))

    def test_import_safe(self):
        import os
        import subprocess
        import sys
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = ("import sys; sys.path.insert(0, sys.argv[1]); before = set(sys.modules); "
                "from akohub_local.validate import validate_record; "
                "new = set(sys.modules) - before; "
                "bad = [m for m in new if m.split('.')[0] in ('sqlite3', 'http', 'socket', 'threading', 'socketserver')"
                " or m in ('akohub_local.server', 'akohub_local.store', 'akohub_local.pages')]; "
                "assert not bad, bad; print(validate_record({}))")
        out = subprocess.run([sys.executable, "-I", "-c", code, root], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("schema must be exactly", out.stdout)
