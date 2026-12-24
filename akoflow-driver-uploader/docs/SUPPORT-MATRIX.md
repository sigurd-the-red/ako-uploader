# AkôFlow uploader – verified support matrix

Audit of this repository (package `akoflow_upload` 0.1.0, commit `e2d041b`), 2026-12-19.
Scratch space: `$TMPDIR/akoflow-audit/`. Fixes made after the audit are marked "fixed after the audit".

**Rerun everything with one command:**

```bash
audit/run_audit.sh        # ~35 s; exit 0 = every claim below still holds
```

It runs (1) `test_support_matrix.py`, the audit suite: **230 tests, all passing**, and (2) 122 repo tests this
document cites (also passing). Logs, JUnit XML and per-cell JSONL results go to `audit/results/`.
For the repo baseline, `python3.13 -m pytest -q` in the repo gives 270 passed, 1 skipped.

**What each successful cell checks:** exit code 0 (and `complete: true` in the stdout JSON line for subprocess
runs). It re-hashes the **stored bytes** of every object at the destination and compares them with the
manifest's SHA-256. It does the same for every archive member and for the decompressed content of every
per-file `.gz`. Every object must be checksum-`verified` (`require_checksum: true`, so no "size-only"), the stored
manifest's SHA-256 must match the one recorded, and `metadata_uploads.json` + `.akoflow-uploads/<id>.json` must
pass the repo's own contract validator (`tests/test_metadata_uploads.py::read_pointer`). A negative control
(`test_negative_control_checker_detects_corruption[local|s3|dataverse]`) corrupts one stored object and confirms
that this checker fails.

**How each destination was exercised (there is no network here):**

| Destination | What ran in this audit | Real-service evidence (earlier, from the owner; not re-run here) |
|---|---|---|
| Local folder / NFS / mounted volume | real filesystem; uploader run as `python3.13 -m akoflow_upload run` (subprocess) | – (nothing more to verify) |
| S3 (AWS) | in-memory stand-in `tests/fakes.py::FakeS3` injected through `cli.main(..., clients=)`. **boto3 is not installed** | none |
| S3-compatible (MinIO, Silo) | same fake with `endpoint_url` + path addressing, and with `conditional_writes: false` | **Silo (pgsty/silo) end-to-end inside AkôFlow** (the options used in that run are not known to this audit) |
| GCS | in-memory stand-in `FakeGCS`. **google-cloud-storage is not installed** | **none: never run against a real GCS server or an emulator** |
| GCS emulator (fake-gcs-server) | `FakeGCS` with `emulator_host` set (checks only the anonymous-credential path and the emulator access URLs) | none |
| Dataverse | repo mock of the Native and Search APIs (`tests/mock_dataverse.py`) over real HTTP on 127.0.0.1, uploader run as a subprocess. The mock is subclassed only to keep the received bytes | **demo.dataverse.org, draft upload end-to-end** |

**Since the audit:** the steps in [`TESTING.md`](../../TESTING.md) were run with the Docker images on 2026-12-24, against Silo,
fake-gcs-server and the real `akohub-local`. Parquet and Zstandard ran for the first time then, in the bigger image.

**Legend:** ✅ verified in this audit on the real thing (local filesystem, or a destination-independent behaviour) ·
🟡F verified here only against the in-memory fake · 🟡M verified here only against the mock Dataverse ·
🟡O verified earlier on a real service by the owner · ❌ not supported (the refusal and its message were verified
here) · ⚪ not tested. `M[d-p-t]` stands for `test_support_matrix.py::test_matrix[<dest>-<packaging>-<tables>]`.

## 1. Where can data go? (destinations)

| Destination | How to address it | Status |
|---|---|---|
| Local path | `--destination /path`, `file:///path`, or `driver: local, path:` | ✅ `M[local-*-*]` (21 cells) |
| S3 (AWS) | `s3://bucket/prefix`, or `driver: s3` | 🟡F `M[s3-*-*]` (21 cells) |
| S3-compatible (MinIO, Silo, …) | `driver: s3` + `endpoint_url` (or `AWS_ENDPOINT_URL`) | 🟡F `M[s3-compat-*-*]` (21 cells) + 🟡O Silo |
| GCS | `gs://bucket/prefix`, or `driver: gcs` | 🟡F `M[gcs-*-*]` (21 cells) |
| GCS emulator | `driver: gcs` + `emulator_host` / `GCS_EMULATOR_HOST` | 🟡F `M[gcs-emulator-*-*]` (21 cells) |
| Dataverse | configuration only (`driver: dataverse`, `base_url`, `dataset_pid` or `create_dataset`) | 🟡M `M[dataverse-*-*]` (21 cells) + 🟡O demo.dataverse.org draft |
| Anything else (Azure, FTP/SFTP, Zenodo/HTTPS, …) | – | ❌ exit 2 `unsupported destination URI …` / `destination.driver must be one of ['dataverse','gcs','local','s3']` (`test_unsupported_destination_uris[*]`, `test_unsupported_requests[driver=azure]`) |

## 2. Packaging × destination

Each cell was run with three table settings (original, csv-schema, columns), giving **126 matrix cells, all passing**.

| Packaging (`archive` / `compression`) | Result | local | S3 | S3-compat | GCS | GCS-emu | Dataverse |
|---|---|---|---|---|---|---|---|
| `none`/`none` (default: one object per file) | files as-is | ✅ | 🟡F | 🟡F (+🟡O Silo) | 🟡F | 🟡F | 🟡M (+🟡O demo) |
| `zip`/`none` | `data.zip`, members stored | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | ❌ refused (exit 2): Dataverse unpacks zip — Gap 1 |
| `zip`/`deflate` | `data.zip`, every member deflated | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | ❌ refused (exit 2): Dataverse unpacks zip — Gap 1 |
| `zip`/`auto` | per member: PNG stored, CSV deflated (checked) | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | ❌ refused (exit 2): Dataverse unpacks zip — Gap 1 |
| `tar`/`none` | `data.tar` | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | 🟡M |
| `tar`/`gzip` | `data.tar.gz` (gzip magic checked) | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | 🟡M |
| `none`/`gzip` (per file) | `x.csv` → `x.csv.gz`; PNG and files that do not shrink stay as-is | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | 🟡M |
| `tar`/`zstd`, `none`/`zstd` | ⚪ **never executed**: `zstandard` is missing on Python 3.11, 3.12 and 3.13 here. Clean refusal ✅: exit 2 `compression zstd needs the 'zstandard' package` (`test_interpreters_and_optional_dependencies[*]`) | ⚪ | ⚪ | ⚪ | ⚪ | ⚪ | ⚪ |
| Zarr directories (`keep_loose: ["*.zarr"]`) | kept out of every archive | ✅ | 🟡F | 🟡F | 🟡F | 🟡F | 🟡M |
| BagIt + `zip`/`auto` | bag whose payload is the zip + loose Zarr | ✅ `test_bagit_with_zip_packaging[local]` | 🟡F `[s3]` | ⚪ | 🟡F `[gcs]` | ⚪ | ❌ refused (Gap 1) |
| rar, 7z, bzip2, xz, `tar.gz` as an archive name | – | ❌ exit 2 `packaging.archive must be one of ('none', 'zip', 'tar'), got 'rar'` (and the same for the others) | | | | | |
| zip+gzip, zip+zstd, tar+auto, none+auto, none+deflate | – | ❌ exit 2 with a specific hint (for example "`auto` … only exists for archive: zip") | | | | | |

Notes:

* **Deterministic archives ✅.** Two workspaces with different mtimes produced byte-identical `data.zip` (store
  and auto), `data.tar`, `data.tar.gz` and per-file `.gz` (`test_deterministic_packaging[zip|zip-auto|tar|tar-gzip|file-gzip]`).
* **`auto` exists only with zip** (refusal verified). Per-file gzip also skipped `parameters.json`, `table.tsv` and
  `.zarray`: their sample "did not compress", because they are tiny.
* The values file (`akoflow-values.json`) is never placed inside the archive; it is uploaded beside it.

## 3. Tables and values

| Format | What you get | local | S3 / S3-compat | GCS / GCS-emu | Dataverse |
|---|---|---|---|---|---|
| CSV/TSV as-is (`tables: original`) | byte-identical original | ✅ `M[local-*-original]` | 🟡F | 🟡F | 🟡M |
| CSV + schema (`csv-schema`, `units`) | `<file>.resource.json` (Frictionless Tabular Data Resource: types, unit `K`, SHA-256 of the CSV), for CSV **and TSV** | ✅ `M[local-*-csv-schema]` | 🟡F | 🟡F | 🟡M |
| Column subset (`columns: {glob: [cols]}`) | `<name>.columns.csv` next to the untouched original (header and 2000 rows checked). Replacement only with `preserve_original_files: false` (repo `test_pipeline.py::test_column_selection_replaces_original_only_when_asked`) | ✅ `M[local-*-columns]` | 🟡F | 🟡F | 🟡M |
| Per-run fields blank (`per_run_fields: {glob: [field]}`, added after the audit) | the JSON file with the named values blank; the values are in the upload record and the manifest. Two runs that differ only in them are one stored file (repo `test_per_run_fields.py::test_every_destination_gets_one_blank_copy`) | ✅ `[local]` | 🟡F `[s3]` | 🟡F `[gcs]` | 🟡M `[dataverse]` |
| Parquet (`tables: parquet`) | ⚪ **never executed**: `pyarrow` is missing on 3.11, 3.12 and 3.13 here (DESIGN.md says the same). Clean refusal ✅: exit 2 `parquet needs pyarrow, which is not installed in this image`. The audit test exercises the real path automatically once pyarrow is installed | ⚪ | ⚪ | ⚪ | ⚪ |
| xlsx, NetCDF, HDF5 or Zarr *conversion/selection* | upload as plain files only | ❌ exit 2 `'serialization.tables' must be one of ['original','csv-schema','parquet']` | | | |
| Typed JSON values (`values.from_files` + inline `values.static`) | `akoflow-values.json` (`akoflow.values/v1`) | ✅ `test_values_typed_json[local]` | 🟡F `[s3]` | 🟡F `[gcs]` | 🟡M `[dataverse]` |
| … big integers | `9007199254740993` → `{"type":"int64","value":"9007199254740993"}`; 30-digit → `integer` string; `uint64` max kept as a string | ✅ (same tests) | 🟡F | 🟡F | 🟡M |
| … decimals, NaN, exact floats | `0.1000000000000000055511151231257827` → `decimal` string; `NaN` → `"NaN"`; `exact_floats` adds `float.hex()` | ✅ | 🟡F | 🟡F | 🟡M |
| … declared types | `int32` range-checked: out of range → exit 1 `does not fit in int32` (`test_values_declared_type_out_of_range_is_refused`) | ✅ | | | |
| Other scalar encodings (YAML, …) | – | ❌ exit 2 `'serialization.scalars' must be one of ['json']` | | | |

## 4. Provenance and metadata formats

| Format | local | S3 | GCS | Dataverse |
|---|---|---|---|---|
| Upload manifest `akoflow.upload-manifest/v1` (local copy + stored copy, written last) | ✅ every cell | 🟡F | 🟡F | 🟡M |
| `metadata_uploads.json` + `.akoflow-uploads/<id>.json` (contract-validated) | ✅ `test_manifest_and_records_without_options[local]` (`public: false`) | 🟡F (`public: null`) | 🟡F (`null`) | 🟡M (draft → `false`) |
| BagIt (RFC 8493): independently checked `manifest-sha256.txt`, `tagmanifest-sha256.txt` and Payload-Oxum against the stored bytes | ✅ `test_bagit[local]` | 🟡F `[s3]` | 🟡F `[gcs]` | 🟡M `[dataverse]` |
| RO-Crate 1.2 `ro-crate-metadata.json` (conformsTo, root Dataset, hasPart) | ✅ `test_ro_crate[local]` | 🟡F | 🟡F | 🟡M |
| Dry-run plan `akoflow-upload-manifest.plan.json` (nothing sent, no run view) | ✅ `test_dry_run[local]` | 🟡F | 🟡F | 🟡M |
| `akoflow-upload verify` (re-check against the manifest) | ✅ `test_verify_command[local]` | 🟡F | 🟡F | 🟡M |

## 5. Transfer features × destination

| Feature | local | S3 / S3-compatible | GCS | Dataverse |
|---|---|---|---|---|
| Integrity verified with | SHA-256 read-back ✅ | `ChecksumSHA256` 🟡F. Multipart: COMPOSITE `sha256-…-N` 🟡F (`test_s3_multipart_composite_and_resume`) | MD5 🟡F. Composite objects: CRC32C 🟡F (`test_integrity_variants[gcs-composite-crc32c]`) | the installation's algorithm: MD5, SHA-1, SHA-256 or SHA-512 🟡M (`test_integrity_variants[dataverse-*]`, `M[dataverse-*]` with SHA-256). The read-back is the dataset listing, not an independent fetch |
| `integrity.algorithm` (local identity) | sha256 only; `md5`/`blake3` ❌ exit 2 | same | same | same |
| Multipart / large files | n/a (file copy) | 🟡F 12 MiB in 3×5 MiB parts | 🟡F 12 MiB upload, chunk size recorded; the fake does not model chunks | 🟡M 12 MiB as one `/add` request; **the real size limit is set by the server** (⚪) |
| Resumable across runs | n/a (identical files skipped on rerun) | 🟡F only part 3 re-sent after an interrupted run (`test_s3_multipart_composite_and_resume`); stale/changed state handled (repo `test_s3.py::test_stale_resume_state_starts_over`, `::test_changed_file_does_not_resume_old_parts`) | ❌ not across processes (documented); ⚪ within the process | the draft dataset is reused on retry 🟡M (repo `test_dataverse.py::test_retry_reuses_dataset_and_skips_identical`); files are not resumable |
| `if_exists: fail` (default: conflict, exit 1, stored bytes untouched) | ✅ `test_if_exists[fail-local]` | 🟡F | 🟡F | 🟡M |
| `if_exists: skip` (exit 0, `skipped_existing`, old bytes kept) | ✅ | 🟡F | 🟡F | 🟡M |
| `if_exists: overwrite` | ✅ | 🟡F | 🟡F | ❌ exit 2 `overwrite is not supported for Dataverse` |
| Identical rerun → `skipped_identical` | ✅ (inside `test_if_exists[*]`) | 🟡F | 🟡F | 🟡M |
| Content-addressed layout (`cas/sha256/ab/…`, duplicates stored once, second run `reused`, manifest at `<prefix>/manifests/<id>.json`) | ✅ `test_content_addressed[local]` | 🟡F | 🟡F | ❌ exit 2 `content-addressed is not supported by Dataverse` |
| S3 without conditional writes (`conditional_writes: false`, HEAD check first) | – | 🟡F `test_s3_compat_without_conditional_writes` (endpoint access URLs checked) | – | – |
| AkôHub reuse (lookup → `reused_hub`, no data re-sent) + register | ✅ `test_hub_reuse[local]` vs the in-test `FakeHub` | 🟡F `[s3]` | 🟡F `[gcs]` | 🟡M `[dataverse]` |
| Reuse of identical *released* Dataverse files (`reuse_released_files`) | – | – | – | 🟡M only (repo `test_metadata_uploads.py::test_reuse_released_file`); never on MD5 installations, which are Dataverse's default (`::test_reuse_never_on_md5_installations`) |
| Server-side encryption `aes256` | ❌ exit 2 | 🟡F `ServerSideEncryption=AES256` seen by the fake | ❌ exit 2 (GCS always encrypts; use kms) | ❌ exit 2 |
| Server-side encryption `kms` + `kms_key_id` | ❌ | 🟡F `aws:kms` + `SSEKMSKeyId` | 🟡F `kms_key_name` passed | ❌ |
| Client-side encryption | ❌ exit 2 on every driver (`test_client_side_encryption_not_available[*]`) | ❌ | ❌ | ❌ |
| Publication | – | – | – | opt-in `publish: true`, only after the manifest is stored 🟡M (repo `test_dataverse.py::test_publish_only_when_complete`); the owner verified **draft** only |

**Interpreters ✅:** the local zip + csv-schema upload runs on Python 3.11.18, 3.12.3 and 3.13.18
(`test_interpreters_and_optional_dependencies[*]`). No interpreter here has pyarrow, zstandard, boto3,
google-cloud-storage or google-crc32c installed.

## How to choose (for a scientist)

**Local folder.** Use it when the data should land on a shared disk, NFS or a mounted volume that your
collaborators already reach. It is the only destination verified end to end here, on the real filesystem, with
every packaging and table option. Its pointers are `file://` URIs (`public: false`): people outside your machine
or cluster cannot follow them. In AkôFlow the folder must be mounted into the activity container.

**S3 or S3-compatible storage (AWS, MinIO, Silo).** Use it for large or numerous files, for re-runs that should
not re-upload anything (`layout: content-addressed`, or AkôHub reuse), and for files of several GB. Multipart
uploads resume after an interruption, and server-side encryption (AES256 or KMS) is available. The owner ran it
end to end against Silo. Here it ran only against an in-memory fake, so before relying on another provider, run
one real upload against it. If your server rejects `If-None-Match`, set `destination.conditional_writes: false`.
Who can read the files depends on the bucket's policy (`public: null`).

**Google Cloud Storage.** Its feature set is like S3's (create-only writes, MD5/CRC32C verification, KMS keys,
content addressing), but **it has never been run against a real bucket or the fake-gcs-server emulator**. An
interrupted large file restarts from zero on the next run. Treat it as untested until one real upload succeeds.
Install `google-cloud-storage` (the image does); without it the uploader stops with a clear message, exit 2.

**Dataverse.** Use it when the result should become a citable dataset with a DOI. Upload as individual files
(`archive: none`, the default) or as `tar.gz`, and add `tables: csv-schema` so tabular files carry their schema.
Tabular ingest stays off, so your bytes are kept as they are. `archive: zip` and loose `.zip` outputs are refused for Dataverse, because Dataverse unpacks zip files (Gap 1).
Files cannot be overwritten, content addressing and encryption options do not apply, uploads are sequential, and
each file must fit the installation's size limit, because there is no direct-to-S3 upload. The owner verified a
draft upload on demo.dataverse.org. Publishing (`publish: true`) has been tested only against the mock.

**Formats in general.** Keep the default (`archive: none`) for large files that people will read selectively, and
keep Zarr stores loose. Use `zip`/`auto` (or `tar`/`gzip`) to bundle many small files into one deterministic
archive. Use `csv-schema` for CSV/TSV, and put scalars into typed JSON with `values.from_files`, which is safe for
64-bit integers and decimals. Use Parquet or zstd only in an image built with `make build-full`: neither has been
executed anywhere yet.

## Gaps

1. **Zip and Dataverse — fixed after the audit by refusing it.** Dataverse unpacks `.zip` files uploaded through
   `/add` ([1](https://groups.google.com/g/dataverse-community/c/bIITYye5iPk),
   [2](https://support.dans.knaw.nl/en/support/solutions/articles/80000969629-can-i-upload-a-zip-file-without-the-automatic-unzipping-by-dataversenl-)),
   so the stored files would not match the hashes. Under an emulation that unpacks zips, the run used to exit 1 with
   a conflict and leave extracted members in the draft. The uploader now refuses `packaging.archive: zip` and any
   loose `.zip` output for Dataverse with exit 2 before contacting the server (also in dry runs); `tar`/`tar.gz`
   pass under the same emulation (`test_dataverse_server_that_unzips[*]`, repo `tests/test_audit_fixes.py`).
2. **GCS has never touched a real server or an emulator**, and S3 has never touched AWS. Only Silo was run for
   real, by the owner. boto3 and google-cloud-storage are not installed here.
3. **Missing client libraries — fixed after the audit.** Without google-cloud-storage the GCS driver used to crash
   with a traceback; without boto3 S3 exited 1. Both now stop with a clear message and exit 2
   (`test_s3_and_gcs_without_client_libraries`, repo `tests/test_audit_fixes.py`). The Docker image installs both.
4. **Parquet and zstd code has never been executed** (pyarrow and zstandard are missing on every interpreter
   here). Only their clean refusals were verified.
5. **Per-file gzip breaks Zarr stores.** `keep_loose` protects Zarr only from archives. `archive: none` +
   `compression: gzip` renames a compressible chunk `0.0` to `0.0.gz`, so readers can no longer find it
   (`test_file_gzip_renames_zarr_chunks`).
6. **Dataverse limits were not testable**: the per-file maximum upload size, the zip-file count limit, publication
   on a real server, `tab_ingest: true`, and `reuse_released_files` on a real search index (mock only; it never
   reuses on MD5 installations).
7. **GCS resumability**: not across processes (by design). Within one process it cannot be checked with the fake.
8. **AkôHub**: this audit used only the in-test `FakeHub`. Separately, the real `akohub-local` server was run
   end to end with the uploader CLI (local driver): checkpoint chain sharing one run key, second run reusing
   identical files (11 references, 5 files stored). Not yet with S3/GCS/Dataverse destinations.
9. **Encryption** was checked only as request parameters seen by the fakes; no real KMS key was used.
   Client-side encryption is not implemented.
10. **Not implemented**: conversion or selection for xlsx, HDF5, NetCDF and Zarr, and Parquet column projection
    (those formats upload as plain files). Integrity identity is SHA-256 only. Dataverse cannot overwrite. There is
    no Azure, FTP/SFTP or Zenodo driver.
11. **Not run here**: the Docker image (`make build` / `make build-full`), and the uploader inside a real AkôFlow
    run (the owner did this for Silo).
