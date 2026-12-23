"""API (contract §6): every endpoint, auth, idempotency, ordering, run grouping, stats."""
from __future__ import annotations

from akohub_local import __version__
from tests.support import HubTestCase, file_entry, record, sha


class HealthAndRouting(HubTestCase):
    def test_health(self):
        resp = self.get("/api/v1/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.json, {"status": "ok", "version": __version__})
        self.assertEqual(__version__, "0.1.0")
        self.assertTrue(resp.headers["Content-Type"].startswith("application/json"))

    def test_unknown_endpoint_and_wrong_method(self):
        self.assertEqual(self.get("/api/v1/nope").status, 404)
        resp = self.get("/api/v1/uploads")
        self.assertEqual(resp.status, 405)
        self.assertEqual(resp.headers["Allow"], "POST")
        self.assertEqual(self.post("/api/v1/stats", {}).status, 405)
        self.assertEqual(self.request("DELETE", "/api/v1/uploads/x").status, 405)
        self.assertEqual(self.get("/api/v1/data/lookup").status, 405)  # lookup is POST only

    def test_empty_stats(self):
        self.assertEqual(self.get("/api/v1/stats").json, {
            "workflows": 0, "runs": 0, "uploads": 0, "file_references": 0, "unique_files": 0,
            "bytes_referenced": 0, "bytes_stored": 0})


class Auth(HubTestCase):
    token = "s3cr3t-test-token"

    def test_health_needs_no_token(self):
        self.assertEqual(self.get("/api/v1/health", auth=False).status, 200)

    def test_401_without_or_with_wrong_token(self):
        for path, method, body in (("/api/v1/stats", "GET", None),
                                   ("/api/v1/data/lookup", "POST", {"sha256": [sha("a")]}),
                                   ("/api/v1/uploads", "POST", record()),
                                   ("/api/v1/uploads/x", "GET", None),
                                   ("/api/v1/runs/x", "GET", None),
                                   ("/api/v1/data/" + sha("a"), "GET", None),
                                   ("/api/v1/does-not-exist", "GET", None)):
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic czNjcjN0"},
                            {"Authorization": self.token}):
                resp = self.request(method, path, body, headers=headers, auth=False)
                self.assertEqual(resp.status, 401, (path, headers))
                self.assertIn("Bearer", resp.headers["WWW-Authenticate"])
        self.assertEqual(self.get("/api/v1/stats").json["uploads"], 0)  # nothing was stored by the 401s

    def test_valid_token_works(self):
        self.upload(record(), expect=(201,))
        self.assertEqual(self.get("/api/v1/stats").json["uploads"], 1)
        self.assertEqual(self.get("/api/v1/stats", headers={"Authorization": f"bearer {self.token}"}).status, 200)

    def test_pages_need_no_token(self):
        self.upload(record())
        self.assertEqual(self.get("/", auth=False).status, 200)
        self.assertEqual(self.get("/o/local/wf-test", auth=False).status, 200)


class Uploads(HubTestCase):
    def test_post_get_and_idempotent_repost(self):
        rec = record(files=[file_entry("a.txt", "A"), file_entry("b.txt", "B")])
        first = self.upload(rec, expect=(201,))
        self.assertEqual(first.json, {"upload_id": rec["upload_id"], "run_key": rec["run_key"],
                                      "registered": 2, "referenced": 2})
        got = self.get(f"/api/v1/uploads/{rec['upload_id']}")
        self.assertEqual(got.status, 200)
        self.assertEqual(got.json, rec)
        stats = self.get("/api/v1/stats").json
        lookup = self.post("/api/v1/data/lookup", {"sha256": [sha("A")]}).json
        again = self.upload(rec, expect=(200,))
        self.assertEqual(again.json, first.json)
        self.assertEqual(self.get("/api/v1/stats").json, stats)
        self.assertEqual(self.post("/api/v1/data/lookup", {"sha256": [sha("A")]}).json, lookup)
        self.assertEqual(self.get(f"/api/v1/uploads/{rec['upload_id']}").json, rec)

    def test_repost_with_changes_replaces(self):
        rec = record(files=[file_entry("a.txt", "A"), file_entry("b.txt", "B")])
        self.upload(rec)
        rec["files"] = [file_entry("c.txt", "C")]
        resp = self.upload(rec, expect=(200,))
        self.assertEqual(resp.json["registered"], 1)
        self.assertEqual(resp.json["referenced"], 1)
        stats = self.get("/api/v1/stats").json
        self.assertEqual((stats["uploads"], stats["file_references"], stats["unique_files"]), (1, 1, 1))
        self.assertEqual(self.post("/api/v1/data/lookup", {"sha256": [sha("A"), sha("C")]}).json["found"].keys(),
                         {sha("C")})
        self.assertEqual(self.get(f"/api/v1/data/{sha('A')}").status, 404)

    def test_replaced_location_is_handed_to_the_next_upload_listing_it(self):
        shared = file_entry("a.txt", "A", uri="file:///hub-test/shared/a.txt")
        self.upload(record("up-1", "run-1", [shared]))
        self.upload(record("up-2", "run-2", [dict(shared, stored="already-present")]))
        loc = self.post("/api/v1/data/lookup", {"sha256": [sha("A")]}).json["found"][sha("A")]["locations"]
        self.assertEqual([l["upload_id"] for l in loc], ["up-1"])
        self.upload(record("up-1", "run-1", [file_entry("z.txt", "Z")]))  # up-1 no longer lists it
        loc = self.post("/api/v1/data/lookup", {"sha256": [sha("A")]}).json["found"][sha("A")]["locations"]
        self.assertEqual([(l["upload_id"], l["run_key"]) for l in loc], [("up-2", "run-2")])

    def test_unknown_upload_and_run(self):
        self.assertEqual(self.get("/api/v1/uploads/nope").status, 404)
        self.assertEqual(self.get("/api/v1/runs/nope").status, 404)
        self.assertEqual(self.get("/api/v1/uploads/..%2F..").status, 404)

    def test_organization_header(self):
        self.upload(record(), headers={"X-AkoHub-Organization": "lab-42"})
        self.assertEqual(self.get("/o/lab-42/wf-test").status, 200)
        self.assertEqual(self.get("/o/local/wf-test").status, 404)
        resp = self.upload(record("up-x", "run-x"), headers={"X-AkoHub-Organization": "bad org/../"}, expect=(400,))
        self.assertIn("Organization", resp.json["error"])

    def test_run_key_of_another_workflow_conflicts(self):
        self.upload(record("up-1", "run-1", workflow_id="wf-a"))
        resp = self.upload(record("up-2", "run-1", workflow_id="wf-b"), expect=(409,))
        self.assertIn("run-1", resp.json["error"])

    def test_size_conflict_for_known_sha(self):
        self.upload(record("up-1", "run-1", [file_entry("a.txt", "A")]))
        resp = self.upload(record("up-2", "run-2", [file_entry("a.txt", "A", size=999)]), expect=(409,))
        self.assertIn("size", resp.json["error"])
        self.assertEqual(self.get("/api/v1/stats").json["uploads"], 1)  # rolled back


class Lookup(HubTestCase):
    def test_found_and_absent(self):
        self.upload(record(files=[file_entry("a.txt", "A")]))
        resp = self.post("/api/v1/data/lookup", {"sha256": [sha("A"), sha("unknown")]})
        self.assertEqual(resp.status, 200)
        found = resp.json["found"]
        self.assertEqual(list(found), [sha("A")])
        item = found[sha("A")]
        self.assertEqual((item["sha256"], item["size"]), (sha("A"), 1))
        (loc,) = item["locations"]
        self.assertEqual(set(loc), {"uri", "access_url", "driver", "public", "storage", "source", "upload_id",
                                    "run_key", "registered_at"})
        self.assertEqual(loc["driver"], "local")
        self.assertEqual(loc["source"]["driver"], "local")
        self.assertEqual(loc["upload_id"], "20261219T101500Z-00000001")
        self.assertIs(loc["public"], False)

    def test_locations_oldest_first(self):
        # registered later but with an earlier created_at: order is registration order
        self.upload(record("up-1", "run-1", [file_entry("a.txt", "A", driver="s3")], driver="s3",
                           created_at="2026-12-19T12:00:00Z"))
        self.upload(record("up-2", "run-2", [file_entry("a.txt", "A")], created_at="2026-12-01T00:00:00Z"))
        self.upload(record("up-3", "run-3", [file_entry("b/a.txt", "A", uri="file:///other/a.txt")]))
        self.upload(record("up-1", "run-1", [file_entry("a.txt", "A", driver="s3")], driver="s3",
                           created_at="2026-12-19T12:00:00Z"))  # re-POST keeps its place
        locs = self.post("/api/v1/data/lookup", {"sha256": [sha("A")]}).json["found"][sha("A")]["locations"]
        self.assertEqual([l["upload_id"] for l in locs], ["up-1", "up-2", "up-3"])
        self.assertEqual([l["driver"] for l in locs], ["s3", "local", "local"])
        self.assertEqual(locs[0]["uri"], "s3://bucket/key/a.txt")

    def test_reused_files_add_no_location(self):
        self.upload(record("up-1", "run-1", [file_entry("a.txt", "A")]))
        reused = file_entry("a.txt", "A", stored="reused", reused_from={"via": "hub", "upload_id": "up-1",
                                                                        "run_key": "run-1"})
        self.upload(record("up-2", "run-2", [reused]))
        locs = self.post("/api/v1/data/lookup", {"sha256": [sha("A")]}).json["found"][sha("A")]["locations"]
        self.assertEqual(len(locs), 1)

    def test_only_reused_is_not_found(self):
        self.upload(record(files=[file_entry("a.txt", "Q", stored="reused",
                                             reused_from={"via": "dataverse-search", "upload_id": None,
                                                          "run_key": None},
                                             uri="doi:10.5072/FK2/ABCDEF", driver="s3",
                                             storage={"driver": "dataverse"})], driver="s3"))
        self.assertEqual(self.post("/api/v1/data/lookup", {"sha256": [sha("Q")]}).json, {"found": {}})
        obj = self.get(f"/api/v1/data/{sha('Q')}").json
        self.assertEqual(obj["locations"], [])
        self.assertEqual(len(obj["references"]), 1)

    def test_lookup_validation(self):
        bad_bodies = [{"sha256": []}, {"sha256": ["A" * 64]}, {"sha256": ["a" * 63]}, {"sha256": "a" * 64},
                      {"sha": ["a" * 64]}, [], {"sha256": [sha("x")] * 1001}, {"sha256": [1]}]
        for body in bad_bodies:
            self.assertEqual(self.post("/api/v1/data/lookup", body).status, 400, str(body)[:80])
        ok = self.post("/api/v1/data/lookup", {"sha256": [sha(str(i)) for i in range(1000)]})
        self.assertEqual(ok.status, 200)
        self.assertEqual(ok.json, {"found": {}})

    def test_lookup_of_many_found(self):
        files = [file_entry(f"f{i}.txt", f"content {i}") for i in range(1200)]
        self.upload(record(files=files))
        hashes = [f["sha256"] for f in files[:1000]]
        found = self.post("/api/v1/data/lookup", {"sha256": hashes}).json["found"]
        self.assertEqual(list(found), hashes)


class DataObject(HubTestCase):
    def test_object_with_references(self):
        self.upload(record("up-1", "run-1", [file_entry("a.txt", "A")]))
        self.upload(record("up-2", "run-2", [file_entry("copy/a.txt", "A", stored="reused",
                                                        reused_from={"via": "hub", "upload_id": "up-1",
                                                                     "run_key": "run-1"},
                                                        uri="file:///hub-test/a.txt")]))
        resp = self.get(f"/api/v1/data/{sha('A')}")
        self.assertEqual(resp.status, 200)
        obj = resp.json
        self.assertEqual(set(obj), {"sha256", "size", "locations", "references"})
        self.assertEqual(len(obj["locations"]), 1)
        self.assertEqual(obj["references"], [
            {"run_key": "run-1", "upload_id": "up-1", "path": "a.txt", "stored": "uploaded"},
            {"run_key": "run-2", "upload_id": "up-2", "path": "copy/a.txt", "stored": "reused"}])

    def test_unknown_and_bad(self):
        self.assertEqual(self.get(f"/api/v1/data/{sha('none')}").status, 404)
        self.assertEqual(self.get(f"/api/v1/data/{sha('none').upper()}").status, 400)
        self.assertEqual(self.get("/api/v1/data/xyz").status, 400)


class Runs(HubTestCase):
    def test_checkpoints_grouped_by_run_key(self):
        cp1 = record("up-1", "run-abc", [file_entry("raw.csv", "raw"), file_entry("log.txt", "log v1")],
                     created_at="2026-12-19T10:00:00Z", activity_name="after-first")
        cp2 = record("up-2", "run-abc", [file_entry("mid.bin", "mid"), file_entry("log.txt", "log v2")],
                     created_at="2026-12-19T10:05:00Z", activity_name="middle")
        cp3 = record("up-3", "run-abc", [file_entry("final.csv", "final"), file_entry("raw.csv", "raw",
                     stored="already-present")], created_at="2026-12-19T10:10:00+00:00", activity_name="end")
        other = record("up-9", "run-other", [file_entry("x", "x")])
        for rec in (cp3, other, cp1, cp2):  # POST out of order: uploads are ordered by created_at
            self.upload(rec)
        run = self.get("/api/v1/runs/run-abc").json
        self.assertEqual(set(run), {"run_key", "workflow_id", "uploads", "files"})
        self.assertEqual((run["run_key"], run["workflow_id"]), ("run-abc", "wf-test"))
        self.assertEqual([u["upload_id"] for u in run["uploads"]], ["up-1", "up-2", "up-3"])
        self.assertEqual(run["uploads"][0], cp1)
        merged = {f["path"]: f for f in run["files"]}
        self.assertEqual(set(merged), {"raw.csv", "log.txt", "mid.bin", "final.csv"})
        self.assertEqual(merged["log.txt"]["sha256"], sha("log v2"))   # latest per path
        self.assertEqual(merged["raw.csv"]["stored"], "already-present")
        self.assertEqual(self.get("/api/v1/stats").json["runs"], 2)


class Stats(HubTestCase):
    def test_arithmetic(self):
        # run 1 uploads A(1 B) and BB(2 B); run 2 reuses A, uploads CCC(3 B); run 3 already-present BB
        self.upload(record("up-1", "run-1", [file_entry("a", "A"), file_entry("b", "BB")]))
        self.upload(record("up-2", "run-2", [
            file_entry("a", "A", stored="reused", reused_from={"via": "hub", "upload_id": "up-1", "run_key": "run-1"}),
            file_entry("c", "CCC")]))
        self.upload(record("up-3", "run-3", [file_entry("b", "BB", stored="already-present")],
                           workflow_id="wf-two"))
        self.assertEqual(self.get("/api/v1/stats").json, {
            "workflows": 2, "runs": 3, "uploads": 3, "file_references": 5,
            "unique_files": 3,
            "bytes_referenced": 1 + 2 + 1 + 3 + 2,
            "bytes_stored": 1 + 2 + 3})


class BodyLimits(HubTestCase):
    def test_content_type_length_and_json(self):
        raw = b'{"sha256": []}'
        self.assertEqual(self.request("POST", "/api/v1/data/lookup", raw=raw,
                                      headers={"Content-Type": "text/plain"}).status, 415)
        self.assertEqual(self.request("POST", "/api/v1/uploads", raw=b"{bad json",
                                      headers={"Content-Type": "application/json"}).status, 400)
        self.assertEqual(self.request("POST", "/api/v1/uploads", raw=b"\xff\xfe",
                                      headers={"Content-Type": "application/json"}).status, 400)
        self.assertEqual(self.request("POST", "/api/v1/uploads", raw=b'{"a": NaN}',
                                      headers={"Content-Type": "application/json"}).status, 400)
        self.assertEqual(self.request("POST", "/api/v1/uploads", raw=b"[" * 100000 + b"]" * 100000,
                                      headers={"Content-Type": "application/json"}).status, 400)

    def test_oversized_body_is_refused_before_reading(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/v1/uploads")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(16 * 1024 * 1024 + 1))
        conn.endheaders()
        resp = conn.getresponse()
        self.assertEqual(resp.status, 413)
        conn.close()

    def test_missing_content_length(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/v1/uploads")
        conn.putheader("Content-Type", "application/json")
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 411)
        conn.close()
