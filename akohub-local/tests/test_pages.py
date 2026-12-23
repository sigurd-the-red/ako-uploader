"""HTML pages (contract §7): status, content, escaping of hostile record values."""
from __future__ import annotations

import re
import unittest

from akohub_local import pages
from tests.support import HubTestCase, file_entry, record, sha

EVIL_PATH = 'out/<script>alert("x")</script>&"\'.txt'
EVIL_NAME = '<img src=x onerror=alert(1)>'


class Pages(HubTestCase):
    def setUp(self):
        super().setUp()
        evil = file_entry(EVIL_PATH, "evil", driver="s3",
                          uri="s3://bucket/%3Cscript%3E?versionId=%22%3E%3Cb%3E",
                          access_url="https://example.org/files/%3Cscript%3E")
        self.upload(record("up-1", "run-1", [evil, file_entry("plain.csv", "A", driver="s3")], driver="s3",
                           activity_name=EVIL_NAME, created_at="2026-12-19T10:00:00Z"))
        self.upload(record("up-2", "run-1", [file_entry("plain.csv", "A", stored="reused", uri="s3://bucket/key/plain.csv",
                                                        reused_from={"via": "hub", "upload_id": "up-1", "run_key": "run-1"},
                                                        driver="s3")],
                           driver="s3", created_at="2026-12-19T10:05:00Z"))
        self.upload(record("up-3", "run-2", [file_entry("local.txt", "L")]))

    def page(self, path, status=200):
        resp = self.get(path)
        self.assertEqual(resp.status, status, path)
        self.assertTrue(resp.headers["Content-Type"].startswith("text/html"))
        return resp

    def assert_no_raw_injection(self, text):
        body = re.sub(r"<script nonce=\"[^\"]+\">.*?</script>", "", text, flags=re.S)
        self.assertNotIn("<script", body)
        self.assertNotIn("<img", body)
        self.assertNotIn("<b>", body)

    def test_all_pages_render(self):
        for path in ("/", "/explore", "/o/local/wf-test", "/o/local/wf-test?page=2", "/o/local/wf-test?page=x",
                     "/o/local/wf-test/runs/run-1", "/o/local/wf-test/runs/run-2", f"/data/{sha('A')}",
                     f"/data/{sha('evil')}", "/search?q=plain", "/search?q=", "/search?q=%3Cscript%3E"):
            text = self.page(path).text
            self.assertIn("<!DOCTYPE html>", text)
            self.assertIn('data-theme-set="dark"', text)
            self.assert_no_raw_injection(text)

    def test_404s(self):
        for path in ("/nope", "/o/local/missing", "/o/other/wf-test/runs/run-1", "/o/local/wf-test/runs/nope",
                     f"/data/{sha('unknown')}", "/data/xyz", "/uploads/nope", "/o/<x>/y"):
            self.page(path, 404)
        self.assertEqual(self.post("/", {}).status, 405)

    def test_escaping_on_run_page(self):
        text = self.page("/o/local/wf-test/runs/run-1").text
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;&amp;&quot;&#x27;.txt", text)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", text)
        self.assert_no_raw_injection(text)
        # the access_url (https) is linked, escaped, opened without referrer
        self.assertIn('href="https://example.org/files/%3Cscript%3E" rel="noopener noreferrer nofollow"', text)

    def test_run_page_content(self):
        text = self.page("/o/local/wf-test/runs/run-1").text
        self.assertIn("Checkpoint 1 of 2", text)
        self.assertIn("Checkpoint 2 of 2", text)
        self.assertLess(text.index('id="upload-up-1"'), text.index('id="upload-up-2"'))
        self.assertIn('class="badge b-up">uploaded<', text)
        self.assertIn('class="badge b-re">reused<', text)
        self.assertIn(f'data-copy="{sha("A")}"', text)
        self.assertIn(f'href="/data/{sha("A")}"', text)
        self.assertIn(">Data<", text)

    def test_file_uris_are_not_links(self):
        text = self.page("/o/local/wf-test/runs/run-2").text
        self.assertIn("file:///hub-test/local.txt", text)
        self.assertNotIn('href="file:', text)

    def test_home_stats(self):
        text = self.page("/").text
        # data refs: evil, plain, plain (reused), local.txt -> 4 references, 3 stored
        self.assertIn("4 file references", text)
        self.assertIn("3 files stored", text)
        self.assertIn("1 reference was", text)
        self.assertIn("saved", text)
        self.assertIn("wf-test", text)

    def test_data_page(self):
        text = self.page(f"/data/{sha('A')}").text
        self.assertIn(sha("A"), text)
        self.assertIn("Locations", text)
        self.assertIn("run-1", text)
        self.assertIn("up-2", text)

    def test_security_headers_and_nonce(self):
        resp = self.page("/")
        csp = resp.headers["Content-Security-Policy"]
        nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
        self.assertEqual(resp.text.count(f'nonce="{nonce}"'), 2)
        self.assertNotIn(pages.NONCE_PLACEHOLDER, resp.text)
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        other = self.page("/").headers["Content-Security-Policy"]
        self.assertNotEqual(csp, other)

    def test_search_by_sha_redirects(self):
        resp = self.get(f"/search?q={sha('A')}")
        self.assertEqual(resp.status, 303)
        self.assertEqual(resp.headers["Location"], f"/data/{sha('A')}")
        resp = self.get("/uploads/up-2")
        self.assertEqual(resp.status, 303)
        self.assertEqual(resp.headers["Location"], "/o/local/wf-test/runs/run-1#upload-up-2")


class Helpers(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(pages.human_size(0), "0 B")
        self.assertEqual(pages.human_size(999), "999 B")
        self.assertEqual(pages.human_size(1500), "1.5 kB")
        self.assertEqual(pages.human_size(2_100_000_000), "2.1 GB")
        self.assertEqual(pages.human_size(999_999), "1.0 MB")

    def test_num(self):
        self.assertEqual(pages.num(1500), f"1{pages.NNBSP}500")

    def test_safe_http_url(self):
        self.assertEqual(pages.safe_http_url("https://h/x"), "https://h/x")
        for url in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,x", "https://u@h/x",
                    "//h/x", None, "http:///x", "https://h/a b"):
            self.assertIsNone(pages.safe_http_url(url), url)


class ActivityFallback(HubTestCase):
    def test_name_then_id_then_position(self):
        # run-f: three uploads, POSTed out of order; positions follow created_at
        self.upload(record("up-c", "run-f", [file_entry("c", "C")], activity_name=None, activity_id=None,
                           created_at="2026-12-19T10:20:00Z"))
        self.upload(record("up-a", "run-f", [file_entry("a", "A")], activity_name="first-step",
                           activity_id="act-9", created_at="2026-12-19T10:00:00Z"))
        self.upload(record("up-b", "run-f", [file_entry("b", "B")], activity_name=None, activity_id="act-42",
                           created_at="2026-12-19T10:10:00Z"))
        self.upload(record("up-z", "run-g", [file_entry("z", "Z")], activity_name=None, activity_id=None))
        run = self.get("/o/local/wf-test/runs/run-f").text
        self.assertNotIn("<td>—</td>", run)
        for upload_id, label in (("up-a", "first-step"), ("up-b", "act-42"), ("up-c", "upload 3")):
            card = run[run.index(f'id="upload-{upload_id}"'):]
            card = card[:card.index("</table>")]
            self.assertIn(f'<span class="muted">{label}</span>', card)
            self.assertIn(f"<tr><th>Activity</th><td>{label}", card)
        self.assertIn("first-step · id act-9", run)
        home = self.get("/").text
        for label in ("first-step", "act-42", "upload 3", "upload 1"):
            self.assertIn(f"<td>{label}</td>", home)
        self.assertNotIn("<td>—</td>", home)
        self.assertNotIn("<td>None</td>", home)
