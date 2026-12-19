"""Concurrency smoke test and the synthetic demo script against an in-process hub."""
from __future__ import annotations

import contextlib
import io
import threading

from akohub_local import demo
from tests.support import HubTestCase, file_entry, record, sha


class Concurrency(HubTestCase):
    def test_parallel_posts_and_lookups(self):
        threads, errors = [], []
        n_threads, per_thread = 8, 12

        def worker(t):
            try:
                for i in range(per_thread):
                    files = [file_entry(f"out/{j}.bin", f"shared {j}") for j in range(3)]
                    files.append(file_entry("own.txt", f"own {t} {i}"))
                    rec = record(f"up-{t}-{i}", f"run-{t}-{i % 3}", files)
                    resp = self.post("/api/v1/uploads", rec)
                    if resp.status not in (200, 201):
                        errors.append((resp.status, resp.body[:300]))
                    if i % 4 == 0:  # an idempotent re-POST racing with other writers
                        again = self.post("/api/v1/uploads", rec)
                        if again.status != 200:
                            errors.append((again.status, again.body[:300]))
                    look = self.post("/api/v1/data/lookup", {"sha256": [sha("shared 0")]})
                    if look.status != 200 or sha("shared 0") not in look.json["found"]:
                        errors.append(("lookup", look.status))
            except Exception as error:  # noqa: BLE001
                errors.append(repr(error))

        for t in range(n_threads):
            threads.append(threading.Thread(target=worker, args=(t,)))
            threads[-1].start()
        for thread in threads:
            thread.join(120)
        self.assertEqual(errors, [])
        stats = self.get("/api/v1/stats").json
        total = n_threads * per_thread
        self.assertEqual(stats["uploads"], total)
        self.assertEqual(stats["runs"], n_threads * 3)
        self.assertEqual(stats["file_references"], total * 4)
        # 3 shared contents + one own file per upload (manifests are not in files[] here)
        self.assertEqual(stats["unique_files"], 3 + total)
        locs = self.post("/api/v1/data/lookup", {"sha256": [sha("shared 0")]}).json["found"][sha("shared 0")]
        # every upload "uploaded" it to the same URI: one location, owned by the first registrant
        self.assertEqual(len(locs["locations"]), 1)


class Demo(HubTestCase):
    def run_demo(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = demo.main(["--hub", f"http://127.0.0.1:{self.port}", "--size-mb", "0.01", *args])
        return code, out.getvalue()

    def test_500_runs_3_files(self):
        code, output = self.run_demo("--runs", "500", "--distinct", "3", "--seed", "1")
        self.assertEqual(code, 0, output)
        self.assertIn("SYNTHETIC", output)
        stats = self.get("/api/v1/stats").json
        self.assertEqual(stats["runs"], 500)
        self.assertEqual(stats["uploads"], 500)
        self.assertEqual(stats["file_references"], 500 * 4)        # 3 data files + manifest
        self.assertEqual(stats["unique_files"], 3 + 500)           # 3 contents + one manifest per upload
        data_shas = {demo.synthetic_content(k, 0.01)[0] for k in range(3)}
        found = self.post("/api/v1/data/lookup", {"sha256": sorted(data_shas)}).json["found"]
        self.assertEqual(set(found), data_shas)
        reused = sum(1 for sha_ in data_shas
                     for ref in self.get(f"/api/v1/data/{sha_}").json["references"] if ref["stored"] == "reused")
        self.assertGreaterEqual(reused, 1500 - 3 * 3)   # only the first run(s) upload
        self.assertIn("3 files stored", self.get("/").text)

    def test_same_seed_is_idempotent_and_checkpoints_group(self):
        args = ("--runs", "5", "--distinct", "2", "--checkpoints", "3", "--seed", "9", "--driver", "s3")
        self.assertEqual(self.run_demo(*args)[0], 0)
        before = self.get("/api/v1/stats").json
        code, output = self.run_demo(*args)
        self.assertEqual(code, 0)
        self.assertIn("15 replaced", output)
        self.assertEqual(self.get("/api/v1/stats").json, before)
        self.assertEqual(before["runs"], 5)
        self.assertEqual(before["uploads"], 15)

    def test_unreachable_hub(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = demo.main(["--hub", "http://127.0.0.1:9", "--runs", "1"])
        self.assertEqual(code, 1)
        self.assertIn("cannot reach", err.getvalue())


class DemoWithToken(HubTestCase):
    token = "demo-token"

    def test_token_from_env(self):
        import os
        os.environ["AKOHUB_TEST_TOKEN"] = self.token
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = demo.main(["--hub", f"http://127.0.0.1:{self.port}", "--runs", "3", "--size-mb", "0.001",
                                  "--token-env", "AKOHUB_TEST_TOKEN", "--seed", "3"])
        finally:
            del os.environ["AKOHUB_TEST_TOKEN"]
        self.assertEqual(code, 0)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(demo.main(["--hub", f"http://127.0.0.1:{self.port}", "--runs", "1",
                                        "--token-env", "AKOHUB_UNSET_VAR"]), 1)
