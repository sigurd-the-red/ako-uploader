# Design: configurable scientific data publishing for AkôFlow

This document covers the architecture assessment (deliverable 1), the implementation
design (deliverable 2) and the final assessment (deliverable 6). The user documentation
(deliverable 5) is the [README](../README.md).

## 1. Architecture assessment (what existed)

### 1.1 AkôFlow core (Go daemon)

| Concern | What the code does | Relevance |
|---|---|---|
| Activities | `command.entrypoint/arguments/environment` + an OCI executable. The local runtime runs `docker run … <image> <entrypoint> <args>` with the workspace bind-mounted as the working directory (`internal/provider/local/adapter.go`) | The uploader is an ordinary activity: configuration arrives through arguments and environment variables |
| Data between activities | A `dependsOn` edge carries the predecessor's workspace into the consumer's workspace (`workspaceProducers`, `controlplane/execution/supervisor.go`); `dataDependencies` only name/filter | An uploader placed after producers sees their outputs; placed first, it sees `workspaceSeedPath` inputs |
| Provenance | Each attempt gets an `ArtifactManifest`: before/after snapshots of the workspace with SHA-256 per file (`internal/provider/artifact_observer.go`); `expectedOutputs` fails the activity unless those files were observed with a checksum | The upload manifest only has to be *a workspace file*: the daemon checksums it and ties it to the run, so no parallel provenance store is needed |
| Identifiers inside the activity | Kubernetes injects `AKOFLOW_RUN_ID`, `AKOFLOW_ACTIVITY_ID`, `AKOFLOW_OBSERVATION_ROOT` (and data roots). Local and remote Docker runtimes inject nothing | Gap: on the most common runtime the uploader cannot name its run → fixed by the core patch (§2.8) |
| Storage | `ports.StorageDriver` (`Put/Get/Stat/Delete`) and an in-process S3 driver (minio-go) used by the daemon for its own data placement | Daemon-internal; an activity container cannot call it. Not reused, deliberately (see 1.3) |

### 1.2 The three existing uploaders

| | S3 uploader | GCS uploader 0.2.0 | Dataverse uploader 0.2.0 |
|---|---|---|---|
| Input | explicit `--source` paths, no implicit cwd | cwd by default, `--include/--exclude/--files-from` | `DATA_ROOT`/`AKOFLOW_RUN_DATA_ROOT`, `--exclude` |
| Integrity | **none** (`upload_fileobj`, sizes only) | MD5 / CRC32C compare with server values | server checksum (MD5/SHA-x) compare |
| Overwrite | **silently overwrites** | create-only (`if_generation_match=0`), `--if-exists` | duplicate detection, no replace |
| Large files | boto3 managed transfer (multipart, no state across runs) | library resumable chunks | standard `/add` (server size limit) |
| Output | JSON on stdout (+ `--manifest`) | `upload-receipt.json` | `dataverse-upload.json` |
| Retries | botocore standard | custom backoff, transient classification | custom backoff, "did it arrive?" check |
| Dry run | yes | yes, `--emulate` folder backend | yes |
| Image | **ENTRYPOINT** `python …` | no ENTRYPOINT | no ENTRYPOINT |
| Deps | boto3 | google-cloud-storage | pyDataverse + httpx, with an override of an internal pyDataverse method to get timeouts |

Problems found while reading them:

* **S3 – ENTRYPOINT.** The image defines an ENTRYPOINT, and AkôFlow's local runtime
  appends the activity's own `entrypoint + arguments` after the image name. The GCS and
  Dataverse uploaders document exactly this failure and removed their ENTRYPOINTs.
* **S3 – broken manifest file.** `--manifest` writes `rendered + "\\n"`: a literal
  backslash-n follows the JSON.
* **S3 – no integrity check or overwrite protection.**
* **All three** produce three different receipt formats and each re-implement selection,
  hashing, retries, verification, receipts and dry runs: roughly 70 % of their code is the
  same concern written three times.

Reusable parts: GCS's credential resolution, create-only semantics, error translation and
checksum comparison; Dataverse's `directoryLabel` mapping, tab-ingest-off default,
duplicate handling, "did the dropped request arrive?" check and its mock Native API
server; S3's insistence on explicit inputs and path validation. All of these were ported;
the Dataverse mock is reused verbatim in the tests.

### 1.3 Decision: one uploader activity, a shared pipeline, thin backends

* Keep the uploader a **container activity in Python**, like the three drivers, not a
  daemon feature: it runs where the data is (the activity workspace, possibly on a remote
  host or cluster) and needs no daemon API.
  *AGENTS.md asks for Go in **repository tooling**; the uploader lives in the separate
  driver repositories, which are Python.*
* **One activity, `destination.driver` chooses the backend**, instead of three images
  with three configurations. This is what "an uploader activity that can be added
  anywhere" needs, and it removes the duplication at the root.
* The **daemon's `StorageDriver` is not reused**: it is an in-process Go interface for
  the daemon's own placement, and crossing that boundary from a container would require a
  new daemon API, credentials flow and authorization model – a much larger change than
  this task.
* The three legacy repositories are **left unchanged** (backward compatibility: existing
  workflows that reference those images keep working). The new image supersedes them;
  §3.3 lists the bugs to fix there if they stay maintained.

## 2. Implementation design

```mermaid
%%{init: {"theme": "base", "themeVariables": {"primaryColor": "#ffffff", "primaryTextColor": "#151515", "primaryBorderColor": "#151515", "lineColor": "#151515", "secondaryColor": "#f2f2f2", "tertiaryColor": "#ffffff", "fontFamily": "Inter, sans-serif"}}}%%
flowchart LR
  cfg[Config<br/>file · env · flags]:::neutral --> sel[Selection]
  sel --> val[Values<br/>typed JSON]
  val --> conv[Conversion<br/>schema · columns · parquet]
  conv --> pkg[Packaging<br/>zip · tar · gzip · zstd]
  pkg --> hash[SHA-256]
  hash --> plan{dry run?}:::neutral
  plan -- yes --> planfile[plan.json]:::neutral
  plan -- no --> xfer[Transfer policy<br/>exists · retries · CAS]
  xfer --> be[(Backend<br/>stat · put)]:::emph
  be --> ver[Verification]
  ver --> man[Manifest<br/>stored last]:::emph
  man --> fin[Finalize<br/>Dataverse publish]
  fin --> ptr[Record + run view<br/>.akoflow-uploads · metadata_uploads.json]:::neutral
  ptr --> hubreg[(AkôHub<br/>register)]:::neutral
  hash --> hublook[(AkôHub<br/>lookup)]:::neutral
  hublook --> plan
  classDef default fill:#ffffff,stroke:#151515,stroke-width:1.5px,color:#151515,rx:8,ry:8
  classDef neutral fill:#f2f2f2,stroke:#151515,stroke-width:1.5px,color:#151515
  classDef emph fill:#151515,stroke:#151515,color:#ffffff
  linkStyle default stroke:#151515,stroke-width:2px,color:#151515
```

### 2.1 Shared vs backend-specific

| Shared (`akoflow_upload/*.py`) | Backend (`akoflow_upload/backends/*.py`) |
|---|---|
| configuration, validation, secret refusal | authentication / credential chains |
| selection (static, runtime), safety exclusions | object naming rules (GCS 1024 B, Dataverse folder chars) |
| values, conversion, packaging, hashing | `stat(key)` → size, server checksums, version |
| existing-object policy, content addressing | `put(file, key, overwrite)` incl. create-only, multipart, resume |
| retries/backoff, change detection | error classification (transient / conflict / permission / checksum) |
| verification (`verify_remote`) | finalisation (Dataverse publish) |
| manifest, BagIt, RO-Crate, dry run, `verify` command | |

The backend interface is three methods (plus `location()` for pointers, §2.9) and a `Capabilities` declaration (`create_only`,
`checksums`, `multipart`, `resumable`, `versioning_ids`, `server_side_encryption`,
`empty_directories`, `overwrite`). Differences are declared, not emulated: Dataverse has
no create-only write, so the policy stats first; it cannot overwrite, so `overwrite` is
refused at validation; content addressing is refused because datasets are file trees.

### 2.2 Configuration

YAML/JSON with an optional `upload:` wrapper (like the task's sketch), merged
defaults < file < `AKOFLOW_UPLOAD_CONFIG` < flags/`--set`. Unknown keys and invalid
combinations fail before anything is read (exit 2) with a specific message. Runtime
input (runtime selection, values files) can only *narrow or extend* what the static
configuration declares, and everything resolved at run time – the entries of the
runtime selection file and its SHA-256, the value files and their SHA-256, the effective
configuration and its sources – is recorded, so the run is reproducible from the manifest.

### 2.3 Serialization and packaging

* Scalars: typed JSON (`akoflow.values/v1`), lossless for 64-bit and larger integers and
  for decimal literals, explicit about non-finite floats. Binary data stays binary.
* Tables: originals by default; derived files are additional objects with
  `derived_from` (original path + SHA-256 + operation). CSV schemas use the Frictionless
  Tabular Data Resource rather than a new format.
* Packaging is separate from compression; `auto` (zip only) decides per entry; archives are
  deterministic; Zarr stays loose.

### 2.4 Integrity

SHA-256 is the content identity (same algorithm as the daemon's artifact observer).
Verification uses whatever the backend computed – never ETags – from the upload response
and from an independent read-back; any mismatch fails the object. S3 multipart is
verified by recomputing the COMPOSITE checksum with the part size recorded in the object's metadata (S3 supports SHA-256 only as composite
for multipart, and full-object checksums only for the CRC family). The S3 integrity
guide states which checksum algorithms support FULL_OBJECT versus COMPOSITE for
multipart uploads.

### 2.5 Reliability

* Everything local (selection, conversion, packaging, hashing) completes before the first
  transfer: a malformed CSV never leaves half a dataset behind.
* Retries only for transient errors, exponential backoff with jitter.
* S3 multipart state is saved after each part; an object-level retry or a rerun of the
  activity resumes after confirming the parts with `ListParts`, and a changed file never
  reuses old parts (state keyed by SHA-256). Permanent errors abort the upload.
* Files are re-fingerprinted (size, mtime, inode) after hashing and after transfer.
* The manifest goes to the destination last; incomplete uploads leave no completion marker.

### 2.6 Versioning and deduplication

* **No silent overwrite**: create-only writes (`If-None-Match: *`, `if_generation_match=0`,
  `os.link`), identical content detected by checksum, `if_exists` explicit.
* **Immutable run paths** through prefix templates (`{run_id|upload_id}`).
* **File-level content addressing** (`layout: content-addressed`), modelled on DVC's
  cache layout (`files/md5/ab/cdef…`, here `sha256/ab/cdef…`): an unchanged file is not
  transferred again across runs or machines, objects are immutable, and the run manifest
  maps paths to content. Chunk-level deduplication (BorgBackup style) was not adopted:
  it requires a custom repository format readable only by a custom tool, which conflicts
  with publishing data that ordinary tools can read.
* **Per-run values** (`serialization.per_run_fields`, off by default, `akoflow_upload/per_run.py`). A
  result that carries its own date or run id has a new SHA-256 in every run. The named JSON fields are
  blank in a staged copy, which takes the original's place in the rest of the pipeline (item role
  `blanked`), and the characters taken out go into the upload record.
  * *Why the stored copy is changed, not only its hash.* A pointer's SHA-256 must be that of the bytes
    it leads to; a hash that ignores fields would match files that nobody could check afterwards.
  * *Why the field stays, as `""` or `null`.* Programs that read the file expect the field (the
    earthquake workflow's own map scripts take `generated_at[:10]`), and its place in the file tells
    where the characters belong, so rebuilding needs no offsets. Before the upload the pipeline puts
    them back and compares SHA-256; a difference stops the upload.
  * *Why a list in each record, with positions in the files.* A value that several files share (a run
    id, one date for the whole run) is stored once: six files with one date need 60 bytes instead of
    204. When every file has a date of its own, as in the earthquake workflow, the list costs 2 bytes
    per file and 19 per record more than writing the dates in place. One table for the whole hub could
    also share values between uploads, but needs a key and an index for each value, and nearly every
    date is new. The hub keeps values and positions only in the record: about 1.5 kB per earthquake run,
    of which 0.6 kB are the SHA-256s of the run's own files. With 500 such runs the database of
    `akohub-local` is 17.8 MB instead of 15.7 MB, and about 400 MB of JSON files are not stored again.
  * *Why a small scanner instead of `json.load`/`json.dump`.* Rewriting would change number formats,
    spacing and escapes, so nothing could be rebuilt exactly. The file is memory-mapped and read once.
* Bucket versioning, Object Lock / retention and lifecycle rules are storage-administration
  settings with backend-specific semantics; the uploader records version ids/generations
  but does not configure them.

### 2.7 Metadata standards

* **BagIt** (RFC 8493) – implemented as a layout option: the destination prefix becomes
  a valid bag (verified in tests with `sha256sum -c` on both manifests).
* **RO-Crate 1.2** – optional `ro-crate-metadata.json`: root `Dataset`, `File` entities,
  a `CreateAction` describing the upload. Checksums stay in the AkôFlow manifest and the
  BagIt manifest, not in RO-Crate properties that the specification does not define.
* **Frictionless Data** – Tabular Data Resource descriptors for CSV/TSV.

### 2.8 AkôFlow core change (separate patch)

`akoflow-core-data-locations.patch` (which also contains ingestion of the *replaced* `akoflow.data-locations/v1` pointers – to be updated for §2.9) adds `ActivityExecutionContext.IdentityEnvironment()`
(domain package, with tests) and appends `AKOFLOW_RUN_ID`, `AKOFLOW_ACTIVITY_ID`,
`AKOFLOW_WORKFLOW_ID`, `AKOFLOW_WORKFLOW_VERSION_ID` and `AKOFLOW_ATTEMPT` after the
activity environment in the local (native and Docker) and remote Docker runtimes, matching
what Kubernetes already does. Until it is merged, the uploader records those identifiers
as `unavailable` (or takes them from `provenance.*`), and the daemon's artifact manifest
still links the upload manifest to the run.

### 2.9 Upload records, run view and AkôHub (`akoflow.metadata-uploads/v1`)

AkôHub stores workflows, metadata and the SHA-256 of every uploaded file with a pointer to
where its bytes live; it never stores data. The contract
`docs/contracts/akoflow-metadata-uploads-v1.md` (replacing the alpha `akoflow.data-locations/v1`)
fixes the files the uploader leaves and the hub API it talks to. `akoflow_upload/records.py`
builds records, `akoflow_upload/hub.py` is the hub client (stdlib `urllib`).

* **Lookup before transfer (step 6b).** After hashing, the SHA-256 of every `data`, `derived`
  and `archive` object goes to the hub in batches of ≤ 1000. A hit whose size matches and that
  has a location usable in this upload's record (valid URI for this driver – e.g. no `file:`
  location for a non-local upload – no userinfo or signed parameters) is chosen by `prefer`;
  Lookup happens twice: data/derived/archive objects first, then the Frictionless table-schema
  sidecars once their content is final (a sidecar of a hub-reused table is rewritten to point to the
  known copy, so it can only be looked up afterwards). Run-specific files (manifest, RO-Crate, BagIt
  tags) are never looked up.
  the item gets status `reused_hub`, is removed from the transfer list, and is satisfied by
  definition: `reused_hub` is in `SUCCESS`, so completeness, the stored manifest and `verify`
  (which reports it as external) treat it like any stored object. Its verification is
  `not-performed` (record: `verified: none`) – the contract's alpha assumption is that hub
  pointers are trusted. With BagIt the lookup is skipped (a bag must contain its payload).
  The lookup runs right after packaging, before keys and metadata files are produced, so the
  destination stays self-describing: the Frictionless resource of a reused table is regenerated
  with the absolute URL as `path`, RO-Crate entities of reused files use the absolute URL as
  `@id` (with `sha256`, `contentSize`), and manifest objects of reused files have `key: null`,
  `external: true`. With reuse the destination holds only the new files plus the descriptions
  pointing to the rest – the intended "point instead of storing"; `hub.reuse: false` gives a
  self-contained copy.
* **Writing (step 11)**, after the manifest is stored and after `finalize` (Dataverse file PIDs
  and the released/draft state are only known then), at the workspace root (cwd, next to the
  local manifest): the record `.akoflow-uploads/<upload_id>.json`, then the POST to the hub,
  then `metadata_uploads.json`, which carries the hub status. Earlier records are read from
  `.akoflow-uploads/` (invalid ones skipped with a warning) and sorted by `created_at`,
  `upload_id`; the oldest one's `run_key` is inherited when there is no run id, so a checkpoint
  chain in one run shares a key; fan-out branches without a common upstream upload get
  different keys (contract limitation). With a run id, records of another run id are ignored;
  `provenance.inherit_earlier_uploads: false` ignores all of them. Records are limited to 8 MiB,
  the run view to 64 MiB (the core's limit); a larger view lists earlier uploads as references to
  their record files rather than failing a completed upload.
* **Backend interface.** `location(key, remote) -> {uri, access_url, public, storage}` gives the
  durable pointer from the key and the recorded `remote` (version id, generation, Dataverse file
  id/PID); `source(prefix, layout)` gives the record's `source`. After a transfer every stored
  object's manifest `uri` is replaced by its pointer (the hub's for hub-reused objects), so
  manifest and record agree. The copy of the manifest stored at the destination predates
  publication, so for Dataverse it may hold the access-URL form while the record holds the DOI.
* **Status mapping.** `uploaded` → `uploaded`; `skipped_identical`, content-addressed `reused`
  and Dataverse `deduplicated` → `already-present`; `reused_hub` → `reused` (via `hub`);
  `reused_released` → `reused` (via `dataverse-search`). Roles: `original` → `data`; `blanked`,
  `derived`, `compressed`, `values` → `derived`; `sidecar`, `bag-tag`, `ro-crate` → `metadata`; `archive`
  (with `contains`); the stored manifest is a `manifest` entry as well as the top-level field.
  Source-file paths are workspace-relative (`source_dir` prefixed).
* **Hub validity.** `akoflow_upload/hub_validate.py` is a verbatim copy of `akohub-local`'s
  `validate.py` (a test compares them when the hub checkout is present) plus `filter_record`:
  entries the hub would reject are dropped from the POST only (WARNING; still uploaded and in the
  local record), record-level problems skip the POST. URIs percent-encode every Unicode
  whitespace/control/format character; `contains` is capped at 10 000; a workflow id in the
  hub's id pattern is required whenever `hub.url` is set (exit 2). The hub token is stripped,
  refused if it holds control characters, and request exceptions are reported without header
  values.
* **Strictness and errors.** Nothing is written on dry runs or incomplete uploads, nor when
  `if_exists: skip` left different content in place or the manifest was not stored. A lookup
  error is a warning (upload everything) unless `hub.required`, which fails before any transfer;
  a registration error is a warning and `hub.status: failed` unless `hub.required` (exit 1). A
  write error of either file is exit 1. The token comes only from the env var named by
  `hub.token_env` (the configuration still refuses secret-looking keys; `token_env` is exempt
  because it names a variable and is validated as one; `hub.url` with userinfo is refused).
* **URIs.** Keys stay literal in `s3://`/`gs://`/`file://` URIs except `%`, `?`, `#`, spaces and
  control characters (percent-encoded so a key never reads as a query or fragment); access URLs
  are fully percent-encoded; endpoints and base URLs are reduced to scheme/host/port/path.

**Reuse of released Dataverse files** (`destination.reuse_released_files`, off by default).
Before an upload, `put()` asks the Search API for `fileChecksumValue:"<sha256>"`.
A hit is accepted only with all of: `file_id` and `dataset_persistent_id`; `restricted`
explicitly `false`; a reported SHA-256 (`checksum {type: SHA-256}`); `publicationStatuses`
containing `Published` and none of `Draft`/`Unpublished`/`Deaccessioned`/`In Review`; no
`versionState` other than `RELEASED` and no true `is_draft`; `size_in_bytes` equal to the
local size; and every reported checksum (the SHA-256 and, if present, `md5`) equal to the local
digest. Missing information means rejection. An MD5 match alone is never accepted: the pointer
records the SHA-256 of the stored bytes and MD5 cannot vouch for it, so on installations that
compute MD5 (Dataverse's default) the option never reuses anything. The accepted file is returned as a `RemoteObject` with source `released-file`:
verification uses its checksums, the read-back is skipped (the file is not under this
upload's key), the item becomes `reused_released`, and `verify` reports it as external rather
than missing; its pointer is `public: true` (released, explicitly unrestricted). Any search
error is logged and the file is uploaded normally. Dataverse's search index can lag behind
publication (a miss only costs an upload). Only
the mock in `tests/mock_dataverse.py` was used: the search result format follows the Dataverse
Search API guide, but no real installation was queried.

### 2.10 Error handling

| Situation | Outcome |
|---|---|
| invalid configuration, unknown key, secret in config, missing explicit file, unavailable template variable | exit 2 before reading data |
| nothing selected | exit 3 (or 0 with `allow_empty`) |
| conversion / packaging / hashing error, file changing while hashed | exit 1, nothing transferred |
| transient backend error | retried; then the object `failed`, others continue |
| existing different object | `conflict` (or `skipped_existing` with `skip`) |
| checksum mismatch, object missing on read-back, file modified during upload | object `failed` |
| any failed/conflicted object | exit 1, manifest `complete: false`, not stored remotely, staging kept |

## 3. Final assessment

### 3.1 Implemented and tested

Tested means a test in `tests/` exercises the behaviour; "against stand-ins" means the
in-memory S3/GCS clients in `tests/fakes.py`.

| Feature | Status |
|---|---|
| Static selection (globs, explicit files, directories, excludes), runtime selection (3 modes), safety exclusions, symlinks, empty dirs/files, Unicode, duplicate basenames | tested |
| Typed JSON values with 64-bit/big-int/decimal/NaN handling, declared types | tested |
| CSV/TSV Frictionless schema with units and missing values; column selection | tested |
| Parquet conversion | **code written, not executed** (pyarrow not installable here); validation refuses it cleanly when pyarrow is absent (tested) |
| Per-run values taken out of JSON files (alone, in archives, compressed), kept once per record, resolved by `akohub-local` | tested, also on both real earthquake runs |
| ZIP (per-entry auto), tar, tar.gz, per-file gzip, auto-skip of incompressible data, Zarr kept loose, deterministic archives, safe extraction | tested |
| zstd | **code written, not executed** (zstandard not installable); refusal without the package tested |
| SHA-256 manifest, backend verification, read-back, mismatch handling | tested (local: real FS; S3/GCS: stand-ins; Dataverse: mock HTTP server) |
| S3 single-part + `ChecksumSHA256`, conditional writes, fallback without them, multipart COMPOSITE verification, resume across runs, stale/changed state, abort on permanent errors, SSE/KMS, storage class | tested against stand-ins only |
| GCS create-only, MD5/CRC32C verification, transient retries, write-only role, KMS key, credential resolution and exclusion | tested against stand-ins only |
| Dataverse dataset creation, folders, checksum (MD5/SHA-256), dedup, retries without duplicate files or datasets (with and without a run id), publish only after the manifest is stored, no reuse of published datasets, existing PID | tested against the mock Native API over HTTP |
| Content-addressed layout, cross-run reuse, duplicate content, corrupted CAS object detection | tested |
| `if_exists` fail/skip/overwrite, idempotent reruns, concurrent uploads to one prefix | tested |
| Dry run (no backend contact, distinct file, `planned`/`not-performed`) | tested |
| BagIt and RO-Crate | tested (structure + bag checksums) |
| `validate` and `verify` commands | tested |
| Example workflow (middle and end placement) executed activity by activity | tested without AkôFlow itself |
| Core identity-environment helper | Go unit test passes; the 7 adapter lines are **not compiled** here (Go 1.25 toolchain and modules unavailable offline) |
| Docker image | **not built** (no Docker daemon here) |
| Upload records and run view (all four drivers, archive `contains`, checkpoint chains, fan-in, run keys, dry-run/failure/atomic/exclusion rules) | tested (S3/GCS: stand-ins; Dataverse: mock) and checked against the contract's field rules by a validator in `tests/test_metadata_uploads.py` |
| AkôHub client (lookup, reuse, `prefer`, register, `required`, token, dry run) | tested against an in-test fake hub only, not against `akohub-local` |
| Dataverse reuse of identical released files | tested **against the mock Search API only** |

### 3.2 Not implemented

* Format-internal selection for Parquet columns, HDF5 datasets, NetCDF variables, Zarr
  arrays. Reading these well needs h5py/netCDF4/zarr and per-format semantics (chunks,
  attributes, coordinates). The natural next step is a `derive` plug-in per format with
  the same `derived_from` contract.
* Client-side encryption. It interacts with everything else: ciphertext checksums differ
  from plaintext checksums (the manifest would need both), deterministic encryption would
  be needed for content-addressed reuse (which leaks equality), and key management must
  stay outside configuration. Server-side encryption is supported.
* GCS cross-process resumable sessions; S3/GCS server-side copy for deduplication in the
  `path` layout; Dataverse direct (S3) upload for files above the installation limit.
* Retention/Object Lock/lifecycle configuration.
* A move/delete-after-upload option (the GCS uploader had `--move`): intentionally left out.
  Scientific data should not be removed by the publishing step.

### 3.3 Compromises and known limitations

* **Stand-ins are not services.** The S3 and GCS backends have never talked to real S3,
  MinIO, GCS or fake-gcs-server, because their client libraries could not be installed
  here. API shapes follow the boto3/google-cloud-storage documentation. Run the
  integration checks in the README before production use. The Dataverse mock comes from
  the previous driver and is likewise not a real Dataverse.
* Pure-Python CRC32C is used when `google-crc32c` is missing (correct, slow); the image
  installs `google-crc32c`.
* `size-only` verification is accepted with a warning by default (`require_checksum`
  makes it fatal). It happens for S3 objects whose part size is unknown (uploaded by another
  tool) and for S3-compatible servers that omit checksums; content-addressed reuse always
  requires a real checksum. An S3-compatible server
  that omits checksums would.
* S3 multipart reads each part into memory (default 16 MiB).
* `per_run_fields` only reaches plain values in JSON objects. A date drawn in a picture stays, and so
  does a result computed from "now" (the earthquake workflow's `gaps.json` counts days since the last
  event): only the workflow can make those repeatable. The earthquake workflow's drawing steps leave the
  date out.
* The legacy drivers were not modified. If they stay in use: remove the S3 image's
  ENTRYPOINT, fix its `"\\n"` manifest suffix, and add verification and create-only writes.

### 3.4 Suggested next steps

1. Merge the core identity-environment patch and compile it with the project's toolchain.
2. Run the README integration checks with MinIO, LocalStack, fake-gcs-server and a
   Dataverse test instance in CI (docker compose); keep the stand-in tests as fast unit tests.
3. Build and publish the image (`make build-full`) and pin it by digest in workflows.
4. Format plug-ins for HDF5/NetCDF/Zarr selection, Parquet column projection.
5. Run the uploader against the local AkôHub server (`akohub-local`) and, once the core side
   follows `akoflow.metadata-uploads/v1`, on a real run. The core patch in `docs/` still
   targets the replaced `akoflow.data-locations/v1` and must be updated.

## Sources consulted

* Amazon S3 User Guide – checking object integrity (full-object vs composite checksums
  per algorithm), conditional writes (`If-None-Match` on PutObject/CompleteMultipartUpload),
  multipart upload overview.
* Google Cloud Storage – data validation and change detection; parallel composite uploads
  (composite objects carry CRC32C, no MD5).
* Dataverse guides – Native API (add file), direct upload API (checksum types MD5, SHA-1,
  SHA-256, SHA-512; supplied hashes are not validated there).
* RFC 8493 (BagIt 1.0); RO-Crate 1.2 specification (metadata descriptor, root data entity).
* DVC documentation – content-addressable cache layout.

## 4. Code review (superpowers `requesting-code-review`)

An independent reviewer read the whole project, the original drivers and the requirements,
and ran experiments against a scratch copy. Verdict: *ready with fixes*. Every finding was
reproduced with a failing test in `tests/test_review_fixes.py` (20 of its tests fail on
the pre-review commit) before being fixed:

| Severity | Finding | Fix |
|---|---|---|
| Critical | Dataverse published the dataset before the manifest was uploaded; a failed manifest upload left a RELEASED dataset and a "failed" run | manifest stored first; `finalize`/publish only after it succeeded |
| Important | S3 composite verification assumed the current part size (false conflict/"corrupted"); CAS reused on size only | part size stored as object metadata and used; CAS reuse requires a checksum; composite digests cached |
| Important | explicit `selection.files` followed symlinked parent directories; FIFOs blocked hashing | every path component checked, realpath containment, regular files only |
| Important | column subsets replaced the original despite `preserve_original_files: true` | subset published as `<name>.columns.csv`; replacement only when asked |
| Important | retried Dataverse activity without `AKOFLOW_RUN_ID` created a second dataset | retry identity excludes the per-attempt suffix; published datasets never reused |
| Important | reruns re-sent large objects before discovering they were identical | objects ≥ multipart threshold are looked up first |
| Important | large S3 files read ~5 times | composite cached on the digests (3 passes) |
| Minor | `compression: auto` silently ignored for tar/none; dead `transfer.deduplicate`; Dataverse read-back overstated; data column names like `n_tokens` rejected as secrets; `values.*` paths could escape; unreadable files and non-UTF-8 names crashed; manifest name race failed concurrent runs; non-resumable multipart left orphan parts; zip `level` ignored; GCS 3.x `DataCorruption` import; pyarrow errors escaped as tracebacks; `if_exists: skip` not flagged | refused / removed / documented / exempted / validated / clean errors / retry under `upload_id` name / abort / honoured / both imports / `PreparationError` / top-level warning |

A second review pass confirmed C1 and I2–I7 (I5 partially) and found regressions in the
fixes, now fixed with tests: the "look up large objects first" step failed with
write-only credentials (now an optional optimisation); a transient error during the
Dataverse draft check recreated a duplicate dataset (now retried; only a 404 means "gone");
non-UTF-8 directory/link names crashed the manifest write; the local manifest now records
the SHA-256 and size of the stored copy; the Dataverse retry identity includes workflow and
activity ids; a rerun of an already-published Dataverse upload is refused instead of
minting a second DOI. Open: S3 multipart objects without `akoflow-part-size` metadata block
their content-addressed key (documented; supporting them needs `GetObjectAttributes`).

Not changed, as the reviewer set them aside for the maintainers: Dataverse duplicate
rejection and CMEK MD5 behaviour on real services (need live checks), `tab_ingest: true`
reruns, a second uploader in the same workspace lineage overwriting the first one's
*local* manifest name, and the naming of `AKOFLOW_WORKFLOW_VERSION_ID`. Still open from
the minor list: Parquet conversion loads the whole CSV into memory, and timezone-suffixed
datetimes are rejected (cleanly) rather than converted.
