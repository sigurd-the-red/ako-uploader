# AkôFlow uploader (`akoflow-upload`)

One AkôFlow activity that publishes scientific data from its workspace to **S3** (and
S3-compatible stores), **Google Cloud Storage**, **Dataverse** or a **folder** (NFS,
shared disk). It is the same activity whatever the backend, and it can sit anywhere in a
workflow: at the start (publish inputs), in the middle (checkpoint), or at the end.

Every run:

1. **selects** files (static rules + optional runtime selection written by the activity);
2. optionally **serializes scalar values** to typed JSON and **derives** representations
   (CSV schema, column subsets, Parquet) – originals are kept by default;
3. optionally **packages/compresses** (ZIP, tar, gzip, zstd; `auto` skips already
   compressed data; Zarr stays loose);
4. computes **SHA-256** for everything;
5. **transfers** (create-only by default, multipart and resumable on S3, resumable inside
   the process on GCS, retries with backoff);
6. **verifies** each stored object with the backend's own checksums;
7. writes a **provenance manifest** – and stores it at the destination last, only if every
   object was stored and verified;
8. leaves **pointers** in the workspace (`.akoflow-uploads/<upload_id>.json`,
   `metadata_uploads.json`) and, with an AkôHub configured, skips files the hub already knows
   and registers the new pointers (see [Pointers and AkôHub](#pointers-and-akôhub)).

Design rationale, architecture assessment and known limitations: [docs/DESIGN.md](docs/DESIGN.md).

## Quick start

```bash
pip install -e .            # + boto3 / google-cloud-storage for those drivers (see requirements.txt)
cd my-activity-workspace

akoflow-upload --destination /tmp/published --include "output/**" --dry-run   # see the plan
akoflow-upload --destination /tmp/published --include "output/**"             # do it
akoflow-upload verify --manifest akoflow-upload-manifest.json --source-dir .  # re-check later
```

`--destination` accepts `s3://bucket/prefix`, `gs://bucket/prefix` or a path. Anything
more goes into a configuration file (`--config upload.yaml`) or, inside AkôFlow, into
the `AKOFLOW_UPLOAD_CONFIG` environment variable. `akoflow-upload validate` checks a
configuration without touching any data.

Exit codes: `0` complete · `1` an object failed or conflicted (manifest says which) ·
`2` invalid configuration · `3` nothing selected. Progress goes to stderr; stdout gets one
JSON line `{"complete", "mode", "manifest", "summary"}`.

## In an AkôFlow workflow

The [workflow editor](workflow-editor/README.md) adds an upload to a workflow for you: open
`workflow-editor/index.html` in a browser, give it the YAML and fill in a form. To write it yourself:

[`activity/upload-data.activity.yaml`](activity/upload-data.activity.yaml) is the block to
paste under `spec.activities`; [`activity/example-workflow.yaml`](activity/example-workflow.yaml)
shows an intermediate dry-run checkpoint and a final publication.

* A `dependsOn` edge copies the predecessor's workspace into the uploader's workspace,
  so the selection chooses among the producers' outputs. With no `dependsOn`, the
  workspace holds what `workspaceSeedPath` provided (inputs).
* `expectedOutputs: [akoflow-upload-manifest.json]` makes the engine fail the activity
  if no manifest was written. (Do not list `metadata_uploads.json` there unless the
  upload is always a real, non-dry-run upload: it is written only after a complete upload.)
* The image has **no ENTRYPOINT** (the local runtime runs `docker run <image> <entrypoint> <args>`);
  the activity uses `entrypoint: akoflow-upload`.
* Build: `make build` (core drivers) or `make build-full` (adds pyarrow and zstandard).

## Configuration

Precedence: defaults < `--config FILE` < `AKOFLOW_UPLOAD_CONFIG` < command-line flags
(`--set a.b=c` for anything). Unknown keys are errors (with a suggestion), so typos never
silently change behaviour. Every source is recorded in the manifest with its SHA-256.
[`examples/upload.full.yaml`](examples/upload.full.yaml) lists every option and default.

```yaml
upload:
  destination:
    driver: gcs
    bucket: scientific-data
    prefix: "weatherbench2/{run_id|upload_id}"    # {workflow_id} {workflow_version} {run_id} {activity_id} {upload_id} {date}
  selection:
    files: ["output/results.csv", "output/parameters.json", "output/graphs/**"]
    exclude: ["output/temporary/**"]
    runtime_file: output/keep.txt                # optional, written by the activity
  values:
    from_files: [output/metrics.json]
  serialization:
    tables: csv-schema                           # or parquet (needs pyarrow)
    units: {"*.csv": {temperature: K}}
    per_run_fields: {"*.json": [metadata.generated_at]}   # kept in AkôHub, blank in the stored file
  packaging: {archive: none, compression: none}
  integrity: {verify_after_upload: true}
  transfer: {if_exists: fail, layout: path}
  provenance: {bagit: false, ro_crate: false}
```

The illustrative configuration in the original task maps as follows: `selection.mode` is
not needed (listing `files`/`include` selects only those); `serialization.scalars: json`
is the default; `serialization.tables: parquet` exists; `packaging.archive: zip` +
`compression: auto` exist (`auto` only with `zip`); `integrity.algorithm: sha256` + `verify_after_upload` exist;
`transfer.resumable` exists; deduplication is `transfer.layout: content-addressed`;
`provenance.include_*`/`generate_manifest` are always on (the manifest is not optional).

### Selection

| Rule | Meaning |
|---|---|
| `include` | globs; no `include`/`files` = everything not excluded |
| `files` | plain paths **must exist** (a missing file is an error, never ignored); directories select everything beneath; entries with `*?[` behave like `include` |
| `exclude` | globs, always win |
| `runtime_file` | text (one path/glob per line, `#` comments) or JSON list / `{"files": [...]}` written by the activity; `runtime_mode`: `restrict` (∩ static rules, default), `extend` (∪), `replace` |

Glob rules: a pattern **without `/`** matches any path component (`*.tmp`, `.git`,
`*.zarr`); a pattern **with `/`** is anchored at the source directory and also matches
everything below a matching directory; `*`/`?` never cross `/`, `**` does.

Always excluded: `.git`, `__pycache__`, `.akoflow-owner`, the uploader's own state,
staging, manifest, plan, `.akoflow-uploads/` and `metadata_uploads.json`, and credential files named by `GCS_CREDENTIALS_FILE` /
`GOOGLE_APPLICATION_CREDENTIALS`. Symbolic links are never followed (reported as
skipped). Empty directories cannot be objects: they are listed in the manifest.
The resolved selection – including the runtime file's entries and SHA-256 – is recorded.

Selecting *files* is not selecting *variables in memory*: an application exposes values by
writing them (a JSON file for `values.from_files`, or a scientific format for arrays).

### Values (scalars) – `akoflow.values/v1`

```json
{"iterations": {"type": "int64", "value": 1000},
 "seed":       {"type": "int64", "value": "9007199254740993"},
 "final_error":{"type": "float64", "value": 0.00012},
 "precise":    {"type": "decimal", "value": "0.1000000000000000055511151231257827"},
 "converged":  {"type": "bool", "value": true}}
```

* Integers beyond ±(2⁵³−1) are written as **decimal strings** with their type
  (`int64`, `uint64`, `integer`): JSON readers that use doubles (JavaScript, jq, …) would
  otherwise round them silently.
* Floats use the shortest round-trip representation; `NaN`/`±Infinity` become strings;
  `exact_floats: true` also stores `float.hex()`.
* Input files are parsed without rounding: a decimal literal that a double cannot
  represent is kept as `decimal`.
* Types can be declared: `{"type": "int32", "value": 7}` (range-checked), `float32`, `bytes`.
* Size: an 8-byte `int64` can take 20 characters as text. JSON is for scalars, parameters
  and metadata. Arrays stay in native binary scientific formats (HDF5, NetCDF, Zarr,
  Parquet, `.npy`) and are uploaded as files.

### Formats and conversion

| Representation | How |
|---|---|
| Original files | default, always preserved unless `preserve_original_files: false` with an explicit conversion |
| Typed JSON | `values` |
| CSV + schema | `tables: csv-schema` (or any `units`) writes `<file>.resource.json`, a Frictionless *Tabular Data Resource* with inferred types, units, missing-value conventions, row count and SHA-256 |
| Column subset | `columns: {"<glob>": [c1, c2]}` – derived `<name>.columns.csv` published next to the untouched original; with `preserve_original_files: false` the subset replaces the original object (the original's SHA-256 stays in the manifest) |
| Parquet | `tables: parquet` (needs `pyarrow`): explicit types from the same inference; integers outside int64 are refused, not rounded |

Not implemented: column/dataset selection inside Parquet, HDF5, NetCDF and Zarr (see DESIGN.md).

### Dates and other values that change with every run

A JSON result that carries its own creation date is a different file in every run, so it is uploaded
every time even when nothing else changed. Name such fields, and the uploaded copy has them blank
while AkôHub keeps the values of every run:

```yaml
serialization:
  per_run_fields: {"*.json": [metadata.generated_at]}     # {glob: [field, outer.inner, ...]}
```

* `"generated_at": "2026-12-21T11:08:13Z"` is stored as `"generated_at": ""`; a number, `true` or
  `false` becomes `null`. Every other byte stays the same. The file in the workspace is not touched,
  so later activities still see the date.
* The upload record (hence AkôHub), `metadata_uploads.json` and the manifest keep what was taken out,
  with the SHA-256 of the run's own file. Within an upload each different value is stored once and
  files point to it. Putting the characters back gives the run's own file, byte for byte; this is
  checked before anything is uploaded.
* By default AkôFlow deletes an activity's files once the later activities have their copies (its file
  retention setting can keep them), so do not count on the dated file after the run. The manifest stored
  beside the data has the values too, in case AkôHub could not be reached.
* Name only what describes the *run* (its date, its id), never a result. The uploader cannot tell
  them apart: the date of an earthquake is a result. That is why nothing is taken out by default.
* It works for every destination, for files uploaded one by one, compressed one by one or inside
  `zip`/`tar`, with content-addressed storage, and without a hub. When several patterns match a file,
  the fields of all of them count.
* Uploaded unchanged, with a warning: a file that is not one JSON object (a list, JSON Lines, CSV,
  a picture), a field that holds an object or a list or appears twice, a text over 2048 characters.
  A date that is *drawn* in a picture has to be left out where the picture is made; the drawing steps of
  `workflows/earthquake-dataverse.yaml` show one way.
* Names that look like secrets are refused (AkôHub would keep their values), and so is
  `provenance.upload_manifest: false` (then nothing would keep them).

### Packaging and compression

`archive`: `none` (default – each file stays individually addressable), `zip`, `tar`.
`compression`: `none`, `auto`, `deflate` (zip), `gzip`, `zstd` (needs `zstandard`).

* `auto` exists only for `zip`, where it decides per entry (other combinations are refused): already-compressed formats (JPEG, PNG, Parquet, gzip, …)
  and data whose first 256 KiB do not shrink by 5 % are stored, the rest deflated.
* `archive: none` + `gzip`/`zstd` compresses files one by one (`x.csv` → `x.csv.gz`),
  skipping incompressible ones.
* `keep_loose` (default `["*.zarr"]`) is never archived, preserving chunk-level access.
* Archives are deterministic (sorted, fixed timestamps/owners): same input → same SHA-256,
  which keeps resume and deduplication working. Members never contain absolute paths,
  `..` or links; `akoflow_upload.packaging.safe_extract` refuses them on extraction.

Trade-off: archives cost CPU and lose per-file random access and partial download. Use
them for many small files, not for large datasets meant to be read selectively.

### Transfer

| Option | Default | Notes |
|---|---|---|
| `if_exists` | `fail` | `skip` leaves the existing object, `overwrite` replaces it. Identical content (by checksum) is always `skipped_identical`. |
| `layout` | `path` | `content-addressed`: objects at `<cas_prefix>/sha256/ab/cdef…` (DVC-style), reused across runs/machines when already present and verified; the manifest maps paths to objects and is stored at `<prefix>/manifests/<upload_id>.json` |
| `workers` / `retries` / `timeout_seconds` | 4 / 5 / 300 | exponential backoff with jitter on transient errors only |
| `multipart_threshold_mb` / `part_size_mb` | 64 / 16 | S3 multipart; GCS resumable chunk size |
| `resumable` / `state_dir` | true / `.akoflow-upload-state` | S3 multipart state, Dataverse dataset created by an earlier attempt |

A file that changes between hashing and the end of its upload fails the object
(`modified while it was being uploaded`) instead of recording a checksum that does not
describe the stored bytes.

### Integrity verification

SHA-256 is computed locally for every object. After each upload the object is verified
with what the backend computed, first from the upload response, then by an independent
read-back (`HeadObject`, `get_blob`, or re-reading the file; for Dataverse the read-back is the dataset index filled from the upload response, i.e. not an independent request):

| Backend | Server-side checksum used | Notes |
|---|---|---|
| local | SHA-256 of the stored file | end-to-end |
| S3 | `ChecksumSHA256` (single request); COMPOSITE SHA-256 `…-N` (multipart), recomputed locally with the part size stored in the object's `akoflow-part-size` metadata. Multipart objects written by other tools (or by uploader 0.1.0) have no such metadata: in the `path` layout they verify by size only; in the content-addressed layout they cannot be reused **and block that key** – delete the object so it is uploaded again | S3 also validates each request/part. **ETags are never treated as MD5.** |
| GCS | MD5; CRC32C for objects without MD5 (composite) | `checksum="md5"` also makes the client check the response |
| Dataverse | whatever the installation computes: MD5, SHA-1, SHA-256 or SHA-512 | |

The manifest records, per object: local size and SHA-256, the backend's checksums,
`verification.status` (`verified`, `size-only`, `mismatch`, `unverified`), the method and
where the remote value came from. `size-only` is accepted with a warning unless
`integrity.require_checksum: true`. A mismatch fails the object.

### Provenance manifest – `akoflow.upload-manifest/v1`

Always written to the workspace (`akoflow-upload-manifest.json`). AkôFlow's artifact
observer records its SHA-256 as an output of the activity attempt, which links it to the
run in the daemon's own provenance. It contains: execution identifiers and where they came
from (config, `AKOFLOW_*` environment, or `unavailable`), parameters, software versions,
destination (never credentials), effective configuration and its sources, resolved
selection, values, every original file (size, SHA-256, format, how it was stored,
transformations), every object (key, URI, role, status, verification, backend version id,
attempts, errors), packaging decisions, summary and warnings.

**The manifest is stored at the destination last and only when every object succeeded.** Irreversible finalisation (Dataverse publication) happens only *after* the manifest is stored, so a published version always contains it; the stored manifest therefore says `backend_result: pending`, and the local copy records the outcome.
A manifest at the destination therefore marks a complete upload. If an earlier upload
already left one at the same prefix, the new one is stored as
`akoflow-upload-manifest.<upload_id>.json`.

Optional standard representations: `provenance.bagit: true` lays the prefix out as a
BagIt bag (RFC 8493: payload under `data/`, `bagit.txt`, `bag-info.txt` with AkôFlow
identifiers, `manifest-sha256.txt`, `tagmanifest-sha256.txt`).
`provenance.ro_crate: true` adds an RO-Crate 1.2 `ro-crate-metadata.json`.

### Pointers and AkôHub

AkôHub stores workflows, metadata and – for every uploaded file – its **SHA-256 with a pointer
to where the bytes live** (S3, GCS, Dataverse). It does not store the data. The contract is
[`docs/contracts/akoflow-metadata-uploads-v1.md`](docs/contracts/akoflow-metadata-uploads-v1.md)
(`akoflow.metadata-uploads/v1`).

**Reuse through the hub.** With `hub.url` set, the uploader asks the hub, after hashing and
before any transfer, which SHA-256s it already knows (a batched `POST /api/v1/data/lookup`
for every data, derived and archive object, then a second one for the CSV schema descriptions
(`*.resource.json`) once their content is final). A known file is **not uploaded**: it is recorded
with the hub's location (`stored: reused`, `reused_from: {"via": "hub", …}`, `verified: none` –
alpha: hub pointers are trusted, not re-checked). `prefer: same-driver` points to the first
location on this upload's driver, else the first one; `any` to the first one. After a
complete upload the upload record is sent to `POST /api/v1/uploads`, so the next run finds the
new pointers: 500 runs whose outputs only take 3 distinct values store 3 files.
Only the files that describe one particular upload are always stored: its manifest, its
RO-Crate and BagIt tag files (they contain the upload id and where each file is), a few KB per run.
A schema description becomes reusable from the second run on: in the run that uploads a table
it refers to it by relative path, in later runs by the address of the known copy.

```yaml
hub:
  url: http://host.docker.internal:8787   # null = hub disabled (default)
  token_env: AKOHUB_TOKEN                 # NAME of the env var with the bearer token (never the token)
  reuse: true                             # look up SHA-256s and skip known files
  register: true                          # POST the upload record after the upload
  prefer: same-driver                     # same-driver | any
  required: false                         # true: any hub error fails the activity (exit 1)
  organization: local                     # sent as X-AkoHub-Organization
```

Hub errors: a failed lookup logs a WARNING and everything is uploaded normally; a failed
registration logs a WARNING and the run view says `hub.status: failed` (exit 0). With
`required: true` either one exits 1 (a failed lookup before anything is transferred). Requests
use stdlib `urllib`, a 30 s timeout and 3 attempts on connection errors, 5xx and 429. A dry run
performs the lookup (read-only) and reports what would be reused (`hub_would_reuse`, per-object
`reused_from` in the plan) but registers nothing and writes no record files. With
`provenance.bagit: true` the lookup is skipped: a bag must hold its whole payload.

* **A workflow id is required** when `hub.url` is set (`provenance.workflow_id` or
  `AKOFLOW_WORKFLOW_ID`, 1–200 characters `[A-Za-z0-9._:@+=-]` starting with a letter or digit,
  the hub's id pattern); otherwise the configuration is refused (exit 2).
* **Token.** Surrounding whitespace (e.g. a trailing newline from `echo`/a secret file) is
  stripped; a token with line breaks or other control characters inside is refused (exit 2) and
  is never printed. Request errors never show header values.
* **Records the hub would reject.** Before the POST the record is checked with a copy of the
  hub's own validator (`akoflow_upload/hub_validate.py`, mirrored from `akohub-local`). An entry
  it would reject – e.g. a file whose *name* has a tab or line break, which a path may not
  contain – is uploaded and kept in the local record but **left out of the POST** with a
  WARNING naming it; the rest is registered. A record-level problem (e.g. a run id outside the
  id pattern) skips the POST (`hub.status: failed`). Unicode spaces such as NBSP in names are
  fine: URIs percent-encode every whitespace, control and format character. Archives list at
  most 10 000 members in `contains` (hub/core limit; WARNING; the manifest lists all).
* **What the destination holds with hub reuse.** The point is to *point instead of storing*: a
  reused file is not copied, so a Dataverse dataset or S3/GCS prefix contains only the new files
  plus the manifest, schemas and crate that point to the rest. They stay self-describing: in the
  manifest a reused object has `key: null`, `external: true` and the pointer `uri`; a CSV schema
  (`*.resource.json`) of a reused table has the absolute URL as `path`; an RO-Crate lists the
  reused file as an entity whose `@id` is its absolute URL, with `sha256` and `contentSize`.
  Use `hub.reuse: false` for a self-contained copy.

**Files left in the workspace.** After a complete, non-dry-run upload (every object stored or
reused and verified, the manifest stored, finalisation done), at the **workspace root** (the
working directory, next to the local manifest) whatever `source_dir` is, both atomically
(temporary file + `os.replace`), never selected or uploaded:

1. `.akoflow-uploads/<upload_id>.json` – this upload's **record** (`akoflow.upload-record/v1`).
   AkôFlow copies a producer's workspace into its consumers, so the directory accumulates the
   records of every upload activity ("checkpoint") upstream; distinct names keep fan-in branches
   from overwriting each other.
2. `metadata_uploads.json` – the **run view** (`akoflow.metadata-uploads/v1`): this record at top
   level, the hub outcome (`hub: {url, status: registered|failed|disabled, reused, registered,
   error}`), and `earlier_uploads`: every other valid record in `.akoflow-uploads/`, oldest first
   (unreadable/invalid ones are skipped with a WARNING). The last checkpoint of a run holds the
   complete list. A record is limited to 8 MiB and the run view to 64 MiB; should the view still
   be larger, `earlier_uploads` lists references (`{upload_id, activity_name, created_at,
   file_count, record: ".akoflow-uploads/<id>.json"}`) instead of whole records, with a WARNING –
   a completed upload never fails because of it.

```json
{"schema": "akoflow.metadata-uploads/v1", "workflow_id": "wf", "run_id": null,
 "run_key": "run-6f1c2e4a9b0d", "upload_id": "…", "activity_id": null, "activity_name": "checkpoint",
 "created_at": "2026-12-19T10:15:02Z",
 "source": {"driver": "s3", "bucket": "b", "endpoint": null, "region": "us-east-1",
            "prefix": "results/x", "layout": "path"},
 "manifest": {"uri": "s3://b/results/x/akoflow-upload-manifest.json?versionId=…", "sha256": "…", "size": 4021},
 "files": [{"path": "output/results.csv", "sha256": "…", "size": 1234, "media_type": "text/csv",
            "role": "data", "uri": "s3://b/results/x/output/results.csv?versionId=…",
            "access_url": "https://b.s3.us-east-1.amazonaws.com/results/x/output/results.csv",
            "public": null, "stored": "uploaded", "verified": "checksum",
            "storage": {"driver": "s3", "bucket": "b", "key": "results/x/output/results.csv",
                        "endpoint": null, "region": "us-east-1", "version": "…"}, "contains": []}],
 "hub": {"url": "http://host.docker.internal:8787", "status": "registered", "reused": 9,
         "registered": 4, "error": null},
 "earlier_uploads": []}
```

* **Identifiers.** `run_id`/`activity_id` come from the runtime's `AKOFLOW_RUN_ID` /
  `AKOFLOW_ACTIVITY_ID` when set, else `provenance.*`; `activity_name` from
  `AKOFLOW_ACTIVITY_NAME`, else `provenance.activity_name`. `run_key` groups the uploads of one
  run: the run id; without one, the `run_key` of the oldest record already in
  `.akoflow-uploads/` (a checkpoint chain shares it); else `run-<12 hex>`. Fan-out branches with
  no common upstream upload activity get different keys when there is no run id. With a run id,
  earlier records of *another* run id are ignored (WARNING). Without run ids, re-using a
  workspace folder by hand continues the old run (its records are inherited); set
  `provenance.inherit_earlier_uploads: false` to ignore every earlier record and start a fresh
  `run_key`.
* **`source`** is this upload's destination, never credentials: s3 bucket/endpoint (null for
  AWS)/region/prefix/layout; gcs bucket/endpoint (emulator or null)/prefix/layout; dataverse
  base_url/dataset_pid/dataset_state (`draft`|`released`)/prefix; local root/prefix/layout.
* **`files`**: one entry per stored object – originals (`data`), derived, values and compressed
  files and files with blank [per-run fields](#dates-and-other-values-that-change-with-every-run)
  (`derived`), CSV schema resources, BagIt tag files and RO-Crate (`metadata`), archives
  (`archive`, `contains` lists each member's path, SHA-256 and size), and the stored manifest
  (`manifest`, under the name it was published as, also in the top-level `manifest` field).
  Paths of source files are workspace-relative (`source_dir` is prefixed; a `source_dir` outside
  the workspace keeps source-relative paths and logs a warning). `stored`: `uploaded`;
  `already-present` (identical bytes already at that key: rerun, content-addressed hit, or a
  Dataverse duplicate inside the dataset); `reused` with `reused_from.via` `hub` or
  `dataverse-search` (see Dataverse below). `verified`: `checksum`, `size` or `none`.
* **URIs** (the manifest's `uri` fields are the same pointers): S3 `s3://bucket/key?versionId=…`
  (when the bucket is versioned), access URL on AWS's virtual host or
  `<endpoint>/<bucket>/<key>`; GCS `gs://bucket/key?generation=…`, access URL on
  `storage.googleapis.com` (or the emulator); Dataverse the file's `doi:` PID when assigned
  (usually only once published), else `<base_url>/api/access/datafile/<id>`; local `file://…`.
  Never credentials, userinfo or signed URLs.
* **`public`**: `false` means hub viewers **cannot download** the data without credentials –
  always for `local`, and for Dataverse drafts (`publish: false`); `true` only for unrestricted
  files of a released Dataverse version; `null` for S3/GCS (bucket policy unknown: a private
  bucket's pointers can only be followed by people with access to it).
* Not written on dry runs, failures, with `provenance.upload_manifest: false`, or when
  `if_exists: skip` left *different* content in place; existing files (e.g. inherited from an
  earlier activity) are then left untouched. If they cannot be written the activity exits 1.
  `provenance.metadata_uploads: null` disables both files (the hub registration still happens);
  any other name than `metadata_uploads.json` logs a WARNING because tools look for the default.

### Dry run

`--dry-run` (or `AKOFLOW_UPLOAD_DRY_RUN=1`, or `dry_run: true`) runs selection, values,
conversion, packaging and hashing exactly as a real run, then writes
`akoflow-upload-manifest.plan.json` with `"mode": "dry-run"`, every object `planned` and
verification `not-performed`. It never contacts the backend, never writes the real
manifest name, and the log starts with `DRY RUN - nothing is uploaded`.

### Credentials and encryption

Credentials come only from the environment or workload identity; configuration keys that
look like secrets (`*token*`, `*secret*`, `*password*`, `*access_key*`, …) are rejected.

| Driver | Credentials |
|---|---|
| s3 | standard AWS chain (`AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`/`AWS_SESSION_TOKEN`, profiles, IAM roles); `AWS_ENDPOINT_URL` for MinIO/LocalStack |
| gcs | `GCS_CREDENTIALS_FILE`, `GCS_CREDENTIALS_B64`, `GCS_CREDENTIALS_JSON` (service account) or Application Default Credentials; `GCS_EMULATOR_HOST` for fake-gcs-server |
| dataverse | `DATAVERSE_API_TOKEN` (`DATAVERSE_BASE_URL`, `DATAVERSE_DATASET_PID` also accepted) |

Server-side encryption: S3 `aes256` or `kms` (+ `kms_key_id`); GCS `kms` (Cloud KMS key
name; GCS always encrypts at rest). Client-side encryption is **not implemented**; see
DESIGN.md for how it would interact with checksums and deduplication.

## Backend-specific limitations

* **S3** – Conditional writes (`If-None-Match`) need a recent S3 or an S3-compatible
  server that supports them. Otherwise set `destination.conditional_writes: false`: a
  `HeadObject` check is made first, which leaves a small race window. Unfinished
  multipart uploads that are never resumed keep their parts until a bucket lifecycle rule
  (`AbortIncompleteMultipartUpload`) removes them. Versioning, Object Lock and lifecycle
  are bucket settings and are not configured by the uploader. When versioning is on,
  `VersionId` is recorded.
* **GCS** – A large file interrupted mid-transfer is uploaded again from the start by the
  next run, because the resumable session is not kept across processes. Parallel
  composite uploads are not used. The object generation is recorded.
* **Dataverse** – Uses the standard `/add` API, so the installation's maximum upload size
  applies; direct-to-S3 upload is not implemented. Files are never replaced
  (`if_exists: overwrite` is refused). Content-addressed layout and server-side
  encryption are not available. Identical content inside a dataset is recorded as
  `deduplicated`. Publishing is opt-in and happens only when every file and the manifest are stored. A retried activity reuses the *draft* dataset it created (keyed on collection, configured title and run id), never a published one. If Dataverse renames a file because of a concurrent name clash, the object is reported as a conflict and the renamed copy stays in the draft for a curator to remove.
  Uploads are sequential (one worker).
  Optional `destination.reuse_released_files: true`: before uploading a file, the Search API
  is asked (`fileChecksumValue:"<sha256>"`) for an identical file in a **released** dataset
  version; a hit is accepted only if it reports a **SHA-256** equal to the local one (any other
  checksum it reports must match too), the same size, `restricted: false` explicitly, and is
  marked `Published` and not draft/unpublished (anything unknown is rejected). MD5-only hits
  are never accepted – an MD5 match cannot vouch for the SHA-256 the pointer records – so
  installations that compute MD5 (Dataverse's default) never yield a reuse. The file is then
  not uploaded: the manifest records `reused_released` and the record `stored: reused`,
  `reused_from: {"via": "dataverse-search", "upload_id": null, "run_key": null}`,
  `public: true`, with that file's PID/access URL. Any search error falls back to a normal
  upload. **Tested only against the mock Dataverse in `tests/`, never against a real
  installation** (whose search index may lag behind publication).
* **dataverse and zip** – Dataverse unpacks uploaded `.zip` files, so the stored bytes would not
  match their SHA-256. The uploader therefore refuses `packaging.archive: zip` and any loose `.zip`
  output for Dataverse (exit 2, before contacting the server, also in dry runs). Use
  `packaging.archive: tar` with `compression: gzip` instead.
* **local** – The destination must be visible inside the container (a mounted volume).

Which destination supports which format, with the test that proves each cell:
`docs/SUPPORT-MATRIX.md` (rerun with `audit/run_audit.sh`).

## Local test stack (Docker Compose)

`dev/compose.yaml` starts everything the test workflows talk to, with one command, from
`akoflow-driver-uploader/dev` (it expects `akohub-local/` next to `akoflow-driver-uploader/`, as in
the delivery zip):

```powershell
docker compose up -d --build          # local AkôHub :8787, Silo S3 :9000 (console :9001), fake GCS :4443
docker compose --profile build build  # build the uploader image akoflow-uploader:local
docker compose ps                     # akohub/silo healthy, silo-init exited (0): test-bucket exists
docker compose down                   # stop; all data is kept
```

Activities reach the services at `http://host.docker.internal:<port>`. Ports are bound to
`127.0.0.1`; set `BIND_ADDR=0.0.0.0` in `dev/.env` only if an activity cannot connect (that exposes
them to your network). **Do not run `docker compose down -v`**: it permanently deletes the hub's
pointer index and everything stored in Silo. The image's two deliberate deviations from usual
Dockerfile advice (runs as root, no ENTRYPOINT, needs `sh`) are explained at the top of the
`Dockerfile`: AkôFlow's local runtime requires them.

## Tests

```bash
pip install -r requirements-dev.txt     # pytest + PyYAML; boto3/google libs are NOT needed for tests
python -m pytest -q
```

The suite has been run on Python 3.11, 3.12 (the Docker image's version) and 3.13, on Linux. On Windows, run it in Docker
(`docker run --rm -v "${PWD}:/app" -w /app python:3.12-slim sh -c "pip install -q -r requirements-dev.txt && python -m pytest -q"`):
some tests use Linux-only features (named pipes, symbolic links, non-UTF-8 file names).

400 tests (one is skipped when run as root, one more where numpy is missing), including regression tests for every code-review finding (`tests/test_review_fixes.py`): unit tests (selection, globs, runtime selection, scalars and precision, CSV
schema/columns, archives, compression decisions, safe extraction, CRC32C/SHA-256/composite
checksums, configuration validation), end-to-end runs on the local backend (reruns,
conflicts, skip/overwrite, dry run, content-addressed reuse, corruption, injected transient
and permanent failures, files modified during upload, concurrent uploads, Unicode and
empty files, BagIt/RO-Crate, `verify`), S3 and GCS through in-memory stand-ins of their
client libraries (`tests/fakes.py`), Dataverse over real HTTP against a mock of the
Native API (and of its Search API), the data-location pointers for every driver checked
and the AkôHub client against an in-test fake hub, checked against the contract's field rules
(`tests/test_metadata_uploads.py`), the uploads the workflow editor writes, the report collector, and the example
workflow executed activity by activity. The editor's own tests are in [`workflow-editor/`](workflow-editor/README.md).

The S3 and GCS stand-ins are not the services. Before relying on a backend, run the
integration checks against an emulator or a real bucket:

```bash
# MinIO / LocalStack
AWS_ENDPOINT_URL=http://localhost:9000 akoflow-upload --destination s3://test/it --include "**"
# fake-gcs-server
GCS_EMULATOR_HOST=http://localhost:4443 akoflow-upload --destination gs://test/it --set destination.create_bucket=true
# then: rerun (expect skipped_identical), change a file (expect conflict, exit 1),
#       akoflow-upload verify --manifest akoflow-upload-manifest.json --source-dir .
```
