# Contract: `akoflow.data-locations/v1`

Purpose: AkôHub stores workflows and run metadata but cannot store the data. The uploader
activity stores the data in S3 / GCS / Dataverse; this document is the **pointer record** it
leaves behind, and the AkôFlow core ingests it into the run's data catalog
(`data_locations`). Desktop already sends the run catalog (`dataObjects` + `dataLocations`)
to AkôHub inside `executions.json` when a run is published with "Files" selected, so once the
core ingests this file, AkôHub stores durable pointers to the data with no hub change.

## File

- Fixed name, at the root of the uploading activity's workspace: `akoflow-data-locations.json`.
- Written by the uploader **only when the upload completed** (every object stored and
  verified, manifest stored). Never on dry-run, never on failure (a stale one from an earlier
  activity in the chain must not be modified; the core only ingests the file when the current
  attempt created or modified it).
- UTF-8 JSON, at most 8 MiB, at most 20 000 entries in `locations`.
- It is **not** uploaded to the destination (it describes the destination); the stored manifest
  already is.

## Document

```json
{
  "schema": "akoflow.data-locations/v1",
  "upload_id": "20261218T194319Z-14d046c0",
  "created_at": "2026-12-18T19:43:21Z",
  "driver": "s3",
  "workflow_id": "earthquake-dataverse",
  "run_id": null,
  "activity_id": null,
  "manifest": {"uri": "s3://bucket/results/x/akoflow-upload-manifest.json", "sha256": "<64 hex>"},
  "locations": [
    {
      "path": "output/results.csv",
      "sha256": "<64 lowercase hex>",
      "size": 1234,
      "media_type": "text/csv",
      "role": "data",
      "uri": "s3://bucket/results/x/output/results.csv",
      "access_url": "https://bucket.s3.us-east-1.amazonaws.com/results/x/output/results.csv",
      "public": null,
      "stored": "uploaded",
      "verified": "checksum",
      "storage": {"driver": "s3", "bucket": "bucket", "key": "results/x/output/results.csv",
                  "endpoint": null, "region": "us-east-1", "version": "3HL4kqtJ..."},
      "contains": []
    }
  ]
}
```

Field rules (both sides must enforce; the core treats the file as untrusted input):

| field | rule |
|---|---|
| `schema` | exactly `akoflow.data-locations/v1` |
| `locations[].path` | workspace-relative POSIX path of the source file as the activity saw it (for derived/metadata files: the name they were published under). Relative, no `..`, no leading `/`, no NUL, ≤ 1024 bytes |
| `sha256` | 64 lowercase hex chars: SHA-256 of the exact stored bytes |
| `size` | integer ≥ 0 |
| `role` | `data` \| `metadata` \| `archive` \| `derived` \| `manifest` |
| `uri` | canonical durable identifier. Allowed schemes: `s3`, `gs`, `https`, `http`, `doi`. `file:` is allowed only for the `local` driver and the core must ignore it for hub purposes (store it, but metadata `public:false`). No userinfo. Query string allowed only with keys in {`persistentId`, `fileId`, `versionId`, `generation`, `version`}. ≤ 2048 bytes |
| `access_url` | optional `https`/`http` URL that downloads the bytes (same query/userinfo rule). **Never a presigned/signed URL** (no `X-Amz-*`, `X-Goog-*`, `Signature`, `token` parameters) |
| `public` | `true` (anyone can download), `false` (needs credentials, e.g. private bucket or Dataverse draft), `null` (unknown) |
| `stored` | `uploaded` (bytes sent in this upload), `already-present` (identical bytes were already at this exact location: skip / content-addressed hit / rerun), `reused` (bytes were NOT sent; the pointer is to an identical existing object found elsewhere, e.g. a released Dataverse file with the same SHA-256) |
| `verified` | `checksum` \| `size` \| `none` (from the uploader's remote verification) |
| `storage` | driver-specific, no secrets. s3: bucket, key, endpoint (null for AWS), region, version. gcs: bucket, key, generation. dataverse: base_url, dataset_pid, file_id, dataset_state (`draft`\|`released`), file_pid (or null). local: root, key |
| `contains` | for `role: archive` only: `[{"path": ..., "sha256": ..., "size": ...}]` of the members, so the core can point workspace files to the archive that holds them |

Driver URI conventions:

- **s3**: `uri = s3://<bucket>/<key>`; add `?versionId=<v>` when the bucket returned a version id.
  `access_url`: AWS virtual-host URL when `endpoint` is null, else `<endpoint>/<bucket>/<key>`
  (path style). `public` is `null` (the uploader cannot know bucket policy).
- **gcs**: `uri = gs://<bucket>/<key>`; add `?generation=<g>` when known.
  `access_url = https://storage.googleapis.com/<bucket>/<url-quoted key>` (or the emulator host
  when an emulator is configured). `public` null.
- **dataverse**: `uri` = the file PID as `doi:...` when Dataverse assigned one, else
  `<base_url>/api/access/datafile/<file_id>`. `access_url = <base_url>/api/access/datafile/<file_id>`.
  `public = false` when the dataset is a draft, `true` when released and the file is not restricted.
- **local**: `uri = file://...`, `public = false`.

## Core ingestion (summary)

When an activity attempt completes, if `akoflow-data-locations.json` at the workspace root was
created or modified by this attempt, the runtime observer parses and validates it and attaches the
valid entries to the attempt's `ArtifactManifest` (new field `externalLocations`; invalid entries
are dropped and counted in `externalLocationErrors`). The catalog then, for each entry:

1. finds every `data_object_instances` row of the **same run** whose `checksum` is
   `sha256:<sha256>`; for each, inserts a `data_locations` row (`uri`, `status='available'`,
   `available_at` = handle finish time, metadata below). `UNIQUE(data_object_instance_id, uri)`
   makes this idempotent.
2. for archives, does the same for every `contains` member checksum, with metadata `archiveMember`.
3. if nothing matched, registers a data object + instance for the uploading activity itself
   (`relative_path = path`, `checksum = sha256:<hex>`, `size_bytes`, metadata
   `{"source":"external-upload"}`) and attaches the location to it.

Location metadata (JSON, stored in `data_locations.metadata`, exported to AkôHub):
`{"lifetime":"external","driver":..,"accessUrl":..,"public":..,"stored":..,"verified":..,
"role":..,"uploadId":..,"uploadActivityId":..,"storage":{..},"archiveMember":<path or omitted>}`.

## Implementation notes (clarifications agreed while building both sides)

- s3/gs keys in `uri` are percent-encoded for `%`, `?`, `#`, space and control characters.
- Dataverse Handle/PermaLink PIDs: `uri` is the access URL, the PID goes in `storage.file_pid`.
- The stored upload manifest is also listed in `locations` with `role: "manifest"`.
- `path` is relative to the workspace root (the activity's working directory), where the file itself is written.
- In this file, `run_id`/`activity_id` come from the runtime (`AKOFLOW_RUN_ID`/`AKOFLOW_ACTIVITY_ID`) when present; null is accepted. A document naming another run/activity is ignored by the core.
- The core is stricter than the table above: normalized paths, no URL fragments, lowercase schemes, unknown driver rejects the document, unknown `storage` keys dropped, `file:` URIs inside the uploading workspace rejected.
- The core never modifies a location row it did not create from a pointer file; empty-file checksums are not matched; caps: 10 000 archive members, 50 000 locations per attempt; ingestion failures are recorded in `externalLocationErrors` and never fail the activity.
- Dataverse `reuse_released_files` accepts a hit only with a matching SHA-256, matching size, released, and `restricted: false`.
