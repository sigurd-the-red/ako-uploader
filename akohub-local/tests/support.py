"""Test helpers: an in-process hub on a random port and builders for contract-valid records."""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import shutil
import tempfile
import threading
import unittest

from akohub_local.server import make_server


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def file_entry(path, content="x", *, size=None, stored="uploaded", driver="local", role="data", uri=None,
               reused_from=None, **extra):
    digest = sha(content)
    if uri is None:
        uri = (f"file:///hub-test/{path}" if driver == "local" else f"s3://bucket/key/{path}")
    entry = {"path": path, "sha256": digest, "size": len(content) if size is None else size,
             "media_type": "text/plain", "role": role, "uri": uri,
             "access_url": None if driver == "local" else f"http://minio:9000/bucket/key/{path}",
             "public": False if driver == "local" else None, "stored": stored,
             "verified": "none" if stored == "reused" else "checksum",
             "storage": {"driver": driver, "root": "/hub-test", "key": path} if driver == "local"
             else {"driver": "s3", "bucket": "bucket", "key": f"key/{path}", "endpoint": "http://minio:9000",
                   "region": "us-east-1", "version": None},
             "contains": []}
    if stored == "reused":
        entry["reused_from"] = reused_from or {"via": "hub", "upload_id": None, "run_key": None}
    entry.update(extra)
    return entry


def record(upload_id="20261219T101500Z-00000001", run_key="run-000000000001", files=None, *,
           workflow_id="wf-test", driver="local", created_at="2026-12-19T10:15:02Z", run_id=None, **extra):
    if driver == "local":
        source = {"driver": "local", "root": "/hub-test", "prefix": "p", "layout": "path"}
        muri = f"file:///hub-test/{upload_id}/manifest.json"
    else:
        source = {"driver": "s3", "bucket": "bucket", "endpoint": "http://minio:9000", "region": "us-east-1",
                  "prefix": "p", "layout": "path"}
        muri = f"s3://bucket/{upload_id}/manifest.json"
    rec = {"schema": "akoflow.upload-record/v1", "workflow_id": workflow_id, "run_id": run_id,
           "run_key": run_key, "upload_id": upload_id, "activity_id": None, "activity_name": "checkpoint",
           "created_at": created_at, "source": source,
           "manifest": {"uri": muri, "sha256": sha("manifest " + upload_id), "size": 10},
           "files": files if files is not None else [file_entry("output/a.txt", "A", driver=driver)]}
    rec.update(extra)
    return copy.deepcopy(rec)


class Response:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    @property
    def json(self):
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self):
        return self.body.decode("utf-8")


class HubTestCase(unittest.TestCase):
    token = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="akohub-test-")
        self.server = make_server("127.0.0.1", 0, self.tmp, token=self.token, quiet=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def request(self, method, path, body=None, *, headers=None, raw=None, auth=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if auth and self.token and "Authorization" not in hdrs:
            hdrs["Authorization"] = f"Bearer {self.token}"
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            return Response(resp.status, resp.headers, resp.read())
        finally:
            conn.close()

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body, **kw)

    def upload(self, rec, expect=(200, 201), **kw):
        resp = self.post("/api/v1/uploads", rec, **kw)
        if expect:
            self.assertIn(resp.status, expect, resp.body[:2000])
        return resp
