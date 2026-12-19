"""Synthetic demo: fill a hub with upload records to show SHA-256 deduplication.

    python -m akohub_local.demo --hub http://localhost:8787 --runs 500 --distinct 3

No workflow runs and no bytes are stored anywhere. Each synthetic run behaves like the
uploader activity (contract §5): it hashes its "output files" (whose content takes one of
``--distinct`` values), asks the hub which SHA-256s it already knows (``POST /api/v1/data/lookup``),
marks those ``reused`` (pointing to the hub's oldest location), marks the rest ``uploaded`` at a
made-up destination, and registers the upload record (``POST /api/v1/uploads``). The URIs point
to nothing: everything is labelled "synthetic".
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import random
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

RECORD_SCHEMA = "akoflow.upload-record/v1"
BLOCK = 1 << 20
LOCAL_ROOT = "/akohub-demo-synthetic"
S3_BUCKET = "akohub-demo-synthetic"
S3_ENDPOINT = "http://host.docker.internal:9000"


class HubError(Exception):
    pass


class Hub:
    """Minimal client with the uploader's HTTP behaviour (§5.4): timeout 30 s, 3 attempts with
    backoff on connection errors / 5xx / 429, bearer token from the environment."""

    def __init__(self, url, token=None, org="local", timeout=30):
        self.url = url.rstrip("/")
        self.token = token
        self.org = org
        self.timeout = timeout

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json", "X-AkoHub-Organization": self.org}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        last = None
        for attempt in range(3):
            if attempt:
                time.sleep(0.5 * 2 ** (attempt - 1))
            req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8") or "null")
            except urllib.error.HTTPError as error:
                payload = error.read().decode("utf-8", "replace")
                if error.code >= 500 or error.code == 429:
                    last = HubError(f"{method} {path}: HTTP {error.code} {payload[:300]}")
                    continue
                raise HubError(f"{method} {path}: HTTP {error.code} {payload[:1000]}") from None
            except (urllib.error.URLError, OSError) as error:
                last = HubError(f"{method} {path}: {error}")
        raise last


def synthetic_content(value: int, size_mb: float):
    """(sha256, size) of the bytes of synthetic content number ``value``. The bytes are generated
    and hashed in memory, never written."""
    size = int(size_mb * 1_000_000 * (1 + 0.37 * value))
    seed = hashlib.sha256(f"akohub-local synthetic demo content #{value}".encode()).digest()
    block = (seed * (BLOCK // len(seed) + 1))[:BLOCK]
    digest = hashlib.sha256()
    remaining = size
    while remaining > 0:
        chunk = block if remaining >= BLOCK else block[:remaining]
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest(), size


def _destination(driver, run_key, upload_id):
    prefix = f"synthetic/{run_key}/{upload_id}"
    if driver == "s3":
        source = {"driver": "s3", "bucket": S3_BUCKET, "endpoint": S3_ENDPOINT, "region": "us-east-1",
                  "prefix": prefix, "layout": "path"}
    else:
        source = {"driver": "local", "root": LOCAL_ROOT, "prefix": prefix, "layout": "path"}
    return source, prefix


def _location(driver, key):
    quoted = urllib.parse.quote(key, safe="/")
    if driver == "s3":
        return {"uri": f"s3://{S3_BUCKET}/{quoted}", "access_url": f"{S3_ENDPOINT}/{S3_BUCKET}/{quoted}",
                "public": None, "storage": {"driver": "s3", "bucket": S3_BUCKET, "key": key,
                                            "endpoint": S3_ENDPOINT, "region": "us-east-1", "version": None}}
    return {"uri": f"file://{LOCAL_ROOT}/{quoted}", "access_url": None, "public": False,
            "storage": {"driver": "local", "root": LOCAL_ROOT, "key": key}}


def _pick(locations, driver, prefer):
    if prefer == "same-driver":
        for loc in locations:
            if loc.get("driver") == driver:
                return loc
    return locations[0]


def build_upload(hub, *, workflow_id, run_key, upload_id, created_at, activity_name, driver, outputs, prefer):
    """One upload record like the uploader writes it. ``outputs`` = [(path, sha256, size)]."""
    hashes = sorted({sha for _, sha, _ in outputs})
    _, answer = hub.request("POST", "/api/v1/data/lookup", {"sha256": hashes})
    found = answer.get("found", {})
    source, prefix = _destination(driver, run_key, upload_id)
    files = []
    for path, sha, size in outputs:
        entry = {"path": path, "sha256": sha, "size": size, "media_type": "application/octet-stream",
                 "role": "data"}
        if sha in found and found[sha]["locations"]:
            loc = _pick(found[sha]["locations"], driver, prefer)
            entry.update(uri=loc["uri"], access_url=loc.get("access_url"), public=loc.get("public"),
                         stored="reused", verified="none", storage=loc.get("storage") or {}, contains=[],
                         reused_from={"via": "hub", "upload_id": loc.get("upload_id"),
                                      "run_key": loc.get("run_key")})
        else:
            loc = _location(driver, f"{prefix}/{path}")
            entry.update(uri=loc["uri"], access_url=loc["access_url"], public=loc["public"], stored="uploaded",
                         verified="checksum", storage=loc["storage"], contains=[])
        files.append(entry)
    manifest_bytes = json.dumps({"synthetic": True, "upload_id": upload_id,
                                 "files": [[p, s, n] for p, s, n in outputs]}, indent=2).encode()
    manifest_name = "akoflow-upload-manifest.json"
    mloc = _location(driver, f"{prefix}/{manifest_name}")
    msha = hashlib.sha256(manifest_bytes).hexdigest()
    files.append({"path": manifest_name, "sha256": msha, "size": len(manifest_bytes),
                  "media_type": "application/json", "role": "manifest", "uri": mloc["uri"],
                  "access_url": mloc["access_url"], "public": mloc["public"], "stored": "uploaded",
                  "verified": "checksum", "storage": mloc["storage"], "contains": []})
    return {
        "schema": RECORD_SCHEMA, "workflow_id": workflow_id, "run_id": None, "run_key": run_key,
        "upload_id": upload_id, "activity_id": None, "activity_name": activity_name,
        "created_at": created_at, "source": source,
        "manifest": {"uri": mloc["uri"], "sha256": msha, "size": len(manifest_bytes)},
        "files": files,
    }


def human_size(n):
    value = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1000
    return f"{n} B"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m akohub_local.demo",
                                     description="POST SYNTHETIC upload records to a local AkôHub to show deduplication.")
    parser.add_argument("--hub", default="http://localhost:8787", help="hub URL (default http://localhost:8787)")
    parser.add_argument("--runs", type=int, default=500, help="number of synthetic runs (default 500)")
    parser.add_argument("--distinct", type=int, default=3, help="number of distinct file contents (default 3)")
    parser.add_argument("--files-per-run", type=int, default=3, help="output files per checkpoint (default 3)")
    parser.add_argument("--checkpoints", type=int, default=1, help="upload activities per run (default 1)")
    parser.add_argument("--driver", choices=("local", "s3"), default="local",
                        help="destination style of the synthetic URIs: local (file:) or s3 (default local)")
    parser.add_argument("--prefer", choices=("same-driver", "any"), default="same-driver")
    parser.add_argument("--size-mb", type=float, default=1.5,
                        help="size of content #0 in MB; content #k is (1 + 0.37 k) times that (default 1.5)")
    parser.add_argument("--workflow", default="synthetic-dedup-demo", help="workflow_id (default synthetic-dedup-demo)")
    parser.add_argument("--org", default="local", help="organization (X-AkoHub-Organization, default local)")
    parser.add_argument("--seed", type=int, help="random seed (default: random; same seed = same records, re-POSTed idempotently)")
    parser.add_argument("--token-env", default="AKOHUB_TOKEN",
                        help="send a bearer token read from this environment variable when it is set (default AKOHUB_TOKEN)")
    args = parser.parse_args(argv)
    for name in ("runs", "distinct", "files_per_run", "checkpoints"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be >= 1")
    if args.size_mb < 0:
        parser.error("--size-mb must be >= 0")

    seed = args.seed if args.seed is not None else secrets.randbelow(2**31)
    rng = random.Random(seed)
    hub = Hub(args.hub, token=os.environ.get(args.token_env) or None, org=args.org)

    print("=" * 78)
    print("SYNTHETIC DEMO DATA - no workflow ran and no bytes were stored anywhere.")
    print("The records below are made up to show SHA-256 deduplication; their URIs point to nothing.")
    print("=" * 78)
    try:
        _, health = hub.request("GET", "/api/v1/health")
    except HubError as error:
        print(f"cannot reach the hub at {args.hub}: {error}", file=sys.stderr)
        return 1
    print(f"hub {args.hub} ({health.get('version')}), workflow {args.org}/{args.workflow}, seed {seed}")

    contents = [synthetic_content(k, args.size_mb) for k in range(args.distinct)]
    for k, (sha, size) in enumerate(contents):
        print(f"  content #{k}: {human_size(size):>9}  sha256 {sha}")

    base = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    totals = {"uploaded": 0, "reused": 0, "uploads": 0, "replaced": 0}
    try:
        for r in range(args.runs):
            run_key = "run-" + "".join(rng.choice("0123456789abcdef") for _ in range(12))
            for c in range(args.checkpoints):
                moment = base + _dt.timedelta(seconds=r * args.checkpoints + c)
                upload_id = moment.strftime("%Y%m%dT%H%M%SZ") + "-" + "".join(
                    rng.choice("0123456789abcdef") for _ in range(8))
                stage = f"stage-{c + 1}/" if args.checkpoints > 1 else ""
                outputs = []
                for j in range(args.files_per_run):
                    sha, size = contents[rng.randrange(args.distinct)]
                    outputs.append((f"output/{stage}part-{j + 1}.dat", sha, size))
                record = build_upload(
                    hub, workflow_id=args.workflow, run_key=run_key, upload_id=upload_id,
                    created_at=moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    activity_name=f"synthetic-checkpoint-{c + 1}" if args.checkpoints > 1 else "synthetic-checkpoint",
                    driver=args.driver, outputs=outputs, prefer=args.prefer)
                status, answer = hub.request("POST", "/api/v1/uploads", record)
                totals["uploads"] += 1
                totals["replaced"] += status == 200
                for entry in record["files"]:
                    if entry["role"] == "data":
                        totals[entry["stored"]] += 1
            if (r + 1) % 50 == 0 or r + 1 == args.runs:
                print(f"  {r + 1:>5}/{args.runs} synthetic runs registered "
                      f"(data files: {totals['uploaded']} 'uploaded', {totals['reused']} 'reused')", flush=True)
    except HubError as error:
        print(f"hub error: {error}", file=sys.stderr)
        return 1

    _, stats = hub.request("GET", "/api/v1/stats")
    saved = stats["bytes_referenced"] - stats["bytes_stored"]
    print("-" * 78)
    print(f"SYNTHETIC: {args.runs} runs x {args.checkpoints} checkpoint(s) x {args.files_per_run} files, "
          f"{args.distinct} distinct contents")
    print(f"  this demo: {totals['uploaded']} data files would have been uploaded, {totals['reused']} reused "
          f"through the hub; {totals['uploads']} upload records POSTed ({totals['replaced']} replaced an "
          "existing record)")
    print(f"  hub totals (/api/v1/stats): {stats['runs']} runs, {stats['file_references']} file references, "
          f"{stats['unique_files']} unique files stored (incl. one manifest per upload), "
          f"{human_size(stats['bytes_referenced'])} referenced, {human_size(stats['bytes_stored'])} stored, "
          f"{human_size(saved)} saved")
    print(f"  open {args.hub.rstrip('/')}/ and {args.hub.rstrip('/')}/o/{urllib.parse.quote(args.org, safe='')}/"
          f"{urllib.parse.quote(args.workflow, safe='')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
