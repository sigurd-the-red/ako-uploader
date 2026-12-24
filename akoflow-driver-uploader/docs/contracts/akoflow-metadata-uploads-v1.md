# Contract: `metadata_uploads.json` (`akoflow.metadata-uploads/v1`) and the local AkôHub API

Replaces `akoflow-data-locations.json` / `akoflow.data-locations/v1` (alpha, nothing deployed).

Goal (from the AkôFlow team): AkôHub stores workflows, metadata **and the SHA-256 of every
uploaded file with a pointer to where its bytes live** (S3, GCS, Dataverse). Before uploading,
the uploader asks AkôHub whether the SHA-256 is already known; if so it does **not** upload and
records a pointer to the existing copy. If not, it uploads and registers the new pointer.
500 runs of a workflow whose outputs only ever take 3 distinct values store 3 files.

Upload activities ("checkpoints") can be placed anywhere in a workflow: right after the first
activity, in the middle, at the end, several of them. Each one adds its pointers to the run's
record, and the last one holds the complete list.

Alpha assumptions (agreed with the team, to be revisited): a pointer found through the hub is
trusted as-is (always reachable, readable by the user, never deleted). No target verification.

---------------------------------------------------------------------------------------------

## 1. Files written by an upload activity

Only on a completed, non-dry-run upload (same rule as before: every object stored/reused and
verified, manifest stored, finalize done). Never on dry-run or failure. Both are written
atomically (temp file + `os.replace`) at the **workspace root** (the activity's working
directory, next to the local manifest), whatever `source_dir` is. Both are always excluded from
selection (never uploaded).

1. `.akoflow-uploads/<upload_id>.json` — this activity's **upload record** (§2). The directory
   accumulates along the DAG because AkôFlow copies a producer's workspace into its consumers;
   distinct names mean fan-in branches never overwrite each other.
2. `metadata_uploads.json` — the **run view** (§3): this activity's record at top level plus all
   earlier records found in `.akoflow-uploads/` (excluding its own), oldest first.

Config: `provenance.metadata_uploads` (default `metadata_uploads.json`; `null`/`false` disables
both files; any other name logs a WARNING because the core and tools look for the default).

## 2. Upload record (`akoflow.upload-record/v1`)

```json
{
  "schema": "akoflow.upload-record/v1",
  "workflow_id": "earthquake-dataverse",
  "run_id": null,
  "run_key": "run-6f1c2e4a9b0d",
  "upload_id": "20261219T101500Z-14d046c0",
  "activity_id": null,
  "activity_name": "checkpoint",
  "created_at": "2026-12-19T10:15:02Z",
  "source": {
    "driver": "s3",
    "bucket": "test-bucket", "endpoint": "http://host.docker.internal:9000",
    "region": "us-east-1", "prefix": "checkpoints/20261219T101500Z-14d046c0",
    "layout": "path"
  },
  "manifest": {"uri": "s3://test-bucket/checkpoints/.../checkpoint-manifest.json", "sha256": "<hex>", "size": 4021},
  "per_run_values": ["2026-12-19T10:14:40.512345+00:00"],
  "files": [ <file entry §4>, ... ]
}
```

- `run_id`/`activity_id`: from `AKOFLOW_RUN_ID`/`AKOFLOW_ACTIVITY_ID` when set, else configured
  `provenance.run_id`/`activity_id`, else null.
- `activity_name`: `AKOFLOW_ACTIVITY_NAME` env, else configured `provenance.activity_name`, else null.
- `run_key` (groups every upload of one run, used by the hub): `run_id` when not null; else the
  `run_key` of the oldest record already in `.akoflow-uploads/` (so a checkpoint chain in one run
  shares it even without run ids); else `"run-" + 12 hex chars` random. Fan-out branches with no
  common upstream upload activity get different keys (documented limitation).
- `source` (no secrets, ever): the destination of THIS upload.
  - s3: `bucket`, `endpoint` (null for AWS), `region`, `prefix`, `layout`.
  - gcs: `bucket`, `endpoint` (emulator host or null), `prefix`, `layout`.
  - dataverse: `base_url`, `dataset_pid`, `dataset_state` (`draft`|`released`), `prefix` (directoryLabel root or "").
  - local: `root`, `prefix`, `layout`.
- `per_run_values` (only when a file has `per_run`, §4): the values taken out of this upload's files,
  as the exact characters that stood there, each different one once. Files refer to them by position
  (0 = first), so a date or run id that many files share is stored once. Non-empty printable strings,
  at most 2048 characters each.

## 3. Run view (`metadata_uploads.json`, `akoflow.metadata-uploads/v1`)

```json
{
  "schema": "akoflow.metadata-uploads/v1",
  "workflow_id": "...", "run_id": null, "run_key": "run-6f1c2e4a9b0d",
  "upload_id": "...", "activity_id": null, "activity_name": "publish-results", "created_at": "...",
  "source": {...}, "manifest": {...}, "files": [...],
  "hub": {"url": "http://host.docker.internal:8787", "status": "registered",
          "reused": 9, "registered": 4, "error": null},
  "earlier_uploads": [ <upload record §2 without "schema">, ... ]
}
```

`hub.status`: `registered` | `failed` | `disabled` (no hub configured). `reused` = files not
uploaded because the hub knew them; `registered` = new pointers the hub accepted.

## 4. File entry

Same fields as the old `locations[]` entries (unchanged semantics, all validation rules of
`akoflow.data-locations/v1` still apply: workspace-relative normalized `path`, 64-lowercase-hex
`sha256`, `size`, `media_type`, `role` data|metadata|archive|derived|manifest, `uri` with schemes
s3|gs|https|http|doi|file(local only), no userinfo, query keys only persistentId|fileId|versionId|
generation|version, `access_url` never signed, `public` true|false|null, `verified`
checksum|size|none, `storage` driver-specific no secrets, `contains` for archives, percent-encoded
s3/gs keys), plus:

- `stored`: `uploaded` | `already-present` | `reused`.
- `reused_from` (only when `stored` = `reused`): `{"via": "hub"|"dataverse-search",
  "upload_id": <hub's upload that registered it, or null>, "run_key": <or null>}`.
  For `via: hub` the `uri`/`access_url`/`public`/`storage` are the hub's location and `verified`
  is `"none"` (alpha: not re-checked).
- `per_run` (only when it applies; also on members of `contains`): the **stored** file has some JSON
  fields blank, because their values change with every run although the result does not (a date, a
  run id). Equal results are then one stored file. The uploader does this only for fields named in
  its configuration (`serialization.per_run_fields: {"*.json": [metadata.generated_at]}`).

  ```json
  "per_run": {"sha256": "<this run's own file, as it is in the workspace>",
              "fields": {"metadata.generated_at": 0}}
  ```

  `fields` maps the dotted name of each blank field to a position in the record's `per_run_values`.
  The entry's own `sha256` and `size` are those of the stored bytes, its `role` is `derived` and its
  `path` stays the workspace path. Putting the characters back – between the quotes where the stored
  file has `""`, instead of `null` where it has `null` – gives a file whose SHA-256 is
  `per_run.sha256`. The values are kept in the hub, so a field that holds a secret must never be named.

## 5. Uploader ↔ hub behaviour

Config (`hub` section; no secrets in config — token only from env):

```yaml
hub:
  url: http://host.docker.internal:8787     # null/absent = hub disabled
  token_env: AKOHUB_TOKEN                   # optional bearer token, read from this env var
  reuse: true                               # look up SHA-256s and skip known files
  register: true                            # POST the upload record after the upload
  prefer: same-driver                       # same-driver | any : which known location to point to
  required: false                           # true: hub errors fail the activity (exit 1)
  organization: local                       # hub namespace for the workflow
```

1. After hashing and before transfer, for every item whose role is `data`, `derived` or
   `archive`: one batched lookup (§6, ≤ 1000 per request). On a hit: no transfer; the item is
   recorded as `stored: reused`, `reused_from.via: hub`. Then a second batched lookup for the
   table-schema sidecars (`*.resource.json`, role `metadata`) with their final content (a sidecar
   of a hub-reused table points to the known copy). Manifests, RO-Crates and BagIt tag files are
   never looked up (they name the upload). Location choice: `same-driver` picks the
   first location whose driver equals this upload's driver, else falls back to the first location;
   `any` picks the first location (hub returns them oldest first).
   Lookup error/timeout: WARNING, upload everything normally (or exit 1 if `required`).
2. Dry run: performs the lookup (read-only) and reports which files would be reused; registers
   nothing; writes no files.
3. After a completed upload and after writing `.akoflow-uploads/<upload_id>.json`: POST the
   upload record (§6). Error: WARNING and `hub.status: failed` in `metadata_uploads.json`, exit 0
   (or exit 1 if `required`). `metadata_uploads.json` is written after the POST so it carries the
   hub status.
4. HTTP: stdlib `urllib`, timeout 30 s, 3 attempts with backoff on connection errors/5xx/429,
   header `Authorization: Bearer <token>` when the env var is set, `Content-Type: application/json`.

## 6. Local AkôHub API (`/api/v1`, JSON)

Auth: if the hub was started with a token, every `/api/v1` request must carry
`Authorization: Bearer <token>` (401 otherwise). HTML pages need no auth (local tool).

- `GET /api/v1/health` → `{"status":"ok","version":"0.1.0"}` (no auth).
- `POST /api/v1/data/lookup` body `{"sha256": ["<hex>", ...]}` (1..1000 valid hex, else 400) →
  `{"found": {"<hex>": {"sha256": ..., "size": ..., "locations": [ <location>, ... ]}}}`;
  unknown hashes are simply absent. `<location>` = `{"uri","access_url","driver","public",
  "storage","source","upload_id","run_key","registered_at"}`, oldest first.
- `GET /api/v1/data/<hex>` → that object (+ `"references": [{"run_key","upload_id","path","stored"}]`) or 404.
  A reference whose file has per-run fields (§4) also has `"per_run": {"sha256", "values": {"<field>":
  "<characters>"}}`: the values of that run.
- `POST /api/v1/uploads` body = upload record (§2). Validates schema, ids, every file entry
  (rules §4). Idempotent by `upload_id`: re-POSTing the same record replaces it (same result).
  For each file: always records a reference (run_key, upload_id, path, sha256, stored);
  when `stored` is `uploaded` or `already-present`, adds the location to the SHA-256 index if
  (sha256, uri) is new. Response 200/201: `{"upload_id": ..., "run_key": ..., "registered": <new
  locations>, "referenced": <files>}`. Workflow is created on first sight under
  `organization` (from header `X-AkoHub-Organization` or `local`) / `workflow_id`.
- `GET /api/v1/uploads/<upload_id>` → the stored record.
- `GET /api/v1/runs/<run_key>` → `{"run_key","workflow_id","uploads":[records oldest first],
  "files":[merged file entries, latest per path]}`. `uploads` are as posted. The merged `files` come from
  several records, so there `per_run` has `values` (`{"<field>": "<characters>"}`) instead of `fields`.
- `GET /api/v1/stats` → `{"workflows","runs","uploads","file_references","unique_files",
  "bytes_referenced","bytes_stored"}` (`bytes_stored` = sum of sizes of unique SHA-256s with ≥1
  location; shows the dedup saving).

## 7. Local AkôHub pages (mirror hub.akoflow.com's structure)

`/` (stats: runs, references vs unique files stored, bytes saved; recent uploads),
`/o/<org>/<workflow>` (runs of the workflow), `/o/<org>/<workflow>/runs/<run_key>` (Data tab:
each upload/checkpoint in order with its source and files; each file shows uploaded/reused, size,
SHA-256, link, and its per-run values such as the date), `/data/<sha256>` (all locations + every run
that references it, with that run's values).
